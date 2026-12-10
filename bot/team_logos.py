"""1.4.0 fix 3: team logos downloaded from HLTV once per Major and kept in the bot's database.

The owner's decisions (01.12.2026): a logo everywhere a team is drawn (every Mini App tab,
«Архив» and the pictures people share), never team initials; logos are downloaded once per
Major and again for every new Major, stored as WebP; nothing is ever overwritten or deleted, so
the archive keeps the logos of its Major even when a team is absent from the next one.

- Sources: only the logo URLs the HLTV parser found on HLTV event and match pages (https on
  hltv.org or hltvcdn.net; a redirect only to another such address, at most two; at most
  2 MB). Never user input, never another site, never while a page or a picture is drawn:
  the updater calls ``sync()`` after a data update, a few logos at a time.
- Storage: ``logo_images`` keeps each WebP (at most 128×128) once, by its SHA-256;
  ``team_logos`` maps (Major key, HLTV team id) to it. Both rows are written in one transaction
  and only added (INSERT OR IGNORE); they ride along in the daily database backups. Release v1.0
  (BUG-53): a logo whose image is missing or damaged counts as not stored and its new download
  replaces it.
- Lookup (``url_for``, ``sha_for``): the owner's PNG in bot/share_logos (bot/logos.py) comes
  first, then this Major's WebP, then the same team id's WebP from the nearest other Major. The
  Mini App then tries the HLTV URL itself; when nothing loads it draws a neutral shield emblem,
  never letters. The share pictures draw the same shield.
- A failed download or conversion is retried on later updates: after 5, 15 and 60 minutes, then
  every 6 hours, until it succeeds. While the HLTV client pauses after an error, nothing is fetched.

1.4.0 fix 5: in production every download ended with «not_image». The bot asked HLTV for AVIF
first (``Accept: image/avif,…``) and then refused the AVIF it got: Pillow opens AVIF, but only
PNG, JPEG, WebP and GIF were let through; an answer whose Content-Type was not ``image/*`` was
refused before its bytes were looked at. Now:
- The format is told from the bytes (``sniff``), never from the Content-Type or the file name.
  Every format a browser shows in an ``<img>`` is accepted: SVG (also gzip-packed), PNG, JPEG,
  GIF, WebP, AVIF, BMP and ICO.
- The bot asks for the original (SVG or PNG, ``ACCEPT``), so an image CDN that picks the format
  from the Accept header sends what it holds; when an SVG cannot be drawn it asks once more for a
  ready picture (``ACCEPT_RASTER``).
- An SVG is cleaned instead of refused (``clean_svg``): it is parsed as XML, scripts, foreign
  objects, style imports and every reference outside the file are removed, so resvg still cannot
  reach a file or the network; the Illustrator DOCTYPE with its namespace entities is resolved.
- An HTML page (an error page or a Cloudflare check) is reported as such, and the log line says
  what HLTV sent: Content-Type, size, recognised format, page title and host.

1.4.0 fix 7: in production four teams (Aurora, BETBOOM, Falcons, Vitality) stayed without a logo
and were never even tried: HLTV answered the bot's pages with 403, and the pause after that error
stopped every logo download too; a team whose data has no HLTV number or no address the store may
download was never tried at all. Now:
- A logo on HLTV's image hosts waits only for the image pause (``HltvClient.image_cooldown_until``,
  set when an image answer asks for one); a logo on www.hltv.org still waits for the page pause.
- Each team has every address HLTV showed for it (``addresses``: the one in the Major's data, the
  others from ``hltv.TeamDirectory``, then HLTV's address by team number), each address on its own
  retry schedule (``tries``). A team with no address left reads its HLTV team page (quietly: a
  refusal does not pause the data updates), at most one page per update.
- The snapshot builder fills a missing HLTV number or address from the directory (major.fill_team).
- ``status()`` gives each team without a logo a reason (no_id, no_address, queued, paused, failed)
  for the admin panel; the log gets a missing number or address once per team, and a refused answer
  with its cf-mitigated, server and retry-after headers.

1.4.1 MED-02: a downloaded file is converted in a separate short-lived process (``convert``) with
hard limits of CPU time and memory, one at a time. A file that keeps a decoder or resvg busy for
minutes (a 265-byte SVG filter) or makes one ask for gigabytes (an SVG with an embedded picture of
16383×16383, an ICO with a big PNG inside: Pillow decodes it while opening) stops that process,
never the bot; the thread that waits for it ends when the process has ended, so the next
conversion never starts beside an unfinished one. An embedded picture larger than a raster source
may be (4096×4096) refuses the SVG (``svg_refused``, then the ready picture is asked for).
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import io
import json
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zlib
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

SIDE = 128                        # stored logos are at most 128×128
MAX_DOWNLOAD = 2 * 1024 * 1024    # bytes of one source image (fix 5: was 512 KB; an SVG with an embedded picture runs larger)
MAX_UNPACKED = 4 * 1024 * 1024    # a gzip-packed SVG (.svgz) once unpacked
MAX_SOURCE_PIXELS = 4096 * 4096   # larger raster sources are refused before decoding
PER_RUN = 6                       # downloads per data update
PAGES_PER_RUN = 1                 # 1.4.0 fix 7: HLTV team pages read per data update (a team with no working address)
TRIES = 4096                      # 1.4.0 fix 7: addresses whose failures are remembered
REASONS = 64                      # 1.4.0 fix 7: teams whose reason for having no logo is kept
HLTV_PAGE = "https://www.hltv.org/"   # the pages' host, for their pause
RETRY = (300, 900, 3600, 21600)   # 5 min, 15 min, 1 h, then every 6 h
CACHE = 256                       # WebP images kept in memory for the web route and the pictures
HOSTS = ("hltv.org", "hltvcdn.net")
URL_PREFIX = "static/team-logos/"
SHA = re.compile(r"[0-9a-f]{64}")
WEBP_NAME = re.compile(r"([0-9a-f]{64})\.webp")
FONT_DIR = Path(os.getenv("PICKEM_FONT_DIR") or "/usr/share/fonts/truetype/dejavu")
# What the bot asks HLTV for (fix 5). Originals first: an SVG is drawn sharp at any size and a PNG
# keeps its transparency. No AVIF or WebP here, so a CDN that converts images by the Accept header
# sends the original. ACCEPT_RASTER asks for a ready picture when an SVG cannot be drawn here.
ACCEPT = "image/svg+xml,image/png,image/*;q=0.8,*/*;q=0.5"
ACCEPT_RASTER = "image/webp,image/png,image/jpeg;q=0.9,image/*;q=0.8,*/*;q=0.5"
# Raster formats a browser shows in <img> (Pillow plugin names; MPO is a JPEG with extra frames).
RASTER = ("PNG", "JPEG", "MPO", "GIF", "WEBP", "AVIF", "BMP", "ICO")
# 1.4.1 MED-02: limits of the process that converts one downloaded file (``convert``). A normal logo
# takes 0.03–0.3 s of CPU and at most about 290 MB (a 4096×4096 AVIF); 0.2 vCPU stretches CPU
# seconds about five times, hence the wall limit.
CONVERT_CPU = 5                        # seconds of CPU
CONVERT_MEMORY = 384 * 1024 * 1024     # bytes of address space
CONVERT_WALL = 60                      # seconds
ROOT = Path(__file__).resolve().parents[1]
_CONVERTING = threading.Lock()         # one converting process at a time (logo store and /logotest)

STORE: "TeamLogos | None" = None


def install(store: "TeamLogos | None") -> None:
    """The store the Mini App data, the archive and the pictures read (one per process)."""
    global STORE
    STORE = store


def url_for(team_id, major: str | None = None) -> str | None:
    return STORE.url(team_id, major) if STORE is not None else None


def sha_for(team_id, major: str | None = None) -> str | None:
    return STORE.sha_for(team_id, major) if STORE is not None else None


class LogoError(ValueError):
    """A source that gives no logo. ``str()`` is the short code (see ``_kind``); ``detail`` says
    what was found, for the log line."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code, self.detail = code, detail


# ------------------------------------------------------------------ checks
def allowed_url(url: Any) -> bool:
    """https on an HLTV host, no user, password or port; the same rule as safeLogo() in app.js."""
    if not isinstance(url, str) or not 0 < len(url) <= 2048 or any(c.isspace() or ord(c) < 32 for c in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (parts.scheme == "https" and port is None and parts.username is None and parts.password is None
            and "@" not in parts.netloc and any(host == h or host.endswith("." + h) for h in HOSTS))


def _text_head(data: bytes, limit: int = 65536) -> str | None:
    """The start of the file as text, or None when it is binary."""
    chunk = data[:limit]
    if chunk.startswith((b"\xff\xfe", b"\xfe\xff")):
        return chunk.decode("utf-16", errors="replace")
    if b"\x00" in chunk:
        return None
    text = chunk.decode("utf-8", errors="replace")
    return None if text.count("\ufffd") > max(8, len(text) // 50) else text


def _ftyp_brands(data: bytes) -> list[bytes]:
    """Major and compatible brands of an ISO media file (AVIF, HEIF)."""
    size = int.from_bytes(data[:4], "big")
    end = min(max(size, 16), 64, len(data))
    return [data[8:12]] + [data[i:i + 4] for i in range(16, end - 3, 4)]


def sniff(data: bytes) -> str:
    """The format of a downloaded file, told from its bytes: svg, png, jpeg, gif, webp, avif,
    bmp, ico (pictures), gzip (maybe .svgz), heif, jxl, tiff (pictures the bot does not draw),
    html, xml, json, text, blank or unknown."""
    head = data[:16]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp":
        brands = _ftyp_brands(data)
        if b"avif" in brands or b"avis" in brands:
            return "avif"
        return "heif" if set(brands) & {b"heic", b"heix", b"hevc", b"heim", b"heis", b"mif1", b"msf1"} else "unknown"
    if head[:2] == b"BM":
        return "bmp"
    if head[:4] in (b"\x00\x00\x01\x00", b"\x00\x00\x02\x00"):
        return "ico"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if head[:2] == b"\xff\x0a" or head[:12] == b"\x00\x00\x00\x0cJXL \r\n\x87\n":
        return "jxl"
    if head[:2] == b"\x1f\x8b":
        return "gzip"
    text = _text_head(data)
    if text is None:
        return "unknown"
    lower = text.lstrip("\ufeff \t\r\n").lower()
    if not lower:
        return "blank"
    at_svg = lower.find("<svg")
    at_html = min([p for p in (lower.find("<!doctype html"), lower.find("<html"), lower.find("<head"),
                               lower.find("<body")) if p >= 0], default=-1)
    if lower.startswith("<") and at_svg >= 0 and (at_html < 0 or at_svg < at_html):
        return "svg"
    if at_html >= 0:
        return "html"
    if lower[0] in "{[":
        return "json"
    return "xml" if lower.startswith("<") else "text"


def looks_svg(data: bytes) -> bool:
    return sniff(data) == "svg"


_TITLE = re.compile(r"<title[^>]*>(.*?)</title", re.I | re.S)
_CHALLENGE = ("just a moment", "cf-browser-verification", "challenge-platform", "cf_chl_opt",
              "attention required", "enable javascript and cookies")


def _printable(text: str, limit: int) -> str:
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _title(data: bytes) -> str:
    match = _TITLE.search(_text_head(data) or "")
    return _printable(match.group(1), 60) if match else ""


def _size(n: int) -> str:
    return f"{n} Б" if n < 1024 else f"{n / 1024:.1f} КБ".replace(".", ",")


# ---------------------------------------------------------------------- SVG
SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
XML_NS = "http://www.w3.org/XML/1998/namespace"
MAX_DEPTH = 64                    # nesting of SVG elements (a logo has a few levels)
MAX_ELEMENTS = 20000
MAX_ENTITIES = 64
_DROP = {"script", "foreignObject", "iframe", "object", "embed", "audio", "video", "canvas", "handler", "listener"}
_DOCTYPE = re.compile(r"<!DOCTYPE\b(?:[^\[>]|\[.*?\])*>", re.I | re.S)
_ENTITY = re.compile(r"""<!ENTITY\s+(%\s*)?([^\s>]+)\s+(?:(SYSTEM|PUBLIC)\b|(["'])(.*?)\4)""", re.I | re.S)
_ENTITY_REF = re.compile(r"&(?!(?:#\d+|#x[0-9a-fA-F]+|amp|lt|gt|quot|apos);)([A-Za-z_][\w.\-]*);")
_HTML_ENTITIES = {"nbsp": "&#160;", "copy": "&#169;", "reg": "&#174;", "trade": "&#8482;",
                  "ndash": "&#8211;", "mdash": "&#8212;", "laquo": "&#171;", "raquo": "&#187;"}
_CSS_IMPORT = re.compile(r"@import\b[^;]*;?", re.I)
_CSS_URL = re.compile(r"""url\(\s*(["']?)(.{0,4096}?)\1\s*\)""", re.I | re.S)
_DATA_URI = re.compile(r"data:([\w.+\-]+/[\w.+\-]+)((?:;[\w\-]+=[\w.\-]+)*);base64,([A-Za-z0-9+/=\s]*)\Z", re.I | re.S)
_MIME = {"png": "image/png", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}


ET.register_namespace("", SVG_NS)          # the cleaned file keeps plain <svg>, <path> … and xlink:href
ET.register_namespace("xlink", XLINK_NS)


def _local(name: Any) -> str:
    return name.rsplit("}", 1)[-1] if isinstance(name, str) else ""


def _clean_css(text: str) -> str | None:
    """CSS with @import rules gone and every url() outside the file set to none; None when it
    uses escapes (they could hide either)."""
    if "\\" in text:
        return None
    text = _CSS_IMPORT.sub("", text)
    return _CSS_URL.sub(lambda m: m.group(0) if m.group(2).strip().startswith("#") else "none", text)


def _embedded(value: str) -> str | None:
    """A data: URI with a PNG, JPEG, GIF or WebP picture, rewritten with the type its bytes have,
    else None. resvg treats any other type (or a picture that is really an SVG) as an SVG
    document, and that one could name a local file."""
    match = _DATA_URI.match(value.strip())
    if not match:
        return None
    try:
        raw = base64.b64decode("".join(match.group(3).split()), validate=True)
    except (binascii.Error, ValueError):
        return None
    kind = sniff(raw)
    if kind not in _MIME:
        return None
    too_big = _too_big(raw)
    if too_big:
        # 1.4.1 MED-02: resvg decodes an embedded picture at its full size (a 38-byte WebP of
        # 16383×16383 asks for a gigabyte). The whole SVG is refused: without that picture it would
        # draw a different logo; the ready picture is asked for instead (_download).
        raise LogoError("svg", too_big)
    return f"data:{_MIME[kind]};base64," + base64.b64encode(raw).decode("ascii")


def _too_big(raw: bytes) -> str | None:
    """Why an embedded picture is too large to draw, from its header (nothing is decoded), else None."""
    import warnings
    from PIL import Image
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as picture:
                width, height = picture.size
    except Image.DecompressionBombError:
        return "встроенная картинка слишком большая"
    except Exception:
        return None                       # unreadable header: resvg skips such a picture, as before
    if width * height > MAX_SOURCE_PIXELS:
        side = int(MAX_SOURCE_PIXELS ** 0.5)
        return f"встроенная картинка {width}×{height} больше {side}×{side}"
    return None


def _resolve_doctype(text: str) -> str:
    """The SVG without its DOCTYPE. Plain entities of the internal subset (Adobe Illustrator
    declares its namespace URIs that way) are written out; an entity that names a file or another
    entity, and a parameter entity, refuse the file (external entities, «billion laughs»). A few
    HTML entities (&nbsp; and the like, which XML does not know) become character references."""
    match = _DOCTYPE.search(text)
    found: dict[str, str] = {}
    for percent, name, external, _, value in _ENTITY.findall(match.group(0) if match else ""):
        if percent or external or "&" in value or "%" in value or "<" in value:
            raise LogoError("svg", "сущность в DOCTYPE")
        found[name] = value
    if len(found) > MAX_ENTITIES:
        raise LogoError("svg", "слишком много сущностей")
    body = text[:match.start()] + text[match.end():] if match else text

    def entity(m: re.Match) -> str:
        name = m.group(1)
        if name in found:
            return _escape(found[name])
        return _HTML_ENTITIES.get(name, m.group(0))
    return _ENTITY_REF.sub(entity, body)


def _escape(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;").replace("'", "&apos;")


_ENCODING = re.compile(rb"""\s*<\?xml[^>]*?encoding\s*=\s*["']([A-Za-z0-9._\-]{1,40})["']""")


def _decode(data: bytes) -> str:
    """The SVG file as text: UTF-16 by its byte order mark, else the encoding its XML declaration
    names, else UTF-8 (a byte that does not decode becomes U+FFFD)."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    match = _ENCODING.match(data.lstrip(b"\xef\xbb\xbf"))
    codec = match.group(1).decode("ascii").lower() if match else "utf-8"
    if codec.replace("-", "").replace("_", "").startswith(("utf16", "utf32")):
        codec = "utf-8"                                      # no byte order mark: not really UTF-16
    try:
        return data.decode("utf-8-sig" if codec in ("utf-8", "utf8") else codec)
    except (LookupError, ValueError):                    # an unknown codec or bytes it does not take
        return data.decode("utf-8-sig", errors="replace")


def clean_svg(data: bytes) -> str:
    """The SVG as text that cannot reach anything outside itself, ready for resvg.

    resvg draws only what the file holds, but an <image> may name a local file (resvg-py 0.5.0
    draws it). So the file is parsed as XML and rebuilt: scripts, foreign objects and similar
    elements are dropped, every href that is not ``#id`` or an embedded PNG/JPEG/GIF/WebP is
    removed, every CSS url() outside the file becomes ``none`` and @import rules go. Raises
    LogoError("svg") for a file that tries to load another one or is too large or deep, and
    LogoError("svg_xml") for broken XML."""
    if not data or len(data) > MAX_UNPACKED:
        raise LogoError("size")
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", _decode(data).lstrip("\ufeff"))   # decoded already
    text = _resolve_doctype(text)
    if re.search(r"<!(?:DOCTYPE|ENTITY)", text, re.I):
        raise LogoError("svg", "DOCTYPE")                    # one the rule above could not take apart
    if text.count("<") > 2 * MAX_ELEMENTS + 1000:
        raise LogoError("svg", "слишком много элементов")    # before parsing: a tree that size eats the memory
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise LogoError("svg_xml", _printable(str(exc), 80)) from None
    if _local(root.tag) != "svg":
        raise LogoError("svg", "корень не svg")
    # Depth and size first, without recursion.
    count, stack = 0, [(root, 1)]
    while stack:
        node, depth = stack.pop()
        count += 1
        if depth > MAX_DEPTH or count > MAX_ELEMENTS:
            raise LogoError("svg", "слишком глубокий или большой")
        stack.extend((child, depth + 1) for child in node)
    for node in list(root.iter()):
        if not isinstance(node.tag, str):
            continue
        if not node.tag.startswith("{"):
            node.tag = "{%s}%s" % (SVG_NS, node.tag)                 # an SVG without its namespace
        for child in list(node):
            if isinstance(child.tag, str) and _local(child.tag) in _DROP:
                node.remove(child)
        for name in list(node.attrib):
            value = node.attrib[name]
            local = _local(name)
            if local == "href":
                inner = value.strip()
                if inner.startswith("#"):
                    node.attrib[name] = inner
                else:
                    picture = _embedded(inner)
                    if picture is None or _local(node.tag) not in ("image", "feImage"):
                        del node.attrib[name]
                    else:
                        node.attrib[name] = picture
            elif local.lower().startswith("on") or name == f"{{{XML_NS}}}base":
                del node.attrib[name]
            elif local == "style" or "url(" in value.lower() or "@import" in value.lower():
                css = _clean_css(value)
                if css is None:
                    del node.attrib[name]
                else:
                    node.attrib[name] = css
        if _local(node.tag) == "style":
            css = _clean_css("".join(node.itertext()))      # all of its text, also around child elements
            for child in list(node):
                node.remove(child)
            node.text = css or ""
    return ET.tostring(root, encoding="unicode")


def safe_svg(data: bytes) -> str | None:
    """The cleaned SVG text (clean_svg), or None when the file is refused."""
    try:
        return clean_svg(data)
    except LogoError:
        return None


def svg_available() -> bool:
    try:
        import resvg_py  # noqa: F401
        return True
    except ImportError:
        return False


def _render_svg(text: str) -> bytes:
    import resvg_py
    fonts = [str(p) for p in (FONT_DIR / "DejaVuSans.ttf", FONT_DIR / "DejaVuSans-Bold.ttf") if p.is_file()]
    family = {"font_family": "DejaVu Sans", "serif_family": "DejaVu Sans", "sans_serif_family": "DejaVu Sans",
              "cursive_family": "DejaVu Sans", "fantasy_family": "DejaVu Sans", "monospace_family": "DejaVu Sans"} if fonts else {}
    with tempfile.TemporaryDirectory() as empty:   # nothing to resolve relative references against
        return bytes(resvg_py.svg_to_bytes(svg_string=text, width=SIDE, height=SIDE, skip_system_fonts=True,
                                           font_files=fonts or None, resources_dir=empty, **family))


def _gunzip(data: bytes) -> bytes:
    """A gzip-packed file (.svgz), unpacked to at most MAX_UNPACKED bytes."""
    unpack = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = unpack.decompress(data, MAX_UNPACKED + 1)
    except zlib.error:
        raise LogoError("image", "битый gzip") from None
    if len(out) > MAX_UNPACKED or unpack.unconsumed_tail:
        raise LogoError("size", "gzip больше 4 МБ")
    return out


def _turn(orientation):
    """The transpose that puts a JPEG upright by its EXIF orientation (as ImageOps.exif_transpose)."""
    from PIL import Image
    t = Image.Transpose
    return {2: t.FLIP_LEFT_RIGHT, 3: t.ROTATE_180, 4: t.FLIP_TOP_BOTTOM, 5: t.TRANSPOSE, 6: t.ROTATE_270,
            7: t.TRANSVERSE, 8: t.ROTATE_90}.get(orientation)


def _rgba(image):
    try:
        return image.convert("RGBA")
    except ValueError:                                   # 16-bit and float greyscale
        return image.convert("I").point(lambda v: v // 256).convert("L").convert("RGBA")


def to_webp(data: bytes) -> tuple[bytes, int, int]:
    """A source logo as WebP of at most 128×128: (bytes, width, height). The format is told from
    the bytes: SVG (also gzip-packed), PNG, JPEG, GIF, WebP, AVIF, BMP or ICO. Raises LogoError
    (a ValueError) for anything else, a damaged file or an image with no visible pixel."""
    from PIL import Image
    if not data:
        raise LogoError("empty_body")
    if len(data) > MAX_DOWNLOAD:
        raise LogoError("size")
    kind = sniff(data)
    if kind == "gzip":
        data = _gunzip(data)
        kind = sniff(data)
        if kind != "svg":
            raise LogoError("not_image" if kind in ("html", "xml", "json", "text", "blank") else "image", "gzip: " + kind)
    if kind == "svg":
        text = clean_svg(data)
        try:
            data = _render_svg(text)
        except ImportError as exc:
            raise LogoError("no_svg") from exc
        except Exception as exc:
            raise LogoError("svg_render", _printable(str(exc), 80)) from exc
        except BaseException as exc:                   # a panic inside the Rust renderer
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise LogoError("svg_render", type(exc).__name__) from exc
        kind = "png"
    if kind == "html":
        lower = (_text_head(data, 8192) or "").lower()
        raise LogoError("blocked" if any(m in lower for m in _CHALLENGE) else "html")
    if kind in ("xml", "json", "text", "blank"):
        raise LogoError("not_image", kind)
    if kind in ("heif", "jxl", "tiff"):
        raise LogoError("unsupported", kind)
    if kind == "unknown":
        raise LogoError("image", "неизвестный формат")
    Image.init()
    formats = [f for f in RASTER if f in Image.OPEN]
    if kind == "avif" and "AVIF" not in formats:
        raise LogoError("unsupported", "avif: Pillow без AVIF")
    try:
        with Image.open(io.BytesIO(data), formats=formats) as source:
            if source.format not in RASTER:
                raise LogoError("format", str(source.format))
            width, height = source.size
            if not (width > 0 and height > 0) or width * height > MAX_SOURCE_PIXELS:
                raise LogoError("pixels")
            source.seek(0)                                 # the first frame of an animation
            turn = _turn(source.getexif().get(0x0112)) if source.format in ("JPEG", "MPO") else None
            source.draft("RGB", (SIDE * 2, SIDE * 2))      # a large JPEG is decoded at 1/2…1/8 (512 MB host)
            source.load()
            image = _rgba(source)
    except LogoError:
        raise
    except (OSError, SyntaxError, ValueError, EOFError, Image.DecompressionBombError) as exc:
        raise LogoError("image", kind) from exc
    image.thumbnail((SIDE, SIDE), Image.Resampling.LANCZOS)
    if turn is not None:
        image = image.transpose(turn)                      # EXIF orientation of a photo-like JPEG
    if image.getchannel("A").getbbox() is None:
        raise LogoError("empty")                           # nothing visible: no logo
    best = b""
    # 1.4.0 fix 7: method 4 instead of 6. The two encodes at method 6 took 60–800 ms of CPU per logo
    # (5–70 ms at 4, files within 3%, lossless pixels the same); on 0.2 vCPU six logos per update
    # held the bot for seconds.
    for options in ({"lossless": True, "method": 4}, {"quality": 90, "method": 4}):
        buf = io.BytesIO()
        image.save(buf, format="WEBP", **options)
        if not best or len(buf.getvalue()) < len(best):
            best = buf.getvalue()
    with Image.open(io.BytesIO(best)) as check:
        check.load()
        if check.format != "WEBP" or check.size != image.size:
            raise LogoError("webp")
    return best, image.width, image.height


KINDS = {"svg": "svg_refused", "svg_xml": "damaged", "size": "too_large", "pixels": "too_large",
         "format": "not_image", "not_image": "not_image", "html": "html_page", "blocked": "blocked",
         "unsupported": "unsupported_format", "empty": "empty", "empty_body": "empty_response",
         "image": "damaged", "webp": "damaged", "svg_render": "damaged", "no_svg": "svg_missing"}
SVG_CODES = ("svg", "svg_xml", "svg_render", "no_svg", "empty")      # an SVG that gave no picture here

# The converting process (1.4.1 MED-02): sets its own limits before it reads the file, so nothing of
# the file is decoded without them; when memory runs out the kernel stops this process first.
_CHILD = """
import base64, json, sys
cpu, memory, root, svg = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4] == "1"
try:
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
except (ImportError, ValueError, OSError):
    pass
try:
    with open("/proc/self/oom_score_adj", "w") as f:
        f.write("1000")
except OSError:
    pass
for extra in json.loads(sys.argv[5]) if len(sys.argv) > 5 else ():
    if extra not in sys.path:
        sys.path.append(extra)
sys.path.insert(0, root)
data = sys.stdin.buffer.read()
try:
    import bot.team_logos as logos
    if not svg:
        def no_svg(text):
            raise ImportError("resvg-py")
        logos._render_svg = no_svg
    try:
        webp, width, height = logos.to_webp(data)
        out = {"webp": base64.b64encode(webp).decode("ascii"), "width": width, "height": height}
    except logos.LogoError as exc:
        out = {"code": exc.code, "detail": exc.detail}
except MemoryError:
    out = {"code": "memory"}
except ImportError as exc:
    out = {"code": "missing", "detail": exc.name or ""}
sys.stdout.write(json.dumps(out))
"""


def _package_paths() -> list[str]:
    """1.5.1 (FA-34, Xel's A25): the folders the bot itself imports packages from. The converting
    process runs isolated (``-I``: no PYTHONPATH, no user site, no current folder) and found no
    Pillow or resvg-py that were installed outside the bot's environment (``pip install --user``):
    every logo failed with «рисование прервано: код 1». It now gets these folders, the same packages
    as the bot, and a package it still cannot import is named in the reason."""
    return [p for p in sys.path if p and os.path.isdir(p)]


_MISSING_TOLD: set[str] = set()


def _missing_once(name: str) -> None:
    if name not in _MISSING_TOLD:
        _MISSING_TOLD.add(name)
        log.warning("Логотипы: процесс рисования не видит пакет %s. Установите зависимости в виртуальное "
                    "окружение бота (start.bat, start.sh или Docker), не через pip install --user", name)


def _stopped(returncode: int) -> str:
    """Why the converting process ended without an answer, in the words of the log and /logotest."""
    names = {getattr(signal, "SIGXCPU", None): f"лимит {CONVERT_CPU} с процессора",
             getattr(signal, "SIGKILL", None): "процесс остановлен (память)",
             getattr(signal, "SIGABRT", None): "не хватило памяти",
             getattr(signal, "SIGSEGV", None): "сбой декодера"}
    return names.get(-returncode) or f"код {returncode}"


def _child_env() -> dict[str, str]:
    """Only what the converting process needs: none of the bot's tokens or keys."""
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT", "PICKEM_FONT_DIR")}
    env["MALLOC_ARENA_MAX"] = "2"                      # fewer reserved malloc arenas under the address limit
    return env


def convert(data: bytes, svg: bool = True) -> tuple[bytes, int, int]:
    """to_webp in a separate process with hard limits (1.4.1 MED-02): (bytes, width, height) of the
    WebP, or LogoError. ``svg``: whether SVG can be drawn here (TeamLogos.svg). Blocks until the
    process has ended (call it in a worker thread); one process at a time."""
    if not data:
        raise LogoError("empty_body")
    if len(data) > MAX_DOWNLOAD:
        raise LogoError("size")
    failed = "svg_render" if sniff(data) in ("svg", "gzip") else "image"
    with _CONVERTING:
        try:
            run = subprocess.run([sys.executable, "-I", "-c", _CHILD, str(CONVERT_CPU), str(CONVERT_MEMORY),
                                  str(ROOT), "1" if svg else "0", json.dumps(_package_paths())],
                                 input=data, capture_output=True, timeout=CONVERT_WALL, env=_child_env())
        except subprocess.TimeoutExpired:            # the process is killed and reaped by run()
            raise LogoError(failed, f"рисование прервано: дольше {CONVERT_WALL} с") from None
        except OSError as exc:
            raise LogoError(failed, f"процесс рисования не запущен ({type(exc).__name__})") from None
    if run.returncode:
        raise LogoError(failed, "рисование прервано: " + _stopped(run.returncode))
    try:
        out = json.loads(run.stdout)
        if out.get("code") is None:
            webp, width, height = base64.b64decode(out["webp"], validate=True), int(out["width"]), int(out["height"])
    except (ValueError, KeyError, TypeError, AttributeError):
        raise LogoError(failed, "рисование прервано: нет ответа") from None
    code = out.get("code")
    if code == "memory":
        raise LogoError(failed, "рисование прервано: не хватило памяти")
    if code == "missing":
        name = _printable(str(out.get("detail") or "?"), 40)
        _missing_once(name)
        raise LogoError(failed, f"процесс рисования не видит пакет {name}: установите зависимости в окружение бота (.venv)")
    if code is not None:
        raise LogoError(code if code in KINDS else failed, _printable(str(out.get("detail") or ""), 120))
    # What the process sent is checked here too: a WebP of at most 128×128, of the size it named.
    from PIL import Image
    try:
        with Image.open(io.BytesIO(webp), formats=["WEBP"]) as check:
            if check.size != (width, height) or not (0 < width <= SIDE and 0 < height <= SIDE):
                raise LogoError("webp")
            check.load()
    except LogoError:
        raise
    except Exception:
        raise LogoError("webp") from None
    return webp, width, height


def _kind(exc: BaseException) -> str:
    text = str(exc)
    if isinstance(exc, ValueError):
        return KINDS.get(getattr(exc, "code", text), "convert")
    code = re.search(r"HTTP (\d{3})", text)
    if code:
        return "http_" + code.group(1)
    if "большой" in text:
        return "too_large"
    if "перенаправлен" in text:
        return "redirect"
    if "не разрешён" in text:
        return "not_allowed"
    if "пауза" in text:
        return "paused"
    if "другой команды" in text:
        return "wrong_page"
    if "проверка доступа" in text or "пустой ответ" in text:
        return "blocked"
    if "структура" in text:
        return "page_changed"
    return "network"


def _detail(data: bytes | None, exc: BaseException) -> str:
    """What HLTV sent, for the log line: Content-Type, size, recognised format (with the page
    title for HTML), the reason found and the host that answered."""
    bits = []
    if data is not None:
        ctype = getattr(data, "content_type", "")
        bits.append(_printable(ctype, 60) if ctype else "без Content-Type")
        bits.append(_size(len(data)))
        kind = sniff(data) if data else "пусто"
        title = _title(data) if kind == "html" else ""
        bits.append(kind + (f" «{title}»" if title else ""))
    detail = getattr(exc, "detail", "")
    if detail and detail not in bits:
        bits.append(_printable(detail, 80))
    headers = getattr(data, "headers", None) if data is not None else None
    for name in ("cf-mitigated", "server", "retry-after"):       # 1.4.0 fix 7: a refusal's own words
        if isinstance(headers, dict) and headers.get(name):
            bits.append(f"{name}: {_printable(str(headers[name]), 40)}")
    host = urlsplit(getattr(data, "url", "") or "").hostname if data is not None else None
    if host:
        bits.append(host)
    return ", ".join(bits)


def _team_rows(stages: Iterable[Any]) -> Iterable[tuple[int | None, str | None, str, str | None]]:
    """1.4.0 fix 7: (team id or None, logo URL, name, slug) of every roster team, also those
    without an HLTV number, from StageData objects or archived dicts."""
    for stage in stages:
        teams = stage.get("teams") if isinstance(stage, dict) else stage.teams
        for team in teams or []:
            if isinstance(team, dict):
                tid, logo, name, slug = team.get("id"), team.get("logo"), team.get("name"), team.get("slug")
            else:
                tid, logo, name, slug = team.id, team.logo, team.name, team.slug
            yield ((tid if type(tid) is int and 0 < tid < 2 ** 31 else None), logo, str(name or ""),
                   slug if isinstance(slug, str) else None)


def _by_number(hltv, team_id: int) -> str | None:
    by_number = getattr(hltv, "static_logo_url", None)
    return by_number(team_id) if callable(by_number) else None


def _teams(stages: Iterable[Any]) -> Iterable[tuple[int, str | None, str]]:
    """(team id, logo URL, name) of every roster team, from StageData objects or archived dicts."""
    for stage in stages:
        teams = stage.get("teams") if isinstance(stage, dict) else stage.teams
        for team in teams or []:
            tid, logo, name = ((team.get("id"), team.get("logo"), team.get("name")) if isinstance(team, dict)
                               else (team.id, team.logo, team.name))
            if type(tid) is int and 0 < tid < 2 ** 31:
                yield tid, logo, str(name or "")


# ------------------------------------------------------------------- store
class TeamLogos:
    """Index of the stored logos (in memory), the downloads and the WebP bytes cache."""

    def __init__(self, db, current: Callable[[], str], clock: Callable[[], float] = time.time):
        self.db = db
        self.current = current                  # key of the running Major
        self.clock = clock
        self.rows: dict[int, dict[str, tuple[str, int]]] = {}     # team id -> {major: (sha, fetched_at)}
        self.first: dict[str, int] = {}                           # major -> its first stored logo
        self.when: dict[str, float] = {}                          # archived major -> end (or start) time
        self.archived: list[tuple[str, int, str]] = []            # (major, team id, URL), newest Major first
        self.archive_mark: tuple | None = None
        self.retry: dict[tuple[str, int], tuple[int, float, str, str]] = {}   # failures, next try, URL, kind
        # 1.4.0 fix 7: each address on its own retry schedule, the HLTV team pages read, and why a
        # team of the running Major still has no logo (admin panel; the log gets each new reason once).
        self.tries: dict[str, tuple[int, float, str]] = {}                    # URL -> failures, next try, kind
        self.pages: dict[int, tuple[int, float, str]] = {}                    # team id -> failures, next read, kind
        self.reasons: dict[tuple[str, int], tuple[str, str, float]] = {}      # (major, team id) -> code, kind, next try
        self.logged: dict[str, str] = {}
        self.cache: OrderedDict[str, bytes] = OrderedDict()
        self.images = 0
        self.svg = svg_available()
        self.stats: dict[str, Any] = {"downloaded": 0, "failed": 0, "last_run": None, "last_error": None}
        self._lock = asyncio.Lock()

    async def load(self) -> None:
        rows = await self.db._q("SELECT major, team_id, sha, fetched_at FROM team_logos")
        # Release v1.0 (BUG-53): a logo counts as stored only when its image is there and matches its
        # hash. A missing or damaged one is left out, so the store downloads it again (candidates) and
        # the database replaces it (db.add_team_logo); before, it counted as loaded for good and was
        # never shown (image() refused it) nor downloaded again.
        images = await self.db._q("SELECT sha, data FROM logo_images")
        good = await asyncio.to_thread(lambda: {r[0] for r in images if r[1] is not None
                                               and hashlib.sha256(bytes(r[1])).hexdigest() == r[0]})
        self.rows, self.first = {}, {}
        damaged = 0
        for r in rows:
            if r["sha"] not in good:
                damaged += 1
                continue
            self._remember(r["major"], int(r["team_id"]), r["sha"], int(r["fetched_at"]))
        if damaged:
            log.warning("Логотипы команд: изображений нет в базе или они повреждены: %d; они будут скачаны заново",
                        damaged)
        self.images = len(images)
        await self._load_archive()

    def _remember(self, major: str, team_id: int, sha: str, at: int) -> None:
        self.rows.setdefault(team_id, {}).setdefault(major, (sha, at))
        self.first[major] = min(self.first.get(major, at), at)

    async def _load_archive(self) -> None:
        """Logo URLs of archived Majors (their frozen snapshots), read again only when the archive changes."""
        mark = tuple((await self.db._q("SELECT count(*), coalesce(max(archived_at), 0) FROM archive_majors"))[0])
        if mark == self.archive_mark:
            return
        when, found = {}, []
        for r in await self.db._q("SELECT major, start_at, end_at, archived_at, CAST(snapshot AS BLOB) AS snapshot FROM archive_majors"):
            when[r["major"]] = float(r["end_at"] or r["start_at"] or r["archived_at"] or 0)
            try:
                # 1.4.1 (ARC-04): the text is read as bytes (a damaged value that is not UTF-8 would
                # raise in the driver and no stored logo at all would be loaded) and any damage of
                # one archived snapshot costs only that Major's addresses.
                stages = (json.loads(r["snapshot"]).get("stages") or {}).values()
                found += [(r["major"], tid, url) for tid, url, _ in _teams(stages) if allowed_url(url)]
            except (ValueError, AttributeError, TypeError, RecursionError):
                continue
        self.when, self.archive_mark = when, mark
        self.archived = sorted(found, key=lambda c: -when.get(c[0], 0))

    # -------------------------------------------------------------- lookup
    def _time(self, major: str) -> float:
        if major == self.current():
            return self.clock()
        if major in self.when:
            return self.when[major]
        return float(self.first.get(major, self.clock()))

    def sha_for(self, team_id, major: str | None = None) -> str | None:
        """This Major's logo of the team, else the same team id's logo from the nearest other Major."""
        if type(team_id) is not int or team_id <= 0:
            return None
        found = self.rows.get(team_id)
        if not found:
            return None
        major = major or self.current()
        if major in found:
            return found[major][0]
        ref = self._time(major)
        best = min(found, key=lambda m: (abs(self._time(m) - ref), -self._time(m)))
        return found[best][0]

    def url(self, team_id, major: str | None = None) -> str | None:
        sha = self.sha_for(team_id, major)
        return f"{URL_PREFIX}{sha}.webp" if sha else None

    async def image(self, sha: Any) -> bytes | None:
        """WebP bytes of one stored logo (checked against its hash), or None."""
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            return None
        if sha in self.cache:
            self.cache.move_to_end(sha)
            return self.cache[sha]
        rows = await self.db._q("SELECT data FROM logo_images WHERE sha=?", (sha,))
        data = bytes(rows[0][0]) if rows and rows[0][0] is not None else None
        if data is None or hashlib.sha256(data).hexdigest() != sha:
            self._forget(sha)
            return None
        self.cache[sha] = data
        while len(self.cache) > CACHE:
            self.cache.popitem(last=False)
        return data

    def _forget(self, sha: str) -> None:
        """Release v1.0 (BUG-53): an image found missing or damaged after the start: the logos that
        point at it count as not stored, so the next update downloads them again."""
        gone = 0
        for majors in self.rows.values():
            for major in [m for m, (s, _) in majors.items() if s == sha]:
                del majors[major]
                gone += 1
        if gone:
            log.warning("Логотип команды повреждён в базе (%d записей); будет скачан заново", gone)

    async def images_for(self, refs: dict[str, Any]) -> dict[str, bytes]:
        """WebP bytes for the «webp» references of a picture payload (bot/sharing.py)."""
        out = {}
        for ref in (refs or {}).values():
            sha = ref.get("webp") if isinstance(ref, dict) else None
            if sha and sha not in out:
                data = await self.image(sha)
                if data:
                    out[sha] = data
        return out

    # ----------------------------------------------------------- download
    def candidates(self, snapshot) -> list[tuple[str, int, str]]:
        """(major, team id, URL) still without a stored logo: this Major's teams first, then archived Majors."""
        current = snapshot.key or self.current()
        seen, out = set(), []
        for major, tid, url in ([(current, tid, url) for tid, url, _ in _teams(snapshot.stages.values())]
                                + self.archived):
            if (major, tid) in seen or not allowed_url(url) or major in self.rows.get(tid, {}):
                continue
            seen.add((major, tid))
            out.append((major, tid, url))
        return out

    def due(self, major: str, team_id: int, url: str, now: float) -> bool:
        state = self.retry.get((major, team_id))
        return state is None or state[2] != url or now >= state[1]

    def _todo(self, snapshot) -> list[tuple[str, int, str | None, str, str | None]]:
        """1.4.0 fix 7: (major, team id, URL from the data or None, name, slug) of every team still
        without a stored logo: this Major's teams first, also those whose data has no address (the
        store finds one), then archived Majors (their own addresses only)."""
        current = snapshot.key or self.current()
        found: dict[tuple[str, int], list] = {}
        for tid, url, name, slug in _team_rows(snapshot.stages.values()):
            if tid is None or current in self.rows.get(tid, {}):
                continue
            row = found.get((current, tid))
            if row is None:
                found[(current, tid)] = [current, tid, url if allowed_url(url) else None, name, slug]
            else:                                          # the same team in a later stage
                row[2] = row[2] or (url if allowed_url(url) else None)
                row[4] = row[4] or slug
        for major, tid, url in self.archived:
            if (major, tid) not in found and major not in self.rows.get(tid, {}):
                found[(major, tid)] = [major, tid, url, "", None]
        return [tuple(row) for row in found.values()]

    def addresses(self, hltv, team_id: int, url: str | None, name: str = "", live: bool = True) -> list[str]:
        """1.4.0 fix 7: every address to try for a team's logo, in order: the one in the Major's
        data, the others HLTV's pages showed for the team (``hltv.directory``, the team page
        included), and last HLTV's address by the team number. An archived Major keeps its own."""
        found = [url] if allowed_url(url) else []
        if not live:
            return found
        directory = getattr(hltv, "directory", None)
        entry = directory.find(name, team_id) if directory is not None else None
        for extra in (entry.logos if entry is not None else ()):
            if allowed_url(extra) and extra not in found:
                found.append(extra)
        by_number = getattr(hltv, "static_logo_url", None)
        extra = by_number(team_id) if callable(by_number) else None
        if allowed_url(extra) and extra not in found:
            found.append(extra)
        return found

    def _paused(self, hltv, url: str | None, now: float) -> bool:
        """Whether a logo at `url` (any logo when None) must wait for HLTV (hltv.image_paused;
        an older client: its one pause)."""
        check = getattr(hltv, "image_paused", None)
        if callable(check):
            return bool(check(url, now))
        return getattr(hltv, "cooldown_until", 0) > now

    def _url_due(self, url: str, now: float) -> bool:
        state = self.tries.get(url)
        return state is None or now >= state[1]

    def _failed(self, major: str, team_id: int, url: str, kind: str) -> None:
        prev = self.tries.get(url)
        failures = prev[0] if prev else 0
        wait = RETRY[-1] if kind == "svg_missing" else RETRY[min(failures, len(RETRY) - 1)]
        self.tries[url] = (failures + 1, self.clock() + wait, kind)
        while len(self.tries) > TRIES:
            self.tries.pop(next(iter(self.tries)))
        self.retry[(major, team_id)] = (failures + 1, self.clock() + wait, url, kind)

    async def _download(self, hltv, url: str) -> tuple[bytes, int, int]:
        """One logo as WebP (to_webp). The bot asks for the original (SVG or PNG); when an SVG
        cannot be drawn here, it asks once more for a ready picture, which an image CDN may make
        from the SVG. A LogoError carries the answer it is about in ``data`` (for the log)."""
        first = ACCEPT if self.svg else ACCEPT_RASTER
        data = await hltv.fetch_image(url, accept=first)
        try:
            return await asyncio.to_thread(convert, data, self.svg)     # 1.4.1 MED-02: in its own process
        except LogoError as exc:
            exc.data = data
            if (first == ACCEPT_RASTER or exc.code not in SVG_CODES or sniff(data) not in ("svg", "gzip")
                    or self._paused(hltv, url, self.clock())):
                raise
            svg_error = exc
        try:
            data = await hltv.fetch_image(url, accept=ACCEPT_RASTER)
        except Exception:
            raise svg_error from None                      # the reason that matters is the SVG's
        if sniff(data) in ("svg", "gzip"):
            raise svg_error                                # the same SVG again: its own reason stands
        try:
            return await asyncio.to_thread(convert, data, self.svg)
        except LogoError as exc:
            exc.data = data
            raise

    async def _team_page(self, hltv, team_id: int, slug: str | None, name: str) -> None:
        """1.4.0 fix 7: read the team's HLTV page for its logo addresses (they go to hltv.directory).
        Quiet: a refusal does not pause the data updates. Again after 6 hours, or on the retry
        schedule after a failure."""
        now = self.clock()
        try:
            await hltv.fetch_team_logos(team_id, slug)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            kind = _kind(exc)
            prev = self.pages.get(team_id)
            failures = prev[0] if prev else 0
            self.pages[team_id] = (failures + 1, self.clock() + RETRY[min(failures, len(RETRY) - 1)], kind)
            if not prev or prev[2] != kind:
                log.info("Страница команды %s (%s) на HLTV не прочитана: %s", team_id, _printable(name, 40), kind)
            return
        self.pages[team_id] = (0, now + RETRY[-1], "")

    def _reason(self, major: str, team_id: int, name: str, code: str, kind: str = "", at: float = 0) -> None:
        """1.4.0 fix 7: why a team of the running Major still has no logo (admin panel), written to
        the log once for each new reason."""
        self.reasons[(major, team_id)] = (code, kind, at)
        while len(self.reasons) > REASONS:
            self.reasons.pop(next(iter(self.reasons)))
        mark = f"{code}:{kind}"
        if code == "no_address" and self.logged.get(f"{major}:{team_id}") != mark:
            self.logged[f"{major}:{team_id}"] = mark     # a failed address has its own line (sync)
            log.info("Логотип команды %s (%s, %s): на страницах HLTV нет адреса логотипа%s", team_id,
                     _printable(name, 40), major, f" ({kind})" if kind else "")

    async def sync(self, snapshot, hltv, limit: int = PER_RUN) -> int:
        """Download up to `limit` missing logos; returns how many were stored. Called by the
        updater after a data update; never from a page, the archive views or a picture.

        1.4.0 fix 7: every address known for a team is tried (``addresses``), each on its own retry
        schedule; a team with no address left reads its HLTV team page first (at most
        PAGES_PER_RUN pages per update); the pause of HLTV's pages no longer stops logos on the
        image hosts (``_paused``); each team still without a logo gets a reason (``status``)."""
        if self._lock.locked():
            return 0
        async with self._lock:
            now = self.clock()
            self.stats["last_run"] = int(now)
            current = snapshot.key or self.current()
            self._note_unnumbered(snapshot, current)
            if not hasattr(hltv, "fetch_image") or self._paused(hltv, None, now):
                return 0
            await self._load_archive()
            stored = attempts = 0
            pages = PAGES_PER_RUN
            for major, tid, url, name, slug in self._todo(snapshot):
                live = major == current
                if attempts >= limit or self._paused(hltv, None, self.clock()):
                    if live:
                        self._reason(major, tid, name, "paused" if attempts < limit else "queued")
                    continue
                urls = self.addresses(hltv, tid, url, name, live)
                by_number = urls[-1] if live and urls and urls[-1] == _by_number(hltv, tid) else None
                if (live and pages and callable(getattr(hltv, "fetch_team_logos", None)) and self._page_due(tid, now)
                        and not any(self._url_due(u, now) for u in urls if u != by_number)
                        and not self._paused(hltv, HLTV_PAGE, now)):
                    pages -= 1
                    await self._team_page(hltv, tid, slug, name)
                    urls = self.addresses(hltv, tid, url, name, live)
                due = [u for u in urls if self._url_due(u, now)]
                done = waiting = False
                for u in due:
                    if attempts >= limit:
                        break
                    if self._paused(hltv, u, self.clock()):
                        waiting = True                     # an address on the pages' host while they pause
                        continue
                    attempts += 1
                    try:
                        webp, width, height = await self._download(hltv, u)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        kind = _kind(exc)
                        self._failed(major, tid, u, kind)
                        self.stats["failed"] += 1
                        self.stats["last_error"] = kind
                        answer = getattr(exc, "data", None)
                        detail = _detail(answer if answer is not None else getattr(exc, "answer", None), exc)
                        log.info("Логотип команды %s (%s) не загружен: %s%s", tid, major, kind,
                                 f" ({detail})" if detail else "")
                        if self._paused(hltv, None, self.clock()):
                            break                          # HLTV asked for a pause: try later
                        continue
                    await self._store(major, tid, webp, width, height)
                    stored += 1
                    done = True
                    break
                if done or not live:
                    continue
                from_pages = [u for u in urls if u != by_number]
                failed = [self.tries[u] for u in from_pages if u in self.tries]    # addresses from the pages that failed
                tried = [self.tries[u] for u in urls if u in self.tries]
                if any(self._url_due(u, self.clock()) and not self._paused(hltv, u, self.clock()) for u in urls):
                    self._reason(major, tid, name, "queued")
                elif failed:                               # an address HLTV's pages gave does not work
                    last = max(failed, key=lambda t: t[1])
                    self._reason(major, tid, name, "failed", last[2], min(t[1] for t in failed))
                elif waiting:                              # its next try waits for HLTV's pause
                    self._reason(major, tid, name, "paused")
                else:                                      # no address on HLTV's pages: why the team page gave none
                    page = self.pages.get(tid)
                    last = max(tried, key=lambda t: t[1]) if tried else (0, 0.0, "")
                    waits = [t[1] for t in tried] + ([page[1]] if page else [])
                    self._reason(major, tid, name, "no_address", (page[2] if page and page[2] else last[2]),
                                 min(waits, default=0.0))
            if stored:
                self.images = (await self.db._q("SELECT count(*) FROM logo_images"))[0][0]
            return stored

    def _page_due(self, team_id: int, now: float) -> bool:
        state = self.pages.get(team_id)
        return state is None or now >= state[1]

    async def _store(self, major: str, team_id: int, webp: bytes, width: int, height: int) -> None:
        sha = hashlib.sha256(webp).hexdigest()
        at = int(self.clock())
        await self.db.add_team_logo(major, team_id, sha, webp, width, height, at)
        self._remember(major, team_id, sha, at)
        self.cache[sha] = webp
        while len(self.cache) > CACHE:
            self.cache.popitem(last=False)
        self.retry.pop((major, team_id), None)
        self.reasons.pop((major, team_id), None)
        self.stats["downloaded"] += 1

    def _note_unnumbered(self, snapshot, major: str) -> None:
        """1.4.0 fix 7: a team of the running Major with no HLTV number cannot get a logo (the store
        keeps logos by team number); written to the log once per team."""
        for tid, _, name, _ in _team_rows(snapshot.stages.values()):
            if tid is None and name and self.logged.get(f"{major}:{name}") != "no_id":
                self.logged[f"{major}:{name}"] = "no_id"
                log.info("Логотип команды %s (%s): в данных нет номера команды HLTV", _printable(name, 40), major)

    # -------------------------------------------------------------- admin
    def status(self, snapshot) -> dict[str, Any]:
        """Which teams of the running Major have a logo (admin panel). 1.4.0 fix 7: ``reasons``
        says for each team without one why (no_id, no_address, queued, paused, failed), with the
        last error kind and the next try."""
        from .logos import registry
        owner = registry()
        names: dict[str, int | None] = {}
        urls: dict[str, bool] = {}
        for stage in snapshot.stages.values():
            for team in stage.teams:
                tid = team.id if type(team.id) is int and 0 < team.id < 2 ** 31 else None
                if names.get(team.name) is None:
                    names[team.name] = tid
                urls[team.name] = urls.get(team.name, False) or allowed_url(team.logo)
        own = stored = 0
        missing = []
        major = snapshot.key or self.current()
        for name, tid in names.items():
            if tid and tid in owner:
                own += 1
            elif tid and self.sha_for(tid, snapshot.key or None):
                stored += 1
            else:
                missing.append(name)
        missing.sort(key=str.casefold)
        reasons = []
        for name in missing[:24]:
            tid = names[name]
            if tid is None:
                code, kind, at = "no_id", "", 0.0
            else:
                code, kind, at = self.reasons.get((major, tid)) or ("queued" if urls.get(name) else "no_address", "", 0.0)
            reasons.append({"name": name, "code": code, "kind": kind, "next": int(at) if at else 0})
        return {"teams": len(names), "with_logo": own + stored, "own": own, "stored": stored,
                "missing": missing[:24], "missing_count": len(missing),
                "images": self.images, "retrying": len(self.retry), "last_error": self.stats["last_error"],
                "svg": self.svg, "reasons": reasons}
