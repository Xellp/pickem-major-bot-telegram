"""Opt-in inline groups. The signed chat_instance is NOT a Bot API chat_id."""
from __future__ import annotations
import re
import secrets
import time
import unicodedata
from collections import OrderedDict


ID = re.compile(r"ig_[A-Za-z0-9_-]{24}")
JOIN_TTL = 900
MEMBER_LIMIT = 500


# Stable, non-secret reason codes (v1.3.1). Same predicate as v1.3.0 — signed
# start_param, group/supergroup chat_type, valid chat_instance, fresh auth_date —
# but each failure is distinguished so the user gets the right recovery step.
REASONS = {
    "GROUP_START_PARAM": "Эта кнопка открывает обычное приложение. Нажмите «Подключить беседу» в отправленной карточке внутри нужной беседы.",
    "GROUP_CONTEXT_MISSING": "Telegram не передал данные беседы. Откройте отправленную карточку именно в нужной беседе, не из профиля, пересланного сообщения или браузера.",
    "GROUP_NOT_GROUP": "Карточка открыта не в групповой беседе (личный чат или канал). Отправьте карточку в нужную группу и нажмите кнопку там.",
    "GROUP_TYPE_MISSING": "Telegram передал данные беседы без её типа. Обычно так бывает, если основная Mini App бота не настроена в @BotFather (Bot Settings → Configure Mini App) или клиент Telegram устарел. Обновите Telegram и откройте карточку в беседе заново.",
    "GROUP_INSTANCE_INVALID": "Telegram передал некорректные данные беседы. Откройте карточку заново из беседы.",
    "GROUP_CONTEXT_EXPIRED": "Сессия подключения устарела — откройте карточку в беседе заново.",
}


# chat_type "sender" means Telegram reported the user's private chat with the bot.
# Telegram for iPhone 9.6 was observed to report it when the card button is
# pressed inside a group (Android, Desktop and Web report "group"). The refusal
# code stays GROUP_NOT_GROUP: that chat_instance belongs to the private chat and
# must never bind a group. Only the text changes: it gives the cross-device path.
SENDER_TEXT = ("Telegram открыл карточку как личный чат с ботом, а не как беседу. "
               "Так бывает в Telegram для iPhone, даже если кнопка нажата в беседе. "
               "Подключите беседу один раз через Telegram Desktop или Telegram Web (web.telegram.org): "
               "нажмите «Подключить беседу» в этой же карточке. После этого беседа появится "
               "в разделе «Мои беседы» на всех ваших устройствах, в том числе на iPhone.")


def refusal_text(reason, chat_type=None):
    """User-facing text for a refusal code; chat_type refines GROUP_NOT_GROUP."""
    if reason == "GROUP_NOT_GROUP" and chat_type == "sender":
        return SENDER_TEXT
    return REASONS[reason]


def context_reason(init):
    """Return (chat_instance, None) or (None, reason_code).
    Call only after validate_init_data. Never accept identity from JSON/URL."""
    from .auth import FUTURE_SKEW
    raw = init.get("chat_instance")
    chat_type = init.get("chat_type")
    if init.get("start_param") != "group_connect":
        return None, "GROUP_START_PARAM"
    if chat_type is None and raw is None:
        return None, "GROUP_CONTEXT_MISSING"
    if chat_type is None:
        # chat_instance present but no chat_type: not the same as "not a group".
        return None, "GROUP_TYPE_MISSING"
    if chat_type not in ("group", "supergroup"):
        return None, "GROUP_NOT_GROUP"
    if (not isinstance(raw, str) or not raw or len(raw) > 128
            or any(ord(c) < 33 or ord(c) > 126 for c in raw)):
        return None, "GROUP_INSTANCE_INVALID"
    try:
        age = time.time() - int(init.get("auth_date", 0))
    except (TypeError, ValueError):
        return None, "GROUP_CONTEXT_EXPIRED"
    if not -FUTURE_SKEW <= age <= JOIN_TTL:
        return None, "GROUP_CONTEXT_EXPIRED"
    return raw, None


def context(init):
    """Backward-compatible wrapper: the verified chat_instance or None."""
    return context_reason(init)[0]


def alias_value(value):
    if not isinstance(value, str):
        return None
    name = unicodedata.normalize("NFC", value).strip()
    if not 1 <= len(name) <= 48 or any(unicodedata.category(c) in ("Cc", "Cs", "Cf") for c in name):
        return None
    return name


def public_name(user):
    value = " ".join(str(user.get(k) or "") for k in ("first_name", "last_name")).strip()
    from .compact import short
    return short(value,100) or "Игрок"


class JoinIntents:
    """Bounded, expiring, one-shot server-side intents. No raw initData retained."""
    def __init__(self):
        self.entries = OrderedDict()
        self.completed = OrderedDict()

    def invalidate(self, actor):
        for records in (self.entries, self.completed):
            for key, value in list(records.items()):
                if value[0] == actor:
                    records.pop(key, None)

    def prepare(self, actor, instance):
        self.invalidate(actor)
        now = time.monotonic()
        while self.entries and next(iter(self.entries.values()))[2] <= now:
            self.entries.popitem(last=False)
        token = secrets.token_urlsafe(24)
        self.entries[token] = (actor, instance, now + 300)
        while len(self.entries) > 2048:
            self.entries.popitem(last=False)
        return token

    def consume(self, token, actor, instance):
        if not isinstance(token, str) or len(token) != 32:
            return False
        data = self.entries.get(token)
        if not data or data[:2] != (actor, instance) or data[2] <= time.monotonic():
            return False
        self.invalidate(actor)
        return True

    def finish(self, token, actor, instance, alias, consent, gid, picks=False):
        self.completed[token] = (actor, instance, time.monotonic()+300, alias, consent, gid, picks)
        while len(self.completed)>2048:
            self.completed.popitem(last=False)

    def replay(self, token, actor, instance, alias, consent, picks=False):
        if not isinstance(token,str): return None
        item=self.completed.get(token)
        if (item and item[:2]==(actor,instance) and item[2]>time.monotonic() and item[3:5]==(alias,consent)
                and item[6]==picks):
            return item[5]
        return None


async def rating(ctx, gid, actor, snap=None):
    """Card-connected group rating (v1.3.2): places, scores and, under the same
    visibility rule as bot groups, the forecasts of members who agreed to share
    them. Members who consented before v1.3.2 share scores only until they opt in."""
    from .group_view import board_rows, pass_total, player_keys, stage_rows
    own = await ctx.db.inline_group_own(gid, actor)
    if not own:
        return None
    show_before_lock = bool(ctx.settings.show_picks_before_lock)
    base = {"chat_id": gid, "title": own["alias"], "inline_context": True,
            "consent": bool(own["consent"]), "share_picks": bool(own.get("share_picks")),
            "picks_before_lock": show_before_lock, "members": 0, "stages": {}, "leaderboard": []}
    if not own["consent"]:
        return base
    members = await ctx.db.inline_group_members(gid)
    ids = {r["user_id"] for r in members}
    if actor not in ids:
        return None
    private = {r["user_id"] for r in members if not r["share_picks"]}
    snap = snap if snap is not None else ctx.snapshot
    all_picks = {k: v for k, v in (await ctx.db.get_member_picks(snap.key, ids)).items() if k in snap.stages}
    times = await ctx.db.get_member_pick_times(snap.key, ids)
    users = await ctx.db.get_users(ids)
    names = {u: public_name(users.get(u, {})) for u in ids}
    keys = player_keys(ids, "ig:" + gid, getattr(ctx.db, "player_secret", None))
    base["members"] = len(ids)
    base["pass_total"] = pass_total(snap)
    for key, st in snap.stages.items():
        base["stages"][key] = stage_rows(st, all_picks.get(key) or {}, ids, actor, names, keys,
                                         ctx.cfg.pass_threshold, show_before_lock, times.get(key), private)
    base["leaderboard"] = board_rows(snap, all_picks, ids, actor, names, keys, ctx.cfg.pass_threshold)
    # 1.5.1: the medal icon of each member (level and design only), by the row's key.
    from . import medals
    by_key = {keys[uid]: medal for uid, medal in (await medals.rows_for(ctx, ids)).items() if uid in keys}
    for row in [*base["leaderboard"], *(r for rows in base["stages"].values() for r in rows)]:
        row["medal"] = by_key.get(row["key"])
    # Recheck membership and forecast-sharing consent after the asynchronous
    # reads. If either changed meanwhile, fail closed.
    after = await ctx.db.inline_group_members(gid)
    if {(r["user_id"], bool(r["share_picks"])) for r in after} != {(r["user_id"], bool(r["share_picks"])) for r in members}:
        return None
    return base
