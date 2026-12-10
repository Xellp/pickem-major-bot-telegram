"""HLTV.org: загрузка страниц и разбор HTML.

Официального API у HLTV нет, поэтому данные берутся со страниц сайта:
  /events/<id>/<slug>       — название, даты, список команд события
  /results?event=<id>       — сыгранные матчи события
  /matches?event=<id>       — предстоящие и live-матчи события
  /events, /events/archive  — поиск событий мажора (автоопределение)

Разметка HLTV время от времени меняется, поэтому у каждого парсера есть
запасные варианты (например, команды матча можно восстановить по адресу
матча: /matches/123/vitality-vs-mouz-<event-slug>).

Сайт защищён Cloudflare. По умолчанию запросы идут через curl_cffi,
который представляется браузером Chrome. Можно указать прокси (HLTV_PROXY)
или FlareSolverr (FLARESOLVERR_URL). Запросы редкие и с паузами.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any

from bs4 import BeautifulSoup, Tag

log = logging.getLogger(__name__)

HLTV_URL = "https://www.hltv.org"

MATCH_HREF_RE = re.compile(r"/matches/(\d+)/([a-z0-9][a-z0-9\-]*)", re.I)
EVENT_HREF_RE = re.compile(r"/events/(\d+)/([a-z0-9][a-z0-9\-]*)", re.I)
TEAM_HREF_RE = re.compile(r"/team/(\d+)/([a-z0-9][a-z0-9\-]*)", re.I)
STAGE_SLUG_RE = re.compile(r"(?:^|-)stage-(\d)(?:-|$)")

CHALLENGE_MARKERS = (
    "<title>Just a moment",
    "cf-browser-verification",
    "challenge-platform",
    "cf_chl_opt",
    "Attention Required! | Cloudflare",
    "Enable JavaScript and cookies to continue",
)

# Слова в адресе события, по которым отбрасываем квалификации и прочее
EXCLUDE_SLUG_WORDS = (
    "qualifier", "-rmr-", "closed", "regional", "last-chance", "showmatch",
    "watch-party", "viewing-party", "academy", "-open-",
)

try:  # lxml быстрее, но не обязателен
    import lxml  # noqa: F401

    _PARSER = "lxml"
except ImportError:  # pragma: no cover
    _PARSER = "html.parser"


class HltvError(Exception):
    """Ошибка загрузки/разбора HLTV."""


class HltvBlocked(HltvError):
    """HLTV (Cloudflare) не пустил запрос."""


class ImageResponse(bytes):
    """1.4.0 fix 5: the body of a logo answer, with the Content-Type HLTV gave it and the address
    that answered (after redirects). Only the log reads these two; the format comes from the bytes."""

    def __new__(cls, body: bytes, content_type: str = "", url: str = ""):
        self = super().__new__(cls, body)
        self.content_type, self.url = content_type, url
        return self


# ----------------------------------------------------------------- models
@dataclass
class TeamInfo:
    name: str
    id: int | None = None
    slug: str | None = None
    logo: str | None = None


@dataclass
class EventLink:
    id: int
    slug: str
    name: str


@dataclass
class EventPage:
    id: int
    name: str
    slug: str | None = None
    start: float | None = None
    end: float | None = None
    teams: list[TeamInfo] = field(default_factory=list)
    links: list[EventLink] = field(default_factory=list)


@dataclass
class MatchInfo:
    id: int
    team1: str = ""
    team2: str = ""
    time: float | None = None
    winner: str | None = None
    score1: int | None = None
    score2: int | None = None
    live: bool = False
    finished: bool = False
    slug: str | None = None
    order: int = 0
    logo1: str | None = None
    logo2: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MatchInfo":
        fields = cls.__dataclass_fields__
        return cls(**{k: v for k, v in data.items() if k in fields})


# ------------------------------------------------------------ team directory
def _norm(name: Any) -> str:
    """The same key as major.norm: letters and digits, lower case."""
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _valid_id(team_id: Any) -> bool:
    return type(team_id) is int and 0 < team_id < 2 ** 31


@dataclass
class DirTeam:
    id: int
    name: str
    slug: str | None = None
    logos: list[str] = field(default_factory=list)     # day or single images, in the order found
    night: list[str] = field(default_factory=list)     # night-only images (light marks for a dark page)


class TeamDirectory:
    """1.4.0 fix 7: what the HLTV pages the bot reads say about each team: its id, slug and every
    logo address. Filled from every event page, results and matches list and team page, also from
    pages a stage did not accept, and at start-up from the saved pages. The snapshot builder takes a
    team's missing id or logo address from it (major._Builder.team); the logo store tries a team's
    other addresses when one fails. In memory only; nothing here is shown or stored as is."""

    LIMIT = 4096        # teams
    PER_TEAM = 6        # addresses of each kind

    def __init__(self) -> None:
        self.by_id: dict[int, DirTeam] = {}
        self.names: dict[str, set[int]] = {}            # name key -> team ids seen with that name
        self.name_logos: dict[str, tuple[list[str], list[str]]] = {}   # name key -> logos without an id

    @classmethod
    def _merge(cls, target: list[str], urls) -> None:
        for url in urls or ():
            if isinstance(url, str) and url and url not in target and len(target) < cls.PER_TEAM:
                target.append(url)

    def note(self, name: Any, team_id: Any = None, slug: Any = None, logos=(), night=()) -> None:
        key = _norm(name)
        if _valid_id(team_id):
            entry = self.by_id.get(team_id)
            if entry is None:
                if len(self.by_id) >= self.LIMIT:
                    return
                entry = self.by_id[team_id] = DirTeam(team_id, str(name or ""))
            if name:
                entry.name = str(name)
            if isinstance(slug, str) and slug and not entry.slug:
                entry.slug = slug
            self._merge(entry.logos, logos)
            self._merge(entry.night, night)
            if key:
                self.names.setdefault(key, set()).add(team_id)
        elif key and (logos or night):
            if key not in self.name_logos and len(self.name_logos) >= self.LIMIT:
                return
            day_list, night_list = self.name_logos.setdefault(key, ([], []))
            self._merge(day_list, logos)
            self._merge(night_list, night)

    def apply(self, notes) -> None:
        for name, team_id, slug, logos, night in notes or ():
            self.note(name, team_id, slug, logos, night)

    def note_page(self, page: "EventPage | None") -> None:
        for t in (page.teams if page is not None else ()):
            self.note(t.name, t.id, t.slug, [t.logo] if t.logo else ())

    def note_matches(self, matches) -> None:
        for m in matches or ():
            for name, logo in ((m.team1, m.logo1), (m.team2, m.logo2)):
                if logo:
                    self.note(name, None, None, [logo])

    def find(self, name: Any, team_id: Any = None) -> DirTeam | None:
        """The team by its id, else by its name when exactly one id carries that name. The logos
        seen next to the name in match lists are added after the team's own."""
        key = _norm(name)
        if _valid_id(team_id):
            entry = self.by_id.get(team_id)
        else:
            ids = self.names.get(key) or set()
            entry = self.by_id.get(next(iter(ids))) if len(ids) == 1 else None
        if entry is None:
            return None
        extra = self.name_logos.get(key) if key and len(self.names.get(key) or ()) <= 1 else None
        if not extra:
            return entry
        merged = DirTeam(entry.id, entry.name, entry.slug, list(entry.logos), list(entry.night))
        self._merge(merged.logos, extra[0])
        self._merge(merged.night, extra[1])
        return merged


# ---------------------------------------------------------------- helpers
def make_soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html or "", _PARSER)


def _text(el: Tag | None) -> str:
    if el is None:
        return ""
    return " ".join(el.get_text(" ", strip=True).split())


# 1.5.1 (FA-18, Xel's A18): the moments a page of HLTV may name, 01.01.2000 to 01.01.2100.
UNIX_FIRST = 946_684_800.0
UNIX_LAST = 4_102_444_800.0


def _unix(value: Any) -> float | None:
    """A time of the page in seconds (HLTV writes milliseconds), or None. 1.5.1 (FA-18): «NaN»,
    «Infinity», «1e309» and a moment outside 2000–2100 are no time: before, they reached the
    snapshot, and formatting the time of a stage or a match for the chat raised an error."""
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(v) or v <= 0:
        return None
    moment = v / 1000.0 if v > 1e11 else v
    return moment if UNIX_FIRST <= moment < UNIX_LAST else None


def _abs_url(src: str | None) -> str | None:
    if not src:
        return None
    src = src.strip()
    if src.startswith("//"):
        return "https:" + src
    if src.startswith("/"):
        return HLTV_URL + src
    if src.startswith("http"):
        return src
    return None


# Attributes that name an image: the plain one, then the lazy-loading ones (1.4.0 fix 5), then
# (1.4.0 fix 7) Cloudflare's data-cfsrc and the srcset lists. A CSS background comes last.
_IMG_ATTRS = ("src", "data-src", "data-original", "data-lazy-src", "data-cfsrc", "data-lazy", "data-url")
_SRCSET_ATTRS = ("srcset", "data-srcset")
_STYLE_URL = re.compile(r"url\(\s*['\"]?([^'\")\s]+)['\"]?\s*\)", re.I)


def _img_urls(img: Tag | None) -> list[str]:
    """1.4.0 fix 7: every real address an image names, in order. `data:` stand-ins and
    placeholders are skipped, so a lazy-loaded logo is found whichever attribute holds it."""
    if img is None:
        return []
    raw: list[Any] = [img.get(attr) for attr in _IMG_ATTRS]
    for attr in _SRCSET_ATTRS:
        raw += [part.strip().split(" ")[0] for part in str(img.get(attr) or "").split(",")]
    raw += _STYLE_URL.findall(str(img.get("style") or ""))
    found: list[str] = []
    for value in raw:
        url = _abs_url(value) if isinstance(value, str) else None
        if url and "placeholder" not in url.lower() and url not in found:
            found.append(url)
    return found


def _logo(img: Tag | None) -> str | None:
    """1.4.0 fix 5: the first real address among src and the lazy-loading attributes, so a
    `data:` stand-in or a placeholder in src no longer hides the logo named in data-src."""
    if img is None or _night_only(img):
        return None
    urls = _img_urls(img)
    return urls[0] if urls else None


def _night_only(img: Tag) -> bool:
    return "night-only" in [c.lower() for c in _classes(img)]


def _day_logo(images) -> Tag | None:
    """v1.3.2 fix 2: HLTV ships some team logos twice, ``day-only`` for its light theme and
    ``night-only`` for the dark one; most teams have one logo for both. The Mini App draws
    every logo on a white tile, so the light-theme (or the single) image is the one to keep.
    A night-only image is a light mark for a dark page and would vanish on white."""
    for img in images:
        if not _night_only(img):
            return img
    return None


def _first_logo(images) -> str | None:
    """1.4.0 fix 7: the first address among the day (or single) images. Before, only the first
    such image was read, so one whose address could not be read hid the next one."""
    for img in images:
        url = _logo(img)
        if url:
            return url
    return None


def _logo_sets(images) -> tuple[list[str], list[str]]:
    """1.4.0 fix 7: (addresses of the day or single images, addresses of the night-only ones)."""
    day: list[str] = []
    night: list[str] = []
    for img in images:
        target = night if _night_only(img) else day
        for url in _img_urls(img):
            if url not in target:
                target.append(url)
    return day, night


def _flag(img: Tag) -> bool:
    return "flag" in [c.lower() for c in _classes(img)] or any("/flags/" in u for u in _img_urls(img))


def _box_logos(box: Tag) -> tuple[list[str], list[str]]:
    """The team logo images of a team box: those classed «logo», else every image but flags."""
    images = box.select("img.logo") or [img for img in box.select("img") if not _flag(img)]
    return _logo_sets(images)


def _classes(el: Tag) -> list[str]:
    cls = el.get("class") or []
    return cls if isinstance(cls, list) else str(cls).split()


def unslug(slug: str) -> str:
    return " ".join(part.capitalize() for part in slug.split("-") if part)


def is_tbd(name: str | None) -> bool:
    return not name or name.strip().upper() in ("TBD", "TBA", "?")


def score_contradicts(first_won: bool, score1: int | None, score2: int | None) -> bool:
    """1.5.1 (FA-05, Xel's A16): the one check of a finished result against its score, for every
    mode of the data sources: True when both scores are known and differ and the higher one is not
    the winner's. A missing or level score (a technical win, a forfeit shown as «0:0» or «1:1» with a
    winner) is no contradiction: the winner stands as named. Before, only the match of two sources
    (``match_data``) compared them, and HLTV alone could bring «HEROIC 0:2 Imperial, HEROIC won»
    into the table, the forecasts and the rating."""
    if score1 is None or score2 is None or score1 == score2:
        return False
    return (score1 > score2) != first_won


def result_conflict(info: "MatchInfo") -> bool:
    """1.5.1 (FA-05): a finished row of the results page whose winner is one of its two teams but
    not the one its score names (``score_contradicts``)."""
    if not info.finished or not info.winner:
        return False
    if info.winner == info.team1:
        return score_contradicts(True, info.score1, info.score2)
    if info.winner == info.team2:
        return score_contradicts(False, info.score1, info.score2)
    return False


def looks_like_challenge(html: str) -> bool:
    head = html[:5000]
    return any(marker in head for marker in CHALLENGE_MARKERS)


# ---------------------------------------------------------------- parsers
def parse_event_page(html: str, event_id: int, slug: str | None = None, notes: list | None = None) -> EventPage:
    """`notes` (1.4.0 fix 7) collects what the page says about each team for the team directory:
    (name, id, slug, day logo addresses, night-only logo addresses)."""
    s = make_soup(html)
    name = _text(s.select_one(".event-hub-title"))
    if not name and s.title:
        name = _text(s.title).split("|")[0].strip()
    canonical = s.select_one("link[rel=canonical]") or s.select_one("meta[property='og:url']")
    if canonical is not None:
        m = EVENT_HREF_RE.search(canonical.get("href") or canonical.get("content") or "")
        if m and int(m.group(1)) == event_id:
            slug = m.group(2).lower()
    if not name and slug:
        name = unslug(slug)

    start = end = None
    spans = s.select(".eventdate [data-unix]") or s.select("[class*=eventdate] [data-unix]")
    if spans:
        start = _unix(spans[0].get("data-unix"))
        end = _unix(spans[-1].get("data-unix"))

    teams = _parse_team_boxes(s, notes) or _parse_team_links(s, notes)
    links = [e for e in parse_event_links(soup=s) if e.id != event_id]
    return EventPage(id=event_id, name=name or f"Event {event_id}", slug=slug, start=start,
                     end=end, teams=teams, links=links)


def _parse_team_boxes(s: BeautifulSoup, notes: list | None = None) -> list[TeamInfo]:
    boxes = s.select(".teams-attending .team-box") or s.select(".team-box")
    teams: list[TeamInfo] = []
    for box in boxes:
        team_id = team_slug = None
        link = box.select_one("a[href*='/team/']")
        if link is not None:
            m = TEAM_HREF_RE.search(link.get("href") or "")
            if m:
                team_id, team_slug = int(m.group(1)), m.group(2).lower()
        name = (
            _text(box.select_one(".team-name .text"))
            or _text(box.select_one(".text"))
            or _text(box.select_one(".team-name"))
        )
        img = box.select_one("img.logo") or box.select_one("img")
        if not name and img is not None:
            name = (img.get("title") or img.get("alt") or "").strip()
        if not name and team_slug:
            name = unslug(team_slug)
        if is_tbd(name):
            continue
        day, night = _box_logos(box)
        if notes is not None:
            notes.append((name, team_id, team_slug, day, night))
        teams.append(TeamInfo(name=name, id=team_id, slug=team_slug, logo=day[0] if day else None))
    return _dedupe_teams(teams)


def _parse_team_links(s: BeautifulSoup, notes: list | None = None) -> list[TeamInfo]:
    root = s.select_one(".contentCol") or s
    teams: list[TeamInfo] = []
    for link in root.select("a[href*='/team/']"):
        m = TEAM_HREF_RE.search(link.get("href") or "")
        if not m:
            continue
        img = link.select_one("img")
        name = _text(link)
        if not name and img is not None:
            name = (img.get("title") or img.get("alt") or "").strip()
        if not name:
            name = unslug(m.group(2))
        if is_tbd(name) or len(name) > 40:
            continue
        day, night = _logo_sets([i for i in link.select("img") if not _flag(i)])
        if notes is not None:
            notes.append((name, int(m.group(1)), m.group(2).lower(), day, night))
        teams.append(TeamInfo(name=name, id=int(m.group(1)), slug=m.group(2).lower(), logo=day[0] if day else None))
    return _dedupe_teams(teams)


def _dedupe_teams(teams: list[TeamInfo]) -> list[TeamInfo]:
    seen: dict[str, TeamInfo] = {}
    result: list[TeamInfo] = []
    for t in teams:
        key = f"id:{t.id}" if t.id else re.sub(r"[^a-z0-9]", "", t.name.lower())
        if key in seen:
            if not seen[key].logo and t.logo:      # 1.4.0 fix 7: a repeat of the team may carry its logo
                seen[key].logo = t.logo
            continue
        seen[key] = t
        result.append(t)
    return result


def parse_results(html: str, notes: list | None = None) -> list[MatchInfo]:
    """Разбор /results?event=<id>. Возвращает матчи в порядке страницы (новые сверху)."""
    s = make_soup(html)
    root = s.select_one(".results-all") or s
    cons = root.select(".result-con")
    if not cons and root is not s:
        cons = s.select(".result-con")
    matches: list[MatchInfo] = []
    seen: dict[int, MatchInfo] = {}
    conflicts: set[int] = set()
    for idx, con in enumerate(cons):
        link = con if con.name == "a" else con.select_one("a[href*='/matches/']")
        m = MATCH_HREF_RE.search((link.get("href") if link is not None else "") or "")
        if not m:
            continue
        match_id = int(m.group(1))
        t1 = con.select_one(".team1 .team")
        t2 = con.select_one(".team2 .team")
        img1 = con.select_one(".team1 img")
        img2 = con.select_one(".team2 img")
        name1 = _text(t1) or ((img1.get("title") or img1.get("alt") or "") if img1 is not None else "")
        name2 = _text(t2) or ((img2.get("title") or img2.get("alt") or "") if img2 is not None else "")
        score_text = _text(con.select_one(".result-score"))
        nums = [int(x) for x in re.findall(r"\d+", score_text)]
        score1, score2 = (nums[0], nums[1]) if len(nums) >= 2 else (None, None)
        winner = None
        if t1 is not None and "team-won" in _classes(t1):
            winner = name1
        elif t2 is not None and "team-won" in _classes(t2):
            winner = name2
        elif score1 is not None and score2 is not None and score1 != score2:
            winner = name1 if score1 > score2 else name2
        ts = _unix(con.get("data-zonedgrouping-entry-unix"))
        if ts is None:
            holder = con.find_parent(attrs={"data-zonedgrouping-entry-unix": True})
            ts = _unix(holder.get("data-zonedgrouping-entry-unix")) if holder is not None else None
        info = MatchInfo(
            id=match_id, team1=name1, team2=name2, time=ts, winner=winner or None,
            score1=score1, score2=score2, finished=True, slug=m.group(2).lower(), order=idx,
            logo1=_first_logo(con.select(".team1 img")), logo2=_first_logo(con.select(".team2 img")),
        )
        if match_id in seen:
            # 1.5.1 (FA-17, Xel's A17): a repeat of the same result is dropped; two rows of one match
            # with different results are both left out (the result kept before stays, ``Updater``),
            # where before the row nearer the top of the page won.
            if _result_key(seen[match_id]) != _result_key(info):
                conflicts.add(match_id)
            continue
        seen[match_id] = info
        matches.append(info)
        if notes is not None:
            for name, side in ((name1, ".team1 img"), (name2, ".team2 img")):
                day, night = _logo_sets([i for i in con.select(side) if not _flag(i)])
                if name and (day or night):
                    notes.append((name, None, None, day, night))
    if conflicts:
        log.warning("HLTV: у матчей %s на странице результатов разные итоги: не принимаю их", sorted(conflicts))
        matches = [x for x in matches if x.id not in conflicts]
    return matches


def _result_key(m: MatchInfo) -> tuple:
    """The result of a row whatever side the page put each team on (FA-17)."""
    return (frozenset({(m.team1.casefold(), m.score1), (m.team2.casefold(), m.score2)}),
            (m.winner or "").casefold())


_TEAM_NAME_SELECTORS = (
    ".matchTeamName",
    ".match-teamname",
    ".teamName",
    ".team-name",
    "[class*='teamname' i]",
    "[class*='team-name' i]",
)


def _match_container(link: Tag, match_id: int) -> Tag:
    """Самый большой предок ссылки, в котором нет других матчей."""
    best: Tag = link
    node: Tag | None = link
    for _ in range(6):
        node = node.parent if node is not None else None
        if node is None or node.name in ("body", "html", "[document]"):
            break
        ids = set()
        for a in node.select("a[href*='/matches/']"):
            mm = MATCH_HREF_RE.search(a.get("href") or "")
            if mm:
                ids.add(int(mm.group(1)))
        if len(ids) > 1:
            break
        best = node
    return best


def _team_names_in(box: Tag) -> list[str]:
    for selector in _TEAM_NAME_SELECTORS:
        try:
            elements = box.select(selector)
        except Exception:  # pragma: no cover - старый soupsieve без флага i
            continue
        names = []
        for el in elements:
            # берём только самые вложенные элементы, чтобы не задвоить обёртки
            if el.select(selector):
                continue
            text = _text(el)
            if text:
                names.append(text)
        if len(names) >= 2:
            return names[:2]
    names = []
    for img in box.select("img"):
        cls = " ".join(_classes(img)).lower()
        if "logo" in cls and "event" not in cls:
            name = (img.get("title") or img.get("alt") or "").strip()
            if name and name not in names:
                names.append(name)
    return names[:2] if len(names) >= 2 else []


def _team_logos_in(box: Tag, names: list[str], notes: list | None = None) -> tuple[str | None, str | None]:
    """The day (or single) logo next to each team name, matched by the image's alt or title."""
    found: dict[str, tuple[list[str], list[str]]] = {}
    for img in box.select("img"):
        alt = (img.get("title") or img.get("alt") or "").strip().lower()
        if not alt or _flag(img):
            continue
        day, night = found.setdefault(alt, ([], []))
        target = night if _night_only(img) else day          # a night-only image is no day logo
        for url in _img_urls(img):
            if url not in target:
                target.append(url)
    picks = []
    for i in range(2):
        day = found.get(names[i].lower(), ([], []))[0] if len(names) > i else []
        picks.append(day[0] if day else None)
    if notes is not None:
        for name in names[:2]:
            day, night = found.get(name.lower(), ([], []))
            if day or night:
                notes.append((name, None, None, list(day), list(night)))
    return picks[0], picks[1]


def _unix_in(box: Tag) -> float | None:
    if box.has_attr("data-unix"):
        return _unix(box.get("data-unix"))
    el = box.select_one("[data-unix]")
    if el is not None:
        return _unix(el.get("data-unix"))
    node: Tag | None = box
    for _ in range(3):
        node = node.parent if node is not None else None
        if node is None:
            break
        for attr in ("data-unix", "data-zonedgrouping-entry-unix"):
            if node.has_attr(attr):
                return _unix(node.get(attr))
    return None


# Livescore divs/controls exist on scheduled match rows too. Never treat a
# class prefix/suffix containing "live" (or data-livescore-match) as status.
_LIVE_CLASSES = {"livematch", "live-match", "matchlive", "match-live",
                 "matchtimelive", "match-time-live"}
_MATCH_ROW_CLASSES = {"match", "match-wrapper", "upcomingmatch", "upcoming-match",
                      "livematch", "live-match"}
_STATUS_CLASSES = {"matchtime", "match-time", "matchstatus", "match-status",
                   "livestatus", "live-status"}
_SCHEDULE_CLOCK = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")


def _is_live(box: Tag, link: Tag | None = None) -> bool:
    """Фактический LIVE, а не общий класс livescore на будущих матчах."""
    if link is not None:
        # Не считываем соседнюю сводку/заголовок со страницы, если контейнер
        # парсера поднялся слишком высоко из-за единственного матча.
        node: Tag | None = link
        row = None
        while isinstance(node, Tag):
            classes = {c.lower() for c in _classes(node)}
            if classes & _MATCH_ROW_CLASSES or node.has_attr("data-match-id"):
                row = node
            if node is box:
                break
            node = node.parent
        if row is not None:
            box = row

    explicit_class = False
    explicit_label = False
    scheduled_clock = False
    live_state = False
    scheduled_state = False
    for node in [box, *box.find_all(True)]:
        # HLTV может держать скрытые заготовки LIVE/таймера в одной строке.
        ancestor = node
        hidden = False
        while isinstance(ancestor, Tag):
            classes = {c.lower() for c in _classes(ancestor)}
            style = str(ancestor.get("style", "")).lower().replace(" ", "")
            if (ancestor.has_attr("hidden") or str(ancestor.get("aria-hidden", "")).lower() == "true"
                    or classes & {"hidden", "d-none", "display-none"} or "display:none" in style):
                hidden = True
                break
            if ancestor is box:
                break
            ancestor = ancestor.parent
        if hidden:
            continue
        classes = {c.lower() for c in _classes(node)}
        status_node = bool(classes & (_STATUS_CLASSES | _LIVE_CLASSES))
        row_node = bool(classes & _MATCH_ROW_CLASSES) or node is box or node.has_attr("data-match-id")
        if status_node or row_node:
            states = {str(node.get(attr, "")).strip().lower()
                      for attr in ("data-match-status", "data-status", "data-livescore-status")}
            live_state |= bool(states & {"live", "in_progress", "in-progress", "ongoing"})
            scheduled_state |= bool(states & {"scheduled", "upcoming", "not_started", "not-started",
                                              "finished", "completed", "cancelled", "canceled", "postponed", "rescheduled"})
            live_attr = str(node.get("data-live", "")).strip().lower()
            live_state |= live_attr in {"1", "true", "live"}
            scheduled_state |= live_attr in {"0", "false"}
        if status_node or ("live" in classes and not node.find(True, recursive=False)):
            value = _text(node).strip()
            explicit_label |= value.upper() == "LIVE"
            scheduled_state |= value.lower() in {"postponed","rescheduled","cancelled","canceled","finished","completed"}
            if status_node and _SCHEDULE_CLOCK.fullmatch(value):
                scheduled_clock = True
        if classes & _LIVE_CLASSES or ("live" in classes and (row_node or status_node)):
            explicit_class = True
    # Явное состояние и текст времени важнее служебных CSS-классов.
    if scheduled_state:
        return False
    if live_state:
        return True
    if scheduled_clock:
        return False
    return explicit_label or explicit_class


def parse_matches(html: str, notes: list | None = None) -> list[MatchInfo]:
    """Разбор /matches?event=<id>: предстоящие и live-матчи.

    Парсер не привязан к конкретным классам: ищет ссылки на матчи
    в основной колонке и вытаскивает из их контейнера команды и время.
    """
    s = make_soup(html)
    root = s.select_one(".contentCol") or s.select_one("main") or s
    matches: list[MatchInfo] = []
    seen: set[int] = set()
    for idx, link in enumerate(root.select("a[href*='/matches/']")):
        m = MATCH_HREF_RE.search(link.get("href") or "")
        if not m:
            continue
        match_id = int(m.group(1))
        if match_id in seen:
            continue
        seen.add(match_id)
        box = _match_container(link, match_id)
        names = _team_names_in(box)
        logo1, logo2 = _team_logos_in(box, names, notes)
        matches.append(MatchInfo(
            id=match_id,
            team1=names[0] if len(names) > 0 else "",
            team2=names[1] if len(names) > 1 else "",
            time=_unix_in(box),
            live=_is_live(box, link),
            slug=m.group(2).lower(),
            order=idx,
            logo1=logo1,
            logo2=logo2,
        ))
    return matches


def parse_event_links(html: str | None = None, soup: BeautifulSoup | None = None) -> list[EventLink]:
    s = soup if soup is not None else make_soup(html or "")
    links: list[EventLink] = []
    seen: set[int] = set()
    for a in s.select("a[href*='/events/']"):
        m = EVENT_HREF_RE.search(a.get("href") or "")
        if not m:
            continue
        event_id = int(m.group(1))
        if event_id in seen:
            continue
        seen.add(event_id)
        slug = m.group(2).lower()
        name = (
            _text(a.select_one("[class*='event-name']"))
            or _text(a.select_one(".text-ellipsis"))
            or _text(a)
        )
        if not name or len(name) > 120:
            name = unslug(slug)
        links.append(EventLink(id=event_id, slug=slug, name=name))
    return links


def parse_team_page(html: str, team_id: int, notes: list | None = None) -> tuple[str, list[str], list[str]]:
    """1.4.0 fix 7: /team/<id>/<slug>: (name, day or single logo addresses, night-only ones). Used
    only for a team whose event and match pages show no logo the bot can download."""
    s = make_soup(html)
    slug = None
    canonical = s.select_one("link[rel=canonical]") or s.select_one("meta[property='og:url']")
    if canonical is not None:
        m = TEAM_HREF_RE.search(canonical.get("href") or canonical.get("content") or "")
        if m:
            if int(m.group(1)) != team_id:
                raise HltvError("HLTV: страница другой команды")
            slug = m.group(2).lower()
    name = _text(s.select_one(".profile-team-name")) or _text(s.select_one("h1"))
    images = [img for box in s.select(".profile-team-logo-container, .teamlogo-container") for img in box.select("img")]
    images = images or s.select("img.teamlogo")
    if not images:
        images = [img for img in s.select("img") if not _flag(img)
                  and any("/teamlogo/" in u for u in _img_urls(img))
                  and (not name or _norm(img.get("alt") or img.get("title")) == _norm(name))]
    day, night = _logo_sets([img for img in images if not _flag(img)])
    og = s.select_one("meta[property='og:image']")
    og_url = _abs_url(og.get("content")) if og is not None else None
    if og_url and "/teamlogo/" in og_url and og_url not in day and og_url not in night:
        day.append(og_url)
    if notes is not None:
        notes.append((name, team_id, slug, day, night))
    return name, day, night


def classify_major_events(links: list[EventLink], keywords: list[str]) -> dict[str, EventLink]:
    """Находит среди событий HLTV стадии мажора по ключевым словам в адресе.

    "...-stage-1" -> stage1, "...-stage-2" -> stage2, "...-stage-3" -> stage3,
    событие без "stage" (основное) -> playoffs (и Stage 3, если отдельного нет).
    """
    kws = [k.lower() for k in keywords if k]
    found: dict[str, EventLink] = {}
    main_candidates: list[EventLink] = []
    for e in links:
        slug = e.slug.lower()
        if kws and not all(k in slug for k in kws):
            continue
        padded = f"-{slug}-"
        if any(word in padded for word in EXCLUDE_SLUG_WORDS):
            continue
        m = STAGE_SLUG_RE.search(slug)
        if m:
            key = f"stage{m.group(1)}"
            if key in ("stage1", "stage2", "stage3") and key not in found:
                found[key] = e
        elif "playoff" in slug:
            found.setdefault("playoffs", e)
        else:
            main_candidates.append(e)
    if "playoffs" not in found and main_candidates:
        found["playoffs"] = min(main_candidates, key=lambda e: (len(e.slug), -e.id))
    return found


# ------------------------------------------------------------- logo answers
REDIRECTS = (301, 302, 303, 307, 308)
ANSWER_HEAD = 16 * 1024          # bytes of a refused logo answer kept for the log (1.4.0 fix 7)
_ANSWER_HEADERS = ("cf-mitigated", "server", "retry-after")


def _page_host(url: str) -> bool:
    """The host of HLTV's pages, the one the page pause (``cooldown_until``) is about."""
    from urllib.parse import urlsplit
    host = (urlsplit(url).hostname or "").lower()
    return host in ("hltv.org", "www.hltv.org")


def _answer_headers(headers: Any) -> dict[str, str]:
    found = {}
    for name in _ANSWER_HEADERS:
        value = headers.get(name) if headers is not None else None
        if value:
            found[name] = re.sub(r"[^\x20-\x7e]", "", str(value))[:120]
    return found


# ----------------------------------------------------------------- client
class HltvClient:
    """Загрузчик страниц HLTV с паузами между запросами."""

    def __init__(self, proxy: str | None = None, flaresolverr_url: str | None = None,
                 impersonate: str = "chrome", min_interval: float = 2.5, timeout: float = 30.0, retries: int = 3):
        self.proxy = proxy
        self.flaresolverr_url = flaresolverr_url.rstrip("/") if flaresolverr_url else None
        self.impersonate = impersonate
        self.min_interval = min_interval
        self.timeout = timeout
        self.retries = retries
        self.failures = 0
        self.cooldown_until = 0.0
        # 1.4.0 fix 7: the pause of the logo downloads. HLTV's pages (www.hltv.org) and its image
        # hosts are separate: a 403 on a page paused every logo too, so logos missing at that moment
        # were never tried. Set only by an image answer that asks for a pause (429, 503 + Retry-After).
        self.image_cooldown_until = 0.0
        self.last_attempt = 0.0
        self.last_success = 0.0
        self._validators = {}
        self._keep_validators = True
        self._answer: dict[str, str] = {}           # 1.4.0 fix 7: headers of the last logo answer
        self._parse_lock=asyncio.Lock()
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self._session: Any = None
        self.directory = TeamDirectory()        # 1.4.0 fix 7: teams as the pages name them
        try:
            import curl_cffi  # noqa: F401

            self._has_curl = True
        except ImportError:
            self._has_curl = False
            log.warning("curl_cffi не установлен — HLTV может блокировать запросы. pip install curl_cffi")

    @property
    def backend(self) -> str:
        if self.flaresolverr_url:
            return "flaresolverr"
        return "curl_cffi" if self._has_curl else "aiohttp"

    async def get(self, path_or_url: str, quiet: bool = False) -> str:
        """One HLTV page. `quiet` (1.4.0 fix 7, team pages for logos): a failure does not count
        towards the pause after errors, so a logo never holds up the data updates. A pause HLTV
        asks for itself (429, 503 with Retry-After) still applies."""
        url = path_or_url if path_or_url.startswith("http") else HLTV_URL + path_or_url
        async with self._lock:
            from .network import backoff
            if self.cooldown_until > time.time():
                raise HltvError("HLTV: пауза после сетевой ошибки")
            wait = self.min_interval - (time.monotonic() - self._last_request)
            if wait > 0:
                await asyncio.sleep(wait)
            self.last_attempt=time.time()
            self._keep_validators = not quiet       # a team page must not push an event page out of the 8 kept
            try:
                if self.flaresolverr_url:
                    html = await self._get_flaresolverr(url)
                elif self._has_curl:
                    html = await asyncio.to_thread(self._get_curl, url)
                else:
                    html = await self._get_aiohttp(url)
                if not html.strip() or looks_like_challenge(html):
                    raise HltvBlocked("HLTV: пустой ответ или проверка доступа")
            except HltvError as exc:
                if not quiet:
                    self.failures=min(self.failures+1,self.retries)
                    self.cooldown_until=max(self.cooldown_until,time.time()+backoff(self.failures,180 if isinstance(exc,HltvBlocked) else 60,3600))
                raise
            finally:
                self._last_request = time.monotonic()
            if not quiet:
                self.failures=0
                self.last_success=time.time()
            return html

    def _conditional(self,url):
        entry=self._validators.get(url)
        if not entry: return {}
        return {k:v for k,v in (("If-None-Match",entry[0]),("If-Modified-Since",entry[1])) if v}

    def _response(self,url,status,headers,html):
        from .network import retry_after
        if status==304 and url in self._validators:
            return self._validators[url][2]
        if status==429:
            self.cooldown_until=max(self.cooldown_until,time.time()+max(60,retry_after(headers.get('Retry-After'))))
        if status==503 and headers.get('Retry-After'):
            self.cooldown_until=max(self.cooldown_until,time.time()+retry_after(headers.get('Retry-After')))
        if status in (403,429,503):
            raise HltvBlocked(f"HLTV вернул HTTP {status}")
        if status!=200:
            raise HltvError(f"HLTV вернул HTTP {status}")
        if len(html)>8*1024*1024:
            raise HltvError("Ответ HLTV слишком большой")
        if self._keep_validators and (headers.get('ETag') or headers.get('Last-Modified')) and html and not looks_like_challenge(html):
            if len(self._validators)>=8 and url not in self._validators:
                self._validators.pop(next(iter(self._validators)))
            self._validators[url]=(headers.get('ETag'),headers.get('Last-Modified'),html)
        return html

    def _get_curl(self, url: str) -> str:
        from curl_cffi import requests as cffi_requests

        if self._session is None:
            self._session = cffi_requests.Session(impersonate=self.impersonate)
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        # Release v1.0 (BUG-55): the body is read in parts and the read stops past 8 MB, as with aiohttp;
        # before, curl_cffi took the whole answer into memory and only then compared its size.
        resp = None
        body = bytearray()
        try:
            resp = self._session.get(
                url,
                timeout=self.timeout,
                proxies=proxies,
                headers={"Accept-Language": "en-US,en;q=0.9", "Referer": HLTV_URL + "/", **self._conditional(url)},
                stream=True,
            )
            for part in resp.iter_content():
                body.extend(part)
                if len(body) > 8*1024*1024:
                    self._session = None         # the transfer is cut off: a new connection next time
                    raise HltvError("Ответ HLTV слишком большой")
        except HltvError:
            raise
        except Exception as exc:  # сеть/таймаут
            self._session = None
            raise HltvError("HLTV: ошибка соединения или тайм-аут") from None
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
        try:
            text = bytes(body).decode(resp.charset_encoding or "utf-8", errors="replace")
        except LookupError:                       # an unknown charset in Content-Type
            text = bytes(body).decode("utf-8", errors="replace")
        return self._response(url,resp.status_code,resp.headers,text)

    async def _get_aiohttp(self, url: str) -> str:
        import aiohttp

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        try:
            async with aiohttp.ClientSession(headers=headers, timeout=timeout, trust_env=True) as session:
                async with session.get(url, proxy=self.proxy,headers=self._conditional(url)) as resp:
                    body=bytearray()
                    async for part in resp.content.iter_chunked(65536):
                        body.extend(part)
                        if len(body)>8*1024*1024: raise HltvError("Ответ HLTV слишком большой")
                    text=body.decode("utf-8",errors="replace")
                    status=resp.status
                    response_headers=resp.headers
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise HltvError("HLTV: ошибка соединения или тайм-аут") from None
        return self._response(url,status,response_headers,text)

    async def _get_flaresolverr(self, url: str) -> str:
        import json

        import aiohttp

        payload: dict[str, Any] = {"cmd": "request.get", "url": url, "maxTimeout": int(self.timeout*1000)}
        if self.proxy:
            payload["proxy"] = {"url": self.proxy}
        timeout = aiohttp.ClientTimeout(total=self.timeout+5)
        # Release v1.0 (BUG-55): FlareSolverr's answer is read in parts up to 16 MB (the page, escaped in
        # JSON, with cookies and headers) and the page itself is held to 8 MB like on the other paths;
        # before, the whole answer was read into memory and the page had no limit at all.
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(self.flaresolverr_url + "/v1", json=payload) as resp:
                    raw = bytearray()
                    async for part in resp.content.iter_chunked(65536):
                        raw.extend(part)
                        if len(raw) > 16*1024*1024:
                            raise HltvError("Ответ HLTV слишком большой (через FlareSolverr)")
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise HltvError("FlareSolverr недоступен или вернул неверный ответ") from None
        if not isinstance(data,dict) or data.get("status") != "ok":
            raise HltvBlocked("FlareSolverr не смог подтвердить ответ HLTV")
        solution = data.get("solution") or {}
        status = int(solution.get("status") or 200)
        if status >= 400:
            raise HltvError(f"HLTV вернул HTTP {status} (через FlareSolverr) для {url}")
        html = solution.get("response") or ""
        if not isinstance(html, str):
            raise HltvError("FlareSolverr недоступен или вернул неверный ответ")
        if len(html) > 8*1024*1024:
            raise HltvError("Ответ HLTV слишком большой (через FlareSolverr)")
        return html

    # ------------------------------------------------------------ team logos
    async def fetch_image(self, url: str, limit: int | None = None, accept: str | None = None) -> bytes:
        """1.4.0 fix 3: one team logo from an HLTV host (team_logos.allowed_url), at most `limit`
        bytes. A redirect is followed (at most twice) only to another allowed HLTV address. It
        waits the same pause between requests as the pages and is not sent while HLTV pauses
        after an error. A failed logo does not pause the pages: the logo store retries it on its
        own schedule. FlareSolverr only returns text, so logos go through curl_cffi (or aiohttp)
        directly.

        1.4.0 fix 5: the answer is not judged by its Content-Type any more (team_logos.to_webp
        tells the format from the bytes); the body comes back as ``ImageResponse`` with the
        Content-Type and the address that answered, for the log. `accept` is the Accept header
        (team_logos.ACCEPT by default: the original SVG or PNG, never AVIF).

        1.4.0 fix 7: a logo on HLTV's image hosts no longer waits for the pause of the pages
        (``cooldown_until``, set by a 403 on www.hltv.org), only for ``image_cooldown_until``; a logo
        on www.hltv.org waits for both. A refused answer raises HltvError with ``answer``: an
        ImageResponse with the first 16 KB of the body, its ``status`` and a few ``headers``
        (cf-mitigated, server, retry-after), so the log says what HLTV sent instead of the logo."""
        from urllib.parse import urljoin
        from .network import retry_after
        from .team_logos import ACCEPT, MAX_DOWNLOAD, allowed_url
        limit = limit or MAX_DOWNLOAD
        accept = accept or ACCEPT
        if not allowed_url(url):
            raise HltvError("HLTV: адрес логотипа не разрешён")
        for hop in range(3):
            async with self._lock:
                if self.image_paused(url):
                    raise HltvError("HLTV: пауза после сетевой ошибки")
                wait = self.min_interval - (time.monotonic() - self._last_request)
                if wait > 0:
                    await asyncio.sleep(wait)
                self._answer = {}
                try:
                    if self._has_curl:
                        answer = await asyncio.to_thread(self._image_curl, url, limit, accept)
                    else:
                        answer = await self._image_aiohttp(url, limit, accept)
                finally:
                    self._last_request = time.monotonic()
                headers = self._answer                  # a few headers of this answer (set under the lock)
            status, kind, body, location = answer
            if status in (301, 302, 303, 307, 308) and location and hop < 2:
                url = urljoin(url, location)
                if not allowed_url(url):
                    raise HltvError("HLTV: логотип перенаправлен на другой адрес")
                continue
            break
        if status != 200:
            wait_for = headers.get("retry-after")
            if status == 429:
                self.image_cooldown_until = max(self.image_cooldown_until, time.time() + max(60, retry_after(wait_for)))
            elif status == 503 and wait_for:
                self.image_cooldown_until = max(self.image_cooldown_until, time.time() + retry_after(wait_for))
            error = HltvError(f"HLTV: логотип недоступен (HTTP {status})")
            error.answer = ImageResponse(bytes(body[:ANSWER_HEAD]), kind, url)
            error.answer.status, error.answer.headers = status, headers
            raise error
        return ImageResponse(body, kind, url)

    def image_paused(self, url: str | None = None, now: float | None = None) -> bool:
        """1.4.0 fix 7: True while a logo at `url` must wait: the image pause, and for an address
        on www.hltv.org also the pause of the pages. Without an address: the image pause alone."""
        now = time.time() if now is None else now
        if self.image_cooldown_until > now:
            return True
        return bool(url) and _page_host(url) and self.cooldown_until > now

    @staticmethod
    def static_logo_url(team_id: Any) -> str | None:
        """1.4.0 fix 7: HLTV's own address of a team's logo by its number (it leads to the image
        host). The logo store tries it last, when no address from the pages gives a logo."""
        return f"{HLTV_URL}/img/static/team/logo/{team_id}" if _valid_id(team_id) else None

    def _image_headers(self, accept: str | None) -> dict[str, str]:
        from .team_logos import ACCEPT
        return {"Accept": accept or ACCEPT, "Referer": HLTV_URL + "/"}

    def _image_curl(self, url: str, limit: int, accept: str | None = None) -> tuple[int, str, bytes, str]:
        from curl_cffi import requests as cffi_requests

        if self._session is None:
            self._session = cffi_requests.Session(impersonate=self.impersonate)
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        try:
            resp = self._session.get(url, timeout=self.timeout, proxies=proxies, stream=True,
                                     allow_redirects=False, headers=self._image_headers(accept))
        except Exception:
            self._session = None
            raise HltvError("HLTV: ошибка соединения или тайм-аут") from None
        try:
            length = resp.headers.get("Content-Length") or ""
            if resp.status_code == 200 and length.isdigit() and int(length) > limit:
                raise HltvError("HLTV: логотип слишком большой")
            body = bytearray()
            if resp.status_code == 200:
                for chunk in resp.iter_content():
                    body.extend(chunk)
                    if len(body) > limit:
                        raise HltvError("HLTV: логотип слишком большой")
            elif resp.status_code not in REDIRECTS:
                for chunk in resp.iter_content():           # 1.4.0 fix 7: the head of the refusal, for the log
                    body.extend(chunk)
                    if len(body) >= ANSWER_HEAD:
                        break
            kind = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            self._answer = _answer_headers(resp.headers)
            return resp.status_code, kind, bytes(body[:limit]), resp.headers.get("Location") or ""
        except HltvError:
            raise
        except Exception:
            raise HltvError("HLTV: ошибка соединения или тайм-аут") from None
        finally:
            resp.close()

    async def _image_aiohttp(self, url: str, limit: int, accept: str | None = None) -> tuple[int, str, bytes, str]:
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=self.timeout)
        headers = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
                   **self._image_headers(accept)}
        try:
            async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
                async with session.get(url, proxy=self.proxy, allow_redirects=False, headers=headers) as resp:
                    body = bytearray()
                    if resp.status == 200:
                        async for part in resp.content.iter_chunked(65536):
                            body.extend(part)
                            if len(body) > limit:
                                raise HltvError("HLTV: логотип слишком большой")
                    elif resp.status not in REDIRECTS:
                        body.extend(await resp.content.read(ANSWER_HEAD))
                    kind = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    self._answer = _answer_headers(resp.headers)
                    return resp.status, kind, bytes(body), resp.headers.get("Location") or ""
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise HltvError("HLTV: ошибка соединения или тайм-аут") from None

    # ------------------------------------------------------------ high level
    async def _parse(self,path,parser,selector,*args,**kwargs):
        async with self._parse_lock:
            html=await self.get(path)
            def parse():
                soup=make_soup(html)
                if not soup.select_one(selector):
                    raise HltvError("HLTV: неизвестная структура страницы")
                if parser is parse_event_page:
                    canonical=soup.select_one("link[rel=canonical]") or soup.select_one("meta[property='og:url']")
                    if canonical:
                        m=EVENT_HREF_RE.search(canonical.get("href") or canonical.get("content") or "")
                        if m and int(m.group(1))!=args[0]: raise HltvError("HLTV: другое событие")
                value=parser(html,*args,**kwargs)
                if parser is parse_results and soup.select_one(".result-con") and not value:
                    raise HltvError("HLTV: результаты не распознаны")
                return value
            try: return await asyncio.to_thread(parse)
            except HltvError:
                self.cooldown_until=max(self.cooldown_until,time.time()+300)
                raise
    async def fetch_event(self,event_id:int)->EventPage:
        notes:list=[]
        page=await self._parse(f"/events/{event_id}/-",parse_event_page,
                               ".event-hub-title, .eventdate, .teams-attending",event_id,notes=notes)
        self.directory.apply(notes)
        if not page.start and not page.teams:
            raise HltvError("HLTV: событие без подтверждённых дат и команд")
        return page

    async def fetch_results(self,event_id:int)->list[MatchInfo]:
        notes:list=[]
        found=await self._parse(f"/results?event={event_id}",parse_results,".results-all, .result-con",notes=notes)
        self.directory.apply(notes)
        return found

    async def fetch_matches(self,event_id:int)->list[MatchInfo]:
        notes:list=[]
        found=await self._parse(f"/matches?event={event_id}",parse_matches,
                                ".matches, .upcomingMatchesSection, .liveMatchesSection, .match-wrapper, .match",notes=notes)
        self.directory.apply(notes)
        return found

    async def fetch_team_logos(self, team_id: int, slug: str | None = None) -> tuple[list[str], list[str]]:
        """1.4.0 fix 7: the logo addresses on the team's own page, /team/<id>/<slug>: (day or single,
        night-only). Asked only by the logo store, for a team whose event and match pages give no
        logo it can download; at most one page per data update. Quiet: a failure does not pause the
        data updates (see get)."""
        if not _valid_id(team_id):
            raise HltvError("HLTV: нет номера команды")
        safe = slug if isinstance(slug, str) and re.fullmatch(r"[a-z0-9][a-z0-9\-]{0,80}", slug, re.I) else "-"
        html = await self.get(f"/team/{team_id}/{safe}", quiet=True)
        notes: list = []
        name, day, night = await asyncio.to_thread(parse_team_page, html, team_id, notes)
        self.directory.apply(notes)
        return day, night

    async def fetch_major_event_links(self)->list[EventLink]:
        return await self._parse("/events?eventType=MAJOR",parse_event_links,".events, .event, a[href*='/events/']")

    async def fetch_event_links(self)->list[EventLink]:
        links=[]
        for path in ("/events","/events/archive"):
            links.extend(await self._parse(path,parse_event_links,".events, .event, a[href*='/events/']"))
        return links
