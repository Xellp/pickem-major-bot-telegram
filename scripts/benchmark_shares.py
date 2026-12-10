"""Synthetic explicit share load. No real Telegram, HLTV, Steam or production DB."""
import asyncio, json, time, resource, statistics, tempfile, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
sys.path[:0]=[str(Path.cwd()),str(Path.cwd()/"tests")]
from bot.sharing import ShareService,inline_article
from test_service import make_ctx,PICKS
from test_inline_106 import setup
from helpers import BASE_TS

async def scenario(n):
    with tempfile.TemporaryDirectory() as tmp:
        ctx=setup(make_ctx(Path(tmp),BASE_TS-100))
        ctx.snapshot.stages["stage1"].status="live"
        ctx.bot.save_prepared_inline_message=AsyncMock(return_value=SimpleNamespace(id="mock",expiration_date=int(time.time())+300))
        durations=[]
        svc=ShareService();sem=asyncio.Semaphore(8)
        for i in range(n):await ctx.db.save_picks("t","stage1",i+1,PICKS)
        t=time.perf_counter();cpu=time.process_time()
        async def one(i):
            user={"id":i+1,"first_name":"Synthetic"}
            async with sem:
                start=time.perf_counter()
                p=await svc.preview(ctx,user,"stage1")
                c=await svc.confirm(ctx,user,p["token"],True)
                assert c["prepared_id"]=="mock"
                assert len(await inline_article(ctx,c["query"],i+1))==1
                assert await ctx.db.get_user_picks("t",i+1)
                durations.append((time.perf_counter()-start)*1000)
        await asyncio.gather(*(one(i) for i in range(n)))
        assert not ctx.bot.sent
        rows=len(await ctx.db._q("SELECT * FROM pick_shares"))
        assert rows==n
        ans={"explicit_preparations":n,"mock_prepared_calls":ctx.bot.save_prepared_inline_message.call_count,
             "extra_messages":len(ctx.bot.sent),"persisted_snapshots":rows,"wall_s":round(time.perf_counter()-t,4),
             "cpu_s":round(time.process_time()-cpu,4),"rss_peak_kib":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
             "latency_ms_mean":round(statistics.mean(durations),3),"latency_ms_p95":round(sorted(durations)[int(.95*(n-1))],3)}
        ctx.db.close();return ans
async def main():print(json.dumps({"synthetic":True,"external_calls":0,"scenarios":[await scenario(n) for n in (1,10,50,100)]},indent=2))
if __name__=="__main__":asyncio.run(main())
