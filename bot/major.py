"""Расчёт состояния мажора: три швейцарские стадии и плей-офф.

На вход — распарсенные страницы HLTV (EventBundle) и major.json,
на выход — MajorSnapshot: команды, рекорды, статусы стадий, сетка плей-офф.
Этот модуль не ходит в сеть, поэтому его легко тестировать.
"""
from __future__ import annotations

import copy
import logging
import re
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

from .config import STAGE_KEYS, STAGE_TITLES, MajorConfig, exact_name, parse_datetime
from .hltv import EventPage, MatchInfo, is_tbd, score_contradicts

log = logging.getLogger(__name__)

SWISS_TEAMS = 16
SWISS_TOTAL_MATCHES = 33  # 8 + 8 + 8 + 6 + 3
PLAYOFF_TEAMS = 8

UPCOMING = "upcoming"   # команды ещё не известны
OPEN = "open"           # приём пиков
LIVE = "live"           # стадия идёт, пики закрыты
FINISHED = "finished"   # стадия завершена

# Ручная блокировка из админ-команд
OVERRIDE_LOCKED = "locked"
OVERRIDE_OPEN = "open"

# live-флаг из HLTV учитываем, только если матч уже должен был начаться
LIVE_TOLERANCE = 600


def norm(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def match_name(name: Any, names: Iterable[str]) -> str | None:
    """Release v1.0 (BUG-47, BUG-59): the name in `names` that means `name`: the same text, else
    the only name that differs from it in letter case, spaces or Unicode form only, else the only
    name with the same letters and digits (``norm``). None when there is none, or more than one:
    a forecast saved as «NAVI» still counts when the roster says «NaVi», while two teams whose names
    differ only in a dash («Team-A», «Team A») are never mixed up."""
    if not isinstance(name, str):
        return None
    names = names if isinstance(names, (dict, set, frozenset)) else list(names)
    if name in names:
        return name
    for key_of in (exact_name, norm):
        key = key_of(name)
        if not key:
            continue
        hits = [n for n in names if key_of(n) == key]
        if hits:
            return hits[0] if len(hits) == 1 else None
    return None


# Release v1.0 (BUG-29, BUG-33, BUG-35, BUG-139, BUG-141): live data passes the rules the archive
# checks. A stage whose new data break them stays on its previous data, and the reason is one of
# the snapshot's errors (/status «Ошибки», admin panel «Ошибки snapshot»), starting with this text.
PROBLEM = "Данные не приняты · "
_LOGGED: dict[str, frozenset] = {}


def is_problem(text: Any) -> bool:
    return isinstance(text, str) and text.startswith(PROBLEM)


def event_url(event: Any) -> str | None:
    """Release v1.0 (BUG-10): the HLTV page of a stage's event (``MajorSnapshot.events[key]``): the
    link of a match that has no HLTV page of its own yet (one only the second source knows, or an
    owner's result). Built from the event's HLTV number and slug only, as state_json.match_url
    builds a match's link; None when either is unknown."""
    if not isinstance(event, dict):
        return None
    eid, slug = event.get("id"), event.get("slug")
    if type(eid) is int and 0 < eid < 2 ** 53 and isinstance(slug, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", slug):
        return f"https://www.hltv.org/events/{eid}/{slug}"
    return None


# Release v1.0 (BUG-27): a finished stage was never asked for again, so a score or a winner the
# source corrected after the match never reached the bot. It is checked again for a day after the
# start of its last played match, at most every half hour (Updater._needs_fetch with HLTV only,
# MatchDataCoordinator.refresh with the second source, where a changed result is a conflict
# for the owner to confirm in major.json «verified_corrections», as before).
CORRECTION_WINDOW = 86400
CORRECTION_PERIOD = 1800


def correcting(stages: list["StageData"], now: float) -> bool:
    """Whether the given finished stages are still checked for corrections (no match times: no)."""
    last = max((m.time for stage in stages for m in stage.matches if m.time), default=0)
    return bool(last) and now < last + CORRECTION_WINDOW


# ------------------------------------------------------------------ models
@dataclass
class Team:
    name: str
    id: int | None = None
    slug: str | None = None
    logo: str | None = None


@dataclass
class Match:
    id: int
    team1: str
    team2: str
    time: float | None = None
    winner: str | None = None
    score: str | None = None
    live: bool = False
    confirmed_live: bool = False
    slug: str | None = None  # source-only HLTV match slug

    @property
    def finished(self) -> bool:
        return self.winner is not None

    @property
    def loser(self) -> str | None:
        if self.winner is None:
            return None
        return self.team2 if self.winner == self.team1 else self.team1


@dataclass
class StageData:
    key: str
    kind: str  # "swiss" | "playoffs"
    title: str
    status: str = UPCOMING
    teams: list[Team] = field(default_factory=list)
    matches: list[Match] = field(default_factory=list)    # сыгранные (по времени)
    upcoming: list[Match] = field(default_factory=list)   # предстоящие / live
    records: dict[str, list[int]] = field(default_factory=dict)  # name -> [W, L]
    lock_at: float | None = None
    lock_src: str = "none"
    steam_lock_at: float | None = None
    event_id: int | None = None
    note: str | None = None
    bracket: list[list[str]] = field(default_factory=list)  # плей-офф: пары ЧФ
    po: dict[str, Any] = field(default_factory=dict)        # плей-офф: результаты
    # v1.3.1: local intake mode (auto|locked|open). Separate from sporting status.
    intake: str = "auto"

    # --------------------------------------------------------------- helpers
    def team_names(self) -> list[str]:
        return [t.name for t in self.teams]

    def team(self, name: str) -> Team | None:
        # Release v1.0 (BUG-59): the same name first; a similar spelling only when one team has it.
        found = match_name(name, self.team_names())
        return next((t for t in self.teams if t.name == found), None) if found is not None else None

    def record(self, name: str) -> list[int]:
        if name in self.records:
            return self.records[name]
        # Release v1.0 (BUG-47): a name saved in another letter case or spelling finds its record.
        found = match_name(name, self.records)
        return self.records[found] if found is not None else [0, 0]

    def advanced(self) -> list[str]:
        return [t for t in self.team_names() if self.record(t)[0] >= 3]

    def eliminated(self) -> list[str]:
        return [t for t in self.team_names() if self.record(t)[1] >= 3]

    def with_record(self, w: int, l: int) -> list[str]:
        return [t for t in self.team_names() if self.record(t) == [w, l]]

    def is_open(self, now: float | None = None) -> bool:
        """Official/automatic window minus a manual LOCK (Steam, reminders, sharing).

        1.5.1 (FA-01): a playoff on a bracket only guessed from the schedule is not open in «Авто»
        (no «Приём открыт», reminders or Steam pushes) until the bracket is official; the owner's
        manual OPEN opens it."""
        from .intake import bracket_confirmed
        now = time.time() if now is None else now
        return (self.intake != OVERRIDE_LOCKED and self.status == OPEN and (self.lock_at is None or now < self.lock_at)
                and (self.intake == OVERRIDE_OPEN or bracket_confirmed(self)))

    def accepting(self, now: float | None = None) -> bool:
        """Whether the local bot accepts picks now (includes manual OPEN)."""
        from .intake import accepting
        return accepting(self, now)

    def is_late(self, now: float | None = None) -> bool:
        from .intake import late
        return late(self, now)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        # Keep nested Match dictionaries readable by v1.0.7. Optional links
        # live at stage level where the old reader ignores unknown keys.
        links = {}
        for key in ("matches", "upcoming"):
            for row in data[key]:
                slug = row.pop("slug", None)
                if slug:
                    links[str(row["id"])] = slug
        if links:
            data["match_links"] = links
        data["po"] = {k: v for k, v in (self.po or {}).items() if k != "rounds"}
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StageData":
        data = dict(data)
        data["teams"] = [Team(**t) for t in data.get("teams") or []]
        data["matches"] = [Match(**m) for m in data.get("matches") or []]
        data["upcoming"] = [Match(**m) for m in data.get("upcoming") or []]
        links = data.get("match_links") or {}
        for match in data["matches"] + data["upcoming"]:
            match.slug = links.get(str(match.id)) if isinstance(links, dict) else None
        fields = cls.__dataclass_fields__
        return cls(**{k: v for k, v in data.items() if k in fields})


@dataclass
class MajorSnapshot:
    key: str
    name: str
    updated_at: float = 0.0
    stages: dict[str, StageData] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    events: dict[str, dict[str, Any]] = field(default_factory=dict)
    snapshot_revision: int = 0

    @classmethod
    def empty(cls, cfg: MajorConfig) -> "MajorSnapshot":
        snap = cls(key=cfg.key, name=cfg.name)
        for key in STAGE_KEYS:
            kind = "playoffs" if key == "playoffs" else "swiss"
            snap.stages[key] = StageData(key=key, kind=kind, title=STAGE_TITLES[key])
        return snap

    def stage(self, key: str) -> StageData | None:
        return self.stages.get(key)

    def current_stage_key(self) -> str:
        order = [k for k in STAGE_KEYS if k in self.stages]
        for status in (OPEN, LIVE):
            for k in order:
                if self.stages[k].status == status:
                    return k
        finished = [k for k in order if self.stages[k].status == FINISHED]
        if finished:
            return finished[-1]
        return order[0] if order else "stage1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "updated_at": self.updated_at,
            "snapshot_revision": self.snapshot_revision,
            "stages": {k: v.to_dict() for k, v in self.stages.items()},
            "errors": list(self.errors),
            "events": dict(self.events),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MajorSnapshot":
        return cls(
            key=data.get("key", ""),
            name=data.get("name", ""),
            updated_at=float(data.get("updated_at") or 0),
            snapshot_revision=int(data.get("snapshot_revision") or 0),
            stages={k: StageData.from_dict(v) for k, v in (data.get("stages") or {}).items()},
            errors=list(data.get("errors") or []),
            events=dict(data.get("events") or {}),
        )


@dataclass
class EventBundle:
    """Всё, что удалось получить с HLTV по одному событию."""

    event_id: int
    page: EventPage | None = None
    results: list[MatchInfo] = field(default_factory=list)
    upcoming: list[MatchInfo] = field(default_factory=list)
    fetched_at: float = 0.0


# --------------------------------------------------------------- resolving
class TeamResolver:
    """Сопоставляет названия команд с HLTV с каноническими названиями стадии.

    Release v1.0 (BUG-59): a name means a team of the stage when it is that team's name (or its
    HLTV slug, or a spelling the same HLTV team had on another page), else when it differs from
    the spellings of exactly one team in letter case, spaces or punctuation only. Before, every
    name was reduced to its letters and digits and the first team won: «Team A» found «Team-A»."""

    def __init__(self, teams: Iterable[Team], aliases: dict[str, Iterable[str]] | None = None):
        self._names: dict[str, str] = {}
        self._loose: dict[Any, dict[str, set[str]]] = {exact_name: {}, norm: {}}
        for t in teams:
            self.add(t)
        for canonical, spellings in (aliases or {}).items():
            for text in spellings:
                self._spelling(text, canonical)

    def _spelling(self, text: str | None, canonical: str) -> None:
        if not text:
            return
        self._names.setdefault(text, canonical)
        for key_of, index in self._loose.items():
            key = key_of(text)
            if key:
                index.setdefault(key, set()).add(canonical)

    def add(self, team: Team) -> None:
        self._spelling(team.name, team.name)
        self._spelling(team.slug, team.name)

    def _unique(self, key_of: Any, key: str) -> str | None:
        found = self._loose[key_of].get(key) or set()
        return next(iter(found)) if len(found) == 1 else None

    def resolve(self, name: str | None) -> str | None:
        if is_tbd(name):
            return None
        if name in self._names:
            return self._names[name]
        for key_of in (exact_name, norm):
            key = key_of(name)
            if key and self._loose[key_of].get(key):
                return self._unique(key_of, key)
        return None

    def from_slug(self, match_slug: str | None, event_slug: str | None = None) -> tuple[str, str] | None:
        """Команды из адреса матча: 'vitality-vs-mouz-pgl-major-...'."""
        if not match_slug:
            return None
        s = match_slug.lower()
        if event_slug and s.endswith("-" + event_slug.lower()):
            s = s[: -len(event_slug) - 1]
        parts = s.split("-vs-")
        if len(parts) < 2:
            return None
        for i in range(1, len(parts)):
            left = "-vs-".join(parts[:i])
            right = "-vs-".join(parts[i:])
            first = self._unique(norm, norm(left))
            if not first:
                continue
            tokens = right.split("-")
            for j in range(len(tokens), 0, -1):
                second = self._unique(norm, norm("-".join(tokens[:j])))
                if second and second != first:
                    return first, second
        return None


def resolve_match(info: MatchInfo, resolver: TeamResolver, event_slug: str | None = None) -> Match | None:
    t1 = resolver.resolve(info.team1)
    t2 = resolver.resolve(info.team2)
    if not t1 or not t2 or t1 == t2:
        pair = resolver.from_slug(info.slug, event_slug)
        if not pair:
            return None
        t1, t2 = pair
    winner = None
    if info.finished:
        if info.winner:
            resolved = resolver.resolve(info.winner)
            if resolved in (t1, t2):
                winner = resolved
            elif norm(info.winner) == norm(info.team1):
                winner = t1
            elif norm(info.winner) == norm(info.team2):
                winner = t2
        if winner is None and info.score1 is not None and info.score2 is not None and info.score1 != info.score2:
            winner = t1 if info.score1 > info.score2 else t2
        # 1.5.1 (FA-05): a winner the score contradicts is no result (the updater keeps the last one
        # that agreed with its score; ``result_conflict``).
        if winner is None or score_contradicts(winner == t1, info.score1, info.score2):
            return None
    score = None
    if info.score1 is not None and info.score2 is not None:
        score = f"{info.score1}:{info.score2}"
    return Match(id=info.id, team1=t1, team2=t2, time=info.time, winner=winner, score=score, live=info.live, confirmed_live=info.live, slug=info.slug)


def chrono(matches: list[MatchInfo]) -> list[MatchInfo]:
    """Сортировка сыгранных матчей по времени (страница результатов — новые сверху)."""
    if matches and all(m.time for m in matches):
        return sorted(matches, key=lambda m: (m.time or 0.0, -m.order))
    return sorted(matches, key=lambda m: -m.order)


def parse_manual_results(items: Any, resolver: TeamResolver, base_id: int) -> list[Match]:
    """Ручные результаты из major.json: "Vitality > MOUZ" (победитель слева)."""
    result: list[Match] = []
    if not isinstance(items, list):          # Release v1.0 (BUG-140): «results»: 5 broke every build
        if items:
            log.warning("Ручные результаты не списком: %r", items)
        return result
    for i, item in enumerate(items):
        winner_raw = loser_raw = None
        if isinstance(item, str) and ">" in item:
            winner_raw, loser_raw = (x.strip() for x in item.split(">", 1))
        elif isinstance(item, dict):
            winner_raw, loser_raw = item.get("winner"), item.get("loser")
        winner = resolver.resolve(winner_raw)
        loser = resolver.resolve(loser_raw)
        if not winner or not loser or winner == loser:
            log.warning("Ручной результат не распознан: %r", item)
            continue
        result.append(Match(id=-(base_id + i + 1), team1=winner, team2=loser, winner=winner))
    return result


# ------------------------------------------------------------------- swiss
def swiss_conflict(teams: Iterable[str], ordered: Iterable[Any]) -> tuple[int, str] | None:
    """1.4.1: the Swiss rule, match by match, shared by the live check of a data source
    (match_data.valid_swiss) and the archive (archive._swiss_order). In the given order every
    match is played by two teams of the stage that have the same record, and neither of them
    has advanced (three wins) or left (three losses). Returns None, or the position of the first
    match that breaks the rule and why: «team» (a team from elsewhere, the same team twice or a
    winner who did not play), «finished» (a team already had three wins or three losses),
    «records» (the two records differ)."""
    records = {t: [0, 0] for t in teams}
    for i, m in enumerate(ordered):
        if m.team1 not in records or m.team2 not in records or m.team1 == m.team2 or m.winner not in (m.team1, m.team2):
            return i, "team"
        a, b = records[m.team1], records[m.team2]
        if max(a) >= 3 or max(b) >= 3:
            return i, "finished"
        if a != b:
            return i, "records"
        records[m.winner][0] += 1
        records[m.team2 if m.winner == m.team1 else m.team1][1] += 1
    return None


def manual_gaps(played: Iterable[Match], manual: Iterable[Match]) -> list[Match]:
    """Release v1.0 (BUG-138): the owner's results from major.json fill only meetings the source
    does not have (docs/STABILITY_1.4.1.md). A pair the source played is not counted a second time:
    before, «A > B» in major.json and the same match from HLTV gave A 2–0 and B 0–2 after one
    match. The n-th result of a pair is used only when the source has fewer than n of its
    meetings; a winner the source says otherwise is the source's."""
    have = Counter(frozenset((m.team1, m.team2)) for m in played if m.finished)
    out: list[Match] = []
    for m in manual:
        pair = frozenset((m.team1, m.team2))
        if have[pair]:
            have[pair] -= 1
            continue
        out.append(m)
    return out


@dataclass
class SwissWalk:
    records: dict[str, list[int]]
    swiss: list[Match]
    rest: list[Match]
    conflict: tuple[Match, str] | None = None


SWISS_WALK_LIMIT = 20000


class _WalkLimit(Exception):
    pass


def swiss_walk(teams: Iterable[str], ordered: Iterable[Match], extra: Iterable[Match] = (),
               combined: bool = False) -> SwissWalk:
    """Release v1.0 (BUG-33): the Swiss table of a stage under the rule of ``swiss_conflict`` (the
    rule of match_data.valid_swiss and of the archive): every counted match is played by two teams
    of the stage with the same record, neither of them with three wins or three losses. The
    source's matches keep their order (by time); the owner's results from major.json have no time
    and are placed where the rule allows them. ``conflict`` is the first match no order fits, with
    the reason («records», «finished»); then the table is not the stage's.

    A match of two teams that both have three wins is a playoff match of an event shared by
    Stage 3 and the playoff (``combined``): it goes to ``rest``, as before. Before, the table
    counted any match while both teams were in play, also one between 1–0 and 0–0."""
    teams, ordered, extra = list(teams), list(ordered), list(extra)
    rec = {t: [0, 0] for t in teams}

    def kind(m: Match) -> str:
        if m.team1 not in rec or m.team2 not in rec or m.team1 == m.team2 or m.winner not in (m.team1, m.team2):
            return "rest"
        a, b = rec[m.team1], rec[m.team2]
        if max(a) >= 3 or max(b) >= 3:
            return "rest" if combined and a[0] >= 3 and b[0] >= 3 else "finished"
        return "swiss" if a == b else "records"

    def play(m: Match, step: int) -> None:
        rec[m.winner][0] += step                                      # type: ignore[index]
        rec[m.team2 if m.winner == m.team1 else m.team1][1] += step

    def plain(rows: list[Match]) -> SwissWalk:
        swiss: list[Match] = []
        rest: list[Match] = []
        for m in rows:
            k = kind(m)
            if k == "swiss":
                play(m, 1)
                swiss.append(m)
            elif k == "rest":
                rest.append(m)
            else:
                return SwissWalk(rec, swiss, rest, (m, k))
        return SwissWalk(rec, swiss, rest)

    if not extra:
        return plain(ordered)
    placed = [False] * len(extra)
    path: list[tuple[str, Match]] = []
    dead: set[tuple[int, tuple[bool, ...]]] = set()
    steps = [0]

    def search(i: int) -> bool:
        state = (i, tuple(placed))
        if state in dead:
            return False
        if i == len(ordered) and all(placed):
            return True
        steps[0] += 1
        if steps[0] > SWISS_WALK_LIMIT:
            raise _WalkLimit()
        if i < len(ordered):
            m = ordered[i]
            k = kind(m)
            if k in ("swiss", "rest"):
                if k == "swiss":
                    play(m, 1)
                path.append((k, m))
                if search(i + 1):
                    return True
                path.pop()
                if k == "swiss":
                    play(m, -1)
        for j, m in enumerate(extra):
            if placed[j]:
                continue
            k = kind(m)
            if k not in ("swiss", "rest"):
                continue
            placed[j] = True
            if k == "swiss":
                play(m, 1)
            path.append((k, m))
            if search(i):
                return True
            path.pop()
            if k == "swiss":
                play(m, -1)
            placed[j] = False
        dead.add(state)
        return False

    try:
        found = search(0)
    except _WalkLimit:
        found = False
    if found:
        return SwissWalk(rec, [m for k, m in path if k == "swiss"], [m for k, m in path if k == "rest"])
    for team in rec:
        rec[team] = [0, 0]
    return plain(ordered + extra)


def compute_swiss(teams: list[str], finished: list[Match]) -> tuple[dict[str, list[int]], list[Match], list[Match]]:
    """Считает рекорды швейцарки. Матчи должны идти по времени.

    Возвращает (рекорды, матчи швейцарки, остальные матчи). "Остальные" —
    матчи после выхода/вылета команды (это плей-офф, если Stage 3 и
    плей-офф лежат в одном событии HLTV).

    Release v1.0 (BUG-33): a match of two teams with different records, or after one of them
    advanced or left, is not counted (``swiss_walk`` names it; the snapshot builder then keeps
    the stage on its previous data). Matches of teams from elsewhere are the «rest», as before.
    """
    rec = {t: [0, 0] for t in teams}
    swiss: list[Match] = []
    rest: list[Match] = []
    for m in finished:
        if not m.winner or m.team1 not in rec or m.team2 not in rec:
            rest.append(m)
            continue
        a, b = rec[m.team1], rec[m.team2]
        if max(a) < 3 and max(b) < 3:
            if a != b:
                continue
            rec[m.winner][0] += 1
            rec[m.loser][1] += 1  # type: ignore[index]
            swiss.append(m)
        else:
            rest.append(m)
    return rec, swiss, rest


def walk_problem(m: Match, reason: str) -> str:
    """The owner's words for the first match of a stage that no order of the Swiss rule fits."""
    if reason == "records":
        return f"к матчу {m.team1} – {m.team2} у команд разный счёт побед и поражений"
    return f"матч {m.team1} – {m.team2} стоит после того, как одна из команд уже прошла или выбыла"


def compute_lock(manual: float | None, times: list[float], prev: StageData | None,
                 fallback: float | None) -> tuple[float | None, str]:
    if manual:
        return manual, "manual"
    candidates = [t for t in times if t]
    lock = min(candidates) if candidates else None
    if prev is not None and prev.lock_src == "matches" and prev.lock_at:
        lock = min(lock, prev.lock_at) if lock else prev.lock_at
    if lock:
        return lock, "matches"
    if fallback:
        return fallback, "event"
    return None, "none"


# ---------------------------------------------------------------- playoffs
# 1.5.1 (FA-01, FA-02): where the bracket of the playoff comes from. «manual» = the owner's
# (major.json playoffs.bracket), «steam» = the game's (Pick'em Valve); both are official. «source» =
# pairs the bot only guessed from the schedule of HLTV or PandaScore: their order (the halves) may
# not be the tournament's, so «Авто» does not take forecasts on it (intake.bracket_confirmed).
BRACKET_CONFIRMED = ("manual", "steam")


def semifinal_halves(bracket: list[list[str]], semis: list[tuple[str, str]]) -> list[list[str]]:
    """1.5.1 (FA-02): the halves of a guessed bracket from the first semifinal that is known (played
    or scheduled): the two pairs whose winners meet there are pairs 1–2. Before, the order of the
    quarterfinals in the schedule was taken for the halves, and the first semifinal of other halves
    stopped the playoff («полуфинал … не совпадает с сеткой»)."""
    slot = {t: i for i, pair in enumerate(bracket) for t in pair}
    for a, b in semis:
        i, j = slot.get(a), slot.get(b)
        if i is None or j is None or i == j:
            continue
        if {i, j} in ({0, 1}, {2, 3}):
            return bracket
        half = sorted((i, j))
        rest = [k for k in range(len(bracket)) if k not in half]
        first, second = sorted([half, rest])
        return [list(bracket[k]) for k in first + second]
    return bracket


def compute_playoffs(teams: list[str], finished: list[Match], upcoming: list[Match],
                     manual_bracket: list[list[str]] | None = None,
                     prev_bracket: list[list[str]] | None = None,
                     hint_bracket: list[list[str]] | None = None,
                     prev_src: str | None = None) -> dict[str, Any]:
    tset = set(teams)
    wins = {t: 0 for t in teams}
    losses = {t: 0 for t in teams}
    rounds: list[list[Match]] = [[], [], []]
    # Release v1.0 (BUG-138): a match that does not fit yet (its teams' earlier match is an owner's
    # result from major.json, which has no time and comes last) is tried again once another one
    # counted. Before, such a semifinal was dropped for good.
    waiting = list(finished)
    progress = True
    while waiting and progress:
        progress = False
        later: list[Match] = []
        for m in waiting:
            a, b = m.team1, m.team2
            if a not in tset or b not in tset or not m.winner:
                continue
            if losses[a] or losses[b]:
                continue  # матч за 3-е место и т.п.
            r = wins[a]
            if wins[b] != r or r > 2:
                later.append(m)
                continue
            rounds[r].append(m)
            wins[m.winner] += 1
            losses[m.loser] += 1  # type: ignore[index]
            progress = True
        waiting = later

    finished_pairs = {frozenset((m.team1, m.team2)) for m in rounds[0]}
    candidates = list(rounds[0])
    for u in upcoming:
        if u.team1 in tset and u.team2 in tset and frozenset((u.team1, u.team2)) not in finished_pairs:
            if wins[u.team1] == wins[u.team2] == 0 and losses[u.team1] == losses[u.team2] == 0:
                candidates.append(u)
    candidates.sort(key=lambda m: (m.time or float("inf"), m.id))
    pairs: list[list[str]] = []
    used: set[str] = set()
    for m in candidates:
        if m.team1 in used or m.team2 in used:
            continue
        pairs.append([m.team1, m.team2])
        used.update((m.team1, m.team2))

    bracket: list[list[str]] = []
    src: str | None = None
    if manual_bracket:
        flat = [t for p in manual_bracket for t in p]
        if len(manual_bracket) == 4 and all(len(p) == 2 for p in manual_bracket) and len(set(flat)) == 8:
            bracket = [list(p) for p in manual_bracket]
            src = "manual"
        else:
            log.warning("Ручная сетка плей-офф некорректна: %r", manual_bracket)
    if not bracket and hint_bracket:
        # сетка из Pick'em Steam — в том же порядке, что и в игре
        flat = [t for p in hint_bracket for t in p]
        if len(hint_bracket) == 4 and len(set(flat)) == 8 and set(flat) <= tset:
            bracket = [list(p) for p in hint_bracket]
            src = "steam"
    if not bracket and len(pairs) == 4:
        if prev_bracket and {frozenset(p) for p in prev_bracket} == {frozenset(p) for p in pairs}:
            bracket = [list(p) for p in prev_bracket]
            # 1.5.1: the order kept from before stays official only if it was (an older snapshot
            # does not say where its bracket came from: then it is a guess)
            src = prev_src if prev_src in BRACKET_CONFIRMED else "source"
        else:
            bracket = pairs
            src = "source"
    if src == "source":
        # 1.5.1 (FA-02): a semifinal played or scheduled between the winners of two pairs puts those
        # pairs into one half. Rounds do not depend on the bracket, so they are known here.
        winners = {t for t in teams if wins[t] == 1 and not losses[t]}
        semis = [(m.team1, m.team2) for m in rounds[1]]
        semis += [(u.team1, u.team2) for u in sorted(upcoming, key=lambda m: (m.time or float("inf"), m.id))
                  if u.team1 in winners and u.team2 in winners]
        bracket = semifinal_halves(bracket, semis)

    def winner_of(pair: list[str], ms: list[Match]) -> str | None:
        want = set(pair)
        for m in ms:
            if {m.team1, m.team2} == want:
                return m.winner
        return None

    qf = [winner_of(p, rounds[0]) for p in bracket] if bracket else []
    sf: list[str | None] = [None, None]
    sf_pairs: list[list[str | None]] = [[None, None], [None, None]]
    conflict: str | None = None
    if len(qf) == 4:
        # Release v1.0 (BUG-29): the matches follow the bracket the forecasts were made on, the rule
        # of the archive (ARC-03): each quarterfinal is a pair of the bracket, the semifinals are the
        # winners of pairs 1–2 and 3–4, the final is the two semifinal winners. Before, a semifinal
        # counted for the slot of any of its teams, so A–E and C–G after A–B, C–D | E–F, G–H gave
        # a champion out of semifinals the bracket does not have.
        seeded = [frozenset(p) for p in bracket]
        stray = next((m for m in rounds[0] if frozenset((m.team1, m.team2)) not in seeded), None)
        if stray is not None:
            conflict = f"четвертьфинал {stray.team1} – {stray.team2} не из сетки"
        sf_pairs = [[qf[0], qf[1]], [qf[2], qf[3]]]
        for m in rounds[1]:
            slot = next((i for i in range(2) if None not in sf_pairs[i]
                         and frozenset(sf_pairs[i]) == frozenset((m.team1, m.team2))), None)
            if slot is None or sf[slot] is not None:
                conflict = conflict or (f"полуфинал {m.team1} – {m.team2} не совпадает с сеткой: "
                                        "в полуфиналах играют победители пар 1–2 и 3–4")
                continue
            sf[slot] = m.winner
        for m in rounds[2]:
            if None in sf or frozenset((m.team1, m.team2)) != frozenset(sf):
                conflict = conflict or f"финал {m.team1} – {m.team2} не между победителями полуфиналов"
    champion = rounds[2][0].winner if rounds[2] else None
    times = [m.time for m in candidates if m.time]
    return {
        "bracket": bracket,
        "bracket_src": src,
        "qf": qf,
        "sf": sf,
        "sf_pairs": sf_pairs,
        "final": champion,
        "qf_winners": [m.winner for m in rounds[0]],
        "finalists": [m.winner for m in rounds[1]],
        "eliminated": [t for t in teams if losses[t] > 0],
        "played": sum(len(r) for r in rounds),
        "started": bool(rounds[0]),
        "first_time": min(times) if times else None,
        "rounds": rounds,
        "conflict": conflict,
    }


# ----------------------------------------------------------------- builder
class _Builder:
    def __init__(self, cfg: MajorConfig, bundles: dict[int, EventBundle], prev: MajorSnapshot | None,
                 overrides: dict[str, str], now: float, hint_bracket: list[list[str]] | None = None,
                 directory: Any = None):
        self.cfg = cfg
        self.hint_bracket = hint_bracket
        self.bundles = bundles
        self.prev = prev if prev is not None and prev.key == cfg.key else None
        self.overrides = overrides
        self.now = now
        self.directory = directory          # 1.4.0 fix 7: hltv.TeamDirectory (or None)
        # Release v1.0 (BUG-59): every spelling a page or a match list gave a team -> that team's
        # record (one object per team). Before, the registry was keyed by the letters and digits of
        # a name, so «Team-A» and «Team A», two HLTV teams, shared one record and one of them showed
        # the other's HLTV number and logo. Spellings that differ in letter case or spaces only are
        # one team, as before; spellings that differ in punctuation are one team unless their HLTV
        # numbers differ.
        self.registry: dict[str, Team] = {}
        self.problems: list[str] = []       # Release v1.0: why data of a stage were not accepted
        self.kept: set[str] = set()         # stages left on their previous data
        self.dropped: set[str] = set()      # stages whose HLTV event is another stage's (BUG-141)
        for bundle in bundles.values():
            if bundle.page:
                for t in bundle.page.teams:
                    self._note(t.name, t.id, t.slug, t.logo)
            for mi in bundle.results + bundle.upcoming:
                for name, logo in ((mi.team1, mi.logo1), (mi.team2, mi.logo2)):
                    if is_tbd(name):
                        continue
                    self._note(name, None, None, logo)

    def _loose(self, name: str, keys: tuple = (exact_name, norm)) -> Team | None:
        """The one team with a known spelling that differs from `name` in case and spaces only,
        else in punctuation only; None when there is none or more than one."""
        for key_of in keys:
            key = key_of(name)
            if not key:
                continue
            found = {id(t): t for text, t in self.registry.items() if key_of(text) == key}
            if found:
                return next(iter(found.values())) if len(found) == 1 else None
        return None

    def known(self, name: str) -> Team | None:
        return self.registry.get(name) or self._loose(name)

    def _note(self, name: str, team_id: int | None, slug: str | None, logo: str | None) -> None:
        team = self.registry.get(name) or self._loose(name, (exact_name,))
        if team is None:
            team = self._loose(name, (norm,))
            if team is not None and team_id and team.id and team.id != team_id:
                team = None                 # another HLTV team, its name differs in punctuation only
        if team is None:
            team = Team(name, team_id, slug, logo)
        elif team_id and team.id is None:
            # 1.4.0 fix 7: a team first met in a match list (no HLTV number) takes the number
            # an event page gives it; before, the first entry won and the number was lost.
            team.id, team.slug, team.logo = team_id, slug, logo or team.logo
        elif logo and not team.logo and (team_id is None or team.id in (None, team_id)):
            team.logo = logo
        self.registry.setdefault(name, team)

    def team(self, name: str) -> Team:
        known = self.known(name)
        team = Team(name=name) if known is None else Team(name=name, id=known.id, slug=known.slug, logo=known.logo)
        return fill_team(team, self.directory)

    def prev_stage(self, key: str) -> StageData | None:
        return self.prev.stages.get(key) if self.prev else None

    @staticmethod
    def page_names(bundle: EventBundle | None) -> list[str]:
        if bundle is None or bundle.page is None:
            return []
        return [t.name for t in bundle.page.teams]

    @staticmethod
    def names_from_matches(bundle: EventBundle | None) -> list[str]:
        if bundle is None:
            return []
        names: list[str] = []
        seen: set[str] = set()
        for mi in bundle.results + bundle.upcoming:
            for name in (mi.team1, mi.team2):
                # Release v1.0 (BUG-59): one team per name up to letter case and spaces; «Team-A»
                # and «Team A» are two teams (before, both were one by their letters and digits).
                if not is_tbd(name) and exact_name(name) not in seen:
                    seen.add(exact_name(name))
                    names.append(name)
        return names

    # ---------------------------------------------------------------- rules
    def _manual(self, key: str) -> dict[str, Any]:
        """Release v1.0 (BUG-140): the owner's data of a stage from major.json in the types the
        build reads. config.MajorConfig.from_dict refuses a field of another type at the start;
        this keeps a configuration made otherwise (a test, an older loader) from breaking every
        build with TypeError, as «teams»: 16 or «results»: 5 did."""
        raw = self.cfg.manual.get(key) if isinstance(self.cfg.manual, dict) else None
        if not isinstance(raw, dict):
            return {"teams": [], "results": [], "bracket": [], "lock_at": None}
        teams, bracket = raw.get("teams"), raw.get("bracket")
        for field_name, value in (("teams", teams), ("results", raw.get("results")), ("bracket", bracket)):
            if value not in (None, "", []) and not isinstance(value, list):
                log.warning("major.json: manual.%s.%s не списком, поле не используется", key, field_name)
        return {
            "teams": [str(x).strip() for x in teams if str(x).strip()] if isinstance(teams, list) else [],
            "results": raw.get("results") if isinstance(raw.get("results"), list) else [],
            "bracket": [list(p) for p in bracket if isinstance(p, (list, tuple))] if isinstance(bracket, list) else [],
            "lock_at": raw.get("lock_at"),
        }

    def problem(self, key: str, reason: str) -> None:
        text = f"{PROBLEM}{STAGE_TITLES.get(key, key)}: {reason}"
        if text not in self.problems:
            self.problems.append(text)

    def keep(self, key: str, stage: StageData, reason: str | None) -> StageData:
        """Release v1.0 (BUG-29, BUG-33, BUG-35, BUG-139): new data of a stage that break the rules
        the archive checks are not accepted. The stage stays as the bot showed it before (a deadline
        that has passed still closes it), or waits for data when the bot had none; `reason` becomes
        one of the snapshot's errors, which the owner sees in /status and in the admin panel."""
        if reason:
            self.problem(key, reason)
        self.kept.add(key)
        old = self.prev_stage(key)
        if old is not None and old.teams:
            kept = copy.deepcopy(old)
            kept.event_id = stage.event_id
            if kept.status == OPEN and kept.lock_at is not None and self.now >= kept.lock_at:
                kept.status = LIVE
            return kept
        return StageData(key=key, kind=stage.kind, title=stage.title, event_id=stage.event_id,
                         note="Данные о стадии уточняются")

    def _id(self, name: str) -> int | None:
        team = self.known(name)
        return team.id if team is not None else None

    def find(self, name: str, among: dict[str, int | None]) -> str | None:
        """Release v1.0 (BUG-35, BUG-59): the team of `among` (name -> HLTV number) that `name`
        means: the same name up to letter case, spaces and Unicode form, else the only one with the
        same letters and digits whose HLTV number does not differ from the one `name` has."""
        mine = self._id(name)
        for key_of in (exact_name, norm):
            key = key_of(name)
            if not key:
                continue
            hits = [n for n, i in among.items() if key_of(n) == key
                    and (key_of is exact_name or not (mine and i and i != mine))]
            if hits:
                return hits[0] if len(hits) == 1 else None
        return None

    def next_roster(self, key: str, listed: list[str], previous: StageData,
                    earlier: set[str]) -> tuple[list[str], dict[str, list[str]], str | None]:
        """Release v1.0 (BUG-35): the teams of a Swiss stage after a finished one (the rule of the
        archive, archive._flow_problems): every team that advanced plays it, under the name it had
        (another spelling on the page becomes an alias of that name); the list adds the invited
        teams; a team of an earlier stage that did not advance is not one of them. Before, a page
        of 16 names won over the teams that advanced: a page that lost one of them and listed a
        stray team opened the stage without it. Returns the names, the aliases and the reason when
        there are more than 16 teams with the advanced ones."""
        advanced = set(previous.advanced())
        adv = {t.name: t.id for t in previous.teams if t.name in advanced}
        for name in previous.advanced():
            adv.setdefault(name, None)
        out = {n: self._id(n) for n in earlier if n not in adv}
        aliases: dict[str, list[str]] = {}
        invited: list[str] = []
        for name in listed:
            hit = self.find(name, adv)
            if hit is not None:
                if name != hit:
                    aliases.setdefault(hit, []).append(name)
                continue
            if self.find(name, out) is None:
                invited.append(name)
        names = list(adv) + invited
        if len(names) > SWISS_TEAMS:
            extra = ", ".join(invited[SWISS_TEAMS - len(adv):][:3])
            return names, aliases, (f"вместе с {len(adv)} командами, вышедшими из {previous.title}, в списке "
                                    f"{len(names)} команд вместо {SWISS_TEAMS} (лишние: {extra})")
        return names, aliases, None

    def follows(self, names: list[str], previous: StageData, earlier: set[str], size: int) -> str | None:
        """Release v1.0 (BUG-35): the owner's list of teams from major.json for a stage after a
        finished one holds every team that advanced and no team that left (archive._flow_problems)."""
        advanced = previous.advanced()
        mine = {n: self._id(n) for n in names}
        missing = [a for a in advanced if self.find(a, mine) is None]
        if missing:
            return f"в составе из major.json нет команды {missing[0]}, вышедшей из {previous.title}"
        adv = {t.name: t.id for t in previous.teams if t.name in set(advanced)}
        out = {n: self._id(n) for n in earlier if n not in adv}
        gone = [n for n in names if self.find(n, adv) is None and self.find(n, out) is not None]
        if gone:
            return f"в составе из major.json команда {gone[0]}, которая не вышла из {previous.title}"
        if len(names) > size:
            return f"в составе из major.json {len(names)} команд вместо {size}"
        return None

    @staticmethod
    def repeated(names: list[str]) -> str | None:
        """Release v1.0 (BUG-139): the first team listed twice (up to letter case and spaces)."""
        seen: set[str] = set()
        for name in names:
            key = exact_name(name)
            if key in seen:
                return name
            seen.add(key)
        return None

    # ---------------------------------------------------------------- swiss
    def swiss(self, key: str, bundle: EventBundle | None, previous: StageData | None,
              earlier_teams: set[str], combined: bool = False) -> tuple[StageData, list[Match], list[Match]]:
        manual = self._manual(key)
        stage = StageData(key=key, kind="swiss", title=STAGE_TITLES[key],
                          event_id=bundle.event_id if bundle else None)

        aliases: dict[str, list[str]] = {}
        reason: str | None = None
        manual_teams = manual["teams"]
        if manual_teams:
            names = manual_teams
            if previous is not None and previous.status == FINISHED:
                reason = self.follows(names, previous, earlier_teams, SWISS_TEAMS)
        elif previous is not None and previous.status == FINISHED:
            names, aliases, reason = self.next_roster(key, self.page_names(bundle), previous, earlier_teams)
            if len(names) != SWISS_TEAMS or reason:
                # the teams of the stage's matches, when its page lists fewer (or other) teams
                d_names, d_aliases, d_reason = self.next_roster(key, self.names_from_matches(bundle),
                                                                previous, earlier_teams)
                if len(d_names) == SWISS_TEAMS and not d_reason:
                    names, aliases, reason = d_names, d_aliases, None
        else:
            names = self.page_names(bundle)
            if len(names) != SWISS_TEAMS and previous is None:
                derived = self.names_from_matches(bundle)
                if len(derived) == SWISS_TEAMS:
                    names = derived
        twice = self.repeated(names)
        if twice is not None and not reason:
            reason = f"команда {twice} указана в составе дважды"
        if reason:
            return self.keep(key, stage, reason), [], []

        stage.teams = [self.team(n) for n in names]
        resolver = TeamResolver(stage.teams, aliases)
        event_slug = bundle.page.slug if bundle and bundle.page else None

        finished: list[Match] = []
        upcoming: list[Match] = []
        if bundle is not None:
            for info in chrono(bundle.results):
                m = resolve_match(info, resolver, event_slug)
                if m is not None and m.finished:
                    finished.append(m)
            for info in bundle.upcoming:
                m = resolve_match(info, resolver, event_slug)
                if m is not None:
                    upcoming.append(m)
        manual_results = parse_manual_results(manual["results"], resolver, 1000 * (STAGE_KEYS.index(key) + 1))
        # Release v1.0 (BUG-138): an owner's result counts only for a meeting the source lacks.
        extra = manual_gaps(finished, manual_results)

        # Release v1.0 (BUG-33): the table under the Swiss rule of the archive.
        walk = swiss_walk(names, finished, extra, combined)
        if walk.conflict is not None:
            return self.keep(key, stage, walk_problem(*walk.conflict)), [], []
        records, swiss_matches, rest = walk.records, walk.swiss, walk.rest
        stage.records = records
        stage.matches = swiss_matches
        played_ids = {m.id for m in finished}
        active = {t for t in names if max(records[t]) < 3}
        stage.upcoming = sorted(
            [m for m in upcoming if m.team1 in active and m.team2 in active and m.id not in played_ids],
            key=lambda m: (m.time or float("inf"), m.id),
        )

        times = [m.time for m in swiss_matches if m.time] + [m.time for m in stage.upcoming if m.time]
        fallback = bundle.page.start if bundle and bundle.page else None
        stage.lock_at, stage.lock_src = compute_lock(
            parse_datetime(manual["lock_at"]), times, self.prev_stage(key), fallback
        )

        started = bool(swiss_matches) or any(
            m.confirmed_live or (m.live and (m.time is None or m.time <= self.now + LIVE_TOLERANCE)) for m in stage.upcoming
        )
        old_stage=self.prev_stage(stage.key)
        known=[v for v in (stage.lock_at, old_stage.steam_lock_at if old_stage and old_stage.event_id==stage.event_id else None) if v]
        stage.steam_lock_at=min(known) if known else None
        if len(names) != SWISS_TEAMS:
            stage.status = UPCOMING
            stage.note = self._upcoming_note(key, len(names))
        elif all(max(records[t]) >= 3 for t in names):
            stage.status = FINISHED
        elif started or (stage.lock_at is not None and self.now >= stage.lock_at):
            stage.status = LIVE
        else:
            stage.status = OPEN

        leftover_upcoming = [m for m in upcoming if m.id not in played_ids]
        return stage, rest, leftover_upcoming

    @staticmethod
    def _upcoming_note(key: str, known: int) -> str:
        prev_title = {"stage2": "Stage 1", "stage3": "Stage 2"}.get(key)
        count = f" (известно {known}/16)" if 0 < known < SWISS_TEAMS else ""
        if prev_title:
            return f"Участники станут известны после {prev_title}{count}"
        return f"Ждём список участников{count}"

    # ------------------------------------------------------------- playoffs
    def playoffs(self, bundle: EventBundle | None, stage3: StageData, finished: list[Match],
                 upcoming: list[Match], combined: bool, earlier: set[str] | None = None) -> StageData:
        manual = self._manual("playoffs")
        stage = StageData(key="playoffs", kind="playoffs", title=STAGE_TITLES["playoffs"],
                          event_id=bundle.event_id if bundle else None)
        manual_bracket = manual["bracket"] or None
        manual_teams = manual["teams"]

        reason: str | None = None
        if manual_teams:
            names = manual_teams
            if stage3.status == FINISHED:
                reason = self.follows(names, stage3, set(earlier or ()) | set(stage3.team_names()), PLAYOFF_TEAMS)
        elif stage3.status == FINISHED:
            names = stage3.advanced()
        elif manual_bracket:
            names = [str(t) for pair in manual_bracket for t in pair]
        else:
            names = []
        twice = self.repeated(names)
        if twice is not None and not reason:
            reason = f"команда {twice} указана в составе дважды"
        stage.teams = [self.team(n) for n in names]
        resolver = TeamResolver(stage.teams)

        if manual_bracket:
            fixed = []
            for pair in manual_bracket:
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    a, b = resolver.resolve(str(pair[0])), resolver.resolve(str(pair[1]))
                    if a and b:
                        fixed.append([a, b])
            manual_bracket = fixed if len(fixed) == 4 else None

        if not combined and bundle is not None:
            event_slug = bundle.page.slug if bundle.page else None
            finished = [m for m in (resolve_match(i, resolver, event_slug) for i in chrono(bundle.results))
                        if m is not None and m.finished]
            upcoming = [m for m in (resolve_match(i, resolver, event_slug) for i in bundle.upcoming)
                        if m is not None]
        else:
            finished = [m for m in finished if resolver.resolve(m.team1) and resolver.resolve(m.team2)]
            upcoming = [m for m in upcoming if resolver.resolve(m.team1) and resolver.resolve(m.team2)]
        # Release v1.0 (BUG-138): an owner's result counts only for a meeting the source lacks.
        finished = finished + manual_gaps(finished, parse_manual_results(manual["results"], resolver, 9000))

        prev = self.prev_stage("playoffs")
        po = compute_playoffs(names, finished, upcoming, manual_bracket, prev.bracket if prev else None,
                              self.hint_bracket,
                              (prev.po or {}).get("bracket_src") if prev and isinstance(prev.po, dict) else None)
        conflict = po.pop("conflict", None)
        if reason or conflict:
            return self.keep("playoffs", stage, reason or conflict)
        rounds = po.pop("rounds")
        stage.bracket = po.pop("bracket")
        stage.po = po
        stage.matches = [m for r in rounds for m in r]
        bracket_teams = {t for p in stage.bracket for t in p}
        played = {m.id for m in stage.matches}
        stage.upcoming = sorted(
            [m for m in upcoming if m.id not in played and m.team1 in bracket_teams and m.team2 in bracket_teams
             and m.team1 not in po["eliminated"] and m.team2 not in po["eliminated"]],
            key=lambda m: (m.time or float("inf"), m.id),
        )
        stage.records = {t: [0, 0] for t in names}
        for m in stage.matches:
            stage.records[m.winner][0] += 1  # type: ignore[index]
            stage.records[m.loser][1] += 1   # type: ignore[index]

        stage.lock_at, stage.lock_src = compute_lock(
            parse_datetime(manual["lock_at"]), [po["first_time"]] if po["first_time"] else [], prev, None
        )
        old_stage=self.prev_stage(stage.key)
        known=[v for v in (stage.lock_at, old_stage.steam_lock_at if old_stage and old_stage.event_id==stage.event_id else None) if v]
        stage.steam_lock_at=min(known) if known else None
        qf_live = any(m.confirmed_live or (m.live and (m.time is None or m.time <= self.now + LIVE_TOLERANCE)) for m in stage.upcoming)
        if len(stage.bracket) != 4:
            stage.status = UPCOMING
            if stage3.status != FINISHED:
                stage.note = "Сетка появится после окончания Stage 3"
            else:
                stage.note = "Ждём пары четвертьфиналов"
        elif po["final"]:
            stage.status = FINISHED
        elif po["started"] or qf_live or (stage.lock_at is not None and self.now >= stage.lock_at):
            stage.status = LIVE
        else:
            stage.status = OPEN
        return stage

    # ---------------------------------------------------------------- build
    def events(self, ev_map: dict[str, int | None]) -> dict[str, int | None]:
        """The HLTV event of every stage; Stage 3 shares the playoff's when it has none.
        Release v1.0 (BUG-141): one event for two stages (other than Stage 3 and the playoff,
        which HLTV may hold in one event) counted its matches in both. The later stage gets no
        data from it, and the owner sees why."""
        events = {k: ev_map.get(k) for k in STAGE_KEYS}
        if events["stage3"] is None:
            events["stage3"] = events["playoffs"]
        first: dict[int, str] = {}
        for key in STAGE_KEYS:
            eid = events[key]
            if eid is None:
                continue
            owner = first.setdefault(eid, key)
            if owner != key and {owner, key} != {"stage3", "playoffs"}:
                self.problem(key, f"событие HLTV {eid} уже указано для {STAGE_TITLES[owner]}, "
                                  "данные стадии из него не берутся")
                self.dropped.add(key)
                events[key] = None
        return events

    def build(self, ev_map: dict[str, int | None]) -> dict[str, StageData]:
        events = self.events(ev_map)
        e1, e2, e3, epo = (events[k] for k in STAGE_KEYS)
        combined = epo is not None and e3 == epo
        b1 = self.bundles.get(e1) if e1 else None
        b2 = self.bundles.get(e2) if e2 else None
        b3 = self.bundles.get(e3) if e3 else None
        bpo = self.bundles.get(epo) if epo else None

        s1, _, _ = self.swiss("stage1", b1, None, set())
        s2, _, _ = self.swiss("stage2", b2, s1, set(s1.team_names()))
        earlier = set(s1.team_names()) | set(s2.team_names())
        s3, rest, ups = self.swiss("stage3", b3, s2, earlier, combined=combined)
        if combined and "stage3" in self.kept:
            # one event: the playoff's matches come from Stage 3's, which were not accepted
            po = self.keep("playoffs", StageData(key="playoffs", kind="playoffs", title=STAGE_TITLES["playoffs"],
                                                 event_id=bpo.event_id if bpo else None), None)
        else:
            po = self.playoffs(bpo, s3, rest, ups, combined, earlier)
        return {"stage1": s1, "stage2": s2, "stage3": s3, "playoffs": po}


def fill_team(team: Team, directory: Any = None) -> Team:
    """1.4.0 fix 7: a team's missing HLTV number, slug or logo address taken from what HLTV pages
    said about it (hltv.TeamDirectory: every event, results, matches and team page the bot read,
    also from stages it did not accept). By the number when the team has one, else by the name
    when exactly one HLTV number carries it. A number already known is never replaced; an address
    is replaced only when the known one is not an HLTV address the logo store may download."""
    if directory is None:
        return team
    from .team_logos import allowed_url
    if team.id is not None and team.slug and allowed_url(team.logo):
        return team
    found = directory.find(team.name, team.id)
    if found is None:
        return team
    if team.id is None:
        team.id = found.id
    if not team.slug and found.slug:
        team.slug = found.slug
    if not allowed_url(team.logo):
        team.logo = next((url for url in found.logos if allowed_url(url)), team.logo)
    return team


def fill_snapshot(snap: "MajorSnapshot", directory: Any = None) -> "MajorSnapshot":
    """fill_team for every team of every stage, also a stage kept as it was (a finished one)."""
    if directory is not None:
        for stage in snap.stages.values():
            for team in stage.teams:
                fill_team(team, directory)
    return snap


def build_snapshot(cfg: MajorConfig, ev_map: dict[str, int | None], bundles: dict[int, EventBundle],
                   prev: MajorSnapshot | None = None, overrides: dict[str, str] | None = None,
                   now: float | None = None, steam_bracket: list[list[str]] | None = None,
                   directory: Any = None) -> MajorSnapshot:
    """`directory` (1.4.0 fix 7): hltv.TeamDirectory that fills a team's missing HLTV number and
    logo address (fill_team).

    Release v1.0: `errors` of the snapshot are the reasons why data of a stage were not accepted
    (texts starting with PROBLEM); the callers add the errors of the sources to them."""
    now = time.time() if now is None else now
    builder = _Builder(cfg, bundles, prev, overrides or {}, now, steam_bracket, directory)
    snap = MajorSnapshot(key=cfg.key, name=cfg.name, updated_at=now)
    snap.stages = builder.build(ev_map)
    snap.errors = list(builder.problems)
    logged = frozenset(builder.problems)
    if _LOGGED.get(cfg.key) != logged:          # once per change, not at every update
        _LOGGED[cfg.key] = logged
        for text in builder.problems:
            log.warning("%s", text)
    for key, event_id in ev_map.items():
        if not event_id or key in builder.dropped:
            continue
        bundle = bundles.get(event_id)
        name = bundle.page.name if bundle and bundle.page else None
        snap.events[key] = {"id": event_id, "name": name}
        if bundle and bundle.page and bundle.page.slug:
            snap.events[key]["slug"] = bundle.page.slug        # Release v1.0 (BUG-10): see event_url
    from .intake import apply
    apply(snap, overrides)
    return snap
