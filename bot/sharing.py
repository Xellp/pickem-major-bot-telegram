"""Explicit, owner-bound publication of saved predictions. Never sends messages."""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import re
import secrets
import time
from collections import OrderedDict
from urllib.parse import urlencode

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InlineQueryResultArticle, InputTextMessageContent

from .inline_public import USERNAME, SHORT_NAME, capability, public_link
from .scoring import evaluate, validate, PickError, SWISS_TOTAL, PLAYOFF_TOTAL
from aiogram.exceptions import TelegramBadRequest
from .major import LIVE, FINISHED
from .team_icons import format_team, stage_icons, cached

PACK = "LogosMapsTournamentsRaiz"
TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
PREVIEW_TTL = 300
SHARE_TTL = 30 * 86400
INLINE_TTL = 600


class ShareError(ValueError):
    pass


def unchanged(current, major, revision, payload) -> bool:
    """The forecast and the results are those of the preview. The logos («_logos») may have been
    downloaded in between (1.4.0 fix 3): that never refuses a share, the picture takes the newest."""
    skip = ("published_at", "_logos")
    return (tuple(current[:2]) == (major, revision)
            and {k: v for k, v in current[2].items() if k not in skip} == {k: v for k, v in payload.items() if k not in skip})


def allowed(ctx, stage):
    return stage is not None and (ctx.settings.show_picks_before_lock or
                                  stage.status in (LIVE, FINISHED))


def share_link(ctx, token):
    if not USERNAME.fullmatch(ctx.bot_username or ""):
        return None
    base = f"https://t.me/{ctx.bot_username}"
    short = ctx.settings.miniapp_short_name
    from .inline_public import valid_https
    if ctx.stable_url and valid_https(ctx.webapp_url) and (ctx.has_main_web_app or (short and SHORT_NAME.fullmatch(short))):
        if short and SHORT_NAME.fullmatch(short):
            base += "/" + short
        return base + "?" + urlencode({"startapp": "p_" + token})
    return base + "?" + urlencode({"start": "p_" + token})


def clean(value, limit=60):
    # Prevent misleading multiline or bidi-controlled metadata.
    import unicodedata
    value = " ".join("".join(c for c in str(value or '') if unicodedata.category(c) not in ("Cc","Cs") and
                             (unicodedata.category(c) != "Cf" or c == "\u200d")).split())
    # UTF-16 budget, no half-surrogate. Keep visible ellipsis for extraordinary names.
    if len(value.encode("utf-16-le",errors="replace"))//2 <= limit:
        return value
    return value.encode("utf-16-le",errors="replace")[:2*(limit-1)].decode("utf-16-le",errors="ignore")+"…"


def card_payload(ctx, stage, picks, user, late=False):
    """The card of a saved forecast. Release v1.0 (BUG-64): ``late`` marks a forecast saved after
    the official deadline that has no version before it: the card says «поздний, не в зачёт» and
    claims no pass. The key is absent from other cards, so their stored payloads stay the same."""
    name = clean(" ".join(str(user.get(k) or "") for k in ("first_name", "last_name")), 70) or "Игрок"
    ev = evaluate(stage, picks, ctx.cfg.pass_threshold)
    if stage.kind == "playoffs":
        rounds = [("Четвертьфиналы", picks.get("qf", [])), ("Полуфиналы", picks.get("sf", [])),
                  ("Чемпион", [picks.get("final")])]
    else:
        rounds = [("3–0", picks.get("3-0", [])), ("Проход", picks.get("adv", [])), ("0–3", picks.get("0-3", []))]
    return {"timezone": getattr(ctx.tz,"key",None) or "UTC", "text_format": 2, "author": name, "major": clean(ctx.snapshot.name), "stage": clean(stage.title),
            "stage_key": stage.key, "kind": stage.kind, "saved": True, "locked": stage.status in (LIVE, FINISHED) or (stage.status == "open" and not stage.is_open()),
            "rounds": [{"label": label, "teams": [clean(t, 48) for t in teams if t]} for label, teams in rounds],
            "correct": ev["correct"] if ev else None, "total": PLAYOFF_TOTAL if stage.kind == "playoffs" else SWISS_TOTAL,
            "threshold":ctx.cfg.pass_threshold if stage.kind=="swiss" else None,
            "finished":stage.status == FINISHED,
            "evaluation":{k:ev[k] for k in ("correct","wrong","pending","passed","failed","challenges_done") if k in ev} if ev else None,
            **({"late": True} if late else {})}


# Release v1.0 (BUG-64): how a card of a late forecast (see card_payload) is marked.
LATE_MARK = "🕓 Поздний прогноз · не в зачёт"
LATE_SUFFIX = " · поздний, не в зачёт"

CATEGORY_EMOJI={"3–0":"🔥","Проход":"✅","0–3":"💀",
                "Четвертьфиналы":"⚔️","Полуфиналы":"🏅","Чемпион":"🏆"}

def card_text(payload, emojis=None, *, formatted=False, legacy=False):
    e = html.escape if formatted else str
    head = f"🎯 Pick’em — {e(payload['author'])}"
    if formatted:
        head = f"<b>{head}</b>"
    event = e(payload["stage"])+" · "+e(payload["major"])
    late = payload.get("late") is True
    lock = LATE_MARK if late else "🔒 Зафиксирован" if payload["locked"] else "✅ Сохранён"
    paragraphs = [head, event, lock] if legacy else [head + "\n" + event, lock]
    for row in payload["rounds"]:
        teams = []
        for name in row["teams"]:
            teams.append(format_team(name, emojis) if formatted else e(name))
        separator = " " if legacy else "\n"
        paragraphs.append(f"{CATEGORY_EMOJI.get(row['label'], '🎯')} {e(row['label'])}:" + separator + (", ".join(teams) or "—"))
    if legacy and payload.get("published_at"):
        paragraphs.append("Снимок: " + time.strftime("%d.%m.%Y %H:%M UTC",time.gmtime(payload["published_at"])))
    if payload["correct"] is not None:
        line=f"Угадано: {payload['correct']}/{payload['total']}"
        threshold=payload.get("threshold")
        if late:
            line += LATE_SUFFIX
        elif type(threshold) is int:
            left=max(0,threshold-payload["correct"])
            if not left:
                line += " · зачёт получен"
            elif payload.get("finished") or (payload.get("evaluation") or {}).get("failed"):
                line += " · зачёт не получен"
            else:
                line += f" · ещё {left} до зачёта"
        elif (payload.get("evaluation") or {}).get("challenges_done") is not None:
            line += f" · зачётов: {payload['evaluation']['challenges_done']}/3"
        paragraphs.append(line)
    else:
        paragraphs.append("Результаты пока не доступны")
    return ("\n" if legacy else "\n\n").join(paragraphs)


def article(ctx, token, payload, emojis=None, *, legacy=False):
    view, own = share_link(ctx, token), public_link(ctx)
    if not view or not own:
        raise ShareError("Ссылка Mini App недоступна")
    return InlineQueryResultArticle(
        id=hashlib.sha256(token.encode()).hexdigest()[:32],
        title="Поделиться сохранённым прогнозом",
        description=f"{payload['major']} · {payload['stage']}"[:150],
        input_message_content=InputTextMessageContent(message_text=card_text(payload, emojis, formatted=True, legacy=legacy),
                                                       parse_mode="HTML", disable_web_page_preview=True),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Открыть прогноз", url=view)],
            [InlineKeyboardButton(text="Мой Pick’em", url=own)]
        ]))


class ShareService:
    def __init__(self):
        self.previews = OrderedDict()
        self.emoji_cache = {}
        self.emoji_until = 0
        self.emoji_lock = asyncio.Lock()

    async def emojis(self, ctx):
        """Operator verifies semantic mapping by inspecting pack. Bot verifies membership/type."""
        if time.monotonic() < self.emoji_until:
            return self.emoji_cache
        async with self.emoji_lock:
            if time.monotonic() < self.emoji_until:
                return self.emoji_cache
            self.emoji_cache = {}
            self.emoji_until = time.monotonic() + 300
            try:
                if os.getenv("TEAM_EMOJI_MODE", "auto") != "auto":
                    return {}
                raw = os.getenv("SHARE_TEAM_EMOJI_JSON", "")
                if not raw or len(raw) > 32768:
                    return {}
                mapping = json.loads(raw)
                if not isinstance(mapping, dict):
                    return {}
                pack = await asyncio.wait_for(ctx.bot.get_sticker_set(PACK), timeout=3)
                if pack.name.casefold() != PACK.casefold() or str(getattr(pack,"sticker_type","custom_emoji")).split(".")[-1].lower()!="custom_emoji":
                    return {}
                ids = {s.custom_emoji_id for s in pack.stickers
                       if str(s.type).split(".")[-1].lower() == "custom_emoji" and s.custom_emoji_id}
                self.emoji_cache = {k: v for k, v in mapping.items()
                                    if isinstance(k, str) and isinstance(v, str) and re.fullmatch(r"[0-9]{1,24}", v) and v in ids}
            except Exception:
                pass
            return self.emoji_cache

    async def current(self, ctx, user, key):
        snap = ctx.snapshot
        st = snap.stages.get(key)
        if not allowed(ctx, st):
            raise ShareError("Публикация этой стадии пока запрещена настройками видимости")
        picks, revisions = await ctx.db.get_user_pick_state(snap.key, int(user["id"]))
        if not picks.get(key):
            raise ShareError("Сначала сохраните прогноз")
        # Release v1.0 (BUG-64): a forecast edited after the official deadline is published as the
        # version that counts (saved before the deadline), with its score, as the rating counts
        # it; with no such version, the late one is published only with the mark «поздний, не в
        # зачёт». Before, the late version was published as «Зафиксирован … зачёт получен».
        ontime = await ctx.db.get_ontime_versions(snap.key, int(user["id"]))
        published = ontime.get(key) or picks[key]
        late = key in ontime and not ontime[key]
        try:
            validated = validate(st, published)
            if validated != published:
                raise PickError("Состав изменился")
        except PickError:
            raise ShareError("Прогноз неполный или не соответствует составу стадии") from None
        if ctx.snapshot is not snap or not allowed(ctx, st):
            raise ShareError("Данные изменились. Повторите предпросмотр")
        revision=revisions.get(key,0)
        payload=card_payload(ctx,st,published,user,late=late)
        # Only canonical roster IDs address a logo: the owner's approved PNG (v1.3.1, same
        # registry as the Mini App) or, since 1.4.0 fix 3, the WebP the bot downloaded from
        # HLTV for this Major or the nearest one, by its content hash. A team without either
        # gets the shield emblem on the picture, never initials.
        from .logos import registry
        from .team_logos import sha_for
        approved=registry()
        logos={}
        for team in st.teams:
            if type(team.id) is int and 0<team.id<2**31:
                if team.id in approved:
                    logos[clean(team.name,48)]={"png":team.id}
                elif sha_for(team.id, snap.key):
                    logos[clean(team.name,48)]={"webp":sha_for(team.id, snap.key)}
        payload.update(_major_key=snap.key,_revision=revision,_fact_revision=getattr(snap,"snapshot_revision",0),_logos=logos)
        return snap.key,revision,payload

    async def preview(self, ctx, user, key):
        major, revision, payload = await self.current(ctx, user, key)
        token = secrets.token_urlsafe(24)
        now = time.time()
        from .media_share import service as media_service
        capture=await media_service(ctx).captured(ctx,int(user["id"]),payload)
        payload["published_at"] = capture or int(now)
        while self.previews and next(iter(self.previews.values()))[0] < now:
            self.previews.popitem(last=False)
        self.previews[token] = (now + PREVIEW_TTL, int(user["id"]), major, revision, payload)
        while len(self.previews) > 512:
            self.previews.popitem(last=False)
        # v1.3.2: the name exactly as the picture draws it (emoji and glyphs outside
        # the card font are left out); the Mini App tells the author before publishing.
        from .card_renderer import card_author
        return {"token": token, "preview": card_text(payload), "preview_payload": payload,
                "card_author": card_author(payload["author"]), "expires_in": PREVIEW_TTL}

    async def confirm(self, ctx, user, token, prepared):
        if not capability(ctx)[0] or not TOKEN.fullmatch(token):
            raise ShareError("Публикация недоступна")
        row = self.previews.get(token)
        uid = int(user["id"])
        if not row or row[0] < time.time() or row[1] != uid:
            raise ShareError("Предпросмотр истёк. Создайте новый")
        _, _, major, revision, payload = row
        current = await self.current(ctx, user, payload["stage_key"])
        if not unchanged(current, major, revision, payload):
            raise ShareError("Прогноз или результаты изменились. Создайте новый предпросмотр")
        payload = {**payload, "_logos": current[2].get("_logos", {})}
        # Distinct owner-bound inline and recipient read-only tokens.
        view, inline = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        now = int(time.time())
        if not await ctx.db.save_pick_share(view, inline, uid, major, payload, now + SHARE_TTL, now + INLINE_TTL, revision):
            raise ShareError("Прогноз изменился или достигнут лимит публикаций. Создайте новый предпросмотр")
        result = {"query": "share pickem " + inline, "username": ctx.bot_username, "prepared_id": None}
        if os.getenv("TEAM_EMOJI_INLINE_CONFIRMED") == "1" or (prepared and os.getenv("TEAM_EMOJI_PREPARED_CONFIRMED") == "1") or os.getenv("TEAM_EMOJI_DIRECT_CONFIRMED")=="1":
            verified = await self.emojis(ctx)
        else:
            verified = {}
        if (ctx.snapshot.key != major or not allowed(ctx, ctx.snapshot.stages.get(payload["stage_key"]))):
            await ctx.db.revoke_pick_share(inline, uid)
            raise ShareError("Видимость или мажор изменились. Создайте новый предпросмотр")
        if prepared:
            emojis = stage_icons(ctx.snapshot.stages.get(payload["stage_key"]),verified) if os.getenv("TEAM_EMOJI_PREPARED_CONFIRMED") == "1" else {}
            for mapping in ([emojis, {}] if emojis else [{}]):
                try:
                    msg = await asyncio.wait_for(ctx.bot.save_prepared_inline_message(
                        user_id=uid, result=article(ctx, view, payload, mapping),
                        allow_user_chats=True, allow_group_chats=True,
                        allow_bot_chats=False, allow_channel_chats=False), timeout=4)
                    result["prepared_id"] = msg.id
                    result["expiration_date"] = int(msg.expiration_date.timestamp()) if hasattr(msg.expiration_date, "timestamp") else int(msg.expiration_date)
                    break
                except TelegramBadRequest as exc:
                    if not mapping or "emoji" not in str(exc).lower():
                        break
                    continue
                except Exception:
                    break
        self.previews.pop(token, None)
        return result

    async def confirm_image(self,ctx,user,token,prepared):
        from .media_share import service as media_service, result as photo_result
        if not capability(ctx)[0] or not TOKEN.fullmatch(token):
            raise ShareError("Публикация недоступна")
        row=self.previews.get(token)
        uid=int(user["id"])
        if not row or row[0]<time.time() or row[1]!=uid:
            raise ShareError("Предпросмотр истёк. Создайте новый")
        _,_,major,revision,payload=row
        async def authorize():
            if self.previews.get(token) is not row or row[0]<time.time():
                raise ShareError("Предпросмотр истёк")
            current=await self.current(ctx,user,payload["stage_key"])
            if not unchanged(current,major,revision,payload):
                raise ShareError("Прогноз или результаты изменились. Создайте новый предпросмотр")
            return current
        # 1.4.0 fix 3: the picture draws the logos stored now, also one downloaded after the preview.
        payload={**payload,"_logos":(await authorize())[2].get("_logos",{})}
        svc=media_service(ctx)
        key,file_id=await svc.get(ctx,uid,payload,authorize)
        await authorize()
        from .media_share import enabled
        if not enabled(ctx):raise ShareError("Карточки отключены")
        view,inline=secrets.token_urlsafe(24),secrets.token_urlsafe(24)
        now=int(time.time())
        data={**payload,"_media_key":key}
        if not await ctx.db.save_pick_share(view,inline,uid,major,data,now+SHARE_TTL,now+INLINE_TTL,revision):
            raise ShareError("Прогноз изменился или достигнут лимит публикаций")
        self.previews.pop(token,None)
        return await self._prepare_image(ctx,uid,inline,view,data,file_id,prepared)

    async def _prepare_image(self,ctx,uid,inline,view,payload,file_id,prepared):
        from .media_share import result as photo_result
        out={"query":"share pickem "+inline,"username":ctx.bot_username,"prepared_id":None,"format":"image"}
        if not await get_shared(ctx,inline,owner=uid):
            raise ShareError("Публикация отозвана или недоступна")
        if prepared:
            try:
                msg=await asyncio.wait_for(ctx.bot.save_prepared_inline_message(
                    user_id=uid,result=photo_result(ctx,view,payload,file_id),
                    allow_user_chats=True,allow_group_chats=True,allow_bot_chats=False,allow_channel_chats=False),4)
                out["prepared_id"]=msg.id
                out["expiration_date"]=int(msg.expiration_date.timestamp()) if hasattr(msg.expiration_date,"timestamp") else int(msg.expiration_date)
            except TelegramBadRequest as exc:
                # Only known invalid media errors invalidate the scoped cache.
                if any(x in str(exc).lower() for x in ("wrong file identifier","wrong file_id","file reference","file_id_invalid","file identifier")):
                    await ctx.db._w("DELETE FROM share_media WHERE cache_key=? AND owner=?",(payload["_media_key"],uid))
                    await ctx.db.revoke_pick_share(inline,uid)
                    raise ShareError("Фото устарело. Создайте новый предпросмотр или выберите текст.") from None
            except Exception:
                pass
        if not await get_shared(ctx,inline,owner=uid):raise ShareError("Публикация отозвана")
        return out

    async def renew_image(self,ctx,user,inline,prepared):
        from .media_share import service as media_service
        uid=int(user["id"])
        payload=await get_shared(ctx,inline,owner=uid,renew=True)
        if not payload or not payload.get("_media_key"):
            raise ShareError("Публикация истекла или отозвана")
        file_id=await media_service(ctx).lookup(ctx,uid,payload["_media_key"])
        if not file_id:raise ShareError("Фото недоступно. Создайте новый предпросмотр")
        if not await ctx.db._w("UPDATE pick_shares SET inline_expires=min(expires,?) WHERE inline_hash=? AND owner=? AND expires>?",(int(time.time())+INLINE_TTL,hashlib.sha256(inline.encode()).hexdigest(),uid,int(time.time()))):
            raise ShareError("Публикация отозвана")
        return await self._prepare_image(ctx,uid,inline,payload["_view"],payload,file_id,prepared)


def service(ctx):
    if getattr(ctx, "share_service", None) is None:
        ctx.share_service = ShareService()
    return ctx.share_service


async def get_shared(ctx, token, owner=None, *, renew=False):
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        return None
    row = await ctx.db.get_pick_share(token, inline=owner is not None, allow_expired_inline=bool(renew and owner is not None))
    if not row or (owner is not None and row["owner"] != owner):
        return None
    if row["major"] == ctx.snapshot.key:
        if not allowed(ctx, ctx.snapshot.stages.get(row["data"]["stage_key"])):
            return None
    elif not ctx.settings.show_picks_before_lock and not row["data"]["locked"]:
        return None
    data = row["data"]
    return data if owner is not None else {k:v for k,v in data.items() if not k.startswith("_")}


async def inline_article(ctx, query, uid):
    match = re.fullmatch(r"share pickem ([A-Za-z0-9_-]{32})", query or "")
    if not match:
        return []
    token = match.group(1)
    payload = await get_shared(ctx, token, owner=uid)
    if not payload:
        return []
    if payload.get("_media_key"):
        from .media_share import service as media_service, result as photo_result
        file_id=await media_service(ctx).lookup(ctx,uid,payload["_media_key"])
        # Release v1.0 (BUG-85): the owner may have revoked the publication while the picture was
        # looked up; it is read again, and a revoked one is answered with nothing.
        if not await get_shared(ctx, token, owner=uid):
            return []
        if file_id:
            return [photo_result(ctx,payload["_view"],payload,file_id)]
        # 1.4.1 MED-01 (MEDIA-10): the picture is gone (refused by Telegram, expired or evicted).
        # The owner gets the text of the same approved publication instead of an empty list.
    # The text always includes team names; plain fallback is safe on all inline clients.
    emojis = cached(ctx,"inline",ctx.snapshot.stages.get(payload["stage_key"]))
    # Pending tokens approved before 1.2.4 retain their original representation.
    return [article(ctx, payload["_view"], payload, emojis, legacy=payload.get("text_format") != 2)]
