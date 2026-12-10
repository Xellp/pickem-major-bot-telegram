"""Веб-сервер: отдаёт Mini App и API для неё."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import re
import time
import traceback
import weakref
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import web

from .auth import AuthError, validate_init_data
from . import inline_groups, perf
from .config import BASE_DIR, STAGE_KEYS
from .scoring import PickError, PickConflict
from .service import chat_participants, confirmed_member, submit_picks
from .state_json import build_state, group_chat_id, group_json, match_url, official_json
from .steam import SteamError
from .storage import failure_kind
from .sharing import ShareError, service as share_service, get_shared, allowed as share_allowed, TOKEN as SHARE_TOKEN

if TYPE_CHECKING:  # pragma: no cover
    from .context import AppContext

log = logging.getLogger(__name__)

WEBAPP_DIR = BASE_DIR / "webapp"
CTX_KEY = web.AppKey("ctx", object) if hasattr(web, "AppKey") else "ctx"
INIT_KEY = web.RequestKey("verified_init",dict) if hasattr(web,"RequestKey") else "verified_init"


def _ctx(request: web.Request) -> "AppContext":
    return request.app[CTX_KEY]  # type: ignore[index]


def _finite(data: Any) -> Any:
    """Release v1.0 (BUG-121): the same data with every infinite or NaN number as null."""
    if isinstance(data, float):
        return data if data == data and data not in (float("inf"), float("-inf")) else None
    if isinstance(data, dict):
        return {k: _finite(v) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [_finite(v) for v in data]
    return data


def _dumps(data: Any) -> str:
    """Release v1.0 (BUG-121): an answer of the server never holds Infinity or NaN, which JSON does
    not know and the Mini App cannot read (a deadline of 1e309 in major.json made the whole state
    unreadable). Such a number goes out as null; the usual answer costs nothing extra."""
    try:
        return json.dumps(data, ensure_ascii=False, allow_nan=False)
    except ValueError:
        log.warning("Ответ API: бесконечное число или NaN заменено на null")
        return json.dumps(_finite(data), ensure_ascii=False, allow_nan=False)


def _json(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=_dumps)


def _version() -> str:
    from . import __version__
    return __version__


def _auth(request: web.Request) -> dict[str, Any]:
    """Проверенные initData: user, start_param (из ссылки t.me/<бот>?startapp=...), chat_type…"""
    if INIT_KEY in request: return request[INIT_KEY]
    ctx = _ctx(request)
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("tma "):
        init_data = header[4:].strip()
    else:
        init_data = request.headers.get("X-Telegram-Init-Data", "")
    try:
        return validate_init_data(init_data, ctx.settings.bot_token, ctx.settings.init_data_max_age)
    except AuthError as exc:
        # Typed, non-secret reason code; never echo initData, hash or IDs.
        code = getattr(exc, "code", "auth_invalid")
        _diag(ctx, "auth:" + code)
        raise web.HTTPUnauthorized(text=json.dumps({"ok": False, "error": str(exc), "code": code}, ensure_ascii=False),
                                   content_type="application/json",
                                   headers={"Cache-Control": "no-store, private"})


# Bounded, redacted operational counters (codes only; no IDs, tokens or payloads).
DIAG_LIMIT = 64


def _diag(ctx, code: str) -> None:
    counters = getattr(ctx, "launch_diagnostics", None)
    if counters is None:
        counters = ctx.launch_diagnostics = {}
    if code in counters or len(counters) < DIAG_LIMIT:
        counters[code] = counters.get(code, 0) + 1


def _unique_object(pairs):
    result = {}
    for key,value in pairs:
        if key in result: raise ValueError("duplicate")
        result[key]=value
    return result

async def _body(request: web.Request) -> dict[str, Any]:
    try:
        body = await request.json(loads=lambda value: json.loads(value,object_pairs_hook=_unique_object))
    except (json.JSONDecodeError, ValueError, RecursionError):
        body = None
    if not isinstance(body, dict) or len(body) > 8:
        raise web.HTTPBadRequest(text=json.dumps({"ok": False, "error": "Неверный формат запроса"},
                                                 ensure_ascii=False), content_type="application/json")
    return body


async def _group_state(ctx: "AppContext", init: dict[str, Any], uid: int, snap=None) -> dict[str, Any] | None:
    """Mini App открыта из беседы (startapp=g<chat_id>) — показываем пики участников."""
    return await _group_by_id(ctx, group_chat_id(init.get("start_param")), uid, snap)

async def _group_by_id(ctx, chat_id, uid, snap=None):
    if chat_id is None or not -(2**63) <= chat_id < 0:
        return None
    # v1.3.1: one captured snapshot per response; never re-read ctx.snapshot
    # after awaits (prevents a hybrid old/new revision payload).
    snap = snap if snap is not None else ctx.snapshot
    chat = await ctx.db.get_chat(chat_id)
    if not chat or not chat.get("active"):
        return None
    if not await confirmed_member(ctx, chat_id, uid):
        return None
    everyone = await ctx.db.get_pick_user_ids(snap.key)
    members = await chat_participants(ctx, chat_id, everyone, exclude={uid}) | {uid}
    all_picks = await ctx.db.get_member_picks(snap.key, members)
    times = await ctx.db.get_member_pick_times(snap.key, members)
    users = await ctx.db.get_users(members)
    # Release v1.0 (BUG-75): the chat and the viewer's membership are asked again after the
    # reads, as the archive's chat screens do (1.4.1 UI-01): a viewer removed meanwhile gets a
    # refusal instead of the other members' forecasts. The first check stored the evidence, so
    # this one reads it (no second request to Telegram).
    chat = await ctx.db.get_chat(chat_id)
    if not chat or not chat.get("active") or not await confirmed_member(ctx, chat_id, uid):
        return None
    from . import medals
    return group_json(snap, chat, uid, members, all_picks, users, ctx.cfg.pass_threshold,
                      ctx.settings.show_picks_before_lock, times, getattr(ctx.db, "player_secret", None),
                      medals=await medals.rows_for(ctx, members))


def _profile_time(init: dict[str, Any]) -> int:
    """Release v1.0 (BUG-73): when Telegram showed the player's profile to this Mini App session
    (initData auth_date, checked by _auth). A name is saved with this time, so an older session
    never writes back a name the player has changed since."""
    return int(init.get("auth_date") or 0) or int(time.time())


async def _state(ctx: "AppContext", init: dict[str, Any], *, touch: bool = False) -> dict[str, Any]:
    user = init["user"]
    uid = int(user["id"])
    snap = ctx.snapshot
    diag=ctx.updater.diagnostics() if hasattr(ctx.updater,"diagnostics") else None
    # 1.4.1: the player's rows come in one round trip to the database (Database.player_state)
    # instead of seven or eight: forecasts, late marks, Steam rows, group count, notification
    # choice and, with ``touch`` (GET /api/state), the save of the player's name.
    steam_of = getattr(ctx.steam, "state_of", None)
    steam_rows = steam_of is not None and ctx.steam.enabled
    mine = await ctx.db.player_state(
        snap.key, uid, steam_major=ctx.steam.major if steam_rows else None,
        queue=bool(steam_rows and ctx.steam.queue),
        touch=(user.get("first_name"), user.get("last_name"), user.get("username"), _profile_time(init)) if touch else None)
    picks, revisions, late = mine["picks"], mine["revisions"], mine["late"]
    if ctx.steam is None:
        steam = None
    elif steam_of is not None:
        steam = steam_of(mine["steam"])
    else:
        steam = await ctx.steam.user_state(uid)
    group = await _group_state(ctx, init, uid, snap)
    data=build_state(snap, picks, user, ctx.cfg.pass_threshold, ctx.settings.timezone, steam=steam, group=group)
    # Release v1.0 (BUG-63): a stage edited after the official deadline also carries the version
    # that counts («official»: the one saved before the deadline, or none) with its score, so the
    # profile and the stage screen count what the rating counts. Before, they scored the late
    # version («picks», «eval»). Read only for a player who has a late forecast.
    ontime = await ctx.db.get_ontime_versions(snap.key, uid) if any(k in picks for k in late) else {}
    for stage in data["stages"]:
        stage["pick_revision"] = revisions.get(stage["key"], 0)
        stage["late_pick"] = late.get(stage["key"]) if stage["key"] in picks else None
        if stage["late_pick"] is not None:
            stage["official"] = official_json(snap.stages[stage["key"]], ontime.get(stage["key"]),
                                              ctx.cfg.pass_threshold)
    if diag is not None:
        data["hltv"]={k:diag[k] for k in ("last_attempt","last_success","age","next_attempt","revision","stale","effective_seconds")}
        sources=diag.get("match_data",{})
        # Public data excludes operational errors, external IDs and budget.
        data["match_data"]={k:sources.get(k) for k in ("mode","primary_provider","source","stale","partial")}
        stages=sources.get("stages",{})
        fields=("provider_health","source","accepted_provider","provenance","stale","partial","conflict","failed",
                "last_success","last_accepted","last_attempt","last_change","next_attempt","accepted","pending")
        data["match_data"]["stages"]={}
        for st in data["stages"]:
            key=st["key"]
            health=stages.get(key)
            if health is None:
                # Legacy HLTV-only path: do not borrow another stage's provider.
                legacy=not stages
                rows=st["public_matches"]
                has_data=bool(st["teams"] or any(rows.values()))
                has_hltv_records=any(m["id"]>0 for group in rows.values() for m in group)
                health={"source":"hltv" if legacy and has_hltv_records and sources.get("source")=="hltv" else None,
                        "stale":diag["stale"] if legacy else True,"partial":False,
                        "last_success":diag["last_success"] if legacy and has_data else 0}
            public={f:health.get(f) for f in fields}
            public["has_data"]=bool(st["teams"] or any(st["public_matches"].values()))
            public["has_match_data"]=bool(any(st["public_matches"].values()) or
                ((health.get("last_accepted") or health.get("last_success")) and
                 (health.get("accepted_provider") or health.get("source")) and not health.get("stale")))
            public["content_revision"]=hashlib.sha256(json.dumps(
                snap.stages[key].to_dict(),
                sort_keys=True,ensure_ascii=False).encode()).hexdigest()[:16]
            # Only public, allowlisted provider labels; no external IDs or raw diagnostics.
            for group in st["public_matches"].values():
                for match in group:
                    src=health.get("record_sources",{}).get(str(match["id"]))
                    if src in ("hltv","pandascore"): match["source"]=src
                    # 1.4.1: a match another source listed first has no HLTV number of its own;
                    # its link is the page HLTV later confirmed for the same record.
                    link=health.get("record_links",{}).get(str(match["id"]))
                    if link and not match["url"]: match["url"]=match_url(*link)
                    # Release v1.0 (BUG-10): the event page only stands in for a match page.
                    if match["url"]: match.pop("event_url",None)
            data["match_data"]["stages"][key]=public
            if health.get("stale",diag["stale"]) or health.get("partial",False) or health.get("conflict") or not snap.updated_at:
                matches=st["public_matches"]
                existing={m["id"] for m in matches["pending"]}
                for match in matches["live"]:
                    if match["id"] not in existing:
                        matches["pending"].append({**match,"confirmed_live":False,"last_known_live":True})
                matches["live"]=[]
                for match in st.get("upcoming",[]):
                    match["live"]=False; match["confirmed_live"]=False
                if st.get("match_status")=="live": st["match_status"]="uncertain"
    from .inline_public import capability, public_link, VIEWS, group_connect_link
    # v1.3.1: independent capabilities. v1.3.0 shadowed the inline flag with the
    # imported media_share.enabled *function* (always truthy), so group connect
    # looked available even with Inline Mode off.
    inline_enabled, inline_reason = capability(ctx)
    from .media_share import enabled as share_image_enabled
    payload = init.get("start_param")
    data["launch_param"] = payload if isinstance(payload, str) and payload.startswith("inline_") and payload[7:] in VIEWS else ""
    data["inline"] = {"enabled": inline_enabled, "username": ctx.bot_username if inline_enabled else None,
                      "share_url": public_link(ctx) if inline_enabled else None,
                      "reason": None if inline_enabled else inline_reason}
    data["share_enabled"] = inline_enabled
    from . import __version__, RELEASE_NAME
    data["version"] = __version__
    data["release"] = RELEASE_NAME          # Release v1.0: «Release v1.0 (1.5.0)» in the profile and «О боте»
    data["build"] = build_id()
    data["protocol"] = PROTOCOL
    data["data_mode"] = "production"
    from .admin_web import permitted
    data["can_access_admin"] = permitted(ctx,init)
    data["share_image_enabled"] = bool(share_image_enabled(ctx))
    link = group_connect_link(ctx)
    data["group_connect"] = {"enabled": bool(inline_enabled and link), "link": link,
                             "reason": None if inline_enabled and link else (inline_reason if not inline_enabled else "direct_link_unavailable")}
    data["group_connect_requested"] = payload == "group_connect"
    data["launch"] = launch_class(init)
    data["group_count"] = mine["groups"]
    from .private_notify import state as notify_state
    data["notify"] = await notify_state(ctx, uid, user, mine["notify"])   # 1.4.0 fix 10: Профиль › Уведомления
    # 1.5.1: «Заслуги» in the Profile and the window «Новый уровень». A failure here leaves the block
    # out (the Profile shows the medal as loading) instead of failing the whole state.
    try:
        from . import medals
        data["medal"] = medals.service(ctx).state_block(uid, mine.get("medal") or {})
    except Exception as exc:
        log.warning("Медаль не добавлена в состояние: %s", type(exc).__name__)
        data["medal"] = None
    for stage in data["stages"]:
        stage["share_allowed"] = share_allowed(ctx, snap.stages.get(stage["key"]))
    if isinstance(payload, str) and payload.startswith("p_"):
        data["shared"] = await get_shared(ctx, payload[2:])
        data["shared_requested"] = True
    return data


async def _state_after(ctx: "AppContext", init: dict[str, Any]) -> dict[str, Any] | None:
    """Release v1.0 (BUG-88): the player's state after a write that succeeded. A failure here is
    not a failure of the write: the answer still says what was done, without the state (None),
    and the Mini App asks for the state again."""
    try:
        return await _state(ctx, init)
    except Exception as exc:
        log.error("Состояние после записи не собрано: %s в %s", type(exc).__name__, _frames(exc))
        return None


async def api_groups(request):
    ctx, init = _ctx(request), _auth(request)
    uid = int(init["user"]["id"])
    rows = []
    for cid in await ctx.db.get_user_chat_ids(uid):
        chat = await ctx.db.get_chat(cid)
        if chat and chat["active"] and cid < 0 and await confirmed_member(ctx, cid, uid):
            rows.append({"chat_id": str(cid), "title": chat.get("title") or "Беседа"})
    rows.extend(await ctx.db.inline_groups_for(uid))
    rows.sort(key=lambda row: row["title"].casefold())
    if request.query.get("places") == "1":
        # v1.4.0 «Рейтинг» tab: your place in each group («2 место из 7 · 9 очков»),
        # from the global table and the group's current members (first 20 groups).
        from .rating import group_places
        snap = ctx.snapshot
        everyone = await ctx.db.get_pick_user_ids(snap.key)

        async def members_of(group):
            if group.get("inline_context"):
                if not group.get("consent"):
                    return None
                return {r["user_id"] for r in await ctx.db.inline_group_members(group["chat_id"])}
            cid = int(group["chat_id"])
            # 1.4.0 fix 4: the places summary answers from stored membership (no getChatMember
            # for up to 20 groups at once); new members are found when the group itself is opened.
            return await chat_participants(ctx, cid, everyone, discover=perf.PLACES_DISCOVERY,
                                           exclude={uid}) | {uid}
        await group_places(ctx, uid, rows[:20], members_of)
    return _json({"ok": True, "groups": rows})


async def api_group(request):
    ctx, init = _ctx(request), _auth(request)
    uid = int(init["user"]["id"])
    raw = request.match_info["chat_id"]
    snap = ctx.snapshot  # captured once for the whole response
    if inline_groups.ID.fullmatch(raw):
        data = await inline_groups.rating(ctx, raw, uid, snap)
        if data is None:
            return _json({"ok":False,"error":"Беседа недоступна"},403)
        return _json({"ok": True, "group": data})
    if not re.fullmatch(r"-[0-9]{1,19}", raw):
        return _json({"ok": False, "error": "Беседа недоступна"},403)
    cid = int(raw)
    # An arbitrary URL is not a group launch. Only existing linked memberships
    # or the signed group launch parameter are eligible, and both are rechecked.
    if cid not in await ctx.db.get_user_chat_ids(uid) and cid != group_chat_id(init.get("start_param")):
        return _json({"ok": False, "error": "Беседа недоступна"},403)
    data = await _group_by_id(ctx, cid, uid, snap)
    if not data:
        return _json({"ok": False, "error": "Беседа недоступна"},403)
    data["chat_id"] = str(cid)
    return _json({"ok": True, "group": data})


# ------------------------------------------------- v1.4.0: global rating and archive
def _int_arg(request, name, default, low, high):
    raw = request.query.get(name)
    if raw is None:
        return default
    if not re.fullmatch(r"[0-9]{1,6}", raw):
        raise web.HTTPBadRequest()
    value = int(raw)
    if not low <= value <= high:
        raise web.HTTPBadRequest()
    return value


async def api_rating(request):
    """Global rating of the current Major. Places, points, passes and per-stage
    scores; names by each player's own choice; never forecasts or Telegram IDs."""
    from . import rating
    ctx, init = _ctx(request), _auth(request)
    uid = int(init["user"]["id"])
    scope = request.query.get("scope", "tournament")
    if scope not in rating.SCOPES:
        return _json({"ok": False, "error": "Неизвестный раздел рейтинга"}, 400)
    offset = _int_arg(request, "offset", 0, 0, 1_000_000)
    limit = _int_arg(request, "limit", rating.FIRST_PAGE if not offset else rating.PAGE, 1, rating.MAX_LIMIT)
    return _json(await rating.response(ctx, uid, scope, offset, limit))


async def api_rating_player(request):
    from . import rating
    ctx, init = _ctx(request), _auth(request)
    key = request.query.get("key", "")
    if not re.fullmatch(r"p[0-9a-f]{16}", key):
        return _json({"ok": False, "error": "Игрок не найден"}, 404)
    data = await rating.player(ctx, int(init["user"]["id"]), key)
    if data is None:
        return _json({"ok": False, "error": "Игрок больше не в общем рейтинге"}, 404)
    return _json(data)


async def api_rating_name(request):
    """The player's own choice of how the global rating names them. Group ratings
    are not affected (they keep Telegram names under their own consent)."""
    from . import rating
    ctx, init = _ctx(request), _auth(request)
    body = await _body(request)
    variant = body.get("variant")
    fields = {"variant", "nick"} if variant == "custom" else {"variant"}
    if set(body) != fields or variant not in rating.NAME_VARIANTS:
        return _json({"ok": False, "error": "Выберите вариант имени"}, 400)
    nick = key = None
    if variant == "custom":
        # 1.5.1 (Xel 2026-12-05): «Свой ник», under the rules of rating.check_nick.
        try:
            nick, key = rating.check_nick(body.get("nick"))
        except rating.NickError as e:
            return _json({"ok": False, "error": str(e), "field": "nick"}, 400)
    user = init["user"]
    uid = int(user["id"])
    await ctx.db.upsert_user(uid, user.get("first_name"), user.get("last_name"), user.get("username"), at=_profile_time(init))
    if not await ctx.db.set_rating_name(uid, variant, nick, key):
        return _json({"ok": False, "error": "Этот ник уже занят. Выберите другой", "field": "nick"}, 400)
    # Release v1.0 (BUG-124): pages of the rating already shown elsewhere are asked again.
    rating.board_for(ctx).names_epoch += 1
    return _json({"ok": True, "name": rating.name_block(user, variant, nick)})


async def api_medals(request):
    """1.5.1: «Медаль мажора» of the current Major with its 11 tasks, past Majors and «Администратор»."""
    from . import medals
    ctx, init = _ctx(request), _auth(request)
    return _json(await medals.service(ctx).player(int(init["user"]["id"])))


async def api_medals_archived(request):
    """1.5.1: the frozen medal of an archived Major with its tasks (read-only)."""
    from . import archive, medals
    ctx, init = _ctx(request), _auth(request)
    key = request.match_info["major"]
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", key) or key == ctx.snapshot.key:
        return _json({"ok": False, "error": "Мажор не найден в архиве"}, 404)
    try:
        data = await medals.service(ctx).archived(int(init["user"]["id"]), key)
    except archive.Damaged:
        return _json({"ok": False, "error": "Данные этого мажора повреждены", "code": "archive_damaged"}, 409)
    if data is None:
        return _json({"ok": False, "error": "Мажор не найден в архиве"}, 404)
    return _json(data)


async def api_medals_seen(request):
    """1.5.1: the window «Новый уровень» of this level was shown (once per level)."""
    from . import medals
    ctx, init = _ctx(request), _auth(request)
    body = await _body(request)
    level = body.get("level")
    if set(body) != {"level"} or level not in medals.LEVELS[1:]:
        return _json({"ok": False, "error": "Неверный уровень"}, 400)
    await medals.service(ctx).seen(int(init["user"]["id"]), level)
    return _json({"ok": True})


MEDAL_FILE = re.compile(r"(?:(0[1-9]|1[0-9]|20)-(none|bronze|silver|gold|diamond)|admin)\.svg")
MEDALS_DIR = WEBAPP_DIR / "medals"


async def medal_image(request: web.Request) -> web.StreamResponse:
    """1.5.1: the medal pictures (20 designs × 5 states and «Администратор»), an explicit pattern only."""
    name = request.match_info["file"]
    if not MEDAL_FILE.fullmatch(name) or not (MEDALS_DIR / name).is_file():
        raise web.HTTPNotFound()
    headers = {"Content-Type": "image/svg+xml", "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
               "X-Content-Type-Options": "nosniff"}
    headers["Cache-Control"] = _IMMUTABLE if request.query.get("v") == build_id() else "no-cache"
    return web.FileResponse(MEDALS_DIR / name, headers=headers)


async def api_notify(request):
    """1.4.0 fix 10: the player's own choice of stage notifications in the private chat with
    the bot. Turning them on writes a confirmation there at once: when Telegram refuses (the
    player never started the bot, stopped or blocked it) the choice stays off and the answer
    says what to do."""
    from . import private_notify
    ctx, init = _ctx(request), _auth(request)
    body = await _body(request)
    on = body.get("on")
    if set(body) != {"on"} or type(on) is not bool:
        return _json({"ok": False, "error": "Неверный режим уведомлений"}, 400)
    user = init["user"]
    uid = int(user["id"])
    await ctx.db.upsert_user(uid, user.get("first_name"), user.get("last_name"), user.get("username"), at=_profile_time(init))
    confirmed = False
    if on:
        ok, error, confirmed = await private_notify.turn_on(ctx, uid)
        if not ok:
            return _json({"ok": False, "error": error, "code": "notify_unreachable",
                          "notify": await private_notify.state(ctx, uid, user)}, 409)
    else:
        await private_notify.turn_off(ctx, uid)
    return _json({"ok": True, "confirmed": confirmed, "notify": await private_notify.state(ctx, uid, user)})


# Any major.json key without «/» or control characters; looked up by exact match.
MAJOR_KEY_RE = re.compile(r"[^\x00-\x1f\x7f/]{1,120}")


async def api_archive(request):
    from . import archive
    ctx, init = _ctx(request), _auth(request)
    return _json(await archive.catalog(ctx, int(init["user"]["id"])))


def _archive_damaged():
    """1.4.1 (ARC-04): the stored data of that Major is damaged. An honest refusal with its own
    code: fix 11 answered 500, and the page must not be filled with zeros or with an older copy."""
    from . import archive
    return _json({"ok": False, "code": "archive_damaged", "error": archive.DAMAGED_TEXT}, 409)


async def api_archive_major(request):
    from . import archive
    ctx, init = _ctx(request), _auth(request)
    key = request.match_info["major"]
    if not MAJOR_KEY_RE.fullmatch(key):
        return _json({"ok": False, "error": "Мажор не найден в архиве"}, 404)
    try:
        data = await archive.major_view(ctx, int(init["user"]["id"]), key)
    except archive.Damaged:
        return _archive_damaged()
    if data is None:
        return _json({"ok": False, "error": "Мажор не найден в архиве"}, 404)
    return _json(data)


def _archive_chat(raw):
    return raw if re.fullmatch(r"-[0-9]{1,19}", raw) or inline_groups.ID.fullmatch(raw) else None


async def api_archive_group(request):
    from . import archive
    ctx, init = _ctx(request), _auth(request)
    key, chat = request.match_info["major"], _archive_chat(request.match_info["chat"])
    if not MAJOR_KEY_RE.fullmatch(key) or chat is None:
        return _json({"ok": False, "error": "Беседа недоступна"}, 403)
    try:
        data = await archive.group_view(ctx, int(init["user"]["id"]), key, chat)
    except archive.Damaged:
        return _archive_damaged()
    if data is None:
        return _json({"ok": False, "error": "Беседа недоступна"}, 403)
    return _json(data)


async def api_archive_group_player(request):
    from . import archive
    ctx, init = _ctx(request), _auth(request)
    key, chat = request.match_info["major"], _archive_chat(request.match_info["chat"])
    player = request.match_info["player"]
    if not MAJOR_KEY_RE.fullmatch(key) or chat is None or not re.fullmatch(r"p[0-9a-f]{16}", player):
        return _json({"ok": False, "error": "Прогноз недоступен"}, 403)
    try:
        data = await archive.group_player(ctx, int(init["user"]["id"]), key, chat, player)
    except archive.Damaged:
        return _archive_damaged()
    if data is None:
        return _json({"ok": False, "error": "Прогноз недоступен"}, 403)
    return _json(data)


INTENTS_KEY = web.AppKey("inline_group_intents", inline_groups.JoinIntents)


CHAT_TYPES = ("sender", "private", "group", "supergroup", "channel")


def _group_refusal(ctx, reason, init=None):
    """403 with a stable reason code and actionable Russian text. The only launch
    field echoed back is Telegram's chat_type enum (no IDs, no chat_instance)."""
    chat_type = (init or {}).get("chat_type")
    chat_type = chat_type if chat_type in CHAT_TYPES else ("none" if chat_type is None else "other")
    _diag(ctx, "group:" + reason)
    _diag(ctx, "group:" + reason + ":" + chat_type)
    return _json({"ok": False, "code": reason, "error": inline_groups.refusal_text(reason, chat_type),
                  "chat_type": chat_type, "retry": "reopen_card"}, 403)


async def api_group_prepare(request):
    ctx, init = _ctx(request), _auth(request)
    instance, reason = inline_groups.context_reason(init)
    if not instance:
        return _group_refusal(ctx, reason, init)
    _diag(ctx, "group:prepared")
    uid = init["user"]["id"]
    own = await ctx.db.inline_group_for_instance(instance, uid)
    alias = own["alias"] if own else "Беседа"
    # Release v1.0 (BUG-57): a player already in the rating keeps the forecast visibility on a new
    # join (db.inline_group_join); the connect screen says which one it is.
    shares = bool(own and own["consent"] and (await ctx.db.inline_group_own(own["group_id"], uid) or {}).get("share_picks"))
    token = request.app[INTENTS_KEY].prepare(uid, instance)
    return _json({"ok":True,"intent": token,"alias": alias,"already_connected": bool(own),"consent":bool(own and own["consent"]),
                  "share_picks": shares, "picks_before_lock": bool(ctx.settings.show_picks_before_lock)})


async def api_group_join(request):
    ctx, init = _ctx(request), _auth(request)
    uid = init["user"]["id"]
    body = await _body(request)
    instance, reason = inline_groups.context_reason(init)
    if not instance:
        return _group_refusal(ctx, reason, init)
    alias = inline_groups.alias_value(body.get("alias"))
    # v1.3.2: "picks" is sent only by clients that showed «участники увидят ваши
    # очки и прогнозы». Older clients omit it: their consent stays scores-only.
    if (set(body) - {"picks"} != {"alias","consent","intent"} or not alias or type(body.get("consent")) is not bool
            or type(body.get("picks", False)) is not bool or (body.get("picks") and not body["consent"])):
        return _json({"ok":False,"error":"Проверьте название и согласие."},400)
    picks = body.get("picks", False)
    intents=request.app[INTENTS_KEY]
    previous=intents.replay(body["intent"],uid,instance,alias,body["consent"],picks)
    if previous:
        own=await ctx.db.inline_group_own(previous,uid)
        # Release v1.0 (BUG-57): a join with the forecast text may have kept the visibility off
        # (the player had turned it off), so only a join without it must have left it off.
        if (own and own["alias"]==alias and bool(own["consent"])==body["consent"]
                and (bool(body["consent"] and picks) or not own["share_picks"])):
            return _json({"ok":True,"chat_id":previous})
    if not intents.consume(body["intent"], uid, instance):
        _diag(ctx, "group:GROUP_INTENT_EXPIRED")
        return _json({"ok":False,"code":"GROUP_INTENT_EXPIRED","retry":"prepare",
                      "error":"Подтверждение устарело. Нажмите «Проверить снова» или откройте карточку заново."},409)
    user = init["user"]
    await ctx.db.upsert_user(uid,user.get("first_name"),user.get("last_name"),user.get("username"),at=_profile_time(init))
    gid = await ctx.db.inline_group_join(instance,uid,alias,body["consent"],picks)
    if not gid:
        return _json({"ok":False,"error":"Достигнут лимит подключений."},409)
    intents.finish(body["intent"],uid,instance,alias,body["consent"],gid,picks)
    _diag(ctx, "group:joined")
    return _json({"ok":True,"chat_id":gid})


async def api_group_leave(request):
    ctx, init = _ctx(request), _auth(request)
    gid = request.match_info["gid"]
    uid = init["user"]["id"]
    body = await _body(request)
    if not inline_groups.ID.fullmatch(gid) or not await ctx.db.inline_group_own(gid,uid):
        return _json({"ok":False,"error":"Беседа недоступна"},403)
    if set(body) != {"disconnect"} or type(body["disconnect"]) is not bool:
        return _json({"ok":False,"error":"Неверный формат"},400)
    request.app[INTENTS_KEY].invalidate(uid)
    await ctx.db.inline_group_leave(gid,uid,body["disconnect"])
    return _json({"ok":True})


async def api_group_picks(request):
    """Grant or withdraw forecast sharing in a card-connected group rating (v1.3.2)."""
    ctx, init = _ctx(request), _auth(request)
    gid = request.match_info["gid"]
    uid = init["user"]["id"]
    body = await _body(request)
    own = await ctx.db.inline_group_own(gid,uid) if inline_groups.ID.fullmatch(gid) else None
    if not own or not own["consent"]:
        return _json({"ok":False,"error":"Беседа недоступна"},403)
    if set(body) != {"share"} or type(body["share"]) is not bool:
        return _json({"ok":False,"error":"Неверный формат"},400)
    if not await ctx.db.inline_group_set_picks(gid,uid,body["share"]):
        return _json({"ok":False,"error":"Беседа недоступна"},403)
    _diag(ctx, "group:picks_shared" if body["share"] else "group:picks_private")
    return _json({"ok":True,"share_picks":body["share"]})


async def api_share(request):
    ctx, init = _ctx(request), _auth(request)
    body = await _body(request)
    action = request.match_info["action"]
    if body.get("major") != ctx.cfg.key:
        return _json({"ok": False, "error": "Мажор изменился"},409)
    svc = share_service(ctx)
    try:
        if action == "preview" and set(body) == {"major", "stage"} and body["stage"] in STAGE_KEYS:
            result = await svc.preview(ctx, init["user"], body["stage"])
        elif action == "confirm" and set(body) == {"major", "token", "prepared"} and isinstance(body["token"], str) and type(body["prepared"]) is bool:
            result = await svc.confirm(ctx, init["user"], body["token"], body["prepared"])
        elif action == "confirm" and set(body)=={"major","token","prepared","format","consent"} and body["format"]=="image" and body["consent"] is True and isinstance(body["token"],str) and type(body["prepared"]) is bool:
            result=await svc.confirm_image(ctx,init["user"],body["token"],body["prepared"])
        elif action == "renew" and set(body)=={"major","token","prepared"} and isinstance(body["token"],str) and SHARE_TOKEN.fullmatch(body["token"]) and type(body["prepared"]) is bool:
            result=await svc.renew_image(ctx,init["user"],body["token"],body["prepared"])
        elif action == "revoke" and set(body) == {"major", "token"} and isinstance(body["token"],str) and SHARE_TOKEN.fullmatch(body["token"]):
            result = {"revoked":await ctx.db.revoke_pick_share(body["token"],int(init["user"]["id"]))}
        else:
            return _json({"ok": False, "error": "Неверный формат"},400)
    except ShareError as exc:
        return _json({"ok": False, "error": str(exc)},409)
    return _json({"ok": True, **result})


# v1.3.1 build identity: content fingerprint of the actual shipped frontend
# (HTML + JS + CSS + protocol), not the version string alone, so a rebuild with
# the same tag still busts WebView caches. PROTOCOL bumps on incompatible API.
PROTOCOL = 3
STATIC_FILES = {"app.js": "application/javascript", "style.css": "text/css",
                # 1.4.0 fix 8: menu icons of the inline results (thumbnail_url); fix 11: invite, group.
                **{f"inline-{k}.jpg": "image/jpeg" for k in ("stage", "matches", "live", "results", "rules", "invite", "group")}}
_BUILD: str | None = None


def build_id() -> str:
    global _BUILD
    if _BUILD is None:
        h = hashlib.sha256(f"{_version()}|{PROTOCOL}".encode())
        for name in ("index.html", *sorted(STATIC_FILES)):
            h.update(name.encode()); h.update((WEBAPP_DIR / name).read_bytes())
        for path in sorted((WEBAPP_DIR / "medals").glob("*.svg")):     # 1.5.1: medal pictures
            h.update(path.name.encode()); h.update(path.read_bytes())
        _BUILD = h.hexdigest()[:12]
    return _BUILD


def launch_class(init: dict[str, Any]) -> dict[str, Any]:
    """Non-secret launch classification for diagnostics (no IDs/instance/hash)."""
    start = init.get("start_param")
    kind = ("none" if not start else "group_connect" if start == "group_connect" else
            "inline_view" if isinstance(start, str) and start.startswith("inline_") else
            "share" if start == "share" else "shared_forecast" if isinstance(start, str) and start.startswith("p_") else
            "group_chat" if group_chat_id(start) is not None else "other")
    try:
        age = time.time() - int(init.get("auth_date", 0))
    except (TypeError, ValueError):
        age = -1
    bucket = "future" if age < 0 else "<1m" if age < 60 else "<15m" if age < 900 else "<1h" if age < 3600 else ">1h"
    chat_type = init.get("chat_type")
    return {"start": kind, "chat_type": chat_type if chat_type in ("sender", "private", "group", "supergroup", "channel") else None,
            "has_chat_instance": bool(init.get("chat_instance")), "auth_age": bucket}


def _open_link(ctx, view) -> str:
    """v1.3.1 fix 3: direct link that opens the full Mini App (with sign-in data).
    Used by the launcher shown when Telegram opens the page WITHOUT sign-in data,
    e.g. the button above inline results (an inline-mode Mini App)."""
    from .inline_public import public_link, query_view
    try:
        link = public_link(ctx, query_view(view if isinstance(view, str) else "main"))
    except Exception:
        return ""
    return link if isinstance(link, str) and link.startswith("https://t.me/") else ""


async def index(request: web.Request) -> web.Response:
    from html import escape
    from . import __version__
    ctx = _ctx(request)
    html = ((WEBAPP_DIR / "index.html").read_text(encoding="utf-8")
            .replace("{{v}}", build_id()).replace("{{version}}", __version__)
            .replace("{{build}}", build_id()).replace("{{protocol}}", str(PROTOCOL))
            .replace("{{bot}}", ctx.bot_username if re.fullmatch(r"[A-Za-z0-9_]{5,32}", ctx.bot_username or "") else "")
            .replace("{{open}}", escape(_open_link(ctx, request.query.get("view")), quote=True)))
    return web.Response(text=html, content_type="text/html", charset="utf-8",
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


# 1.4.1: the script and the style sheet are sent gzip-compressed (368 KB → 99 KB), compressed once
# per file version and kept in memory, never written next to the shipped files.
_GZIP_FILES = ("app.js", "style.css")
_GZIPPED: dict[str, tuple[tuple[str, int, int], bytes, str]] = {}
_IMMUTABLE = "public, max-age=31536000, immutable"
_GZIP_Q = re.compile(r"(?:^|,)\s*(?:x-)?gzip\s*(?:;\s*q\s*=\s*([0-9.]+))?\s*(?=,|$)", re.I)


def _accepts_gzip(request: web.Request) -> bool:
    found = _GZIP_Q.search(request.headers.get("Accept-Encoding", ""))
    if not found:
        return False
    try:
        return found.group(1) is None or float(found.group(1)) > 0
    except ValueError:
        return False


def _gzipped(name: str) -> tuple[bytes, str]:
    """The gzip of one bundle file and its ETag; made again only when the file changed."""
    path = WEBAPP_DIR / name
    st = path.stat()
    stamp = (str(path), st.st_mtime_ns, st.st_size)
    hit = _GZIPPED.get(name)
    if hit is None or hit[0] != stamp:
        hit = _GZIPPED[name] = (stamp, gzip.compress(path.read_bytes(), 9, mtime=0),
                                f"{st.st_mtime_ns:x}-{st.st_size:x}-gz")
    return hit[1], hit[2]


async def static_file(request: web.Request) -> web.StreamResponse:
    """Explicit allowlist: only the shipped app bundle. No directory listing,
    no fixtures, no traversal or alternate encodings (v1.3.1 demo isolation).

    1.4.1, a fast open on a slow connection and a small server:
    - the page (never cached) names the bundle with ``?v=<build>``, and the build is a hash of the
      bundle's content. Under that address a file cannot change, so the client keeps it for good
      and an open asks the server for neither file. Any other address is revalidated on every
      use, as before (``_no_cache_static``);
    - the script and the style sheet go out gzip-compressed to clients that accept it."""
    name = request.match_info["name"]
    if name not in STATIC_FILES:
        raise web.HTTPNotFound()
    headers = {"Content-Type": STATIC_FILES[name]}
    if request.query.get("v") == build_id():
        headers["Cache-Control"] = _IMMUTABLE
    if name in _GZIP_FILES:
        headers["Vary"] = "Accept-Encoding"
        if _accepts_gzip(request):
            hit = _GZIPPED.get(name)
            path = WEBAPP_DIR / name
            st = path.stat()
            if hit is not None and hit[0] == (str(path), st.st_mtime_ns, st.st_size):
                body, etag = hit[1], hit[2]
            else:                                   # first request of this file: off the event loop
                body, etag = await asyncio.to_thread(_gzipped, name)
            headers["ETag"] = f'"{etag}"'
            asked = request.if_none_match
            if asked and any(tag.value in (etag, "*") for tag in asked):
                return web.Response(status=304, headers=headers)
            headers["Content-Encoding"] = "gzip"
            return web.Response(body=body, headers=headers)
    return web.FileResponse(WEBAPP_DIR / name, headers=headers)


async def team_logo(request: web.Request) -> web.StreamResponse:
    from .logos import NAME, path_for
    from . import team_logos
    stored = team_logos.WEBP_NAME.fullmatch(request.match_info["file"])
    if stored:
        # 1.4.0 fix 3: a logo the bot downloaded from HLTV, addressed by its content hash only.
        data = await team_logos.STORE.image(stored.group(1)) if team_logos.STORE is not None else None
        if data is None:
            raise web.HTTPNotFound()
        return web.Response(body=data, headers={"Content-Type": "image/webp",
                                                "Cache-Control": "public, max-age=31536000, immutable"})
    match = NAME.fullmatch(request.match_info["file"])
    path = path_for(int(match.group(1))) if match else None
    if path is None:
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Content-Type": "image/png"})


async def health(request: web.Request) -> web.Response:
    ctx = _ctx(request)
    from . import __version__
    # Lightweight, non-secret: version/build/protocol and accepted data freshness
    # separately from process liveness. No config, IDs or auth data.
    data={"ok": True, "version":__version__, "build": build_id(), "protocol": PROTOCOL, "data_mode": "production",
          "major": ctx.cfg.key, "updated_at": ctx.snapshot.updated_at,
          "snapshot_revision": getattr(ctx.snapshot, "snapshot_revision", 0)}
    if hasattr(ctx.updater,"diagnostics"):
        h=ctx.updater.diagnostics().get("match_data",{})
        data.update(source=h.get("source"),stale=bool(h.get("stale") or h.get("partial")),data_ready=bool(h.get("source") and not h.get("stale") and not h.get("partial")))
    # Release v1.0 (BUG-24): the background tasks (bot/supervisor.py): whether all work, the names of
    # the failing and silent ones. Liveness («ok») stays as it was.
    supervisor=getattr(ctx,"supervisor",None)
    if supervisor is not None:
        data["tasks"]=supervisor.health()
    return _json(data)


async def api_state(request: web.Request) -> web.Response:
    ctx = _ctx(request)
    init = _auth(request)
    return _json(await _state(ctx, init, touch=True))


async def api_picks(request: web.Request) -> web.Response:
    ctx = _ctx(request)
    init = _auth(request)
    body = await _body(request)
    if body.get("major") != ctx.cfg.key:
        return _json({"ok": False, "error": "Мажор изменился или приложение устарело. Закройте и откройте Pick’em заново."}, status=409)
    if set(body) == {"major","stage","picks"}:
        # Release v1.0 (BUG-23): the revision of the saved forecast the draft started from is
        # required. Without it a save could overwrite a newer forecast unnoticed; the Mini App
        # has sent it since 1.2.0, so only an outdated copy of the app is refused.
        return _json({"ok": False, "code": "revision_required",
                      "error": "Приложение устарело. Закройте и откройте Pick’em заново."}, 400)
    if set(body) != {"major","stage","picks","revision"} or body.get("stage") not in STAGE_KEYS or not isinstance(body.get("picks"), dict):
        return _json({"ok": False, "error": "Неверная структура пиков"}, 400)
    revision = body.get("revision")
    if type(revision) is not int or not 0 <= revision <= 2**53-1:
        return _json({"ok": False, "error": "Неверная ревизия"}, 400)
    raw = body["picks"]
    expected = {"qf","sf","final"} if body["stage"] == "playoffs" else {"3-0","adv","0-3"}
    if set(raw) != expected or any(not (isinstance(v, str) if k == "final" else isinstance(v,list) and all(isinstance(x,str) for x in v)) for k,v in raw.items()):
        return _json({"ok": False, "error": "Неверная структура пиков"}, 400)
    # 1.5.1 (FA-12, Xel's #96 and A07): the answer for a repeat of this request goes into the transaction
    # of the save (limits_middleware writes the full answer over it afterwards).
    replay = request.get(REPLAY_REQUEST_KEY)
    receipt = (*replay, json.dumps({"ok": True, "steam": None})) if replay else None
    try:
        result = await submit_picks(ctx, init["user"], str(body.get("stage") or ""), body.get("picks"),
                                    notify_private=True, expected_revision=revision, profile_at=_profile_time(init),
                                    receipt=receipt)
    except PickConflict as exc:
        return _json({"ok": False, "error": str(exc)}, 409)
    except PickError as exc:
        return _json({"ok": False, "error": "Пики не приняты: проверьте команды, слоты и дедлайн"}, status=400)
    # Release v1.0 (BUG-88): the forecast is saved; a failure while the state is built after it is
    # answered as a save without the state («state»: null), never as a failed save.
    return _json({"ok": True, "steam": result.steam, "state": await _state_after(ctx, init)})


async def api_steam(request: web.Request) -> web.Response:
    """POST /api/steam/{action}: link | unlink | sync | autosync"""
    ctx = _ctx(request)
    init = _auth(request)
    uid = int(init["user"]["id"])
    action = request.match_info.get("action", "")
    body = await _body(request)
    if body.get("major") != ctx.cfg.key:
        return _json({"ok": False, "error": "Мажор изменился или приложение устарело. Закройте и откройте Pick’em заново."}, status=409)
    allowed = {"link":{"major","steam","code"}, "unlink":{"major","mark"}, "sync":{"major","mode","stage"}, "autosync":{"major","on"}}
    if action not in allowed: raise web.HTTPNotFound()
    if not set(body) <= allowed[action]:
        return _json({"ok":False,"error":"Неверные поля запроса"},400)
    if action == "unlink" and not (isinstance(body.get("mark"), str) and 1 <= len(body["mark"]) <= 64):
        # 1.5.1 (FA-11, Xel's A06): the mark of the link the screen showed is required (as the
        # revision of a forecast, BUG-23): an old screen removed the account linked after it.
        return _json({"ok": False, "code": "mark_required",
                      "error": "Приложение устарело. Закройте и откройте Pick’em заново."}, 400)
    if action == "link" and not all(isinstance(body.get(k),str) and body[k].strip() for k in ("steam","code")):
        return _json({"ok":False,"error":"Укажите ссылку на профиль и код строками"},400)
    if action == "autosync" and type(body.get("on")) is not bool:
        return _json({"ok":False,"error":"Неверный режим"},400)
    if action == "sync" and (body.get("mode","auto") not in ("auto","pull","push") or body.get("stage") not in (None,*STAGE_KEYS)):
        return _json({"ok":False,"error":"Неверная стадия или режим"},400)
    steam = ctx.steam
    if steam is None or not steam.enabled:
        return _json({"ok": False, "error": "Синхронизация со Steam не настроена владельцем бота"}, status=400)
    report = None
    try:
        if action == "link":
            report = await steam.link(init["user"], str(body.get("steam") or ""), str(body.get("code") or ""),
                                      at=_profile_time(init))           # Release v1.0 (BUG-73)
        elif action == "unlink":
            if not await steam.unlink(uid, mark=body["mark"]):
                return _json({"ok": False, "code": "link_changed",
                              "error": "Привязка Steam изменилась, пока был открыт экран. Проверьте её и повторите.",
                              "state": await _state_after(ctx, init)}, status=409)
        elif action == "sync":
            mode = str(body.get("mode") or "auto")
            stage = body.get("stage") or None
            if mode not in ("auto", "pull", "push"):
                mode = "auto"
            report = await steam.request_sync(uid, mode, str(stage) if stage else None)
        elif action == "autosync":
            await steam.set_autosync(uid, bool(body.get("on")))
        else:
            raise web.HTTPNotFound()
    except SteamError as exc:
        from .safe_logging import redact
        return _json({"ok": False, "error": redact(str(exc)), "state": await _state_after(ctx, init)}, status=400)
    # 1.5.1 (FA-10, Xel's A05): what was asked is done; a failure while the state is built after it is
    # answered without the state («state»: null), never as an error (an unlink answered 500 and stayed).
    return _json({"ok": True, "report": report, "state": await _state_after(ctx, init)})


class ApiLimits:
    """Fixed-window counters and one lock per player (per process). The answers kept for a
    repeated request (Idempotency-Key) live in the database since Release v1.0 (api_replays)."""
    def __init__(self):
        self.windows = {}
        # Release v1.0 (BUG-95): one lock per player. Before, 256 shared locks (uid % 256): the
        # requests of players whose ids differ by a multiple of 256 waited for each other. A lock
        # lives while a request holds it or waits for it (weak values), so the dict stays small.
        self.locks = weakref.WeakValueDictionary()
        self.inflight = 0
        self.pruned = 0.0

    def lock(self, uid) -> asyncio.Lock:
        lock = self.locks.get(uid)
        if lock is None:
            lock = self.locks[uid] = asyncio.Lock()
        return lock

    def allow(self, key, count, now):
        if len(self.windows) >= 10000 or int(now//60) != getattr(self,"minute",None):
            self.windows = {k:v for k,v in self.windows.items() if v[0] == int(now//60)}
            self.minute=int(now//60)
        if key not in self.windows and len(self.windows)>=10000: return False
        w,n=self.windows.get(key,(int(now//60),0))
        if w != int(now//60): n=0
        if n>=count: return False
        self.windows[key]=(int(now//60),n+1)
        return True

LIMITS_KEY = web.AppKey("limits", ApiLimits)

# Release v1.0 (BUG-96): how long the answer to a request with an Idempotency-Key is kept (the
# same 10 minutes as the memory cache before it). The Mini App repeats a request whose answer
# was lost at once, with the same key.
REPLAY_TTL = 600
REPLAY_MAX_BYTES = 65536
# 1.5.1 (FA-12): (user_id, path, Idempotency-Key, digest) of a POST /api/picks with a key, for api_picks.
REPLAY_REQUEST_KEY = web.RequestKey("pickem_replay", tuple)


async def _replay_get(db, uid, path, ident):
    rows = await db._q("SELECT digest, body FROM api_replays WHERE user_id=? AND path=? AND ident=? AND created_at>?",
                       (uid, path, ident, int(time.time()) - REPLAY_TTL))
    return (bytes(rows[0]["digest"]), rows[0]["body"]) if rows else None


async def _replay_put(limits, db, uid, path, ident, digest, body):
    now = int(time.time())
    if time.monotonic() - limits.pruned >= 60:
        limits.pruned = time.monotonic()
        await db._w("DELETE FROM api_replays WHERE created_at<=?", (now - REPLAY_TTL,))
    await db._w("INSERT OR REPLACE INTO api_replays VALUES (?,?,?,?,?,?)", (uid, path, ident, digest, body, now))


def limited():
    return _json({"ok":False,"error":"Слишком много запросов. Повторите через 60 секунд","retry_after":60},429)

@web.middleware
async def limits_middleware(request, handler):
    # Release v1.0 (BUG-19): /healthz is outside the limits. Before, it counted towards the global
    # budget of the Mini App API, and a flood of requests made the health check answer 429.
    if not request.path.startswith("/api/"):
        return await handler(request)
    limits = request.app[LIMITS_KEY]
    now = time.monotonic()
    def reject():
        r=limited(); r.headers["Retry-After"]="60"; return r
    # Release v1.0 (BUG-19): the Telegram signature is checked before the global limit. A request
    # without a valid signature counts only towards its own budget (as many per minute as the
    # global one) and gets 401, or 429 once that budget is used up; before, anyone on the internet
    # could use up the global budget of the players with unsigned requests.
    try:
        init = _auth(request)
    except web.HTTPUnauthorized:
        if not limits.allow(("unsigned",), perf.API_GLOBAL_PER_MIN, now):
            return reject()
        raise
    # Whole Mini App API, all players together (PERF_API_GLOBAL_PER_MIN, PERF_API_INFLIGHT; since
    # 1.4.0 fix 4 1800 and 64, before 1200 and 64).
    if not limits.allow(("global",), perf.API_GLOBAL_PER_MIN, now) or limits.inflight >= perf.API_INFLIGHT: return reject()
    request[INIT_KEY] = init
    uid = init["user"]["id"]
    if request.path.startswith("/api/admin/"):
        from .admin_web import guard
        ctx=_ctx(request)
        if time.time()-int(init["auth_date"])>ctx.settings.admin_auth_max_age:
            raise web.HTTPUnauthorized(text='{"ok":false,"error":"Сессия истекла"}',content_type="application/json")
        guard(ctx,init)
    route = "read" if request.method == "GET" else "picks" if request.path == "/api/picks" else "share" if request.path.startswith("/api/share/") else "group" if request.path.startswith("/api/group") else "rating" if request.path.startswith(("/api/rating/", "/api/medals")) else "notify" if request.path == "/api/notify" else "steam"
    if not limits.allow((uid,route), {"read":60,"picks":15,"steam":8,"share":12,"group":12,"rating":12,"notify":8}[route], now):
        return reject()
    if request.method != "POST":
        limits.inflight += 1
        try: return await handler(request)
        finally: limits.inflight -= 1
    # No secrets are stored: only body digest and successful API response. Optional keys
    # permit safe replay of an interrupted request; different edits use different keys.
    ident = request.headers.get("Idempotency-Key","")
    if ident and not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",ident):
        return _json({"ok":False,"error":"Некорректный ключ запроса"},400)
    key=ident if ident and route not in ("share","group","rating") and not request.path.startswith("/api/admin/") else None
    ctx = _ctx(request)
    limits.inflight += 1
    try:
        try: digest=hashlib.sha256(await asyncio.wait_for(request.read(),timeout=15)).digest()
        except asyncio.TimeoutError: return _json({"ok":False,"error":"Истекло время чтения запроса"},408)
        async with limits.lock(uid):
            previous = None
            if key:
                try:
                    previous = await _replay_get(ctx.db, uid, request.path, key)
                except Exception as exc:
                    # Without the stored answer the request runs again: a forecast is still
                    # protected by its revision, the other requests are safe to repeat.
                    log.warning("Повтор запроса Mini App не прочитан (%s)", type(exc).__name__)
            if previous is not None:
                stored, body = previous
                if stored != digest: return _json({"ok":False,"error":"Ключ запроса уже использован"},409)
                data=json.loads(body)
                state = await _state_after(ctx, init)
                data["state"] = state
                # Release v1.0 (BUG-106): what the answer says about the player's current choice
                # comes from the current state too. Before, a repeat of «turn on» answered after a
                # «turn off» said notify.on=true next to state.notify.on=false.
                if "notify" in data:
                    if state is not None: data["notify"] = state["notify"]
                    else: data.pop("notify")
                return _json(data)
            if key and route == "picks":
                request[REPLAY_REQUEST_KEY] = (uid, request.path, key, digest)
            response=await handler(request)
            if key and response.status==200:
                result=json.loads(response.body)
                result.pop("state",None)
                encoded=json.dumps(result, ensure_ascii=False)
                if len(encoded.encode())<=REPLAY_MAX_BYTES:
                    try:
                        await _replay_put(limits, ctx.db, uid, request.path, key, digest, encoded)
                    except Exception as exc:
                        log.warning("Ответ для повтора запроса Mini App не сохранён (%s)", type(exc).__name__)
            return response
    finally:
        limits.inflight -= 1


def _frames(exc: BaseException, limit: int = 12) -> str:
    """Release v1.0 (N2): where an error happened, innermost frame last: «file:line function» of
    each frame, without values and without the text of the error (either can hold a request or
    a player's data, see bot/safe_logging.py)."""
    out = []
    for frame in traceback.extract_tb(exc.__traceback__)[-limit:]:
        path = Path(frame.filename)
        try:
            shown = path.resolve().relative_to(BASE_DIR).as_posix()
        except (ValueError, OSError):
            shown = path.name
        out.append(f"{shown}:{frame.lineno} {frame.name}")
    return " > ".join(out) or "?"


def _route(request: web.Request) -> str:
    """The route pattern («/api/groups/{chat_id}»), never the concrete path with its IDs."""
    try:
        resource = request.match_info.route.resource
        return resource.canonical if resource is not None else "?"
    except Exception:
        return "?"


# 1.5.1 (FA-27): the database is held by another process longer than the bot waits («busy»), or the
# disk is full («full»). Before, a general 500 «Внутренняя ошибка сервера» after up to 7 s, the same
# answer as a bug. Now 503 with a plain text and Retry-After: the Mini App shows the text, keeps the
# player's draft on the device and asks again no sooner than that. A full disk is also told to the
# admins at once (bot/disk_watch.py).
STORAGE_RETRY_AFTER = {"busy": 5, "full": 60}
STORAGE_TEXTS = {
    ("busy", True): "Сервер сейчас занят, изменения не сохранены. Повторите через несколько секунд.",
    ("busy", False): "Сервер сейчас занят. Повторите через несколько секунд.",
    ("full", True): "Сервер временно не может сохранять данные, изменения не сохранены. Повторите позже.",
    ("full", False): "Сервер временно не может ответить. Повторите позже.",
}


def _storage_unavailable(request: web.Request, failure: str) -> web.Response:
    write = request.method not in ("GET", "HEAD")
    if failure == "full":
        log.error("Mini App: %s %s не выполнен: на диске базы нет места", request.method, _route(request))
        try:
            from . import disk_watch
            disk_watch.service(request.app[CTX_KEY]).full_now()
        except Exception as exc:
            log.warning("Сообщение админам о месте на диске не запланировано (%s)", type(exc).__name__)
    else:
        log.warning("Mini App: %s %s не выполнен: база занята другим процессом", request.method, _route(request))
    response = _json({"ok": False, "error": STORAGE_TEXTS[(failure, write)], "code": "storage_" + failure,
                      "retry": True}, status=503)
    response.headers["Retry-After"] = str(STORAGE_RETRY_AFTER[failure])
    return response


@web.middleware
async def error_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    try:
        return await handler(request)
    except web.HTTPException as exc:
        if exc.status == 401: raise
        if request.path.startswith("/api/"):
            return _json({"ok":False,"error":{413:"Запрос слишком велик",404:"Метод не найден",405:"Метод не разрешён"}.get(exc.status,"Запрос отклонён")},exc.status)
        raise
    except Exception as exc:
        failure = failure_kind(exc)
        if failure is not None:
            return _storage_unavailable(request, failure)
        # Release v1.0 (N2): the type of the error, the route and the frames. Before, only
        # «Внутренняя ошибка API», and the owner could not tell one failure from another.
        kind = type(exc)
        name = kind.__qualname__ if kind.__module__ == "builtins" else f"{kind.__module__}.{kind.__qualname__}"
        log.error("Внутренняя ошибка API: %s %s, %s в %s", request.method, _route(request), name, _frames(exc))
        return _json({"ok": False, "error": "Внутренняя ошибка сервера"}, status=500)


async def _no_cache_static(request: web.Request, response: web.StreamResponse) -> None:
    response.headers["X-Content-Type-Options"]="nosniff"
    response.headers["Referrer-Policy"]="no-referrer"
    if request.path.startswith("/api/"): response.headers["Cache-Control"]="no-store"
    if request.path.startswith("/static/") and "immutable" not in response.headers.get("Cache-Control", ""):
        # Revalidate every time. Kept for good only: a stored team logo (1.4.0 fix 3), named by
        # its content hash, and (1.4.1) a bundle file asked under the current build address
        # ``?v=<build>`` (static_file).
        response.headers["Cache-Control"] = "no-cache"


def create_web_app(ctx: "AppContext") -> web.Application:
    app = web.Application(middlewares=[error_middleware, limits_middleware], client_max_size=64 * 1024)
    app[LIMITS_KEY] = ApiLimits()
    app[INTENTS_KEY] = inline_groups.JoinIntents()
    app[CTX_KEY] = ctx  # type: ignore[index]
    app.router.add_get("/", index)
    app.router.add_get("/index.html", index)
    app.router.add_get("/healthz", health)
    app.router.add_get("/api/state", api_state)
    app.router.add_post("/api/picks", api_picks)
    app.router.add_get("/api/groups", api_groups)
    app.router.add_get("/api/group-context",api_group_prepare)
    app.router.add_post("/api/group-context/join",api_group_join)
    app.router.add_post("/api/group-context/{gid}/leave",api_group_leave)
    app.router.add_post("/api/group-context/{gid}/picks",api_group_picks)
    app.router.add_get("/api/groups/{chat_id}", api_group)
    app.router.add_get("/api/rating", api_rating)
    app.router.add_get("/api/rating/player", api_rating_player)
    app.router.add_post("/api/rating/name", api_rating_name)
    app.router.add_get("/api/medals", api_medals)
    app.router.add_get("/api/medals/archive/{major}", api_medals_archived)
    app.router.add_post("/api/medals/seen", api_medals_seen)
    app.router.add_get("/static/medals/{file}", medal_image)
    app.router.add_get("/api/archive", api_archive)
    app.router.add_get("/api/archive/{major}", api_archive_major)
    app.router.add_get("/api/archive/{major}/groups/{chat}", api_archive_group)
    app.router.add_get("/api/archive/{major}/groups/{chat}/player/{player}", api_archive_group_player)
    app.router.add_post("/api/share/{action}", api_share)
    app.router.add_post("/api/steam/{action}", api_steam)
    app.router.add_post("/api/notify", api_notify)
    from .admin_web import register
    register(app)
    app.router.add_get("/static/team-logos/{file}", team_logo)
    app.router.add_get("/static/{name}", static_file)
    app.on_response_prepare.append(_no_cache_static)
    return app
