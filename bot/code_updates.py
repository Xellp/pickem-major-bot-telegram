"""Periodic check for owner-signed code releases."""
from __future__ import annotations
import asyncio
import json
import logging
import os
import time

import aiohttp
import release_update
from release_update import (
    CODE_RESTART, MAX_DOWNLOAD, https_url, stage_release, verify_manifest, version_tuple,
)
from . import __version__

log = logging.getLogger(__name__)


def _features() -> frozenset:
    # Release v1.0: release_update.py is updated by hand, so the bot may run with an older one.
    return getattr(release_update, "FEATURES", frozenset())


def _failed_text(failed: dict) -> str:
    return (f"версия {failed.get('version')} не запустилась ({failed.get('reason') or 'причина не записана'}) "
            "и была откачена; /updatecheck попробует её снова")


class CodeUpdates:
    def __init__(self, ctx, restart):
        self.ctx, self.restart = ctx, restart
        self.minutes = 60
        self.last_check = 0.0
        self.result = "ещё не проверял"
        self.wake = asyncio.Event()
        self.manual = False
        self.refused: tuple[str, str] | None = None    # (sha256, reason) of a release the checks refused
        self.url = (os.getenv("UPDATE_MANIFEST_URL") or "").strip()
        self.key = (os.getenv("UPDATE_PUBLIC_KEY") or "").strip()
        self.supervised = os.getenv("PICKEM_SUPERVISED") == "1"

    @property
    def available(self):
        return bool(self.url and self.key and self.supervised)

    async def load(self):
        raw = await self.ctx.db.get_setting("global:code_update_minutes")
        if raw and raw.isdigit() and (int(raw) == 0 or 5 <= int(raw) <= 10080):
            self.minutes = int(raw)
        # Release v1.0 (BUG-51): after a rollback the owner sees which version did not start and why
        failed = self._failed()
        if failed:
            self.result = _failed_text(failed)

    def _failed(self, version: str | None = None) -> dict | None:
        """The version newer than this one that the launcher rolled back (Release v1.0, BUG-51)."""
        if "start-confirm" not in _features():
            return None
        failed = release_update.failed_release()
        try:
            newer = bool(failed) and version_tuple(failed.get("version")) > version_tuple(__version__)
        except ValueError:
            return None
        return failed if newer and (version is None or failed.get("version") == version) else None

    async def set_interval(self, minutes):
        self.minutes = minutes
        await self.ctx.db.set_setting("global:code_update_minutes", str(minutes))
        self.wake.set()

    def trigger(self):
        self.manual = True
        self.wake.set()

    async def _get(self, session, url, limit, file=None):
        """The body of ``url`` up to ``limit`` bytes; with ``file`` (Release v1.0, BUG-20) written there
        as it comes instead of being kept in memory."""
        async with session.get(https_url(url), allow_redirects=False) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            body = bytearray()
            size = 0
            out = await asyncio.to_thread(open, file, "wb") if file is not None else None
            try:
                async for chunk in resp.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > limit:
                        raise ValueError("Превышен размер загрузки")
                    body.extend(chunk)
                    if out is not None and len(body) >= 1 << 20:
                        await asyncio.to_thread(out.write, bytes(body))
                        body.clear()
                if out is None:
                    return bytes(body)
                await asyncio.to_thread(out.write, bytes(body))
                return None
            finally:
                if out is not None:
                    await asyncio.to_thread(out.close)

    async def check(self, manual: bool = False):
        self.last_check = time.time()
        if not self.available:
            self.result = "нет подписанного источника или не используется launcher.py"
            return
        features = _features()
        part = None
        try:
            # Release v1.0 (BUG-20): an archive of 70 MiB does not come in 60 s on a slow line; the
            # limit is per read (and half an hour in all), not 60 s for the whole download.
            timeout = aiohttp.ClientTimeout(total=1800, sock_connect=30, sock_read=60)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                manifest = json.loads(await self._get(session, self.url, 32768))
                verify_manifest(manifest, self.key)
                version = manifest["version"]
                if version_tuple(version) <= version_tuple(__version__):
                    self.result = "установлена актуальная версия"
                    return
                # Release v1.0 (BUG-51, BUG-122): a version that did not start, or a release the checks
                # refused, is not downloaded again every hour; the owner's /updatecheck tries again.
                failed = self._failed(version)
                if failed and not manual:
                    self.result = _failed_text(failed)
                    return
                if self.refused and self.refused[0] == manifest["sha256"] and not manual:
                    self.result = self.refused[1]
                    return
                if "stage-file" in features:
                    staging = release_update.ROOT / ".updates"
                    await asyncio.to_thread(staging.mkdir, exist_ok=True)
                    part = staging / "download.part"
                    await self._get(session, manifest["url"], release_update.MAX_DOWNLOAD, part)
                    content = part
                else:
                    content = await self._get(session, manifest["url"], MAX_DOWNLOAD)
            extra = {"retry": True} if manual and "retry" in features else {}
            try:
                # Release v1.0 (BUG-122): the full check and the trial start of the new code run here,
                # in a thread, while the bot goes on; a refused release never stops the bot.
                await asyncio.to_thread(stage_release, manifest, content, self.key, **extra)
            except ValueError as exc:
                self.refused = (manifest["sha256"], f"релиз {version} не принят: {str(exc)[:300]}")
                self.result = self.refused[1]
                log.warning("Релиз %s не принят: %s", version, str(exc)[:300])
                return
            self.refused = None
            self.result = f"проверен релиз {version}; перезапуск"
            log.info(self.result)
            await self.restart(CODE_RESTART)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.result = f"проверка не удалась ({type(exc).__name__})"
            log.warning("Проверка релиза: %s",type(exc).__name__)
        finally:
            if part is not None:
                part.unlink(missing_ok=True)

    async def confirm_start(self):
        """Release v1.0 (BUG-51): tell the launcher that this version works, so that it keeps a version
        it has just installed (it rolls back one that stops before this)."""
        if not self.supervised or "start-confirm" not in _features():
            return
        try:
            await asyncio.to_thread(release_update.confirm_start, __version__)
        except OSError as exc:
            log.warning("Запуск не подтверждён для launcher.py (%s)", type(exc).__name__)

    async def run(self):
        # Polling must already be running; do not immediately retry a failed installation.
        await asyncio.sleep(10)
        await self.confirm_start()
        if os.getenv("PICKEM_UPDATE_DEFER") == "1":
            self.last_check = time.time()
        while True:
            interval = self.minutes * 60
            if self.manual or (interval and self.available and time.time() - self.last_check >= interval):
                manual, self.manual = self.manual, False
                await self.check(manual)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
