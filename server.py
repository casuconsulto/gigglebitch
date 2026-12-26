"""gigglebitch api — python gigglebitch engine, served over http.

one engine, many frontends: the web ui and the discord bot both call
this api, neither one renders anything itself.

dsl format (exactly as gigglebitch defines it, one line = one layer):
  layer effect param value param2 a..b fade blend opacity
  layer name as effect param value ... fade blend opacity
  use name — re-use a named layer; use preset name — inline a preset
  blank lines and lines starting with # are ignored.
  a..b ranges roll deterministically from the seed. values carry
  their meaning: 35% is a percent, 1/2 a fraction, 10px pixels on
  pixel parameters. the fade is the blend.

determinism note: gigglebitch/core.py derives each step's rng from
hash((seed, step, effect_name)). python randomises str hashing per
process unless PYTHONHASHSEED is set, so cross-restart output can
differ if that env var is not 0. run_api.sh and the systemd unit both
set PYTHONHASHSEED=0. repeats inside one running server are always
byte-identical for the same preset + seed.

image library (added 2026-12-04, opt-in saving 2026-12-04,
sqlite-backed 2026-12-05 — see store.py):
  per-user by default, with an opt-in per-server layer. metadata
  lives in sqlite ($GIGGLE_DATA_DIR/giggle.db); pngs live under
  $GIGGLE_DATA_DIR/library/<scope>/<owner>/<id segments>.png, outside
  the deploy tree, so deploys can never wipe them. POST /render is
  ephemeral by default — nothing is stored. it only stores when the
  caller opts in: an `id:` (naming it keeps it), `save=true`, or a
  `slug:` (naming the iteration keeps it). a stored render output is
  named <source_id>/<slug> (nested lineage), slug = user-supplied
  slug, else preset name, else dsl-<sha256[:6]> of the dsl text.
  a repeat slug gets /2, /3, ... so tower/vhs_ghost,
  tower/vhs_ghost/2, tower/vhs_ghost/wet_socks. any stored id can be
  reglitch as a new source via POST /render with image_id=.
  POST /library stores an image directly with no render.
  a personal entry can be contributed to a guild's library with
  POST /library/{id}/share (original stays in the user's library).

scoped presets (added 2026-12-04, sqlite-backed 2026-12-05):
  three layers, resolution user > server > global (shipped). all
  presets — user, server, and the shipped globals — live in sqlite
  ($GIGGLE_DATA_DIR/giggle.db); the 69 shipped .glitch files in the
  installed engine package (gigglebitch/shipped_presets/) are the
  read-only seed source for the global layer.
  the old flat data/presets-user/ is the legacy unscoped user layer,
  migrated into sqlite on first start. a scoped preset may shadow a
  global name — that is the point of user > server > global.
"""

import asyncio
import copy
import hashlib
import inspect
import io
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (JSONResponse, PlainTextResponse, RedirectResponse,
                             Response, StreamingResponse)
from PIL import Image
from pydantic import BaseModel

# the engine is an installed package (gigglebitch, from the
# gigglebitch-core repo) — no longer a vendored ./gigglebitch/ tree.
from gigglebitch import EFFECTS, BLENDS, DETECTORS  # noqa: F401  (import registers filters)
from gigglebitch._rust import (
    SidecarUnavailable,
    render_sidecar_preview,
    renderer_mode,
    run_pipeline,
    rust_core_available,
    rust_core_enabled,
    sidecar_available,
    sidecar_url,
)
from gigglebitch.blend import BLENDS as _BLENDS
from gigglebitch.core import DETECTORS as _DETECTORS
from gigglebitch.core import EFFECTS as _EFFECTS
from gigglebitch.dsl import (DslValidationError, compile_dsl, count_layers,
                             parse_document, parse_layers,
                             serialize_document, serialize_layers)

import store as _store
from store import DATA_DIR, LIBRARY_DIR, StoreError, init_store

import auth as _auth
from auth import AuthError

import builder as builder_mod
from builder import (
    DEMO_IMAGE,
    MAX_TURNS,
    close_session as _builder_close,
    create_session as _builder_create,
    find_session_by_thread as _builder_by_thread,
    get_session as _builder_get,
    load_registry as _load_registry,
    pick_free_models as _pick_free_models,
    registry_prompt_text as _registry_prompt_text,
    reset_session as _builder_reset,
    run_turn as _builder_run_turn,
    session_image_path as _builder_image_path,
    session_preview_path as _builder_preview_path,
)

BASE_DIR = Path(__file__).resolve().parent

# builder turn logging shares builder.py's logger (handler + "builder:"
# prefix set up there) so the api-side lines — request in, preview
# render, total duration — interleave with the per-model lines in the
# journal as one story. exception-safe: logging never breaks a turn.
_builder_log = logging.getLogger("gigglebitch.builder")


def _blog(msg: str, *args) -> None:
    try:
        _builder_log.info(msg, *args)
    except Exception:
        pass
# dead code, kept for reference: the shipped .glitch files used to
# live in data/presets/ here; they now ship in the installed engine
# package (gigglebitch/shipped_presets/) and store.seed_globals reads
# them from there. nothing calls this.
PRESET_DIR = BASE_DIR / "data" / "presets"
# live data lives in store.py, under GIGGLE_DATA_DIR (outside the
# deploy tree). the old data/library + data/presets-user paths below
# are legacy migration sources only — nothing live reads them.
LIB_DIR = LIBRARY_DIR  # new library png root, for _builder_preview_image etc.

# create the sqlite db, seed the shipped globals, migrate any legacy
# files found in <code>/data/ or $GIGGLE_DATA_DIR/legacy/.
STORE_REPORT = init_store()

def _malloc_trim() -> None:
    """return freed import/render arenas to the os (one-box wave4:
    gc+trim measured -13mb rss after import on ec2). best-effort."""
    try:
        import ctypes, gc
        gc.collect()
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass

_malloc_trim()

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_DIMENSION = 4096
MAX_LAYERS = 20
RENDER_TIMEOUT_S = 60
DEFAULT_SEED = 343  # matches the old web ui default
MAX_LIBRARY_ENTRIES_PER_USER = 100
MAX_LIBRARY_ENTRIES_PER_SERVER = 500
MAX_ID_SEGMENTS = 8
MAX_ID_LEN = 200

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SNOWFLAKE_RE = re.compile(r"^\d{1,20}$")

_lib_lock = threading.Lock()

app = FastAPI(title="gigglebitch api", version="0.4.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # the web frontend calls this from the browser
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
    expose_headers=[
        "X-Giggle-Seed", "X-Giggle-Preset", "X-Giggle-Layers",
        "X-Giggle-Entry-Id", "X-Giggle-Source-Id", "X-Giggle-Base-Id",
        "X-Giggle-Stored",
    ],
)


# ---------- shared helpers ----------

# count_layers is the dsl's own counter: block and alias definitions
# count 0, reference lines count 1 (the parser enforces the 20 cap
# after expansion). imported, not re-implemented, so the cap
# pre-check and the parser can never disagree.


# ---------- custom palettes ----------

FONT_NOTE = (
    "font note: glyphs are drawn with Menlo if it is installed, otherwise "
    "PIL's default font — unusual characters (braille, IPA, symbols) may "
    "draw blank or as boxes depending on the font on the render box. "
    "per-character coverage cannot be checked here (no fontTools on the "
    "box), so render once to be sure."
)


def validate_palette_chars(chars) -> str:
    """a custom palette is 2–64 characters, darkest to brightest, no
    control characters or newlines, at least one non-space char.
    the cap is 64, not 16: a set-palette (an alphabet, digits and
    punctuation) needs room, and the mode is read at render time, so
    save-time validation cannot know whether a long string is a ramp
    (best kept short) or a set. raises ValueError naming the problem."""
    if not isinstance(chars, str):
        raise ValueError("a palette must be a character string")
    if len(chars) < 2 or len(chars) > 64:
        raise ValueError(f"a palette is 2–64 characters, got {len(chars)}")
    if any(ord(c) < 32 or ord(c) == 127 for c in chars):
        raise ValueError("a palette cannot contain control characters or newlines")
    if not any(c != " " for c in chars):
        raise ValueError("a palette needs at least one non-space character — all spaces draws nothing")
    return chars


def resolve_palettes(pipeline, user_id: str | None = None,
                     guild_id: str | None = None) -> dict:
    """name -> {chars, default_mode} for every palette the compiled
    pipeline actually uses, resolved through the store (user > server
    > global/system) for this caller. read off the pipeline, not the
    text: a palette inside an inlined preset (`use preset`) is not
    in the outer text, but it is in the pipeline. `random` needs
    nothing — the engine picks per render. raises ValueError naming
    any unknown palette — the engine would silently fall back to
    dense, which must never leak through the api."""
    out = {}
    names = set()
    for _tag, fx, _blend in pipeline.fx_steps():
        palette = getattr(fx, "palette", None)
        if palette:
            names.add(palette)
    for name in sorted(names):
        if name == "random":
            continue
        resolved = _store.palette_resolve(name, user_id, guild_id)
        if resolved is None:
            raise ValueError(
                f"unknown palette {name!r} — no shipped or saved palette with that name "
                "(see /palettes)")
        out[name] = {"chars": resolved["chars"],
                     "default_mode": resolved.get("default_mode")}
    return out


def substitute_palette_chars(pipeline, palette_map: dict):
    """hand resolved characters to the engine explicitly: walk the
    compiled pipeline and set each ascii/ghost_ascii step's
    `palette_chars` to the resolved character string, and
    `palette_default_mode` to the palette's saved default reading
    mode (None means ramp). a `mode <mode>` after the palette name on
    the dsl line overrides the default; the `palette` name itself is
    left alone. this mutates
    only the fresh pipeline instance from this compile — the engine's
    global PALETTES dict is never touched. `random` is not in the map,
    so the engine still picks per render."""
    for _tag, fx, _blend in pipeline.fx_steps():
        palette = getattr(fx, "palette", None)
        if palette is not None and palette in palette_map:
            fx.palette_chars = palette_map[palette]["chars"]
            fx.palette_default_mode = palette_map[palette]["default_mode"]
    return pipeline


def collect_dsl_warnings(pipeline) -> list:
    """warnings the dry-run render produced, de-duplicated in order —
    e.g. density mode dropping glyphs the render font cannot draw, or
    bag mode ignoring stochastic. the engine records them per effect
    step during the render; this gathers them for the response."""
    seen = []
    for _tag, fx, _blend in pipeline.fx_steps():
        for w in getattr(fx, "last_palette_warnings", []) or []:
            if w not in seen:
                seen.append(w)
    return seen


def _preset_resolver(user_id: str | None = None, guild_id: str | None = None):
    """a preset_resolver for compile_dsl: name -> dsl text or None,
    resolved user > server > global for this caller. `use preset`
    lines inline through this; unknown presets fail at parse time
    with a dsl:line:col error naming the preset."""
    def resolve(name: str):
        preset = resolve_preset(name, user_id, guild_id)
        return preset["dsl"] if preset else None
    return resolve


def validate_dsl(dsl_text: str, seed: int, user_id: str | None = None,
                 guild_id: str | None = None):
    """compile via the engine, then dry-run the pipeline on a 128x128 image.
    compiling alone is not enough: a dsl that parses can still fail at
    render time (a jpeg byte offset that does not exist at this size, a
    palette mode the engine rejects), and the dry run catches that
    before a preset is saved or a builder turn is accepted. 128px, not
    smaller: some effects assume a real image size (jpeg_corrupt picks
    a byte offset that does not exist in a 16x16 jpeg). palette names
    are resolved for this caller through the store (user > server >
    global) and the resolved characters are substituted into the
    compiled pipeline — unknown ones raise ValueError naming the
    palette, never a silent fall back to dense. `use preset` lines
    inline through the same resolution. returns (pipeline, layers)
    or raises ValueError; a DslValidationError (a ValueError subclass)
    carries every parse error found, in dsl:line:col form."""
    if not dsl_text or not dsl_text.strip():
        raise ValueError("empty dsl: give at least one layer line")
    layers = count_layers(dsl_text)
    if layers > MAX_LAYERS:
        raise ValueError(f"{layers} layers, max is {MAX_LAYERS}")
    if layers == 0:
        raise ValueError("no layers: dsl is only blank lines / comments")
    try:
        pipeline = compile_dsl(dsl_text, seed,
                               preset_resolver=_preset_resolver(user_id, guild_id))
    except DslValidationError:
        raise
    except Exception as e:  # KeyError / ValueError / TypeError from the engine
        raise ValueError(str(e)) from e
    palette_map = resolve_palettes(pipeline, user_id, guild_id)
    substitute_palette_chars(pipeline, palette_map)
    try:
        # the dry run follows the same flag as /render: rust when
        # GIGGLE_RUST_CORE=1, else the python engine (design §10 —
        # the dry run is just a render).
        run_pipeline(pipeline, Image.new("RGB", (128, 128), (128, 64, 32)))
    except Exception as e:
        raise ValueError(f"dsl compiles but does not render: {e}") from e
    # warnings from the dry run (dropped glyphs, bag ignoring
    # stochastic) ride on the pipeline so the caller can surface them,
    # after the parse warnings compile_dsl already put there
    # (shadowing etc.) — de-duplicated, parse warnings first.
    seen = list(getattr(pipeline, "warnings", []) or [])
    for w in collect_dsl_warnings(pipeline):
        if w not in seen:
            seen.append(w)
    pipeline.warnings = seen
    return pipeline, layers


def validate_snowflake(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    if not value:
        return None
    if not SNOWFLAKE_RE.match(value):
        raise HTTPException(status_code=400, detail=f"{field} must be a numeric discord id")
    return value


def validate_segment(seg: str, field: str = "id") -> str:
    if not SEGMENT_RE.match(seg or ""):
        raise HTTPException(
            status_code=400,
            detail=f"{field} segment {seg!r} must be lowercase letters/digits/_/-, start with a letter or digit, max 64 chars",
        )
    return seg


def validate_full_id(entry_id: str, field: str = "id") -> str:
    entry_id = (entry_id or "").strip().lower()
    if not entry_id or len(entry_id) > MAX_ID_LEN:
        raise HTTPException(status_code=400, detail=f"{field} is empty or too long (max {MAX_ID_LEN} chars)")
    parts = entry_id.split("/")
    if len(parts) > MAX_ID_SEGMENTS:
        raise HTTPException(status_code=400, detail=f"{field} is too deep (max {MAX_ID_SEGMENTS} segments)")
    for p in parts:
        validate_segment(p, field)
    return entry_id


def dsl_slug(dsl_text: str) -> str:
    return "dsl-" + hashlib.sha256(dsl_text.strip().encode("utf-8")).hexdigest()[:6]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------- presets ----------

def load_user_presets() -> dict:
    """legacy unscoped user presets, name -> dsl text (sqlite, owner='')."""
    return _store.presets_by_scope("user", "")


def load_file_presets() -> dict:
    """shipped .glitch files, name -> dsl text (read-only seed source)."""
    out = {}
    if PRESET_DIR.exists():
        for f in sorted(PRESET_DIR.glob("*.glitch")):
            out[f.stem] = f.read_text(encoding="utf-8")
    return out


def load_scoped_presets(base: Path, owner_id: str | None) -> dict:
    """name -> dsl text for one scoped layer (sqlite). base is only
    used to tell user from server, as before."""
    if not owner_id:
        return {}
    scope = "server" if "server" in base.parts else "user"
    return _store.presets_by_scope(scope, owner_id)


def all_presets() -> dict:
    """legacy flat view: name -> {name, source, dsl, layers}. builtin wins on collision."""
    return _store.presets_all_flat()


def resolved_presets(user_id: str | None = None, guild_id: str | None = None) -> dict:
    """name -> {name, source, dsl, layers}, resolution user > server > global."""
    return _store.presets_resolved(user_id, guild_id)


def resolve_preset(name: str, user_id: str | None = None, guild_id: str | None = None):
    """returns the resolved preset dict, or None."""
    return _store.preset_resolve(name, user_id, guild_id)


# ---------- image library ----------

def _lib_key(scope: str, owner_id: str, entry_id: str) -> str:
    return f"{scope}:{owner_id}:{entry_id}"


def load_library_index() -> dict:
    """key -> entry dict, for call sites that read the whole library.
    key is scope:owner:id (server entries keyed by guild)."""
    return {_lib_key(e["scope"], e["guild_id"] if e["scope"] == "server" else e["owner_id"], e["id"]): e
            for e in _store.library_all()}


def library_path(scope: str, owner_id: str, entry_id: str) -> Path:
    """disk path for an entry, under $GIGGLE_DATA_DIR/library/."""
    return LIBRARY_DIR / _store.library_relpath(scope, owner_id, entry_id)


def library_entry_relpath(scope: str, owner_id: str, entry_id: str) -> str:
    return _store.library_relpath(scope, owner_id, entry_id)


def count_library(scope: str, owner_id: str, index: dict | None = None) -> int:
    if index is not None:
        prefix = f"{scope}:{owner_id}:"
        return sum(1 for k in index if k.startswith(prefix))
    return _store.library_count(scope, owner_id)


def store_library_entry(
    scope: str, owner_id: str, entry_id: str, png_bytes: bytes,
    source_id: str | None, preset: str | None, dsl_text: str | None,
    seed: int | None, slug: str | None, guild_id: str | None = None,
    shared_by: str | None = None, blob_id: str | None = None,
    mode: str = "personal", ref_of: str | None = None,
) -> dict:
    """store png bytes + metadata. raises HTTPException on collision / cap."""
    entry_id = validate_full_id(entry_id)
    if scope not in ("user", "server", "global"):
        raise HTTPException(status_code=400, detail="scope must be user, server, or global")
    if scope == "server" and not guild_id:
        raise HTTPException(status_code=400, detail="server entries need a guild_id")
    try:
        return _store.library_store(scope, owner_id, entry_id, png_bytes,
                                    source_id, preset, dsl_text, seed, slug,
                                    guild_id=guild_id, shared_by=shared_by,
                                    blob_id=blob_id, mode=mode, ref_of=ref_of)
    except StoreError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e


def find_library_entry(entry_id: str, user_id: str | None, guild_id: str | None,
                       scope: str | None = None, owner_id: str | None = None):
    """resolve an entry id. with an explicit scope+owner, look only there.
    otherwise personal first, then the guild's server library (user > server,
    same as presets). returns (entry, key) or (None, None)."""
    entry_id = validate_full_id(entry_id)
    if scope == "global":
        entry = _store.library_get("global", "global", entry_id)
        return (entry, _lib_key("global", "global", entry_id)) if entry else (None, None)
    if scope and owner_id:
        entry = _store.library_get(scope, owner_id, entry_id)
        return (entry, _lib_key(scope, owner_id, entry_id)) if entry else (None, None)
    entry = _store.library_find(entry_id, user_id, guild_id)
    if entry is None:
        return None, None
    key_owner = entry["guild_id"] if entry["scope"] == "server" else entry["owner_id"]
    return entry, _lib_key(entry["scope"], key_owner, entry["id"])


def delete_library_entry(scope: str, owner_id: str, entry_id: str) -> bool:
    return _store.library_delete(scope, owner_id, entry_id)


def next_iteration_id(source_id: str, slug: str, user_id: str) -> str:
    """<source>/<slug>, or <source>/<slug>/2, /3, ... if taken (personal scope)."""
    return _store.library_next_iteration(source_id, slug, user_id)


def auto_base_id() -> str:
    return "gig-" + secrets.token_hex(3)


# ---------- image validation ----------

def image_bytes_to_rgb(raw: bytes) -> tuple[Image.Image, bytes]:
    """validate raw upload bytes, return (rgb image, canonical png bytes)."""
    if len(raw) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail=f"image too large (max {MAX_IMAGE_BYTES // 1024 // 1024}mb)")
    if len(raw) == 0:
        raise HTTPException(status_code=400, detail="empty image")
    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"not an image: {e}")
    if img.format not in ("PNG", "JPEG", "WEBP", "BMP", "GIF"):
        raise HTTPException(
            status_code=400, detail=f"unsupported image format {img.format}, want png/jpeg/webp/bmp/gif"
        )
    if img.width > MAX_DIMENSION or img.height > MAX_DIMENSION:
        raise HTTPException(
            status_code=400, detail=f"max dimension is {MAX_DIMENSION}px, got {img.width}x{img.height}"
        )
    rgb = img.convert("RGB")
    buf = io.BytesIO()
    rgb.save(buf, format="PNG")
    return rgb, buf.getvalue()


# ---------- auth (optional) ----------

def require_api_token(request: Request) -> None:
    """if GIGGLE_API_TOKEN is set, mutating calls need auth: either
    `Authorization: Bearer <token>` (preferred) or `?token=<token>`.
    GETs stay open so the web ui can list presets/effects without a secret.
    the token is never logged. tradeoff: a token in a query string can
    land in access logs — the header stays the preferred way for
    anything authenticated."""
    expected = os.environ.get("GIGGLE_API_TOKEN")
    if not expected:
        return
    auth = request.headers.get("authorization", "")
    token = request.query_params.get("token", "")
    if auth != f"Bearer {expected}" and token != expected:
        raise HTTPException(status_code=401, detail="missing or wrong api token")


# ---------- routes ----------

@app.get("/health")
def health():
    presets = all_presets()
    rust_on = rust_core_enabled()
    mode = renderer_mode()
    return {
        "status": "ok",
        "engine": "gigglebitch (rust)" if mode != "python" else "gigglebitch (python)",
        # the rust core is live via GIGGLE_RUST_CORE=1 and the sidecar
        # via GIGGLE_RENDERER_URL; python remains the default when
        # neither flag is set. `available` is whether the compiled
        # extension imports; `enabled` is whether the flag is on
        # right now (GIGGLE_RUST_CORE=1).
        "rust_core": {
            "available": rust_core_available(),
            "enabled": rust_on,
        },
        # the renderer dispatch: sidecar when GIGGLE_RENDERER_URL
        # is set and reachable, in-process rust when the flag is
        # on, else python. `sidecar.available` is a live probe
        # (1s timeout); configured-but-down reports available
        # false and mode falls through to the next engine.
        "renderer": {
            "mode": mode,
            "sidecar": {
                "configured": bool(sidecar_url()),
                "url": sidecar_url(),
                "available": sidecar_available() if sidecar_url() else False,
            },
        },
        "presets": len(presets),
        "effects": len(_EFFECTS),
        "blends": sorted(_BLENDS),
        "python_hash_seed": os.environ.get("PYTHONHASHSEED"),
        # auth truthfully: a token gates WRITES, not every post.
        # ephemeral POST /render needs no token (only storing does),
        # POST /dsl/validate has no auth check at all, and builder
        # sessions are public by design (create / turn / reset /
        # close — only /save is gated, it writes shared state). the
        # old blanket "auth_required_for_posts" said otherwise (Dec 5,
        # 2026: oz pointed out the health endpoint was lying).
        "auth_required_for_writes": bool(os.environ.get("GIGGLE_API_TOKEN")),
        "public_posts": ["POST /render (ephemeral only)", "POST /dsl/validate",
                         "POST /feedback",
                         "POST /builder/sessions", "POST /builder/sessions/{id}/turn",
                         "POST /builder/sessions/{id}/reset", "POST /builder/sessions/{id}/close"],
        "storage": "sqlite",
        "data_dir": str(DATA_DIR),
        "library_entries": _store.library_total(),
        "blobs": _store.blob_count(),
        "custom_palettes": _store.palette_total(),
        "system_palettes": _store.palette_system_total(),
        "migration": _store.LAST_MIGRATION,
        "builder_sessions": len(builder_mod._load_sessions()),
        "harness_url": builder_mod.harness_url(),
    }


@app.get("/")
def root():
    return {
        "service": "gigglebitch api",
        "engine": "gigglebitch (python)",
        "routes": [
            "GET /health",
            "GET /presets?include=all|builtin|file|user|server&user_id=&guild_id=",
            "GET /presets/{name}?user_id=&guild_id=",
            "POST /presets (json: name, dsl, scope=user|server, user_id, guild_id, overwrite?)",
            "DELETE /presets/{name}?scope=&user_id=&guild_id=",
            "POST /presets/{name}/share (json: user_id, guild_id)",
            "GET /palettes?include=all|builtin|user|server&user_id=&guild_id=",
            "GET /palettes/{name}?user_id=&guild_id=",
            "POST /palettes (json: name, chars, scope=user|server, user_id, guild_id, overwrite?)",
            "DELETE /palettes/{name}?scope=&user_id=&guild_id=",
            "POST /palettes/{name}/share (json: user_id, guild_id)",
            "GET /effects",
            "POST /dsl/validate (json: dsl, seed?, user_id?, guild_id?) — compile + 128px dry-run, no image in/out; returns valid, layers, errors (dsl:line:col), diagnostics (stable codes), warnings, normalized",
            "POST /feedback (json: message, name?, contact?) — public, no token; 5 per ip per 10 min; returns ok, id, created_at",
            "GET /feedback?limit=&offset= — oz only, needs a signed-in session; newest first",
            "GET /dsl/cheat-sheet — the full dsl cheat sheet as markdown (what the discord bot sends for /dsl)",
            "POST /render (multipart: image | image_id, preset | dsl | dsl_file, seed, id, slug, save, user_id, guild_id) — ephemeral by default; stores only if id / slug / save=true is given",
            "POST /library (multipart: image, user_id, guild_id?, id?, scope=user|server) — store an image directly, no render; scope=server uploads straight into the guild's library, no personal entry",
            "GET /library?scope=user|server|all&owner_id=&guild_id=",
            "GET /library/{id}?scope=&owner_id=&guild_id=",
            "GET /library/{id}/image?scope=&owner_id=&guild_id=",
            "DELETE /library/{id}?scope=&owner_id=&guild_id=",
            "POST /library/{id}/share (json: user_id, guild_id, copy?) — reference share by default (linked lifecycle); copy=true makes a detached copy",
            "POST /library/{id}/unshare (json: user_id, guild_id)",
            "GET /builder/primitives",
            "GET /builder/models",
            "POST /builder/sessions (multipart: user_id, guild_id?, thread_id?, image_id? | image) — create a preset-builder session",
            "GET /builder/sessions/{id}?user_id=",
            "GET /builder/sessions/by-thread/{thread_id}?user_id=",
            "POST /builder/sessions/{id}/turn (json: user_id, message) — harness call, validate, 1200px preview",
            "GET /builder/sessions/{id}/preview",
            "POST /builder/sessions/{id}/save (json: user_id, name, overwrite?)",
            "POST /builder/sessions/{id}/reset (json: user_id)",
            "POST /builder/sessions/{id}/close (json: user_id)",
        ],
    }


# ---------- community identity (spec: community-design §3) ----------
# per-user sessions, provider linking, webauthn. the shared bearer
# token (require_api_token) still gates non-community writes; these
# sessions gate only publishing and commenting (steps 3 and 7).
# auth errors surface as the http status they carry (401 = re-login).

def _auth_error_response(e: AuthError):
    return JSONResponse(status_code=e.status, content={"detail": str(e), "errors": [str(e)]})


def _optional_session_account(request: Request):
    """the account behind a session bearer token, or None — never
    raises. the shared api token is NOT a session: it resolves to
    nothing here, so bot callers keep their old behaviour."""
    try:
        return _auth.session_account_from_token(_auth.bearer_token(request))
    except Exception:
        return None


def _require_session(request: Request) -> dict:
    try:
        return _auth.require_session(request)
    except AuthError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e


def _require_verified_session(request: Request) -> dict:
    """the verified account behind a session bearer token, or 401/403.
    the publishing/commenting steps use this; the auth routes use
    _require_session (verify/resend must work while unverified)."""
    try:
        return _auth.require_verified_session(request)
    except AuthError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e


def _auth_frontend_redirect(**params: str):
    return RedirectResponse(
        url=_auth.frontend_url() + "/?" + "&".join(
            f"{k}={v}" for k, v in params.items()),
        status_code=302,
    )


class _PasskeyBeginRequest(BaseModel):
    handle: str


class _PasskeyFinishRequest(BaseModel):
    credential: dict


class _ExchangeRequest(BaseModel):
    code: str


class _HandleRequest(BaseModel):
    handle: str


class _MergeRequest(BaseModel):
    merge_token: str


class _AdoptRequest(BaseModel):
    browser_id: str


class _EmailRegisterRequest(BaseModel):
    handle: str
    email: str
    password: str


class _EmailVerifyRequest(BaseModel):
    token: str


class _EmailLoginRequest(BaseModel):
    email: str
    password: str


class _EmailResendRequest(BaseModel):
    email: str


@app.get("/auth/providers")
def auth_providers():
    return {"providers": _auth.providers_status()}


@app.post("/auth/passkey/register/begin")
def auth_passkey_register_begin(body: _PasskeyBeginRequest, request: Request):
    current = _optional_session_account(request)
    try:
        return _auth.passkey_register_begin(body.handle, current)
    except AuthError as e:
        return _auth_error_response(e)


@app.post("/auth/passkey/register/finish")
def auth_passkey_register_finish(body: _PasskeyFinishRequest):
    try:
        account, token = _auth.passkey_register_finish(body.credential)
    except AuthError as e:
        return _auth_error_response(e)
    return {"account": _auth.account_public(account), "session_token": token}


@app.post("/auth/passkey/login/begin")
def auth_passkey_login_begin(body: _PasskeyBeginRequest):
    try:
        return _auth.passkey_login_begin(body.handle)
    except AuthError as e:
        return _auth_error_response(e)


@app.post("/auth/passkey/login/finish")
def auth_passkey_login_finish(body: _PasskeyFinishRequest):
    try:
        account, token = _auth.passkey_login_finish(body.credential)
    except AuthError as e:
        return _auth_error_response(e)
    return {"account": _auth.account_public(account), "session_token": token}


@app.get("/auth/{provider}/login")
def auth_oauth_login(provider: str):
    try:
        return RedirectResponse(url=_auth.authorize_url(provider, "login"), status_code=302)
    except AuthError as e:
        return _auth_error_response(e)


@app.get("/auth/{provider}/callback")
def auth_oauth_callback(provider: str, code: str | None = None, state: str | None = None):
    try:
        result = _auth.oauth_callback(provider, code, state)
    except AuthError as e:
        return _auth_frontend_redirect(auth_error=str(e))
    if result["kind"] == "merge":
        return _auth_frontend_redirect(merge_token=result["merge_token"])
    return _auth_frontend_redirect(
        auth_code=_auth.issue_exchange_code(result["account"]["id"]))


@app.post("/auth/session/exchange")
def auth_session_exchange(body: _ExchangeRequest):
    try:
        account = _auth.consume_exchange_code(body.code)
    except AuthError as e:
        return _auth_error_response(e)
    return {"account": _auth.account_public(account),
            "session_token": _auth.issue_session(account["id"])}


@app.post("/auth/link/{provider}")
def auth_link_provider(provider: str, request: Request):
    account = _require_session(request)
    try:
        # JSON, not a redirect: the frontend calls this with fetch and then
        # navigates to the authorize URL itself. a 302 here would be followed
        # by fetch to the provider's authorize page, which is not a navigation.
        return {"authorize_url": _auth.authorize_url(provider, "link", account["id"])}
    except AuthError as e:
        return _auth_error_response(e)


@app.post("/auth/merge")
def auth_merge(body: _MergeRequest, request: Request):
    account = _require_session(request)
    try:
        merged = _auth.confirm_merge(account, body.merge_token)
    except AuthError as e:
        return _auth_error_response(e)
    return {"account": _auth.account_public(merged)}


@app.get("/auth/me")
def auth_me(request: Request):
    return _auth.account_detail(_require_session(request))


@app.post("/auth/handle")
def auth_change_handle(body: _HandleRequest, request: Request):
    account = _require_session(request)
    try:
        handle = _auth.validate_handle(body.handle)
        updated = _store.update_account_handle(account["id"], handle)
    except AuthError as e:
        return _auth_error_response(e)
    except StoreError as e:
        return JSONResponse(status_code=e.status, content={"detail": str(e), "errors": [str(e)]})
    return {"account": _auth.account_public(updated)}


@app.post("/auth/unlink/{provider}")
def auth_unlink_provider(provider: str, request: Request):
    account = _require_session(request)
    if provider not in _auth.PROVIDERS:
        raise HTTPException(status_code=404, detail=f"unknown provider {provider!r}")
    if _store.count_ways_in(account["id"]) <= 1:
        raise HTTPException(
            status_code=400,
            detail="cannot unlink the last way into this account — add another way in first",
        )
    if not _store.unlink_provider(account["id"], provider):
        raise HTTPException(status_code=404, detail=f"no {provider} link on this account")
    return {"account": _auth.account_public(_store.get_account(account["id"]))}


@app.post("/auth/logout")
def auth_logout(request: Request):
    _require_session(request)
    _auth.revoke_token(_auth.bearer_token(request))
    return {"ok": True}


@app.post("/auth/adopt")
def auth_adopt(body: _AdoptRequest, request: Request):
    account = _require_session(request)
    browser_id = validate_snowflake(body.browser_id, "browser_id")
    adopted = _store.adopt_library_rows(browser_id, account["id"])
    return {"adopted": adopted}


@app.post("/auth/register")
def auth_email_register(body: _EmailRegisterRequest):
    try:
        return _auth.register_email(body.handle, body.email, body.password)
    except AuthError as e:
        return _auth_error_response(e)


@app.post("/auth/verify")
def auth_email_verify(body: _EmailVerifyRequest):
    try:
        account, token = _auth.verify_email(body.token)
    except AuthError as e:
        return _auth_error_response(e)
    return {"account": _auth.account_public(account), "session_token": token}


@app.post("/auth/login/email")
def auth_email_login(body: _EmailLoginRequest):
    try:
        account, token = _auth.login_email(body.email, body.password)
    except AuthError as e:
        return _auth_error_response(e)
    return {"account": _auth.account_public(account), "session_token": token}


@app.post("/auth/verify/resend")
def auth_email_verify_resend(body: _EmailResendRequest):
    try:
        _auth.resend_verification(body.email)
    except AuthError as e:
        return _auth_error_response(e)
    return {"ok": True}


@app.get("/presets")
def list_presets(request: Request, include: str = "all", user_id: str | None = None, guild_id: str | None = None):
    include = include.lower()
    if include not in ("all", "builtin", "file", "user", "server"):
        raise HTTPException(status_code=400, detail="include must be all, builtin, file, user, or server")
    user_id = validate_snowflake(user_id, "user_id")
    guild_id = validate_snowflake(guild_id, "guild_id")
    if user_id or guild_id:
        presets = resolved_presets(user_id, guild_id)
    elif (session_account := _optional_session_account(request)) is not None:
        # an authed account's presets may be keyed by its account id
        # or a linked discord snowflake — union both layers.
        presets = {}
        for oid in _auth.account_owner_ids(session_account):
            presets.update(resolved_presets(oid, guild_id))
    else:
        presets = all_presets()
    if include != "all":
        presets = {k: v for k, v in presets.items() if v["source"] == include}
    return {"presets": [presets[k] for k in sorted(presets)], "count": len(presets)}


@app.get("/presets/{name}")
def get_preset(name: str, request: Request, user_id: str | None = None, guild_id: str | None = None):
    user_id = validate_snowflake(user_id, "user_id")
    guild_id = validate_snowflake(guild_id, "guild_id")
    preset = resolve_preset(name.strip().lower(), user_id, guild_id)
    if preset is None and not user_id:
        session_account = _optional_session_account(request)
        if session_account is not None:
            for oid in _auth.account_owner_ids(session_account):
                preset = resolve_preset(name.strip().lower(), oid, guild_id)
                if preset is not None:
                    break
    if preset is None:
        raise HTTPException(status_code=404, detail=f"no preset named {name!r}")
    return preset


@app.get("/effects")
def list_effects():
    effects = []
    for fx_name in sorted(_EFFECTS):
        cls = _EFFECTS[fx_name]
        params = []
        try:
            for p in inspect.signature(cls.__init__).parameters.values():
                if p.name == "self":
                    continue
                params.append({
                    "name": p.name,
                    "default": None if p.default is inspect.Parameter.empty else p.default,
                })
        except (TypeError, ValueError):
            pass
        effects.append({"name": fx_name, "class": cls.__name__, "params": params})
    return {
        "effects": effects,
        "blends": sorted(_BLENDS),
        "detectors": sorted(_DETECTORS),
        "palettes": sorted(_store.palettes_by_scope("global")),
        "dsl": "layer scanline bands 12 fade screen 80%  (one line = one layer)",
        "max_layers": MAX_LAYERS,
    }


class ValidateDslRequest(BaseModel):
    dsl: str
    seed: int = DEFAULT_SEED
    user_id: str | None = None
    guild_id: str | None = None


_SUGGESTION_RE = re.compile(r"did you mean `([^`]+)`\?")


def _diagnostics(errors) -> list:
    """structured diagnostics for the validate response (bacchus-
    nauer spec §6.6/§7.1): one object per parse error with its
    stable code, message, and 1-based line/col, plus the
    did-you-mean suggestion when the message carries one. additive
    alongside the errors string list, which is unchanged — clients
    that read errors keep working byte-identical."""
    out = []
    for e in errors:
        diag = {"code": getattr(e, "code", "dsl-error"),
                "message": e.message, "line": e.line, "col": e.col}
        m = _SUGGESTION_RE.search(e.message)
        if m:
            diag["suggestion"] = m.group(1)
        out.append(diag)
    return out


@app.post("/dsl/validate")
def validate_dsl_endpoint(body: ValidateDslRequest):
    """live validation for the ide (and anyone else): compile the dsl
    and dry-run it on a 128px image, no image in or out. always 200 —
    a bad dsl is a valid answer, not an http error: valid=false with
    every error in dsl:line:col form (errors) and as structured
    diagnostics with stable codes. on success, normalized is the
    model written back as dsl text (values exactly as written), so
    the editor can show what the parser understood. public, like the
    other reads — no token needed."""
    user_id = validate_snowflake(body.user_id, "user_id") if body.user_id else None
    guild_id = validate_snowflake(body.guild_id, "guild_id") if body.guild_id else None
    try:
        pipeline, layers = validate_dsl(body.dsl, body.seed, user_id, guild_id)
    except DslValidationError as e:
        return {"valid": False, "layers": 0, "errors": e.format_all(),
                "diagnostics": _diagnostics(e.errors),
                "warnings": [], "normalized": None}
    except ValueError as e:
        return {"valid": False, "layers": 0, "errors": [str(e)],
                "diagnostics": [{"code": "dsl-error", "message": str(e),
                                  "line": None, "col": None}],
                "warnings": [], "normalized": None}
    # the model, written back: what the parser understood, line for
    # line — definitions first (verbatim), then the layers.
    model_layers, model_defs, _errs = parse_document(
        body.dsl, body.seed, preset_resolver=_preset_resolver(user_id, guild_id))
    return {"valid": True, "layers": layers, "errors": [],
            "diagnostics": [],
            "warnings": getattr(pipeline, "warnings", []) or [],
            "normalized": serialize_document(model_layers, model_defs)}


class FeedbackRequest(BaseModel):
    message: str
    name: str | None = None
    contact: str | None = None


def _feedback_ip_hash(request: Request) -> str | None:
    """sha256 of the sender's ip, for the rate limit only — the raw
    ip is never stored. honours X-Forwarded-For's first hop (caddy
    sets it); without it, the direct peer."""
    forwarded = request.headers.get("x-forwarded-for", "")
    ip = forwarded.split(",")[0].strip() if forwarded else None
    if not ip and request.client:
        ip = request.client.host
    if not ip:
        return None
    return hashlib.sha256(ip.encode("utf-8")).hexdigest()


@app.post("/feedback")
def feedback_submit(body: FeedbackRequest, request: Request):
    """feedback from the web ui — what people think of the tool,
    sent from directly inside gigglebitch. public, no token: the
    browser holds no secret, exactly like an ephemeral render.
    message is required (1..5000 chars); name and contact are
    optional. capped at 5 sends per ip per 10 minutes (429 past
    that) so it can't be spammed into the ground. stored in sqlite
    (feedback table); oz reads it via GET /feedback or the sqlite
    query in the readme."""
    try:
        ip_hash = _feedback_ip_hash(request)
        if ip_hash and _store.feedback_count_since(
                ip_hash, _store.FEEDBACK_RATE_WINDOW_SECONDS) >= _store.FEEDBACK_RATE_LIMIT:
            raise HTTPException(
                status_code=429,
                detail="slow down — too much feedback too fast, try again in a few minutes")
        row = _store.feedback_save(
            body.message, name=body.name, contact=body.contact,
            ip_hash=ip_hash,
            user_agent=(request.headers.get("user-agent") or "")[:500] or None)
    except StoreError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    return {"ok": True, "id": row["id"], "created_at": row["created_at"]}


@app.get("/feedback")
def feedback_list(request: Request, limit: int = 50, offset: int = 0):
    """read side, for oz only: needs a signed-in session — the same
    session auth the account routes use. sign in on the site, then
    call with `Authorization: Bearer <session token>` (the token
    lives in the browser's localStorage under
    gigglebitch.auth.session). newest first. the raw sqlite query
    on the box reads the same rows without any token:
    sqlite3 /home/ubuntu/gigglebitch-data/giggle.db
    "SELECT id, created_at, name, contact, message FROM feedback
    ORDER BY created_at DESC, id DESC LIMIT 50;\""""
    _require_session(request)
    return {"feedback": _store.feedback_recent(limit=limit, offset=offset),
            "total": _store.feedback_total()}


@app.get("/dsl/cheat-sheet")
def dsl_cheat_sheet():
    """the full dsl cheat sheet as markdown — what the discord bot
    sends for /dsl with no query. the sheet (DSL-CHEAT-SHEET.md in
    this repo) is generated by bacchus-nauer from the declaration
    in gigglebitch-core (gigglebitch/declaration.json, hash-stamped
    in the sheet's header comment) — do not hand-edit it. to
    regenerate after a declaration change:

        bacchus generate <gigglebitch-core>/gigglebitch/declaration.json <outdir>
        cp <outdir>/cheat-sheet.md DSL-CHEAT-SHEET.md

    test_builder.py guards the vocabulary coverage and the hash
    stamp. public, like the other reads — no token needed."""
    sheet = BASE_DIR / "DSL-CHEAT-SHEET.md"
    if not sheet.exists():
        raise HTTPException(status_code=404, detail="cheat sheet not found")
    return PlainTextResponse(sheet.read_text(encoding="utf-8"),
                             media_type="text/markdown")


class SavePresetRequest(BaseModel):
    name: str
    dsl: str
    overwrite: bool = False
    scope: str = "user"
    user_id: str | None = None
    guild_id: str | None = None


@app.post("/presets", status_code=201)
def save_preset(body: SavePresetRequest, request: Request):
    require_api_token(request)
    name = body.name.strip().lower()
    if not NAME_RE.match(name):
        raise HTTPException(
            status_code=400,
            detail="name must be lowercase letters/digits/_/-, start with a letter or digit, max 64 chars",
        )
    scope = (body.scope or "user").lower()
    if scope not in ("user", "server"):
        raise HTTPException(status_code=400, detail="scope must be user or server")
    user_id = validate_snowflake(body.user_id, "user_id")
    guild_id = validate_snowflake(body.guild_id, "guild_id")
    if scope == "server" and not guild_id:
        raise HTTPException(status_code=400, detail="server presets need a guild_id")
    try:
        _, layers = validate_dsl(body.dsl, DEFAULT_SEED, user_id, guild_id)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": "invalid dsl", "errors": [str(e)]})

    if scope == "server":
        try:
            saved = _store.preset_save("server", guild_id, name, body.dsl, overwrite=body.overwrite)
        except StoreError as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from e
        return {"name": name, "source": "server", "guild_id": guild_id, "layers": saved["layers"],
                "dsl": saved["dsl"]}

    # scope == user: scoped personal preset if a user_id is given (may
    # shadow a global name), else the legacy unscoped layer — which
    # still 409s on shipped names, as before.
    try:
        saved = _store.preset_save("user", user_id or "", name, body.dsl, overwrite=body.overwrite)
    except StoreError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    out = {"name": name, "source": "user", "layers": saved["layers"], "dsl": saved["dsl"]}
    if user_id:
        out["user_id"] = user_id
    return out


@app.delete("/presets/{name}")
def delete_preset(name: str, request: Request, scope: str = "user",
                  user_id: str | None = None, guild_id: str | None = None):
    require_api_token(request)
    name = name.strip().lower()
    scope = (scope or "user").lower()
    if scope not in ("user", "server"):
        raise HTTPException(status_code=400, detail="scope must be user or server")
    user_id = validate_snowflake(user_id, "user_id")
    guild_id = validate_snowflake(guild_id, "guild_id")
    if scope == "server":
        if not guild_id:
            raise HTTPException(status_code=400, detail="server presets need a guild_id")
        if not _store.preset_delete("server", guild_id, name):
            raise HTTPException(status_code=404, detail=f"no server preset named {name!r}")
        return {"deleted": name, "source": "server", "guild_id": guild_id}
    owner = user_id or ""
    if not _store.preset_delete("user", owner, name):
        raise HTTPException(status_code=404, detail=f"no user preset named {name!r}")
    out = {"deleted": name, "source": "user"}
    if user_id:
        out["user_id"] = user_id
    return out


class SharePresetRequest(BaseModel):
    user_id: str
    guild_id: str
    overwrite: bool = False


@app.post("/presets/{name}/share")
def share_preset(name: str, body: SharePresetRequest, request: Request):
    require_api_token(request)
    name = name.strip().lower()
    user_id = validate_snowflake(body.user_id, "user_id")
    guild_id = validate_snowflake(body.guild_id, "guild_id")
    if not user_id or not guild_id:
        raise HTTPException(status_code=400, detail="share needs user_id and guild_id")
    try:
        saved = _store.preset_share(name, user_id, guild_id, overwrite=body.overwrite)
    except StoreError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    return {"name": name, "source": "server", "guild_id": guild_id, "shared_by": user_id,
            "layers": saved["layers"]}


# ---------- custom palettes ----------

class SavePaletteRequest(BaseModel):
    name: str
    chars: str
    overwrite: bool = False
    scope: str = "user"
    user_id: str | None = None
    guild_id: str | None = None
    # the palette's default reading mode (ramp/density/second/bag).
    # None means no default set and the palette reads as ramp; a
    # palette_mode= on a dsl line overrides the default.
    default_mode: str | None = None


@app.post("/palettes", status_code=201)
def save_palette(body: SavePaletteRequest, request: Request):
    require_api_token(request)
    name = body.name.strip().lower()
    if not NAME_RE.match(name):
        raise HTTPException(
            status_code=400,
            detail="name must be lowercase letters/digits/_/-, start with a letter or digit, max 64 chars",
        )
    scope = (body.scope or "user").lower()
    if scope not in ("user", "server"):
        raise HTTPException(status_code=400, detail="scope must be user or server")
    user_id = validate_snowflake(body.user_id, "user_id")
    guild_id = validate_snowflake(body.guild_id, "guild_id")
    if scope == "server" and not guild_id:
        raise HTTPException(status_code=400, detail="server palettes need a guild_id")
    try:
        chars = validate_palette_chars(body.chars)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e), "errors": [str(e)]})
    default_mode = (body.default_mode or "").strip().lower() or None
    if default_mode is not None and default_mode not in _store.PALETTE_MODES:
        return JSONResponse(status_code=400, content={
            "detail": f"unknown palette default mode {body.default_mode!r} — expected one of {', '.join(_store.PALETTE_MODES)}",
            "errors": [f"unknown palette default mode {body.default_mode!r}"]})
    try:
        if scope == "server":
            saved = _store.palette_save("server", guild_id, name, chars,
                                        overwrite=body.overwrite, shared_by=user_id,
                                        default_mode=default_mode)
            return {"name": name, "chars": chars, "source": "server",
                    "guild_id": guild_id, "shared_by": user_id, "font_note": FONT_NOTE,
                    "default_mode": saved.get("default_mode")}
        saved = _store.palette_save("user", user_id or "", name, chars,
                                    overwrite=body.overwrite, default_mode=default_mode)
    except StoreError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    out = {"name": name, "chars": chars, "source": "user", "font_note": FONT_NOTE,
           "default_mode": saved.get("default_mode")}
    if user_id:
        out["user_id"] = user_id
    return out


@app.get("/palettes")
def list_palettes(include: str = "all", user_id: str | None = None,
                  guild_id: str | None = None):
    include = include.lower()
    if include not in ("all", "builtin", "user", "server"):
        raise HTTPException(status_code=400, detail="include must be all, builtin, user, or server")
    user_id = validate_snowflake(user_id, "user_id")
    guild_id = validate_snowflake(guild_id, "guild_id")
    palettes = _store.palettes_resolved(user_id, guild_id)
    if include != "all":
        # include=builtin lists the shipped palettes, whose source is "global"
        want = {"builtin": "global"}.get(include, include)
        palettes = {k: v for k, v in palettes.items() if v["source"] == want}
    return {"palettes": [palettes[k] for k in sorted(palettes)], "count": len(palettes)}


@app.get("/palettes/{name}")
def get_palette(name: str, user_id: str | None = None, guild_id: str | None = None):
    user_id = validate_snowflake(user_id, "user_id")
    guild_id = validate_snowflake(guild_id, "guild_id")
    palette = _store.palette_resolve(name.strip().lower(), user_id, guild_id)
    if palette is None:
        raise HTTPException(status_code=404, detail=f"no palette named {name!r}")
    return palette


@app.delete("/palettes/{name}")
def delete_palette(name: str, request: Request, scope: str = "user",
                   user_id: str | None = None, guild_id: str | None = None):
    require_api_token(request)
    name = name.strip().lower()
    scope = (scope or "user").lower()
    if scope not in ("user", "server"):
        raise HTTPException(status_code=400, detail="scope must be user or server")
    if name in _store.builtin_palettes():
        raise HTTPException(
            status_code=400, detail=f"{name!r} is a shipped palette and cannot be deleted")
    user_id = validate_snowflake(user_id, "user_id")
    guild_id = validate_snowflake(guild_id, "guild_id")
    try:
        if scope == "server":
            if not guild_id:
                raise HTTPException(status_code=400, detail="server palettes need a guild_id")
            if not _store.palette_delete("server", guild_id, name):
                raise HTTPException(status_code=404, detail=f"no server palette named {name!r}")
            return {"deleted": name, "source": "server", "guild_id": guild_id}
        owner = user_id or ""
        if not _store.palette_delete("user", owner, name):
            raise HTTPException(status_code=404, detail=f"no user palette named {name!r}")
    except StoreError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    out = {"deleted": name, "source": "user"}
    if user_id:
        out["user_id"] = user_id
    return out


class SharePaletteRequest(BaseModel):
    user_id: str
    guild_id: str
    overwrite: bool = False


@app.post("/palettes/{name}/share")
def share_palette(name: str, body: SharePaletteRequest, request: Request):
    require_api_token(request)
    name = name.strip().lower()
    user_id = validate_snowflake(body.user_id, "user_id")
    guild_id = validate_snowflake(body.guild_id, "guild_id")
    if not user_id or not guild_id:
        raise HTTPException(status_code=400, detail="share needs user_id and guild_id")
    try:
        saved = _store.palette_share(name, user_id, guild_id, overwrite=body.overwrite)
    except StoreError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    return {"name": name, "chars": saved["chars"], "source": "server",
            "guild_id": guild_id, "shared_by": user_id,
            "default_mode": saved.get("default_mode")}


# ---------- library routes ----------

class ShareLibraryRequest(BaseModel):
    user_id: str
    guild_id: str
    overwrite: bool = False
    copy: bool = False  # True = detached copy share; False (default) = reference share


def _library_scope_owner(scope: str | None, owner_id: str | None, guild_id: str | None):
    """normalise scope/owner query params for library lookups."""
    scope = (scope or "").lower() or None
    owner_id = validate_snowflake(owner_id, "owner_id") if owner_id else None
    guild_id = validate_snowflake(guild_id, "guild_id") if guild_id else None
    if scope and scope not in ("user", "server", "global"):
        raise HTTPException(status_code=400, detail="scope must be user, server, or global")
    return scope, owner_id, guild_id


@app.post("/library", status_code=201)
async def upload_library_entry(
    request: Request,
    image: UploadFile = File(...),
    user_id: str = Form(...),
    guild_id: str | None = Form(default=None),
    id: str | None = Form(default=None),
    scope: str = Form(default="user"),
):
    require_api_token(request)
    user_id = validate_snowflake(user_id, "user_id")
    guild_id = validate_snowflake(guild_id, "guild_id")
    scope = (scope or "user").lower()
    if scope not in ("user", "server", "global"):
        raise HTTPException(status_code=400, detail="scope must be user, server, or global")
    if scope == "server" and not guild_id:
        raise HTTPException(status_code=400, detail="direct server upload needs a guild_id")
    if scope == "global":
        # add gate: only oz / tacitus, via the GIGGLE_OWNERS allowlist.
        # the api token (when set) gates the endpoint itself; the
        # allowlist gates who. anyone else gets a clear 403, never a
        # silent personal add.
        if user_id not in _store.global_owners():
            raise HTTPException(
                status_code=403,
                detail="only the library owners can add to the global library — "
                       "add it to your own library instead",
            )
    raw = await image.read()
    try:
        _, png_bytes = image_bytes_to_rgb(raw)
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content={"detail": e.detail, "errors": [e.detail]})
    base_id = validate_full_id(id) if id else auto_base_id()
    if "/" in base_id:
        raise HTTPException(status_code=400, detail="a base id is a single segment, no slashes")
    try:
        if scope == "global":
            # global library: one shared namespace, keyed by "global",
            # adder recorded as shared_by. the demo tower IS seeded into it
            # on first start (store.seed_global_library, idempotent);
            # the global library otherwise starts empty.
            entry = store_library_entry("global", "global", base_id, png_bytes,
                                        source_id=None, preset=None, dsl_text=None,
                                        seed=None, slug=None, guild_id=None,
                                        shared_by=user_id, mode="direct")
        elif scope == "server":
            # direct server upload: straight into the guild's library,
            # never creates a personal entry. only the uploader can
            # delete/unshare it (recorded as shared_by).
            entry = store_library_entry("server", guild_id, base_id, png_bytes,
                                        source_id=None, preset=None, dsl_text=None,
                                        seed=None, slug=None, guild_id=guild_id,
                                        shared_by=user_id, mode="direct")
        else:
            entry = store_library_entry("user", user_id, base_id, png_bytes,
                                        source_id=None, preset=None, dsl_text=None,
                                        seed=None, slug=None, guild_id=guild_id)
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content={"detail": e.detail, "errors": [e.detail]})
    return entry


@app.get("/library")
def list_library(request: Request, scope: str = "user", owner_id: str | None = None,
                 guild_id: str | None = None):
    scope = (scope or "user").lower()
    if scope not in ("user", "server", "all", "global"):
        raise HTTPException(status_code=400, detail="scope must be user, server, all, or global")
    # an authed account lists its own library without naming an owner:
    # rows may be keyed by the account id OR a linked discord snowflake
    # (§3.5 — account_owner_ids), so the listing unions both.
    session_account = _optional_session_account(request)
    owner_ids = _auth.account_owner_ids(session_account) if session_account else []
    if owner_id and owner_id in owner_ids:
        pass  # an account id is not a snowflake — it is already verified as ours
    else:
        owner_id = validate_snowflake(owner_id, "owner_id") if owner_id else None
    guild_id = validate_snowflake(guild_id, "guild_id") if guild_id else None
    if scope in ("user", "all") and not owner_id and not owner_ids:
        raise HTTPException(status_code=400, detail="user scope needs owner_id")
    if scope == "server" and not guild_id:
        raise HTTPException(status_code=400, detail="server scope needs guild_id")
    if owner_ids and scope in ("user", "all") and not owner_id:
        seen: dict[str, dict] = {}
        for oid in owner_ids:
            for e in _store.library_list(scope, oid, guild_id):
                seen[f"{e['scope']}:{e['id']}"] = e
        entries = sorted(seen.values(), key=lambda e: (e["created_at"], e["id"]))
        return {"entries": entries, "count": len(entries)}
    entries = _store.library_list(scope, owner_id, guild_id)
    return {"entries": entries, "count": len(entries)}


@app.get("/library/{entry_id:path}/image")
def get_library_image(entry_id: str, request: Request, scope: str | None = None,
                      owner_id: str | None = None, guild_id: str | None = None):
    scope, owner_id, guild_id = _library_scope_owner(scope, owner_id, guild_id)
    # owner_id here is the caller's user id for user>server resolution;
    # for an explicit server lookup the caller passes owner_id=<guild_id>
    entry, _ = find_library_entry(entry_id, owner_id, guild_id, scope,
                                  owner_id if scope else None)
    if entry is None:
        # an authed account may own the entry under any of its owner ids
        session_account = _optional_session_account(request)
        if session_account and not scope:
            for oid in _auth.account_owner_ids(session_account):
                entry, _ = find_library_entry(entry_id, oid, guild_id)
                if entry is not None:
                    break
    if entry is None:
        raise HTTPException(status_code=404, detail=f"no library entry {entry_id!r}")
    path = _store.library_image_path(entry)
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"library file for {entry_id!r} is missing")
    return Response(content=path.read_bytes(), media_type="image/png",
                    headers={"X-Giggle-Entry-Id": entry["id"]})


@app.get("/library/{entry_id:path}")
def get_library_entry(entry_id: str, request: Request, scope: str | None = None,
                      owner_id: str | None = None, guild_id: str | None = None):
    scope, owner_id, guild_id = _library_scope_owner(scope, owner_id, guild_id)
    entry, _ = find_library_entry(entry_id, owner_id, guild_id, scope,
                                  owner_id if scope else None)
    if entry is None:
        session_account = _optional_session_account(request)
        if session_account and not scope:
            for oid in _auth.account_owner_ids(session_account):
                entry, _ = find_library_entry(entry_id, oid, guild_id)
                if entry is not None:
                    break
    if entry is None:
        raise HTTPException(status_code=404, detail=f"no library entry {entry_id!r}")
    return entry


@app.delete("/library/{entry_id:path}")
def delete_library(entry_id: str, request: Request, scope: str = "user",
                   owner_id: str | None = None, guild_id: str | None = None):
    require_api_token(request)
    scope = (scope or "user").lower()
    if scope not in ("user", "server", "global"):
        raise HTTPException(status_code=400, detail="scope must be user, server, or global")
    owner_id = validate_snowflake(owner_id, "owner_id") if owner_id else None
    guild_id = validate_snowflake(guild_id, "guild_id") if guild_id else None
    if scope == "global":
        # only the adder can delete a global entry. the add gate is
        # oz-only for now, so the adder is oz — and an id in
        # GIGGLE_OWNERS can also delete (e.g. the seeded demo tower,
        # whose adder is recorded as the label "oz" when no owners
        # env was set at seed time).
        if not owner_id:
            raise HTTPException(status_code=400, detail="global scope needs owner_id")
        entry, _ = find_library_entry(entry_id, None, None, "global", "global")
        if entry is None:
            raise HTTPException(status_code=404, detail=f"no library entry {entry_id!r}")
        if entry.get("owner_id") != owner_id and owner_id not in _store.global_owners():
            raise HTTPException(status_code=403, detail="only the user who added this global entry can delete it")
        delete_library_entry("global", "global", entry_id)
        return {"deleted": entry_id, "scope": "global", "owner_id": owner_id}
    if scope == "user":
        if not owner_id:
            raise HTTPException(status_code=400, detail="user scope needs owner_id")
        entry, _ = find_library_entry(entry_id, owner_id, None, "user", owner_id)
        if entry is None:
            raise HTTPException(status_code=404, detail=f"no library entry {entry_id!r}")
        delete_library_entry("user", owner_id, entry_id)
        return {"deleted": entry_id, "scope": "user", "owner_id": owner_id}
    # server scope: only the contributor who shared it can unshare/delete it
    if not guild_id or not owner_id:
        raise HTTPException(status_code=400, detail="server scope needs owner_id and guild_id")
    entry, _ = find_library_entry(entry_id, None, guild_id, "server", guild_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"no library entry {entry_id!r}")
    if entry.get("owner_id") != owner_id:
        raise HTTPException(status_code=403, detail="only the user who shared this entry can delete it")
    delete_library_entry("server", guild_id, entry_id)
    return {"deleted": entry_id, "scope": "server", "guild_id": guild_id}


@app.post("/library/{entry_id:path}/share")
def share_library_entry(entry_id: str, body: ShareLibraryRequest, request: Request):
    require_api_token(request)
    user_id = validate_snowflake(body.user_id, "user_id")
    guild_id = validate_snowflake(body.guild_id, "guild_id")
    if not user_id or not guild_id:
        raise HTTPException(status_code=400, detail="share needs user_id and guild_id")
    entry, _ = find_library_entry(entry_id, user_id, None, "user", user_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"no library entry {entry_id!r} in your library")
    try:
        shared = _store.library_share(entry, user_id, guild_id, overwrite=body.overwrite,
                                      copy=body.copy)
    except StoreError as e:
        return JSONResponse(status_code=e.status, content={"detail": str(e), "errors": [str(e)]})
    return shared


@app.post("/library/{entry_id:path}/unshare")
def unshare_library_entry(entry_id: str, body: ShareLibraryRequest, request: Request):
    require_api_token(request)
    user_id = validate_snowflake(body.user_id, "user_id")
    guild_id = validate_snowflake(body.guild_id, "guild_id")
    if not user_id or not guild_id:
        raise HTTPException(status_code=400, detail="unshare needs user_id and guild_id")
    entry, _ = find_library_entry(entry_id, None, guild_id, "server", guild_id)
    if entry is None:
        # unshare does not apply to global entries — there is nothing
        # to unshare from; they are deleted, not unshared.
        global_entry, _ = find_library_entry(entry_id, None, None, "global", "global")
        if global_entry is not None:
            raise HTTPException(status_code=400, detail="unshare does not apply to global entries — delete them instead")
        raise HTTPException(status_code=404, detail=f"no server library entry {entry_id!r}")
    if entry.get("owner_id") != user_id and entry.get("shared_by") != user_id:
        raise HTTPException(status_code=403, detail="only the user who shared this entry can unshare it")
    delete_library_entry("server", guild_id, entry_id)
    return {"unshared": entry_id, "scope": "server", "guild_id": guild_id}


# ---------- preset builder ----------

class BuilderTurnRequest(BaseModel):
    user_id: str
    message: str


class BuilderSaveRequest(BaseModel):
    user_id: str
    name: str
    overwrite: bool = False


class BuilderOwnerRequest(BaseModel):
    user_id: str


def _builder_preview_image(session: dict) -> Image.Image:
    """the image a builder session previews on: a session upload, a library
    entry, or the demo tower. resized to 1200px max dimension (WORK_MAX)."""
    source = session.get("preview_source", "demo")
    ref = session.get("preview_ref")
    if source == "upload":
        path = _builder_image_path(session["id"])
        if path.exists():
            img = Image.open(path)
            img.load()
            return img.convert("RGB")
    if source == "library" and ref:
        # the session remembers the preview source as an image_id, not a
        # copied file — so if the entry was deleted mid-session, say so
        # clearly instead of silently previewing on the demo tower.
        entry, _ = find_library_entry(ref, session.get("owner_id"), session.get("guild_id"))
        if entry is None:
            raise ValueError(
                f"library entry {ref!r} no longer exists — it was deleted after this build "
                "started. start a new build with /preset build to preview on another image."
            )
        path = _store.library_image_path(entry)
        if not path.exists():
            raise ValueError(
                f"library file for {ref!r} is missing — the preview source is gone. "
                "start a new build with /preset build to preview on another image."
            )
        img = Image.open(path)
        img.load()
        return img.convert("RGB")
    img = Image.open(DEMO_IMAGE)
    img.load()
    return img.convert("RGB")


def _render_builder_preview(session: dict) -> bytes:
    """render the session's current dsl at 1200px, store the preview png.
    palette characters are substituted into the pipeline by validate_dsl,
    so the preview run itself needs no palette handling."""
    dsl_text = session.get("dsl") or ""
    owner_id, guild_id = session.get("owner_id"), session.get("guild_id")
    pipeline, _ = validate_dsl(dsl_text, DEFAULT_SEED, owner_id, guild_id)
    img = _builder_preview_image(session)
    if max(img.width, img.height) > 1200:
        img.thumbnail((1200, 1200), Image.LANCZOS)
    out_img = pipeline.run(img)
    buf = io.BytesIO()
    out_img.save(buf, format="PNG")
    png = buf.getvalue()
    path = _builder_preview_path(session["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)
    return png


@app.get("/builder/primitives")
def builder_primitives(user_id: str | None = None, guild_id: str | None = None):
    # palette names always come from the store, not the registry file:
    # the system palettes are the global layer, and a caller with
    # context also sees their user/server customs. the registry copy
    # is per-request — the file on disk is never mutated.
    reg = copy.deepcopy(_load_registry())
    user_id = validate_snowflake(user_id, "user_id") if user_id else None
    guild_id = validate_snowflake(guild_id, "guild_id") if guild_id else None
    resolved = _store.palettes_resolved(user_id, guild_id)
    system_names = [n for n in _store.builtin_palettes() if n in resolved]
    customs = {n: v for n, v in resolved.items() if v["source"] in ("user", "server")}
    reg["palettes"] = system_names + sorted(customs)
    for fx in reg["effects"]:
        if fx["name"] in ("ascii", "ghost_ascii"):
            for p in fx["params"]:
                if p["name"] == "palette":
                    values = list(reg["palettes"])
                    if fx["name"] == "ghost_ascii":
                        values = values + ["random"]
                    p["values"] = values
    if customs:
        reg["custom_palettes"] = [
            {"name": n, "chars": v["chars"], "source": v["source"],
             "default_mode": v.get("default_mode")}
            for n, v in sorted(customs.items())
        ]
    return reg


@app.get("/builder/models")
def builder_models():
    models = _pick_free_models()
    by_cost = builder_mod.pick_models_by_cost()
    paid = [m for m in by_cost if m not in models]
    return {"models": models, "count": len(models),
            "cheapest_paid": paid[:3], "harness_url": builder_mod.harness_url()}


# ---------- builder sessions: public by design ----------
# creating a session and talking to it needs no token — the web
# chat panel has no login and no secret to send, and a turn that
# 401s is a dead panel. the backstops are the session's own limits,
# not a token: 20 turns per session, 24h expiry, 1000 chars per
# message, 10 MB per session image. ownership still works without
# a login: the browser mints a stable numeric id (localStorage)
# and sends it as user_id, and the owner check enforces it (a turn
# from a different id -> 403). /save stays gated: it persists a
# preset into shared storage, which is a write like any other.
@app.post("/builder/sessions", status_code=201)
async def builder_create_session(
    request: Request,
    user_id: str = Form(...),
    guild_id: str | None = Form(default=None),
    thread_id: str | None = Form(default=None),
    image_id: str | None = Form(default=None),
    image: UploadFile | None = File(default=None),
):
    user_id = validate_snowflake(user_id, "user_id")
    guild_id = validate_snowflake(guild_id, "guild_id") if guild_id else None
    if image is not None and image_id:
        raise HTTPException(status_code=400, detail="give exactly one of: image upload or image_id")
    source, ref = "demo", None
    if image is not None:
        raw = await image.read()
        try:
            _, png_bytes = image_bytes_to_rgb(raw)
        except HTTPException as e:
            raise HTTPException(status_code=e.status_code, detail=e.detail)
        source, ref = "upload", None
    elif image_id:
        entry_id = validate_full_id(image_id)
        entry, _ = find_library_entry(entry_id, user_id, guild_id)
        if entry is None:
            raise HTTPException(status_code=404, detail=f"no library entry {entry_id!r}")
        source, ref = "library", entry["id"]
    session = _builder_create(user_id, guild_id, thread_id, source, ref)
    if image is not None:
        path = _builder_image_path(session["id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png_bytes)
    return session


@app.get("/builder/sessions/by-thread/{thread_id}")
def builder_session_by_thread(thread_id: str, user_id: str | None = None):
    session = _builder_by_thread(thread_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"no open builder session for thread {thread_id!r}")
    return session


@app.get("/builder/sessions/{session_id}")
def builder_get_session(session_id: str, user_id: str | None = None):
    session = _builder_get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"no builder session {session_id!r}")
    return session


def _check_preview_source(session: dict) -> None:
    """fail fast if a library preview source was deleted mid-session.
    checked before the turn runs, so a gone source costs no model call
    and no turn — the session's dsl and turn count are untouched."""
    if session.get("preview_source") != "library" or not session.get("preview_ref"):
        return
    ref = session["preview_ref"]
    entry, _ = find_library_entry(ref, session.get("owner_id"), session.get("guild_id"))
    if entry is None or not _store.library_image_path(entry).exists():
        raise ValueError(
            f"library entry {ref!r} no longer exists — it was deleted after this build "
            "started. start a new build with /preset build to preview on another image."
        )


@app.post("/builder/sessions/{session_id}/turn")
async def builder_turn(session_id: str, body: BuilderTurnRequest, request: Request):
    request_started = time.monotonic()
    _blog("turn request session=%s msg_chars=%d",
          session_id, len(body.message or ""))
    user_id = validate_snowflake(body.user_id, "user_id")
    session = _builder_get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"no builder session {session_id!r}")
    if str(session["owner_id"]) != str(user_id):
        raise HTTPException(status_code=403, detail="only the session owner can steer this build")
    try:
        _check_preview_source(session)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e), "errors": [str(e)],
                                                      "session": session})
    # the turn validates + renders for this caller, so custom palettes
    # resolve user > server for the session owner — and the model must
    # be told about them, or it can only ever pick shipped palettes.
    validate_for_owner = (
        lambda dsl, seed: validate_dsl(dsl, seed, session["owner_id"],
                                       session.get("guild_id")))
    registry_text = None
    customs = _store.palettes_resolved(session["owner_id"], session.get("guild_id"))
    customs = {n: v for n, v in customs.items() if v["source"] in ("user", "server")}
    if customs:
        # the generated prompt lists the shipped palettes; the
        # caller's customs are live data the declaration cannot
        # know, appended here as additional valid palette values
        # (bacchus-nauer spec §4.11 — appended, never spliced into
        # the generated text).
        registry_text = _registry_prompt_text()
        registry_text += (
            "\n\nCUSTOM PALETTES saved by this user / server — these "
            "are additional valid values for the palette parameter on "
            "ascii and ghost_ascii, beyond the shipped list above. use "
            "palette <name> exactly as listed; characters darkest to brightest:\n"
            + "\n".join(
                f"- {n}: `{v['chars']}` ({v['source']})"
                for n, v in sorted(customs.items()))
        )
    try:
        # run_turn makes blocking harness calls (up to 5 models, 120s
        # each, plus a repair attempt) — off the event loop, or the
        # whole api stalls for everyone while a turn runs (seen live
        # Dec 6: GET / took a minute behind a turn). /render does the
        # same with to_thread. the preview render below is blocking
        # too (validate + pipeline.run + png save), so it goes off
        # the loop as well.
        updated, model, tools_used = await asyncio.to_thread(
            _builder_run_turn, session, body.message, validate_for_owner,
            registry_text=registry_text)
    except ValueError as e:
        _blog("turn response session=%s status=400 dur=%.2fs error=%s",
              session_id, time.monotonic() - request_started, e)
        return JSONResponse(status_code=400, content={"detail": str(e), "errors": [str(e)],
                                                      "session": session})
    preview_started = time.monotonic()
    try:
        await asyncio.to_thread(_render_builder_preview, updated)
        _blog("preview render ok session=%s dur=%.2fs",
              session_id, time.monotonic() - preview_started)
    except ValueError as e:
        _blog("preview render FAILED session=%s dur=%.2fs error=%s",
              session_id, time.monotonic() - preview_started, e)
        # a preview-source problem surfaced at render time (defence in
        # depth for the pre-check above): the turn already landed, so
        # keep the dsl, but say plainly why there is no preview.
        return JSONResponse(status_code=400,
                            content={"detail": str(e), "errors": [str(e)],
                                     "session": updated, "model": model, "dsl": updated["dsl"],
                                     "tools_used": tools_used})
    except Exception as e:
        _blog("preview render FAILED session=%s dur=%.2fs error=%s: %s",
              session_id, time.monotonic() - preview_started,
              type(e).__name__, e)
        return JSONResponse(status_code=500,
                            content={"detail": "preview render failed", "errors": [str(e)],
                                     "session": updated, "model": model, "dsl": updated["dsl"]})
    _blog("turn response session=%s status=200 model=%s dur=%.2fs",
          session_id, model, time.monotonic() - request_started)
    return {"session": updated, "model": model, "dsl": updated["dsl"],
            "turns": updated["turns"], "max_turns": MAX_TURNS,
            "tools_used": tools_used,
            "preview_url": f"/builder/sessions/{session_id}/preview"}


@app.get("/builder/sessions/{session_id}/preview")
def builder_preview(session_id: str):
    session = _builder_get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"no builder session {session_id!r}")
    path = _builder_preview_path(session_id)
    if not path.exists():
        raise HTTPException(status_code=404, detail="no preview rendered yet — send a turn first")
    return Response(content=path.read_bytes(), media_type="image/png",
                    headers={"X-Giggle-Session-Id": session_id})


@app.post("/builder/sessions/{session_id}/save")
def builder_save(session_id: str, body: BuilderSaveRequest, request: Request):
    require_api_token(request)
    user_id = validate_snowflake(body.user_id, "user_id")
    session = _builder_get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"no builder session {session_id!r}")
    if str(session["owner_id"]) != str(user_id):
        raise HTTPException(status_code=403, detail="only the session owner can save this build")
    name = body.name.strip().lower()
    if not NAME_RE.match(name):
        raise HTTPException(status_code=400,
                            detail="name must be lowercase letters/digits/_/-, start with a letter or digit, max 64 chars")
    dsl_text = (session.get("dsl") or "").strip()
    if not dsl_text:
        raise HTTPException(status_code=400, detail="nothing to save yet — build a preset first")
    try:
        _, layers = validate_dsl(dsl_text, DEFAULT_SEED, session["owner_id"],
                                 session.get("guild_id"))
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": "invalid dsl", "errors": [str(e)]})
    try:
        saved = _store.preset_save("user", user_id, name, dsl_text, overwrite=body.overwrite)
    except StoreError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    return {"name": name, "source": "user", "user_id": user_id, "layers": saved["layers"],
            "dsl": saved["dsl"]}


@app.post("/builder/sessions/{session_id}/reset")
def builder_reset(session_id: str, body: BuilderOwnerRequest, request: Request):
    user_id = validate_snowflake(body.user_id, "user_id")
    session = _builder_reset(session_id, user_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"no builder session {session_id!r} or not the owner")
    return session


@app.post("/builder/sessions/{session_id}/close")
def builder_close(session_id: str, body: BuilderOwnerRequest, request: Request):
    user_id = validate_snowflake(body.user_id, "user_id")
    session = _builder_close(session_id, user_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"no builder session {session_id!r} or not the owner")
    return session


# ---------- render ----------

@app.post("/render")
async def render(
    request: Request,
    image: UploadFile | None = File(default=None),
    preset: str | None = Form(default=None),
    dsl: str | None = Form(default=None),
    dsl_file: UploadFile | None = File(default=None),
    seed: int = Form(default=DEFAULT_SEED),
    image_id: str | None = Form(default=None),
    id: str | None = Form(default=None),
    slug: str | None = Form(default=None),
    save: bool = Form(default=False),
    user_id: str | None = Form(default=None),
    guild_id: str | None = Form(default=None),
):
    # renders are public by design: an ephemeral render needs no token.
    # storing anything is a mutation and still needs one — naming the
    # base (id:), naming the iteration (slug:), or save=true all opt in,
    # and without a user_id nothing can be stored anyway.
    user_slug = bool(slug and slug.strip())
    should_save = bool(user_id) and (bool(id and id.strip()) or bool(save) or user_slug)
    if should_save:
        require_api_token(request)
    user_id = validate_snowflake(user_id, "user_id") if user_id else None
    guild_id = validate_snowflake(guild_id, "guild_id") if guild_id else None

    # exactly one pipeline source
    sources = [s for s in (preset, dsl, dsl_file) if s]
    if len(sources) == 0:
        return JSONResponse(
            status_code=400,
            content={"detail": "no pipeline given", "errors": ["give exactly one of: preset, dsl, or dsl_file"]},
        )
    if len(sources) > 1:
        return JSONResponse(
            status_code=400,
            content={"detail": "too many pipelines", "errors": ["give exactly one of: preset, dsl, or dsl_file"]},
        )

    # exactly one image source: a fresh upload, or a stored library id
    if image is not None and image_id:
        return JSONResponse(
            status_code=400,
            content={"detail": "too many images", "errors": ["give exactly one of: image upload or image_id"]},
        )
    if image is None and not image_id:
        return JSONResponse(
            status_code=400,
            content={"detail": "no image given", "errors": ["give an image upload or an image_id"]},
        )

    if preset:
        preset_entry = resolve_preset(preset, user_id, guild_id)
        if preset_entry is None:
            return JSONResponse(
                status_code=404, content={"detail": "unknown preset", "errors": [f"no preset named {preset!r}"]}
            )
        dsl_text = preset_entry["dsl"]
        preset_name = preset
    elif dsl_file is not None:
        raw = await dsl_file.read()
        if len(raw) > 64 * 1024:
            return JSONResponse(status_code=400, content={"detail": "dsl file too large", "errors": ["max 64kb"]})
        try:
            dsl_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return JSONResponse(status_code=400, content={"detail": "dsl file is not utf-8", "errors": ["dsl must be utf-8 text"]})
        preset_name = dsl_file.filename or "dsl_file"
    else:
        dsl_text = dsl or ""
        preset_name = "-"

    try:
        pipeline, layers = validate_dsl(dsl_text, seed, user_id, guild_id)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": "invalid dsl", "errors": [str(e)]})

    # slug for the output entry: user slug, else preset name, else dsl hash
    if slug:
        try:
            slug = validate_segment(slug.strip().lower(), "slug")
        except HTTPException as e:
            return JSONResponse(status_code=400, content={"detail": e.detail, "errors": [e.detail]})
    elif preset:
        slug = preset.strip().lower()
    else:
        slug = dsl_slug(dsl_text)

    # source image in, validated before any render work
    source_entry = None
    base_id = None
    if image_id:
        source_id = validate_full_id(image_id)
        source_entry, _ = find_library_entry(source_id, user_id, guild_id)
        if source_entry is None:
            return JSONResponse(
                status_code=404, content={"detail": "unknown image", "errors": [f"no library entry {source_id!r}"]}
            )
        src_path = _store.library_image_path(source_entry)
        if not src_path.exists():
            return JSONResponse(
                status_code=404, content={"detail": "library file missing", "errors": [f"file for {source_id!r} is missing"]}
            )
        raw_image = src_path.read_bytes()
        img, _ = image_bytes_to_rgb(raw_image)
        base_id = source_entry["id"]
    else:
        raw_image = await image.read()
        try:
            img, _ = image_bytes_to_rgb(raw_image)
        except HTTPException as e:
            return JSONResponse(status_code=e.status_code, content={"detail": e.detail, "errors": [e.detail]})
        if should_save:
            # fresh upload, storing: validate the base id up front so a
            # collision or a full library fails before the render, not
            # after it. a slug-only save still needs a base for the
            # original to hang off, so it gets an auto gig- id.
            if id:
                base_id = validate_full_id(id)
                if "/" in base_id:
                    return JSONResponse(
                        status_code=400,
                        content={"detail": "bad id", "errors": ["a base id is a single segment, no slashes"]},
                    )
            else:
                base_id = auto_base_id()
            index = load_library_index()
            if _lib_key("user", user_id, base_id) in index:
                return JSONResponse(
                    status_code=409,
                    content={"detail": "id taken", "errors": [f"library entry {base_id!r} already exists — pick another id"]},
                )
            if count_library("user", user_id, index) + 2 > MAX_LIBRARY_ENTRIES_PER_USER:
                return JSONResponse(
                    status_code=409,
                    content={"detail": "library full", "errors": [f"max {MAX_LIBRARY_ENTRIES_PER_USER} entries per user"]},
                )

    if should_save and image_id:
        index = load_library_index()
        if count_library("user", user_id, index) + 1 > MAX_LIBRARY_ENTRIES_PER_USER:
            return JSONResponse(
                status_code=409,
                content={"detail": "library full", "errors": [f"max {MAX_LIBRARY_ENTRIES_PER_USER} entries per user"]},
            )

    def _run():
        # the pipeline already carries resolved palette characters
        # (substituted in validate_dsl) — no global state is touched
        # at render time. rust when GIGGLE_RUST_CORE=1, else python.
        return run_pipeline(pipeline, img)

    try:
        out_img = await asyncio.wait_for(asyncio.to_thread(_run), timeout=RENDER_TIMEOUT_S)
    except asyncio.TimeoutError:
        return JSONResponse(
            status_code=504, content={"detail": "render timed out", "errors": [f"over {RENDER_TIMEOUT_S}s"]}
        )
    except Exception as e:
        return JSONResponse(status_code=500, content={"detail": "render failed", "errors": [str(e)]})

    buf = io.BytesIO()
    out_img.save(buf, format="PNG")
    out_bytes = buf.getvalue()

    # store in the library only when the caller opted in (id: / slug: /
    # save=true). ephemeral renders leave the library untouched.
    entry_id = None
    stored = False
    if should_save:
        try:
            if image_id:
                # reglitch: output is <source>/<slug>[/n] in the caller's library
                entry_id = next_iteration_id(base_id, slug, user_id)
                store_library_entry("user", user_id, entry_id, out_bytes,
                                    source_id=base_id, preset=preset if preset else None,
                                    dsl_text=dsl_text, seed=seed, slug=slug)
            else:
                # fresh upload: store the original, then the output
                _, orig_png = image_bytes_to_rgb(raw_image)
                store_library_entry("user", user_id, base_id, orig_png,
                                    source_id=None, preset=None, dsl_text=None,
                                    seed=None, slug=None)
                entry_id = next_iteration_id(base_id, slug, user_id)
                store_library_entry("user", user_id, entry_id, out_bytes,
                                    source_id=base_id, preset=preset if preset else None,
                                    dsl_text=dsl_text, seed=seed, slug=slug)
            stored = True
        except HTTPException as e:
            return JSONResponse(status_code=e.status_code, content={"detail": e.detail, "errors": [e.detail]})

    headers = {
        "X-Giggle-Seed": str(seed),
        "X-Giggle-Preset": preset_name,
        "X-Giggle-Layers": str(layers),
        "X-Giggle-Stored": "true" if stored else "false",
        "Content-Disposition": f'inline; filename="gigglebitch-{preset_name}-seed{seed}.png"',
    }
    if entry_id:
        headers["X-Giggle-Entry-Id"] = entry_id
    if base_id:
        headers["X-Giggle-Base-Id"] = base_id
    if source_entry is not None:
        headers["X-Giggle-Source-Id"] = source_entry["id"]
    if getattr(pipeline, "warnings", None):
        headers["X-Giggle-Warnings"] = json.dumps(pipeline.warnings)
    return Response(
        content=out_bytes,
        media_type="image/png",
        headers=headers,
    )


# ---------- preview stream ----------

def _multipart_part(boundary: str, content_type: str, body: bytes) -> bytes:
    """one part of a multipart/x-mixed-replace body."""
    return (
        f"--{boundary}\r\nContent-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode() + body + b"\r\n"


@app.post("/preview/stream")
async def preview_stream(
    image: UploadFile | None = File(default=None),
    preset: str | None = Form(default=None),
    dsl: str | None = Form(default=None),
    dsl_file: UploadFile | None = File(default=None),
    seed: int = Form(default=DEFAULT_SEED),
):
    """per-layer preview stream for the web IDE. multipart image +
    exactly one of preset/dsl/dsl_file, ephemeral, public — the
    same auth rules as an ephemeral /render (no token, nothing
    stored). success is multipart/x-mixed-replace: one image/jpeg
    part per layer (~400px wide), then a final image/png part,
    byte-identical to what buffered /render returns for the same
    input. when the sidecar is unavailable the response is a
    plain buffered PNG instead, so the frontend falls back cleanly
    to a static preview. no image_id / save: the IDE always sends
    the image it is previewing, and a preview is never stored.
    the first part is pulled eagerly: if the sidecar fails before
    it, the fallback PNG is still available. once the first part
    is out the stream is committed, and a later failure just ends
    it early (the frontend then re-requests a buffered render,
    which surfaces the real error)."""
    # exactly one pipeline source (same shape as /render)
    sources = [s for s in (preset, dsl, dsl_file) if s]
    if len(sources) == 0:
        return JSONResponse(
            status_code=400,
            content={"detail": "no pipeline given", "errors": ["give exactly one of: preset, dsl, or dsl_file"]},
        )
    if len(sources) > 1:
        return JSONResponse(
            status_code=400,
            content={"detail": "too many pipelines", "errors": ["give exactly one of: preset, dsl, or dsl_file"]},
        )
    if image is None:
        return JSONResponse(
            status_code=400,
            content={"detail": "no image given", "errors": ["give an image upload"]},
        )

    if preset:
        preset_entry = resolve_preset(preset)
        if preset_entry is None:
            return JSONResponse(
                status_code=404, content={"detail": "unknown preset", "errors": [f"no preset named {preset!r}"]}
            )
        dsl_text = preset_entry["dsl"]
        preset_name = preset
    elif dsl_file is not None:
        raw = await dsl_file.read()
        if len(raw) > 64 * 1024:
            return JSONResponse(status_code=400, content={"detail": "dsl file too large", "errors": ["max 64kb"]})
        try:
            dsl_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return JSONResponse(status_code=400, content={"detail": "dsl file is not utf-8", "errors": ["dsl must be utf-8 text"]})
        preset_name = dsl_file.filename or "dsl_file"
    else:
        dsl_text = dsl or ""
        preset_name = "-"

    try:
        pipeline, layers = validate_dsl(dsl_text, seed)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": "invalid dsl", "errors": [str(e)]})

    raw_image = await image.read()
    try:
        img, _ = image_bytes_to_rgb(raw_image)
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content={"detail": e.detail, "errors": [e.detail]})

    headers = {
        "X-Giggle-Seed": str(seed),
        "X-Giggle-Preset": preset_name,
        "X-Giggle-Layers": str(layers),
    }

    if sidecar_url():
        parts = None
        first = None
        try:
            parts = render_sidecar_preview(pipeline, img)
            first = await asyncio.to_thread(next, parts)
        except (SidecarUnavailable, ValueError, StopIteration):
            # sidecar down, rejected, or failed before the first
            # part — fall through to the buffered PNG below. a
            # ValueError here means the stream died early with no
            # part at all; the buffered render is still the honest
            # answer (and surfaces the real error if the render
            # itself is what failed).
            parts = None
            first = None
        if parts is not None:
            boundary = secrets.token_hex(16)

            def _stream():
                yield _multipart_part(boundary, first[0], first[1])
                for ctype, body in parts:
                    yield _multipart_part(boundary, ctype, body)
                yield f"--{boundary}--\r\n".encode()

            return StreamingResponse(
                _stream(),
                media_type=f"multipart/x-mixed-replace; boundary={boundary}",
                headers=headers,
            )

    # fallback: a plain buffered PNG, same bytes as /render.
    def _run():
        return run_pipeline(pipeline, img)

    try:
        out_img = await asyncio.wait_for(asyncio.to_thread(_run), timeout=RENDER_TIMEOUT_S)
    except asyncio.TimeoutError:
        return JSONResponse(
            status_code=504, content={"detail": "render timed out", "errors": [f"over {RENDER_TIMEOUT_S}s"]}
        )
    except Exception as e:
        return JSONResponse(status_code=500, content={"detail": "render failed", "errors": [str(e)]})

    buf = io.BytesIO()
    out_img.save(buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png", headers=headers)
