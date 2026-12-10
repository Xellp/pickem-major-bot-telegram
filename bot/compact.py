"""Bounded, HTML-safe presentation of public snapshot data (no I/O)."""
from __future__ import annotations

import html
import unicodedata
from datetime import datetime, timedelta

MONTHS = ("янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")
STALE = "⚠️ Данные могут быть устаревшими"


def short(value, limit=40):
    # Preserve joined emoji/combining sequences; filter bidi/control/surrogate input.
    value = " ".join("".join(c if unicodedata.category(c)[0] != "C" or c == "\u200d" else " "
                             for c in str(value or "")).split())
    if len(value) <= limit:
        return value
    end = max(0, limit - 1)
    while end and (unicodedata.category(value[end])[0] == "M" or value[end] == "\u200d"
                   or value[end-1] == "\u200d" or 0x1F3FB <= ord(value[end]) <= 0x1F3FF
                   or (0x1F1E6 <= ord(value[end]) <= 0x1F1FF and 0x1F1E6 <= ord(value[end-1]) <= 0x1F1FF)):
        end -= 1
    return value[:end] + "…"


def esc(value, limit=40):
    return html.escape(short(value, limit))


# Moscow time is written the way players in the CIS read it: «18:00 МСК» (1.4.0 fix 1).
MOSCOW_ZONES = ("Europe/Moscow", "W-SU")


def zone_label(tz, ts=None):
    """How a time in the server zone (TIMEZONE) is signed in bot messages and cards:
    «МСК» for Moscow time, otherwise the UTC offset at that moment («UTC+5», «UTC-4»)."""
    if getattr(tz, "key", None) in MOSCOW_ZONES:
        return "МСК"
    d = datetime.fromtimestamp(ts, tz) if ts else datetime.now(tz)
    offset = int((d.utcoffset() or timedelta(0)).total_seconds() // 60)
    h, m = divmod(abs(offset), 60)
    return f"UTC{'+' if offset >= 0 else '-'}{h}" + (f":{m:02}" if m else "")


def date_parts(ts, tz):
    if not ts:
        return None
    try:
        d = datetime.fromtimestamp(ts, tz)
        return f"{d.day} {MONTHS[d.month-1]}", d.strftime("%H:%M"), zone_label(tz, ts)
    except (ValueError, OverflowError, OSError, TypeError, AttributeError):
        return None


def deadline(ts, tz):
    p = date_parts(ts, tz)
    return f"{p[0]}, {p[1]} {p[2]}" if p else "неизвестно"


# 1.4.0 fix 8: the public inline cards write days in words («1 декабря · МСК»).
DAYS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
        "сентября", "октября", "ноября", "декабря")


def day_label(ts, tz):
    """A day of matches in the server zone, «1 декабря · МСК», or None."""
    if not ts:
        return None
    try:
        d = datetime.fromtimestamp(ts, tz)
        return f"{d.day} {DAYS[d.month-1]} · {zone_label(tz, ts)}"
    except (ValueError, OverflowError, OSError, TypeError, AttributeError):
        return None


def clock(ts, tz):
    """«16:30» in the server zone, or None."""
    p = date_parts(ts, tz)
    return p[1] if p else None


def data_line(ts, tz, stale, now=None):
    """The data time under a public card: «Данные на 1 дек, 17:20 МСК», or, for stale data,
    «⚠️ Данные могли устареть: последнее обновление в 15:02 МСК» (1.4.0 fix 8). The picture
    never carries it, so a refresh does not make a new picture."""
    p = date_parts(ts, tz)
    if not stale:
        return f"Данные на {p[0]}, {p[1]} {p[2]}" if p else ""
    if not p:
        return "⚠️ Данные могли устареть"
    today = date_parts(now, tz) if now else None
    when = f"в {p[1]} {p[2]}" if today and today[0] == p[0] else f"{p[0]}, {p[1]} {p[2]}"
    return "⚠️ Данные могли устареть: последнее обновление " + when


def score_parts(score):
    """(s1, s2) from a team1-oriented score «2:1», else None."""
    import re
    m = re.fullmatch(r"\s*(\d{1,3})\s*[:\-–]\s*(\d{1,3})\s*", str(score or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def block(header, lines=()):
    return "<b>" + html.escape(header) + "</b>" + ("\n\n" + "\n".join(html.escape(x) for x in lines) if lines else "")


def public_matches(stage, now, stale=False):
    """One confirmed winner per match ID; LIVE needs explicit evidence and freshness."""
    if not stage:
        return [], [], []
    results = {}
    for m in stage.matches:
        if m.team1 and m.team2 and m.winner in (m.team1, m.team2):
            results[m.id] = m
    live, upcoming = {}, {}
    for m in stage.upcoming:
        if m.id in results or m.finished or not m.team1 or not m.team2:
            continue
        if m.confirmed_live and not stale:
            live[m.id] = m
            upcoming.pop(m.id, None)
        elif m.id not in live and not m.confirmed_live and m.time and m.time > now:
            upcoming[m.id] = m
    return (list(live.values()), sorted(upcoming.values(), key=lambda m: (m.time, m.id)),
            list(results.values()))


def match_rows(stage, now, stale, tz, kind, limit=4, icons=None):
    # When icons are provided, return safe HTML instead of plain text.
    from .team_icons import format_team
    def team(name, limit):
        value=short(name,limit)
        return format_team(value,{value:icons[name]} if name in icons else {}) if icons is not None else value
    def value(name,limit):
        return esc(name,limit) if icons is not None else short(name,limit)
    live, upcoming, results = public_matches(stage, now, stale)
    if kind == "results":
        # 1.4.0 fix 2: the latest results, newest first, as in the Mini App.
        return [f"✅ {team(m.team1, 17)} — {team(m.team2, 17)}" +
                (f" · {value(m.score, 12)}" if m.score else "") +
                f" · победитель {team(m.winner, 17)}" for m in reversed(results[-min(limit, 3):])]
    lines = []
    chosen_live = live[:limit]
    if chosen_live:
        lines.append("🔴 LIVE")
        lines.extend(f"{team(m.team1, 26)} — {team(m.team2, 26)}" for m in chosen_live)
    if kind == "live":
        return lines
    group = None
    for m in upcoming[:limit-len(chosen_live)]:
        p = date_parts(m.time, tz)
        if not p:
            continue
        if (p[0], p[2]) != group:
            group = (p[0], p[2])
            lines.append(f"{p[0]} · {p[2]}")
        lines.append(f"{p[1]} · {team(m.team1, 24)} — {team(m.team2, 24)}")
    return lines


def event(stage, kind, tz, *, count=None, passed=None, warning=False, stale=False, team_icons=None, major=None):
    titles = {"open": "прогнозы открыты!", "remind": "скоро закрытие прогнозов",
              "lock": "Приём закрыт", "finish": "Итоги стадии"}
    icons = {"open": "🟢", "remind": "⏰", "lock": "🔒", "finish": "🏆"}
    lines = []
    if kind in ("open", "remind"):
        if major:
            lines.append(short(major, 60))
        lines.append("📅 Дедлайн: " + deadline(stage.lock_at, tz))
        if kind=="remind": lines.append("Не забудь сохранить свой Pick’em.")
    if count is not None:
        lines.append(f"Прогнозов: {count}" + (f" · Зачёт: {passed}" if passed is not None else ""))
    if kind == "finish" and passed is None:
        lines.append("Итоги уточняются")
    if kind == "finish" and stage.kind == "playoffs" and stage.po.get("final") and not stale:
        lines.append("Чемпион: " + short(stage.po["final"], 45))
    if warning:
        lines.append("⚠️ Часть данных Steam не проверена")
    if stale:
        lines.append(STALE)
    header=f"{icons[kind]} {short(stage.title, 52)} · {titles[kind]}"
    if kind=="remind" and stage.lock_at:
        import math, time
        minutes=max(0,math.ceil((stage.lock_at-time.time())/60))
        if minutes>0:
            header=f"⏰ До закрытия прогнозов — {minutes} мин!"
            lines.insert(0,short(stage.title,52))
    out=block(header, lines)
    if team_icons and kind=="finish" and stage.kind=="playoffs" and stage.po.get("final") and not stale:
        from .team_icons import format_team
        champion=stage.po["final"]; label=short(champion,45)
        if champion in team_icons:
            out=out.replace("Чемпион: "+html.escape(label),"Чемпион: "+format_team(label,{label:team_icons[champion]}),1)
    return out
