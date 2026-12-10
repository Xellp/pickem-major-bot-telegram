"""Бесплатный HTTPS-туннель Cloudflare (trycloudflare.com) для Mini App.

Telegram открывает Mini App только по HTTPS. Если WEBAPP_URL не задан,
бот сам запускает `cloudflared tunnel --url http://127.0.0.1:<порт>` и берёт
выданный адрес. Если cloudflared не найден, он скачивается с GitHub
(официальные релизы Cloudflare) в папку bin/.
"""
from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import shutil
import stat
import sys
import tarfile
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import BASE_DIR

log = logging.getLogger(__name__)

URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.I)
RELEASES = "https://github.com/cloudflare/cloudflared/releases/latest/download/"


def extract_tunnel_url(line: str) -> str | None:
    """Адрес туннеля из строки лога cloudflared (api.trycloudflare.com — не он)."""
    for match in URL_RE.finditer(line):
        url = match.group(0)
        if not url.lower().startswith("https://api."):
            return url
    return None


def _asset_name() -> tuple[str, bool]:
    """Имя файла релиза для текущей ОС и признак tgz-архива."""
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        arch = "amd64"
    elif machine in ("aarch64", "arm64"):
        arch = "arm64"
    elif machine.startswith("armv7") or machine.startswith("armv6") or machine == "arm":
        arch = "arm"
    elif machine in ("i386", "i686", "x86"):
        arch = "386"
    else:
        arch = "amd64"
    if sys.platform.startswith("win"):
        return f"cloudflared-windows-{'386' if arch == '386' else 'amd64'}.exe", False
    if sys.platform == "darwin":
        return f"cloudflared-darwin-{'arm64' if arch == 'arm64' else 'amd64'}.tgz", True
    return f"cloudflared-linux-{arch}", False


class CloudflaredTunnel:
    # Release v1.0 (BUG-54): pauses before cloudflared is started again (watch): doubled after every
    # failed start, back to the first one after a run of HEALTHY_AFTER seconds.
    FIRST_PAUSE = 5.0
    MAX_PAUSE = 300.0
    HEALTHY_AFTER = 600.0
    BEAT_EVERY = 60.0

    def __init__(self, port: int, bin_dir: Path | None = None):
        self.port = port
        self.bin_dir = bin_dir or (BASE_DIR / "bin")
        self.proc: asyncio.subprocess.Process | None = None
        self.url: str | None = None
        self._reader: asyncio.Task | None = None
        self.started_at = 0.0          # monotonic time of the last start of cloudflared
        self.restarts = 0

    def _local_binary(self) -> Path:
        name = "cloudflared.exe" if sys.platform.startswith("win") else "cloudflared"
        return self.bin_dir / name

    async def _ensure_binary(self) -> str:
        found = shutil.which("cloudflared")
        if found:
            return found
        local = self._local_binary()
        if local.exists():
            return str(local)
        await self._download(local)
        return str(local)

    async def _download(self, target: Path) -> None:
        import aiohttp

        asset, is_tgz = _asset_name()
        url = RELEASES + asset
        log.info("Скачиваю cloudflared: %s", url)
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".download")
        timeout = aiohttp.ClientTimeout(total=300)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Не удалось скачать cloudflared: HTTP {resp.status}")
                with open(tmp, "wb") as fh:
                    async for chunk in resp.content.iter_chunked(1 << 16):
                        fh.write(chunk)
        if is_tgz:
            with tarfile.open(tmp, "r:gz") as tar:
                member = next((m for m in tar.getmembers() if m.name.endswith("cloudflared")), None)
                if member is None:
                    raise RuntimeError("В архиве нет cloudflared")
                extracted = tar.extractfile(member)
                assert extracted is not None
                target.write_bytes(extracted.read())
            tmp.unlink(missing_ok=True)
        else:
            os.replace(tmp, target)
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    async def start(self, timeout: float = 60.0) -> str:
        exe = await self._ensure_binary()
        self.proc = await asyncio.create_subprocess_exec(
            exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.port}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        self.started_at = time.monotonic()
        found: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        async def read_output() -> None:
            assert self.proc is not None and self.proc.stdout is not None
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                text = line.decode(errors="replace").rstrip()
                log.debug("Получен диагностический вывод cloudflared")
                url = extract_tunnel_url(text)
                if url and not found.done():
                    found.set_result(url)
            if not found.done():
                found.set_exception(RuntimeError("cloudflared завершился, не выдав адрес"))

        self._reader = asyncio.create_task(read_output())
        try:
            self.url = await asyncio.wait_for(found, timeout=timeout)
        except Exception:
            await self.stop()
            raise
        log.info("Туннель запущен: %s", self.url)
        return self.url

    async def start_named(self, token: str, timeout: float = 45.0) -> None:
        """Именованный туннель Cloudflare (постоянный адрес на вашем домене).

        Токен берётся в Cloudflare Zero Trust → Networks → Tunnels → Create tunnel;
        в Public Hostname укажите сервис http://localhost:<WEB_PORT>.
        """
        exe = await self._ensure_binary()
        self.proc = await asyncio.create_subprocess_exec(
            exe, "tunnel", "--no-autoupdate", "run", "--token", token,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        self.started_at = time.monotonic()
        ready: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

        async def read_output() -> None:
            assert self.proc is not None and self.proc.stdout is not None
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                text = line.decode(errors="replace").rstrip()
                log.debug("Получен диагностический вывод cloudflared")
                if "Registered tunnel connection" in text and not ready.done():
                    ready.set_result(True)
            if not ready.done():
                ready.set_exception(RuntimeError("cloudflared завершился — проверьте CLOUDFLARED_TOKEN"))

        self._reader = asyncio.create_task(read_output())
        try:
            await asyncio.wait_for(asyncio.shield(ready), timeout=timeout)
            log.info("Именованный туннель Cloudflare подключён")
        except asyncio.TimeoutError:
            log.warning("cloudflared запущен, но не подтвердил подключение за %.0f с — проверьте логи", timeout)
        except Exception:
            await self.stop()
            raise

    async def watch(self, on_url: Callable[[str], Awaitable[Any]] | None = None, *, token: str | None = None,
                    beat: Callable[[], Any] | None = None, report: Callable[[str | None], Any] | None = None) -> None:
        """Release v1.0 (BUG-54): keeps cloudflared running for as long as the bot runs. When the process
        ends (or never started), it is started again after a pause: FIRST_PAUSE, doubled after every
        failed start up to MAX_PAUSE. A named tunnel (``token``) keeps its address; a quick tunnel gets
        a new one, passed to ``on_url`` (the bot updates the Mini App address and its menu button).
        Before, an exited cloudflared was never started again and the Mini App stayed unreachable until
        the bot was restarted. ``beat`` is called about once a minute while the tunnel works, ``report``
        with the reason while it is down and with None once it works again (bot/supervisor.py)."""
        pause = self.FIRST_PAUSE
        while True:
            proc = self.proc
            if proc is not None and proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=self.BEAT_EVERY)
                except asyncio.TimeoutError:
                    if beat is not None:
                        beat()
                    continue
                if time.monotonic() - self.started_at >= self.HEALTHY_AFTER:
                    pause = self.FIRST_PAUSE
                log.warning("cloudflared завершился (код %s); перезапуск через %.0f с", proc.returncode, pause)
                if report is not None:
                    report(f"exit {proc.returncode}")
            if beat is not None:
                beat()
            await asyncio.sleep(pause)
            pause = min(pause * 2, self.MAX_PAUSE)
            try:
                if token:
                    await self.start_named(token)
                else:
                    url = await self.start()
                    if on_url is not None:
                        await on_url(url)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Туннель не перезапустился (%s); повтор через %.0f с", type(exc).__name__, pause)
                if report is not None:
                    report(type(exc).__name__)
                continue
            self.restarts += 1
            log.info("Туннель перезапущен (перезапусков: %d)", self.restarts)
            if report is not None:
                report(None)

    async def stop(self) -> None:
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                self.proc.kill()
        if self._reader:
            self._reader.cancel()
