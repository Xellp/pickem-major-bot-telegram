"""Create synthetic fixture with original 1.0.7, open with 1.2.0, downgrade/restore.
Usage: python scripts/check_quiet_storage.py /path/to/extracted/1.0.7/cs2-pickem-bot
"""
import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
BASELINE=Path(sys.argv[1]).resolve()
CODE=r'''
import asyncio,sys
from pathlib import Path
from bot import __version__
from bot.db import Database
from bot.queue_store import QueueStore
async def main():
    db=Database(Path(sys.argv[1]))
    if sys.argv[2]=="create":
        await db.upsert_user(1,"Synthetic",None,None)
        await db.upsert_chat(-100123,"Synthetic group","supergroup")
        await db.link_member(-100123,1)
        await db.save_picks("test","stage1",1,{"synthetic":True})
        await db.save_steam_link("test",1,"76561198000000001","SYNTHETIC-CODE","Fixture",{})
        await db.set_setting("synthetic:setting","fixture")
        await QueueStore(db).enqueue("test",1,"stage1","pull",False)
    assert await db.steam_code("test",1)=="SYNTHETIC-CODE"
    assert await db.get_picks("test","stage1",1)=={"synthetic":True}
    assert await QueueStore(db).counts("test")=={"queued":1}
    if sys.argv[2]=="upgrade_write":
        await db.save_picks("test","stage2",1,{"synthetic":"new"})
        await db.set_setting("synthetic:new","new-version")
        _, revisions=await db.get_user_pick_state("test",1)
        import time
        assert await db.save_pick_share("a"*32,"b"*32,1,"test",{"stage_key":"stage2","locked":True},int(time.time())+86400,int(time.time())+600,revisions["stage2"])
    if sys.argv[2]=="verify_new":
        assert await db.get_picks("test","stage2",1)=={"synthetic":"new"}
        assert await db.get_setting("synthetic:new")=="new-version"
    if sys.argv[2]=="backup":
        print(await db.backup("pre-update"))
    else:
        print(__version__)
    db.close()
asyncio.run(main())
'''
def run(root,path,action):
    return subprocess.check_output([sys.executable,"-c",CODE,str(path),action],cwd=root,text=True).strip()
def digest(path):
    with sqlite3.connect(path) as c:
        names=c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        tables={}
        for (name,) in names:
            rows=c.execute('SELECT * FROM "'+name+'" ORDER BY rowid').fetchall()
            tables[name]={"rows":len(rows),"sha256":hashlib.sha256(json.dumps(rows,sort_keys=True,default=str).encode()).hexdigest()}
        return {"version":c.execute("PRAGMA user_version").fetchone()[0],
                "integrity":c.execute("PRAGMA integrity_check").fetchone()[0],
                "foreign_key_violations":len(c.execute("PRAGMA foreign_key_check").fetchall()),
                "schema_sha256":hashlib.sha256(json.dumps(c.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()).encode()).hexdigest(),
                "tables":tables}
with tempfile.TemporaryDirectory() as tmp:
    path=Path(tmp)/"fixture.db"
    assert run(BASELINE,path,"create")=="1.0.7"
    before=digest(path)
    backup=Path(run(ROOT,path,"backup"))
    after=digest(path)
    assert after==digest(backup)
    assert before["version"]==after["version"]==2
    assert before["integrity"]==after["integrity"]=="ok"
    assert all(after["tables"][t]==v for t,v in before["tables"].items())
    assert set(after["tables"])-set(before["tables"])=={"pick_shares"}
    assert run(ROOT,path,"read")=="1.2.0"
    assert run(BASELINE,path,"read")=="1.0.7"
    assert run(ROOT,path,"upgrade_write")=="1.2.0"
    new_digest=digest(path)
    assert new_digest["tables"]["pick_shares"]["rows"]==1
    assert run(BASELINE,path,"verify_new")=="1.0.7"
    assert digest(path)==new_digest
    backup=Path(run(ROOT,path,"backup"))
    assert digest(backup)==new_digest
    restored=Path(tmp)/"restored.db"
    # Separate target with same synthetic test key; do not overwrite original fixture.
    key=path.with_name(path.name+".steam.key")
    env={**os.environ,"STEAM_ENCRYPTION_KEY_FILE":str(key)}
    r=subprocess.run([sys.executable,"-m","bot.maintenance","restore","--db",str(restored),"--source",str(backup),"--confirm"],cwd=ROOT,env=env,capture_output=True,text=True,check=True)
    assert digest(restored)==new_digest
    print(json.dumps({"synthetic":True,"before":before,"after":after,"new_writes":new_digest,"downgrade":"1.0.7 read OK",
                      "restore":"separate file OK","backup_equal":True},indent=2))
