"""Фоновое обновление данных с HLTV и объявления в группах."""
from __future__ import annotations

import asyncio
import json
import hashlib
import logging
import time
from dataclasses import asdict
from datetime import datetime, time as day_time, timedelta, timezone
from typing import TYPE_CHECKING, Any

from . import texts
from .config import STAGE_KEYS, STAGE_TITLES, MajorConfig, shared_events
from .hltv import EventLink, EventPage, HltvBlocked, HltvError, MatchInfo, TeamInfo, classify_major_events, result_conflict
from .cleanup import KIND_NOTICE, KIND_RESULT, send_tracked
from .major import (CORRECTION_PERIOD, FINISHED, LIVE, OPEN, PROBLEM, UPCOMING, EventBundle, MajorSnapshot,
                    build_snapshot, correcting, is_problem)
from .service import chat_leaderboard, chat_participants, chat_stage_picks

if TYPE_CHECKING:  # pragma: no cover
    from .context import AppContext

log = logging.getLogger(__name__)

DISCOVERY_INTERVAL = 1800
UPCOMING_REFETCH = 1800
TICK = 60
# 1.4.1 fix 1 (NOT-04): announcements.kind of the note that an event of a started stage waits
# for the imports from the game: the event's kind plus this («lock_wait», «finish_wait»).
# 1.4.1 fix 1 kept notes «lock_wait» / «finish_wait» in announcements. Release v1.0 no longer writes
# or reads them (the age of an event counts from its sport moment); old rows are left alone.
WAIT = "_wait"
LATE = "наступило задолго до того, как бот о нём узнал,"
MATCH_STATUS_SCHEMA = 2
# 1.4.0 fix 1: data updates run at round moments of the server clock (TIMEZONE). With a 5-minute
# interval they run at 8:05:00, 8:10:00 …, whenever the bot was started; the interval stays as it was.
EARLY = 2.0      # a timer may fire a moment early: that moment still belongs to the round time ahead


def _grid(t: float, period: int, tz) -> tuple[float, float]:
    local = datetime.fromtimestamp(t, tz)
    if period <= 3600:
        base = local.replace(minute=0, second=0, microsecond=0)
        return base.timestamp(), base.timestamp() + 3600
    base = datetime.combine(local.date(), day_time(0), tzinfo=tz)
    return base.timestamp(), datetime.combine(local.date() + timedelta(days=1), day_time(0), tzinfo=tz).timestamp()


def slot_start(t: float, period: float, tz) -> float:
    """The round moment at or before t on the grid of `period` seconds. The grid starts again at
    every full hour (at midnight for periods over an hour), so a full hour is always on it."""
    period = max(1, int(period))
    base, _ = _grid(t, period, tz)
    return base + (t - base) // period * period


def next_slot(t: float, period: float, tz) -> float:
    """The first round moment after t: 8:01:42 with 5 minutes gives 8:05:00."""
    period = max(1, int(period))
    base, end = _grid(t, period, tz)
    return min(base + ((t - base) // period + 1) * period, end)


# 1.4.0 fix 2: from a match's scheduled start until the source shows it LIVE the bot checks every
# 2 minutes, counted from that start (match at 11:05: 11:05:00, 11:07:00, 11:09:00 …); once the
# match is LIVE the interval of fix 1 applies again. A match that is still not LIVE 3 hours after
# its time (postponed, or a wrong time on HLTV) no longer holds the bot at 2 minutes.
CATCH_UP = 120
CATCH_UP_WINDOW = 3 * 3600


def catch_up_slot(t: float, anchor: float) -> float:
    """The 2-minute moment counted from `anchor` (a scheduled start) at or before t."""
    return anchor + max(0.0, t - anchor) // CATCH_UP * CATCH_UP


def next_catch_up(t: float, anchor: float) -> float:
    """The first 2-minute moment counted from `anchor` after t."""
    return anchor if t < anchor else catch_up_slot(t, anchor) + CATCH_UP


# ------------------------------------------------------------ persistence
def bundle_to_dict(bundle: EventBundle) -> dict[str, Any]:
    return {
        "event_id": bundle.event_id,
        "page": asdict(bundle.page) if bundle.page else None,
        "results": [m.to_dict() for m in bundle.results],
        "upcoming": [m.to_dict() for m in bundle.upcoming],
        "fetched_at": bundle.fetched_at,
        "match_status_schema": MATCH_STATUS_SCHEMA,
    }


def bundle_from_dict(data: dict[str, Any]) -> EventBundle:
    page = None
    raw_page = data.get("page")
    if raw_page:
        page = EventPage(
            id=raw_page["id"], name=raw_page.get("name", ""), slug=raw_page.get("slug"),
            start=raw_page.get("start"), end=raw_page.get("end"),
            teams=[TeamInfo(**t) for t in raw_page.get("teams") or []],
            links=[EventLink(**e) for e in raw_page.get("links") or []],
        )
    upcoming = [MatchInfo.from_dict(m) for m in data.get("upcoming") or []]
    if data.get("match_status_schema") != MATCH_STATUS_SCHEMA:
        for match in upcoming:
            match.live = False
    return EventBundle(
        event_id=int(data["event_id"]),
        page=page,
        results=[MatchInfo.from_dict(m) for m in data.get("results") or []],
        upcoming=upcoming,
        fetched_at=float(data.get("fetched_at") or 0),
    )


def content_hash(data):
    """Hashes semantic payload, not request timestamps or transport failures."""
    return hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()

def bundle_content(bundle):
    data=bundle_to_dict(bundle)
    data.pop("fetched_at",None)
    if data["page"]:
        data["page"]["teams"].sort(key=lambda t:(str(t.get("id")),t["name"]))
        data["page"]["links"].sort(key=lambda t:t["id"])
    for m in data["upcoming"]: m.pop("order",None)
    data["upcoming"].sort(key=lambda m:m["id"])
    # Page order is meaningful for results without timestamps; preserve it in that case.
    if all(m.get("time") for m in data["results"]):
        for m in data["results"]: m.pop("order",None)
        data["results"].sort(key=lambda m:(m["time"],m["id"]))
    return data

def snapshot_content(snap):
    data=snap.to_dict()
    data.pop("updated_at",None); data.pop("errors",None); data.pop("snapshot_revision",None)
    for stage in data["stages"].values():
        stage["teams"].sort(key=lambda t:(str(t.get("id")),t["name"]))
    return data

def discovered_cache(raw: str) -> dict[str, int] | None:
    """Release v1.0 (BUG-92): the saved ``discovered`` row (stage → HLTV event number), or None
    when it is damaged."""
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        found = {}
        for key, value in data.items():
            if key not in STAGE_KEYS or isinstance(value, bool) or not str(value).isdigit() or int(value) <= 0:
                return None
            found[key] = int(value)
        return found
    except (ValueError, TypeError, RecursionError):
        return None


class Updater:
    def __init__(self, ctx: "AppContext"):
        self.ctx = ctx
        self.snapshot: MajorSnapshot = MajorSnapshot.empty(ctx.cfg)
        self.bundles: dict[int, EventBundle] = {}
        self.ev_map: dict[str, int] = {}
        self.ev_sources: dict[str, str] = {}
        self.discovered: dict[str, int] = {}
        self.admin_events: dict[str, int] = {}
        self.event_problems: list[str] = []   # Release v1.0 (BUG-141), see resolve_events
        self.overrides: dict[str, str] = {}
        self.last_discovery = 0.0
        self.last_fetch = 0.0
        self.last_success = 0.0
        self.first_run = True
        # 1.4.1 fix 1 (NOT-04): what the bot knew when it started, for the Announcer's first look
        # (``Announcer._settle``): the key of the Major, the status of every stage as ``load``
        # read them, and whether the match data coordinator had run on this database before.
        self.at_start: tuple[str, dict[str, str], bool] | None = None
        self._force = False
        self.refresh_minutes: int | None = None
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self.major_key=ctx.cfg.key
        self.resource_at={}
        self._persisted={}
        self.revision=0
        self.snapshot_hash=None
        self.component_hashes={}
        self.changed_components=[]
        self.last_correction=None
        self.revision_changed=asyncio.Event()
        self.last_forced=0.0
        self.next_attempt=0.0
        self.next_fetch=0.0
        self._failures=0
        self._steam_task=None
        from .match_data import MatchDataCoordinator
        self.match_data=MatchDataCoordinator(self)

    @property
    def cfg(self) -> MajorConfig:
        return self.ctx.cfg

    def _key(self, name: str) -> str:
        return f"{name}:{self.major_key}"

    # -------------------------------------------------------------- state
    async def load(self) -> None:
        db = self.ctx.db
        interval = await db.get_setting("global:refresh_minutes")
        if interval and interval.isdigit() and 1 <= int(interval) <= 1440:
            self.refresh_minutes = int(interval)
        freshness=await db.get_setting(self._key("freshness"))
        meta={}
        if freshness:
            try:
                meta=json.loads(freshness)
                self.last_fetch=meta.get("last_attempt",0)
                self.last_success=meta.get("last_success",0)
                self.next_attempt=meta.get("next_attempt",0)
                if hasattr(self.ctx.hltv,"cooldown_until"): self.ctx.hltv.cooldown_until=self.next_attempt
                self.resource_at=meta.get("resources",{})
                self.last_discovery=self.resource_at.get("discovery",0)
                self.component_hashes=meta.get("component_hashes",{})
                self.changed_components=meta.get("changed_components",[])
                self.last_correction=meta.get("last_correction")
                self.revision=meta.get("revision",0)
                self.snapshot_hash=meta.get("hash")
                self._failures=meta.get("failures",0)
            except (TypeError,ValueError): pass
        raw = await db.get_setting(self._key("snapshot"))
        if raw:
            try:
                snapshot_data = json.loads(raw)
                self.snapshot = MajorSnapshot.from_dict(snapshot_data)
                if snapshot_data.get("match_status_schema") != MATCH_STATUS_SCHEMA:
                    for stage in self.snapshot.stages.values():
                        for match in stage.upcoming:
                            match.live = False
                    self._force = True
                if self.snapshot.key!=self.major_key:
                    self.snapshot=MajorSnapshot.empty(self.cfg)
                else:
                    self.first_run = not self.last_success    # Release v1.0 (BUG-06): data came before
                    self._persisted["snapshot"]=content_hash(snapshot_content(self.snapshot))
                    if freshness: self.snapshot.errors=list(meta.get("errors",[]))
            except Exception:
                log.exception("Не удалось прочитать сохранённый снапшот")
        raw = await db.get_setting(self._key("bundles"))
        if raw:
            try:
                self.bundles = {int(k): bundle_from_dict(v) for k, v in json.loads(raw).items() if int(k)==int(v["event_id"])}
                self._persisted["bundles"]=content_hash({k:bundle_content(v) for k,v in self.bundles.items()})
                if not freshness and self.bundles: self.last_success=max(b.fetched_at for b in self.bundles.values())
            except Exception:
                log.exception("Не удалось прочитать кеш HLTV")
        raw = await db.get_setting(self._key("discovered"))
        if raw:
            self.discovered = discovered_cache(raw)
            if self.discovered is None:
                # Release v1.0 (BUG-92): a damaged cache of the HLTV events found by discovery
                # stopped the start (json error). It is only a cache: it is dropped, and the
                # discovery runs again at the first update.
                log.warning("Кеш найденных событий HLTV (discovered) повреждён: события будут найдены заново")
                self.discovered = {}
                self.last_discovery = 0.0
        await self._load_overrides()
        from .intake import apply
        apply(self.snapshot,self.overrides)
        self.ev_map, self.ev_sources = self.resolve_events()
        self.seed_directory()
        await self.match_data.load()
        from .match_data import DAMAGED
        if not self.match_data.damaged and DAMAGED in self.snapshot.errors:
            # Release v1.0 (BUG-45): /lock on a damaged ledger saved the snapshot with the reason
            # among its errors; the ledger is sound again (restored), so the reason goes.
            self.snapshot.errors = [e for e in self.snapshot.errors if e != DAMAGED]
        if self.match_data.damaged:
            # Release v1.0 (BUG-22): the saved snapshot is what the bot serves (the HLTV cache may be
            # older than the second source's data), and the owner sees why nothing is updated.
            self.snapshot.errors = [self.match_data.damaged] + [e for e in self.snapshot.errors
                                                                if e != self.match_data.damaged]
        elif self.bundles and not self.match_data.state:
            self.snapshot = self._build()
        self.revision=max(self.revision,self.snapshot.snapshot_revision)
        self.snapshot_hash=content_hash(snapshot_content(self.snapshot))
        self.snapshot.snapshot_revision=self.revision
        self.at_start = (self.snapshot.key, {key: stage.status for key, stage in self.snapshot.stages.items()},
                         bool(self.match_data.state or self.match_data.damaged))   # Release v1.0 (BUG-22)

    def seed_directory(self) -> None:
        """1.4.0 fix 7: what the saved HLTV pages and the saved snapshot say about each team goes
        into the HLTV client's team directory at start-up, so a team's HLTV number and logo address
        are known before HLTV answers again (it may refuse the pages for hours)."""
        directory = getattr(getattr(self.ctx, "hltv", None), "directory", None)
        if directory is None:
            return
        try:
            for bundle in self.bundles.values():
                directory.note_page(bundle.page)
                directory.note_matches(bundle.results + bundle.upcoming)
            for stage in self.snapshot.stages.values():
                for team in stage.teams:
                    directory.note(team.name, team.id, team.slug, [team.logo] if team.logo else ())
        except Exception as exc:                      # a damaged saved page never stops the start
            log.warning("Справочник команд HLTV не заполнен из сохранённых данных (%s)", type(exc).__name__)

    async def _load_overrides(self) -> None:
        prefix_lock = f"lock:{self.cfg.key}:"
        prefix_event = f"event:{self.cfg.key}:"
        rows = await self.ctx.db.get_settings_prefix(prefix_lock)
        from .intake import normalize
        self.overrides = {k[len(prefix_lock):]: normalize(v) for k, v in rows.items() if normalize(v)!="auto"}
        rows = await self.ctx.db.get_settings_prefix(prefix_event)
        self.admin_events = {k[len(prefix_event):]: int(v) for k, v in rows.items() if str(v).isdigit()}

    def diagnostics(self):
        now=time.time()
        data = {"last_attempt":self.last_fetch,"last_success":self.last_success,
                "age":max(0,now-self.last_success) if self.last_success else None,
                "next_attempt":max(self.next_attempt,getattr(self.ctx.hltv,"cooldown_until",0)),
                "next_fetch":self.next_fetch,"awaiting_live":self.awaiting_live(now),
                "requested_minutes":self.refresh_minutes,"effective_seconds":max(self.current_period(now),int(max(self.next_attempt,getattr(self.ctx.hltv,"cooldown_until",0))-now)),
                "revision":self.revision,"hash":self.snapshot_hash,
                "resources":self.resource_at,"errors":list(self.snapshot.errors),
                "failures":self._failures,
                "component_hashes":self.component_hashes,"changed_components":self.changed_components,
                "last_correction":self.last_correction,
                "stale":bool(self.snapshot.errors or not self.last_success or now-self.last_success>max(600,self.interval()*2))}

        if self.match_data.enabled:
            summary=self.match_data.summary()
            data["match_data"]=summary
            data["stale"]=summary["stale"] or summary["partial"]
            current=summary["stages"].get(self.snapshot.current_stage_key(),{})
            source=current.get("source")
            if source=="pandascore" or self.ctx.settings.match_data_mode=="pandascore":
                data["next_attempt"]=max(self.match_data.panda_cooldown,current.get("providers",{}).get("pandascore",{}).get("next",0))
                data["effective_seconds"]=max(self.current_period(now),int(data["next_attempt"]-now))
        else:
            data["match_data"]={"mode":"auto","configured":bool(self.ctx.settings.pandascore_api_token),"source":"hltv" if self.last_success else None,
                                "stale":data["stale"],"partial":False,"stages":{}}
        return data

    async def persist(self, with_bundles: bool = True) -> None:
        if self.cfg.key!=self.major_key or self.snapshot.key!=self.major_key: return
        db=self.ctx.db
        snap_hash=content_hash(snapshot_content(self.snapshot))
        changed=snap_hash!=self._persisted.get("snapshot")
        rows={}
        # Release v1.0 (BUG-89): what a failed write leaves in memory is put back (see except below).
        kept=(self.revision,self.snapshot_hash,self.component_hashes,self.changed_components,
              self.snapshot.snapshot_revision)
        if changed:
            stages=snapshot_content(self.snapshot)["stages"]
            parts={
                "events":self.snapshot.events,
                "teams":{k:v["teams"] for k,v in stages.items()},
                "schedule":{k:[{f:m.get(f) for f in ("id","team1","team2","time")} for m in v["upcoming"]] for k,v in stages.items()},
                "status":{k:[v["status"],[(m["id"],m["live"]) for m in v["upcoming"]]] for k,v in stages.items()},
                "results":{k:[v["matches"],v["records"],v["po"]] for k,v in stages.items()},
                "deadline":{k:[v["lock_at"],v["lock_src"],v["steam_lock_at"]] for k,v in stages.items()},
            }
            hashes={k:content_hash(v) for k,v in parts.items()}
            self.changed_components=[k for k,h in hashes.items() if self.component_hashes.get(k)!=h]
            self.component_hashes=hashes
            self.revision+=1
            self.snapshot_hash=snap_hash
            data=self.snapshot.to_dict()
            data["match_status_schema"]=MATCH_STATUS_SCHEMA
            data["snapshot_revision"]=self.revision
            rows["snapshot"]=json.dumps(data,ensure_ascii=False)
        if with_bundles:
            h=content_hash({k:bundle_content(v) for k,v in self.bundles.items()})
            if h!=self._persisted.get("bundles"):
                rows["bundles"]=json.dumps({str(k):bundle_to_dict(v) for k,v in self.bundles.items()},ensure_ascii=False)
            dh=content_hash(self.discovered)
            if dh!=self._persisted.get("discovered"):
                rows["discovered"]=json.dumps(self.discovered)
        self.snapshot.snapshot_revision=self.revision
        meta=self.diagnostics()
        meta.pop("age"); meta.pop("stale"); meta.pop("effective_seconds"); meta.pop("match_data",None)
        rows["freshness"]=json.dumps(meta,ensure_ascii=False,sort_keys=True)
        def commit():
            with db._lock,db._conn:
                db._conn.executemany("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE settings.value IS NOT excluded.value",
                    [(f"{k}:{self.major_key}",v) for k,v in rows.items()])
        try: await asyncio.to_thread(commit)
        except BaseException:
            (self.revision,self.snapshot_hash,self.component_hashes,self.changed_components,
             self.snapshot.snapshot_revision)=kept
            raise
        if changed:
            self._persisted["snapshot"]=snap_hash
            self.revision_changed.set()
        if with_bundles:
            self._persisted["bundles"]=h; self._persisted["discovered"]=dh

    def resolve_events(self) -> tuple[dict[str, int], dict[str, str]]:
        mapping: dict[str, int] = {}
        sources: dict[str, str] = {}
        for stage in STAGE_KEYS:
            if stage in self.admin_events:
                mapping[stage], sources[stage] = self.admin_events[stage], "/setevent"
            elif stage in self.cfg.hltv_events:
                mapping[stage], sources[stage] = self.cfg.hltv_events[stage], "конфигурация"
            elif stage in self.discovered:
                mapping[stage], sources[stage] = self.discovered[stage], "авто"
        # Release v1.0 (BUG-141): one HLTV event for two stages (other than Stage 3 and the
        # playoff) counted its matches in both, also with the second source on. The later stage
        # gets no event; the owner sees why among the snapshot's errors (event_problems).
        problems: list[str] = []
        while (clash := shared_events(mapping)) is not None:
            first, second = clash
            problems.append(f"{PROBLEM}{STAGE_TITLES[second]}: событие HLTV {mapping[second]} "
                            f"({sources[second]}) уже указано для {STAGE_TITLES[first]}, данные стадии из него не берутся")
            mapping.pop(second)
            sources.pop(second)
        if problems != getattr(self, "event_problems", []):
            for text in problems:
                log.warning("%s", text)
        self.event_problems = problems
        return mapping, sources

    def _steam_bracket(self) -> list[list[str]] | None:
        steam = getattr(self.ctx, "steam", None)
        if steam is None or not steam.enabled:
            return None
        try:
            return steam.bracket_hint()
        except Exception:  # подсказка не критична
            log.exception("Не удалось взять сетку плей-офф из Steam")
            return None

    async def _refresh_steam(self) -> None:
        steam = getattr(self.ctx, "steam", None)
        if steam is None or not steam.enabled:
            return
        from .steam import SteamError

        try:
            await steam.ensure_layout()
            steam.last_error = None
        except SteamError as exc:
            steam.last_error = str(exc)
            log.warning("Steam Pick'em: %s", exc)

    def _build(self) -> MajorSnapshot:
        from copy import copy
        prev=copy(self.snapshot)
        prev.stages={k:v for k,v in prev.stages.items() if v.event_id is None or
            v.event_id==self.ev_map.get(k,self.ev_map.get("playoffs") if k=="stage3" else None)}
        snap = build_snapshot(self.cfg, dict(self.ev_map), self.bundles, prev=prev,
                              overrides=self.overrides, steam_bracket=self._steam_bracket(),
                              directory=getattr(getattr(self.ctx, "hltv", None), "directory", None))   # 1.4.0 fix 7
        snap.snapshot_revision=self.revision
        # Release v1.0: the reasons why data of a stage were not accepted come from this build (and
        # from the events of the stages); the errors of the last update of the sources stay.
        snap.errors = ([e for e in self.snapshot.errors if not is_problem(e)] + snap.errors
                       + [e for e in getattr(self, "event_problems", []) if e not in snap.errors])
        # Incomplete data cannot reopen an already closed stage. Admin override is explicit.
        for key,stage in snap.stages.items():
            old=self.snapshot.stages.get(key)
            if old and old.event_id==stage.event_id:
                if old.status==FINISHED and stage.status!=FINISHED:
                    snap.stages[key]=old
                elif old.status==LIVE and stage.status in (OPEN,UPCOMING):
                    # Sporting status is monotonic unless official data proves the
                    # stage has not started. Manual intake never rewrites it (v1.3.1).
                    from .intake import sport_reopenable
                    if not (stage.status==OPEN and sport_reopenable(old,new=stage)):
                        snap.stages[key]=old
        from .intake import apply
        apply(snap,self.overrides)
        if content_hash(snapshot_content(snap))==content_hash(snapshot_content(self.snapshot)):
            snap.updated_at=self.snapshot.updated_at
        return snap

    # ---------------------------------------------------------- overrides
    async def set_override(self, stage: str, value: str | None) -> None:
        """Persist the local intake mode. v1.3.1: manual OPEN is allowed for any
        configured stage regardless of official deadline or sporting status; it
        never changes sports facts, deadlines or Steam permissions."""
        if stage not in self.snapshot.stages or value not in (None, "open", "locked"):
            raise ValueError("Unknown stage or intake mode")
        key = f"lock:{self.cfg.key}:{stage}"
        if value:
            # "manual_open" is the v1.3.1 deadline-independent value. v1.3.0
            # readers ignore unknown values (treated as auto), never as open.
            await self.ctx.db.set_setting(key, "manual_open" if value=="open" else value)
        else:
            await self.ctx.db.delete_setting(key)
        await self._load_overrides()
        log.info("Ручной режим стадии %s: %s",stage,value or "auto")
        await self.rebuild()

    async def set_event(self, stage: str, event_id: int | None, actor: int = 0) -> None:
        key = f"event:{self.cfg.key}:{stage}"
        if event_id:
            await self.ctx.db.set_setting(key, str(event_id))
        else:
            await self.ctx.db.delete_setting(key)
        await self._load_overrides()
        # Release v1.0 (BUG-46): with the second source on, the ledger of a stage that leaves its
        # HLTV event is moved at once (``actor``: the admin, for the journal).
        await self.match_data.move_events(actor)
        self.trigger()

    # ------------------------------------------------------------- update
    def trigger(self) -> None:
        self._force = True
        self._wake.set()

    async def set_refresh_minutes(self, minutes: int | None) -> None:
        # Release v1.0 (BUG-99): the database first, then the memory. The value was set in memory
        # before the write, so a failed write left the bot on the new interval (1440 minutes) while
        # the database, the admin panel after a restart and the journal kept the old one.
        if minutes is None:
            await self.ctx.db.delete_setting("global:refresh_minutes")
        else:
            await self.ctx.db.set_setting("global:refresh_minutes", str(minutes))
        self.refresh_minutes = minutes
        self.trigger()

    @property
    def tz(self):
        return getattr(self.ctx, "tz", None) or timezone.utc

    def due(self, last: float, now: float, period: float) -> bool:
        """True when the previous attempt lies before the round moment that opened the current slot."""
        return not last or last < slot_start(now + EARLY, period, self.tz)

    def _watched(self):
        """(stage key, scheduled start to the minute) of every match that is not LIVE yet."""
        for key, stage in self.snapshot.stages.items():
            if stage.status == FINISHED:
                continue
            for m in stage.upcoming:
                if m.time and m.team1 and m.team2 and not (m.live or m.confirmed_live) and not m.finished:
                    yield key, m.time // 60 * 60

    def awaiting_live(self, now: float | None = None) -> dict[str, float]:
        """1.4.0 fix 2: stages that hold a match whose scheduled start has come, at most
        CATCH_UP_WINDOW ago, but which the source does not show LIVE yet. Stage key -> the latest
        such start: the 2-minute checks are counted from it."""
        now = time.time() if now is None else now
        found: dict[str, float] = {}
        for key, start in self._watched():
            if start <= now + EARLY and now - start <= CATCH_UP_WINDOW:
                found[key] = max(found.get(key, start), start)
        return found

    def stage_due(self, key: str, last: float, now: float, period: float,
                  waiting: dict[str, float] | None = None) -> bool:
        """`due` for one stage: once per 2-minute moment while a match of the stage waits for LIVE."""
        waiting = self.awaiting_live(now) if waiting is None else waiting
        if key in waiting:
            return not last or last < catch_up_slot(now + EARLY, waiting[key])
        return self.due(last, now, period)

    def next_run(self) -> float:
        """When the next scheduled update runs: the next round moment of the interval, after a pause if any.
        1.4.0 fix 2: a check at the scheduled start of every match, then every 2 minutes until it is LIVE."""
        base = max(time.time(), self.next_attempt)
        t = base + EARLY
        waiting: dict[str, float] = {}
        moments: list[float] = []
        for key, start in self._watched():
            if start > base:
                moments.append(start)                      # the check at the scheduled start
            elif base - start <= CATCH_UP_WINDOW:
                waiting[key] = max(waiting.get(key, start), start)
        moments += [next_catch_up(t, anchor) for anchor in waiting.values()]
        if not waiting:                                      # the 2-minute checks replace the interval
            moments.append(next_slot(t, self.interval(), self.tz))
        return min(moments)

    def current_period(self, now: float | None = None) -> int:
        """The period in effect now: 2 minutes while a match waits for LIVE, else the interval."""
        return CATCH_UP if self.awaiting_live(now) else self.interval()

    def interval(self) -> int:
        stages=list(self.snapshot.stages.values())
        if self.refresh_minutes is not None:
            return max(180,self.refresh_minutes*60)
        if stages and all(s.status==FINISHED for s in stages): return 21600
        if any(any(m.live for m in s.upcoming) for s in stages): return max(180,self.ctx.settings.refresh_live)
        if any(s.status==OPEN for s in stages): return 300
        if any(s.status in (LIVE,FINISHED) for s in stages): return self.ctx.settings.refresh_idle
        return max(1800,self.ctx.settings.refresh_idle)

    async def run_forever(self) -> None:
        self.next_fetch = 0.0            # the first update right after the start, at any time
        while True:
            try:
                if self._force or time.time() >= self.next_fetch - EARLY:
                    force = self._force
                    self._force = False
                    from .admin_web import claim_refresh, finish_refresh
                    job=await claim_refresh(self.ctx) if force else None
                    before_rev=self.revision;before_success=self.last_success
                    if job is False:force=False
                    try:
                        await self.refresh(force=force)
                    except Exception:
                        await finish_refresh(self.ctx,job,before_rev,before_success,True)
                        raise
                    else:
                        await finish_refresh(self.ctx,job,before_rev,before_success)
                    await self._schedule_closed()
                    # Before the logos: their download can take a while, and with the match data
                    # coordinator off the Announcer has run inside the update already.
                    await self._clock_events()
                    await self._recover_private()
                    await self._sync_logos()
                    self.next_fetch = self.next_run()
                else:
                    await self.rebuild()
                    await self._clock_events()
                    await self._recover_private()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Ошибка обновления данных")
                # As before, about five minutes after an unexpected error, but on a round moment.
                self.next_fetch = next_slot(time.time() + 240, 300, self.tz)
            timeout = max(1.0, min(TICK, self.next_fetch - time.time()))
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    async def _clock_events(self) -> None:
        """Release v1.0 (BUG-04, BUG-05, BUG-17): the loop looks at the clock at every step, in both
        data modes (``Announcer.process(clock=True)``): what the clock brings (the opening, the
        reminder, «Приём закрыт» once the imports from the game are done) is announced within a
        minute, by the same rules whether HLTV is the only source or the match data coordinator is
        on. 1.4.1 fix 1 (NOT-04) looked only with the coordinator on; with HLTV alone a step whose
        update returned early (nothing due, a pause after errors) did not look at all.

        ``first_run`` is left to ``_announce``: it stays set until the first data of a new
        database arrive, whatever number of looks came before them."""
        announcer = getattr(self.ctx, "announcer", None)
        if announcer is None:
            return
        try:
            await announcer.process(self.snapshot, self.snapshot, first=self.first_run, clock=True,
                                    at_start=self.at_start)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ошибка рассылки объявлений")

    async def _recover_private(self) -> None:
        """1.4.1 (NOT-01): every step of the update loop queues the private notifications of an
        event claimed earlier that are not queued yet (``PrivateNotifier.recover``: an SQLite
        error, or the bot stopped between the claim and the queue). Release v1.0: in both data
        modes, as the look at the clock. Nothing is announced here and no event is claimed."""
        notifier = getattr(self.ctx, "private_notify", None)
        if notifier is None or getattr(self.ctx, "announcer", None) is None:
            return
        try:
            await notifier.recover(self.snapshot)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Уведомления в личку: отложенные события не проверены")

    async def _sync_logos(self) -> None:
        """1.4.0 fix 3: after a data update, download a few missing team logos (bot/team_logos.py).
        A failure never stops the updates; the store retries the logo later."""
        store = getattr(self.ctx, "team_logos", None)
        if store is None:
            return
        try:
            await store.sync(self.snapshot, self.ctx.hltv)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Логотипы команд не обновлены (%s)", type(exc).__name__)

    def _needs_fetch(self, event_id: int, stages: list[str], force: bool) -> bool:
        bundle = self.bundles.get(event_id)
        if bundle is None or force:
            return True
        statuses = [self.snapshot.stages[s].status for s in stages if s in self.snapshot.stages]
        if statuses and all(s == FINISHED for s in statuses):
            # Release v1.0 (BUG-27): corrections of the results, see major.correcting.
            now = time.time()
            return (correcting([self.snapshot.stages[s] for s in stages if s in self.snapshot.stages], now)
                    and self.due(bundle.fetched_at, now, max(self.interval(), CORRECTION_PERIOD)))
        waiting = self.awaiting_live()
        if any(s in waiting for s in stages):
            return True                                  # 1.4.0 fix 2: a match waits for LIVE
        if statuses and all(s == UPCOMING for s in statuses):
            return self.due(bundle.fetched_at, time.time(), self.interval() if self.refresh_minutes is not None else UPCOMING_REFETCH)
        return True

    async def _discover(self) -> None:
        links = await self.ctx.hltv.fetch_event_links()
        for bundle in self.bundles.values():
            if bundle.page:
                links.extend(bundle.page.links)
        found = classify_major_events(links, self.cfg.hltv_keywords)
        if found:
            log.info("Найдены события HLTV: %s", {k: f"{v.id} {v.slug}" for k, v in found.items()})
        for stage, link in found.items():
            self.discovered.setdefault(stage, link.id)

    async def refresh(self, force: bool = False) -> None:
        if self.match_data.enabled:
            return await self.match_data.refresh(force)
        # Concurrent requests join the in-flight refresh rather than launching another cycle.
        if self._lock.locked():
            async with self._lock: pass
            return
        async with self._lock:
            if self.cfg.key!=self.major_key: return
            now=time.time()
            if now<max(self.next_attempt,getattr(self.ctx.hltv,"cooldown_until",0)): return
            force=force and now-self.last_forced>=180
            if force: self.last_forced=now
            waiting=self.awaiting_live(now)
            due=self.due(self.last_fetch, now, 180) or any(self.stage_due(k, self.last_fetch, now, 180, waiting) for k in waiting)
            if not force and not due and self.resolve_events()[0]==self.ev_map: return
            errors: list[str] = []
            active_cfg=self.cfg
            self.ev_map, self.ev_sources = self.resolve_events()
            attempted=False
            valid=False
            missing = [s for s in ("stage1", "stage2", "playoffs") if s not in self.ev_map]
            now = time.time()
            if missing and self.cfg.hltv_keywords and (force or self.due(self.last_discovery, now, DISCOVERY_INTERVAL)
                                                       or not self.discovered):
                self.last_discovery = now
                try:
                    attempted=True
                    await self._discover()
                    self.resource_at["discovery"]=time.time()
                    valid=True
                except HltvError as exc:
                    errors.append(str(exc))
                self.ev_map, self.ev_sources = self.resolve_events()

            usage: dict[int, list[str]] = {}
            for stage, event_id in self.ev_map.items():
                usage.setdefault(event_id, []).append(stage)
            if "stage3" not in self.ev_map and "playoffs" in self.ev_map:
                usage[self.ev_map["playoffs"]].append("stage3")

            blocked = False
            for event_id, stages in usage.items():
                if blocked or not self._needs_fetch(event_id, stages, force):
                    continue
                # Release v1.0 (BUG-27): a check of a finished stage for corrections that fails for this
                # event alone (its data, not access to HLTV) is only logged: it never delays the stages
                # that are being played (no error of the update, no pause, no stop of this step).
                recheck = not force and all(self.snapshot.stages[s].status == FINISHED
                                            for s in stages if s in self.snapshot.stages)
                try:
                    attempted=True
                    old_bundle=self.bundles.get(event_id)
                    page=old_bundle.page if old_bundle else None
                    results=list(old_bundle.results) if old_bundle else []
                    upcoming=list(old_bundle.upcoming) if old_bundle else []
                    prefix=str(event_id)+":"
                    fetched={}
                    now=time.time()
                    if not page or force or self.due(self.resource_at.get(prefix+"teams",0), now, 1800):
                        candidate=await self.ctx.hltv.fetch_event(event_id)
                        if candidate.id!=event_id: raise HltvError("HLTV: чужое событие")
                        if page and len(candidate.teams)<len(page.teams):
                            # Incomplete roster is not a confirmed roster correction.
                            raise HltvError("HLTV: неполный список команд")
                        page=candidate
                        fetched[prefix+"teams"]=time.time()
                    fresh=await self.ctx.hltv.fetch_matches(event_id)
                    # An empty valid schedule is allowed, but do not silently discard
                    # unresolved rows until results confirm them or a known future schedule replaces them.
                    fetched[prefix+"matches"]=time.time()
                    def match_hash(rows):
                        return content_hash(sorted(({k:v for k,v in m.to_dict().items() if k!="order"} for m in rows),key=lambda m:m["id"]))
                    match_changed=match_hash(fresh)!=match_hash(upcoming)
                    if not old_bundle or force or match_changed or self.due(self.resource_at.get(prefix+"results",0), now, 900):
                        new_results=await self.ctx.hltv.fetch_results(event_id)
                        if any(not m.winner or not m.team1 or not m.team2 for m in new_results):
                            raise HltvError("HLTV: неполные результаты")
                        if results and not new_results:
                            raise HltvError("HLTV: пустые результаты вместо сохранённых")
                        # 1.5.1 (FA-05): a row whose winner its score contradicts is not taken: the
                        # result kept before stays, a match without one waits for a row that agrees.
                        refused=[m.id for m in new_results if result_conflict(m)]
                        if refused:
                            log.warning("HLTV: победитель не совпадает со счётом, событие %s, матчи %s: результат не принят",
                                        event_id,refused)
                            new_results=[m for m in new_results if m.id not in refused]
                        old_results={m.id:m for m in results}
                        corrected=[m.id for m in new_results if m.id in old_results and
                            (m.winner,m.score1,m.score2)!=(old_results[m.id].winner,old_results[m.id].score1,old_results[m.id].score2)]
                        if corrected:
                            self.last_correction={"event_id":event_id,"match_ids":corrected,"time":time.time()}
                            log.info("HLTV: подтверждённая коррекция результатов события %s, матчей %d",event_id,len(corrected))
                        old_results.update({m.id:m for m in new_results})
                        results=list(old_results.values())
                        fetched[prefix+"results"]=time.time()
                    upcoming=[m for m in fresh if m.id not in {r.id for r in results}]
                    if old_bundle and old_bundle.upcoming and not fresh and any(m.id not in {r.id for r in results} for m in old_bundle.upcoming):
                        raise HltvError("HLTV: расписание исчезло без подтверждённых результатов")
                    self.bundles[event_id]=EventBundle(event_id,page,results,upcoming,time.time())
                    self.resource_at.update(fetched)
                    valid=True
                except HltvBlocked as exc:
                    blocked = True
                    errors.append(f"HLTV/Cloudflare блокирует запросы: {exc}")
                except HltvError as exc:
                    if recheck:
                        log.warning("Проверка завершённой стадии на исправления (событие %s): %s", event_id, exc)
                        continue
                    errors.append(str(exc))
                    blocked=True
                except Exception as exc:  # неожиданная разметка и т.п.
                    log.exception("Ошибка разбора события HLTV %s", event_id)
                    if recheck:
                        continue
                    errors.append(f"Ошибка разбора события {event_id}: {type(exc).__name__}")

            if self.cfg is not active_cfg: return
            # Release v1.0 (BUG-91): the owner switched to the second source while this update ran:
            # its result is not written after the switch (see admin_web, source-mode).
            if self.match_data.enabled: return
            # события, найденные по ссылкам со страниц уже загруженных событий
            if [s for s in ("stage1", "stage2", "playoffs") if s not in self.ev_map] and self.cfg.hltv_keywords:
                links = [link for b in self.bundles.values() if b.page for link in b.page.links]
                for stage, link in classify_major_events(links, self.cfg.hltv_keywords).items():
                    if stage not in self.discovered:
                        self.discovered[stage] = link.id
                        self._force = True  # подтянем новое событие на следующем шаге
            if not self.ev_map and not self.cfg.has_manual_data:
                errors.append("События HLTV не найдены: задайте их в major.json или командой /setevent")

            if attempted: self.last_fetch = time.time()
            if not errors:
                # Bound cache after deliberate event correction; preserve history across major keys.
                self.bundles={eid:b for eid,b in self.bundles.items() if eid in usage}
                self.resource_at={k:v for k,v in self.resource_at.items() if k=="discovery" or k.split(":")[0] in {str(eid) for eid in usage}}
                if valid: self.last_success = self.last_fetch
                self.next_attempt=0
                self._failures=0
            else:
                from .network import backoff
                self._failures=min(self._failures+1,getattr(self.ctx.settings,"hltv_retries",3))
                self.next_attempt=max(time.time()+180,time.time()+backoff(self._failures,60,3600),getattr(self.ctx.hltv,"cooldown_until",0))
            # Layout discovery has its own task; slow Steam cannot stall HLTV.
            if not self._steam_task or self._steam_task.done():
                self._steam_task=asyncio.create_task(self._refresh_steam())
            old = self.snapshot
            new = self._build()
            new.errors = errors + [e for e in new.errors if is_problem(e)]
            self.snapshot = new
            try:
                await self.persist()
            except BaseException:
                self.snapshot = old       # Release v1.0 (BUG-89): see rebuild()
                raise
            for err in errors:
                log.warning("%s", err)
        await self._schedule_closed()
        await self._announce(old, new)
    
    async def _schedule_closed(self):
        steam=getattr(self.ctx,"steam",None)
        if steam and steam.enabled and getattr(steam,"queue",None):
            for key,stage in self.snapshot.stages.items():
                cutoff=stage.steam_lock_at or stage.lock_at
                if stage.status in (LIVE,FINISHED) or key in steam.closed_stages or (cutoff and time.time()>=cutoff):
                    await steam.queue.close_stage(key)
                    if cutoff and time.time()>=cutoff+3600:
                        await steam.queue.close_stage(key,"late")

    async def stop(self):
        await self.match_data.panda.close()
        if self._steam_task:
            self._steam_task.cancel()
            await asyncio.gather(self._steam_task,return_exceptions=True)

    async def rebuild(self) -> None:
        if self.match_data.enabled:
            return await self.match_data.rebuild()
        async with self._lock:
            old = self.snapshot
            new = self._build()
            self.snapshot = new
            if content_hash(snapshot_content(old))!=content_hash(snapshot_content(new)):
                try:
                    await self.persist(with_bundles=False)
                except BaseException:
                    # Release v1.0 (BUG-89): the snapshot in memory changes only with a successful
                    # write. Before, a failed write left the new snapshot in memory only, and the
                    # next step, comparing with memory, saw nothing to save: the database kept the
                    # old status until the next HLTV fetch. Now the next step saves it again.
                    self.snapshot = old
                    raise
        await self._schedule_closed()
        await self._announce(old, new)

    async def _announce(self, old: MajorSnapshot, new: MajorSnapshot) -> None:
        if self.ctx.announcer is None:
            return
        try:
            await self.ctx.announcer.process(old, new, first=self.first_run,
                                             second_source=self.match_data.enabled, at_start=self.at_start)
        except Exception:
            log.exception("Ошибка рассылки объявлений")
        finally:
            # Release v1.0 (BUG-06): the first run of a new database ends with its first data. 1.4.1
            # ended it with the first pass, also one after a failed download: the stages already
            # under way when the data came were then announced as news.
            if self.last_success:
                self.first_run = False


class Announcer:
    """Автоматические сообщения в группы: старт приёма, напоминание,
    закрытие пиков, итоги стадии. Since 1.4.0 fix 10 the same events are also queued for
    players who turned on notifications in the private chat (bot/private_notify.py).

    Release v1.0 (BUG-01, BUG-04, BUG-05, BUG-17): one set of rules for both data modes (HLTV
    only, and HLTV with PandaScore through the match data coordinator). The update loop looks at
    the clock at every step (``Updater._clock_events``) and every pass after new data looks the
    same way; the passes go one at a time. «Приём закрыт» and the results of a stage are news for
    ``private_notify.MAX_AGE`` from their sport moment (the deadline, the last match of the
    stage): announced while they are news, closed without a message after that, whenever and
    however the bot learns of them. 1.4.1 counted the age, with a second source, from the moment
    the bot saw the event become due and kept that moment in memory and in notes next to the
    stage: a stop between the saved status and the pass closed a fresh «Приём закрыт» without a
    message (BUG-01); with HLTV only it had no limit at all, and after a stop of days the bot
    announced a close or results of days ago (BUG-04, BUG-17).

    Release v1.0 (BUG-11, BUG-16, BUG-107): the messages to the chats go through a queue written
    with the claim of the event and are sent by bot/group_notify.py in its own task, with retries."""

    def __init__(self, ctx: "AppContext"):
        self.ctx = ctx
        self._busy = asyncio.Lock()
        from .group_notify import GroupNotifier
        self.groups = GroupNotifier(ctx, self)

    async def process(self, old: MajorSnapshot, new: MajorSnapshot, first: bool = False, *,
                      clock: bool = False, second_source: bool = False,
                      at_start: tuple[str, dict[str, str], bool] | None = None) -> None:
        """Announces what is due now in ``new``; every event once (``announcements``).

        ``clock``: the loop's own look at every step. It steps aside while another pass is at work
        and comes again within a minute; every other pass waits for the one at work (BUG-05: two
        passes at once sent the opening and the reminder). ``old``, ``second_source`` and
        ``at_start`` are what 1.4.1 decided by; they are accepted and no longer change anything."""
        if clock and self._busy.locked():
            return
        async with self._busy:
            await self._pass(new, first, clock)
        await self.groups.flush(new)

    async def _pass(self, new: MajorSnapshot, first: bool, clock: bool) -> None:
        db = self.ctx.db
        key = new.key
        now = time.time()
        # 1.4.1 (NOT-01): private notifications of an event claimed earlier that are not queued
        # yet (an SQLite error, a stop of the bot) are queued now; nothing else is sent again.
        # The loop has its own step for that next to its look at the clock (``_recover_private``).
        notifier = getattr(self.ctx, "private_notify", None)
        if notifier is not None and not clock:
            await notifier.recover(new)
        if first and not await db.has_announcements(key):
            # Первый запуск посреди мажора: не спамим старыми событиями
            for sk, stage in new.stages.items():
                if stage.status in (LIVE, FINISHED):
                    for kind in ("open", "remind", "lock", "finish" if stage.status == FINISHED else ""):
                        if kind:
                            await db.claim_announcement(key, sk, kind)
        for sk in STAGE_KEYS:
            stage = new.stages.get(sk)
            if stage is None:
                continue
            if stage.status == OPEN and stage.is_open(now):
                announced = bool(self.ctx.settings.notify_stage_open)
                remind = self.ctx.settings.remind_before
                inside = bool(remind and stage.lock_at and 0 < stage.lock_at - now <= remind)
                # An opening announced inside the reminder window is the reminder too. Release v1.0
                # (BUG-107): only for the chats it reaches; a chat it never reaches gets the reminder.
                just_opened = await self._claim(key, sk, "open", announced, fallback="remind" if inside else None)
                if just_opened and announced:
                    await self._private(new, sk, "open")
                if inside:
                    # 1.4.1 fix 1: only an opening that was announced stands for the reminder. With
                    # «Открытие прогнозов» off, a stage first seen open inside the window (a long
                    # reminder, the owner unlocking it in the last hour, the bot down until then)
                    # was told to nobody.
                    told = just_opened and announced
                    if await self._claim(key, sk, "remind", not told) and not told:
                        await self._private(new, sk, "remind")
            elif stage.status == LIVE:
                if await self._due(key, sk, "lock", stage, now):
                    await self.pull_steam(sk)  # финальные пики из игры — до сводки
                    if await self._claim(key, sk, "lock"):
                        await self._private(new, sk, "lock")
                await self._late_steam_pull(new, sk, now)
            elif stage.status == FINISHED:
                if not await self._due(key, sk, "finish", stage, now):
                    continue
                # Of a finished stage only the results are told; a close not told by now is not.
                if await db.claim_announcement(key, sk, "lock"):
                    from .private_notify import too_old
                    log.info("Объявления: %s, событие lock %s и закрыто без сообщения", sk,
                             LATE if too_old(stage, "lock", now) else "не объявлено до конца стадии,")
                await self._late_steam_pull(new, sk, now)
                if await self._claim(key, sk, "finish"):
                    await self._private(new, sk, "finish")

    async def _claim(self, key: str, sk: str, kind: str, told: bool = True, *, fallback: str | None = None) -> bool:
        """Claims an event once. ``told``: the event is announced (its messages are queued);
        otherwise it is only marked. 1.4.1 (NOT-01): the claim and the record that the private
        notifications are due are one transaction (Database.claim_event). Release v1.0 (BUG-11):
        the rows of the group chats are written in that transaction as well."""
        if not told:
            return await self.ctx.db.claim_announcement(key, sk, kind)
        private = getattr(self.ctx, "private_notify", None) is not None
        return await self.ctx.db.claim_event(key, sk, kind, private=private, groups=True, fallback=fallback)

    async def _private(self, snap: MajorSnapshot, sk: str, kind: str) -> None:
        """1.4.0 fix 10: the same event for players who turned on notifications in the private
        chat. Only queues rows (one SQL statement); bot/private_notify.py sends them at its own
        pace, so the group messages are not delayed and a failure here never stops them.
        1.4.1 (NOT-01): a failure leaves the event recorded as due (``PrivateNotifier.recover``)."""
        notifier = getattr(self.ctx, "private_notify", None)
        if notifier is not None:
            await notifier.fan_out(snap.key, sk, kind)

    async def _claimed(self, key: str, sk: str, kind: str) -> bool:
        rows = await self.ctx.db._q("SELECT 1 FROM announcements WHERE major=? AND stage=? AND kind=?", (key, sk, kind))
        return bool(rows)

    async def _due(self, key: str, sk: str, kind: str, stage: Any, now: float) -> bool:
        """Whether the «lock» / «finish» of a started stage is announced in this pass: not claimed
        yet, still news, and the imports from the game queued at its close are done (as before).
        Release v1.0 (BUG-01, BUG-04, BUG-17): the same rule in both data modes, at every look. An
        event older than it is news (``private_notify.MAX_AGE`` from its sport moment) is closed
        without a message, whatever kept it: the bot was down, the data came late, or the imports
        took that long."""
        if await self._claimed(key, sk, kind):
            return False
        from .private_notify import too_old
        if too_old(stage, kind, now):
            waited = await self._imports_pending(key, sk)
            await self._close(key, sk, kind, "ждало сверки со Steam дольше, чем остаётся новостью," if waited else LATE)
            return False
        return not await self._imports_pending(key, sk)

    async def _close(self, key: str, sk: str, kind: str, why: str) -> None:
        """Claims the «lock» (and, of a finished stage, the «finish») without a message."""
        for each in ("lock", "finish") if kind == "finish" else ("lock",):
            if await self.ctx.db.claim_announcement(key, sk, each) and each == kind:
                log.info("Объявления: %s, событие %s %s и закрыто без сообщения", sk, kind, why)

    async def _imports_pending(self,major,sk):
        steam=getattr(self.ctx,"steam",None)
        if not steam or not getattr(steam,"queue",None): return False
        rows=await self.ctx.db._q("SELECT 1 FROM steam_jobs WHERE major_key=? AND stage=? AND operation='pull' AND automatic=1 AND status IN ('queued','running','retry_wait') LIMIT 1",(major,sk))
        return bool(rows)

    async def _import_warning(self,major,sk):
        steam=getattr(self.ctx,"steam",None)
        if not steam or not getattr(steam,"queue",None): return ""
        from .private_notify import UNCHECKED_IMPORT       # Release v1.0 (BUG-43): repaired failures do not count
        rows=await self.ctx.db._q(UNCHECKED_IMPORT+" LIMIT 1",(major,sk))
        return "⚠️ Некоторые прогнозы Steam не удалось проверить; ниже сохранённые в боте данные.\n" if rows else ""

    async def pull_steam(self, sk: str) -> None:
        steam = getattr(self.ctx, "steam", None)
        if steam is None or not steam.enabled or getattr(steam,"queue",None):
            return
        try:
            count = await steam.pull_stage_all(sk)
            if count:
                log.info("Steam: подтянуты пики из игры на %s у %d игроков", sk, count)
        except Exception:
            log.exception("Steam: не удалось подтянуть пики из игры")

    async def _late_steam_pull(self, snap: MajorSnapshot, sk: str, now: float) -> None:
        # Valve закрывает приём по фактическому началу матча — ещё раз сверяемся через час
        stage = snap.stages[sk]
        steam = getattr(self.ctx, "steam", None)
        if steam is None or not steam.enabled or not stage.lock_at or now < stage.lock_at + 3600:
            return
        if await self.ctx.db.claim_announcement(snap.key, sk, "steam_late"):
            await self.pull_steam(sk)

    async def _chats(self) -> list[int]:
        return [c["chat_id"] for c in await self.ctx.db.get_active_chats()]

    async def _send_chunks(self, chat_id: int, chunks: list[str], markup: Any = None,
                           kind: str = KIND_RESULT, skip: int = 0) -> int:
        """Sends the parts of a long message from ``skip`` on and returns how many parts the chat
        has by now. Release v1.0 (BUG-11): the first part that fails stops the message, and the
        group sender tries again from that part; the parts already in the chat are not sent again
        (1.4.1 went on with the next part and the failed one was lost)."""
        done = skip
        for i, chunk in enumerate(chunks):
            if i < skip:
                continue
            if i > skip:
                await asyncio.sleep(0.1)
            result = await send_tracked(self.ctx, chat_id, chunk, kind,
                                        reply_markup=markup if i == len(chunks) - 1 else None)
            if result is None:
                return done
            done = i + 1
            chat_id = getattr(getattr(result, "chat", None), "id", None) or chat_id   # moved to a supergroup
        return done

    @property
    def quiet(self):
        return self.ctx.settings.group_message_mode != "classic"

    def _stale(self, snap):
        diag = getattr(self.ctx.updater, "diagnostics", None)
        return not snap.updated_at or bool(diag and diag().get("stale"))

    def _pick_button(self, kind: str | None = None):
        """The chat's «Открыть Pick’em» button, made for the chat the message goes to: Release v1.0
        (BUG-77), after a move to a supergroup the button leads to the new chat."""
        from .keyboards import group_pick_button

        def make(chat_id: int):
            markup = group_pick_button(self.ctx, chat_id)
            if markup and kind in ("open", "remind"):
                markup.inline_keyboard[0][0].text = "Поставить Pick’em" if kind == "open" else "Проверить прогноз"
            return markup
        return make

    async def _compact(self, snap, stage, chat_id, kind, *, count=None, passed=None, warning=False) -> str:
        from .compact import event
        from .team_icons import cached
        metrics = self.ctx.quiet_metrics
        if self.ctx.snapshot.key != snap.key:
            metrics["event_skips"] += 1
            return "skipped"
        metrics["event_attempts"] += 1
        result = await send_tracked(
            self.ctx, chat_id, event(stage, kind, self.ctx.tz, count=count, passed=passed,
                                     warning=warning, stale=self._stale(snap),team_icons=cached(self.ctx,"direct",stage),major=snap.name),
            KIND_RESULT if kind in ("lock", "finish") else KIND_NOTICE,
            reply_markup=self._pick_button(kind),
            replace_same=kind in ("open", "remind"), single_attempt=True)
        metrics["event_success" if result is not None else "event_errors"] += 1
        return "sent" if result is not None else "failed"

    async def deliver_to(self, snap: MajorSnapshot, sk: str, kind: str, chat_id: int, *,
                         skip: int = 0) -> tuple[str, int, float]:
        """One announcement to one chat, for the group sender (Release v1.0, BUG-11). Returns
        (status, parts, pause): «sent»; «skipped» (nothing to tell this chat: no forecast in it, or
        the bot has another Major now); or why Telegram did not take it (``service.SEND_FAILURE``:
        «network», «flood» with the pause Telegram asked for, «gone», «rejected»). ``parts``: how
        many parts of a long message the chat has by now."""
        from .service import SEND_FAILURE
        SEND_FAILURE.set(None)
        if sk not in snap.stages:
            return "skipped", skip, 0.0
        if kind == "open":
            status, parts = await self._open_to(snap, sk, chat_id)
        elif kind == "remind":
            status, parts = await self._remind_to(snap, sk, chat_id)
        elif kind == "lock":
            status, parts = await self._lock_to(snap, sk, chat_id, skip)
        elif kind == "finish":
            status, parts = await self._finish_to(snap, sk, chat_id, skip)
        else:
            return "skipped", skip, 0.0
        if status != "failed":
            return status, parts, 0.0
        failure = SEND_FAILURE.get() or ("network", 0.0)
        return failure[0], parts, float(failure[1] or 0.0)

    async def _open_to(self, snap: MajorSnapshot, sk: str, chat_id: int) -> tuple[str, int]:
        stage = snap.stages[sk]
        if self.quiet:
            return await self._compact(snap, stage, chat_id, "open"), 0
        msg = await send_tracked(self.ctx, chat_id, texts.announce_open_text(snap, stage, self.ctx.tz), KIND_NOTICE,
                                 reply_markup=self._pick_button(), replace_same=True)
        return ("sent", 1) if msg is not None else ("failed", 0)

    async def _remind_to(self, snap: MajorSnapshot, sk: str, chat_id: int, players: Any = None) -> tuple[str, int]:
        stage = snap.stages[sk]
        if players is None:
            from .db import PickUsers
            players = PickUsers(sorted(await self.ctx.db.get_stage_picks(snap.key, sk)))
        done = len(await chat_participants(self.ctx, chat_id, players))
        if self.quiet:
            return await self._compact(snap, stage, chat_id, "remind", count=done), 0
        msg = await send_tracked(self.ctx, chat_id, texts.announce_remind_text(stage, done, self.ctx.tz),
                                 KIND_NOTICE, reply_markup=self._pick_button(), replace_same=True)
        return ("sent", 1) if msg is not None else ("failed", 0)

    async def _lock_to(self, snap: MajorSnapshot, sk: str, chat_id: int, skip: int = 0) -> tuple[str, int]:
        stage = snap.stages[sk]
        picks, users = await chat_stage_picks(self.ctx, chat_id, sk)
        if not picks:
            if self.quiet:
                self.ctx.quiet_metrics["event_skips"] += 1
            return "skipped", skip
        warning = await self._import_warning(snap.key, sk)
        if self.quiet:
            return await self._compact(snap, stage, chat_id, "lock", count=len(picks), warning=bool(warning)), skip
        header, blocks, footer = texts.group_users_blocks(
            snap, stage, picks, users, self.ctx.tz, self.ctx.cfg.pass_threshold, True)
        reason="стартовала — пики закрыты!" if stage.matches or any(m.live for m in stage.upcoming) else "— приём закрыт, статус уточняется"
        header = f"🔒 <b>{texts.esc(stage.title)} {reason}</b>\n\n" + warning + header
        chunks = texts.split_messages(header, blocks, footer)
        done = await self._send_chunks(chat_id, chunks, skip=skip)
        return ("sent" if done >= len(chunks) else "failed"), done

    async def _finish_to(self, snap: MajorSnapshot, sk: str, chat_id: int, skip: int = 0) -> tuple[str, int]:
        stage = snap.stages[sk]
        picks, users = await chat_stage_picks(self.ctx, chat_id, sk)
        if not picks:
            if self.quiet:
                self.ctx.quiet_metrics["event_skips"] += 1
            return "skipped", skip
        warning = await self._import_warning(snap.key, sk)
        if self.quiet:
            from .scoring import evaluate
            evaluations = [evaluate(stage, p, self.ctx.cfg.pass_threshold) for p in picks.values()]
            passed = (sum(bool(ev["passed"]) for ev in evaluations)
                      if not warning and all(ev and not ev.get("pending") and not ev.get("unresolved") for ev in evaluations)
                      else None)
            return await self._compact(snap, stage, chat_id, "finish", count=len(picks), passed=passed,
                                       warning=bool(warning)), skip
        header, blocks, footer = texts.group_users_blocks(
            snap, stage, picks, users, self.ctx.tz, self.ctx.cfg.pass_threshold, True)
        header = warning + header
        if stage.kind == "playoffs":
            header = texts.champion_text(snap, stage) + "\n\n" + header
        else:
            header = f"🏁 <b>{texts.esc(stage.title)} завершена — итоги Pick'em!</b>\n\n" + header
        chunks = texts.split_messages(header, blocks, footer)
        if stage.kind == "playoffs":
            rows, all_users = await chat_leaderboard(self.ctx, chat_id)
            h, b, f = texts.leaderboard_blocks(snap, rows, all_users)
            chunks += texts.split_messages("🏁 <b>Итоговая таблица</b>\n" + h, b, f, sep="\n")
        done = await self._send_chunks(chat_id, chunks, skip=skip)
        return ("sent" if done >= len(chunks) else "failed"), done

    # Every active chat at once, without the queue: kept for tools and tests of the texts.
    async def announce_open(self, snap: MajorSnapshot, sk: str) -> None:
        for chat_id in await self._chats():
            await self._open_to(snap, sk, chat_id)
            await asyncio.sleep(0.1)

    async def announce_remind(self, snap: MajorSnapshot, sk: str) -> None:
        from .db import PickUsers
        players = PickUsers(sorted(await self.ctx.db.get_stage_picks(snap.key, sk)))   # 1.4.0 fix 4: once for all chats
        for chat_id in await self._chats():
            await self._remind_to(snap, sk, chat_id, players)
            await asyncio.sleep(0.1)

    async def announce_lock(self, snap: MajorSnapshot, sk: str) -> None:
        for chat_id in await self._chats():
            await self._lock_to(snap, sk, chat_id)
            await asyncio.sleep(0.1)

    async def announce_finish(self, snap: MajorSnapshot, sk: str) -> None:
        for chat_id in await self._chats():
            await self._finish_to(snap, sk, chat_id)
            await asyncio.sleep(0.1)
