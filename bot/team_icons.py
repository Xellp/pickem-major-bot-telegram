"""Safe team label rendering, using only owner-reviewed and pack-verified IDs."""
from __future__ import annotations
import html
import os
import re

TAG = re.compile(r'<tg-emoji emoji-id="[0-9]{1,24}">🎮</tg-emoji> ')


def format_team(name, icons=None):
    name = str(name or "")
    ident = (icons or {}).get(name)
    prefix = f'<tg-emoji emoji-id="{ident}">🎮</tg-emoji> ' if isinstance(ident,str) and re.fullmatch(r"[0-9]{1,24}",ident) else ""
    return prefix + html.escape(name)


def plain(text):
    return TAG.sub("",text)


def stage_icons(stage, registry):
    """Use stable HLTV ID or an explicitly verified exact canonical alias.
    Never use fuzzy matching/sticker order, and never assign icon to unresolved imports.
    """
    if stage is None:
        return {}
    return {t.name: ident for t in stage.teams
            if (ident := registry.get(f"hltv:{t.id}") or registry.get(t.name))}


def cached(ctx, surface, stage=None):
    import time
    service = getattr(ctx,"share_service",None)
    if (os.getenv("TEAM_EMOJI_MODE", "auto") != "auto" or
        os.getenv("TEAM_EMOJI_"+surface.upper()+"_CONFIRMED") != "1" or
        service is None or time.monotonic()>=service.emoji_until):
        return {}
    return stage_icons(stage,service.emoji_cache) if stage is not None else service.emoji_cache
