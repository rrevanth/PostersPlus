# /cover: collection and folder covers (fork addition)

`GET /cover?...&access_key=KEY` renders a WebP cover on demand from TMDB (posters, backdrops, stills, logos, person photos), MDBList, or any Stremio addon catalog. Cached on disk (`ttl`, default 12 h); `seed=daily` (default) rotates which items appear.
`GET /cover/manifest?url=<manifest>&access_key=KEY[&style options]` lists every browsable catalog of a manifest with a ready cover URL for each (catalog source + title filled in).

**Source of the carousel** (any one): `catalog=<manifest url>|<type>|<catalog id>[|<extra, e.g. genre=Action>]`, `discover=movie|tv:<TMDB discover params joined by &>` (date macros `__tmdb_date__:last_45_days:from` work), `trending=movie|tv`, `mdblist=<list id>`, `collection=<TMDB collection id>`, `items=tmdb:movie:603,tt0111161`, or `subject=person:<id|name> | company:<id|name> | network:<id|name> | keyword:<id|name> | genre:<movie|tv>:<id> | collection:<id>` (also supplies the logo or portrait).
**Subject art:** `logo=<image url>` or `brand=network:<id>|company:<id>|search:<name>`; `logo_mode=white|color`, `logo_scale=0.3-2`, `logo_title=1` (title under the logo), person portrait chip from `subject=person:` / `style=person&name=`.
**Style:** `style=carousel` (default layout: art or title on one side, tilted poster grid on the other), `fanart` (one text-free backdrop), `person` (large portrait), `country` (+ `country=IN`, backdrop and flag chip), `collage`/`brand` (aliases of carousel).
**Layout:** `shape=landscape|poster|square`, `carousel=right|left|full`, `tile=poster|wide` (16:9 stills/backdrops), `tile_w` (fraction of height), `angle` (-45..45), `carousel_x` (0-1).

**Poster and square (`layout=clean`, default):** one idea per tile. Square + logo (brand/network/studio): the logo alone, centred on the brand colour. Poster + logo: logo in the top third, a fan of three posters below. No logo: the title huge across the top in condensed bold (Oswald Bold, one-word titles in capitals, centred, auto-fit to the width, two lines max), a three-poster fan underneath. Person, country and fanart titles/logos are centred in Oswald too. `layout=grid` restores the full tilted grid with a bottom title band. Landscape is unaffected.

**Country landscape:** the flag waved like cloth and darkened as the ground of the left ~45%, the name in bold Oswald capitals, a tilted carousel of that country's films on the right (TMDB discover `with_origin_country=<country>` by popularity unless the recipe gives its own source). `country_look=wash` instead uses the flag's colours as a duotone wash with a small flag chip above the title. `bg_mode=backdrop` keeps the old full-bleed look. Poster and square country covers are unchanged.
**Text:** `title`, `sub`, `font=inter|manrope|montserrat|bebas|barlow|exo|fira|serif|almarai`, `case=upper|title`, `text_color=#hex`, `text_size` (fraction of the text box), `align=left|center`, `shadow=0|1`.
**Background:** `color=#hex` (default: from the posters' hue), `bg_color2=#hex` (gradient end), `bg_img=<url>` (blurred, tinted), `vignette=0-1`, `shade=0-1`.

**Looks and colour:** `look=betterer` (flat alternating colour, big left title, no shading, larger diagonal posters). With no `color`, the background is the known service colour, else the logo's own colour, else the posters' hue. `logo_mode=auto` (default) keeps a coloured logo that already contrasts and otherwise draws it white on dark or black on light backgrounds; `white` and `color` force one. `lighting=classic|glow|plain`.

**Studio:** `/cover/studio` (behind Authelia): every option as a knob, shape toggle, live preview, copy URL; a Title art tab for the short URLs; a manifest tab that renders a cover per catalog.

**Title art for AIOMetadata patterns** (short URLs, the preset holds the look, the key stays server-side):
- poster `/p/<preset>/{type}/{id}.jpg?shape={shape}`, landscape `...?shape=landscape`
- background `...?shape=background[&logo=1]`, logo `/p/<preset>/{type}/{id}.png?shape=logo`
- episode thumbnail `...?shape=thumbnail&season={season}&episode={episode}` (TMDB still, S/E, episode name, runtime, rating)
- also `/thumb?tmdb_id|imdb_id&season&episode` and `/backdrop?tmdb_id|imdb_id&type&logo=1` with the access key

## Title and poster overlap (landscape carousel covers)
Short titles use the "cascade" layout (a big title with the poster grid beside it). Options:
- `text=over`: the title is drawn at full size AFTER the posters, on a dark gradient and glow that fade out across them, so no letter is ever hidden.
- `text=stack`: full-size title on the left, three 16:9 cards stacked on the right (nothing overlaps).
- default (`text=auto`): the title shrinks to `fit` (default 0.40 of the width), sits on a `scrim` (default 0.55) and the grid starts to its right.
- `fit=0.25..0.75`, `scrim=0..1`, `overlap=1` (old look: last letter slips under the first poster).

## Single-image franchise covers and logo halo
- `style=fanart` + `logo_pos=bottom`: one textless backdrop (`backdrop_query`, a title name) and the franchise logo (`title_logo=movie|tv` + `logo_query`, or `brand=search:<company>`) centred at the bottom on a dark halo. Poster and square crop the same backdrop.
- `notitle=1`: clear art only (no logo, no text).
- Any carousel cover with a logo and `logo_pos=bottom` (usually with `carousel=full`) gets the same halo (`logo_halo`), so logos stay readable on busy card grids.
- `sliver` (default 0.028): how much of the last letter of a big title may slip under the first card; the grid shrinks and moves right for long titles.
