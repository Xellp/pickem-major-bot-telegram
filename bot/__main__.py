"""Точка входа: python -m bot"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import sqlite3
from contextlib import suppress
from datetime import timezone, tzinfo

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramUnauthorizedError
from aiogram.types import (BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats,
                           BotCommandScopeChat, MenuButtonDefault, MenuButtonWebApp, WebAppInfo)
from aiohttp import web

from release_update import MAJOR_RESTART
from .config import BASE_DIR, load_dotenv
# 1.4.0 fix 4: .env is read before the modules below import bot.perf, which takes its PERF_*
# settings from the environment at import. Variables already set (Docker, hosting) still win.
load_dotenv(BASE_DIR / ".env")
from . import perf
from .code_updates import CodeUpdates
from .major_auto import MajorAuto, load_active_major
from .config import MajorConfig, Settings
from .context import AppContext
from .db import Database
from .handlers import setup_routers
from .hltv import HltvClient
from .middleware import TrackMiddleware
from .steam import SteamSync
from .supervisor import Supervisor
from .tunnel import CloudflaredTunnel
from .updater import Announcer, Updater
from .webapp import create_web_app

log = logging.getLogger("bot")
BOT_SETTINGS_REFRESH = 300  # секунд между проверками настроек @BotFather

PRIVATE_COMMANDS = [
    BotCommand(command="pickem", description="Открыть Pick'em"),
    BotCommand(command="chatpick", description="Сделать пик кнопками в чате"),
    BotCommand(command="mypicks", description="Мои пики и результаты"),
    BotCommand(command="steam", description="Синхронизация с Pick'em в CS2"),
    BotCommand(command="notify", description="Уведомления о стадиях в личку"),
    BotCommand(command="rules", description="Правила"),
]
GROUP_COMMANDS = [
    BotCommand(command="pickem", description="Открыть Pick'em"),
]
ADMIN_COMMANDS = PRIVATE_COMMANDS + [
    BotCommand(command="status", description="Статус и источники данных"),
    BotCommand(command="refresh", description="Обновить данные с HLTV"),
    BotCommand(command="setevent", description="Задать событие HLTV для стадии"),
    BotCommand(command="lock", description="Закрыть приём пиков вручную"),
    BotCommand(command="unlock", description="Открыть приём пиков вручную"),
    BotCommand(command="auto", description="Вернуть автоматический режим"),
    BotCommand(command="reload", description="Перечитать major.json"),
    BotCommand(command="steamcheck", description="Проверить Pick'em в Steam"),
    BotCommand(command="refreshinterval", description="Интервал обновления HLTV и Steam (мин)"),
    BotCommand(command="updateinterval", description="Интервал проверки новых версий (мин)"),
    BotCommand(command="updatecheck", description="Проверить обновление кода"),
    BotCommand(command="majorauto", description="Автопереход на новый мажор"),
    BotCommand(command="majorcheck", description="Проверить будущий мажор"),
    BotCommand(command="logotest", description="Проверить загрузку логотипов HLTV"),
    BotCommand(command="nick", description="Снять ник игрока в общем рейтинге"),
]


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    from .safe_logging import SafeFormatter
    for handler in logging.getLogger().handlers:
        handler.setFormatter(SafeFormatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S"))
    logging.getLogger("aiohttp.access").disabled = True
    if level != "DEBUG":
        logging.getLogger("aiogram.event").setLevel(logging.WARNING)


def load_timezone(name: str) -> tzinfo:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        log.warning("Часовой пояс %r не найден (на Windows нужен пакет tzdata). Использую UTC.", name)
        return timezone.utc


async def setup_bot_ui(ctx: AppContext) -> None:
    bot = ctx.bot
    try:
        await bot.set_my_commands(PRIVATE_COMMANDS, scope=BotCommandScopeAllPrivateChats())
        await bot.set_my_commands(GROUP_COMMANDS, scope=BotCommandScopeAllGroupChats())
    except TelegramAPIError as exc:
        log.warning("Не удалось установить команды Telegram")
    for admin_id in ctx.settings.admin_ids:
        with suppress(TelegramAPIError):  # админ ещё не писал боту
            await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin_id))
    url = ctx.webapp_link()
    try:
        if url:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Pick'em", web_app=WebAppInfo(url=url)))
        else:
            await bot.set_chat_menu_button(menu_button=MenuButtonDefault())
    except TelegramAPIError as exc:
        log.warning("Не удалось установить кнопку меню Telegram")


async def backup_round(ctx: AppContext, interval: float) -> None:
    """One round (an hour) of the backup worker: the free space of the database disk (1.5.1, FA-27),
    a daily copy when the newest one is older than ``interval``, then the cleanup of expired service
    data (links of shared forecasts, old member checks and group message records, finished Steam jobs).

    Release v1.0 (BUG-104): the cleanup follows every backup attempt, a failed one too; before, it
    ran only after a successful copy, so while copies failed (a full disk, a broken backup folder)
    nothing expired was ever removed. Release v1.0 (N4): an unexpected error of either step is logged
    with its type and the worker goes on; before, it ended the worker without a word."""
    import time
    from .storage import StorageError
    db = ctx.db
    # 1.5.1 (FA-27): the free space of the database disk, hourly; low space is told to the admins.
    try:
        from . import disk_watch
        await disk_watch.service(ctx).check()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("Место на диске базы не проверено (%s)", type(exc).__name__)
    try:
        copies = sorted(db.backup_folder.glob("daily-*.db"))
        due = not copies or time.time() - copies[-1].stat().st_mtime >= interval
    except OSError:
        due = True                  # the folder cannot be read: the copy itself tells what is wrong
    if not due:
        return
    job = asyncio.create_task(db.backup())
    try:
        await asyncio.shield(job)
    except asyncio.CancelledError:
        await asyncio.gather(job, return_exceptions=True)
        raise
    except StorageError:
        log.error("Резервное копирование не удалось; повтор через час")
    except Exception as exc:
        log.error("Резервное копирование не удалось (%s); повтор через час", type(exc).__name__)
    try:
        await db.prune_expired()
        if ctx.steam.queue:
            await ctx.steam.queue.store.prune()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("Очистка устаревшего служебного кэша не выполнена (%s)", type(exc).__name__)


async def main() -> int:
    settings = Settings.from_env()
    setup_logging(settings.log_level)
    seed = MajorConfig.load(settings.major_config)
    from .storage import StorageError
    try:
        db = await asyncio.to_thread(Database, settings.db_path, encryption_key=settings.steam_encryption_key,
                                     key_file=settings.steam_encryption_key_file, backup_keep=settings.backup_keep)
    except (StorageError, OSError, sqlite3.Error) as exc:
        log.error("Хранилище не открыто: %s", str(exc) if isinstance(exc, StorageError) else type(exc).__name__)
        return 1
    cfg = await load_active_major(db, seed)
    bot = Bot(settings.bot_token,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    try:
        me = await bot.get_me()
    except TelegramUnauthorizedError:
        log.error("Telegram отклонил BOT_TOKEN — проверьте токен в .env")
        await bot.session.close()
        db.close()
        return 1
    except Exception as exc:
        log.error("Не удалось подключиться к Telegram (%s)",type(exc).__name__)
        await bot.session.close()
        db.close()
        return 1

    hltv = HltvClient(proxy=settings.hltv_proxy, flaresolverr_url=settings.flaresolverr_url,
                      impersonate=settings.hltv_impersonate, timeout=settings.hltv_timeout, retries=settings.hltv_retries)
    ctx = AppContext(settings=settings, cfg=cfg, db=db, bot=bot, hltv=hltv,
                     tz=load_timezone(settings.timezone), bot_username=me.username or "")  # type: ignore[arg-type]
    from .inline_public import InlineService, capability
    ctx.inline_service = InlineService()
    ctx.supports_inline_queries = getattr(me, "supports_inline_queries", None)
    ctx.has_main_web_app = bool(getattr(me, "has_main_web_app", False))
    ctx.steam = SteamSync(ctx)
    await ctx.steam.load_state()
    if ctx.steam.enabled:
        from .steam_queue import SteamQueue
        ctx.steam.queue=SteamQueue(ctx.steam)
    from .admin_web import load_settings
    await load_settings(ctx)
    # 1.5.2 (second audit, FB-01, FB-02): the nicks of the global rating are checked again when the rules
    # of nicks change, before the Mini App serves the rating. A failure is logged and the bot starts.
    try:
        from .rating import migrate_nicks
        await migrate_nicks(ctx)
    except Exception as exc:
        log.error("Ники общего рейтинга не проверены по новым правилам (%s); повтор при следующем запуске",
                  type(exc).__name__)
    ctx.updater = Updater(ctx)
    ctx.announcer = Announcer(ctx)
    # 1.4.0 fix 10: stage notifications in the private chat for players who turned them on.
    from .private_notify import PrivateNotifier
    ctx.private_notify = PrivateNotifier(ctx)
    await ctx.updater.load()
    # 1.4.0 fix 3: team logos downloaded from HLTV and kept in the database (WebP per Major).
    from .team_logos import TeamLogos, install
    ctx.team_logos = TeamLogos(db, lambda: ctx.cfg.key)
    try:
        await ctx.team_logos.load()
    except Exception as exc:
        log.warning("Логотипы команд не загружены из базы (%s)", type(exc).__name__)
    install(ctx.team_logos)
    if not ctx.team_logos.svg:
        log.warning("Нет пакета resvg-py: логотипы HLTV в SVG ждут его установки (pip install -r requirements.txt)")
    # v1.4.0: archive of past Majors. Remember the running Major's threshold and freeze
    # earlier Majors still kept as snapshots (switch through major.json or by an older
    # version). Reads only the database; no HLTV, PandaScore or Steam calls.
    from . import archive
    try:
        await archive.remember_threshold(ctx)
        frozen = await archive.archive_pending(ctx)
        if frozen:
            log.info("Архив: добавлено прошлых мажоров: %d", frozen)
    except Exception as exc:
        log.warning("Архив прошлых мажоров не обновлён (%s)", type(exc).__name__)

    dp = Dispatcher()
    restart_code = 0

    async def restart(code: int):
        nonlocal restart_code
        if not restart_code:
            restart_code = code
            await dp.stop_polling()

    ctx.code_updates = CodeUpdates(ctx, restart)
    ctx.major_auto = MajorAuto(ctx, seed.key, restart)
    await ctx.code_updates.load()
    await ctx.major_auto.load()
    dp["ctx"] = ctx
    dp.update.outer_middleware(TrackMiddleware())
    dp.include_routers(*setup_routers())

    runner = web.AppRunner(create_web_app(ctx), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, settings.web_host, settings.web_port)
    try:
        await site.start()
    except OSError as exc:
        log.error("Не удалось открыть порт %s. Проверьте WEB_PORT в .env",settings.web_port)
        await runner.cleanup()
        await bot.session.close()
        db.close()
        return 1
    log.info("Веб-сервер Mini App: http://%s:%s", settings.web_host, settings.web_port)

    # Release v1.0 (BUG-54): the tunnel stays with the bot when its first start fails, and the
    # supervised watcher below starts cloudflared again whenever it is not running.
    tunnel: CloudflaredTunnel | None = None
    if settings.cloudflared_token:
        # именованный туннель Cloudflare: постоянный адрес на вашем домене
        if not settings.webapp_url:
            log.error("CLOUDFLARED_TOKEN задан, но нет WEBAPP_URL — укажите адрес (Public Hostname) туннеля")
        tunnel = CloudflaredTunnel(settings.web_port)
        try:
            await tunnel.start_named(settings.cloudflared_token)
        except Exception as exc:
            log.warning("Именованный туннель не запустился; повтор в фоне")
        ctx.webapp_url = settings.webapp_url
        ctx.stable_url = bool(settings.webapp_url)
    elif settings.webapp_url:
        if not settings.webapp_url.startswith("https://"):
            log.warning("WEBAPP_URL должен начинаться с https:// — иначе Telegram не откроет Mini App")
        ctx.webapp_url = settings.webapp_url
        ctx.stable_url = True
    elif settings.tunnel in ("auto", "cloudflared", "on", "1", "true", "yes"):
        tunnel = CloudflaredTunnel(settings.web_port)
        try:
            log.info("WEBAPP_URL не задан — поднимаю HTTPS-туннель Cloudflare…")
            ctx.webapp_url = await tunnel.start()
        except Exception as exc:
            log.warning("Туннель не поднялся. Mini App будет недоступна, работает «пик в чате»; повтор в фоне.")
    else:
        log.warning("WEBAPP_URL не задан и туннель выключен — Mini App недоступна, работает «пик в чате».")

    enabled, reason = capability(ctx)
    if not enabled and settings.inline_mode != "off":
        log.warning("Inline Mode недоступен (%s); обычные команды работают", reason)
    await setup_bot_ui(ctx)
    log.info("Бот @%s запущен. Мажор: %s. Mini App: %s", me.username, cfg.name, ctx.webapp_url or "—")
    log.info("Производительность: %s", perf.summary())
    if ctx.group_miniapp:
        short = settings.miniapp_short_name
        log.info("Mini App открывается прямо в беседах (ссылки t.me/%s%s?startapp=...)", me.username,
                 "/" + short if short else "")
    elif ctx.has_main_web_app and not ctx.stable_url:
        log.warning("В @BotFather включена Main Mini App, но адрес Mini App временный (trycloudflare): "
                    "в беседах кнопка ведёт в личку с ботом. Нужен постоянный WEBAPP_URL — см. README.")
    elif ctx.stable_url:
        log.info("Чтобы Mini App открывалась прямо в беседе: @BotFather → /mybots → @%s → Bot Settings → "
                 "Configure Mini App → Enable Mini App → %s (и перезапустите бота)", me.username, ctx.webapp_url)
    if ctx.steam.enabled:
        log.info("Синхронизация со Steam включена (событие Valve: %s)", ctx.steam.event_id or "найду автоматически")
    else:
        log.info("Синхронизация со Steam выключена — нет STEAM_API_KEY")

    # Release v1.0 (BUG-24, N4): every background task runs under the supervisor (bot/supervisor.py):
    # a failure is logged with the task, the error type and the place, and the task starts again after
    # a pause; the loops below give a pulse each round.
    supervisor = Supervisor()
    ctx.supervisor = supervisor

    async def backup_worker():
        interval=settings.backup_interval_hours*3600
        while True:
            await backup_round(ctx, interval)
            supervisor.beat("backup")
            await asyncio.sleep(min(interval,3600))

    async def bot_settings_worker():
        # v1.3.1, исправление 2: изменения в @BotFather (Main Mini App, Inline Mode)
        # подхватываются без перезапуска бота.
        while True:
            supervisor.beat("bot_settings")
            await asyncio.sleep(BOT_SETTINGS_REFRESH)
            try:
                changed = await asyncio.wait_for(ctx.refresh_bot_settings(), 30)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("Не удалось перечитать настройки бота (getMe)")
                continue
            if "main_web_app" in changed:
                log.info("@BotFather: Main Mini App %s. Mini App в беседах: %s",
                         "включена" if ctx.has_main_web_app else "выключена",
                         "да" if ctx.group_miniapp else "нет")
            if "inline" in changed:
                log.info("@BotFather: Inline Mode %s", "включён" if ctx.supports_inline_queries else "выключен")

    async def team_emoji_worker():
        from .sharing import service
        while True:
            # Release v1.0 (N4): an error of one round is logged and the next round comes as planned;
            # before, it ended the worker without a word.
            try:
                await service(ctx).emojis(ctx)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Эмодзи команд не обновлены (%s); повтор через 5 мин", type(exc).__name__)
            supervisor.beat("team_emoji")
            await asyncio.sleep(310)

    async def new_tunnel_url(url: str) -> None:
        # Release v1.0 (BUG-54): a quick tunnel started again has a new address.
        ctx.webapp_url = url
        await setup_bot_ui(ctx)
        log.info("Новый адрес Mini App после перезапуска туннеля: %s", url)

    try:
        await bot.delete_webhook(drop_pending_updates=False)
        from .media_share import worker as media_worker
        from .public_media import worker as public_card_worker
        supervisor.start("updater", ctx.updater.run_forever)
        supervisor.start("code_updates", ctx.code_updates.run)
        supervisor.start("major_auto", ctx.major_auto.run)
        supervisor.start("backup", backup_worker, period=3 * 3600)
        supervisor.start("bot_settings", bot_settings_worker, period=3 * BOT_SETTINGS_REFRESH)
        supervisor.start("media", lambda: media_worker(ctx))
        supervisor.start("public_cards", lambda: public_card_worker(ctx))
        if ctx.steam.queue: supervisor.start("steam_queue", ctx.steam.queue.run)
        supervisor.start("private_notify", ctx.private_notify.run)
        # Release v1.0 (BUG-11, BUG-16): the announcements to the group chats, out of the update loop.
        supervisor.start("group_notify", ctx.announcer.groups.run)
        # 1.5.1: «Медаль мажора»: tasks of the current Major after new results and forecasts, and the
        # retroactive, frozen medals of the archived Majors.
        from . import medals
        supervisor.start("medals", medals.service(ctx).run)
        if (os.getenv("TEAM_EMOJI_MODE","auto")=="auto" and os.getenv("SHARE_TEAM_EMOJI_JSON") and
            any(os.getenv("TEAM_EMOJI_"+x+"_CONFIRMED")=="1" for x in ("DIRECT","INLINE","PREPARED"))):
            supervisor.start("team_emoji", team_emoji_worker, period=1800)
        if tunnel is not None:
            supervisor.start("tunnel", lambda: tunnel.watch(
                None if settings.cloudflared_token else new_tunnel_url, token=settings.cloudflared_token or None,
                beat=lambda: supervisor.beat("tunnel"), report=lambda error: supervisor.report("tunnel", error)),
                period=900)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await supervisor.stop()
        await ctx.updater.stop()
        if tunnel:
            await tunnel.stop()
        await runner.cleanup()
        db.close()
    return restart_code


def run() -> None:
    perf.apply_memory()   # before asyncio starts worker threads
    try:
        code = asyncio.run(main())
    except KeyboardInterrupt:
        code = 0
    if code == MAJOR_RESTART and os.getenv("PICKEM_SUPERVISED") != "1":
        os.execv(sys.executable, [sys.executable, "-m", "bot"])
    sys.exit(code)


if __name__ == "__main__":
    run()
