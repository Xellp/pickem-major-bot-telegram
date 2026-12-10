"""Правила Pick'em: проверка пиков и подсчёт угаданного.

Швейцарская стадия (как в CS2): 2 команды на 3-0, 6 на проход (3-1/3-2),
2 на 0-3. Категории не пересекаются: команда из «3-0», вышедшая с 3-1,
не засчитывается. Для зачёта нужно 5 верных из 10.

Плей-офф: вся сетка заранее — 4 победителя ЧФ, 2 финалиста, чемпион.
Испытания как в игре: 2+ верных ЧФ, 1+ верный ПФ, верный финал.
"""
from __future__ import annotations

from typing import Any, Iterable

from .config import SWISS_STAGES, THRESHOLD_DEFAULT, THRESHOLD_MAX, THRESHOLD_MIN
from .major import FINISHED, LIVE, MajorSnapshot, StageData, match_name

CAT_30 = "3-0"
CAT_ADV = "adv"
CAT_03 = "0-3"
SWISS_CATS = (CAT_30, CAT_ADV, CAT_03)
SWISS_SLOTS = {CAT_30: 2, CAT_ADV: 6, CAT_03: 2}
SWISS_TOTAL = sum(SWISS_SLOTS.values())
CAT_TITLES = {CAT_30: "3-0", CAT_ADV: "Проход", CAT_03: "0-3"}
CAT_EMOJI = {CAT_30: "🔥", CAT_ADV: "✅", CAT_03: "💀"}
PLAYOFF_TOTAL = 7

# v1.4.0: version of the rules below, stored with every archived Major (bot/archive.py).
# Raise it whenever evaluate()/leaderboard() would score the same forecast differently;
# archived places and points are frozen numbers and are never recomputed.
RULES_VERSION = "pickem-1"
RULES_TEXT = ("Swiss: 2 на 3–0, 6 на проход, 2 на 0–3, зачёт от порога из 10; "
              "плей-офф: 4 победителя 1/4, 2 финалиста, чемпион, зачёты 2 из 4, 1 из 2 и чемпион")

CORRECT = "correct"
WRONG = "wrong"
PENDING = "pending"
MARK = {CORRECT: "✅", WRONG: "❌", PENDING: "⏳"}


class PickError(ValueError):
    """Ошибка в присланных пиках (сообщение показывается пользователю)."""


class PickConflict(PickError):
    """Optimistic revision mismatch; no write committed."""


# --------------------------------------------------------------- validate
def validate_swiss(raw: Any, teams: list[str]) -> dict[str, list[str]]:
    if not isinstance(raw, dict):
        raise PickError("Неверный формат пиков")
    used: set[str] = set()
    result: dict[str, list[str]] = {}
    for cat in SWISS_CATS:
        need = SWISS_SLOTS[cat]
        values = raw.get(cat)
        if not isinstance(values, list) or len(values) != need:
            raise PickError(f"Выберите {need} команд(ы) в категории «{CAT_TITLES[cat]}»")
        chosen: list[str] = []
        for value in values:
            # Release v1.0 (BUG-59): the team of the stage with this name, else the only one whose
            # name differs in letter case, spaces or punctuation only (major.match_name). Before, a
            # name was reduced to its letters and digits and the last such team won: a pick of
            # «Team-A» was saved as «Team A» when both played the stage.
            team = match_name(str(value), teams)
            if not team:
                raise PickError(f"Команда «{value}» не играет на этой стадии")
            if team in used:
                raise PickError(f"Команда «{team}» выбрана дважды")
            used.add(team)
            chosen.append(team)
        result[cat] = chosen
    return result


def validate_playoffs(raw: Any, bracket: list[list[str]]) -> dict[str, Any]:
    if len(bracket) != 4:
        raise PickError("Сетка плей-офф ещё не определена")
    if not isinstance(raw, dict):
        raise PickError("Неверный формат пиков")
    names = [t for pair in bracket for t in pair]

    def pick(value: Any) -> str:
        team = match_name(str(value), names) if value else None       # Release v1.0 (BUG-59)
        if not team:
            raise PickError(f"Команда «{value}» не играет в плей-офф")
        return team

    qf_raw, sf_raw, final_raw = raw.get("qf"), raw.get("sf"), raw.get("final")
    if not isinstance(qf_raw, list) or len(qf_raw) != 4:
        raise PickError("Выберите победителей всех четырёх четвертьфиналов")
    if not isinstance(sf_raw, list) or len(sf_raw) != 2:
        raise PickError("Выберите победителей обоих полуфиналов")
    if not final_raw:
        raise PickError("Выберите чемпиона")
    qf = [pick(v) for v in qf_raw]
    for i, team in enumerate(qf):
        if team not in bracket[i]:
            raise PickError(f"Четвертьфинал {i + 1}: выберите одну из команд этого матча")
    sf = [pick(v) for v in sf_raw]
    if sf[0] not in qf[0:2]:
        raise PickError("Полуфинал 1: победитель должен быть из ЧФ 1 или ЧФ 2")
    if sf[1] not in qf[2:4]:
        raise PickError("Полуфинал 2: победитель должен быть из ЧФ 3 или ЧФ 4")
    final = pick(final_raw)
    if final not in sf:
        raise PickError("Чемпион должен быть одним из финалистов")
    return {"qf": qf, "sf": sf, "final": final}


def validate(stage: StageData, raw: Any) -> dict[str, Any]:
    if stage.kind == "playoffs":
        return validate_playoffs(raw, stage.bracket)
    return validate_swiss(raw, stage.team_names())


def picks_complete(stage: StageData, picks: dict[str, Any] | None) -> bool:
    if not picks:
        return False
    try:
        validate(stage, picks)
    except PickError:
        return False
    return True


# --------------------------------------------------------------- evaluate
def swiss_pick_status(cat: str, wins: int, losses: int) -> str:
    if cat == CAT_30:
        if losses > 0:
            return WRONG
        return CORRECT if wins >= 3 else PENDING
    if cat == CAT_03:
        if wins > 0:
            return WRONG
        return CORRECT if losses >= 3 else PENDING
    # проход: только 3-1 или 3-2
    if losses >= 3:
        return WRONG
    if wins >= 3:
        return CORRECT if losses >= 1 else WRONG
    return PENDING


def pass_threshold(value: Any) -> int:
    """Release v1.0 (BUG-90): the pass threshold in force, a whole number from 1 to 10. A value
    from outside (an older major.json, a stored setting) that is not one counts as 5: with 0 a
    stage was passed without a single correct forecast."""
    return value if type(value) is int and THRESHOLD_MIN <= value <= THRESHOLD_MAX else THRESHOLD_DEFAULT


def evaluate_swiss(picks: dict[str, list[str]], records: dict[str, list[int]], threshold: int = 5) -> dict[str, Any]:
    threshold = pass_threshold(threshold)
    items: dict[str, str] = {}
    by_cat: dict[str, list[list[str]]] = {}
    unresolved: list[str] = []
    correct = wrong = pending = 0
    for cat in SWISS_CATS:
        rows = []
        for team in picks.get(cat, []):
            # Release v1.0 (BUG-47): a forecast saved as «NAVI» keeps its point when the stage now
            # spells the team «NaVi» (major.match_name: the same name up to letter case, spaces or
            # punctuation, when one team of the stage has it). Before, it was «unresolved», 0–0.
            found = match_name(team, records)
            if found is None and isinstance(team, str):
                unresolved.append(team)
            w, l = records[found] if found is not None else [0, 0]
            status = swiss_pick_status(cat, w, l)
            items[team] = status
            rows.append([team, status])
            if status == CORRECT:
                correct += 1
            elif status == WRONG:
                wrong += 1
            else:
                pending += 1
        by_cat[cat] = rows
    return {
        "unresolved": sorted(set(unresolved)),
        "items": items,
        "by_cat": by_cat,
        "correct": correct,
        "wrong": wrong,
        "pending": pending,
        "total": SWISS_TOTAL,
        "threshold": threshold,
        "passed": correct >= threshold,
        "pass_progress": min(correct, threshold),
        "pass_remaining": max(0, threshold - correct),
        "failed": correct + pending < threshold,
    }


def evaluate_playoffs(picks: dict[str, Any], po: dict[str, Any]) -> dict[str, Any]:
    qf_winners = set(po.get("qf_winners") or [])
    finalists = set(po.get("finalists") or [])
    eliminated = set(po.get("eliminated") or [])
    champion = po.get("final")
    known = qf_winners | finalists | eliminated | ({champion} if champion else set())

    def name(team: Any) -> Any:
        # Release v1.0 (BUG-47): a pick saved in another letter case or spelling of the team
        found = match_name(team, known)
        return found if found is not None else team

    def status(team: str, winners: set[str]) -> str:
        team = name(team)
        if team in winners:
            return CORRECT
        return WRONG if team in eliminated else PENDING

    qf = [status(t, qf_winners) for t in picks.get("qf", [])]
    sf = [status(t, finalists) for t in picks.get("sf", [])]
    final_pick = name(picks.get("final"))
    if champion:
        final = CORRECT if final_pick == champion else WRONG
    else:
        final = WRONG if final_pick in eliminated else PENDING
    score = {"qf": qf.count(CORRECT), "sf": sf.count(CORRECT), "final": 1 if final == CORRECT else 0}
    score["total"] = score["qf"] + score["sf"] + score["final"]
    challenges = {"qf": score["qf"] >= 2, "sf": score["sf"] >= 1, "final": score["final"] == 1}
    statuses = qf + sf + [final]
    return {
        "qf": qf,
        "sf": sf,
        "final": final,
        "score": score,
        "challenges": challenges,
        "challenges_done": sum(1 for v in challenges.values() if v),
        "correct": score["total"],
        "wrong": statuses.count(WRONG),
        "pending": statuses.count(PENDING),
        "total": PLAYOFF_TOTAL,
        "passed": all(challenges.values()),
        "failed": False,
    }


def evaluate(stage: StageData, picks: dict[str, Any], threshold: int = 5) -> dict[str, Any] | None:
    """Оценка пиков. None — если стадия ещё не началась (оценивать нечего)."""
    if stage.status not in (LIVE, FINISHED):
        return None
    if stage.kind == "playoffs":
        return evaluate_playoffs(picks, stage.po)
    return evaluate_swiss(picks, stage.records, threshold)


# ------------------------------------------------------------ leaderboard
def leaderboard(snapshot: MajorSnapshot, all_picks: dict[str, dict[int, dict[str, Any]]],
                user_ids: Iterable[int] | None = None, threshold: int = 5) -> list[dict[str, Any]]:
    """Таблица: очки = число верных пиков за все стадии.

    Зачёты: стадии с 5+ верными + выполненные испытания плей-офф (макс. 6).
    """
    if user_ids is None:
        ids: set[int] = set()
        for stage_picks in all_picks.values():
            ids.update(stage_picks)
    else:
        ids = set(user_ids)
    rows: list[dict[str, Any]] = []
    for uid in ids:
        per_stage: dict[str, Any] = {}
        points = passes = 0
        has_any = False
        for key, stage in snapshot.stages.items():
            picks = all_picks.get(key, {}).get(uid)
            if not picks:
                per_stage[key] = None
                continue
            has_any = True
            result = evaluate(stage, picks, threshold)
            if result is None:
                per_stage[key] = {"correct": None}
                continue
            per_stage[key] = result
            points += result["correct"]
            if key in SWISS_STAGES:
                passes += 1 if result["passed"] else 0
            else:
                passes += result["challenges_done"]
        if has_any:
            rows.append({"user_id": uid, "points": points, "passes": passes, "stages": per_stage})
    rows.sort(key=lambda r: (-r["points"], -r["passes"], r["user_id"]))
    return rows


def popularity(stage: StageData, stage_picks: dict[int, dict[str, Any]]) -> dict[str, dict[str, list[int]]]:
    """Кто какую команду выбрал: team -> category -> [user_id]."""
    names = stage.team_names()
    result: dict[str, dict[str, list[int]]] = {t: {} for t in names}

    def name(team: Any) -> Any:
        # Release v1.0 (BUG-47): a pick saved in another spelling counts for the stage's team
        found = match_name(team, names)
        return found if found is not None else team

    for uid, picks in stage_picks.items():
        if stage.kind == "playoffs":
            for cat in ("qf", "sf"):
                for team in picks.get(cat, []):
                    result.setdefault(name(team), {}).setdefault(cat, []).append(uid)
            if picks.get("final"):
                result.setdefault(name(picks["final"]), {}).setdefault("final", []).append(uid)
        else:
            for cat in SWISS_CATS:
                for team in picks.get(cat, []):
                    result.setdefault(name(team), {}).setdefault(cat, []).append(uid)
    return result
