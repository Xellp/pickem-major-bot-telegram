"""Генерирует демо-данные для Mini App (tests/fixtures/demo/*.json, dev harness only) настоящим расчётным кодом.

    python scripts/make_demo.py
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from bot.config import MajorConfig  # noqa: E402
from bot.hltv import EventPage, MatchInfo, TeamInfo  # noqa: E402
from bot.major import EventBundle, build_snapshot  # noqa: E402
from bot.state_json import build_state, group_json  # noqa: E402
from helpers import as_results_page_order, simulate_swiss, slugify  # noqa: E402

T0 = 1_764_000_000
S1 = ["HEROIC", "Imperial", "9z", "Lynn Vision", "Liquid", "FaZe", "100 Thieves", "Eternal Fire",
      "GamerLegion", "FlyQuest", "TYLOO", "Wildcard", "NRG", "paiN", "Astralis", "M80"]
S2_INVITED = ["PARIVISION", "FUT", "B8", "fnatic", "3DMAX", "Natus Vincere", "The MongolZ", "MIBR"]
S3_INVITED = ["Vitality", "MOUZ", "Spirit", "FURIA", "Falcons", "Aurora", "G2", "Legacy"]
CFG = MajorConfig(key="demo", name="PGL Major Singapore 2026 (демо)")
USER = {"id": 1, "first_name": "Демо"}


def page(eid: int, slug: str, teams: list[str]) -> EventPage:
    return EventPage(id=eid, name=slug, slug=slug, start=T0,
                     teams=[TeamInfo(name=t, id=100 + i, slug=slugify(t)) for i, t in enumerate(teams)])


def round1(teams: list[str], start_id: int, ts: float) -> list[MatchInfo]:
    return [MatchInfo(id=start_id + i, team1=teams[2 * i], team2=teams[2 * i + 1], time=ts + (i // 2) * 3600)
            for i in range(8)]


def scenario(name: str) -> dict:
    # Stage 1 — всегда завершён
    m1, rec1 = simulate_swiss(S1, start_id=1000, start_ts=T0)
    adv1 = [t for t in S1 if rec1[t][0] == 3]
    bundles = {1: EventBundle(1, page(1, "demo-stage-1", S1), as_results_page_order(copy.deepcopy(m1)))}
    s2 = S2_INVITED + adv1
    t2 = T0 + 400_000
    m2, rec2 = simulate_swiss(s2, start_id=2000, start_ts=t2)
    adv2 = [t for t in s2 if rec2[t][0] == 3]
    s3 = S3_INVITED + adv2
    t3 = T0 + 800_000
    m3, rec3 = simulate_swiss(s3, start_id=3000, start_ts=t3)
    adv3 = [t for t in s3 if rec3[t][0] == 3]
    tpo = T0 + 1_200_000
    qf = [(adv3[0], adv3[7]), (adv3[3], adv3[4]), (adv3[1], adv3[6]), (adv3[2], adv3[5])]

    picks: dict[str, dict] = {
        "stage1": {"3-0": [S1[0], S1[3]], "adv": [S1[1], S1[2], S1[4], S1[5], S1[6], S1[9]],
                   "0-3": [S1[15], S1[14]]},
    }
    if name == "default":
        now = t2 - 3 * 3600
        bundles[2] = EventBundle(2, page(2, "demo-stage-2", S2_INVITED), [], round1(s2, 5000, t2))
        bundles[3] = EventBundle(3, page(3, "demo", S3_INVITED))
    elif name == "live":
        now = t3 + 20 * 3600 + 600
        bundles[2] = EventBundle(2, page(2, "demo-stage-2", S2_INVITED), as_results_page_order(copy.deepcopy(m2)))
        bundles[3] = EventBundle(3, page(3, "demo", S3_INVITED), as_results_page_order(copy.deepcopy(m3[:20])),
                                 [MatchInfo(id=3900, team1=m3[20].team1, team2=m3[20].team2, time=now - 300,
                                            live=True)])
        picks["stage2"] = {"3-0": [s2[0], s2[2]], "adv": [s2[1], s2[3], s2[4], s2[5], s2[8], s2[9]],
                           "0-3": [s2[15], s2[13]]}
        picks["stage3"] = {"3-0": [s3[0], s3[1]], "adv": [s3[2], s3[3], s3[4], s3[5], s3[8], s3[10]],
                           "0-3": [s3[15], s3[12]]}
    else:
        bundles[2] = EventBundle(2, page(2, "demo-stage-2", S2_INVITED), as_results_page_order(copy.deepcopy(m2)))
        results = copy.deepcopy(m3)
        upcoming = []
        for i, (a, b) in enumerate(qf):
            info = MatchInfo(id=4000 + i, team1=a, team2=b, time=tpo + i * 4 * 3600)
            if name == "final":
                info.winner, info.finished, info.score1, info.score2 = a, True, 2, 1
                results.append(info)
            else:
                upcoming.append(info)
        if name == "final":
            sf = [(qf[0][0], qf[1][0]), (qf[2][0], qf[3][0])]
            for i, (a, b) in enumerate(sf):
                results.append(MatchInfo(id=4010 + i, team1=a, team2=b, time=tpo + 86400 + i * 3600,
                                         winner=a, finished=True, score1=2, score2=0))
            results.append(MatchInfo(id=4020, team1=sf[0][0], team2=sf[1][0], time=tpo + 2 * 86400,
                                     winner=sf[1][0], finished=True, score1=1, score2=3))
            now = tpo + 3 * 86400
            picks["playoffs"] = {"qf": [qf[0][0], qf[1][1], qf[2][0], qf[3][0]], "sf": [qf[0][0], qf[2][0]],
                                 "final": qf[0][0]}
        else:
            now = tpo - 5 * 3600
        bundles[3] = EventBundle(3, page(3, "demo", S3_INVITED), as_results_page_order(results), upcoming)
        picks["stage2"] = {"3-0": [s2[0], s2[2]], "adv": [s2[1], s2[3], s2[4], s2[5], s2[8], s2[9]],
                           "0-3": [s2[15], s2[13]]}
        picks["stage3"] = {"3-0": [s3[0], s3[1]], "adv": [s3[2], s3[3], s3[4], s3[5], s3[8], s3[10]],
                           "0-3": [s3[15], s3[12]]}
    snap = build_snapshot(CFG, {"stage1": 1, "stage2": 2, "playoffs": 3}, bundles, now=now)
    steam = {"enabled": True, "linked": False, "help_url": "https://help.steampowered.com/ru/wizard/HelpWithGameIssue/?appid=730&issueid=128",
             "event": "PGL Singapore 2026"}
    if name in ("live", "final"):
        steam.update({"linked": True, "steamid": "76561198000000001", "persona": "Демо-игрок", "autosync": True,
                      "code_hint": "AB12-•••••-FG56", "report": {"time": now, "stages": {
                          "stage1": {"status": "pulled", "text": "Взято из игры"},
                          "stage2": {"status": "synced", "text": "✅ совпадает с игрой"},
                          "stage3": {"status": "synced", "text": "✅ совпадает с игрой"},
                          "playoffs": {"status": "not_open" if name == "live" else "synced",
                                       "text": "— стадия ещё не открыта" if name == "live" else "✅ совпадает с игрой"}}}})
    # беседа: ещё трое участников с другими пиками
    others = {2: "Иван Петров", 3: "Маша", 4: "@petya"}
    all_picks: dict[str, dict[int, dict]] = {k: {1: v} for k, v in picks.items()}
    for uid in others:
        for key, mine in picks.items():
            if key == "playoffs":
                alt = {"qf": [p_[1] if uid % 2 else p_[0] for p_ in [(q[0], q[1]) for q in qf]], "sf": [], "final": None}
                alt["sf"] = [alt["qf"][0], alt["qf"][2 + uid % 2]]
                alt["final"] = alt["sf"][uid % 2]
            else:
                teams = [t for c in ("3-0", "adv", "0-3") for t in mine[c]]
                shift = teams[uid:] + teams[:uid]
                alt = {"3-0": shift[:2], "adv": shift[2:8], "0-3": shift[8:10]}
            all_picks.setdefault(key, {})[uid] = alt
    users = {1: {"first_name": "Демо"}, **{u: ({"username": n[1:]} if n.startswith("@") else {"first_name": n})
                                          for u, n in others.items()}}
    group = None
    if name in ("live", "final"):
        group = group_json(snap, {"chat_id": -100123, "title": "CS2 с пацанами"}, 1, {1, 2, 3, 4}, all_picks, users,
                           5, True)
    return build_state(snap, picks, USER, 5, "Europe/Moscow", now=now, steam=steam, group=group)


def main() -> None:
    # v1.3.1: fixtures live outside the production static root (never served).
    out = ROOT / "tests" / "fixtures" / "demo"
    for name, file in (("default", "demo.json"), ("live", "demo-live.json"),
                       ("playoffs", "demo-playoffs.json"), ("final", "demo-final.json")):
        state = scenario(name)
        (out / file).write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        print(file, "current:", state["current"], [(s["key"], s["status"]) for s in state["stages"]])


if __name__ == "__main__":
    main()
