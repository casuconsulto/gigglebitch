# gigglebitch

the gigglebitch api — the python gigglebitch engine, served over http,
wearing a little waiter uniform. one engine, many frontends: the discord
bot, the web ui, and the cli all call this api, and none of them renders
anything itself. they order; it cooks; the pixels come back ruined in
exactly the requested way.

fastapi, python 3.12, version 0.4.0. live at
`https://api.casuconsulto.click` (and directly at
`http://54.204.96.124:8000` on the box). the engine is the installed
`gigglebitch` package from the
[gigglebitch-core](https://github.com/ozmos343/gigglebitch-core)
repo — this repo holds no engine code. it wraps the engine and adds
the http layer, the storage, the preset builder, and the cli. the
engine does the violence; this repo holds the clipboard.

## why this exists

gigglebitch is a glitch layer composer: stack up to 20 layers of
effects (scanlines, ascii art, channel shifts, jpeg corruption,
pixel sorting, blur, edge detection, and the rest), each with its
own blend, and render an image through the stack until it confesses.
the discord bot, the web ui, and the cli all needed the same renders,
the same presets, the same library, and the same dsl — three copies
of the truth is just three chances to lie. so the engine moved behind
an api, and the frontends became thin clients over it. the api is the
product surface; the engine is a library it wraps.

## what is here

- `server.py` — the fastapi app: routes, auth, render, library,
  presets, palettes, the builder session api
- `store.py` — sqlite storage: library + presets + palettes in
  `$GIGGLE_DATA_DIR/giggle.db`, image bytes as content-addressed
  blobs under `$GIGGLE_DATA_DIR/blobs/`
- `builder.py` — the preset builder backend: sessions, turns,
  harness model negotiation, registry prompt
- `cli.py` — the gigglebitch cli, a thin client over the api
  (`python cli.py run`, never renders locally)
- `DSL-CHEAT-SHEET.md` — the full dsl reference, a static
  hand-maintained file kept in step with the engine registry
  (coverage-guarded by `test_builder.py`, not generated — that
  arrives with bacchus-nauer); served live at `GET /dsl/cheat-sheet`
- `specs/harness-accounting-design.md` — a design doc for the
  343-harness ledger (per-model + per-caller accounting), written
  dec 5, 2026. design only — no code in this repo implements it,
  it lives here because the builder is the harness's heaviest
  caller
- `systemd/gigglebitch-api.service` — the live unit for the ec2
  box (api only; the discord unit lives in gigglebitch-bot)
- `deploy/user-data.sh`
- `data/` — legacy migration sources only (`presets-user/` only).
  live data is never here — see "storage" below
- `assets/demo-tower.webp` — the demo image: the render smoke
  test, the builder's default preview source, and the seed for
  the global library entry `tower`
- `requirements.txt` — pinned; the engine comes from
  gigglebitch-core `@main`
- `run_api.sh` — run the api locally
- `test_api.py`, `test_library.py`, `test_builder.py`,
  `test_storage.py`, `test_palettes.py`, `test_cli.py`,
  `test_api_effects.py`, `test_api_blends.py`,
  `test_api_ascii_features.py`, `test_api_dsl_v2.py`,
  `test_api_blocks.py`, `test_api_sidecar.py`,
  `test_frontend_api.py` — verification scripts, see "tests" below

what is not here, and will not be smuggled in: the engine
(`gigglebitch-core`), the discord bot (`gigglebitch-bot`), the web
frontend (`gigglebitch-web`). all three are separate repos — see
"who calls this api" below. this repo is the kitchen, not the
restaurant, the menu, or the guy yelling orders from discord.

## run locally

```bash
git clone https://github.com/ozmos343/gigglebitch.git
cd gigglebitch
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # optional; leave the token blank for local dev
./run_api.sh           # uvicorn on http://127.0.0.1:8000, data in data-local/
```

`run_api.sh` sets `PYTHONHASHSEED=0` (see "determinism" below),
loads `.env` if present, and binds `$GIGGLE_API_HOST` /
`$GIGGLE_API_PORT` (defaults `127.0.0.1` / `8000`).

in another terminal:

```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/presets | head -c 400
```

render a test image:

```bash
curl -o /tmp/glitched.png \
  -F image=@assets/demo-tower.webp \
  -F preset=vhs_ghost -F seed=343 \
  http://127.0.0.1:8000/render
file /tmp/glitched.png   # PNG image data, 1920 x 1280
```

a fresh instance seeds its own 16 system palettes, 77 shipped
presets, and the global `tower` library entry into its own sqlite
on first start — it arrives with furniture — so it works standalone
with no setup — point the
cli at it with `GIGGLE_API_URL=http://127.0.0.1:8000` or
`--api-url`. the data dir is `$GIGGLE_DATA_DIR` if set, else
`data-local/` under the project for `./run_api.sh`, or
`~/.gigglebitch-data` for a cli-started instance. deploys never
touch the data dir (see the deploy rule under "storage" below).

## configuration

copy `.env.example` to `.env`. never commit a real `.env`. the
example is a mannequin; the real one has a pulse and secrets.

| variable | what it does |
|---|---|
| `GIGGLE_API_HOST` | bind host for `run_api.sh` (default `127.0.0.1`) |
| `GIGGLE_API_PORT` | bind port for `run_api.sh` (default `8000`) |
| `GIGGLE_API_TOKEN` | if set, mutating calls need `Authorization: Bearer <token>` (see "auth"). leave empty for local dev |
| `GIGGLE_DATA_DIR` | live data dir (sqlite + blobs + builder files). on the ec2 box this is `/home/ubuntu/gigglebitch-data`; locally it defaults to `data-local/` under the project. never point it at the code tree's `data/` — that is the deploy tree |
| `GIGGLE_OWNERS` | comma-separated discord user ids allowed to add to / delete from the global library. oz only, for now — the long-term idea is a role-based gate, which replaces this list. oz's discord user id must be set here on the box; it is not hardcoded anywhere. empty means nobody can add globally |
| `GIGGLE_RUST_CORE` | `1` enables the in-process rust core (see "the engine underneath") |
| `GIGGLE_RENDERER_URL` | url of the standalone rust renderer sidecar, e.g. `http://127.0.0.1:18081`. unset means no sidecar |
| `HARNESS_URL` | the 343-harness the builder calls (default `http://127.0.0.1:18085` — the ssh tunnel on the ec2 box) |
| `GIGGLE_API_URL` | used by the cli (and the bot) to pick which api to call. default is the main instance, `http://54.204.96.124:8000` |
| `PYTHONHASHSEED` | must be `0` — see "determinism" below |

## api

base url default `http://127.0.0.1:8000`. cors is open (`*`) —
the web frontend calls this from the browser, so the door is
deliberately off its hinges for reads and renders (writes still
check id; see "auth").

| route | what it does |
|---|---|
| `GET /health` | status, engine, preset/effect counts, whether writes need a token, storage + data dir, library/blob/palette counts, last migration, builder sessions, harness url |
| `GET /` | the route list |
| `GET /presets?include=all\|builtin\|file\|user\|server&user_id=&guild_id=` | list presets (name, source, dsl, layers). with `user_id`/`guild_id` the list is resolved user > server > global, deduped by name; without them it is the legacy flat list (77 shipped + legacy user presets, builtins winning on collision) |
| `GET /presets/{name}?user_id=&guild_id=` | one preset, resolved the same way |
| `GET /effects` | 29 effects with param names/defaults, 20 blends, 4 detectors, palettes, `max_layers` |
| `POST /dsl/validate` | json `dsl`, `seed?`, `user_id?`, `guild_id?` — compile + 128px dry-run, no image in or out. always 200: `valid`, `layers`, `errors` (`dsl:line:col`), `warnings`, `normalized` |
| `POST /feedback` | json `message` (required, 1–5000 chars), `name?`, `contact?` — public, no token. stored in sqlite (`feedback` table). 5 sends per ip per 10 minutes (429 past that); only a sha256 of the ip is stored, never the raw ip. returns `ok`, `id`, `created_at` |
| `GET /feedback?limit=&offset=` | oz only — needs a signed-in session (`Authorization: Bearer <session token>`, same session auth as the account routes). newest first, with `total` |
| `GET /dsl/cheat-sheet` | the full dsl cheat sheet as markdown — what the discord bot sends for `/dsl`. no `/dsl` route exists |
| `POST /render` | multipart: exactly one of `image` file / `image_id`, exactly one of `preset`, `dsl`, `dsl_file`; optional `seed` (default 343), `id` (base id for a fresh upload), `slug` (iteration name), `save` (`true` to store), `user_id`, `guild_id`. returns png bytes, with `X-Giggle-Seed`, `X-Giggle-Preset`, `X-Giggle-Layers`, `X-Giggle-Entry-Id`, `X-Giggle-Base-Id`, `X-Giggle-Source-Id`, `X-Giggle-Stored` (`true`/`false`), and `X-Giggle-Warnings` when the dry run warned. **ephemeral by default** — nothing is stored unless `id` / `slug` / `save=true` opts in (see below) |
| `POST /preview/stream` | multipart: `image` + exactly one of `preset`, `dsl`, `dsl_file`, `seed?` — the per-layer preview stream for the web ide. one `image/jpeg` part per layer (~400px wide), then a final `image/png` part, byte-identical to what buffered `/render` returns for the same input. when the sidecar is unavailable the response is a plain buffered png instead, so the frontend falls back cleanly. no `image_id`, no saving, public like an ephemeral render. (this route is not listed by `GET /` — the root list is stale on this one point) |
| `POST /presets` | json `{name, dsl, overwrite?, scope=user\|server, user_id, guild_id}` — validates the dsl first (compile + dry-run). scoped saves go to sqlite in the user/server layer and may shadow a global name; unscoped saves (no `user_id`) go to the legacy unscoped layer and still 409 on shipped names. 201 |
| `DELETE /presets/{name}?scope=&user_id=&guild_id=` | delete a scoped (or legacy) preset |
| `POST /presets/{name}/share` | json `{user_id, guild_id, overwrite?}` — copy a personal preset into the server layer |
| `POST /palettes` | json `{name, chars, scope=user\|server, user_id, guild_id, overwrite?, default_mode?}` — save a custom palette, 201. a name that matches one of the 16 shipped palettes is a 409, never a shadow |
| `GET /palettes?include=all\|builtin\|user\|server&user_id=&guild_id=` | list palettes, resolved user > server > global, deduped by name, with a `source` label per row |
| `GET /palettes/{name}?user_id=&guild_id=` | one palette, resolved the same way, with its layer + characters + default mode |
| `DELETE /palettes/{name}?scope=&user_id=&guild_id=` | delete your own palette (user or server layer). deleting a shipped palette is a 400 — builtins can never be deleted |
| `POST /palettes/{name}/share` | json `{user_id, guild_id, overwrite?}` — copy a personal palette into the server layer. same collision rule as presets: the server already has that name from someone else → 409, the same contributor may overwrite |
| `POST /library` | multipart: `image` file + `user_id`, optional `id`, `guild_id`, `scope=user\|server\|global` — store an image directly, no render, 201. `scope=server` uploads straight into the guild's library (no personal entry); `scope=global` is owner-gated (see below) |
| `GET /library?scope=user\|server\|all\|global&owner_id=&guild_id=` | list library entries (metadata only). `user`/`all` need `owner_id`, `server` needs `guild_id` |
| `GET /library/{id}` | one entry's metadata. `{id}` may contain slashes, e.g. `tower/vhs_ghost` |
| `GET /library/{id}/image` | the stored png for an entry |
| `DELETE /library/{id}?scope=&owner_id=&guild_id=` | delete an entry (only its owner; global entries only their adder, or an id in `GIGGLE_OWNERS`) |
| `POST /library/{id}/share` | json `{user_id, guild_id, copy?, overwrite?}` — reference share by default (linked lifecycle); `copy:true` makes a detached copy |
| `POST /library/{id}/unshare` | json `{user_id, guild_id}` — remove your entry from the guild's library. does not apply to global entries (400 — delete them instead) |
| `GET /builder/primitives` | the builder registry: effects, blends, detectors, keywords, dsl syntax — plus the caller's custom palettes folded into the `ascii`/`ghost_ascii` palette values |
| `GET /builder/models` | the models the builder would pick: free `$0` models in harness order, the 3 cheapest paid ones, and the harness url |
| `POST /builder/sessions` | multipart: `user_id`, `guild_id?`, `thread_id?`, `image_id?` \| `image` — create a preset-builder session, 201 |
| `GET /builder/sessions/{id}` | one session |
| `GET /builder/sessions/by-thread/{thread_id}` | the open session for a discord thread |
| `POST /builder/sessions/{id}/turn` | json `{user_id, message}` — one builder turn: harness call, validate, 1200px preview. returns the session, the model used, the dsl, turn counts, and the preview url |
| `GET /builder/sessions/{id}/preview` | the session's latest preview png (`X-Giggle-Session-Id` header) |
| `POST /builder/sessions/{id}/save` | json `{user_id, name, overwrite?}` — save the session's dsl as one of your presets |
| `POST /builder/sessions/{id}/reset` | json `{user_id}` — clear the session's dsl and history |
| `POST /builder/sessions/{id}/close` | json `{user_id}` — close the session |

## auth

if `GIGGLE_API_TOKEN` is set in the environment, mutating calls
need it — `POST /presets` + preset/palette/library writes,
deletes and shares, and builder session save. auth is
`Authorization: Bearer <token>` (preferred) or `?token=<token>`
for clients that need it. renders are public by design: an
ephemeral `POST /render` needs no token, so the web frontend can
render with nothing held in the browser. a render only needs the
token when it stores something (`id` / `slug` / `save=true` with
a `user_id`). `GET`s stay open so the web ui can list
presets/effects without a secret. builder session
create/turn/reset/close are public by design too — the web chat
panel has no login and no secret to send, and a turn that 401s
is a dead panel; the backstops there are the session's own limits
(20 turns, 24h expiry, 1000 chars per message, 10mb session
image), and the owner check (a turn from a different id → 403).
only `/save` is gated, because it writes shared state. local dev
runs with no token set.

`GET /health` says so honestly: `auth_required_for_writes` is
whether a token is set, and `public_posts` lists the posts that
stay public. (an older `auth_required_for_posts` field claimed
all posts needed a token — that was a lie, fixed dec 5, 2026.)

tradeoff, stated plainly, no tiny violin: a token in a query string
can land in access logs, so the header stays the preferred way for
anything authenticated. and unauthenticated renders are public by
design on this box — anyone can burn render time. no rate limiting
is built in. the render queue is a public park bench; sit responsibly
or don't, the bench cannot stop you.

## render

`POST /render` is the core of the api, the whole reason the building
has electricity. it takes a base image and a dsl preset, renders, and
returns a png.

required: exactly one of `image` (file) / `image_id` (a library
entry id), and exactly one of `preset` (a preset name) / `dsl`
(the dsl text) / `dsl_file` (a `.glitch` file, max 64kb, must be
valid utf-8). optional: `seed` (default 343), `id` (base id for a
fresh upload), `slug` (iteration name), `save` (`true` to store),
`user_id`, `guild_id`.

a base image is capped at 10mb and 4096px per side. renders time
out at 60 seconds (504), render failure is a 500 with the error in
the body. the response headers tell you what happened:
`X-Giggle-Seed`, `X-Giggle-Preset`, `X-Giggle-Layers`,
`X-Giggle-Entry-Id` (present when stored), `X-Giggle-Base-Id`,
`X-Giggle-Source-Id`, `X-Giggle-Stored` (`true`/`false`), and
`X-Giggle-Warnings` (a json array) when the dry run warned.

### ephemeral by default

a render stores nothing unless you ask — amnesia as a feature. it
saves only when
`id` / `slug` / `save=true` is given **and** a `user_id` is
present — a render with no `user_id` is always ephemeral, and
`GET /library` never shows anything a render didn't ask to save.

when it does save, the entry's id comes from the `id` if given,
else the `slug`, else the `preset` name, else a `dsl-<sha256[:6]>`
slug. the chain is:

- `base id` (e.g. `tower`), then `/` + the slug for an iteration:
  `tower/vhs_ghost`, `tower/vhs_ghost/2`, `tower/vhs_ghost/3`…
  (a repeat slug gets a numeric suffix instead of overwriting
  — every render is a new entry)
- `id` is a fresh upload's base id; `slug` is an iteration name
  on the `id` from the source — or the base id from the
  `image_id` if none is given
- the iteration is a **new entry**, not an overwrite: an image
  you rendered never changes under you. history here is append-only,
  like a family tree of increasingly haunted towers
- `X-Giggle-Source-Id` says where the base came from; if the
  `image_id` was a library id, that entry's `dsl` + `preset` +
  `seed` are inherited when you don't specify them, so
  `image_id=<id>` alone re-renders that entry with the default
  seed (343) — the chain is what turns one image into a family
  of variations

### rendering the library back through the api

a library entry renders by `image_id` alone. the image bytes
come from the entry's blob, the preset/dsl/seed come from the
entry's own metadata, and the result is a new entry — the source
entry is never modified.

## presets

a preset is a name for a dsl stack — a nickname for a recipe for
ruining a picture in a repeatable way. presets are resolved user >
server > global: a personal preset of the same name shadows the
server's, which shadows the shipped one. the shipped set is 77
presets — 69 `.glitch` files from the engine package plus 8
builtins. a resolved list is deduped by name, and the flat list
(without `user_id`/`guild_id`) is the legacy view: 77 shipped
plus your legacy unscoped user presets, builtins winning on
collision.

saving: `POST /presets` with a `user_id` (and a `guild_id` for a
server-scope save) stores the preset in sqlite. the dsl is
validated first — a compile + 128px dry-run failure is a 400.
a name that already exists in the same layer is a 409 unless
`overwrite` is given. unscoped saves (no `user_id`) go to the
legacy unscoped layer and still 409 on shipped names — scoped
saves may shadow a global name. names must match
`^[a-z0-9][a-z0-9_-]{0,63}$` (max 64 chars, lowercase letter or
digit first). `GET /presets` returns each preset's `name`,
`source`, `dsl`, and `layers`.

sharing: `POST /presets/{name}/share` copies a personal preset
into the server layer. if the server already has that name from
someone else, it is a 409; the same contributor may overwrite.

## palettes

a palette is a string of characters, used by the `ascii` and
`ghost_ascii` effects: the alphabet, sorted by how much ink it
drags behind it, conscripted into drawing pictures. 16 are shipped: `dense`, `sparse`,
`brutal`, `matrix`, `baroque`, `wet_socks`, `wet_socks_2`,
`liturgical`, `meat_printer`, `aphasia`, `low_tide`,
`braille_fog`, `debt`, `static_litany`, `moth_ball`,
`phoneme_soup`. custom palettes are saved the same way as
presets — `POST /palettes` with `chars` and a `default_mode`,
resolved user > server > global, deduped by name.

the rules, enforced by the server: characters must be 2–64 long,
no control characters or newlines, at least one non-space
character. a name that matches one of the 16 shipped palettes
is a 409, never a shadow — and deleting a shipped palette is a
400, never allowed. system palettes can never be overwritten or
deleted.

a palette's `default_mode` is one of `ramp`, `density`,
`second`, or `bag`, and it decides how the palette string is
read when a dsl line does not name a mode itself (per the cheat
sheet):

- `ramp` (the default when nothing is set): uses the written
  order — the palette is a hand-ordered ramp, darkest to
  brightest
- `density`: sorts the set by measured ink
- `second`: lets a second detector pick within a band of 3
  (see `second_detector` — `saturation` or `edges`)
- `bag`: turns brightness into odds

a `mode <mode>` on a dsl line overrides the saved default for
that line. overwriting a palette without naming a default mode
keeps the saved one.

## library

the library is where rendered images live, in three scopes — yours,
your server's, and everyone's, in ascending order of how much trouble
deleting the wrong thing causes:

- **user** — your library, `owner_id` = your discord user id.
  cap 100 entries
- **server** — a guild's library, `owner_id` = the guild id.
  cap 500 entries per server library
- **global** — one shared namespace, keyed by `"global"`. the
  demo tower is seeded into it on first start (see below); the
  global library otherwise starts empty. cap 1000 entries total
  across all three scopes

resolution for an id is user > server > global — a personal entry
of the same id wins over the server's, which wins over the
global one. `GET /library` takes `scope=user|server|all|global`;
`user`/`all` need an `owner_id`, `server` needs a `guild_id`.

entries are stored as content-addressed blobs under
`$GIGGLE_DATA_DIR/blobs/<first 2 hex>/<sha256>.png`; a library
row points at a blob id, and a blob file is deleted only when
its refcount hits zero. rows that predate the blob system keep
their old `library/<scope>/<owner>/<id>.png` paths.

### sharing: three ways

1. **share by reference (default):** the server row points at
   the same blob as the personal entry — no byte copy. lifecycle
   is linked: deleting the personal entry deletes the server
   reference too. unshare removes just the pointer.
2. **share by copy (`copy=true`):** the server row gets its own
   blob (same bytes, separate blob id). lifecycle is detached:
   the server copy stays even if the personal entry is deleted.
3. **upload directly to the server library:** stored straight
   into the guild's library, never creates a personal entry.
   only the uploader can delete/unshare it.

global entries: only the adder can delete one (or an id in
`GIGGLE_OWNERS`). unshare does not apply to global entries
(400 — delete them instead). the demo tower is seeded as the
global library entry `tower` on first start, added by the first
id in `GIGGLE_OWNERS` when set, else the label `"oz"` — the
seed is idempotent, it never inserts twice.

## the dsl

the dsl is the language the api renders: small, declarative, and
entirely devoted to describing how a picture should be mistreated.
the full reference is `DSL-CHEAT-SHEET.md`, served live at
`GET /dsl/cheat-sheet` — what follows is the shape of it, not a
replacement. the cheat sheet is the law; this section is the tour.

### layers

one line is one layer, like a lasagna where every sheet is a
different crime. max 20 layers (the cap is enforced after
block/alias expansion — a block reference counts its expanded
layers toward the cap, but the `layers` count in responses
counts definitions as 0 and each reference line as 1).

```glitch
layer channel_shift 8
layer scanline gap 4
layer scanline gap 4 as wide_gap
layer wide_gap blend difference 0.5
use wide_gap
```

- `layer <effect> <param> <value>... [as <name>] [blend <blend> [<opacity>]]`
- `layer <name> as <effect>...` — name-first form
- a bare name references a layer, alias, or block
- `use <name>` — layer-only; a block or alias there is an error
- `use preset <name>` — inlines another preset's layers,
  resolved user > server > global
- blank lines and `#` comments are ignored
- ranges `a..b` roll deterministically from the seed
- values carry meaning: `35%` percent, `1/2` fraction, `10px`
  pixels on pixel params (cell, wavelength, window, shift,
  max_gap, radius)
- `blend` is a synonym for `fade`; omit it and the blend is
  `normal` at `1.0`

### blocks and aliases

blocks are named layer groups, defined once at the top of the
file, referenced by bare name — a subroutine wearing a trench coat.
a block is sealed — inner layers
see only the previous layer's output, never the block's base —
and renders against a snapshot of the canvas as it was before
the block. the reference line's blend is the block's exit blend.
blocks nest by reference, max depth 3.

```glitch
block soften {
  layer blur radius 12
  layer scanline gap 4
}

layer channel_shift 8
soften
```

placeholders `?` (or `?name`) are filled positionally or by name
(`celshade 30%`, `celshade threshold 30%`); a filled value is
type- and range-checked at the use site and the error names the
value as written; an unfilled placeholder is a validate error.
a cyclic block is rejected ("uses itself"). a block with no
placeholders takes no arguments. `as` is allowed on a
single-layer reference but not on a block reference. one shared
namespace per file for layers, blocks, and aliases; names
defined inside a block are scoped to that block. `->` is not
syntax; `_` is not a placeholder — use `?`.

aliases are named effect invocations, used by bare name or as a
layer line:

```glitch
alias softblur blur radius 12
layer softblur radius 12
softblur 12
```

### percentages and ranges

15 params accept `%` values — `channel_shift amount`,
`ghost_ascii dim`, `ghost_ascii glyph_opacity`, `feedback decay`,
`sine_warp amp`, `moire amp`, `voronoi_shatter max_shift`,
`automata thresh`, `automata density`, `chroma_drift drift`,
`edges threshold`, `ascii`/`ghost_ascii jitter`, `lcd offset`,
`noise amount`, and blend opacity. values are range-checked after conversion (`decay
150%` is 1.5, outside 0–1, so 400; plain floats are checked
against the same table — the dec 5 range audit). `%` is rejected
on int, enum, bool, pixel, frequency, and angle params, and
`50 %` with a space is a 400.

errors are `dsl:line:col` with a "did you mean" suggestion, because
"invalid" alone is a shrug, not an error message.
`POST /dsl/validate` always returns 200 with `valid`, `layers`,
`errors`, `warnings`, and `normalized` (the model written back
as dsl text, values exactly as written).

### automata: a note on `density`

`density` is now a true probability (default 0.05). the dec 5
fix changed the look of 23 of the 24 shipped presets that use
automata (mildew_sonata converged identically — deliberate, not
a regression). presets relying on the default keep the pre-fix
look.

## effects, blends, detectors

29 effects, 20 blends, 4 detectors: a full spice rack, several of
the spices illegal in most kitchens. `GET /effects` is the source
of truth — it returns the list with param names and defaults.
believe the endpoint over this paragraph; endpoints don't get
nostalgic.

the 21 python effects: `channel_shift`, `scanline`,
`jpeg_corrupt`, `ascii`, `ghost_ascii`, `pixel_sort`,
`block_displace`, `channel_smear`, `dither`, `feedback`,
`sine_warp`, `moire`, `voronoi_shatter`, `automata`,
`chroma_drift`, `bit_plane`, `hist_kidnap`, `row_echo`, `blur`,
`edges`, `invert`.

the 8 rust-only effects — `grayscale`, `pixelate`, `rotate`,
`mirror`, `lcd`, `polygon`, `noise`, `scan` — need the rust core
(`GIGGLE_RUST_CORE=1` or the sidecar). on the python path they
raise a clean rust-only error. the 21 total was the count
before the rust effects landed (dec 5, 2026: blur, edges, and
invert were the three new ones); 29 is the current count.

`blur` modes: gaussian, box, motion, radial. `edges` modes:
sobel, scharr, prewitt, roberts, laplacian (canny is step two,
not here). `invert` takes no params.

20 blends: normal, multiply, screen, overlay, difference, add,
hard_light, darken, lighten, color_dodge, color_burn,
linear_burn, soft_light, vivid_light, linear_light, pin_light,
hard_mix, exclusion, subtract, divide. the colour blends
(hue/saturation/color/luminosity) and dissolve are deferred, not
implemented.

4 detectors: lightness, darkness, edges, saturation.

the builder registry (`/builder/primitives`) lists the same 29
effects — it returns the full registry, and its `palettes` list
is the store's resolved list, so a caller's custom palettes show
up there.

## the cli

```bash
python cli.py run <input> -o <output> --preset <name>
python cli.py run <input> -o <output> --dsl my.glitch
python cli.py run <input> -o <output> --text "layer scanline gap 4"
```

exactly one of `--preset <name>` / `--dsl <file>` /
`--text <dsl>`. options: `-s/--seed`, `--api-url`, `--user-id`,
`--no-local-api`.

the cli is a thin client over the api — it never renders locally.
it is a telephone, not a kitchen. it picks the api in this order: `--api-url`, then
`GIGGLE_API_URL`, then the main instance
`http://54.204.96.124:8000`. `GIGGLE_API_TOKEN` from the
environment is sent as a bearer token when set. it
health-checks the api first (3s timeout); if unreachable it
starts a local api instance itself (uvicorn on localhost, an
ephemeral port, data in `~/.gigglebitch-data`, 15s startup
timeout) and renders through it, then shuts it down.
`--no-local-api` disables the fallback (hard failure instead).
a locally-started instance has its own data — fresh seeds, its
own sqlite, not the main instance's library/presets/palettes.

two sharp edges: the cli's default seed is **0**, not the api's
343 — pass `-s` explicitly when you mean 343. and the cli's
localhost calls never go through a proxy
(`httpx` with `trust_env=False`).

## the preset builder

one backend, two frontends. the discord bot runs the builder in
private threads now; the web chat panel is the same session api
later. you describe a vibe, a model drafts the dsl, the validator
decides whether the vibe is load-bearing. a session is `bld-<8 hex>`, stored in
`$GIGGLE_DATA_DIR/builder/sessions.json`; images in
`builder/images/`, previews in `builder/previews/`.

`POST /builder/sessions` with `user_id` (+ optional
`guild_id`, `thread_id`, and exactly one of `image_id` /
`image`) creates a session. `POST /builder/sessions/{id}/turn`
with `{user_id, message}` is one turn: the builder asks the
harness for a model, sends the registry + history + the current
dsl, validates the reply (compile + 128px dry-run), and renders
a 1200px preview. the first valid dsl wins; if no candidate
works the turn fails with the last error and the previous dsl
is kept — the builder never renders an invalid dsl.
`POST /builder/sessions/{id}/save` (token-gated) saves the
session's dsl as one of your presets.

limits: 20 turns per session, 24h expiry, 1000 chars per
message, 10mb session image, history keeps the last 12 entries
(6 turns), preview renders at 1200px max dimension. the preview
source is, in order: an attached image, a library entry
(remembered as `image_id` — if deleted mid-session the next
turn fails cleanly naming the entry, never silently falling
back to the demo tower), or the demo tower
(`assets/demo-tower.webp`) if neither is given.

model negotiation: the builder asks the harness's
`GET /v1/models` every turn (cached 10 minutes), tries `$0` in
+ `$0` out models first in harness order (max 3 attempts), then
the cheapest paid by input+output cost (max 2 attempts) — at
most 5 models per turn, one repair attempt per model on
invalid dsl. leading `~` on harness model ids is stripped.
`harness_chat` runs at temperature 0.3, max_tokens 600.

no model names are hardcoded anywhere in selection — no favourites,
no shrine. cost orders the candidates from the negotiated list, and
capability is the floor, enforced empirically — a candidate only wins by
returning dsl the real validator accepts (one repair attempt
allowed), otherwise the turn falls through to the next
cheapest. observed dec 5, 2026: some `$0` models return valid
dsl and some return invented syntax and are unusable, which is
why the fallback order and the validator gate matter. which
models clear the floor is whatever negotiation + validation
finds on the day, never a list written down here.

ownership: turn/save/reset/close enforce the session owner
(403 otherwise). the browser mints a stable numeric id
(localstorage) and sends it as `user_id`.

## the engine underneath

the engine is the installed `gigglebitch` package from
gigglebitch-core — no vendored engine tree in this repo, no copy
slowly rotting in a corner. two rust paths exist on top of the
python engine:

- **in-process rust core** — `GIGGLE_RUST_CORE=1` loads the
  compiled extension into the api process
- **standalone sidecar** — `GIGGLE_RENDERER_URL` points at the
  renderer from gigglebitch-core (live at
  `http://127.0.0.1:18081` on the box). renders try the sidecar
  first, fall back to the in-process extension then the python
  engine on fast failures; a sidecar timeout raises instead of
  falling back. the sidecar holds no secrets and reads no `.env`

`GET /health` reports `renderer.mode` (`python` /
`rust-in-process` / `rust-sidecar`) and the sidecar's
`configured` / `url` / `available`, plus `rust_core`
`available` / `enabled` — so you can see which engine is
actually answering without guessing.

## storage

everything live lives under `$GIGGLE_DATA_DIR` — on the box,
`/home/ubuntu/gigglebitch-data`. never point it at the code
tree's `data/` — that is the deploy tree, and live data there
would be wiped by a deploy. code is replaceable, data is not;
they live in different houses for exactly this reason.

- `$GIGGLE_DATA_DIR/giggle.db` — one sqlite file (wal mode,
  foreign keys on). tables: `library` (scope, owner_id, id,
  guild_id, source_id, preset, dsl, seed, slug, shared_by,
  created_at, width, height, bytes, path, blob_id, mode, ref_of),
  `presets` (scope, owner_id, name, dsl, source, created_at,
  updated_at), `meta`, `palettes` (scope, owner_id, name, chars,
  shared_by, created_at, updated_at, system, default_mode)
- `$GIGGLE_DATA_DIR/blobs/<first 2 hex>/<sha256>.png` —
  content-addressed image bytes; a library row points at a
  blob id, a blob file is deleted only when its refcount hits
  zero
- `$GIGGLE_DATA_DIR/builder/sessions.json`,
  `builder/images/`, `builder/previews/` — builder sessions
- `$GIGGLE_DATA_DIR/legacy/` — the migration source on the box

migration runs on startup, is idempotent, and never deletes
anything: it imports legacy files from
`$GIGGLE_DATA_DIR/legacy/` first, then `<code>/data/`,
including `library/index.json` + pngs,
`presets-user/*.glitch` (legacy unscoped user presets),
`presets/user/<uid>/*.glitch`,
`presets/server/<gid>/*.glitch`, and builder sessions. stored
user/server presets get a one-shot dsl migration through the
engine's `convert_v1` (engine package). `GET /health` reports
the last migration.

the deploy rule, learned the hard way, tuition paid in full:
deploys must exclude the data dir entirely and never `--delete`
on it. a dec 4, 2026 deploy mirrored an empty library onto the
box and deleted a live entry — that is why storage moved to
sqlite + blobs outside the tree. the scar tissue is load-bearing;
do not tidy it away.

## deploy

live on ec2: instance `i-01f8f6bff968aad46`, t3.micro, ubuntu
24.04, us-east-1c, `54.204.96.124`. the api runs from
`/home/ubuntu/gigglebitch-api/`, the api unit is
`systemd/gigglebitch-api.service` (user `ubuntu`,
`WorkingDirectory=%h/gigglebitch-api`,
`PYTHONHASHSEED=0`, `PYTHONPATH=%h/gigglebitch-api`,
`GIGGLE_API_HOST=127.0.0.1`, `GIGGLE_API_PORT=8000`,
`EnvironmentFile=-%h/gigglebitch-api/.env`,
`ExecStart=%h/gigglebitch-api/.venv/bin/uvicorn
server:app --host ${GIGGLE_API_HOST} --port ${GIGGLE_API_PORT}`,
`Restart=always`,
`RestartSec=5`). `%h` is the home of the unit's user, so the unit
works for any deploy user — it resolves to `/home/ubuntu` on the
live box. (the `/home/oz/gigglebitch-api` path that appears in some
older notes is stale; the live path is `/home/ubuntu/gigglebitch-api`.)
the api binds `127.0.0.1:8000` only — it is not
public; caddy terminates tls at `https://api.casuconsulto.click`
and proxies to it.

deploys go through the deployment driver, not by hand:
`~/workspace/deploy-budget/driver/deploy.py <slug> [--channel preview]`
with the `--what` / `--why-prod` / `--verified` reason fields, and a
deploy only counts as successful when the driver's per-deploy token
is observed live at `/.deploy-token` on the deployed surface.
preview-first where a preview surface exists
(`<label>.preview.casuconsulto.click`).

honest gap, stated rather than papered over: this api has no entry
in `~/workspace/deploy-budget/registry.json` yet — the registry's
`gigglebitch` slug is the web frontend (`glitch.casuconsulto.click`,
source `~/workspace/vercel-apps/gigglebitch`), not this service, so
there is no slug to hand the driver for the api today. the bootstrap
is a registry entry for the api as a service-channel project
(systemd unit + caddy handling + env-file assembly in its manifest);
until that lands, the driver cannot ship this repo and nobody should
improvise a slug. what that manifest has to encode is the old manual
shape: pull the repo on the box, install the requirements, copy the
unit to `/etc/systemd/system/`, `systemctl daemon-reload`,
`systemctl restart gigglebitch-api`. **the data dir
(`/home/ubuntu/gigglebitch-data`) is never touched by a deploy
— no `--delete`, no copy, no migration by hand.** the discord
bot's unit lives in gigglebitch-bot, not here — this repo's
`systemd/` holds only the api unit.

the harness tunnel (`harness-tunnel.service`) runs on the same
box: an ssh tunnel from the ec2 box to cloudzy, so the builder
reaches the harness at `http://127.0.0.1:18085`. the harness
itself lives on cloudzy, localhost-only there, no auth token
set yet.

## who calls this api

- **the discord bot** — [gigglebitch-bot](https://github.com/ozmos343/gigglebitch-bot):
  `/glitch`, `/library`, `/preset`, `/dsl`, `/palette`,
  `/preset build`. the bot talks to this api over http; the
  bot's own readme is the reference for the commands. the
  discord systemd unit lives there, not here. the bot is
  connected to the gateway since dec 4, 2026
- **the web frontend** — [gigglebitch-web](https://github.com/ozmos343/gigglebitch-web),
  live at `glitch.casuconsulto.click`. drives this api directly
  from the browser: renders post to `/render` with multipart
  image + dsl + seed and no token, preset lists come from
  `GET /presets`, the ide's effects/blends/palettes from
  `GET /builder/primitives`. the render panel uses
  `POST /preview/stream` for per-layer previews with a
  plain buffered png fallback when the sidecar is down.
  `?api=<url>` overrides which api it talks to. the browser
  holds no token, so saving a preset from the web is a
  `.glitch` file download, not an api save
- **the cli** — `python cli.py run` in this repo (see above)
- **the 343-harness** — [343-harness](https://github.com/ozmos343/343-harness):
  the inference gateway the builder calls for model
  negotiation and chat. the builder calls the harness, which
  is why the harness accounting design doc lives in `specs/`
  here

the engine itself lives in
[gigglebitch-core](https://github.com/ozmos343/gigglebitch-core) —
effects, blends, palettes, the dsl parser, the shipped presets,
the rust core and sidecar, and the engine specs
(`specs/rust-engine-core-design.md`,
`specs/param-range-audit.md`, and the rest). the engine is the
source of truth for effects/blends/palettes/dsl parsing; this
repo's cheat sheet is hand-maintained against its registry
(static file, coverage-guarded by test, not generated).

## feedback

the web ui has a feedback button: a small panel with a message
box plus optional name + contact, posting to `POST /feedback`.
a suggestion box with a rate limit, which is the correct amount
of trust to place in the internet.
it is public by design (no token — the browser holds no secret,
like an ephemeral render), capped at 5 sends per ip per 10
minutes, and stored in sqlite (`feedback` table in
`$GIGGLE_DATA_DIR/giggle.db`). only a sha256 of the sender's ip
is kept, for the rate limit — the raw ip is never stored.

oz reads it two ways. either, signed in on the site, with the
session token (it lives in the browser's localStorage under
`gigglebitch.auth.session`):

```bash
curl https://api.casuconsulto.click/feedback \
  -H "Authorization: Bearer <session token>"
```

or straight from sqlite on the box, no token needed (no `sqlite3`
cli on the box — python3 instead):

```bash
ssh ubuntu@54.204.96.124 'python3 -c "
import sqlite3
c = sqlite3.connect(\"/home/ubuntu/gigglebitch-data/giggle.db\")
for r in c.execute(\"SELECT id, created_at, name, contact, message \
  FROM feedback ORDER BY created_at DESC, id DESC LIMIT 50\"):
    print(r)
"'
```

if the api is unreachable the ui shows an honest error with a
retry, plus a mailto fallback to `oz@fbi.systems` — a
self-hosted copy with no api configured degrades to that mailto,
never a dead button.

## tests

all tests run against a running server (or an isolated data
dir) — none of them run the api in-process. they knock on the
real door instead of describing the door to each other. start the server
first (`./run_api.sh`), then run the test you want. they were
not run as part of writing this readme; the commands below are
the ones the test files themselves document.

```bash
.venv/bin/python test_api.py [base_url] [demo_image]
# defaults 127.0.0.1:8000, assets/demo-tower.webp — /health ok,
# 77 presets (69 file + 8 builtin), 29 effects, renders,
# byte-identical repeats, percentages, all 77 shipped presets
# parse, bad dsl -> 400, unknown preset -> 404, preset
# save/list/render/remove
PYTHONHASHSEED=0 .venv/bin/python test_api_dsl_v2.py [base_url]
# /dsl/validate checks, skipped when no server answers
PYTHONHASHSEED=0 .venv/bin/python test_api_blocks.py [base_url]
# registry + builder prompt checks, /dsl/validate block checks
.venv/bin/python test_api_sidecar.py
# needs GIGGLE_SIDECAR_BIN or gigglebitch-core checked out next
# to this repo
.venv/bin/python test_frontend_api.py [base_url] [demo_image]
# needs GIGGLE_FRONTEND_PATH or gigglebitch-web next to this
# repo; asserts the frontend's api calls match the contract
# (renders post to /render with no token; /presets returns 77;
# /builder/primitives returns 29 effects, 20 blends, 16 palettes;
# no local js engine in the render path)
```

also present: `test_library.py`, `test_builder.py`,
`test_storage.py`, `test_palettes.py`, `test_cli.py`,
`test_api_effects.py`, `test_api_blends.py`,
`test_api_ascii_features.py`.

## determinism

the engine derives each step's rng from
`hash((seed, step, effect_name))` — python randomises string
hashing per process unless `PYTHONHASHSEED=0` is set, which would
make "same seed, same picture" a polite fiction across restarts. `run_api.sh`
and the systemd unit both set it. repeats inside one running
server are always byte-identical for the same preset + seed;
without the var, restarts can differ. do not drop that env var.

## sharp edges

the corners of the furniture, mapped so you only walk into each
one once:

- **the cli's default seed is 0, the api's is 343.** pass `-s`
  explicitly when you mean 343
- **renders are public by design.** no token is needed for an
  ephemeral render, and no rate limiting is built in — anyone
  can burn render time
- **a token in a query string can land in access logs.** use
  the `Authorization: Bearer` header
- **`GIGGLE_OWNERS` is the only gate on the global library.**
  empty means nobody can add globally; oz's discord user id
  must be set there on the box — it is not hardcoded anywhere
- **`data/` in the repo is not the data dir.** live data lives
  under `$GIGGLE_DATA_DIR`; the code tree's `data/` is the
  deploy tree, and a deploy that `--delete`s it would wipe live
  data. the dec 4, 2026 incident is why storage moved to
  sqlite + blobs outside the tree
- **the api's `GET /` list does not include
  `POST /preview/stream`.** the endpoint exists and the web ide
  uses it; the root list is just stale on that one point
- **saving a palette with a shipped name is a 409; deleting a
  shipped palette is a 400.** system palettes can never be
  overwritten or deleted
- **scoped presets may shadow a global name; unscoped saves
  409 on shipped names.** know which layer you are saving to
- **a `dsl_file` must be valid utf-8 and under 64kb.** a
  non-utf-8 file is a 400
- **a locally-started cli instance has its own data.** fresh
  seeds, its own sqlite — not the main instance's
  library/presets/palettes
- **the builder's preview source never silently falls back.**
  if the library entry a session remembers is deleted
  mid-session, the next turn fails cleanly naming the entry —
  it does not quietly render the demo tower instead
- **`POST /dsl/validate` always returns 200.** check `valid`,
  don't check the status code
- **`requirements.txt` pins `discord.py` even though the bot
  is a separate repo now** — the pin is stale and should go
  away in a later pass (see "still missing")
- **the 21 total in the dec 5 changelog was the pre-rust
  count.** 29 is the current effect count (21 python + 8 rust-only)

## still missing

the honest list, kept in the readme where it can embarrass the
right people:

- a live in-discord `/preset build` thread test by oz (needs
  the harness up + up to ~1h slash sync)
- the embed page at `daily.casuconsulto.click/toys/gigglebitch-embed/`
  still runs the old js engine in-browser — switching it to the
  api is outstanding
- `requirements.txt` still pins `discord.py==2.5.2` although the
  bot is a separate repo; the pin and its stale header comment
  (about tagging gigglebitch-core v0.1.0 — the core repo has no
  tags, and the engine pin is `@main`) should go away
- the harness accounting design in `specs/` is design only —
  no code in this repo implements it

## license

WTFPL v2. see `LICENSE`. do what the fuck you want; the glitch
is yours now.
