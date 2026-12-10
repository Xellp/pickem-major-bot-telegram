"""Local pick intake policy (v1.3.1, owner section 10).

Sporting state (status / lock_at / steam_lock_at / results) is official data and
is never rewritten here.  The *local* intake mode is a separate administrator
setting persisted per major+stage in ``settings`` (``lock:<major>:<stage>``):

* ``auto``   – follow the official status and deadline (previous behaviour);
* ``locked`` – the bot does not accept picks for the stage;
* ``open``   – the bot accepts picks even after the official deadline/start or
  when the stage is already finished, provided a valid roster exists.

Picks saved while the stage is *officially* closed are "late": they are kept as
the user's local forecast but never replace the on-time competitive version
(see ``Database.save_picks(late=True)``) and are never pushed to Steam.
"""
from __future__ import annotations

import time
from typing import Any

AUTO = "auto"
LOCKED = "locked"
OPEN = "open"
MODES = (AUTO, LOCKED, OPEN)

# Stored values. v1.3.1 writes "manual_open" for the deadline-independent manual
# OPEN. v1.3.0 wrote "safe_open" for a deadline-bound /unlock which behaved like
# AUTO (it never changed the status); it is deliberately NOT upgraded to a
# late-accepting OPEN, so an old forgotten /unlock cannot reopen a closed stage.
_STORED = {"locked": LOCKED, "manual_open": OPEN}


def normalize(value: Any) -> str:
    return _STORED.get(value, AUTO) if isinstance(value, str) else AUTO


def roster_ready(stage) -> bool:
    """A stage can accept picks only with a complete, unambiguous roster.

    Release v1.0 (BUG-139): two names that differ in letter case, spaces or Unicode form only are
    one team listed twice (config.exact_name); before, only the letter case was compared."""
    from .config import exact_name
    from .hltv import is_tbd
    names = [t.name for t in getattr(stage, "teams", []) or []]
    # 1.5.1 (FA-21, Xel's A22): «TBD», «TBA» or «?» is a place still free, not a team (the same
    # check as the roster of HLTV); before, a manual roster with «TBD» opened the stage.
    if not names or any(not isinstance(n, str) or not n.strip() or is_tbd(n) for n in names):
        return False
    if len({exact_name(n) for n in names}) != len(names):
        return False
    if stage.kind == "playoffs":
        bracket = stage.bracket or []
        flat = [n for pair in bracket for n in pair]
        return len(names) == 8 and len(bracket) == 4 and len(set(flat)) == 8 and set(flat) <= set(names)
    return len(names) == 16


def bracket_confirmed(stage) -> bool:
    """1.5.1 (FA-01, FA-02): the playoff bracket is official: the owner's (major.json) or the game's
    (Pick'em Valve), not pairs guessed from the schedule of the source (major.BRACKET_CONFIRMED).
    Before, «Авто» opened the playoff as soon as the source listed four pairs, days before Valve
    opened its Pick'em, and the order of the guessed pairs could split the halves wrongly.
    A stage that does not say where its bracket came from (a snapshot of 1.5.0 before the first
    update) counts as before."""
    if getattr(stage, "kind", None) != "playoffs":
        return True
    po = getattr(stage, "po", None)
    return not (isinstance(po, dict) and po.get("bracket_src") == "source")


def window_open(stage, now: float | None = None) -> bool:
    """The official window by status, deadline and roster (what «Авто» followed up to 1.5.0)."""
    from .major import OPEN as STATUS_OPEN
    now = time.time() if now is None else now
    return (stage.status == STATUS_OPEN and (stage.lock_at is None or now < stage.lock_at)
            and roster_ready(stage))


def official_open(stage, now: float | None = None) -> bool:
    """Official/automatic acceptance window, independent of any manual mode.

    Release v1.0 (BUG-139): only with a complete roster of distinct teams, as the manual OPEN.
    Before, «Авто» never checked it: 16 names with one team twice took on-time forecasts.
    1.5.1 (FA-01): and for the playoff only with an official bracket (bracket_confirmed)."""
    return window_open(stage, now) and bracket_confirmed(stage)


def accepting(stage, now: float | None = None) -> bool:
    mode = getattr(stage, "intake", AUTO)
    if mode == LOCKED:
        return False
    if mode == OPEN:
        return roster_ready(stage)
    return official_open(stage, now)


def late(stage, now: float | None = None) -> bool:
    """True when a save would be accepted only because of a manual OPEN.

    1.5.1 (FA-01): judged by the official window (status, deadline). A manual OPEN of a playoff whose
    bracket only the source gave (no Steam, Valve not answering) is the owner's «open by the source's
    bracket»: forecasts saved before the deadline are on time."""
    return accepting(stage, now) and not window_open(stage, now)


def sport_reopenable(old, now: float | None = None, new=None) -> bool:
    """Whether a previously LIVE stage may legitimately return to OPEN because the
    rebuilt official data says it has not started (no results, nothing live,
    deadline still ahead).  Used by snapshot builders instead of the retired
    ``admin_web.can_open`` override coupling.

    Release v1.0 (BUG-128): the rebuilt stage `new` is judged when given. Before, only the old
    stage was, and it still held the LIVE the source has dropped since, so a false LIVE kept the
    stage closed until that match ended."""
    now = time.time() if now is None else now
    stage = old if new is None else new
    return bool(stage.lock_at and now < stage.lock_at and not stage.matches and
                not any(m.live or m.confirmed_live for m in stage.upcoming))


def mode_of(value: Any) -> str:
    """In-memory override (already a mode name) or a raw stored value."""
    return value if value in MODES else normalize(value)


def apply(snapshot, overrides: dict[str, str] | None) -> None:
    """Attach the local intake mode to every stage of a snapshot.

    ``overrides`` is the updater's in-memory map, already normalized from the
    stored values by ``Updater._load_overrides`` (so it holds ``open``/``locked``).
    Raw stored values are only interpreted through ``normalize`` there: a raw
    legacy ``open``/``safe_open`` row in the DB therefore still means AUTO."""
    overrides = overrides or {}
    for key, stage in snapshot.stages.items():
        stage.intake = mode_of(overrides.get(key))


def describe(stage, now: float | None = None) -> dict[str, Any]:
    """Public, non-secret DTO used by player state and admin screens."""
    from .major import FINISHED, LIVE
    now = time.time() if now is None else now
    mode = getattr(stage, "intake", AUTO)
    ready = roster_ready(stage)
    confirmed = bracket_confirmed(stage)
    started = stage.status in (LIVE, FINISHED) or bool(stage.lock_at and now >= stage.lock_at)
    return {
        "mode": mode,
        "accepting": accepting(stage, now),
        "official_open": official_open(stage, now),
        "late": late(stage, now),
        "roster_ready": ready,
        "bracket_confirmed": confirmed,
        "steam_closed": bool(stage.steam_lock_at and now >= stage.steam_lock_at) or not official_open(stage, now),
        # 1.5.1: why «Авто» waits before the start: the roster (FA-30; before, «Приём закрыт» without
        # a reason) or the official playoff bracket (FA-01)
        "reason": None if accepting(stage, now) else
                  "manual_locked" if mode == LOCKED else
                  "roster_incomplete" if not ready and (mode == OPEN or not started) else
                  "bracket_unconfirmed" if mode == AUTO and window_open(stage, now) and not confirmed else
                  "official_closed",
    }
