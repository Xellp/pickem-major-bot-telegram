"""Conservative canonical stage ledger and failover over the existing scorer.

The settings table stores one bounded ledger per major. Only canonical names
are passed to the legacy builder; external IDs cannot become Steam/team IDs.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import time
import unicodedata
from dataclasses import asdict
from typing import Any

from .config import STAGE_KEYS
from .hltv import EventPage, HltvError, HltvBlocked, MatchInfo, TeamInfo, classify_major_events, score_contradicts
from .major import (CORRECTION_PERIOD, EventBundle, MajorSnapshot, build_snapshot, correcting, is_problem,
                    FINISHED, LIVE, OPEN, UPCOMING)
from .network import backoff
from .pandascore import PandaScoreProvider, SourceError, StageFetchResult

log = logging.getLogger(__name__)


def exact(name):
    return " ".join(unicodedata.normalize("NFKC",name or "").casefold().split())


def row_from_match(m):
    score=(None,None)
    if m.score:
        try: score=tuple(map(int,m.score.split(":")))
        except ValueError: pass
    return MatchInfo(m.id,m.team1,m.team2,m.time,m.winner,*score,
                     live=m.confirmed_live,finished=m.finished,slug=m.slug)


def empty_stage():
    return {"teams":{},"matches":{},"aliases":{},"active":None,"last_success":0,
            "changed_at":0,"partial":False,"issues":[],"providers":{},"pending":{},
            "event_id":None,"streak":0,"conflicts":[],"corrections":[]}


def pair(m):
    return frozenset((m.team1,m.team2)) if m.team1 and m.team2 and m.team1!=m.team2 else frozenset()


def fact(m):
    return {"winner":m.winner,"scores":{m.team1:m.score1,m.team2:m.score2} if m.score1 is not None and m.score2 is not None else None}


def score_by_team(m):
    # HLTV BO1 may be round score, PandaScore scores are maps.
    return {m.team1:m.score1,m.team2:m.score2} if m.score1 is not None and m.score2 is not None and max(m.score1,m.score2)<=3 else None


def seed_stage(stage):
    ledger=empty_stage()
    ledger["teams"]={t.name:asdict(t) for t in stage.teams}
    ledger["event_id"]=stage.event_id
    for m in stage.matches+stage.upcoming:
        # Manual entries are independently applied by the builder.
        if m.id<=0: continue
        ledger["matches"][str(m.id)]={"match":row_from_match(m).to_dict(),"ids":{"hltv":m.id},"source":"hltv"}
    if ledger["matches"]:
        ledger["active"]="hltv"
    return ledger


# v1.3.1 operator diagnosis: distinguish root identity/data problems from codes
# that are only consequences of them (one unmapped team can make the whole
# Swiss sequence invalid and previously verified rows "missing").
ROOT_CODES = frozenset({
    "unmapped_team", "unmapped_hltv", "ambiguous_same_source", "ambiguous_match", "crosswalk_collision",
    "team_crosswalk_conflict", "participant_conflict", "result_conflict", "roster_conflict", "team_id_conflict",
    "ambiguous_roster", "invalid_hltv_result", "unresolved_participants", "invalid_explicit_mapping",
    "canonical_collision", "unverified_playoff_role", "canceled", "postponed", "unknown", "stage_capacity",
    "manual_result_overlap", "older_snapshot", "older_live_snapshot"})
DERIVED_CODES = frozenset({
    "invalid_swiss_sequence", "invalid_playoff_sequence", "backup_missing_verified", "missing_previous_rows",
    "primary_missing_verified", "incomplete_scoring_roster", "incomplete_roster", "empty_snapshot"})

RUSSIAN = {
    "unmapped_team": "команда провайдера не сопоставлена с составом (нужен явный ID в major.json)",
    "unmapped_hltv": "команда HLTV не найдена в составе стадии",
    "ambiguous_same_source": "у одного провайдера два ID для одной пары без подтверждённого раунда",
    "ambiguous_match": "матч второго провайдера нельзя однозначно сопоставить",
    "unverified_playoff_role": "место матча в сетке плей-офф не следует из сыгранных матчей (или укажите роль в major.json: pandascore.playoff_roles)",
    "invalid_swiss_sequence": "результаты не образуют корректную швейцарскую последовательность",
    "backup_missing_verified": "резервный источник не содержит ранее подтверждённых матчей",
    "missing_previous_rows": "в ответе нет ранее известных матчей",
    "result_conflict": "результат противоречит подтверждённому",
    "roster_conflict": "состав противоречит подтверждённому",
}


def classify(issues):
    """Return root/derived codes, issue count and unique affected external IDs."""
    codes = sorted({i.get("code") for i in issues if i.get("code")})
    roots = [c for c in codes if c not in DERIVED_CODES]
    derived = [c for c in codes if c in DERIVED_CODES]
    if not roots:  # derived-only problems are themselves the root cause
        roots, derived = derived, []
    ids = {i.get("external_id") for i in issues if i.get("external_id") is not None}
    return {"root": roots, "derived": derived, "issue_count": len(issues), "affected_ids": len(ids)}


def note_rejection(meta, key, provider, issues):
    """Store the classified rejection in provider meta and log it only when the
    set of reason codes changes (no warning flood while a provider stays stuck)."""
    summary = classify(issues)
    meta["classified"] = summary
    signature = summary["root"] + ["|"] + summary["derived"]
    if meta.get("last_codes") != signature:
        meta["last_codes"] = signature
        log.warning("Stage %s provider %s rejected: root=%s derived=%s issues=%d ids=%d",
                    key, provider, ",".join(summary["root"]) or "incomplete_response",
                    ",".join(summary["derived"]) or "-", summary["issue_count"], summary["affected_ids"])
    return summary


def retire_recreated_hltv(ledger, candidates, rounds, seen):
    """HLTV sometimes deletes a scheduled match page and recreates it with a new
    ID (reschedule / placeholder resolved). The old row is then absent from a
    complete HLTV snapshot while a new ID for the same pair appears, which the
    strict merge reports as ``ambiguous_same_source``. Retire the old row ONLY
    when it carries no verified fact (not finished, not live), is HLTV-only, is
    unseen in the current response, the new ID is the unique candidate for that
    pair, and the rounds do not contradict each other. Everything else stays
    quarantined exactly as before."""
    return retire_recreated(ledger, candidates, rounds, seen, "hltv")


def retire_recreated(ledger, candidates, rounds, seen, provider):
    """The rule of retire_recreated_hltv for one provider. Release v1.0 (BUG-87): PandaScore too
    recreates an unplayed match under a new ID; before, its complete answer was refused as a whole
    («missing_previous_rows», «ambiguous_same_source») and the stage stopped updating."""
    records = ledger["matches"]
    known = {r["ids"].get(provider) for r in records.values() if provider in r["ids"]}
    by_pair = {}
    for m in candidates:
        by_pair.setdefault(pair(m), []).append(m)
    retired = ledger.setdefault("retired", [])
    for m in candidates:
        if m.id in known or not pair(m) or len(by_pair[pair(m)]) != 1:
            continue
        same = [(k, r) for k, r in records.items() if pair(MatchInfo.from_dict(r["match"])) == pair(m)]
        if len(same) != 1:
            continue
        key, record = same[0]
        old = MatchInfo.from_dict(record["match"])
        old_round, new_round = record.get("round"), rounds.get(m.id)
        if (set(record["ids"]) != {provider} or record["ids"][provider] in seen or old.finished or old.live
                or (old_round is not None and new_round is not None and old_round != new_round)):
            continue
        records.pop(key)
        if provider == "pandascore":
            ledger["pending"].pop(str(record["ids"][provider]), None)
        retired.append({"old_id": record["ids"][provider], "new_id": m.id, "reason": f"{provider}_recreated_unplayed",
                        "time": time.time()})
        del retired[:-50]


def issue(ledger, code, mid=None, partial=True):
    obj={"code":code}
    if mid is not None: obj["external_id"]=mid
    if obj not in ledger["issues"] and len(ledger["issues"])<100:
        ledger["issues"].append(obj)
    if partial: ledger["partial"]=True


def merge_match(ledger, candidate, provider, ext_id, *, original_time=None, explicit=None, round_id=None, approvals=(),
                unique_pair=False):
    """Never erase completion. A new external ID must not be a possible duplicate.

    Unique pair, independently derived Swiss round and compatible timestamps
    (or exact start for a unique legacy pair) are required without explicit mapping.

    1.5.4 patch «Плей-офф без HLTV»: ``unique_pair`` (the playoffs) — two teams meet once in a
    single-elimination bracket, the third-place match included, so the only record of the pair
    that the other source made IS this match, whatever start each source names. Before, the two
    starts had to be equal to the second (a playoff match has no Swiss round to go by): a match
    HLTV listed for 12:00 and PandaScore for 12:30 was refused as «ambiguous_match» with the whole
    answer, and without HLTV the playoffs stopped updating.
    """
    records=ledger["matches"]
    if not pair(candidate):
        ledger["pending"][str(ext_id)]={"provider":provider,"status":"tbd"}
        return False
    cid=None
    mapped=[k for k,r in records.items() if r["ids"].get(provider)==ext_id]
    if len(mapped)>1:
        issue(ledger,"crosswalk_collision",ext_id); return False
    if mapped: cid=mapped[0]
    if explicit is not None:
        if str(explicit) not in records or (cid is not None and cid!=str(explicit)):
            issue(ledger,"invalid_explicit_mapping",ext_id); return False
        cid=str(explicit)
    if cid is None:
        same=[(k,r,MatchInfo.from_dict(r["match"])) for k,r in records.items()
              if pair(MatchInfo.from_dict(r["match"]))==pair(candidate)]
        def distinct(r):
            return round_id is not None and r.get("round") is not None and round_id!=r["round"]
        other=[(k,r,m) for k,r,m in same if provider not in r["ids"] and not distinct(r)]
        def compatible_time(r,m):
            if m.time is None: return False
            times=[t for t in (candidate.time,original_time) if t is not None]
            if m.time in times:
                return not distinct(r)
            return bool(round_id is not None and round_id==r.get("round") and
                        any(abs(m.time-t)<=6*3600 for t in times))
        compatible=[k for k,r,m in other if compatible_time(r,m)]
        possible=[(k,r,m) for k,r,m in same if not distinct(r)]
        if other:
            if len(other)==len(possible)==1 and (unique_pair or len(compatible)==1): cid=other[0][0]
            else: issue(ledger,"ambiguous_match",ext_id); return False
        elif possible:
            issue(ledger,"ambiguous_same_source",ext_id); return False
    if cid is not None:
        record=records[cid]; prior=MatchInfo.from_dict(record["match"])
        if pair(prior)!=pair(candidate) or provider in record["ids"] and record["ids"][provider]!=ext_id:
            issue(ledger,"participant_conflict",ext_id); return False
        if prior.finished:
            old_score=fact(prior)["scores"] if record["source"]==provider else score_by_team(prior)
            new_score=fact(candidate)["scores"] if record["source"]==provider else score_by_team(candidate)
            conflict=candidate.finished and (prior.winner!=candidate.winner or
                    (old_score and new_score and old_score!=new_score))
            if conflict:
                detail={"provider":provider,"external_id":ext_id,"canonical_id":prior.id,
                        "old":fact(prior),"new":fact(candidate)}
                approved=next((c for c in approvals if all(c.get(k)==v for k,v in detail.items())),None)
                if approved:
                    ledger.setdefault("corrections",[]).append({**detail,"reason":approved["reason"],"time":time.time()})
                    ledger["corrections"]=ledger["corrections"][-100:]
                    ledger["conflicts"]=[c for c in ledger.get("conflicts",[]) if not (c["canonical_id"]==prior.id and c["provider"]==provider)]
                else:
                    conflicts=ledger.setdefault("conflicts",[])
                    if not any(all(c.get(k)==v for k,v in detail.items()) for c in conflicts):
                        conflicts.append({**detail,"time":time.time()}); ledger["conflicts"]=conflicts[-100:]
                    issue(ledger,"result_conflict",ext_id); return False
            elif not candidate.finished:
                issue(ledger,"older_snapshot",ext_id); return False
            else:
                # Retain established completion verbatim, including match ID/order/time.
                record["ids"][provider]=ext_id
                # Release v1.0 (BUG-42): a score the same source gives after it gave the winner is
                # kept (the winner agrees, else this is a conflict above). Before, the record kept
                # «no score» for good. Another source's score is not mixed in (HLTV BO1 rounds
                # against PandaScore maps, see score_by_team).
                if (record["source"]==provider and prior.score1 is None and prior.score2 is None
                        and candidate.score1 is not None and candidate.score2 is not None):
                    same=candidate.team1==prior.team1
                    record["match"]["score1"]=candidate.score1 if same else candidate.score2
                    record["match"]["score2"]=candidate.score2 if same else candidate.score1
                # 1.4.1: a played match that another source listed first gets the slug of its
                # HLTV page once HLTV reports the same match (see below). No sports fact changes.
                if provider=="hltv" and prior.id<=0 and candidate.slug and not prior.slug:
                    record["match"]["slug"]=candidate.slug
                if round_id is not None: record.setdefault("round",round_id)
                if provider=="pandascore": ledger["pending"].pop(str(ext_id),None)
                return True
        if prior.live and not candidate.live and not candidate.finished:
            # Release v1.0 (BUG-128): the source that reported the LIVE now says the match has not
            # started: its corrected answer is taken (a false LIVE is dropped). Another source's
            # older view leaves the record as it is and blocks nothing. Before, either answer was
            # refused as a whole («older_live_snapshot»): the stage kept the false LIVE, stayed
            # closed and got no other result until that match ended.
            if record["source"]!=provider:
                return True
        candidate.id=prior.id
        if candidate.team1!=prior.team1:
            candidate.team1,candidate.team2=candidate.team2,candidate.team1
            candidate.score1,candidate.score2=candidate.score2,candidate.score1
            # Release v1.0 (BUG-126): the logos go with their teams. Before, only names and scores
            # were swapped back, and a record without logos of its own gave each team the other's.
            candidate.logo1,candidate.logo2=candidate.logo2,candidate.logo1
        if candidate.time is None: candidate.time=prior.time
        if candidate.score1 is None and candidate.score2 is None and not candidate.finished:
            candidate.score1,candidate.score2=prior.score1,prior.score2
        candidate.logo1=prior.logo1 or candidate.logo1
        candidate.logo2=prior.logo2 or candidate.logo2
        # 1.4.1: a record another source created first (its own number is below zero) keeps the
        # slug of the HLTV page once HLTV confirms the same match: record["ids"]["hltv"] and this
        # slug are its «Матч на HLTV» link (summary: record_links). Before, the slug was thrown
        # away here and such a match had no link on the schedule, LIVE or played: the owner's
        # report of 02.12.2026 (the LIVE matches of Stage 3). A record HLTV created is as before.
        candidate.slug=prior.slug if prior.id>0 else prior.slug or (candidate.slug if provider=="hltv" else None)
        candidate.order=prior.order
        record["match"]=candidate.to_dict()
        record["ids"][provider]=ext_id
        record["source"]=provider
        if round_id is not None: record["round"]=round_id
    else:
        if len(records)>=200:
            issue(ledger,"stage_capacity",ext_id); return False
        candidate.id=ext_id if provider=="hltv" else -(1_000_000_000+ext_id)
        cid=str(candidate.id)
        if cid in records:
            issue(ledger,"canonical_collision",ext_id); return False
        records[cid]={"match":candidate.to_dict(),"ids":{provider:ext_id},"source":provider}
        if round_id is not None: records[cid]["round"]=round_id
    if provider=="pandascore": ledger["pending"].pop(str(ext_id),None)
    return True


def swiss_rounds(rows):
    """Round is derived only from a contiguous, timed, equal-record sequence."""
    rec={}; result={}
    for m in sorted(rows,key=lambda m:(m.time is None,m.time or 0,not m.finished,m.id)):
        if not pair(m) or m.time is None: continue
        a=rec.setdefault(m.team1,[0,0]); b=rec.setdefault(m.team2,[0,0])
        if a!=b or max(a)>=3:
            continue
        result[m.id]=sum(a)+1
        if m.finished and m.winner in pair(m):
            rec[m.winner][0]+=1
            rec[m.team2 if m.winner==m.team1 else m.team1][1]+=1
    return result


def annotate_rounds(ledger):
    rounds=swiss_rounds([MatchInfo.from_dict(r["match"]) for r in ledger["matches"].values()])
    for key,row in ledger["matches"].items():
        if int(key) in rounds: row.setdefault("round",rounds[int(key)])


def note_unmapped(ledger, external, registry, taken_by=None):
    """Bounded public-sports diagnostic for an unmatched provider team: its
    provider ID/name and canonical *suggestions* only (never auto-applied).
    ``taken_by`` = (roster name, other provider team ID) when the name was found
    but already belongs to another provider ID."""
    rows=ledger.setdefault("unmapped",[])
    if any(r["provider_team_id"]==external.id for r in rows) or len(rows)>=32: return
    acronym=exact(getattr(external,"acronym","") or "")
    name=exact(external.name)
    hints=[n for n in registry if acronym and exact(n).replace(" ","")==acronym.replace(" ","")
           or name and (exact(n).startswith(name) or name.startswith(exact(n)))][:3]
    from .sharing import clean
    row={"provider":"pandascore","provider_team_id":external.id,"name":clean(external.name,48),
         "acronym":clean(getattr(external,"acronym","") or "",16),"suggestions":[clean(h,48) for h in hints]}
    if taken_by:
        row["taken_by"]={"name":clean(taken_by[0],48),"provider_team_id":int(taken_by[1]) if str(taken_by[1]).isdigit() else None}
    rows.append(row)


def panda_team(ledger, external, registry, cfg, why=None):
    aliases=ledger["aliases"]; key=str(external.id)
    explicit=cfg.pandascore_team_ids.get(external.id)
    if explicit and explicit not in registry:
        # v1.3.1 fix 3: an owner mapping that differs from the roster name only in
        # letter case or spaces resolves to that single roster name (still a full name).
        hits=[n for n in registry if exact(n)==exact(explicit)]
        explicit=hits[0] if len(hits)==1 else explicit
    # v1.3.1 fix 6: PandaScore can list one team under two team IDs (a separate tag
    # team for this Major, e.g. THE ONE for 1win, and the regular 1win in another
    # stage). An ID the owner mapped in major.json may share its roster name with
    # another ID and never blocks one. Two IDs matched only by name still cannot
    # share a roster name.
    owner={str(k) for k in cfg.pandascore_team_ids}
    def taken(name):
        other=next((k for k,v in aliases.items() if k!=key and v==name and k not in owner),None)
        if other is not None and why is not None: why[key]=(name,other)
        return other is not None
    old=aliases.get(key)
    if explicit and old and old!=explicit:
        # Release v1.0 (BUG-127): the owner's mapping in major.json (pandascore.team_ids) replaces
        # the one stored with the ledger; reconcile_panda renames the rows only PandaScore gave
        # and the coordinator writes it to the admin journal (op «source-mapping»). Before, the
        # stored one always won, every answer was refused as «unmapped_team», and nothing could
        # remove it.
        if explicit not in registry: return None
        ledger.setdefault("remapped",[]).append({"provider_team_id":external.id,"old":old,"new":explicit,
                                                  "time":time.time()})
        aliases[key]=explicit
        rename_panda_rows(ledger,old,explicit)
        return explicit
    if old or explicit:
        name=old or explicit
        if name not in registry: return None
        # Persisted exact ID is authoritative; reject IDs assigned to two teams.
        if not explicit and taken(name): return None
    else:
        # Exact full name only; acronym is a diagnostic hint, not identity.
        candidates=[n for n in registry if exact(n)==exact(external.name)]
        if len(candidates)!=1: return None
        name=candidates[0]
        if taken(name): return None
    aliases[key]=name
    return name


def rename_panda_rows(ledger, old, new):
    """Release v1.0 (BUG-127): after the owner's mapping replaced `old` by `new`, the rows that
    only PandaScore gave name the team `new`; a row another source confirmed is left as it is (a
    contradiction there stays a conflict). `old` leaves the stage roster when no row names it and
    the roster is not HLTV's."""
    for record in ledger["matches"].values():
        if set(record["ids"])!={"pandascore"}: continue
        row=record["match"]
        for field in ("team1","team2","winner"):
            if row.get(field)==old: row[field]=new
    used={n for r in ledger["matches"].values() for n in (r["match"].get("team1"),r["match"].get("team2"))}
    if old not in used and ledger.get("active")!="hltv" and old in ledger["teams"]:
        ledger["teams"].pop(old)


def playoff_places(ledger, listed):
    """1.5.4 patch «Плей-офф без HLTV»: the place in the bracket of each playoff match a source
    lists — "qf", "sf", "final" or "third_place" — read from the results themselves, the way
    valid_playoffs() and major.compute_playoffs() read them. In the order of time, a match of two
    teams without a loss and with k wins each is a quarterfinal (k=0), a semifinal (k=1) or the
    final (k=2); the match of the two semifinal losers is the third-place decider. A played
    match the ledger already holds counts as the ledger has it.

    ``listed``: (external id, pair, start, finished, winner) per match, names canonical.
    Nothing is guessed: a match gets no place when the results do not prove one (the records of
    its teams differ), and no match gets one when the played matches do not form a bracket or a
    played match has no start time."""
    facts={}
    for r in ledger["matches"].values():
        m=r["match"]
        if m.get("finished"): facts[frozenset((m.get("team1"),m.get("team2")))]=(m.get("time"),m.get("winner"))
    for _,p,start,finished,winner in listed:
        if finished and p not in facts: facts[p]=(start,winner)
    if any(start is None or len(p)!=2 or winner not in p for p,(start,winner) in facts.items()): return {}
    wins={}; losses={}; place={}
    def read(p):
        one,two=[(wins.get(t,0),losses.get(t,0)) for t in sorted(p)]
        if one!=two: return None
        if one==(1,1): return "third_place"
        return ("qf","sf","final")[one[0]] if one[1]==0 and one[0]<=2 else None
    for p,(start,winner) in sorted(facts.items(),key=lambda item:(item[1][0],sorted(item[0]))):
        place[p]=read(p)
        if place[p] is None: return {}
        if place[p]=="third_place": continue            # decides nothing in the bracket
        wins[winner]=wins.get(winner,0)+1
        for loser in p-{winner}: losses[loser]=1
    out={}
    for ext,p,_,_,_ in listed:
        if len(p)!=2: continue
        found=place[p] if p in place else read(p)       # not played yet: by its teams' records so far
        if found: out[ext]=found
    return out


def verified_playoff(ledger, candidates, cfg):
    """1.5.4 patch «Плей-офф без HLTV»: which PandaScore playoff matches are taken. As before: a
    match the owner gave a role or a record in major.json (pandascore.playoff_roles / match_ids)
    and a match a record already carries. New: every other match is taken when the results prove
    its place in the bracket (playoff_places); the final found this way gets the role «final»,
    which the champion needs when only PandaScore reports it. The third-place decider is never
    counted: it only joins the record of the same pair when another source made one (so that
    record does not stand for a match PandaScore «lost»), otherwise it is left out.
    Before, such a match was refused («unverified_playoff_role») together with the whole answer
    until the owner wrote its number into major.json, and nothing in the bot asked for that: with
    HLTV closed the playoffs stayed on the saved copy."""
    places=playoff_places(ledger,[(m.external_id,pair(c),c.time,c.finished,c.winner) for m,c,_ in candidates])
    mapped=cfg.pandascore_match_ids.get("playoffs",{})
    known={r["ids"].get("pandascore") for r in ledger["matches"].values()}
    pairs={frozenset((r["match"].get("team1"),r["match"].get("team2"))) for r in ledger["matches"].values()}
    kept=[]
    for m,candidate,role in candidates:
        if role not in ("qf","sf","final") and mapped.get(m.external_id) is None and m.external_id not in known:
            place=places.get(m.external_id)
            if place=="third_place":
                if pair(candidate) not in pairs: continue
            elif place=="final": role="final"
            elif place not in ("qf","sf"):
                issue(ledger,"unverified_playoff_role",m.external_id); continue
        kept.append((m,candidate,role))
    return kept


def reconcile_panda(ledger, result: StageFetchResult, registry, cfg):
    ledger["issues"]=[]; ledger["partial"]=not result.complete; ledger["unmapped"]=[]
    for warning in result.warnings: issue(ledger,warning)
    seen=set(); candidates=[]; why={}
    if result.complete:
        # Release v1.0 (BUG-67): a complete answer lists every match of the stage, so a stub
        # (teams not known yet) it no longer lists has left the source. Before, such stubs stayed
        # «pending» for good, and once there were 200 of them no new one was counted.
        listed={str(m.external_id) for m in result.matches}
        for key in [k for k,v in ledger["pending"].items() if v.get("provider")=="pandascore" and k not in listed]:
            ledger["pending"].pop(key)
    if result.stage_key!="playoffs": annotate_rounds(ledger)
    for m in result.matches:
        seen.add(m.external_id)
        if m.status in ("canceled","postponed"):
            # Release v1.0 (BUG-68): a canceled or postponed match is set aside (noted, never merged);
            # the other results of the answer are taken. Before, one such match made the whole
            # answer partial, and the stage got none of them.
            issue(ledger,m.status,m.external_id,partial=False); continue
        if m.status=="unknown":
            issue(ledger,m.status,m.external_id); continue
        if len(m.teams)!=2:
            if m.status!="scheduled": issue(ledger,"unresolved_participants",m.external_id)
            if len(ledger["pending"])<200: ledger["pending"][str(m.external_id)]={"provider":"pandascore","status":"tbd"}
            # Known half-roster is useful if identity is validated.
            for t in m.teams:
                name=panda_team(ledger,t,registry,cfg,why)
                if name: ledger["teams"].setdefault(name,registry[name])
                else: issue(ledger,"unmapped_team",m.external_id); note_unmapped(ledger,t,registry,why.get(str(t.id)))
            continue
        # A stage's known complete roster is binding; cross-stage exact identity
        # alone does not authorize unexpected replacement.
        names=[panda_team(ledger,t,registry,cfg,why) for t in m.teams]
        if None in names or len(set(names))!=2:
            for t,n in zip(m.teams,names):
                if n is None: note_unmapped(ledger,t,registry,why.get(str(t.id)))
            issue(ledger,"unmapped_team",m.external_id); continue
        bound=set(ledger["teams"])
        limit=8 if result.stage_key=="playoffs" else 16
        if len(bound)>=limit and not set(names)<=bound or len(bound|set(names))>limit:
            issue(ledger,"roster_conflict",m.external_id); continue
        for name in names: ledger["teams"].setdefault(name,registry[name])
        role=cfg.pandascore_playoff_roles.get(m.external_id)
        # The owner's «third_place» leaves the match out, as before. The other playoff matches are
        # checked together below (verified_playoff): a place in the bracket follows from all of them.
        if result.stage_key=="playoffs" and role=="third_place": continue
        winner=names[0] if m.winner==m.teams[0].id else names[1] if m.winner==m.teams[1].id else None
        candidate=MatchInfo(m.external_id,*names,time=m.start,winner=winner,
            score1=m.scores.get(m.teams[0].id),score2=m.scores.get(m.teams[1].id),
            live=m.status=="live",finished=m.status=="completed")
        candidates.append((m,candidate,role))
    if "remapped" in ledger: del ledger["remapped"][:-20]
    if result.stage_key=="playoffs": candidates=verified_playoff(ledger,candidates,cfg)
    rounds=swiss_rounds([c for _,c,_ in candidates]) if result.stage_key!="playoffs" else {}
    if result.complete:
        retire_recreated(ledger,[c for _,c,_ in candidates],rounds,seen,"pandascore")   # Release v1.0 (BUG-87)
    for m,candidate,role in candidates:
        if merge_match(ledger,candidate,"pandascore",m.external_id,original_time=m.original_start,
                       round_id=rounds.get(m.external_id),
                       approvals=[c for c in cfg.verified_corrections if c["stage"]==result.stage_key],
                       explicit=cfg.pandascore_match_ids.get(result.stage_key,{}).get(m.external_id),
                       unique_pair=result.stage_key=="playoffs"):
            if result.stage_key=="playoffs" and role:
                for r in ledger["matches"].values():
                    if r["ids"].get("pandascore")==m.external_id: r["role"]=role
    if any(r["ids"].get("pandascore") not in seen for r in ledger["matches"].values() if "pandascore" in r["ids"]):
        issue(ledger,"missing_previous_rows")
    if any((r["match"]["finished"] or r["match"]["live"]) and r["ids"].get("pandascore") not in seen for r in ledger["matches"].values()):
        issue(ledger,"backup_missing_verified")
    # One-to-one across stages is checked by coordinator against registry.
    return ledger


def reconcile_hltv(ledger, stage, rows, teams, cfg=None):
    ledger["issues"]=[]; ledger["partial"]=False
    known=ledger["teams"]
    if len(known)>len(teams) and not set(known)<=set(teams):
        issue(ledger,"incomplete_roster")
    for name,t in teams.items():
        matches=[n for n in known if exact(n)==exact(name)]
        if len(matches)>1: issue(ledger,"ambiguous_roster"); continue
        canonical=matches[0] if matches else name
        old=known.get(canonical)
        if old and old.get("id") and t.get("id") and old["id"]!=t["id"]:
            issue(ledger,"team_id_conflict"); continue
        if len(known)>= (8 if stage=="playoffs" else 16) and canonical not in known:
            issue(ledger,"roster_conflict"); continue
        merged={**t,**{k:v for k,v in (old or {}).items() if v is not None},"name":canonical}
        # 1.4.0 fix 7: a logo address the store may download replaces one it may not (an old
        # stand-in kept from an earlier version); before, the old value always stayed.
        from .team_logos import allowed_url
        if allowed_url(t.get("logo")) and not allowed_url(merged.get("logo")): merged["logo"]=t["logo"]
        known[canonical]=merged
    if stage!="playoffs": annotate_rounds(ledger)
    seen=set(); candidates=[]
    for raw in rows:
        m=copy.copy(raw)
        names=[]
        for name in (m.team1,m.team2):
            possible=[n for n in known if exact(n)==exact(name)]
            names.append(possible[0] if len(possible)==1 else "")
        if not all(names):
            if m.finished or m.live: issue(ledger,"unmapped_hltv",m.id)
            continue
        original=(m.team1,m.team2)
        m.team1,m.team2=names
        if m.finished:
            # 1.5.1 (FA-05): the check every mode shares (``score_contradicts``); with a second source
            # to fall back on, a level score with a winner is refused here as well.
            if m.winner not in original or score_contradicts(m.winner==original[0],m.score1,m.score2) or (
                 m.score1 is not None and m.score1==m.score2):
                issue(ledger,"invalid_hltv_result",m.id); continue
            m.winner=names[original.index(m.winner)]
        else: m.winner=None
        seen.add(m.id)
        candidates.append(m)
    rounds=swiss_rounds(candidates) if stage!="playoffs" else {}
    if rows:
        retire_recreated_hltv(ledger,candidates,rounds,seen)
    for m in candidates: merge_match(ledger,m,"hltv",m.id,round_id=rounds.get(m.id),
                         approvals=[c for c in cfg.verified_corrections if c["stage"]==stage] if cfg else (),
                         unique_pair=stage=="playoffs")
    if not rows and ledger["matches"]: issue(ledger,"empty_snapshot")
    if any(r["ids"].get("hltv") not in seen for r in ledger["matches"].values() if "hltv" in r["ids"]):
        issue(ledger,"missing_previous_rows")
    if any("hltv" not in r["ids"] and r["match"]["finished"] for r in ledger["matches"].values()):
        issue(ledger,"primary_missing_verified")
    return ledger


def valid_swiss(ledger):
    from .major import chrono, swiss_conflict
    rows=[MatchInfo.from_dict(r["match"]) for r in ledger["matches"].values() if r["match"]["finished"]]
    if len(rows)>33: return False
    # Same pair can appear again only in a proven distinct Swiss round. 1.4.1: the step rule
    # (equal records, neither team finished) is major.swiss_conflict, shared with the archive.
    return swiss_conflict(ledger["teams"],chrono(rows)) is None


def valid_playoffs(ledger, bracket=None):
    from .major import Match, chrono, compute_playoffs
    rows=[MatchInfo.from_dict(r["match"]) for r in ledger["matches"].values() if r["match"]["finished"]]
    wins={t:0 for t in ledger["teams"]}; losses=dict(wins)
    for m in chrono(rows):
        a,b=m.team1,m.team2
        if a not in wins or b not in wins or m.winner not in (a,b): return False
        role=ledger["matches"][str(m.id)].get("role")
        if losses[a] or losses[b]:
            if role: return False
            continue # existing HLTV third-place row, never scores
        if wins[a]!=wins[b] or wins[a]>2: return False
        if role and role!=("qf","sf","final")[wins[a]]: return False
        wins[m.winner]+=1
        losses[b if m.winner==a else a]+=1
    # Release v1.0 (BUG-29): the matches also follow the bracket (the rule of the archive, ARC-03),
    # checked by the snapshot's own rule (major.compute_playoffs): the bracket the forecasts were
    # made on when the stage has one, else the quarterfinal pairs in the order of their times, as
    # the snapshot takes them. Before, semifinals A–E and C–G after A–B, C–D | E–F, G–H passed.
    teams=list(ledger["teams"])
    flat=[t for p in bracket or () for t in p]
    seeded=[list(p) for p in bracket] if bracket and len(bracket)==4 and len(set(flat))==8 and set(flat)<=set(teams) else None
    def as_match(m):
        return Match(m.id,m.team1,m.team2,time=m.time,winner=m.winner if m.finished else None)
    played=[as_match(m) for m in chrono(rows)]
    planned=[as_match(MatchInfo.from_dict(r["match"])) for r in ledger["matches"].values()
             if not r["match"]["finished"] and r["match"].get("team1") and r["match"].get("team2")]
    return compute_playoffs(teams,played,planned,manual_bracket=seeded)["conflict"] is None


DAMAGED="Повреждён match_data: обновление результатов остановлено, запись в базе сохранена без изменений. Требуется проверка SQLite/backup"


class MatchDataCoordinator:
    def __init__(self, updater, *, clock=time.time, jitter=backoff):
        self.up=updater; self.ctx=updater.ctx; self.clock=clock; self.jitter=jitter
        s=self.ctx.settings
        self.panda=PandaScoreProvider(s.pandascore_api_token,s.pandascore_timeout,s.pandascore_budget,clock=clock)
        self.state={}; self.last_check=0; self._enabled=False
        self.panda_cooldown=0
        self._budget_saved=None   # Release v1.0 (BUG-133): what save_budget wrote last
        self.damaged=None         # Release v1.0 (BUG-22): the reason when the saved ledger is unreadable

    @property
    def mode(self): return self.ctx.settings.match_data_mode
    @property
    def enabled(self):
        return self._enabled or self.mode!="auto" or bool(self.ctx.settings.pandascore_api_token and self.ctx.cfg.pandascore_tournaments)

    async def load(self):
        raw=await self.ctx.db.get_setting(self.up._key("match_data"))
        if raw:
            try:
                state=json.loads(raw)
                if set(state["stages"])!=set(STAGE_KEYS): raise ValueError
            except (ValueError,TypeError,KeyError,RecursionError):
                # Do not overwrite corrupt canonical ledger using an older cache.
                # Release v1.0 (BUG-22): it no longer stops the start of the bot (RuntimeError).
                # The bot starts with the saved snapshot; the sources are not asked and the
                # record is never written (refresh), /lock and /unlock still act (rebuild), and
                # the owner sees the reason among the snapshot's errors (Updater.load).
                self.damaged=DAMAGED; self._enabled=True; self.state={}
                log.error("%s",DAMAGED)
            else:
                self.state=state
                self._enabled=True
                budget=self.state.get("budget",[])
                self.panda.attempts=[t for t in budget if self.clock()-3600<t<=self.clock()]
                self.panda.remaining=self.state.get("remaining")
                self.panda.vendor_reset=self.state.get("vendor_reset",0)
                self.panda_cooldown=self.state.get("panda_cooldown",0)
                if hasattr(self.ctx.hltv,"cooldown_until"):
                    self.ctx.hltv.cooldown_until=max(self.ctx.hltv.cooldown_until,self.state.get("hltv_cooldown",0))
        await self.load_budget()

    # Release v1.0 (BUG-133): the PandaScore request count of the last hour, the vendor's count and
    # the pause after a refusal (429, budget, access) were saved only with the step's snapshot
    # (commit). A process stopped in the middle of a step (deploy, OOM) forgot them and asked
    # PandaScore again at once. They are also saved in their own row right after every PandaScore
    # answer, and read at start even when the stage ledger was never saved.
    def budget(self):
        return {"attempts":list(self.panda.attempts),"remaining":self.panda.remaining,
                "vendor_reset":self.panda.vendor_reset,"panda_cooldown":self.panda_cooldown}

    async def save_budget(self):
        if self.ctx.cfg.key!=self.up.major_key: return
        data=self.budget()
        if data==self._budget_saved: return
        worker=asyncio.create_task(self.ctx.db.set_setting(self.up._key("pandascore_budget"),json.dumps(data)))
        try:
            try: await asyncio.shield(worker)
            except asyncio.CancelledError:
                await worker; raise
        except Exception as exc:   # the step goes on: commit() saves the same numbers with the snapshot
            log.warning("Учёт запросов PandaScore не сохранён (%s)",type(exc).__name__)
            return
        self._budget_saved=data

    async def load_budget(self):
        raw=await self.ctx.db.get_setting(self.up._key("pandascore_budget"))
        if not raw: return
        def number(v):
            if isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v): raise ValueError
            return float(v)
        try:
            data=json.loads(raw)
            attempts=[number(t) for t in data["attempts"]]
            remaining=data.get("remaining")
            if remaining is not None: remaining=int(number(remaining))
            vendor_reset=number(data.get("vendor_reset") or 0); cooldown=number(data.get("panda_cooldown") or 0)
        except (ValueError,TypeError,KeyError,AttributeError):
            log.warning("Учёт запросов PandaScore не прочитан: запись повреждена")
            return
        now=self.clock()
        self.panda.attempts=sorted(set(self.panda.attempts)|{t for t in attempts if now-3600<t<=now})
        self.panda.remaining=remaining   # written after every answer: never older than the ledger's
        self.panda.vendor_reset=max(self.panda.vendor_reset,vendor_reset)
        self.panda_cooldown=max(self.panda_cooldown,cooldown)

    def seeded(self):
        if self.state: return copy.deepcopy(self.state)
        state={"stages":{k:seed_stage(v) for k,v in self.up.snapshot.stages.items()}}
        for l in state["stages"].values():
            if l["active"]: l["last_success"]=self.up.last_success
        return state

    def registry(self,state):
        registry={}
        for stage in state["stages"].values():
            for n,t in stage["teams"].items():
                registry.setdefault(n,t)
        for manual in self.ctx.cfg.manual.values():
            # Release v1.0 (BUG-140): fields of another type are not the owner's teams (see major._Builder._manual)
            if not isinstance(manual,dict): continue
            teams=manual.get("teams"); bracket=manual.get("bracket")
            for name in teams if isinstance(teams,list) else []:
                if isinstance(name,str) and name.strip():
                    registry.setdefault(name,{"name":name,"id":None,"slug":None,"logo":None})
            for p in bracket if isinstance(bracket,list) else []:
                for name in p if isinstance(p,(list,tuple)) else []:
                    if isinstance(name,str) and name.strip():
                        registry.setdefault(name,{"name":name,"id":None,"slug":None,"logo":None})
        for name in self.ctx.cfg.pandascore_team_ids.values():
            # v1.3.1 fix 4: a mapping that differs from a known roster name only in
            # letter case or spaces resolves to that name (panda_team), so it must not
            # also be registered as a second, phantom team.
            if not any(exact(n)==exact(name) for n in registry):
                registry.setdefault(name,{"name":name,"id":None,"slug":None,"logo":None})
        return registry

    def mapping_gaps(self):
        """Owner mappings (major.json pandascore.team_ids) whose roster name is in no
        accepted stage roster: usually a spelling that differs from the bot's name."""
        known={exact(n) for l in (self.state or {}).get("stages",{}).values() for n in l.get("teams",{})}
        if not known: return []  # nothing accepted yet: no roster to compare with
        return [(pid,name) for pid,name in sorted(self.ctx.cfg.pandascore_team_ids.items())
                if exact(name) not in known]

    def summary(self):
        now=self.clock(); stages={}
        self.panda.trim()
        for key in STAGE_KEYS:
            l=self.state.get("stages",{}).get(key,{})
            providers=l.get("providers",{})
            last=l.get("last_success",0); active=l.get("active")
            force_mismatch=self.mode!="auto" and active!=self.mode
            stale=not last or now-last>max(600,self.up.interval()*2) or bool(l.get("failed")) or force_mismatch
            # Finished stages are intentionally retained without frequent polling.
            if self.up.snapshot.stages[key].status==FINISHED and last and not l.get("failed") and not force_mismatch: stale=False
            provenance=sorted({r["source"] for r in l.get("matches",{}).values()})
            accepted=provenance or ([active] if active else [])
            # A failed trial is NOT the accepted ledger. Keep diagnostic failures
            # separate from the completeness of the retained sports facts.
            attempts=[p.get("last_attempt",0) for p in providers.values()]
            conflict=bool(l.get("failed") and any(
                i.get("code") in ("result_conflict","participant_conflict","roster_conflict","crosswalk_collision","older_snapshot","older_live_snapshot")
                for p in providers.values() for i in p.get("issues",[])))
            per_record={cid:r["source"] for cid,r in l.get("matches",{}).items()}
            # 1.4.1: the HLTV page (number, slug) of a match whose record another source created
            # first: the record's own number is not an HLTV one, so state_json cannot build the
            # link from it. Only the web layer reads this; it is not sent to the client as is.
            links={cid:[r["ids"]["hltv"],r["match"]["slug"]] for cid,r in l.get("matches",{}).items()
                   if r["match"].get("id",0)<=0 and r["match"].get("slug") and r["ids"].get("hltv")}
            stages[key]={"source":active,"provenance":provenance,"stale":stale,
                "partial":bool(l.get("partial") or l.get("roster_incomplete")), "conflict":conflict,
                "accepted_provider":accepted[0] if len(accepted)==1 else "mixed" if accepted else None,
                "last_attempt":max(attempts,default=0),"last_accepted":last,
                "last_success":last,"last_change":l.get("changed_at",0),
                "record_sources":per_record,"record_links":links,"failed":bool(l.get("failed")),
                "provider_health":{p:{"status":"backoff" if m.get("next",0)>now else "failed" if m.get("error") else "available" if m.get("last_success") else "unknown",
                                      "last_attempt":m.get("last_attempt",0),"last_success":m.get("last_success",0)}
                                   for p,m in providers.items() if p in ("hltv","pandascore")},
                "next_attempt":min((p["next"] for p in providers.values() if p.get("next",0)>now),default=0),
                "issues":len(l.get("issues",[])) + sum(len(m.get("issues",[])) for m in providers.values()),
                "pending":len(l.get("pending",{})),
                "accepted":len(l.get("matches",{})),
                "recovery":l.get("streak",0),"providers":providers,
                "tournament":self.ctx.cfg.pandascore_tournaments.get(key)}
        sources={s for l in stages.values() for s in (l["provenance"] or [l["source"]]) if s}
        active={l["source"] for l in stages.values() if l["source"]}
        # Inactive future stages do not mask fresh data in current stage.
        current=stages[self.up.snapshot.current_stage_key()]
        return {"mode":self.mode,"primary_provider":"pandascore" if self.mode=="pandascore" else "hltv","configured":bool(self.ctx.settings.pandascore_api_token),
                "source":next(iter(sources)) if len(sources)==1 else "mixed" if sources else None,
                "active":next(iter(active)) if len(active)==1 else "mixed" if active else None,
                "stale":current["stale"],"partial":current["partial"],"stages":stages,
                "requests":len(self.panda.attempts),"budget":self.panda.budget,"remaining":self.panda.remaining}

    def build(self,state,moved=()):
        bundles={}; internal={}; prev=copy.deepcopy(self.up.snapshot)
        actual=self.up.resolve_events()[0]
        for key in moved: prev.stages.pop(key,None)   # Release v1.0 (BUG-46): see move_events()
        for i,key in enumerate(STAGE_KEYS):
            l=state["stages"][key]
            if not l["teams"] and not l["matches"]: continue
            eid=-(i+1); internal[key]=eid
            teams=[TeamInfo(**t) for t in l["teams"].values()]
            rows=[MatchInfo.from_dict(r["match"]) for r in l["matches"].values()]
            # 1.4.1: the slug kept for a record with another source's number is for its link
            # only (summary: record_links). The snapshot is built without it, exactly as before:
            # a link is no sports fact, so the data revision, the rating and the cards made from
            # the snapshot do not change when it appears.
            for m in rows:
                if m.id<=0: m.slug=None
            # Existing builders understand names and match IDs; private event IDs
            # keep independently sourced stages separate even if HLTV shares an event.
            page=EventPage(eid,self.ctx.cfg.name,teams=teams,start=l.get("start"))   # Release v1.0 (BUG-129)
            old=prev.stages[key]; old.event_id=eid
            bundles[eid]=EventBundle(eid,page,[m for m in rows if m.finished],
                                     [m for m in rows if not m.finished],l.get("last_success",0))
        # For playoffs the legacy builder needs verified finalists from Stage3 or
        # explicit manual roster; do not synthesize it from a vendor name.
        directory=getattr(getattr(self.ctx,"hltv",None),"directory",None)   # 1.4.0 fix 7: missing HLTV numbers and logo addresses
        new=build_snapshot(self.ctx.cfg,internal,bundles,prev=prev,overrides=self.up.overrides,
                           steam_bracket=self.up._steam_bracket(),now=self.clock(),directory=directory)
        new.events={}
        # Release v1.0 (BUG-141): one HLTV event for two stages, see Updater.resolve_events.
        new.errors=list(new.errors)+[e for e in getattr(self.up,"event_problems",[]) if e not in new.errors]
        for key,stage in new.stages.items():
            l=state["stages"][key]; old=self.up.snapshot.stages[key]
            stage.event_id=l.get("event_id") or actual.get(key) or old.event_id
            if stage.event_id:
                known=self.up.snapshot.events.get(key) or {}
                new.events[key]={"id":stage.event_id,"name":known.get("name")}
                # Release v1.0 (BUG-10): the slug of the event's HLTV page (major.event_url), from
                # the HLTV cache, else from the previous snapshot when the event is the same.
                page=getattr(self.up.bundles.get(stage.event_id),"page",None)
                slug=getattr(page,"slug",None) or (known.get("slug") if known.get("id")==stage.event_id else None)
                if slug: new.events[key]["slug"]=slug
            # Release v1.0 (BUG-46): a stage the owner moved to another event keeps nothing of the
            # old event's data (status, deadlines), as with HLTV only (Updater._build).
            if key not in moved:
                if old.status==FINISHED and stage.status!=FINISHED :
                    new.stages[key]=copy.deepcopy(old); continue
                if old.status==LIVE and stage.status in (OPEN,UPCOMING):
                    from .intake import sport_reopenable
                    if not (stage.status==OPEN and sport_reopenable(old,self.clock(),stage)):
                        stage.status=LIVE
                if old.lock_at:
                    stage.lock_at=min(old.lock_at,stage.lock_at) if stage.lock_at else old.lock_at
                if old.steam_lock_at: stage.steam_lock_at=min(old.steam_lock_at,stage.steam_lock_at) if stage.steam_lock_at else old.steam_lock_at
            if stage.status==OPEN and stage.lock_at and self.clock()>=stage.lock_at:stage.status=LIVE
            if stage.status==OPEN and key not in self.up.overrides and (old.status!=OPEN or key in moved) and (
                not l["last_success"] or l["partial"] or l.get("failed") or stage.lock_at is None):
                stage.status=UPCOMING
                stage.note="Данные о стадии уточняются"
            # Do not infer a PS-only champion from the order of records.
            if key=="playoffs" and stage.po.get("final"):
                finals=[r for r in l["matches"].values() if r["match"].get("winner")==stage.po["final"] and
                        ("hltv" in r["ids"] or r.get("role")=="final")]
                last=stage.matches[-1].id if stage.matches else None
                if not any(r["match"]["id"]==last for r in finals):
                    stage.po["final"]=None; stage.status=LIVE
                    stage.note="Роль финального матча уточняется"
        from .intake import apply
        apply(new,self.up.overrides)
        from .major import fill_snapshot
        return fill_snapshot(new,directory)

    async def commit(self,state,new,raw_bundles=None):
        from .updater import content_hash,snapshot_content,bundle_to_dict,MATCH_STATUS_SCHEMA
        up=self.up; db=self.ctx.db
        if self.ctx.cfg.key!=up.major_key: return
        same=content_hash(snapshot_content(new))==content_hash(snapshot_content(up.snapshot))
        new.updated_at=up.snapshot.updated_at if same else self.clock()
        revision=up.revision+(not same)
        new.snapshot_revision=revision
        errors=[]
        for k,l in state["stages"].items():
            if l.get("failed") or l.get("partial"): errors.append(f"{k}: данные уточняются ({len(l['issues'])})")
        new.errors=errors+[e for e in new.errors if is_problem(e)]   # Release v1.0: reasons of build()
        state["budget"]=list(self.panda.attempts)
        state["remaining"]=self.panda.remaining; state["vendor_reset"]=self.panda.vendor_reset
        state["panda_cooldown"]=self.panda_cooldown
        state["hltv_cooldown"]=getattr(self.ctx.hltv,"cooldown_until",0)
        latest=max((l.get("last_success",0) for l in state["stages"].values()),default=0)
        started=max((p.get("last_attempt",0) for l in state["stages"].values() for p in l["providers"].values()),default=0)
        snap_hash=content_hash(snapshot_content(new))
        data=new.to_dict(); data["match_status_schema"]=MATCH_STATUS_SCHEMA
        rows={"match_data":json.dumps(state,ensure_ascii=False),"snapshot":json.dumps(data,ensure_ascii=False),
              "discovered":json.dumps(up.discovered),
              "freshness":json.dumps({"last_attempt":started,"last_success":latest,"revision":revision,"hash":snap_hash,
                                     "errors":errors,"next_attempt":0,"resources":up.resource_at})}
        if raw_bundles is not None:
            rows["bundles"]=json.dumps({str(k):bundle_to_dict(v) for k,v in raw_bundles.items()},ensure_ascii=False)
        def write():
            with db._lock,db._conn:
                db._conn.executemany("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                     [(up._key(k),v) for k,v in rows.items()])
        worker=asyncio.create_task(asyncio.to_thread(write))
        cancelled=False
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled=True
            await worker
        # Publish only after successful transaction, with no intervening await.
        self.state=state; self._enabled=True
        up.snapshot=new; up.revision=revision; up.snapshot_hash=snap_hash
        up.last_success=latest; up.last_fetch=started; up.next_attempt=0
        up.changed_components=[] if same else ["match_data"]
        if raw_bundles is not None: up.bundles=raw_bundles
        if not same: up.revision_changed.set()
        if cancelled: raise asyncio.CancelledError

    async def move_events(self,actor=0):
        """Release v1.0 (BUG-46): /setevent with a ledger. A stage's ledger keeps the HLTV event its
        data came from, and every update refused another event («event_mapping_changed»): the
        owner's /setevent never took effect and the stage kept the old event's data. Now the
        ledger of every stage whose event the owner changed starts afresh at once: the old event's
        data leave the stage, the next update takes the new event (or the second source), and the
        move is in the admin journal. A change of the event the owner did not make (discovery)
        is still refused, as before."""
        if not self.state or self.damaged: return
        up=self.up
        async with up._lock:
            if up.major_key!=self.ctx.cfg.key: return
            mapping,_=up.resolve_events()
            state=copy.deepcopy(self.state); moved=[]
            for key in STAGE_KEYS:
                l=state["stages"][key]
                eid=mapping.get(key) or (mapping.get("playoffs") if key=="stage3" else None)
                if l.get("event_id") in (None,eid): continue
                moved.append((key,l["event_id"],eid))
                state["stages"][key]=empty_stage(); state["stages"][key]["changed_at"]=self.clock()
            if not moved: return
            before=up.snapshot
            new=self.build(state,moved={key for key,_,_ in moved})
            await self.commit(state,new)
        for key,old,eid in moved:
            log.info("Стадия %s: журнал источников перенесён с события HLTV %s на %s",key,old,eid)
            await self.journal("event-move",key,{"event_id":old},{"event_id":eid},"setevent",actor)
        await up._schedule_closed()
        await up._announce(before,new)

    async def journal(self,op,target,old,new,code,actor=0):
        """Release v1.0 (BUG-46, BUG-127): a change of the stage's sources in the admin journal."""
        from .admin_web import audit_event
        await audit_event(self.ctx,actor,op,target,old,new,"success",code)

    def meta(self,l,provider):
        return l["providers"].setdefault(provider,{"failures":0,"next":0,"last_attempt":0,"last_success":0,"error":None,"attempts":0})

    def fail(self,l,provider,error):
        meta=self.meta(l,provider); now=self.clock()
        previous=meta["error"]
        meta["failures"]=min(meta["failures"]+1,10)
        meta["error"]=error.kind
        meta["next"]=now+max(error.retry,self.jitter(meta["failures"],60,1800))
        if provider=="hltv":
            l["streak"]=0
            if error.kind in ("forbidden","access_blocked","hltv_failure") and hasattr(self.ctx.hltv,"cooldown_until"):
                self.ctx.hltv.cooldown_until=max(self.ctx.hltv.cooldown_until,meta["next"])
        elif error.kind in ("auth_permission","throttled","local_budget","vendor_budget"):
            self.panda_cooldown=max(self.panda_cooldown,meta["next"])
        if previous!=error.kind: log.warning("Источник %s: %s",provider,error.kind)

    def success(self,l,provider):
        meta=self.meta(l,provider); meta.update(failures=0,next=0,error=None,last_success=self.clock(),issues=[],conflicts=[],
                                               unmapped=[],classified=None,last_codes=None)

    async def primary(self,eid,bundles):
        if not eid: raise SourceError("mapping_endpoint",1800)
        try:
            page=await self.ctx.hltv.fetch_event(eid)
            if page.id!=eid: raise SourceError("invalid_identity")
            fresh=await self.ctx.hltv.fetch_matches(eid)
            results=await self.ctx.hltv.fetch_results(eid)
            if not page.teams and not fresh and not results: raise SourceError("empty_snapshot")
            if any(not m.finished or not m.winner or not m.team1 or not m.team2 for m in results):
                raise SourceError("invalid_result")
            return EventBundle(eid,page,results,[m for m in fresh if m.id not in {r.id for r in results}],self.clock())
        except HltvBlocked as exc:
            kind="forbidden" if "403" in str(exc) else "access_blocked"
            raise SourceError(kind,max(0,getattr(self.ctx.hltv,"cooldown_until",0)-self.clock())) from None
        except (HltvError,asyncio.TimeoutError,OSError):
            raise SourceError("hltv_failure",max(0,getattr(self.ctx.hltv,"cooldown_until",0)-self.clock())) from None
        except SourceError: raise
        except Exception: raise SourceError("invalid_hltv_data") from None

    async def refresh(self,force=False):
        up=self.up; now=self.clock(); cfg=self.ctx.cfg
        if self.damaged: return   # Release v1.0 (BUG-22): see load()
        if up._lock.locked(): return
        async with up._lock:
            mode=self.mode   # Release v1.0 (BUG-91): see below
            if up.major_key!=cfg.key: return
            if force and now-up.last_forced>=180: up.last_forced=now
            else: force=False
            state=self.seeded(); raw=copy.deepcopy(up.bundles)
            mapping,sources=up.resolve_events()
            if self.mode!="pandascore" and cfg.hltv_keywords and not all(k in mapping for k in ("stage1","stage2","playoffs")) and up.due(up.last_discovery,now,1800) and now>=getattr(self.ctx.hltv,"cooldown_until",0):
                up.last_discovery=now
                try:
                    await up._discover()
                    state["discovery_error"]=None
                except HltvBlocked:
                    state["discovery_error"]="access_blocked"
                except (HltvError, OSError, asyncio.TimeoutError):
                    state["discovery_error"]="discovery_failure"
                up.resource_at["discovery"]=now
                mapping,sources=up.resolve_events()
            cached={}; any_attempt=False
            # 1.4.0 fix 2: stages with a match past its scheduled start that is not LIVE yet.
            waiting=up.awaiting_live(now)
            for key in STAGE_KEYS:
                l=state["stages"][key]; old=copy.deepcopy(l)
                finished=up.snapshot.stages[key].status==FINISHED
                # Release v1.0 (BUG-27): a finished stage is checked for corrections for a day, at most
                # every half hour (see major.correcting); before, never again. A check that cannot
                # reach its source leaves the stage as it was (not «failed»); a changed result is a
                # conflict the owner sees, as before.
                recheck=finished and l.get("last_success") and not force and (self.mode=="auto" or l.get("active")==self.mode)
                if recheck and not correcting([up.snapshot.stages[key]],now): continue
                period=max(180,up.interval())
                if finished: period=max(period,CORRECTION_PERIOD)
                refused=[]
                if up.snapshot.stages[key].status==UPCOMING and not up.refresh_minutes: period=max(period,1800)
                providers=("pandascore",) if self.mode=="pandascore" else ("hltv",) if self.mode=="hltv" else ("hltv","pandascore")
                accepted=False; attempted=False; probe=False
                for provider in providers:
                    l=state["stages"][key]
                    meta=self.meta(l,provider)
                    # 1.4.0 fix 1: once per round slot of the interval (8:05:00, 8:10:00 …), see Updater.due();
                    # fix 2: every 2 minutes from a match's scheduled start until it is LIVE, see Updater.stage_due().
                    if now<meta["next"] or (not force and not up.stage_due(key,meta["last_attempt"],now,period,waiting)):
                        # 1.4.0 fix 2: a healthy HLTV that is just not due yet is not a reason to ask the
                        # backup. Before, a check between two HLTV moments went to PandaScore.
                        if provider=="hltv" and self.mode=="auto" and now>=meta["next"] and not meta["error"]: break
                        continue
                    if provider=="hltv" and now<getattr(self.ctx.hltv,"cooldown_until",0):
                        if not meta["error"]:
                            meta["error"]=state.get("discovery_error") or "cooldown"
                            meta["next"]=getattr(self.ctx.hltv,"cooldown_until",0)
                        continue
                    if provider=="pandascore" and now<self.panda_cooldown: continue
                    if provider=="pandascore" and self.mode=="auto" and (not cfg.pandascore_tournaments.get(key) or not self.ctx.settings.pandascore_api_token): continue
                    meta["last_attempt"]=now; meta["attempts"]+=1
                    attempted=any_attempt=True
                    trial=copy.deepcopy(l)
                    try:
                        if provider=="hltv":
                            eid=mapping.get(key) or (mapping.get("playoffs") if key=="stage3" else None)
                            if not eid: raise SourceError("mapping_endpoint",1800)
                            if eid not in cached: cached[eid]=await self.primary(eid,raw)
                            b=cached[eid]
                            if key in ("stage3","playoffs") and mapping.get("stage3",mapping.get("playoffs"))==mapping.get("playoffs"):
                                # Legacy combined-event classification; do not assign
                                # leftovers to playoffs before verified qualifiers.
                                hs=build_snapshot(cfg,mapping,{**raw,eid:b},prev=up.snapshot,overrides=up.overrides,
                                                  steam_bracket=up._steam_bracket(),now=now,
                                                  directory=getattr(getattr(self.ctx,"hltv",None),"directory",None)).stages[key]
                                teams={t.name:asdict(t) for t in hs.teams}
                                rows=[row_from_match(m) for m in hs.matches+hs.upcoming if m.id>0]
                            else:
                                teams={t.name:asdict(t) for t in b.page.teams}
                                rows=b.results+b.upcoming
                            if trial["event_id"] not in (None,eid): raise SourceError("event_mapping_changed",1800)
                            trial["event_id"]=eid
                            reconcile_hltv(trial,key,rows,teams,cfg)
                            # Release v1.0 (BUG-129): the start date of the stage's HLTV page, for its
                            # deadline before any match is listed (as with HLTV only, compute_lock).
                            start=getattr(b.page,"start",None)
                            if start: trial["start"]=start
                        else:
                            if not self.ctx.settings.pandascore_api_token: raise SourceError("not_configured",3600)
                            tid=cfg.pandascore_tournaments.get(key)
                            if not tid: raise SourceError("mapping_endpoint",1800)
                            result=await self.panda.fetch(cfg.key,key,tid)
                            # Persisted team IDs carry across stages. Never let an
                            # ID resolve to a different team on a later stage.
                            owner={str(k) for k in cfg.pandascore_team_ids}
                            for other in state["stages"].values():
                                for external,name in other["aliases"].items():
                                    # Release v1.0 (BUG-127): an ID the owner mapped in major.json is
                                    # decided by that mapping in every stage (panda_team), not carried.
                                    if external in owner: continue
                                    if external not in trial["aliases"]:
                                        trial["aliases"][external]=name
                                    elif trial["aliases"][external]!=name:
                                        raise SourceError("team_crosswalk_conflict")
                            reconcile_panda(trial,result,self.registry(state),cfg)
                        # Reject any new facts that create impossible record counts.
                        if not trial["matches"] and not trial["teams"]: raise SourceError("unavailable_identity")
                        # Release v1.0 (BUG-138): a result the owner put in major.json gives way to the
                        # source's report of the same meeting (major.manual_gaps). Before, that report
                        # was refused here («manual_result_overlap») and the stage stopped updating.
                        limit=8 if key=="playoffs" else 16
                        trial["roster_incomplete"]=len(trial["teams"])!=limit
                        if trial["roster_incomplete"] and any(r["match"]["finished"] for r in trial["matches"].values()):
                            issue(trial,"incomplete_scoring_roster")
                        if key!="playoffs" and not valid_swiss(trial):
                            issue(trial,"invalid_swiss_sequence")
                        # 1.5.1 (FA-02): a bracket only guessed from the schedule is no rule for the
                        # semifinals: without an official one the halves follow the semifinals, as in
                        # the snapshot (major.semifinal_halves)
                        po_stage=up.snapshot.stages["playoffs"]
                        from .intake import bracket_confirmed
                        if key=="playoffs" and not valid_playoffs(trial,po_stage.bracket if bracket_confirmed(po_stage) else None):
                            issue(trial,"invalid_playoff_sequence")
                        if trial["partial"]:
                            # Preserve old public sports data in conflicts. Partial
                            # diagnostics and accepted mappings may be reviewed later.
                            self.meta(l,provider)["issues"]=trial["issues"]
                            # Quarantine candidate diagnostics and corrections for
                            # admin review, without mutating the accepted roster/results.
                            self.meta(l,provider)["conflicts"]=trial.get("conflicts",[])
                            self.meta(l,provider)["unmapped"]=trial.get("unmapped",[])[:32]
                            note_rejection(self.meta(l,provider), key, provider, trial["issues"])
                            raise SourceError("partial_or_conflict")
                        self.success(trial,provider)
                        if provider=="hltv" and self.mode=="auto" and old.get("active")=="pandascore":
                            trial["streak"]=old.get("streak",0)+1
                            if trial["streak"]<self.ctx.settings.source_recovery_successes:
                                l["streak"]=trial["streak"]; self.success(l,provider); probe=True
                                continue
                        trial["active"]=provider; trial["failed"]=False
                        trial["last_success"]=now
                        for change in trial.get("remapped",[]):
                            if change not in old.get("remapped",[]):
                                await self.journal("source-mapping",key,
                                                   {"pandascore_team":change["provider_team_id"],"name":change["old"]},
                                                   {"pandascore_team":change["provider_team_id"],"name":change["new"]},"major.json")
                        if trial["matches"]!=old["matches"] or trial["teams"]!=old["teams"]: trial["changed_at"]=now
                        if provider=="hltv": trial["streak"]=0
                        state["stages"][key]=trial; accepted=True
                        if provider=="hltv": raw[eid]=b
                        if old.get("active")!=provider: log.info("Стадия %s: активный источник %s",key,provider)
                        break
                    except SourceError as exc: self.fail(l,provider,exc); refused.append(exc.kind)
                    finally:
                        if provider=="pandascore": await self.save_budget()   # Release v1.0 (BUG-133)
                if not accepted and attempted and not probe and not (recheck and "partial_or_conflict" not in refused):
                    state["stages"][key]["failed"]=True
            if self.ctx.cfg is not cfg: return
            # Release v1.0 (BUG-91): the owner switched the source while this update ran (the switch
            # waits for it, but not without end): its result is not written after the switch; the
            # next update asks the new source.
            if self.mode!=mode: return
            if not any_attempt and self.state: return
            up.ev_map,up.ev_sources=mapping,sources
            before=up.snapshot; new=self.build(state)
            await self.commit(state,new,raw)
            if not up._steam_task or up._steam_task.done():
                up._steam_task=asyncio.create_task(up._refresh_steam())
        # Source switches and re-fetches alone do not create group events.
        await up._schedule_closed()
        if any(before.stages[k].status!=new.stages[k].status for k in STAGE_KEYS):
            await up._announce(before,new)

    async def rebuild(self):
        up=self.up
        from .updater import snapshot_content,content_hash
        async with up._lock:
            before=up.snapshot
            if not self.state:
                # Release v1.0 (BUG-45): without a ledger (no update accepted yet, or a damaged
                # record: BUG-22) /lock, /unlock and /auto did nothing until the first accepted
                # update. The intake mode now goes on the saved snapshot at once; its sports data
                # stay as they are. Memory changes only with a successful write (BUG-89).
                if self.ctx.cfg.key!=up.major_key or before.key!=up.major_key: return
                from .intake import apply
                new=copy.deepcopy(before); apply(new,up.overrides)
                if content_hash(snapshot_content(before))==content_hash(snapshot_content(new)): return
                up.snapshot=new
                try: await up.persist(with_bundles=False)
                except BaseException:
                    up.snapshot=before; raise
            else:
                new=self.build(copy.deepcopy(self.state))
                if content_hash(snapshot_content(before))!=content_hash(snapshot_content(new)):
                    await self.commit(copy.deepcopy(self.state),new)
                else: return
        await up._schedule_closed()
        await up._announce(before,new)
