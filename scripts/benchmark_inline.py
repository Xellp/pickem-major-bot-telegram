"""Run from v1.0.5 or v1.0.6 project root: python /path/to/benchmark_inline.py.
Local HTTP + optionally real inline handler with mocked Telegram. No network outside localhost.
"""
import asyncio
import json
import os
import platform
import resource
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "tests")]
from aiohttp.test_utils import TestServer, TestClient
from bot import __version__
from bot.auth import sign_init_data
from bot.webapp import create_web_app
from test_service import make_ctx
from helpers import BASE_TS
try:
    from bot.inline_public import InlineService
except ImportError:
    InlineService = None

def stats(samples):
    data = sorted(samples)
    return {k: round(v,3) for k,v in {"mean":statistics.mean(data), "p50":data[int((len(data)-1)*.50)],
        "p95":data[int((len(data)-1)*.95)], "p99":data[int((len(data)-1)*.99)], "max":data[-1]}.items()}

async def trial(n, concurrency, mix):
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp), BASE_TS-100)
        if InlineService:
            ctx.supports_inline_queries=True; ctx.webapp_url="https://example.test"
            ctx.stable_url=True; ctx.has_main_web_app=True
            ctx.inline_service=InlineService()
            ctx.updater.diagnostics=lambda: dict(last_attempt=0,last_success=1,age=0,next_attempt=0,revision=0,stale=False,effective_seconds=900)
        sem=asyncio.Semaphore(concurrency)
        http_ms=[]; inline_ms=[]; lag=[]; status={}; done=False
        async def heartbeat():
            while not done:
                t=time.perf_counter()
                await asyncio.sleep(.01)
                lag.append(max(0,time.perf_counter()-t-.01)*1000)
        async def answer(**kwargs):
            await asyncio.sleep(.001) # no Telegram network
        async def request(uid):
            async with sem:
                header={"Authorization":"tma "+sign_init_data({"user":{"id":uid},"auth_date":int(time.time())},ctx.settings.bot_token)}
                async def http():
                    t=time.perf_counter()
                    async with client.get("/api/state",headers=header) as resp:
                        await resp.read(); status[resp.status]=status.get(resp.status,0)+1
                    http_ms.append((time.perf_counter()-t)*1000)
                async def inline():
                    t=time.perf_counter()
                    await ctx.inline_service.answer(SimpleNamespace(from_user=SimpleNamespace(id=uid),query="share" if uid%2 else "matches",answer=answer),ctx)
                    inline_ms.append((time.perf_counter()-t)*1000)
                if mix: await asyncio.gather(http(),inline())
                else: await http()
        async with TestClient(TestServer(create_web_app(ctx))) as client:
            start=time.perf_counter(); cpu=time.process_time(); ticker=asyncio.create_task(heartbeat())
            for offset in range(0,n,concurrency):
                await asyncio.gather(*(request(uid) for uid in range(offset+1,min(offset+concurrency,n)+1)))
            done=True; await ticker
            result={"api_requests":n,"concurrency":concurrency,"mixed":mix,"wall_s":round(time.perf_counter()-start,3),
                    "cpu_s":round(time.process_time()-cpu,3),"http_ms":stats(http_ms),"http_status":status,
                    "loop_lag_ms":stats(lag),"rss_highwater_kib":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                    "storage":ctx.db.storage_status(),"external_calls":0}
            # Remove any deployment-specific identifying path/metadata; only numeric size fields.
            result["storage"]={k:v for k,v in result["storage"].items() if isinstance(v,(int,float,bool))}
            if mix:
                result.update(inline_ms_including_drops=stats(inline_ms),inline_metrics=ctx.inline_service.metrics,
                              cache_cards=len(ctx.inline_service.cache or ()),rate_users=len(ctx.inline_service.users))
        ctx.db.close()
        return result

async def main():
    cases=[]
    for count in (100,1000):
        for concurrency in (1,5,20):
            cases.append(await trial(count,concurrency,False))
            if InlineService: cases.append(await trial(count,concurrency,True))
    print(json.dumps({"version":__version__,"synthetic":True,"python":sys.version.split()[0],"system":platform.platform(),
                      "machine":platform.machine(),"logical_cpu":os.cpu_count(),"cases":cases},indent=2))
if __name__=="__main__": asyncio.run(main())
