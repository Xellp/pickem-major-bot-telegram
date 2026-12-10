"""Synthetic card and SQLite metrics, no network, no real user data."""
from __future__ import annotations
import sys, tempfile, time, resource, json, asyncio
from pathlib import Path
from PIL import Image
from io import BytesIO
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from bot.card_renderer import render
from bot.db import Database
from bot.media_share import key_for

out=Path(__file__).resolve().parents[1]/"docs/evidence_130"
out.mkdir(exist_ok=True)
base={"author":"Тестовый Игрок","major":"Synthetic Major 2026","stage":"Stage 2","stage_key":"stage2","kind":"swiss","saved":True,"locked":True,
      "rounds":[{"label":"3–0","teams":["G2","Team Alpha"]},{"label":"Проход","teams":["Team Beta","Natus Vincere","The MongolZ","Ninjas in Pyjamas","Team Delta","Astralis"]},{"label":"0–3","teams":["Team Epsilon","Lynn Vision"]}],
      "correct":3,"total":10,"threshold":5,"finished":False,"evaluation":{"correct":3,"wrong":1,"pending":6,"passed":False,"failed":False},
      "published_at":1795975200,"timezone":"Asia/Qyzylorda"}
cases={"swiss":base,"long-names":{**base,"author":"Длинное Имя Тестового Игрока С Кириллицей и Latin","major":"Очень длинное название синтетического чемпионата","rounds":[{"label":"3–0","teams":["Очень длинное название команды Latin ABC XYZ","ДлинноеИмяБезПробеловABCDEFGHIJKLMNOPQRST"]},*base["rounds"][1:]]},
       "achieved":{**base,"correct":6,"finished":True,"evaluation":{"correct":6,"wrong":4,"pending":0,"passed":True}},
       "failed":{**base,"correct":4,"finished":True,"evaluation":{"correct":4,"wrong":6,"pending":0,"failed":True}},
       "unlocked":{**base,"locked":False,"correct":None,"evaluation":None},
       "playoff":{**base,"kind":"playoffs","stage":"Плей-офф","stage_key":"playoffs","total":7,"threshold":None,"correct":2,"rounds":[{"label":"Четвертьфиналы","teams":["Team Alpha","Team Beta","Team Delta","Team Epsilon"]},{"label":"Полуфиналы","teams":["Team Alpha","Team Delta"]},{"label":"Чемпион","teams":["Team Alpha"]}],"evaluation":{"correct":2,"wrong":1,"pending":4,"challenges_done":0}}}
async def main():
    stats={}
    for name,p in cases.items():
        before=time.perf_counter()
        data=await asyncio.to_thread(render,p)
        elapsed=(time.perf_counter()-before)*1000
        image=Image.open(BytesIO(data));image.load()
        assert data==render(p)
        (out/f"synthetic-card-{name}.png").write_bytes(data)
        stats[name]={"bytes":len(data),"width":image.width,"height":image.height,"render_ms":round(elapsed,2)}
    with tempfile.TemporaryDirectory() as tmp:
        db=Database(Path(tmp)/"test.db")
        def metrics():
            return {**db.storage_status(),**{k:db._execute("PRAGMA "+k)[0][0] for k in ("page_count","page_size","freelist_count","user_version")}}
        before=metrics()
        start=time.perf_counter()
        for i in range(1000):
            await db._w("INSERT INTO share_media VALUES (?,?,?,?,?,?,?,?,?,?)",(f"{i:064x}","1",i,"synthetic"+"X"*100,1,1,2000000000,stats["swiss"]["bytes"],f"{i:064x}",1))
        elapsed=(time.perf_counter()-start)*1000
        after=metrics()
        start=time.perf_counter()
        for i in range(100):
            await db._q("SELECT file_id FROM share_media WHERE cache_key=? AND owner=?",(f"{i:064x}",i))
        lookup=(time.perf_counter()-start)*10
        await db._w("DELETE FROM share_media WHERE expires<2000000001")
        final=metrics()
        assert db._execute("PRAGMA integrity_check")[0][0]=="ok"
        db.close()
    report={"cards":stats,"peak_rss_kib":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "metadata_1000":{"before":before,"after":after,"after_delete":final,"insert_ms":round(elapsed,2),"lookup_ms_avg":round(lookup,3),
                             "allocated_delta":(after["page_count"]-before["page_count"])*before["page_size"]}}
    (out/"measurements.json").write_text(json.dumps(report,indent=2))
    print(json.dumps(report,indent=2))
if __name__=="__main__":asyncio.run(main())
