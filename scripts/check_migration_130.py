"""Run against the unpacked v1.2.4 source and a temporary SQLite volume only."""
import os, subprocess, tempfile, sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
old=Path(sys.argv[1]).resolve()
def run(root,path,body):
    subprocess.run([sys.executable,"-c",body,str(path)],cwd=root,check=True,env={**os.environ,"PYTHONPATH":str(root)})
common='''from bot.db import Database
from pathlib import Path
import sys, asyncio, json
db=Database(Path(sys.argv[1]))
'''
seed=common+'''
async def main():
    await db.upsert_user(1,"Synthetic",None,None)
    await db.upsert_chat(-100,"Synthetic group","supergroup")
    await db.link_member(-100,1)
    await db.save_picks("t","stage1",1,{"3-0":["A","B"],"adv":["C","D","E","F","G","H"],"0-3":["I","J"]})
    print("backup verified",bool(await db.backup()))
asyncio.run(main())
'''
inspect=common+'''
async def main():
    for table in ("users","chats","chat_members","picks","pick_revisions"):
        n=(await db._q("SELECT count(*) FROM "+table))[0][0]
        assert n==1,(table,n)
        print(table,n)
    assert await db.get_chat_member_ids(-100)=={1}
    assert (await db.get_picks("t","stage1",1))["3-0"]==["A","B"]
    assert db._execute("PRAGMA integrity_check")[0][0]=="ok"
    print("schema",db._execute("PRAGMA user_version")[0][0],"page_count",db._execute("PRAGMA page_count")[0][0])
    print("tables",",".join(r[0] for r in db._execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")))
asyncio.run(main())
db.close()
'''
with tempfile.TemporaryDirectory() as tmp:
    p=Path(tmp)/"copy.db"
    run(old,p,seed+"\ndb.close()")
    for root in (old,ROOT,ROOT,old,ROOT):
        print("OPEN", "new" if root==ROOT else "old",flush=True)
        run(root,p,inspect)
