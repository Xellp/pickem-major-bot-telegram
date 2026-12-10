"""One durable queue per bot process. Each retry reads Steam before any write."""
from __future__ import annotations
import asyncio
import json
import time
import logging
from .config import STAGE_KEYS
from .queue_store import MANUAL_PRIORITY, QueueStore
from .network import backoff
from .steam import (SteamError, ERROR, UNMAPPED, PENDING, WAIT_CODE, WAIT_TEXT, WAIT_DELAY,
                    WAIT_EXPIRED_TEXT, CONFLICT, STATUS_TEXT)

log = logging.getLogger(__name__)
TEMPORARY = (408, 429, 500, 502, 503, 504)
NOT_SET_UP_TEXT = "Pick'em Steam ещё не открыл эту стадию · в игре пока нечего взять"   # 1.5.1 (FA-01)
REOPEN_CHECK = 30        # seconds between the checks for a closed stage that opened again (BUG-31)
# 1.5.1 (Xel 2026-12-09): «Автосинхронизация» on = the bot syncs the player's open stages by itself every
# 30 minutes, at :00 and :30 (and after a save, and the final import at a stage's start, as before).
AUTO_PERIOD = 1800

LABELS={'queued':'Запланировано','running':'В процессе','retry_wait':'Ожидание повторной попытки',
        'success':'Проверено','failed':'Ошибка синхронизации','cancelled':'Отменено','expired':'Приём закрыт'}
class SteamQueue:
    def __init__(self,steam):
        self.steam=steam; self.ctx=steam.ctx; self.store=QueueStore(self.ctx.db)
        self.major=self.ctx.cfg.key
        self.wake=asyncio.Event()
        self.closed=set(); self.closed_read=False        # Release v1.0 (BUG-31): see reopened()
    async def request(self,uid,mode='auto',stage=None,automatic=False):
        if self.ctx.cfg.key!=self.major or not await self.steam.get_link(uid):
            raise SteamError('Steam не привязан к текущему мажору')
        report={'time':int(time.time()),'stages':{}}
        for key in ([stage] if stage else STAGE_KEYS):
            st=self.ctx.snapshot.stages.get(key)
            if mode=='push' and (not st or not self.steam.can_push(st)):
                report['stages'][key]={'status':'expired','text':LABELS['expired']}; continue
            j=await self.store.enqueue(self.major,uid,key,mode,automatic,10 if automatic else MANUAL_PRIORITY)
            if j: report['stages'][key]={'status':j['status'],'text':LABELS[j['status']]}
        self.wake.set()
        return report
    async def close_stage(self,stage,phase='initial'):
        count=await self.store.close_stage(self.major,stage,phase)
        self.closed.add(stage)
        self.wake.set()
        return count
    def stage_closed(self,stage):
        """The rule of Updater._schedule_closed: the stage started or finished, Steam answered 410 for
        it, or its Steam deadline passed."""
        from .major import FINISHED, LIVE
        cutoff=stage.steam_lock_at or stage.lock_at
        return stage.status in (LIVE,FINISHED) or stage.key in self.steam.closed_stages or bool(cutoff and time.time()>=cutoff)
    async def reopened(self):
        """Release v1.0 (BUG-31): a stage closed for Steam that is open again (the sporting data proved it
        had not started, or its event was corrected) loses its close markers, so that its next close
        queues a new final import from the game. Before, the markers of the first close stayed and the
        picks the player changed in the game meanwhile were never imported. Reads the database once;
        after that it costs nothing until a closed stage opens again."""
        if self.ctx.cfg.key!=self.major: return []
        if not self.closed_read:
            self.closed|=await self.store.closed_stages(self.major); self.closed_read=True
        stages=self.ctx.snapshot.stages
        again=[key for key in self.closed if key in stages and not self.stage_closed(stages[key])]
        for key in again:
            await self.store.reopen_stage(self.major,key)
            self.closed.discard(key)
            log.info("Steam: стадия %s снова открыта; при закрытии будет новый импорт из игры",key)
        return again
    def periodic_stages(self):
        """1.5.1: the stages the bot syncs by itself: they take forecasts in the bot and in the game (the
        layout of Valve does not say «closed» or «not set up yet»). A closed stage is the final import's."""
        stages=self.ctx.snapshot.stages
        return [key for key in STAGE_KEYS if key in stages and self.steam.can_push(stages[key])
                and self.steam.stage_steam_open(key) is not False and not self.steam.stage_unset(key)]
    async def sync_round(self,uid=None):
        """1.5.1: queues the bot's own sync of the open stages for the players with «Автосинхронизация»
        on (``uid``: one player, who has just turned it on). Returns the number of jobs."""
        if self.ctx.cfg.key!=self.major: return 0
        keys=self.periodic_stages()
        if not keys: return 0
        count=await self.store.enqueue_periodic(self.major,keys,uid)
        if count:
            self.wake.set()
            if uid is None: log.info("Steam: автосинхронизация по расписанию: заданий %d (%s)",count,", ".join(keys))
        return count
    async def periodic(self):
        """1.5.1: every AUTO_PERIOD seconds, at round moments (:00 and :30)."""
        while True:
            await asyncio.sleep(AUTO_PERIOD-time.time()%AUTO_PERIOD+1)
            try: await self.sync_round()
            except asyncio.CancelledError: raise
            except Exception: log.warning("Steam: автосинхронизация по расписанию не поставлена в очередь; повтор через 30 минут")
    async def watch(self):
        while True:
            try: await self.reopened()
            except asyncio.CancelledError: raise
            except Exception: log.warning("Steam: не удалось проверить, открылись ли стадии снова")
            await asyncio.sleep(REOPEN_CHECK)
    async def guard(self,job,push=False):
        if self.ctx.cfg.key!=self.major or self.ctx.snapshot.key!=self.major or ("event_id" in job and job["event_id"]!=self.steam.event_id) or not await self.store.valid(job):
            raise SteamError('Задание отменено: прогноз или привязка изменились', 499)
        stage=self.ctx.snapshot.stages.get(job['stage'])
        if push and (not stage or not self.steam.can_push(stage)):
            raise SteamError('Приём закрыт',410)
    @staticmethod
    def seen_key(job):
        return f"steam:seen:{job['id']}"
    def left_key(self,job):
        """1.4.0 fix 11: the stage's picks in the game as the bot last left them (after a push,
        also an unfinished one, a check or an import) or last saw them when it was about to
        replace them: picks a later push may replace without asking. See SteamSync.may_replace."""
        return f"steam:left:{self.major}:{job['user_id']}:{job['stage']}"
    @staticmethod
    def left_of(job):
        """What the attempt saw or made in the game, kept after every attempt whatever its outcome: a later
        save in the bot makes a new job, and that job has to know the state this one saw or made. Release
        v1.0 (BUG-115): written by finish()/park() in the transaction of the outcome, and only under the
        worker's own claim (BUG-34: never after the link was replaced or removed meanwhile)."""
        left=job.get('game_left')
        if left is None and job.get('game_seen') is not None:
            alt=job.get('game_alt')
            left=job['game_seen'] if alt is None or alt==job['game_seen'] else {'s':job['game_seen'],'a':alt}
        return left
    async def finish(self,job,status,code=None,message=None,delay=0,fail_user=False):
        return await self.store.finish(job,status,code,message,delay,left_key=self.left_key(job),left=self.left_of(job),
                                       seen_key=self.seen_key(job),fail_user=fail_user)
    async def wait_open(self,job,reason):
        """1.4.0 fix 9: Steam keeps the stage closed for bots. Wait for it; waiting uses up no retries."""
        await self.store.park(job,WAIT_CODE,WAIT_TEXT,WAIT_DELAY,left_key=self.left_key(job),left=self.left_of(job))
        if job.get('last_error_code')!=WAIT_CODE:
            log.info("Steam: задание %s (%s, %s) ждёт, пока Steam откроет приём для ботов (%s)",
                     job['id'],job['stage'],job['operation'],reason)
    async def not_set_up(self,job,seen=None):
        """1.5.1 (FA-01): Valve has not set the stage up in its Pick'em yet (SteamSync.stage_unset). A push,
        and the bot's own sync while the stage takes forecasts, wait as for a stage Valve keeps closed (a
        push still waiting at the close expires with it); a player's «Взять из игры» ends with the reason.
        Before, every such job ended «failed» with «Стадия или прогноз не сопоставлены» and the player saw
        a red «Ошибка синхронизации» days before Valve opened the playoff."""
        stage=self.ctx.snapshot.stages.get(job['stage'])
        if job['operation']=='push' or (job['operation']=='auto' and stage is not None and stage.is_open()):
            try: await self.remember(job,seen,read=True)
            except (SteamError,asyncio.TimeoutError): pass
            await self.wait_open(job,'not set up')
        else:
            await self.finish(job,'failed','not_set_up',NOT_SET_UP_TEXT)
    async def remember(self,job,seen=None,read=False):
        """1.4.0 fix 11: keep what the bot last saw in the game for a push that stays waiting or
        retrying, so that picks changed in the game meanwhile are not overwritten. Fix 9 did this
        only when the layout said «closed»; a push parked after HTTP 409 with the stage open in
        the layout had nothing to compare with. ``read``: nothing is known yet, ask Steam once."""
        if job['operation']!='push': return
        state,alt=job.get('game_seen'),job.get('game_alt')
        late=False
        if state is None:
            if seen is not None or not read: return
            state=await self.steam.game_state(job['user_id'],job['stage']) or []
            await self.guard(job,True)
            # The first look at the game comes long after the save and the bot does not know
            # these picks: they may have been put there after the save. Remembered as such.
            late=bool(state) and not self.steam.may_replace(job,state)
            if not late: job['game_seen']=state     # for left_of: a later push may replace these too
        # The plain list is the form fix 9 wrote; the dict adds the state after an upload of
        # unknown outcome («a») and the mark of a late first look («u»).
        record=state
        if (alt is not None and alt!=state) or late:
            record={'s':state}
            if alt is not None and alt!=state: record['a']=alt
            if late: record['u']=1
        await self.ctx.db.set_setting(self.seen_key(job),json.dumps(record))
        if seen is None: await self.store.prune_seen()
    async def opened(self,job):
        """None when Steam says nothing; a waiting job keeps waiting through a failed layout read."""
        try:
            return await self.steam.steam_open(job['stage'])
        except SteamError as exc:
            if job.get('last_error_code')==WAIT_CODE and exc.status in TEMPORARY:
                return False
            raise
    async def process(self,job):
        await self.attempt(job)         # CancelledError passes through: the lease is kept
    async def attempt(self,job):
        seen=None
        try:
            await self.guard(job,job['operation']=='push')
            if job['operation']=='auto' and job.get('automatic'):
                # 1.5.1: the bot's own sync compares the game with what the bot left there (SteamSync.newer_side).
                try: job['left']=json.loads(await self.ctx.db.get_setting(self.left_key(job)) or 'null')
                except ValueError: pass
            if job['operation']=='push':
                seen=await self.ctx.db.get_setting(self.seen_key(job))
                try: job['left']=json.loads(await self.ctx.db.get_setting(self.left_key(job)) or 'null')
                except ValueError: pass
                if await self.opened(job) is False:
                    # Remember what the game held when the push began to wait: picks changed
                    # in the game meanwhile are not overwritten when Steam opens.
                    await self.remember(job,seen,read=True)
                    await self.wait_open(job,'layout')
                    return
                if self.steam.stage_unset(job['stage']):
                    await self.not_set_up(job,seen)            # 1.5.1 (FA-01)
                    return
                if seen:
                    try: known=json.loads(seen)
                    except ValueError: known=None
                    if isinstance(known,dict): job['seen'],job['seen_alt'],job['seen_late']=known.get('s'),known.get('a'),bool(known.get('u'))
                    elif known is not None: job['seen']=known
            if job['attempts']>self.ctx.settings.steam_retries+1:
                await self.finish(job,'failed','retry_limit','Исчерпаны попытки')
            else:
                report=await asyncio.wait_for(self.steam.sync_user(job['user_id'],job['operation'],job['stage'],job=job),timeout=600)
                result=report['stages'].get(job['stage'],{})
                status=result.get('status')
                if status==UNMAPPED and self.steam.stage_unset(job['stage']):
                    await self.not_set_up(job,seen)            # 1.5.1 (FA-01)
                elif status is None or status in (ERROR,UNMAPPED,PENDING):
                    await self.finish(job,'failed','stage_error','Стадия или прогноз не сопоставлены; проверьте код, сетку и steam.aliases')
                elif status==CONFLICT:
                    # Release v1.0 (BUG-56): a conflict with the game is no successful sync. The job ends
                    # «failed» with the code «conflict» and the conflict's text (the player chooses which
                    # picks stay), and the time of the last success stays. Before, it ended «success» and
                    # the profile said «синхронизирован».
                    await self.finish(job,'failed',CONFLICT,result.get('text') or STATUS_TEXT[CONFLICT])
                else:
                    if await self.finish(job,'success'):
                        await self.ctx.db.set_setting(f'steam:last_success:{self.major}',str(time.time()))
                    if job.get('last_error_code')==WAIT_CODE:
                        log.info("Steam: задание %s (%s) выполнено после ожидания: %s",job['id'],job['stage'],status)
        except asyncio.CancelledError:
            # Keep running lease; recover only under exclusive ProcessLock on restart.
            raise
        except (SteamError,asyncio.TimeoutError) as exc:
            code=getattr(exc,'status',None)
            if code==409 and job['operation'] in ('push','auto'):
                # Valve: "not allowed at the time of call", may be unlocked later.
                # Fix 11: remember what the game holds. If Steam does not answer that either,
                # nothing is remembered and the push later asks before it replaces picks the
                # bot does not know (SteamSync.may_replace).
                try: await self.remember(job,seen,read=True)
                except (SteamError,asyncio.TimeoutError): pass
                await self.wait_open(job,'409')
                return
            if code==429:
                until=time.time()+max(60,getattr(exc,'retry_after',0))
                try: self.steam.api.cooldown_until=max(getattr(self.steam.api,'cooldown_until',0),until)
                except AttributeError: pass
                await self.ctx.db.set_setting("steam:global_cooldown",str(until))
            if code is None and self.steam.stage_unset(job['stage']):
                await self.not_set_up(job,seen)                # 1.5.1 (FA-01)
                return
            if code in (410,499):
                message=LABELS['expired' if code==410 else 'cancelled']
                if code==410 and job.get('last_error_code')==WAIT_CODE: message=WAIT_EXPIRED_TEXT
                await self.finish(job,'expired' if code==410 else 'cancelled',str(code),message)
            elif (code in (408,409,429,500,502,503,504) or isinstance(exc,asyncio.TimeoutError)) and job['attempts']<=self.ctx.settings.steam_retries:
                delay=max(backoff(job['attempts']),getattr(exc,'retry_after',0),getattr(self.steam.api,'cooldown_until',0)-time.time())
                text='Временная ошибка Steam ('+(f'HTTP {code}' if code and code!=408 else 'нет связи')+')'
                await self.remember(job,seen)       # fix 11: a retry does not overwrite game picks changed meanwhile
                await self.finish(job,'retry_wait',str(code or 'timeout'),text,delay)
                log.info("Steam: задание %s (%s, %s) повтор через %d с: %s",job['id'],job['stage'],job['operation'],int(delay),code or 'timeout')
            else:
                from .steam import ERRORS
                message=ERRORS.get(code,"Steam: проверьте код, данные и настройки")
                if code==401: message="Steam отклонил API-ключ владельца"
                # Release v1.0 (BUG-41): the player's other waiting jobs fail with this one, in its
                # transaction and only while it holds its claim. A late 403 of a link the player
                # replaced meanwhile (the relink trigger cancelled this job) fails nothing of the new link.
                await self.finish(job,'failed',str(code or 'permanent'),message,fail_user=code==403)
                log.info("Steam: задание %s (%s, %s) не выполнено: %s",job['id'],job['stage'],job['operation'],code or 'permanent')
        except Exception:
            await self.finish(job,'failed','internal','Внутренняя ошибка синхронизации')
            log.warning("Steam: задание %s (%s): внутренняя ошибка",job['id'],job['stage'])
    async def worker(self):
        while True:
            try:
                cooldown=getattr(self.steam.api,'cooldown_until',0)-time.time()
                if cooldown>0:
                    await asyncio.sleep(min(cooldown,30)); continue
                job=await self.store.claim(self.major)
                if job:
                    await self.process(job); continue
                try: await asyncio.wait_for(self.wake.wait(),timeout=1)
                except asyncio.TimeoutError: pass
                self.wake.clear()
            except asyncio.CancelledError: raise
            except Exception:
                logging.getLogger(__name__).warning("Ошибка хранилища очереди Steam; повтор через 5 сек")
                await asyncio.sleep(5)
    async def run(self):
        await self.store.recover(self.major)
        await self.store.prune()
        # Stages already closed before restart must also receive final imports.
        tasks=[asyncio.create_task(self.worker()) for _ in range(self.ctx.settings.steam_workers)]
        tasks.append(asyncio.create_task(self.watch()))       # Release v1.0 (BUG-31)
        tasks.append(asyncio.create_task(self.periodic()))    # 1.5.1: «Автосинхронизация» every 30 minutes
        try: await asyncio.gather(*tasks)
        finally:
            for t in tasks: t.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
