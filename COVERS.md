# /cover: collection and folder covers (fork addition)

`GET /cover?...&access_key=KEY` renders a WebP cover on demand from TMDB (posters, backdrops, stills, logos, person photos), MDBList, or any Stremio addon catalog. Cached on disk (`ttl`, default 12 h); `seed=daily` (default) rotates which items appear.
`GET /cover/manifest?url=<manifest>&access_key=KEY[&style options]` lists every browsable catalog of a manifest with a ready cover URL for each (catalog source + title filled in).

**Source of the carousel** (any one): `catalog=<manifest url>|<type>|<catalog id>[|<extra, e.g. genre=Action>]`, `discover=movie|tv:<TMDB discover params joined by &>` (date macros `__tmdb_date__:last_45_days:from` work), `trending=movie|tv`, `mdblist=<list id>`, `collection=<TMDB collection id>`, `items=tmdb:movie:603,tt0111161`, or `subject=person:<id|name> | company:<id|name> | network:<id|name> | keyword:<id|name> | genre:<movie|tv>:<id> | collection:<id>` (also supplies the logo or portrait).
**Subject art:** `logo=<image url>` or `brand=network:<id>|company:<id>|search:<name>`; `logo_mode=white|color`, `logo_scale=0.3-2`, `logo_title=1` (title under the logo), person portrait chip from `subject=person:` / `style=person&name=`.
**Style:** `style=carousel` (default layout: art or title on one side, tilted poster grid on the other), `fanart` (one text-free backdrop), `person` (large portrait), `country` (+ `country=IN`, backdrop and flag chip), `collage`/`brand` (aliases of carousel).
**Layout:** `shape=landscape|poster|square`, `carousel=right|left|full`, `tile=poster|wide` (16:9 stills/backdrops), `tile_w` (fraction of height), `angle` (-45..45), `carousel_x` (0-1).
**Text:** `title`, `sub`, `font=inter|manrope|montserrat|bebas|barlow|exo|fira|serif|almarai`, `case=upper|title`, `text_color=#hex`, `text_size` (fraction of the text box), `align=left|center`, `shadow=0|1`.
**Background:** `color=#hex` (default: from the posters' hue), `bg_color2=#hex` (gradient end), `bg_img=<url>` (blurred, tinted), `vignette=0-1`, `shade=0-1`.
