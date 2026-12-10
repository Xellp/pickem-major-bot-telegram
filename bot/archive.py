"""Архив прошлых мажоров (v1.4.0): каталог, замороженные итоги, исторические рейтинги.

A Major enters the archive when the bot switches to the next one: «Автопереход»
freezes it right before the restart, and at start-up the bot freezes any earlier
Major it still holds a snapshot of (an owner switch through major.json, or a
switch made by an older version). Frozen once, in the bot's own tables:

- ``archive_majors``: name, dates, champion, pass threshold, scoring rules version
  (``scoring.RULES_VERSION``), whether every stage finished with a champion, and the
  final tournament snapshot (stage tables, bracket);
- ``archive_rating``: every player's final place among all players, points, passes
  and per-stage scores, computed by the same code as the global rating.

A complete archive entry is never overwritten or recomputed: later updates of the
current Major cannot change history. Forecasts stay in ``picks`` under the Major
key (nothing writes a Major that is no longer current). The archive never calls
HLTV, PandaScore or Steam; Steam codes are per Major and are not reused.

1.4.0 fix 5: a Major is complete only when the snapshot holds every stage
(``STAGE_KEYS``), each finished, and a champion; a snapshot with a finished playoff
alone is not. An incomplete entry keeps the fuller of the stored and the new
snapshot (``progress``), so an empty or poorer snapshot never replaces it; the
results are recomputed from the forecasts either way. Forecasts of a Major with a
complete entry are not changed any more, even when the owner makes it current
again (``Database.save_picks``/``import_picks`` refuse it), so its frozen points
and the forecasts the archive shows always agree. An archived group card checks
the forecast-sharing consent again after its reads and fails closed.

1.4.0 fix 6 «Archive Integrity» (the owner's review of fix 5):
- complete means the contents add up too (``problems``): each Swiss stage has 16 teams, the
  33 matches of five rounds and the final records 2–3–3–3–3–2 that these matches give; the
  playoff has the 8 teams that left Stage 3, the 7 matches of its bracket and the champion who
  won the final; the teams that left one stage play the next one.
- a stored incomplete entry is replaced only by a snapshot that keeps every confirmed result
  of it (``lost_results``): a finished stage, its teams, who won each match, the Swiss records,
  the playoff winners and the champion. Counting is not enough: two snapshots with the same
  number of matches may differ in results. A result changes only through the owner's own
  result in major.json (the «results» of that stage), the correction procedure.
- the results are written only if no forecast of that Major changed after it was read (the
  forecast revision, ``Database.picks_with_revision``); otherwise they are counted again.

1.4.1 «Stability» (the owner's audit of 02.12.2026):
- ARC-01: the 33 matches of a Swiss stage must fit five rounds one after another
  (``_swiss_order``): at every match both teams have the same record and neither has advanced
  or left, the rule the bot applies to live data (``major.swiss_conflict``). The time of a
  match is used only where the snapshot has it (the owner's results have none); no time is
  invented, and when no order fits, the entry is incomplete and the log says which match.
- ARC-02: every played match of a Major has its own number in the range of its origin
  (``_number_problems``); the same two teams may meet again in a later round, and each meeting
  is a result of its own (``_facts``).
- ARC-03: the semifinals are played by the winners of the bracket's pairs 1–2 and 3–4, in the
  order the bot stored the bracket (the one the forecasts were validated against); a stage has
  the kind its key says, and the stored playoff results agree with its seven matches.
- ARC-04: a stored snapshot that cannot be read as the Major of its row is *damaged*
  (``Damaged``): unreadable text, a broken structure, fields of the wrong type, another Major's
  key, or a text that differs from the one a complete entry was sealed with (``archive:seal:``,
  its SHA-256). Damage is not incompleteness: the entry keeps ``complete`` and its results, so
  the forecasts stay closed and nothing is counted again; the catalogue lists the Major as
  damaged without its tables, its pages answer with an honest refusal, never with zeros, and
  the start-up check records why (``archive:damaged:<major>``). The snapshot is restored only
  from a copy that reproduces the frozen results exactly (``restore``): at start-up the bot's own
  ``snapshot:<major>``, then the entry as the bot's database backups hold it (``restore_pending``);
  the stored text is kept under ``archive:backup:`` in the same transaction, and the restore is
  recorded under ``archive:restored:``. All of it lives in ``settings``: no table or column
  changed, and an older build ignores these keys.
"""
from __future__ import annotations

import asyncio
import hashlib
import heapq
import json
import logging
import math
import re
import sqlite3
import time
import uuid
import weakref
from collections import Counter, OrderedDict
from contextlib import closing
from typing import Any, Iterable

from .config import STAGE_KEYS, SWISS_STAGES
from .major import (FINISHED, LIVE, OPEN, PLAYOFF_TEAMS, SWISS_TEAMS, SWISS_TOTAL_MATCHES, UPCOMING, MajorSnapshot,
                    compute_playoffs, compute_swiss,
                    Match, StageData, Team, norm, swiss_conflict)

log = logging.getLogger(__name__)
THRESHOLD_KEY = "threshold:"      # threshold:<major> — the pass threshold the bot ran that Major with
DEFAULT_THRESHOLD = 5
# major -> (archived_at, snapshot, row, monotonic time of the last check, SHA-256 of the stored text)
_CACHE: "OrderedDict[str, tuple[Any, MajorSnapshot, dict[str, Any], float, str]]" = OrderedDict()
CACHE_SIZE = 8
VERIFY_SECONDS = 300              # Release v1.0 (BUG-14): a cached entry is compared with what is stored this often
# 1.4.1: who played an archived Major (``_players``), kept for the Majors opened last.
_PLAYERS: "OrderedDict[str, tuple[tuple[Any, Any], Any]]" = OrderedDict()
PLAYERS_CACHE_SIZE = 3
_META = "major, name, start_at, end_at, champion, complete, threshold, rules_version, players, archived_at, source"
# 1.4.0 fix 6: the final records of a 16-team Swiss stage of a CS2 Major (five rounds, 33 matches).
SWISS_SHAPE = {(3, 0): 2, (3, 1): 3, (3, 2): 3, (2, 3): 3, (1, 3): 3, (0, 3): 2}
PLAYOFF_MATCHES = 7               # four quarterfinals, two semifinals, the final
FREEZE_ATTEMPTS = 3               # counts again when a forecast changed meanwhile
MANUAL_IDS = (-1_000_000, 0)      # match IDs of the owner's results in major.json (PandaScore: below -1e9)
SECOND_SOURCE_IDS = -1_000_000_000   # a match known only to the second source: this or lower (match_data.merge_match)
SWISS_SEARCH_LIMIT = 20_000       # steps of the search for an order of a stage's matches (``_swiss_rounds``)
_SCORE = re.compile(r"\s*(\d{1,3})\s*:\s*(\d{1,3})\s*")
# 1.4.1 (ARC-04): what the bot keeps about a damaged entry, in ``settings`` (older builds ignore the keys).
DAMAGED_KEY = "archive:damaged:"      # archive:damaged:<major>: why the stored snapshot cannot be shown
BACKUP_KEY = "archive:backup:"        # archive:backup:<major>:<unix time>: the stored text as it was before it was replaced
RESTORED_KEY = "archive:restored:"    # archive:restored:<major>:<unix time>: what it was restored from (audit)
SEAL_KEY = "archive:seal:"            # archive:seal:<major>: SHA-256 of the snapshot text of a complete entry
REOPENED_KEY = "archive:reopened:"    # archive:reopened:<major>:<unix time>: the owner reopened a complete entry (ARC-05, audit)
CORRECTED_KEY = "archive:corrected:"  # archive:corrected:<major>:<unix time>: the owner corrected results (Release v1.0, BUG-03)
OWNER_FIX_IDS = -800_001              # numbers of results added by a correction count down from here (``MANUAL_IDS``)
CORRECTION_LIMIT = 50                 # corrections in one file
DAMAGED_TEXT = ("Данные этого турнира в архиве повреждены. Итоги игроков сохранены; "
                "страница откроется после восстановления записи.")
RESTORE_TRIES = 3                     # different copies tried for one damaged entry at a start
# Release v1.0 (BUG-111): an on-time forecast of a Major (the version the scoring counts), as db._COMPETITIVE reads it.
ON_TIME_PICK = ("SELECT 1 FROM picks p LEFT JOIN pick_late l ON l.major=p.major AND l.stage=p.stage "
                "AND l.user_id=p.user_id WHERE p.major=? AND (l.user_id IS NULL OR l.ontime_data IS NOT NULL) LIMIT 1")
BACKUP_FILES = 12                     # the newest database backups looked into for such a copy
# Entries found damaged since the start: major -> (archived_at, reason, monotonic time found). The text is not
# parsed again on every request, only after ``VERIFY_SECONDS`` (Release v1.0, BUG-14).
_BROKEN: "OrderedDict[str, tuple[Any, str, float]]" = OrderedDict()
BROKEN_SIZE = 32
_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


class Damaged(Exception):
    """1.4.1 (ARC-04): the stored snapshot of an archived Major cannot be read as that Major.
    ``reason`` is in words for the log and the diagnostics record (no stored data in it)."""

    def __init__(self, major: str, reason: str):
        super().__init__(f"{major}: {reason}")
        self.major, self.reason = major, reason


def champion(snap: MajorSnapshot) -> str | None:
    po = snap.stages.get("playoffs")
    return po.po.get("final") if isinstance(po, StageData) and isinstance(po.po, dict) else None


def _key(name: str | None) -> str:
    return norm(name) or (name or "").strip().casefold()


def _known(when: Any) -> float | None:
    """The time of a match when the snapshot has one (the owner's results have none)."""
    return float(when) if when else None


def _shape_problem(key: str, st: StageData) -> str | None:
    """1.4.1: the fields of a stage have the types the checks and the archive pages read them
    as (a stored snapshot is text; a damaged or hand-edited one may hold anything), and the
    score of a match, where it names a winner, names the stored one."""
    if not isinstance(st.teams, list) or not all(isinstance(t, Team) and type(t.name) is str and t.name.strip()
                                                 for t in st.teams):
        return f"{key}: список команд повреждён"
    if not (isinstance(st.records, dict) and isinstance(st.matches, list) and isinstance(st.po, dict)
            and isinstance(st.bracket, list)):
        return f"{key}: данные стадии повреждены"
    for m in st.matches:
        if not (isinstance(m, Match) and type(m.team1) is str and type(m.team2) is str
                and (m.winner is None or type(m.winner) is str) and (m.score is None or type(m.score) is str)
                and (m.time is None or (type(m.time) in (int, float) and math.isfinite(m.time) and m.time >= 0))):
            return f"{key}: запись матча повреждена"
        # The owner's own result (major.json) carries no score and overrides the source's; a
        # score left on such a row is the source's and is not compared.
        owners = type(m.id) is int and MANUAL_IDS[0] < m.id < MANUAL_IDS[1]
        score = None if owners else _SCORE.fullmatch(m.score or "")
        if score and m.winner in (m.team1, m.team2) and int(score[1]) != int(score[2]) \
                and (int(score[1]) > int(score[2])) != (m.winner == m.team1):
            return f"{key}: счёт матча {m.team1} – {m.team2} не совпадает с победителем"
    return None


class _SearchLimit(Exception):
    pass


def _swiss_rounds(names: list[str], matches: list[Match]) -> list[list[int]] | None:
    """1.4.1 (ARC-01): the matches of a Swiss stage as rounds (positions in ``matches``) that the
    Swiss rule allows, or None when there are none. In every round each team still playing has
    exactly one match, against a team with the same record. Where the snapshot has the time of
    a match it is respected along each team's path: a match cannot start before an earlier match
    of either team, or of the teams those played, and so on back. Matches without a time (the
    owner's results) may stand anywhere the rule allows; nothing is assumed about them.
    Raises ``_SearchLimit`` after ``SWISS_SEARCH_LIMIT`` steps."""
    when = [_known(m.time) for m in matches]
    of_team: dict[str, list[int]] = {t: [] for t in names}
    for i, m in enumerate(matches):
        of_team[m.team1].append(i)
        of_team[m.team2].append(i)
    record = {t: (0, 0) for t in names}
    floor = {t: -math.inf for t in names}      # the latest known time on the path that led to the team's last match
    used = [False] * len(matches)
    rounds: list[list[int]] = []
    steps = 0

    def earliest(team: str) -> float:
        return min((when[i] for i in of_team[team] if not used[i] and when[i] is not None), default=math.inf)

    def options(team: str, taken: set[str]) -> list[int]:
        out = []
        for i in of_team[team]:
            if used[i]:
                continue
            m = matches[i]
            other = m.team2 if m.team1 == team else m.team1
            if other in taken or max(record[other]) >= 3 or record[other] != record[team]:
                continue
            t = when[i]
            # Not before what led here, and no earlier match of either team is left for later.
            if t is not None and (t < floor[team] or t < floor[other] or t > earliest(team) or t > earliest(other)):
                continue
            out.append(i)
        return out

    def pair_up(active: list[str], taken: set[str], chosen: list[int]) -> bool:
        nonlocal steps
        free = [t for t in active if t not in taken]
        if not free:
            before = [(record[matches[i].team1], record[matches[i].team2], floor[matches[i].team1],
                       floor[matches[i].team2]) for i in chosen]
            for i in chosen:
                m = matches[i]
                loser = m.team2 if m.winner == m.team1 else m.team1
                record[m.winner] = (record[m.winner][0] + 1, record[m.winner][1])
                record[loser] = (record[loser][0], record[loser][1] + 1)
                floor[m.team1] = floor[m.team2] = max(floor[m.team1], floor[m.team2],
                                                      when[i] if when[i] is not None else -math.inf)
            rounds.append(list(chosen))
            if play():
                return True
            rounds.pop()
            for i, (r1, r2, f1, f2) in zip(chosen, before):
                m = matches[i]
                record[m.team1], record[m.team2], floor[m.team1], floor[m.team2] = r1, r2, f1, f2
            return False
        # The team with the fewest possible matches first: a forced match is placed before any choice.
        team, choice = "", []
        for t in free:
            found = options(t, taken)
            if not found:
                return False
            if not team or len(found) < len(choice):
                team, choice = t, found
                if len(found) == 1:
                    break
        for i in sorted(choice, key=lambda i: (when[i] is None, when[i] or 0, i)):
            steps += 1
            if steps > SWISS_SEARCH_LIMIT:
                raise _SearchLimit()
            m = matches[i]
            used[i] = True
            taken.update((m.team1, m.team2))
            chosen.append(i)
            if pair_up(active, taken, chosen):
                return True
            chosen.pop()
            taken.difference_update((m.team1, m.team2))
            used[i] = False
        return False

    def play() -> bool:
        active = [t for t in names if max(record[t]) < 3]
        if not active:
            return all(used)
        return pair_up(active, set(), [])

    return rounds if play() else None


def _swiss_order(st: StageData) -> str | None:
    """1.4.1 (ARC-01): why the matches of a Swiss stage cannot have been played as stored, or
    None. First the bot's own walk (``major.swiss_conflict``, the rule of
    ``match_data.valid_swiss``) over the matches by their time; when a time is missing or two
    matches share one, the search for any order the rule and the known times allow."""
    names = st.team_names()
    timed = all(_known(m.time) for m in st.matches)
    walk = sorted(st.matches, key=lambda m: m.time) if timed else list(st.matches)
    hit = swiss_conflict(names, walk)
    if hit is None and timed:
        return None
    try:
        if _swiss_rounds(names, st.matches) is not None:
            return None
    except _SearchLimit:
        return f"{st.key}: порядок матчей не проверен: без времени матчей вариантов слишком много"
    if not timed:
        return (f"{st.key}: порядок матчей не восстановить: результаты не складываются в пять раундов"
                if hit is not None else f"{st.key}: порядок матчей не сходится с их временем")
    m = walk[hit[0]]
    return (f"{st.key}: порядок матчей невозможен: " +
            (f"матч {m.team1} – {m.team2} стоит после того, как одна из команд уже прошла или выбыла" if hit[1] == "finished"
             else f"к матчу {m.team1} – {m.team2} у команд разный счёт побед и поражений"))


def _number_problems(snap: MajorSnapshot) -> list[str]:
    """1.4.1 (ARC-02): every played match of the Major has its own number, in the range of its
    origin: the first source's numbers are positive, a match only the second source knows is
    stored at −1 000 000 000 or below (so the two never meet), the owner's results in major.json
    are −1…−999 999. One number for two rows is one match stored twice or two matches mixed up;
    the same two teams at the same moment under two numbers is one match stored twice. Two
    meetings of the same teams at different times, each with its number, are two matches."""
    out: list[str] = []
    seen: dict[int, tuple[str, frozenset]] = {}
    for key in STAGE_KEYS:
        st = snap.stages.get(key)
        if not isinstance(st, StageData) or not isinstance(st.matches, list):
            continue
        moments: dict[tuple[frozenset, float], int] = {}
        for m in st.matches:
            if not (isinstance(m, Match) and type(m.team1) is str and type(m.team2) is str):
                continue
            label = f"{m.team1} – {m.team2}"
            if type(m.id) is not int or not (m.id > 0 or MANUAL_IDS[0] < m.id < MANUAL_IDS[1] or m.id <= SECOND_SOURCE_IDS):
                out.append(f"{key}: у матча {label} нет номера источника")
                continue
            pair = frozenset((_key(m.team1), _key(m.team2)))
            if m.id in seen:
                where, other = seen[m.id]
                out.append(f"{key}: номер матча {label} уже занят: " +
                           ("этот матч записан дважды" if (where, other) == (key, pair) else f"под ним другой матч ({where})"))
            else:
                seen[m.id] = (key, pair)
            if type(m.time) in (int, float) and m.time:
                first = moments.setdefault((pair, float(m.time)), m.id)
                if first != m.id:
                    out.append(f"{key}: матч {label} записан дважды под разными номерами")
    return out


def _swiss_problems(st: StageData) -> list[str]:
    names = st.team_names()
    if len(names) != SWISS_TEAMS or len({_key(n) for n in names}) != SWISS_TEAMS:
        return [f"{st.key}: команд {len(names)}, а нужно {SWISS_TEAMS}"]
    records = st.records or {}
    if set(records) != set(names):
        return [f"{st.key}: итоги есть не у всех команд"]
    shape: Counter = Counter()
    for team in names:
        rec = records[team]
        if not (isinstance(rec, (list, tuple)) and len(rec) == 2 and all(type(v) is int and 0 <= v <= 3 for v in rec)
                and max(rec) == 3):
            return [f"{st.key}: у {team} нет итога"]
        shape[tuple(rec)] += 1
    out = []
    if dict(shape) != SWISS_SHAPE:
        out.append(f"{st.key}: итоги команд не складываются в швейцарскую систему")
    if len(st.matches) != SWISS_TOTAL_MATCHES:
        out.append(f"{st.key}: матчей {len(st.matches)}, а нужно {SWISS_TOTAL_MATCHES}")
    count = {n: [0, 0] for n in names}
    for m in st.matches:
        if m.team1 not in count or m.team2 not in count or m.team1 == m.team2 or m.winner not in (m.team1, m.team2):
            out.append(f"{st.key}: матч {m.team1} – {m.team2} не этой стадии или без победителя")
            break
        count[m.winner][0] += 1
        count[m.loser][1] += 1   # type: ignore[index]
    else:
        if any(count[n] != list(records[n]) for n in names):
            out.append(f"{st.key}: итоги команд не совпадают с матчами")
    if not out:
        order = _swiss_order(st)             # 1.4.1 (ARC-01)
        if order:
            out.append(order)
    return out


def _playoff_problems(st: StageData) -> list[str]:
    names = st.team_names()
    if len(names) != PLAYOFF_TEAMS or len({_key(n) for n in names}) != PLAYOFF_TEAMS:
        return [f"{st.key}: команд {len(names)}, а нужно {PLAYOFF_TEAMS}"]
    bracket = st.bracket or []
    seeded = [t for pair in bracket for t in pair]
    if len(bracket) != 4 or any(len(pair) != 2 for pair in bracket) or len(set(seeded)) != 8 or set(seeded) != set(names):
        return [f"{st.key}: сетка не из восьми команд плей-офф"]
    po = st.po or {}
    quarter, semi, final = set(po.get("qf_winners") or []), set(po.get("finalists") or []), po.get("final")
    if len(quarter) != 4 or not quarter <= set(names) or len(semi) != 2 or not semi <= quarter or final not in semi:
        return [f"{st.key}: итоги плей-офф неполные"]
    out = []
    if set(po.get("eliminated") or []) != set(names) - {final}:
        out.append(f"{st.key}: выбывшие не совпадают с итогами")
    games: dict[frozenset, str] = {}
    for m in st.matches:
        pair = frozenset((m.team1, m.team2))
        if len(pair) != 2 or m.winner not in pair or pair in games or not pair <= set(names):
            return out + [f"{st.key}: матч {m.team1} – {m.team2} без победителя, дважды или не этой стадии"]
        games[pair] = m.winner
    if len(games) != PLAYOFF_MATCHES:
        out.append(f"{st.key}: матчей {len(games)}, а нужно {PLAYOFF_MATCHES}")
    quarters = [games.get(frozenset(pair)) for pair in bracket]
    if None in quarters or set(quarters) != quarter:
        return out + [f"{st.key}: четвертьфиналы не совпадают с сеткой"]
    # 1.4.1 (ARC-03): the semifinals are the bracket's own, the winners of its pairs 1–2 and
    # 3–4 in the order the bot stored it (the owner's bracket, the game's, or the one the bot
    # kept), which is the order the forecasts were validated against (scoring.validate_playoffs).
    # Fix 6 accepted any two matches between the four quarterfinal winners.
    first, second = games.get(frozenset(quarters[:2])), games.get(frozenset(quarters[2:]))
    if first is None or second is None or {first, second} != semi:
        return out + [f"{st.key}: полуфиналы не совпадают с сеткой: в них играют победители пар 1–2 и 3–4"]
    if games.get(frozenset(semi)) != final:
        out.append(f"{st.key}: финал не совпадает с чемпионом")
    # The results stored next to the matches say the same, slot by slot (where the snapshot has them).
    stored = {"qf": (po.get("qf"), quarters), "sf": (po.get("sf"), [first, second])}
    pairs = po.get("sf_pairs")
    if pairs is not None and not (isinstance(pairs, list) and len(pairs) == 2
                                  and all(isinstance(p, (list, tuple)) and len(p) == 2 for p in pairs)
                                  and [set(p) for p in pairs] == [set(quarters[:2]), set(quarters[2:])]):
        out.append(f"{st.key}: сохранённые пары полуфиналов не совпадают с матчами")
    for name, (value, real) in stored.items():
        if value is not None and (not isinstance(value, (list, tuple)) or list(value) != real):
            out.append(f"{st.key}: сохранённые итоги плей-офф ({name}) не совпадают с матчами")
    return out


def _flow_problems(snap: MajorSnapshot) -> list[str]:
    """The teams that left one stage play the next one; the eliminated ones do not."""
    out = []
    previous = None
    for key in SWISS_STAGES:
        st = snap.stages[key]
        if previous is not None:
            teams = {_key(t) for t in st.team_names()}
            if not {_key(t) for t in previous.advanced()} <= teams:
                out.append(f"{key}: нет команд, вышедших из {previous.key}")
            if {_key(t) for t in previous.eliminated()} & teams:
                out.append(f"{key}: играют команды, вылетевшие из {previous.key}")
        previous = st
    if previous is not None and {_key(t) for t in snap.stages["playoffs"].team_names()} != {_key(t) for t in previous.advanced()}:
        out.append(f"playoffs: состав не совпадает с вышедшими из {previous.key}")
    return out


def problems(snap: MajorSnapshot) -> list[str]:
    """1.4.0 fix 6: why a snapshot is not a complete Major, in words for the log (team names
    only); empty when it is. Every stage is in the snapshot and finished (fix 5), each stage's
    contents add up (16 teams, 33 matches and the records they give in each Swiss stage; the
    bracket, 7 matches and the champion of the playoff) and the stages follow each other."""
    out = []
    for key in STAGE_KEYS:
        st = snap.stages.get(key)
        if not isinstance(st, StageData):
            out.append(f"{key}: стадии нет в снимке")
        elif st.key != key or st.kind != ("playoffs" if key == "playoffs" else "swiss"):
            out.append(f"{key}: в снимке под этим именем стадия другого вида")       # 1.4.1
        elif st.status != FINISHED:
            out.append(f"{key}: стадия не завершена")
        else:
            # 1.4.1: the check answers in words whatever the snapshot holds; it never raises.
            try:
                shape = _shape_problem(key, st)
                out += [shape] if shape else _playoff_problems(st) if key == "playoffs" else _swiss_problems(st)
            except Exception as exc:
                out.append(f"{key}: данные стадии повреждены ({type(exc).__name__})")
    try:
        out += _number_problems(snap)        # 1.4.1 (ARC-02)
        if not out:
            out += _flow_problems(snap)
    except Exception as exc:
        out.append(f"данные снимка повреждены ({type(exc).__name__})")
    if not champion(snap):
        out.append("нет чемпиона")
    return out


def complete(snap: MajorSnapshot) -> bool:
    """Every stage of the Major is in the snapshot and finished, and the final has a
    winner (1.4.0 fix 5: stages missing from the snapshot no longer count as done);
    1.4.0 fix 6: and the contents of every stage add up (``problems``)."""
    return not problems(snap)


def _facts(st: StageData) -> dict[str, Any]:
    """Confirmed results of one stage, by normalized team names. 1.4.1 (ARC-02): a result is a
    meeting of two teams, counted in the order of the stored list, so a second meeting of the
    same teams (a later Swiss round) is a result of its own; fix 11 kept one per pair of teams
    and the later meeting hid the earlier one. Match numbers are not compared: they change with
    the data source, the result does not."""
    games: dict[tuple[frozenset, int], tuple[str, bool]] = {}
    met: Counter = Counter()
    for m in st.matches:
        if m.winner and m.winner in (m.team1, m.team2) and m.team1 != m.team2:
            pair = frozenset((_key(m.team1), _key(m.team2)))
            games[(pair, met[pair])] = (_key(m.winner), type(m.id) is int and MANUAL_IDS[0] < m.id < MANUAL_IDS[1])
            met[pair] += 1
    playoff = st.kind == "playoffs"
    po = (st.po or {}) if playoff else {}
    records = {} if playoff else {_key(t): (r[0], r[1]) for t, r in (st.records or {}).items()
                                  if isinstance(r, (list, tuple)) and len(r) == 2 and any(r)}
    return {"finished": st.status == FINISHED, "teams": {_key(t) for t in st.team_names()}, "games": games,
            "records": records, "final": _key(po["final"]) if po.get("final") else None,
            **{name: {_key(t) for t in po.get(field) or [] if t}
               for name, field in (("qf", "qf_winners"), ("sf", "finalists"), ("out", "eliminated"))}}


def lost_results(old: MajorSnapshot, new: MajorSnapshot) -> list[str]:
    """1.4.0 fix 6: confirmed results of ``old`` that ``new`` no longer has, in words for the log:
    a finished stage, a team, who won a match, a Swiss record, a playoff winner or the champion.
    A result the owner entered in major.json may change a stored one (the correction procedure);
    the records of its two teams follow it."""
    out = []
    for key, old_stage in old.stages.items():
        o = _facts(old_stage)
        new_stage = new.stages.get(key)
        if new_stage is None:
            if o["finished"] or o["games"] or o["records"] or o["final"]:
                out.append(f"{key}: стадии нет в новом снимке")
            continue
        n = _facts(new_stage)
        corrected = {game for game, (winner, manual) in n["games"].items()
                     if manual and game in o["games"] and o["games"][game][0] != winner}
        involved = {team for pair, _ in corrected for team in pair}
        if o["finished"] and not n["finished"]:
            out.append(f"{key}: стадия была завершена")
        if o["teams"] - n["teams"]:
            out.append(f"{key}: пропали команды {', '.join(sorted(o['teams'] - n['teams']))}")
        for game, (winner, _) in o["games"].items():
            if game in corrected:
                continue
            now = n["games"].get(game)
            if now is None or now[0] != winner:
                out.append(f"{key}: {'пропал результат' if now is None else 'другой победитель'} матча {' – '.join(sorted(game[0]))}")
        for team, (w, l) in o["records"].items():
            nw, nl = n["records"].get(team, (0, 0))
            if team not in involved and (nw < w or nl < l):
                out.append(f"{key}: итог {team} был {w}–{l}, стал {nw}–{nl}")
        for name in ("qf", "sf", "out"):
            if o[name] - n[name] - involved:
                out.append(f"{key}: пропали итоги плей-офф ({name}) {', '.join(sorted(o[name] - n[name] - involved))}")
        if o["final"] and n["final"] != o["final"] and o["final"] not in involved:
            out.append(f"{key}: чемпион был {o['final']}")
    return out


def progress(snap: MajorSnapshot) -> tuple[int, int, int, int]:
    """How far a snapshot of a Major got, compared as a tuple: complete, finished
    stages, played matches, stages with teams (for the log and tests). Since 1.4.0 fix 6 a
    stored snapshot is kept by its results (``lost_results``), not by these counts: two
    snapshots with equal counts may differ in who won."""
    stages = [snap.stages[k] for k in STAGE_KEYS if k in snap.stages]
    return (1 if complete(snap) else 0, sum(st.status == FINISHED for st in stages),
            sum(len(st.matches) for st in stages), sum(1 for st in stages if st.teams))


# ------------------------------------------------- 1.4.1 (ARC-04): reading a stored snapshot
_STATUSES = (UPCOMING, OPEN, LIVE, FINISHED)
# The stored value as SQLite keeps it: its type and its bytes. Read as text, a value with bytes
# that are not UTF-8 would raise in the driver before the bot could look at it.
_STORED = "typeof(snapshot) AS kind, CAST(snapshot AS BLOB) AS data"


def _digest(data: Any) -> str:
    return hashlib.sha256(bytes(data or b"")).hexdigest()


def _seal(data: Any, archived_at: Any, rating: tuple[str, int] | None = None, threshold: Any = None) -> str:
    """The seal of a complete entry: the SHA-256 of its snapshot text and, since Release v1.0
    (BUG-15), of its players' results as stored (``archive_rating``, ``_stored_rating``) with their
    number. An older build reads only ``sha256`` and ``archived_at``. 1.5.1 (FA-13): and the pass
    threshold of the entry (``_meta_damage``)."""
    seal: dict[str, Any] = {"sha256": _digest(data), "archived_at": archived_at}
    if rating is not None:
        seal["rating"] = {"sha256": rating[0], "rows": rating[1]}
    if threshold is not None:
        seal["threshold"] = threshold
    return json.dumps(seal)


def _stored_threshold(c: sqlite3.Connection, key: str) -> Any:
    row = c.execute("SELECT threshold FROM archive_majors WHERE major=?", (key,)).fetchone()
    return row[0] if row else None


def _meta_damage(seal: Any, meta: dict[str, Any]) -> str | None:
    """1.5.1 (FA-13, Xel's A09): the number of players and the pass threshold of a complete entry
    against its seal. The number of players is the number of results the seal counted (BUG-15); the
    threshold is sealed since 1.5.1, so an entry sealed by an older build is not compared (no false
    alarm; ``_recheck`` seals it again once it passed every check). Before, both were read as stored:
    a changed row showed a wrong threshold and number of players in «Архив»."""
    meta = dict(meta) if not isinstance(meta, dict) else meta      # a database row as well
    if not meta.get("complete"):
        return None
    try:
        value = json.loads(seal)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("archived_at") != meta.get("archived_at"):
        return None
    rating = value.get("rating")
    if (isinstance(rating, dict) and type(rating.get("rows")) is int and "players" in meta
            and meta.get("players") != rating["rows"]):
        return "число игроков изменено после заморозки"
    if "threshold" in value and "threshold" in meta and meta.get("threshold") != value["threshold"]:
        return "порог прохождения изменён после заморозки"
    return None


RATING_ROWS = "SELECT user_id, place, points, passes, stages FROM archive_rating WHERE major=? ORDER BY user_id"


def _whole(value: Any) -> Any:
    return int(value) if type(value) is float and value.is_integer() else value


def _rating_digest(rows: Iterable[Any]) -> tuple[str, int]:
    """Release v1.0 (BUG-15): SHA-256 and number of the rows (user_id, place, points, passes,
    stages) in ascending user_id, one line each (fields apart by U+001F, which a JSON text never
    holds raw); a whole float is written as the integer SQLite stores, so rows counted and rows
    read back give the same digest. About 30 ms for 50 000 players."""
    rows = list(rows)
    text = "".join(f"{r[0]}\x1f{_whole(r[1])}\x1f{_whole(r[2])}\x1f{_whole(r[3])}\x1f{r[4]}\n" for r in rows)
    return hashlib.sha256(text.encode("utf-8")).hexdigest(), len(rows)


def _stored_rating(c: sqlite3.Connection, key: str) -> tuple[str, int]:
    return _rating_digest(c.execute(RATING_ROWS, (key,)).fetchall())


def _sealed_rating(seal: Any, archived_at: Any) -> tuple[str, int] | None:
    """The digest and number of the players' results a complete entry was sealed with (Release
    v1.0, BUG-15), or None (a seal of 1.4.1 covers the snapshot text only)."""
    try:
        value = json.loads(seal)
    except (TypeError, ValueError):
        return None
    rating = value.get("rating") if isinstance(value, dict) and value.get("archived_at") == archived_at else None
    if isinstance(rating, dict) and type(rating.get("sha256")) is str and type(rating.get("rows")) is int:
        return rating["sha256"], rating["rows"]
    return None


async def _rating_now(db, key: str) -> tuple[str, int]:
    def work():
        with db._lock:                       # the rows are read under the lock, counted outside it
            rows = db._conn.execute(RATING_ROWS, (key,)).fetchall()
        return _rating_digest(rows)
    return await asyncio.to_thread(work)


RATING_DAMAGE = "итоги игроков изменены после заморозки"


def _free_second(c: sqlite3.Connection, key: str, now: int, prefixes: tuple[str, ...] = (BACKUP_KEY,)) -> int:
    """Release v1.0 (BUG-142): the first second from ``now`` on for which none of the records
    ``<prefix><major>:<second>`` exists yet. Two replacements of a damaged entry within one second
    wrote the same ``archive:backup:`` key, and the second one failed on its UNIQUE constraint;
    an earlier record is never overwritten (the way ``reopen`` already chose its keys)."""
    while c.execute(f"SELECT 1 FROM settings WHERE key IN ({','.join('?' for _ in prefixes)})",
                    [f"{p}{key}:{now}" for p in prefixes]).fetchone():
        now += 1
    return now


def _sealed(seal: Any, archived_at: Any) -> str | None:
    """The SHA-256 the snapshot text of a complete entry had when this freeze wrote it, when
    the bot has it (an entry frozen by an older build gets its seal at the first start of
    1.4.1, if it reads and adds up)."""
    try:
        value = json.loads(seal)
    except (TypeError, ValueError):
        return None
    if isinstance(value, dict) and value.get("archived_at") == archived_at and type(value.get("sha256")) is str:
        return value["sha256"]
    return None


def _num(value: Any) -> bool:
    return value is None or (type(value) in (int, float) and math.isfinite(value))


def _names(value: Any) -> bool:
    return isinstance(value, list) and all(v is None or type(v) is str for v in value)


def _match_ok(m: Any) -> bool:
    return (isinstance(m, Match) and type(m.id) is int and type(m.team1) is str and type(m.team2) is str
            and (m.winner is None or type(m.winner) is str) and (m.score is None or type(m.score) is str)
            and (m.time is None or (type(m.time) in (int, float) and math.isfinite(m.time) and m.time >= 0))
            and type(m.live) is bool and type(m.confirmed_live) is bool and (m.slug is None or type(m.slug) is str))


def _stage_damage(key: str, st: Any) -> str | None:
    """The fields of a stored stage have the types the archive pages, the scoring and the
    checks read them as; in words when they do not."""
    if not isinstance(st, StageData) or st.key != key or st.kind != ("playoffs" if key == "playoffs" else "swiss"):
        return f"{key}: под этим именем записана другая стадия"
    if not (type(st.title) is str and st.status in _STATUSES and type(st.intake) is str and type(st.lock_src) is str
            and _num(st.lock_at) and _num(st.steam_lock_at) and (st.note is None or type(st.note) is str)
            and (st.event_id is None or type(st.event_id) is int)):
        return f"{key}: сведения о стадии повреждены"
    if not (isinstance(st.teams, list) and all(
            isinstance(t, Team) and type(t.name) is str and t.name.strip() and (t.id is None or type(t.id) is int)
            and (t.slug is None or type(t.slug) is str) and (t.logo is None or type(t.logo) is str) for t in st.teams)):
        return f"{key}: список команд повреждён"
    if not (isinstance(st.matches, list) and isinstance(st.upcoming, list)
            and all(_match_ok(m) for m in [*st.matches, *st.upcoming])):
        return f"{key}: запись матча повреждена"
    if not (isinstance(st.records, dict) and all(
            type(name) is str and isinstance(r, list) and len(r) == 2 and all(type(v) is int and v >= 0 for v in r)
            for name, r in st.records.items())):
        return f"{key}: итоги команд повреждены"
    po = st.po
    if not (isinstance(st.bracket, list) and all(_names(pair) for pair in st.bracket) and isinstance(po, dict)
            and all(_names(po.get(f) or []) for f in ("qf", "sf", "qf_winners", "finalists", "eliminated"))
            and (po.get("final") is None or type(po["final"]) is str)
            and isinstance(po.get("sf_pairs") or [], list) and all(_names(pair) for pair in po.get("sf_pairs") or [])
            and type(po.get("played", 0)) is int):
        return f"{key}: сетка или итоги плей-офф повреждены"
    return None


def _parsed(key: str, raw: Any) -> MajorSnapshot:
    """The snapshot of the Major ``key`` from its stored form (parsed JSON), or ``Damaged``."""
    if not isinstance(raw, dict):
        raise Damaged(key, "снимок не является записью турнира")
    try:
        snap = MajorSnapshot.from_dict(raw)
    except Exception:
        raise Damaged(key, "структура снимка нарушена") from None
    if snap.key != key:
        raise Damaged(key, "в снимке записан другой турнир")
    if type(snap.name) is not str or not isinstance(snap.stages, dict):
        raise Damaged(key, "сведения о турнире повреждены")
    for name, st in snap.stages.items():
        reason = _stage_damage(name, st)
        if reason:
            raise Damaged(key, reason)
    try:        # a second net under the checks above: the pages of the archive can draw every stage
        for st in snap.stages.values():
            _public_stage(st, None, DEFAULT_THRESHOLD, 0.0, major=key)
        _team(snap, champion(snap))
        pass_total(snap), dates(snap)
    except Exception as exc:
        raise Damaged(key, f"страницы архива не могут показать снимок ({type(exc).__name__})") from None
    return snap


def _read(key: str, kind: Any, data: Any) -> MajorSnapshot:
    """The snapshot stored for the Major ``key`` (``_STORED``), or ``Damaged``."""
    if kind != "text" or not isinstance(data, (bytes, bytearray)):
        raise Damaged(key, "снимок хранится не текстом")
    try:
        raw = json.loads(bytes(data).decode("utf-8"))
    except (ValueError, RecursionError):
        raise Damaged(key, "текст снимка не читается") from None
    return _parsed(key, raw)


def _checked(key: str, kind: Any, data: Any, seal: Any, meta: dict[str, Any]) -> MajorSnapshot:
    """The stored snapshot of an entry, read and, for a complete entry, compared with its seal."""
    snap = _read(key, kind, data)
    want = _sealed(seal, meta["archived_at"]) if meta["complete"] else None
    if want is not None and want != _digest(data):
        raise Damaged(key, "текст снимка изменён после заморозки")
    damage = _meta_damage(seal, meta)           # 1.5.1 (FA-13)
    if damage:
        raise Damaged(key, damage)
    return snap


def _forget(key: str) -> None:
    _CACHE.pop(key, None)
    _PLAYERS.pop(key, None)
    _BROKEN.pop(key, None)


def _broken(key: str, archived_at: Any, reason: str) -> None:
    """Remember a damaged entry for this run: its cached copies go, the log says it once."""
    known = _BROKEN.get(key)
    _forget(key)
    _BROKEN[key] = (archived_at, reason, time.monotonic())
    while len(_BROKEN) > BROKEN_SIZE:
        _BROKEN.popitem(last=False)
    if known is None or known[:2] != (archived_at, reason):
        log.warning("Архив: данные мажора %s повреждены (%s). Итоги игроков и исходная запись сохранены, "
                    "страницы турнира закрыты до восстановления", key, reason)


def dates(snap: MajorSnapshot) -> tuple[int | None, int | None]:
    times = [m.time for st in snap.stages.values() for m in [*st.matches, *st.upcoming] if m.time]
    if not times:
        locks = [st.lock_at for st in snap.stages.values() if st.lock_at]
        return (int(min(locks)) if locks else None), None
    finished = [m.time for st in snap.stages.values() for m in st.matches if m.time]
    return int(min(times)), (int(max(finished)) if finished else None)


def pass_total(snap: MajorSnapshot) -> int:
    return sum(3 if st.kind == "playoffs" else 1 for st in snap.stages.values())


def frozen_snapshot(snap: MajorSnapshot) -> dict[str, Any]:
    data = snap.to_dict()
    data.pop("errors", None)
    for stage in data["stages"].values():
        stage["intake"] = "auto"           # local intake overrides do not belong to history
        for match in stage.get("upcoming") or []:
            match["live"] = False
            match["confirmed_live"] = False
    return data


def _freeze_lock() -> asyncio.Lock:
    """One freeze at a time in this process (the start-up and «Автопереход» may meet)."""
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(loop)
    if lock is None:
        lock = _LOCKS[loop] = asyncio.Lock()
    return lock


async def freeze(db, snap: MajorSnapshot, threshold: int, source: str, secret: bytes | None = None) -> bool:
    """Freeze one Major. True when written. A complete entry is never replaced; an
    incomplete one (the owner switched before the final) is written again with the
    results recomputed from the forecasts as they are now, and with the new snapshot only
    when it keeps every confirmed result of the stored one (1.4.0 fix 6, ``lost_results``;
    fix 5 compared only how much each snapshot held).

    1.4.0 fix 6: the results are written in the same transaction that checks that no forecast
    of that Major changed after it was read and that no other freeze wrote it meanwhile;
    otherwise they are counted again (``FREEZE_ATTEMPTS`` times)."""
    if not snap.key:
        return False
    async with _freeze_lock():
        for _ in range(FREEZE_ATTEMPTS):
            written = await _freeze_once(db, snap, threshold, source, secret)
            if written is not None:
                return written
    log.warning("Архив: прогнозы мажора менялись во время заморозки, итоги не записаны (%s); "
                "бот повторит при следующем запуске", source)
    return False


async def _results(db, snap: MajorSnapshot, threshold: int, secret: bytes | None):
    """The forecast revision of a Major and every player's final result by ``snap``, as the
    rows of ``archive_rating`` (the same code as the global rating)."""
    from .rating import _stage_copy
    key = snap.key
    revision, picks = await db.picks_with_revision(key)
    stages = {k: _stage_copy(st) for k, st in snap.stages.items()}
    return revision, await asyncio.to_thread(_rating_rows, key, stages, picks, threshold, secret)


def _rating_rows(key: str, stages: dict[str, StageData], picks: dict[str, dict[int, Any]], threshold: int,
                 secret: bytes | None) -> list[tuple]:
    """The rows of ``archive_rating`` for a Major: ``rating.compute`` on copied stages. Release v1.0
    (BUG-03): shared by the freeze and the owner's correction (``correct``)."""
    from .rating import compute
    board = compute(key, stages, picks, threshold, secret)
    ready = board.ready("tournament")
    return [(key, uid, board.places["tournament"].get(uid) if ready else None, board.points[uid], board.passes[uid],
             json.dumps({k: board.cells[uid].get(k) for k in board.stage_order}, ensure_ascii=False))
            for uid in board.lists["tournament"]]


async def _freeze_once(db, snap: MajorSnapshot, threshold: int, source: str, secret: bytes | None) -> bool | None:
    """One attempt: True written, False nothing to write, None counted on stale data."""
    from .scoring import RULES_VERSION
    key = snap.key
    existing = await db._q(f"SELECT complete, {_STORED} FROM archive_majors WHERE major=?", (key,))
    if existing and existing[0]["complete"]:
        return False                # also when its stored text is damaged (1.4.1): see ``restore``
    stored = existing[0]["data"] if existing else None
    old = unreadable = None
    if existing:
        try:
            old = _read(key, existing[0]["kind"], stored)
        except Damaged as exc:
            # 1.4.1 (ARC-04): the stored text of an incomplete entry cannot be compared with the
            # new snapshot; it is replaced, and kept as it was under ``archive:backup:``.
            unreadable = exc.reason
    if old is not None:
        lost = lost_results(old, snap)
        if lost:
            log.warning("Архив: новый снимок мажора теряет подтверждённые результаты (%s): %s; итоги пересчитаны "
                        "по сохранённому снимку", source, "; ".join(lost[:3]) + (" …" if len(lost) > 3 else ""))
            snap = old
    issues = problems(snap)
    kept = json.dumps(frozen_snapshot(snap), ensure_ascii=False)
    try:
        _parsed(key, json.loads(kept))      # 1.4.1: the bot stores only what it can read back
    except Damaged as exc:
        log.warning("Архив: снимок мажора не записан (%s): %s", source, exc.reason)
        return False
    revision, rows = await _results(db, snap, threshold, secret)
    start, end = dates(snap)
    meta = (key, snap.name or key, start, end, champion(snap), 0 if issues else 1, int(threshold),
            RULES_VERSION, len(rows), kept, int(time.time()), source)
    backup: list[str] = []

    def work() -> bool | None:
        from .db import picks_revision
        with db._lock, db._conn:
            c = db._conn
            row = c.execute("SELECT complete, CAST(snapshot AS BLOB) FROM archive_majors WHERE major=?", (key,)).fetchone()
            if row and row[0]:
                return False
            if (row[1] if row else None) != stored:
                return None                      # another freeze wrote this Major meanwhile: compare again
            if picks_revision(c, key) != revision:
                return None                      # a forecast changed after it was read: count again
            if unreadable:
                # Release v1.0 (BUG-142): a key of its own even for a second replacement in the same second.
                backup[:] = [f"{BACKUP_KEY}{key}:{_free_second(c, key, meta[10])}"]
                c.execute("INSERT INTO settings (key, value) SELECT ?, snapshot FROM archive_majors WHERE major=?",
                          (backup[0], key))
            c.execute("DELETE FROM archive_rating WHERE major=?", (key,))
            c.execute("INSERT OR REPLACE INTO archive_majors VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", meta)
            c.executemany("INSERT INTO archive_rating VALUES (?,?,?,?,?,?)", rows)
            # 1.4.1 (ARC-04): a complete entry is sealed with the SHA-256 of its text, so a later
            # change of the text is damage, whatever the changed text says.
            c.execute("DELETE FROM settings WHERE key IN (?,?)", (DAMAGED_KEY + key, SEAL_KEY + key))
            if meta[5]:
                # Release v1.0 (BUG-15): the seal covers the players' results as written, too.
                c.execute("INSERT INTO settings (key, value) VALUES (?,?)",
                          (SEAL_KEY + key, _seal(kept.encode("utf-8"), meta[10], _stored_rating(c, key),
                                                 _stored_threshold(c, key))))
            return True
    written = await asyncio.to_thread(work)
    if written:
        _forget(key)
        if unreadable:
            log.warning("Архив: сохранённая неполная запись мажора не читалась (%s) и заменена новым снимком; "
                        "прежний текст сохранён в базе (%s)", unreadable, backup[0] if backup else BACKUP_KEY + key)
        log.info("Архив: мажор заморожен (%s), игроков %d, итоги %s", source, len(rows),
                 "полные" if meta[5] else "неполные")
        if issues and any(k in snap.stages and snap.stages[k].status == FINISHED for k in STAGE_KEYS):
            log.info("Архив: итоги неполные: %s", "; ".join(issues[:3]) + (" …" if len(issues) > 3 else ""))
    return written


async def remember_threshold(ctx, cfg=None) -> None:
    """Keep the pass threshold of the running Major for a later start-up freeze. Release v1.0
    (BUG-110): also called by /reload with the configuration it read (``cfg``), before it takes
    effect: the threshold that is in force is the one a later freeze of this Major uses."""
    cfg = ctx.cfg if cfg is None else cfg
    await ctx.db.set_setting(THRESHOLD_KEY + cfg.key, str(int(cfg.pass_threshold)))


async def recheck_complete(db) -> int:
    """1.4.0 fix 5: an entry an older version marked complete from a snapshot without every
    stage is marked incomplete again, so a fuller freeze of that Major can still replace it.
    1.4.0 fix 6: the same for an entry whose stage contents do not add up (``problems``).
    Returns how many entries changed.

    1.4.1 (ARC-04): an entry whose stored text cannot be read as its Major (fix 11 left it
    «complete» and its pages failed), or whose text is not the one it was sealed with, is
    damaged, not incomplete: ``complete`` and the results stay, the reason is recorded
    (``archive:damaged:<major>``) and logged, the cached copies go. Every entry is looked at,
    each on its own: an error on one does not stop the check of the others."""
    fixed = 0
    for row in await db._q("SELECT major FROM archive_majors"):
        try:
            fixed += await _recheck(db, row["major"])
        except Exception as exc:
            log.warning("Архив: мажор %s не проверен (%s)", row["major"], type(exc).__name__)
    return fixed


async def _recheck(db, key: str) -> int:
    rows = await db._q(f"SELECT complete, archived_at, players, threshold, {_STORED}, "
                       "(SELECT CAST(value AS BLOB) FROM settings WHERE key=?) AS seal, "
                       "(SELECT CAST(value AS BLOB) FROM settings WHERE key=?) AS damaged "
                       "FROM archive_majors WHERE major=?", (SEAL_KEY + key, DAMAGED_KEY + key, key))
    if not rows:
        return 0
    row = rows[0]
    rating = None            # the players' results as stored: read for a complete entry only
    try:
        snap = _checked(key, row["kind"], row["data"], row["seal"], row)
        # Release v1.0 (BUG-15): the players' results of a complete entry are compared with its seal
        # too; a changed row was shown on the pages and in the totals as if it had been frozen so.
        want = _sealed_rating(row["seal"], row["archived_at"]) if row["complete"] else None
        if want is not None:
            rating = await _rating_now(db, key)
            if rating != want:
                raise Damaged(key, RATING_DAMAGE)
    except Damaged as exc:
        record = {"reason": exc.reason, "sha256": _digest(row["data"]), "size": len(row["data"] or b"")}
        if rating is not None and exc.reason == RATING_DAMAGE:
            record.update(part="rating", rating_sha256=rating[0], rows=rating[1])
        await _record_damage(db, key, row["damaged"], record)
        _BROKEN.pop(key, None)
        _broken(key, row["archived_at"], exc.reason)
        return 0
    if row["damaged"] is not None:          # readable again: the record of the damage is not kept
        await db.delete_setting(DAMAGED_KEY + key)
        _forget(key)
    if not row["complete"]:
        return 0
    issues = problems(snap)
    if not issues:
        try:
            sealed_threshold = "threshold" in json.loads(row["seal"])
        except (TypeError, ValueError, AttributeError):
            sealed_threshold = False
        if (_sealed(row["seal"], row["archived_at"]) is None or _sealed_rating(row["seal"], row["archived_at"]) is None
                or not sealed_threshold):
            # Sealed by an older build (none before 1.4.1, the text only in 1.4.1): sealed as it is now,
            # having passed every check, with its results when all of them are there (Release v1.0, BUG-15).
            rating = await _rating_now(db, key)
            if rating[1] != row["players"]:
                record = {"reason": "число итогов игроков не совпадает с записью", "sha256": _digest(row["data"]),
                          "size": len(row["data"] or b""), "part": "rating", "rating_sha256": rating[0], "rows": rating[1]}
                await _record_damage(db, key, row["damaged"], record)
                _broken(key, row["archived_at"], record["reason"])
                return 0
            await db.set_setting(SEAL_KEY + key, _seal(row["data"], row["archived_at"], rating, row["threshold"]))
        return 0
    await db._w("UPDATE archive_majors SET complete=0 WHERE major=? AND complete=1", (key,))
    await db.delete_setting(SEAL_KEY + key)
    _forget(key)
    log.warning("Архив: мажор %s отмечен неполным: %s", key, "; ".join(issues[:3]) + (" …" if len(issues) > 3 else ""))
    return 1


async def damage_of(db, key: str) -> str | None:
    """1.5.1 (FA-04, Xel's A08): why the entry of ``key`` cannot be relied on now, or None. It is
    checked again first (``_recheck``: text, players' results, threshold and number of players
    against the seal; a damage found is recorded and logged), then the record of a damage is read.
    «Автопереход» asks this before it leaves the Major: before, only the flag ``complete`` was asked,
    which a damage does not clear, and the bot moved to the next Major past an archive whose pages
    could not open."""
    await _recheck(db, key)
    rows = await db._q("SELECT CAST(value AS BLOB) AS v FROM settings WHERE key=?", (DAMAGED_KEY + key,))
    if not rows:
        return None
    try:
        reason = json.loads(rows[0]["v"]).get("reason")
    except (TypeError, ValueError, AttributeError):
        reason = None
    return str(reason or "запись повреждена")


async def _record_damage(db, key: str, known_raw: Any, record: dict[str, Any]) -> None:
    """Keep why an entry is damaged (``archive:damaged:<major>``); the same damage is recorded once."""
    try:
        known = json.loads(known_raw)
        known = known if isinstance(known, dict) else {}
    except (TypeError, ValueError):
        known = {}
    if any(known.get(k) != v for k, v in record.items()):
        await db.set_setting(DAMAGED_KEY + key, json.dumps({**record, "found_at": int(time.time())}, ensure_ascii=False))


async def restore(db, snap: MajorSnapshot, source: str, secret: bytes | None = None) -> str | None:
    """1.4.1 (ARC-04): put a verified copy in place of the damaged snapshot of a complete entry.
    Returns None when restored, else why not, in words.

    The copy is accepted only when it is that Major (key), reads and adds up as a complete one
    (``problems``), the results were counted by the rules of this build (``RULES_VERSION``), it
    names the stored champion, and counting every player's result from it and the forecasts
    (closed since the freeze) gives exactly the stored ``archive_rating``: the same players,
    places, points, passes and stage scores. The frozen results are compared, never rewritten.
    One transaction then keeps the damaged text as it is (``archive:backup:``), replaces it,
    seals the new text and records the restore (``archive:restored:``); it does nothing when
    the entry or a forecast changed meanwhile, and an SQLite error leaves everything as it was."""
    from .scoring import RULES_VERSION
    key = snap.key
    rows = await db._q(f"SELECT {_META}, {_STORED}, (SELECT CAST(value AS BLOB) FROM settings WHERE key=?) AS seal "
                       "FROM archive_majors WHERE major=?", (SEAL_KEY + key, key))
    if not rows:
        return "этого турнира нет в архиве"
    meta = dict(rows[0])
    kind, stored, seal = meta.pop("kind"), meta.pop("data"), meta.pop("seal")
    try:
        _checked(key, kind, stored, seal, meta)
        return "сохранённая запись читается, восстанавливать нечего"
    except Damaged as exc:
        damage = exc.reason
    if not meta["complete"]:
        return "итоги турнира неполные: запись заменит обычная заморозка"
    kept = json.dumps(frozen_snapshot(snap), ensure_ascii=False)
    try:
        copy = _parsed(key, json.loads(kept))
    except Damaged as exc:
        return f"копия тоже повреждена ({exc.reason})"
    issues = problems(copy)
    if issues:
        return f"копия не является завершённым турниром ({issues[0]})"
    if meta["rules_version"] != RULES_VERSION:
        return f"итоги считались по другой версии правил ({meta['rules_version']})"
    if champion(copy) != meta["champion"]:
        return "в копии другой чемпион"
    revision, counted = await _results(db, copy, meta["threshold"], secret)
    frozen = {r["user_id"]: (r["place"], r["points"], r["passes"], _cells(r["stages"])) for r in await db._q(
        "SELECT user_id, place, points, passes, stages FROM archive_rating WHERE major=?", (key,))}
    if len(frozen) != meta["players"] or frozen != {r[1]: (r[2], r[3], r[4], json.loads(r[5])) for r in counted}:
        return "итоги игроков по этой копии не совпадают с сохранёнными"
    backup = ""

    def work() -> str | None:
        nonlocal backup
        from .db import picks_revision
        with db._lock, db._conn:
            c = db._conn
            row = c.execute("SELECT complete, CAST(snapshot AS BLOB) FROM archive_majors WHERE major=?", (key,)).fetchone()
            if not row or not row[0] or row[1] != stored:
                return "запись изменилась во время восстановления"
            if picks_revision(c, key) != revision:
                return "прогнозы турнира менялись во время восстановления"
            # Release v1.0 (BUG-142): the backup and the restore record get a second no record of this
            # Major holds yet (a replacement of the same second wrote the same key and failed).
            now = _free_second(c, key, int(time.time()), (BACKUP_KEY, RESTORED_KEY))
            backup = f"{BACKUP_KEY}{key}:{now}"
            record = json.dumps({"at": now, "source": source, "damage": damage, "backup": backup, "players": len(frozen),
                                 "damaged_sha256": _digest(stored), "restored_sha256": _digest(kept.encode("utf-8"))},
                                ensure_ascii=False)
            c.execute("INSERT INTO settings (key, value) SELECT ?, snapshot FROM archive_majors WHERE major=?", (backup, key))
            c.execute("UPDATE archive_majors SET snapshot=? WHERE major=?", (kept, key))
            c.execute("DELETE FROM settings WHERE key IN (?,?)", (DAMAGED_KEY + key, SEAL_KEY + key))
            # The results were just compared with a recount by the copy: they are sealed as they are.
            c.execute("INSERT INTO settings (key, value) VALUES (?,?)",
                      (SEAL_KEY + key, _seal(kept.encode("utf-8"), meta["archived_at"], _stored_rating(c, key),
                                             _stored_threshold(c, key))))
            c.execute("INSERT INTO settings (key, value) VALUES (?,?)", (f"{RESTORED_KEY}{key}:{now}", record))
            return None
    refused = await asyncio.to_thread(work)
    if refused is None:
        _forget(key)
        log.warning("Архив: мажор %s восстановлен из проверенной копии (%s): итоги игроков совпали и не менялись, "
                    "прежний текст сохранён в базе (%s)", key, source, backup)
    return refused


async def restore_rating(db, key: str, secret: bytes | None = None) -> str | None:
    """Release v1.0 (BUG-15): put back the players' results of a complete entry whose stored rows
    differ from its seal, when counting them again from its snapshot (which reads and matches its
    seal) and the forecasts (closed since the freeze) gives exactly the rows that were sealed. The
    frozen results are never recomputed by other rules: the recount is accepted only as a copy that
    the seal confirms. Returns None when restored, else why not, in words. One transaction checks
    that nothing changed meanwhile, writes the rows back, drops the damage record and records the
    restore (``archive:restored:``, with the digest of the rows it replaced)."""
    from .scoring import RULES_VERSION
    rows = await db._q(f"SELECT {_META}, {_STORED}, (SELECT CAST(value AS BLOB) FROM settings WHERE key=?) AS seal "
                       "FROM archive_majors WHERE major=?", (SEAL_KEY + key, key))
    if not rows:
        return "этого турнира нет в архиве"
    meta = dict(rows[0])
    kind, stored, seal = meta.pop("kind"), meta.pop("data"), meta.pop("seal")
    if not meta["complete"]:
        return "итоги турнира неполные: их пересчитает обычная заморозка"
    try:
        snap = _checked(key, kind, stored, seal, meta)
    except Damaged as exc:
        return f"текст снимка тоже повреждён ({exc.reason})"
    want = _sealed_rating(seal, meta["archived_at"])
    if want is None:
        return "у записи нет печати итогов игроков: восстановите базу из резервной копии"
    damaged = await _rating_now(db, key)
    if damaged == want:
        return "итоги игроков совпадают с печатью, восстанавливать нечего"
    if meta["rules_version"] != RULES_VERSION:
        return f"итоги считались по другой версии правил ({meta['rules_version']})"
    revision, counted = await _results(db, snap, meta["threshold"], secret)
    if _rating_digest(sorted((r[1:] for r in counted), key=lambda r: r[0])) != want:
        return "пересчёт по снимку и прогнозам не даёт итогов, записанных при заморозке"
    record: dict[str, Any] = {}

    def work() -> str | None:
        from .db import picks_revision
        with db._lock, db._conn:
            c = db._conn
            row = c.execute("SELECT complete, CAST(snapshot AS BLOB), archived_at FROM archive_majors WHERE major=?",
                            (key,)).fetchone()
            if not row or not row[0] or row[1] != stored or row[2] != meta["archived_at"]:
                return "запись изменилась во время восстановления"
            if picks_revision(c, key) != revision:
                return "прогнозы турнира менялись во время восстановления"
            if _stored_rating(c, key) != damaged:
                return "итоги игроков менялись во время восстановления"
            now = _free_second(c, key, int(time.time()), (RESTORED_KEY,))
            record.update({"at": now, "source": "recount", "part": "rating", "damage": RATING_DAMAGE,
                           "damaged_rating_sha256": damaged[0], "damaged_rows": damaged[1], "rows": want[1]})
            c.execute("DELETE FROM archive_rating WHERE major=?", (key,))
            c.executemany("INSERT INTO archive_rating VALUES (?,?,?,?,?,?)", counted)
            c.execute("DELETE FROM settings WHERE key=?", (DAMAGED_KEY + key,))
            c.execute("INSERT INTO settings (key, value) VALUES (?,?)",
                      (f"{RESTORED_KEY}{key}:{now}", json.dumps(record, ensure_ascii=False)))
            return None
    refused = await asyncio.to_thread(work)
    if refused is None:
        _forget(key)
        log.warning("Архив: итоги игроков мажора %s восстановлены пересчётом, который совпал с печатью заморозки "
                    "(%d игроков); запись об операции: %s%s:%d", key, want[1], RESTORED_KEY, key, record["at"])
    return refused


def reopen(c: sqlite3.Connection, key: str, dry: bool = False) -> dict[str, Any]:
    """1.4.1 (ARC-05): the first step of the one controlled way to correct a result of a completely
    archived Major (docs/STABILITY_1.4.1.md, «Исправление итогов турнира в архиве»). Run by
    ``python -m bot.maintenance archive-reopen --major … --confirm``: the bot is stopped (the
    process lock) and a backup of the database has just been made. The bot itself never does this.

    One transaction keeps the stored text as it is (``archive:backup:``), records what the entry
    was (``archive:reopened:``: the time, the champion, the number of players, the threshold, the
    rules version, the time of the freeze, the SHA-256 of the text and of every player's result),
    drops the seal and marks the entry incomplete. Nothing else changes: every player's result
    stays until the next start counts the Major again from the snapshot the bot keeps of it, and
    there a stored result is replaced only by one that snapshot marks as entered by the owner
    (``lost_results``, ``MANUAL_IDS``). The bot does not refresh the snapshot of a Major that is
    no longer the running one, and a manual result of major.json only fills a match the data
    source has no result for, so 1.4.1 itself never brings a corrected result of an earlier
    Major: with the snapshot as it is the same results are frozen again. Raises
    ValueError with the reason in words when there is nothing to reopen or the stored text is
    damaged (unreadable, or not the text the entry was sealed with: ARC-04 has its own way back);
    ``dry`` only checks that (the command checks before it makes the backup, so a refusal leaves
    no copy behind)."""
    row = c.execute("SELECT complete, archived_at, champion, players, threshold, rules_version, "
                    "typeof(snapshot), CAST(snapshot AS BLOB), (SELECT CAST(value AS BLOB) FROM settings WHERE key=?) "
                    "FROM archive_majors WHERE major=?", (SEAL_KEY + key, key)).fetchone()
    if not row:
        raise ValueError("этого турнира нет в архиве")
    if not row[0]:
        raise ValueError("итоги этого турнира и так неполные: бот пересчитает их при следующем запуске")
    try:
        # Read and compared with the seal of its freeze, as the pages of the archive do (``load``).
        # A text that reads but is not the sealed one is damage too (ARC-04): reopened, it would be
        # counted again at the next start, and the players' results would follow the changed text.
        # (Until the final review of 02.12.2026 only an unreadable text was refused here.)
        _checked(key, row[6], row[7], row[8], {"archived_at": row[1], "complete": row[0],
                                               "players": row[3], "threshold": row[4]})
    except Damaged as exc:
        raise ValueError(f"сохранённая запись повреждена ({exc.reason}); см. раздел «Повреждённая запись архива»") from None
    if not c.execute("SELECT 1 FROM settings WHERE key=?", ("snapshot:" + key,)).fetchone():
        raise ValueError("у бота нет сохранённого снимка этого турнира: итоги было бы нечем пересчитать")
    if dry:
        return {}
    results = hashlib.sha256()
    for line in c.execute("SELECT user_id, place, points, passes, stages FROM archive_rating WHERE major=? ORDER BY user_id", (key,)):
        results.update(json.dumps(list(line), ensure_ascii=False).encode("utf-8") + b"\n")
    # an earlier record of the same second is never overwritten
    now = _free_second(c, key, int(time.time()), (BACKUP_KEY, REOPENED_KEY))
    backup = f"{BACKUP_KEY}{key}:{now}"
    record = {"at": now, "archived_at": row[1], "champion": row[2], "players": row[3], "threshold": row[4],
              "rules_version": row[5], "snapshot_sha256": _digest(row[7]), "results_sha256": results.hexdigest(), "backup": backup}
    with c:
        c.execute("INSERT INTO settings (key, value) SELECT ?, snapshot FROM archive_majors WHERE major=?", (backup, key))
        c.execute("UPDATE archive_majors SET complete=0 WHERE major=? AND complete=1", (key,))
        c.execute("DELETE FROM settings WHERE key=?", (SEAL_KEY + key,))
        c.execute("INSERT INTO settings (key, value) VALUES (?,?)",
                  (f"{REOPENED_KEY}{key}:{now}", json.dumps(record, ensure_ascii=False)))
    return record


def _owner_numbers(snap: MajorSnapshot) -> Iterable[int]:
    """Release v1.0 (BUG-03): free numbers for results the owner adds by a correction: in the range of
    the owner's results (``MANUAL_IDS``, ARC-02), apart from the ones major.json gives (−1001…−9999)."""
    used = {m.id for st in snap.stages.values() for m in [*st.matches, *st.upcoming]}
    n = OWNER_FIX_IDS
    while n > MANUAL_IDS[0]:
        if n not in used:
            yield n
        n -= 1


def _restage(st: StageData) -> list[Match]:
    """Release v1.0 (BUG-03): a stage computed again from its played matches by the bot's own rules
    after the owner changed or added results: the records and the Swiss matches (``compute_swiss``),
    the playoff by its stored bracket (``compute_playoffs``), what is still upcoming and the status.
    Returns the played matches that no longer fit the stage (the caller refuses then)."""
    names = st.team_names()
    played = list(st.matches)
    if st.kind == "playoffs":
        po = compute_playoffs(names, played, st.upcoming, st.bracket or None)
        rounds = po.pop("rounds")
        st.bracket = po.pop("bracket")
        st.po = po
        st.matches = [m for r in rounds for m in r]
        st.records = {t: [0, 0] for t in names}
        for m in st.matches:
            st.records[m.winner][0] += 1
            st.records[m.loser][1] += 1
        inside = {t for pair in st.bracket for t in pair}
        out = set(po.get("eliminated") or ())
        active = inside - out
        done = bool(po.get("final"))
    else:
        st.records, st.matches, _ = compute_swiss(names, played)
        active = {t for t in names if max(st.records[t]) < 3}
        done = len(names) == SWISS_TEAMS and not active
    kept = {m.id for m in st.matches}
    st.upcoming = [m for m in st.upcoming if m.id not in kept and m.team1 in active and m.team2 in active]
    st.status = FINISHED if done else LIVE if st.status == FINISHED else st.status
    return [m for m in played if m.id not in kept]


def _change(snap: MajorSnapshot, numbers: Iterable[int], i: int, raw: Any, seen: set) -> dict[str, Any]:
    """Release v1.0 (BUG-03): one correction of the owner's file applied to ``snap``: the match (its
    number, or its two teams), the winner and, if given, the score as «winner's : loser's». Returns
    what it was and what it is now; ValueError in words when the line cannot be applied."""
    where = f"исправление {i}"
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: ожидается объект с полями stage, match или teams, winner, score")
    if set(raw) - {"stage", "match", "teams", "winner", "score"}:
        raise ValueError(f"{where}: лишние поля {', '.join(sorted(map(str, set(raw) - {'stage', 'match', 'teams', 'winner', 'score'})))}")
    key = raw.get("stage")
    st = snap.stages.get(key) if isinstance(key, str) else None
    if not isinstance(st, StageData):
        raise ValueError(f"{where}: стадии «{key}» нет в записи турнира")
    names = {_key(n): n for n in st.team_names()}

    def team(value: Any) -> str | None:
        return names.get(_key(value)) if isinstance(value, str) and value.strip() else None

    winner = team(raw.get("winner"))
    if winner is None:
        raise ValueError(f"{where}: победитель «{raw.get('winner')}» не играет в стадии {key}")
    score = raw.get("score")
    parts = _SCORE.fullmatch(score) if isinstance(score, str) else None
    if score is not None and (parts is None or int(parts[1]) <= int(parts[2])):
        raise ValueError(f"{where}: счёт пишется как «2:1», сначала победитель")
    number, teams = raw.get("match"), raw.get("teams")
    pair = None
    if teams is not None:
        if not isinstance(teams, list) or len(teams) != 2:
            raise ValueError(f"{where}: «teams» — две команды матча")
        pair = {team(teams[0]), team(teams[1])}
        if None in pair or len(pair) != 2:
            raise ValueError(f"{where}: команды {teams} не из стадии {key}")
    added = False
    if number is not None:
        if type(number) is not int:
            raise ValueError(f"{where}: «match» — номер матча из записи")
        found = [m for m in [*st.matches, *st.upcoming] if m.id == number]
        if not found:
            raise ValueError(f"{where}: матча {number} нет в стадии {key}")
        match = found[0]
        if pair is not None and pair != {match.team1, match.team2}:
            raise ValueError(f"{where}: матч {number} играли {match.team1} и {match.team2}")
    elif pair is None:
        raise ValueError(f"{where}: укажите номер матча («match») или его команды («teams»)")
    else:
        played = [m for m in st.matches if {m.team1, m.team2} == pair]
        if len(played) > 1:
            raise ValueError(f"{where}: эти команды встречались в стадии {len(played)} раза; укажите номер матча "
                             f"(«match»): {', '.join(str(m.id) for m in played)}")
        match = played[0] if played else next((m for m in st.upcoming if {m.team1, m.team2} == pair), None)
        if match is None:
            # a result the data source never gave: the owner's own, with a number of the owner's range
            a, b = sorted(pair, key=lambda t: t != winner)
            match = Match(id=next(iter(numbers)), team1=a, team2=b)
            added = True
    if match.id in seen:
        raise ValueError(f"{where}: матч {match.team1} – {match.team2} уже исправлен в этом файле")
    seen.add(match.id)
    if winner not in (match.team1, match.team2):
        raise ValueError(f"{where}: {winner} не играет в матче {match.team1} – {match.team2}")
    before = {"winner": match.winner, "score": match.score}
    if parts is not None:
        high, low = int(parts[1]), int(parts[2])
        stored = f"{high}:{low}" if winner == match.team1 else f"{low}:{high}"
    else:
        stored = match.score if winner == match.winner else None     # a score that named the old winner goes
    if not added and before == {"winner": winner, "score": stored}:
        raise ValueError(f"{where}: матч {match.team1} – {match.team2} уже записан так")
    if match in st.upcoming:
        st.upcoming.remove(match)
        st.matches.append(match)
    elif added:
        st.matches.append(match)
    match.winner, match.score = winner, stored
    return {"stage": key, "match": match.id, "teams": [match.team1, match.team2], "added": added,
            "before": before, "after": {"winner": winner, "score": stored}}


def correct(c: sqlite3.Connection, key: str, request: Any, dry: bool = False) -> dict[str, Any]:
    """Release v1.0 (BUG-03, ARC-05): the owner's correction of results of an archived Major, run by
    ``python -m bot.maintenance archive-correct --major … --file …`` (a dry run; ``--confirm``
    applies it) while the bot is stopped. 1.4.1 could only reopen an entry, and the next start froze
    the same snapshot again: a corrected or a missing result had no way into the archive.

    The file names the matches (by number, or by their two teams) and their right results. The
    stage is computed again by the bot's own rules (``_restage``), the whole Major is checked as a
    freeze checks it (``problems``: ARC-01…03, the stages and their flow; read back as ARC-04), and
    every player's result is counted again from the on-time forecasts with the threshold and the
    rules the entry was frozen with (``_rating_rows``). A complete entry stays complete or nothing
    is written; in an incomplete one every played match must still fit its stage, and the entry
    becomes complete when everything adds up. ``dry`` returns the plan only. Otherwise one
    transaction keeps the stored text (``archive:backup:``), writes the corrected text, the results
    and a new seal, records the operation (``archive:corrected:``: what changed, why, the
    checksums before and after) and adds a row to the admin journal. Raises ValueError with the
    reason in words; nothing is written then."""
    from .db import Database, picks_revision
    from .rating import _stage_copy
    from .scoring import RULES_VERSION
    if not isinstance(request, dict):
        raise ValueError("файл исправления: ожидается объект JSON")
    if set(request) - {"major", "reason", "changes"}:
        raise ValueError(f"файл исправления: лишние поля {', '.join(sorted(map(str, set(request) - {'major', 'reason', 'changes'})))}")
    if request.get("major") != key:
        raise ValueError("в файле исправления («major») указан другой турнир")
    changes, reason = request.get("changes"), request.get("reason")
    if not isinstance(changes, list) or not 1 <= len(changes) <= CORRECTION_LIMIT:
        raise ValueError(f"файл исправления: «changes» — список от 1 до {CORRECTION_LIMIT} исправлений")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise ValueError("файл исправления: «reason» — причина исправления, до 500 символов")
    row = c.execute("SELECT complete, archived_at, champion, players, threshold, rules_version, typeof(snapshot), "
                    "CAST(snapshot AS BLOB), (SELECT CAST(value AS BLOB) FROM settings WHERE key=?) "
                    "FROM archive_majors WHERE major=?", (SEAL_KEY + key, key)).fetchone()
    if not row:
        raise ValueError("этого турнира нет в архиве")
    was_complete, archived_at, _, players, threshold, rules, kind, data, seal = row
    try:
        old = _checked(key, kind, data, seal, {"archived_at": archived_at, "complete": was_complete,
                                               "players": players, "threshold": threshold})
    except Damaged as exc:
        raise ValueError(f"сохранённая запись повреждена ({exc.reason}); см. раздел «Повреждённая запись архива»") from None
    before_rows = c.execute(RATING_ROWS, (key,)).fetchall()
    sealed = _sealed_rating(seal, archived_at) if was_complete else None
    if sealed is not None and _rating_digest(before_rows) != sealed:
        raise ValueError(f"{RATING_DAMAGE}; бот восстановит их при запуске, исправляйте после этого")
    if rules != RULES_VERSION:
        raise ValueError(f"итоги записаны по правилам «{rules}», бот считает по правилам «{RULES_VERSION}»: "
                         "пересчёт изменил бы и другие очки")
    new = _read(key, kind, data)
    numbers = _owner_numbers(new)
    seen: set[int] = set()
    done = [_change(new, numbers, i, raw, seen) for i, raw in enumerate(changes, 1)]
    for stage in {d["stage"] for d in done}:
        dropped = _restage(new.stages[stage])
        if dropped:
            raise ValueError(f"{stage}: после исправления не укладываются в стадию матчи " +
                             ", ".join(f"{m.team1} – {m.team2}" for m in dropped[:3]) + (" …" if len(dropped) > 3 else ""))
    issues = problems(new)
    if was_complete and issues:
        raise ValueError("после исправления турнир не сходится: " + "; ".join(issues[:3]) + (" …" if len(issues) > 3 else ""))
    kept = json.dumps(frozen_snapshot(new), ensure_ascii=False)
    try:
        _parsed(key, json.loads(kept))           # ARC-04: the bot stores only what it can read back
    except Damaged as exc:
        raise ValueError(f"исправленный снимок не читается ({exc.reason})") from None
    revision = picks_revision(c, key)
    picks: dict[str, dict[int, Any]] = {}
    for stage, uid, raw in c.execute(Database._COMPETITIVE + " ORDER BY p.created_at", (key,)):
        picks.setdefault(stage, {})[uid] = json.loads(raw)
    rows = _rating_rows(key, {k: _stage_copy(st) for k, st in new.stages.items()}, picks, int(threshold), None)
    old_by = {r[0]: tuple(r[1:4]) for r in before_rows}
    new_by = {r[1]: (r[2], r[3], r[4]) for r in rows}
    plan = {"major": key, "name": new.name, "changes": done, "reason": reason.strip(),
            "champion": [champion(old), champion(new)], "complete": [bool(was_complete), not issues],
            "problems": issues, "players": [players, len(rows)],
            "points": sum(1 for u in new_by.keys() | old_by.keys() if (old_by.get(u) or (None,) * 3)[1:] != (new_by.get(u) or (None,) * 3)[1:]),
            "places": sum(1 for u in new_by.keys() | old_by.keys() if (old_by.get(u) or (None,))[0] != (new_by.get(u) or (None,))[0]),
            "threshold": threshold}
    if dry:
        return plan
    request_hash = hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    with c:
        if c.execute("SELECT complete, archived_at, CAST(snapshot AS BLOB) FROM archive_majors WHERE major=?",
                     (key,)).fetchone() != (was_complete, archived_at, data) or picks_revision(c, key) != revision:
            raise ValueError("запись или прогнозы турнира изменились во время проверки; повторите команду")
        # the corrected entry is newer than the one it replaces (caches and the seal go by this time)
        now = _free_second(c, key, max(int(time.time()), int(archived_at) + 1), (BACKUP_KEY, CORRECTED_KEY))
        backup = f"{BACKUP_KEY}{key}:{now}"
        start, end = dates(new)
        c.execute("INSERT INTO settings (key, value) SELECT ?, snapshot FROM archive_majors WHERE major=?", (backup, key))
        c.execute("UPDATE archive_majors SET start_at=?, end_at=?, champion=?, complete=?, players=?, snapshot=?, "
                  "archived_at=? WHERE major=?", (start, end, champion(new), 0 if issues else 1, len(rows), kept, now, key))
        c.execute("DELETE FROM archive_rating WHERE major=?", (key,))
        c.executemany("INSERT INTO archive_rating VALUES (?,?,?,?,?,?)", rows)
        c.execute("DELETE FROM settings WHERE key IN (?,?)", (DAMAGED_KEY + key, SEAL_KEY + key))
        if not issues:
            c.execute("INSERT INTO settings (key, value) VALUES (?,?)",
                      (SEAL_KEY + key, _seal(kept.encode("utf-8"), now, _stored_rating(c, key), _stored_threshold(c, key))))
        record = {**plan, "at": now, "archived_at": archived_at, "backup": backup,
                  "snapshot_sha256": [_digest(data), _digest(kept.encode("utf-8"))],
                  "results_sha256": [_rating_digest(before_rows)[0], _stored_rating(c, key)[0]]}
        c.execute("INSERT INTO settings (key, value) VALUES (?,?)", (f"{CORRECTED_KEY}{key}:{now}", json.dumps(record, ensure_ascii=False)))
        # the admin journal («Журнал действий»): actor 0 is the owner's maintenance command on the server
        c.execute("INSERT INTO admin_audit (id, actor, op, target, old_value, new_value, at, status, code, request_hash) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (uuid.uuid4().hex, 0, "archive-correct", key,
                   json.dumps([{"stage": d["stage"], "teams": d["teams"], **d["before"]} for d in done], ensure_ascii=False),
                   json.dumps({"changes": [{"stage": d["stage"], "teams": d["teams"], **d["after"]} for d in done],
                               "reason": plan["reason"], "champion": champion(new), "complete": not issues,
                               "players_changed": plan["points"]}, ensure_ascii=False),
                   now, "success", "ok", request_hash))
    _forget(key)
    return record


def correction_text(plan: dict[str, Any]) -> str:
    """Release v1.0 (BUG-03): the plan of a correction in words, for the owner's console."""
    lines = [f"Турнир «{plan['name']}» ({plan['major']}), причина: {plan['reason']}"]
    for d in plan["changes"]:
        a, b = d["teams"]
        was = "нет результата" if not d["before"]["winner"] else \
            f"победил {d['before']['winner']}" + (f", счёт {d['before']['score']}" if d["before"]["score"] else "")
        now = f"победил {d['after']['winner']}" + (f", счёт {d['after']['score']}" if d["after"]["score"] else "")
        lines.append(f"- {d['stage']}: {a} – {b}" + (" (новый результат владельца)" if d["added"] else f" (матч {d['match']})") +
                     f": было «{was}», станет «{now}»")
    old, new = plan["champion"]
    if old != new:
        lines.append(f"Чемпион: был {old or 'не определён'}, станет {new or 'не определён'}")
    if plan["complete"][1]:
        lines.append("Проверки полноты пройдены: итоги турнира полные" +
                     (" (были неполными)" if not plan["complete"][0] else ""))
    else:
        lines.append("Итоги останутся неполными: " + "; ".join(plan["problems"][:3]) + (" …" if len(plan["problems"]) > 3 else ""))
    lines.append(f"Пересчёт по порогу {plan['threshold']}: игроков {plan['players'][1]}, очки изменятся у {plan['points']}, "
                 f"место изменится у {plan['places']}")
    return "\n".join(lines)


def _backup_copies(folder: Any, key: str) -> list[tuple[str, Any, Any]]:
    """The stored snapshot of the Major ``key`` in the bot's own database backups (``Database.
    backup_folder``: the daily copies and the ones made before an update), newest first, as
    (source, SQLite type, bytes). The files are opened read-only; one without the entry or the
    table (made before the Major was archived) is passed over."""
    def made(file) -> float:
        try:
            return file.stat().st_mtime
        except OSError:
            return 0.0
    out: list[tuple[str, Any, Any]] = []
    try:
        files = sorted((f for f in folder.glob("*.db") if not f.name.startswith(".")), key=made, reverse=True)
    except OSError:
        return out
    for file in files[:BACKUP_FILES]:
        try:
            with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as c:
                row = c.execute("SELECT typeof(snapshot), CAST(snapshot AS BLOB) FROM archive_majors WHERE major=?",
                                (key,)).fetchone()
        except (sqlite3.Error, OSError, ValueError):
            continue
        if row:
            out.append(("backup:" + file.name, row[0], row[1]))
    return out


async def restore_pending(db) -> int:
    """Start-up, after ``recheck_complete``: a damaged complete entry is restored from a copy
    the bot itself kept, when that copy passes ``restore``: its own snapshot of that Major
    (``snapshot:<major>``), then the entry as its database backups hold it, newest first.
    Each different text is tried once, at most ``RESTORE_TRIES`` of them at a start (a try counts
    every player's result). Otherwise the entry stays damaged and the log says why. Returns how
    many were restored."""
    from .storage import prefix_range
    done = 0
    for row in await db._q("SELECT key FROM settings WHERE key>=? AND key<?", prefix_range(DAMAGED_KEY)):
        key = row["key"][len(DAMAGED_KEY):]
        refused: str | None
        try:
            entry = await db._q("SELECT complete, CAST(snapshot AS BLOB) AS data FROM archive_majors WHERE major=?", (key,))
            if not entry:
                await db.delete_setting(row["key"])         # the entry itself is gone
                continue
            if not entry[0]["complete"]:
                continue                                    # an incomplete entry is replaced by the freeze (archive_pending)
            try:
                damage = json.loads(await db.get_setting(row["key"]) or "{}")
            except (TypeError, ValueError):
                damage = {}
            if isinstance(damage, dict) and damage.get("part") == "rating":
                # Release v1.0 (BUG-15): the text is intact, the players' results are not.
                refused = await restore_rating(db, key, getattr(db, "player_secret", None))
                if refused is None:
                    done += 1
                else:
                    log.warning("Архив: итоги игроков мажора %s не восстановлены: %s. Страницы турнира закрыты; "
                                "что делать: восстановить базу из резервной копии (python -m bot.maintenance restore)",
                                key, refused)
                continue
            copies = [("snapshot:" + key, r["kind"], r["data"]) for r in await db._q(
                "SELECT typeof(value) AS kind, CAST(value AS BLOB) AS data FROM settings WHERE key=?", ("snapshot:" + key,))]
            folder = getattr(db, "backup_folder", None)
            if folder is not None and str(getattr(db, "path", "")) != ":memory:":
                copies += await asyncio.to_thread(_backup_copies, folder, key)
            tried, said = {_digest(entry[0]["data"])}, []    # a backup made after the damage holds the same text
            refused = "у бота нет ни своего снимка этого турнира, ни резервной копии с ним"
            for source, kind, data in copies:
                digest = _digest(data)
                if digest in tried:
                    continue
                if len(tried) > RESTORE_TRIES:
                    break
                tried.add(digest)
                try:
                    refused = await restore(db, _read(key, kind, data), source, getattr(db, "player_secret", None))
                except Damaged as exc:
                    refused = f"копия тоже повреждена ({exc.reason})"
                if refused is None:
                    break
                said.append(f"{source}: {refused}")
            if refused is not None and said:
                refused = "; ".join(said)
        except Exception as exc:
            refused = f"ошибка при восстановлении ({type(exc).__name__})"
        if refused is None:
            done += 1
        else:
            log.warning("Архив: мажор %s не восстановлен: %s. Итоги игроков и исходная запись сохранены; "
                        "что делать дальше: docs/STABILITY_1.4.1.md, раздел «Повреждённая запись архива»", key, refused)
    return done


async def archive_pending(ctx) -> int:
    """Start-up: freeze earlier Majors the bot still keeps a snapshot of. Only a Major
    that finished with a champion or that someone played (an on-time forecast) is
    archived, so a mistyped key or an empty test Major does not appear."""
    db = ctx.db
    current = ctx.cfg.key
    await recheck_complete(db)
    try:
        await restore_pending(db)        # 1.4.1 (ARC-04)
    except Exception as exc:
        log.warning("Архив: повреждённые записи не проверены на восстановление (%s)", type(exc).__name__)
    from .storage import prefix_range
    rows = await db._q("SELECT key FROM settings WHERE key>=? AND key<?", prefix_range("snapshot:"))
    archived = {r["major"]: r["complete"] for r in await db._q("SELECT major, complete FROM archive_majors")}
    done = 0
    for row in rows:
        key = row["key"][len("snapshot:"):]
        if not key or key == current or archived.get(key):
            continue
        try:
            raw = await db.get_setting("snapshot:" + key)
            snap = MajorSnapshot.from_dict(json.loads(raw or "{}"))
        except Exception as exc:
            log.warning("Архив: снимок прошлого мажора не прочитан (%s)", type(exc).__name__)
            continue
        if snap.key != key:
            continue
        # Release v1.0 (BUG-111): «played» means an on-time forecast, as the docstring says; a
        # Major with late forecasts only (never counted) was archived with no players at all.
        played = await db._q(ON_TIME_PICK, (key,))
        if not (champion(snap) or played):
            continue
        raw = await db.get_setting(THRESHOLD_KEY + key)
        threshold = int(raw) if raw and raw.isdigit() and 1 <= int(raw) <= 10 else DEFAULT_THRESHOLD
        try:
            if await freeze(db, snap, threshold, "owner", getattr(db, "player_secret", None)):
                done += 1
        except Exception as exc:
            log.warning("Архив: мажор не заморожен (%s)", type(exc).__name__)
    # 1.4.1 (ARC-06): an earlier Major whose forecasts are kept but whose snapshot is not (a
    # database put together from parts, a manual edit) cannot be frozen and was passed over in
    # silence. It is named at every start; nothing is invented and its forecasts stay.
    try:
        played = await db._q(
            "WITH RECURSIVE m(major) AS (SELECT min(major) FROM picks UNION ALL "
            "SELECT (SELECT min(major) FROM picks WHERE major>m.major) FROM m WHERE m.major IS NOT NULL) "
            "SELECT major FROM m WHERE major IS NOT NULL")          # one index step per Major, not per forecast
        kept = {row["key"][len("snapshot:"):] for row in rows}
        lost = sorted(r["major"] for r in played if r["major"] != current and r["major"] not in archived
                      and r["major"] not in kept)
        if lost:
            log.warning("Архив: у прошлого мажора (%s) есть прогнозы игроков, но нет сохранённого снимка турнира: "
                        "в архив он не попадёт, пока снимок не вернётся с резервной копией базы. Прогнозы сохранены; "
                        "что делать: docs/STABILITY_1.4.1.md, раздел «Смена мажора и архив»", ", ".join(lost[:5]))
    except Exception as exc:
        log.warning("Архив: прошлые мажоры без снимка не проверены (%s)", type(exc).__name__)
    return done


# ------------------------------------------------------------------ reading
async def load(db, key: str) -> tuple[MajorSnapshot, dict[str, Any]] | None:
    """The frozen snapshot of a Major and its archive row (without the snapshot text). 1.4.1: the
    snapshot text is read only when the entry is not in the cache or was frozen again; a text
    that cannot be read as this Major raises ``Damaged`` (ARC-04; fix 11 raised whatever the
    JSON parser did, and the archive pages of every player failed).

    Release v1.0: the players' results of a complete entry are compared with its seal as well
    (BUG-15), and an entry in the cache is compared with what is stored again every
    ``VERIFY_SECONDS`` (BUG-14): damage done while the entry was cached was seen only after it
    left the cache or after a restart, and the pages went on showing the cached copy."""
    rows = await db._q(f"SELECT {_META} FROM archive_majors WHERE major=?", (key,))
    if not rows:
        return None
    meta = dict(rows[0])
    now = time.monotonic()
    hit = _CACHE.get(key)
    if hit and hit[0] != meta["archived_at"]:
        hit = None                           # frozen again: read anew
    if hit and now - hit[3] < VERIFY_SECONDS:
        _CACHE.move_to_end(key)
        return hit[1], meta
    known = _BROKEN.get(key)
    if hit is None and known and known[0] == meta["archived_at"] and now - known[2] < VERIFY_SECONDS:
        raise Damaged(key, known[1])
    rows = await db._q(f"SELECT {_META}, {_STORED}, (SELECT CAST(value AS BLOB) FROM settings WHERE key=?) AS seal "
                       "FROM archive_majors WHERE major=?", (SEAL_KEY + key, key))
    if not rows:
        return None
    meta = dict(rows[0])
    kind, data, seal = meta.pop("kind"), meta.pop("data"), meta.pop("seal")
    digest = _digest(data)
    try:
        if hit and hit[0] == meta["archived_at"] and hit[4] == digest and kind == "text":
            snap = hit[1]                    # the same text: compared with its seal below, not parsed again
            want = _sealed(seal, meta["archived_at"]) if meta["complete"] else None
            if want is not None and want != digest:
                raise Damaged(key, "текст снимка изменён после заморозки")
            damage = _meta_damage(seal, meta)         # 1.5.1 (FA-13)
            if damage:
                raise Damaged(key, damage)
        else:
            snap = _checked(key, kind, data, seal, meta)
        want_rating = _sealed_rating(seal, meta["archived_at"]) if meta["complete"] else None
        if want_rating is not None and await _rating_now(db, key) != want_rating:
            raise Damaged(key, RATING_DAMAGE)
    except Damaged as exc:
        _broken(key, meta["archived_at"], exc.reason)
        raise
    if key in _BROKEN:                       # readable again (restored meanwhile)
        _BROKEN.pop(key, None)
    _CACHE[key] = (meta["archived_at"], snap, meta, now, digest)
    _CACHE.move_to_end(key)
    while len(_CACHE) > CACHE_SIZE:
        _CACHE.popitem(last=False)
    return snap, meta


async def _players(db, key: str, meta: dict[str, Any]):
    """Everyone with a result in the archived Major, as db.PickUsers (a frozenset that keeps the
    ids in ascending order). 1.4.1: read once per frozen entry; the archive pages of a Major and
    of its groups asked for the id of every player of that Major on each request (19 ms of the
    database with 50 000 players). The rows change only with a new freeze, which also changes
    ``archived_at``."""
    stamp = (meta["archived_at"], meta["players"])
    hit = _PLAYERS.get(key)
    if hit and hit[0] == stamp:
        _PLAYERS.move_to_end(key)
        return hit[1]
    from .db import PickUsers

    def work():
        with db._lock:
            return PickUsers(r[0] for r in db._conn.execute(
                "SELECT user_id FROM archive_rating WHERE major=? ORDER BY user_id", (key,)))
    ids = await asyncio.to_thread(work)
    _PLAYERS[key] = (stamp, ids)
    while len(_PLAYERS) > PLAYERS_CACHE_SIZE:
        _PLAYERS.popitem(last=False)
    return ids


class _Candidates:
    """The players of an archived Major together with the members the bot knows in a chat, as
    the candidates of service.chat_participants. 1.4.1: the two are not merged into a new set
    for every request (the Major may have tens of thousands of players, the chat a dozen)."""
    __slots__ = ("players", "extra")

    def __init__(self, players, known: Iterable[int]):
        self.players = players
        self.extra = frozenset(u for u in known if u not in players)

    def __len__(self) -> int:
        return len(self.players) + len(self.extra)

    def __contains__(self, uid) -> bool:
        return uid in self.players or uid in self.extra

    def __iter__(self):
        yield from self.players
        yield from self.extra

    def ordered(self):
        return heapq.merge(self.players.ordered(), sorted(self.extra))


def _cells(raw: str | None) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _offline(team: dict[str, Any], major: str | None = None) -> dict[str, Any]:
    """An archived team shows the bot's own logo, never the HLTV CDN: the owner's PNG or (1.4.0
    fix 3) the WebP stored for that Major, else the nearest Major's; without one the Mini App
    draws the shield emblem."""
    from .logos import local_url
    return {**team, "logo": None, "logo_local": local_url(team.get("id"), major)}


def _team(snap: MajorSnapshot, name: str | None) -> dict[str, Any] | None:
    if not name:
        return None
    from .state_json import team_json
    stage = snap.stages.get("playoffs")
    return _offline(team_json(stage, name), snap.key) if stage else {"name": name}


async def catalog(ctx, uid: int) -> dict[str, Any]:
    """GET /api/archive: every archived Major except the current one, with the
    viewer's own result, and the «За всё время» summary."""
    db = ctx.db
    current = ctx.cfg.key
    metas = await db._q("SELECT major, name, start_at, end_at FROM archive_majors WHERE major!=? "
                        "ORDER BY coalesce(end_at, archived_at) DESC, major", (current,))
    mine = {r["major"]: r for r in await db._q(
        "SELECT major, place, points, passes, stages FROM archive_rating WHERE user_id=?", (uid,))}
    # 1.5.1: the viewer's medal of each archived Major (frozen with the archive), for the card.
    try:
        medals = {m["major"]: m for m in await db.medal_past(uid, current)}
    except Exception:
        medals = {}
    majors = []
    totals = {"majors": 0, "played": 0, "passes": 0, "passes_max": 0, "best_place": None, "champion_hits": 0}
    damaged = 0
    for row in metas:
        try:
            loaded = await load(db, row["major"])
        except Damaged:
            # 1.4.1 (ARC-04): a Major whose stored data is damaged is listed as such, by the columns
            # of its row: no tables, no result of the viewer (none is invented), not in the totals.
            damaged += 1
            majors.append({"key": row["major"], "name": row["name"], "start": row["start_at"], "end": row["end_at"],
                           "damaged": True, "champion": None, "champion_team": None, "complete": False,
                           "players": None, "pass_total": 0, "stage_order": [], "stage_titles": {}, "mine": None})
            continue
        if not loaded:
            continue
        snap, meta = loaded
        item = {"key": meta["major"], "name": meta["name"], "start": meta["start_at"], "end": meta["end_at"],
                "champion": meta["champion"], "champion_team": _team(snap, meta["champion"]),
                "complete": bool(meta["complete"]), "players": meta["players"], "pass_total": pass_total(snap),
                "stage_order": [k for k in STAGE_KEYS if k in snap.stages],
                "stage_titles": {k: snap.stages[k].title for k in snap.stages}, "mine": None,
                "medal": {k: medals[meta["major"]][k] for k in ("level", "done", "design")} if meta["major"] in medals else None}
        own = mine.get(meta["major"])
        if own is not None:
            cells = _cells(own["stages"])
            pick = None
            if cells.get("playoffs") is not None:
                forecast = (await db.get_member_picks(meta["major"], [uid], "playoffs")).get("playoffs", {}).get(uid)
                pick = forecast.get("final") if isinstance(forecast, dict) else None
            item["mine"] = {"place": own["place"], "points": own["points"], "passes": own["passes"],
                            "stages": cells, "champion_pick": pick,
                            "champion_hit": bool(pick and meta["champion"] and pick == meta["champion"])}
            totals["played"] += 1
            totals["passes"] += own["passes"]
            totals["passes_max"] += item["pass_total"]
            if own["place"] and (totals["best_place"] is None or own["place"] < totals["best_place"]):
                totals["best_place"] = own["place"]
            totals["champion_hits"] += 1 if item["mine"]["champion_hit"] else 0
        majors.append(item)
    totals["majors"] = len(majors) - damaged
    snap = ctx.snapshot
    return {"ok": True, "majors": majors, "totals": totals, "damaged": damaged,
            "current": {"key": snap.key, "name": snap.name, "archived": False}}


def _public_stage(stage, picks, threshold, now, late=False, saved_at=None, cell=None, major=None):
    from .state_json import stage_json
    data = stage_json(stage, picks, threshold, now)
    for name in ("public_matches", "upcoming", "match_status", "intake", "steam_lock_at"):
        data.pop(name, None)
    data["teams"] = [_offline(t, major) for t in data.get("teams") or []]
    data["open"] = False
    data["archived"] = True
    data["late"] = late
    data["saved_at"] = saved_at
    data["cell"] = cell
    data["end_at"] = int(max((m.time for m in stage.matches if m.time), default=0)) or None
    return data


GROUPS_SHOWN = 20                 # the groups a Major page lists (by title)


async def _groups_of(ctx, uid: int, only: str | None = None) -> list[dict[str, Any]]:
    """The viewer's groups, by title. Release v1.0 (BUG-66): ``only`` looks up the one group a
    request names among all of them; the Major page lists the first ``GROUPS_SHOWN``, but a group
    asked for directly was looked up in that cut list, so the 21st group of a player (a player may
    be in up to 100 card-connected groups) was out of reach even by its own link."""
    from .service import confirmed_member
    groups = []
    for cid in await ctx.db.get_user_chat_ids(uid):
        if only is not None and str(cid) != only:
            continue
        chat = await ctx.db.get_chat(cid)
        if chat and chat["active"] and cid < 0 and await confirmed_member(ctx, cid, uid):
            groups.append({"chat_id": str(cid), "title": chat.get("title") or "Беседа", "inline_context": False})
    for g in await ctx.db.inline_groups_for(uid):
        if g.get("consent") and (only is None or g["chat_id"] == only):
            groups.append({"chat_id": g["chat_id"], "title": g["title"], "inline_context": True})
    groups.sort(key=lambda g: g["title"].casefold())
    return groups if only is not None else groups[:GROUPS_SHOWN]


async def _members(ctx, group: dict[str, Any], uid: int, players) -> tuple[set[int], set[int]] | None:
    """Current members of one group (and the score-only ones), as for the live rating.
    ``players``: everyone with a result in that Major (``_players``)."""
    if group["inline_context"]:
        rows = await ctx.db.inline_group_members(group["chat_id"])
        ids = {r["user_id"] for r in rows}
        if uid not in ids:
            return None
        return ids, {r["user_id"] for r in rows if not r["share_picks"]}
    from .service import chat_participants
    cid = int(group["chat_id"])
    # Players of that Major plus the members the bot knows in the chat: someone who
    # skipped that Major is listed after the table with a dash (Архив.pdf, p. 3).
    known = await ctx.db.get_chat_member_times(cid)
    return (await chat_participants(ctx, cid, _Candidates(players, known), exclude={uid})) | {uid}, set()


def _ranked(rows: dict[int, Any], ids: set[int]) -> list[tuple[int, int | None]]:
    scored = sorted((u for u in ids if u in rows), key=lambda u: (-rows[u]["points"], -rows[u]["passes"], u))
    out, previous, place = [], object(), 0
    for i, u in enumerate(scored, 1):
        value = (rows[u]["points"], rows[u]["passes"])
        if value != previous:
            place, previous = i, value
        out.append((u, place))
    return out


async def _archive_rows(db, key: str, ids: set[int]) -> dict[int, Any]:
    out: dict[int, Any] = {}
    ids_list = sorted(ids)
    for i in range(0, len(ids_list), 500):
        chunk = ids_list[i:i+500]
        marks = ",".join("?" for _ in chunk)
        for r in await db._q(f"SELECT user_id, place, points, passes, stages FROM archive_rating "
                             f"WHERE major=? AND user_id IN ({marks})", [key, *chunk]):
            out[r["user_id"]] = r
    return out


async def major_view(ctx, uid: int, key: str) -> dict[str, Any] | None:
    """GET /api/archive/{major}: the viewer's result, the tournament results, the
    viewer's forecasts with marks and the viewer's groups. Read-only."""
    if key == ctx.cfg.key:
        return None
    loaded = await load(ctx.db, key)
    if not loaded:
        return None
    snap, meta = loaded
    db = ctx.db
    now = time.time()
    own = (await db._q("SELECT place, points, passes, stages FROM archive_rating WHERE major=? AND user_id=?", (key, uid)))
    own = own[0] if own else None
    cells = _cells(own["stages"]) if own else {}
    competitive = await db.get_member_picks(key, [uid])
    local = await db.get_user_picks(key, uid)
    late = await db.get_late_picks(key, uid)
    times = await db.get_member_pick_times(key, [uid])
    stages = []
    for skey in [k for k in STAGE_KEYS if k in snap.stages]:
        stage = snap.stages[skey]
        picks = (competitive.get(skey) or {}).get(uid)
        is_late = False
        if picks is None and local.get(skey) is not None and skey in late:
            picks, is_late = local[skey], True      # late-only forecast: shown, never counted
        stages.append(_public_stage(stage, picks, meta["threshold"], now, is_late,
                                    (times.get(skey) or {}).get(uid) if not is_late else None, cells.get(skey), key))
    total = meta["players"]
    shared = None
    if own and own["place"]:
        shared = (await db._q("SELECT count(*) FROM archive_rating WHERE major=? AND place=?", (key, own["place"])))[0][0]
    mine = None
    if own:
        pick = ((competitive.get("playoffs") or {}).get(uid) or {}).get("final")
        mine = {"place": own["place"], "points": own["points"], "passes": own["passes"], "stages": cells,
                "shared": shared, "below": (total - (own["place"] + shared - 1)) if own["place"] else None,
                "champion_pick": pick, "champion_hit": bool(pick and pick == meta["champion"])}
    groups = []
    players = await _players(db, key, meta)
    for group in await _groups_of(ctx, uid):
        found = await _members(ctx, group, uid, players)
        if not found:
            continue
        ids, private = found
        rows = await _archive_rows(db, key, ids)
        ranked = _ranked(rows, ids)
        if not ranked:
            continue
        winners = [u for u, place in ranked if place == 1]
        users = await db.get_users(winners[:1])
        # Release v1.0 (BUG-65): membership is asked again after the reads, as on the group's own
        # page (UI-01): a viewer who left meanwhile does not get the group, its winner's name and
        # points; a member who left is not counted any more.
        still = await _still_members(ctx, group, uid, ids, private)
        if still is None:
            continue
        if still[0] != ids:
            ids = still[0]
            rows = {u: r for u, r in rows.items() if u in ids}
            ranked = _ranked(rows, ids)
            if not ranked:
                continue
            winners = [u for u, place in ranked if place == 1]
            if winners[0] not in users:
                users = await db.get_users(winners[:1])
        from .group_view import display_name
        place = next((p for u, p in ranked if u == uid), None)
        groups.append({**group, "place": place, "of": len(ranked), "winner": display_name(users.get(winners[0])),
                       "winner_points": rows[winners[0]]["points"], "winner_me": uid in winners,
                       "winners": len(winners)})
    return {"ok": True, "major": {"key": key, "name": meta["name"], "start": meta["start_at"], "end": meta["end_at"],
                                  "champion": meta["champion"], "champion_team": _team(snap, meta["champion"]),
                                  "complete": bool(meta["complete"]), "players": total, "threshold": meta["threshold"],
                                  "rules_version": meta["rules_version"], "pass_total": pass_total(snap),
                                  "archived_at": meta["archived_at"]},
            "mine": mine, "stages": stages, "groups": groups, "medal": await _medal_of(db, uid, key, ctx.cfg.key)}


async def _medal_of(db, uid: int, key: str, current: str) -> dict[str, Any] | None:
    """1.5.1: the viewer's medal of this archived Major (level, done tasks, design), or None."""
    try:
        return next(({k: m[k] for k in ("level", "done", "design")} for m in await db.medal_past(uid, current)
                     if m["major"] == key), None)
    except Exception:
        return None


async def _group_table(ctx, uid: int, key: str, chat: str):
    if key == ctx.cfg.key:
        return None
    loaded = await load(ctx.db, key)
    if not loaded:
        return None
    snap, meta = loaded
    group = next(iter(await _groups_of(ctx, uid, only=chat)), None)       # Release v1.0 (BUG-66)
    if group is None:
        return None
    players = await _players(ctx.db, key, meta)
    found = await _members(ctx, group, uid, players)
    if not found:
        return None
    ids, private = found
    from .group_view import player_keys
    scope = ("ig:" if group["inline_context"] else "chat:") + group["chat_id"]
    keys = player_keys(ids, scope, getattr(ctx.db, "player_secret", None))
    return snap, meta, group, ids, private, keys


async def _still_members(ctx, group: dict[str, Any], uid: int, ids: set[int], private: set[int]):
    """1.4.1 (UI-01): who may see a group's archived results is asked again after the reads,
    as the live rating of a card-connected group does (``inline_groups.rating``). Returns the
    members that are still there and the score-only ones by the latest consent, or None when
    the viewer is no longer a member (fail closed). Someone who joined meanwhile is in the
    next answer. A bot chat: the viewer's membership, from the stored evidence.

    Release v1.0 (BUG-132): in a bot chat the other members are asked again too, by the evidence
    the bot stores (no Telegram call: everyone listed had fresh evidence when the reads began, and
    a leave the bot sees meanwhile is recorded as such). Only the viewer was asked, so the archived
    forecasts of a member who left during the reads were still given out on his card."""
    if group["inline_context"]:
        rows = await ctx.db.inline_group_members(group["chat_id"])
        now = {r["user_id"] for r in rows}
        if uid not in now:
            return None
        return ids & now, {r["user_id"] for r in rows if not r["share_picks"]}
    from .service import chat_participants, confirmed_member
    cid = int(group["chat_id"])
    if not await confirmed_member(ctx, cid, uid):
        return None
    stayed = await chat_participants(ctx, cid, ids - {uid}, discover=False)
    return (ids & stayed) | {uid}, private


async def group_view(ctx, uid: int, key: str, chat: str) -> dict[str, Any] | None:
    """GET /api/archive/{major}/groups/{chat}: the group's table at the end of the
    Major for its current members (labelled so on the screen). Players without a
    forecast for that Major follow with a dash."""
    found = await _group_table(ctx, uid, key, chat)
    if not found:
        return None
    snap, meta, group, ids, private, keys = found
    rows = await _archive_rows(ctx.db, key, ids)
    users = await ctx.db.get_users(ids)
    # 1.4.1 (UI-01): the table is made of the members as they are after the reads: a viewer
    # who left meanwhile gets a refusal, a member who left is not listed, a member who stopped
    # sharing forecasts has no link to them.
    still = await _still_members(ctx, group, uid, ids, private)
    if still is None:
        return None
    ids, private = still
    rows = {u: r for u, r in rows.items() if u in ids}
    from .group_view import display_name
    from .inline_groups import public_name
    name = public_name if group["inline_context"] else display_name
    out = []
    for u, place in _ranked(rows, ids):
        r = rows[u]
        out.append({"key": keys[u], "name": name(users.get(u, {})), "me": u == uid, "place": place,
                    "points": r["points"], "passes": r["passes"], "stages": _cells(r["stages"]),
                    "picks": u == uid or u not in private})
    out += [{"key": keys[u], "name": name(users.get(u, {})), "me": u == uid, "place": None, "points": None,
             "passes": None, "stages": {}, "picks": False}
            for u in sorted(ids - set(rows), key=lambda u: (name(users.get(u, {})).casefold(), keys[u]))]
    return {"ok": True, "major": {"key": key, "name": meta["name"]}, "group": {**group, "members": len(ids)},
            "rows": out, "pass_total": pass_total(snap), "threshold": meta["threshold"],
            "stage_order": [k for k in STAGE_KEYS if k in snap.stages],
            "stage_titles": {k: snap.stages[k].title for k in snap.stages}}


async def group_player(ctx, uid: int, key: str, chat: str, player: str) -> dict[str, Any] | None:
    """One member's archived forecasts with marks, under the group rules: a
    score-only member of a card-connected group never exposes picks."""
    found = await _group_table(ctx, uid, key, chat)
    if not found:
        return None
    snap, meta, group, ids, private, keys = found
    target = next((u for u, k in keys.items() if k == player), None)
    if target is None:
        return None
    rows = await _archive_rows(ctx.db, key, {target})
    users = await ctx.db.get_users([target])
    from .group_view import display_name, picks_open
    from .inline_groups import public_name
    name = (public_name if group["inline_context"] else display_name)(users.get(target, {}))
    r = rows.get(target)
    head = {"key": player, "name": name, "me": target == uid, "points": r["points"] if r else None,
            "passes": r["passes"] if r else None}
    if target != uid and target in private:
        return {"ok": True, "player": head, "stages": [], "visible": False, "group": group}
    cells = _cells(r["stages"]) if r else {}
    competitive = await ctx.db.get_member_picks(key, [target])
    now = time.time()
    stages = []
    for skey in [k for k in STAGE_KEYS if k in snap.stages]:
        stage = snap.stages[skey]
        picks = (competitive.get(skey) or {}).get(target)
        if picks is not None and target != uid and not picks_open(stage, ctx.settings.show_picks_before_lock):
            picks = None
        stages.append(_public_stage(stage, picks, meta["threshold"], now, cell=cells.get(skey), major=key))
    if group["inline_context"]:
        # 1.4.0 fix 5: membership and forecast-sharing consent are checked again after the
        # reads, as the live card-connected rating does; a change meanwhile fails closed.
        shares = {m["user_id"]: bool(m["share_picks"]) for m in await ctx.db.inline_group_members(group["chat_id"])}
        if uid not in shares or target not in shares:
            return None
        if target != uid and not shares[target]:
            return {"ok": True, "player": head, "stages": [], "visible": False, "group": group}
    else:
        still = await _still_members(ctx, group, uid, ids, private)
        if still is None:
            return None          # 1.4.1 (UI-01): the viewer left the bot chat during the reads
        if target not in still[0]:
            return None          # Release v1.0 (BUG-132): so did the member whose card this is
    return {"ok": True, "player": head, "stages": stages, "visible": True, "group": group,
            "major": {"key": key, "name": meta["name"]}}
