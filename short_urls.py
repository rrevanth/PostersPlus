"""Short preset URLs:  /p/<preset>/<type>/<id>.jpg?shape=poster|landscape

<preset> is an operator preset (Admin > Presets, or the configurator's "save to operator"), addressed by its
12-hex id (what the instance hands out, hard to guess). Name slugs (`Hoard Tinted` -> `hoard-tinted`) only work with
SHORT_URL_BY_NAME=1 (off by default, so a public link cannot be guessed from the preset name).  The preset holds the render settings (title ids, keys and tokens were already
stripped when it was saved); the URL supplies the title, so a catalog needs only
    https://<host>/p/<preset>/{type}/{id}.jpg            and   ...?shape=landscape
<id> may be an IMDb id (tt123), `tmdb:123` / a bare TMDB id, or any Stremio id (kitsu:1, mal:1, anilist:1, tvdb:1).
Nothing but `shape` can be overridden from the URL, so a short link is not a way around the access key:
it serves exactly what the operator chose to publish.
"""
from __future__ import annotations

import os
import re
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request

router = APIRouter()

_EXT = re.compile(r"\.(jpg|jpeg|png|webp)$", re.I)
_TYPES = {"movie": "movie", "movies": "movie", "series": "series", "tv": "series", "show": "series", "anime": "series"}
_SHAPES = {"poster", "portrait", "landscape", "square", "thumbnail", "background", "logo"}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")


def _find(items: list[dict], key: str) -> dict | None:
    # ID only: the 12-hex preset id is unguessable, the name slug (`hoard`) is not. Name lookup stays available
    # for operators who want it via SHORT_URL_BY_NAME=1.
    for p in items:
        if p.get("id") == key:
            return p
    if os.environ.get("SHORT_URL_BY_NAME") == "1":
        k = _slug(key)
        for p in items:
            if _slug(p.get("name")) == k:
                return p
    return None


@router.get("/p/{preset}/{type}/{ident:path}")
async def short_poster(request: Request, preset: str, type: str, ident: str):
    import asyncio
    import main as _m  # late import; main includes this router
    import presets as _p

    media = _TYPES.get(type.lower())
    if not media:
        raise HTTPException(status_code=400, detail="type must be movie, series or anime")
    ident = _EXT.sub("", ident).strip()
    if not ident or len(ident) > 80 or not re.fullmatch(r"[A-Za-z0-9:._\-]+", ident):
        raise HTTPException(status_code=400, detail="bad title id")
    item = _find(await asyncio.to_thread(_p.list_presets), preset)
    if item is None:
        raise HTTPException(status_code=404, detail="unknown preset")

    shape = (request.query_params.get("shape") or "poster").lower()
    if shape not in _SHAPES:
        raise HTTPException(status_code=400, detail="shape must be poster, landscape, thumbnail or background")
    if shape == "logo":  # the title's clear logo, through PostersPlus's own /logo chain (TMDB, then Metahub)
        imdb = ident if re.fullmatch(r"tt\d{1,10}", ident) else None
        tmdb = ident.split(":")[-1] if re.fullmatch(r"(tmdb:)?\d{1,10}", ident) else ""
        return await _m.get_logo(tmdb_id=tmdb, type="tv" if media in ("series", "anime") else "movie", lang="en",
                                 imdb_id=imdb, access_key=_m._cfg.ACCESS_KEY or "", tmdb_key="")
    if shape in ("thumbnail", "background"):  # art variants: no preset look, plain TMDB art
        import art_variants as _av
        imdb = ident if re.fullmatch(r"tt\d{1,10}", ident) else ""
        tmdb = ident.split(":")[-1] if re.fullmatch(r"(tmdb:)?\d{1,10}", ident) else ""
        if not (imdb or tmdb):
            raise HTTPException(status_code=400, detail="thumbnail/background need an IMDb or TMDB id")
        _m2, client, key = _av._ctx()
        if shape == "thumbnail":
            se = int(request.query_params.get("season", "1") or 1)
            ep = int(request.query_params.get("episode", "1") or 1)
            return await _av._cached("thumb", f"{tmdb}|{imdb}|{se}|{ep}", 7 * 86400,
                                     lambda: _av.build_thumb(client, key, tmdb, imdb, se, ep))
        media = "tv" if media in ("series", "anime") else "movie"
        logo = request.query_params.get("logo", "0") == "1"
        return await _av._cached("backdrop", f"{tmdb}|{imdb}|{media}|{int(logo)}", 7 * 86400,
                                 lambda: _av.build_backdrop(client, key, tmdb, imdb, media, logo))
    q = dict(parse_qsl(item.get("params", ""), keep_blank_values=True))
    q["shape"] = "poster" if shape == "portrait" else shape
    q["type"] = media
    if re.fullmatch(r"tt\d{1,10}", ident):
        q["imdb_id"] = ident
    elif re.fullmatch(r"(tmdb:)?\d{1,10}", ident):
        q["tmdb_id"] = ident.split(":")[-1]
    else:
        q["stremio_id"] = ident
    q["access_key"] = _m._cfg.ACCESS_KEY or ""  # the preset is the operator's published look; the key never leaves the server
    return await _m.get_poster(request, **_m._poster_query_kwargs(q))
