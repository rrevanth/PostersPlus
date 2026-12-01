"""Art variants beyond poster/landscape, for AIOMetadata's custom URL patterns:

  GET /thumb?tmdb_id=&imdb_id=&season=&episode=&access_key=          episode thumbnail (16:9 still, S/E tag, title, rating)
  GET /backdrop?tmdb_id=&imdb_id=&type=movie|series&logo=1&access_key=  hero background (text-free backdrop, vignette + shade, optional logo)

Also reachable through the short URLs: /p/<preset>/<type>/<id>.jpg?shape=thumbnail&season={season}&episode={episode}
and ?shape=background.  Pure TMDB: the episode's own still (or the show's backdrop when it has none), cached on disk.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import os
import re
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from PIL import Image, ImageDraw, ImageFilter, ImageOps

import collection_covers as cc

router = APIRouter()
_CACHE = os.environ.get("COVER_CACHE_DIR", "/app/cache/covers") + "/art"
_LOCK = asyncio.Semaphore(2)


async def _tmdb_id(client, key: str, tmdb_id: str, imdb_id: str, media: str) -> str | None:
    if tmdb_id.isdigit():
        return tmdb_id
    if re.fullmatch(r"tt\d+", imdb_id or ""):
        d = await cc._jget(client, f"{cc._TMDB}/find/{imdb_id}", api_key=key, external_source="imdb_id")
        hits = (d or {}).get("tv_results" if media == "tv" else "movie_results") or (d or {}).get("tv_results") or (d or {}).get("movie_results") or []
        if hits:
            return str(hits[0]["id"])
    return None


async def _best_backdrop(client, key: str, media: str, tid: str) -> Image.Image | None:
    d = await cc._jget(client, f"{cc._TMDB}/{media}/{tid}/images", api_key=key, include_image_language="null")
    cands = sorted((d or {}).get("backdrops", []), key=lambda b: (-(b.get("iso_639_1") is None), -b.get("vote_average", 0)))
    for b in cands[:3]:
        im = cc._open(await cc._bytes(client, f"{cc._IMG}/w1280{b['file_path']}"))
        if im:
            return im
    base = await cc._jget(client, f"{cc._TMDB}/{media}/{tid}", api_key=key)
    if base and base.get("backdrop_path"):
        return cc._open(await cc._bytes(client, f"{cc._IMG}/w1280{base['backdrop_path']}"))
    return None


def _render_thumb(still: Image.Image, tag: str, title: str, meta: str, score: str) -> Image.Image:
    W, H = 1280, 720
    img = ImageOps.fit(still.convert("RGBA"), (W, H), Image.LANCZOS, centering=(.5, .4))
    img = cc.vignette(img, .32, 2.6)
    img = cc.shade(img, "bottom", .88, .46)
    d = ImageDraw.Draw(img)
    pad = int(W * .04)
    y = H - pad
    if title:
        f = cc._font(int(H * .075))
        t = title
        while d.textlength(t, font=f) > W - 2 * pad - 140 and len(t) > 8:
            t = t[:-2].rstrip() + "…"
        y -= int(H * .075)
        d.text((pad, y), t, font=f, fill=(255, 255, 255, 255))
    if tag or meta:
        f2 = cc._font(int(H * .042))
        y -= int(H * .06)
        d.text((pad, y), "  ·  ".join(x for x in (tag, meta) if x), font=f2, fill=(255, 255, 255, 215))
    if score:
        f3 = cc._font(int(H * .05))
        tw = d.textlength(score, font=f3)
        bx, by = W - pad - int(tw) - 36, H - pad - int(H * .08)
        d.rounded_rectangle((bx, by, W - pad, by + int(H * .085)), int(H * .04), fill=(0, 0, 0, 150))
        d.text((bx + 18, by + int(H * .014)), score, font=f3, fill=(255, 214, 90, 255))
    return img.convert("RGB")


async def build_thumb(client, key: str, tmdb_id: str, imdb_id: str, season: int, episode: int) -> bytes:
    tid = await _tmdb_id(client, key, tmdb_id, imdb_id, "tv")
    if not tid:
        raise HTTPException(status_code=404, detail="unknown title")
    ep = await cc._jget(client, f"{cc._TMDB}/tv/{tid}/season/{season}/episode/{episode}", api_key=key)
    still = None
    if ep and ep.get("still_path"):
        still = cc._open(await cc._bytes(client, f"{cc._IMG}/w780{ep['still_path']}"))
    if still is None:
        still = await _best_backdrop(client, key, "tv", tid)
    if still is None:
        raise HTTPException(status_code=404, detail="no art")
    tag = f"S{season}  E{episode}"
    runtime = f"{ep['runtime']} min" if ep and ep.get("runtime") else ""
    score = f"★ {ep['vote_average']:.1f}" if ep and (ep.get("vote_average") or 0) > 0 else ""
    img = await asyncio.to_thread(_render_thumb, still, tag, (ep or {}).get("name", ""), runtime, score)
    buf = io.BytesIO()
    img.save(buf, "WEBP", quality=86, method=4)
    return buf.getvalue()


def _render_backdrop(bd: Image.Image, logo: Image.Image | None) -> Image.Image:
    W, H = 1280, 720
    img = ImageOps.fit(bd.convert("RGBA"), (W, H), Image.LANCZOS, centering=(.5, .4))
    img = cc.vignette(img, .45, 2.4)
    img = cc.shade(img, "bottom", .8, .5)
    if logo is not None:
        lg = cc.whiten(cc.trim(logo)) if logo.mode != "RGBA" else cc.trim(logo)
        sc = min(W * .34 / lg.width, H * .22 / lg.height)
        lg = lg.resize((max(1, int(lg.width * sc)), max(1, int(lg.height * sc))), Image.LANCZOS)
        img.alpha_composite(lg, (int(W * .04), H - lg.height - int(H * .07)))
    return img.convert("RGB")


async def build_backdrop(client, key: str, tmdb_id: str, imdb_id: str, media: str, with_logo: bool) -> bytes:
    tid = await _tmdb_id(client, key, tmdb_id, imdb_id, media)
    if not tid:
        raise HTTPException(status_code=404, detail="unknown title")
    bd = await _best_backdrop(client, key, media, tid)
    if bd is None:
        raise HTTPException(status_code=404, detail="no backdrop")
    logo = None
    if with_logo:
        d = await cc._jget(client, f"{cc._TMDB}/{media}/{tid}/images", api_key=key, include_image_language="en,null")
        logos = sorted((d or {}).get("logos", []), key=lambda l: (-(l.get("file_type") == ".png"), -(l.get("vote_average") or 0)))
        for lg in logos[:3]:
            logo = cc._open(await cc._bytes(client, f"{cc._IMG}/w500{lg['file_path']}"))
            if logo:
                break
    img = await asyncio.to_thread(_render_backdrop, bd, logo)
    buf = io.BytesIO()
    img.save(buf, "WEBP", quality=86, method=4)
    return buf.getvalue()


async def _cached(kind: str, ident: str, ttl: int, builder) -> Response:
    k = hashlib.sha256(f"{kind}|{ident}".encode()).hexdigest()[:32]
    path = os.path.join(_CACHE, k[:2], k + ".webp")
    hdr = {"Cache-Control": "public, max-age=3600"}
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < ttl:
        return Response(open(path, "rb").read(), media_type="image/webp", headers=hdr)
    async with _LOCK:
        data = await builder()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "wb") as f:
        f.write(data)
    os.replace(path + ".tmp", path)
    return Response(data, media_type="image/webp", headers=hdr)


def _ctx():
    import main as _m
    key = _m._resolve_tmdb_key("")
    if _m._HTTP_CLIENT is None or not key:
        raise HTTPException(status_code=503, detail="TMDB key or HTTP client unavailable")
    return _m, _m._HTTP_CLIENT, key


@router.get("/thumb")
async def thumb(request: Request, tmdb_id: str = "", imdb_id: str = "", season: int = 1, episode: int = 1, access_key: str = ""):
    _m, client, key = _ctx()
    if not _m._key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    return await _cached("thumb", f"{tmdb_id}|{imdb_id}|{season}|{episode}", 7 * 86400,
                         lambda: build_thumb(client, key, tmdb_id, imdb_id, season, episode))


@router.get("/backdrop")
async def backdrop(request: Request, tmdb_id: str = "", imdb_id: str = "", type: str = "movie", logo: int = 0, access_key: str = ""):
    _m, client, key = _ctx()
    if not _m._key_ok(access_key):
        raise HTTPException(status_code=403, detail="Unauthorized")
    media = "tv" if type in ("series", "tv", "anime") else "movie"
    return await _cached("backdrop", f"{tmdb_id}|{imdb_id}|{media}|{logo}", 7 * 86400,
                         lambda: build_backdrop(client, key, tmdb_id, imdb_id, media, bool(logo)))
