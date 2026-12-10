"""Single trusted registry of owner-approved public team logo files (v1.3.1).

One directory (``bot/share_logos``; since Release v1.0 first ``data/share_logos``, next to the
database, see ``owner_dir``) feeds both the Mini App (served same-origin
at ``/static/team-logos/<canonical team id>.png``) and the Pillow share-card
renderer. Files are addressed only by the canonical numeric team ID from the
accepted roster; no names, URLs or user input ever become a path. An owner file
always wins. Since 1.4.0 fix 3 a team without one uses the logo the bot downloaded
from HLTV for this Major (bot/team_logos.py, WebP in the database); team initials
are no longer drawn anywhere.
"""
from __future__ import annotations

import hashlib
import os
import re
import struct
from pathlib import Path

ASSET_DIR = Path(__file__).resolve().parent / "share_logos"
MAX_BYTES = 256 * 1024
MAX_SIDE = 512
MAX_FILES = 128
NAME = re.compile(r"([1-9][0-9]{0,9})\.png")
PNG_SIG = b"\x89PNG\r\n\x1a\n"

_cache: dict[int, str] | None = None
_rejected: list[str] = []
_where: dict[int, Path] = {}


def owner_dir() -> Path:
    """Release v1.0 (BUG-120): the owner's own PNGs live next to the database (``data/share_logos``; in
    Docker the data volume), outside ``bot/``, which an update or a rebuilt image replaces as a whole
    (the same rule as release_update.owner_logo_dir). Files there win over ``bot/share_logos``."""
    from .config import BASE_DIR
    db = Path((os.getenv("DB_PATH") or "").strip() or "data/bot.db")
    return (db if db.is_absolute() else BASE_DIR / db).parent / "share_logos"


def directories() -> list[Path]:
    return [owner_dir(), ASSET_DIR]


def _png_size(head: bytes) -> tuple[int, int] | None:
    if len(head) < 24 or head[:8] != PNG_SIG or head[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", head[16:24])


def check_png(data: bytes) -> bool:
    """v1.4.0: full validation of one approved file. The header check of v1.3.1 let a
    truncated or damaged PNG through: the Mini App then got a broken image and the
    admin panel counted the file as approved. Now Pillow checks every chunk (CRC) and
    decodes all pixels; any failure rejects the file and the team keeps its initials."""
    size = _png_size(data[:24])
    if not data or len(data) > MAX_BYTES or not size or not (0 < size[0] <= MAX_SIDE and 0 < size[1] <= MAX_SIDE):
        return False
    try:
        from io import BytesIO
        from PIL import Image
        with Image.open(BytesIO(data)) as image:
            if image.format != "PNG":
                return False
            image.verify()
        with Image.open(BytesIO(data)) as image:
            if image.size != size:
                return False
            image.load()
    except Exception:  # damaged data raises many types (OSError, SyntaxError, ValueError, zlib.error…)
        return False
    return True


def _scan(folders: list[Path]) -> tuple[dict[int, str], list[str], dict[int, Path]]:
    found: dict[int, str] = {}
    rejected: list[str] = []
    where: dict[int, Path] = {}
    for directory in folders:
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir())[: MAX_FILES * 4]:
            if path.name.startswith(".") or path.suffix.lower() != ".png":
                continue
            match = NAME.fullmatch(path.name)
            if not match or path.is_symlink() or not path.is_file():
                rejected.append(path.name[:64]); continue
            if int(match.group(1)) in found:
                continue                  # Release v1.0 (BUG-120): the owner's folder came first
            try:
                data = path.read_bytes() if path.stat().st_size <= MAX_BYTES else b""
            except OSError:
                data = b""
            if not check_png(data):
                rejected.append(path.name[:64]); continue
            if len(found) >= MAX_FILES:
                rejected.append(path.name[:64]); continue
            found[int(match.group(1))] = hashlib.sha256(data).hexdigest()[:12]
            where[int(match.group(1))] = path
    return found, rejected, where


def scan(directory: Path | None = None) -> tuple[dict[int, str], list[str]]:
    """Validate approved files (of ``directory``, else of ``directories()``). Returns ({team_id: sha12},
    [rejected file names])."""
    found, rejected, _ = _scan(directories() if directory is None else [directory])
    return found, rejected


def registry() -> dict[int, str]:
    global _cache, _rejected, _where
    if _cache is None:
        _cache, _rejected, _where = _scan(directories())
    return _cache


def rejected() -> list[str]:
    registry()
    return list(_rejected)


def reset() -> None:  # tests / explicit reload only
    global _cache
    _cache = None


def local_url(team_id, major: str | None = None) -> str | None:
    """Same-origin relative URL of a team logo, versioned by content hash: the owner's
    approved PNG, else (1.4.0 fix 3) the WebP stored for `major` (default: the running
    Major) or for the nearest other Major."""
    if type(team_id) is not int:
        return None
    digest = registry().get(team_id)
    if digest:
        return f"static/team-logos/{team_id}.png?h={digest}"
    from .team_logos import url_for
    return url_for(team_id, major)


def path_for(team_id) -> Path | None:
    if type(team_id) is not int or team_id not in registry():
        return None
    return _where.get(team_id)


def coverage(teams) -> dict:
    """Report for LOGO_COVERAGE_REPORT / admin: which canonical IDs lack assets."""
    reg = registry()
    rows = []
    for team in teams:
        tid = team.id if type(team.id) is int else None
        rows.append({"name": team.name, "id": tid, "local": bool(tid and tid in reg)})
    return {"approved_files": len(reg), "rejected_files": rejected(), "teams": rows,
            "missing": [r for r in rows if not r["local"]]}
