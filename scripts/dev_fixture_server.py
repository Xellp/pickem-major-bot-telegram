"""Developer-only fixture harness (v1.3.1). NOT part of the production image.

Production demo mode was removed from the Mini App bundle and the bot no longer
serves any fixture file. To look at the UI with the synthetic fixtures in
tests/fixtures/demo/, run a SEPARATE local process:

    python scripts/dev_fixture_server.py [default|live|playoffs|final] [port]

It needs no BOT_TOKEN and no database, binds to 127.0.0.1 only, injects a fake
Telegram bridge, and shows a permanent "ДЕМО-СТЕНД" banner. Saving, Steam and
sharing calls return 503. Never point it at real data or deploy it.
"""
import json
import sys
from pathlib import Path

from aiohttp import web

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "demo"
NAMES = {"default": "demo.json", "live": "demo-live.json", "playoffs": "demo-playoffs.json", "final": "demo-final.json"}


def make_app(name: str) -> web.Application:
    state = json.loads((FIXTURES / NAMES[name]).read_text(encoding="utf-8"))
    state.update(data_mode="dev_fixture", version="dev", build="harness", protocol=3)
    html = (ROOT / "webapp" / "index.html").read_text(encoding="utf-8")
    html = (html.replace("{{v}}", "harness").replace("{{version}}", "DEV").replace("{{build}}", "harness")
                .replace("{{protocol}}", "3").replace("{{bot}}", "")
                .replace('<script src="https://telegram.org/js/telegram-web-app.js"></script>',
                         '<meta name="pickem-harness" content="1"><script>const no=()=>{};window.Telegram={WebApp:{initData:"harness=1&hash='
                         + "0" * 64 + '",ready:no,expand:no,isVersionAtLeast:()=>false,MainButton:{setParams:no,show:no,hide:no,onClick:no},BackButton:{show:no,hide:no,onClick:no}}};</script>')
                .replace("<body>", '<body><div style="position:sticky;top:0;z-index:99;background:#7a1f1f;color:#fff;padding:6px 12px;font:600 13px system-ui">ДЕМО-СТЕНД разработчика: данные ненастоящие, ничего не сохраняется</div>'))

    async def index(_):
        return web.Response(text=html, content_type="text/html")

    async def api_state(_):
        return web.json_response(state)

    async def refuse(_):
        return web.json_response({"ok": False, "error": "Демо-стенд: действие недоступно"}, status=503)

    async def static(request):
        name = request.match_info["name"]
        if name not in ("app.js", "style.css"):
            raise web.HTTPNotFound()
        return web.FileResponse(ROOT / "webapp" / name)

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/api/state", api_state)
    app.router.add_route("*", "/api/{tail:.*}", refuse)
    app.router.add_get("/static/{name}", static)
    return app


if __name__ == "__main__":
    scenario = sys.argv[1] if len(sys.argv) > 1 else "default"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 8099
    if scenario not in NAMES:
        sys.exit("scenario: " + ", ".join(NAMES))
    web.run_app(make_app(scenario), host="127.0.0.1", port=port)
