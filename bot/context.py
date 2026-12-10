"""Общие объекты приложения, которые передаются в хендлеры и веб-сервер."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from .config import MajorConfig, Settings
from .db import Database
from .hltv import HltvClient

if TYPE_CHECKING:  # pragma: no cover
    from aiogram import Bot

    from .steam import SteamSync
    from .updater import Announcer, Updater


@dataclass
class AppContext:
    settings: Settings
    cfg: MajorConfig
    db: Database
    bot: "Bot"
    hltv: HltvClient
    tz: ZoneInfo
    bot_username: str = ""
    webapp_url: str | None = None
    updater: "Updater" = None  # type: ignore[assignment]
    announcer: "Announcer" = None  # type: ignore[assignment]
    steam: "SteamSync" = None  # type: ignore[assignment]
    code_updates: Any = None
    major_auto: Any = None
    # Mini App в беседах: в @BotFather настроено Main Mini App и адрес Mini App постоянный
    has_main_web_app: bool = False
    supports_inline_queries: bool | None = None
    inline_service: Any = None
    share_service: Any = None
    public_card_service: Any = None
    team_logos: Any = None            # 1.4.0 fix 3: bot/team_logos.TeamLogos
    private_notify: Any = None        # 1.4.0 fix 10: bot/private_notify.PrivateNotifier
    medals: Any = None                # 1.5.1: bot/medals.MedalService («Медаль мажора»)
    disk: Any = None                  # 1.5.1 (FA-27): bot/disk_watch.DiskWatch (free space of the database disk)
    stable_url: bool = False
    quiet_metrics: dict[str, int] = field(default_factory=lambda: dict(suppressed_picks=0, event_attempts=0, event_success=0, event_errors=0, event_skips=0))
    started_at: int = field(default_factory=lambda: int(time.time()))
    # черновики пиков для режима «пик в чате»: user_id -> состояние
    drafts: dict[int, dict[str, Any]] = field(default_factory=dict)

    @property
    def snapshot(self):
        return self.updater.snapshot

    @property
    def inline_enabled(self) -> bool:
        from .inline_public import capability
        return capability(self)[0]

    def is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.settings.admin_ids

    def deep_link(self, payload: str = "") -> str | None:
        if not self.bot_username:
            return None
        base = f"https://t.me/{self.bot_username}"
        return f"{base}?start={payload}" if payload else base

    @property
    def group_miniapp(self) -> bool:
        mode = self.settings.group_miniapp
        if mode in ("off", "0", "false", "no") or not self.bot_username:
            return False
        if mode in ("on", "1", "true", "yes"):
            return True
        configured = self.has_main_web_app or bool(self.settings.miniapp_short_name)
        return configured and self.stable_url

    async def refresh_bot_settings(self) -> list[str]:
        """Перечитать настройки @BotFather (Main Mini App, Inline Mode) через getMe.

        v1.3.1, исправление 2: раньше они читались только при запуске, и после
        включения Main Mini App карточки вели в личку до перезапуска бота.
        Возвращает список изменившихся настроек."""
        me = await self.bot.get_me()
        changed: list[str] = []
        main_app = bool(getattr(me, "has_main_web_app", False))
        if main_app != self.has_main_web_app:
            self.has_main_web_app = main_app
            changed.append("main_web_app")
        inline = getattr(me, "supports_inline_queries", None)
        if isinstance(inline, bool) and inline != self.supports_inline_queries:
            self.supports_inline_queries = inline
            changed.append("inline")
        return changed

    def group_app_link(self, chat_id: int) -> str | None:
        """Ссылка, которая открывает Mini App прямо в беседе (t.me/<бот>?startapp=...)."""
        if not self.group_miniapp:
            return None
        base = f"https://t.me/{self.bot_username}"
        if self.settings.miniapp_short_name:
            base += f"/{self.settings.miniapp_short_name}"
        return f"{base}?startapp=g{chat_id}"

    def webapp_link(self, **params: Any) -> str | None:
        """Адрес Mini App с параметром против кеширования Telegram."""
        if not self.webapp_url:
            return None
        from .inline_public import app_url
        return app_url(self.webapp_url, **{"v": self.started_at, **params})
