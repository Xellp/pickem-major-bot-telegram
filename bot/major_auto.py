"""Conservative HLTV discovery of the next Major. Never transfer picks or Steam codes.
v1.4.0: the finished Major is frozen for the archive right before the switch."""
from __future__ import annotations
import asyncio
import json
import logging
import re
import time

from release_update import MAJOR_RESTART
from .config import MajorConfig
from .hltv import EXCLUDE_SLUG_WORDS, STAGE_SLUG_RE
from .major import FINISHED, LIVE

log = logging.getLogger(__name__)
ACTIVE_KEY = "global:active_major"
ENABLED_KEY = "global:major_auto"
# Release v1.0 (BUG-105): the record of the running Major is kept twice (the record, then its copy),
# and a damaged record is kept as it was before it is replaced. An older build ignores these keys.
ACTIVE_COPY_KEY = "global:active_major:copy"
ACTIVE_DAMAGED_KEY = "global:active_major:damaged:"    # + unix time: the damaged text as it was
# Release v1.0 (BUG-26): the owner was reminded that the second source has no tournaments of this Major.
PANDA_REMINDED_KEY = "global:major_auto_pandascore:"   # + Major key
# What the owner should know about the record of the running Major, shown with the result in /status.
NOTES: list[str] = []
DAY = 86400
ORGANIZERS = {"pgl", "iem", "intel", "extreme", "masters", "starladder", "blast",
              "blasttv", "tv", "esl", "major", "firemajor", "perfect", "world", "cs2", "cs", "championship"}


def _active(raw: str | None) -> tuple[dict | None, MajorConfig | None, str | None]:
    """A stored record of the running Major: (record, its configuration, None) or (None, None, why
    not in words)."""
    if raw is None:
        return None, None, "записи нет"
    try:
        data = json.loads(raw)
        if not (isinstance(data, dict) and type(data.get("seed_key")) is str and isinstance(data.get("config"), dict)):
            return None, None, "запись не содержит мажора"
        return data, MajorConfig.from_dict(data["config"]), None
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None, None, "текст записи не читается"
    except SystemExit:
        return None, None, "настройки мажора в записи неверны"


async def _forget_active(db) -> None:
    await db.delete_setting(ACTIVE_KEY)
    await db.delete_setting(ACTIVE_COPY_KEY)


async def save_active(db, record: dict) -> None:
    """Release v1.0 (BUG-105): the record of the running Major, then its copy. A stop between the
    two writes leaves the new record (the next start writes its copy); a stop before the first
    one leaves the previous Major running, and «Автопереход» switches again."""
    raw = json.dumps(record, ensure_ascii=False)
    await db.set_setting(ACTIVE_KEY, raw)
    await db.set_setting(ACTIVE_COPY_KEY, raw)


async def load_active_major(db, seed: MajorConfig) -> MajorConfig:
    """The Major to run: the one «Автопереход» switched to (``global:active_major``) while major.json
    still names the Major it switched from (``seed``); a different key in major.json is an explicit
    owner override.

    Release v1.0 (BUG-105): a damaged record no longer sends the bot back to the Major of major.json,
    that is to the previous one. The damaged text is kept (``global:active_major:damaged:<time>``),
    the copy written with the record takes its place, and the owner sees why (log, /status). Without
    a readable copy the bot does not start on a Major it already archived: it stops and says what
    to do (raises SystemExit); a Major of major.json that is not in the archive is started with a
    warning (the owner has named the next Major there)."""
    NOTES.clear()
    raw = await db.get_setting(ACTIVE_KEY)
    copy_raw = await db.get_setting(ACTIVE_COPY_KEY)
    if raw is None and copy_raw is None:
        # 1.5.1 (Xel's A10, advice of the full audit): no record and no copy happen only after a hand edit
        # of the database or the restore of a very old copy; the bot starts on major.json as before, and
        # when that Major is already in the archive the owner is told (log, /status).
        if await db._q("SELECT 1 FROM archive_majors WHERE major=? LIMIT 1", (seed.key,)):
            note = (f"записи активного мажора нет, а мажор {seed.name or seed.key} из major.json уже в архиве: "
                    "проверьте major.json (ключ и название следующего мажора)")
            log.warning("Мажор: %s", note)
            NOTES.append(note)
        return seed
    data, cfg, reason = _active(raw)
    if data is not None:
        if data["seed_key"] != seed.key:
            await _forget_active(db)            # a different key in major.json is an explicit owner override
            return seed
        if copy_raw != raw:
            await db.set_setting(ACTIVE_COPY_KEY, raw)    # written by an older build: the copy starts now
        return cfg
    copy, copy_cfg, copy_reason = _active(copy_raw)
    if raw is not None:
        kept = await db.get_settings_prefix(ACTIVE_DAMAGED_KEY)
        if raw not in kept.values():
            now = int(time.time())
            while ACTIVE_DAMAGED_KEY + str(now) in kept:
                now += 1
            await db.set_setting(ACTIVE_DAMAGED_KEY + str(now), raw)
    if copy is not None:
        if copy["seed_key"] != seed.key:
            await _forget_active(db)            # major.json names another Major: the owner's override
            return seed
        await db.set_setting(ACTIVE_KEY, copy_raw)
        note = (f"запись активного мажора была повреждена ({reason}); восстановлена из копии, "
                f"мажор {copy_cfg.name or copy_cfg.key}")
        log.warning("Мажор: %s. Прежний текст записи сохранён в базе (%s…)", note, ACTIVE_DAMAGED_KEY)
        NOTES.append(note)
        return copy_cfg
    archived = await db._q("SELECT 1 FROM archive_majors WHERE major=? LIMIT 1", (seed.key,))
    if archived:
        log.error("Мажор: запись активного мажора повреждена (%s), копии нет (%s). В major.json указан мажор %s, "
                  "который уже в архиве: бот не запущен, чтобы не вернуться к прошлому мажору. Что делать: "
                  "восстановите базу из резервной копии (python -m bot.maintenance restore --source … --confirm) "
                  "или укажите в major.json текущий мажор и запустите бота снова.", reason, copy_reason, seed.key)
        raise SystemExit(1)
    note = f"запись активного мажора повреждена ({reason}), копии нет; запущен мажор из major.json ({seed.key})"
    log.warning("Мажор: %s", note)
    NOTES.append(note)
    return seed


def major_main(slug: str) -> bool:
    slug = slug.lower()
    words = slug.split("-")
    return (any(w.endswith("major") for w in words) and bool(re.search(r"(?:^|-)20\d\d(?:-|$)", slug))
            and not STAGE_SLUG_RE.search(slug) and "playoff" not in slug
            and not any(w in f"-{slug}-" for w in EXCLUDE_SLUG_WORDS)
            and not any(w in words for w in ("ranking", "minor", "preview", "qualifiers", "asia",
                                              "europe", "americas", "groups", "wildcard")))


def current_end(ctx, now: float) -> tuple[bool, float | None]:
    """Only a confirmed completed playoff bracket permits automatic transition."""
    snap = ctx.snapshot
    po = snap.stages.get("playoffs")
    event_id = ctx.updater.ev_map.get("playoffs")
    bundle = ctx.updater.bundles.get(event_id)
    page = bundle.page if bundle else None
    end = page.end if page else None
    if not end and po and po.status == FINISHED:
        end = max((m.time or 0 for m in po.matches), default=0) or None
    if po and po.status == FINISHED:
        return True, end
    if any(st.status == LIVE or any(m.live for m in st.upcoming) for st in snap.stages.values()):
        return False, end
    return False, end


async def discover_next(ctx, now: float | None = None) -> dict | None:
    now = time.time() if now is None else now
    if getattr(getattr(ctx,"settings",None),"match_data_mode","auto")=="pandascore": return None
    eligible, previous_end = current_end(ctx, now)
    if not eligible:
        return None
    links = await ctx.hltv.fetch_major_event_links()
    known_ids = set(ctx.updater.ev_map.values())
    main = {e.id: e for e in links if major_main(e.slug) and e.id not in known_ids}
    candidates = []
    # Limit lookups, skip archived years before hitting event pages.
    year = time.gmtime(now).tm_year
    for e in [e for e in main.values() if any(str(y) in e.slug.split("-") for y in (year, year + 1))][:12]:
        if e.slug == ctx.cfg.key or e.name.casefold() == ctx.cfg.name.casefold():
            continue
        page = await ctx.hltv.fetch_event(e.id)
        if not page.start or not page.end or page.end + DAY <= now:
            continue
        if page.slug and page.slug != e.slug:
            continue
        if not re.search(r"major\b", page.name, re.I):
            continue
        if previous_end and page.end <= previous_end:
            continue
        if page.start > now + 45 * DAY:
            continue
        # Require an explicitly linked Stage 1 of this Major (not a qualifier or another event).
        related = {link.id: link for link in [*links, *page.links]
                   if link.slug.startswith(e.slug + "-") and
                   not any(w in f"-{link.slug}-" for w in EXCLUDE_SLUG_WORDS)}
        events = {"playoffs": e.id}
        for link in related.values():
            match = re.fullmatch(re.escape(e.slug) + r"-stage-([123])", link.slug)
            if match:
                events["stage" + match.group(1)] = link.id
        if "stage1" not in events:
            continue
        stage1 = await ctx.hltv.fetch_event(events["stage1"])
        if not stage1.start or (stage1.slug and stage1.slug != e.slug + "-stage-1"):
            continue
        if stage1.start > now + 30 * DAY or stage1.start < now - 21 * DAY:
            continue
        if previous_end and stage1.start <= previous_end:
            continue
        if stage1.start > page.end + DAY:
            continue
        words = [w for w in e.slug.split("-") if w not in ORGANIZERS and not w.endswith("major")]
        candidates.append((stage1.start, {
            "key": e.slug, "name": page.name,
            "hltv_keywords": [*words, "major"], "hltv_events": events,
            "pass_threshold": 5, "steam": {"event_id": 0},
        }))
    return min(candidates, key=lambda item: item[0])[1] if candidates else None


async def steam_imports_pending(ctx) -> bool:
    """The final imports of forecasts from Steam that the switch waits for (the same jobs the
    closing announcement waits for; stream C keeps a player's own request among them, BUG-12)."""
    steam = getattr(ctx, "steam", None)
    if not (steam and getattr(steam, "queue", None)):
        return False
    return bool(await ctx.db._q("SELECT 1 FROM steam_jobs WHERE major_key=? AND operation='pull' AND automatic=1 "
                                "AND status IN ('queued','running','retry_wait') LIMIT 1", (ctx.cfg.key,)))


async def archived_complete(db, key: str) -> bool:
    """Release v1.0 (BUG-02): the Major has a complete entry in the archive (``archive.problems``).
    1.5.1 (FA-04, Xel's A08): and it reads back as frozen (``archive.damage_of``)."""
    rows = await db._q("SELECT complete FROM archive_majors WHERE major=?", (key,))
    if not (rows and rows[0]["complete"]):
        return False
    from . import archive
    return await archive.damage_of(db, key) is None


def panda_missing(ctx) -> bool:
    """Release v1.0 (BUG-26): the second source is in use but the running Major has no PandaScore
    tournaments (a configuration found by «Автопереход» never has them: they are per Major)."""
    settings = getattr(ctx, "settings", None)
    return bool(getattr(settings, "pandascore_api_token", None)
                and getattr(settings, "match_data_mode", "auto") in ("auto", "pandascore")
                and not getattr(ctx.cfg, "pandascore_tournaments", None))


class MajorAuto:
    def __init__(self, ctx, seed_key, restart):
        self.ctx, self.seed_key, self.restart = ctx, seed_key, restart
        self.enabled = True
        self.last_check = 0.0
        self.notes: list[str] = []
        self.result = "проверю, когда завершится текущий мажор"
        self.wake = asyncio.Event()
        self.manual = False
        self._said = ""

    @property
    def result(self) -> str:
        """The last check's result, with what the owner should know about the running Major
        (Release v1.0: a record restored from its copy, BUG-105; PandaScore not set, BUG-26)."""
        notes = [*NOTES, *self.notes]
        return "; ".join([self._result, *notes]) if notes else self._result

    @result.setter
    def result(self, value: str) -> None:
        self._result = value

    async def load(self):
        self.enabled = await self.ctx.db.get_setting(ENABLED_KEY, "on") != "off"
        if self.ctx.cfg.key != self.seed_key and panda_missing(self.ctx):
            note = (f"для мажора {self.ctx.cfg.name or self.ctx.cfg.key} не заданы турниры PandaScore: "
                    "второй источник для него не работает")
            self.notes.append(note)
            log.warning("Автопереход: %s. Укажите в major.json ключ %s, события HLTV из /status и раздел pandascore "
                        "с турнирами стадий, затем перезапустите бота", note, self.ctx.cfg.key)

    async def remind_pandascore(self) -> int:
        """Release v1.0 (BUG-26): after a switch the owner gets one private reminder per Major to set
        PandaScore for it; nothing was said and the second source silently stayed off. Returns how
        many admins were told."""
        cfg = self.ctx.cfg
        if cfg.key == self.seed_key or not panda_missing(self.ctx):
            return 0
        if await self.ctx.db.get_setting(PANDA_REMINDED_KEY + cfg.key):
            return 0
        from aiogram.exceptions import TelegramAPIError
        from . import texts
        text = (f"Автопереход: бот перешёл на «{texts.esc(cfg.name or cfg.key)}». Для этого мажора не заданы турниры "
                "PandaScore, поэтому второй источник данных для него не используется.\n"
                f"Чтобы включить его, укажите в major.json ключ <code>{texts.esc(cfg.key)}</code>, события HLTV из "
                "/status и раздел pandascore с турнирами стадий, затем перезапустите бота.")
        told = 0
        for admin_id in sorted(getattr(self.ctx.settings, "admin_ids", ()) or ()):
            try:
                await self.ctx.bot.send_message(admin_id, text)
                told += 1
            except TelegramAPIError:
                pass                                         # the admin has not written to the bot yet
        if told:
            await self.ctx.db.set_setting(PANDA_REMINDED_KEY + cfg.key, str(int(time.time())))
        return told

    async def set_enabled(self, enabled):
        self.enabled = enabled
        await self.ctx.db.set_setting(ENABLED_KEY, "on" if enabled else "off")
        self.wake.set()

    def trigger(self):
        self.manual = True
        self.wake.set()

    def _wait(self, reason: str) -> None:
        """Release v1.0 (BUG-02): the switch waits; the owner sees why (/status, and the log once per reason)."""
        self.result = f"переход ждёт: {reason}"
        if reason != self._said:
            self._said = reason
            log.warning("Автопереход ждёт: %s", reason)

    async def check(self):
        self.last_check = time.time()
        if not self.enabled:
            self.result = "автопереход выключен"
            return
        if not current_end(self.ctx, self.last_check)[0]:
            self.result = "текущий мажор ещё не завершён или нет подтверждённых дат"
            return
        if await steam_imports_pending(self.ctx):
            self.result = "Ожидаю финальные импорты Steam"
            return
        from . import archive
        # Release v1.0 (BUG-02): the finished Major goes to the archive complete, or there is no switch.
        # Before, an incomplete entry was frozen and the bot moved on: nothing could complete it later.
        issues = archive.problems(self.ctx.snapshot)
        if issues:
            self._wait("итоги мажора для архива неполные (" + "; ".join(issues[:2]) + (" …" if len(issues) > 2 else "") + ")")
            return
        try:
            config = await discover_next(self.ctx, self.last_check)
            if not config:
                self.result = "подтверждённый следующий мажор пока не найден"
                return
            # Recheck after network awaits: never switch on a stale decision.
            if not self.enabled or not current_end(self.ctx, time.time())[0]:
                return
            # Release v1.0 (BUG-13): an import queued during the network wait is waited for too
            # (the queue was looked at only before it, and the Major was frozen without it).
            if await steam_imports_pending(self.ctx):
                self.result = "Ожидаю финальные импорты Steam"
                return
            # v1.4.0: freeze the finished Major for the archive before switching (final snapshot,
            # rules version, everyone's final result). Release v1.0 (BUG-02): the switch happens only
            # when the archive holds the Major complete; otherwise it waits for the next check.
            try:
                await archive.freeze(self.ctx.db, self.ctx.snapshot, self.ctx.cfg.pass_threshold, "auto",
                                     getattr(self.ctx.db, "player_secret", None))
            except Exception as exc:
                log.warning("Архив: мажор не заморожен перед переходом (%s)", type(exc).__name__)
            if not await archived_complete(self.ctx.db, self.ctx.cfg.key):
                # 1.5.1 (FA-04): a damaged entry is named, with the way back
                damage = await archive.damage_of(self.ctx.db, self.ctx.cfg.key)
                if damage:
                    self._wait(f"архив мажора повреждён ({damage}); восстановите его (python -m bot.maintenance "
                               "archive-reopen или archive-correct), переход ждёт")
                else:
                    self._wait("мажор не записан в архив полностью (подробности в журнале бота); повторю при следующей проверке")
                return
            await save_active(self.ctx.db, {"seed_key": self.seed_key, "config": config})
            if self.ctx.steam and self.ctx.steam.event_id:
                await self.ctx.db.set_setting("global:steam_last_event", str(self.ctx.steam.event_id))
            self.result = f"найден {config['name']}; перезапуск"
            log.info(self.result)
            await self.restart(MAJOR_RESTART)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.result = f"ошибка обнаружения ({type(exc).__name__})"
            log.warning("Поиск нового мажора: %s",type(exc).__name__)

    async def run(self):
        await asyncio.sleep(20)
        try:
            await self.remind_pandascore()          # Release v1.0 (BUG-26): polling runs by now
        except Exception as exc:
            log.warning("Автопереход: напоминание о PandaScore не отправлено (%s)", type(exc).__name__)
        while True:
            if self.manual or (self.enabled and time.time() - self.last_check >= 6 * 3600):
                self.manual = False
                await self.check()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=45)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
