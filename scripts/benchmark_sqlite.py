"""Synthetic SQLite measurement; no production DB. Run from project root."""
import argparse, json, sqlite3, statistics, tempfile, time, platform, sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from bot.db import SCHEMA
from bot.scoring import evaluate_swiss
RECORDS={**{x:[3,0] for x in "AB"},**{x:[3,1] for x in "CDEFGH"},**{x:[0,3] for x in "IJ"}}

QUERIES = {
    'personal': ('SELECT stage,data FROM picks WHERE major=? AND user_id=?', ('test', 42)),
    'group': ('SELECT stage,user_id,data FROM picks WHERE major=? ORDER BY created_at', ('test',)),
    'results': ('SELECT user_id,data FROM picks WHERE major=? AND stage=? ORDER BY created_at', ('test','stage1')),
    'pick_ids': ('SELECT DISTINCT user_id FROM picks WHERE major=?', ('test',)),
    'user_chats': ('SELECT m.chat_id FROM chat_members m JOIN chats c ON c.chat_id=m.chat_id WHERE m.user_id=? AND c.active=1',(42,)),
    'members': ('SELECT user_id FROM chat_members WHERE chat_id=?',(-1,)),
    'steam': ('SELECT user_id FROM steam_links WHERE major=?',('test',)),
    'pending': ('SELECT user_id FROM steam_links WHERE major=? AND pending IS NOT NULL',('test',)),
}
def run(mode):
    results=[]
    for n in (100,1000,10000,100000):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'synthetic.db'
            c=sqlite3.connect(p)
            c.executescript(SCHEMA)
            payload=json.dumps({'3-0':['A','B'],'adv':list('CDEFGH'),'0-3':['I','J']})
            c.executemany('INSERT INTO users(user_id) VALUES(?)',((i,) for i in range(1,n+1)))
            c.executemany('INSERT INTO picks VALUES(?,?,?,?,?,?)',(('test',stage,i,payload,1,1) for i in range(1,n+1) for stage in ('stage1','stage2','stage3','playoffs')))
            c.execute('INSERT INTO chats(chat_id,active) VALUES(-1,1)')
            c.executemany('INSERT INTO chat_members VALUES(?,?,?)',((-1,i,1) for i in range(1, min(n,100)+1)))
            # Synthetic key/token of realistic size, never persisted outside temp dir.
            code_col='code_encrypted' if 'code_encrypted' in [r[1] for r in c.execute('PRAGMA table_info(steam_links)')] else 'code'
            code="synthetic-code"
            if mode=="after":
                from bot.storage import encrypt
                from cryptography.fernet import Fernet
                code=encrypt(Fernet(Fernet.generate_key()),code)
                c.execute("ALTER TABLE steam_links RENAME COLUMN code TO code_encrypted")
                code_col="code_encrypted"
            c.executemany(f'INSERT INTO steam_links(major,user_id,steamid,{code_col},pending) VALUES(?,?,?,?,?)',(('test',i,str(i),code, '{"stage1":1}' if i%100==0 else None) for i in range(1,n+1)))
            if mode=='after':
                from bot.storage import INDEX_SQL
                for sql in INDEX_SQL: c.execute(sql)
            c.commit()
            plans={}; timing={}
            for name,(sql,args) in QUERIES.items():
                if name=='group' and mode=='after':
                    ids=tuple(range(1,min(n,100)+1))
                    sql="SELECT stage,user_id,data FROM picks WHERE major=? AND user_id IN ("+",".join("?" for _ in ids)+") ORDER BY created_at"; args=("test",*ids)
                plans[name]=[r[3] for r in c.execute('EXPLAIN QUERY PLAN '+sql,args)]
                if name not in ('personal','group','results'): continue
                def query(conn):
                    rows=conn.execute(sql,args).fetchall()
                    if name=='group' and mode=='before':
                        decoded=[(r[1],json.loads(r[-1])) for r in rows]
                        return [v for uid,v in decoded if uid<=100]
                    parsed=[json.loads(r[-1]) for r in rows]
                    if name=='results': return [evaluate_swiss(value,RECORDS) for value in parsed]
                    return parsed
                query(c)
                warm=[]
                for _ in range(5):
                    start=time.perf_counter(); query(c); warm.append((time.perf_counter()-start)*1000)
                cold=[]
                for _ in range(3):
                    with sqlite3.connect(p) as fresh:
                        start=time.perf_counter(); query(fresh); cold.append((time.perf_counter()-start)*1000)
                    fresh.close()
                timing[name]={'warm_ms':round(statistics.median(warm),3),'new_connection_ms':round(statistics.median(cold),3)}
            results.append({'users':n,'picks':n*4,'group_members':min(n,100),'db_bytes':p.stat().st_size,'timing':timing,'plans':plans})
            c.close()
    return {'mode':mode,'python':platform.python_version(),'sqlite':sqlite3.sqlite_version,'platform':platform.platform(),'results':results}
if __name__=='__main__':
    p=argparse.ArgumentParser(); p.add_argument('mode',choices=['before','after']); a=p.parse_args(); print(json.dumps(run(a.mode),indent=2))
