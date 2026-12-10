"""Общий рейтинг всех игроков мажора (v1.4.0).

Who is in: every player with an on-time (competitive) forecast for at least one
stage of the Major. Late-only forecasts and drafts are not counted (the same
reader as group ratings, ``Database._COMPETITIVE``).

Places:
- tournament: points (all correct picks, up to 37), then passes (up to 6); equal
  points and passes share a place (1, 1, 3);
- one stage: correct picks of that stage; an equal count shares a place.

Names follow the player's own choice (table ``rating_names``): «Имя и первая буква
фамилии» or «Скрытый игрок»; without a choice the player is hidden. 1.5.1 (Xel
2026-12-05): or «Свой ник», a nick the player typed (table ``rating_nicks``, rules in
``check_nick``). Consent to a group rating is not consent to the global one: group
ratings keep Telegram names under their own rules and never read these tables.

Rows carry an opaque key per Major (``group_view.player_key`` with the scope
``global:<major>``), never a Telegram ID. Forecasts and per-team summaries are
never part of a global rating response.

The table is computed once per accepted data revision (and at most every
``MIN_INTERVAL`` seconds when only saved forecasts changed) and served from
memory; requests only read it. The archive freezes the same table when the bot
switches to the next Major (bot/archive.py).
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from . import perf
from .config import STAGE_KEYS, SWISS_STAGES
from .group_view import player_key
from .major import FINISHED, LIVE, StageData
from .nick_rules import NICK_MAX, NICK_MIN, NICK_RULES, NickError, check_nick, nick_key  # noqa: F401
from .scoring import evaluate

SCOPES = ("tournament",) + STAGE_KEYS
FIRST_PAGE = 10
PAGE = 20
MAX_LIMIT = 50
MIN_INTERVAL = perf.RATING_MIN_INTERVAL   # seconds between recomputes caused only by saved forecasts (v1.4.0: 30)
# Release v1.0 (BUG-08): and at least this many times what the last recompute took, so that the table
# of a large Major takes a small share of the bot's time (50 000 players on 0.2 vCPU: 8-10 s a recompute,
# about every 4-5 minutes instead of every 30 s; 5 000 players: well under a second, MIN_INTERVAL rules).
COST_FACTOR = 30
HIDDEN_NAME = "Скрытый игрок"
NAME_VARIANTS = ("short", "hidden", "custom")
CELL_FIELDS = ("correct", "wrong", "pending", "total", "passed", "failed", "challenges_done")

# 1.5.1 (Xel 2026-12-05): «Свой ник» in the global rating. 1.5.2: its rules are checked in
# bot/nick_rules.py (second full audit, FB-01 and FB-02); the names stay importable from here.
NICK_REMOVED_KEY = "rating:nick-removed:"   # + user id: a nick the bot or an admin took back (see migrate_nicks)


def rating_name(user: dict[str, Any] | None, variant: str | None, nick: str | None = None) -> tuple[str, bool]:
    """(name, hidden). «short» = first name and the first letter of the last name
    from Telegram («Максим К.»); «custom» = the player's own nick (1.5.1); anything
    else, including no choice, is hidden."""
    if variant == "custom" and nick:
        return nick, False
    if variant != "short":
        return HIDDEN_NAME, True
    from .compact import short
    user = user or {}
    first = short(user.get("first_name") or "", 24)
    last = short(user.get("last_name") or "", 64)
    letter = next((ch for ch in last if ch.isalpha()), "")
    if not first:
        return HIDDEN_NAME, True
    return (first + (" " + letter.upper() + "." if letter else "")), False


def _stage_copy(stage: StageData) -> StageData:
    """Read-only copy of what scoring needs, so the computation can run in a thread
    while the updater replaces the live snapshot."""
    return StageData(key=stage.key, kind=stage.kind, title=stage.title, status=stage.status,
                     records={k: list(v) for k, v in (stage.records or {}).items()},
                     po={k: (list(v) if isinstance(v, list) else v) for k, v in (stage.po or {}).items()})


def started(stage: StageData) -> bool:
    return stage.status in (LIVE, FINISHED)


@dataclass
class Board:
    major: str
    revision: int = 0
    epoch: int = -1
    computed_at: float = 0.0
    threshold: int = 5
    stage_order: list[str] = field(default_factory=list)
    stage_status: dict[str, str] = field(default_factory=dict)
    stage_kind: dict[str, str] = field(default_factory=dict)
    points: dict[int, int] = field(default_factory=dict)
    passes: dict[int, int] = field(default_factory=dict)
    cells: dict[int, dict[str, Any]] = field(default_factory=dict)   # uid -> stage -> cell | None
    lists: dict[str, list[int]] = field(default_factory=dict)        # scope -> uids in order
    places: dict[str, dict[int, int]] = field(default_factory=dict)  # scope -> uid -> place
    shared: dict[str, dict[int, int]] = field(default_factory=dict)  # scope -> place -> players
    index: dict[str, dict[int, int]] = field(default_factory=dict)   # scope -> uid -> position
    keys: dict[int, str] = field(default_factory=dict)
    by_key: dict[str, int] = field(default_factory=dict)

    def ready(self, scope: str) -> bool:
        if scope == "tournament":
            return any(s in (LIVE, FINISHED) for s in self.stage_status.values())
        return self.stage_status.get(scope) in (LIVE, FINISHED)

    @property
    def pass_total(self) -> int:
        return sum(3 if self.stage_kind.get(k) == "playoffs" else 1 for k in self.stage_order)


def _places(order: list[int], score) -> tuple[dict[int, int], dict[int, int]]:
    places: dict[int, int] = {}
    shared: dict[int, int] = {}
    previous, place = object(), 0
    for i, uid in enumerate(order, 1):
        value = score(uid)
        if value != previous:
            place = i
            previous = value
        places[uid] = place
        shared[place] = shared.get(place, 0) + 1
    return places, shared


def compute(major: str, stages: dict[str, StageData], all_picks: dict[str, dict[int, Any]], threshold: int,
            secret: bytes | None, revision: int = 0, epoch: int = 0) -> Board:
    """Pure computation of the whole table (also used to freeze the archive)."""
    board = Board(major=major, revision=revision, epoch=epoch, computed_at=time.time(), threshold=threshold)
    board.stage_order = [k for k in STAGE_KEYS if k in stages]
    board.stage_status = {k: stages[k].status for k in board.stage_order}
    board.stage_kind = {k: stages[k].kind for k in board.stage_order}
    players: set[int] = set()
    for key in board.stage_order:
        players.update(uid for uid, picks in (all_picks.get(key) or {}).items() if picks)
    for uid in players:
        cells: dict[str, Any] = {}
        points = passes = 0
        for key in board.stage_order:
            picks = (all_picks.get(key) or {}).get(uid)
            if not picks:
                cells[key] = None
                continue
            result = evaluate(stages[key], picks, threshold)
            if result is None:
                cells[key] = {"correct": None}          # saved, the stage has not started
                continue
            cell = {k: result[k] for k in CELL_FIELDS if k in result}
            cells[key] = cell
            points += result["correct"]
            if key in SWISS_STAGES:
                passes += 1 if result["passed"] else 0
            else:
                passes += result.get("challenges_done", 0)
        board.cells[uid] = cells
        board.points[uid] = points
        board.passes[uid] = passes
        board.keys[uid] = player_key("global:" + major, uid, secret)
    board.by_key = {k: u for u, k in board.keys.items()}
    key_of = board.keys.__getitem__
    order = sorted(players, key=lambda u: (-board.points[u], -board.passes[u], key_of(u)))
    board.lists["tournament"] = order
    board.places["tournament"], board.shared["tournament"] = _places(order, lambda u: (board.points[u], board.passes[u]))
    for key in board.stage_order:
        entrants = [u for u in players if board.cells[u].get(key) is not None]
        correct = lambda u: board.cells[u][key].get("correct") or 0
        ordered = sorted(entrants, key=lambda u: (-correct(u), key_of(u)))
        board.lists[key] = ordered
        board.places[key], board.shared[key] = _places(ordered, correct)
    board.index = {scope: {u: i for i, u in enumerate(uids)} for scope, uids in board.lists.items()}
    return board


class GlobalRating:
    """Cached global table of the current Major, recomputed after accepted updates."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.board: Board | None = None
        self._lock = asyncio.Lock()
        self.computations = 0
        self._refresh: asyncio.Task | None = None
        # Release v1.0 (BUG-124): counts the changes of how players are named in the rating (a
        # player hiding the name). An answer carries it; the Mini App asks again for the pages it
        # shows when the next page has another value, as it does for another computed_at.
        self.names_epoch = 0
        self.cost = 0.0          # seconds the last recompute took, reading the forecasts included (BUG-08)

    def _fresh(self, snap) -> bool:
        b = self.board
        if b is None or b.major != snap.key or b.revision != snap.snapshot_revision \
                or b.threshold != self.ctx.cfg.pass_threshold:
            return False
        epoch = getattr(self.ctx.db, "picks_epoch", 0)
        return b.epoch == epoch or time.time() - b.computed_at < self.interval()

    def interval(self) -> float:
        """Seconds between two recomputes caused only by saved forecasts: PERF_RATING_MIN_INTERVAL, or
        COST_FACTOR times what the last recompute took when that is longer (Release v1.0, BUG-08).
        PERF_RATING_MIN_INTERVAL=0 still means after every save. New results are not held back."""
        return max(float(MIN_INTERVAL), COST_FACTOR * self.cost) if MIN_INTERVAL > 0 else 0.0

    async def get(self, snap=None) -> Board:
        """The table of ``snap`` (default: the current snapshot). Release v1.0 (BUG-39): a caller
        that builds an answer passes the snapshot it captured first, so the table and the rest of
        the answer come from one snapshot even when the Major changes during the computation."""
        snap = snap if snap is not None else self.ctx.snapshot
        if self._fresh(snap):
            return self.board  # type: ignore[return-value]
        b = self.board
        if perf.RATING_BACKGROUND and b is not None and b.major == snap.key and b.revision == snap.snapshot_revision \
                and b.threshold == self.ctx.cfg.pass_threshold:
            # PERF_RATING_BACKGROUND=1 (the default since Release v1.0, BUG-08): only saved forecasts
            # changed, results did not, so the current table is served at once and refreshed in the
            # background.
            if self._refresh is None or self._refresh.done():
                self._refresh = asyncio.create_task(self._background())
            return b
        return await self._recompute(snap)

    async def _background(self) -> None:
        try:
            await self._recompute()
        except Exception:
            import logging
            logging.getLogger(__name__).warning("Общий рейтинг не пересчитан; повтор при следующем запросе")

    async def _recompute(self, snap=None) -> Board:
        async with self._lock:
            snap = snap if snap is not None else self.ctx.snapshot
            if self._fresh(snap):
                return self.board  # type: ignore[return-value]
            epoch = getattr(self.ctx.db, "picks_epoch", 0)
            started = time.monotonic()
            stages = {k: _stage_copy(st) for k, st in snap.stages.items()}
            picks = await self.ctx.db.get_all_picks(snap.key)
            board = await asyncio.to_thread(compute, snap.key, stages, picks, self.ctx.cfg.pass_threshold,
                                            getattr(self.ctx.db, "player_secret", None), snap.snapshot_revision, epoch)
            self.cost = time.monotonic() - started
            # Release v1.0 (BUG-39): the table of a snapshot replaced meanwhile is answered to
            # its caller but not kept.
            current = self.ctx.snapshot
            if current.key == snap.key and current.snapshot_revision == snap.snapshot_revision:
                self.board = board
            self.computations += 1
            return board


def board_for(ctx) -> GlobalRating:
    service = getattr(ctx, "global_rating", None)
    if service is None:
        service = ctx.global_rating = GlobalRating(ctx)
    return service


# ----------------------------------------------------------------- responses
async def names_for(db, uids) -> dict[int, tuple[str, bool]]:
    uids = sorted(set(uids))
    if not uids:
        return {}
    users = await db.get_users(uids)
    choices = await db.rating_name_choices(uids)
    return {u: rating_name(users.get(u), *choices.get(u, (None, None))) for u in uids}


def name_block(user: dict[str, Any], variant: str | None, nick: str | None) -> dict[str, Any]:
    """The player's own name choice as answers carry it (``name``): the choice, the name shown, the
    Telegram short name the screen offers, and the player's nick (1.5.1)."""
    shown, hidden = rating_name(user, variant, nick)
    short_name, short_hidden = rating_name(user, "short")
    return {"variant": variant, "shown": shown, "hidden": hidden,
            "short": None if short_hidden else short_name, "nick": nick if variant == "custom" else None}


REMOVED_REASONS = {"rules": "он не подходит под новые правила ников",
                   "taken": "похожий ник раньше выбрал другой игрок",
                   "admin": "его снял администратор"}


async def removed_note(db, uid: int) -> dict[str, str] | None:
    """1.5.2: the nick the bot or an admin took back from the player, with the reason in words, until the
    player chooses a name again (Database.rating_nick_removed)."""
    reader = getattr(db, "rating_nick_removed", None)
    note = await reader(uid) if reader else None
    if not note:
        return None
    return {"nick": str(note.get("nick") or ""), "reason": note["reason"], "text": REMOVED_REASONS[note["reason"]]}


async def migrate_nicks(ctx) -> dict[str, int] | None:
    """1.5.2: at start, the stored nicks saved under other rules (1.5.1, 1.5.2, also after a rollback) are
    checked again: a nick the rules now refuse, or one that now reads the same as a nick chosen earlier, is
    taken back and its player sees why on the rating screen (Database.rekey_rating_nicks). 1.5.3 (FC-07):
    the notes of players who chose a name since (in an older build) go."""
    import logging
    counts = await ctx.db.rekey_rating_nicks(check_nick, nick_key)
    drop = getattr(ctx.db, "drop_stale_nick_notes", None)
    stale = await drop() if drop else 0
    if stale:
        logging.getLogger(__name__).info("Снято устаревших отметок о снятом нике: %d", stale)
    if counts is None:
        return None
    logging.getLogger(__name__).info(
        "Ники общего рейтинга проверены по действующим правилам: оставлено %d, снято по правилам %d, снято как "
        "похожие на ранее выбранные %d, удалено неиспользуемых %d", counts["kept"], counts["rules"],
        counts["taken"], counts["unused"])
    return counts


def cell_view(cell: Any) -> Any:
    if cell is None:
        return None
    if cell.get("correct") is None:
        return {"correct": None}
    return dict(cell)


def row_view(board: Board, scope: str, uid: int, me: int, names: dict[int, tuple[str, bool]],
             medals: dict[int, dict[str, Any]] | None = None) -> dict[str, Any]:
    name, hidden = names.get(uid, (HIDDEN_NAME, True))
    row: dict[str, Any] = {"key": board.keys[uid], "place": board.places[scope].get(uid) if board.ready(scope) else None,
                           "name": name, "hidden": hidden, "me": uid == me,
                           # 1.5.1: the medal icon (level and design only; None without a medal)
                           "medal": (medals or {}).get(uid)}
    if scope == "tournament":
        row.update(points=board.points[uid], passes=board.passes[uid],
                   stages={k: cell_view(board.cells[uid].get(k)) for k in board.stage_order})
    else:
        row.update(cell_view(board.cells[uid].get(scope)) or {})
    return row


async def response(ctx, uid: int, scope: str, offset: int, limit: int) -> dict[str, Any]:
    # Release v1.0 (BUG-39): the snapshot is captured before the table is read, and the table is
    # of that snapshot. Before, the Major's key and name were read after the awaits: when the
    # Major changed meanwhile, the answer named the new Major over the old table.
    snap = ctx.snapshot
    service = board_for(ctx)
    board = await service.get(snap)
    names_epoch = service.names_epoch            # read before the names (BUG-124)
    order = board.lists.get(scope, [])
    total = len(order)
    offset = max(0, min(offset, total))
    page = order[offset: offset + limit]
    mine = uid in board.index.get(scope, {})
    around: list[int] = []
    if mine and board.ready(scope):
        i = board.index[scope][uid]
        around = order[max(0, i - 1): i + 2]
    names = await names_for(ctx.db, [*page, *around, uid])
    from . import medals as medal_service
    medals = await medal_service.rows_for(ctx, [*page, *around, uid])
    me_row = None
    if mine:
        me_row = row_view(board, scope, uid, uid, names, medals)
        place = me_row["place"]
        me_row["index"] = board.index[scope][uid]
        me_row["shared"] = board.shared[scope].get(place, 1) if place else None
        me_row["below"] = (total - (place + me_row["shared"] - 1)) if place else None
    variant, nick = (await ctx.db.rating_name_choices([uid])).get(uid, (None, None))
    user = (await ctx.db.get_users([uid])).get(uid) or {}
    result = {
        "ok": True, "scope": scope, "ready": board.ready(scope),
        "major": {"key": snap.key, "name": snap.name},
        "computed_at": board.computed_at, "names_epoch": names_epoch,
        "total": total, "players": len(board.lists.get("tournament", [])),
        "pass_total": board.pass_total, "threshold": board.threshold,
        "stage": {"key": scope, "status": board.stage_status.get(scope)} if scope != "tournament" else None,
        "offset": offset, "more": offset + len(page) < total,
        "rows": [row_view(board, scope, u, uid, names, medals) for u in page],
        "me": me_row,
        "around": [row_view(board, scope, u, uid, names, medals) for u in around],
        "name": name_block(user, variant, nick),
    }
    removed = await removed_note(ctx.db, uid)
    if removed:   # 1.5.2: only while there is a note, so the block stays as 1.5.1 gave it otherwise
        result["name"]["removed"] = removed
    return result


async def player(ctx, uid: int, key: str) -> dict[str, Any] | None:
    board = await board_for(ctx).get()
    target = board.by_key.get(key)
    if target is None:
        return None
    scope = "tournament"
    place = board.places[scope].get(target) if board.ready(scope) else None
    shared = board.shared[scope].get(place, 1) if place else None
    others: list[int] = []
    if place and shared == 2:
        start = board.index[scope][target] - 1
        others = [u for u in board.lists[scope][max(0, start): start + 3]
                  if u != target and board.places[scope].get(u) == place]
    names = await names_for(ctx.db, [target, uid, *others])
    from . import medals as medal_service
    medals = await medal_service.rows_for(ctx, [target, uid])
    row = row_view(board, scope, target, uid, names, medals)
    row.update(shared=shared, shared_with=names[others[0]][0] if others else None)
    # 1.5.1: «Заслуги»: the medal and the number of done tasks (never which); «Администратор» and the past
    # Majors only for a player who shows a name.
    try:
        row["merits"] = await medal_service.card(ctx, target, names[target][1])
    except Exception:
        row["merits"] = None
    mine = row_view(board, scope, uid, uid, names, medals) if uid in board.points else None
    if mine is not None:
        mine["merits"] = {k: v for k, v in (await medal_service.card(ctx, uid, True)).items()} if row["merits"] else None
    return {"ok": True, "player": row, "me": mine, "ready": board.ready(scope), "total": len(board.lists[scope]),
            "pass_total": board.pass_total, "threshold": board.threshold,
            "stage_status": board.stage_status, "computed_at": board.computed_at}


async def group_places(ctx, uid: int, groups: list[dict[str, Any]], members_of) -> None:
    """«2 место из 7 · 9 очков» for each listed group, from the global table: the
    group's current members who have a forecast, ordered like the group rating
    (points, then passes; equal values share a place). Sets place/of/points on
    each group dict where the viewer has a forecast; nothing else is exposed."""
    board = await board_for(ctx).get()
    if uid not in board.points or not board.ready("tournament"):
        return
    mine = (board.points[uid], board.passes[uid])
    for group in groups:
        members = await members_of(group)
        if members is None:
            continue
        if uid not in members:
            # Release v1.0 (BUG-123): the members are read after the list of groups. A viewer who
            # left this group's rating meanwhile (withdrew the consent) gets no place, and the row
            # shows the consent as it is now. Before: «2 место из 1» with the consent shown on.
            if group.get("inline_context"):
                group["consent"], group["members"] = False, None
            continue
        scored = [(board.points[u], board.passes[u]) for u in members if u in board.points]
        if not scored:
            continue
        group["place"] = 1 + sum(1 for s in scored if s > mine)
        group["of"] = len(scored)
        group["points"] = mine[0]
