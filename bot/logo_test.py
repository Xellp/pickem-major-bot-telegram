"""1.4.0 fix 7: /logotest, a test of the team logo download from HLTV.

The owner's request (01.12.2026): «Нужно провести тест на получение всех логотипов команд которые
есть на hltv … Чтобы выявить проблемы в получении логотипов». A dry run of the bot's own logo
download for every team the bot can find on HLTV, with the reason for each failure.

Teams: the running Major (also a team with no HLTV id or no logo address, reported as such), the
archived Majors, every team the HLTV pages read since start-up named (HltvClient.directory), the
HLTV world ranking and the Valve ranking. A team with an id and no usable address is looked up on
its HLTV team page (at most TEAM_PAGES). "Every team on HLTV" is read as every team on these pages:
walking all 10 000+ team pages would get the server's address blocked by HLTV.

Each team's addresses are tried in the store's own order (TeamLogos.addresses: the address in the
data, the others HLTV's pages showed, HLTV's address by the team number last), the test's other
addresses before the one by number. Each goes through TeamLogos._download, the store's own path
(Accept header, the second try for an SVG that cannot be drawn, to_webp); an address that has to
wait for a pause of HLTV (HltvClient.image_paused) is noted and not requested. Nothing is stored and the store's retry schedule is not
touched. The result is a self-contained HTML report (no scripts run, nothing loaded from the
network): a summary by reason, the pages read, one row per team with what HLTV answered and the
WebP the bot would keep, on a white and a dark tile; the data also as JSON for the developer.

Gentle on HLTV and on the free server: one request at a time through the client's own pause (shared
with the data updates), the test's page requests at most every PAGE_GAP seconds and quiet (a failure
does not pause the data updates), at most PER_TEAM addresses per team, MAX_TEAMS teams and DEADLINE
seconds. After each download it waits until its own average CPU use is back at CPU_SHARE of a core, so
the conversions (SVG drawing, WebP encoding) leave the free plan's 0.2 vCPU to the bot. It stops when
HLTV asks for a long pause for images (image_cooldown_until; a short one is waited out) or after
REFUSED_IN_A_ROW refused answers in a row. One test at a time.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import io
import json
import logging
import os
import re
import time
from collections import Counter
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone, tzinfo
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from . import __version__
from . import hltv as H
from .team_logos import ACCEPT_RASTER, TeamLogos, _detail, _kind, _printable, allowed_url, sniff, svg_available

log = logging.getLogger(__name__)

MAX_TEAMS = 600            # teams whose logo is downloaded in one test
PER_TEAM = 4               # addresses tried for one team
TEAM_PAGES = 20            # HLTV team pages read for teams without an address
PAGE_GAP = 5.0             # seconds between the test's own page requests
REFUSED_IN_A_ROW = 8       # refused answers in a row that stop the test
SHORT_PAUSE = 120          # an image pause HLTV asks for that the test waits out (seconds)
DEADLINE = 45 * 60         # seconds
PROGRESS_EVERY = 60        # seconds between progress edits in Telegram
CPU_SHARE = 0.05           # the test's average share of one CPU core: a quarter of the free plan's 0.2 vCPU
MAX_CPU_WAIT = 30.0        # seconds: the longest pause after one heavy conversion
PLACEHOLDER = 3            # the same picture for this many teams looks like HLTV's stand-in
RANKINGS = (("/ranking/teams", "рейтинг HLTV"), ("/valve-ranking/teams", "рейтинг Valve"))
REFUSED = frozenset({"http_403", "http_429", "http_503", "html_page", "blocked"})     # answers that stop the test
PAGES_STOP = REFUSED | {"paused"}                       # page answers after which no more pages are asked
BY_NUMBER = "адрес по номеру команды"
RANK_MAJOR, RANK_ARCHIVE, RANK_SEEN, RANK_RANKING = 0, 1, 2, 3
MODES = {"full": "все найденные команды", "major": "Мейджор и архив"}

LABELS = {
    "ok": "загружен",
    "fail": "не загружен",
    "no_id": "нет номера команды HLTV",
    "no_url": "адрес логотипа не найден",
    "foreign": "адрес логотипа не с HLTV",
    "skipped": "не проверен",
    "http_403": "HLTV отказал в доступе (HTTP 403)",
    "http_404": "файла нет на HLTV (HTTP 404)",
    "http_429": "слишком много запросов (HTTP 429)",
    "http_503": "HLTV недоступен (HTTP 503)",
    "html_page": "вместо картинки пришла веб-страница",
    "blocked": "проверка Cloudflare вместо ответа",
    "empty_response": "пустой ответ",
    "too_large": "файл слишком большой",
    "not_image": "ответ не похож на картинку",
    "unsupported_format": "формат картинки не поддерживается",
    "svg_refused": "SVG отклонён проверкой безопасности",
    "svg_missing": "нет resvg-py: SVG нечем нарисовать",
    "damaged": "картинка повреждена или не рисуется",
    "empty": "на картинке ничего не видно",
    "redirect": "перенаправление на чужой адрес",
    "not_allowed": "адрес не разрешён",
    "paused": "бот на паузе после ошибки HLTV, запрос не отправлен",
    "network": "сеть или тайм-аут",
    "convert": "ошибка преобразования",
    "parse": "страница не распознана",
    "wrong_page": "HLTV показал страницу другой команды",
    "page_changed": "страница HLTV изменилась: данные не найдены",
    "no_teams": "на странице не найдено команд",
    "no_logo": "на странице нет логотипа",
    "missing": "у бота нет такой функции",
}


def teams_n(n: int) -> str:
    """«1 команда», «3 команды», «12 команд»."""
    from .texts import plural
    return f"{n} {plural(n, ('команда', 'команды', 'команд'))}"


def teams_of(n: int) -> str:
    """After «из» or «у»: «из 21 команды», «у 3 команд»."""
    from .texts import plural
    return f"{n} {plural(n, ('команды', 'команд', 'команд'))}"


def label(kind: str) -> str:
    if kind in LABELS:
        return LABELS[kind]
    if kind.startswith("http_"):
        return f"HLTV ответил HTTP {kind[5:]}"
    return kind


# ------------------------------------------------------------------ records
@dataclass
class Answer:
    """One request a download made: what was asked for and what came back."""
    accept: str                 # «оригинал» (SVG or PNG first) or «растр» (the second try)
    kind: str                   # format told from the bytes (team_logos.sniff), "" without a body
    error: str = ""             # the error kind of a refused answer (team_logos._kind)
    content_type: str = ""
    size: int = 0
    host: str = ""
    note: str = ""              # features of an SVG worth a look
    status: int = 0             # HTTP status of a refused answer (1.4.0 fix 7: HltvError.answer)
    headers: dict[str, str] = field(default_factory=dict)   # cf-mitigated, server, retry-after


@dataclass
class Attempt:
    url: str
    where: str                  # the page the address was found on
    kind: str                   # "ok" or the reason (team_logos._kind)
    detail: str = ""
    seconds: float = 0.0
    answers: list[Answer] = field(default_factory=list)
    width: int = 0
    height: int = 0


@dataclass
class Case:
    """One team of the test."""
    key: str
    name: str
    team_id: int | None = None
    slug: str | None = None
    rank: int = RANK_RANKING
    order: int = 0
    sources: list[str] = field(default_factory=list)
    day: list[tuple[str, str]] = field(default_factory=list)      # (address, where found)
    night: list[tuple[str, str]] = field(default_factory=list)    # night-only images
    foreign: list[str] = field(default_factory=list)              # addresses that are not https on HLTV
    notes: list[str] = field(default_factory=list)
    page: str = ""              # the team page: "" not read, "ok", "no_logo" or an error kind
    page_detail: str = ""
    own_png: bool = False
    stored: bool = False
    attempts: list[Attempt] = field(default_factory=list)
    status: str = ""            # ok, fail, no_id, no_url, foreign, skipped
    plan: list[tuple[str, str]] = field(default_factory=list)    # addresses to try, in order
    webp: bytes | None = None
    sha: str = ""
    flags: list[str] = field(default_factory=list)

    def source(self, text: str) -> None:
        if text not in self.sources:
            self.sources.append(text)

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def add(self, urls, where: str, night: bool = False) -> None:
        target = self.night if night else self.day
        for url in urls or ():
            if not isinstance(url, str) or not url.strip():
                continue
            url = url.strip()
            if not allowed_url(url):
                if url[:300] not in self.foreign and len(self.foreign) < 4:
                    self.foreign.append(url[:300])
                continue
            if all(u != url for u, _ in target) and len(target) < 8:
                target.append((url, where))

    @property
    def addresses(self) -> list[tuple[str, str]]:
        seen = {u for u, _ in self.day}
        return self.day + [(u, w) for u, w in self.night if u not in seen]

    @property
    def reason(self) -> str:
        """The main reason of a team without a logo: the answer to the first address requested."""
        if self.status == "fail":
            return next((a.kind for a in self.attempts if a.kind != "paused"), "fail")
        if self.status == "skipped" and self.attempts:
            return "paused"
        return self.status


@dataclass
class PageResult:
    label: str
    path: str
    kind: str                   # "ok" or an error kind
    teams: int = 0
    detail: str = ""
    seconds: float = 0.0


@dataclass
class Report:
    mode: str
    started: float
    finished: float = 0.0
    phase: str = "собираю команды"
    cases: list[Case] = field(default_factory=list)
    pages: list[PageResult] = field(default_factory=list)
    sources: dict[str, int] = field(default_factory=dict)
    stop_reason: str = ""
    requests: int = 0
    total: int = 0              # teams with an address to download
    done: int = 0
    ok: int = 0
    failed: int = 0
    backend: str = ""
    proxy: bool = False         # HLTV_PROXY is set (the address itself never enters the report)
    svg: bool = False
    team_pages: int = 0         # team pages read
    team_pages_left: int = 0    # teams without an address whose page was not read
    cpu: float = 0.0            # CPU seconds of the bot process during the downloads
    paced: float = 0.0          # seconds the test waited to keep its CPU share


# ------------------------------------------------------------------ the teams
class Teams:
    """The teams of the test, one entry per HLTV id (or per name while the id is unknown)."""

    def __init__(self) -> None:
        self.cases: dict[str, Case] = {}
        self.by_name: dict[str, set[str]] = {}
        self._next = 0

    def get(self, name: Any, team_id: Any = None, slug: Any = None, rank: int = RANK_RANKING) -> Case | None:
        name = str(name or "").strip()
        nk = H._norm(name)
        if H._valid_id(team_id):
            key = f"id:{team_id}"
            case = self.cases.get(key)
            if case is None:
                named = self.cases.pop(f"name:{nk}", None) if nk else None
                if named is not None:                   # seen before by its name only
                    self.by_name.get(nk, set()).discard(named.key)
                    named.key, named.team_id = key, team_id
                    case = named
                else:
                    case = Case(key, name or f"#{team_id}", team_id, order=self._next)
                    self._next += 1
                self.cases[key] = case
        else:
            if not nk or H.is_tbd(name):
                return None
            keys = self.by_name.get(nk) or set()
            key = next(iter(keys)) if len(keys) == 1 else f"name:{nk}"
            case = self.cases.get(key)
            if case is None:
                case = self.cases[key] = Case(key, name, order=self._next)
                self._next += 1
        if nk:
            self.by_name.setdefault(nk, set()).add(case.key)
        if isinstance(slug, str) and slug and not case.slug:
            case.slug = slug.lower()
        if name and (not case.name or case.name.startswith("#")):
            case.name = name
        case.rank = min(case.rank, rank)
        return case

    def ordered(self) -> list[Case]:
        return sorted(self.cases.values(), key=lambda c: (c.rank, c.order))


def add_snapshot(teams: Teams, snapshot, label_: str = "Мейджор") -> int:
    count = 0
    for stage in (getattr(snapshot, "stages", None) or {}).values():
        for team in getattr(stage, "teams", None) or ():
            case = teams.get(team.name, team.id, team.slug, RANK_MAJOR)
            if case is None:
                continue
            count += 1
            case.source(f"{label_}: {stage.title}")
            if not H._valid_id(team.id):
                case.note("в данных Мейджора нет номера команды HLTV")
            if team.logo:
                case.add([team.logo], "данные Мейджора")
            else:
                case.note("в данных Мейджора нет адреса логотипа")
    return count


def _archived_teams(rows) -> list[tuple[str, dict]]:
    """(title of the archived Major, team dict) of every archived roster, newest Major first."""
    out: list[tuple[str, dict]] = []
    for r in sorted(rows, key=lambda r: -float(r["end_at"] or r["start_at"] or r["archived_at"] or 0)):
        try:
            data = json.loads(r["snapshot"])
            stages = (data.get("stages") or {}).values()
            title = str(data.get("name") or r["major"])
            # 1.4.1 (ARC-04): a damaged snapshot of one archived Major costs only its own teams
            found = [(title, team) for stage in stages
                     for team in ((stage.get("teams") or []) if isinstance(stage, dict) else []) if isinstance(team, dict)]
        except (ValueError, TypeError, AttributeError, RecursionError):
            continue
        out += found
    return out


async def add_archive(teams: Teams, db) -> int:
    if db is None or not hasattr(db, "_q"):
        return 0
    try:
        rows = await db._q("SELECT major, start_at, end_at, archived_at, CAST(snapshot AS BLOB) AS snapshot FROM archive_majors")
    except Exception as exc:
        log.info("Проверка логотипов: архив не прочитан (%s)", type(exc).__name__)
        return 0
    count = 0
    for title, team in await asyncio.to_thread(_archived_teams, rows):
        case = teams.get(team.get("name"), team.get("id"), team.get("slug"), RANK_ARCHIVE)
        if case is None:
            continue
        count += 1
        case.source(f"архив: {title}")
        if team.get("logo"):
            case.add([team.get("logo")], f"архив {title}")
    return count


def add_directory(teams: Teams, hltv) -> int:
    """Teams the HLTV pages named since start-up (1.4.0 fix 7, HltvClient.directory)."""
    directory = getattr(hltv, "directory", None)
    if directory is None:
        return 0
    count = 0
    for entry in list((getattr(directory, "by_id", None) or {}).values()):
        case = teams.get(entry.name, entry.id, entry.slug, RANK_SEEN)
        if case is None:
            continue
        count += 1
        case.source("страницы HLTV, прочитанные ботом")
        case.add(entry.logos, "страницы HLTV")
        case.add(entry.night, "страницы HLTV", night=True)
    if hasattr(directory, "find"):
        for case in list(teams.cases.values()):         # logos the match lists showed by the name
            found = directory.find(case.name, case.team_id)
            if found is not None:
                case.add(found.logos, "страницы HLTV")
                case.add(found.night, "страницы HLTV", night=True)
    return count


# ------------------------------------------------------------------ listing pages
_LOGO_PATHS = ("/teamlogo/", "/images/team/logo", "/team/logo/")


def _team_logo_img(img, in_link: bool) -> bool:
    if H._flag(img):
        return False
    classes = {c.lower() for c in H._classes(img)}
    if classes & {"playerpicture", "player-picture", "eventlogo", "event-logo"}:
        return False
    urls = [u.lower() for u in H._img_urls(img)]
    if any(p in u for u in urls for p in _LOGO_PATHS):
        return True
    return in_link and bool(urls) and bool(classes & {"logo", "team-logo", "teamlogo"})


def _listing_name(box, link, images, slug: str) -> str:
    for img in images:
        alt = " ".join(str(img.get("alt") or img.get("title") or "").split())
        if alt and len(alt) <= 40:
            return alt
    for selector in (".name", ".teamName", ".team-name"):
        text = H._text(box.select_one(selector))
        if text and len(text) <= 40:
            return text
    text = H._text(link)
    if text and len(text) <= 40 and H._norm(text) == H._norm(slug):
        return text
    return H.unslug(slug)


def parse_team_listing(html_text: str) -> list[tuple[str, int, str, list[str], list[str]]]:
    """Teams on an HLTV listing page (the world ranking, the Valve ranking): (name, id, slug, day or
    single logo addresses, night-only ones) in page order. A team is a link to /team/<id>/<slug>; its
    logos are the team-logo images in the largest part of the page that names this team only."""
    soup = H.make_soup(html_text)
    root = soup.select_one(".contentCol") or soup.body or soup
    links = []
    for link in root.select("a[href*='/team/']"):
        m = H.TEAM_HREF_RE.search(link.get("href") or "")
        if m and H._valid_id(int(m.group(1))):
            links.append((link, int(m.group(1)), m.group(2).lower()))
    under: dict[int, set[int]] = {}                     # element -> team ids linked inside it
    chains = []
    for link, tid, _ in links:
        chain = [link]
        for parent in link.parents:
            if parent is root or parent.name in (None, "[document]", "html", "body"):
                break
            chain.append(parent)
        for el in chain:
            under.setdefault(id(el), set()).add(tid)
        chains.append(chain)
    found: dict[int, list] = {}
    for (link, tid, slug), chain in zip(links, chains):
        box = link
        for el in chain[1:]:
            if len(under[id(el)]) > 1:
                break
            box = el
        inside = {id(img) for img in link.find_all("img")}
        images = [img for img in box.select("img") if _team_logo_img(img, id(img) in inside)]
        day, night = H._logo_sets(images)
        name = _listing_name(box, link, images, slug)
        if H.is_tbd(name):
            continue
        entry = found.get(tid)
        if entry is None:
            found[tid] = [name, tid, slug, day, night]
            continue
        for target, urls in ((entry[3], day), (entry[4], night)):
            target.extend(u for u in urls if u not in target)
    return [tuple(v) for v in found.values()]


def page_kind(exc: BaseException) -> str:
    kind = _kind(exc)
    if kind == "network" and isinstance(exc, H.HltvBlocked):
        return "blocked"
    if kind == "network" and isinstance(exc, H.HltvError) and "не распознан" in str(exc):
        return "parse"
    return kind


# ------------------------------------------------------------------ downloads
_SVG_IMAGE = re.compile(r"<image\b[^>]*?\bhref\s*=\s*[\"'](?!\s*data:)", re.I)


def _svg_note(data: bytes) -> str:
    text = data[:262144].decode("utf-8", "replace").lower()
    notes = []
    if "<text" in text:
        notes.append("в SVG есть текст")
    if _SVG_IMAGE.search(text):
        notes.append("SVG ссылается на внешнюю картинку")
    if "<foreignobject" in text:
        notes.append("в SVG есть foreignObject")
    return ", ".join(notes)


def _answer(accept: str, data, error: str = "") -> Answer:
    if data is None:
        return Answer(accept, "", error)
    raw = bytes(data)
    kind = sniff(raw) if raw else "blank"
    answer = Answer(accept, kind, error, _printable(str(getattr(data, "content_type", "") or ""), 60), len(raw),
                    urlsplit(str(getattr(data, "url", "") or "")).hostname or "")
    status = getattr(data, "status", 0)
    answer.status = status if isinstance(status, int) else 0
    headers = getattr(data, "headers", None)
    if isinstance(headers, dict):
        answer.headers = {k: _printable(str(headers[k]), 40) for k in ("cf-mitigated", "server", "retry-after")
                          if headers.get(k)}
    if kind == "svg":
        answer.note = _svg_note(raw)
    return answer


class _Recorder:
    """Stands between TeamLogos._download and the HLTV client and notes every answer."""

    def __init__(self, hltv) -> None:
        self._hltv = hltv
        self.answers: list[Answer] = []
        self.requests = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._hltv, name)

    async def fetch_image(self, url, *args, **kwargs):
        self.requests += 1
        accept = "растр" if kwargs.get("accept") == ACCEPT_RASTER else "оригинал"
        try:
            data = await self._hltv.fetch_image(url, *args, **kwargs)
        except Exception as exc:
            self.answers.append(_answer(accept, getattr(exc, "answer", None), _kind(exc)))
            raise
        self.answers.append(_answer(accept, data))
        return data


def look(webp: bytes) -> list[str]:
    """Warnings about how the stored logo will look on the Mini App's white tile."""
    from PIL import Image, ImageChops
    with Image.open(io.BytesIO(webp)) as source:
        image = source.convert("RGBA")
    width, height = image.size
    visible = image.getchannel("A").point(lambda a: 255 if a >= 64 else 0)
    dark = image.convert("L").point(lambda v: 255 if v < 200 else 0)
    opaque = visible.histogram()[255]
    shown = ImageChops.multiply(visible, dark).histogram()[255]
    flags = []
    if min(width, height) < 24:
        flags.append(f"очень маленькая картинка {width}×{height}")
    if opaque < 0.004 * width * height:
        flags.append("на картинке почти ничего не видно")
    elif shown < 0.03 * opaque:
        flags.append("светлый логотип: на белой плитке почти не виден")
    return flags


def process_cpu() -> float:
    """CPU seconds of the bot and of its ended child processes: since 1.4.1 (MED-02) a logo is
    converted in a process of its own (team_logos.convert), and the pacing has to count it."""
    t = os.times()
    return t.user + t.system + t.children_user + t.children_system


# ------------------------------------------------------------------ the test
class LogoTest:
    def __init__(self, hltv, store: TeamLogos | None = None, snapshot=None, db=None, mode: str = "full",
                 clock: Callable[[], float] = time.time,
                 progress: Callable[[Report], Awaitable[None]] | None = None,
                 cpu_clock: Callable[[], float] = process_cpu) -> None:
        self.hltv = hltv
        self.store = store if store is not None else TeamLogos(None, lambda: "")
        self.snapshot = snapshot
        self.db = db
        self.mode = mode if mode in MODES else "full"
        self.clock = clock
        self.cpu_clock = cpu_clock
        self.progress = progress
        self.report = Report(self.mode, clock())
        self.teams = Teams()
        self.refused = 0
        self.page_refused = False
        self._stop = asyncio.Event()
        self._last_page = 0.0
        self._last_progress = time.monotonic()
        self._deadline = time.monotonic() + DEADLINE

    def stop(self) -> None:
        self._stop.set()

    # ---------------------------------------------------------- helpers
    async def _sleep(self, seconds: float) -> None:
        if seconds > 0:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), seconds)

    def _why_stop(self) -> str:
        if self._stop.is_set():
            return "остановлено командой /logotest stop"
        if time.monotonic() > self._deadline:
            return f"прошло {DEADLINE // 60} минут"
        if self.refused >= REFUSED_IN_A_ROW:
            return (f"HLTV отказал {self.refused} раз подряд; тест остановлен, чтобы не навлечь "
                    "блокировку на адрес сервера")
        return ""

    async def _hold(self) -> str:
        """Empty to go on, else why the test stops. Waits out a short pause HLTV asked for."""
        reason = self._why_stop()
        if reason:
            return reason
        until = getattr(self.hltv, "image_cooldown_until", None)
        if until is None:
            until = getattr(self.hltv, "cooldown_until", 0)
        wait = float(until or 0) - self.clock()
        if wait > SHORT_PAUSE:
            return f"HLTV попросил паузу для картинок на {int(wait // 60) + 1} мин"
        if wait > 0:
            await self._sleep(wait + 1)
        return self._why_stop()

    async def _tick(self, force: bool = False) -> None:
        if self.progress is None or not (force or time.monotonic() - self._last_progress >= PROGRESS_EVERY):
            return
        self._last_progress = time.monotonic()
        with suppress(Exception):
            await self.progress(self.report)

    def _count(self, exc: BaseException | None = None) -> None:
        if exc is None or page_kind(exc) != "paused":       # a pause sends nothing to HLTV
            self.report.requests += 1

    async def _page(self, path: str) -> str:
        await self._sleep(self._last_page + PAGE_GAP - time.monotonic())
        try:
            page = await self.hltv.get(path, quiet=True)
        except Exception as exc:
            self._count(exc)
            raise
        finally:
            self._last_page = time.monotonic()
        self._count()
        return page

    # ---------------------------------------------------------- steps
    async def _rankings(self) -> None:
        for path, title in RANKINGS:
            if self._why_stop():
                return
            start = time.monotonic()
            if self.page_refused:
                self.report.pages.append(PageResult(title, path, "skipped", detail="страницы HLTV уже отказали"))
                continue
            try:
                page = await self._page(path)
                found = await asyncio.to_thread(parse_team_listing, page)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                kind = page_kind(exc)
                self.page_refused = self.page_refused or kind in PAGES_STOP
                self.report.pages.append(PageResult(title, path, kind, detail=_printable(str(exc), 120),
                                                    seconds=time.monotonic() - start))
                continue
            for name, tid, slug, day, night in found:
                case = self.teams.get(name, tid, slug, RANK_RANKING)
                if case is not None:
                    case.source(title)
                    case.add(day, title)
                    case.add(night, title, night=True)
            self.report.sources[title] = len(found)
            self.report.pages.append(PageResult(title, path, "ok" if found else "no_teams", len(found),
                                                "" if found else "проверьте разбор страницы",
                                                time.monotonic() - start))

    async def _team_pages(self, cases: list[Case]) -> None:
        todo = [c for c in cases if c.team_id and not c.addresses]
        fetch = getattr(self.hltv, "fetch_team_logos", None)
        for n, case in enumerate(todo):
            if n >= TEAM_PAGES or fetch is None or self.page_refused or self._why_stop():
                self.report.team_pages_left = len(todo) - n
                if fetch is None:
                    self.report.pages.append(PageResult("страницы команд", "/team/<id>/<slug>", "missing"))
                return
            self.report.phase = f"читаю страницы команд без адреса логотипа ({n + 1} из {min(len(todo), TEAM_PAGES)})"
            await self._tick()
            await self._sleep(self._last_page + PAGE_GAP - time.monotonic())
            try:
                day, night = await fetch(case.team_id, case.slug)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                case.page, case.page_detail = page_kind(exc), _printable(str(exc), 120)
                self.page_refused = self.page_refused or case.page in PAGES_STOP
                self._count(exc)
                self.report.team_pages += case.page != "paused"
                continue
            finally:
                self._last_page = time.monotonic()
            self._count()
            self.report.team_pages += 1
            case.add(day, "страница команды")
            case.add(night, "страница команды", night=True)
            case.page = "ok" if (day or night) else "no_logo"

    def _plan(self, case: Case) -> list[tuple[str, str]]:
        """The addresses to try for a team: the store's own order (the address in the data, the others
        HLTV's pages showed), then the test's other addresses, then HLTV's address by the team number
        (the store's last resort), then night-only images."""
        labels: dict[str, str] = {}
        for url, where in case.day + case.night:
            labels.setdefault(url, where)
        data = next((u for u, w in case.day if w == "данные Мейджора" or w.startswith("архив")), None)
        static = None
        by_number = getattr(self.hltv, "static_logo_url", None)
        if case.team_id and callable(by_number):
            with suppress(Exception):
                static = by_number(case.team_id)
        static = static if allowed_url(static) else None
        store_order: list[str] = []
        addresses = getattr(self.store, "addresses", None)
        if case.team_id and callable(addresses):
            with suppress(Exception):
                store_order = [u for u in addresses(self.hltv, case.team_id, data, case.name, True) if u != static]
        order: list[str] = []
        for url in ([data] + store_order + [u for u, _ in case.day] + [static] + [u for u, _ in case.night]):
            if url and allowed_url(url) and url not in order:
                order.append(url)
        if static:
            labels.setdefault(static, BY_NUMBER)
        return [(url, labels.get(url, "страницы HLTV")) for url in order]

    def _paused(self, url: str) -> bool:
        """An address that has to wait for a pause of HLTV (fix 7: an address on www.hltv.org waits
        for the pages' pause too); nothing is requested for it."""
        check = getattr(self.hltv, "image_paused", None)
        if callable(check):
            return bool(check(url, self.clock()))
        return float(getattr(self.hltv, "cooldown_until", 0) or 0) > self.clock()

    async def _download(self, case: Case) -> None:
        for url, where in case.plan[:PER_TEAM]:
            reason = await self._hold()
            if reason:
                self.report.stop_reason = self.report.stop_reason or reason
                return
            if self._paused(url):
                case.attempts.append(Attempt(url, where, "paused", "адрес ждёт конца паузы HLTV, запрос не отправлен"))
                continue
            recorder = _Recorder(self.hltv)
            start, cpu = time.monotonic(), self.cpu_clock()
            try:
                webp, width, height = await self.store._download(recorder, url)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                kind = _kind(exc)
                case.attempts.append(Attempt(url, where, kind, _detail(getattr(exc, "data", None), exc),
                                             round(time.monotonic() - start, 2), recorder.answers))
                self.report.requests += recorder.requests
                self.refused = self.refused + 1 if kind in REFUSED else 0
                await self._pace(start, cpu)
                continue
            await self._pace(start, cpu)
            self.report.requests += recorder.requests
            self.refused = 0
            case.attempts.append(Attempt(url, where, "ok", "", round(time.monotonic() - start, 2),
                                         recorder.answers, width, height))
            case.webp, case.sha = webp, hashlib.sha256(webp).hexdigest()
            try:
                case.flags += await asyncio.to_thread(look, webp)
            except Exception as exc:                    # a warning only; the logo itself is fine
                case.flags.append(f"не удалось оценить картинку ({type(exc).__name__})")
            return

    async def _pace(self, start: float, cpu: float) -> None:
        """Wait until the CPU the last download used is spread to CPU_SHARE of a core. The process
        clock also counts the bot's own work meanwhile, so a busy bot slows the test down."""
        used = max(0.0, self.cpu_clock() - cpu)
        self.report.cpu += used
        wait = min(MAX_CPU_WAIT, used / CPU_SHARE - (time.monotonic() - start))
        if wait > 0.05:
            self.report.paced += wait
            await self._sleep(wait)

    def _finish(self, cases: list[Case]) -> None:
        for case in cases:
            if not case.status:
                if case.webp is not None:
                    case.status = "ok"
                elif any(a.kind != "paused" for a in case.attempts):
                    case.status = "fail"
                elif not case.plan:
                    case.status = "foreign" if case.foreign else "no_id" if case.team_id is None else "no_url"
                else:
                    case.status = "skipped"
            if case.status == "ok" and case.attempts and case.attempts[0].kind != "ok":
                first = case.attempts[0]
                case.flags.append(f"первый адрес не сработал ({label(first.kind)}), подошёл адрес: {case.attempts[-1].where}")
            elif case.status == "ok" and case.attempts[-1].where == BY_NUMBER:
                case.flags.append("на страницах HLTV нет адреса логотипа, подошёл адрес по номеру команды")
            if case.foreign:
                case.note("адрес не с HLTV: " + ", ".join(sorted({urlsplit(u).hostname or "?" for u in case.foreign})))
            if case.page and case.page not in ("ok",):
                case.note(f"страница команды: {label(case.page)}")
        shared = Counter(c.sha for c in cases if c.sha)
        for case in cases:
            if case.sha and shared[case.sha] >= PLACEHOLDER:
                case.flags.append(f"та же картинка у {teams_of(shared[case.sha])}: похоже на заглушку HLTV")
        self.report.cases = cases
        self.report.finished = self.clock()
        self.report.phase = "готово"

    async def run(self, events: dict[str, int] | None = None) -> Report:
        report = self.report
        report.backend = str(getattr(self.hltv, "backend", "") or "")
        report.proxy = bool(getattr(self.hltv, "proxy", None))
        report.svg = bool(getattr(self.store, "svg", svg_available()))
        cases: list[Case] | None = None
        try:
            if events:                                  # the command line: the Major's event pages
                await self._events(events)
            report.sources["Мейджор"] = add_snapshot(self.teams, self.snapshot)
            report.sources["архив"] = await add_archive(self.teams, self.db)
            report.sources["страницы HLTV, прочитанные ботом"] = add_directory(self.teams, self.hltv)
            if self.mode == "full":
                report.phase = "читаю рейтинги HLTV"
                await self._tick(force=True)
                await self._rankings()
            cases = self.teams.ordered()
            if self.mode == "major":
                cases = [c for c in cases if c.rank <= RANK_ARCHIVE]
            self._owner_and_stored(cases)
            await self._team_pages(cases)
            for case in cases:
                case.plan = self._plan(case)
            todo = [c for c in cases if c.plan]
            for case in todo[MAX_TEAMS:]:
                case.status = "skipped"
                case.note(f"сверх предела в {teams_n(MAX_TEAMS)} за одну проверку")
            todo = todo[:MAX_TEAMS]
            report.total, report.cases = len(todo), cases
            report.phase = "загружаю логотипы"
            await self._tick(force=True)
            for case in todo:
                if report.stop_reason:
                    break
                await self._download(case)
                report.done += 1 if case.attempts else 0
                report.ok += case.webp is not None
                report.failed += case.webp is None and any(a.kind != "paused" for a in case.attempts)
                await self._tick()
            report.stop_reason = report.stop_reason or self._why_stop()
        finally:
            self._finish(cases if cases is not None else self.teams.ordered())
        return report

    def _owner_and_stored(self, cases: list[Case]) -> None:
        try:
            from .logos import registry
            owner = registry()
        except Exception:
            owner = {}
        rows = getattr(self.store, "rows", None) or {}
        for case in cases:
            if case.team_id:
                case.own_png = case.team_id in owner
                case.stored = bool(rows.get(case.team_id))

    async def _events(self, events: dict[str, int]) -> None:
        """The command line has no database: the Major's teams come from its HLTV event pages."""
        from types import SimpleNamespace
        from .config import STAGE_TITLES
        from .major import Team
        stages = {}
        for key, event_id in events.items():
            title = STAGE_TITLES.get(key, key)
            start = time.monotonic()
            try:
                await self._sleep(self._last_page + PAGE_GAP - time.monotonic())
                page = await self.hltv.fetch_event(event_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._count(exc)
                self.report.pages.append(PageResult(f"major.json: {title}", f"/events/{event_id}/-", page_kind(exc),
                                                    detail=_printable(str(exc), 120), seconds=time.monotonic() - start))
                continue
            finally:
                self._last_page = time.monotonic()
            self._count()
            teams = [Team(t.name, t.id, t.slug, t.logo) for t in page.teams]
            stages[key] = SimpleNamespace(title=title, teams=teams)
            self.report.pages.append(PageResult(f"major.json: {title}", f"/events/{event_id}/-", "ok", len(teams),
                                                seconds=time.monotonic() - start))
        self.snapshot = SimpleNamespace(stages=stages)


# ------------------------------------------------------------------ texts
def _when(ts: float, tz: tzinfo) -> str:
    from . import texts
    return texts.fmt_dt(ts, tz)


def _minutes(report: Report) -> str:
    seconds = max(0, int((report.finished or time.time()) - report.started))
    return f"{seconds // 60} мин {seconds % 60} с" if seconds >= 60 else f"{seconds} с"


def _names(cases: list[Case], limit: int = 6) -> str:
    shown = ", ".join(c.name for c in cases[:limit])
    return shown + (f" и ещё {len(cases) - limit}" if len(cases) > limit else "")


def _groups(report: Report) -> list[tuple[str, list[Case]]]:
    groups: dict[str, list[Case]] = {}
    for case in report.cases:
        if case.status not in ("ok", "skipped"):
            groups.setdefault(case.reason, []).append(case)
    return sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))


FLAG_TITLES = (("светлый логотип", "светлый логотип: на белой плитке почти не виден"),
               ("на страницах HLTV нет адреса", "на страницах HLTV нет адреса логотипа, подошёл адрес по номеру команды"),
               ("та же картинка", "одна и та же картинка у нескольких команд (похоже на заглушку HLTV)"),
               ("первый адрес не сработал", "первый адрес не сработал, подошёл другой"),
               ("очень маленькая картинка", "очень маленькая картинка"),
               ("на картинке почти ничего", "на картинке почти ничего не видно"),
               ("не удалось оценить", "не удалось оценить картинку"))


def _flag_head(flag: str) -> str:
    return next((title for prefix, title in FLAG_TITLES if flag.startswith(prefix)), flag)


def _flag_groups(report: Report) -> list[tuple[str, list[Case]]]:
    groups: dict[str, list[Case]] = {}
    for case in report.cases:
        for head in dict.fromkeys(_flag_head(flag) for flag in case.flags):
            groups.setdefault(head, []).append(case)
    return sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))


def progress_text(report: Report) -> str:
    text = f"🔎 Проверка логотипов HLTV: {report.phase}."
    if report.total:
        text += (f"\nПроверено {report.done} из {teams_of(report.total)}: загружено {report.ok}, "
                 f"ошибок {report.failed}.")
    return text if report.phase.startswith("готово") else text + "\nОстановить: /logotest stop"


def summary_text(report: Report, tz: tzinfo) -> str:
    """The Telegram message (HTML) sent with the report file."""
    from . import texts
    esc = texts.esc
    by = Counter(c.status for c in report.cases)
    lines = [f"<b>Проверка логотипов HLTV</b> · {esc(_when(report.started, tz))}",
             f"Режим: {MODES[report.mode]} · {esc(_minutes(report))} · запросов к HLTV: {report.requests}",
             f"Команд: {len(report.cases)} · загружено: {by['ok']} · не загружено: {by['fail']} · "
             f"без адреса: {by['no_url'] + by['foreign']} · без номера HLTV: {by['no_id']}"
             + (f" · не проверено: {by['skipped']}" if by["skipped"] else "")]
    if report.stop_reason:
        lines.append("⚠️ Тест остановлен: " + esc(report.stop_reason))
    major = [c for c in report.cases if c.rank == RANK_MAJOR]
    if major:
        bad = [c for c in major if c.status != "ok"]
        lines.append(f"Текущий Мейджор: {len(major) - len(bad)} из {len(major)} логотипов загружаются"
                     + (" · без логотипа: " + esc(_names(bad, 8)) if bad else ""))
    groups = _groups(report)
    if groups:
        lines.append("\n<b>Причины</b>")
        lines += [f"• {esc(label(kind))}: {len(cases)} · {esc(_names(cases))}" for kind, cases in groups[:10]]
    flags = _flag_groups(report)
    if flags:
        lines.append("\n<b>Предупреждения</b>")
        lines += [f"• {esc(head)}: {len(cases)} · {esc(_names(cases, 4))}" for head, cases in flags[:6]]
    pages = [p for p in report.pages]
    if pages or report.team_pages:
        lines.append("\n<b>Страницы HLTV</b>")
        for p in pages:
            lines.append(f"• {esc(p.label)}: " + (teams_n(p.teams) if p.kind == "ok" else esc(label(p.kind))))
        if report.team_pages or report.team_pages_left:
            read = [c for c in report.cases if c.page]
            with_logo = sum(c.page == "ok" for c in read)
            lines.append(f"• страницы команд без адреса: прочитано {report.team_pages}, с логотипом {with_logo}"
                         + (f", не прочитано {report.team_pages_left}" if report.team_pages_left else ""))
    lines.append(f"\nКлиент: {esc(report.backend or '—')} · прокси: {'есть' if report.proxy else 'нет'} · "
                 f"SVG: {'есть resvg-py' if report.svg else 'нет resvg-py'} · "
                 f"процессор: {_num(report.cpu)} с, паузы ради него: {_num(report.paced / 60)} мин")
    lines.append("Подробности и миниатюры в файле отчёта, его можно переслать разработчику.")
    out, size = [], 0
    for line in lines:                                  # whole lines only: no tag is cut in half
        if size + len(line) + 1 > 3900:
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


def log_line(report: Report) -> str:
    by = Counter(c.status for c in report.cases)
    reasons = ", ".join(f"{kind}×{len(cases)}" for kind, cases in _groups(report)[:8])
    return (f"{len(report.cases)} команд, загружено {by['ok']}, не загружено {by['fail']}, без адреса "
            f"{by['no_url'] + by['foreign']}, без номера {by['no_id']}, не проверено {by['skipped']}"
            + (f"; причины: {reasons}" if reasons else "")
            + (f"; остановлен: {report.stop_reason}" if report.stop_reason else ""))


# ------------------------------------------------------------------ the HTML report
_CSS = """
:root{--bg:#f5f6f8;--card:#ffffff;--text:#1c2127;--muted:#5b6470;--line:#e2e5e9;--ok:#1d7a46;--bad:#b3261e;
--warn:#9a5b00;--chip:#eef1f4;--tile-light:#ffffff;--tile-dark:#1f2329}
@media (prefers-color-scheme: dark){:root{--bg:#121417;--card:#1a1d21;--text:#e7e9ec;--muted:#9ba4ae;--line:#2b3036;
--ok:#5bc78a;--bad:#f2786d;--warn:#e3a64b;--chip:#252a30}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1180px;margin:0 auto;padding:16px}h1{font-size:22px;margin:8px 0 4px}h2{font-size:17px;margin:28px 0 8px}
.muted{color:var(--muted)}.ok{color:var(--ok)}.bad{color:var(--bad)}.warn{color:var(--warn)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px;margin:12px 0}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:10px 12px}
.card b{display:block;font-size:22px}.note{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--warn);
border-radius:8px;padding:8px 12px;margin:8px 0}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top;text-align:left}
th{font-weight:600;color:var(--muted);font-size:12px}tr:last-child td{border-bottom:0}
.t{display:inline-block;width:52px;height:52px;border-radius:10px;border:1px solid var(--line);
background-position:center;background-repeat:no-repeat;background-size:40px 40px;margin-right:4px}
.t.w{background-color:var(--tile-light)}.t.d{background-color:var(--tile-dark)}.t.none{background:var(--chip)}
td.tiles{white-space:nowrap;width:128px}
.chip{display:inline-block;background:var(--chip);border-radius:6px;padding:1px 6px;margin:1px 2px 1px 0;font-size:12px}
code{font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;word-break:break-all}
details summary{cursor:pointer;color:var(--muted)}ul{margin:4px 0;padding-left:18px}
@media (max-width:720px){table,thead,tbody,tr,td{display:block}thead{display:none}tr{border-bottom:1px solid var(--line);
padding:6px 0}td{border:0;padding:4px 10px}td[data-label]::before{content:attr(data-label) ": ";color:var(--muted)}}
"""


def _e(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _short_url(url: str) -> str:
    parts = urlsplit(url)
    path = parts.path if len(parts.path) <= 48 else parts.path[:24] + "…" + parts.path[-20:]
    return (parts.hostname or "") + path + ("?…" if parts.query else "")


FORMATS = {"svg": "SVG", "png": "PNG", "jpeg": "JPEG", "gif": "GIF", "webp": "WebP", "avif": "AVIF",
           "bmp": "BMP", "ico": "ICO", "gzip": "gzip (SVGZ?)", "heif": "HEIF", "jxl": "JPEG XL", "tiff": "TIFF",
           "html": "веб-страница", "xml": "XML", "json": "JSON", "text": "текст", "blank": "пусто",
           "unknown": "неизвестный формат"}


def _num(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def _answer_text(a: Answer) -> str:
    """«запрос оригинала: HTTP 403, веб-страница (text/html, 5,5 КБ)»."""
    head = "запрос оригинала" if a.accept == "оригинал" else "повтор с готовой картинкой"
    what = [label(a.error) if a.error.startswith("http_") else a.error] if a.error else []
    if a.kind:
        what.append(FORMATS.get(a.kind, a.kind))
    extra = [x for x in (a.content_type, f"{_num(a.size / 1024)} КБ" if a.size else "", a.host) if x]
    extra += [f"{k}: {v}" for k, v in a.headers.items()]
    text = f"{head}: {', '.join(what) or 'нет ответа'}" + (f" ({', '.join(extra)})" if extra else "")
    return text + (f"; {a.note}" if a.note else "")


def _answers_html(attempt: Attempt) -> str:
    return "<br>".join(_e(_answer_text(a)) for a in attempt.answers)


def _row_html(case: Case, logo_class: str) -> str:
    tiles = (f'<i class="t w {logo_class}"></i><i class="t d {logo_class}"></i>' if logo_class
             else '<i class="t none"></i>')
    cls = "ok" if case.status == "ok" else "warn" if case.status == "skipped" else "bad"
    ident = f"#{case.team_id}" if case.team_id else "без номера"
    team = (f"<b>{_e(case.name)}</b> <span class='muted'>{_e(ident)}</span><br>"
            + "".join(f"<span class='chip'>{_e(s)}</span>" for s in case.sources))
    if case.own_png:
        team += "<br><span class='muted'>есть свой PNG владельца</span>"
    if case.stored:
        team += "<br><span class='muted'>в базе бота логотип уже есть</span>"
    result = f"<b class='{cls}'>{_e(label(case.reason if case.status == 'fail' else case.status))}</b>"
    if case.attempts and case.attempts[-1].kind == "ok":
        last = case.attempts[-1]
        result += f"<br><span class='muted'>{last.width}×{last.height}, {_num(last.seconds)} с</span>"
    for text in case.notes:
        result += f"<br><span class='warn'>{_e(text)}</span>"
    for text in case.flags:
        result += f"<br><span class='warn'>⚠ {_e(text)}</span>"
    tries = []
    for a in case.attempts:
        mark = "✓" if a.kind == "ok" else "✗"
        tries.append(f"<li>{mark} <code title='{_e(a.url)}'>{_e(_short_url(a.url))}</code> "
                     f"<span class='muted'>({_e(a.where)}, {_num(a.seconds)} с)</span>"
                     + ("" if a.kind == "ok" else f"<br><span class='bad'>{_e(label(a.kind))}</span>"
                        + (f" <span class='muted'>{_e(a.detail)}</span>" if a.detail else ""))
                     + (f"<br><span class='muted'>{_answers_html(a)}</span>" if a.answers else "") + "</li>")
    tried = {a.url for a in case.attempts}
    rest = [(u, w) for u, w in (case.plan or case.addresses) if u not in tried]
    extra = ""
    if rest or case.foreign:
        items = "".join(f"<li><code>{_e(u)}</code> <span class='muted'>({_e(w)})</span></li>" for u, w in rest)
        items += "".join(f"<li class='bad'><code>{_e(u)}</code> (не HLTV)</li>" for u in case.foreign)
        extra = f"<details><summary>ещё адреса: {len(rest) + len(case.foreign)}</summary><ul>{items}</ul></details>"
    addresses = (f"<ul>{''.join(tries)}</ul>" if tries else "<span class='muted'>не запрашивались</span>") + extra
    return f"<tr><td class='tiles'>{tiles}</td><td>{team}</td><td>{result}</td><td>{addresses}</td></tr>"


def report_data(report: Report) -> dict[str, Any]:
    teams = []
    for case in report.cases:
        item = asdict(case)
        item.pop("webp", None)
        item.pop("order", None)
        teams.append(item)
    return {"version": __version__, "fix": 7, "mode": report.mode, "started": int(report.started),
            "finished": int(report.finished), "stop_reason": report.stop_reason, "requests": report.requests,
            "backend": report.backend, "proxy": report.proxy, "svg": report.svg, "sources": report.sources,
            "team_pages": report.team_pages, "team_pages_left": report.team_pages_left,
            "cpu": round(report.cpu, 3), "paced": round(report.paced, 1),
            "pages": [asdict(p) for p in report.pages], "teams": teams}


def render_html(report: Report, tz: tzinfo) -> bytes:
    """The report as one HTML file: no scripts run and nothing is loaded from the network."""
    by = Counter(c.status for c in report.cases)
    order = {"fail": 0, "no_id": 1, "no_url": 2, "foreign": 3, "skipped": 5, "ok": 6}
    cases = sorted(report.cases, key=lambda c: (order.get(c.status, 4) if not (c.status == "ok" and c.flags) else 4,
                                                c.rank, c.order))
    styles, classes = [], {}
    for case in cases:
        if case.webp is not None and case.sha not in classes:
            classes[case.sha] = f"l{len(classes)}"
            data = base64.b64encode(case.webp).decode("ascii")
            styles.append(f".{classes[case.sha]}{{background-image:url(data:image/webp;base64,{data})}}")
    parts = ["<!doctype html><html lang='ru'><head><meta charset='utf-8'>",
             "<meta name='viewport' content='width=device-width,initial-scale=1'>",
             "<title>Проверка логотипов HLTV</title>",
             f"<style>{_CSS}</style><style>{''.join(styles)}</style></head><body><main>",
             "<h1>Проверка логотипов HLTV</h1>",
             f"<p class='muted'>{_e(_when(report.started, tz))} · {_e(MODES[report.mode])} · {_e(_minutes(report))} · "
             f"запросов к HLTV: {report.requests} · клиент: {_e(report.backend or '—')} · "
             f"прокси: {'есть' if report.proxy else 'нет'} · "
             f"SVG: {'есть resvg-py' if report.svg else 'нет resvg-py'} · процессор: {_num(report.cpu)} с, "
             f"паузы ради него: {_num(report.paced / 60)} мин · бот {_e(__version__)}, исправление 7</p>"]
    if report.stop_reason:
        parts.append(f"<div class='note'><b>Тест остановлен:</b> {_e(report.stop_reason)}</div>")
    cards = (("Команд", len(report.cases)), ("Загружено", by["ok"]), ("Не загружено", by["fail"]),
             ("Без адреса", by["no_url"] + by["foreign"]), ("Без номера HLTV", by["no_id"]), ("Не проверено", by["skipped"]))
    parts.append("<div class='cards'>" + "".join(f"<div class='card'><span class='muted'>{_e(k)}</span><b>{v}</b></div>"
                                                   for k, v in cards) + "</div>")
    major = [c for c in report.cases if c.rank == RANK_MAJOR]
    if major:
        bad = [c for c in major if c.status != "ok"]
        parts.append(f"<p>Текущий Мейджор: {len(major) - len(bad)} из {len(major)} логотипов загружаются"
                     + (f". Без логотипа: {_e(_names(bad, 20))}." if bad else ".") + "</p>")
    groups = _groups(report)
    if groups:
        parts.append("<h2>Причины</h2><table><thead><tr><th>Причина</th><th>Команд</th><th>Команды</th></tr></thead><tbody>")
        parts += [f"<tr><td>{_e(label(k))}</td><td data-label='Команд'>{len(v)}</td><td>{_e(_names(v, 30))}</td></tr>"
                  for k, v in groups]
        parts.append("</tbody></table>")
    flags = _flag_groups(report)
    if flags:
        parts.append("<h2>Предупреждения</h2><table><thead><tr><th>Что</th><th>Команд</th><th>Команды</th></tr></thead><tbody>")
        parts += [f"<tr><td>{_e(k)}</td><td data-label='Команд'>{len(v)}</td><td>{_e(_names(v, 30))}</td></tr>"
                  for k, v in flags]
        parts.append("</tbody></table>")
    parts.append("<h2>Страницы HLTV</h2><table><thead><tr><th>Страница</th><th>Результат</th><th>Время</th></tr></thead><tbody>")
    for p in report.pages:
        result = teams_n(p.teams) if p.kind == "ok" else label(p.kind)
        parts.append(f"<tr><td>{_e(p.label)}<br><code>{_e(p.path)}</code></td><td>{_e(result)}"
                     + (f"<br><span class='muted'>{_e(p.detail)}</span>" if p.detail else "")
                     + f"</td><td>{_num(p.seconds)} с</td></tr>")
    read = [c for c in report.cases if c.page]
    parts.append(f"<tr><td>страницы команд без адреса логотипа</td><td>прочитано {report.team_pages}, с логотипом "
                 f"{sum(c.page == 'ok' for c in read)}" + (f", не прочитано {report.team_pages_left}" if report.team_pages_left else "")
                 + "</td><td></td></tr></tbody></table>")
    sources = " · ".join(f"{_e(k)}: {v}" for k, v in report.sources.items())
    parts.append(f"<h2>Команды</h2><p class='muted'>Сначала команды с ошибками. Миниатюра — то, что бот сохранит "
                 f"(WebP до 128×128), на белой и на тёмной плитке. Найдено по источникам: {sources}</p>")
    parts.append("<table><thead><tr><th>Логотип</th><th>Команда</th><th>Результат</th><th>Адреса и ответы HLTV</th></tr></thead><tbody>")
    parts += [_row_html(c, classes.get(c.sha, "")) for c in cases]
    parts.append("</tbody></table>")
    data = json.dumps(report_data(report), ensure_ascii=False).replace("<", "\\u003c")
    parts.append(f"<script type='application/json' id='logo-test-data'>{data}</script></main></body></html>")
    return "".join(parts).encode("utf-8")


def file_name(report: Report, tz: tzinfo) -> str:
    return "logo-test-" + datetime.fromtimestamp(report.started, tz).strftime("%Y%m%d-%H%M") + ".html"


# ------------------------------------------------------------------ Telegram (/logotest)
_RUN: dict[str, Any] = {"task": None, "test": None}


def start_text(mode: str) -> str:
    duration = "несколько минут" if mode == "major" else "до 45 минут"
    return (f"🔎 Проверка логотипов HLTV запущена: {MODES.get(mode, mode)}. Ничего не сохраняется, бот работает "
            f"как обычно; запросы к HLTV идут по одному с паузой, поэтому проверка займёт {duration}. "
            "Отчёт придёт сюда файлом.\nОстановить: /logotest stop")


def running() -> LogoTest | None:
    task = _RUN.get("task")
    return _RUN.get("test") if task is not None and not task.done() else None


def request_stop() -> bool:
    test = running()
    if test is None:
        return False
    test.stop()
    return True


def start(ctx, chat_id: int, message_id: int | None, mode: str) -> LogoTest:
    """Runs the test in the background and sends the report to the admin's private chat."""
    test = LogoTest(ctx.hltv, store=ctx.team_logos, snapshot=ctx.snapshot, db=ctx.db, mode=mode)
    _RUN["test"] = test
    _RUN["task"] = asyncio.create_task(_for_admin(ctx, test, chat_id, message_id))
    return test


async def _for_admin(ctx, test: LogoTest, chat_id: int, message_id: int | None) -> None:
    from aiogram.types import BufferedInputFile

    async def progress(report: Report) -> None:
        if message_id is not None:
            await asyncio.wait_for(ctx.bot.edit_message_text(progress_text(report), chat_id=chat_id,
                                                             message_id=message_id), 10)

    test.progress = progress
    log.info("Проверка логотипов HLTV начата (%s)", MODES[test.mode])
    try:
        report = await test.run()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("Проверка логотипов прервана: %s", type(exc).__name__)
        report = test.report
        report.stop_reason = report.stop_reason or f"внутренняя ошибка ({type(exc).__name__})"
    log.info("Проверка логотипов HLTV: %s", log_line(report))
    report.phase = "готово, отчёт ниже"
    with suppress(Exception):
        await progress(report)
    try:
        body = await asyncio.to_thread(render_html, report, ctx.tz)
        await asyncio.wait_for(ctx.bot.send_message(chat_id, summary_text(report, ctx.tz)), 20)
        await asyncio.wait_for(ctx.bot.send_document(chat_id, BufferedInputFile(body, filename=file_name(report, ctx.tz)),
                                                     caption="Отчёт проверки логотипов: откройте файл в браузере."), 120)
    except Exception as exc:
        log.warning("Отчёт проверки логотипов не отправлен: %s", type(exc).__name__)


# ------------------------------------------------------------------ command line
async def _cli(argv: list[str] | None = None) -> int:
    import argparse
    from pathlib import Path
    from zoneinfo import ZoneInfo
    from .config import BASE_DIR, MajorConfig, load_dotenv

    parser = argparse.ArgumentParser(prog="python -m bot.logo_test",
                                     description="Проверка загрузки логотипов команд с HLTV (без записи в базу).")
    parser.add_argument("--major", action="store_true", help="только команды Мейджора из major.json")
    parser.add_argument("--out", help="файл отчёта (по умолчанию logo-test-<дата>.html в текущей папке)")
    args = parser.parse_args(argv)
    with suppress(Exception):
        load_dotenv()
    try:
        tz = ZoneInfo(os.getenv("TIMEZONE") or "Europe/Moscow")
    except Exception:
        tz = timezone.utc
    events: dict[str, int] = {}
    with suppress(SystemExit, Exception):
        path = Path(os.getenv("MAJOR_CONFIG") or "major.json")
        events = dict(MajorConfig.load(path if path.is_absolute() else BASE_DIR / path).hltv_events)
    client = H.HltvClient(proxy=os.getenv("HLTV_PROXY") or None, flaresolverr_url=os.getenv("FLARESOLVERR_URL") or None,
                          impersonate=os.getenv("HLTV_IMPERSONATE") or "chrome")
    test = LogoTest(client, mode="major" if args.major else "full")

    async def progress(report: Report) -> None:
        print(progress_text(report).splitlines()[0] + (f" {report.done}/{report.total}" if report.total else ""), flush=True)

    test.progress = progress
    report = await test.run(events=events)
    out = Path(args.out or file_name(report, tz))
    out.write_bytes(render_html(report, tz))
    print(re.sub(r"<[^>]+>", "", summary_text(report, tz)).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&"))
    print(f"Отчёт: {out.resolve()}")
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_cli(argv))


if __name__ == "__main__":
    raise SystemExit(main())
