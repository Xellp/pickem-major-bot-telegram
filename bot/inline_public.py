"""Public, read-only Inline Mode. No database, Steam or HLTV I/O on the answer path.

Since 1.3.1 fix 5 the invite and group cards can be answered as a picture whose
Telegram file ID is already in memory (see public_media); pictures are prepared
by a background task, never while answering."""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from aiogram.exceptions import TelegramRetryAfter, TelegramBadRequest
from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup,
                           InlineQueryResultArticle, InlineQueryResultCachedPhoto,
                           InlineQueryResultsButton, InputTextMessageContent, WebAppInfo)

import html
from urllib.parse import urljoin

from .compact import STALE, block, data_line, date_parts, day_label, clock, short

USERNAME = re.compile(r"[A-Za-z0-9_]{1,32}")
SHORT_NAME = re.compile(r"[A-Za-z0-9_]{1,64}")
# 1.4.0 fix 11: the invite once (it was here twice, as «open» and «share», with the same title since fix 8).
MENU = ("share", "stage", "matches", "results", "rules")
ALIASES = {
    "group_connect": ("group_connect", "подключить беседу"),
    "invite": ("invite", "пригласить"),
    "menu": ("", "menu", "меню", "pickem", "pick'em", "пики"),
    "open": ("open", "открыть"),
    "stage": ("stage", "стадия"),
    "matches": ("matches", "матчи"),
    "live": ("live", "лайв", "live matches"),
    "results": ("results", "результаты"),
    "rules": ("rules", "правила", "help", "помощь"),
    "share": ("share", "поделиться", "приглашение"),
    "share_stage": ("share stage", "поделиться стадией"),
    "share_matches": ("share matches", "поделиться матчами"),
    "share_live": ("share live", "поделиться лайв"),
    "share_results": ("share results", "поделиться результатами"),
    "share_rules": ("share rules", "поделиться правилами"),
    "steam": ("steam", "стим"),
    "mine": ("mine", "my picks", "мои пики", "mypicks"),
}
LOOKUP = {alias: kind for kind, aliases in ALIASES.items() for alias in aliases}


def normalize_query(query: str) -> str:
    # No normalization of arbitrarily long strings, and never retain unknown text.
    if not isinstance(query, str) or len(query) > 256:
        return "menu"
    text = unicodedata.normalize("NFKC", query).strip().casefold().replace("’", "'").replace("‘", "'")
    return LOOKUP.get(text, "menu")


def valid_https(url: str | None) -> bool:
    if not url or len(url) > 2048 or any(c.isspace() or ord(c) < 32 for c in url) or "\\" in url:
        return False
    try:
        p = urlsplit(url)
        return bool(p.scheme == "https" and p.hostname and not p.username and not p.password
                    and p.username is None and not p.fragment and (p.port is None or 0 < p.port <= 65535)
                    and re.fullmatch(r"[A-Za-z0-9.-]+", p.hostname)
                    and "." in p.hostname and not p.hostname.endswith(".localhost"))
    except ValueError:
        return False


def app_url(url: str | None, **params) -> str | None:
    """Preserve path and existing query; never append a second '?'."""
    if not valid_https(url):
        return None
    p = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k not in params]
    query.extend(params.items())
    return urlunsplit((p.scheme, p.netloc, p.path or "/", urlencode(query), ""))


def capability(ctx) -> tuple[bool, str]:
    mode = getattr(ctx.settings, "inline_mode", "auto")
    if mode == "off":
        return False, "off"
    if mode not in ("auto", "on"):
        return False, "invalid_mode"
    if getattr(ctx, "supports_inline_queries", None) is not True:
        return False, "botfather"
    if not valid_https(ctx.webapp_url):
        return False, "https"
    if not USERNAME.fullmatch(ctx.bot_username or ""):
        return False, "username"
    return True, "enabled"


VIEWS = {"main", "stage", "matches", "live", "upcoming", "results", "rules", "steam"}
# 1.4.0 fix 8: the emoji of the card headers (🎯 📅 🔴 🏁 📖); ⚔️ dropped, no weapons in the bot's identity.
READ_TITLES = {"main": "🎯 Открыть Pick’em", "stage": "🎯 Текущая стадия",
               "matches": "📅 Посмотреть матчи", "live": "🔴 Матчи LIVE",
               "upcoming": "📅 Предстоящие матчи", "results": "🏁 Посмотреть результаты", "rules": "📖 Правила Pick’em",
               "steam": "🎮 Steam"}


def query_view(kind):
    kind = kind.removeprefix("share_")
    return kind if kind in VIEWS else "main"


def public_link(ctx, view=None) -> str | None:
    if not USERNAME.fullmatch(ctx.bot_username or ""):
        return None
    base = f"https://t.me/{ctx.bot_username}"
    short_name = ctx.settings.miniapp_short_name
    view = view if view in VIEWS else "main"
    payload = "share" if view == "main" else "inline_" + view
    if ctx.stable_url and valid_https(ctx.webapp_url):
        if short_name and SHORT_NAME.fullmatch(short_name):
            return f"{base}/{short_name}?{urlencode({'startapp': payload})}"
        if ctx.has_main_web_app:
            return f"{base}?{urlencode({'startapp': payload})}"
    return f"{base}?{urlencode({'start': 'inline' if view == 'main' else payload})}"


def group_connect_link(ctx):
    if not USERNAME.fullmatch(ctx.bot_username or "") or not ctx.stable_url or not valid_https(ctx.webapp_url):
        return None
    base = f"https://t.me/{ctx.bot_username}"
    short_name = ctx.settings.miniapp_short_name
    if short_name and SHORT_NAME.fullmatch(short_name):
        base += "/" + short_name
    elif not ctx.has_main_web_app:
        return None
    return base + "?startapp=group_connect"


GROUP_HELP_TEXT = ("👥 <b>Как подключить беседу к Pick'em</b>\n\n"
                   "1. Откройте нужную групповую беседу.\n"
                   "2. Введите <code>@{bot} group_connect</code> и выберите карточку «Pick’em для беседы».\n"
                   "3. Нажмите «Подключить беседу» в отправленной карточке <b>внутри этой беседы</b>.\n"
                   "4. Проверьте название, отметьте согласие и подтвердите.\n\n"
                   "Если на iPhone приложение пишет, что карточка открыта как личный чат, подключите беседу "
                   "один раз через Telegram Desktop или web.telegram.org. После этого она будет видна "
                   "в «Мои беседы» на всех устройствах.\n\n"
                   "Кнопка над результатами inline открывает только окно запуска, без данных беседы. "
                   "Бот ничего не публикует сам.")


def launch_button(ctx, enabled: bool, kind="menu") -> InlineQueryResultsButton:
    if kind == "group_connect":
        # v1.3.1 INL-QUERY-04: InlineQueryResultsButton.web_app opens the personal
        # Mini App WITHOUT signed group context. For an explicit group_connect
        # query, the top action is a clearly labelled private help instead.
        return InlineQueryResultsButton(text="Как подключить беседу", start_parameter="group_help")
    view = query_view(kind)
    url = app_url(ctx.webapp_url, v=ctx.started_at, view=view) if enabled else None
    if url:
        return InlineQueryResultsButton(text=READ_TITLES[view], web_app=WebAppInfo(url=url))
    return InlineQueryResultsButton(text="Открыть бота в личке",
                                    start_parameter="inline" if view == "main" else "inline_" + view)


@dataclass(frozen=True)
class Card:
    kind: str
    title: str
    description: str
    body: str
    available: bool = True
    button: str = ""      # 1.4.0 fix 8: the label of the card's Mini App button
    thumb: str = ""       # 1.4.0 fix 8: menu icon, webapp/inline-<thumb>.jpg


# 1.4.0 fix 8 «Chat Cards»: menu icons of the inline results (served from /static/).
# Fix 11: the invite and the group card get one too (the Mini App's «invite» and «users» icons);
# without one Telegram draws the first letter of the title («П»).
THUMBS = ("stage", "matches", "live", "results", "rules", "invite", "group")
THUMB_VERSION = "1"


def thumbnail(ctx, card):
    if not card.thumb or ctx is None or not valid_https(getattr(ctx, "webapp_url", None)):
        return None
    url = urljoin(ctx.webapp_url, f"static/inline-{card.thumb}.jpg") + "?v=" + THUMB_VERSION
    return url if valid_https(url) else None


def _plural_matches(n):
    from .card_renderer import plural
    return plural(n, "матча", "матчей", "матчей")


def public_cards(snap, tz, *, now: float, stale: bool, threshold: int = 5, icons=None, source=None, source_time=None) -> tuple[Card, ...]:
    """The text of every public card (1.4.0 fix 8 wording, the fallback of the pictures).
    Same facts as the pictures (public_media.facts); times in the server zone."""
    from .public_media import LAST, bracket, facts, name, stakes, winner_line
    from .team_icons import format_team
    st = snap.stages.get(snap.current_stage_key())
    f = facts(snap, st, tz, now, stale, threshold)
    icons = icons or {}
    esc = html.escape

    def team(value):
        label = name(value)
        return format_team(label, {label: icons[value]}) if value in icons else esc(label)

    def pair(m):
        return f"{team(m.team1)} — {team(m.team2)}"

    def days(matches, limit):
        out, group = [], None
        for m in matches[:limit]:
            label, at = day_label(m.time, tz), clock(m.time, tz)
            if not label or not at:
                continue
            if label != group:
                group = label
                out += ["", f"<b>{esc(label)}</b>"]
            out.append(f"{esc(at)} · {pair(m)}")
        return out

    line = data_line(source_time, tz, stale, now)
    tail = ("\n\n" + (esc(line) if stale else f"<i>{esc(line)}</i>")) if line else ""
    stage = esc(f["stage"] or "Текущая стадия")
    played = f"Сыграно {f['played']} из {f['total']} {_plural_matches(f['total'])}"
    major = esc(f["major"])

    # Stage
    # The data time belongs to match data; the stale warning goes on every stage text.
    warn = tail if stale else ""
    stage_button, stage_tail = "Открыть Pick’em", tail
    if st is None:
        stage_body = "🎯 <b>Текущая стадия</b>\nСтадия ещё не известна: состав и дедлайн появятся в Pick’em."
        stage_desc, stage_tail = "Стадия ещё не известна", warn
    elif f["state"] == "open":
        lock = esc(f["lock"]) if f["lock"] else ""
        if st.kind == "playoffs":
            lines = ["Выберите победителей:", "4 четвертьфинала, 2 полуфинала и финал",
                     "Три зачёта: не менее 2 верных из 4 четвертьфиналов, не менее 1 верного из 2 полуфиналов "
                     "и верно предсказанный чемпион."]
        else:
            lines = ["Выберите 10 команд:", "2 пройдут 3–0", "6 пройдут с 3–1 или 3–2", "2 вылетят 0–3",
                     f"Зачёт — от {threshold} верных из 10."]
        stage_body = (f"🎯 <b>{stage} · приём прогнозов открыт</b>\n" + (f"До {lock}\n" if lock else "") + "\n"
                      + "\n".join(lines))
        stage_desc = f"{f['stage']} · приём до {f['lock']}" if f["lock"] else f"{f['stage']} · приём открыт"
        stage_button, stage_tail = "Сделать прогноз", warn
    elif f["state"] == "waiting":
        stage_body = f"🎯 <b>{stage} · приём ещё не открыт</b>\nКоманды и дедлайн появятся в Pick’em."
        stage_desc, stage_tail = f"{f['stage']} · приём ещё не открыт", warn
    else:
        head = "стадия завершена" if f["state"] == "finished" else "прогнозы закрыты"
        lines = [played, ""]
        if st.kind == "playoffs":
            qf, sf, final = bracket(st, f, tz, now)
            def box(b):
                rows = b["rows"]
                label = [esc(r[0]) for r in rows]
                if b["state"] == "result":
                    win = 0 if rows[0][2] else 1
                    score = f" {rows[win][1]}:{rows[1-win][1]} " if rows[0][1] is not None and rows[1][1] is not None else " — "
                    return f"<b>{label[win]}</b>{score}{label[1-win]}"
                text = f"{label[0]} — {label[1]}"
                if b["state"] == "live":
                    return "🔴 " + text
                return text + (f", {esc(b['when'])}" if b.get("when") else "")
            for title, boxes in (("Четвертьфиналы", qf), ("Полуфиналы", sf), ("Финал", [final])):
                lines.append(f"<b>{title}</b>")
                lines += [box(b) for b in boxes] or ["уточняется"]
            champion = (st.po or {}).get("final")
            if f["state"] == "finished" and champion and not stale:
                lines += ["", f"🏆 Чемпион: {team(champion)}"]
        else:
            pools = {}
            for t in st.teams:
                w, l = [int(x) for x in (list(st.record(t.name)) + [0, 0])[:2]]
                pools.setdefault((min(w, 3), min(l, 3)), []).append(t.name)
            playing = {x for m in f["live"] for x in (m.team1, m.team2)}
            order = (sorted((k for k in pools if k[0] == 3), key=lambda k: k[1])
                     + sorted((k for k in pools if k[0] < 3 and k[1] < 3), key=lambda k: (-k[0], k[1]))
                     + sorted((k for k in pools if k[1] == 3 and k[0] < 3), key=lambda k: -k[0]))
            for k in order:
                label = f"{k[0]}–{k[1]}:"
                label = f"<b>{label}</b>" if k[0] == 3 else label
                members = sorted(pools[k], key=lambda n: name(n).casefold())
                lines.append(label + " " + ", ".join(team(n) for n in members)
                             + (" 🔴" if playing & set(members) else ""))
        stage_body = f"🎯 <b>{stage} · {head}</b>\n" + "\n".join(lines).rstrip()
        stage_desc = f"{f['stage']} · {head if f['state'] == 'finished' else played.lower()}"

    # Matches
    live, upcoming = f["live"], f["upcoming"]
    lines = [f"🔴 Сейчас: {pair(m)}" for m in live[:4]]
    if len(live) == 1:
        s = stakes(st, live[0])
        if f["last"]:
            rest = s.split(": ", 1)[-1] if s else ""
            lines.append(esc("Это последний матч стадии: " + rest[:1].lower() + rest[1:] if rest else LAST))
        elif s:
            lines.append(esc(s))
    lines += days(upcoming, 6)
    if not lines:
        lines = ["Нет подтверждённого расписания."]
    matches_body = f"📅 <b>{stage} · матчи</b>\n" + "\n".join(lines).strip("\n") + tail
    if live:
        matches_desc = "Сейчас: " + f"{name(live[0].team1)} — {name(live[0].team2)}" + (f" и ещё {len(live)-1}" if len(live) > 1 else "")
    elif upcoming:
        p = date_parts(upcoming[0].time, tz)
        matches_desc = (f"Следующий: {p[0]}, {p[1]} {p[2]} · " if p else "Следующий: ") + f"{name(upcoming[0].team1)} — {name(upcoming[0].team2)}"
    else:
        matches_desc = "Нет подтверждённого расписания"

    # LIVE
    if live:
        lines = []
        for m in live[:4]:
            p = date_parts(m.time, tz)
            lines.append(pair(m) + (f", с {p[1]} {p[2]}" if p else ""))
        s = stakes(st, live[0]) if len(live) == 1 else None
        if s:
            lines.append(esc(s))
        live_desc = f"{name(live[0].team1)} — {name(live[0].team2)}" + (f" и ещё {len(live)-1}" if len(live) > 1 else "")
    else:
        lines = ["Сейчас матчей нет."]
        if upcoming:
            lines += ["", "Следующие матчи:"] + days(upcoming, 4)[1:]
        live_desc = "Сейчас матчей нет"
    live_body = f"🔴 <b>{stage} · LIVE</b>\n" + "\n".join(lines) + tail

    # Results
    lines = [played, ""]
    for m in f["results"][:5]:
        w, score, l = winner_line(m)
        lines.append(f"<b>{team(w)}</b> {score} {team(l)}" if score else f"<b>{team(w)}</b> выиграли у {team(l)}")
    if not f["results"]:
        lines = ["Нет подтверждённых результатов."]
    results_body = f"🏁 <b>{stage} · результаты</b>\n" + "\n".join(lines) + tail
    if f["results"]:
        w, score, l = winner_line(f["results"][0])
        shown = min(len(f["results"]), 5)
        results_desc = " ".join(x for x in (name(w), score, name(l)) if x) + (f" и ещё {shown-1}" if shown > 1 else "")
    else:
        results_desc = "Нет подтверждённых результатов"

    # Invite, group, rules
    state_line = {"open": f"Сейчас: {stage}, приём до {esc(f['lock'])}" if f["lock"] else f"Сейчас: {stage}, приём открыт",
                  "closed": f"Сейчас: {stage}, идут матчи", "finished": f"Сейчас: {stage} завершена",
                  "waiting": f"Скоро: {stage}, приём ещё не открыт"}.get(f["state"])
    invite = ("🎯 <b>CS2 Pick’em</b>\n"
              f"Прогнозы на {major} вместе с друзьями: выбирайте команды на каждую стадию "
              "и сравнивайте очки в рейтинге беседы." + (f"\n\n{state_line}" if state_line else "")
              + (f"\n\n{esc(line)}" if stale and line else ""))
    group = ("👥 <b>Pick’em для беседы</b>\n"
             "Рейтинг беседы: кто точнее угадывает. Каждый делает свои прогнозы, бот сам считает очки.\n"
             "Участие добровольное, без рассылок.")
    rules = ("📖 <b>Правила Pick’em</b>\n\n"
             "<b>Швейцарская система</b>, 10 прогнозов на стадию:\n"
             "2 команды пройдут 3–0\n6 команд пройдут с 3–1 или 3–2\n2 команды вылетят 0–3\n"
             f"Зачёт — от {threshold} верных из 10.\n\n"
             "<b>Плей-офф</b>, три зачёта:\n"
             "не менее 2 верных из 4 четвертьфиналов\nне менее 1 верного из 2 полуфиналов\n"
             "верно предсказанный чемпион")
    invite_desc = "CS2 Pick’em · " + f["major"]
    return (
        Card("group_connect", "Pick’em для беседы", "Рейтинг беседы, участие добровольное", group,
             button="Подключить беседу", thumb="group"),
        Card("open", "Приглашение в Pick’em", invite_desc, invite, button="Открыть Pick’em", thumb="invite"),
        Card("stage", "Текущая стадия", stage_desc, stage_body + stage_tail, True,
             button=stage_button, thumb="stage"),
        Card("share", "Приглашение в Pick’em", invite_desc, invite, button="Открыть Pick’em", thumb="invite"),
        Card("matches", "Матчи", matches_desc, matches_body, bool(live or upcoming), button="Все матчи", thumb="matches"),
        Card("live", "LIVE", live_desc, live_body, bool(live or upcoming), button="Все матчи", thumb="live"),
        Card("results", "Результаты", results_desc, results_body, bool(f["results"]), button="Все результаты",
             thumb="results"),
        Card("rules", "Правила", f"10 прогнозов на стадию, зачёт от {threshold} из 10", rules,
             button="Открыть Pick’em", thumb="rules"),
        Card("steam", "📤 Отправить справку Steam", "Публикуется после выбора",
             block("🎮 Steam", ["Привязывайте Steam только в личке или Mini App.", "Не вводите код в inline."])),
        Card("mine", "📤 Отправить справку о пиках", "Публикуется после выбора",
             block("🎯 Мои пики", ["Личные прогнозы доступны в авторизованной Mini App."])),
    )


def articles(cards, kind, link, generation, mode="quiet", ctx=None, photo=None, thumbs=True):
    """Inline results for the chosen cards. ``photo(key)`` may return
    ``(file_id, caption)`` for a ready picture; it is used when a single card is offered, so
    the classic menu is text cards with icons. 1.4.0 fix 11: with INLINE_MENU_PICTURES=true a
    menu card whose picture is ready is offered as that picture (Telegram shows it as a
    preview and cannot put our icon on it); the others stay text with their icon."""
    if mode == "quiet":
        if kind == "group_connect":
            chosen = ("group_connect",)
        elif kind in ("share","invite"):
            chosen = ("share",)
        elif kind in ("share_stage", "share_matches", "share_live", "share_results", "share_rules"):
            chosen = (kind.removeprefix("share_"),)
        else:
            return []
    else:
        chosen = MENU if kind == "menu" else ("share" if kind=="invite" else kind.removeprefix("share_"),)
    by_kind = {c.kind: c for c in cards}
    result = []
    for key in chosen:
        c = by_kind.get(key)
        if not c or (kind.startswith("share_") and not c.available):
            continue
        url = public_link(ctx, query_view(key)) if ctx else link
        group_link = group_connect_link(ctx) if ctx else None
        if key == "group_connect":
            if not group_link:
                continue
            buttons = [InlineKeyboardButton(text="Подключить беседу",url=group_link)]
        else:
            # 1.4.0 fix 8: each card names its own action («Сделать прогноз», «Все матчи», …).
            label = c.button or "Открыть Pick’em"
            buttons = [InlineKeyboardButton(text=label,url=url)] if url else []
            if key in ("open","share") and group_link:
                buttons.append(InlineKeyboardButton(text="Подключить беседу",url=group_link))
        markup = InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else None
        in_menu = kind == "menu" and bool(getattr(getattr(ctx, "settings", None), "inline_menu_pictures", False))
        picture = photo(key) if photo and (len(chosen) == 1 or in_menu) else None
        if picture:
            file_id, caption = picture
            # 1.4.0 fix 8: the caption is HTML (bold headline, italic data time).
            result.append(InlineQueryResultCachedPhoto(
                id=hashlib.sha256(f"{generation}:{key}:{mode}:photo:{file_id}".encode()).hexdigest()[:32],
                photo_file_id=file_id, title=c.title, description=c.description,
                caption=caption, parse_mode="HTML", reply_markup=markup))
            continue
        thumb = thumbnail(ctx, c) if thumbs else None
        result.append(InlineQueryResultArticle(
            id=hashlib.sha256(f"{generation}:{key}:{mode}".encode()).hexdigest()[:32],
            title=c.title, description=c.description, reply_markup=markup,
            **({"thumbnail_url": thumb, "thumbnail_width": 128, "thumbnail_height": 128} if thumb else {}),
            input_message_content=InputTextMessageContent(message_text=c.body, parse_mode="HTML",
                                                          disable_web_page_preview=True)))
    return result


def stale_state(ctx, snap):
    """(stale, provider, data time) of the current stage, as the public cards show them."""
    diag = ctx.updater.diagnostics()
    source_meta = diag.get("match_data", {})
    scope_meta = source_meta.get("stages", {})
    st_health = scope_meta.get(snap.current_stage_key(), {})
    stale = bool(not snap.updated_at or st_health.get("stale", diag["stale"]) or st_health.get("partial") or st_health.get("conflict"))
    provenance = st_health.get("provenance") or []
    source = st_health.get("accepted_provider") or ("mixed" if len(provenance) > 1 else provenance[0] if provenance else st_health.get("source"))
    if not scope_meta:
        source = source or source_meta.get("source")
    source_time = st_health.get("last_accepted") or st_health.get("last_success") or (snap.updated_at if not scope_meta else None)
    return stale, source, source_time


class InlineService:
    """Single event-loop cache and bounded admission, no pending task queue/history."""
    TTL = 5
    MAX_USERS = 2048
    MAX_INFLIGHT = 20
    GLOBAL_WINDOW = 300
    USER_WINDOW = 20
    WINDOW_SECONDS = 10
    TIMEOUT = 3

    def __init__(self):
        self.users = OrderedDict()
        self.window = -1
        self.global_count = 0
        self.inflight = 0
        self.cooldown = 0.0
        self.cache = None
        self.cache_key = None
        self.cache_until = 0.0
        self.source = None
        self.metrics = dict(count=0, handled=0, error=0, limited=0, dropped=0, cache_hit=0,
                            cache_miss=0, fallback=0, read_answers=0, share_offers=0, latency_ms_total=0.0, latency_ms_max=0.0)
        self.fallback_reason = "none"
        self.thumbs_off_until = 0.0
        # v1.3.1 bounded diagnostics: fixed key sets only (no raw query/user).
        self.kinds = {}
        self.errors = dict(timeout=0, retry_after=0, bad_request=0, query_expired=0, other=0)

    def render(self, ctx, kind, *, clock=None, now=None, photos=True, thumbs=True):
        clock = time.monotonic() if clock is None else clock
        now = time.time() if now is None else now
        if not capability(ctx)[0]:
            return []
        mode = getattr(ctx.settings, "inline_chat_mode", "quiet")
        mode = "classic" if mode == "classic" else "quiet"
        if mode == "quiet" and kind not in ("group_connect", "invite", "share", "share_stage", "share_matches", "share_live", "share_results", "share_rules"):
            return []
        snap = ctx.snapshot
        stale, source, source_time = stale_state(ctx, snap)
        st = snap.stages.get(snap.current_stage_key())
        link = public_link(ctx)
        from .team_icons import cached
        icons=cached(ctx,"inline",st)
        key = (snap.key, snap.snapshot_revision, snap.updated_at, stale, st.is_open(now) if st else False,
               str(ctx.tz), link, ctx.webapp_url, capability(ctx), mode, st.key if st else None,
               st.status if st else None, st.lock_at if st else None, ctx.cfg.pass_threshold,tuple(sorted(icons.items())),source,source_time)
        if self.source is not snap or key != self.cache_key or clock >= self.cache_until:
            self.source = snap  # one last-known reference; only frozen public text is cached
            self.cache_key = key
            self.cache = public_cards(snap, ctx.tz, now=now, stale=stale, threshold=ctx.cfg.pass_threshold,icons=icons,source=source,source_time=source_time)
            # Do not keep an upcoming match as upcoming beyond its confirmed timestamp.
            future = (m.time - now for m in st.upcoming if m.time and m.time > now) if st else ()
            self.cache_until = clock + min(self.TTL, min(future, default=self.TTL))
            self.metrics["cache_miss"] += 1
        else:
            self.metrics["cache_hit"] += 1
        photo = None
        if photos:
            from .public_media import service as picture_service
            pictures = picture_service(ctx)
            photo = lambda key: pictures.photo(ctx, key, st, stale, now, source_time or snap.updated_at)
        return articles(self.cache, kind, link, f"{snap.key}:{snap.snapshot_revision}:{snap.updated_at}:{stale}", mode, ctx,
                        photo=photo, thumbs=thumbs)

    async def answer(self, query, ctx):
        start = time.monotonic()
        self.metrics["count"] += 1
        window = int(start // self.WINDOW_SECONDS)
        if window != self.window:
            self.window = window
            self.users.clear()
            self.global_count = 0
        if self.inflight >= self.MAX_INFLIGHT or self.global_count >= self.GLOBAL_WINDOW or start < self.cooldown:
            # Drop instead of growing a backlog of obsolete queries or violating Telegram RetryAfter.
            self.metrics["limited"] += 1
            self.metrics["dropped"] += 1
            return
        self.global_count += 1
        uid = query.from_user.id
        count = self.users.get(uid, 0)
        limited = count >= self.USER_WINDOW or (uid not in self.users and len(self.users) >= self.MAX_USERS)
        if not limited:
            self.users[uid] = count + 1
        else:
            self.metrics["limited"] += 1
        self.inflight += 1
        try:
            enabled, reason = capability(ctx)
            if not enabled:
                self.metrics["fallback"] += 1
                self.fallback_reason = reason
                self.cache = self.source = self.cache_key = None
            kind = normalize_query(query.query)
            if kind in LOOKUP.values() or kind == "menu":
                self.kinds[kind] = self.kinds.get(kind, 0) + 1
            personal = isinstance(query.query, str) and unicodedata.normalize("NFKC",query.query).strip().casefold().startswith("share pickem")
            if personal and enabled and not limited:
                from .sharing import inline_article
                results = await asyncio.wait_for(inline_article(ctx, query.query, uid), self.TIMEOUT)
            else:
                results = (self.render(ctx, kind, thumbs=time.monotonic() >= self.thumbs_off_until)
                           if enabled and not limited and not personal else [])
            kwargs = dict(button=launch_button(ctx, enabled, kind), cache_time=0, is_personal=True, next_offset="")
            try:
                await asyncio.wait_for(query.answer(results=results, **kwargs), self.TIMEOUT)
            except TelegramBadRequest as exc:
                from .team_icons import plain
                from .public_media import FILE_ERRORS, service as picture_service
                pictures = [r for r in results if isinstance(r, InlineQueryResultCachedPhoto)]
                if pictures and not personal and any(x in str(exc).lower() for x in FILE_ERRORS):
                    # Fix 5: a public card picture Telegram no longer accepts. Forget it
                    # and answer this same query with the text card.
                    for r in pictures:
                        picture_service(ctx).forget(ctx, r.photo_file_id)
                    results = self.render(ctx, kind, photos=False)
                    await asyncio.wait_for(query.answer(results=results, **kwargs), self.TIMEOUT)
                elif pictures and personal and any(x in str(exc).lower() for x in FILE_ERRORS):
                    # 1.4.1 MED-01 (MEDIA-10): the owner's approved picture is refused. Drop only
                    # that owner's picture row and answer the same query with the text of the same
                    # publication (no new publication; the owner still chooses what to send).
                    from .media_share import service as media_service
                    from .sharing import inline_article
                    for r in pictures:
                        await media_service(ctx).drop(ctx, uid, r.photo_file_id)
                    results = await asyncio.wait_for(inline_article(ctx, query.query, uid), self.TIMEOUT)
                    await asyncio.wait_for(query.answer(results=results, **kwargs), self.TIMEOUT)
                elif not personal and "thumb" in str(exc).lower() and any(getattr(r, "thumbnail_url", None) for r in results):
                    # 1.4.0 fix 8: a menu icon Telegram could not use; the same answer without icons.
                    self.thumbs_off_until = time.monotonic() + 3600
                    results = self.render(ctx, kind, thumbs=False)
                    await asyncio.wait_for(query.answer(results=results, **kwargs), self.TIMEOUT)
                else:
                    if "emoji" not in str(exc).lower() or not any("<tg-emoji" in getattr(getattr(r,"input_message_content",None),"message_text","") for r in results):
                        raise
                    fallback = [r.model_copy(update={"input_message_content": r.input_message_content.model_copy(update={
                        "message_text":plain(r.input_message_content.message_text)})}) for r in results]
                    await asyncio.wait_for(query.answer(results=fallback, **kwargs), self.TIMEOUT)
            self.metrics["handled"] += 1
            self.metrics["share_offers"] += len(results) if kind in ("share","invite","group_connect") or kind.startswith("share_") else 0
            self.metrics["read_answers"] += int(not results)
        except TelegramRetryAfter as exc:
            self.cooldown = max(self.cooldown, time.monotonic() + max(1, exc.retry_after))
            self.metrics["error"] += 1
            self.errors["retry_after"] += 1
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            self.metrics["error"] += 1
            self.errors["timeout"] += 1
        except TelegramBadRequest as exc:
            # "query is too old / query ID is invalid" = obsolete query, not a bug.
            self.metrics["error"] += 1
            text = str(exc).lower()
            self.errors["query_expired" if ("too old" in text or "query id is invalid" in text) else "bad_request"] += 1
        except Exception:
            # Transport errors. Never log query/user/exception text.
            self.metrics["error"] += 1
            self.errors["other"] += 1
        finally:
            self.inflight -= 1
            elapsed = (time.monotonic() - start) * 1000
            self.metrics["latency_ms_total"] += elapsed
            self.metrics["latency_ms_max"] = max(self.metrics["latency_ms_max"], elapsed)
