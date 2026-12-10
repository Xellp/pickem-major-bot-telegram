import asyncio,sys,tempfile,time,json
from pathlib import Path
sys.path.insert(0,str(Path.cwd()));sys.path.insert(0,str(Path.cwd()/"tests"))
from test_service import make_ctx
from test_major import S1
from bot.hltv import EventPage,TeamInfo,MatchInfo
from bot.updater import Updater
from bot import __version__
class HLTV:
    cooldown_until=0
    def __init__(self): self.calls=[]
    async def fetch_event(self,id):
        self.calls.append("event")
        return EventPage(id=id,name="Synthetic",start=4102444800,teams=[TeamInfo(name=t,id=i) for i,t in enumerate(S1)])
    async def fetch_results(self,id): self.calls.append("results");return []
    async def fetch_matches(self,id):
        self.calls.append("matches");return [MatchInfo(id=123,team1=S1[0],team2=S1[1],time=4102444800)]
async def main():
    with tempfile.TemporaryDirectory() as t:
        ctx=make_ctx(Path(t),time.time());ctx.hltv=HLTV();ctx.cfg.hltv_events={"stage1":1}
        ctx.updater=up=Updater(ctx)
        await up.load()
        await up.refresh()
        a=await ctx.db.get_setting("snapshot:t")
        b=await ctx.db.get_setting("bundles:t")
        up.last_fetch=0 # simulated elapsed refresh interval, not a forced refresh
        await up.refresh()
        c=await ctx.db.get_setting("snapshot:t")
        d=await ctx.db.get_setting("bundles:t")
        if hasattr(up,"stop"):await up.stop()
        print(json.dumps({"version":__version__,"request_count":len(ctx.hltv.calls),"requests":ctx.hltv.calls,
                          "snapshot_changed":a!=c,"bundles_changed":b!=d,
                          "snapshot_bytes":len(c.encode()),"bundles_bytes":len(d.encode())}))
        ctx.db.close()
asyncio.run(main())
