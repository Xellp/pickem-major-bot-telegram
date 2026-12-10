"""Синхронизация Pick'em с игрой (CS2) через Steam Web API — ICSGOTournaments_730.

Как это устроено:
  • владелец бота получает Steam Web API key (https://steamcommunity.com/dev/apikey)
    и пишет его в .env → STEAM_API_KEY;
  • каждый игрок создаёт на странице поддержки Steam код
    «Управление прогнозами на <мажор>» и отправляет его боту вместе со ссылкой
    на свой профиль (/steam в личке или вкладка Steam в Mini App);
  • бот читает прогнозы игрока (GetTournamentPredictions) и записывает новые
    (UploadTournamentPredictions) — они появляются в игре, и наоборот.

Ограничение Valve: как только начинается первый матч стадии, прогнозы на неё
закрываются — изменить их нельзя ни в игре, ни через API (HTTP 410). Читать
можно всегда, поэтому пики прошлых стадий бот подтягивает из игры.

Документация Valve:
https://developer.valvesoftware.com/wiki/Counter-Strike:_Global_Offensive_PickEm_Fantasy_Management
"""
from __future__ import annotations

import asyncio
import weakref
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterable

from .config import STAGE_KEYS, STAGE_TITLES
from .major import UPCOMING, MajorSnapshot, StageData, norm
from .scoring import CAT_03, CAT_30, CAT_ADV, SWISS_CATS, SWISS_SLOTS, PickError, validate
from .queue_store import WAIT_CODE, WAIT_EXPIRED_TEXT, WAIT_TEXT  # 1.4.0 fix 9: one copy of the texts
from .queue_store import explicit as queue_explicit

if TYPE_CHECKING:  # pragma: no cover
    from .context import AppContext

log = logging.getLogger(__name__)

API_URL = "https://api.steampowered.com"
HELP_URL = "https://help.steampowered.com/ru/wizard/HelpWithGameIssue/?appid=730&issueid=128"
APIKEY_URL = "https://steamcommunity.com/dev/apikey"
STEAMID64_BASE = 76561197960265728
# Release v1.0 hotfix (Xel 2026-12-08): the player is asked for a link to the Steam profile, never for a SteamID,
# and the linked account is shown with a link to its profile. The texts of errors name the two forms of the link
# without «https://»: redact() cuts every address of an error down to its host before the Mini App shows it.
PROFILE_URL = "https://steamcommunity.com/profiles/{}/"
PROFILE_FORMS = "steamcommunity.com/id/… или steamcommunity.com/profiles/…"
PROFILE_ASK_TEXT = "Пришлите ссылку на свой профиль Steam: " + PROFILE_FORMS
PROFILE_NOT_FOUND_TEXT = "Не нашёл профиль Steam по этой ссылке — проверьте её"
# What may follow the id or the name in a link: the end, a space, the rest of the address (/ ? #) or the
# punctuation of the sentence around it. A letter or a digit of any script right after it still makes the link
# unreadable (Release v1.0, BUG-60).
_LINK_END = r"(?=$|[\s/?#.,;:!)\]}>»\"'”])"
_PROFILE_RE = re.compile(r"steamcommunity\.com/profiles/([0-9]+)" + _LINK_END, re.I)
_VANITY_RE = re.compile(r"steamcommunity\.com/id/([A-Za-z0-9_\-]+)" + _LINK_END, re.I)
# The quick invite of Steam's «Add a friend» (s.team/p/<code>/<token>, opened as steamcommunity.com/user/<code>/…):
# <code> is the 32-bit account id in hex, written with the letters b c d f g h j k m n p q r t v w for 0–f.
_INVITE_RE = re.compile(r"(?:(?<![A-Za-z0-9.\-])s\.team/p|steamcommunity\.com/user)/"
                        r"([bcdfghjkmnpqrtvw]{1,8}(?:-[bcdfghjkmnpqrtvw]{1,8})?)" + _LINK_END, re.I)
_INVITE_DIGITS = str.maketrans("bcdfghjkmnpqrtvw", "0123456789abcdef")
_LINK_RE = re.compile(r"steamcommunity\.com/|(?<![A-Za-z0-9.\-])s\.team/p/", re.I)
CODE_RE = re.compile(r"(?<![A-Z0-9/_-])([A-Z0-9]+-[A-Z0-9]+-[A-Z0-9]+)(?![A-Z0-9/_-])", re.I)
EVENT_PROBE = range(45, 19, -1)   # где искать id события Valve (новые — сначала)
LAYOUT_TTL = 600
# 1.4.0 fix 9: Valve can open a stage in the game hours before its Web API (sites and
# bots such as HLTV and this bot). A push then waits for Steam instead of giving up.
WAIT_CONFLICT_TEXT = ("Не совпадает с игрой: пока Steam не принимал прогнозы от ботов, в игре поставили другие "
                      "· выберите, какие оставить")
WAIT_DELAY = 180          # a waiting push looks at the stage again every 3 minutes
OPEN_CHECK_AGE = 120      # and the layout it looks at is at most 2 minutes old
# 1.4.0 fix 11: a push that first looks at the game later than this after the save in the bot
# (Steam did not answer, the bot was restarted, a long queue) replaces picks it finds there
# only if the bot itself left them in the game; otherwise the player is asked.
PUSH_FRESH = 120
LATE_CONFLICT_TEXT = ("Не совпадает с игрой: бот не смог отправить прогноз сразу, а в игре стоят другие "
                      "· выберите, какие оставить")
# 1.4.1 STM-01: no late local forecast for the stage (Database.get_ontime_versions has no row).
NO_LATE = object()
LATE_OFFICIAL_TEXT = "В зачёт взят прогноз из игры, сделанный до закрытия · ваш поздний прогноз в боте сохранён"
# Release v1.0 (BUG-137): see import_locked.
LOCKED_TEXT = "Владелец бота закрыл приём прогнозов на эту стадию · прогноз из игры пока не взят"
# Release v1.0 (Xel 2026-12-04): a forecast of the bot that differs from the game's is never replaced once
# Steam is closed for the stage; the bot's counts, and the stage says so (see SteamSync._sync_stage_once).
MISMATCH_TEXT = "Не совпадает с игрой · в зачёт идёт прогноз из бота"
MISMATCH_CLOSED_TEXT = MISMATCH_TEXT + ", после закрытия стадии он не меняется"


def import_locked(stage: StageData, now: float | None = None) -> bool:
    """Release v1.0 (BUG-137): the owner's manual lock of intake (/lock, intake LOCKED) stops the import from
    the game as well while the stage is officially open, the window in which the lock is what refuses a
    forecast in the bot: the import saved an on-time forecast that the Mini App refuses. After the official
    close the lock changes nothing for any channel, and the import of what Valve took before its own close
    stays as in the automatic mode (the final import of the stage)."""
    from .intake import LOCKED, official_open
    return getattr(stage, "intake", None) == LOCKED and official_open(stage, now)

ERRORS = {
    400: "Steam: параметры не совпали с сеткой события (обновите данные и попробуйте ещё раз)",
    403: "Steam: неверный код или ссылка на профиль — создайте код заново и привяжите ещё раз",
    404: "Steam: не найден предмет-«фишка» команды для этого прогноза",
    405: "Steam: такой стадии нет в Pick'em этого мажора",
    409: "Steam: приём прогнозов для ботов на эту стадию ещё не открыт · отправлю сам, когда откроют",
    410: "Steam: стадия уже началась — в игре пики больше не меняются",
    412: "Steam: прогноз противоречит соседним (сетка плей-офф) — проверьте ЧФ и ПФ",
    429: "Steam: слишком много запросов, попробуйте через пару минут",
    500: "Steam: временная ошибка сервера, попробуйте позже",
    503: "Steam: сервис перегружен или код много раз был неверным — попробуйте позже",
    504: "Steam: сервер не ответил вовремя — проверьте пики через минуту",
}

# Статусы синхронизации стадии (для интерфейса)
SYNCED = "synced"          # в боте и в игре одинаково
PUSHED = "pushed"          # отправлено в игру
PULLED = "pulled"          # взято из игры
CONFLICT = "conflict"      # отличаются, нужен выбор пользователя
KEPT = "kept"              # стадия закрыта, в боте остались свои пики
PENDING = "pending"        # отправим, когда Valve откроет приём
EMPTY = "empty"            # пиков нет нигде
GAME_EMPTY = "game_empty"  # в игре пиков нет (стадия закрыта)
NOT_OPEN = "not_open"      # стадия ещё не началась
ERROR = "error"
UNMAPPED = "unmapped"      # не удалось сопоставить стадию/команды

STATUS_TEXT = {
    SYNCED: "✅ совпадает с игрой",
    PUSHED: "⬆️ отправлено в игру",
    PULLED: "⬇️ взято из игры",
    CONFLICT: "⚠️ не совпадает с игрой · выберите до закрытия стадии, какой прогноз оставить, иначе в зачёт пойдёт прогноз из бота",
    KEPT: "🔒 не совпадает с игрой · в зачёт идёт прогноз из бота",
    PENDING: "⏳ отправлю, когда Steam откроет приём для ботов",
    EMPTY: "— пиков нет",
    GAME_EMPTY: "— в игре пиков нет",
    NOT_OPEN: "— стадия ещё не открыта",
    ERROR: "❌ ошибка",
    UNMAPPED: "❔ не удалось сопоставить со Steam",
}


class SteamError(Exception):
    def __init__(self, message: str, status: int | None = None, retry_after: float = 0):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.from_api=False


def _int(value: Any) -> int | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------ user input
def extract_code(text: str) -> str | None:
    match = CODE_RE.search(text or "")
    return match.group(1).upper() if match else None


def looks_like_profile_link(text: str | None) -> bool:
    """Release v1.0 hotfix (Xel 2026-12-08): the text holds a link to a Steam profile (any case of the address,
    the quick invite included); the chat takes such a message as the player's answer."""
    return bool(_LINK_RE.search(text or ""))


def profile_url(steamid: Any) -> str | None:
    """Release v1.0 hotfix (Xel 2026-12-08): the link to the profile of a SteamID64 (17 ASCII digits), else None."""
    value = str(steamid) if isinstance(steamid, (str, int)) and not isinstance(steamid, bool) else ""
    return PROFILE_URL.format(value) if re.fullmatch(r"[0-9]{17}", value) else None


def _steamid(digits: str) -> str:
    """Release v1.0 hotfix (audit R01, 2026-12-09): a SteamID without its leading zeros. «076561198000000001» is the
    number of «76561198000000001»; kept as another string it passed the rule «one Steam account, one player of the
    bot» (BUG-109), which compares the stored strings. Only zeros go, every other digit stays for Steam to check."""
    return digits.lstrip("0") or "0"


def _invite_account(code: str) -> int | None:
    """The account id written in a quick-invite code (see _INVITE_RE), None when it cannot be one."""
    digits = code.replace("-", "").lower().translate(_INVITE_DIGITS)
    if not 0 < len(digits) <= 8:
        return None
    account = int(digits, 16)
    return account if 0 < account <= 0xFFFFFFFF else None


def parse_steam_input(text: str) -> tuple[str | None, str | None]:
    """SteamID64 или vanity-имя из ссылки/текста. Возвращает (steamid, vanity)."""
    text = (text or "").strip()
    if not text:
        return None, None
    # Release v1.0 (BUG-60): ASCII digits only ([0-9]): «²» passed isdigit() and int() then failed, and
    # \d also takes the digits of other scripts.
    # Release v1.0 hotfix (Xel 2026-12-08): players are asked for a link to the profile, so a link is read as people
    # paste it: the address in any case (a phone capitalises the first letter), a dot, comma or bracket of the
    # sentence right after it, and the quick invite of «Add a friend». A SteamID, a friend code and a bare custom
    # name are still read, they are just no longer asked for.
    m = _PROFILE_RE.search(text)
    if m:
        return _steamid(m.group(1)), None
    m = _VANITY_RE.search(text)
    if m:
        return None, m.group(1)
    m = _INVITE_RE.search(text)
    if m:
        account = _invite_account(m.group(1))
        return (str(STEAMID64_BASE + account), None) if account else (None, None)
    m = re.fullmatch(r"\[?U:1:([0-9]+)\]?", text, re.I)
    if m:
        digits=m.group(1).lstrip("0") or "0"
        if len(digits)<=10: return str(STEAMID64_BASE+int(digits)),None
        carry=STEAMID64_BASE
        result=[]
        for digit in reversed(digits):
            carry,rem=divmod(carry+int(digit),10)
            result.append(str(rem))
        return (str(carry) if carry else "")+"".join(reversed(result)),None
    if text.isascii() and text.isdigit():
        significant = text.lstrip("0")
        # Only parse a possible 32-bit account ID; SteamID stays a string, including long values.
        if 0 < len(significant) <= 10 and 0 < int(significant) <= 0xFFFFFFFF:
            return str(STEAMID64_BASE + int(significant)), None
        return _steamid(text), None  # Steam проверит ID; не обрезаем цифры. Audit R01: only leading zeros go.
    if re.fullmatch(r"[A-Za-z0-9_\-]{2,32}", text):
        return None, text
    return None, None


# ---------------------------------------------------------------- layout
@dataclass
class VGroup:
    groupid: int
    name: str
    teams: list[int] = field(default_factory=list)
    order: int = 0
    is_open: bool | None = None
    kind: str = ""
    sectionid: int = 0
    # В новых мажорах все 10 слотов Swiss находятся в одной группе.
    slots: tuple[int, ...] = ()


@dataclass
class VSection:
    sectionid: int
    name: str
    groups: list[VGroup] = field(default_factory=list)
    order: int = 0
    kind: str = ""  # swiss | playoffs | other

    def group(self, kind: str) -> VGroup | None:
        return next((g for g in self.groups if g.kind == kind), None)

    def team_ids(self) -> set[int]:
        return {t for g in self.groups for t in g.teams}


@dataclass
class VLayout:
    event: int
    name: str
    sections: list[VSection] = field(default_factory=list)
    teams: dict[int, str] = field(default_factory=dict)   # pickid -> название в Steam
    codes: dict[int, str] = field(default_factory=dict)   # pickid -> короткий код (logo)


def _swiss_kind(name: str) -> str | None:
    n = name.lower()
    if re.search(r"(?<!\d)3\s*[-:–]\s*0(?!\d)", n) or "undefeated" in n or "без поражений" in n:
        return CAT_30
    if re.search(r"(?<!\d)0\s*[-:–]\s*3(?!\d)", n) or "winless" in n or "без побед" in n:
        return CAT_03
    if "advanc" in n or re.search(r"3\s*[-:–]\s*[12]", n) or "qualif" in n or "проход" in n:
        return CAT_ADV
    return None


def _po_kind(name: str) -> str | None:
    n = name.lower()
    if "quarter" in n or "четверть" in n:
        return "qf"
    if "semi" in n or "полуфинал" in n:
        return "sf"
    if "final" in n or "финал" in n:
        return "final"
    return None


def classify_layout(layout: VLayout, overrides: dict[int, str] | None = None) -> None:
    overrides = overrides or {}
    for section in layout.sections:
        name = section.name.lower()
        named_po = any(w in name for w in ("playoff", "champion", "плей", "bracket"))
        sizes = [len(g.teams) for g in section.groups]
        if named_po or (len(section.groups) == 7 and all(s <= 4 for s in sizes)):
            section.kind = "playoffs"
            fallback = ["qf"] * 4 + ["sf"] * 2 + ["final"]
            for i, g in enumerate(sorted(section.groups, key=lambda x: x.order)):
                g.kind = overrides.get(g.groupid) or _po_kind(g.name) or (fallback[i] if i < len(fallback) else "")
        elif len(section.groups) == 1 and (
            len(section.groups[0].slots) == 10
            or (layout.event == 27 and section.sectionid in (111, 112, 113)
                and section.groups[0].groupid == section.sectionid + 170)
        ):
            section.kind = "swiss"
            section.groups[0].kind = "swiss_slots"
        elif len(section.groups) == 3:
            section.kind = "swiss"
            for g in section.groups:
                g.kind = overrides.get(g.groupid) or _swiss_kind(g.name) or ""
            known = {g.kind for g in section.groups if g.kind}
            unknown = [g for g in section.groups if not g.kind]
            missing = [k for k in SWISS_CATS if k not in known]
            if len(unknown) == 1 and len(missing) == 1:
                unknown[0].kind = missing[0]
        else:
            section.kind = "other"


def parse_layout(data: Any, overrides: dict[int, str] | None = None) -> VLayout:
    root = data.get("result", data) if isinstance(data, dict) else {}
    teams: dict[int, str] = {}
    codes: dict[int, str] = {}

    def remember(item: Any) -> int | None:
        if not isinstance(item, dict):
            return _int(item)
        pid = _int(item.get("pickid", item.get("teamid", item.get("id"))))
        if pid is None:
            return None
        name = item.get("name") or item.get("team")
        if name and pid not in teams:
            teams[pid] = str(name)
        if item.get("logo") and pid not in codes:
            codes[pid] = str(item.get("logo"))
        return pid

    for item in root.get("teams") or []:
        remember(item)
    sections: list[VSection] = []
    for si, s in enumerate(root.get("sections") or []):
        if not isinstance(s, dict):
            continue
        groups: list[VGroup] = []
        for gi, g in enumerate(s.get("groups") or []):
            if not isinstance(g, dict) or _int(g.get("groupid")) is None:
                continue
            gteams = [pid for pid in (remember(t) for t in g.get("teams") or []) if pid is not None]
            allowed = g.get("picks_allowed")
            slots = tuple(sorted({i for pick in (g.get("picks") or [])
                                  if isinstance(pick, dict) and (i := _int(pick.get("index"))) is not None}))
            groups.append(VGroup(groupid=_int(g.get("groupid")) or 0, name=str(g.get("name") or ""),
                                 teams=gteams, order=gi, is_open=None if allowed is None else str(allowed).lower() not in ("0", "false", "no", ""),
                                 sectionid=_int(s.get("sectionid")) or 0, slots=slots))
        sections.append(VSection(sectionid=_int(s.get("sectionid")) or 0, name=str(s.get("name") or ""),
                                 groups=groups, order=si))
    for pid, code in codes.items():
        teams.setdefault(pid, code)
    layout = VLayout(event=_int(root.get("event")) or 0, name=str(root.get("name") or ""),
                     sections=sections, teams=teams, codes=codes)
    classify_layout(layout, overrides)
    _merge_playoff_sections(layout)
    return layout


def _merge_playoff_sections(layout: VLayout) -> None:
    """Если плей-офф разбит на разделы по раундам (ЧФ / ПФ / финал) — собираем в один."""
    if any(s.kind == "playoffs" for s in layout.sections):
        return
    parts = [s for s in layout.sections if s.kind == "other" and s.groups
             and all(_po_kind(g.name) for g in s.groups)]
    groups = [g for s in parts for g in s.groups]
    kinds = [_po_kind(g.name) for g in groups]
    if kinds.count("qf") != 4 or kinds.count("sf") != 2 or kinds.count("final") != 1:
        return
    merged = VSection(sectionid=parts[0].sectionid, name="Playoffs", kind="playoffs", order=parts[0].order)
    for i, g in enumerate(sorted(groups, key=lambda x: (["qf", "sf", "final"].index(_po_kind(x.name) or "qf"),
                                                        parts.index(next(s for s in parts if x in s.groups)),
                                                        x.order))):
        g.kind = _po_kind(g.name) or ""
        g.order = i
        merged.groups.append(g)
    layout.sections = [s for s in layout.sections if s not in parts] + [merged]


def parse_predictions(data: Any) -> dict[tuple[int, int], int]:
    """{(groupid, index): pickid}"""
    root = data.get("result", data) if isinstance(data, dict) else {}
    picks = root.get("picks") or root.get("predictions") or []
    result: dict[tuple[int, int], int] = {}
    counters: dict[int, int] = {}
    for p in picks:
        if not isinstance(p, dict):
            continue
        gid = _int(p.get("groupid"))
        pid = _int(p.get("pick", p.get("pickid")))
        if gid is None or pid is None:
            continue
        index = _int(p.get("index"))
        if index is None:
            index = counters.get(gid, 0)
        counters[gid] = max(counters.get(gid, 0), index + 1)
        if pid: result[(gid, index)] = pid
    return result


def checked_predictions(data):
    """A valid explicit empty list is not a transport/parser error."""
    root=data.get("result",data) if isinstance(data,dict) else None
    if not isinstance(root,dict) or root.get("error"):
        raise SteamError("Steam вернул неподтверждённый ответ прогнозов")
    rows=root.get("picks",root.get("predictions"))
    if not isinstance(rows,list):
        raise SteamError("Steam: структура прогноза не распознана")
    for row in rows:
        if (not isinstance(row,dict) or _int(row.get("groupid")) is None
                or _int(row.get("pick",row.get("pickid"))) is None):
            raise SteamError("Steam: повреждённые слоты прогноза")
    # Release v1.0 (BUG-32): two different values for one slot make the whole answer doubtful (parse_predictions
    # kept the last one): it is refused like a damaged one. The same value twice changes nothing. Slots are
    # numbered as parse_predictions numbers them (a row without an index takes the group's next one).
    seen,counters={},{}
    for row in rows:
        gid,pick,index=_int(row.get("groupid")),_int(row.get("pick",row.get("pickid"))),_int(row.get("index"))
        if index is None: index=counters.get(gid,0)
        counters[gid]=max(counters.get(gid,0),index+1)
        if seen.setdefault((gid,index),pick)!=pick:
            raise SteamError("Steam: повреждённые слоты прогноза")
    return parse_predictions(data)


def parse_items(data: Any) -> dict[str, str]:
    """{pickid: itemid} — «фишки» команд для прогнозов (строки: itemid бывает больше 2^53)."""
    root = data.get("result", data) if isinstance(data, dict) else {}
    result: dict[str, str] = {}
    for item in root.get("items") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "team").lower()
        if kind != "team":
            continue
        team = _int(item.get("teamid", item.get("pickid")))
        itemid = _int(item.get("itemid"))
        if team is not None and itemid is not None:
            result.setdefault(str(team), str(itemid))
    return result


# --------------------------------------------------------- team matching
STOPWORDS = {"team", "esports", "esport", "gaming", "clan", "club", "gg", "the", "e", "sports", "org"}
ALIAS_GROUPS = [
    {"navi", "natusvincere"}, {"vp", "virtuspro"}, {"nip", "ninjasinpyjamas", "ninjas"},
    {"betboom", "betboomteam", "bb", "bbteam"}, {"gosh", "bcgame"}, {"mibr", "madeinbrazil"},
    {"col", "complexity"}, {"c9", "cloud9"}, {"ef", "eternalfire"}, {"lvg", "lynnvision"},
    {"100t", "100thieves"}, {"tyloo", "tyl"}, {"mongolz", "themongolz"}, {"pain", "paingaming"},
    {"fut", "futesports"}, {"ic", "innercircle"}, {"pv", "parivision", "pvision"}, {"3dmax", "3dm"},
    {"1win", "theone", "one"},
]


def name_keys(name: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9]+", (name or "").lower())
    full = "".join(tokens)
    stripped = "".join(t for t in tokens if t not in STOPWORDS) or full
    keys = {k for k in (full, stripped) if k}
    for group in ALIAS_GROUPS:
        if keys & group:
            keys |= group
    return keys


def match_teams(valve: dict[int, str], codes: dict[int, str], ours: Iterable[str],
                aliases: dict[str, str] | None = None,
                groups: Iterable[tuple[set[int], set[str]]] = ()) -> dict[int, str]:
    """Сопоставляет команды Steam (pickid) с нашими названиями (HLTV)."""
    ours = list(dict.fromkeys(ours))
    result: dict[int, str] = {}
    used: set[str] = set()
    alias_norm = {norm(k): v for k, v in (aliases or {}).items()}
    our_by_norm = {norm(o): o for o in ours}
    our_keys = {o: name_keys(o) for o in ours}

    def take(pid: int, name: str) -> None:
        result[pid] = name
        used.add(name)

    # 1) явные алиасы из major.json и точное совпадение
    # Release v1.0 (BUG-108): one of our teams is one Steam team. A team that two Steam teams claim here
    # (two aliases, an alias and the same name, the same name twice) is contested: steps 1–3 take neither,
    # and only step 4 settles it, inside a stage group. Before, both were taken: an import read either as
    # the team, and a push sent the last one.
    claims: dict[int, str] = {}
    for pid, vname in valve.items():
        target = alias_norm.get(norm(vname))
        if target and norm(target) in our_by_norm:
            claims[pid] = our_by_norm[norm(target)]
        elif norm(vname) in our_by_norm:
            claims[pid] = our_by_norm[norm(vname)]
    named = list(claims.values())
    contested = {name for name in named if named.count(name) > 1}
    for pid, name in claims.items():
        if name not in contested:
            take(pid, name)
    # 2) по ключам (без "Team", "Esports", с известными сокращениями)
    for pid, vname in valve.items():
        if pid in result or claims.get(pid) in contested:
            continue
        keys = name_keys(vname) | ({codes[pid].lower()} if codes.get(pid) else set())
        found = [o for o in ours if o not in used and o not in contested and keys & our_keys[o]]
        if len(found) == 1:
            take(pid, found[0])
    # 3) одно название содержит другое
    for pid, vname in valve.items():
        if pid in result or claims.get(pid) in contested:
            continue
        vkeys = {k for k in name_keys(vname) if len(k) >= 3}
        found = [o for o in ours if o not in used and o not in contested
                 and any(a in b or b in a for a in vkeys for b in our_keys[o] if len(b) >= 3)]
        if len(found) == 1:
            take(pid, found[0])
    # 4) в группе/стадии осталась ровно одна несопоставленная команда с каждой стороны
    for valve_ids, our_names in groups:
        left_valve = [p for p in valve_ids if p not in result]
        left_ours = [o for o in our_names if o not in used]
        if len(left_valve) == 1 and len(left_ours) == 1:
            take(left_valve[0], left_ours[0])
    return result


def assign_sections(layout: VLayout, snapshot: MajorSnapshot, mapping: dict[int, str]) -> dict[str, VSection]:
    """Какой раздел Pick'em Steam соответствует нашей стадии."""
    result: dict[str, VSection] = {}
    swiss = sorted([s for s in layout.sections if s.kind == "swiss"], key=lambda s: (s.order, s.sectionid))
    playoffs = [s for s in layout.sections if s.kind == "playoffs"]
    roman = {"i": 1, "ii": 2, "iii": 3}
    for section in swiss:
        n = section.name.lower()
        m = re.search(r"stage\s*(\d)", n) or re.search(r"стади[яи]\s*(\d)", n) or re.search(r"stage\s+(i{1,3})\b", n)
        if m:
            num = roman.get(m.group(1), None) or _int(m.group(1))
            key = f"stage{num}"
            if key in ("stage1", "stage2", "stage3") and key not in result:
                result[key] = section
    for section in swiss:
        if section in result.values():
            continue
        names = {mapping[p] for p in section.team_ids() if p in mapping}
        best, best_overlap = None, 0
        for key in ("stage1", "stage2", "stage3"):
            stage = snapshot.stages.get(key)
            if key in result or stage is None:
                continue
            overlap = len(names & set(stage.team_names()))
            if overlap > best_overlap:
                best, best_overlap = key, overlap
        if best and best_overlap >= 10:
            result[best] = section
    free = [s for s in swiss if s not in result.values()]
    for key in ("stage1", "stage2", "stage3"):
        if key not in result and free and len(swiss) == 3:
            result[key] = free.pop(0)
    if playoffs:
        result["playoffs"] = playoffs[-1]
    return result


# ------------------------------------------------------------- conversion
@dataclass
class UploadPick:
    sectionid: int
    groupid: int
    index: int
    pickid: int


def _ids(mapping: dict[int, str]) -> dict[str, int]:
    return {name: pid for pid, name in mapping.items()}


def playoff_structure(section: VSection) -> tuple[list[VGroup], list[VGroup], VGroup | None, list[tuple[int, int]]]:
    groups = sorted(section.groups, key=lambda g: g.order)
    qf = [g for g in groups if g.kind == "qf"]
    sf = [g for g in groups if g.kind == "sf"]
    final = next((g for g in groups if g.kind == "final"), None)
    feeds: list[tuple[int, int]] = []
    used: set[int] = set()
    for s in sf:
        pair = None
        if len(s.teams) >= 4:
            inside = [i for i, q in enumerate(qf) if q.teams and set(q.teams) <= set(s.teams) and i not in used]
            if len(inside) == 2:
                pair = (inside[0], inside[1])
        if pair is None:
            free = [i for i in range(len(qf)) if i not in used]
            pair = (free[0], free[1]) if len(free) >= 2 else (0, 1)
        used.update(pair)
        feeds.append(pair)
    return qf, sf, final, feeds


def valve_bracket(section: VSection, mapping: dict[int, str]) -> list[list[str]] | None:
    """Сетка плей-офф из Steam: пары ЧФ в порядке «ЧФ1+ЧФ2 → ПФ1, ЧФ3+ЧФ4 → ПФ2»."""
    qf, sf, _final, feeds = playoff_structure(section)
    if len(qf) != 4 or len(sf) != 2:
        return None
    order = list(feeds[0]) + list(feeds[1])
    if sorted(order) != [0, 1, 2, 3]:
        return None
    bracket = []
    for i in order:
        names = [mapping.get(p) for p in qf[i].teams]
        if len(names) != 2 or not all(names):
            return None
        bracket.append([str(n) for n in names])
    return bracket


def swiss_slots(section: VSection) -> dict[str, list[tuple[VGroup, int]]]:
    """Карта категорий в реальные groupid/index, а не три фиктивные группы."""
    if len(section.groups) == 1 and section.groups[0].kind == "swiss_slots":
        group = section.groups[0]
        slots = group.slots or tuple(range(10))
        if slots != tuple(range(10)):
            raise SteamError(f"Неизвестная нумерация слотов Steam: {slots}")
        return {CAT_30: [(group, i) for i in (0, 1)],
                CAT_ADV: [(group, i) for i in range(2, 8)],
                CAT_03: [(group, i) for i in (8, 9)]}
    result = {}
    for cat in SWISS_CATS:
        group = section.group(cat)
        if group is None:
            raise SteamError("Не удалось определить слоты 3-0 / проход / 0-3 в Pick'em Steam")
        result[cat] = [(group, i) for i in range(SWISS_SLOTS[cat])]
    return result


def section_state(section: VSection, predictions: dict[tuple[int, int], int]) -> list[list[int]]:
    """The stage's slots as Steam holds them now, in a stable form that survives JSON."""
    gids = {g.groupid for g in section.groups}
    return [[g, i, p] for (g, i), p in sorted(predictions.items()) if g in gids]


def align_swiss(section: VSection, uploads: list[UploadPick],
                current: dict[tuple[int, int], int]) -> list[UploadPick]:
    """1.4.0 fix 9: a team the game already has in the right category keeps its slot.

    The bot lists a category's teams in its own order; the game may hold the same teams
    in other slots of that category. Moving them would only add uploads and clashes."""
    slots = swiss_slots(section)
    by_slot = {(u.groupid, u.index): u for u in uploads}
    result: list[UploadPick] = []
    for cat in SWISS_CATS:
        keys = [(g.groupid, i) for g, i in slots[cat]]
        wanted = [by_slot[k] for k in keys]
        want = {u.pickid for u in wanted}
        kept: dict[tuple[int, int], int] = {}
        for k in keys:
            pid = current.get(k)
            if pid in want and pid not in kept.values():
                kept[k] = pid
        rest = iter([u.pickid for u in wanted if u.pickid not in kept.values()])
        for k, u in zip(keys, wanted):
            result.append(UploadPick(u.sectionid, u.groupid, u.index, kept[k] if k in kept else next(rest)))
    return result


def order_uploads(targets: list[UploadPick], current: dict[tuple[int, int], int],
                  spares: Iterable[int], allowed: dict[int, set[int]] | None = None) -> list[UploadPick]:
    """1.4.0 fix 9: single-slot uploads that never put a team into a second slot.

    Steam keeps one slot per team in a stage. When the game already holds picks, a team
    moves only after its old slot has received its new team. Teams that swap places
    (a closed cycle) go through a spare team that is not picked at all.

    ``allowed``: the teams of each group (groupid → pickids). Release v1.0 (BUG-116): a spare goes
    only into a slot of a group that has it; before, any team of the section could, which in a
    section of several groups with different teams put a team into a group without it."""
    keys = {(t.groupid, t.index) for t in targets}
    state = {k: p for k, p in current.items() if k in keys}
    todo = sorted((t for t in targets if state.get((t.groupid, t.index)) != t.pickid),
                  key=lambda t: (t.groupid, t.index))
    spares = list(spares)
    plan: list[UploadPick] = []
    for _ in range(4 * len(todo) + 4):
        if not todo:
            return plan
        present = set(state.values())
        ready = next((t for t in todo if t.pickid not in present), None)
        if ready is not None:
            plan.append(ready)
            state[(ready.groupid, ready.index)] = ready.pickid
            todo.remove(ready)
            continue
        first, spare = next(((t, p) for t in todo for p in spares if p not in present
                             and (not (allowed or {}).get(t.groupid) or p in allowed[t.groupid])), (None, None))
        if spare is None:
            break
        plan.append(UploadPick(first.sectionid, first.groupid, first.index, spare))
        state[(first.groupid, first.index)] = spare
    raise SteamError("Steam: не удалось переставить команды в игре без повтора · поставьте прогноз в игре вручную")


def import_problem(stage: StageData, section: VSection, predictions: dict[tuple[int, int], int],
                   mapping: dict[int, str]) -> str | None:
    """Отличаем отсутствие пиков от ошибок структуры, состава и неполного ответа."""
    if stage.kind != "swiss":
        return "Steam вернул прогнозы, но сетка плей-офф не сопоставилась" if any(
            g == group.groupid for g, _ in predictions for group in section.groups) else None
    slots = swiss_slots(section)
    expected = [(g.groupid, i) for cat in SWISS_CATS for g, i in slots[cat]]
    found = [predictions[k] for k in expected if k in predictions]
    if not found:
        if any(g == group.groupid for g, _ in predictions for group in section.groups):
            return "Steam вернул слоты с неизвестными индексами"
        return None
    if len(found) != len(expected):
        return f"Steam вернул {len(found)} из {len(expected)} прогнозов (неполный пик)"
    unknown = sorted(set(found) - mapping.keys())
    if unknown:
        return "Steam вернул 10 прогнозов, но не сопоставлены команды (pickid: " + ", ".join(map(str, unknown)) + ")"
    return "Steam вернул прогнозы, но в ответе есть дубликаты или неверные слоты"


def bot_to_valve(stage: StageData, picks: dict[str, Any], section: VSection,
                 mapping: dict[int, str]) -> list[UploadPick]:
    ids = _ids(mapping)

    def pid(name: str) -> int:
        value = ids.get(name)
        if value is None:
            raise SteamError(f"Команда «{name}» не найдена в Pick'em Steam (сопоставьте в major.json → steam.aliases)")
        return value

    uploads: list[UploadPick] = []
    if stage.kind == "swiss":
        try:
            picks = validate(stage, picks)
        except PickError as exc:
            raise SteamError(f"Отправка остановлена: {exc}. Сохранённый прогноз Steam можно просмотреть.") from exc
        for cat, slots in swiss_slots(section).items():
            teams = picks.get(cat) or []
            if len(teams) != len(slots):
                raise SteamError("Пик неполный")
            for (g, i), t in zip(slots, teams):
                pickid = pid(t)
                if g.teams and pickid not in g.teams:
                    raise SteamError(f"Отправка остановлена: команда «{t}» отсутствует в группе Steam")
                uploads.append(UploadPick(g.sectionid or section.sectionid, g.groupid, i, pickid))
        return uploads
    qf, sf, final, feeds = playoff_structure(section)
    if len(qf) != 4 or len(sf) != 2 or final is None:
        raise SteamError("Сетка плей-офф в Steam ещё не готова")
    bracket = stage.bracket
    for i, pair in enumerate(bracket):
        group = next((g for g in qf if {mapping.get(p) for p in g.teams} == set(pair)), None)
        if group is None:
            raise SteamError("Пары четвертьфиналов в боте и в игре не совпадают")
        uploads.append(UploadPick(group.sectionid or section.sectionid, group.groupid, 0, pid(picks["qf"][i])))
    for s_index, group in enumerate(sf):
        a, b = feeds[s_index]
        feeders = set(qf[a].teams) | set(qf[b].teams)
        chosen = [t for t in picks.get("sf", []) if ids.get(t) in feeders]
        if len(chosen) != 1:
            raise SteamError("Полуфиналы в боте и в игре составлены по-разному — выберите финалистов заново")
        uploads.append(UploadPick(group.sectionid or section.sectionid, group.groupid, 0, pid(chosen[0])))
    uploads.append(UploadPick(final.sectionid or section.sectionid, final.groupid, 0, pid(picks["final"])))
    return uploads


def valve_to_bot(stage: StageData, section: VSection, predictions: dict[tuple[int, int], int],
                 mapping: dict[int, str], steam_names: dict[int, str] | None = None) -> dict[str, Any] | None:
    """Читаем сохранённые прогнозы Steam независимо от состава HLTV.

    Для Swiss сохраняем исходные категории и порядок слотов. Имена уже
    сопоставленных команд берём из HLTV для подсчёта очков, для прочих —
    из сетки Steam. Проверка состава нужна только при НОВОМ прогнозе.
    """
    if stage.kind == "swiss":
        result: dict[str, Any] = {}
        known = {**(steam_names or {}), **mapping}
        used: set[int] = set()
        used_names: set[str] = set()
        for cat, slots in swiss_slots(section).items():
            names = []
            for group, i in slots:
                pickid = predictions.get((group.groupid, i))
                name = known.get(pickid) if pickid is not None else None
                if not name or pickid in used or norm(name) in used_names:
                    return None  # неполный/повреждённый ответ, ничего не стираем
                if group.teams and pickid not in group.teams:
                    return None  # Release v1.0 (BUG-50): a team that is not in the stage's group
                used.add(pickid)
                used_names.add(norm(name))
                names.append(name)
            result[cat] = names
        return result
    qf, sf, final, _feeds = playoff_structure(section)
    if len(qf) != 4 or len(sf) != 2 or final is None or len(stage.bracket) != 4:
        return None

    def picked(group: VGroup) -> str | None:
        value = predictions.get((group.groupid, 0))
        # Release v1.0 (BUG-50): a team that is not in the group of this slot. 1.5.4 playoff fix (Xel
        # 2026-12-09): only a quarterfinal is held to its group. Valve lists the two teams of a matchup and a
        # team not known yet as pickid 0, so a semifinal and the final list [0, 0] until they are set (later
        # the teams that reached them, not the player's pick). Before, every semifinal and final pick was
        # refused, no playoff forecast of the game could be read, and each sync ended «Стадия или прогноз не
        # сопоставлены». Their picks follow the bracket: the slots below and validate() (a semifinal winner
        # from its two quarterfinals, the champion one of the finalists).
        if value is not None and group.kind == "qf" and group.teams and value not in group.teams:
            return None
        return mapping.get(value) if value is not None else None

    qf_by_pair = {frozenset(mapping.get(p) for p in g.teams): picked(g) for g in qf}
    qf_picks = [qf_by_pair.get(frozenset(pair)) for pair in stage.bracket]
    sf_teams = [picked(g) for g in sf]
    if None in qf_picks or None in sf_teams or picked(final) is None:
        return None
    sf_picks: list[str | None] = [None, None]
    for team in sf_teams:
        slot = 0 if team in qf_picks[0:2] else (1 if team in qf_picks[2:4] else None)
        if slot is None or sf_picks[slot] is not None:
            return None
        sf_picks[slot] = team
    result = {"qf": qf_picks, "sf": sf_picks, "final": picked(final)}
    try:
        return validate(stage, result)
    except PickError:
        return None


def same_picks(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    if not a or not b:
        return False
    if "qf" in a or "qf" in b:
        return a.get("qf") == b.get("qf") and sorted(a.get("sf") or []) == sorted(b.get("sf") or []) \
            and a.get("final") == b.get("final")
    return all(sorted(a.get(c) or []) == sorted(b.get(c) or []) for c in SWISS_CATS)


def upload_form(event: int, steamid: str, code: str, picks: list[UploadPick], items: dict[str, str]) -> dict[str, str]:
    form = {"event": str(event), "steamid": str(steamid), "steamidkey": code}
    for i, p in enumerate(picks):
        sfx = "" if i == 0 else str(i)
        form[f"sectionid{sfx}"] = str(p.sectionid)
        form[f"groupid{sfx}"] = str(p.groupid)
        form[f"index{sfx}"] = str(p.index)
        form[f"pickid{sfx}"] = str(p.pickid)
        form[f"itemid{sfx}"] = str(items.get(str(p.pickid), "0"))
    return form


# -------------------------------------------------------------- http api
class SteamApi:
    def __init__(self, key: str, timeout: float = 20.0, interval: float = 2.0):
        self.key = key
        self.timeout = timeout
        self._sem = asyncio.Semaphore(1)
        self.interval=interval
        self.last_request=0.0
        self.cooldown_until=0.0
        self.cooldown_callback=None
        self.auth_failed=False

    async def _call(self, iface_method: str, http: str = "GET", params: dict[str, Any] | None = None,
                    data: dict[str, str] | None = None, guard=None) -> dict[str, Any]:
        import aiohttp

        url = f"{API_URL}/{iface_method}/"
        query = {"key": self.key, **(params or {})}
        code = (data or {}).get("steamidkey") or query.get("steamidkey")
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        async with self._sem:
            from .network import retry_after
            if self.auth_failed: raise SteamError("Steam отклонил STEAM_API_KEY",401)
            if self.cooldown_until > time.time():
                raise SteamError(ERRORS[429],429,self.cooldown_until-time.time())
            await asyncio.sleep(max(0,self.interval-(time.monotonic()-self.last_request)))
            if guard: await guard()
            self.last_request=time.monotonic()
            try:
                async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
                    async with session.request(http, url, params=query, data=data, allow_redirects=False) as resp:
                        body = bytearray()
                        async for part in resp.content.iter_chunked(65536):
                            body.extend(part)
                            if len(body) > 4 * 1024 * 1024:
                                raise SteamError("Ответ Steam слишком большой")
                        text = body.decode("utf-8", errors="replace")
                        status = resp.status
                        if status == 429:
                            # Release v1.0 (BUG-101): retry_after is at most RETRY_AFTER_CAP (one hour).
                            self.cooldown_until = time.time()+max(60,retry_after(resp.headers.get('Retry-After')))
                            if self.cooldown_callback: await self.cooldown_callback(self.cooldown_until)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                raise SteamError("Steam недоступен: ошибка соединения или тайм-аут",408) from None
        if status != 200:
            # Release v1.0 (BUG-100): a 403 turns all of Steam off only from the tournament methods, which
            # take nothing but the owner's key. A 403 of a profile or vanity lookup (ISteamUser) fails
            # that request alone; before, it switched Steam off until a restart.
            if status == 401 or (status == 403 and "steamidkey" not in (data or params or {})
                                 and not iface_method.startswith("ISteamUser/")):
                self.auth_failed=True
                raise SteamError("Steam отклонил STEAM_API_KEY — проверьте ключ в .env", status)
            if status == 403 and iface_method.startswith("ISteamUser/"):
                raise SteamError(f"Steam вернул HTTP {status}", status)
            exc=SteamError(ERRORS.get(status, f"Steam вернул HTTP {status}"), status,max(0,self.cooldown_until-time.time()))
            exc.from_api=True
            raise exc
        # Never parse a response that echoes private credentials. A short code is
        # checked as an exact JSON value, not an arbitrary common substring.
        if any(secret and (json.dumps(secret) in text or (len(secret)>=16 and secret in text)) for secret in (self.key, code)):
            raise SteamError("Steam вернул небезопасный ответ")
        try:
            value = json.loads(text) if text.strip() else {}
            if not isinstance(value, dict): raise ValueError()
            return value
        except ValueError as exc:
            raise SteamError("Steam вернул некорректный ответ") from None

    async def layout(self, event: int) -> dict[str, Any]:
        return await self._call("ICSGOTournaments_730/GetTournamentLayout/v1", params={"event": event})

    async def predictions(self, event: int, steamid: str, code: str) -> dict[str, Any]:
        return await self._call("ICSGOTournaments_730/GetTournamentPredictions/v1",
                                params={"event": event, "steamid": steamid, "steamidkey": code})

    async def items(self, event: int, steamid: str, code: str) -> dict[str, Any]:
        return await self._call("ICSGOTournaments_730/GetTournamentItems/v1",
                                params={"event": event, "steamid": steamid, "steamidkey": code})

    async def upload(self, form: dict[str, str], guard=None) -> dict[str, Any]:
        return await self._call("ICSGOTournaments_730/UploadTournamentPredictions/v1", http="POST", data=form,guard=guard)

    async def resolve_vanity(self, name: str) -> str | None:
        data = await self._call("ISteamUser/ResolveVanityURL/v1", params={"vanityurl": name})
        response = data.get("response") or {}
        return str(response["steamid"]) if response.get("success") == 1 and response.get("steamid") else None

    async def persona(self, steamid: str) -> str | None:
        try:
            data = await self._call("ISteamUser/GetPlayerSummaries/v2", params={"steamids": steamid})
        except SteamError:
            return None
        players = (data.get("response") or {}).get("players") or []
        return players[0].get("personaname") if players else None


# ----------------------------------------------------------------- service
class SteamSync:
    """Привязка аккаунтов и синхронизация пиков бот ⇄ игра."""

    def __init__(self, ctx: "AppContext", api: Any = None):
        self.ctx = ctx
        key = ctx.settings.steam_api_key
        self.api = api if api is not None else (SteamApi(key,ctx.settings.steam_timeout,ctx.settings.steam_request_interval) if key else None)
        self.event_id: int | None = ctx.cfg.steam_event_id
        self.event_name: str | None = None
        self.layout: VLayout | None = None
        self.layout_at = 0.0
        self.mapping: dict[int, str] = {}
        self.sections: dict[str, VSection] = {}
        self.problems: list[str] = []
        self.last_error: str | None = None
        self._find_failed: tuple[float, SteamError] | None = None  # чтобы не перебирать события Valve каждые 3 минуты
        self._lock = asyncio.Lock()
        # Release v1.0 (BUG-95): one lock per player, alive while a request holds or waits for it.
        # Before, 256 shared locks (uid % 256): players whose ids differ by 256 waited for each other.
        self._user_locks: "weakref.WeakValueDictionary[int, asyncio.Lock]" = weakref.WeakValueDictionary()
        self.pending_codes = {}
        self.queue = None
        self.closed_marks: dict[str, str] = {}      # stage → Valve event ID of Steam's 410 (BUG-48)

    @property
    def enabled(self) -> bool:
        return self.api is not None

    @property
    def major(self) -> str:
        return self.ctx.cfg.key

    def _ulock(self, uid: int) -> asyncio.Lock:
        lock = self._user_locks.get(uid)
        if lock is None:
            lock = self._user_locks[uid] = asyncio.Lock()
        return lock

    # ------------------------------------------------------------ layout
    @property
    def closed_stages(self) -> set[str]:
        """Stages Steam closed (HTTP 410) for the current Valve event. Release v1.0 (BUG-48): a mark keeps
        the event ID it was made for and counts only while that is the event (a corrected event — /reload,
        steam.event_id — has its own); marks made before this version (value «1») count for no event."""
        event = str(self.event_id) if self.event_id else None
        return {stage for stage, mark in self.closed_marks.items() if event and mark == event}

    async def load_state(self) -> None:
        prefix=f"steam:closed:{self.major}:"
        self.closed_marks={k[len(prefix):]: v for k, v in (await self.ctx.db.get_settings_prefix(prefix)).items()}
        if isinstance(self.api,SteamApi):
            raw=await self.ctx.db.get_setting("steam:global_cooldown")
            # Release v1.0 (BUG-101): a pause saved before the cap (or a clock moved back) lasts at most
            # RETRY_AFTER_CAP from the start.
            from .network import RETRY_AFTER_CAP
            try: self.api.cooldown_until=min(float(raw or 0),time.time()+RETRY_AFTER_CAP)
            except ValueError: pass
            async def save_cooldown(until):
                await self.ctx.db.set_setting("steam:global_cooldown",str(until))
            self.api.cooldown_callback=save_cooldown
        if self.event_id:
            await self.ctx.db.set_setting("global:steam_last_event", str(self.event_id))
            return
        saved = await self.ctx.db.get_setting(f"steam_event:{self.major}")
        if saved and saved.isdigit():
            self.event_id = int(saved)

    async def _find_event(self) -> None:
        keywords = [k for k in self.ctx.cfg.hltv_keywords if k not in ("major", "cs2", "cs")] \
            or self.ctx.cfg.hltv_keywords
        prior = await self.ctx.db.get_setting("global:steam_last_event")
        nearby = list(range(int(prior) + 1, int(prior) + 13)) if prior and prior.isdigit() else []
        for event in dict.fromkeys([*nearby, *EVENT_PROBE]):
            try:
                data = await self.api.layout(event)
            except SteamError as exc:
                if exc.status in (None, 401, 403, 408, 429, 500, 502, 503, 504) or "STEAM_API_KEY" in str(exc):
                    raise
                continue
            root = data.get("result", data) if isinstance(data, dict) else {}
            name = str(root.get("name") or "")
            if name and root.get("sections") and all(k in name.lower() for k in keywords):
                self.event_id, self.event_name = event, name
                await self.ctx.db.set_setting(f"steam_event:{self.major}", str(event))
                await self.ctx.db.set_setting("global:steam_last_event", str(event))
                log.info("Steam Pick'em: событие %s — %s", event, name)
                return
        raise SteamError("Не нашёл Pick'em этого мажора в Steam — укажите steam.event_id в major.json")

    async def ensure_layout(self, force: bool = False, max_age: float | None = None) -> VLayout:
        if not self.enabled:
            raise SteamError("Синхронизация со Steam не настроена: владелец бота не указал STEAM_API_KEY")
        async with self._lock:
            # max_age is checked under the lock, so parallel callers read Steam only once.
            ttl = LAYOUT_TTL if max_age is None else min(LAYOUT_TTL, max_age)
            if self.layout is not None and not force and time.time() - self.layout_at < ttl:
                self.remap()
                return self.layout
            if not self.event_id:
                if self._find_failed and not force and time.time() - self._find_failed[0] < 1800:
                    raise self._find_failed[1]
                try:
                    await self._find_event()
                    self._find_failed = None
                except SteamError as exc:
                    self._find_failed = (time.time(), exc)
                    raise
            current_event=self.event_id
            data = await self.api.layout(current_event)
            if current_event!=self.event_id: raise SteamError("Событие Steam изменилось",499)
            layout = parse_layout(data, self.ctx.cfg.steam_group_kinds)
            if layout.event and layout.event!=self.event_id:
                raise SteamError("Steam вернул сетку другого события")
            if not layout.sections:
                raise SteamError(f"Steam не отдал сетку события {self.event_id} — проверьте steam.event_id")
            self.layout, self.layout_at = layout, time.time()
            self.event_name = layout.name or self.event_name
            self.remap()
            return layout

    def remap(self) -> None:
        if self.layout is None:
            return
        snap = self.ctx.snapshot
        ours: list[str] = []
        stage_groups = []
        for stage in snap.stages.values():
            ours += stage.team_names()
        self.mapping = match_teams(self.layout.teams, self.layout.codes, ours, self.ctx.cfg.steam_aliases)
        self.sections = assign_sections(self.layout, snap, self.mapping)
        for key, section in self.sections.items():
            stage = snap.stages.get(key)
            if stage is not None and stage.teams:
                stage_groups.append((section.team_ids(), set(stage.team_names())))
        if stage_groups:
            self.mapping = match_teams(self.layout.teams, self.layout.codes, ours, self.ctx.cfg.steam_aliases,
                                       stage_groups)
        if self.queue:
            self.mapping=self.confirmed_mapping(self.mapping)
            self.sections=assign_sections(self.layout,snap,self.mapping)
        problems = []
        for key, section in self.sections.items():
            # Steam marks an empty playoff place with team 0: that is not a team to map.
            missing = [self.layout.teams.get(p, str(p)) for p in section.team_ids() if p and p not in self.mapping]
            if missing:
                problems.append(f"{STAGE_TITLES[key]}: не сопоставлены {', '.join(sorted(missing))}")
        for section in self.layout.sections:
            if section.kind == "swiss":
                try:
                    swiss_slots(section)
                except SteamError as exc:
                    problems.append(f"Раздел «{section.name}»: {exc}")
        for key in STAGE_KEYS:
            if key not in self.sections:
                problems.append(f"{STAGE_TITLES[key]}: раздел Steam не распознан")
        self.problems = problems

    def confirmed_mapping(self,mapping):
        if not self.layout: return {}
        aliases={norm(k):norm(v) for k,v in self.ctx.cfg.steam_aliases.items()}
        return {pid:name for pid,name in mapping.items() if pid in self.layout.teams and
            (bool(name_keys(self.layout.teams[pid]) & name_keys(name)) or
             aliases.get(norm(self.layout.teams[pid]))==norm(name))}

    def stage_steam_open(self, key: str) -> bool | None:
        """From the layout in memory: False while Valve keeps the stage closed for sites and bots."""
        section = self.sections.get(key)
        if section is None or not section.groups:
            return None
        if any(g.is_open is False for g in section.groups):
            return False
        return True if all(g.is_open for g in section.groups) else None

    def stage_unset(self, key: str) -> bool:
        """1.5.1 (FA-01): from the layout in memory: Valve has not set the stage up in its Pick'em
        yet: no section for it, no groups, no teams (the playoff: a quarterfinal without both of
        its teams, «Неизвестно» in the game). A team Valve names but the bot cannot map is no such
        case: that stays an error for the owner (steam.aliases)."""
        if self.layout is None:
            return False
        section = self.sections.get(key)
        if section is None or not section.groups:
            return True
        if section.kind == "playoffs":
            qf = [g for g in section.groups if g.kind == "qf"]
            return len(qf) != 4 or any(len([p for p in g.teams if p]) < 2 for g in qf)
        return not any(p for g in section.groups for p in g.teams)

    async def steam_open(self, key: str, max_age: float = OPEN_CHECK_AGE) -> bool | None:
        """1.4.0 fix 9: one layout read for every waiting push, at most every max_age seconds."""
        await self.ensure_layout(max_age=max_age)
        return self.stage_steam_open(key)

    async def game_state(self, uid: int, key: str) -> list[list[int]] | None:
        """What the game holds for the stage now (read only), to notice later changes."""
        section = self.sections.get(key)
        link = await self.get_link(uid)
        if section is None or link is None:
            return None
        from .storage import StorageError
        try:
            code = await self.ctx.db.steam_code(self.major, uid)
        except StorageError:
            raise SteamError("Код Steam недоступен: проверьте ключ хранилища") from None
        async with self._ulock(uid):
            raw = await self.api.predictions(self.event_id, link["steamid"], code)
        return section_state(section, checked_predictions(raw))

    def bracket_hint(self) -> list[list[str]] | None:
        section = self.sections.get("playoffs")
        if section is None or self.layout is None:
            return None
        return valve_bracket(section, self.mapping)

    # ------------------------------------------------------------- links
    async def resolve_steamid(self, text: str) -> str:
        steamid, vanity = parse_steam_input(text)
        if steamid:
            return steamid
        if vanity:
            resolved = await self.api.resolve_vanity(vanity)
            if isinstance(resolved,str) and resolved.isascii() and resolved.isdigit():
                return resolved
            raise SteamError(PROFILE_NOT_FOUND_TEXT)
        raise SteamError(PROFILE_ASK_TEXT)                 # Release v1.0 hotfix: no longer «или SteamID64»

    async def get_link(self, uid: int) -> dict[str, Any] | None:
        return await self.ctx.db.get_steam_link(self.major, uid)

    async def link(self, user: dict[str, Any], steam_text: str, code_text: str, *,
                   at: int | None = None) -> dict[str, Any]:
        """``at``: when Telegram showed the player's profile to the request (a Mini App session's
        initData auth_date; Release v1.0, BUG-73). None: now (a bot update carries the current one)."""
        if not self.enabled:
            raise SteamError("Синхронизация со Steam не настроена: владелец бота не указал STEAM_API_KEY")
        uid = int(user["id"])
        code = extract_code(code_text)
        if not code and code_text and re.fullmatch(r"[A-Za-z0-9-]+", code_text.strip()):
            code = code_text.strip().upper()  # отдельное поле Mini App: проверяет сам Steam
        code = code or extract_code(steam_text)
        if not code:
            raise SteamError("Код должен выглядеть так: XXXX-XXXXX-XXXX")
        # Release v1.0 (BUG-76): the player's link as it is when the request starts. Resolving the profile
        # and asking Steam take time; an unlink or another link of the player meanwhile wins, and this
        # request saves nothing (before, a request in flight restored a link the player had removed).
        generation = await self.ctx.db.steam_link_generation(self.major, uid)
        epoch = await self.ctx.db.steam_link_epoch(self.major, uid)        # 1.5.1 (FA-22): and no ABA
        steamid = await self.resolve_steamid(CODE_RE.sub(" ", steam_text or ""))
        await self.ensure_layout()
        async with self._ulock(uid):
            raw_preds = await self.api.predictions(self.event_id, steamid, code)  # 403 — неверный код
            # Release v1.0 (BUG-112): the answer is checked as strictly as the queue checks it: an answer
            # 200 with an error inside (or broken slots) is no proof of the code.
            preds = checked_predictions(raw_preds)
            try:
                items = parse_items(await self.api.items(self.event_id, steamid, code))
            except SteamError as exc:
                log.warning("GetTournamentItems: запрос не выполнен")
                items = {}
            persona = await self.api.persona(steamid)
            await self.ctx.db.upsert_user(uid, user.get("first_name"), user.get("last_name"), user.get("username"), at=at)
            old = await self.get_link(uid)
            if old and old["steamid"] == steamid and await self.ctx.db.steam_code(self.major,uid) == code:
                fields={"persona":persona} if persona else {}
                if items: fields["items"]=items
                await self.ctx.db.update_steam_link(self.major,uid,**fields)
            else:
                # Another account or code: «what the bot left in the game» goes with the old link, in the
                # transaction of the save (Release v1.0, Database._forget_link).
                saved = await self.ctx.db.save_steam_link(self.major, uid, steamid, code, persona, items,
                                                          generation=generation, epoch=epoch)
                if saved == "changed":
                    raise SteamError("Привязка Steam изменилась, пока шла проверка. Повторите привязку.")
                if saved == "taken":       # Release v1.0 (BUG-109): one Steam account, one player of the bot
                    raise SteamError("Этот аккаунт Steam уже привязан к другому игроку бота. "
                                     "Сначала отвяжите его там.")
            if self.queue:
                return await self.queue.request(uid,"auto")
            return await self._sync_locked(uid, "auto", None, preds)

    async def forget_left(self, uid: int) -> None:
        """1.4.0 fix 11: «what the bot left in the game» (steam_queue.left_key) lives as long
        as the Steam link it was seen through."""
        await self.ctx.db.delete_settings_prefix(f"steam:left:{self.major}:{uid}:")

    async def link_mark(self, uid: int) -> str:
        """Release v1.0 (BUG-130): the mark of the player's current link for a button of the chat menu
        (Database.steam_link_mark), «-» without a link."""
        db = self.ctx.db
        return db.steam_link_mark(await db.steam_link_generation(self.major, uid))

    async def unlink(self, uid: int, mark: str | None = None) -> bool:
        """Removes the player's link; False when nothing was removed. ``mark`` (link_mark) comes from
        «🔌 Отвязать» of a chat menu: only the link that menu was made for goes. Release v1.0 (BUG-130):
        an old menu removed the account linked after it; now it changes nothing, its waiting jobs
        included."""
        db = self.ctx.db
        generation = None
        if mark is not None:
            generation = await db.steam_link_generation(self.major, uid)
            if generation is None or db.steam_link_mark(generation) != mark:
                return False
        if self.queue:
            sql = ("UPDATE steam_jobs SET status='cancelled',last_error_code='unlink',locked_until=NULL,updated_at=? "
                   "WHERE major_key=? AND user_id=? AND status IN ('queued','running','retry_wait')")
            params: list[Any] = [time.time(), self.major, uid]
            if generation is not None:          # only while the link is still the one the menu showed
                sql += " AND (SELECT code_encrypted FROM steam_links WHERE major=? AND user_id=?)=?"
                params += [self.major, uid, generation]
            await db._w(sql, params)
        async with self._ulock(uid):
            removed = await db.delete_steam_link(self.major, uid, mark=mark)  # with «what the bot left in the game»
            if removed or mark is None:
                self.pending_codes.pop(uid,None)
        if self.queue:
            # The game picks remembered for a waiting push go with the link (the jobs are cancelled).
            await self.queue.store.prune_seen()
        return removed

    async def set_autosync(self, uid: int, value: bool) -> None:
        """The player's switch «Автосинхронизация». On: the bot syncs the open stages by itself every 30
        minutes (SteamQueue.periodic, 1.5.1), sends a forecast saved in the bot to the game and takes the
        final forecast from the game at the start of a stage. Off: only the player's own buttons.
        1.5.1 (FA-20, Xel's A21): without a link it is an error; before, it answered success and saved
        nothing. Turned on, the open stages are synced at once."""
        if self.queue:
            changed = await self.ctx.db.update_steam_link(self.major, uid, autosync=value)
        else:
            async with self._ulock(uid):
                changed = await self.ctx.db.update_steam_link(self.major, uid, autosync=value)
        if not changed:
            raise SteamError("Steam не привязан")
        if value and self.queue:
            await self.queue.sync_round(uid)

    # -------------------------------------------------------------- sync
    async def sync_user(self, uid: int, mode: str = "auto", stage_key: str | None = None,
                        predictions: dict[tuple[int, int], int] | None = None, *, job=None,
                        automatic: bool = False) -> dict[str, Any]:
        """mode: auto — как удобнее, pull — из игры в бот, push — из бота в игру.
        ``automatic``: a pull the bot makes by itself without a queue job (pull_stage_all); a job
        carries its own flag. Only the player's own pull replaces a late local forecast."""
        await self.ensure_layout()
        async with self._ulock(uid):
            return await self._sync_locked(uid, mode, stage_key, predictions,job=job,automatic=automatic)

    async def _sync_locked(self, uid, mode, stage_key, predictions,job=None,automatic=False):
        if job:
            job["event_id"]=self.event_id
            await self.queue.guard(job,mode=="push")
        link = await self.get_link(uid)
        if link is None:
            raise SteamError("Steam не привязан")
        from .storage import StorageError
        try:
            link["code"] = await self.ctx.db.steam_code(self.major, uid)
        except StorageError:
            raise SteamError("Код Steam недоступен: проверьте ключ хранилища") from None
        snap = self.ctx.snapshot
        mine_all = await self.ctx.db.get_user_picks(snap.key, uid)
        # 1.4.1 STM-01: the on-time versions kept beside late local forecasts (see _sync_stage_once).
        ontime_all = await self.ctx.db.get_ontime_versions(snap.key, uid)
        if predictions is None:
            raw=await self.api.predictions(self.event_id, link["steamid"], link["code"])
            predictions=checked_predictions(raw) if job else parse_predictions(raw)
        if job: await self.queue.guard(job,mode=="push")
        previous = (link.get("last_report") or {}).get("stages") or {}
        report: dict[str, Any] = {"stages": dict(previous) if stage_key else {}, "time": int(time.time())}
        pending = dict(link.get("pending") or {})
        keys = [stage_key] if stage_key else list(STAGE_KEYS)
        for key in keys:
            stage = snap.stages.get(key)
            if stage is None:
                continue
            try:
                status, message = await self._sync_stage(uid, link, stage, mine_all.get(key), predictions, mode,job=job,
                                                          official=ontime_all.get(key, NO_LATE), automatic=automatic)
            except SteamError as exc:
                if job: raise
                status, message = ERROR, str(exc)
                if exc.status == 409 and stage.is_open():
                    status, message = PENDING, str(exc)
            if status == PENDING:
                pending[key] = int(time.time())
            else:
                pending.pop(key, None)
            text = message or STATUS_TEXT.get(status, status)
            if link["code"] and link["code"] in text: text = text.replace(link["code"],"••••")
            report["stages"][key] = {"status": status, "text": text}
        # Release v1.0 (BUG-34): a queue job writes its report only while it holds its claim; the job of
        # a link that was replaced meanwhile never puts the old account's state into the new link.
        await self.ctx.db.update_steam_link(self.major, uid, job=job, pending=pending or None, last_sync=int(time.time()),
                                            last_report=report)
        return report

    def may_replace(self, job: dict[str, Any], state: list[list[int]]) -> bool:
        """1.4.0 fix 11: may a push that has not watched the game replace the picks it holds?
        Yes for «Отправить в игру» (the player's explicit choice), for picks the bot itself
        left in the game or already saw there when an earlier push was about to replace them
        (``left``, see SteamQueue.keep_left), and when the bot looks at the game right after
        the save in the bot (picks put there by hand before that save are replaced, as before)."""
        left = job.get("left")
        own = (left.get("s"), left.get("a")) if isinstance(left, dict) else (left,)
        return (not job.get("automatic", 1) or state in own
                or time.time() - job.get("created_at", time.time()) <= PUSH_FRESH)

    def newer_side(self, job: dict[str, Any], stage: StageData, section: VSection, mine: dict[str, Any],
                   predictions: dict[tuple[int, int], int], read_mapping: dict[int, str],
                   steam_names: dict[int, str]) -> str | None:
        """1.5.1 (Xel 2026-12-09, «Автосинхронизация»: the bot syncs a player who keeps it on every 30
        minutes): which side changed since the bot last left the stage's picks in the game (``left``,
        SteamQueue.left_key). «bot»: the game holds what the bot left there, so the forecast saved in the
        bot is the newer one and goes to the game; «game»: the bot's forecast is still the one it left
        there, so the picks made in the game are the newer ones; None: both changed, or the bot never left
        anything there. Since the 1.5.4 playoff patch (Xel 2026-12-09) only «bot» is acted on: for «game»
        and None the player chooses («Не совпадает с игрой»), as on «🔄 Синхронизировать»."""
        left = job.get("left")
        own = [state for state in ((left.get("s"), left.get("a")) if isinstance(left, dict) else (left,))
               if isinstance(state, list)]
        if not own:
            return None
        if section_state(section, predictions) in own:
            return "bot"
        for state in own:
            try:
                before = valve_to_bot(stage, section, {(g, i): p for g, i, p in state}, read_mapping, steam_names)
            except (TypeError, ValueError, KeyError):
                continue
            if same_picks(mine, before):
                return "game"
        return None

    async def _sync_stage(self, uid: int, link: dict[str, Any], stage: StageData, mine: dict[str, Any] | None,
                          predictions: dict[tuple[int, int], int], mode: str, job=None, official: Any = NO_LATE,
                          automatic: bool = False) -> tuple[str, str | None]:
        status, message = await self._sync_stage_once(uid, link, stage, mine, predictions, mode, job=job,
                                                      official=official, automatic=automatic)
        if job is not None and status in (PUSHED, SYNCED, PULLED):
            # 1.4.0 fix 11: the game and the bot now hold the same picks. The queue keeps this
            # state as «what the bot left in the game» (see may_replace).
            section = self.sections.get(stage.key)
            job["game_left"] = (job.get("game_seen") if status == PUSHED and job.get("game_seen") is not None
                                else section_state(section, predictions))
        return status, message

    async def _sync_stage_once(self, uid: int, link: dict[str, Any], stage: StageData, mine: dict[str, Any] | None,
                               predictions: dict[tuple[int, int], int], mode: str, job=None, official: Any = NO_LATE,
                               automatic: bool = False) -> tuple[str, str | None]:
        section = self.sections.get(stage.key)
        if stage.status == UPCOMING and not (section and any(
                gid == g.groupid for gid, _ in predictions for g in section.groups)):
            return NOT_OPEN, None
        if section is None:
            return UNMAPPED, "Стадия не найдена в Pick'em Steam"
        steam_names = self.layout.teams if self.layout else {}
        read_mapping = self.mapping
        if stage.kind == "swiss":
            # Не подменяем имя Steam догадкой по оставшейся команде в
            # ошибочном ростере HLTV. Канонические имена и явные алиасы
            # сохранены, если тождество команды действительно подтверждено.
            aliases = {norm(k): norm(v) for k, v in self.ctx.cfg.steam_aliases.items()}
            read_mapping = {
                pid: name for pid, name in self.mapping.items()
                if pid not in steam_names
                or bool(name_keys(steam_names[pid]) & name_keys(name))
                or aliases.get(norm(steam_names[pid])) == norm(name)
            }
        game = valve_to_bot(stage, section, predictions, read_mapping, steam_names)
        if not game and mode != "push":
            problem = import_problem(stage, section, predictions, {**steam_names, **read_mapping})
            if problem:
                return UNMAPPED, problem
        snap_key = self.ctx.snapshot.key
        # 1.4.1 STM-01: the player saved a late forecast after the official close (pick_late). «mine»
        # is then that late local forecast and the scoring uses «official» (the on-time version,
        # None = none). The game of a closed stage holds the picks Valve took before its own close,
        # the official on-time forecast, so it is compared with «official», and an import replaces
        # only that version (Database.import_picks); the late local forecast stays. The player's own
        # «Взять из игры» replaces both, and the stage is no longer late for the player.
        from .intake import official_open
        closed = not official_open(stage)
        late = official is not NO_LATE and closed
        # Release v1.0 (BUG-12): a queue job is the player's own pull also when it was merged into the
        # bot's own import of the stage (queue_store.explicit).
        explicit = mode == "pull" and (queue_explicit(job) if job is not None else not automatic)
        held = official if late and not explicit else mine        # what the game is compared with
        stale = late and explicit and not same_picks(official, game)
        if game and mode != "push" and import_locked(stage) and not same_picks(held, game):
            # Release v1.0 (BUG-137): nothing is taken while the owner keeps intake locked; the game keeps
            # the forecast, and a sync after the lock is lifted (the final import at the close at the latest)
            # takes it.
            return KEPT, LOCKED_TEXT
        ontime = official if late else mine          # the bot's own on-time forecast of the stage
        if (game and mode != "push" and ontime and not same_picks(ontime, game)
                and not (stage.is_open() and (not job or self.can_push(stage)))
                and (closed or not explicit)):
            # Release v1.0 (Xel 2026-12-04): Steam is closed for the stage (the branch «Стадия закрыта» below)
            # and the bot's on-time forecast differs from the game's: the bot's stays and counts, the stage says
            # «не совпадает с игрой». Before, the bot's import at the close replaced it by the game's silently.
            # After the official close a forecast never changes, so neither does the player's «Взять из игры»;
            # while the bot still takes forecasts (Steam closed for bots before the bot's own deadline) that
            # button stays the player's choice, as a save in the Mini App would be. Without a forecast of its own
            # the bot takes the game's, as before.
            return KEPT, MISMATCH_CLOSED_TEXT if closed else MISMATCH_TEXT

        async def take_from_game() -> None:
            if job: await self.queue.guard(job)
            mismatch=sorted({t for cat in SWISS_CATS for t in game.get(cat,[]) if t not in stage.team_names()}) if stage.kind=="swiss" else []
            try:
                taken = await self.ctx.db.import_picks(snap_key, stage.key, uid, game, mine,job=job,mismatches=mismatch,
                                                       closed=closed, explicit=explicit)
            except PickError as exc:      # 1.4.0 fix 5: the Major's archive is complete
                raise SteamError(str(exc)) from None
            if not taken:
                raise SteamError("Пик изменился во время синхронизации — повторите проверку")

        if game and stage.kind == "swiss" and mode != "push":
            roster = set(stage.team_names())
            mismatched = len(roster) != 16 or any(
                team not in roster for cat in SWISS_CATS for team in game[cat])
            if mismatched:
                if job and mode=="auto" and held and not same_picks(held,game):
                    return CONFLICT, "Названия Steam отличаются от HLTV; выберите источник"
                if held != game or stale:
                    await take_from_game()
                    return PULLED, ("В зачёт взят прогноз из игры · есть несопоставленные названия HLTV"
                                    if late and not explicit else "Взято из игры · есть несопоставленные названия HLTV")
                return SYNCED, "Пики совпадают · есть несопоставленные названия HLTV"

        if stage.is_open() and (not job or self.can_push(stage)):
            if mode == "pull":
                if not game:
                    return EMPTY, "В игре пиков на эту стадию нет"
                if not same_picks(mine, game):
                    await take_from_game()
                return PULLED, None
            if mode == "push":
                if not mine:
                    return EMPTY, "В боте нет пиков на эту стадию"
                if same_picks(mine, game):
                    return SYNCED, None
                # 1.4.0 fix 9: a push that waited for Steam does not overwrite picks someone
                # changed in the game meanwhile; an empty game is never such a change.
                # Fix 11: what the bot sees in the game now goes onto the job, so that a push
                # which is left waiting or retrying after this attempt (HTTP 409 with the stage
                # open in the layout, a temporary error) has the same protection.
                # The same for a push that looks at the game for the first time long after
                # the save (no answer from Steam, a restart, a long queue): see may_replace.
                known = section_state(section, predictions)
                # Release v1.0 (BUG-94): any pick of the stage in the game counts, also a forecast left
                # unfinished there (valve_to_bot gives None for it, and «game» was the only test).
                if job is not None and known:
                    seen = job.get("seen")
                    if seen is not None and known != seen and known != job.get("seen_alt"):
                        return CONFLICT, WAIT_CONFLICT_TEXT
                    if (seen is None or job.get("seen_late")) and not self.may_replace(job, known):
                        return CONFLICT, LATE_CONFLICT_TEXT
                if job is not None:
                    job["game_seen"], job["game_alt"] = known, None
                await self._push(link, stage, section, mine, predictions,job=job)
                return PUSHED, None
            # auto: не перетираем молча, если пики есть и там и там
            # Release v1.0 (BUG-94): an unfinished forecast in the game is picks there too.
            if mine and (game or section_state(section, predictions)):
                if same_picks(mine, game):
                    return SYNCED, None
                # 1.5.1 (Xel 2026-12-09): the bot's own sync every 30 minutes sends a forecast changed in the
                # bot since it last left the stage in the game. 1.5.4 playoff patch (Xel 2026-12-09, «Только
                # расхождение»): a forecast changed in the game is never taken by the bot itself; it reads «Не
                # совпадает с игрой», the player chooses («Взять из игры» or «Отправить в игру»), and without a
                # choice the bot's forecast counts. Before, the bot took the game's when only the game had changed.
                side = (self.newer_side(job, stage, section, mine, predictions, read_mapping, steam_names)
                        if job is not None and job.get("automatic") else None)
                if side == "bot":
                    job["game_seen"], job["game_alt"] = section_state(section, predictions), None
                    await self._push(link, stage, section, mine, predictions, job=job)
                    return PUSHED, None
                return CONFLICT, None
            if mine:
                await self._push(link, stage, section, mine, predictions,job=job)
                return PUSHED, None
            if game:
                await take_from_game()
                return PULLED, None
            return EMPTY, None

        # Стадия закрыта: в игре менять нельзя, только читать.
        if mode == "push":
            return ERROR, ERRORS[410]
        if not game:
            return GAME_EMPTY, None
        if not held:
            await take_from_game()
            return PULLED, LATE_OFFICIAL_TEXT if late and not explicit else "Взято из игры"
        if same_picks(held, game) and not stale:
            return SYNCED, None
        # Release v1.0 (Xel 2026-12-04): a forecast of the bot that differs from the game's stayed above. Here
        # only the player's own «Взять из игры» comes: before the bot's own deadline, or for a late local
        # forecast whose on-time version is the game's or none (1.4.1 STM-01).
        if mode == "pull":
            await take_from_game()
            return PULLED, (LATE_OFFICIAL_TEXT if late and not explicit
                            else "Обновлено из Steam (исходные закрытые прогнозы в игре)")
        return KEPT, MISMATCH_CLOSED_TEXT if closed else MISMATCH_TEXT

    async def _push(self, link: dict[str, Any], stage: StageData, section: VSection, picks: dict[str, Any],
                    current: dict[tuple[int, int], int], job=None) -> None:
        if job: await self.queue.guard(job,True)
        if job and any(g.is_open is False for g in section.groups):
            # Valve flags may mean not yet open; never probe by writing a forbidden slot.
            self.layout_at=0
            raise SteamError("Steam: приём прогнозов не открыт",409)
        uploads = bot_to_valve(stage, picks, section, self.confirmed_mapping(self.mapping) if job else self.mapping)
        if stage.kind == "swiss":
            uploads = align_swiss(section, uploads, current)   # 1.4.0 fix 9
        if all(current.get((u.groupid, u.index)) == u.pickid for u in uploads):
            return
        items = dict(link.get("items") or {})
        if any(str(u.pickid) not in items for u in uploads):
            items = parse_items(await self.api.items(self.event_id, link["steamid"], link["code"]))
            await self.ctx.db.update_steam_link(self.major, link["user_id"], job=job, items=items)   # Release v1.0 (BUG-34)
        missing = [u.pickid for u in uploads if str(u.pickid) not in items]
        if missing:
            raise SteamError("Steam не вернул фишки команд: " + ", ".join(map(str, missing)))
        def known(state: dict[tuple[int, int], int], tried: list[UploadPick] | None = None) -> None:
            """1.4.0 fix 11: the game as the bot knows it (its own accepted uploads included) and,
            while an upload has no answer yet, the game as it is if Steam did apply that upload."""
            if job is None:
                return
            if tried is None:
                job["game_seen"], job["game_alt"] = section_state(section, state), None
            else:
                job["game_alt"] = section_state(section, {**state, **{(u.groupid, u.index): u.pickid for u in tried}})

        async def send(picks: list[UploadPick]) -> None:
            active = self.ctx.snapshot.stages.get(stage.key)
            if job: await self.queue.guard(job,True)
            if active is None or not self.can_push(active):
                raise SteamError(ERRORS[410], 410)
            form=upload_form(self.event_id, link["steamid"], link["code"], picks, items)
            known(current, picks)
            try:
                if job and isinstance(self.api,SteamApi):
                    await self.api.upload(form,guard=lambda:self.queue.guard(job,True))
                else: await self.api.upload(form)
            except SteamError as exc:
                if exc.status==410 and (exc.from_api or not isinstance(self.api,SteamApi)):
                    self.closed_marks[stage.key]=str(self.event_id)       # Release v1.0 (BUG-48)
                    await self.ctx.db.set_setting(f"steam:closed:{self.major}:{stage.key}",str(self.event_id))
                if exc.status in (400, 409, 410, 412) and job is not None:
                    job["game_alt"] = None        # Steam refused the upload: nothing was applied
                raise

        async def read() -> dict[tuple[int, int], int]:
            raw=await self.api.predictions(self.event_id, link["steamid"], link["code"])
            state=checked_predictions(raw) if job else parse_predictions(raw)
            if job: await self.queue.guard(job)
            return state

        def landed(state: dict[tuple[int, int], int]) -> bool:
            return all(state.get((u.groupid, u.index)) == u.pickid for u in uploads)

        if stage.kind == "swiss":
            # 1.4.0 fix 9. Valve's documentation: a Challengers/Legends stage takes all its
            # predictions "in a single WebAPI call" (sectionid1 … itemid9). One call also
            # replaces picks the game already holds at once. If Steam refuses that form,
            # the picks go slot by slot, ordered so that no team is ever in two slots.
            try:
                await send(uploads)
                if landed(current := await read()):
                    known(current)
                    log.info("Steam: прогноз %s отправлен одним запросом", stage.key)
                    return
                log.info("Steam: прогноз %s одним запросом не записался, отправляю по ячейкам", stage.key)
            except SteamError as exc:
                if exc.status not in (400, 500):
                    raise
                log.info("Steam: прогноз %s одним запросом не принят (HTTP %s), отправляю по ячейкам", stage.key, exc.status)
                current = await read()
            known(current)
            targets = {u.pickid for u in uploads}
            spares = [p for g in section.groups for p in g.teams if p and p not in targets and str(p) in items]
            current = dict(current)
            for pick in order_uploads(uploads, current, spares, {g.groupid: set(g.teams) for g in section.groups}):
                await send([pick])
                current[(pick.groupid, pick.index)] = pick.pickid
                known(current)
        else:
            # Playoffs: one call per bracket slot, quarterfinals first. 1.5.4 playoff patch (Xel 2026-12-09,
            # «чтение и смена»): when the game already holds picks of the bracket, the forecast goes in one call
            # with its slots in the order Valve's documentation asks for a bracket (quarterfinals, semifinals,
            # final). Slot by slot Steam refuses (HTTP 412) a new winner that a pick standing further in the
            # bracket contradicts, so a changed forecast could not reach the game. If Steam refuses the one call
            # or it does not land, one call per slot as before.
            current = dict(current)
            if any(current.get((u.groupid, u.index)) for u in uploads):
                try:
                    await send(uploads)
                    if landed(current := dict(await read())):
                        known(current)
                        log.info("Steam: прогноз %s отправлен одним запросом", stage.key)
                        return
                    log.info("Steam: прогноз %s одним запросом не записался, отправляю по ячейкам", stage.key)
                except SteamError as exc:
                    if exc.status not in (400, 412, 500):
                        raise
                    log.info("Steam: прогноз %s одним запросом не принят (HTTP %s), отправляю по ячейкам", stage.key, exc.status)
                    current = dict(await read())
                known(current)
            for pick in [u for u in uploads if current.get((u.groupid, u.index)) != u.pickid]:
                await send([pick])
                current[(pick.groupid, pick.index)] = pick.pickid
                known(current)
        if not landed(final := await read()):
            raise SteamError("Steam принял запрос, но пики в игре не обновились — проверьте позже",503)
        known(final)
        if stage.kind == "swiss":
            log.info("Steam: прогноз %s отправлен по ячейкам", stage.key)

    def can_push(self,stage):
        # 1.5.4 playoff patch (Xel 2026-12-09: «если открыл админ, но в этом случае меняется только в боте»): a
        # playoff the owner opened by hand on a bracket the bot only guessed from the schedule (bracket_src
        # «source», intake.bracket_confirmed) takes forecasts in the bot only. Before, they went to the game as
        # soon as Valve opened its Pick'em. Once the bracket is official (Valve's or the owner's) they go as usual.
        from .intake import bracket_confirmed
        return stage.key not in self.closed_stages and stage.is_open() and bracket_confirmed(stage) and not stage.matches and (
            getattr(stage,'steam_lock_at',None) is None or time.time()<stage.steam_lock_at)
    async def request_sync(self,uid,mode="auto",stage_key=None):
        if self.queue: return await self.queue.request(uid,mode,stage_key)
        return await self.sync_user(uid,mode,stage_key)

    # ------------------------------------------------------- automation
    async def push_after_save(self, uid: int, stage_key: str) -> dict[str, Any] | None:
        """После сохранения пика в боте: отправить в игру (если включена автосинхронизация)."""
        if not self.enabled:
            return None
        link = await self.get_link(uid)
        if link is None or not link.get("autosync"):
            return None
        if self.queue:
            jobs=await self.queue.store.latest(self.major,uid)
            j=jobs.get(stage_key)
            if j:
                from .steam_queue import LABELS
                self.queue.wake.set()
                if j["status"] in ("queued","retry_wait") and self.stage_steam_open(stage_key) is False:
                    return {"status":PENDING,"text":WAIT_TEXT}      # 1.4.0 fix 9
                return {"status":j["status"],"text":LABELS[j["status"]]}
            return None
        try:
            report = await asyncio.wait_for(self.sync_user(uid, "push", stage_key), timeout=90)
        except asyncio.TimeoutError:
            return {"status": ERROR, "text": "Steam не ответил вовремя — попробуйте синхронизировать позже"}
        except SteamError as exc:
            return {"status": ERROR, "text": str(exc)}
        return report["stages"].get(stage_key)

    async def pull_stage_all(self, stage_key: str) -> int:
        """Когда стадия стартовала — подтягиваем финальные пики из игры у всех привязавших Steam."""
        if not self.enabled:
            return 0
        if self.queue: return await self.queue.close_stage(stage_key)
        try:
            await self.ensure_layout()
        except SteamError as exc:
            log.warning("Steam: %s", exc)
            return 0
        count = 0
        for link in await self.ctx.db.get_steam_links(self.major):
            if not link.get("autosync"):
                continue
            try:
                report = await self.sync_user(link["user_id"], "pull", stage_key, automatic=True)
                if report["stages"].get(stage_key, {}).get("status") == PULLED:
                    count += 1
            except SteamError as exc:
                log.info("Steam pull: запрос не выполнен")
            await asyncio.sleep(1.0)
        return count

    async def retry_pending(self) -> None:
        """Повторная отправка пиков, если в игре приём открылся позже, чем в боте."""
        for uid,(_,ts) in list(self.pending_codes.items()):
            if time.time()-ts>900: self.pending_codes.pop(uid,None)
        if not self.enabled or self.queue:
            return
        links = await self.ctx.db.get_steam_links(self.major, pending_only=True)
        for link in links:
            for key in list((link.get("pending") or {}).keys()):
                stage = self.ctx.snapshot.stages.get(key)
                if stage is None or not stage.is_open():
                    continue
                try:
                    await self.sync_user(link["user_id"], "push", key)
                except SteamError as exc:
                    log.info("Steam retry: запрос не выполнен")
                await asyncio.sleep(1.0)

    # --------------------------------------------------------- for UI
    async def user_state(self, uid: int) -> dict[str, Any]:
        if not self.enabled:
            return self.state_of(None)
        return self.state_of(await self.ctx.db.steam_state(self.major, uid, bool(self.queue)))

    def state_of(self, rows: dict[str, Any] | None) -> dict[str, Any]:
        """The Steam part of the Mini App state from the player's rows: Database.steam_state(), or
        the "steam" part of Database.player_state() read with the rest of the state (1.4.1: one
        round trip to the database per open). ``rows`` is not needed while Steam is not set up."""
        state: dict[str, Any] = {"enabled": self.enabled, "help_url": HELP_URL,
                                 "event": self.event_name or (self.layout.name if self.layout else None)}
        if not self.enabled:
            return state
        link = rows["link"]
        if link is None:
            state["linked"] = False
            # v1.4.0: a Steam code works for one Major only. Someone linked for an earlier
            # Major is told that a new code is needed; the link to their own profile fills the
            # profile field (the Mini App builds it from previous_steamid since the Release v1.0
            # hotfix). The earlier code is never used for this Major.
            if rows["earlier"] is not None:
                state["relink"] = True
                state["previous_steamid"] = rows["earlier"]
            return state
        state.update({
            "linked": True,
            "steamid": link["steamid"],
            "mark": link.get("mark"),           # 1.5.1 (FA-11): sent back by «Отвязать Steam»
            "persona": link.get("persona"),
            "autosync": link.get("autosync", True),
            "last_sync": link.get("last_sync"),
            "report": link.get("last_report"),
            "code_hint": "••••",
        })
        if self.queue:
            from .steam_queue import LABELS
            jobs=rows["jobs"] or {}
            state['jobs']=jobs
            state['imports']=rows["imports"] or {}
            state['last_success']=link.get('last_sync')
            report=dict(state.get('report') or {})
            stages=dict(report.get('stages') or {})
            for sk,j in jobs.items():
                if j['status']=='retry_wait' and j.get('last_error_code')==WAIT_CODE:
                    stages[sk]={'status':PENDING,'text':WAIT_TEXT}     # 1.4.0 fix 9
                elif j['status']=='failed' and j.get('last_error_code')==CONFLICT:
                    # Release v1.0 (BUG-56): a conflict reads as a conflict, with its own text, not as an error.
                    stages[sk]={'status':CONFLICT,'text':j.get('last_error') or STATUS_TEXT[CONFLICT]}
                elif j['status']!='success':
                    stages[sk]={'status':j['status'],'text':LABELS[j['status']]+(' · '+j['last_error'] if j.get('last_error') else '')}
            report['stages']=stages
            state['report']=report
        return state
