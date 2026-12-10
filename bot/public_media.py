"""Pictures for the public inline cards (1.3.1 fix 5, every card since 1.4.0 fix 8).

Since 1.4.0 fix 8 «Chat Cards» every public card (stage, matches, LIVE, results, rules,
invite and group) is sent as a picture in the «Графит» style when card pictures are
enabled (SHARE_IMAGE_ENABLED and SHARE_MEDIA_CHAT_ID). The inline answer only reads the
in-memory map of ready Telegram file IDs, so it never waits for rendering, upload or the
database. A missing picture is prepared in a background task through the same private
service channel and cache table as the personal share card, under owner 0 (public, no
personal data), and the worker prepares the pictures of the current data every minute.
Until the picture is ready, and whenever anything fails, the text card is sent.

The picture draws only what changes with the matches (teams, W–L, matches, statuses,
logos). The data time («Данные на …») and the stale warning are in the caption, so a data
refresh that changes nothing visible reuses the same picture.
"""
from __future__ import annotations

import asyncio
import html
import logging
import time
from collections import Counter, OrderedDict

from .card_renderer import PUBLIC_DESIGN, render_public, stakes_text
from .compact import clock, date_parts, day_label, deadline, public_matches, score_parts, short

log = logging.getLogger(__name__)
OWNER = 0
# Inline card key -> picture kind.
CARDS = {"open": "invite", "share": "invite", "group_connect": "group", "stage": "stage",
         "matches": "matches", "live": "live", "results": "results", "rules": "rules"}
KINDS = ("invite", "group", "stage", "matches", "live", "results", "rules")
DATA_CARDS = ("stage", "matches", "live", "results")
TITLES = {"invite": "CS2 Pick’em", "group": "Pick’em для беседы", "rules": "Правила Pick’em"}
RETRY = 600
MAX_READY = 48
# 1.4.1 MED-01: a ready picture is checked against its share_media row (SHARE_CACHE_DAYS, row cap)
# at most this long after the last check; meanwhile it is still answered (no text gap).
READY_CHECK = 3600
# 1.4.1 MED-01: a picture Telegram refused is made again after 60 s, 4 min, 16 min, then hourly.
REJECT_RETRY = (60, 240, 960, 3600)
WARM_EVERY = 60
FILE_ERRORS = ("wrong file identifier", "wrong file_id", "file reference", "file_id_invalid", "file identifier")
LAST = "Это последний матч стадии."


def major_name(ctx):
    return short(ctx.snapshot.name, 48) or "CS2 Major"


def name(value):
    """A team name as the public cards and their logo map write it."""
    return short(value, 40)


def stage_state(st, now):
    if st is None:
        return "unknown"
    if st.is_open(now):
        return "open"
    if st.status == "finished":
        return "finished"
    if st.status in ("open", "live"):
        return "closed"
    return "waiting"


def stakes(st, m):
    """What a match decides: Swiss from both records, play-offs from the round."""
    if st is None or m is None:
        return None
    if st.kind != "playoffs":
        return stakes_text(st.record(m.team1), st.record(m.team2))
    pair = {m.team1, m.team2}
    if any(set(p) == pair for p in st.bracket or []):
        return "Победитель выходит в полуфинал."
    po = st.po or {}
    if any(all(p) and set(p) == pair for p in po.get("sf_pairs") or []):
        return "Победитель выходит в финал."
    finalists = po.get("sf") or []
    if len(finalists) == 2 and all(finalists) and set(finalists) == pair:
        return "Финал: победитель становится чемпионом."
    return None


def facts(snap, st, tz, now, stale, threshold=5):
    """Everything the public cards show, from the snapshot only (no I/O). Matches are the
    snapshot's own objects; the text cards and the picture payloads both read this."""
    f = {"major": short(snap.name, 48) or "CS2 Major", "stage": short(st.title, 45) if st else "",
         "format": st.kind if st and st.kind in ("swiss", "playoffs") else "", "threshold": threshold,
         "state": stage_state(st, now), "lock": "", "teams": [], "records": [], "live": [], "upcoming": [],
         "results": [], "played": 0, "total": 0, "last": False}
    if st is None:
        return f
    from .major import SWISS_TOTAL_MATCHES
    live, upcoming, results = public_matches(st, now, stale)
    total = 7 if st.kind == "playoffs" else SWISS_TOTAL_MATCHES
    f.update(lock=deadline(st.lock_at, tz) if st.lock_at else "",
             teams=[name(t.name) for t in st.teams],
             records=sorted(([name(t.name), *[int(x) for x in (list(st.record(t.name)) + [0, 0])[:2]]] for t in st.teams),
                            key=lambda r: r[0].casefold()),
             live=sorted(live, key=lambda m: (m.time or 0, m.id)), upcoming=upcoming,
             results=list(reversed(results)), played=min(len(results), total), total=total)
    f["last"] = len(live) == 1 and not upcoming and len(results) == total - 1
    return f


def winner_line(m):
    """(winner, «2:1» from the winner's side or «», loser) of a finished match."""
    loser = m.team2 if m.winner == m.team1 else m.team1
    parts = score_parts(m.score)
    if parts and m.winner == m.team2:
        parts = parts[::-1]
    return m.winner, (f"{parts[0]}:{parts[1]}" if parts else ""), loser


def _days(matches, tz, limit):
    days = []
    for m in matches[:limit]:
        label, at = day_label(m.time, tz), clock(m.time, tz)
        if not label or not at:
            continue
        if not days or days[-1]["label"] != label:
            days.append({"label": label, "rows": []})
        days[-1]["rows"].append([name(m.team1), name(m.team2), at])
    return days


def _find(st, a, b):
    want = {a, b}
    for m in list(st.matches) + list(st.upcoming):
        if {m.team1, m.team2} == want:
            return m
    return None


def _box(st, f, tz, now, a, b, hints=(None, None)):
    """One play-off match of the bracket picture: rows [name, score, won, known]."""
    m = _find(st, a, b) if a and b else None
    rows = [[name(t), None, None, True] if t else [hint or "уточняется", None, None, False]
            for t, hint in zip((a, b), hints)]
    state, when = "tbd", ""
    if m and m.winner in (m.team1, m.team2):
        state = "result"
        parts = score_parts(m.score)
        for row, team in zip(rows, (a, b)):
            row[2] = team == m.winner
            if parts:
                row[1] = parts[0] if team == m.team1 else parts[1]
    elif m and any(x.id == m.id for x in f["live"]):
        state = "live"
    elif m:
        state = "upcoming"
        p = date_parts(m.time, tz) if m.time and m.time > now else None
        when = f"{p[0]}, {p[1]} {p[2]}" if p else ""
    return {"rows": rows, "state": state, "when": when}


def bracket(st, f, tz, now):
    """Quarter-finals, semi-finals and the final for the stage picture and text."""
    pairs = [list(p)[:2] for p in (st.bracket or [])][:4]
    po = st.po or {}
    qf = [_box(st, f, tz, now, p[0], p[1]) for p in pairs]
    def either(pair):
        return f"{name(pair[0])} или {name(pair[1])}" if pair and all(pair) else None
    sf_pairs = (list(po.get("sf_pairs") or []) + [[None, None], [None, None]])[:2]
    sf = []
    for i, pair in enumerate(sf_pairs):
        pair = (list(pair) + [None, None])[:2]
        hints = [either(pairs[2 * i + j]) if len(pairs) > 2 * i + j else None for j in range(2)]
        sf.append(_box(st, f, tz, now, pair[0], pair[1], hints))
    finalists = (list(po.get("sf") or []) + [None, None])[:2]
    hints = [either([p for p in sf_pairs[j]]) if all(sf_pairs[j]) else None for j in range(2)]
    final = _box(st, f, tz, now, finalists[0], finalists[1], hints)
    return qf, sf, final


def logo_refs(st, names, major_key):
    """Logo of each drawn team by content (1.4.0 fix 3 rules, as the personal share card)."""
    if st is None or not names:
        return {}
    from .logos import registry
    from .team_logos import sha_for
    approved = registry()
    refs = {}
    for team in st.teams:
        label = name(team.name)
        if label not in names or not (type(team.id) is int and 0 < team.id < 2**31):
            continue
        if team.id in approved:
            refs[label] = {"png": team.id}
        else:
            sha = sha_for(team.id, major_key)
            if sha:
                refs[label] = {"webp": sha}
    return refs


def payload(ctx, card, stage, now=None, stale=False, f=None):
    """Everything drawn on the picture of one card, or None when this card has no picture
    now (no stage, nothing to show). The cache key is derived from it, so it holds no
    update time: the same data gives the same picture."""
    now = time.time() if now is None else now
    f = f or facts(ctx.snapshot, stage, ctx.tz, now, stale, ctx.cfg.pass_threshold)
    body = {"card": card, "design": PUBLIC_DESIGN, "major": f["major"], "published_at": 0}
    names = set()
    if card == "group":
        return body
    if card == "rules":
        body["threshold"] = f["threshold"]
        return body
    if card == "invite":
        body.update(stage=f["stage"], state=f["state"], lock=f["lock"] if f["state"] == "open" else "")
        return body
    if stage is None:
        return None
    body.update(stage=f["stage"], format=f["format"])
    if card == "stage":
        body["state"] = f["state"]
        if f["state"] in ("open", "waiting"):
            body.update(lock=f["lock"] if f["state"] == "open" else "", teams=f["teams"], threshold=f["threshold"])
            names.update(f["teams"])
        elif f["format"] == "playoffs":
            qf, sf, final = bracket(stage, f, ctx.tz, now)
            body.update(qf=qf, sf=sf, final=final, played=f["played"], total=f["total"])
            names.update(r[0] for b in qf + sf + [final] for r in b["rows"] if r[3])
        else:
            body.update(records=f["records"], played=f["played"], total=f["total"],
                        live=sorted({name(t) for m in f["live"] for t in (m.team1, m.team2)}, key=str.casefold))
            names.update(r[0] for r in f["records"])
    elif card == "matches":
        if not f["live"] and not f["upcoming"]:
            return None
        live = f["live"][:4]
        notes = []
        if len(f["live"]) == 1:
            s = stakes(stage, f["live"][0])
            notes = ([LAST] if f["last"] else []) + ([s] if s else [])
        body.update(live=[[name(m.team1), name(m.team2)] for m in live], days=_days(f["upcoming"], ctx.tz, 6),
                    notes=notes, played=f["played"], total=f["total"])
        names.update(t for row in body["live"] for t in row)
        names.update(t for d in body["days"] for r in d["rows"] for t in r[:2])
    elif card == "live":
        if f["live"]:
            ms = []
            for m in f["live"][:3]:
                at = date_parts(m.time, ctx.tz)
                ms.append({"t1": name(m.team1), "t2": name(m.team2), "since": f"с {at[1]} {at[2]}" if at else ""})
            s = stakes(stage, f["live"][0]) if len(f["live"]) == 1 else None
            body.update(matches=ms, notes=([s] if s else []) + (["Последний матч стадии."] if f["last"] else []))
            names.update(t for m in ms for t in (m["t1"], m["t2"]))
        elif f["upcoming"]:
            body.update(matches=[], days=_days(f["upcoming"], ctx.tz, 4), played=f["played"], total=f["total"])
            names.update(t for d in body["days"] for r in d["rows"] for t in r[:2])
        else:
            return None
    elif card == "results":
        if not f["results"]:
            return None
        days = []
        for m in f["results"][:5]:
            label = day_label(m.time, ctx.tz) or ""
            parts = score_parts(m.score)
            if not days or days[-1]["label"] != label:
                days.append({"label": label, "rows": []})
            days[-1]["rows"].append([name(m.team1), name(m.team2), f"{parts[0]}:{parts[1]}" if parts else "", name(m.winner)])
        body.update(days=days, played=f["played"], total=f["total"], live=len(f["live"]))
        names.update(t for d in days for r in d["rows"] for t in r[:2])
    else:
        return None
    body["_logos"] = logo_refs(stage, names, ctx.snapshot.key)
    return body


def vs(m):
    return f"{name(m.team1)} — {name(m.team2)}"


def headline(card, f, tz):
    """The first caption line of a picture (plain text, escaped by the caller)."""
    if card == "invite":
        return ("CS2 Pick’em", f["major"])
    if card == "group":
        return ("Pick’em для беседы", f["major"])
    if card == "rules":
        return ("Правила Pick’em", f["major"])
    stage = f["stage"] or "Стадия"
    if card == "stage":
        if f["state"] == "open":
            return (stage, f"приём до {f['lock']}" if f["lock"] else "приём открыт")
        if f["state"] == "waiting":
            return (stage, "приём ещё не открыт")
        if f["state"] == "finished":
            return (stage, "стадия завершена")
        return (stage, f"сыграно {f['played']} из {f['total']} матчей")
    if card == "matches":
        if f["live"]:
            return (f"Матчи · {stage}", "\nСейчас LIVE: " + ", ".join(vs(m) for m in f["live"][:3]))
        m = f["upcoming"][0] if f["upcoming"] else None
        p = date_parts(m.time, tz) if m else None
        return (f"Матчи · {stage}", f"\nСледующий: {p[0]}, {p[1]} {p[2]} · {vs(m)}" if p else "")
    if card == "live":
        if f["live"]:
            more = len(f["live"]) - 1
            return ("LIVE", vs(f["live"][0]) + (f" и ещё {more}" if more else ""))
        return ("Сейчас матчей нет", stage)
    if card == "results":
        if not f["results"]:
            return (f"Результаты · {stage}", "")
        w, score, l = winner_line(f["results"][0])
        return (f"Результаты · {stage}", "\nПоследний: " + " ".join(x for x in (name(w), score, name(l)) if x))
    return (stage, "")


def caption(ctx, card, f, stale, data_time=None, now=None):
    """HTML caption under the picture: what the card says, then the data time or the stale
    warning (never on the picture itself)."""
    from .compact import data_line
    head, tail = headline(card, f, ctx.tz)
    text = f"<b>{html.escape(head)}</b>"
    if tail:
        text += ("" if tail.startswith("\n") else " · ") + html.escape(tail)
    data_card = card in DATA_CARDS and not (card == "stage" and f["state"] in ("open", "waiting"))
    if stale and (card in DATA_CARDS or card == "invite"):
        text += "\n" + html.escape(data_line(data_time, ctx.tz, True, now))
    elif data_card and data_time:
        line = data_line(data_time, ctx.tz, False)
        if line:
            text += f"\n<i>{html.escape(line)}</i>"
    return text[:1024]


class PublicCards:
    def __init__(self):
        self.ready = OrderedDict()   # cache key -> Telegram file ID
        self.checked = {}            # cache key -> monotonic time its share_media row was last seen (1.4.1)
        self.pending = set()
        self.retry_at = {}
        self.rejected = OrderedDict()   # cache key -> (refusals, monotonic time of the last one) (1.4.1)
        self.tasks = set()
        self.metrics = Counter()

    def _prune(self):
        """1.4.1 MED-01: «retry after» marks whose time has passed carry nothing; data changes make
        new cache keys, so without this the marks of a long outage stayed for good."""
        now = time.monotonic()
        if len(self.retry_at) > MAX_READY:
            for key in [k for k, t in self.retry_at.items() if t <= now]:
                del self.retry_at[key]
        while len(self.retry_at) > 4 * MAX_READY:             # still failing everywhere: keep the latest
            self.retry_at.pop(min(self.retry_at, key=self.retry_at.get))

    def key(self, ctx, body):
        from .media_share import key_for
        return key_for(ctx, OWNER, body)

    def photo(self, ctx, key, stage, stale, now=None, data_time=None, f=None):
        """(file_id, caption) for a ready picture, else None. Never blocks: a missing
        picture is scheduled for background preparation and the text card is used."""
        from .media_share import enabled
        card = CARDS.get(key)
        if not card or not enabled(ctx):
            return None
        now = time.time() if now is None else now
        f = f or facts(ctx.snapshot, stage, ctx.tz, now, stale, ctx.cfg.pass_threshold)
        body = payload(ctx, card, stage, now, stale, f)
        if body is None:
            return None
        cache_key = self.key(ctx, body)
        file_id = self.ready.get(cache_key)
        if file_id:
            self.ready.move_to_end(cache_key)
            self.metrics["hits"] += 1
            if time.monotonic() - self.checked.get(cache_key, 0) >= READY_CHECK:
                self.schedule(ctx, cache_key, body)       # 1.4.1: still answered while it is checked
            return file_id, caption(ctx, card, f, stale, data_time, now)
        self.metrics["misses"] += 1
        self.schedule(ctx, cache_key, body)
        return None

    def schedule(self, ctx, cache_key, body):
        if cache_key in self.pending or time.monotonic() < self.retry_at.get(cache_key, 0):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self.pending.add(cache_key)
        task = loop.create_task(self.prepare(ctx, cache_key, body))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def prepare(self, ctx, cache_key, body):
        from .media_share import service as media
        self.pending.add(cache_key)
        try:
            file_id = await media(ctx).lookup(ctx, OWNER, cache_key)
            if file_id:
                # 1.4.1 MED-01: answers come from memory and never touch the row; the check marks it
                # used, so the row cap (oldest «used» first) does not evict a picture in daily use.
                await ctx.db._w("UPDATE share_media SET used=? WHERE cache_key=? AND owner=?",
                                (int(time.time()), cache_key, OWNER))
            else:
                async def authorize():
                    return None
                got, file_id = await media(ctx).get(ctx, OWNER, body, authorize, renderer=render_public)
                if got != cache_key:
                    raise RuntimeError("cache key mismatch")
                self.metrics["uploads"] += 1
            self.ready[cache_key] = file_id
            self.ready.move_to_end(cache_key)
            self.checked[cache_key] = time.monotonic()
            while len(self.ready) > MAX_READY:
                self.checked.pop(self.ready.popitem(last=False)[0], None)
            self.retry_at.pop(cache_key, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.metrics["failures"] += 1
            self.retry_at[cache_key] = time.monotonic() + RETRY
            self._prune()
            if cache_key in self.ready:
                # 1.4.1: a check of a ready picture failed (database, channel): it stays in use and
                # is checked again after RETRY, not on every answer.
                self.checked[cache_key] = time.monotonic() - READY_CHECK + RETRY
            log.warning("Картинка публичной карточки не подготовлена, отправляется текст")
        finally:
            self.pending.discard(cache_key)

    def forget(self, ctx, file_id):
        """Telegram rejected a cached file ID: drop it and prepare a new picture later."""
        for cache_key in [k for k, v in self.ready.items() if v == file_id]:
            self.ready.pop(cache_key, None)
            self.checked.pop(cache_key, None)
            # 1.4.1 MED-01: refused again and again (whatever the cause): longer pauses, not a new
            # render and upload every minute. A refusal more than a day after the last one starts over.
            now = time.monotonic()
            count, last = self.rejected.pop(cache_key, (0, now))
            count = 1 if now - last > 86400 else count + 1
            self.rejected[cache_key] = (count, now)
            while len(self.rejected) > MAX_READY:
                self.rejected.popitem(last=False)
            self.retry_at[cache_key] = now + REJECT_RETRY[min(count, len(REJECT_RETRY)) - 1]
            self._prune()
            self.metrics["rejected"] += 1
            try:
                task = asyncio.get_running_loop().create_task(ctx.db._w(
                    "DELETE FROM share_media WHERE cache_key=? AND owner=?", (cache_key, OWNER)))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
            except RuntimeError:
                pass

    async def warm(self, ctx, now=None):
        """Prepare the pictures of the current data ahead of the first inline query."""
        from .inline_public import capability, stale_state
        from .media_share import enabled
        if not enabled(ctx) or not capability(ctx)[0]:
            return
        now = time.time() if now is None else now
        snap = ctx.snapshot
        stage = snap.stages.get(snap.current_stage_key())
        stale = stale_state(ctx, snap)[0]
        f = facts(snap, stage, ctx.tz, now, stale, ctx.cfg.pass_threshold)
        for card in KINDS:
            body = payload(ctx, card, stage, now, stale, f)
            if body is None:
                continue
            cache_key = self.key(ctx, body)
            if cache_key in self.ready or cache_key in self.pending or time.monotonic() < self.retry_at.get(cache_key, 0):
                continue
            await self.prepare(ctx, cache_key, body)


def service(ctx):
    if getattr(ctx, "public_card_service", None) is None:
        ctx.public_card_service = PublicCards()
    return ctx.public_card_service


async def worker(ctx):
    while True:
        try:
            await service(ctx).warm(ctx)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Подготовка картинок публичных карточек не удалась; повтор позже")
        await asyncio.sleep(WARM_EVERY)
