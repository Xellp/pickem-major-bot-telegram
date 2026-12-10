"""Role-checked, allowlisted admin operations. Never exposes private picks or secrets."""
from __future__ import annotations
import asyncio
import hashlib
import json
import time
import logging
import uuid
from aiohttp import web
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramMigrateToChat
from .config import STAGE_KEYS
from .major import LIVE, FINISHED, OVERRIDE_LOCKED, OVERRIDE_OPEN, SWISS_TOTAL_MATCHES
from .sharing import clean

TABS = ("overview", "tournament", "sources", "users", "groups", "system", "audit")
log = logging.getLogger(__name__)
PRESENCE_TTL = 600     # seconds a Telegram answer about one chat is reused
PRESENCE_BUDGET = 6.0  # seconds for all checks of one page of the list
PRESENCE_MAX = 512     # v1.4.0: at most this many cached answers (expired ones go first, then the oldest)
ACTIONS = ("refresh", "stage-mode", "source-mode", "interval", "backup", "notifications")

def permitted(ctx, init):
    return bool(ctx.settings.admin_web_enabled and ctx.settings.bot_token
                and ctx.is_admin(init["user"]["id"]) and
                -60 <= time.time()-int(init.get("auth_date",0)) <= ctx.settings.admin_auth_max_age)

def guard(ctx, init):
    if not permitted(ctx, init):
        raise web.HTTPForbidden()

def revision(ctx):
    up=ctx.updater
    obj=[ctx.snapshot.key, getattr(up,"revision",0), getattr(up,"overrides",{}),
         ctx.settings.match_data_mode, getattr(up,"refresh_minutes",None),
         ctx.settings.remind_before,ctx.settings.notify_stage_open]
    return hashlib.sha256(json.dumps(obj,sort_keys=True).encode()).hexdigest()[:24]

def can_open(stage):
    """Retired v1.3.0 pre-deadline gate, kept only as a diagnostic: whether the
    stage is still inside its *official* window. v1.3.1 section 10: manual OPEN
    is allowed for every configured stage; this value is never an authorization
    or mutation precondition any more."""
    return bool(stage.lock_at and time.time()<stage.lock_at and
                (not stage.steam_lock_at or time.time()<stage.steam_lock_at) and
                not stage.matches and not any(m.live for m in stage.upcoming) and
                stage.status!=FINISHED and stage.status!="upcoming" and (len(stage.teams)==16 if stage.kind=="swiss" else len(stage.teams)==8 and len(stage.bracket)==4))

def stage_dto(ctx,key):
    st=ctx.snapshot.stages[key]
    from .intake import describe
    intake=describe(st)
    return dict(key=key,title=st.title,status=st.status,open=intake["accepting"],
                # v1.3.1: manual OPEN is always available to an authorized admin.
                can_open=True,official_open=intake["official_open"],intake=intake,
                steam_lock_at=st.steam_lock_at,
                mode=getattr(ctx.updater,"overrides",{}).get(key,"auto"),
                teams=len(st.teams),matches=sum(bool(m.winner) for m in st.matches),
                total=SWISS_TOTAL_MATCHES if st.kind=="swiss" else 7,
                deadline=st.lock_at,deadline_source=st.lock_src,event_id=st.event_id,
                pandascore_event=ctx.cfg.pandascore_tournaments.get(key),
                roster=[clean(t.name,48) for t in st.teams[:16]],
                matches_detail=[{"id":m.id,"team1":clean(m.team1,48),"team2":clean(m.team2,48),
                                 "score":clean(m.score,20) if m.score else None,
                                 "winner":clean(m.winner,48) if m.winner else None,
                                 "time":m.time,"live":m.confirmed_live} for m in (st.matches+st.upcoming)[:64]])

def launch_dto(ctx):
    """v1.3.1 redacted launch/inline/group diagnostics: codes and counters only."""
    from .inline_public import capability
    from .webapp import build_id, PROTOCOL
    from .logos import registry, rejected
    enabled,reason=capability(ctx)
    svc=getattr(ctx,"inline_service",None)
    metrics=dict(getattr(svc,"metrics",{}) or {})
    count=metrics.get("count",0) or 0
    return {"build":build_id(),"protocol":PROTOCOL,"data_mode":"production",
            "inline":{"enabled":enabled,"reason":reason,"mode":ctx.settings.inline_mode,"chat_mode":ctx.settings.inline_chat_mode,
                      "supports_inline_queries":getattr(ctx,"supports_inline_queries",None),
                      "main_app":bool(getattr(ctx,"has_main_web_app",False)),"short_name":bool(ctx.settings.miniapp_short_name),
                      "stable_url":bool(getattr(ctx,"stable_url",False)),
                      "counts":{k:metrics.get(k,0) for k in ("count","handled","error","limited","dropped","cache_hit","cache_miss","fallback","read_answers","share_offers")},
                      "latency_ms_avg":round((metrics.get("latency_ms_total",0) or 0)/count,1) if count else None,
                      "latency_ms_max":round(metrics.get("latency_ms_max",0) or 0,1),
                      "kinds":dict(getattr(svc,"kinds",{}) or {}),"errors":dict(getattr(svc,"errors",{}) or {})},
            "launch":dict(getattr(ctx,"launch_diagnostics",{}) or {}),
            "logos":{"approved":len(registry()),"rejected":len(rejected()),
                     # 1.4.0 fix 3: which teams of the running Major have a logo, and the downloads.
                     **(ctx.team_logos.status(ctx.snapshot) if getattr(ctx,"team_logos",None) is not None else {})}}

async def counts(ctx):
    db=ctx.db
    # v1.3.2 fix 2: «Беседы» counts every chat the «Люди › Беседы» list shows, with the bot in
    # the chat or not (each row says «Подключена» / «Неактивна»). It used to count only chats
    # with the bot, so the tab read «Беседы · 0» above a list of three.
    # 1.4.0 fix 6: the list also shows the groups connected with the bot's card (bot_groups +
    # card_groups = groups); a card group counts while it has at least one member.
    row=(await db._q("""SELECT (SELECT count(*) FROM users) users,
            (SELECT count(*) FROM chats) bot_groups,
            (SELECT count(*) FROM inline_groups g WHERE EXISTS(SELECT 1 FROM inline_group_members m WHERE m.group_id=g.group_id)) card_groups,
            (SELECT count(*) FROM picks WHERE major=?) forecasts,
            (SELECT count(DISTINCT user_id) FROM picks WHERE major=?) predictors,
            (SELECT count(*) FROM inline_groups) inline_groups""",(ctx.cfg.key,ctx.cfg.key)))[0]
    out=dict(row)
    out["groups"]=out["bot_groups"]+out["card_groups"]
    return out

async def chat_presence(ctx, ids):
    """v1.3.2 fix 2: does Telegram still know each chat of the «Люди › Беседы» page?

    One read-only getChat per chat (nothing is sent to the chat), at most four at a time,
    answers kept for PRESENCE_TTL, the whole page within PRESENCE_BUDGET. Results:
    ok — Telegram returns the chat; migrated — a group that became a supergroup (the old ID
    no longer works), with the new ID; kicked — the bot was removed from the chat; missing —
    Telegram does not find the chat (deleted, or the bot is not in it); unknown — no answer."""
    if not hasattr(ctx, "chat_presence"):
        ctx.chat_presence = {}
    cache = ctx.chat_presence
    get_chat = getattr(ctx.bot, "get_chat", None)
    gate = asyncio.Semaphore(4)
    now = time.time()

    async def one(cid):
        hit = cache.get(cid)
        if hit and now - hit[2] < PRESENCE_TTL:
            return cid, hit[0], hit[1]
        state, new_id = "unknown", None
        if get_chat is not None:
            async with gate:
                try:
                    await asyncio.wait_for(get_chat(cid), 4)
                    state = "ok"
                except TelegramMigrateToChat as exc:
                    target = getattr(exc, "migrate_to_chat_id", None)
                    if type(target) is int and target < 0 and target != cid:
                        state, new_id = "migrated", target
                except TelegramForbiddenError:
                    state = "kicked"
                except TelegramBadRequest as exc:
                    if "not found" in str(exc).lower():
                        state = "missing"
                except (TelegramAPIError, asyncio.TimeoutError, OSError):
                    pass
        cache[cid] = (state, new_id, time.time())
        return cid, state, new_id

    prune_presence(cache, now)

    tasks = [asyncio.ensure_future(one(cid)) for cid in ids]
    done, pending = await asyncio.wait(tasks, timeout=PRESENCE_BUDGET) if tasks else (set(), set())
    for task in pending:
        task.cancel()
    out = {cid: ("unknown", None) for cid in ids}
    for task in done:
        if not task.cancelled() and task.exception() is None:
            cid, state, new_id = task.result()
            out[cid] = (state, new_id)
    prune_presence(cache, time.time())
    return out


def prune_presence(cache, now):
    """v1.4.0: the Telegram check cache stays bounded. Expired answers are dropped
    first, then the oldest ones, so a long admin session or a large list cannot
    grow memory without limit."""
    for cid in [cid for cid, hit in cache.items() if now - hit[2] >= PRESENCE_TTL]:
        cache.pop(cid, None)
    if len(cache) > PRESENCE_MAX:
        for cid, _ in sorted(cache.items(), key=lambda item: item[1][2])[: len(cache) - PRESENCE_MAX]:
            cache.pop(cid, None)


# 1.4.0 fix 6: «Люди › Беседы» lists both kinds of groups, sorted by name, so the two records of
# one Telegram group (the bot added to it, and the bot's card) stand next to each other:
# kind 0 — a chat the bot was added to (`chats`, Bot API chat_id, checked with Telegram);
# kind 1 — a group connected with the bot's card (`inline_groups`: Telegram gives the bot only an
# opaque chat_instance, never the chat_id, title or members). Each member names a card group
# when connecting it; the list shows the most common name and finds the group by any of them.
GROUP_LIST = """SELECT kind, chat_id, title, active, members FROM (
    SELECT 0 AS kind, c.chat_id AS chat_id, coalesce(c.title,'') AS title, c.active AS active,
           (SELECT count(*) FROM chat_members WHERE chat_id=c.chat_id) AS members
      FROM chats c WHERE coalesce(c.title,'') LIKE ? ESCAPE '\\'
    UNION ALL
    SELECT 1, g.group_id,
           (SELECT alias FROM inline_group_members WHERE group_id=g.group_id
              GROUP BY alias ORDER BY count(*) DESC, min(confirmed_at), alias LIMIT 1), 1,
           (SELECT count(*) FROM inline_group_members WHERE group_id=g.group_id AND consent=1)
      FROM inline_groups g WHERE EXISTS(SELECT 1 FROM inline_group_members m
                                        WHERE m.group_id=g.group_id AND m.alias LIKE ? ESCAPE '\\'))
    ORDER BY title, kind, chat_id LIMIT 21 OFFSET ?"""
CARD_NAMES = 5   # names of a card group shown in its card (most common first)


async def card_details(db, ids):
    """1.4.0 fix 6: what «Люди › Беседы» shows about card-connected groups: members in the group
    rating, connected members outside it (never joined or left), who shows forecasts, first and last connection, and the names
    the members gave the group (most common first). Counts and names only, no Telegram IDs."""
    out = {}
    if not ids:
        return out
    marks = ",".join("?" * len(ids))
    for r in await db._q(f"""SELECT m.group_id, sum(m.consent=1) AS members, sum(m.consent=0) AS outside,
            sum({db._SHARES_PICKS}) AS shares, min(m.confirmed_at) AS since, max(m.confirmed_at) AS confirmed
            FROM inline_group_members m WHERE m.group_id IN ({marks}) GROUP BY m.group_id""", ids):
        out[r["group_id"]] = {"members": r["members"] or 0, "outside": r["outside"] or 0, "shares": r["shares"] or 0,
                              "since": r["since"], "confirmed": r["confirmed"], "names": [], "name_count": 0}
    for r in await db._q(f"""SELECT group_id, alias, count(*) AS n FROM inline_group_members WHERE group_id IN ({marks})
            GROUP BY group_id, alias ORDER BY group_id, n DESC, min(confirmed_at), alias""", ids):
        item = out.get(r["group_id"])
        if item is None:
            continue
        item["name_count"] += 1
        if len(item["names"]) < CARD_NAMES:
            item["names"].append({"name": clean(r["alias"], 100), "count": r["n"]})
    return out


async def group_rows(ctx, term, page, actor=0):
    """One page of «Люди › Беседы» with the Telegram check. A group that Telegram turned
    into a supergroup is merged into the new chat (the same as when the bot sees the
    migration message), so the dead old ID leaves the list and its members move over.

    v1.4.0: opening the list changes the database only in this case, and every merge is
    written to «Журнал действий» (op chat-migrate, who opened the list, old and new chat,
    how many members moved) and to the log as a count without IDs.

    1.4.0 fix 6: rows of both kinds (GROUP_LIST); only chats the bot was added to (kind 0) are
    asked about in Telegram."""
    db = ctx.db
    for attempt in range(2):
        rows = [dict(r) for r in await db._q(GROUP_LIST, (term, term, page * 20))]
        presence = await chat_presence(ctx, [r["chat_id"] for r in rows[:20] if r["kind"] == 0])
        moved = [(cid, new_id) for cid, (state, new_id) in presence.items() if state == "migrated"]
        if not moved or attempt:
            return rows, presence
        merged = 0
        for old_id, new_id in moved:
            try:
                result = await db.migrate_chat(old_id, new_id)
            except Exception as exc:
                log.warning("Админ-панель: объединение беседы после перехода в супергруппу не выполнено (%s)", type(exc).__name__)
                await audit_event(ctx, actor, "chat-migrate", "", {"chat": str(old_id)}, {"chat": str(new_id)},
                                  "rejected", type(exc).__name__[:40])
                continue
            ctx.chat_presence.pop(old_id, None)
            merged += 1
            await journal_migration(ctx, actor, old_id, new_id, result, "ok")
        log.info("Админ-панель: %d бесед(ы) стали супергруппами, записи объединены: %d", len(moved), merged)
    return rows, presence


async def journal_migration(ctx, actor, old_id, new_id, result, code):
    """1.4.1 ADM-01: a group → supergroup merge in «Журнал действий», whichever way the bot learnt of
    it: the admin list (code ok, actor = the admin), the migration message in the group (code
    message, actor 0 = the bot itself) or a message to the old ID refused with the new one (code send).
    A repeated notice that finds nothing left to merge is not journaled."""
    result = result or {}
    if code != "ok" and not result.get("found", True):
        return
    await audit_event(ctx, actor, "chat-migrate", "", {"chat": str(old_id), **result.get("old", {})},
                      {"chat": str(new_id), **result.get("new", {})}, "success", code)


async def audit_event(ctx, actor, op, target, old, new, status, code):
    """A journal row for an action the bot takes by itself while an admin works
    (not a button press): same table, same 90-day retention and 10 000-row cap."""
    now = time.time()
    db = ctx.db
    try:
        await db._w("DELETE FROM admin_audit WHERE rowid IN (SELECT rowid FROM admin_audit WHERE at<? AND status!='running' LIMIT 100)", (now - 90 * 86400,))
        if (await db._q("SELECT count(*) FROM admin_audit"))[0][0] >= 10000:
            log.warning("Журнал действий заполнен: запись %s не добавлена", op)
            return
        await db._w("INSERT INTO admin_audit VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (str(uuid.uuid4()), int(actor or 0), op, target, json.dumps(old, ensure_ascii=False),
                     json.dumps(new, ensure_ascii=False), now, status, code, ""))
    except Exception as exc:
        log.warning("Журнал действий: запись %s не добавлена (%s)", op, type(exc).__name__)


def provider_dto(ctx):
    diag=ctx.updater.diagnostics()
    md=diag.get("match_data",{})
    out={k:diag.get(k) for k in ("last_attempt","last_success","age","next_attempt","revision","stale","effective_seconds","requested_minutes","failures")}
    out.update({k:md.get(k) for k in ("mode","source","configured","budget","requests","remaining","partial")})
    out["stages"]={}
    for key,h in md.get("stages",{}).items():
        if key not in STAGE_KEYS: continue
        out["stages"][key]={k:h.get(k) for k in ("accepted_provider","source","last_accepted","last_attempt","next_attempt","partial","stale","conflict","issues","pending","recovery","accepted","provider_health")}
        # v1.3.1: root vs derived reasons, unique affected IDs vs issue count,
        # unmapped provider teams with canonical suggestions (public sports data only).
        diag={}
        for provider,meta in (h.get("providers") or {}).items():
            if provider not in ("hltv","pandascore"):continue
            c=meta.get("classified")
            if c or meta.get("unmapped"):
                diag[provider]={"root":(c or {}).get("root",[]),"derived":(c or {}).get("derived",[]),
                                "issue_count":(c or {}).get("issue_count",0),"affected_ids":(c or {}).get("affected_ids",0),
                                "unmapped":[{k:u.get(k) for k in ("provider_team_id","name","acronym","suggestions","taken_by")} for u in (meta.get("unmapped") or [])[:16]],
                                "error":meta.get("error")}
        out["stages"][key]["diagnosis"]=diag
    return out

async def steam_dto(ctx):
    steam=ctx.steam
    queue=getattr(steam,"queue",None)
    return {"enabled":bool(steam and steam.enabled),"event_id":getattr(steam,"event_id",None),
            "jobs":await queue.store.counts(ctx.cfg.key) if queue else {},
            "last_success":await ctx.db.get_setting("steam:last_success:"+ctx.cfg.key),
            "mapping_count":len(getattr(steam,"mapping",{}) or {}),
            "issues":len(getattr(steam,"problems",[]) or [])}

async def audit_read(ctx, page, category):
    params=[]
    where=""
    # Release v1.0 (BUG-03): the owner's correction of an archived Major (maintenance archive-correct) is a tournament row;
    # the bot's own source rows, the owner's PandaScore team ID taken from major.json (BUG-127) and /setevent
    # moving a stage to another HLTV event (BUG-46), are data rows. Before, they showed under «Все» only.
    groups={"tournament":("stage-mode","archive-correct"),"sources":("refresh","source-mode","interval","source-mapping","event-move"),
            "system":("backup","notifications","chat-migrate")}
    if category in groups:
        ops=groups[category];where="WHERE op IN ("+",".join("?" for _ in ops)+")";params.extend(ops)
    rows=await ctx.db._q("SELECT id,actor,op,target,old_value,new_value,at,status,code FROM admin_audit "+where+" ORDER BY at DESC,rowid DESC LIMIT 21 OFFSET ?",(*params,page*20))
    return {"rows":[{**dict(r),"actor":str(r["actor"])} for r in rows[:20]],"more":len(rows)>20}

async def read(ctx,init,tab,query):
    guard(ctx,init)
    if tab not in TABS: raise web.HTTPNotFound()
    db=ctx.db
    from . import __version__, RELEASE_NAME
    base=dict(version=__version__,release=RELEASE_NAME,major=clean(ctx.snapshot.name,100),timezone=ctx.settings.timezone,revision=revision(ctx))
    if tab=="overview":
        base.update(counts=await counts(ctx),stage={k:v for k,v in stage_dto(ctx,ctx.snapshot.current_stage_key()).items() if k not in ("roster","matches_detail")},data=provider_dto(ctx),steam=await steam_dto(ctx),
                    storage=await asyncio.to_thread(db.storage_status),errors=len(ctx.snapshot.errors))
    elif tab=="tournament":
        base.update(stages=[stage_dto(ctx,k) for k in STAGE_KEYS],major_auto=getattr(ctx.major_auto,"enabled",None),data=provider_dto(ctx))
    elif tab=="sources":
        base.update(data=provider_dto(ctx),steam=await steam_dto(ctx))
    elif tab=="system":
        from .media_share import stats
        base.update(storage=await asyncio.to_thread(db.storage_status), pages={k:(await db._q("PRAGMA "+k))[0][0] for k in ("page_count","freelist_count","page_size")},
                    uptime=max(0,int(time.time()-ctx.started_at)),quiet=ctx.settings.group_message_mode,inline=ctx.settings.inline_chat_mode,
                    notifications=dict(open=ctx.settings.notify_stage_open,minutes=ctx.settings.remind_before//60,counts=ctx.quiet_metrics,
                                       private=await private_dto(ctx)),
                    media=await stats(ctx),steam=await steam_dto(ctx),backup_keep=db.backup_keep,
                    diagnostics=launch_dto(ctx),
                    # Release v1.0 (BUG-24, BUG-21): background tasks under supervision; damaged
                    # forecast rows the readers skip (names of tasks and counts only).
                    tasks=sup.status() if (sup:=getattr(ctx,"supervisor",None)) is not None else None,
                    damaged_picks=getattr(db,"damaged_picks_status",lambda:None)())
    else:
        try: page=int(query.get("page","0"))
        except ValueError: raise web.HTTPBadRequest()
        search=query.get("q","")
        if not 0<=page<=500 or len(search)>80: raise web.HTTPBadRequest()
        if tab=="audit":
            category=query.get("category","all")
            if category not in ("all","tournament","sources","system"):raise web.HTTPBadRequest()
            base.update(await audit_read(ctx,page,category))
        elif tab=="users":
            term="%"+search.replace("\\","\\\\").replace("%","\\%").replace("_","\\_")+"%"
            rows=await db._q("""SELECT u.user_id,u.first_name,u.last_name,u.username,u.updated_at,
                (SELECT count(*) FROM picks WHERE major=? AND user_id=u.user_id) stages,
                EXISTS(SELECT 1 FROM steam_links WHERE major=? AND user_id=u.user_id) steam,
                (SELECT count(*) FROM chat_members WHERE user_id=u.user_id)
                  +(SELECT count(*) FROM inline_group_members WHERE user_id=u.user_id) groups
                FROM users u WHERE coalesce(u.first_name,'')||' '||coalesce(u.last_name,'')||' '||coalesce(u.username,'') LIKE ? ESCAPE '\\'
                ORDER BY u.user_id LIMIT 21 OFFSET ?""",(ctx.cfg.key,ctx.cfg.key,term,page*20))
            base.update(counts=await counts(ctx),rows=[dict(id=str(r["user_id"]),name=clean((r["first_name"] or "")+" "+(r["last_name"] or ""),100) or "Игрок",
                username=clean(r["username"]),updated=r["updated_at"],stages=r["stages"],steam=bool(r["steam"]),groups=r["groups"]) for r in rows[:20]],more=len(rows)>20)
        else:
            term="%"+search.replace("\\","\\\\").replace("%","\\%").replace("_","\\_")+"%"
            rows,presence=await group_rows(ctx,term,page,int((init.get("user") or {}).get("id") or 0))
            cards=await card_details(db,[r["chat_id"] for r in rows[:20] if r["kind"]==1])
            out=[]
            for r in rows[:20]:
                if r["kind"]==1:
                    # 1.4.0 fix 6: a group connected with the bot's card.
                    out.append(dict(id=r["chat_id"],kind="card",name=clean(r["title"],100) or "Беседа",active=True,
                                    **cards.get(r["chat_id"],{"members":r["members"],"outside":0,"shares":0,"since":None,"confirmed":None,"names":[],"name_count":0})))
                else:
                    out.append(dict(id=str(r["chat_id"]),kind="chat",name=clean(r["title"],100) or "Беседа",active=bool(r["active"]),members=r["members"],quiet=ctx.settings.group_message_mode,
                                    telegram=presence.get(r["chat_id"],("unknown",None))[0]))
            base.update(counts=await counts(ctx),rows=out,more=len(rows)>20)
    if tab in ("overview","sources"):
        rows=await db._q("SELECT id,status,code,at FROM admin_audit WHERE op='refresh' ORDER BY at DESC,rowid DESC LIMIT 1")
        base["refresh_job"]=dict(rows[0]) if rows else None
    guard(ctx,init)
    return base

class Ops:
    def __init__(self):
        self.lock=asyncio.Lock()
        self.last_refresh=0
        self.last_backup=0

def ops(ctx):
    if not hasattr(ctx,"admin_ops"):ctx.admin_ops=Ops()
    return ctx.admin_ops

# 1.4.1 ADM-01: the four local settings an admin action changes. The journal row keeps the intent
# (old and new value); when the action or the outcome write fails, or the bot restarts before the
# outcome is written, the outcome is decided by comparing the intent with what is stored (and, in
# the running process, with what is in effect), never assumed. Refresh and backup are not local
# settings: a refresh stays «unknown» after a restart (no false success).
LOCAL_OPS=("stage-mode","source-mode","interval","notifications")

def major_of(op,new):
    """Release v1.0 (BUG-69): the Major a stage-mode row is about (1.5.0 writes it into new_value).
    None for every other operation and for a row written by 1.4.1 or earlier."""
    if op=="stage-mode" and isinstance(new,dict) and isinstance(new.get("major"),str):return new["major"]
    return None

async def stored_value(ctx,op,target,major=None):
    """What the database holds for a local setting, in the shape of the journal's new_value.
    Release v1.0 (BUG-69): stage-mode reads the lock of ``major`` (the row's own Major), not of the
    Major this process runs."""
    db=ctx.db
    if op=="stage-mode":
        from .intake import normalize
        return normalize(await db.get_setting(f"lock:{major or ctx.cfg.key}:{target}"))
    if op=="source-mode":
        return await db.get_setting("global:admin_source_mode")
    if op=="interval":
        raw=await db.get_setting("global:refresh_minutes")
        return int(raw) if raw is not None and str(raw).isdigit() else None
    if op=="notifications":
        raw=await db.get_setting("global:admin_notifications")
        try: return json.loads(raw) if raw else None
        except ValueError: return None
    raise ValueError(op)

def live_value(ctx,op,target):
    """What is in effect in this process (stage-mode: the intake the players' saves follow)."""
    if op=="stage-mode":
        stage=ctx.snapshot.stages.get(target)
        return getattr(stage,"intake",None) if stage is not None else None
    if op=="source-mode":return ctx.settings.match_data_mode
    if op=="interval":return getattr(ctx.updater,"refresh_minutes",None)
    if op=="notifications":return [ctx.settings.notify_stage_open,ctx.settings.remind_before//60]
    raise ValueError(op)

def intent_of(op,new):
    return new.get("mode") if op=="stage-mode" and isinstance(new,dict) else new

async def verified(ctx,op,target,new,live=True):
    """(status, code) of a local change from the facts: «success» only when the new value is stored
    (and in effect, ``live``), «rejected» when it is neither, otherwise «unknown»."""
    want=intent_of(op,new)
    major=major_of(op,new)
    # Release v1.0 (BUG-69): what is in effect in this process belongs to the Major it runs; a row
    # about another Major is judged by that Major's stored value only.
    live=live and major in (None,ctx.cfg.key)
    try:
        stored=await stored_value(ctx,op,target,major)
        now=live_value(ctx,op,target) if live else stored
    except Exception:
        return "unknown","unverifiable"
    if stored==want and now==want:return "success","verified"
    if stored!=want and now!=want:return "rejected","not_applied"
    return "unknown","partly_applied"

SWITCH_WAIT = 15   # Release v1.0 (BUG-91): seconds a source switch waits for the running update

async def mutate(ctx,init,action,body,idem=""):
    guard(ctx,init)
    if action not in ACTIONS:raise web.HTTPNotFound()
    if body.get("revision") is None or not isinstance(body["revision"],str) or body.get("confirm") is not True:
        raise web.HTTPBadRequest()
    fields={"refresh":set(),"backup":set(),"stage-mode":{"stage","mode"},"source-mode":{"mode"},"interval":{"minutes"},"notifications":{"open","minutes"}}[action]
    if set(body)!={"revision","confirm"}|fields:raise web.HTTPBadRequest()
    service=ops(ctx)
    if service.lock.locked():raise web.HTTPTooManyRequests()
    async with service.lock:
        guard(ctx,init)
        uid=init["user"]["id"]; now=int(time.time())
        opid=hashlib.sha256(f"{uid}:{action}:{idem}".encode()).hexdigest()[:32] if idem else uuid.uuid4().hex
        request_hash=hashlib.sha256(json.dumps(body,sort_keys=True,separators=(",",":")).encode()).hexdigest()
        previous=await ctx.db._q("SELECT status,code,request_hash FROM admin_audit WHERE id=?",(opid,))
        if previous:
            prior=previous[0]
            if prior["request_hash"]!=request_hash:raise web.HTTPConflict()
            if prior["status"] in ("success","queued","running","changed","unchanged","partial"):
                return {"ok":True,"status":prior["status"],"operation":opid},200
            return {"ok":False,"error":"Повтор операции не подтверждён; обновите состояние","operation":opid},409
        target="global"; old=None; new=None
        db=ctx.db; up=ctx.updater
        code="ok"; status="rejected"; setting=None
        # Safe fixed DTOs, not arbitrary input in audit.
        if body["revision"]!=revision(ctx):code="conflict"
        elif action=="stage-mode":
            key,mode=body["stage"],body["mode"]
            if type(key) is not str or key not in STAGE_KEYS or type(mode) is not str or mode not in ("auto","locked","open"): code="invalid"
            else:
                target=key; st=ctx.snapshot.stages[key]; old=getattr(up,"overrides",{}).get(key,"auto");new=mode
                # Audit context: official sports state at the time (public data only).
                from .intake import roster_ready
                # Release v1.0 (BUG-69): the row names its Major, so that a restart after a Major
                # switch judges it by that Major's lock (recover_audit), not by the next Major's.
                new={"mode":mode,"major":ctx.cfg.key,"official_status":st.status,"official_deadline":st.lock_at,
                     "steam_deadline":st.steam_lock_at,"roster_ready":roster_ready(st)}
        elif action=="source-mode":
            mode=body["mode"]
            if type(mode) is not str or mode not in ("auto","hltv","pandascore") or (mode=="pandascore" and not ctx.settings.pandascore_api_token):code="invalid"
            else:old=ctx.settings.match_data_mode;new=mode;setting=("global:admin_source_mode",mode)
        elif action=="interval":
            n=body["minutes"]
            if n is not None and (type(n) is not int or not 1<=n<=1440):code="invalid"
            else:old=getattr(up,"refresh_minutes",None);new=n
        elif action=="notifications":
            n=body["minutes"]; opening=body["open"]
            if type(opening) is not bool or type(n) is not int or not 0<=n<=1440:code="invalid"
            else:old=[ctx.settings.notify_stage_open,ctx.settings.remind_before//60];new=[opening,n];setting=("global:admin_notifications",json.dumps(new))
        elif action=="refresh":
            if now-service.last_refresh<30 or getattr(up,"next_attempt",0)>now:code="cooldown"
            elif (await db._q("SELECT count(*) FROM admin_audit WHERE op='refresh' AND status IN ('queued','running')"))[0][0]:code="cooldown"
            old=getattr(up,"revision",0)
        elif action=="backup":
            if now-service.last_backup<300:code="cooldown"
        await db._w("DELETE FROM admin_audit WHERE rowid IN (SELECT rowid FROM admin_audit WHERE at<? AND status!='running' LIMIT 100)",(now-90*86400,))
        count=(await db._q("SELECT count(*) FROM admin_audit"))[0][0]
        if count>=10000:raise web.HTTPTooManyRequests()
        await db._w("INSERT INTO admin_audit VALUES (?,?,?,?,?,?,?,?,?,?)",(opid,uid,action,target,json.dumps(old),json.dumps(new),now,"running" if code=="ok" else status,code,request_hash))
        if code!="ok":return {"ok":False,"error":"Состояние изменилось или действие недоступно","code":code,"operation":opid},409 if code in ("conflict","deadline") else 429 if code=="cooldown" else 400
        try:
            guard(ctx,init)
            if body["revision"]!=revision(ctx):raise ValueError("conflict")
            if action=="stage-mode":
                mode=new["mode"]
                await up.set_override(target, None if mode=="auto" else mode)
            elif action=="source-mode":
                # Release v1.0 (BUG-91): the switch waits for the update that is running (at most
                # SWITCH_WAIT seconds: the panel gives up after 20), so the previous source's result
                # is written before it, never after it; an update that outlives the wait leaves its
                # result unwritten (MatchDataCoordinator.refresh, Updater.refresh). The next update
                # asks the new source at once (the 3-minute limit of forced updates does not apply).
                lock=getattr(up,"_lock",None); held=False
                if lock is not None:
                    try:
                        await asyncio.wait_for(lock.acquire(),SWITCH_WAIT); held=True
                    except asyncio.TimeoutError:
                        log.info("Смена источника: обновление данных ещё идёт, его результат не будет записан")
                try:
                    await db.set_setting(*setting);ctx.settings.match_data_mode=new
                finally:
                    if held: lock.release()
                up.last_forced=0;up.trigger()
            elif action=="interval":await up.set_refresh_minutes(new)
            elif action=="notifications":
                await db.set_setting(*setting);ctx.settings.notify_stage_open=new[0];ctx.settings.remind_before=new[1]*60
            elif action=="refresh":
                service.last_refresh=now
                await db._w("UPDATE admin_audit SET status='queued',code='requested' WHERE id=?",(opid,))
                up.trigger()
                return {"ok":True,"status":"queued","operation":opid},200
            elif action=="backup":
                service.last_backup=now;await db.backup()
            status="queued" if action=="refresh" else "success"
        except asyncio.CancelledError:
            await db._w("UPDATE admin_audit SET status='unknown',code='operation_interrupted' WHERE id=?",(opid,))
            raise
        except Exception:
            # 1.4.1 ADM-01: a local setting may be stored and in effect although a later step failed
            # (waking the updater, rebuilding the stage list): the journal says what really happened.
            status,code=(await verified(ctx,action,target,new)) if action in LOCAL_OPS else ("unknown","operation_interrupted")
            if status=="success":code="verified_after_error"
            elif code!="not_applied":code="operation_interrupted"
            try:await db._w("UPDATE admin_audit SET status=?,code=? WHERE id=?",(status,code,opid))
            except Exception:log.warning("Журнал действий: итог операции %s не записан",action)
            if status=="success":return {"ok":True,"status":status,"operation":opid},200
            return {"ok":False,"error":"Операция не подтверждена. Проверьте состояние.","operation":opid},409
        try:
            await db._w("UPDATE admin_audit SET status=?,code=? WHERE id=?",(status,"requested" if status=="queued" else "ok",opid))
        except Exception:
            # 1.4.1 ADM-01: the change is made; only its outcome could not be written. The row stays
            # «running» and the next start decides it from the stored value (recover_audit).
            log.warning("Журнал действий: итог операции %s не записан, будет проверен при запуске",action)
        return {"ok":True,"status":status,"operation":opid},200

async def private_dto(ctx):
    """1.4.0 fix 10: stage notifications in private chats: subscribers, players who blocked the
    bot (turned off automatically), the queue, and what the sender did since the start."""
    counts=await ctx.db.notify_counts()
    metrics=getattr(getattr(ctx,"private_notify",None),"metrics",None) or {}
    return dict(counts,sent=metrics.get("sent",0),skipped=metrics.get("skipped",0),errors=metrics.get("errors",0))

async def load_settings(ctx):
    mode=await ctx.db.get_setting("global:admin_source_mode")
    if mode in ("auto","hltv","pandascore") and (mode!="pandascore" or ctx.settings.pandascore_api_token):ctx.settings.match_data_mode=mode
    raw=await ctx.db.get_setting("global:admin_notifications")
    if raw:
        try:
            opening,n=json.loads(raw)
            if type(opening) is bool and type(n) is int and 0<=n<=1440:
                ctx.settings.notify_stage_open=opening;ctx.settings.remind_before=n*60
        except (ValueError,TypeError):pass
    await recover_audit(ctx)

async def recover_audit(ctx):
    """Rows left «running»/«queued» by the previous process. 1.4.1 ADM-01: the latest row of a local
    setting is decided by the stored value (what this start loads); every other row, and every
    refresh or backup, becomes «unknown» as before: never a success that is not shown by the facts."""
    db=ctx.db
    rows=await db._q("SELECT rowid,id,op,target,new_value FROM admin_audit WHERE status IN ('running','queued') ORDER BY at,rowid")
    for r in rows:
        status,code="unknown","restart"
        if r["op"] in LOCAL_OPS:
            try:new=json.loads(r["new_value"])
            except (TypeError,ValueError):new=None
            major=major_of(r["op"],new)
            later=await db._q("SELECT new_value FROM admin_audit WHERE op=? AND target=? AND (at,rowid)>(SELECT at,rowid FROM admin_audit WHERE id=?)",
                              (r["op"],r["target"],r["id"]))
            if r["op"]=="stage-mode":
                # Release v1.0 (BUG-69): a stage-mode row is judged by its own Major's lock. A later row
                # about another Major does not touch that lock; a row of 1.4.1 does not say its Major
                # (the bot may have switched since), so it stays «unknown», never judged by the next one.
                later=[v for v in later if _row_major(v["new_value"]) in (None,major)]
                if major is None:later=True
            if not later:
                status,code=await verified(ctx,r["op"],r["target"],new,live=False)
                code={"verified":"recovered","not_applied":"not_applied"}.get(code,"restart")
        await db._w("UPDATE admin_audit SET status=?,code=? WHERE id=? AND status IN ('running','queued')",(status,code,r["id"]))

def _row_major(raw):
    try:return major_of("stage-mode",json.loads(raw))
    except (TypeError,ValueError):return None

def register(app):
    from .webapp import _ctx,_auth,_json,_body
    async def handle_read(request):
        ctx,init=_ctx(request),_auth(request)
        return _json({"ok":True,**await read(ctx,init,request.match_info["tab"],request.query)})
    async def handle_action(request):
        ctx,init=_ctx(request),_auth(request)
        guard(ctx,init)
        data,status=await mutate(ctx,init,request.match_info["action"],await _body(request),request.headers.get("Idempotency-Key",""))
        return _json(data,status)
    app.router.add_get("/api/admin/{tab}",handle_read)
    app.router.add_post("/api/admin/actions/{action}",handle_action)

async def claim_refresh(ctx):
    """Scheduler claims queued operations, checking current role before external work."""
    rows=await ctx.db._q("SELECT id,actor FROM admin_audit WHERE op='refresh' AND status='queued' ORDER BY at LIMIT 1")
    if not rows:return None
    row=rows[0]
    if not ctx.settings.admin_web_enabled or not ctx.is_admin(row["actor"]):
        await ctx.db._w("UPDATE admin_audit SET status='rejected',code='revoked' WHERE id=?",(row["id"],))
        return False
    await ctx.db._w("UPDATE admin_audit SET status='running',code='refreshing' WHERE id=?",(row["id"],))
    return row["id"]

async def finish_refresh(ctx,job,previous_rev,previous_success,error=False):
    if not job:return
    d=ctx.updater.diagnostics()
    if error:status="unknown";code="refresh_failed"
    elif (d.get("match_data") or {}).get("partial"):status="partial";code="last_good"
    elif d.get("last_success",0)>previous_success:
        status="changed" if d.get("revision")!=previous_rev else "unchanged";code="ok"
    elif d.get("next_attempt",0)>time.time():status="rejected";code="cooldown"
    else:status="unknown";code="no_confirmed_update"
    await ctx.db._w("UPDATE admin_audit SET status=?,code=? WHERE id=?",(status,code,job))
