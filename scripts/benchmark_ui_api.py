"""Synthetic read-only local aiohttp load; 1/5/20 clients, no network services."""
import asyncio,json,sys,time,resource,tempfile,statistics,platform
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tests"))
from aiohttp.test_utils import TestClient,TestServer
from bot import __version__
from bot.auth import sign_init_data
from bot.webapp import create_web_app
from test_service import make_ctx
from test_inline_106 import setup
from helpers import BASE_TS
async def run(n,total):
    with tempfile.TemporaryDirectory() as tmp:
        ctx=setup(make_ctx(Path(tmp),BASE_TS-100))
        headers=[{"Authorization":"tma "+sign_init_data({"user":{"id":i+1},"auth_date":int(time.time())},ctx.settings.bot_token)} for i in range(total)]
        durations=[]; status={}; sizes=[]; wall=time.perf_counter(); cpu=time.process_time()
        async with TestClient(TestServer(create_web_app(ctx))) as c:
            async def worker(start):
                for i in range(start,total,n):
                    t=time.perf_counter()
                    async with c.get("/api/state",headers=headers[i]) as r:
                        data=await r.read();status[str(r.status)]=status.get(str(r.status),0)+1;sizes.append(len(data))
                    durations.append((time.perf_counter()-t)*1000)
            await asyncio.gather(*(worker(i) for i in range(n)))
        ctx.db.close()
        x=sorted(durations)
        return {"concurrency":n,"operations":total,"http_status":status,"response_bytes_mean":statistics.mean(sizes),
          "latency_ms":{"mean":statistics.mean(x),"p50":x[len(x)//2],"p95":x[int(.95*(len(x)-1))],"p99":x[int(.99*(len(x)-1))],"max":max(x)},
          "wall_s":time.perf_counter()-wall,"cpu_s":time.process_time()-cpu,"rss_peak_kib":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
async def main():
    print(json.dumps({"version":__version__,"synthetic":True,"os":platform.platform(),"scenarios":[await run(n,total) for n,total in [(1,100),(5,100),(20,1000)]],"external_calls":0},indent=2))
if __name__=="__main__":asyncio.run(main())
