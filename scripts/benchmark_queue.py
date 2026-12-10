"""Synthetic queue benchmark (no HTTP, no real users, temporary DB)."""
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tests"))
from test_steam import make_ctx,make_layout,swiss_snapshot,FakeApi,CODE,S1
from bot.steam_queue import SteamQueue

class SlowMock(FakeApi):
    async def predictions(self,*args):
        await asyncio.sleep(.002)
        return await super().predictions(*args)

async def trial(n):
    with tempfile.TemporaryDirectory() as folder:
        cfg,snap,teams=swiss_snapshot(time.time())
        api=SlowMock(make_layout({1:S1,2:teams}))
        ctx=make_ctx(Path(folder),snap,api,cfg)
        await ctx.steam.ensure_layout()
        q=ctx.steam.queue=SteamQueue(ctx.steam)
        await q.store.recover(cfg.key)
        t=time.perf_counter()
        for uid in range(1,n+1):
            await ctx.db.save_steam_link(cfg.key,uid,str(76561198000000000+uid),CODE,None,{})
            await q.request(uid,"pull","stage2")
        enqueue_sec=time.perf_counter()-t
        t=time.perf_counter(); ticks=[]; done=False
        async def heartbeat():
            while not done:
                start=time.perf_counter()
                await asyncio.sleep(.01)
                ticks.append(max(0,time.perf_counter()-start-.01)*1000)
        heartbeat_task=asyncio.create_task(heartbeat())
        async def consume():
            while job:=await q.store.claim(cfg.key):
                await q.process(job)
        # two workers, mocked 2ms response latency, no production request pacing
        await asyncio.gather(consume(),consume())
        done=True; await heartbeat_task
        dur=time.perf_counter()-t
        counts=await q.store.counts(cfg.key)
        assert counts=={"success":n},counts
        size=ctx.db.storage_status()
        ctx.db.close()
        return {"jobs":n,"enqueue_s":round(enqueue_sec,3),"process_s":round(dur,3),
                "success":counts["success"],"max_event_loop_delay_ms":round(max(ticks,default=0),3),
                "db_bytes":size["db"],"wal_bytes":size["wal"],"closed_db_bytes":(Path(folder)/"steam.db").stat().st_size}
async def main():
    print(json.dumps({"synthetic":True,"mock_latency_ms":2,"workers":2,"no_real_steam":True,
                      "results":[await trial(n) for n in (100,1000)]},indent=2))
if __name__=="__main__": asyncio.run(main())
