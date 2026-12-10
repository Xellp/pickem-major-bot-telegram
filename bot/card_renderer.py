"""Deterministic pure Pillow forecast rendering; no network or disk writes.

v1.3.2 «Графит»: the picture repeats the share card of the Mini App
(.share-snapshot): raised surface with an amber top edge, title and status
pill in one row, forecast block with team chips, outcome and snapshot time.

Glyphs: the only font is DejaVu Sans (fonts-dejavu-core in the image). Text the
font cannot draw — emoji, flags, CJK and other scripts outside DejaVu — is left
out of the picture predictably (see drawable()); an author name with nothing
drawable left becomes «Игрок». The text format and the caption keep the full
name. Nothing is replaced by missing-glyph boxes.
"""
from __future__ import annotations
from datetime import datetime
from io import BytesIO
from . import perf
import base64
import json
import logging
import os
import select
import signal
import subprocess
import sys
import threading
import time
from zoneinfo import ZoneInfo
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps
from pathlib import Path
from .compact import zone_label
from .logos import check_png
import unicodedata
import hashlib
import re

log = logging.getLogger(__name__)

ASSET_DIR=Path(__file__).resolve().parent/"share_logos"
def logo_dirs():
    """Release v1.0 (BUG-120): the owner's folder next to the database first (logos.owner_dir), then
    ASSET_DIR; an update replaces bot/ as a whole, the owner's folder stays."""
    from .logos import owner_dir
    return [owner_dir(),ASSET_DIR]
def asset_digest():
    # Immutable deployment assets, at most 128 individually bounded files.
    h=hashlib.sha256();drawn=False;seen=set()
    for folder in logo_dirs():
        try:
            for path in sorted(folder.glob("*.png"))[:128]:
                if path.name in seen:continue
                if re.fullmatch(r"[1-9][0-9]{0,9}\.png",path.name) and not path.is_symlink() and path.stat().st_size<=256*1024:
                    data=path.read_bytes()
                    # v1.4.0: a damaged file is never drawn, so it does not count either.
                    if not check_png(data):continue
                    h.update(path.name.encode());h.update(data);drawn=True;seen.add(path.name)
        except OSError:pass
    # v1.3.2 fix 2 draws approved logos on a white tile: cards that hold a logo change, so
    # they get a new version. Without approved files nothing changed and the version stays.
    if drawn:h.update(b"white-tile")
    return h.hexdigest()[:12]
# 1.4.0 fix 3: a team without a logo gets the shield emblem instead of initials (graphite-4),
# so no picture drawn with initials is reused from the media cache.
VERSION = "graphite-4-dejavu-"+asset_digest()
WIDTH, MAX_HEIGHT, MAX_BYTES = 1080, 3000, 2*1024*1024
# DejaVu Sans from the Docker image (fonts-dejavu-core). PICKEM_FONT_DIR points to another
# folder with the same two files, for a local test run on Windows or macOS (v1.4.0).
FONT_DIR=Path(os.getenv("PICKEM_FONT_DIR") or "/usr/share/fonts/truetype/dejavu")
# «Графит» dark tokens (webapp/style.css).
APP="#141414"; PANEL="#1E1E1E"; RAISED="#272727"; SUBTLE="#3A3A3A"; BORDER="#454545"
FG="#F3F3F3"; FG2="#C8C8C8"; MUTED="#A5A5A5"; AMBER="#F5A34B"; GREEN="#58D965"; RED="#FF6464"
LOGO_BG="#2A2A2A"; LOGO_BORDER="#4A4A4A"; LOGO_TEXT="#F5C185"
LOGO_TILE="#FFFFFF"  # v1.3.2 fix 2: a real logo sits on a white tile with a graphite ring (.logo)
MONTHS=("янв","фев","мар","апр","мая","июн","июл","авг","сен","окт","ноя","дек")
PAD=48          # outer padding (14 px of the app card × 3, rounded up)
STRIP=9         # amber top edge (3 px × 3)
CHIP_H=78       # team chip height (26 px × 3)
GAP=18          # gap between chips (6 px × 3)


def _font_file(bold):
    return str(FONT_DIR/("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"))


_PROBES={}
_COVER={}


def _covered(ch, bold=False):
    """True when DejaVu has a real glyph for ch (not the missing-glyph box).

    1.4.1 MED-02: the probe font uses the basic layout. With raqm a lone combining mark is drawn
    after a dotted circle, so a mark DejaVu lacks (Devanagari, Bengali, Tamil vowel signs…) no
    longer looked like the box and was kept: a Hindi name became «◌□ □» on the card."""
    key=(ch,bold)
    hit=_COVER.get(key)
    if hit is None:
        probe=_PROBES.get(bold)
        if probe is None:
            f=ImageFont.truetype(_font_file(bold),24,layout_engine=ImageFont.Layout.BASIC)
            probe=_PROBES[bold]=(f,bytes(f.getmask(chr(0x10ffff))))
        hit=bytes(probe[0].getmask(ch))!=probe[1]
        if len(_COVER)<8192:_COVER[key]=hit
    return hit


def drawable(text, bold=False):
    """The text as the picture draws it, deterministic for the bundled font.

    Leaves out characters DejaVu cannot draw (emoji, flags, skin tones, CJK, …),
    joiners, variation selectors and other invisible format characters, and the
    combining marks of a dropped character; collapses whitespace."""
    out=[];kept=False
    for ch in str(text or ""):
        cat=unicodedata.category(ch)
        if ch.isspace():
            out.append(" ");kept=False;continue
        if cat[0]=="C" or 0xFE00<=ord(ch)<=0xFE0F or 0xE0100<=ord(ch)<=0xE01EF:
            continue
        if cat in ("Mn","Me"):
            if kept and _covered(ch,bold):out.append(ch)
            continue
        kept=_covered(ch,bold)
        if kept:out.append(ch)
    return " ".join("".join(out).split())


def card_author(name):
    """Author name exactly as the picture shows it."""
    return drawable(name,True) or "Игрок"


_MASKS={}


def _round_mask(w, h, d, ring):
    """1.4.0 fix 5: the clip of a w×h logo in a round tile of d with a ring of that width: the
    circle (centre and inner edge of the ring), drawn 4x and scaled down for a smooth edge.
    Kept per size, since a card draws up to 16 logos of a few sizes."""
    key=(w,h,d,ring)
    mask=_MASKS.get(key)
    if mask is None:
        r=round(4*(d//2+.5-ring)); mx,my=4*(w//2)+2,4*(h//2)+2
        big=Image.new("L",(4*w,4*h),0)
        ImageDraw.Draw(big).ellipse((mx-r,my-r,mx+r-1,my+r-1),fill=255)
        mask=big.resize((w,h),Image.Resampling.BOX)
        if len(_MASKS)<256:_MASKS[key]=mask
    return mask


def _mix(a, b, t):
    """a over b with opacity t, as CSS color-mix(in srgb, a t, b)."""
    pa=[int(a[i:i+2],16) for i in (1,3,5)];pb=[int(b[i:i+2],16) for i in (1,3,5)]
    return "#%02X%02X%02X"%tuple(round(x*t+y*(1-t)) for x,y in zip(pa,pb))


class _Canvas:
    """Shared drawing helpers for the forecast card and the public cards."""
    def __init__(self, height, background=RAISED):
        self.limit=height
        self.image=Image.new("RGB",(WIDTH,height),background)
        self.draw=ImageDraw.Draw(self.image)
        self.fonts={}
        self.x=PAD;self.right=WIDTH-PAD;self.y=PAD+STRIP
        self.draw.rectangle((0,0,WIDTH,STRIP-1),fill=AMBER)

    def font(self, size, bold=False):
        key=(size,bold)
        if key not in self.fonts:self.fonts[key]=ImageFont.truetype(_font_file(bold),size)
        return self.fonts[key]

    def width(self, text, f):
        return self.draw.textlength(text,font=f)

    def wrap(self, text, f, maxw):
        lines=[];line=""
        # Keep word boundaries if possible, break a single overlong word by character.
        for word in str(text).split():
            add=word if not line else line+" "+word
            if self.width(add,f)<=maxw:line=add;continue
            if line:lines.append(line);line=""
            for ch in word:
                if line and self.width(line+ch,f)>maxw:lines.append(line);line=""
                line+=ch
        if line:lines.append(line)
        return lines or ["—"]

    def need(self, height):
        if self.y+height>self.limit-PAD:raise ValueError("card height")

    def block(self, text, size, color=FG, bold=False, x=None, maxw=None, step=None):
        f=self.font(size,bold);x=self.x if x is None else x
        lines=self.wrap(text,f,maxw or self.right-x)
        step=step or round(size*1.3)
        self.need(step*len(lines))
        for line in lines:
            self.draw.text((x,self.y),line,font=f,fill=color,anchor="lt")
            self.y+=step
        return lines

    def rule(self, before=24, after=24):
        self.y+=before
        self.need(after+3)
        self.draw.rectangle((self.x,self.y,self.right,self.y+2),fill=BORDER)
        self.y+=3+after

    def pill(self, label, kind, x_right, y):
        """Status pill (.pill / .pill.ok); returns its width."""
        f=self.font(30,True);w=int(self.width(label,f))+52
        fill,line,color=(_mix(GREEN,PANEL,.10),_mix(GREEN,RAISED,.45),GREEN) if kind=="ok" else (PANEL,SUBTLE,FG2)
        self.draw.rounded_rectangle((x_right-w,y,x_right,y+60),radius=30,fill=fill,outline=line,width=3)
        self.draw.text((x_right-w//2,y+30),label,font=f,fill=color,anchor="mm")
        return w

    def mark(self, kind, cx, cy, size=30):
        """Check / cross / clock as in the app icons (24-unit viewBox)."""
        s=size/24;p=lambda x,y:(cx+(x-12)*s,cy+(y-12)*s);w=max(3,round(2.2*s))
        if kind=="correct":
            self.draw.line([p(5,12),p(10,17),p(19,7)],fill=GREEN,width=w,joint="curve")
        elif kind=="wrong":
            self.draw.line([p(6,6),p(18,18)],fill=RED,width=w);self.draw.line([p(18,6),p(6,18)],fill=RED,width=w)
        else:
            r=9*s;self.draw.ellipse((cx-r,cy-r,cx+r,cy+r),outline=MUTED,width=w)
            self.draw.line([p(12,7),p(12,12),p(15,14)],fill=MUTED,width=w,joint="curve")

    def logo(self, cx, cy, d, label=None, team_id=None, image=None, badge=None, check=False):
        """Round logo tile (.logo): a team logo on a white tile with a graphite ring, as in the
        Mini App: the owner's approved PNG (team_id) or, since 1.4.0 fix 3, the WebP the bot
        downloaded from HLTV (image bytes). A team without a logo gets the neutral shield emblem
        on the graphite tile, never initials; a number or a check (not teams) stays there too."""
        box=(cx-d//2,cy-d//2,cx+d//2,cy+d//2)
        data=kind=None
        if type(team_id) is int and 0<team_id<2**31:
            for folder in logo_dirs():   # Release v1.0 (BUG-120): the owner's folder first
                try:
                    path=folder/f"{team_id}.png"
                    if path.is_symlink() or path.stat().st_size>256*1024:raise ValueError()
                    data=path.read_bytes()
                    if not check_png(data):raise ValueError()   # v1.4.0: same full check as the registry
                    kind="PNG";break
                except (OSError,ValueError):data=None
        elif isinstance(image,(bytes,bytearray)) and 0<len(image)<=256*1024:
            data,kind=bytes(image),"WEBP"
        if data:
            try:
                with Image.open(BytesIO(data)) as logo:
                    if logo.format!=kind or logo.width>512 or logo.height>512 or logo.width*logo.height>262144:raise ValueError()
                    logo.load()
                    ring=max(3,round(d*.08))
                    side=round((d-2*ring)*.78)
                    tile=ImageOps.contain(logo.convert("RGBA"),(side,side),Image.Resampling.LANCZOS)
                # 1.4.0 fix 5: clipped to the tile's inner circle, as the Mini App's round .logo
                # (overflow: hidden) does, so an opaque square logo (JPEG, BMP) keeps its corners
                # off the ring.
                tile.putalpha(ImageChops.multiply(tile.getchannel("A"),_round_mask(tile.width,tile.height,d,ring)))
                self.draw.ellipse(box,fill=LOGO_TILE,outline=LOGO_BORDER,width=ring)
                self.image.paste(tile,(cx-tile.width//2,cy-tile.height//2),tile)
                return
            except (OSError,ValueError,Image.DecompressionBombError):pass
        self.draw.ellipse(box,fill=LOGO_BG,outline=LOGO_BORDER,width=3)
        if check:
            s=d/48
            self.draw.line([(cx-12*s,cy),(cx-3*s,cy+9*s),(cx+13*s,cy-10*s)],fill=GREEN,width=max(4,round(5*s)),joint="curve")
            return
        if badge is None:
            self.shield(cx,cy,d)
            return
        text,size=str(badge),round(d*.42)
        while size>10 and self.width(text,self.font(size,True))>d*.74:size-=1
        self.draw.text((cx,cy),text,font=self.font(size,True),fill=LOGO_TEXT,anchor="mm")

    def shield(self, cx, cy, d):
        """1.4.0 fix 3: the neutral team emblem, the «shield» icon of the Mini App (24×24 path
        M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z) at 56 % of the tile, a muted outline."""
        s=d*.56/24
        def bezier(p0,p1,p2,p3):
            return [tuple(((1-t)**3*a+3*(1-t)**2*t*b+3*(1-t)*t**2*c+t**3*e) for a,b,c,e in zip(p0,p1,p2,p3))
                    for t in (i/12 for i in range(1,13))]
        path=[(12,3),(20,6),(20,12)]+bezier((20,12),(20,17),(16.5,20),(12,21))+bezier((12,21),(7.5,20),(4,17),(4,12))+[(4,6),(12,3)]
        points=[(cx+(x-12)*s,cy+(y-12)*s) for x,y in path]
        self.draw.line(points,fill=MUTED,width=max(2,round(1.9*s)),joint="curve")

    def chips(self, items, size=36):
        """Pills with a round tile and a label (.chip): items of (label, logo kwargs)."""
        f=self.font(size,True);cx=self.x;row=0;lead=9+60+16;tail=26
        for label,tile in items:
            lines=self.wrap(label,f,self.right-self.x-lead-tail)
            w=max(150,int(max(self.width(l,f) for l in lines))+lead+tail)
            h=max(CHIP_H,len(lines)*46+32)
            if cx+w>self.right and cx!=self.x:cx=self.x;self.y+=row+GAP;row=0
            self.need(h)
            self.draw.rounded_rectangle((cx,self.y,cx+w,self.y+h),radius=h//2 if h<=CHIP_H else 30,fill=PANEL,outline=SUBTLE,width=3)
            self.logo(cx+9+30,self.y+h//2,60,label=label,**tile)
            for i,line in enumerate(lines):
                self.draw.text((cx+lead,self.y+h/2+(i-(len(lines)-1)/2)*46),line,font=f,fill=FG,anchor="lm")
            cx+=w+GAP;row=max(row,h)
        self.y+=row

    def header(self, title, subtitle, pill=None):
        """Title and subtitle on the left, an optional status pill on the right (row2)."""
        top=self.y;pill_w=self.pill(*pill,self.right,top) if pill else 0
        maxw=self.right-self.x-(pill_w+24 if pill else 0)
        self.block(title,46,FG,True,maxw=maxw,step=58)
        # Below the pill the subtitle may use the full width.
        if subtitle:self.block(subtitle,36,MUTED,maxw=self.right-self.x if self.y>=top+56 else maxw,step=48)
        self.y=max(self.y,top+60)

    def finish(self):
        self.y+=PAD
        if self.y>self.limit:raise ValueError("card height")
        image=self.image.crop((0,0,WIDTH,self.y))
        buf=BytesIO()
        # 1.4.0 fix 4: optimize=True tripled a card's CPU (84 → 29 ms on one core) for ~6% fewer
        # bytes; zlib level PERF_PNG_LEVEL instead, same pixels. PERF_PNG_OPTIMIZE=1 restores v1.4.0.
        if perf.PNG_OPTIMIZE:image.save(buf,format="PNG",optimize=True)
        else:image.save(buf,format="PNG",compress_level=perf.PNG_LEVEL)
        data=buf.getvalue()
        if len(data)>MAX_BYTES or WIDTH+self.y>10000 or max(WIDTH/self.y,self.y/WIDTH)>20:raise ValueError("media limit")
        return data


def plural(n, one, few, many):
    n=abs(int(n))
    return one if n%10==1 and n%100!=11 else few if 2<=n%10<=4 and not 12<=n%100<=14 else many


def outcome_line(payload):
    """«Угадано: c/t · …» exactly as the Mini App share card writes it."""
    ev=payload.get("evaluation") or {}
    threshold=payload.get("threshold")
    if payload.get("late") is True:
        # Release v1.0 (BUG-64): a late forecast (see sharing.card_payload) claims no pass.
        suffix=" · поздний, не в зачёт"
    elif type(threshold) is int:
        left=max(0,threshold-payload["correct"])
        suffix=(" · зачёт получен" if not left else " · зачёт не получен" if payload.get("finished") or ev.get("failed")
                else f" · ещё {left} до зачёта")
    else:
        suffix=f" · зачётов: {ev['challenges_done']} из 3" if type(ev.get("challenges_done")) is int else ""
    return f"Угадано: {payload['correct']}/{payload['total']}{suffix}"


def _tile(ref, images):
    """1.4.0 fix 3: how one team's tile is drawn: the owner's PNG by team id, a stored WebP by
    its hash (bytes read by the caller), else nothing, and the tile shows the shield emblem."""
    if isinstance(ref,dict):
        if type(ref.get("png")) is int:return {"team_id":ref["png"]}
        sha=ref.get("webp")
        if isinstance(sha,str) and isinstance(images.get(sha),(bytes,bytearray)):return {"image":images[sha]}
    return {}


def render(payload, images=None):
    """Render only trusted server payload; raise ValueError rather than crop. `images` holds
    the stored WebP logos named in payload["_logos"] (1.4.0 fix 3)."""
    if len(payload["rounds"])>3 or sum(len(r["teams"]) for r in payload["rounds"])>10:raise ValueError("card limit")
    c=_Canvas(MAX_HEIGHT)
    status=("Поздний","") if payload.get("late") is True else ("Зафиксирован","") if payload["locked"] else ("Сохранён","ok")
    stage=" · ".join(p for p in (drawable(payload["stage"]),drawable(payload["major"])) if p)
    c.header("Pick’em — "+card_author(payload["author"]),stage,status)
    logos=payload.get("_logos") or {}
    images=images or {}
    for i,row in enumerate(payload["rounds"]):
        c.rule(30 if not i else 22,22)
        c.block(f"{drawable(row['label'],True)} · {len(row['teams'])}",34,MUTED,True,step=48)
        c.y+=6
        teams=[(drawable(name,True) or "—",_tile(logos.get(name),images)) for name in row["teams"]]
        if teams:c.chips(teams)
        else:c.block("—",34,MUTED)
    c.rule(26,26)
    ev=payload.get("evaluation") or {}
    if payload["correct"] is None:
        c.block("Результаты пока недоступны",36,FG2)
    else:
        c.block(outcome_line(payload),38,FG,True,step=50)
        counts=[(k,ev[k],w(ev[k]) if callable(w) else w) for k,w in (("correct","верно"),("wrong","мимо"),
                ("pending",lambda n:plural(n,"ждёт","ждут","ждут"))) if type(ev.get(k)) is int]
        if counts:
            c.y+=6;f=c.font(36);x=c.x
            c.need(46)
            for kind,n,word in counts:
                t=f"{n} {word}";w=36+10+int(c.width(t,f))
                if x+w>c.right:x=c.x;c.y+=50;c.need(46)
                c.mark(kind,x+18,c.y+23,36)
                c.draw.text((x+46,c.y+23),t,font=f,fill=FG2,anchor="lm")
                x+=w+36
            c.y+=50
    zone=ZoneInfo(payload["timezone"])
    stamp=datetime.fromtimestamp(payload["published_at"],zone)
    c.y+=14
    # 1.4.0 fix 1: the zone as in bot messages («МСК», «UTC+5»), not its tz database name.
    c.block(f"Снимок: {stamp.day} {MONTHS[stamp.month-1]}, {stamp:%H:%M} {zone_label(zone,payload['published_at'])}",32,MUTED,step=42)
    return c.finish()


# ---------------------------------------------------------------- public inline cards
# 1.4.0 fix 8 «Chat Cards»: every public inline card (stage, matches, LIVE, results, rules,
# invite, group) as a picture, design of 2026-12-01. Rules of these pictures:
#   * 1080 px wide and at most 1350 px tall (4:5), so every Telegram client shows the whole
#     picture in the chat; content that does not fit is reduced step by step (smaller team
#     chips, fewer match rows), and a ValueError sends the text card instead of cropping;
#   * only what changes with the matches is drawn: no «обновлено в …», no «сегодня», no
#     countdown. The data time and the stale warning go to the caption, so a data refresh
#     every 2 minutes reuses the same picture;
#   * every time is pre-formatted by the caller in the server zone («МСК»); no live score and
#     no Bo format (HLTV gives neither).
# v1.3.1 fix 5 drew only the invite and group cards here (design «public-2»).
STICKER_FILE=Path(__file__).resolve().parent/"card_assets"/"sticker.png"
LIVE_FILL="#D6383E"; LIVE="#E5484D"; CONTROL="#303030"
PUBLIC_LIMIT=1350
PUBLIC_CARDS=("stage","matches","live","results","rules","invite","group")


def _load_sticker():
    """The bot's sticker mark (design/logo/final/sticker-512.png), drawn at the top right."""
    try:
        if STICKER_FILE.is_symlink() or STICKER_FILE.stat().st_size>512*1024:return None,""
        data=STICKER_FILE.read_bytes()
        with Image.open(BytesIO(data)) as im:
            if im.format!="PNG" or im.width>1024 or im.height>1024:return None,""
            im.load();mark=im.convert("RGBA")
        return mark,hashlib.sha256(data).hexdigest()[:8]
    except (OSError,ValueError,Image.DecompressionBombError):
        return None,""


_STICKER,_STICKER_SHA=_load_sticker()
# The sticker is part of the design: another file gives other pictures and other cache keys.
PUBLIC_DESIGN="public-3"+("-"+_STICKER_SHA if _STICKER_SHA else "-plain")
_STICKERS={}


def _sticker(width):
    if _STICKER is None:return None
    mark=_STICKERS.get(width)
    if mark is None:
        mark=_STICKER.resize((width,max(1,round(width*_STICKER.height/_STICKER.width))),Image.Resampling.LANCZOS)
        if len(_STICKERS)<8:_STICKERS[width]=mark
    return mark


def stakes_text(a, b):
    """What a Swiss match decides when both teams have the same record [W, L], else None."""
    if not a or not b or list(a)!=list(b):return None
    return {(2,0):"Матч за 3–0: победитель проходит без поражений.",
            (2,1):"Победитель проходит дальше с 3–1.",
            (2,2):"Решающий матч: победитель проходит дальше, проигравший вылетает.",
            (1,2):"Проигравший вылетает с 1–3.",
            (0,2):"Проигравший вылетает с 0–3."}.get(tuple(a))


class _Public(_Canvas):
    """_Canvas plus the parts of the public inline cards (prototype tools/render_cards.py)."""

    def __init__(self, payload, images=None):
        super().__init__(PUBLIC_LIMIT)
        self.logos=payload.get("_logos") or {}
        self.images=images or {}

    def tile(self, name):
        return _tile(self.logos.get(name),self.images)

    def fit(self, text, size, maxw, bold=True, floor=None):
        """Largest font from size down to floor that draws text in one line, else None."""
        floor=floor or size-8
        for s in range(size,floor-1,-1):
            if self.width(text,self.font(s,bold))<=maxw:return s
        return None

    def name_lines(self, text, size, maxw, floor=None):
        """A team name in one line (shrinking a little), else two lines, else cut with «…»."""
        text=drawable(text,True) or "—"
        s=self.fit(text,size,maxw,True,floor)
        if s:return [text],s
        s=floor or size-8;f=self.font(s,True)
        words=text.split()
        for i in range(len(words)-1,0,-1):
            a,b=" ".join(words[:i])," ".join(words[i:])
            if self.width(a,f)<=maxw and self.width(b,f)<=maxw:return [a,b],s
        while text and self.width(text+"…",f)>maxw:text=text[:-1]
        return [text.rstrip()+"…"],s

    def cut(self, text, f, maxw):
        if self.width(text,f)<=maxw:return text
        while text and self.width(text+"…",f)>maxw:text=text[:-1]
        return text.rstrip()+"…"

    def brand(self, title, subtitle, sticker_w=150):
        """Title and subtitle on the left, the sticker mark on the right."""
        top=self.y;mark=_sticker(sticker_w)
        sw,sh=(mark.width,mark.height) if mark else (0,0)
        if mark:self.image.paste(mark,(self.right-sw+6,top-4),mark)
        maxw=self.right-self.x-(sw+28 if mark else 0)
        self.block(drawable(title,True) or "CS2 Pick’em",50,FG,True,maxw=maxw,step=62)
        if subtitle:self.block(subtitle,36,MUTED,maxw=maxw,step=48)
        self.y=max(self.y,top+sh-4)

    def tag(self, label, kind, x, y, size=30, h=60):
        """Pill from the left at (x, y), returns its width. kind: ok, live, acc, plain."""
        f=self.font(size,True);dot=kind in ("ok","live")
        w=int(self.width(label,f))+52+(26 if dot else 0)
        if kind=="live":fill,line,color=LIVE_FILL,LIVE_FILL,"#FFFFFF"
        elif kind=="ok":fill,line,color=_mix(GREEN,PANEL,.10),_mix(GREEN,RAISED,.45),GREEN
        elif kind=="acc":fill,line,color=_mix(AMBER,PANEL,.12),_mix(AMBER,RAISED,.55),AMBER
        else:fill,line,color=PANEL,SUBTLE,FG2
        self.draw.rounded_rectangle((x,y,x+w,y+h),radius=h//2,fill=fill,outline=line,width=3)
        tx=x+26
        if dot:
            r=8;self.draw.ellipse((tx,y+h/2-r,tx+2*r,y+h/2+r),fill=color);tx+=26
        self.draw.text((tx,y+h/2),label,font=f,fill=color,anchor="lm")
        return w

    def status(self, label, kind, text, bold=False):
        """A status pill and a line of text next to it (or below it when it does not fit)."""
        self.need(60)
        w=self.tag(label,kind,self.x,self.y)
        if text:
            maxw=self.right-self.x-w-22
            s=self.fit(text,36,maxw,bold,28)
            if s:
                self.draw.text((self.x+w+22,self.y+30),text,font=self.font(s,bold),fill=FG if bold else FG2,anchor="lm")
            else:
                self.y+=72
                self.block(text,34,FG if bold else FG2,bold,step=46)
                return
        self.y+=60

    def live_badge(self, cx, cy, size=30):
        f=self.font(size,True);w=int(self.width("LIVE",f))+30;h=size+18
        self.draw.rounded_rectangle((cx-w/2,cy-h/2,cx+w/2,cy+h/2),radius=15,fill=LIVE_FILL)
        self.draw.text((cx,cy+1),"LIVE",font=f,fill="#FFFFFF",anchor="mm")
        return w

    def label(self, text, right=None, color=MUTED, size=36, live=False):
        f=self.font(size,True);self.need(50);x=self.x
        if live:
            r=9;self.draw.ellipse((x,self.y+24-r,x+2*r,self.y+24+r),fill=LIVE);x+=2*r+14;color=LIVE
        self.draw.text((x,self.y+24),self.cut(drawable(text,True),f,self.right-x),font=f,fill=color,anchor="lm")
        if right:self.draw.text((self.right,self.y+24),right,font=self.font(34),fill=MUTED,anchor="rm")
        self.y+=62

    def progress(self, done, total, live=0):
        total=max(1,int(total));done=max(0,min(int(done),total))
        f=self.font(36)
        self.need(90)
        self.draw.text((self.x,self.y+20),f"Сыграно {done} из {total} {plural(total,'матча','матчей','матчей')}",font=f,fill=FG2,anchor="lm")
        if live:self.draw.text((self.right,self.y+20),f"LIVE · {live}",font=self.font(34,True),fill=LIVE,anchor="rm")
        self.y+=52;h=18
        self.draw.rounded_rectangle((self.x,self.y,self.right,self.y+h),radius=h//2,fill=CONTROL)
        w=round((self.right-self.x)*done/total)
        if w:self.draw.rounded_rectangle((self.x,self.y,self.x+max(w,h),self.y+h),radius=h//2,fill=AMBER)
        self.y+=h

    def note(self, text, size=36, color=FG2, step=48, bold=False):
        self.block(drawable(text,bold),size,color,bold,step=step)

    def gap(self, n):
        self.y+=n

    def team_chips(self, names, muted=False, size=36, h=76, d=58, gap=16, x0=None, live=()):
        """Pills with a logo and a team name, wrapped into rows from x0. A team playing now
        gets the red edge of a LIVE match."""
        f=self.font(size,True);x0=self.x if x0 is None else x0;cx=x0
        lead,tail=9+d+14,24
        self.need(h)
        for name in names:
            label=self.cut(drawable(name,True) or "—",f,self.right-x0-lead-tail)
            w=int(self.width(label,f))+lead+tail
            if cx+w>self.right and cx!=x0:
                cx=x0;self.y+=h+gap;self.need(h)
            edge=_mix(LIVE,PANEL,.75) if name in live else SUBTLE
            self.draw.rounded_rectangle((cx,self.y,cx+w,self.y+h),radius=h//2,fill=PANEL,outline=edge,width=3)
            self.logo(cx+9+d//2,self.y+h//2,d,**self.tile(name))
            self.draw.text((cx+lead,self.y+h/2),label,font=f,fill=MUTED if muted else FG,anchor="lm")
            cx+=w+gap
        self.y+=h

    def match(self, t1, t2, center, kind="upcoming", winner=None, d=72):
        """A match as the Mini App's compact match: logo and name on each side, a centre
        chip: the time (upcoming), the LIVE badge (live) or the score, winner green (result)."""
        pad,cw,gap=30,176,24
        inner=self.right-self.x-2*pad
        side=(inner-cw-2*gap)//2
        namew=side-d-18
        l1,s1=self.name_lines(t1,41,namew,34)
        l2,s2=self.name_lines(t2,41,namew,34)
        s=min(s1,s2)
        if len(l1)==1 and self.width(l1[0],self.font(s,True))>namew:l1=self.name_lines(t1,s,namew,s)[0]
        if len(l2)==1 and self.width(l2[0],self.font(s,True))>namew:l2=self.name_lines(t2,s,namew,s)[0]
        step=round(s*1.22)
        body=max(d,max(len(l1),len(l2))*step)
        h=2*24+body
        self.need(h)
        y0=self.y;live=kind=="live"
        self.draw.rounded_rectangle((self.x,y0,self.right,y0+h),radius=36,fill=PANEL,
                                    outline=_mix(LIVE,PANEL,.55) if live else SUBTLE,width=3)
        cy=y0+24+body/2;f=self.font(s,True)
        def color(name):
            return FG if kind!="result" else GREEN if name==winner else MUTED
        lx=self.x+pad
        self.logo(lx+d//2,round(cy),d,**self.tile(t1))
        for i,line in enumerate(l1):
            self.draw.text((lx+d+18,cy+(i-(len(l1)-1)/2)*step),line,font=f,fill=color(t1),anchor="lm")
        rx=self.right-pad
        self.logo(rx-d//2,round(cy),d,**self.tile(t2))
        for i,line in enumerate(l2):
            self.draw.text((rx-d-18,cy+(i-(len(l2)-1)/2)*step),line,font=f,fill=color(t2),anchor="rm")
        mx=(self.x+self.right)/2
        center=drawable(center or "",True)
        if kind=="upcoming":
            self.draw.text((mx,cy),center or "—",font=self.font(46 if self.width(center,self.font(46,True))<=cw else 36,True),fill=FG2,anchor="mm")
        elif live:
            self.live_badge(mx,cy)
        else:
            size=58
            while size>34 and self.width(center or "—",self.font(size,True))>cw:size-=2
            self.draw.text((mx,cy),center or "—",font=self.font(size,True),fill=FG,anchor="mm")
        self.y=y0+h
        return h

    def callout(self, text):
        self.need(80)
        self.draw.rounded_rectangle((self.x,self.y,self.right,self.y+78),radius=27,fill=_mix(AMBER,PANEL,.10),
                                    outline=_mix(AMBER,RAISED,.45),width=3)
        f=self.font(self.fit(text,36,self.right-self.x-60,True,26) or 26,True)
        self.draw.text((self.x+30,self.y+39),self.cut(text,f,self.right-self.x-60),font=f,fill=FG,anchor="lm")
        self.y+=78

    def numbered(self, rows, d=72, size=38, step=92, tail_size=36):
        """Rows with a numbered round tile: (number, head, tail)."""
        for n,head,tail in rows:
            self.need(d+8)
            self.logo(self.x+d//2,self.y+d//2+3,d,badge=n)
            f=self.font(size,True);x=self.x+d+24
            if head:
                self.draw.text((x,self.y+d//2+3),head,font=f,fill=FG,anchor="lm");x+=self.width(head,f)+16
            if tail:
                tf=self.font(tail_size)
                self.draw.text((x,self.y+d//2+3),self.cut(("· " if head else "")+tail,tf,self.right-x),font=tf,
                               fill=FG2 if head else FG,anchor="lm")
            self.y+=step

    def done(self):
        if self.y+PAD>PUBLIC_LIMIT:raise ValueError("card height")
        return self.finish()


def _subtitle(p):
    return " · ".join(x for x in (drawable(p.get("stage")),drawable(p.get("major")) or "CS2 Major") if x)


SWISS_ROWS=((2,"3–0","без поражений"),(6,"Проход","3–1 или 3–2"),(2,"0–3","без побед"))
PLAYOFF_ROWS=((4,"Четвертьфиналы",""),(2,"Полуфиналы",""),(1,"Финал",""))
CHIP_LEVELS=((34,70,54,14),(31,64,48,12),(28,58,44,10))


def _stage(p, images, level):
    c=_Public(p,images)
    stage=drawable(p.get("stage")) or "Текущая стадия"
    major=drawable(p.get("major")) or "CS2 Major"
    state=p.get("state")
    playoffs=p.get("format")=="playoffs"
    c.brand(stage,major)
    c.gap(18)
    if state in ("open","waiting"):
        if state=="open":c.status("Приём открыт","ok","до "+drawable(p.get("lock") or "",True),True)
        else:c.status("Приём скоро","plain","прогнозы ещё не открыты")
        c.rule(34,26)
        if playoffs:
            c.label("Что выбрать · победители матчей")
            c.numbered(PLAYOFF_ROWS)
            c.gap(8)
            c.callout("Три зачёта: четвертьфиналы, полуфиналы, чемпион")
        else:
            c.label("Что выбрать · 10 команд")
            c.numbered(SWISS_ROWS)
            c.gap(8)
            if type(p.get("threshold")) is int:c.callout(f"Зачёт — от {p['threshold']} верных из 10")
        teams=p.get("teams") or []
        # Last step for very long names: the card without the team chips (the text has them).
        if teams and level<3:
            c.rule(34,26)
            c.label(f"Команды стадии · {len(teams)}")
            size,h,d,gap=((30,62,46,12),(28,58,44,10),(26,54,40,8))[level]
            c.team_chips(teams,size=size,h=h,d=d,gap=gap)
        return c.done()
    tag=("Стадия завершена","ok") if state=="finished" else ("Приём закрыт","plain")
    if playoffs:
        c.status(tag[0],tag[1],f"сыграно {p.get('played',0)} из {p.get('total',7)} {plural(p.get('total',7),'матча','матчей','матчей')}")
        _bracket(c,p,level)
        return c.done()
    live=set(p.get("live") or [])
    c.status(tag[0],tag[1],"идут матчи" if live else "")
    c.gap(30)
    c.progress(p.get("played",0),p.get("total",33),live=len(live)//2)
    if level>=len(CHIP_LEVELS):raise ValueError("card height")
    size,h,d,gap=CHIP_LEVELS[level]
    pools={}
    for name,w,l in p.get("records") or []:
        pools.setdefault((min(int(w),3),min(int(l),3)),[]).append(name)
    up=sorted((k for k in pools if k[0]==3),key=lambda k:k[1])
    mid=sorted((k for k in pools if k[0]<3 and k[1]<3),key=lambda k:(-k[0],k[1]))
    out=sorted((k for k in pools if k[1]==3 and k[0]<3),key=lambda k:-k[0])
    counts=[sum(len(pools[k]) for k in ks) for ks in (up,mid,out)]
    c.gap(26)
    f=c.font(34,True);x=c.x
    c.need(40)
    for text,color in ((f"Прошли: {counts[0]}",GREEN),(f"В игре: {counts[1]}",FG),(f"Вылетели: {counts[2]}",MUTED)):
        c.draw.text((x,c.y+20),text,font=f,fill=color,anchor="lm");x+=c.width(text,f)+40
    c.y+=40
    for keys,color,muted in ((up,GREEN,False),(mid,FG,False),(out,MUTED,True)):
        if not keys:continue
        c.rule(22,22)
        for j,k in enumerate(keys):
            if j:c.gap(gap+4)
            c.need(h)
            c.draw.text((c.x,c.y+h/2),f"{k[0]}–{k[1]}",font=c.font(40,True),fill=color,anchor="lm")
            c.team_chips(sorted(pools[k],key=str.casefold),muted,size=size,h=h,d=d,gap=gap,x0=c.x+150,live=live)
    return c.done()


def _dashed(c, cx, cy, r, parts=12):
    step=360/parts
    for i in range(parts):
        a=i*step;c.draw.arc((cx-r,cy-r,cx+r,cy+r),a,a+step*.55,fill=BORDER,width=3)


def _box(c, x, y, w, box):
    """One playoff match: two lines (logo, team, score). Unknown teams: a dashed ring."""
    h_line,pad=66,20
    h=2*h_line+2*pad-8
    state=box.get("state")
    live=state=="live"
    c.draw.rounded_rectangle((x,y,x+w,y+h),radius=30,fill=PANEL,outline=_mix(LIVE,PANEL,.55) if live else SUBTLE,width=3)
    d=52
    for i,row in enumerate((box.get("rows") or [])[:2]):
        name,score,won,known=(list(row)+[None,None,None,False])[:4]
        cy=y+pad+h_line//2+i*(h_line-8)
        if not known or not name:
            _dashed(c,x+pad+d//2,cy,d//2)
            f=c.font(32)
            c.draw.text((x+pad+d+16,cy),c.cut(drawable(name or "уточняется"),f,w-2*pad-d-16),font=f,fill=MUTED,anchor="lm")
            continue
        c.logo(x+pad+d//2,cy,d,**c.tile(name))
        scw=46 if score is not None else 0
        maxw=w-2*pad-d-16-scw-10
        lines,s=c.name_lines(name,37,maxw,30)
        label=c.cut(" ".join(lines),c.font(s,True),maxw)
        color=FG if state!="result" else (GREEN if won else MUTED)
        c.draw.text((x+pad+d+16,cy),label,font=c.font(s,True),fill=color,anchor="lm")
        if score is not None:
            c.draw.text((x+w-pad,cy),str(score)[:3],font=c.font(38,True),fill=FG if state!="result" or won else MUTED,anchor="rm")
    if live:
        c.live_badge(x+w-pad-40,y,24)
    elif box.get("when"):
        f=c.font(26,True);when=c.cut(drawable(box["when"],True),f,w-2*pad-40)
        tw=c.width(when,f)+28
        c.draw.rounded_rectangle((x+w-pad-tw,y-20,x+w-pad,y+20),radius=14,fill=CONTROL,outline=SUBTLE,width=2)
        c.draw.text((x+w-pad-tw/2,y),when,font=f,fill=FG2,anchor="mm")
    return h


def _bracket(c, p, level):
    c.rule(30,20)
    colw=(c.right-c.x-24)//2;box=152
    tbd={"rows":[[None,None,None,False],[None,None,None,False]],"state":"tbd"}
    for title,boxes,n in (("Четвертьфиналы",p.get("qf"),4),("Полуфиналы",p.get("sf"),2),("Финал",[p.get("final")] if p.get("final") else None,1)):
        boxes=(list(boxes or [])+[tbd]*n)[:n]
        if title!="Четвертьфиналы":c.gap(22)
        c.label(title)
        c.gap(8)
        rows=(n+1)//2
        c.need(rows*box+(rows-1)*24+20)
        for i,b in enumerate(boxes):
            r,k=divmod(i,2)
            _box(c,c.x+k*(colw+24),c.y+r*(box+24),colw,b or tbd)
        c.y+=rows*box+(rows-1)*24


def _matches(p, images, level):
    c=_Public(p,images)
    limit=(6,5,4,3,2)[level]
    c.brand("Матчи",_subtitle(p))
    c.rule(26,22)
    live=(p.get("live") or [])[:limit]
    shown=0
    if live:
        c.label("Сейчас · LIVE",live=True)
        for i,(a,b) in enumerate(live):
            if i:c.gap(16)
            c.match(a,b,"","live");shown+=1
        notes=p.get("notes") or []
        if notes:
            c.gap(26)
            for j,text in enumerate(notes):c.note(text,36,FG if j==0 and len(notes)>1 else FG2,48)
    days=p.get("days") or []
    for day in days:
        if shown>=limit:break
        if shown or live:c.gap(30)
        c.label(day.get("label") or "")
        for i,(a,b,t) in enumerate(day.get("rows") or []):
            if shown>=limit:break
            if i:c.gap(16)
            c.match(a,b,t);shown+=1
    if not shown:c.note("Нет подтверждённого расписания",36,MUTED)
    if days and shown:
        c.rule(30,18)
        c.note(f"Сыграно {p.get('played',0)} из {p.get('total',33)} {plural(p.get('total',33),'матча','матчей','матчей')}",34,MUTED,44)
    else:
        c.rule(26,18)
        c.progress(p.get("played",0),p.get("total",33))
    return c.done()


def _live(p, images, level):
    c=_Public(p,images)
    ms=p.get("matches") or []
    if not ms:
        c.brand("Сейчас матчей нет",_subtitle(p))
        c.rule(26,22)
        limit=(4,3,2,1,1)[level];shown=0
        for k,day in enumerate(p.get("days") or []):
            if shown>=limit:break
            if k:c.gap(30)
            c.label(("Следующие матчи · " if not k else "")+(day.get("label") or ""))
            for i,(a,b,t) in enumerate(day.get("rows") or []):
                if shown>=limit:break
                if i:c.gap(16)
                c.match(a,b,t);shown+=1
        c.rule(30,18)
        c.progress(p.get("played",0),p.get("total",33))
        return c.done()
    hero=ms[0]
    c.brand("Идёт матч" if len(ms)==1 else "Идут матчи",_subtitle(p))
    c.rule(26,30)
    d=200;colw=(c.right-c.x)/3;cy=c.y+d//2
    teams=[hero.get("t1"),hero.get("t2")]
    for k,name in ((0,teams[0]),(2,teams[1])):
        c.logo(round(c.x+colw*k+colw/2),cy,d,**c.tile(name))
    mx=(c.x+c.right)/2
    c.live_badge(mx,cy-22 if hero.get("since") else cy,34)
    if hero.get("since"):c.draw.text((mx,cy+44),drawable(hero["since"]),font=c.font(32),fill=MUTED,anchor="mm")
    c.y=cy+d//2+30;yname=c.y;tallest=1
    for k,name in ((0,teams[0]),(2,teams[1])):
        cx=c.x+colw*k+colw/2
        lines,s=c.name_lines(name,44,colw-8,38)
        tallest=max(tallest,len(lines))
        for i,line in enumerate(lines):
            c.draw.text((cx,yname+i*54),line,font=c.font(s,True),fill=FG,anchor="mt")
    c.y=yname+54*tallest+6
    notes=p.get("notes") or []
    if notes:
        c.rule(22,24)
        for j,text in enumerate(notes):c.note(text,36 if j==0 else 34,FG if j==0 else MUTED,48 if j==0 else 46)
    more=ms[1:][:(2,1,0,0,0)[level]]
    if more:
        c.rule(22,22)
        c.label("Ещё идёт",live=True)
        for i,m in enumerate(more):
            if i:c.gap(16)
            c.match(m.get("t1"),m.get("t2"),"","live")
    return c.done()


def _results(p, images, level):
    c=_Public(p,images)
    limit=(5,4,3,2,1)[level]
    c.brand("Результаты",_subtitle(p))
    c.gap(12)
    c.progress(p.get("played",0),p.get("total",33),live=p.get("live",0))
    c.rule(30,22)
    shown=0
    for k,day in enumerate(p.get("days") or []):
        if shown>=limit:break
        if k:c.gap(30)
        if day.get("label"):c.label(day["label"])
        for i,(a,b,score,winner) in enumerate(day.get("rows") or []):
            if shown>=limit:break
            if i:c.gap(16)
            c.match(a,b,score,"result",winner=winner);shown+=1
    if not shown:c.note("Нет подтверждённых результатов",36,MUTED)
    return c.done()


def _rules(p, images, level):
    c=_Public(p,images)
    c.brand("Правила Pick’em",drawable(p.get("major")) or "CS2 Major")
    c.rule(26,22)
    c.block("Швейцарская система",40,FG,True,step=52)
    c.note("10 прогнозов на каждую стадию из 16 команд",36,MUTED,48)
    c.gap(14)
    c.numbered(SWISS_ROWS,66,36,84,34)
    c.gap(6)
    threshold=p.get("threshold") if type(p.get("threshold")) is int else 5
    c.callout(f"Для зачёта нужно {threshold} {plural(threshold,'верный','верных','верных')} из 10")
    c.gap(18)
    c.note("Считаются победы в матчах, а не на картах.",34,MUTED,44)
    c.rule(26,22)
    c.block("Плей-офф",40,FG,True,step=52)
    c.note("Три отдельных зачёта",36,MUTED,48)
    c.gap(14)
    c.numbered(((1,"","Не менее 2 верных из 4 четвертьфиналов"),(2,"","Не менее 1 верного из 2 полуфиналов"),
                (3,"","Верно предсказанный чемпион")),66,36,84,36)
    c.rule(16,18)
    c.note("Прогноз можно менять до закрытия приёма стадии.",34,MUTED,44)
    return c.done()


def _invite(p, images, level):
    c=_Public(p,images)
    top=c.y;mark=_sticker(300)
    major=drawable(p.get("major")) or "CS2 Major"
    if mark:
        c.image.paste(mark,(c.x-6,top+6),mark)
        tx=c.x+mark.width+30
        c.y=top+40
    else:
        tx=c.x
    c.block("CS2 Pick’em",54,FG,True,x=tx,step=66)
    c.block("Прогнозы на "+major+" вместе с друзьями",36,FG2,x=tx,step=48)
    if mark:c.y=max(c.y,top+mark.height+12)
    c.rule(22,26)
    c.numbered(((1,"","Выберите команды на каждую стадию"),(2,"","Следите за матчами и своими очками"),
                (3,"","Сравните прогнозы в рейтинге беседы")),66,36,86,36)
    stage=drawable(p.get("stage"))
    state=p.get("state")
    if stage and state in ("open","closed","finished","waiting"):
        c.rule(14,24)
        if state=="open":c.status("Приём открыт","ok",f"{stage} · до {drawable(p.get('lock') or '',True)}",True)
        elif state=="closed":c.status("Приём закрыт","plain",f"{stage} · идут матчи")
        elif state=="finished":c.status("Стадия завершена","plain",stage)
        else:c.status("Скоро","plain",f"{stage} · приём ещё не открыт")
    return c.done()


def _group(p, images, level):
    c=_Public(p,images)
    c.brand("Pick’em для беседы",drawable(p.get("major")) or "CS2 Major")
    c.rule(26,26)
    c.block("Рейтинг беседы: кто точнее угадывает",38,FG,True,step=50)
    c.gap(8)
    c.note("Каждый делает свои прогнозы, бот сам считает очки после матчей.",36,FG2,48)
    c.gap(22)
    c.chips([("Участие добровольное",{"check":True}),("Без рассылок",{"check":True})],32)
    c.rule(26,22)
    c.note("Подключите беседу кнопкой под карточкой.",34,MUTED,44)
    return c.done()


_PUBLIC={"stage":(_stage,4),"matches":(_matches,5),"live":(_live,5),"results":(_results,5),
         "rules":(_rules,1),"invite":(_invite,1),"group":(_group,1)}


def render_public(payload, images=None):
    """Render a public inline card from trusted server data. Content that does not fit is
    reduced step by step (smaller chips, fewer rows); when nothing fits, ValueError and the
    text card is sent instead. `images` holds the stored WebP logos named in «_logos»."""
    kind=_PUBLIC.get(payload.get("card"))
    if not kind:raise ValueError("card kind")
    fn,levels=kind;error=None
    for level in range(levels):
        try:return fn(payload,images or {},level)
        except ValueError as exc:error=exc
    raise error


# ---------------------------------------------------------------- render process
# Release v1.0 (BUG-09): the pictures are drawn in a separate process with hard limits, like the logo
# converter of 1.4.1 (MED-02): at most RENDER_CPU seconds of CPU per picture, RENDER_MEMORY bytes of
# address space for the process, RENDER_WALL seconds of waiting for an answer; when memory runs out the
# kernel stops that process first (oom_score_adj 1000), not the bot. The process keeps Pillow and the
# fonts loaded for the next pictures (one picture at a time) and ends by itself after RENDER_IDLE
# seconds without work; after a limit or an error it is replaced by a new one. It gets no token or key
# of the bot (only PATH, locale, the font folder and the malloc settings) and answers in JSON, never in
# pickle. Before, a picture was drawn in a thread of the bot itself, limited only by the card's own size
# checks.
RENDER_CPU = 10                          # seconds of CPU per picture
RENDER_MEMORY = 512 * 1024 * 1024        # bytes of address space of the render process
RENDER_WALL = 30                         # seconds the bot waits for one picture
RENDER_IDLE = 600                        # seconds without work before the process ends by itself
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ANSWER_LIMIT = (MAX_BYTES // 3 + 1) * 4 + 1024   # the longest answer: the largest picture in base64

_WORKER = r"""
import base64, json, os, select, sys
cpu, memory, idle, root = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
try:
    import resource
except ImportError:
    resource = None
if resource is not None:
    try:
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    except (ValueError, OSError):
        pass
try:
    with open("/proc/self/oom_score_adj", "w") as f:
        f.write("1000")
except OSError:
    pass
sys.path.insert(0, root)
from pathlib import Path
from bot import card_renderer as cr, perf
try:
    perf.apply_memory()                                # the bot's malloc settings: memory goes back after a picture
except Exception:
    pass
draw = {"render": cr.render, "render_public": cr.render_public}
source, out = sys.stdin.buffer, sys.stdout.buffer
while True:
    if not select.select([source], [], [], idle)[0]:
        break                                          # no work for a while: the bot starts a new one
    line = source.readline()
    if not line:
        break                                          # the bot has gone
    stop = False
    try:
        req = json.loads(line)
        perf.PNG_OPTIMIZE, perf.PNG_LEVEL = bool(req["png"][0]), int(req["png"][1])
        cr.ASSET_DIR = Path(req["assets"])
        images = {k: base64.b64decode(v) for k, v in (req.get("images") or {}).items()}
        fn = draw[req["fn"]]
    except Exception:
        answer, stop = {"error": "request"}, True
    else:
        try:
            if resource is not None:                   # this picture's own CPU budget
                used = resource.getrusage(resource.RUSAGE_SELF)
                hard = resource.getrlimit(resource.RLIMIT_CPU)[1]
                soft = int(used.ru_utime + used.ru_stime) + cpu
                if hard != resource.RLIM_INFINITY:
                    soft = min(soft, hard)
                resource.setrlimit(resource.RLIMIT_CPU, (soft, hard))
            answer = {"png": base64.b64encode(fn(req["payload"], images)).decode("ascii")}
        except ValueError as exc:                      # the content does not fit the card
            answer = {"value": str(exc)[:200]}
        except MemoryError:
            answer, stop = {"error": "MemoryError"}, True
        except Exception as exc:
            answer, stop = {"error": type(exc).__name__}, True
    out.write(json.dumps(answer).encode("ascii") + b"\n")
    out.flush()
    if stop:
        break                                          # after an error the next picture gets a new process
"""


class RenderError(RuntimeError):
    """Release v1.0 (BUG-09): the render process gave no picture (a limit, an error, no answer).
    Not a ValueError: the content may well fit, the picture can be asked for again."""


_RENDERING = threading.Lock()            # one picture at a time in the render process
_process: "subprocess.Popen | None" = None


def _render_env() -> dict[str, str]:
    """Only what the render process needs: none of the bot's tokens or keys."""
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT", "PICKEM_FONT_DIR", "TZDIR", "PYTHONTZPATH",
                    "MALLOC_ARENA_MAX", "MALLOC_MMAP_THRESHOLD_", "PERF_MALLOC_ARENA_MAX",
                    "PERF_MALLOC_MMAP_THRESHOLD")}
    env.setdefault("MALLOC_ARENA_MAX", "2")            # fewer reserved malloc arenas under the address limit
    return env


def _start_process() -> "subprocess.Popen":
    root = Path(__file__).resolve().parents[1]
    return subprocess.Popen([sys.executable, "-I", "-c", _WORKER, str(RENDER_CPU), str(RENDER_MEMORY),
                             str(RENDER_IDLE), str(root)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env=_render_env())


def _end_process(proc: "subprocess.Popen") -> None:
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass
    for pipe in (proc.stdin, proc.stdout):
        try:
            if pipe is not None:
                pipe.close()
        except OSError:
            pass


def _exchange(proc: "subprocess.Popen", request: bytes, wall: float) -> tuple[str, bytes]:
    """Sends one request and reads one answer line, both within ``wall`` seconds: ("ok", line),
    ("gone", b"") when the process ended first, ("time", b"") when the time ran out. An answer
    longer than any picture comes back as ("ok", b""): a wrong answer."""
    deadline = time.monotonic() + wall
    try:
        fd = proc.stdin.fileno()
        os.set_blocking(fd, False)                     # a process that stopped reading cannot hold the bot
        view, sent = memoryview(request), 0
        while sent < len(view):
            left = deadline - time.monotonic()
            if left <= 0:
                return "time", b""
            if not select.select([], [fd], [], left)[1]:
                continue
            try:
                sent += os.write(fd, view[sent:sent + (1 << 16)])
            except BlockingIOError:
                continue
        fd = proc.stdout.fileno()
        buf = bytearray()
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return "time", b""
            if not select.select([fd], [], [], left)[0]:
                continue
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                return "gone", b""
            buf += chunk
            end = buf.find(b"\n", len(buf) - len(chunk))
            if end >= 0:
                return "ok", bytes(buf[:end])
            if len(buf) > ANSWER_LIMIT:
                return "ok", b""
    except (OSError, ValueError):                       # BrokenPipeError included: the process has gone
        return "gone", b""


def _why(proc: "subprocess.Popen") -> str:
    code = proc.poll()
    names = {getattr(signal, "SIGXCPU", None): f"лимит {RENDER_CPU} с процессора",
             getattr(signal, "SIGKILL", None): "процесс остановлен (память)",
             getattr(signal, "SIGABRT", None): "не хватило памяти",
             getattr(signal, "SIGSEGV", None): "сбой рисования"}
    return names.get(-code) if code is not None and code < 0 and -code in names else f"код {code}"


def isolated(renderer, payload, images=None) -> bytes:
    """Release v1.0 (BUG-09): ``renderer(payload, images)`` (render or render_public) drawn in the
    render process. The same answer as the renderer itself: the PNG bytes, or ValueError when the
    content does not fit the card; RenderError when the process hit a limit, failed or did not answer.
    Blocks until the picture is there (call it in a worker thread). Another callable (a test double)
    and a system without these process tools (Windows) draw here, as before."""
    global _process
    name = {render: "render", render_public: "render_public"}.get(renderer)
    if name is None or os.name == "nt":
        return renderer(payload, images)
    request = json.dumps({"fn": name, "payload": payload, "png": [bool(perf.PNG_OPTIMIZE), int(perf.PNG_LEVEL)],
                          "assets": str(ASSET_DIR),
                          "images": {k: base64.b64encode(bytes(v)).decode("ascii") for k, v in (images or {}).items()}},
                         ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
    with _RENDERING:
        for attempt in range(2):
            proc = _process
            fresh = proc is None or proc.poll() is not None
            if fresh:
                if proc is not None:
                    _end_process(proc)
                try:
                    proc = _process = _start_process()
                except OSError as exc:
                    _process = None
                    raise RenderError(f"процесс рисования не запущен ({type(exc).__name__})") from None
            state, line = _exchange(proc, request, RENDER_WALL)
            if state == "gone":
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                if not fresh and attempt == 0 and proc.returncode == 0:
                    continue                           # it had just ended for want of work: a new one
            break
        if state != "ok":
            why = f"дольше {RENDER_WALL} с" if state == "time" else _why(proc)
            _end_process(proc)
            _process = None
            log.warning("Картинка карточки не нарисована: %s; процесс рисования перезапускается", why)
            raise RenderError(f"рисование прервано: {why}")
        try:
            answer = json.loads(line)
            if "png" in answer:
                data = base64.b64decode(answer["png"], validate=True)
                if not data.startswith(PNG_SIGNATURE) or len(data) > MAX_BYTES:
                    raise ValueError("png")
                return data
        except (ValueError, TypeError, AttributeError):
            _end_process(proc)
            _process = None
            raise RenderError("рисование прервано: неверный ответ") from None
        if "value" in answer:
            raise ValueError(str(answer["value"]))
        _end_process(proc)                             # it ends after an error anyway
        _process = None
        log.warning("Картинка карточки не нарисована: %s", str(answer.get("error") or "нет ответа")[:60])
        raise RenderError("рисование прервано: " + str(answer.get("error") or "нет ответа")[:60])
