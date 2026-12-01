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
_HUES = {"crimson": 350, "orange": 25, "gold": 48, "green": 125, "teal": 180, "blue": 215, "purple": 265, "pink": 318}


# ───────────────────────── small drawing helpers (pure Pillow / numpy) ─────────────────────────
def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(_FONT, max(8, int(size)))


def _hex(value: str | None) -> tuple[int, int, int] | None:
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", (value or "").strip())
    if not m:
        return None
    v = m.group(1)
    return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)


def palette_from_images(imgs: list[Image.Image]) -> tuple[int, int, int]:
    cols = [im.convert("RGB").resize((1, 1), Image.LANCZOS).getpixel((0, 0)) for im in imgs[:8]]
    if not cols:
        return _PALETTE["slate"]
    r, g, b = (sum(c[i] for c in cols) / len(cols) / 255 for i in range(3))
    h, s, _ = colorsys.rgb_to_hsv(r, g, b)
    if s < .12:
        return _PALETTE["slate"]
    deg = h * 360
    name = min(_HUES, key=lambda k: min(abs(_HUES[k] - deg), 360 - abs(_HUES[k] - deg)))
    return _PALETTE[name]


def gradient_bg(w: int, h: int, color: tuple[int, int, int]) -> Image.Image:
    """Soft light-to-dark diagonal of one colour (flat tint with depth)."""
    hi = np.array([min(255, v * 1.10 + 6) for v in color], dtype=np.float32)
    lo = np.array([v * .80 for v in color], dtype=np.float32)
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


def draw_title(img: Image.Image, title: str, sub: str = "", *, area: tuple[int, int, int, int],
               anchor: str = "mid", max_lines: int = 3, start: int | None = None) -> Image.Image:
    """White bold title (auto-sized, wrapped) inside `area` = (x, y, w, h); anchor mid|bottom."""
    x0, y0, aw, ah = area
    d = ImageDraw.Draw(img)
    text = title.strip()
    size = start or int(ah * .46)
    lines: list[str] = []
    f = _font(size)
    while size > 28:
        f = _font(size)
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
        if len(lines) <= max_lines and all(d.textlength(l, font=f) <= aw for l in lines) and len(lines) * size * 1.0 <= ah:
            break
        size -= 4
    lh = int(size * 1.0)
    subh = int(size * .30) if sub else 0
    block = lh * len(lines) + (subh + 14 if sub else 0)
    y = y0 + (ah - block) // 2 if anchor == "mid" else y0 + ah - block
    # soft drop shadow keeps white text legible on busy art
    shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    for i, l in enumerate(lines):
        sd.text((x0 + 3, y + i * lh + 4), l, font=f, fill=(0, 0, 0, 150))
    img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(5)))
    d = ImageDraw.Draw(img)
    for i, l in enumerate(lines):
        d.text((x0, y + i * lh), l, font=f, fill=(255, 255, 255, 255))
    if sub:
        d.text((x0 + 4, y + lh * len(lines) + 10), sub.upper(), font=_font(subh), fill=(255, 255, 255, 215))
    return img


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
def render_collage(a: dict) -> Image.Image:
    W, H = a["size"]
    land = W >= H
    posters: list[Image.Image] = a["posters"]
    color = a["color"] or palette_from_images(posters)
    img = gradient_bg(W, H, color)
    tw = int(H * .34) if land else int(W * .34)
    img.alpha_composite(tilted_grid(posters, W, H, tile_w=tw, cols=range(-1, 3) if land else range(-2, 2),
                                    angle=20, centre=(.77, .5) if land else (.52, .30), seed=a["seed"]))
    if not land:
        img = shade(img, "bottom", .92, .5, tuple(int(v * .5) for v in color))
    img = vignette(img, .35)
    pad = int(W * .045) if land else int(W * .08)
    area = (pad, 0, int(W * .40) if land else W - 2 * pad, H) if land else (pad, int(H * .62), W - 2 * pad, int(H * .32))
    return draw_title(img, a["title"], a["sub"], area=area, anchor="mid" if land else "bottom")


def render_fanart(a: dict) -> Image.Image:
    """One backdrop, vignette + bottom shade, title lower-left (genres / decades / themes)."""
    W, H = a["size"]
    src = a["backdrops"][0] if a["backdrops"] else None
    if src is None:
        return render_collage(a)
    img = ImageOps.fit(src.convert("RGBA"), (W, H), Image.LANCZOS, centering=(.5, .4))
    img = vignette(img, .38, 2.6)
    img = shade(img, "bottom", .72, .5)
    pad = int(W * .045)
    return draw_title(img, a["title"], a["sub"], area=(pad, int(H * .55), int(W * .8), int(H * .38)), anchor="bottom",
                      max_lines=2, start=int(H * .15))


def render_brand(a: dict) -> Image.Image:
    """Brand tile: tinted background, wordmark left, tilted posters right (streaming-service look)."""
    W, H = a["size"]
    color = a["color"] or palette_from_images(a["posters"])
    img = gradient_bg(W, H, color)
    img.alpha_composite(tilted_grid(a["posters"], W, H, tile_w=int(H * .36), cols=range(-1, 3), angle=20,
                                    centre=(.80, .5), seed=a["seed"]))
    img = shade(img, "left", .55, .55, tuple(int(v * .55) for v in color))
    img = vignette(img, .4)
    logo = a["logo"]
    if logo is not None:
        logo = trim(logo)
        logo = whiten(logo) if a["logo_mode"] == "white" else logo.convert("RGBA")
        mw, mh = int(W * .36), int(H * .30)
        sc = min(mw / logo.width, mh / logo.height)
        logo = logo.resize((max(1, int(logo.width * sc)), max(1, int(logo.height * sc))), Image.LANCZOS)
        img.alpha_composite(logo, (int(W * .06), (H - logo.height) // 2))
        return img
    return draw_title(img, a["title"], a["sub"], area=(int(W * .06), 0, int(W * .42), H))


def render_country(a: dict) -> Image.Image:
    """Country: flag as the backdrop (blurred, darkened, vignetted) with a crisp flag chip and the name."""
    W, H = a["size"]
    flag = a["flag"]
    if flag is None:
        return render_collage(a)
    if a["backdrops"]:
        bg = ImageOps.fit(a["backdrops"][0].convert("RGBA"), (W, H), Image.LANCZOS, centering=(.5, .4))
    else:
        bg = ImageOps.fit(flag.convert("RGBA"), (W, H), Image.LANCZOS)
        bg = bg.filter(ImageFilter.GaussianBlur(28))
        bg = Image.blend(bg, Image.new("RGBA", (W, H), (10, 10, 14, 255)), .45)
    if a["bg"] is not None:  # optional landmark art from a pack, layered under the vignette
        art = ImageOps.fit(a["bg"].convert("RGBA"), (W, H), Image.LANCZOS)
        bg = Image.blend(bg, art, .85)
    bg = vignette(bg, .7)
    bg = shade(bg, "bottom", .8, .55)
    chip_w = int(W * .20)
    chip = flag.convert("RGBA")
    chip = ImageOps.fit(chip, (chip_w, int(chip_w * 2 / 3)), Image.LANCZOS)
    m = Image.new("L", chip.size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, chip.width - 1, chip.height - 1), int(chip_w * .08), fill=255)
    chip.putalpha(m)
    pad = int(W * .045)
    bg.alpha_composite(chip, (pad, int(H * .10)))
    return draw_title(bg, a["title"], a["sub"], area=(pad, int(H * .55), int(W * .8), int(H * .38)), anchor="bottom",
                      max_lines=2, start=int(H * .15))


def render_person(a: dict) -> Image.Image:
    """Portrait on the right fading into a charcoal-to-tint gradient, name left (directors / actors)."""
    W, H = a["size"]
    p = a["portrait"]
    if p is None:
        return render_collage(a)
    color = a["color"] or palette_from_images([p])
    base = gradient_bg(W, H, tuple(int(v * .32) + 14 for v in color))
    ph = int(H * 1.12)
    pw = int(p.width * ph / p.height)
    pim = p.convert("RGBA").resize((pw, ph), Image.LANCZOS)
    fade = np.ones((ph, pw), dtype=np.float32)
    ramp = np.clip(np.linspace(0, 1, pw, dtype=np.float32) / .45, 0, 1)
    fade *= ramp[None, :]
    pim.putalpha(Image.fromarray((fade * 255).astype(np.uint8), "L"))
    base.alpha_composite(pim, (W - pw, H - ph + int(H * .06)))
    base = vignette(base, .5)
    base = shade(base, "bottom", .5, .35)
    pad = int(W * .05)
    return draw_title(base, a["title"], a["sub"], area=(pad, 0, int(W * .46), H), anchor="mid")


def render_carousel(a: dict) -> Image.Image:
    """The carousel look: a subject's own art on the left (logo, portrait chip, or just its name), a tilted grid of
    its posters (or 16:9 stills with tile=wide) on the right.  Works for a person, company, network, franchise,
    keyword or genre; falls back to the plain title when TMDB has no image for it."""
    W, H = a["size"]
    land = W >= H
    wide = a.get("tile") == "wide"
    tiles: list[Image.Image] = a["posters"]
    color = a["color"] or palette_from_images(tiles)
    img = gradient_bg(W, H, color)
    tw = int(H * (.52 if wide else .34)) if land else int(W * (.56 if wide else .34))
    img.alpha_composite(tilted_grid(tiles, W, H, tile_w=tw, cols=range(-1, 3) if land else range(-2, 2), angle=20,
                                    centre=((.83 if wide else .78), .5) if land else (.52, .30), seed=a["seed"],
                                    ratio=9 / 16 if wide else 1.5))
    if land:
        img = shade(img, "left", .5, .5, tuple(int(v * .55) for v in color))
    else:
        img = shade(img, "bottom", .92, .5, tuple(int(v * .5) for v in color))
    img = vignette(img, .35)
    pad = int(W * .05)
    logo, portrait = a.get("logo"), a.get("portrait")
    left_w = int(W * .36) if land else W - 2 * pad
    y_text = (0, H)
    if logo is not None:
        logo = trim(logo)
        logo = whiten(logo) if a["logo_mode"] == "white" else logo.convert("RGBA")
        sc = min(left_w / logo.width, (H * .30) / logo.height)
        logo = logo.resize((max(1, int(logo.width * sc)), max(1, int(logo.height * sc))), Image.LANCZOS)
        img.alpha_composite(logo, (pad, (H - logo.height) // 2 if land else int(H * .55)))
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
        img.alpha_composite(ring, (pad, int(H * .16) if land else int(H * .42)))
        y_text = (int(H * .16) + d + 12, H - int(H * .16) - d - 12) if land else (int(H * .42) + d + 14, int(H * .5) - d)
    return draw_title(img, a["title"], a["sub"], area=(pad, y_text[0], left_w, max(80, y_text[1])), anchor="mid", max_lines=3)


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


async def _resolve_items(client, key: str, q: dict, limit: int = 14) -> list[dict]:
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
    W, H = _SIZES.get(q.get("shape", "landscape"), _SIZES["landscape"])
    style = q.get("style", "collage")
    sub_logo = sub_portrait = None
    if q.get("subject"):
        extra, sub_logo, sub_portrait = await _subject(client, key, q)
        q = {**extra, **q}  # explicit params win over what the subject implies
    items = await _resolve_items(client, key, q)
    posters: list[Image.Image] = []
    if style in ("collage", "brand", "carousel"):
        if q.get("tile") == "wide":  # 16:9 stills / backdrops instead of posters
            datas = await asyncio.gather(*[_bytes(client, f"{_IMG}/w780{i['backdrop_path']}") for i in items if i.get("backdrop_path")])
        else:
            datas = await asyncio.gather(*[_bytes(client, f"{_IMG}/w342{i['poster_path']}") for i in items if i.get("poster_path")])
        posters = [im for im in (_open(b) for b in datas) if im]
    backdrops: list[Image.Image] = []
    if style in ("fanart", "country") and items:
        pool = items[:8]
        random.Random(seed_for_pick(q)).shuffle(pool)
        for it in pool[:4]:
            bd = await _textless_backdrop(client, key, it)
            if bd:
                backdrops.append(bd)
                break
    logo = sub_logo
    if style in ("brand", "carousel") and logo is None:
        if q.get("logo"):
            logo = _open(await _bytes(client, q["logo"]))
        elif q.get("brand"):
            logo = await _brand_logo(client, key, q["brand"])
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
            "backdrops": backdrops, "portrait": portrait, "tile": q.get("tile", ""), "logo": logo, "logo_mode": q.get("logo_mode", "white"), "flag": flag, "bg": bgimg,
            "color": _hex(q.get("color")), "seed": seed}


# ───────────────────────── route ─────────────────────────
_QUERY_KEYS = ("style", "title", "sub", "shape", "items", "discover", "trending", "mdblist", "collection", "person", "name", "subject", "tile", "brand", "logo",
               "logo_mode", "color", "bg", "country", "seed", "ttl")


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
