"""Owner-scoped photo cache, explicit consent only, one render/upload worker."""
from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import re
import time
from collections import Counter
from aiogram.types import BufferedInputFile, InlineQueryResultCachedPhoto
from aiogram.exceptions import TelegramRetryAfter, TelegramBadRequest, TelegramForbiddenError
from .card_renderer import isolated, render, VERSION
from .sharing import ShareError, article, allowed
from . import perf

log=logging.getLogger(__name__)
# 1.4.0 fix 9: an upload whose outcome is unknown (network error, the 10 s timeout, a restart
# during the upload) no longer switches pictures off for good. Only a personal picture
# (owner != 0) sets the flag, it holds the time it was set and blocks personal uploads for
# UNCERTAIN_TTL; public pictures (owner 0: public data, private channel) are never blocked.
# A flag «1» from fix 8 and older counts as long expired.
PUBLIC=0
UNCERTAIN_TTL=600
OVERDUE_KEEP=7*86400   # Release v1.0 (BUG-84): how long an overdue record stays in «Система»
UNCERTAIN_TEXT="Не подтверждена предыдущая загрузка картинки. Выберите текст или повторите через несколько минут."

def flag_key(ctx):
    return "media:uncertain:"+scope(ctx)

async def uncertain(ctx,clear=True):
    """True while a personal picture's upload is unconfirmed, for at most UNCERTAIN_TTL seconds."""
    value=await ctx.db.get_setting(flag_key(ctx))
    if not value:return False
    try:since=int(value)
    except (TypeError,ValueError):since=0
    if time.time()-since<UNCERTAIN_TTL:return True
    if clear:
        await ctx.db.delete_setting(flag_key(ctx))
        log.warning("Media: загрузка картинки не подтверждена, загрузки снова разрешены; в служебном канале может остаться лишняя картинка")
    return False

def enabled(ctx):
    return bool(ctx.settings.share_image_enabled and ctx.settings.share_media_chat_id < -1000000000000 and re.fullmatch(r"[0-9]+",scope(ctx)))

def scope(ctx):
    # Bot ID, not token or username. Token rotation for same bot preserves scope.
    return ctx.settings.bot_token.split(":",1)[0]

def key_for(ctx,uid,payload,content_only=False):
    # 1.4.0 fix 3: «_logos» names each team's logo by content (owner PNG id or WebP hash), so a
    # newly downloaded logo makes a new picture instead of reusing one with the emblem.
    body={k:v for k,v in payload.items() if (not k.startswith("_") or k in ("_major_key","_revision","_fact_revision","_logos")) and (not content_only or k!="published_at")}
    return hashlib.sha256(json.dumps([scope(ctx),uid,VERSION,body],ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()

def result(ctx,view,payload,file_id):
    text=article(ctx,view,payload)
    return InlineQueryResultCachedPhoto(id=text.id,photo_file_id=file_id,title=text.title,
        caption=f"{payload['stage']} · {payload['major']}",parse_mode=None,reply_markup=text.reply_markup)

class Media:
    def __init__(self):
        self.lock=asyncio.Lock()
        # 1.4.0 fix 4: a second stage, so the next card renders while the previous one
        # uploads (PERF_SHARE_PIPELINE). Still one render and one upload at a time, so the
        # single «media:uncertain» flag keeps its meaning.
        self.upload_lock=asyncio.Lock()
        self.inflight={}      # cache key -> Future of the same card already in work
        self.uploading=False
        self.channel_ok=(0,0.0)   # (channel, monotonic deadline) of the last passed check
        self.waiters=0; self.metrics=Counter();self.cooldown=0

    async def check_private(self,ctx,channel):
        """The channel is a channel without a public name. A failed check also ends the cached
        check of PERF_CHANNEL_CHECK_TTL."""
        chat=await asyncio.wait_for(ctx.bot.get_chat(channel),4)
        if chat.id!=channel or str(chat.type).split(".")[-1].lower()!="channel" or getattr(chat,"username",None) or bool(getattr(chat,"active_usernames",[]) or []):
            self.channel_ok=(0,0.0)
            raise ShareError("Нужен закрытый служебный канал. Выберите текст.")

    async def check_channel(self,ctx):
        channel=ctx.settings.share_media_chat_id
        if perf.CHANNEL_CHECK_TTL and self.channel_ok[0]==channel and time.monotonic()<self.channel_ok[1]:
            self.metrics["channel_check_cached"]+=1
            return
        await self.check_private(ctx,channel)
        # Telegram does not expose channel membership privacy as an ACL list.
        me=await asyncio.wait_for(ctx.bot.get_me(),4)
        member=await asyncio.wait_for(ctx.bot.get_chat_member(channel,me.id),4)
        if str(member.status).split(".")[-1].lower()!="administrator" or not getattr(member,"can_post_messages",False) or not getattr(member,"can_delete_messages",False):
            raise ShareError("Нет прав публикации и очистки. Выберите текст.")
        self.channel_ok=(channel,time.monotonic()+perf.CHANNEL_CHECK_TTL)

    async def captured(self,ctx,uid,payload):
        if not enabled(ctx):return None
        key=key_for(ctx,uid,payload,True)
        rows=await ctx.db._q("SELECT captured FROM share_media WHERE content_key=? AND owner=? AND bot_scope=? AND expires>? ORDER BY captured DESC LIMIT 1",(key,uid,scope(ctx),int(time.time())))
        return rows[0][0] if rows else None

    async def lookup(self,ctx,uid,key):
        if not enabled(ctx) or not isinstance(key,str) or not re.fullmatch(r"[a-f0-9]{64}",key):return None
        rows=await ctx.db._q("SELECT file_id FROM share_media WHERE cache_key=? AND bot_scope=? AND owner=? AND expires>?",(key,scope(ctx),uid,int(time.time())))
        return rows[0][0] if rows else None

    async def drop(self,ctx,uid,file_id):
        """1.4.1 MED-01 (MEDIA-10): Telegram refused this owner's stored picture. Only that owner's
        rows with this file_id go (scoped invalidation); the next lookup misses."""
        self.metrics["rejected"]+=1
        return await ctx.db._w("DELETE FROM share_media WHERE owner=? AND bot_scope=? AND file_id=?",(uid,scope(ctx),file_id))

    async def get(self,ctx,uid,payload,authorize,renderer=None):
        if not enabled(ctx):raise ShareError("Карточки отключены. Выберите текст.")
        if self.waiters>=perf.SHARE_QUEUE_MAX:raise ShareError("Очередь занята. Повторите позднее или выберите текст.")
        self.waiters+=1
        try:
            if not perf.SHARE_PIPELINE:
                async with self.lock:
                    prepared=await self._prepare(ctx,uid,payload,authorize,renderer)
                    if prepared[0]=="hit":return prepared[1],prepared[2]
                    return await self._finish(ctx,uid,payload,authorize,prepared)
            async with self.lock:
                prepared=await self._prepare(ctx,uid,payload,authorize,renderer)
            if prepared[0]=="hit":return prepared[1],prepared[2]
            if prepared[0]=="wait":
                # Served without a new render or upload: counted as a hit, like a cache hit.
                self.metrics["hits"]+=1;self.metrics["joined"]+=1
                try:return await asyncio.shield(prepared[1])
                except ShareError:raise
                except Exception:raise ShareError("Не удалось подготовить карточку. Повторите позднее или выберите текст.") from None
            return await self._finish(ctx,uid,payload,authorize,prepared)
        finally:self.waiters-=1

    async def _prepare(self,ctx,uid,payload,authorize,renderer):
        """Cache lookup and render (under self.lock)."""
        await authorize()
        if not enabled(ctx):raise ShareError("Карточки отключены")
        key=key_for(ctx,uid,payload)
        old=await self.lookup(ctx,uid,key)
        if old:
            self.metrics["hits"]+=1
            await ctx.db._w("UPDATE share_media SET used=? WHERE cache_key=?",(int(time.time()),key))
            return "hit",key,old
        if key in self.inflight:return "wait",self.inflight[key]
        self.metrics["misses"]+=1
        if time.monotonic()<self.cooldown:raise ShareError("Подготовка временно недоступна. Выберите текст.")
        # While this process uploads, the flag is ours; it is checked again before the upload.
        if uid!=PUBLIC and not self.uploading and await uncertain(ctx):
            raise ShareError(UNCERTAIN_TEXT)
        now=int(time.time())
        await ctx.db._w("DELETE FROM share_media WHERE cache_key IN (SELECT cache_key FROM share_media WHERE expires<=? LIMIT 100)",(now,))
        # Release v1.0 (BUG-84): only pictures still waiting for their removal fill the queue;
        # overdue records (the bot can no longer remove those messages) are kept apart.
        count=(await ctx.db._q("SELECT count(*) FROM share_staging WHERE status='pending'"))[0][0]
        if count>=ctx.settings.share_cache_rows:raise ShareError("Лимит служебной очереди. Выберите текст.")
        try:
            await self.check_channel(ctx)
            start=time.monotonic()
            # Shield CPU worker so cancellation cannot release the slot before thread exits.
            # 1.4.0 fix 3: the stored WebP logos are read here, before the render thread; since
            # fix 8 for the public cards too (renderer=render_public).
            from .team_logos import STORE
            images=await STORE.images_for(payload.get("_logos")) if STORE is not None and payload.get("_logos") else {}
            # Release v1.0 (BUG-09): drawn in the render process with hard limits (card_renderer.isolated).
            task=asyncio.create_task(asyncio.to_thread(isolated,renderer or render,payload,images))
            try:data=await asyncio.shield(task)
            except asyncio.CancelledError:
                await asyncio.gather(task,return_exceptions=True);raise
            except ValueError:
                # Deterministic: this content does not fit the card limits, a retry
                # gives the same result. Glyphs are no longer a reason (v1.3.2).
                self.metrics["refused"]+=1
                raise ShareError("Этот прогноз не помещается в карточку. Выберите текст.") from None
            self.metrics["renders"]+=1;self.metrics["render_ms_last"]=round((time.monotonic()-start)*1000)
            self.metrics["bytes_last"]=len(data)
        except ShareError:raise
        except Exception:
            self.metrics["failures"]+=1
            raise ShareError("Не удалось подготовить карточку. Повторите позднее или выберите текст.") from None
        fut=asyncio.get_running_loop().create_future()
        fut.add_done_callback(lambda f:f.cancelled() or f.exception())
        self.inflight[key]=fut
        return "render",key,data,now,fut

    async def _finish(self,ctx,uid,payload,authorize,prepared):
        """Upload (under self.upload_lock) and publish the result to joined requests."""
        _,key,data,now,fut=prepared
        try:
            async with self.upload_lock:
                self.uploading=True
                try:result=await self._upload(ctx,uid,payload,authorize,key,data,now)
                finally:self.uploading=False
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc if isinstance(exc,ShareError) else ShareError("Не удалось подготовить карточку. Повторите позднее или выберите текст."))
            raise
        else:
            if not fut.done():fut.set_result(result)
            return result
        finally:
            if self.inflight.get(key) is fut:del self.inflight[key]

    async def _upload(self,ctx,uid,payload,authorize,key,data,now):
        try:
            await authorize()
            if time.monotonic()<self.cooldown:raise ShareError("Подготовка временно недоступна. Выберите текст.")
            personal=uid!=PUBLIC
            if personal:
                if await uncertain(ctx):raise ShareError(UNCERTAIN_TEXT)
                # Release v1.0 (BUG-83): a personal picture goes to the channel only after a fresh
                # look at its privacy. The cached check (PERF_CHANNEL_CHECK_TTL) still covers the
                # bot's rights and public pictures; a channel made public meanwhile gets nothing.
                await self.check_private(ctx,ctx.settings.share_media_chat_id)
                await ctx.db.set_setting(flag_key(ctx),str(int(time.time())))
            try:
                sent=await asyncio.wait_for(ctx.bot.send_photo(ctx.settings.share_media_chat_id,BufferedInputFile(data,filename="pickem.png")),timeout=10)
            except TelegramRetryAfter as exc:
                self.cooldown=time.monotonic()+max(1,exc.retry_after)
                if personal:await ctx.db.delete_setting(flag_key(ctx))
                raise
            except (TelegramBadRequest,TelegramForbiddenError):
                self.channel_ok=(0,0.0)
                if personal:await ctx.db.delete_setting(flag_key(ctx))
                raise
            self.metrics["uploads"]+=1
            # Record independent cleanup first, even when cache admission fails.
            try:
                await ctx.db._w("INSERT INTO share_staging VALUES (?,?,?,?,?,?)",(scope(ctx),ctx.settings.share_media_chat_id,sent.message_id,now,now+3600,"pending"))
            except Exception:
                try:await asyncio.wait_for(ctx.bot.delete_message(ctx.settings.share_media_chat_id,sent.message_id),4)
                except Exception:log.warning("Media staging cleanup requires operator review")
                raise
            if personal:await ctx.db.delete_setting(flag_key(ctx))
            photos=getattr(sent,"photo",None) or []
            if not photos:raise ShareError("Telegram не вернул фото. Выберите текст.")
            file_id=max(photos,key=lambda p:p.width*p.height).file_id
            if not isinstance(file_id,str) or not 1<=len(file_id)<=1024 or not re.fullmatch(r"[A-Za-z0-9_-]+",file_id):raise ShareError("Некорректный ответ Telegram")
            await authorize()
            excess=(await ctx.db._q("SELECT count(*) FROM share_media"))[0][0]-ctx.settings.share_cache_rows+1
            if excess>0:await ctx.db._w("DELETE FROM share_media WHERE cache_key IN (SELECT cache_key FROM share_media ORDER BY used LIMIT ?)",(min(excess,100),))
            if (await ctx.db._q("SELECT count(*) FROM share_media"))[0][0]>=ctx.settings.share_cache_rows:raise ShareError("Лимит кэша")
            await ctx.db._w("INSERT OR REPLACE INTO share_media VALUES (?,?,?,?,?,?,?,?,?,?)",(key,scope(ctx),uid,file_id,now,now,now+ctx.settings.share_cache_days*86400,len(data),key_for(ctx,uid,payload,True),payload["published_at"]))
            return key,file_id
        except ShareError:raise
        except Exception:
            self.metrics["failures"]+=1
            raise ShareError("Не удалось подготовить карточку. Повторите позднее или выберите текст.") from None

    async def cleanup(self,ctx):
        now=int(time.time())
        await ctx.db._w("DELETE FROM share_media WHERE cache_key IN (SELECT cache_key FROM share_media WHERE expires<=? LIMIT 100)",(now,))
        # Release v1.0 (BUG-84): a picture the bot could not remove within 47 hours (Telegram lets a
        # bot delete a channel message for 48 hours) becomes «overdue»: it is written to the log for
        # the owner, shown in «Система» for OVERDUE_KEEP and then forgotten. It never fills the queue.
        await ctx.db._w("DELETE FROM share_staging WHERE status='overdue' AND due<=?",(now,))
        overdue=await ctx.db._w("UPDATE share_staging SET status='overdue',due=? WHERE status='pending' AND created<=?",(now+OVERDUE_KEEP,now-47*3600))
        if overdue:
            self.metrics["overdue"]+=overdue
            log.warning("Медиа: %s картинок в служебном канале не удалось удалить за 47 ч; удалите их в канале вручную",overdue)
        # Clean only known messages in currently approved channel for current bot.
        if not ctx.settings.share_media_chat_id:return
        rows=await ctx.db._q("SELECT channel,message,created FROM share_staging WHERE bot_scope=? AND channel=? AND status='pending' AND due<=? LIMIT 10",(scope(ctx),ctx.settings.share_media_chat_id,now))
        for row in rows:
            try:
                ok=await asyncio.wait_for(ctx.bot.delete_message(row["channel"],row["message"]),4)
                if not ok:raise RuntimeError()
            except TelegramRetryAfter as exc:
                await ctx.db._w("UPDATE share_staging SET due=? WHERE bot_scope=? AND channel=? AND message=?",(now+max(60,exc.retry_after),scope(ctx),row["channel"],row["message"]))
                break
            except Exception:
                self.metrics["cleanup_errors"]+=1
                await ctx.db._w("UPDATE share_staging SET due=? WHERE bot_scope=? AND channel=? AND message=?",(now+1800,scope(ctx),row["channel"],row["message"]))
            else:
                self.metrics["cleaned"]+=1
                await ctx.db._w("DELETE FROM share_staging WHERE bot_scope=? AND channel=? AND message=?",(scope(ctx),row["channel"],row["message"]))

def service(ctx):
    if not hasattr(ctx,"media_service"):ctx.media_service=Media()
    return ctx.media_service

async def stats(ctx):
    svc=service(ctx)
    rows=await ctx.db._q("SELECT status,count(*) n FROM share_staging GROUP BY status")
    return {"enabled":enabled(ctx),"rows":(await ctx.db._q("SELECT count(*) FROM share_media"))[0][0],
            "limit":ctx.settings.share_cache_rows,"staging":{r["status"]:r["n"] for r in rows},"queue":svc.waiters,
            "uncertain":await uncertain(ctx,clear=False),"metrics":dict(svc.metrics)}

async def worker(ctx):
    while True:
        try:await service(ctx).cleanup(ctx)
        except Exception:log.warning("Media cleanup failed; retry scheduled")
        await asyncio.sleep(300)
