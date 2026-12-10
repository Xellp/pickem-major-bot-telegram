"""Run from either extracted release root, on temporary synthetic SQLite and local mocks."""
import asyncio
import html
import json
import os
import platform
import re
import resource
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
sys.path[:0]=[str(Path.cwd()),str(Path.cwd()/"tests")]
from bot import __version__
from bot.inline_public import normalize_query
from bot.service import submit_picks, _background
from bot.updater import Announcer
from test_inline_106 import setup
from test_service import make_ctx, PICKS
from helpers import BASE_TS

def stats(a):
    a=sorted(a)
    return {k:round(v,3) for k,v in dict(mean=statistics.mean(a),p50=a[int((len(a)-1)*.5)],p95=a[int((len(a)-1)*.95)],p99=a[int((len(a)-1)*.99)],max=a[-1]).items()}

def chars(s):
    return html.unescape(re.sub("</?b>","",s))

def inline():
    c=setup(); svc=c.inline_service
    rows={}
    for q in ("","stage","matches","live","results","rules","share","share stage","share matches","share live","share results","share rules"):
        a=svc.render(c,normalize_query(q))
        rows[q]={"publishable":len(a),"cards":[{"title":x.title,"chars":len(chars(x.input_message_content.message_text)),
                    "utf16":len(chars(x.input_message_content.message_text).encode("utf-16-le"))//2,
                    "lines":len([l for l in chars(x.input_message_content.message_text).splitlines() if l])}
                    for x in a]}
    c.inline_service.cache=None
    c.inline_service.cache_key=None
    t=time.perf_counter(); svc.render(c,"share"); cold=(time.perf_counter()-t)*1000
    l=[]
    for _ in range(1000):
        t=time.perf_counter();svc.render(c,"share");l.append((time.perf_counter()-t)*1000)
    return {"queries":rows,"cold_share_ms":cold,"warm_share_ms":stats(l),"cache_cards":len(svc.cache)}

class CountingBot:
    def __init__(self):
        self.calls=[];self.mid=1000
    async def send_message(self,chat_id,text,**kw):
        self.mid+=1;self.calls.append("send")
        return SimpleNamespace(message_id=self.mid,chat=SimpleNamespace(id=chat_id))
    async def delete_messages(self,chat_id,ids):
        self.calls.append("delete_batch")
    async def delete_message(self,chat_id,mid):
        self.calls.append("delete")
    async def get_chat_member(self,chat_id,uid):
        return SimpleNamespace(status="member")
    async def edit_message_text(self,*a,**kw):
        self.calls.append("edit")
    def take(self):
        out={k:self.calls.count(k) for k in ("send","edit","delete","delete_batch")}
        self.calls.clear();return out

async def group(n):
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as tmp, patch("time.time",lambda:BASE_TS-100):
        ctx=setup(make_ctx(Path(tmp),BASE_TS-100));ctx.bot=CountingBot()
        ctx.settings.notify_group_on_pick=True
        await ctx.db.upsert_chat(-1001,"Synthetic","supergroup")
        for uid in range(1,n+1): await ctx.db.link_member(-1001,uid)
        times=[]; start=time.perf_counter();cpu=time.process_time()
        for uid in range(1,n+1):
            t=time.perf_counter()
            await submit_picks(ctx,{"id":uid,"first_name":"Synthetic player"},"stage1",PICKS,notify_private=False)
            times.append((time.perf_counter()-t)*1000)
        if _background: await asyncio.gather(*list(_background))
        sends=ctx.bot.take();ann=Announcer(ctx);snap=ctx.snapshot;st=snap.stages["stage1"]
        st.status="live";await ann.announce_lock(snap,"stage1");lock=ctx.bot.take()
        st.status="finished";await ann.announce_finish(snap,"stage1");finish=ctx.bot.take()
        size=ctx.db.storage_status();ctx.db.close()
        return {"players":n,"saves":sends,"lock":lock,"finish":finish,"save_ms":stats(times),
                "wall_s":time.perf_counter()-start,"cpu_s":time.process_time()-cpu,
                "rss_peak_kib":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                "storage":{k:v for k,v in size.items() if isinstance(v,(int,float,bool))}}

async def main():
    print(json.dumps({"version":__version__,"synthetic":True,"system":platform.platform(),"cpu_count":os.cpu_count(),
        "inline":inline(),"groups":[await group(n) for n in (1,10,50,100)],"external_calls":0},indent=2,ensure_ascii=False))
if __name__=="__main__":asyncio.run(main())
