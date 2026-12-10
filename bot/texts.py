"""Тексты сообщений бота (parse_mode=HTML)."""
from __future__ import annotations

import html
import time
from datetime import datetime, tzinfo
from typing import Any

from .compact import zone_label
from .config import STAGE_KEYS, STAGE_SHORT
from .team_icons import format_team
from .major import FINISHED, LIVE, OPEN, SWISS_TOTAL_MATCHES, UPCOMING, MajorSnapshot, StageData
from .scoring import (CAT_03, CAT_30, CAT_EMOJI, CAT_TITLES, MARK, PENDING, SWISS_CATS, evaluate,
                      popularity)

MAX_LEN = 3900  # лимит Telegram — 4096 символов

STATUS_SHORT = {UPCOMING: "⏳ скоро", OPEN: "🟢 приём пиков", LIVE: "🔴 идёт", FINISHED: "🏁 завершена"}
PO_CATS = (("qf", "в полуфинал"), ("sf", "в финал"), ("final", "чемпион"))
MEDALS = ("🥇", "🥈", "🥉")


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


def plural(n: int, forms: tuple[str, str, str]) -> str:
    n_abs = abs(n) % 100
    if 10 < n_abs < 20:
        return forms[2]
    last = n_abs % 10
    if last == 1:
        return forms[0]
    if 2 <= last <= 4:
        return forms[1]
    return forms[2]


def user_name(user: dict[str, Any] | None, uid: int) -> str:
    if not user:
        return f"id{uid}"
    name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x).strip()
    if not name and user.get("username"):
        name = "@" + user["username"]
    return (name or f"id{uid}")[:40]


def fmt_dt(ts: float, tz: tzinfo) -> str:
    # 1.4.0 fix 1: every time in a bot message names the server zone, «02.12 18:00 МСК».
    return datetime.fromtimestamp(ts, tz).strftime("%d.%m %H:%M") + " " + tz_label(tz, ts)


def fmt_dt_seconds(ts: float, tz: tzinfo) -> str:
    """«01.12 08:10:00 МСК»: for a moment that must be exact, such as the next data update."""
    return datetime.fromtimestamp(ts, tz).strftime("%d.%m %H:%M:%S") + " " + tz_label(tz, ts)


def fmt_left(seconds: float) -> str:
    s = int(max(0, seconds))
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days} д {hours} ч"
    if hours:
        return f"{hours} ч {minutes} мин"
    return f"{max(minutes, 1)} мин"


def tz_label(tz: tzinfo, ts: float | None = None) -> str:
    """«МСК» or «UTC+5»: the offset at the moment shown, not today's (summer time)."""
    return zone_label(tz, ts)


def stage_status_line(stage: StageData, tz: tzinfo, now: float | None = None) -> str:
    now = time.time() if now is None else now
    if stage.status == OPEN:
        if stage.lock_at:
            return (f"🟢 Приём пиков до <b>{fmt_dt(stage.lock_at, tz)}</b>, "
                    f"осталось {fmt_left(stage.lock_at - now)}")
        return "🟢 Приём пиков открыт"
    if stage.status == LIVE:
        if not stage.matches and not any(m.live for m in stage.upcoming):
            return "🔒 Приём закрыт · Статус уточняется"
        if stage.kind == "playoffs":
            return f"🔴 Плей-офф идёт · сыграно {stage.po.get('played', 0)}/7"
        return f"🔴 Стадия идёт · сыграно {len(stage.matches)}/{SWISS_TOTAL_MATCHES}"
    if stage.status == FINISHED:
        if stage.kind == "playoffs" and stage.po.get("final"):
            return f"🏁 Завершён · чемпион — <b>{esc(stage.po['final'])}</b>"
        return "🏁 Стадия завершена"
    return f"⏳ {esc(stage.note or 'Стадия ещё не началась')}"


def swiss_fact_line(stage: StageData) -> str:
    lines = [
        f"{CAT_EMOJI[CAT_30]} 3-0: " + (", ".join(esc(t) for t in stage.with_record(3, 0)) or "—"),
        "✅ 3-1/3-2: " + (", ".join(esc(t) for t in stage.advanced() if stage.record(t)[1] > 0) or "—"),
        f"{CAT_EMOJI[CAT_03]} 0-3: " + (", ".join(esc(t) for t in stage.with_record(0, 3)) or "—"),
    ]
    return "<b>Итог стадии:</b>\n" + "\n".join(lines)


def join_limited(header: str, blocks: list[str], footer: str = "", limit: int = MAX_LEN,
                 sep: str = "\n\n") -> str:
    """Склеивает блоки в одно сообщение, отбрасывая лишнее."""
    text = header
    used = 0
    for block in blocks:
        candidate = text + sep + block
        if len(candidate) + len(footer) + 40 > limit:
            break
        text = candidate
        used += 1
    rest = len(blocks) - used
    if rest > 0:
        text += f"{sep}…и ещё {rest}"
    if footer:
        text += sep + footer
    return text


def split_messages(header: str, blocks: list[str], footer: str = "", limit: int = MAX_LEN,
                   sep: str = "\n\n") -> list[str]:
    """Разбивает длинный текст на несколько сообщений по границам блоков."""
    messages: list[str] = []
    current = header
    for block in blocks:
        if len(current) + len(sep) + len(block) > limit:
            messages.append(current)
            current = block[:limit]
        else:
            current = current + sep + block if current else block
    if footer:
        if len(current) + len(sep) + len(footer) > limit:
            messages.append(current)
            current = footer
        else:
            current += sep + footer
    if current:
        messages.append(current)
    return messages


# ------------------------------------------------------------- pick blocks
def swiss_pick_lines(picks: dict[str, list[str]], ev: dict[str, Any] | None, icons=None) -> list[str]:
    lines = []
    for cat in SWISS_CATS:
        teams = picks.get(cat, [])
        if ev:
            parts = [f"{MARK[ev['items'].get(t, PENDING)]}{format_team(t,icons) if icons else esc(t)}" for t in teams]
        else:
            parts = [format_team(t,icons) if icons else esc(t) for t in teams]
        lines.append(f"{CAT_EMOJI[cat]} {CAT_TITLES[cat]}: " + ", ".join(parts))
    return lines


def playoff_pick_lines(picks: dict[str, Any], ev: dict[str, Any] | None, icons=None) -> list[str]:
    def fmt(team: str, status: str | None) -> str:
        label = format_team(team,icons) if icons else esc(team)
        return f"{MARK[status]}{label}" if status else label

    qf = [fmt(t, ev["qf"][i] if ev else None) for i, t in enumerate(picks.get("qf", []))]
    sf = [fmt(t, ev["sf"][i] if ev else None) for i, t in enumerate(picks.get("sf", []))]
    champ = fmt(picks.get("final", "?"), ev["final"] if ev else None)
    return [f"ЧФ: {', '.join(qf)}", f"ПФ: {', '.join(sf)}", f"🏆 Чемпион: {champ}"]


def score_suffix(stage: StageData, ev: dict[str, Any] | None) -> str:
    if not ev:
        return ""
    if stage.kind == "playoffs":
        s = ev["score"]
        return f" — ЧФ {s['qf']}/4 · ПФ {s['sf']}/2 · финал {s['final']}/1"
    mark = " ✅ зачёт" if ev["passed"] else (" ❌ без зачёта" if ev["failed"] else "")
    return f" — {ev['correct']}/10{mark}"


def user_pick_block(stage: StageData, name: str, picks: dict[str, Any], ev: dict[str, Any] | None) -> str:
    head = f"👤 <b>{esc(name)}</b>{score_suffix(stage, ev)}"
    lines = playoff_pick_lines(picks, ev) if stage.kind == "playoffs" else swiss_pick_lines(picks, ev)
    return "\n".join([head] + lines)


# ------------------------------------------------------------- group views
def stage_header(snapshot: MajorSnapshot, stage: StageData, tz: tzinfo, now: float | None = None,
                 title: str = "🎯 Pick'em") -> str:
    return (f"{title} · <b>{esc(stage.title)}</b>\n{esc(snapshot.name)}\n"
            f"{stage_status_line(stage, tz, now)}")


def _sorted_users(stage: StageData, picks_by_uid: dict[int, dict], users: dict[int, dict],
                  threshold: int) -> list[tuple[int, dict, dict | None]]:
    rows = []
    for uid, picks in picks_by_uid.items():
        ev = evaluate(stage, picks, threshold)
        rows.append((uid, picks, ev))
    if stage.status in (LIVE, FINISHED):
        rows.sort(key=lambda r: (-(r[2] or {}).get("correct", 0), user_name(users.get(r[0]), r[0]).lower()))
    else:
        rows.sort(key=lambda r: user_name(users.get(r[0]), r[0]).lower())
    return rows


def group_users_blocks(snapshot: MajorSnapshot, stage: StageData, picks_by_uid: dict[int, dict],
                       users: dict[int, dict], tz: tzinfo, threshold: int, show_picks: bool,
                       now: float | None = None) -> tuple[str, list[str], str]:
    header = stage_header(snapshot, stage, tz, now)
    if stage.kind == "swiss" and stage.status == FINISHED:
        header += "\n\n" + swiss_fact_line(stage)
    if stage.status == UPCOMING:
        return header, [], "Пики на эту стадию ещё не принимаются."
    if not picks_by_uid:
        hint = "Жмите «Открыть Pick'em» 👇" if stage.status == OPEN else ""
        return header, [], ("Из этого чата пиков пока нет. " + hint).strip()
    rows = _sorted_users(stage, picks_by_uid, users, threshold)
    if stage.status == OPEN and not show_picks:
        names = ", ".join(esc(user_name(users.get(uid), uid)) for uid, _, _ in rows)
        return header, [f"✅ Пики сделали: {names}"], "Чужие пики откроются, когда стадия стартует."
    blocks = []
    for i, (uid, picks, ev) in enumerate(rows):
        block = user_pick_block(stage, user_name(users.get(uid), uid), picks, ev)
        if stage.status == FINISHED and i < 3 and ev:
            block = MEDALS[i] + block[1:] if block.startswith("👤") else block
        blocks.append(block)
    footer = f"Пики сделали: {len(rows)}"
    return header, blocks, footer


def group_users_text(*args: Any, **kwargs: Any) -> str:
    header, blocks, footer = group_users_blocks(*args, **kwargs)
    return join_limited(header, blocks, footer)


def group_teams_text(snapshot: MajorSnapshot, stage: StageData, picks_by_uid: dict[int, dict],
                     users: dict[int, dict], tz: tzinfo, show_picks: bool, now: float | None = None) -> str:
    header = stage_header(snapshot, stage, tz, now, title="🛡 Кто кого выбрал")
    if stage.status == UPCOMING:
        return header + "\n\nПики на эту стадию ещё не принимаются."
    if not picks_by_uid:
        return header + "\n\nИз этого чата пиков пока нет."
    if stage.status == OPEN and not show_picks:
        return header + "\n\nЧужие пики откроются, когда стадия стартует."
    pop = popularity(stage, picks_by_uid)
    show_record = stage.status in (LIVE, FINISHED)
    if stage.kind == "playoffs":
        cats = PO_CATS
        icons = {"qf": "▫️", "sf": "🔸", "final": "🏆"}
    else:
        cats = tuple((c, CAT_TITLES[c]) for c in SWISS_CATS)
        icons = CAT_EMOJI

    def weight(team: str) -> tuple:
        rec = stage.record(team)
        total = sum(len(v) for v in pop.get(team, {}).values())
        if show_record:
            return (-rec[0], rec[1], -total, team.lower())
        return (-total, team.lower())

    blocks = []
    nobody = []
    for team in sorted(pop, key=weight):
        by_cat = pop.get(team) or {}
        if not by_cat:
            nobody.append(esc(team))
            continue
        title = f"<b>{esc(team)}</b>"
        if show_record:
            w, l = stage.record(team)
            title += f" ({w}-{l})"
        lines = [title]
        for cat, label in cats:
            uids = by_cat.get(cat)
            if uids:
                names = ", ".join(esc(user_name(users.get(u), u)) for u in uids)
                lines.append(f"  {icons[cat]} {label}: {names}")
        blocks.append("\n".join(lines))
    footer = ("Никто не выбрал: " + ", ".join(nobody)) if nobody else ""
    return join_limited(header, blocks, footer, sep="\n")


def leaderboard_blocks(snapshot: MajorSnapshot, rows: list[dict[str, Any]],
                       users: dict[int, dict]) -> tuple[str, list[str], str]:
    header = f"🏆 <b>Таблица Pick'em</b>\n{esc(snapshot.name)}"
    if not rows:
        return header, [], "Пока никто из чата не делал пиков."
    blocks = []
    for i, row in enumerate(rows):
        uid = row["user_id"]
        place = MEDALS[i] if i < 3 else f"{i + 1}."
        parts = []
        for key in STAGE_KEYS:
            st = row["stages"].get(key)
            if st is None:
                parts.append(f"{STAGE_SHORT[key]} —")
            elif st.get("correct") is None:
                parts.append(f"{STAGE_SHORT[key]} ✓")
            else:
                parts.append(f"{STAGE_SHORT[key]} {st['correct']}")
        pts = row["points"]
        blocks.append(
            f"{place} <b>{esc(user_name(users.get(uid), uid))}</b> — {pts} {plural(pts, ('очко', 'очка', 'очков'))}"
            f" · зачётов {row['passes']}/6\n      " + " · ".join(parts)
        )
    footer = ("Очко — за каждый угаданный пик. Зачёт — 5+ верных на стадии "
              "или выполненное испытание плей-офф (ЧФ 2+, ПФ 1+, финал).")
    return header, blocks, footer


def leaderboard_text(snapshot: MajorSnapshot, rows: list[dict[str, Any]], users: dict[int, dict]) -> str:
    header, blocks, footer = leaderboard_blocks(snapshot, rows, users)
    return join_limited(header, blocks, footer, sep="\n")


# ----------------------------------------------------------- private views
def rules_text(snapshot: MajorSnapshot, threshold: int) -> str:
    return (
        f"📖 <b>Правила Pick'em</b> · {esc(snapshot.name)}\n\n"
        "<b>Stage 1, 2, 3</b> — швейцарка из 16 команд (3 победы — проход, 3 поражения — вылет). "
        "Выберите:\n"
        "🔥 2 команды, которые пройдут <b>3-0</b>\n"
        "✅ 6 команд, которые пройдут с <b>3-1 или 3-2</b>\n"
        "💀 2 команды, которые вылетят <b>0-3</b>\n"
        "Категории не пересекаются: команда из «3-0», вышедшая с 3-1, не засчитывается. "
        f"Зачёт стадии — <b>{threshold}+ верных из 10</b>.\n\n"
        "<b>Плей-офф</b> — заполните сетку целиком: победители 4 четвертьфиналов, "
        "2 финалиста и чемпион. Испытания: 2+ верных ЧФ, 1+ верный ПФ, угаданный чемпион.\n\n"
        "Пики можно менять до первого матча стадии. Данные о матчах — с HLTV.org."
    )


def welcome_text(snapshot: MajorSnapshot, user_picks: dict[str, Any], tz: tzinfo, has_webapp: bool,
                 now: float | None = None) -> str:
    key = snapshot.current_stage_key()
    stage = snapshot.stages[key]
    lines = [f"🎯 <b>Pick'em · {esc(snapshot.name)}</b>", ""]
    lines.append(f"Сейчас: <b>{esc(stage.title)}</b>")
    lines.append(stage_status_line(stage, tz, now))
    if stage.status == OPEN:
        lines.append("Ваш пик: ✅ сделан, можно изменить" if user_picks.get(key) else "Ваш пик: ещё не сделан")
    lines += ["", "🎯 Открыть Pick'em — прогнозы и результаты." if has_webapp
              else "Выберите «Пик в чате», чтобы сделать прогноз."]
    return "\n".join(lines)


def my_picks_text(snapshot: MajorSnapshot, user_picks: dict[str, Any], tz: tzinfo, threshold: int,
                  now: float | None = None, registry=None, ontime: dict[str, Any] | None = None) -> str:
    """Release v1.0 (BUG-63): ``ontime`` = for each stage edited after the official deadline, the
    version saved before it (None: none), as Database.get_ontime_versions returns it. Such a stage
    is scored by that version, like the rating; the late version follows with the mark «поздний,
    не в зачёт». Before, the late version was scored as if it counted."""
    ontime = ontime or {}
    blocks = [f"📋 <b>Ваши пики</b> · {esc(snapshot.name)}"]
    for key in STAGE_KEYS:
        stage = snapshot.stages[key]
        picks = user_picks.get(key)
        head = f"<b>{esc(stage.title)}</b> — {STATUS_SHORT.get(stage.status, stage.status)}"
        if not picks:
            if stage.status == OPEN:
                tail = f"пик не сделан (до {fmt_dt(stage.lock_at, tz)})" if stage.lock_at else "пик не сделан"
            else:
                tail = "пика нет"
            blocks.append(f"{head}\n{tail}")
            continue
        from .team_icons import stage_icons
        icons=stage_icons(stage,registry or {})
        def pick_lines(version):
            ev = evaluate(stage, version, threshold)
            return ev, (playoff_pick_lines(version, ev, icons) if stage.kind == "playoffs" else swiss_pick_lines(version, ev, icons))
        late = key in ontime
        counted = ontime[key] if late else picks
        lines: list[str] = []
        if counted:
            ev, lines = pick_lines(counted)
            head += score_suffix(stage, ev)
        if late:
            lines = lines + ["🕓 Поздний прогноз, не в зачёт:"] + pick_lines(picks)[1]
        blocks.append("\n".join([head] + lines))
    return "\n\n".join(blocks)


def picks_saved_text(snapshot: MajorSnapshot, stage: StageData, picks: dict[str, Any], tz: tzinfo,icons=None) -> str:
    lines = playoff_pick_lines(picks, None,icons) if stage.kind == "playoffs" else swiss_pick_lines(picks, None,icons)
    tail = f"\n\nИзменить можно до {fmt_dt(stage.lock_at, tz)}." if stage.lock_at else ""
    return f"💾 <b>Pick'em на {esc(stage.title)} сохранён!</b>\n\n" + "\n".join(lines) + tail


# ----------------------------------------------------------- announcements
def group_welcome_text(snapshot: MajorSnapshot, in_group_app: bool = False) -> str:
    how = ("🎯 Жмите «Открыть Pick'em» — приложение откроется прямо здесь, в беседе."
           if in_group_app else
           "🎯 Жмите «Открыть Pick'em» — откроется чат со мной, там выберете команды.")
    return (
        f"👋 Привет! Я веду Pick'em на <b>{esc(snapshot.name)}</b>.\n\n"
        f"{how}\n"
        "/pickem — открыть приложение с прогнозами и рейтингом.\n\n"
        "Когда стадия стартует, покажу все пики, а после — кто что угадал.\n"
        "🧹 Чтобы не засорять беседу, оставляю на виду только последний ответ. "
        "Дайте мне право «Удаление сообщений» — буду убирать и команды."
    )


# ------------------------------------------------------------------ steam
def steam_intro_text(snapshot: MajorSnapshot, help_url: str) -> str:
    return (
        "🎮 <b>Синхронизация с Pick'em в CS2</b>\n\n"
        "Пики из бота будут появляться в игре, а пики из игры — в боте.\n\n"
        f"1. Откройте <a href=\"{help_url}\">страницу поддержки Steam</a> (войдите в свой аккаунт).\n"
        f"2. Найдите раздел «Управление прогнозами на {esc(snapshot.name)}» и нажмите «Создать код» "
        "(вид кода: <code>XXXX-XXXXX-XXXX</code>).\n"
        "3. Откройте свой профиль в Steam и скопируйте ссылку на него "
        "(вид: steamcommunity.com/id/… или steamcommunity.com/profiles/…).\n"
        "4. Пришлите мне одним сообщением ссылку на профиль и код:\n"
        "<code>/steam https://steamcommunity.com/id/ваш_ник ABCD-EFGHI-JKLM</code>\n\n"
        "Код даёт доступ только к прогнозам этого мажора — не к аккаунту и не к инвентарю. "
        "Создадите новый код — старый перестанет работать.\n\n"
        "⚠️ Valve закрывает прогнозы на стадию, когда начинается её первый матч: после этого "
        "менять пики нельзя ни в игре, ни здесь. Пики прошлых стадий из игры бот подтянет."
    )


def steam_status_text(snapshot: MajorSnapshot, state: dict[str, Any], tz: tzinfo) -> str:
    # Release v1.0 hotfix (Xel 2026-12-08): the account is named with a link to its profile, never by its SteamID.
    from .steam import profile_url
    who, url = esc(state.get("persona") or "профиль"), profile_url(state.get("steamid"))
    lines = ["🎮 <b>Steam привязан</b>: " + (f'<a href="{url}">{who}</a>' if url else who),
             # 1.5.1 (Xel 2026-12-09): on = the bot syncs by itself every 30 minutes; off = only the buttons.
             "Автосинхронизация: " + ("раз в 30 минут" if state.get("autosync") else "выключена, только по кнопкам")]
    if state.get("event"):
        lines.append(f"Pick'em в игре: {esc(state['event'])}")
    report = state.get("report") or {}
    stages = report.get("stages") or {}
    if stages:
        lines.append("")
        for key in STAGE_KEYS:
            item = stages.get(key)
            if item:
                lines.append(f"<b>{esc(snapshot.stages[key].title)}</b>: {esc(item.get('text'))}")
                job=(state.get("jobs") or {}).get(key,{})
                if job.get("status")=="retry_wait":
                    lines.append(f"  Повтор: {fmt_dt(job['next_attempt_at'],tz)}")
                imported=(state.get("imports") or {}).get(key)
                if imported:
                    lines.append(f"  Импорт Steam: {fmt_dt(imported['time'],tz)}")
                    if imported["mismatches"]: lines.append("  Не сопоставлены: "+esc(", ".join(imported["mismatches"])))
    if report.get("time"):
        lines.append(f"\nПроверено: {fmt_dt(report['time'], tz)}")
    return "\n".join(lines)


def announce_open_text(snapshot: MajorSnapshot, stage: StageData, tz: tzinfo, now: float | None = None) -> str:
    now = time.time() if now is None else now
    deadline = ""
    if stage.lock_at:
        deadline = (f"\nДедлайн: <b>{fmt_dt(stage.lock_at, tz)}</b>, "
                    f"через {fmt_left(stage.lock_at - now)}.")
    what = ("Заполните сетку: 4 ЧФ, 2 полуфинала, чемпион." if stage.kind == "playoffs"
            else "Выберите 2 команды на 3-0, 6 на проход и 2 на 0-3.")
    return f"🟢 <b>Открыт приём пиков: {esc(stage.title)}</b>\n{esc(snapshot.name)}{deadline}\n\n{what}"


def announce_remind_text(stage: StageData, done: int, tz: tzinfo, now: float | None = None) -> str:
    now = time.time() if now is None else now
    left = fmt_left((stage.lock_at or now) - now)
    return (f"⏰ <b>До закрытия пиков на {esc(stage.title)} — {left}!</b>\n"
            f"Из чата уже сделали: {done}. Успевайте 👇")


def announce_pick_text(name: str, stage: StageData, done: int) -> str:
    return f"✅ <b>{esc(name)}</b> сделал(а) Pick'em на {esc(stage.title)} · в чате уже {done}"


def champion_text(snapshot: MajorSnapshot, stage: StageData) -> str:
    champ = stage.po.get("final")
    return f"🏆 <b>{esc(champ)} — чемпион {esc(snapshot.name)}!</b>"
