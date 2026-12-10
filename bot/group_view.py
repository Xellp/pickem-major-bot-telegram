"""Friends' forecasts in a group rating (v1.3.2).

One row shape for bot groups (/pickem in a group chat) and for card-connected
groups, so the Mini App draws both with the same view.

Visibility rule (the v1.3.1 rule, now applied in one place):
- your own saved forecast is always visible to you;
- another member's forecast is visible once the stage is live or finished, and
  before that only when SHOW_PICKS_BEFORE_LOCK is on;
- members of card-connected groups who agreed to share scores only ("private")
  never expose their forecast, team names or per-pick marks, only the score;
- drafts never leave the device: rows hold saved, competitive (on-time) forecasts.

Rows carry an opaque player key, never a Telegram user ID. Since v1.4.0 the key
is stable: HMAC of the rating scope and the player under a secret kept in the
database (see player_keys), so it survives members joining or leaving and name
changes, and the same person gets unrelated keys in different ratings.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any, Callable, Iterable

from .scoring import evaluate, leaderboard

# Score-only evaluation fields: counts and flags, no team names, no per-pick marks.
SCORE_FIELDS = ("correct", "wrong", "pending", "total", "threshold", "passed", "failed",
                "pass_progress", "pass_remaining", "score", "challenges", "challenges_done")
# Per-stage cell of the tournament table.
STAGE_FIELDS = ("correct", "total", "passed", "failed", "challenges_done")


def display_name(user: dict[str, Any] | None) -> str:
    """Public name for other members: first and last name, else @username, else «Игрок».
    Never falls back to the numeric Telegram ID."""
    user = user or {}
    name = " ".join(str(user.get(k) or "") for k in ("first_name", "last_name")).strip()
    if not name and user.get("username"):
        name = "@" + str(user["username"])
    from .compact import short
    return short(name, 40) or "Игрок"


def picks_open(stage, show_before_lock: bool) -> bool:
    """Whether other members' saved forecasts may be shown for this stage."""
    return bool(show_before_lock) or stage.status in ("live", "finished")


# Fallback for callers without a database (tests, one-off tools): stable within the process.
_PROCESS_SECRET = secrets.token_bytes(32)


def player_key(scope: str, uid: int, secret: bytes | None = None) -> str:
    """Opaque, stable key of one player in one rating scope («chat:<id>», «ig:<id>»,
    «global:<major>»). The key does not reveal the Telegram ID and differs between
    scopes, so a hidden player of the global rating cannot be matched with a named
    row of a group rating. v1.3.2 numbered rows by name (p1, p2, …): a new member
    or a renamed one shifted the keys, and an open friend card could switch to
    another player."""
    digest = hmac.new(secret or _PROCESS_SECRET, f"{scope}:{int(uid)}".encode(), hashlib.sha256).hexdigest()
    return "p" + digest[:16]


def player_keys(ids: Iterable[int], scope: str, secret: bytes | None = None) -> dict[int, str]:
    return {u: player_key(scope, u, secret) for u in set(ids)}


def shared_ranks(rows: list[dict[str, Any]], score: Callable[[dict[str, Any]], Any]) -> None:
    """Equal score → shared place (1, 2, 2, 4); rows without a score get None."""
    previous, rank = object(), None
    for i, row in enumerate(rows, 1):
        value = score(row)
        if value is None:
            row["rank"] = None
            continue
        if value != previous:
            rank = i
        row["rank"] = rank
        previous = value


def stage_rows(stage, stage_picks: dict[int, Any], ids: Iterable[int], me: int, names: dict[int, str],
               keys: dict[int, str], threshold: int, show_before_lock: bool,
               times: dict[int, int | None] | None = None, private: Iterable[int] = ()) -> list[dict[str, Any]]:
    opened = picks_open(stage, show_before_lock)
    private = set(private)
    total = 7 if stage.kind == "playoffs" else 10
    rows = []
    for uid in set(ids):
        picks = stage_picks.get(uid) or None
        mine = uid == me
        visible = picks is not None and (mine or (opened and uid not in private))
        ev = evaluate(stage, picks, threshold) if picks is not None else None
        if ev is not None and not visible:
            ev = {k: ev[k] for k in SCORE_FIELDS if k in ev}
        rows.append({
            "key": keys[uid], "name": names[uid], "me": mine,
            "saved": picks is not None,
            "saved_at": (times or {}).get(uid) if picks is not None else None,
            # Withheld until the stage starts because SHOW_PICKS_BEFORE_LOCK is off.
            "hidden": picks is not None and not mine and not opened,
            # Card-connected member who shares the score only.
            "private": uid in private and not mine,
            "picks": picks if visible else None,
            "eval": ev,
            "correct": ev["correct"] if ev else None,
            "pending": ev.get("pending", 0) if ev else None,
            "total": total,
        })
    rows.sort(key=lambda r: (r["correct"] is None, -(r["correct"] or 0), r["name"].casefold(), not r["me"]))
    shared_ranks(rows, lambda r: r["correct"])
    return rows


def board_rows(snapshot, all_picks: dict[str, dict[int, Any]], ids: Iterable[int], me: int,
               names: dict[int, str], keys: dict[int, str], threshold: int) -> list[dict[str, Any]]:
    """Tournament table: points, passes and a per-stage score cell for every member;
    members without any saved forecast follow with points None."""
    ids = set(ids)
    rows, seen = [], set()
    for r in leaderboard(snapshot, all_picks, ids, threshold):
        uid = r["user_id"]
        seen.add(uid)
        cells = {}
        for key, result in r["stages"].items():
            cells[key] = ({k: result[k] for k in STAGE_FIELDS if k in result}
                          if result and result.get("correct") is not None else None)
        rows.append({"key": keys[uid], "name": names[uid], "me": uid == me,
                     "points": r["points"], "passes": r["passes"], "stages": cells})
    rows.sort(key=lambda r: (-r["points"], -r["passes"], r["name"].casefold(), not r["me"]))
    shared_ranks(rows, lambda r: (r["points"], r["passes"]))
    rows += [{"key": keys[u], "name": names[u], "me": u == me, "points": None, "passes": None,
              "stages": {}, "rank": None}
             for u in sorted(ids - seen, key=lambda u: (names[u].casefold(), u))]
    return rows


def pass_total(snapshot) -> int:
    return sum(3 if st.kind == "playoffs" else 1 for st in snapshot.stages.values())
