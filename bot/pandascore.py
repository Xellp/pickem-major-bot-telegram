"""Bounded server-side REST reader. No API payload or credential in diagnostics."""
from __future__ import annotations

import asyncio
import json
import hashlib
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

import aiohttp

from .network import retry_after

BASE = "https://api.pandascore.co"
PAGE_SIZE = 100
MAX_PAGES = 10
MAX_BODY = 4 * 1024 * 1024


class SourceError(Exception):
    def __init__(self, kind: str, retry: float = 0):
        super().__init__(kind)
        self.kind = kind
        self.retry = retry


@dataclass(frozen=True)
class ExternalTeam:
    id: int
    name: str
    acronym: str = ""


@dataclass(frozen=True)
class NormalizedMatch:
    external_id: int
    teams: tuple[ExternalTeam, ...]
    status: str
    start: float | None
    original_start: float | None
    winner: int | None
    scores: dict[int, int]
    bo: int | None
    role: str | None = None


@dataclass
class StageFetchResult:
    provider: str
    major_key: str
    stage_key: str
    competition_id: int
    started_at: float
    fetched_at: float
    matches: list[NormalizedMatch] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    complete: bool = True


class MatchProvider(Protocol):
    async def fetch(self, major: str, stage: str, tournament: int) -> StageFetchResult: ...


def integer(v):
    return type(v) is int and v > 0


def header_number(text):
    """Release v1.0 (BUG-134): a whole number written with the digits 0-9 only, else None. Before,
    str.isdigit() let «²» through and int() raised ValueError out of the update step. 1.5.1 (FA-19,
    Xel's #134 and A19): at most 9 digits; int() of more than 4300 digits raised ValueError too."""
    if isinstance(text, str):
        text = text.strip()
    return int(text) if isinstance(text, str) and 1 <= len(text) <= 9 and text.isascii() and text.isdigit() else None


def timestamp(v):
    if v is None:
        return None
    if not isinstance(v, str): raise ValueError
    dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    if dt.tzinfo is None: raise ValueError
    return dt.timestamp()


def normalize(row: dict, tournament: int) -> NormalizedMatch:
    if not integer(row.get("id")) or type(row.get("tournament_id")) is not int or row["tournament_id"] != tournament:
        raise ValueError("identity")
    status = {"not_started":"scheduled","running":"live","finished":"completed",
              "postponed":"postponed","canceled":"canceled"}.get(row.get("status"),"unknown")
    opponents = row.get("opponents")
    if opponents is None: opponents = []
    if not isinstance(opponents,list) or len(opponents)>2: raise ValueError("opponents")
    teams = []
    for item in opponents:
        if not isinstance(item,dict): raise ValueError("opponent")
        t = item.get("opponent")
        if t is None: continue
        if not isinstance(t,dict) or not integer(t.get("id")) or not isinstance(t.get("name"),str) or not t["name"].strip() or len(t["name"])>160:
            raise ValueError("team")
        if item.get("type") not in (None,"Team"): raise ValueError("type")
        acronym=t.get("acronym")
        teams.append(ExternalTeam(t["id"],t["name"].strip(),acronym if isinstance(acronym,str) else ""))
    ids={t.id for t in teams}
    if len(ids)!=len(teams): raise ValueError("team collision")
    scores={}
    results=row.get("results")
    if results is None: results=[]
    if not isinstance(results,list): raise ValueError("results")
    for result in results:
        if not isinstance(result,dict) or not integer(result.get("team_id")) or result["team_id"] not in ids or result["team_id"] in scores:
            raise ValueError("score identity")
        score=result.get("score")
        if score is None: continue
        if type(score) is not int or score<0 or score>3: raise ValueError("score")
        scores[result["team_id"]]=score
    bo=row.get("number_of_games")
    if type(bo) is not int or bo not in (1,3,5): bo=None
    if bo and any(s>bo//2+1 for s in scores.values()): raise ValueError("BO")
    winner=row.get("winner_id")
    if winner is not None and (not integer(winner) or winner not in ids): raise ValueError("winner")
    if status=="completed":
        if len(ids)!=2 or winner not in ids or row.get("forfeit"):
            raise ValueError("unverified completion")
        if len(scores)==2:
            loser=next(i for i in ids if i!=winner)
            if scores[winner]<=scores[loser] or (bo and scores[winner]!=bo//2+1):
                raise ValueError("winner score")
        elif scores:
            raise ValueError("partial result")
    else:
        winner=None  # canceled/forfeit intentionally never scores automatically
    start=timestamp(row.get("begin_at"))
    original=timestamp(row.get("original_scheduled_at"))
    scheduled=timestamp(row.get("scheduled_at")); timestamp(row.get("end_at"))
    if start is None:
        # Release v1.0 (BUG-80): a match with no begin_at yet starts at its scheduled_at. Before,
        # that time was read and dropped, so such a match had no start time at all.
        start=scheduled
    return NormalizedMatch(row["id"],tuple(teams),status,start,original,winner,scores,bo)


class PandaScoreProvider:
    def __init__(self, token: str | None, timeout=15, budget=1000, *, clock=time.time, session=None):
        self._token=token
        self.timeout=timeout
        self.budget=max(1,int(budget*0.8))
        self.clock=clock
        self.session=session
        self.attempts: list[float]=[]
        self.remaining: int | None=None
        self.vendor_reset=0.0
        self._lock=asyncio.Lock()

    def trim(self):
        self.attempts=[t for t in self.attempts if t>self.clock()-3600]

    async def close(self):
        if self.session is not None:
            await self.session.close()
            self.session=None

    async def _page(self,tournament,page):
        self.trim()
        if len(self.attempts)>=self.budget:
            raise SourceError("local_budget",max(1,self.attempts[0]+3600-self.clock()))
        if self.remaining==0 and self.clock()<self.vendor_reset:
            raise SourceError("vendor_budget",self.vendor_reset-self.clock())
        if not self._token: raise SourceError("not_configured",3600)
        if self.session is None:
            self.session=aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout),
                                               connector=aiohttp.TCPConnector(limit=2,limit_per_host=1))
        self.attempts.append(self.clock())
        try:
            async with self.session.get(f"{BASE}/tournaments/{tournament}/matches",
                  params={"per_page":PAGE_SIZE,"page":page},headers={"Authorization":"Bearer "+self._token,"Accept":"application/json"},
                  allow_redirects=False) as response:
                status=response.status
                remaining=header_number(response.headers.get("X-Rate-Limit-Remaining"))
                if remaining is not None:
                    self.remaining=remaining
                    if not self.remaining: self.vendor_reset=self.clock()+3600
                if status in (401,403): raise SourceError("auth_permission",3600)
                if status==404: raise SourceError("mapping_endpoint",1800)
                if status==429: raise SourceError("throttled",max(60,retry_after(response.headers.get("Retry-After"))))
                if status>=500: raise SourceError("transient",retry_after(response.headers.get("Retry-After")))
                if status!=200: raise SourceError("http_status")
                if response.content_type!="application/json": raise SourceError("invalid_content")
                raw=bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    raw.extend(chunk)
                    if len(raw)>MAX_BODY: raise SourceError("body_limit")
                data=json.loads(raw)
                if not isinstance(data,list) or len(data)>PAGE_SIZE or any(not isinstance(r,dict) for r in data):
                    raise SourceError("invalid_schema")
                return data,response.headers
        except SourceError: raise
        except (asyncio.TimeoutError,aiohttp.ClientError,OSError): raise SourceError("network_timeout") from None
        except (ValueError,UnicodeError): raise SourceError("invalid_json") from None

    async def fetch(self,major,stage,tournament):
        if not integer(tournament): raise SourceError("mapping_endpoint",1800)
        async with self._lock:
            started=self.clock(); all_rows={}; matches=[]; warnings=[]; expected_total=None
            for page in range(1,MAX_PAGES+1):
                rows,headers=await self._page(tournament,page)
                new=0
                for row in rows:
                    mid=row.get("id")
                    if not integer(mid) or type(row.get("tournament_id")) is not int or row["tournament_id"]!=tournament:
                        raise SourceError("invalid_identity")
                    digest=hashlib.sha256(json.dumps(row,sort_keys=True,ensure_ascii=True,separators=(",",":")).encode()).digest()
                    if mid in all_rows:
                        if digest!=all_rows[mid]: raise SourceError("duplicate_conflict")
                    else:
                        all_rows[mid]=digest; new+=1
                        try: m=normalize(row,tournament)
                        except (ValueError,TypeError,AttributeError,OverflowError):
                            if len(warnings)<200: warnings.append("malformed_match")
                            continue
                        matches.append(m)
                        if m.status=="unknown" and len(warnings)<200: warnings.append("unknown_status")
                if rows and not new: raise SourceError("repeated_page")
                reported_page=headers.get("X-Page")
                if reported_page is not None and header_number(reported_page)!=page:
                    raise SourceError("invalid_pagination")
                total=headers.get("X-Total")
                if total is not None:
                    total=header_number(total)       # Release v1.0 (BUG-134): «²» is no number
                    if total is None or total<len(all_rows): raise SourceError("invalid_pagination")
                    if expected_total is not None and expected_total!=total: raise SourceError("invalid_pagination")
                    expected_total=total
                more='rel="next"' in headers.get("Link","")
                # Follow numeric pages only, never untrusted Link URLs.
                if not more and len(rows)<PAGE_SIZE:
                    if expected_total is not None and len(all_rows)!=expected_total: raise SourceError("truncated_page")
                    break
                if not rows: raise SourceError("truncated_page")
            else: raise SourceError("pagination_limit")
            if not all_rows: raise SourceError("empty_snapshot")
            if not matches: raise SourceError("invalid_schema")
            return StageFetchResult("pandascore",major,stage,tournament,started,self.clock(),matches,warnings,not warnings)
