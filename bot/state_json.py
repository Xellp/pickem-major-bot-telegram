"""Сборка JSON-состояния для Mini App (чистые функции, без aiohttp)."""
from __future__ import annotations

import re
import time
from typing import Any

from .config import STAGE_KEYS
from .major import OPEN, UPCOMING, LIVE_TOLERANCE, SWISS_TOTAL_MATCHES, SWISS_TEAMS, MajorSnapshot, StageData, event_url
from .scoring import evaluate, SWISS_SLOTS, SWISS_TOTAL

# start_param Mini App, открытой из беседы: t.me/<бот>?startapp=g<chat_id>
GROUP_PARAM_RE = re.compile(r"g(-?\d{5,20})")


def group_chat_id(start_param: Any) -> int | None:
    match = GROUP_PARAM_RE.fullmatch(str(start_param or ""))
    return int(match.group(1)) if match else None


def match_url(match_id: Any, slug: Any) -> str | None:
    """The page of a match on HLTV: its HLTV number and its HLTV slug, nothing else. 1.4.1: one
    rule for a match whose record carries the HLTV number (state_json) and for a match another
    source listed first (match_data ``record_links``, see docs/STABILITY_1.4.1.md)."""
    if type(match_id) is int and 0 < match_id < 2 ** 53 and isinstance(slug, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", slug):
        return f"https://www.hltv.org/matches/{match_id}/{slug}"
    return None


def team_json(stage: StageData, name: str) -> dict[str, Any]:
    team = stage.team(name)
    w, l = stage.record(name)
    if stage.kind == "swiss":
        state = "advanced" if w >= 3 else ("eliminated" if l >= 3 else "active")
    else:
        eliminated = set(stage.po.get("eliminated") or [])
        state = "eliminated" if name in eliminated else ("champion" if stage.po.get("final") == name else "active")
    from .logos import local_url
    return {
        "name": name,
        # Canonical numeric team identity (stable across providers) and the
        # same-origin approved asset shared with the share-card renderer.
        "id": team.id if team and type(team.id) is int else None,
        "logo_local": local_url(team.id) if team else None,
        "logo": team.logo if team else None,
        "w": w,
        "l": l,
        "state": state,
    }


def stage_json(stage: StageData, picks: dict[str, Any] | None, threshold: int, now: float,
               event: dict[str, Any] | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "key": stage.key,
        "title": stage.title,
        "kind": stage.kind,
        "status": stage.status,
        "match_status": "live" if any(m.confirmed_live or (m.live and (m.time is None or m.time <= now + LIVE_TOLERANCE)) for m in stage.upcoming) else
            ("uncertain" if stage.status=="live" and not stage.matches else "not_live"),
        # v1.3.1: "open" is the server's authoritative local intake decision
        # (manual OPEN/LOCK + official window). Clients must not override it.
        "open": stage.accepting(now),
        "intake": __import__("bot.intake", fromlist=["describe"]).describe(stage, now),
        "lock_at": stage.lock_at,
        "steam_lock_at": stage.steam_lock_at,
        "note": stage.note,
        "teams": [team_json(stage, t) for t in stage.team_names()],
        "picks": picks,
        "eval": evaluate(stage, picks, threshold) if picks else None,
    }
    # Read-only schedule for all stages (including playoffs). No extra HLTV call.
    from .compact import public_matches
    live, upcoming, finished = public_matches(stage, now)
    # Provider adapters already map winner/opponents into accepted canonical
    # stage identities. Derive side at the serialization boundary, not by
    # comparing mutable UI labels. Exact canonical names remain the DB key.
    identities = {t.name: t.id for t in stage.teams
                  if sum(other.name == t.name for other in stage.teams) == 1}
    finished_ids = {m.id for m in finished}
    # Release v1.0 (BUG-10): a match with no HLTV page of its own (only the second source knows it,
    # or the owner entered its result) carries the page of its stage's HLTV event (``event`` =
    # MajorSnapshot.events[key]) as an optional "event_url"; the key is absent otherwise.
    event_link = event_url(event)
    def match(m):
        winner_side = (1 if m.winner == m.team1 else 2 if m.winner == m.team2 else None) if (
            m.id in finished_ids and m.team1 != m.team2 and m.team1 in identities and m.team2 in identities and
            (identities[m.team1] is None or identities[m.team2] is None or identities[m.team1] != identities[m.team2])) else None
        row = {"id": m.id, "winner_side": winner_side,
               "t1_id": identities.get(m.team1), "t2_id": identities.get(m.team2),
               "winner_id": identities.get(m.winner) if winner_side else None, "t1": m.team1, "t2": m.team2, "time": m.time,
               "confirmed_live": bool(m.confirmed_live), "winner": m.winner, "score": m.score,
               "url": match_url(m.id, m.slug)}
        if not row["url"] and event_link:
            row["event_url"] = event_link
        return row
    excluded = {m.id for m in live + upcoming + finished}
    pending = {m.id: m for m in stage.upcoming if m.id not in excluded and not m.finished and m.team1 and m.team2}
    data["public_matches"] = {"pending": [match(m) for m in pending.values()], "live": [match(m) for m in live],
                              "upcoming": [match(m) for m in upcoming],
                              "results": [match(m) for m in finished]}
    if stage.kind == "swiss":
        data["pick_rules"] = {"slots": SWISS_SLOTS.copy(), "total": SWISS_TOTAL, "roster_size": SWISS_TEAMS}
        data["progress"] = {"played": len(stage.matches), "total": SWISS_TOTAL_MATCHES}
        upcoming = [{"t1": m.team1, "t2": m.team2, "time": m.time,
                     "live": bool(m.confirmed_live or (m.live and (m.time is None or m.time <= now + LIVE_TOLERANCE))), "confirmed_live": bool(m.confirmed_live)}
                    for m in stage.upcoming[:8]]
        data["upcoming"] = upcoming
    else:
        po = stage.po or {}
        data["bracket"] = stage.bracket
        data["results"] = {
            "qf": po.get("qf") or [],
            "sf": po.get("sf") or [None, None],
            "final": po.get("final"),
            "sf_pairs": po.get("sf_pairs") or [[None, None], [None, None]],
        }
        data["progress"] = {"played": po.get("played", 0), "total": 7}
    return data


def official_json(stage: StageData, ontime: dict[str, Any] | None, threshold: int) -> dict[str, Any]:
    """Release v1.0 (BUG-63): for a forecast edited after the official deadline, the version the
    scoring and the rating use (the one saved before the deadline; None: there is none) and its
    score. The stage's «picks» and «eval» stay the late version."""
    return {"picks": ontime or None, "eval": evaluate(stage, ontime, threshold) if ontime else None}


def avatar_url(raw):
    from urllib.parse import urlsplit
    if not isinstance(raw, str) or len(raw) > 2048 or any(c.isspace() or ord(c)<32 for c in raw) or "\\" in raw:
        return None
    try:
        u = urlsplit(raw)
        if (u.scheme == "https" and u.hostname in ("t.me", "telegram.org", "www.telegram.org")
                and not u.username and not u.password and u.port is None
                and u.path.startswith("/i/userpic/") and not u.fragment):
            return raw
    except ValueError:
        pass
    return None


def build_state(snapshot: MajorSnapshot, user_picks: dict[str, Any], user: dict[str, Any],
                threshold: int, tz_name: str, now: float | None = None,
                steam: dict[str, Any] | None = None, group: dict[str, Any] | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    return {
        "ok": True,
        "now": now,
        "tz": tz_name,
        "threshold": threshold,
        "pass_total": sum(3 if st.kind == "playoffs" else 1 for st in snapshot.stages.values()),
        "stage_total": len(snapshot.stages),
        "major": {"key": snapshot.key, "name": snapshot.name, "updated_at": snapshot.updated_at, "snapshot_revision": snapshot.snapshot_revision},
        "user": {"id": user.get("id"), "first_name": user.get("first_name"), "last_name": user.get("last_name"), "username": user.get("username"), "photo_url": avatar_url(user.get("photo_url"))},
        "current": snapshot.current_stage_key(),
        "stages": [stage_json(snapshot.stages[k], user_picks.get(k), threshold, now, snapshot.events.get(k))
                   for k in STAGE_KEYS if k in snapshot.stages],
        "steam": steam or {"enabled": False},
        "group": group,
    }


def group_json(snapshot: MajorSnapshot, chat: dict[str, Any], me: int, members: set[int],
               all_picks: dict[str, dict[int, dict[str, Any]]], users: dict[int, dict[str, Any]],
               threshold: int, show_before_lock: bool,
               times: dict[str, dict[int, int | None]] | None = None,
               secret: bytes | None = None, medals: dict[int, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Беседа с ботом: места, счёт и пики участников (v1.3.2 — общий вид с беседами по карточке).

    Правило видимости — в group_view: свой прогноз виден всегда, чужие — после старта
    стадии или до него при SHOW_PICKS_BEFORE_LOCK. Telegram ID в ответ не попадают."""
    from .group_view import board_rows, display_name, pass_total, player_keys, stage_rows

    members = set(members) | {me}
    names = {uid: display_name(users.get(uid)) for uid in members}
    keys = player_keys(members, "chat:%s" % chat.get("chat_id"), secret)
    stages = {key: stage_rows(stage, all_picks.get(key) or {}, members, me, names, keys, threshold,
                              show_before_lock, (times or {}).get(key))
              for key, stage in snapshot.stages.items()}
    leaderboard = board_rows(snapshot, all_picks, members, me, names, keys, threshold)
    if medals is not None:
        # 1.5.1: the medal icon of each member (level and design only), by the row's key.
        by_key = {keys[uid]: medal for uid, medal in medals.items() if uid in keys}
        for row in [*leaderboard, *(r for rows in stages.values() for r in rows)]:
            row["medal"] = by_key.get(row["key"])
    return {"chat_id": chat.get("chat_id"), "title": chat.get("title") or "Беседа", "inline_context": False,
            "stages": stages, "leaderboard": leaderboard,
            "members": len(members), "pass_total": pass_total(snapshot),
            "picks_before_lock": bool(show_before_lock)}
