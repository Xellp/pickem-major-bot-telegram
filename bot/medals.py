"""1.5.1: «Медаль мажора» and the medal «Администратор» (Xel 2026-12-06 … 2026-12-09, the design in
/design/medals: IMPLEMENTATION.md, medals.html).

Xel's rules:
- one medal per Major, the same for every Major (no event name or branding), with the 11 tasks of the
  CS2 Major Pick'em (``TASKS``): a forecast for any stage; for each Swiss stage all ten forecasts before
  its start and five correct; for the playoffs all seven before the start, two correct quarter-finals,
  a correct semi-final and the correct grand final;
- levels by done tasks: bronze 1, silver 3, gold 7, diamond 11;
- 20 designs; each player gets one at random (uniformly) at the first done task of a Major, stored in
  ``medal_design``; it never changes, through every level and in the archive; the next Major draws anew;
- a forecast may start at any stage of the Major: the tasks of the stages before the player's first
  stage are «пропущено» (grey, not an error) and lower the ceiling (``max_level``: from Stage 1 diamond,
  Stage 2 gold with 9, Stage 3 gold with 7, the playoffs silver with 5);
- every past player gets the medals of the current Major and of every Major in the archive, without
  messages (the first computation of a Major stores its tasks with ``done_at`` 0: «задним числом»);
- the medal «Администратор» (design X «Бастион»): everyone with access to the admin panel.

Rules proposed on the design page and kept:
- tasks count only on-time forecasts (the competitive reader, ``Database._COMPETITIVE``: a forecast
  changed late keeps its on-time version); a late one is «не засчитано»; a forecast taken from the game
  through Steam counts like any saved forecast;
- «пять верных» is always five, whatever pass threshold the owner set;
- a done task is never taken back (rows of ``medal_tasks`` are only added);
- the medal of an archived Major is computed once from its frozen snapshot and then frozen;
- the window «Новый уровень» shows once per level (``medal_design.seen_level``), only for the current Major;
- the global rating shows the level and the number of done tasks, never which tasks (they would tell
  the forecasts); a hidden player shows only the medal of the current Major (no «Администратор», no past
  Majors); rows of ratings show only the level and the design (a 16 px icon);
- no per-team statistics.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any, Iterable

from .config import STAGE_KEYS, SWISS_STAGES
from .major import FINISHED, LIVE, StageData
from .scoring import CORRECT, PENDING, WRONG, evaluate_playoffs, evaluate_swiss

log = logging.getLogger(__name__)

LEVELS = ("none", "bronze", "silver", "gold", "diamond")
NEED = {"none": 0, "bronze": 1, "silver": 3, "gold": 7, "diamond": 11}
TITLES = {"none": "Нет медали", "bronze": "Бронза", "silver": "Серебро", "gold": "Золото", "diamond": "Бриллиант"}
DESIGNS = 20
FIVE = 5                       # «пять верных»: five, whatever the pass threshold
RULES_VERSION = "medal-1"
# id, stage (None = the whole Major), kind, text (as in data.json of the design)
TASKS: tuple[tuple[str, str | None, str, str], ...] = (
    ("T01", None, "any", "Сделайте прогноз на любую стадию мажора"),
    ("T02", "stage1", "made", "Сделайте все десять прогнозов на Stage 1 до его старта"),
    ("T03", "stage1", "five", "Сделайте пять верных прогнозов на Stage 1"),
    ("T04", "stage2", "made", "Сделайте все десять прогнозов на Stage 2 до его старта"),
    ("T05", "stage2", "five", "Сделайте пять верных прогнозов на Stage 2"),
    ("T06", "stage3", "made", "Сделайте все десять прогнозов на Stage 3 до его старта"),
    ("T07", "stage3", "five", "Сделайте пять верных прогнозов на Stage 3"),
    ("T08", "playoffs", "made", "Сделайте все семь прогнозов на плей-офф до его старта"),
    ("T09", "playoffs", "qf", "Сделайте два верных прогноза на четвертьфиналы"),
    ("T10", "playoffs", "sf", "Сделайте верный прогноз на полуфинал"),
    ("T11", "playoffs", "final", "Сделайте верный прогноз на гранд-финал"),
)
TASK_IDS = tuple(t[0] for t in TASKS)
STATES = ("ok", "bad", "wait", "soon", "late", "miss")
REFRESH_SECONDS = 60           # how often the background task looks for new results and forecasts
# 1.5.2 (second audit, FB-03, FB-06): forecasts saved since the last pass are counted by the next one, for
# those players only (a minute at most); every forecast of the Major is read again only when what the tasks
# depend on changes (results, the start of a stage, the stages of the Major: medal_inputs), and a pass that
# took COST_SECONDS or more is not repeated within COST_FACTOR times what it took (50 000 players on
# 0.2 vCPU: about 7-10 s a pass, so at most every 3.5-5 minutes). PICKS_INTERVAL: the least time between
# two full passes caused by more saved forecasts than the bot lists (Database.CHANGED_PLAYERS_MAX).
PICKS_INTERVAL = 300
COST_FACTOR = 30
COST_SECONDS = 1.0
FROZEN_KEY = "medals:frozen:"  # + Major: the medals of an archived Major are computed and frozen
RETRO_KEY = "medals:retro:"    # + Major: the first computation of the Major (the retroactive one) is done
SUMMARY_KEY = "medals:summary"


def level_of(done: int) -> str:
    for name in ("diamond", "gold", "silver", "bronze"):
        if done >= NEED[name]:
            return name
    return "none"


def next_level(level: str) -> str | None:
    i = LEVELS.index(level)
    return LEVELS[i + 1] if i + 1 < len(LEVELS) else None


def _started(stage: StageData | None) -> bool:
    return stage is not None and stage.status in (LIVE, FINISHED)


def evaluate_tasks(stages: dict[str, StageData], picks: dict[str, Any] | None, late: Iterable[str] = (),
                   final: bool = False) -> dict[str, dict[str, Any]]:
    """task id -> {"state", and the numbers the screen words it with} for one player of one Major.

    ``picks``: the player's on-time (competitive) forecasts by stage; ``late``: the stages where the player
    has only a late forecast; ``final``: an archived Major (nothing is pending any more: «идёт» and «ждёт»
    become «не выполнено»). States: ok, bad, wait (results pending), soon (can still be done), late
    (forecast late: «не засчитано»), miss (the stage started before the player's first forecast)."""
    picks = {k: v for k, v in (picks or {}).items() if v}
    late = set(late)
    order = [k for k in STAGE_KEYS if k in stages]
    made = [i for i, k in enumerate(order) if k in picks]
    first = made[0] if made else None
    out: dict[str, dict[str, Any]] = {}

    def missed(key: str) -> bool:
        if key not in stages:
            return True
        if first is None:
            return _started(stages[key])
        return order.index(key) < first

    def without_forecast(key: str) -> dict[str, Any]:
        if key in late:
            return {"state": "late"}
        if missed(key):
            return {"state": "miss"}
        return {"state": "bad" if _started(stages.get(key)) else "soon"}

    for tid, key, kind, _ in TASKS:
        if kind == "any":
            if picks:
                out[tid] = {"state": "ok", "first": order[first]}
            elif any(not _started(stages[k]) for k in order):
                out[tid] = {"state": "soon"}
            else:
                out[tid] = {"state": "late" if late else "bad"}
            continue
        stage = stages.get(key)
        if key not in picks:
            out[tid] = without_forecast(key)
            continue
        if kind == "made":
            out[tid] = {"state": "ok"}
            continue
        if not _started(stage):
            out[tid] = {"state": "soon"}
            continue
        if kind == "five":
            r = evaluate_swiss(picks[key], stage.records, FIVE)
            c, p = r["correct"], r["pending"]
            out[tid] = {"state": "ok" if c >= FIVE else "bad" if c + p < FIVE else "wait",
                        "correct": c, "pending": p, "need": FIVE, "total": r["total"]}
            continue
        r = evaluate_playoffs(picks[key], stage.po)
        if kind == "qf":
            c, p = r["score"]["qf"], r["qf"].count(PENDING)
            out[tid] = {"state": "ok" if c >= 2 else "bad" if c + p < 2 else "wait",
                        "correct": c, "pending": p, "need": 2, "total": len(r["qf"])}
        elif kind == "sf":
            c, p = r["score"]["sf"], r["sf"].count(PENDING)
            out[tid] = {"state": "ok" if c >= 1 else "bad" if c + p < 1 else "wait",
                        "correct": c, "pending": p, "need": 1, "total": len(r["sf"])}
        else:
            out[tid] = {"state": "ok" if r["final"] == CORRECT else "bad" if r["final"] == WRONG else "wait",
                        "correct": 1 if r["final"] == CORRECT else 0, "pending": 1 if r["final"] == PENDING else 0,
                        "need": 1, "total": 1}
    if final:
        for item in out.values():
            if item["state"] in ("wait", "soon"):
                item["state"] = "bad"
    return out


def done_tasks(stages: dict[str, StageData], picks: dict[str, Any] | None) -> set[str]:
    return {tid for tid, item in evaluate_tasks(stages, picks).items() if item["state"] == "ok"}


def ceiling(states: dict[str, dict[str, Any]]) -> str:
    """The highest level still reachable after a late start: the tasks of the stages that began before the
    player's first forecast (or that the Major does not have) cannot be done."""
    return level_of(len(TASK_IDS) - sum(1 for item in states.values() if item["state"] in ("miss",)))


def best_level(states: dict[str, dict[str, Any]], done: set[str]) -> str:
    """The highest level still reachable: done tasks plus those that can still be done."""
    return level_of(len(done | {t for t, item in states.items() if item["state"] in ("ok", "wait", "soon")}))


def draw_design() -> int:
    return secrets.randbelow(DESIGNS) + 1


def _stage_copy(stage: StageData) -> StageData:
    from .rating import _stage_copy as copy
    return copy(stage)


# 1.5.3 (third audit, FC-04): the playoff fields the tasks read (scoring.evaluate_playoffs) and whether the
# playoffs have begun; not the time of the first quarterfinal (first_time) or where the bracket came from.
PLAYOFF_RESULT_FIELDS = ("qf_winners", "finalists", "final", "eliminated", "played", "started")


def medal_inputs(snap) -> tuple[Any, ...]:
    """1.5.2: what the tasks of a Major depend on besides forecasts: its stages, whether each has started,
    the Swiss records and the playoff results. A new time of a match, a new logo or a corrected team name
    changes the snapshot's revision, not this (1.5.3: also the time of the first playoff match)."""
    import json
    out = []
    for key in STAGE_KEYS:
        stage = snap.stages.get(key)
        if stage is None:
            continue
        po = stage.po if isinstance(stage.po, dict) else {}
        results = {k: po.get(k) for k in PLAYOFF_RESULT_FIELDS if k in po}
        out.append((key, _started(stage), tuple(sorted((str(k), tuple(v)) for k, v in (stage.records or {}).items())),
                    json.dumps(results, sort_keys=True, default=str)))
    return tuple(out)


def compute_all(stages: dict[str, StageData], all_picks: dict[str, dict[int, Any]]) -> dict[int, set[str]]:
    """Pure: the done tasks of every player with an on-time forecast (runs in a thread)."""
    players: dict[int, dict[str, Any]] = {}
    for key, by_user in (all_picks or {}).items():
        for uid, forecast in (by_user or {}).items():
            if forecast:
                players.setdefault(uid, {})[key] = forecast
    return {uid: done_tasks(stages, picks) for uid, picks in players.items()}


@dataclass
class Medal:
    done: frozenset[str]
    design: int | None
    seen: int = 0

    @property
    def level(self) -> str:
        return level_of(len(self.done))

    def row(self) -> dict[str, Any] | None:
        """What a rating row shows: the level and the design, nothing else; None without a medal."""
        if not self.done or not self.design:
            return None
        return {"level": self.level, "design": self.design}


class MedalService:
    """Medals of the current Major (cached) and of the archive, recomputed in the background."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.major: str | None = None
        self.medals: dict[int, Medal] = {}
        self.loaded = False
        self.state: tuple[Any, ...] | None = None
        self.computed_at = 0.0
        self.cost = 0.0
        self.running = False
        self.last_error: str | None = None
        self.summary: dict[str, Any] | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------- the cache of the current Major
    async def _ensure(self) -> None:
        key = self.ctx.snapshot.key
        if self.loaded and self.major == key:
            return
        medals = await load_medals(self.ctx.db, key)
        self.major, self.medals, self.loaded = key, medals, True

    async def of(self, uid: int) -> Medal | None:
        await self._ensure()
        return self.medals.get(int(uid))

    async def rows(self, uids: Iterable[int]) -> dict[int, dict[str, Any]]:
        """uid -> {level, design} of the players who have a medal of the current Major."""
        await self._ensure()
        result = {}
        for uid in uids:
            medal = self.medals.get(uid)
            row = medal.row() if medal else None
            if row:
                result[uid] = row
        return result

    # ------------------------------------------------------------- computation
    async def record(self, major: str, found: dict[int, set[str]], retro: bool = False,
                     seen_level: int | None = None) -> dict[int, Medal]:
        """Stores the done tasks not stored yet and draws the design of a player's first medal of the
        Major. Returns the medals of the players whose tasks changed."""
        cached = self.medals if major == self.major and self.loaded else None
        if cached is not None:
            found = {uid: done for uid, done in found.items()
                     if done and not done <= (cached[uid].done if uid in cached else frozenset())}
        else:
            found = {uid: done for uid, done in found.items() if done}
        if not found:
            return {}
        changed = await self.ctx.db.medal_record(major, found, 0 if retro else int(time.time()), seen_level)
        if cached is not None:
            cached.update(changed)
        return changed

    async def refresh(self, force: bool = False) -> bool:
        """Computes the medals of the current Major when results or forecasts changed, and freezes those of
        archived Majors not frozen yet. True when something was computed.

        1.5.2 (second audit, FB-03, FB-06): a full pass (every forecast of the Major) runs at the first
        refresh, for a new Major, and when medal_inputs change, at most every COST_FACTOR times its cost when
        it costs COST_SECONDS or more; otherwise only the players who saved forecasts since the last pass
        are computed, so a new forecast counts within a minute (REFRESH_SECONDS)."""
        if self._lock.locked() and not force:
            return False
        async with self._lock:
            did = await self._freeze_archive(force)
            snap = self.ctx.snapshot
            state = (snap.key, medal_inputs(snap))
            db = self.ctx.db
            pending = getattr(db, "changed_players", lambda major: set())
            full = force or self.state is None or self.state[0] != snap.key or self.state != state
            if full and not force and self.state is not None and self.state[0] == snap.key \
                    and self.cost >= COST_SECONDS and time.time() - self.computed_at < COST_FACTOR * self.cost:
                full = False                       # results changed: the full pass waits, saved forecasts do not
            players = None if full else pending(snap.key)
            if players is None and not full:
                # More saved forecasts than the bot lists: a full pass, not more often than PICKS_INTERVAL.
                if time.time() - self.computed_at < max(PICKS_INTERVAL, COST_FACTOR * self.cost):
                    db._changed_players[snap.key] = None
                    return did
                full = True
            await self._ensure()
            # 1.5.3 (third audit, FC-05): a pass that fails gives its players back to the list of changed ones
            # (None: every player), so the next round counts them; before, they waited for a full pass.
            give_back = getattr(db, "mark_players_changed", None)
            if full:
                pending(snap.key)                  # the full pass reads every forecast
                started = time.monotonic()
                self.running = True
                try:
                    stages = {k: _stage_copy(st) for k, st in snap.stages.items()}
                    reader = getattr(db, "get_all_picks_paged", db.get_all_picks)
                    picks = await reader(snap.key)
                    found = await asyncio.to_thread(compute_all, stages, picks)
                    retro = not await db.get_setting(RETRO_KEY + snap.key)
                    await self.record(snap.key, found, retro=retro)
                    if retro:
                        await db.set_setting(RETRO_KEY + snap.key, str(int(time.time())))
                    self.state, self.computed_at, self.last_error = state, time.time(), None
                    await self._summary()
                except BaseException:
                    if give_back is not None:
                        give_back(snap.key, None)
                    raise
                finally:
                    self.running = False
                    self.cost = time.monotonic() - started
                return True
            if not players:
                return did
            try:
                stages = {k: _stage_copy(st) for k, st in snap.stages.items()}
                picks = await db.get_member_picks(snap.key, players)
                found = await asyncio.to_thread(compute_all, stages, picks) if len(players) > 200 else compute_all(stages, picks)
                if await self.record(snap.key, found):
                    await self._summary()
            except BaseException:
                if give_back is not None:
                    give_back(snap.key, players)
                raise
            return True

    async def _freeze_archive(self, force: bool) -> bool:
        from . import archive
        db = self.ctx.db
        current = self.ctx.snapshot.key
        rows = await db._q("SELECT major, archived_at FROM archive_majors WHERE major!=? ORDER BY archived_at", (current,))
        did = False
        for row in rows:
            key = row["major"]
            # The mark names the freeze of the archive entry it was computed from: an entry frozen again
            # (corrected by the owner) is computed again; tasks are only added.
            if not force and await db.get_setting(FROZEN_KEY + key) == str(row["archived_at"]):
                continue
            try:
                loaded = await archive.load(db, key)
            except archive.Damaged:
                continue                      # a damaged entry is frozen once it is readable again
            if not loaded:
                continue
            snap, _meta = loaded
            stages = {k: _stage_copy(st) for k, st in snap.stages.items()}
            picks = await db.get_all_picks(key)
            found = await asyncio.to_thread(compute_all, stages, picks)
            # Retroactive and frozen: no window «Новый уровень» for a past Major (seen = diamond).
            await self.record(key, found, retro=True, seen_level=len(LEVELS) - 1)
            await db.set_setting(FROZEN_KEY + key, str(row["archived_at"]))
            did = True
        return did

    async def _summary(self) -> None:
        counts = {name: 0 for name in LEVELS[1:]}
        for medal in self.medals.values():
            if medal.done:
                counts[medal.level] += 1
        self.summary = {"at": int(self.computed_at), "players": sum(counts.values()), "levels": counts,
                        "major": self.major}

    async def run(self) -> None:
        while True:
            try:
                await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception as exc:          # pragma: no cover - logged, retried on the next round
                self.last_error = type(exc).__name__
                log.warning("Медали не пересчитаны (%s); повтор через %s с", type(exc).__name__, REFRESH_SECONDS)
            await asyncio.sleep(REFRESH_SECONDS)

    # ------------------------------------------------------------- one player
    async def player(self, uid: int) -> dict[str, Any]:
        """GET /api/medals: the player's medal of the current Major with its 11 tasks (computed now, and the
        tasks done meanwhile stored), the medals of past Majors and the admin medal."""
        uid = int(uid)
        snap = self.ctx.snapshot
        await self._ensure()
        db = self.ctx.db
        stages = snap.stages
        picks = {k: v for k, v in (await db.get_member_picks(snap.key, [uid])).items()}
        own = {k: by_user.get(uid) for k, by_user in picks.items() if by_user.get(uid)}
        late = await db.late_stages(snap.key, uid)
        states = evaluate_tasks(stages, own, late)
        now_done = {t for t, item in states.items() if item["state"] == "ok"}
        if now_done:
            await self.record(snap.key, {uid: now_done})
        medal = self.medals.get(uid) or Medal(frozenset(), None)
        stored = await db.medal_done_at(snap.key, uid)
        done = set(stored) | now_done
        tasks = []
        for tid, key, kind, text in TASKS:
            item = dict(states[tid])
            if tid in done and item["state"] != "ok":
                item["state"] = "ok"          # a done task is never taken back
            item.update(id=tid, stage=key, kind=kind, text=text, done_at=stored.get(tid))
            st = stages.get(key) if key else None
            if st is not None:
                item.update(stage_title=st.title, stage_status=st.status, lock_at=st.lock_at)
            tasks.append(item)
        level = level_of(len(done))
        return {"ok": True, "major": {"key": snap.key, "name": snap.name, "archived": False},
                "level": level, "done": len(done), "total": len(TASK_IDS), "design": medal.design,
                "max_level": ceiling(states), "best_level": best_level(states, done),
                "first_stage": states["T01"].get("first"),
                "tasks": tasks, "past": await self.past(uid), "admin": self.ctx.is_admin(uid),
                "computed_at": int(self.computed_at) or None}

    async def archived(self, uid: int, major: str) -> dict[str, Any] | None:
        """The frozen medal of an archived Major with its tasks (read-only)."""
        from . import archive
        loaded = await archive.load(self.ctx.db, major)
        if not loaded:
            return None
        snap, meta = loaded
        db = self.ctx.db
        picks = await db.get_member_picks(major, [uid])
        own = {k: by_user.get(uid) for k, by_user in picks.items() if by_user.get(uid)}
        states = evaluate_tasks(snap.stages, own, await db.late_stages(major, uid), final=True)
        stored = await db.medal_done_at(major, uid)
        design = (await db.medal_designs(major, [uid])).get(uid)
        frozen = await db.get_setting(FROZEN_KEY + major) == str(meta["archived_at"])
        tasks = []
        for tid, key, kind, text in TASKS:
            item = dict(states[tid])
            if tid in stored:
                item["state"] = "ok"
            elif item["state"] == "ok" and frozen:
                item["state"] = "bad"         # frozen: what was not stored at the freeze does not count now
            item.update(id=tid, stage=key, kind=kind, text=text, done_at=stored.get(tid))
            st = snap.stages.get(key) if key else None
            if st is not None:
                item.update(stage_title=st.title, stage_status=st.status)
            tasks.append(item)
        done = len(stored) if frozen else sum(1 for t in tasks if t["state"] == "ok")
        return {"ok": True, "major": {"key": major, "name": meta["name"], "archived": True},
                "level": level_of(done), "done": done, "total": len(TASK_IDS), "design": design,
                "max_level": ceiling(states), "tasks": tasks, "frozen": frozen, "archived_at": meta["archived_at"]}

    async def past(self, uid: int) -> list[dict[str, Any]]:
        """The player's medals of archived Majors, newest first (only those with a medal)."""
        return await self.ctx.db.medal_past(int(uid), self.ctx.snapshot.key)

    async def seen(self, uid: int, level: str) -> None:
        if level not in LEVELS:
            raise ValueError(level)
        await self._ensure()
        index = LEVELS.index(level)
        await self.ctx.db.medal_seen(self.major, int(uid), index)
        medal = self.medals.get(int(uid))
        if medal is not None:
            medal.seen = max(medal.seen, index)

    def state_block(self, uid: int, mine: dict[str, Any]) -> dict[str, Any]:
        """/api/state: the current medal for the Profile and whether the window «Новый уровень» is due,
        from the player's rows read with the rest of the state (Database.player_state, one round trip)."""
        done = int(mine.get("done") or 0)
        level = level_of(done)
        nxt = next_level(level)
        return {"level": level, "done": done, "total": len(TASK_IDS), "design": mine.get("design") if done else None,
                "next": nxt, "next_need": (NEED[nxt] - done) if nxt else 0,
                "new_level": level if level != "none" and LEVELS.index(level) > int(mine.get("seen") or 0) else None,
                "admin": self.ctx.is_admin(uid), "past": mine.get("past") or []}


def service(ctx) -> MedalService:
    found = getattr(ctx, "medals", None)
    if found is None:
        found = ctx.medals = MedalService(ctx)
    return found


async def load_medals(db, major: str) -> dict[int, Medal]:
    rows = await db.medal_rows(major)
    return {uid: Medal(frozenset(tasks), design, seen) for uid, (tasks, design, seen) in rows.items()}


async def card(ctx, uid: int, hidden: bool) -> dict[str, Any]:
    """«Заслуги» in the card of the global rating: the medal of the current Major and the number of done
    tasks (never which); for a player who shows a name also «Администратор» and the past Majors."""
    svc = service(ctx)
    medal = await svc.of(uid)
    done = len(medal.done) if medal else 0
    out: dict[str, Any] = {"level": level_of(done), "done": done, "total": len(TASK_IDS),
                           "design": medal.design if medal and done else None}
    if not hidden:
        out["admin"] = ctx.is_admin(uid)
        out["past"] = await svc.past(uid)
    return out


async def rows_for(ctx, uids: Iterable[int]) -> dict[int, dict[str, Any]]:
    """uid -> {level, design} for rating rows; empty when the medals cannot be read (rows go without)."""
    try:
        return await service(ctx).rows(uids)
    except Exception as exc:
        log.warning("Значки медалей не добавлены: %s", type(exc).__name__)
        return {}
