"""Настройки: переменные окружения (.env) и описание мажора (major.json)."""
from __future__ import annotations

import json
import logging
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent

STAGE_KEYS = ("stage1", "stage2", "stage3", "playoffs")
SWISS_STAGES = ("stage1", "stage2", "stage3")
STAGE_TITLES = {
    "stage1": "Stage 1",
    "stage2": "Stage 2",
    "stage3": "Stage 3",
    "playoffs": "Плей-офф",
}
STAGE_SHORT = {"stage1": "S1", "stage2": "S2", "stage3": "S3", "playoffs": "ПО"}

_EVENT_ID_RE = re.compile(r"/events/(\d+)")
# Release v1.0 (BUG-93): the key of a Major follows the rule of the archive API (webapp.MAJOR_KEY_RE):
# 1–120 characters, no «/» and no control characters. Before, major.json took any key, and the
# archive pages of a Major whose key had a «/» answered «Мажор не найден в архиве».
MAJOR_KEY_RE = re.compile(r"[^\x00-\x1f\x7f/]{1,120}")
# Release v1.0 (BUG-90): the pass threshold of a Swiss stage, out of its 10 forecasts.
THRESHOLD_MIN, THRESHOLD_MAX, THRESHOLD_DEFAULT = 1, 10, 5
# Release v1.0 (BUG-121): the latest moment a date in major.json may name (31.12.9999, the last
# date the bot can show). Infinity, NaN and anything later are refused.
MAX_TIMESTAMP = 253402300799.0


def load_dotenv(path: Path) -> None:
    """Минимальный загрузчик .env (без внешних зависимостей).

    Уже заданные переменные окружения не перезаписываются.
    """
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key:
            os.environ.setdefault(key, value)


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "on", "да")


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        log.warning("Переменная %s не число, использую %s", name, default)
        return default


def _bounded(name,default,low,high):
    value=_env_int(name,default)
    if not low<=value<=high:
        raise SystemExit(f"{name}: допустимый диапазон {low}–{high}")
    return value


def _env_str(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip()


def _path(value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else BASE_DIR / p


def parse_event_id(value: Any) -> int | None:
    """Достаёт id события HLTV из числа, строки с числом или ссылки.

    1.5.1 (FA-14, Xel's A11, A12): True is no number (it was event 1), and only the digits 0-9
    make one: «²» raised ValueError out of the reading of major.json."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value < 10 ** 12 else None
    text = str(value).strip()
    match = text if text.isascii() and text.isdigit() else None
    if match is None:
        found = _EVENT_ID_RE.search(text)
        match = found.group(1) if found and found.group(1).isascii() else None
    if not match or len(match) > 12:
        return None
    return int(match) or None


def parse_datetime(value: Any) -> float | None:
    """ISO-дата ('2026-12-02T10:00:00+03:00') или unix-время -> unix-время (сек).

    Release v1.0 (BUG-121): only a finite moment up to 31.12.9999 is a date. 1e309 in major.json
    became Infinity, which the Mini App could not read in the server's answer; NaN never compared
    with anything. Such a value, and a string of digits that are not ASCII («²»), is no date."""
    if value in (None, "", 0) or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            log.warning("Дата %r не конечна: не учитываю", value)
            return None
        moment = float(value) / 1000.0 if value > 1e11 else float(value)
        if not 0 < moment <= MAX_TIMESTAMP:
            log.warning("Дата %r вне допустимого диапазона: не учитываю", value)
            return None
        return moment
    text = str(value).strip()
    if text.isascii() and text.isdigit():
        return parse_datetime(int(text))
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        log.warning("Не удалось разобрать дату %r (нужен ISO-формат)", value)
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    # 1.5.1 (FA-15, Xel's A13): an ISO date has the range of a number (after 1970, up to the
    # year 9999); «1960-01-01» was taken as a negative moment.
    try:
        moment = dt.timestamp()
    except (OverflowError, OSError, ValueError):
        moment = None
    if moment is None or not 0 < moment <= MAX_TIMESTAMP:
        log.warning("Дата %r вне допустимого диапазона: не учитываю", value)
        return None
    return moment


def exact_name(name: Any) -> str:
    """A team name compared as the same name: letter case, Unicode forms and spaces ignored."""
    import unicodedata
    return " ".join(unicodedata.normalize("NFKC", str(name or "")).casefold().split())


def _bad(text: str) -> SystemExit:
    return SystemExit("major.json: " + text)


def _check_threshold(value: Any) -> int:
    """Release v1.0 (BUG-90): pass_threshold is a whole number from 1 to 10. Before, any number was
    taken: with 0 a stage counted as passed without one correct forecast, and with −3 as well."""
    if value is None:
        return THRESHOLD_DEFAULT
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        value = int(value.strip())
    elif isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    if type(value) is not int or not THRESHOLD_MIN <= value <= THRESHOLD_MAX:
        raise _bad(f"pass_threshold — целое число от {THRESHOLD_MIN} до {THRESHOLD_MAX}")
    return value


def _check_manual(raw: Any) -> dict[str, dict[str, Any]]:
    """Release v1.0 (BUG-139, BUG-140, BUG-121): the fields of «manual» have the types the snapshot
    builder reads. Before, «teams»: 16 or «results»: 5 passed the check and every build of the
    snapshot failed with TypeError; a roster with one team twice opened the stage for on-time
    forecasts; a lock_at of 1e309 reached the Mini App as Infinity. Unknown stages and fields
    are ignored, as before; an empty value means «not set»."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _bad("manual — объект со стадиями stage1, stage2, stage3, playoffs")
    manual: dict[str, dict[str, Any]] = {}
    for stage, value in raw.items():
        if stage not in STAGE_KEYS or value is None:
            continue
        if not isinstance(value, dict):
            raise _bad(f"manual.{stage} — объект с полями teams, lock_at, results")
        where = f"manual.{stage}"
        teams = value.get("teams")
        if teams is not None:
            if not isinstance(teams, list) or any(not isinstance(t, str) for t in teams):
                raise _bad(f"{where}.teams — список названий команд")
            names = [t.strip() for t in teams if t.strip()]
            limit = 8 if stage == "playoffs" else 16
            if len(names) > limit:
                raise _bad(f"{where}.teams — не больше {limit} команд, указано {len(names)}")
            if len({exact_name(t) for t in names}) != len(names):
                raise _bad(f"{where}.teams — команда указана дважды")
        results = value.get("results")
        if results is not None:
            if not isinstance(results, list):
                raise _bad(f"{where}.results — список вида [\"Победитель > Проигравший\"]")
            for item in results:
                if isinstance(item, str):
                    left, sep, right = item.partition(">")
                    ok = bool(sep and left.strip() and right.strip())
                elif isinstance(item, dict):
                    ok = all(isinstance(item.get(k), str) and item[k].strip() for k in ("winner", "loser"))
                else:
                    ok = False
                if not ok:
                    raise _bad(f"{where}.results — результат {item!r} не вида \"Победитель > Проигравший\"")
        bracket = value.get("bracket")
        if bracket is not None:
            if not isinstance(bracket, list):
                raise _bad(f"{where}.bracket — список из четырёх пар команд")
            if bracket:
                flat = [t for pair in bracket if isinstance(pair, list) for t in pair]
                if (len(bracket) != 4 or any(not isinstance(p, list) or len(p) != 2 for p in bracket)
                        or any(not isinstance(t, str) or not t.strip() for t in flat)
                        or len({exact_name(t) for t in flat}) != 8):
                    raise _bad(f"{where}.bracket — четыре пары из восьми разных команд")
        lock = value.get("lock_at")
        if lock not in (None, "", 0):
            if isinstance(lock, bool) or not isinstance(lock, (str, int, float)) or parse_datetime(lock) is None:
                raise _bad(f"{where}.lock_at — дата в ISO-формате (2026-12-02T10:00:00+03:00)")
        manual[stage] = value
    return manual


def _check_events(raw: Any) -> dict[str, int]:
    """Release v1.0 (BUG-141): one HLTV event cannot be two Swiss stages. Before, the same event
    for Stage 1 and Stage 2 was taken, and every match of it was counted in both stages. Only
    Stage 3 and the playoff may share an event (one HLTV event for both, as major.json says)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _bad("hltv_events — объект со стадиями stage1, stage2, stage3, playoffs")
    events: dict[str, int] = {}
    for stage, value in raw.items():
        if stage in STAGE_KEYS:
            if value is None or value is False or value == "" or (type(value) is int and value == 0):
                continue                                            # not set: the bot finds it
            # 1.5.1 (FA-14, Xel's A12): a number or a link; true, a fraction, a list are refused.
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise _bad(f"hltv_events.{stage} — номер события HLTV (целое число) или ссылка на него")
            event_id = parse_event_id(value)
            if event_id:
                events[stage] = event_id
    clash = shared_events(events)
    if clash:
        raise _bad("одно событие HLTV указано для " + " и ".join(STAGE_TITLES[k] for k in clash)
                   + "; общим может быть только событие Stage 3 и плей-офф")
    return events


def _check_keywords(raw: Any) -> list:
    """1.5.1 (FA-14, Xel's A11): hltv_keywords is a list of words; a number there raised TypeError
    out of /reload, which answers only a refusal of major.json."""
    if raw is None:
        return []
    if not isinstance(raw, list) or any(isinstance(k, bool) or not isinstance(k, (str, int)) for k in raw):
        raise _bad("hltv_keywords — список слов, например [\"singapore\", \"major\"]")
    return raw


def _check_steam(raw: Any) -> tuple[dict[str, Any], int | None]:
    """1.5.1 (FA-14, Xel's A11): the block «steam» with its types checked: event_id a whole number
    (0 or empty: the bot finds the event), aliases and group_kinds objects. Before, a list or a
    number there and an endless event_id raised TypeError, AttributeError or OverflowError."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise _bad("steam — объект с полями event_id, aliases, group_kinds")
    value = raw.get("event_id")
    if value is None or value is False or value == "" or (type(value) is int and value == 0):
        event = None
    else:
        text = str(value).strip() if isinstance(value, (int, str)) and not isinstance(value, bool) else ""
        if not (text.isascii() and text.isdigit() and len(text) <= 12):
            raise _bad("steam.event_id — номер события Pick'em в Steam, целое число (0 — бот найдёт сам)")
        event = int(text) or None
    for field_name in ("aliases", "group_kinds"):
        if raw.get(field_name) is not None and not isinstance(raw.get(field_name), dict):
            raise _bad(f"steam.{field_name} — объект {{\"…\": \"…\"}}")
    return {"aliases": raw.get("aliases") or {}, "group_kinds": raw.get("group_kinds") or {}}, event


def shared_events(events: dict[str, int]) -> tuple[str, str] | None:
    """Release v1.0 (BUG-141): the first two stages that name the same HLTV event, except Stage 3
    and the playoff (they may share one), or None."""
    keys = [k for k in STAGE_KEYS if events.get(k)]
    for i, first in enumerate(keys):
        for second in keys[i + 1:]:
            if events[first] == events[second] and {first, second} != {"stage3", "playoffs"}:
                return first, second
    return None


@dataclass
class Settings:
    bot_token: str = field(repr=False)
    admin_ids: frozenset[int] = frozenset()
    webapp_url: str | None = None
    tunnel: str = "auto"
    web_host: str = "0.0.0.0"
    web_port: int = 8080
    db_path: Path = field(default_factory=lambda: BASE_DIR / "data" / "bot.db")
    major_config: Path = field(default_factory=lambda: BASE_DIR / "major.json")
    timezone: str = "Europe/Moscow"
    refresh_live: int = 180
    refresh_idle: int = 900
    hltv_timeout: int = 30
    hltv_retries: int = 3
    steam_timeout: int = 20
    steam_retries: int = 4
    steam_workers: int = 1
    steam_request_interval: int = 2
    hltv_proxy: str | None = field(default=None, repr=False)
    flaresolverr_url: str | None = None
    hltv_impersonate: str = "chrome"
    show_picks_before_lock: bool = True
    notify_group_on_pick: bool = True
    remind_before: int = 3600
    init_data_max_age: int = 86400
    log_level: str = "INFO"
    steam_api_key: str | None = field(default=None, repr=False)
    steam_encryption_key: str | None = field(default=None, repr=False)
    steam_encryption_key_file: Path | None = None
    backup_interval_hours: int = 24
    backup_keep: int = 7
    group_cleanup: bool = True
    cleanup_results: bool = False
    inline_mode: str = "auto"
    inline_chat_mode: str = "quiet"
    inline_menu_pictures: bool = False    # 1.4.0 fix 11: ready card pictures in the classic inline menu
    group_message_mode: str = "quiet"
    group_miniapp: str = "auto"
    miniapp_short_name: str | None = None
    cloudflared_token: str | None = field(default=None, repr=False)

    admin_web_enabled: bool = False
    admin_auth_max_age: int = 900
    share_image_enabled: bool = False
    share_media_chat_id: int = 0
    share_cache_days: int = 30
    share_cache_rows: int = 10000
    notify_stage_open: bool = True

    match_data_mode: str = "auto"
    pandascore_api_token: str | None = field(default=None, repr=False)
    pandascore_timeout: int = 15
    pandascore_budget: int = 1000
    source_recovery_successes: int = 2

    @property
    def pick_notifications(self) -> bool:
        return self.group_message_mode == "classic" and self.notify_group_on_pick

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(BASE_DIR / ".env")
        token = (os.getenv("BOT_TOKEN") or "").strip()
        if not token or token.startswith("123456789:"):
            raise SystemExit(
                "BOT_TOKEN не задан. Скопируйте .env.example в .env и впишите токен от @BotFather."
            )
        admins: set[int] = set()
        parts = [p for p in re.split(r"[,\s;]+", os.getenv("ADMIN_IDS", "")) if p]
        if all(re.fullmatch(r"[0-9]{1,19}", p) and 0 < int(p) < 2**63 for p in parts):
            admins = {int(p) for p in parts}
        elif parts:
            log.warning("ADMIN_IDS: invalid configuration; administrator access disabled")
        webapp_url = _env_str("WEBAPP_URL")
        def quiet_mode(name):
            value = (_env_str(name, "quiet") or "quiet").lower()
            if value not in ("quiet", "classic"):
                log.warning("%s: invalid setting, using quiet", name)
                return "quiet"
            return value
        mode = (_env_str("MATCH_DATA_MODE", "auto") or "auto").lower()
        if mode not in ("auto", "hltv", "pandascore"):
            raise SystemExit("MATCH_DATA_MODE: ожидается auto, hltv или pandascore")
        return cls(
            bot_token=token,
            match_data_mode=mode,
            pandascore_api_token=_env_str("PANDASCORE_API_TOKEN"),
            pandascore_timeout=_bounded("PANDASCORE_TIMEOUT_SECONDS",15,3,60),
            pandascore_budget=_bounded("PANDASCORE_REQUESTS_PER_HOUR",1000,1,10000),
            source_recovery_successes=_bounded("SOURCE_RECOVERY_SUCCESSES",2,2,5),
            admin_ids=frozenset(admins),
            admin_web_enabled=_env_bool("ADMIN_WEB_ENABLED", False),
            admin_auth_max_age=_bounded("ADMIN_AUTH_MAX_AGE",900,300,3600),
            share_image_enabled=_env_bool("SHARE_IMAGE_ENABLED", False),
            share_media_chat_id=_env_int("SHARE_MEDIA_CHAT_ID",0),
            share_cache_days=_bounded("SHARE_CACHE_DAYS",30,1,90),
            share_cache_rows=_bounded("SHARE_CACHE_ROWS",10000,10,10000),
            webapp_url=webapp_url,
            tunnel=(_env_str("TUNNEL", "auto") or "auto").lower(),
            web_host=_env_str("WEB_HOST", "0.0.0.0") or "0.0.0.0",
            web_port=_env_int("WEB_PORT", 8080),
            db_path=_path(_env_str("DB_PATH", "data/bot.db") or "data/bot.db"),
            major_config=_path(_env_str("MAJOR_CONFIG", "major.json") or "major.json"),
            timezone=_env_str("TIMEZONE", "Europe/Moscow") or "Europe/Moscow",
            refresh_live=max(60, _env_int("HLTV_REFRESH_LIVE", 180)),
            refresh_idle=max(120, _env_int("HLTV_REFRESH_IDLE", 900)),
            hltv_timeout=_bounded("HLTV_TIMEOUT",30,5,90),
            hltv_retries=_bounded("HLTV_RETRIES",3,1,6),
            steam_timeout=_bounded("STEAM_TIMEOUT",20,5,60),
            steam_retries=_bounded("STEAM_RETRIES",4,0,8),
            steam_workers=_bounded("STEAM_WORKERS",1,1,2),
            steam_request_interval=_bounded("STEAM_REQUEST_INTERVAL",2,1,30),
            hltv_proxy=_env_str("HLTV_PROXY"),
            flaresolverr_url=_env_str("FLARESOLVERR_URL"),
            hltv_impersonate=_env_str("HLTV_IMPERSONATE", "chrome") or "chrome",
            show_picks_before_lock=_env_bool("SHOW_PICKS_BEFORE_LOCK", True),
            notify_group_on_pick=_env_bool("NOTIFY_GROUP_ON_PICK", True),
            remind_before=max(0, _env_int("REMIND_BEFORE_MINUTES", 60)) * 60,
            init_data_max_age=max(300, _env_int("INIT_DATA_MAX_AGE", 86400)),
            log_level=(_env_str("LOG_LEVEL", "INFO") or "INFO").upper(),
            steam_api_key=_env_str("STEAM_API_KEY"),
            steam_encryption_key=_env_str("STEAM_ENCRYPTION_KEY"),
            steam_encryption_key_file=_path(_env_str("STEAM_ENCRYPTION_KEY_FILE")) if _env_str("STEAM_ENCRYPTION_KEY_FILE") else None,
            backup_interval_hours=max(1,_env_int("BACKUP_INTERVAL_HOURS",24)),
            backup_keep=max(1,_env_int("BACKUP_KEEP",7)),
            group_cleanup=_env_bool("GROUP_CLEANUP", True),
            cleanup_results=_env_bool("CLEANUP_RESULTS", False),
            inline_chat_mode=quiet_mode("INLINE_CHAT_MODE"),
            inline_menu_pictures=_env_bool("INLINE_MENU_PICTURES", False),
            group_message_mode=quiet_mode("GROUP_MESSAGE_MODE"),
            inline_mode=(_env_str("INLINE_MODE", "auto") or "auto").lower(),
            group_miniapp=(_env_str("GROUP_MINIAPP", "auto") or "auto").lower(),
            miniapp_short_name=(_env_str("MINIAPP_SHORT_NAME") or "").strip("/") or None,
            cloudflared_token=_env_str("CLOUDFLARED_TOKEN"),
        )


@dataclass
class MajorConfig:
    """Описание мажора. Хранится в major.json, чтобы на следующий мажор
    достаточно было поменять название и ключевые слова."""

    key: str
    name: str
    hltv_keywords: list[str] = field(default_factory=list)
    hltv_events: dict[str, int] = field(default_factory=dict)
    manual: dict[str, dict[str, Any]] = field(default_factory=dict)
    pass_threshold: int = 5
    # Steam Pick'em: id события Valve (0 — найти автоматически), сопоставление названий команд
    steam_event_id: int | None = None
    steam_aliases: dict[str, str] = field(default_factory=dict)
    steam_group_kinds: dict[int, str] = field(default_factory=dict)

    pandascore_series_id: int | None = None
    pandascore_tournaments: dict[str, int] = field(default_factory=dict)
    pandascore_team_ids: dict[int, str] = field(default_factory=dict)
    pandascore_match_ids: dict[str, dict[int, int]] = field(default_factory=dict)
    pandascore_playoff_roles: dict[int, str] = field(default_factory=dict)
    verified_corrections: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MajorConfig":
        key = str(data.get("key") or "").strip()
        name = str(data.get("name") or "").strip()
        if not key:
            raise SystemExit("В major.json не задан ключ мажора (поле \"key\").")
        if not MAJOR_KEY_RE.fullmatch(key):
            raise _bad("ключ мажора (key) — до 120 символов, без «/» и управляющих символов")
        events = _check_events(data.get("hltv_events"))
        manual = _check_manual(data.get("manual"))
        keywords = [str(k).strip().lower() for k in _check_keywords(data.get("hltv_keywords")) if str(k).strip()]
        threshold = _check_threshold(data.get("pass_threshold", THRESHOLD_DEFAULT))
        steam, steam_event = _check_steam(data.get("steam"))
        aliases = {str(k).strip(): str(v).strip() for k, v in steam["aliases"].items()
                   if str(k).strip() and str(v).strip()}
        kinds: dict[int, str] = {}
        for gid, kind in steam["group_kinds"].items():
            gid = str(gid).strip()
            if gid.isascii() and gid.isdigit() and len(gid) <= 20 and str(kind) in ("3-0", "adv", "0-3", "qf", "sf", "final"):
                kinds[int(gid)] = str(kind)
        ps = data.get("pandascore") or {}
        def positive(v):
            return type(v) is int and v > 0
        try:
            tournaments = {k:v for k,v in ps.get("tournaments",{}).items() if k in STAGE_KEYS and positive(v)}
            if len(set(tournaments.values())) != len(tournaments): raise ValueError
            team_ids = {int(k):str(v).strip() for k,v in ps.get("team_ids",{}).items()}
            match_ids = {s:{int(k):int(v) for k,v in rows.items()} for s,rows in ps.get("match_ids",{}).items() if s in STAGE_KEYS}
            roles = {int(k):v for k,v in ps.get("playoff_roles",{}).items()}
            if any(k<=0 or not v for k,v in team_ids.items()) or any(k<=0 or v not in ("qf","sf","final","third_place") for k,v in roles.items()): raise ValueError
            if any(k<=0 or v==0 for rows in match_ids.values() for k,v in rows.items()): raise ValueError
            corrections=data.get("verified_corrections",[])
            if not isinstance(corrections,list) or len(corrections)>100: raise ValueError
            for c in corrections:
                if not isinstance(c,dict) or c.get("stage") not in STAGE_KEYS or c.get("provider") not in ("hltv","pandascore") or type(c.get("canonical_id")) is not int or not positive(c.get("external_id")) or not isinstance(c.get("reason"),str) or not 1<=len(c["reason"].strip())<=300: raise ValueError
                # Release v1.0 (BUG-44): the loop variable has its own name. It was ``key`` and
                # overwrote the major key read above, so one correction renamed the major to "new".
                for side in ("old","new"):
                    fact=c.get(side)
                    if not isinstance(fact,dict) or not isinstance(fact.get("winner"),str) or "scores" not in fact: raise ValueError
                    scores=fact["scores"]
                    if scores is not None and (not isinstance(scores,dict) or len(scores)!=2 or any(type(x) is not int or x<0 for x in scores.values())): raise ValueError
            if len({(c["stage"],c["provider"],c["external_id"]) for c in corrections})!=len(corrections): raise ValueError
        except (AttributeError, ValueError, TypeError):
            raise SystemExit("major.json: некорректный PandaScore mapping") from None
        return cls(
            key=key,
            pandascore_series_id=ps.get("series_id") if positive(ps.get("series_id")) else None,
            pandascore_tournaments=tournaments,
            pandascore_team_ids=team_ids,
            pandascore_match_ids=match_ids,
            pandascore_playoff_roles=roles,
            verified_corrections=corrections,
            name=name or key,
            hltv_keywords=keywords,
            hltv_events=events,
            manual=manual,
            pass_threshold=threshold,
            steam_event_id=steam_event,
            steam_aliases=aliases,
            steam_group_kinds=kinds,
        )

    @property
    def has_manual_data(self) -> bool:
        return any(v.get("teams") or v.get("results") or v.get("bracket") for v in self.manual.values())

    @classmethod
    def load(cls, path: Path) -> "MajorConfig":
        if not path.exists():
            raise SystemExit(f"Не найден файл конфигурации мажора: {path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise SystemExit(f"Ошибка в {path.name}: {exc}") from exc
        return cls.from_dict(data)
