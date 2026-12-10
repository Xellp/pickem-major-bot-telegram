"""SQLite durable outbox. All compound mutations run under Database's thread lock."""
from __future__ import annotations
import asyncio
import time
import json

from .storage import prefix_range

ACTIVE = ("queued", "running", "retry_wait")
TERMINAL = ("success", "failed", "cancelled", "expired")
# 1.4.0 fix 9: a push waiting for Steam to open the stage for bots (see steam.WAIT_CODE).
WAIT_CODE = "not_open"
WAIT_TEXT = "Приём для ботов ещё закрыт · отправлю сам, когда Steam откроет"
WAIT_EXPIRED_TEXT = "Steam так и не открыл приём для ботов до дедлайна · прогноз в игру не отправлен"
SCHEMA = (
    """CREATE TABLE pick_revisions(major TEXT NOT NULL, stage TEXT NOT NULL,user_id INTEGER NOT NULL,
       generation INTEGER NOT NULL, PRIMARY KEY(major,stage,user_id))""",
    """CREATE TABLE pick_imports(major TEXT NOT NULL,stage TEXT NOT NULL,user_id INTEGER NOT NULL,
       generation INTEGER NOT NULL, imported_at REAL NOT NULL, source TEXT NOT NULL, mismatches TEXT NOT NULL,
       PRIMARY KEY(major,stage,user_id))""",
    """CREATE TABLE steam_jobs(id INTEGER PRIMARY KEY, major_key TEXT NOT NULL,user_id INTEGER NOT NULL,
       stage TEXT NOT NULL, operation TEXT NOT NULL CHECK(operation IN ('pull','push','auto')),
       generation INTEGER NOT NULL, priority INTEGER NOT NULL, automatic INTEGER NOT NULL,
       status TEXT NOT NULL CHECK(status IN ('queued','running','retry_wait','success','failed','cancelled','expired')),
       attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL, created_at REAL NOT NULL,
       updated_at REAL NOT NULL, locked_until REAL, last_error_code TEXT, last_error TEXT)""",
    """CREATE UNIQUE INDEX steam_jobs_active ON steam_jobs(major_key,user_id,stage,operation,generation)
       WHERE status IN ('queued','running','retry_wait')""",
    "CREATE INDEX steam_jobs_due ON steam_jobs(major_key,status,next_attempt_at,priority,created_at)",
    "CREATE INDEX steam_jobs_user ON steam_jobs(major_key,user_id,status,stage,id)",
    """INSERT INTO pick_revisions SELECT major,stage,user_id,1 FROM picks""",
    *tuple(f"""CREATE TRIGGER picks_revision_{op.lower()} AFTER {op} ON picks BEGIN
       INSERT INTO pick_revisions VALUES({row}.major,{row}.stage,{row}.user_id,1)
       ON CONFLICT(major,stage,user_id) DO UPDATE SET generation=generation+1;
       END""" for op,row in (("INSERT","NEW"),("UPDATE","NEW"),("DELETE","OLD"))),
    """CREATE TRIGGER steam_jobs_unlink AFTER DELETE ON steam_links BEGIN
       UPDATE steam_jobs SET status='cancelled',updated_at=CAST(strftime('%s','now') AS INTEGER),locked_until=NULL,
       last_error_code='unlink' WHERE major_key=OLD.major AND user_id=OLD.user_id
       AND status IN ('queued','running','retry_wait'); END""",
    """CREATE TRIGGER steam_jobs_relink AFTER UPDATE OF steamid,code_encrypted ON steam_links
       WHEN NEW.steamid!=OLD.steamid OR NEW.code_encrypted!=OLD.code_encrypted BEGIN
       UPDATE steam_jobs SET status='cancelled',updated_at=CAST(strftime('%s','now') AS INTEGER),locked_until=NULL,
       last_error_code='relink' WHERE major_key=OLD.major AND user_id=OLD.user_id
       AND status IN ('queued','running','retry_wait'); END""",
    """CREATE TRIGGER steam_jobs_auto_off AFTER UPDATE OF autosync ON steam_links WHEN NEW.autosync=0 BEGIN
       UPDATE steam_jobs SET status='cancelled',updated_at=CAST(strftime('%s','now') AS INTEGER),locked_until=NULL,
       last_error_code='auto_off' WHERE major_key=OLD.major AND user_id=OLD.user_id AND automatic=1
       AND status IN ('queued','running','retry_wait'); END""",
)

# The job of each stage the player sees (params: major, uid, major, uid): the latest active one, else
# the latest one. 1.4.1: also read by Database.player_state(), together with the rest of the player's
# Mini App state. Release v1.0 (BUG-86): a newer finished job of the stage (a check, an import) no longer
# hides an older one that still waits; the last finished result stays in the link's report.
LATEST = """SELECT id,stage,operation,status,attempts,updated_at,next_attempt_at,last_error_code,last_error
          FROM steam_jobs WHERE major_key=? AND user_id=? AND id IN (
            SELECT coalesce(max(CASE WHEN status IN ('queued','running','retry_wait') THEN id END),max(id))
            FROM steam_jobs WHERE major_key=? AND user_id=? GROUP BY stage) ORDER BY id DESC"""

def latest_of(rows):
    out={}
    for r in rows: out.setdefault(r['stage'],dict(r))
    return out

def revision(c, major, stage, uid):
    row=c.execute("SELECT generation FROM pick_revisions WHERE major=? AND stage=? AND user_id=?",
                  (major,stage,uid)).fetchone()
    return row[0] if row else 0

# Release v1.0 (BUG-30): a worker's claim of a job. claim() raises «attempts» and sets a new lease end
# (locked_until) every time it hands the job out, so the pair tells this claim from a later one: when a
# lease runs out, claim() gives the job to another worker, and the first worker must not write the
# outcome of the second one's run. Unlink and relink (the triggers) and an explicit choice end a claim
# by changing the status. Every write of a job's outcome checks its claim inside its own transaction.
LEASE = "SELECT 1 FROM steam_jobs WHERE id=? AND status='running' AND attempts=? AND locked_until=?"

def lease(job):
    """The parameters of LEASE for a job as claim() returned it."""
    return (job['id'], job.get('attempts'), job.get('locked_until'))

def holds(c, job):
    """Release v1.0 (BUG-30, 34, 41, 115): the worker still holds its claim of the job."""
    return c.execute(LEASE, lease(job)).fetchone() is not None

# Release v1.0 (BUG-12): the priority of a player's own request (SteamQueue.request). The bot's own pulls (the
# imports at the close of a stage, Database.save_picks) are queued with less, so a pull with this priority is
# one the player asked for, also when it was merged into the bot's own import (see explicit()).
MANUAL_PRIORITY = 20
# 1.5.1 (Xel 2026-12-09): the bot's own sync of a player with «Автосинхронизация» on, every 30 minutes
# (SteamQueue.periodic): after the player's requests (20) and the push after a save (10).
PERIODIC_PRIORITY = 5
ACTIVE_JOB = """SELECT * FROM steam_jobs WHERE major_key=? AND user_id=? AND stage=? AND operation=? AND generation=?
       AND status IN ('queued','running','retry_wait')"""

def explicit(job):
    """The player's own request: «Взять из игры» / «Отправить в игру» (automatic=0), or a pull the player
    asked for while the bot's own import of the stage waited. Release v1.0 (BUG-12): such a pull is merged
    into that import and stays automatic=1, because the close of the stage waits for it (the Announcer and
    MajorAuto look for automatic imports); the player's priority marks it as the player's choice as well."""
    return not job.get('automatic',1) or (job.get('operation')=='pull' and job.get('priority',0)>=MANUAL_PRIORITY)

def renew(c,row,now,priority):
    """Release v1.0 (BUG-131): the player's explicit request replaces the bot's own job of the same forecast
    by a new job instead of merging into it. A merged «Отправить в игру» inherited what the automatic push
    had seen in the game (its «seen» key) before the player changed the game by hand and chose the bot's
    forecast: it ended in «Конфликт» and nothing went to the game. A running automatic job ends its claim
    (its guard fails) and would not see the player's choice either. The new job keeps the old one's wait
    (Retry-After, a stage Steam has not opened) and its place in the queue (created_at)."""
    c.execute("""UPDATE steam_jobs SET status='cancelled',updated_at=?,locked_until=NULL,last_error_code='explicit_choice'
       WHERE id=?""",(now,row['id']))
    c.execute("DELETE FROM settings WHERE key=?",(f"steam:seen:{row['id']}",))     # SteamQueue.seen_key
    waiting=row['status']=='retry_wait'
    c.execute("""INSERT INTO steam_jobs(major_key,user_id,stage,operation,generation,priority,automatic,status,attempts,
       next_attempt_at,created_at,updated_at,last_error_code,last_error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
       (row['major_key'],row['user_id'],row['stage'],row['operation'],row['generation'],max(priority,row['priority']),
        int(row['operation']=='pull' and bool(row['automatic'])),'retry_wait' if waiting else 'queued',
        row['attempts'] if waiting else 0,max(now,row['next_attempt_at']) if waiting else now,row['created_at'],now,
        row['last_error_code'] if waiting else None,row['last_error'] if waiting else None))

def enqueue(c,major,uid,stage,operation,automatic=False,priority=10):
    link=c.execute("SELECT autosync FROM steam_links WHERE major=? AND user_id=?",(major,uid)).fetchone()
    if link is None or (automatic and not link[0]): return None
    now=time.time(); gen=revision(c,major,stage,uid)
    if not automatic and operation in ('pull','push'):
        c.execute("""UPDATE steam_jobs SET status='cancelled',updated_at=?,last_error_code='explicit_choice'
           WHERE major_key=? AND user_id=? AND stage=? AND operation!=? AND status IN ('queued','retry_wait','running')""",
          (now,major,uid,stage,operation))
    # Earlier generations cannot be sent. A running job retains its lease, but fails its guard.
    c.execute("""UPDATE steam_jobs SET status='cancelled',updated_at=?,last_error_code='superseded'
       WHERE major_key=? AND user_id=? AND stage=? AND generation!=? AND status IN ('queued','retry_wait')""",
       (now,major,uid,stage,gen))
    row=c.execute(ACTIVE_JOB,(major,uid,stage,operation,gen)).fetchone()
    if row is not None and not automatic and (
            (operation=='push' and row['automatic'])
            or (operation=='pull' and row['status']=='running' and not explicit(dict(row)))):
        renew(c,row,now,priority)
    else:
        c.execute("""INSERT OR IGNORE INTO steam_jobs(major_key,user_id,stage,operation,generation,priority,automatic,
           status,next_attempt_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'queued',?,?,?)""",
           (major,uid,stage,operation,gen,priority,int(automatic),now,now,now))
        # Manual request promotes the same pending job; it does not bypass Retry-After.
        # Release v1.0 (BUG-12): a pull stays the bot's own import when either request is one (max): the close
        # of the stage waits for it. Before, a player's «Взять из игры» made the waiting import «manual» and
        # «Приём закрыт» went out before it ran; an import queued at the close joined a player's pull the same way.
        c.execute("""UPDATE steam_jobs SET priority=max(priority,?),
           automatic=CASE WHEN operation='pull' THEN max(automatic,?) ELSE min(automatic,?) END
           WHERE major_key=? AND user_id=? AND stage=? AND operation=? AND generation=?
           AND status IN ('queued','running','retry_wait')""",
           (priority,int(automatic),int(automatic),major,uid,stage,operation,gen))
    return dict(c.execute(ACTIVE_JOB,(major,uid,stage,operation,gen)).fetchone())

class QueueStore:
    def __init__(self,db): self.db=db
    async def transaction(self,fn):
        def run():
            with self.db._lock,self.db._conn:
                self.db._conn.execute("BEGIN IMMEDIATE")
                return fn(self.db._conn)
        return await asyncio.to_thread(run)
    async def enqueue(self,*args,**kwargs):
        return await self.transaction(lambda c: enqueue(c,*args,**kwargs))
    async def recover(self,major):
        now=time.time()
        def run(c):
            c.execute("""UPDATE steam_jobs SET status='cancelled',locked_until=NULL,updated_at=?,last_error_code='major_changed'
                WHERE major_key!=? AND status IN ('queued','running','retry_wait')""",(now,major))
            # ProcessLock guarantees that no previous worker can still be running.
            c.execute("UPDATE steam_jobs SET status='retry_wait',locked_until=NULL,next_attempt_at=?,updated_at=? WHERE status='running'",(now,now))
            # 1.4.0 fix 9: before this fix a push gave up after a few minutes of HTTP 409
            # ("not open yet") and nothing sent it later. The latest such job waits again;
            # its guard still cancels it if the picks changed or the stage closed.
            # Release v1.0 (BUG-97): only a job of the player's current link, made after it was saved
            # (a relink or unlink now also changes the code of such jobs: Database._forget_link).
            c.execute("""UPDATE steam_jobs SET status='retry_wait',attempts=0,last_error_code=?,last_error=?,
                next_attempt_at=?,updated_at=? WHERE major_key=? AND status='failed' AND last_error_code='409'
                AND operation IN ('push','auto') AND id IN (SELECT max(id) FROM steam_jobs WHERE major_key=?
                GROUP BY user_id,stage) AND created_at>=(SELECT coalesce(l.linked_at,0) FROM steam_links l
                WHERE l.major=steam_jobs.major_key AND l.user_id=steam_jobs.user_id)""",(WAIT_CODE,WAIT_TEXT,now,now,major,major))
            # 1.4.0 fix 11: «what the bot left in the game» (steam_queue.left_key) of other Majors.
            # 1.4.1: by key range (the rows before and after this Major's), not a LIKE over all settings.
            low,high=prefix_range("steam:left:")
            keep_low,keep_high=prefix_range(f"steam:left:{major}:")
            c.execute("DELETE FROM settings WHERE key>=? AND key<?",(low,keep_low))
            c.execute("DELETE FROM settings WHERE key>=? AND key<?",(keep_high,high))
            # Migrate old pending outbox once, retaining legacy report/history.
            marker=f"queue:legacy:{major}"
            if not c.execute("SELECT 1 FROM settings WHERE key=?",(marker,)).fetchone():
                for row in c.execute("SELECT user_id,pending FROM steam_links WHERE major=? AND autosync=1 AND pending IS NOT NULL",(major,)).fetchall():
                    try: pending=json.loads(row[1]) or {}
                    except (ValueError,TypeError): continue
                    for stage in pending:
                        if stage in ('stage1','stage2','stage3','playoffs'): enqueue(c,major,row[0],stage,'push',True)
                c.execute("INSERT INTO settings VALUES(?,?)",(marker,"1"))
        await self.transaction(run)
    async def claim(self,major):
        now=time.time()
        def run(c):
            c.execute("UPDATE steam_jobs SET status='retry_wait',next_attempt_at=?,locked_until=NULL,updated_at=? WHERE major_key=? AND status='running' AND locked_until<?",(now,now,major,now))
            # Fairness: after five minutes FIFO aging outgrows manual priority.
            row=c.execute("""SELECT * FROM steam_jobs j WHERE major_key=? AND status IN ('queued','retry_wait')
              AND next_attempt_at<=? AND NOT EXISTS(SELECT 1 FROM steam_jobs r WHERE r.major_key=j.major_key
              AND r.user_id=j.user_id AND r.status='running')
              ORDER BY priority + CAST((?-created_at)/30 AS INTEGER) DESC, id LIMIT 1""",(major,now,now)).fetchone()
            if not row: return None
            c.execute("UPDATE steam_jobs SET status='running',attempts=attempts+1,locked_until=?,updated_at=? WHERE id=?",
                      (now+900,now,row['id']))
            return dict(c.execute("SELECT * FROM steam_jobs WHERE id=?",(row['id'],)).fetchone())
        return await self.transaction(run)
    async def valid(self,job):
        # Release v1.0 (BUG-30): the guard of a worker whose claim was handed to another worker fails.
        rows=await self.db._q("""SELECT j.status,j.attempts,j.locked_until,coalesce(r.generation,0) FROM steam_jobs j
            LEFT JOIN pick_revisions r ON r.major=j.major_key AND r.stage=j.stage AND r.user_id=j.user_id
            WHERE j.id=?""",(job['id'],))
        return bool(rows and rows[0][0]=='running' and (rows[0][1],rows[0][2])==lease(job)[1:]
                    and rows[0][3]==job['generation'])
    @staticmethod
    def _after(c,job,status,left_key,left,seen_key):
        """What goes with the outcome of an attempt, in the same transaction (Release v1.0, BUG-115):
        «what the bot left in the game» (steam_queue.left_key) and, once the job is over, the game it
        watched (steam_queue.seen_key)."""
        if left_key and left is not None:
            c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (left_key,json.dumps(left)))
        if seen_key and status in TERMINAL:
            c.execute("DELETE FROM settings WHERE key=?",(seen_key,))
    async def park(self,job,code,message,delay,*,left_key=None,left=None):
        """1.4.0 fix 9: wait for Steam without using up the job's retries. Release v1.0 (BUG-30, 115):
        only under the worker's own claim, together with «what the bot left in the game»."""
        now=time.time()
        def run(c):
            if not holds(c,job): return False
            c.execute("""UPDATE steam_jobs SET status='retry_wait',attempts=0,last_error_code=?,last_error=?,
                next_attempt_at=?,updated_at=?,locked_until=NULL WHERE id=?""",(code,message,now+delay,now,job['id']))
            self._after(c,job,'retry_wait',left_key,left,None)
            return True
        return await self.transaction(run)
    async def status(self,job):
        rows=await self.db._q("SELECT status FROM steam_jobs WHERE id=?",(job['id'],))
        return rows[0][0] if rows else None
    async def finish(self,job,status,code=None,message=None,delay=0,*,left_key=None,left=None,seen_key=None,
                     fail_user=False):
        """The outcome of an attempt. Release v1.0: written only while the worker holds its claim (BUG-30: a
        worker whose lease ran out; BUG-34, 41: a job of a link that was replaced or removed meanwhile, which
        the triggers cancelled), in one transaction with «what the bot left in the game» (BUG-115: with two
        workers a finished job wrote it after the next job of the same player had written its own).
        ``fail_user``: Steam refused the player's code (HTTP 403), the player's other waiting jobs fail too.
        Returns whether the outcome was written."""
        now=time.time()
        def run(c):
            if not holds(c,job): return False
            c.execute("""UPDATE steam_jobs SET status=?,last_error_code=?,last_error=?,next_attempt_at=?,
                updated_at=?,locked_until=NULL WHERE id=?""",(status,code,message,now+delay,now,job['id']))
            self._after(c,job,status,left_key,left,seen_key)
            if fail_user:
                c.execute("""UPDATE steam_jobs SET status='failed',last_error_code=?,last_error=?,updated_at=?
                    WHERE major_key=? AND user_id=? AND status IN ('queued','retry_wait')""",
                    (code,message,now,job['major_key'],job['user_id']))
            return True
        return await self.transaction(run)
    async def close_stage(self,major,stage,phase):
        now=time.time()
        def run(c):
            c.execute("""UPDATE steam_jobs SET status='expired',updated_at=?,
               last_error=CASE WHEN last_error_code=? THEN ? ELSE last_error END,last_error_code='closed'
               WHERE major_key=? AND stage=? AND operation='push' AND status IN ('queued','retry_wait')""",
               (now,WAIT_CODE,WAIT_EXPIRED_TEXT,major,stage))
            marker=f"queue:close:{major}:{stage}:{phase}"
            if c.execute("SELECT 1 FROM settings WHERE key=?",(marker,)).fetchone(): return 0
            count=0
            for row in c.execute("SELECT user_id FROM steam_links WHERE major=? AND autosync=1",(major,)).fetchall():
                if enqueue(c,major,row[0],stage,'pull',True): count+=1
            c.execute("INSERT INTO settings VALUES(?,?)",(marker,"1"))
            return count
        return await self.transaction(run)
    async def enqueue_periodic(self,major,stages,uid=None):
        """1.5.1: one sync job («auto», the bot's own) of each stage for every player of the Major with
        «Автосинхронизация» on (``uid``: that player only). A job of the stage already waiting is kept
        (no second one); a player's own request waiting for the stage stays the player's. The number of
        jobs queued or kept."""
        def run(c):
            sql,params="SELECT user_id FROM steam_links WHERE major=? AND autosync=1",[major]
            if uid is not None: sql+=" AND user_id=?"; params.append(uid)
            count=0
            for row in c.execute(sql,params).fetchall():
                for stage in stages:
                    if enqueue(c,major,row[0],stage,'auto',True,PERIODIC_PRIORITY): count+=1
            return count
        return await self.transaction(run)
    async def closed_stages(self,major):
        """Release v1.0 (BUG-31): the stages of the Major with a close marker (close_stage)."""
        prefix=f"queue:close:{major}:"
        return {key[len(prefix):].rsplit(":",1)[0] for key in await self.db.get_settings_prefix(prefix)}
    async def reopen_stage(self,major,stage):
        """Release v1.0 (BUG-31): the stage is open again; its next close is a new one and queues a new
        final import (both phases), see SteamQueue.reopened."""
        await self.db.delete_settings_prefix(f"queue:close:{major}:{stage}:")
    async def latest(self,major,uid):
        return latest_of(await self.db._q(LATEST,(major,uid,major,uid)))
    # 1.5.2 (second audit, FB-04): the bot's own sync every 30 minutes adds a finished job per player and
    # open stage each time; such a job that ended well is kept a day (not 30 days), so the history of a
    # large Major stays small. A failed one is kept 30 days, as every other job, and so is each player's
    # latest job of a stage (what the Mini App shows).
    PERIODIC_KEEP = 86400

    async def prune(self):
        await self.db._w("""DELETE FROM steam_jobs WHERE status IN ('success','failed','cancelled','expired')
          AND updated_at<? AND id NOT IN (SELECT max(id) FROM steam_jobs GROUP BY major_key,user_id,stage)""",
          (time.time()-30*86400,))
        await self.db._w("""DELETE FROM steam_jobs WHERE operation='auto' AND automatic=1 AND priority=?
          AND status IN ('success','cancelled','expired') AND updated_at<?
          AND id NOT IN (SELECT max(id) FROM steam_jobs GROUP BY major_key,user_id,stage)""",
          (PERIODIC_PRIORITY, time.time()-self.PERIODIC_KEEP))
        await self.prune_seen()
    async def prune_seen(self):
        """1.4.0 fix 9: what the game held when a push began to wait, kept only while it waits.
        Also on unlink and whenever a push starts to wait (checklist P3 on fix 9: a superseded or cancelled
        job leaves nothing behind until the next restart)."""
        # 1.4.1: only the «seen» rows are visited (key range) and each is checked against its own job
        # by id; before, every setting was tested with LIKE and every active job of the queue was listed.
        await self.db._w("""DELETE FROM settings WHERE key>=? AND key<? AND NOT EXISTS (SELECT 1 FROM steam_jobs j
          WHERE j.id=CAST(substr(settings.key,12) AS INTEGER) AND j.status IN ('queued','running','retry_wait'))""",
          prefix_range("steam:seen:"))
    async def counts(self,major):
        return {r[0]:r[1] for r in await self.db._q("SELECT status,count(*) FROM steam_jobs WHERE major_key=? GROUP BY status",(major,))}
