"""Команды администратора (ADMIN_IDS в .env)."""
from __future__ import annotations

from contextlib import suppress
import time
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, Filter
from aiogram.types import Message

from .. import texts
from ..config import STAGE_KEYS, STAGE_SHORT, MajorConfig, parse_event_id
from ..context import AppContext
from ..major import OVERRIDE_LOCKED, OVERRIDE_OPEN, SWISS_TOTAL_MATCHES

router = Router(name="admin")

STAGE_ALIASES = {
    "1": "stage1", "s1": "stage1", "stage1": "stage1",
    "2": "stage2", "s2": "stage2", "stage2": "stage2",
    "3": "stage3", "s3": "stage3", "stage3": "stage3",
    "po": "playoffs", "playoffs": "playoffs", "playoff": "playoffs", "по": "playoffs", "плейофф": "playoffs",
}


class IsAdmin(Filter):
    async def __call__(self, message: Message, ctx: AppContext) -> bool:
        return message.from_user is not None and ctx.is_admin(message.from_user.id)


router.message.filter(IsAdmin(), F.chat.type == "private")


def parse_stage(value: str | None) -> str | None:
    return STAGE_ALIASES.get((value or "").strip().lower())


def datasource_text(ctx: AppContext) -> str:
    data=ctx.updater.diagnostics().get("match_data",{})
    mode=data.get("mode","auto")
    source=data.get("source") or "нет данных"
    labels={"hltv":"HLTV","pandascore":"PandaScore","mixed":"два источника"}
    lines=[f"Источники данных · режим: {mode} · {labels.get(source,source)}",
           "Резерв PandaScore: "+("настроен" if data.get("configured") else "не настроен")]
    if "budget" in data:
        lines.append(f"REST: {data['requests']}/{data['budget']} за час (локальный бюджет)")
        remaining=data.get("remaining")
        if remaining is not None: lines.append(f"Остаток по API: {remaining}")
    for key,stage in data.get("stages",{}).items():
        label=labels.get(stage.get("accepted_provider",stage.get("source")),"нет данных")
        freshness="конфликт кандидата" if stage.get("conflict") else "частично" if stage["partial"] else "кэш" if stage["stale"] else "актуально"
        lines.append(f"{STAGE_SHORT[key]}: {label} · {freshness} · recovery {stage['recovery']}/{ctx.settings.source_recovery_successes} · спорных {stage['issues']} · TBD {stage['pending']}")
        for provider,m in stage["providers"].items():
            if m.get("last_success") and not m.get("error"):
                lines.append(f"  {labels[provider]}: успех {texts.fmt_dt(m['last_success'],ctx.tz)}")
            if m.get("error"):
                lines.append(f"  {labels[provider]}: {m['error']} · до {texts.fmt_dt(m['next'],ctx.tz)}")
    return "\n".join(lines)

def status_text(ctx: AppContext) -> str:
    snap = ctx.snapshot
    up = ctx.updater
    tz = ctx.tz
    now = time.time()
    lines = [f"⚙️ <b>Статус</b> · {texts.esc(snap.name)} (<code>{texts.esc(snap.key)}</code>)"]
    backend = ctx.hltv.backend + (" + прокси" if ctx.hltv.proxy else "")
    lines.append(f"Загрузка HLTV: {backend}")
    if up.last_fetch:
        lines.append(f"Последний запрос: {texts.fmt_dt(up.last_fetch, tz)}"
                     f" ({texts.fmt_left(now - up.last_fetch)} назад)")
    if up.last_success:
        lines.append(f"Последний успешный: {texts.fmt_dt(up.last_success, tz)}")
    lines.append(f"Интервал данных: {up.interval() // 60} мин" +
                 (" (авто)" if up.refresh_minutes is None else " (задан вручную; возможен backoff)"))
    if getattr(up, "next_fetch", 0) > now:
        # 1.4.0 fix 1: updates run at round moments of the interval (08:05:00, 08:10:00 …).
        lines.append(f"Следующее обновление: {texts.fmt_dt_seconds(up.next_fetch, tz)}")
    waiting = up.awaiting_live(now) if hasattr(up, "awaiting_live") else {}
    if waiting:
        # 1.4.0 fix 2: every 2 minutes from the scheduled start until the source shows the match LIVE.
        lines.append("Ждём LIVE: " + ", ".join(f"{STAGE_SHORT.get(key, key)}, матч {texts.fmt_dt(start, tz)}"
                                               for key, start in waiting.items()) + " · проверка раз в 2 мин")
    if hasattr(up,"diagnostics"):
        diag=up.diagnostics()
        lines.append(f"Запрошено: {diag['requested_minutes'] or 'auto'} · эффективно: {diag['effective_seconds']//60} мин")
        lines.append(f"Ревизия: {diag['revision']} · {'данные устарели' if diag['stale'] else 'кэш актуален'}")
        if diag["changed_components"]: lines.append("Изменения: "+", ".join(diag["changed_components"]))
        if diag["last_correction"]: lines.append("HLTV: была коррекция официального результата")
        if diag['age'] is not None: lines.append(f"Возраст данных: {texts.fmt_left(diag['age'])}")
        if diag['next_attempt']>now: lines.append(f"Пауза до: {texts.fmt_dt(diag['next_attempt'],tz)}")
    lines.append(datasource_text(ctx))
    from .. import __version__, RELEASE_NAME
    lines.append(f"Версия бота: {RELEASE_NAME} ({__version__})")
    from ..inline_public import capability
    enabled, reason = capability(ctx)
    lines.append(f"Inline UX: {ctx.settings.inline_chat_mode} · Group UX: {ctx.settings.group_message_mode}")
    lines.append("Уведомления о пиках: " + ("вкл." if ctx.settings.pick_notifications else
                 ("отключены quiet" if ctx.settings.group_message_mode != "classic" else "отключены NOTIFY_GROUP_ON_PICK")))
    q = ctx.quiet_metrics
    lines.append(f"Подавлено пиков: {q['suppressed_picks']} · событий: {q['event_attempts']} · успешно: {q['event_success']} · ошибок: {q['event_errors']} · пропусков: {q['event_skips']}")
    service = getattr(ctx, "inline_service", None)
    if service is not None:
        m = service.metrics
        lines.append(f"Inline: чтение {m['read_answers']} · предложено share {m['share_offers']} (не отправки)")
        lines.append(f"Inline: {'вкл.' if enabled else reason} · запросов {m['count']} · ответов {m['handled']} · "
                     f"ошибок {m['error']} · лимит {m['limited']} · cache hit {m['cache_hit']} · " +
                     f"max {m['latency_ms_max']:.0f} мс · fallback {service.fallback_reason}")
        errs = getattr(service, "errors", {})
        if any(errs.values()):
            lines.append("Inline ошибки: " + ", ".join(f"{k}={v}" for k, v in sorted(errs.items()) if v))
    launch = getattr(ctx, "launch_diagnostics", None)
    if launch:
        # Codes only (auth_*/group:*): no IDs, initData or chat_instance.
        lines.append("Запуски Mini App: " + ", ".join(f"{k}={v}" for k, v in sorted(launch.items())[:20]))
    from ..webapp import build_id
    lines.append(f"Сборка frontend: {build_id()}")
    if ctx.code_updates:
        cu = ctx.code_updates
        lines.append(f"Проверка кода: {cu.minutes} мин" if cu.minutes else "Проверка кода: выключена")
        if not cu.available:
            lines.append("Автообновление кода не настроено (источник/ключ/launcher)")
        else:
            lines.append(f"Код: {texts.esc(cu.result)}")
    if ctx.major_auto:
        ma = ctx.major_auto
        lines.append(f"Автопереход мажора: {'вкл.' if ma.enabled else 'выкл.'} · {texts.esc(ma.result)}")

    lines.append("\n<b>События HLTV</b>")
    for stage in STAGE_KEYS:
        event_id = up.ev_map.get(stage)
        if event_id:
            name = (snap.events.get(stage) or {}).get("name") or "?"
            lines.append(f"{STAGE_SHORT[stage]}: <a href=\"https://www.hltv.org/events/{event_id}/-\">{event_id}</a>"
                         f" {texts.esc(name)} · {up.ev_sources.get(stage, '')}")
        elif stage == "stage3" and up.ev_map.get("playoffs"):
            lines.append(f"{STAGE_SHORT[stage]}: из основного события (как плей-офф)")
        else:
            lines.append(f"{STAGE_SHORT[stage]}: не найдено")

    lines.append("\n<b>Стадии</b>")
    for key in STAGE_KEYS:
        st = snap.stages[key]
        label="🔒 статус уточняется" if st.status=="live" and not st.matches and not any(m.live for m in st.upcoming) else texts.STATUS_SHORT.get(st.status, st.status)
        parts = [label, f"команд {len(st.teams)}"]
        if st.kind == "swiss":
            parts.append(f"матчей {len(st.matches)}/{SWISS_TOTAL_MATCHES}")
        else:
            parts.append(f"сетка {'есть' if len(st.bracket) == 4 else 'нет'}")
        if st.lock_at:
            parts.append(f"дедлайн {texts.fmt_dt(st.lock_at, tz)} ({st.lock_src})")
        override = up.overrides.get(key)
        if override:
            parts.append(f"ручной режим: {override}")
        lines.append(f"{STAGE_SHORT[key]}: " + " · ".join(parts))
        if st.note:
            lines.append(f"      {texts.esc(st.note)}")

    if snap.errors:
        lines.append("\n<b>Ошибки</b>")
        lines += [f"• {texts.esc(err)[:300]}" for err in snap.errors[:5]]
    lines.append(f"\nMini App: {texts.esc(ctx.webapp_url or 'не настроена (работает режим «пик в чате»)')}")
    lines.append("Mini App в беседах: " + ("да" if ctx.group_miniapp else
                 "нет (нужны постоянный WEBAPP_URL и Main Mini App в @BotFather)"))
    steam = ctx.steam
    if steam is not None and steam.enabled:
        info = f"событие {steam.event_id or '?'}" + (f" — {texts.esc(steam.event_name)}" if steam.event_name else "")
        if steam.last_error:
            info += f" · ошибка: {texts.esc(steam.last_error)}"
        lines.append(f"Steam Pick'em: {info} (подробно: /steamcheck)")
    else:
        lines.append("Steam Pick'em: выключено (нет STEAM_API_KEY)")
    lines.append("\n/refresh — обновить сейчас\n/setevent &lt;стадия&gt; &lt;ссылка HLTV|auto&gt;\n"
                 "/lock, /unlock, /auto &lt;стадия&gt; — ручное управление приёмом пиков\n"
                 "/reload — перечитать major.json\n/steamcheck — проверить Pick'em в Steam")
    lines.append("/refreshinterval — интервал данных; /updateinterval — интервал кода\n/majorauto — автопереход; /majorcheck — проверить сейчас\n/datasource — источники; /datacheck — сохранённая диагностика\n/logotest — проверить загрузку логотипов команд с HLTV")
    return "\n".join(lines)


@router.message(Command("status"), F.chat.type == "private")
async def cmd_status(message: Message, ctx: AppContext) -> None:
    import asyncio
    # v1.3.1, исправление 2: /status сразу показывает актуальные настройки @BotFather.
    with suppress(Exception):
        await asyncio.wait_for(ctx.refresh_bot_settings(), 5)
    chats = await ctx.db.get_active_chats()
    players = await ctx.db.get_pick_user_ids(ctx.cfg.key)
    text = status_text(ctx) + f"\n\nГрупп: {len(chats)} · игроков с пиками: {len(players)}"
    storage = await asyncio.to_thread(ctx.db.storage_status)
    text += f"\nSQLite: {storage['db']} B · WAL: {storage['wal']} B\nБэкап UTC: {texts.esc(storage['last_backup'])}\nОшибка бэкапа: {texts.esc(storage['error'] or 'нет')}"
    # 1.5.1 (FA-27): the free space of the database disk.
    from ..disk_watch import megabytes
    text += f"\nСвободно на диске: {megabytes(storage.get('free'))}" + (" — мало места" if storage.get("low") else "")
    if ctx.steam and getattr(ctx.steam,"queue",None):
        counts=await ctx.steam.queue.store.counts(ctx.cfg.key)
        text+="\nSteam jobs: "+", ".join(f"{k}={v}" for k,v in sorted(counts.items()))
        last=await ctx.db.get_setting(f"steam:last_success:{ctx.cfg.key}")
        if last: text+="\nSteam last success: "+texts.fmt_dt(float(last),ctx.tz)
    for chunk in texts.split_messages("",text.splitlines(),"",limit=3800,sep="\n"):
        await message.answer(chunk)


@router.message(Command("refresh"))
async def cmd_refresh(message: Message, ctx: AppContext) -> None:
    ctx.updater.trigger()
    await message.answer("🔄 Обновление данных запрошено; действует интервал и пауза источника. Проверить: /status")


@router.message(Command("setevent"))
async def cmd_setevent(message: Message, command: CommandObject, ctx: AppContext) -> None:
    args = (command.args or "").split()
    stage = parse_stage(args[0] if args else None)
    if not stage or len(args) < 2:
        await message.answer(
            "Использование: <code>/setevent stage2 https://www.hltv.org/events/1234/...</code>\n"
            "Стадии: stage1, stage2, stage3, playoffs. <code>auto</code> — вернуть автоопределение.\n"
            "Если Stage 3 и плей-офф на HLTV — одно событие, укажите его для playoffs."
        )
        return
    value = args[1]
    if value.lower() in ("auto", "off", "-", "0"):
        await ctx.updater.set_event(stage, None, actor=message.from_user.id)   # Release v1.0 (BUG-46)
        await message.answer(f"{STAGE_SHORT[stage]}: событие HLTV определяется автоматически. Обновляю…")
        return
    event_id = parse_event_id(value)
    if not event_id:
        await message.answer("Не вижу id события. Пришлите ссылку вида https://www.hltv.org/events/1234/...")
        return
    await ctx.updater.set_event(stage, event_id, actor=message.from_user.id)   # Release v1.0 (BUG-46)
    await message.answer(f"{STAGE_SHORT[stage]} → событие HLTV {event_id}. Обновляю… Проверить: /status")


async def _override(message: Message, command: CommandObject, ctx: AppContext, value: Any, label: str) -> None:
    stage = parse_stage(command.args)
    if not stage:
        await message.answer("Укажите стадию: stage1, stage2, stage3 или playoffs")
        return
    # v1.3.1: manual OPEN works for any configured stage. Official sports
    # status, deadline and Steam permissions are not changed.
    await ctx.updater.set_override(stage, value)
    st = ctx.snapshot.stages[stage]
    from ..intake import describe
    d = describe(st)
    lines = [f"{STAGE_SHORT[stage]}: {label}.",
             f"Официальный статус: {texts.STATUS_SHORT.get(st.status, st.status)}"
             + (f" · дедлайн {texts.fmt_dt(st.lock_at, ctx.tz)}" if st.lock_at else "")]
    if value == OVERRIDE_OPEN:
        if not d["roster_ready"]:
            lines.append("Режим сохранён, но приём недоступен: состав стадии ещё не подтверждён.")
        elif d["late"]:
            lines.append("Приём открыт только в боте; в Steam закрыт. Прогнозы после дедлайна считаются поздними и не меняют зачёт.")
    lines.append("Приём в боте: " + ("открыт" if d["accepting"] else "закрыт"))
    await message.answer("\n".join(lines))


@router.message(Command("lock"))
async def cmd_lock(message: Message, command: CommandObject, ctx: AppContext) -> None:
    await _override(message, command, ctx, OVERRIDE_LOCKED, "приём пиков закрыт вручную")


@router.message(Command("unlock"))
async def cmd_unlock(message: Message, command: CommandObject, ctx: AppContext) -> None:
    await _override(message, command, ctx, OVERRIDE_OPEN, "приём пиков открыт вручную")


@router.message(Command("auto"))
async def cmd_auto(message: Message, command: CommandObject, ctx: AppContext) -> None:
    await _override(message, command, ctx, None, "автоматический режим (по расписанию HLTV)")


@router.message(Command("steamcheck"))
async def cmd_steamcheck(message: Message, ctx: AppContext) -> None:
    from ..steam import SteamError

    steam = ctx.steam
    if steam is None or not steam.enabled:
        await message.answer("Steam выключен: добавьте STEAM_API_KEY в .env (ключ: https://steamcommunity.com/dev/apikey)")
        return
    try:
        layout = await steam.ensure_layout(force=True)
    except SteamError as exc:
        await message.answer(f"❌ {texts.esc(exc)}")
        return
    lines = [f"🎮 <b>Pick'em в Steam</b>: событие {steam.event_id} — {texts.esc(layout.name)}"]
    for section in layout.sections:
        stage = next((k for k, v in steam.sections.items() if v is section), None)
        title = STAGE_SHORT.get(stage, "—") if stage else "не сопоставлен"
        groups = ", ".join(f"{texts.esc(g.name or g.groupid)} [{g.kind or '?'}]" for g in section.groups)
        # 1.4.0 fix 9: Valve may open a stage in the game before it opens it for sites and bots.
        flags = [g.is_open for g in section.groups]
        intake = ("приём для ботов закрыт" if any(f is False for f in flags) else
                  "приём для ботов открыт" if flags and all(flags) else "приём: Steam не сообщает")
        lines.append(f"• <b>{texts.esc(section.name)}</b> (id {section.sectionid}, {section.kind}) → {title} · {intake}\n   {groups}")
    lines.append(f"Команд сопоставлено: {len(steam.mapping)} из {len(layout.teams)}")
    if steam.problems:
        lines.append("\n<b>Проблемы</b>\n" + "\n".join(f"• {texts.esc(p)}" for p in steam.problems))
        lines.append("Несовпадающие названия можно сопоставить в major.json → steam.aliases")
    links = await ctx.db.get_steam_links(ctx.cfg.key)
    lines.append(f"\nПривязали Steam: {len(links)}")
    if steam.queue:
        # 1.4.0 fix 9: what the Steam queue is doing, with Steam's answer codes.
        from ..queue_store import WAIT_CODE
        rows = await ctx.db._q("""SELECT stage,status,last_error_code,count(*) n FROM steam_jobs WHERE major_key=?
            AND (status IN ('queued','running','retry_wait') OR (status='failed' AND updated_at>?))
            GROUP BY stage,status,last_error_code ORDER BY stage""", (ctx.cfg.key, time.time() - 86400))
        names = {"queued": "в очереди", "running": "отправляются", "retry_wait": "ждут повтора", "failed": "ошибки за сутки"}
        parts = [f"{STAGE_SHORT.get(r['stage'], r['stage'])}: "
                 + ("ждут открытия приёма" if r["status"] == "retry_wait" and r["last_error_code"] == WAIT_CODE
                    else names.get(r["status"], r["status"]) + (f" (код {texts.esc(r['last_error_code'])})" if r["last_error_code"] else ""))
                 + f" {r['n']}" for r in rows]
        lines.append("Очередь Steam: " + ("; ".join(parts) if parts else "пусто"))
    await message.answer("\n".join(lines)[:4000])


@router.message(Command("reload"))
async def cmd_reload(message: Message, ctx: AppContext) -> None:
    try:
        cfg = MajorConfig.load(ctx.settings.major_config)
    except SystemExit as exc:
        await message.answer(f"Ошибка в major.json: {texts.esc(exc)}")
        return
    if cfg.key != ctx.cfg.key:
        await message.answer("Ключ мажора изменился — перезапустите бота, чтобы начать новый мажор.")
        return
    # Release v1.0 (BUG-110): the pass threshold read now is stored before it takes effect; a later
    # freeze of this Major for the archive (at the next start) took the one stored at the start.
    from .. import archive
    try:
        await archive.remember_threshold(ctx, cfg)
    except Exception as exc:
        await message.answer(f"Не удалось записать порог прохода в базу ({type(exc).__name__}) — "
                             "major.json не применён, повторите /reload.")
        return
    ctx.cfg = cfg
    ctx.updater.snapshot.name = cfg.name
    if ctx.steam is not None:
        if cfg.steam_event_id and cfg.steam_event_id!=ctx.steam.event_id:
            ctx.steam.event_id = cfg.steam_event_id
            ctx.steam.layout=None
            if ctx.steam.queue:
                await ctx.db._w("UPDATE steam_jobs SET status='cancelled',last_error_code='event_changed',locked_until=NULL,updated_at=? WHERE major_key=? AND status IN ('queued','retry_wait','running')",(time.time(),cfg.key))
        ctx.steam.layout_at = 0  # перечитать сетку Steam с новыми алиасами
    ctx.updater.trigger()
    await message.answer("major.json перечитан, обновляю данные…")


# These settings affect all chats, and are available only to the owner in a private chat.
@router.message(Command("refreshinterval"), F.chat.type == "private")
async def cmd_refreshinterval(message: Message, command: CommandObject, ctx: AppContext):
    arg = (command.args or "").strip().lower()
    if arg == "auto":
        await ctx.updater.set_refresh_minutes(None)
        await message.answer("Автоматический интервал HLTV/Steam восстановлен.")
    elif arg.isascii() and arg.isdigit() and len(arg) <= 4 and 1 <= int(arg) <= 1440:   # 1.5.4: not «²» (FD-03)
        await ctx.updater.set_refresh_minutes(int(arg))
        await message.answer(f"Запрошено: {int(arg)} мин. Сохранено. Эффективно: {ctx.updater.interval()//60} мин, при backoff дольше.")
    else:
        await message.answer(f"Запрошено: {ctx.updater.refresh_minutes or 'auto'}; эффективно: {ctx.updater.interval() // 60} мин.\n"
                             "Пример: <code>/refreshinterval 5</code> (1–1440 мин).\n"
                             "<code>/refreshinterval auto</code> — адаптивный режим.")


@router.message(Command("updateinterval"), F.chat.type == "private")
async def cmd_updateinterval(message: Message, command: CommandObject, ctx: AppContext):
    arg = (command.args or "").strip().lower()
    monitor = ctx.code_updates
    if arg in ("off", "0"):
        await monitor.set_interval(0)
        await message.answer("Фоновая проверка релизов выключена; /updatecheck остаётся доступна.")
    elif arg.isascii() and arg.isdigit() and len(arg) <= 5 and 5 <= int(arg) <= 10080:   # 1.5.4: not «²» (FD-03)
        await monitor.set_interval(int(arg))
        await message.answer(f"Проверка кода каждые {int(arg)} мин. Настройка сохранена."
                             + ("" if monitor.available else "\nИсточник подписанных релизов не настроен или запуск не через launcher.py."))
    else:
        await message.answer(f"Сейчас: {monitor.minutes or 'выкл.'} "
                             "\n<code>/updateinterval 60</code> (5–10080 мин)"
                             "\n<code>/updateinterval off</code> — отключить.")


@router.message(Command("updatecheck"), F.chat.type == "private")
async def cmd_updatecheck(message: Message, ctx: AppContext):
    monitor = ctx.code_updates
    if not monitor.available:
        await message.answer("Автообновление кода не настроено. Нужны UPDATE_MANIFEST_URL, UPDATE_PUBLIC_KEY и запуск через start.bat/start.sh.")
        return
    monitor.trigger()
    await message.answer("Проверяю подписанный релиз. Если он новее, бот перезапустится. Статус: /status")


@router.message(Command("majorauto"), F.chat.type == "private")
async def cmd_majorauto(message: Message, command: CommandObject, ctx: AppContext):
    arg = (command.args or "").strip().lower()
    monitor = ctx.major_auto
    if arg in ("on", "off"):
        await monitor.set_enabled(arg == "on")
        if arg == "on":
            monitor.trigger()
        await message.answer("Автопереход " + ("включён." if monitor.enabled else "выключен. Текущий мажор не меняется."))
    else:
        await message.answer(f"Автопереход: {'вкл.' if monitor.enabled else 'выкл.'}\n"
                             "<code>/majorauto on</code> / <code>/majorauto off</code>\n"
                             "Автопоиск каждые 6 часов, после завершения текущего мажора.")


@router.message(Command("majorcheck"), F.chat.type == "private")
async def cmd_majorcheck(message: Message, ctx: AppContext):
    if not ctx.major_auto.enabled:
        await message.answer("Автопереход выключен. Включите /majorauto on.")
        return
    ctx.major_auto.trigger()
    await message.answer("Проверяю HLTV; переход только после завершения мажора. Результат: /status")


@router.message(Command("datasource"), F.chat.type == "private")
async def cmd_datasource(message: Message, ctx: AppContext):
    await message.answer(texts.esc(datasource_text(ctx)))


@router.message(Command("datacheck"), F.chat.type == "private")
async def cmd_datacheck(message: Message, command: CommandObject, ctx: AppContext):
    # Cached diagnostic (no vendor call / no write), intentionally safe during cooldown.
    arg=(command.args or "").strip()
    stage=parse_stage(arg) if arg else None
    if arg and not stage:
        await message.answer("Укажите 1, 2, 3 или po.")
        return
    data=ctx.updater.diagnostics().get("match_data",{})
    lines=["Диагностика последней проверки (без сети и записи).",datasource_text(ctx)]
    # Fix 4: an owner mapping whose name the bot does not know is shown first, so the
    # long per-stage list below cannot push it past the message limit.
    for pid,name in ctx.updater.match_data.mapping_gaps()[:8]:
        lines.append(f"major.json: команды «{name}» (PandaScore ID {pid}) нет в составах стадий — "
                     "проверьте, что название совпадает с названием в боте")
    ledger=ctx.updater.match_data.state.get("stages",{})
    for key in ([stage] if stage else STAGE_KEYS):
        l=ledger.get(key,{})
        lines.append(f"{STAGE_SHORT[key]}: tournament ID {ctx.cfg.pandascore_tournaments.get(key,'—')}; сопоставлено {len(l.get('aliases',{}))}; матчей {len(l.get('matches',{}))}")
        from ..match_data import classify, RUSSIAN
        for item in l.get("issues",[])[:10]:
            lines.append(f"  accepted: {item['code']} · ID {item.get('external_id','—')}")
        for provider,meta in l.get("providers",{}).items():
            issues=meta.get("issues",[])
            if issues:
                c=classify(issues)
                # Issue entries are not distinct disputed matches; show both counts.
                lines.append(f"  {provider} отклонён: записей {c['issue_count']} · уникальных ID {c['affected_ids']}")
                for code in c["root"]:
                    lines.append(f"    причина: {code} — {RUSSIAN.get(code,'см. документацию')}")
                if c["derived"]:
                    lines.append("    следствия: "+", ".join(c["derived"]))
            for item in issues[:10]:
                lines.append(f"  {provider} rejected: {item['code']} · ID {item.get('external_id','—')}")
            if len(issues)>10:
                lines.append(f"  … ещё {len(issues)-10} записей (полный список: админ-панель → Данные)")
            for u in (meta.get("unmapped") or [])[:8]:
                hint=(" · похоже на: "+", ".join(u.get("suggestions") or [])) if u.get("suggestions") else ""
                taken=u.get("taken_by") or {}
                if taken.get("name"):
                    hint+=f" · «{taken['name']}» уже сопоставлена с {provider} team ID {taken.get('provider_team_id') or '—'}"
                lines.append(f"  {provider} team ID {u.get('provider_team_id')} «{u.get('name')}» не сопоставлена{hint}")
        for r in (l.get("retired") or [])[-3:]:
            lines.append(f"  HLTV пересоздал несыгранный матч: {r.get('old_id')} → {r.get('new_id')}")
    await message.answer(texts.esc("\n".join(lines))[:3900])


NICK_HELP = ("Снять ник игрока в общем рейтинге: <code>/nick ник</code> (как он виден в рейтинге) или "
             "<code>/nick id</code> (Telegram ID игрока). Игрок станет «Скрытым игроком» и при следующем "
             "открытии рейтинга увидит, что ник снял администратор; новый ник он выберет сам.")


@router.message(Command("nick"), F.chat.type == "private")
async def cmd_nick(message: Message, command: CommandObject, ctx: AppContext) -> None:
    """1.5.2 (second audit, FB-01): an admin takes back a nick of the global rating that should not be
    there, without editing the database. The player sees why on the rating screen."""
    import html
    import logging
    from .. import rating
    arg = " ".join((command.args or "").split())
    if not arg or len(arg) > 64:
        await message.answer(NICK_HELP)
        return
    if arg.isascii() and arg.isdigit() and len(arg) <= 20:   # 1.5.3: «²» is not a Telegram id
        found = await ctx.db.remove_rating_nick(uid=int(arg))
    else:
        key = rating.nick_key(arg)
        found = await ctx.db.remove_rating_nick(key=key) if key else None
    if found is None:
        await message.answer("Такого ника нет в общем рейтинге. " + NICK_HELP)
        return
    uid, nick = found
    rating.board_for(ctx).names_epoch += 1
    logging.getLogger(__name__).info("Админ %s снял ник игрока %s в общем рейтинге", message.from_user.id, uid)
    await message.answer(f"Ник «{html.escape(nick)}» снят (игрок {uid}). В общем рейтинге он теперь «Скрытый игрок»; "
                         "при следующем открытии рейтинга игрок увидит, что ник снял администратор.")


@router.message(Command("logotest"), F.chat.type == "private")
async def cmd_logotest(message: Message, command: CommandObject, ctx: AppContext) -> None:
    """1.4.0 fix 7: a dry run of the logo download for every team found on HLTV (bot/logo_test.py).
    Nothing is stored; the report comes to this chat as an HTML file."""
    from .. import logo_test
    arg = (command.args or "").strip().lower()
    if arg in ("stop", "стоп"):
        await message.answer("Останавливаю проверку логотипов, отчёт придёт следом." if logo_test.request_stop()
                             else "Проверка логотипов сейчас не идёт.")
        return
    if arg not in ("", "all", "все", "major", "мейджор"):
        await message.answer("/logotest — проверить логотипы всех найденных команд HLTV\n"
                             "/logotest major — только текущий Мейджор и архив\n"
                             "/logotest stop — остановить проверку")
        return
    test = logo_test.running()
    if test is not None:
        await message.answer(logo_test.progress_text(test.report))
        return
    mode = "major" if arg in ("major", "мейджор") else "full"
    sent = await message.answer(logo_test.start_text(mode))
    logo_test.start(ctx, message.chat.id, getattr(sent, "message_id", None), mode)
