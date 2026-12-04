"""Collection covers: render a folder / widget cover image for a catalog or a brand, on demand.

GET /cover?style=fanart|brand|collage|country&title=..&shape=landscape|poster|square
          &items=tmdb:movie:603,tt0111161 | &discover=movie:with_watch_providers=8&watch_region=US
          | &trending=movie|tv | &mdblist=<list id>
          &brand=network:213|company:420 | &logo=<url>  &color=#hex  &bg=<url>  &country=IN
          &seed=daily|<int>  &ttl=<seconds>  &access_key=..

Everything is drawn from TMDB (posters, backdrops, network/company logos) so a cover needs no third
party renderer, no badges and no rate limit beyond our own keys.  Output is WebP and cached on disk.
Self-contained on purpose: main.py only includes `router`, which keeps merges from upstream small.
"""
from __future__ import annotations

import asyncio
import colorsys
import datetime as _dt
import hashlib
import io
import math
import os
import random
import re
import time
from typing import Any

import numpy as np
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

router = APIRouter()

_FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
_FONT = os.path.join(_FONT_DIR, "Inter-Bold.ttf")
_CACHE_DIR = os.environ.get("COVER_CACHE_DIR", "/app/cache/covers")
_TMDB = "https://api.themoviedb.org/3"
_IMG = "https://image.tmdb.org/t/p"
_SIZES = {"landscape": (1280, 720), "poster": (720, 1080), "square": (900, 900)}
_RENDER_LOCK = asyncio.Semaphore(1)  # cover rendering is CPU heavy; one at a time next to /poster
_INFLIGHT: dict[str, asyncio.Future] = {}

# Muted palette (betterer-style flat tints) used when a cover has no brand colour.
_PALETTE = {
    "blue": (62, 108, 168), "gold": (172, 148, 62), "crimson": (176, 64, 92), "teal": (36, 128, 130),
    "purple": (112, 84, 172), "orange": (198, 108, 52), "green": (66, 140, 88), "slate": (84, 94, 114),
    "pink": (186, 84, 140),
}
# Brand colours by TMDB network / company id (used when color= is not given and the subject is a known service).
SERVICE_COLORS = {"213": "#B20710", "1024": "#1A98FF", "2739": "#0B1A46", "3186": "#0F1B4D", "4330": "#0064FF",
                  "453": "#0B0F0E", "2552": "#E8E8EA", "3353": "#0A0A0A", "4166": "#0A0A0A", "1112": "#F47521",
                  "49": "#3B1A6E", "67": "#B3000F", "318": "#101010", "2087": "#0E3E8F", "1436": "#121212"}
_HUES = {"crimson": 350, "orange": 25, "gold": 48, "green": 125, "teal": 180, "blue": 215, "purple": 265, "pink": 318}


# ───────────────────────── small drawing helpers (pure Pillow / numpy) ─────────────────────────
_FONTS = {"geist": "Geist-Variable.ttf", "oswald": "Oswald-Variable.ttf", "inter": "Inter-Bold.ttf", "manrope": "Manrope-Bold.ttf", "montserrat": "Montserrat-Bold.ttf",
          "bebas": "BebasNeue-Bold.ttf", "barlow": "BarlowCondensed-Bold.ttf", "exo": "Exo2-Bold.ttf",
          "fira": "FiraSans-Bold.ttf", "serif": "NotoSerif-Bold.ttf", "almarai": "Almarai-Bold.ttf"}


_FONTS["oswaldb"] = "Oswald-Variable.ttf"
_WEIGHT = {"geist": "Bold", "oswald": "SemiBold", "oswaldb": "Bold"}


def _font(size: int, name: str | None = None) -> ImageFont.FreeTypeFont:
    key = (name or "").lower()
    path = os.path.join(_FONT_DIR, _FONTS.get(key, "Inter-Bold.ttf"))
    f = ImageFont.truetype(path if os.path.exists(path) else _FONT, max(8, int(size)))
    if key in _WEIGHT:  # variable fonts: pick the named weight
        try:
            f.set_variation_by_name(_WEIGHT[key])
        except Exception:
            pass
    return f


def _num(v, default: float, lo: float, hi: float) -> float:
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return default


_BETTERER_ALT = ["#3E6CA8", "#AC943E", "#B0405C", "#3E6CA8", "#248082", "#7054AC"]


def _apply_look(q: dict) -> dict:
    """look=betterer: the betterer-covers 'Diagonal' default (flat alternating colour, big left title, no shading).
    Also: style=fanart with nothing to anchor it (no title logo, no backdrop query) becomes a carousel, because one
    random backdrop of a genre list (Iron Man for "Sci-Fi") says little about the folder; bg_mode=backdrop keeps it."""
    if (q.get("style") == "fanart" and not q.get("title_logo") and not q.get("backdrop_query")
            and q.get("bg_mode") != "backdrop"):
        q = {**q, "style": "carousel"}
    if q.get("look") != "betterer":
        return q
    seed = int(hashlib.sha1(q.get("title", "").encode()).hexdigest()[:4], 16)
    base = {"style": "carousel", "color": _BETTERER_ALT[seed % len(_BETTERER_ALT)], "vignette": "0", "shade": "0",
            "lighting": "plain", "tile_w": ".40", "carousel_x": ".80", "angle": "20", "shadow": "0", "text_size": ".19"}
    return {**base, **q}


def _opts(q: dict) -> dict:
    """Style options from the query (all optional)."""
    return {
        "font": q.get("font", ""), "text_color": _hex(q.get("text_color")) or (255, 255, 255),
        "text_size": _num(q.get("text_size"), 0, 0, .9), "align": q.get("align", "left"),
        "case": q.get("case", "none"), "shadow": q.get("shadow", "1") != "0",
        "bg2": _hex(q.get("bg_color2")), "vig": _num(q.get("vignette"), -1, 0, 1), "shade": _num(q.get("shade"), -1, 0, 1),
        "angle": _num(q.get("angle"), 20, -45, 45), "tile_w": _num(q.get("tile_w"), 0, .15, .8),
        "cx": _num(q.get("carousel_x"), 0, 0, 1), "logo_scale": _num(q.get("logo_scale"), 1, .3, 2),
        "chip": q.get("chip") == "1", "bg_mode": q.get("bg_mode", ""), "carousel": q.get("carousel", "right"), "lighting": q.get("lighting", "studio"), "palette": q.get("palette", ""),
        "layout": q.get("layout", "clean"), "country_look": q.get("country_look", ""), "cascade": q.get("text") == "behind", "cascade_auto": q.get("text", "auto") == "auto", "tmode": q.get("text", ""),
        "fit": _num(q.get("fit"), .40, .25, .75), "overlap": q.get("overlap") == "1", "scrim": _num(q.get("scrim"), .55, 0, 1), "sliver": _num(q.get("sliver"), .028, 0, .2), "logo_pos": q.get("logo_pos", ""), "notitle": q.get("notitle") == "1",
    }


def _hex(value: str | None) -> tuple[int, int, int] | None:
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", (value or "").strip())
    if not m:
        return None
    v = m.group(1)
    return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)


# Deep, rich tones (editorial, not muddy mid-tones).  A cover with no colour of its own picks one by its title, so a
# row of folders reads as a set of distinct colours rather than eight shades of the posters' skin-tone orange.
RICH = [(27, 42, 74), (15, 76, 92), (19, 93, 71), (107, 30, 46), (74, 37, 80), (138, 59, 18), (46, 62, 102),
        (92, 26, 26), (28, 70, 110), (88, 52, 120), (12, 98, 92), (120, 84, 18)]


def rich_color(key: str) -> tuple[int, int, int]:
    return RICH[int(hashlib.sha1(key.encode()).hexdigest()[:6], 16) % len(RICH)]


def palette_from_images(imgs: list[Image.Image], key: str = "") -> tuple[int, int, int]:
    return rich_color(key or str(len(imgs)))


def glow(img: Image.Image, color: tuple[int, int, int], where: tuple[float, float] = (.25, .45), radius: float = .75,
         strength: float = .55) -> Image.Image:
    """Soft radial light (betterer's 'Glow' lighting) centred at `where`, in a lighter tint of `color`."""
    w, h = img.size
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    d = np.sqrt(((xx - w * where[0]) / (w * radius)) ** 2 + ((yy - h * where[1]) / (h * radius)) ** 2)
    a = (np.clip(1 - d, 0, 1) ** 2 * strength * 255).astype(np.uint8)
    light = tuple(min(255, int(v * 1.35 + 40)) for v in color)
    layer = Image.new("RGBA", (w, h), light + (0,))
    layer.putalpha(Image.fromarray(a, "L"))
    out = img.convert("RGBA")
    out.alpha_composite(layer)
    return out


def gradient_bg(w: int, h: int, color: tuple[int, int, int], color2: tuple[int, int, int] | None = None) -> Image.Image:
    """Soft light-to-dark diagonal of one colour (flat tint with depth), or colour -> colour2."""
    hi = np.array([min(255, v * 1.10 + 6) for v in color] if color2 is None else color, dtype=np.float32)
    lo = np.array([v * .80 for v in color] if color2 is None else color2, dtype=np.float32)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    t = (xx / w * .5 + yy / h * .5)[..., None]
    arr = hi + (lo - hi) * t
    return Image.fromarray(arr.clip(0, 255).astype(np.uint8), "RGB").convert("RGBA")


def vignette(img: Image.Image, strength: float = .55, power: float = 2.2) -> Image.Image:
    """Radial darkening toward the corners; strength 0..1 is the darkness at the very corner."""
    w, h = img.size
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    d = np.sqrt(((xx - w / 2) / (w / 2)) ** 2 + ((yy - h / 2) / (h / 2)) ** 2) / math.sqrt(2)
    a = (np.clip(d, 0, 1) ** power * strength * 255).astype(np.uint8)
    shade = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    shade.putalpha(Image.fromarray(a, "L"))
    out = img.convert("RGBA")
    out.alpha_composite(shade)
    return out


def shade(img: Image.Image, where: str = "bottom", strength: float = .78, extent: float = .6,
          color: tuple[int, int, int] = (0, 0, 0)) -> Image.Image:
    """Linear gradient of `color` fading in from an edge (bottom or left) so titles stay readable."""
    w, h = img.size
    if where == "left":
        t = np.clip(1 - np.linspace(0, 1, w, dtype=np.float32) / extent, 0, 1)
        a = np.tile(t, (h, 1))
    else:
        t = np.clip((np.linspace(0, 1, h, dtype=np.float32) - (1 - extent)) / extent, 0, 1)
        a = np.tile(t[:, None], (1, w))
    alpha = (a ** 1.5 * strength * 255).astype(np.uint8)
    layer = Image.new("RGBA", (w, h), color + (0,))
    layer.putalpha(Image.fromarray(alpha, "L"))
    out = img.convert("RGBA")
    out.alpha_composite(layer)
    return out


def rounded_tile(im: Image.Image, w: int, h: int, radius: int) -> Image.Image:
    """Cover-crop `im` into a w×h rounded tile; wide art (logos) is contained on a dark card instead."""
    if im.width / max(1, im.height) > .8:
        card = Image.new("RGBA", (w, h), (22, 22, 28, 255))
        im = im.convert("RGBA")
        sc = min(w * .84 / im.width, h * .84 / im.height)
        im = im.resize((max(1, int(im.width * sc)), max(1, int(im.height * sc))), Image.LANCZOS)
        card.alpha_composite(im, ((w - im.width) // 2, (h - im.height) // 2))
        tile = card
    else:
        tile = ImageOps.fit(im.convert("RGBA"), (w, h), Image.LANCZOS, centering=(.5, .35))
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius, fill=255)
    tile.putalpha(mask)
    return tile


def tilted_grid(posters: list[Image.Image], w: int, h: int, *, tile_w: int, cols: range, angle: float,
                centre: tuple[float, float], seed: int, ratio: float = 1.5) -> Image.Image:
    """Rotated, staggered poster grid with soft shadows that bleeds off the canvas (the 'Diagonal' look)."""
    out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    if not posters:
        return out
    th = int(tile_w * ratio)
    gap = int(tile_w * .075)
    side = int(max(w, h) * 2.3)
    layer = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    cx = cy = side // 2
    rnd = random.Random(seed)
    k = rnd.randrange(len(posters))
    for c in cols:
        yoff = (c % 2) * int((th + gap) * .5) + rnd.randrange(0, max(1, int(th * .2)))
        for r in range(-5, 5):
            x = cx + c * (tile_w + gap) - tile_w // 2
            y = cy + r * (th + gap) - th // 2 + yoff
            tile = rounded_tile(posters[k % len(posters)], tile_w, th, int(tile_w * .075))
            k += 1
            sh = Image.new("RGBA", (tile_w + 60, th + 60), (0, 0, 0, 0))
            sh.paste((0, 0, 0, 80), (30, 36, tile_w + 30, th + 36))
            layer.alpha_composite(sh.filter(ImageFilter.GaussianBlur(10)), (x - 30, y - 30))
            layer.alpha_composite(tile, (x, y))
    layer = layer.rotate(-angle, resample=Image.BICUBIC)
    tx, ty = int(w * centre[0]), int(h * centre[1])
    out.paste(layer.crop((cx - tx, cy - ty, cx - tx + w, cy - ty + h)), (0, 0))
    return out


_LAST: dict = {"w": 0}  # width in px of the widest line of the last draw_title call


def draw_title(img: Image.Image, title: str, sub: str = "", *, area: tuple[int, int, int, int],
               anchor: str = "mid", max_lines: int = 3, start: int | None = None, o: dict | None = None) -> Image.Image:
    """White bold title (auto-sized, wrapped) inside `area` = (x, y, w, h); anchor mid|bottom."""
    o = o or {}
    x0, y0, aw, ah = area
    d = ImageDraw.Draw(img)
    text = title.strip()
    text = text.upper() if o.get("case") == "upper" else text.title() if o.get("case") == "title" else text
    # One type scale for every cover: titles never exceed ~12% of the canvas height (poster: of its width), so
    # "Heist" and "Nickelodeon" read at the same size; longer titles wrap first and only then shrink.
    cap = int((img.height if img.width >= img.height else img.width) * .155)
    size = int(img.height * o["text_size"]) if o.get("text_size") else min(start or int(ah * .46), cap)
    floor = max(24, int(cap * .40))
    lines: list[str] = []
    fname = o.get("font")
    f = _font(size, fname)
    while True:
        f = _font(size, fname)
        words, lines, cur = text.split(), [], ""
        for wd in words:
            t = (cur + " " + wd).strip()
            if d.textlength(t, font=f) <= aw or not cur:
                cur = t
            else:
                lines.append(cur)
                cur = wd
        if cur:
            lines.append(cur)
        fits = len(lines) <= max_lines and all(d.textlength(l, font=f) <= aw for l in lines) and len(lines) * size * 1.02 <= ah
        if fits or size <= floor:
            break
        size -= 3
    lh = int(size * 1.02)
    _LAST["w"] = max((d.textlength(l, font=f) for l in lines), default=0)
    _LAST["lines"] = len(lines)
    subh = max(int(cap * .25), int(size * .25)) if sub else 0
    block = lh * len(lines) + (subh + int(size * .18) if sub else 0)
    y = y0 + (ah - block) // 2 if anchor == "mid" else y0 + ah - block
    center = o.get("align") == "center"
    color = tuple(o.get("text_color") or (255, 255, 255))

    def xpos(txt: str, font: ImageFont.FreeTypeFont) -> int:
        return x0 + int((aw - d.textlength(txt, font=font)) / 2) if center else x0

    if o.get("shadow", True):  # soft drop shadow keeps text legible on busy art
        shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
        sd = ImageDraw.Draw(shadow)
        for i, l in enumerate(lines):
            sd.text((xpos(l, f) + 3, y + i * lh + 4), l, font=f, fill=(0, 0, 0, 150))
        img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(5)))
    d = ImageDraw.Draw(img)
    for i, l in enumerate(lines):
        d.text((xpos(l, f), y + i * lh), l, font=f, fill=color + (255,))
    if sub:
        sf = _font(subh, fname)
        stxt = sub.upper()
        d.text((xpos(stxt, sf) + (0 if center else 3), y + lh * len(lines) + int(size * .14)), stxt, font=sf, fill=color + (225,))
    return img


def logo_color(logo: Image.Image) -> tuple[int, int, int] | None:
    """The logo's own brand colour (mean of its saturated opaque pixels), or None for white/black/grey marks."""
    im = logo.convert("RGBA").resize((96, max(1, int(96 * logo.height / max(1, logo.width)))), Image.LANCZOS)
    a = np.asarray(im).astype(np.float32) / 255
    rgb, alpha = a[..., :3], a[..., 3]
    mx, mn = rgb.max(-1), rgb.min(-1)
    sat = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1e-6), 0)
    m = (alpha > .5) & (sat > .35) & (mx > .2)
    if m.sum() < 30:
        return None
    c = (rgb[m].mean(0) * 255).astype(int)
    return int(c[0]), int(c[1]), int(c[2])


def _lum(c: tuple[int, int, int]) -> float:
    return .2126 * c[0] + .7152 * c[1] + .0722 * c[2]


def ink(logo: Image.Image, bg: tuple[int, int, int], mode: str) -> Image.Image:
    """Logo drawn for its background: white on dark or saturated colour, black on light, or untouched."""
    if mode == "color":
        return logo.convert("RGBA")
    if mode in ("auto", "white"):
        la = np.asarray(logo.convert("RGBA").getchannel("A")).astype(np.float32) / 255
        bb = Image.fromarray((la > .03).astype(np.uint8) * 255).getbbox()
        if bb:
            box = la[bb[1]:bb[3], bb[0]:bb[2]]
            if (box > .5).mean() < .10:  # hairline artwork: it vanishes when drawn as-is
                a = Image.fromarray((np.clip(la * 2.6, 0, 1) * 255).astype(np.uint8), "L").filter(ImageFilter.MaxFilter(3))
                out = Image.new("RGBA", logo.size, (20, 20, 22, 255) if _lum(bg) > 175 else (255, 255, 255, 255))
                out.putalpha(a)
                return out
    if mode == "auto" and logo_color(logo) is not None and abs(_lum(logo_color(logo)) - _lum(bg)) > 70:
        return logo.convert("RGBA")  # a coloured mark that already stands out (Hulu green on black)
    if mode == "auto":
        a = np.asarray(logo.convert("RGBA").resize((128, max(1, int(128 * logo.height / max(1, logo.width)))))).astype(np.float32)
        m = a[..., 3] > 128
        if m.sum() > 50:
            lum = (a[..., :3][m] @ np.array([.2126, .7152, .0722], dtype=np.float32)) / 255
            if lum.std() > .22:  # artwork with light and dark parts inside the shape: flattening it would erase it
                return logo.convert("RGBA")
    shape = logo.convert("RGBA").getchannel("A")
    out = Image.new("RGBA", logo.size, (20, 20, 22, 255) if _lum(bg) > 175 else (255, 255, 255, 255))
    out.putalpha(shape)
    return out


def whiten(logo: Image.Image) -> Image.Image:
    """Solid white version of a logo (uses its alpha as the shape)."""
    logo = logo.convert("RGBA")
    white = Image.new("RGBA", logo.size, (255, 255, 255, 255))
    white.putalpha(logo.getchannel("A"))
    return white


def trim(im: Image.Image) -> Image.Image:
    bbox = im.convert("RGBA").getchannel("A").getbbox()
    return im.crop(bbox) if bbox else im


# ───────────────────────── renderers ─────────────────────────


def logo_halo(img: Image.Image, logo: Image.Image, pos: tuple[int, int]) -> Image.Image:
    """Make a logo readable on any art: a wide soft dark halo, a tighter shadow, then the logo itself."""
    x, y = pos
    for blur, alpha, grow in ((26, 215, 14), (7, 205, 0)):
        sh = Image.new("RGBA", (logo.width + 120, logo.height + 120), (0, 0, 0, 0))
        a = logo.getchannel("A")
        if grow:
            a = a.filter(ImageFilter.MaxFilter(3)).resize(logo.size)
        sh.paste((0, 0, 0, alpha), (60, 60 + (6 if blur < 10 else 0)), a)
        img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(blur)), (x - 60, y - 60))
    img.alpha_composite(logo, (x, y))
    return img


def render_fanart(a: dict) -> Image.Image:
    """One backdrop, vignette + bottom shade, title lower-left (genres / decades / themes)."""
    W, H = a["size"]
    src = a["backdrops"][0] if a["backdrops"] else None
    if src is None:
        return render_collage(a)
    img = ImageOps.fit(src.convert("RGBA"), (W, H), Image.LANCZOS, centering=(.5, .4))
    img = vignette(img, .38, 2.6)
    if a["o"].get("notitle"):  # clear art only: the image, a light vignette and nothing else
        return img
    img = shade(img, "bottom", .86 if a["o"].get("logo_pos") == "bottom" else .72, .55 if a["o"].get("logo_pos") == "bottom" else .5)
    pad = int(W * .045)
    if a.get("logo") is not None and a["o"].get("logo_pos") == "bottom":  # logo centred at the bottom on a dark halo
        lg = trim(a["logo"].convert("RGBA")); lg = whiten(lg) if a.get("logo_mode") == "white" else ink(lg, (30, 30, 36), a.get("logo_mode", "auto"))
        sc = min(W * (.46 if W > H else .78) / lg.width, H * (.24 if W > H else .15) / lg.height)
        lg = lg.resize((max(1, int(lg.width * sc)), max(1, int(lg.height * sc))), Image.LANCZOS)
        return logo_halo(img, lg, ((W - lg.width) // 2, H - lg.height - int(H * .07)))
    if a.get("logo") is not None:  # the franchise's own title logo, lower-left, with a soft shadow
        lg = trim(a["logo"].convert("RGBA"))
        sc = min(W * .42 / lg.width, H * .28 / lg.height) if W > H else min(W * .78 / lg.width, H * .22 / lg.height)
        lg = lg.resize((max(1, int(lg.width * sc)), max(1, int(lg.height * sc))), Image.LANCZOS)
        sh = Image.new("RGBA", (lg.width + 40, lg.height + 40), (0, 0, 0, 0))
        sh.paste((0, 0, 0, 170), (20, 24), lg.getchannel("A"))
        lx = pad if W > H else (W - lg.width) // 2  # poster / square: centred
        img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(10)), (lx - 20, H - lg.height - int(H * .08) - 20))
        img.alpha_composite(lg, (lx, H - lg.height - int(H * .08)))
        return img
    if W <= H:
        oo = {**a["o"], "align": "center", "font": a["o"].get("font") if a["o"].get("font") not in ("", "oswald") else "oswaldb",
              "text_size": a["o"].get("text_size") or (.15 if W == H else .12)}
        return draw_title(img, a["title"], a["sub"], area=(int(W * .07), int(H * .55), int(W * .86), int(H * .38)),
                          anchor="bottom", max_lines=2, o=oo)
    return draw_title(img, a["title"], a["sub"], area=(pad, int(H * .55), int(W * .8), int(H * .38)), anchor="bottom",
                      max_lines=2, start=int(H * .15), o=a["o"])




def _waved_flag(flag: Image.Image, W: int, H: int, amp: float = .035, waves: float = 1.6) -> Image.Image:
    """The flag as cloth: rows displaced by a sine across the width, lit and shaded along the folds."""
    f = np.asarray(ImageOps.fit(flag.convert("RGB"), (W, int(H * (1 + 4 * amp))), Image.LANCZOS)).astype(np.float32)
    xs = np.arange(W, dtype=np.float32)
    ph = 2 * np.pi * waves * xs / W
    off = (np.sin(ph) * amp * H + 2 * amp * H).astype(np.int32)
    ys = np.arange(H)[:, None] + off[None, :]
    ys = np.clip(ys, 0, f.shape[0] - 1)
    out = f[ys, xs[None, :].astype(np.int32)]
    light = 1 + .22 * np.cos(ph)  # folds facing the light are brighter
    out = out * light[None, :, None]
    return Image.fromarray(out.clip(0, 255).astype(np.uint8), "RGB")


def _flag_colors(flag: Image.Image) -> list[tuple[int, int, int]]:
    """The flag's main colours, most saturated first (white/near-black dropped unless nothing else is left)."""
    sm = flag.convert("RGB").resize((64, 40))
    q = sm.quantize(colors=5, method=Image.MEDIANCUT).convert("RGB")
    cnt = sorted(q.getcolors(64 * 40), reverse=True)
    cols = [c for _, c in cnt]
    sat = lambda c: colorsys.rgb_to_hls(*(v / 255 for v in c))[2] * (1 - abs(colorsys.rgb_to_hls(*(v / 255 for v in c))[1] - .5) * 2)
    good = [c for c in cols if sat(c) > .18]
    return (sorted(good, key=sat, reverse=True) or cols)[:2]


def _country_landscape(a: dict, flag: Image.Image) -> Image.Image:
    """Landscape country cover: the flag waved like cloth and darkened as the ground of the left ~45%, the name in
    bold Oswald there, a tilted carousel of the country's films on the right (country_look=wash: the flag's
    colours as a duotone wash behind a full carousel, with a small flag chip by the title)."""
    W, H = a["size"]
    o = a["o"]
    look = o.get("country_look") or "cloth"
    tiles = a["posters"]
    tw = int(H * .34)
    if look == "wash":
        cols = _flag_colors(flag)
        c1 = cols[0]; c2 = cols[1] if len(cols) > 1 else cols[0]
        b1, _ = _duo_from(c1); _, a2 = _duo_from(c2)
        img = studio_bg(W, H, b1, tuple(int(v * .8) for v in c1), a.get("seed", 0))
        img = glow(img, a2, (.85, .85), .7, .35)
        img.alpha_composite(tilted_grid(tiles, W, H, tile_w=tw, cols=range(-1, 3), angle=o["angle"], centre=(.78, .5),
                                        seed=a["seed"]))
        img = shade(img, "left", .62, .5, tuple(int(v * .5) for v in b1))
        img = vignette(img, .32)
        # flag chip above the title
        cw = int(W * .11); ch = int(cw * 2 / 3)
        fl = ImageOps.fit(flag.convert("RGBA"), (cw, ch), Image.LANCZOS)
        m = Image.new("L", (cw, ch), 0); ImageDraw.Draw(m).rounded_rectangle((0, 0, cw - 1, ch - 1), int(cw * .08), fill=255)
        fl.putalpha(m)
        x0 = int(W * .06)
        d = ImageDraw.Draw(img)
        f, lines, size = _fit_text(d, a["title"].upper(), "oswaldb", int(W * .36), int(H * .30), 2, cap=int(H * .22))
        th = size * len(lines)
        y = (H - (ch + int(H * .05) + th)) // 2
        img.alpha_composite(fl, (x0, y))
        _put_text(img, lines, f, size, x0, y + ch + int(H * .05), int(W * .36), (255, 255, 255), shadow=110)
        return img
    # cloth: waved flag as the left ground, melting into a dark tone of its main colour under the carousel
    cols = _flag_colors(flag)
    deep = tuple(int(v) for v in _duo_from(cols[0])[0])
    img = Image.new("RGBA", (W, H), deep + (255,))
    img.alpha_composite(tilted_grid(tiles, W, H, tile_w=tw, cols=range(-1, 3), angle=o["angle"], centre=(.80, .5),
                                    seed=a["seed"]))
    fw = int(W * .58)
    cloth = _waved_flag(flag, fw, H)
    hsv = np.asarray(cloth.convert("HSV")).astype(np.float32)
    bright = float(np.asarray(flag.convert("L").resize((32, 20))).mean())
    hsv[..., 1] *= .80; hsv[..., 2] *= (.40 if bright > 150 else .50)  # white-heavy flags (Japan, Korea) go darker
    cloth = Image.fromarray(hsv.clip(0, 255).astype(np.uint8), "HSV").convert("RGBA")
    xs = np.linspace(0, 1, fw, dtype=np.float32)
    alpha = (np.clip((1 - xs) / .32, 0, 1) ** 1.4 * 255).astype(np.uint8)
    cloth.putalpha(Image.fromarray(np.tile(alpha[None, :], (H, 1)), "L"))
    img.alpha_composite(cloth, (0, 0))
    img = shade(img, "bottom", .35, .35, deep)
    img = vignette(img, .34)
    d = ImageDraw.Draw(img)
    aw = int(W * .40)
    f, lines, size = _fit_text(d, a["title"].upper(), "oswaldb", aw, int(H * .34), 2, cap=int(H * .24))
    th = int(size * .98) * (len(lines) - 1) + (f.getbbox("H")[3] - f.getbbox("H")[1])
    _put_text(img, lines, f, size, int(W * .05), (H - th) // 2, aw, (255, 255, 255), center=True, shadow=130)
    return img


def render_country(a: dict) -> Image.Image:
    """Country: the flag itself as the background (crisp, slightly muted, with a cloth-like light falloff and a dark
    lower band), the name lower-left.  A backdrop is used only when asked for with bg_mode=backdrop."""
    W, H = a["size"]
    flag = a["flag"]
    if flag is None:
        return render_collage(a)
    if W > H and a["posters"] and a["o"].get("bg_mode") != "backdrop":
        return _country_landscape(a, flag)
    if a["o"].get("bg_mode") == "backdrop" and a["backdrops"]:
        bg = ImageOps.fit(a["backdrops"][0].convert("RGBA"), (W, H), Image.LANCZOS, centering=(.5, .4))
    else:
        f = flag.convert("RGB")
        bg = ImageOps.fit(f, (W, H), Image.LANCZOS)
        hsv = np.asarray(bg.convert("HSV")).astype(np.float32)
        hsv[..., 1] *= .82
        hsv[..., 2] *= .80
        bg = Image.fromarray(hsv.clip(0, 255).astype(np.uint8), "HSV").convert("RGBA")
        bg = glow(bg, (200, 200, 200), (.3, .3), .9, .18)
    bg = vignette(bg, .55, 2.2)
    bg = shade(bg, "bottom", .82, .55)
    pad = int(W * .045) if W > H else int(W * .07)
    o = a["o"] if W > H else {**a["o"], "text_size": a["o"].get("text_size") or (.17 if W == H else .14), "align": "center",
                              "font": a["o"].get("font") if a["o"].get("font") not in ("", "oswald") else "oswaldb"}
    return draw_title(bg, a["title"], a["sub"], area=(pad, int(H * .55), W - 2 * pad if W <= H else int(W * .8), int(H * .38)),
                      anchor="bottom", max_lines=2, start=int(H * .15), o=o)


def render_person(a: dict) -> Image.Image:
    """Black-and-white portrait card (directors / actors): the portrait large on one side, melting into charcoal,
    the name in clean light type on the clear side.  `side=right` puts the portrait on the right."""
    W, H = a["size"]
    p = a["portrait"]
    if p is None:
        return render_collage(a)
    o = a["o"]
    if W <= H:  # poster / square: the portrait fills the frame from the top, the name sits in the dark bottom band
        base = Image.new("RGBA", (W, H), (22, 22, 24, 255))
        pim = ImageOps.autocontrast(ImageOps.grayscale(p.convert("RGB")), cutoff=1).convert("RGBA")
        ph = int(H * (.86 if W < H else .92))
        pim = ImageOps.fit(pim, (W, ph), Image.LANCZOS, centering=(.5, .22))
        ys = np.linspace(0, 1, ph, dtype=np.float32)
        alpha = (np.clip((1 - ys) / .30, 0, 1) * 255).astype(np.uint8)
        pim.putalpha(Image.fromarray(np.tile(alpha[:, None], (1, W)), "L"))
        base.alpha_composite(pim, (0, 0))
        base = vignette(base, .40, 2.4)
        pad = int(W * .07)
        oo = {**o, "text_color": o.get("text_color") if o.get("text_color") != (255, 255, 255) else (236, 236, 238),
              "text_size": o.get("text_size") or (.115 if W == H else .095), "align": "center",
              "font": o.get("font") if o.get("font") not in ("", "oswald") else "oswaldb"}
        return draw_title(base, a["title"], a["sub"], area=(pad, int(H * .62), W - 2 * pad, int(H * .32)), anchor="bottom",
                          max_lines=2, o=oo)
    right = a.get("side") == "right"
    base = Image.new("RGBA", (W, H), (22, 22, 24, 255))
    base = glow(base, (40, 40, 44), (.72 if not right else .28, .45), .9, .5)
    ph = int(H * 1.05)
    pw = int(p.width * ph / p.height)
    pim = ImageOps.grayscale(p.convert("RGB"))
    pim = ImageOps.autocontrast(pim, cutoff=1).convert("RGBA")
    pim = pim.resize((pw, ph), Image.LANCZOS)
    xs = np.linspace(0, 1, pw, dtype=np.float32)
    ramp = np.clip((1 - xs) / .35, 0, 1) if not right else np.clip(xs / .35, 0, 1)
    ys = np.linspace(0, 1, ph, dtype=np.float32)
    vramp = np.clip((1 - ys) / .18, 0, 1)
    alpha = (np.minimum(ramp[None, :], vramp[:, None]) * 255).astype(np.uint8)
    pim.putalpha(Image.fromarray(alpha, "L"))
    px = int(W * .02) if not right else W - pw - int(W * .02)
    base.alpha_composite(pim, (px, H - ph))
    base = vignette(base, .45, 2.4)
    pad = int(W * .05)
    tx = px + pw - int(pw * .12) if not right else pad
    tw = (W - tx - pad) if not right else (px - pad + int(pw * .1))
    oo = {**o, "text_color": o.get("text_color") if o.get("text_color") != (255, 255, 255) else (232, 232, 234)}
    return draw_title(base, a["title"], a["sub"], area=(max(tx, int(W * .42)) if not right else tx, 0,
                                                       min(tw, int(W * .53)), H), anchor="mid", max_lines=3, o=oo)


# Curated duotones: (deep base, lighter accent).  Every carousel cover with no brand colour gets one of these, so the
# whole app reads as one family: a dark ground, a soft lit corner in a sister hue, a second faint glow, fine grain.
PALETTES = {
    "midnight": ((14, 22, 48), (45, 76, 143)), "ocean": ((6, 43, 51), (27, 127, 140)), "forest": ((11, 42, 32), (46, 125, 91)),
    "wine": ((42, 10, 20), (140, 36, 64)), "plum": ((30, 15, 46), (107, 63, 160)), "ember": ((43, 18, 6), (181, 82, 28)),
    "dusk": ((34, 20, 51), (192, 73, 122)), "slate": ((18, 22, 29), (74, 90, 114)), "gold": ((36, 26, 6), (168, 128, 31)),
    "crimson": ((38, 7, 7), (163, 36, 43)), "teal": ((4, 34, 31), (22, 137, 122)), "indigo": ((18, 15, 51), (75, 63, 192)),
}
PALETTE_ORDER = list(PALETTES)


def _duo_from(color: tuple[int, int, int]) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """A duotone for an arbitrary colour: the colour lifted as the accent, a deep version as the base."""
    h, l, s_ = colorsys.rgb_to_hls(*(v / 255 for v in color))
    base = colorsys.hls_to_rgb(h, .09, min(1, s_ * .9 + .1))
    acc = colorsys.hls_to_rgb(h, .42, min(1, s_ + .1))
    return tuple(int(v * 255) for v in base), tuple(int(v * 255) for v in acc)


def studio_bg(w: int, h: int, base: tuple[int, int, int], acc: tuple[int, int, int], seed: int = 0) -> Image.Image:
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    b = np.array(base, np.float32); a = np.array(acc, np.float32)
    # main light from the upper left, a faint sister glow lower right (hue-shifted accent)
    d1 = np.sqrt(((xx - w * .18) / (w * .95)) ** 2 + ((yy - h * .22) / (h * 1.15)) ** 2)
    t1 = np.clip(1 - d1, 0, 1) ** 1.6
    hh, ll, ss = colorsys.rgb_to_hls(*(v / 255 for v in acc))
    a2 = np.array([v * 255 for v in colorsys.hls_to_rgb((hh + .08) % 1, ll * .8, ss)], np.float32)
    d2 = np.sqrt(((xx - w * .92) / (w * .6)) ** 2 + ((yy - h * .95) / (h * .7)) ** 2)
    t2 = np.clip(1 - d2, 0, 1) ** 2 * .45
    arr = b + (a - b) * t1[..., None] + (a2 - b) * t2[..., None] * (1 - t1[..., None])
    rng = np.random.default_rng(seed)
    arr += rng.normal(0, 3.2, (h, w, 1)).astype(np.float32)  # film grain
    return Image.fromarray(arr.clip(0, 255).astype(np.uint8), "RGB").convert("RGBA")


def _background(a: dict, color: tuple[int, int, int]) -> Image.Image:
    W, H = a["size"]
    o = a["o"]
    if a.get("bgimg") is not None:  # an image behind everything: blurred, darkened, tinted with the colour
        bg = ImageOps.fit(a["bgimg"].convert("RGBA"), (W, H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(10))
        bg = Image.blend(bg, Image.new("RGBA", (W, H), tuple(int(v * .5) for v in color) + (255,)), .55)
        return bg
    if o.get("lighting") == "studio":
        pal = PALETTES.get(o.get("palette", ""))
        base, acc = pal if pal else _duo_from(color)
        if o["bg2"]:
            base = o["bg2"]
        return studio_bg(W, H, base, acc, a.get("seed", 0))
    bg = gradient_bg(W, H, color, o["bg2"])
    if o.get("lighting") == "glow":
        bg = glow(bg, color, (.22, .42), .8, .38)
    elif o.get("lighting") == "plain":
        bg = Image.new("RGBA", (W, H), color + (255,))
    return bg


def _band_logo(img: Image.Image, logo: Image.Image, area: tuple[int, int, int, int], center: bool) -> tuple[int, int]:
    """Fit a logo into `area` (x, y, w, h), vertically centred, with a soft shadow; returns its (top, bottom)."""
    x0, y0, aw, ah = area
    sc = min(aw / logo.width, ah / logo.height)
    logo = logo.resize((max(1, int(logo.width * sc)), max(1, int(logo.height * sc))), Image.LANCZOS)
    lx = x0 + (aw - logo.width) // 2 if center else x0
    ly = y0 + (ah - logo.height) // 2
    sh = Image.new("RGBA", (logo.width + 40, logo.height + 40), (0, 0, 0, 0))
    sh.paste((0, 0, 0, 150), (20, 24), logo.getchannel("A"))
    img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(10)), (lx - 20, ly - 20))
    img.alpha_composite(logo, (lx, ly))
    return ly, ly + logo.height


def _carousel_tall(a: dict, img: Image.Image, color: tuple[int, int, int], tiles: list[Image.Image], wide: bool) -> Image.Image:
    """Carousel for poster (2:3) and square covers.  The side-by-side landscape layout squeezes the title into a
    third of a narrow frame, so here the tilted grid fills the frame and bleeds off every edge, and a scrim in the
    cover's own dark tone rises from the bottom; the title (or the brand logo) sits in that band, large and left."""
    W, H = a["size"]
    o = a["o"]
    sq = W == H
    band = .36 if sq else .32  # share of the height reserved for the title band
    tw = int(W * (o["tile_w"] or ((.50 if sq else .60) if wide else (.27 if sq else .34))))
    grid_c = (o["cx"] or .5, (1 - band) / 2 + .04)
    img.alpha_composite(tilted_grid(tiles, W, H, tile_w=tw, cols=range(-4, 5), angle=o["angle"], centre=grid_c,
                                    seed=a["seed"], ratio=9 / 16 if wide else 1.5))
    dark = tuple(int(v * .42) for v in color)
    # Scrim in the cover's dark tone: clear over the top of the grid, rising through the band's upper edge, near
    # solid under the title, so a thin logo or a long title never fights the posters behind it.
    ys = np.linspace(0, 1, H, dtype=np.float32)
    top, solid = 1 - band - .16, 1 - band + .08
    ramp = np.clip((ys - top) / (solid - top), 0, 1)
    alpha = ((ramp ** 1.3) * .93 * 255).astype(np.uint8)
    scrim = Image.new("RGBA", (W, H), dark + (0,))
    scrim.putalpha(Image.fromarray(np.tile(alpha[:, None], (1, W)), "L"))
    img = img.convert("RGBA")
    img.alpha_composite(scrim)
    img = vignette(img, o["vig"] if o["vig"] >= 0 else .30)
    pad = int(W * .07)
    bx, by, bw, bh = pad, int(H * (1 - band)), W - 2 * pad, int(H * band) - int(H * .07)
    center = o.get("align") == "center"
    logo = a.get("logo")
    if logo is not None:
        logo = trim(logo)
        logo = whiten(logo) if a["logo_mode"] == "white" else ink(logo, dark, a["logo_mode"])
        with_title = bool(a["title"] and a.get("title_with_logo"))
        lh = int(bh * (.62 if with_title else .90) * min(1.1, o["logo_scale"]))
        top, bottom = _band_logo(img, logo, (bx, by + (bh - lh) // 2 - (int(bh * .14) if with_title else 0),
                                             int(bw * .86), lh), center)
        if with_title:
            draw_title(img, a["title"], a["sub"], area=(bx, bottom + int(H * .015), bw, by + bh - bottom), o=o, max_lines=1)
        return img
    words = (a.get("title") or "").split()
    short = bool(words) and len("".join(words)) <= 24 and len(words) <= 4
    big = o.get("cascade") or short
    # text_size from a landscape recipe (fraction of the height) is far too big for a tall frame: use the band's scale
    oo = dict(o, text_size=(.19 if sq else .165) if big else (.12 if sq else .10))
    if o.get("cascade"):
        oo["shadow"] = False
    return draw_title(img, a["title"], a["sub"], area=(bx, by, bw, bh), anchor="bottom", max_lines=2, o=oo)


def _field(W: int, H: int, color: tuple[int, int, int], palette: str = "", seed: int = 0, flat: bool = False) -> Image.Image:
    """Colour field for small tiles: the accent at the top melting into the deep base at the bottom, one soft light in
    the upper left and fine grain.  flat=True (brand squares) keeps it close to the brand colour itself."""
    base, acc = PALETTES[palette] if palette in PALETTES else _duo_from(color)
    if flat:
        acc = color
        h, l, s_ = colorsys.rgb_to_hls(*(v / 255 for v in color))
        base = tuple(int(v * 255) for v in colorsys.hls_to_rgb(h, max(0, l * .62), s_))
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    t = (yy / H) ** .9
    b, a_ = np.array(base, np.float32), np.array(acc, np.float32)
    arr = a_ + (b - a_) * t[..., None]
    d = np.sqrt(((xx - W * .2) / (W * .9)) ** 2 + ((yy - H * .12) / (H * .7)) ** 2)
    light = np.clip(1 - d, 0, 1) ** 2 * (.16 if flat else .22)
    arr = arr + (255 - arr) * light[..., None] * .5
    arr += np.random.default_rng(seed).normal(0, 2.6, (H, W, 1)).astype(np.float32)
    return Image.fromarray(arr.clip(0, 255).astype(np.uint8), "RGB").convert("RGBA")


def _fit_text(d: ImageDraw.ImageDraw, text: str, fname: str, aw: int, ah: int, max_lines: int = 2,
              cap: int = 10_000) -> tuple[ImageFont.FreeTypeFont, list[str], int]:
    """Largest font size at which `text` fits `aw`×`ah` in at most `max_lines` balanced lines."""
    words = text.split()
    splits = [[text]]
    if max_lines >= 2 and len(words) > 1:
        splits += [[" ".join(words[:i]), " ".join(words[i:])] for i in range(1, len(words))]
    best = None
    for lines in splits:
        lo, hi = 8, min(cap, ah)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            f = _font(mid, fname)
            asc, desc = f.getmetrics()
            ok = all(d.textlength(l, font=f) <= aw for l in lines) and len(lines) * mid * 1.0 <= ah
            lo, hi = (mid, hi) if ok else (lo, mid - 1)
        if best is None or lo > best[2] * 1.12:  # prefer one line unless two lines are clearly bigger
            best = (_font(lo, fname), lines, lo)
    return best


def _put_text(img: Image.Image, lines: list[str], f: ImageFont.FreeTypeFont, size: int, x: int, y: int, aw: int,
              color: tuple[int, int, int], center: bool = False, shadow: int = 0) -> int:
    """Draw lines from the top of their caps at y; returns the bottom y."""
    d = ImageDraw.Draw(img)
    top_off = f.getbbox("H")[1]
    lh = int(size * .98)
    if shadow:
        sh = Image.new("RGBA", img.size, (0, 0, 0, 0))
        sd = ImageDraw.Draw(sh)
    for i, l in enumerate(lines):
        lw = d.textlength(l, font=f)
        lx = x + int((aw - lw) / 2) if center else x
        ly = y + i * lh - top_off
        if shadow:
            sd.text((lx + 2, ly + 4), l, font=f, fill=(0, 0, 0, shadow))
        else:
            d.text((lx, ly), l, font=f, fill=color + (255,))
    if shadow:
        img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(max(3, size // 30))))
        return _put_text(img, lines, f, size, x, y, aw, color, center, 0)
    return y + (len(lines) - 1) * lh + (f.getbbox("H")[3] - top_off)


def _fan(img: Image.Image, tiles: list[Image.Image], cx: float, top: float, w: float, seed: int,
         n: int = 3, spread: float = .52, tilt: float = 8.0, ratio: float = 1.5) -> None:
    """A fan of n posters: the middle one upright and largest, the others smaller, tilted and tucked behind it."""
    if not tiles:
        return
    W, H = img.size
    rnd = random.Random(seed)
    pool = tiles[:]
    k = rnd.randrange(len(pool))
    pick = [pool[(k + i) % len(pool)] for i in range(min(n, len(pool)))]
    tw = int(W * w); th = int(tw * ratio)
    order = [(1, -1), (2, 1)] if len(pick) >= 3 else ([(1, 1)] if len(pick) == 2 else [])
    for idx, side in order:  # back tiles first
        sw, shh = int(tw * .84), int(th * .84)
        t = rounded_tile(pick[idx], sw, shh, int(sw * .06))
        t = t.rotate(-tilt * side, resample=Image.BICUBIC, expand=True)
        px = int(W * cx + side * tw * spread - t.width / 2)
        py = int(H * top + th * .10)
        sh = Image.new("RGBA", (t.width + 80, t.height + 80), (0, 0, 0, 0))
        sh.paste((0, 0, 0, 120), (40, 52), t.getchannel("A"))
        img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(16)), (px - 40, py - 40))
        dim = Image.new("RGBA", t.size, (0, 0, 0, 0)); dim.putalpha(t.getchannel("A").point(lambda v: v * 38 // 100))
        img.alpha_composite(t, (px, py)); img.alpha_composite(dim, (px, py))
    t = rounded_tile(pick[0], tw, th, int(tw * .06))
    px, py = int(W * cx - tw / 2), int(H * top)
    sh = Image.new("RGBA", (tw + 100, th + 100), (0, 0, 0, 0))
    sh.paste((0, 0, 0, 150), (50, 64, tw + 50, th + 64))
    img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(20)), (px - 50, py - 50))
    img.alpha_composite(t, (px, py))


def _clean_tall(a: dict, color: tuple[int, int, int], tiles: list[Image.Image]) -> Image.Image:
    """Poster (2:3) and square covers, after the fusion-starter-kit widgets: one colour field, one subject, one line
    of text.  Square + logo: the logo alone on the brand colour.  Poster + logo: logo in the top third, a fan of three
    posters below.  No logo: the title huge across the top (condensed, bold), the poster fan underneath."""
    W, H = a["size"]
    o = a["o"]
    sq = W == H
    logo = a.get("logo")
    brand = bool(a.get("brand_id")) or (a["color"] is not None)
    img = _field(W, H, color, o.get("palette", ""), a.get("seed", 0), flat=logo is not None)
    pad = int(W * .07)
    field_top = img.getpixel((W // 2, int(H * .1)))[:3]
    if logo is not None:
        logo = trim(logo)
        logo = whiten(logo) if a["logo_mode"] == "white" else ink(logo, field_top, a["logo_mode"])
        if a["logo_mode"] == "auto":  # a mixed-tone mark kept as-is can still sink into the field (Sony on teal)
            px = np.asarray(logo.convert("RGBA")).astype(np.float32)
            m = px[..., 3] > 128
            if m.sum() > 50:
                ml = float((px[..., :3][m] @ np.array([.2126, .7152, .0722], dtype=np.float32)).mean())
                if abs(ml - _lum(field_top)) < 70:
                    shape_a = logo.getchannel("A")
                    logo = Image.new("RGBA", logo.size, (20, 20, 22, 255) if _lum(field_top) > 175 else (255, 255, 255, 255))
                    logo.putalpha(shape_a)
        ar = logo.width / max(1, logo.height)
        if sq:
            # the logo alone, centred; wide wordmarks get 70% of the width, compact marks 46% of the height
            lw = min(W * .70 * o["logo_scale"], H * .46 * o["logo_scale"] * ar)
            lg = logo.resize((max(1, int(lw)), max(1, int(lw / ar))), Image.LANCZOS)
            _band_logo(img, lg, ((W - lg.width) // 2, (H - lg.height) // 2, lg.width, lg.height), True)
            return vignette(img, .22)
        if not tiles:  # nothing to fan: the logo alone, centred, as on the square
            lw = min(W * .74 * o["logo_scale"], H * .30 * o["logo_scale"] * ar)
            lg = logo.resize((max(1, int(lw)), max(1, int(lw / ar))), Image.LANCZOS)
            _band_logo(img, lg, ((W - lg.width) // 2, (H - lg.height) // 2, lg.width, lg.height), True)
            return vignette(img, .22)
        _fan(img, tiles, .5, .40, .52, a["seed"])
        img = shade(img, "bottom", .55, .25, tuple(int(v * .35) for v in color))
        lw = min(W * .74 * o["logo_scale"], H * (.19 if ar > 2.2 else .25) * o["logo_scale"] * ar)
        lg = logo.resize((max(1, int(lw)), max(1, int(lw / ar))), Image.LANCZOS)
        _band_logo(img, lg, ((W - lg.width) // 2, int(H * .205) - lg.height // 2, lg.width, lg.height), True)
        return vignette(img, .25)
    title = (a.get("title") or "").strip()
    one_word = len(title.split()) == 1
    text = title.upper() if (one_word and not any(ch.isdigit() for ch in title)) or o.get("case") == "upper" else title
    fname = o.get("font") if o.get("font") not in ("", "oswald") else "oswaldb"
    tc = (24, 22, 28) if _lum(field_top) > 175 else (255, 255, 255)
    d = ImageDraw.Draw(img)
    if not tiles:  # no posters (live channels, empty lists): the title alone, centred in the frame
        f, lines, size = _fit_text(d, text, fname, W - 2 * pad, int(H * (.42 if sq else .34)), 2, cap=int(H * (.26 if sq else .2)))
        th = int(size * .98) * (len(lines) - 1) + (f.getbbox("H")[3] - f.getbbox("H")[1])
        _put_text(img, lines, f, size, pad, (H - th) // 2, W - 2 * pad, tc, center=True)
        return vignette(img, .22)
    if sq:
        f, lines, size = _fit_text(d, text, fname, W - 2 * pad, int(H * .30), 2, cap=int(H * .26))
        bottom = _put_text(img, lines, f, size, pad, int(H * .075), W - 2 * pad, tc, center=True)
        top = max(.40, bottom / H + .06)
        _fan(img, tiles, .5, top, .36, a["seed"], spread=.66)
    else:
        f, lines, size = _fit_text(d, text, fname, W - 2 * pad, int(H * .27), 2, cap=int(H * .22))
        bottom = _put_text(img, lines, f, size, pad, int(H * .06), W - 2 * pad, tc, center=True)
        top = max(.30, bottom / H + .05)
        _fan(img, tiles, .5, top, .56, a["seed"], spread=.50)
    if a.get("sub"):
        sf = _font(int(H * .032), "inter")
        ImageDraw.Draw(img).text((pad, H - pad - int(H * .032)), a["sub"].upper(), font=sf, fill=tc + (220,))
    return vignette(img, .22)


def render_carousel(a: dict) -> Image.Image:
    """The carousel look: the subject's own art on one side (a logo, a portrait chip, or just text), a tilted grid of
    posters (or 16:9 stills with tile=wide) on the other.  Every visual choice has a query option, see COVERS.md."""
    W, H = a["size"]
    o = a["o"]
    land = W >= H
    wide = a.get("tile") == "wide"
    tiles: list[Image.Image] = a["posters"]
    lc = logo_color(a["logo"]) if a.get("logo") is not None else None
    if lc is not None and _lum(lc) > 200:
        lc = None
    color = (a["color"] or _hex(SERVICE_COLORS.get(a.get("brand_id", ""))) or
             (tuple(int(v * .82) for v in lc) if lc else None) or
             (PALETTES[o["palette"]][1] if o.get("palette") in PALETTES else None) or rich_color(a["title"]))
    img = _background(a, color)
    if W <= H:  # poster and square: one idea per tile (layout=grid keeps the full tilted grid with a bottom band)
        if o.get("layout") == "grid":
            return _carousel_tall(a, img, color, tiles, wide)
        return _clean_tall(a, color, tiles)
    place = o["carousel"] if o["carousel"] in ("right", "left", "full") else "right"
    tw = int((H if land else W) * (o["tile_w"] or ((.52 if wide else .34) if land else (.56 if wide else .34))))
    cx = o["cx"] or {"right": (.83 if wide else .78), "left": .22, "full": .5}[place]
    if not land:
        cx = .52
    cy = .5 if land else .30
    cols = ((range(-2, 2) if place == "left" else range(-1, 3)) if (land and place != "full")
            else range(-3, 4) if land else range(-2, 2))
    if wide and land and place != "full":  # 16:9 tiles are wider, so one column fewer keeps the text side clear
        cols = range(-2, 1) if place == "left" else range(-1, 2)
    words = (a.get("title") or "").split()
    short = bool(words) and len("".join(words)) <= 24 and len(words) <= 4
    if o["tmode"] in ("over", "stack") and land and a.get("logo") is None:
        # text=over : full-size title drawn AFTER the posters, on a dark scrim + glow that fades out across them, so no letter is hidden.
        # text=stack: full-size title left, three 16:9 cards stacked (fan) on the right; nothing overlaps.
        dark = tuple(int(v * .30) for v in color)
        tsz = o["text_size"] or .30
        big = dict(o, text_size=tsz, shadow=True, font=o.get("font") or "oswald")
        area = (int(W * .05), 0, int(W * (.62 if o["tmode"] == "over" else .50)), H)
        if o["tmode"] == "over":
            img.alpha_composite(tilted_grid(tiles, W, H, tile_w=tw, cols=range(-1, 2), angle=o["angle"], centre=(o["cx"] or .84, cy),
                                            seed=a["seed"], ratio=9 / 16 if wide else 1.5))
            img = shade(img, "left", o["scrim"] if o["scrim"] > .55 else .90, .78, dark)
        else:
            cw = .38; th_f = cw * (9 / 16) * W / H
            _fan(img, tiles, .735, max(.04, (1 - th_f) / 2 - .04), cw, a["seed"], spread=.66, tilt=9.0, ratio=9 / 16)
            img = shade(img, "left", .35, .5, dark)
        img = img.convert("RGBA")
        glow = Image.new("RGBA", img.size, (0, 0, 0, 0))
        draw_title(glow, a["title"], a["sub"], area=area, anchor="mid", max_lines=2, o=dict(big, text_color=(0, 0, 0), shadow=False))
        halo = glow.filter(ImageFilter.GaussianBlur(max(10, int(H * .03))))
        halo.putalpha(halo.getchannel("A").point(lambda v: min(255, v * 2)))
        img.alpha_composite(halo)
        img = draw_title(img, a["title"], a["sub"], area=area, anchor="mid", max_lines=2, o=big)
        return vignette(img, o["vig"] if o["vig"] >= 0 else .32)
    if (o.get("cascade") or (o.get("cascade_auto") and short)) and land and a.get("logo") is None:
        # The original subtle look: the title set large on the ground layer, plain white Oswald with no shadow, and the poster grid lands on top of
        # the END of the word so only a sliver of the last letter slips under the first card.  What changed: the grid now adapts to the title
        # instead of the title shrinking.  A short title keeps the normal grid; a long one gets smaller cards pushed further right (the grid may bleed
        # off the edge), so the overlap stays about `overlap_px` wide whatever the word length.  Title size is only reduced as a last resort.
        big = dict(o, text_size=o["text_size"] or .30, shadow=False, font=o.get("font") or "oswald")
        area = (int(W * .05), 0, int(W * .66), H)
        probe = draw_title(Image.new("RGBA", (W, H)), a["title"], a["sub"], area=area, anchor="mid", max_lines=2, o=big)
        sliver = int(W * o["sliver"]); gw_k = 1.075 * 1.9; right_cap = 1.12 * W
        min_tw = int(H * .21)
        text_right = int(W * .05) + _LAST["w"]
        edge = text_right - sliver + (int(W * .035) if _LAST.get("lines", 1) > 1 else 0)  # lower rows of the tilted grid reach further left than mid-height
        tw_fit = int((right_cap - edge) / gw_k)          # biggest card width that still fits with the grid centre at right_cap
        if tw_fit < min_tw and not o["overlap"]:        # even the smallest cards would swallow the word: shrink the title a little
            scale = max(.78, ((right_cap - min_tw * gw_k) + sliver - int(W * .05)) / max(1, _LAST["w"]))
            big["text_size"] = big["text_size"] * min(1.0, scale)
            draw_title(Image.new("RGBA", (W, H)), a["title"], a["sub"], area=area, anchor="mid", max_lines=2, o=big)
            text_right = int(W * .05) + _LAST["w"]; edge = text_right - sliver + (int(W * .035) if _LAST.get("lines", 1) > 1 else 0); tw_fit = int((right_cap - edge) / gw_k)
        tw_use = max(min_tw, min(tw, tw_fit))
        cx_cascade = min(1.12, max(.60, (edge + gw_k * tw_use) / W))
        img = draw_title(img, a["title"], a["sub"], area=area, anchor="mid", max_lines=2, o=big)
        img.alpha_composite(tilted_grid(tiles, W, H, tile_w=tw_use, cols=range(-1, 2), angle=o["angle"], centre=(cx_cascade, cy),
                                        seed=a["seed"], ratio=9 / 16 if wide else 1.5))
        return vignette(img, o["vig"] if o["vig"] >= 0 else .3)
    img.alpha_composite(tilted_grid(tiles, W, H, tile_w=tw, cols=cols, angle=o["angle"], centre=(cx, cy),
                                    seed=a["seed"], ratio=9 / 16 if wide else 1.5))
    dark = tuple(int(v * .55) for v in color)
    sh = o["shade"] if o["shade"] >= 0 else .5
    if place == "full":
        img = shade(img, "bottom", min(.97, sh + .4), .85, dark)
    elif place == "left" and land:
        mirrored = shade(img.transpose(Image.FLIP_LEFT_RIGHT), "left", sh, .5, dark)
        img = mirrored.transpose(Image.FLIP_LEFT_RIGHT)
    elif land:
        img = shade(img, "left", sh, .5, dark)
    else:
        img = shade(img, "bottom", .92, .5, tuple(int(v * .5) for v in color))
    img = vignette(img, o["vig"] if o["vig"] >= 0 else .35)

    pad = int(W * .05)
    if place == "left" and land:
        x_text, left_w = int(W * .58), int(W * .36)
    elif place == "full":
        x_text, left_w = pad, W - 2 * pad
    else:
        x_text, left_w = pad, (int(W * .33) if land else W - 2 * pad)
    y_text = (0, H)
    logo, portrait = a.get("logo"), (a.get("portrait") if o.get("chip") else None)
    if logo is not None:
        logo = trim(logo)
        logo = whiten(logo) if a["logo_mode"] == "white" else ink(logo, color, a["logo_mode"])
        low = o["logo_pos"] == "bottom" and land
        sc = min(left_w / logo.width, (H * (.26 if low else .30) * o["logo_scale"]) / logo.height)
        logo = logo.resize((max(1, int(logo.width * sc)), max(1, int(logo.height * sc))), Image.LANCZOS)
        lx = x_text + (left_w - logo.width) // 2 if (o["align"] == "center" or place == "full") else x_text
        ly = (H - logo.height) // 2 if (land or place == "full") else int(H * .55)
        if low: ly = H - logo.height - int(H * .07)  # logo_pos=bottom: centred at the bottom edge (use with carousel=full)
        if low: logo_halo(img, logo, (lx, ly))
        else: img.alpha_composite(logo, (lx, ly))
        if a["title"] and a.get("title_with_logo"):
            draw_title(img, a["title"], a["sub"], area=(x_text, ly + logo.height + 20, left_w, int(H * .2)), o=o, max_lines=2)
        return img
    if portrait is not None:
        d = int(H * .26) if land else int(W * .34)
        chip = ImageOps.fit(portrait.convert("RGBA"), (d, d), Image.LANCZOS, centering=(.5, .3))
        m = Image.new("L", (d, d), 0)
        ImageDraw.Draw(m).ellipse((0, 0, d - 1, d - 1), fill=255)
        chip.putalpha(m)
        ring = Image.new("RGBA", (d + 10, d + 10), (0, 0, 0, 0))
        ImageDraw.Draw(ring).ellipse((0, 0, d + 9, d + 9), fill=(255, 255, 255, 235))
        ring.alpha_composite(chip, (5, 5))
        img.alpha_composite(ring, (x_text, int(H * .16) if land else int(H * .42)))
        y_text = (int(H * .16) + d + 12, H - int(H * .16) - d - 12) if land else (int(H * .42) + d + 14, int(H * .5) - d)
    if place == "full" and land:  # title over the whole grid: bottom band, modest size
        return draw_title(img, a["title"], a["sub"], area=(x_text, int(H * .60), left_w, int(H * .32)), anchor="bottom",
                          max_lines=2, start=int(H * .17), o=o)
    return draw_title(img, a["title"], a["sub"], area=(x_text, y_text[0], left_w, max(80, y_text[1])), anchor="mid",
                      max_lines=3, o=o)


render_collage = render_brand = render_carousel  # one layout engine; style names kept for old URLs


_RENDERERS = {"carousel": render_carousel, "person": render_person, "collage": render_collage, "fanart": render_fanart, "brand": render_brand, "country": render_country}


# ───────────────────────── data fetching (TMDB / MDBList / URLs) ─────────────────────────
async def _jget(client, url: str, **params) -> Any:
    r = await client.get(url, params={k: v for k, v in params.items() if v not in (None, "")}, timeout=20)
    if r.status_code != 200:
        return None
    try:
        return r.json()
    except Exception:
        return None


async def _bytes(client, url: str) -> bytes | None:
    try:
        r = await client.get(url, timeout=25, follow_redirects=True)
        return r.content if r.status_code == 200 and len(r.content) > 200 else None
    except Exception:
        return None


def _open(data: bytes | None) -> Image.Image | None:
    if not data:
        return None
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        return im
    except Exception:
        try:  # SVG logos (TMDB serves many)
            import tmdb as _t  # local module in the app
            return _t._rasterize_svg(data, 1000)
        except Exception:
            return None


def _expand_dates(value: str) -> str:
    """Expand AIOMetadata-style date macros: __tmdb_date__:today:from, :last_45_days:from, :next_180_days:to."""
    def one(m: "re.Match[str]") -> str:
        tok = m.group(1)
        today = _dt.date.today()
        mm = re.fullmatch(r"(last|next)_(\d+)_days", tok)
        if mm:
            d = today + _dt.timedelta(days=int(mm.group(2)) * (-1 if mm.group(1) == "last" else 1))
        elif tok == "start_of_year":
            d = today.replace(month=1, day=1)
        else:
            d = today
        return d.isoformat()
    return re.sub(r"__tmdb_date__:([a-z0-9_]+):(?:from|to)", one, value)


def _clean_art(url: str | None) -> str | None:
    """Catalog art without overlays: AIOMetadata's proxy URLs carry the original image in `fallback=`."""
    if not url:
        return None
    if "/poster-cache/proxy/" in url and "fallback=" in url:
        from urllib.parse import parse_qs, urlsplit
        fb = parse_qs(urlsplit(url).query).get("fallback")
        if fb and fb[0].startswith(("http://", "https://")):
            return fb[0]
    return url


async def _resolve_items(client, key: str, q: dict, limit: int = 28) -> list[dict]:
    """Items as {poster_path, backdrop_path, title, media} from items= / discover= / trending= / mdblist=."""
    out: list[dict] = []
    raw = q.get("items", "")
    for tok in [t.strip() for t in raw.split(",") if t.strip()][:limit]:
        if tok.startswith("tmdb:"):
            _, mt, tid = tok.split(":", 2)
            d = await _jget(client, f"{_TMDB}/{mt}/{tid}", api_key=key)
            if d:
                out.append({"poster_path": d.get("poster_path"), "backdrop_path": d.get("backdrop_path"),
                            "title": d.get("title") or d.get("name"), "media": mt, "id": d.get("id")})
        elif re.fullmatch(r"tt\d+", tok):
            d = await _jget(client, f"{_TMDB}/find/{tok}", api_key=key, external_source="imdb_id")
            hit = (d or {}).get("movie_results") or (d or {}).get("tv_results") or []
            if hit:
                h = hit[0]
                out.append({"poster_path": h.get("poster_path"), "backdrop_path": h.get("backdrop_path"),
                            "title": h.get("title") or h.get("name"), "media": "movie" if h.get("title") else "tv",
                            "id": h.get("id")})
    disc = q.get("discover", "")
    if disc and len(out) < limit:
        mt, _, qs = disc.partition(":")
        params = {k: _expand_dates(v) for k, v in (p.split("=", 1) for p in qs.split("&") if "=" in p)}
        params.setdefault("sort_by", "popularity.desc")
        d = await _jget(client, f"{_TMDB}/discover/{'tv' if mt == 'tv' else 'movie'}", api_key=key, **params)
        for h in (d or {}).get("results", []):
            out.append({"poster_path": h.get("poster_path"), "backdrop_path": h.get("backdrop_path"),
                        "title": h.get("title") or h.get("name"), "media": mt, "id": h.get("id")})
    tr = q.get("trending", "")
    if tr and len(out) < limit:
        d = await _jget(client, f"{_TMDB}/trending/{tr if tr in ('movie', 'tv') else 'all'}/week", api_key=key)
        for h in (d or {}).get("results", []):
            out.append({"poster_path": h.get("poster_path"), "backdrop_path": h.get("backdrop_path"),
                        "title": h.get("title") or h.get("name"), "media": h.get("media_type") or tr, "id": h.get("id")})
    ml = q.get("mdblist", "")
    if ml and len(out) < limit:
        mkey = os.environ.get("MDBLIST_API_KEY", "")
        d = await _jget(client, f"https://api.mdblist.com/lists/{ml}/items", apikey=mkey, limit=limit)
        rows = []
        if isinstance(d, dict):
            rows = (d.get("movies") or []) + (d.get("shows") or [])
        elif isinstance(d, list):
            rows = d
        for h in rows[:limit]:
            tid = h.get("tmdb_id") or (h.get("ids") or {}).get("tmdb")
            mt = "tv" if h.get("mediatype") in ("show", "tv") or h.get("type") == "show" else "movie"
            if tid:
                dd = await _jget(client, f"{_TMDB}/{mt}/{tid}", api_key=key)
                if dd:
                    out.append({"poster_path": dd.get("poster_path"), "backdrop_path": dd.get("backdrop_path"),
                                "title": dd.get("title") or dd.get("name"), "media": mt, "id": dd.get("id")})
    cat = q.get("catalog", "")
    if cat and len(out) < limit:  # <manifest url>|<type>|<catalog id>[|<extra, e.g. genre=Action>]
        parts = cat.split("|")
        if len(parts) >= 3 and parts[0].startswith(("http://", "https://")):
            base = re.sub(r"/manifest\.json.*$", "", parts[0]).rstrip("/")
            extra = f"/{parts[3]}" if len(parts) > 3 and parts[3] else ""
            d = await _jget(client, f"{base}/catalog/{parts[1]}/{parts[2]}{extra}.json")
            for m in ((d or {}).get("metas") or [])[:limit]:
                out.append({"poster_url": _clean_art(m.get("poster")), "backdrop_url": _clean_art(m.get("background")),
                            "title": m.get("name"), "media": m.get("type"), "id": m.get("id")})
    col = q.get("collection", "")
    if col.isdigit() and len(out) < limit:
        d = await _jget(client, f"{_TMDB}/collection/{col}", api_key=key)
        for h in sorted((d or {}).get("parts", []), key=lambda p: -(p.get("vote_count") or 0)):
            out.append({"poster_path": h.get("poster_path"), "backdrop_path": h.get("backdrop_path"),
                        "title": h.get("title"), "media": "movie", "id": h.get("id")})
        if d and d.get("backdrop_path"):  # the franchise's own backdrop leads
            out.insert(0, {"poster_path": d.get("poster_path"), "backdrop_path": d.get("backdrop_path"),
                           "title": d.get("name"), "media": "collection", "id": -int(col)})
    seen, uniq = set(), []
    for it in out:
        if it.get("id") in seen:
            continue
        seen.add(it.get("id"))
        uniq.append(it)
    return uniq[:limit]


async def _textless_backdrop(client, key: str, item: dict) -> Image.Image | None:
    """Prefer a language-less backdrop (no baked-in title); fall back to the item's default backdrop."""
    if item["media"] == "collection":
        ep = f"{_TMDB}/collection/{-item['id']}/images"
    else:
        ep = f"{_TMDB}/{item['media']}/{item['id']}/images"
    d = await _jget(client, ep, api_key=key, include_image_language="null")
    cands = sorted((d or {}).get("backdrops", []), key=lambda b: (-(b.get("iso_639_1") is None), -b.get("vote_average", 0)))
    for b in cands[:3]:
        im = _open(await _bytes(client, f"{_IMG}/w1280{b['file_path']}"))
        if im:
            return im
    if item.get("backdrop_path"):
        return _open(await _bytes(client, f"{_IMG}/w1280{item['backdrop_path']}"))
    return None


async def _brand_logo(client, key: str, brand: str) -> Image.Image | None:
    """brand = network:<id> | company:<id>; picks the widest, highest voted logo (SVG is rasterised)."""
    kind, _, bid = brand.partition(":")
    if kind == "search" and bid:
        for k2, ep in (("company", "search/company"), ("network", "search/network")):
            r = await _jget(client, f"{_TMDB}/{ep}", api_key=key, query=bid)
            hits = [h for h in (r or {}).get("results", []) if h.get("logo_path")]
            if hits:
                kind, bid = k2, str(hits[0]["id"])
                break
    if kind not in ("network", "company") or not bid.isdigit():
        return None
    d = await _jget(client, f"{_TMDB}/{kind}/{bid}/images", api_key=key)
    logos = sorted((d or {}).get("logos", []), key=lambda l: (-(l.get("file_type") == ".png"),
                                                              -(l.get("aspect_ratio", 1) > 1.5), -l.get("vote_average", 0)))
    for lg in logos[:3]:
        im = _open(await _bytes(client, f"{_IMG}/w500{lg['file_path']}"))
        if im:
            return im
    return None


def seed_for_pick(q: dict) -> int:
    seed_arg = q.get("seed", "daily")
    base = int(_dt.date.today().strftime("%Y%m%d")) if seed_arg == "daily" else int(seed_arg) if seed_arg.isdigit() else 0
    return int(hashlib.sha1(f"{base}|{q.get('title', '')}".encode()).hexdigest()[:6], 16)


async def _title_logo(client, key: str, name: str, prefer: str = "tv") -> Image.Image | None:
    """Clear title logo for a franchise name (Bleach, Star Wars): the best-matching TV show or film's TMDB logo."""
    order = ("tv", "movie") if prefer == "tv" else ("movie", "tv")
    for mt in order:
        r = await _jget(client, f"{_TMDB}/search/{mt}", api_key=key, query=name)
        for hit in ((r or {}).get("results") or [])[:2]:
            d = await _jget(client, f"{_TMDB}/{mt}/{hit['id']}/images", api_key=key, include_image_language="en,null")
            logos = sorted((d or {}).get("logos", []), key=lambda l: (-(l.get("iso_639_1") == "en"), -(l.get("file_type") == ".png"),
                                                                     -(l.get("vote_average") or 0)))
            for lg in logos[:2]:
                im = _open(await _bytes(client, f"{_IMG}/w500{lg['file_path']}"))
                if im:
                    return im
    return None


async def _subject(client, key: str, q: dict) -> tuple[dict, Image.Image | None, Image.Image | None]:
    """subject=person:<id|name> | company:<id|name> | network:<id|name> | collection:<id> | keyword:<id|name> |
    genre:<movie|tv>:<id>  ->  (item query additions, logo, portrait)."""
    kind, _, ref = q.get("subject", "").partition(":")
    extra: dict = {}
    logo = portrait = None
    if kind in ("person", "company", "network", "keyword") and ref and not ref.isdigit():
        ep = {"person": "search/person", "company": "search/company", "network": "search/network", "keyword": "search/keyword"}[kind]
        r = await _jget(client, f"{_TMDB}/{ep}", api_key=key, query=ref)
        res = (r or {}).get("results") or []
        ref = str(res[0]["id"]) if res else ""
    if not ref:
        return extra, None, None
    if kind == "person":
        extra["discover"] = f"movie:with_people={ref}&sort_by=vote_count.desc"
        d = await _jget(client, f"{_TMDB}/person/{ref}/images", api_key=key)
        profs = sorted((d or {}).get("profiles", []), key=lambda p: (-(p.get("vote_average") or 0), -(p.get("height") or 0)))
        for pr in profs[:3]:
            portrait = _open(await _bytes(client, f"{_IMG}/h632{pr['file_path']}"))
            if portrait:
                break
    elif kind in ("company", "network"):
        extra["discover"] = (f"movie:with_companies={ref}" if kind == "company" else f"tv:with_networks={ref}") + "&sort_by=popularity.desc"
        logo = await _brand_logo(client, key, f"{kind}:{ref}")
    elif kind == "collection":
        extra["collection"] = ref
    elif kind == "keyword":
        extra["discover"] = f"movie:with_keywords={ref}&sort_by=popularity.desc"
    elif kind == "genre":
        mt, _, gid = ref.partition(":") if ":" in ref else ("movie", "", ref)
        extra["discover"] = f"{mt}:with_genres={gid}&sort_by=popularity.desc&vote_count.gte=200"
    return extra, logo, portrait


async def _assemble(client, key: str, q: dict) -> dict:
    q = _apply_look(q)
    W, H = _SIZES.get(q.get("shape", "landscape"), _SIZES["landscape"])
    style = q.get("style", "collage")
    sub_logo = sub_portrait = None
    if q.get("subject"):
        extra, sub_logo, sub_portrait = await _subject(client, key, q)
        q = {**extra, **q}  # explicit params win over what the subject implies
    if style == "country" and W > H and q.get("country") and not any(q.get(k) for k in ("items", "discover", "trending", "mdblist", "collection", "catalog")):
        # landscape country covers carry a carousel of that country's own films
        q = {**q, "discover": f"movie:with_origin_country={q['country'].upper()}&sort_by=popularity.desc&vote_count.gte=80"}
    items = await _resolve_items(client, key, q)
    posters: list[Image.Image] = []
    if style in ("collage", "brand", "carousel") or (style == "country" and W > H):
        wide_tiles = q.get("tile") == "wide"  # 16:9 stills / backdrops instead of posters
        urls = []
        for i in items:
            u = (i.get("backdrop_url") or i.get("poster_url") if wide_tiles else i.get("poster_url")) or (
                f"{_IMG}/w780{i['backdrop_path']}" if wide_tiles and i.get("backdrop_path")
                else f"{_IMG}/w342{i['poster_path']}" if not wide_tiles and i.get("poster_path") else None)
            if u:
                urls.append(u)
        datas = await asyncio.gather(*[_bytes(client, u) for u in urls])
        posters, seen_px = [], set()
        for im in (_open(b) for b in datas):
            if im is None:
                continue
            sig = hashlib.md5(im.convert("L").resize((8, 12)).tobytes()).hexdigest()  # same artwork twice in a list
            if sig in seen_px:
                continue
            seen_px.add(sig)
            posters.append(im)
            if len(posters) >= 16:
                break
    backdrops: list[Image.Image] = []
    if style == "fanart" and q.get("backdrop_query"):  # franchise: backdrop from the same show/film as its logo
        order = ("tv", "movie") if q.get("title_logo") == "tv" else ("movie", "tv")
        for mt in order:
            r = await _jget(client, f"{_TMDB}/search/{mt}", api_key=key, query=q["backdrop_query"])
            hit = next(iter((r or {}).get("results") or []), None)
            if hit:
                bd = await _textless_backdrop(client, key, {"media": mt, "id": hit["id"], "backdrop_path": hit.get("backdrop_path")})
                if bd:
                    backdrops.append(bd)
                    break
    if style in ("fanart", "country") and items and not backdrops:
        pool = items[:8]
        random.Random(seed_for_pick(q)).shuffle(pool)
        for it in pool[:4]:
            if it.get("backdrop_url"):
                bd = _open(await _bytes(client, it["backdrop_url"]))
            elif isinstance(it.get("id"), int):
                bd = await _textless_backdrop(client, key, it)
            else:
                bd = None
            if bd:
                backdrops.append(bd)
                break
    logo = sub_logo
    if style in ("brand", "carousel", "fanart") and logo is None:
        if q.get("logo"):
            logo = _open(await _bytes(client, q["logo"]))
        elif q.get("brand"):
            logo = await _brand_logo(client, key, q["brand"])
    bgimg = _open(await _bytes(client, q["bg_img"])) if q.get("bg_img", "").startswith(("http://", "https://")) else None
    if style in ("fanart", "carousel", "brand") and q.get("title_logo") and logo is None:
        logo = await _title_logo(client, key, q.get("logo_query") or q.get("title", ""), q.get("title_logo"))
    portrait = sub_portrait
    if style == "person":
        pid = q.get("person", "")
        if not pid.isdigit() and q.get("name"):
            d = await _jget(client, f"{_TMDB}/search/person", api_key=key, query=q["name"])
            res = (d or {}).get("results") or []
            pid = str(res[0]["id"]) if res else ""
        if pid.isdigit():
            d = await _jget(client, f"{_TMDB}/person/{pid}/images", api_key=key)
            profs = sorted((d or {}).get("profiles", []), key=lambda p: (-(p.get("vote_average") or 0), -(p.get("height") or 0)))
            for pr in profs[:3]:
                portrait = _open(await _bytes(client, f"{_IMG}/h632{pr['file_path']}"))
                if portrait:
                    break
    flag = bgimg = None
    if style == "country" and q.get("country"):
        flag = _open(await _bytes(client, f"https://flagcdn.com/w1280/{q['country'].lower()}.png"))
        if q.get("bg"):
            bgimg = _open(await _bytes(client, q["bg"]))
    seed = seed_for_pick(q)
    return {"size": (W, H), "title": q.get("title", ""), "sub": q.get("sub", ""), "posters": posters,
            "backdrops": backdrops, "portrait": portrait, "tile": q.get("tile", ""), "logo": logo, "o": _opts(q), "bgimg": bgimg,
            "title_with_logo": q.get("logo_title") == "1", "side": q.get("side", ""),
            "brand_id": (q.get("subject", "") or q.get("brand", "")).split(":")[-1] if (q.get("subject", "") or q.get("brand", "")).split(":")[0] in ("network", "company") else "", "logo_mode": q.get("logo_mode", "auto"), "flag": flag, "bg": bgimg,
            "color": _hex(q.get("color")), "seed": seed}


# ───────────────────────── route ─────────────────────────
_QUERY_KEYS = ("style", "title", "sub", "shape", "items", "discover", "trending", "mdblist", "collection", "person", "name", "subject", "tile", "catalog",
               "font", "text_color", "text_size", "fit", "overlap", "scrim", "sliver", "logo_pos", "notitle", "align", "case", "shadow", "bg_color2", "bg_img", "vignette", "shade",
               "angle", "tile_w", "carousel_x", "logo_scale", "carousel", "logo_title", "lighting", "look", "chip", "side", "bg_mode", "title_logo", "logo_query", "backdrop_query", "palette", "text", "brand", "logo",
               "logo_mode", "color", "bg", "country", "seed", "ttl", "layout", "country_look")


@router.get("/cover")
async def cover(request: Request):
    import main as _m  # late import: main includes this router at the end of its own import
    q = {k: request.query_params.get(k, "") for k in _QUERY_KEYS}
    if not _m._key_ok(request.query_params.get("access_key", "")):
        raise HTTPException(status_code=403, detail="Unauthorized")
    if q["style"] and q["style"] not in _RENDERERS:
        raise HTTPException(status_code=400, detail=f"style must be one of {sorted(_RENDERERS)}")
    if q["shape"] and q["shape"] not in _SIZES:
        raise HTTPException(status_code=400, detail=f"shape must be one of {sorted(_SIZES)}")
    q = {k: v for k, v in q.items() if v}
    q = _apply_look(q)
    q.setdefault("style", "collage")
    if len(q.get("title", "")) > 120:
        raise HTTPException(status_code=400, detail="title too long")
    ttl = max(60, min(int(q.get("ttl", "43200") or 43200), 30 * 86400))
    ident = "|".join(f"{k}={q[k]}" for k in sorted(q) if k != "ttl")
    if q.get("seed", "daily") == "daily":
        ident += "|d=" + _dt.date.today().isoformat()
    fkey = hashlib.sha256(ident.encode()).hexdigest()[:32]
    path = os.path.join(_CACHE_DIR, fkey[:2], fkey + ".webp")
    headers = {"Cache-Control": f"public, max-age={min(ttl, 3600)}"}
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < ttl:
        return Response(open(path, "rb").read(), media_type="image/webp", headers=headers)

    if fkey in _INFLIGHT:  # single flight: many clients asking for the same new cover render it once
        return Response(await asyncio.shield(_INFLIGHT[fkey]), media_type="image/webp", headers=headers)
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    _INFLIGHT[fkey] = fut
    try:
        key = _m._resolve_tmdb_key("")
        client = _m._HTTP_CLIENT
        if client is None or not key:
            raise HTTPException(status_code=503, detail="TMDB key or HTTP client unavailable")
        assets = await _assemble(client, key, q)
        async with _RENDER_LOCK:
            img = await asyncio.to_thread(_RENDERERS[q["style"]], assets)
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "WEBP", quality=86, method=4)
        data = buf.getvalue()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "wb") as f:
            f.write(data)
        os.replace(path + ".tmp", path)
        fut.set_result(data)
        return Response(data, media_type="image/webp", headers=headers)
    except BaseException as exc:
        if not fut.done():
            fut.set_exception(exc if isinstance(exc, Exception) else RuntimeError("cancelled"))
            fut.exception()  # mark retrieved so asyncio does not warn
        raise
    finally:
        _INFLIGHT.pop(fkey, None)


@router.get("/cover/manifest")
async def cover_manifest(request: Request):
    """List a Stremio addon manifest's catalogs with a ready /cover URL for each (the betterer-covers way):
    /cover/manifest?url=<manifest url>&access_key=..[&style=carousel&shape=landscape&<any style option>]
    Each cover uses `catalog=<manifest>|<type>|<id>` as its carousel source and the catalog name as the title."""
    import json as _json
    from urllib.parse import quote, urlencode
    import main as _m
    if not _m._key_ok(request.query_params.get("access_key", "")):
        raise HTTPException(status_code=403, detail="Unauthorized")
    murl = request.query_params.get("url", "")
    if not murl.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="url must be a manifest URL")
    client = _m._HTTP_CLIENT
    man = await _jget(client, murl)
    if not isinstance(man, dict):
        raise HTTPException(status_code=502, detail="could not read the manifest")
    passthru = {k: v for k, v in request.query_params.items() if k not in ("url", "title", "catalog", "sub")}
    passthru.setdefault("style", "carousel")
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    origin = os.environ.get("PUBLIC_SHARE_ORIGIN", "").rstrip("/") or f"https://{host}"
    out = []
    for c in man.get("catalogs", []):
        if any(e.get("isRequired") for e in c.get("extra", []) if isinstance(e, dict) and e.get("name") != "genre"):
            continue  # needs an input (search etc.), not a browsable list
        q = {**passthru, "title": c.get("name") or c.get("id"), "catalog": f"{murl}|{c.get('type')}|{c.get('id')}"}
        out.append({"id": c.get("id"), "type": c.get("type"), "name": c.get("name"),
                    "cover": f"{origin}/cover?{urlencode(q, quote_via=quote)}"})
    return Response(_json.dumps({"manifest": man.get("name"), "count": len(out), "catalogs": out}),
                    media_type="application/json", headers={"Cache-Control": "no-store"})
