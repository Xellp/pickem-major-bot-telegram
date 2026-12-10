"""Mock Telegram polling, local HTTP startup, SIGTERM/restart with persistent temporary DB.
Run: python scripts/smoke_inline.py (Linux only; no external services).
"""
import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
CHILD=r'''
import asyncio
from aiogram import Bot as RealBot
from aiogram.client.session.base import BaseSession
from aiogram.methods import GetMe,GetUpdates
from aiogram.types import User
from bot import __main__ as app
from bot.major_auto import MajorAuto
from bot.code_updates import CodeUpdates
from bot.updater import Updater
class FakeSession(BaseSession):
    async def make_request(self,bot,method,timeout=None):
        if isinstance(method,GetMe):
            return User(id=1,is_bot=True,first_name="Synthetic",username="synthetic_bot",supports_inline_queries=True,has_main_web_app=True)
        if isinstance(method,GetUpdates):
            assert "inline_query" in method.allowed_updates
            await asyncio.sleep(0.5)
            return []
        return True
    async def close(self): pass
    async def stream_content(self,*a,**kw):
        if False: yield b""
app.Bot=lambda *a,**kw: RealBot(*a,**kw,session=FakeSession())
# Startup/shutdown executes actual app.main, DB, backup worker, web API and dispatcher.
# Background network consumers are paused for this process-lifecycle-only smoke.
async def idle(self): await asyncio.Event().wait()
Updater.run_forever=idle
MajorAuto.run=idle
CodeUpdates.run=idle
app.run()
'''
with tempfile.TemporaryDirectory() as tmp:
    data=Path(tmp)/"persistent";data.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
    env={**os.environ,"BOT_TOKEN":"1:synthetic","DB_PATH":str(data/"fixture.db"),
         "WEBAPP_URL":"https://example.test","WEB_HOST":"127.0.0.1","WEB_PORT":str(port),
         "TUNNEL":"off","CLOUDFLARED_TOKEN":"","STEAM_API_KEY":"","STEAM_ENCRYPTION_KEY":"",
         "STEAM_ENCRYPTION_KEY_FILE":"","INLINE_MODE":"auto","ADMIN_IDS":""}
    for mode in ("auto","off"):
        env["INLINE_MODE"]=mode
        proc=subprocess.Popen([sys.executable,"-c",CHILD],cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            deadline=time.monotonic()+15
            while True:
                if proc.poll() is not None: raise RuntimeError("mock process exited early")
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz",timeout=1) as resp:
                        assert json.load(resp)["ok"]
                    break
                except OSError:
                    if time.monotonic()>=deadline: raise
                    time.sleep(.1)
            # Ensure dispatcher is already polling.
            time.sleep(1)
            proc.send_signal(signal.SIGTERM)
            out,err=proc.communicate(timeout=10)
            assert proc.returncode==0,(out,err)
            assert (data/"fixture.db").exists() and (data/"fixture.db.steam.key").exists()
            print(f"mode={mode}: mocked Telegram polling, local healthz, SIGTERM rc=0, persistent DB present")
        finally:
            if proc.poll() is None: proc.kill();proc.wait()
    print("Local mock restart PASS; actual HLTV and Steam workers not exercised by this smoke.")
