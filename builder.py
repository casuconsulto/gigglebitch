"""preset builder — multi-turn, conversational preset building.

one builder backend, two frontends (discord private threads now,
a web chat panel later — both talk to the same session api in
server.py). the bot holds no model and no engine: each turn the
api calls the 343-harness (openai-compatible, via the ssh tunnel
at HARNESS_URL, default http://127.0.0.1:18085), validates the
returned dsl against the real engine, and renders a 1200px preview.

model selection (oz's rule, dec 1 2026): never hardcode a model
name. negotiate GET /v1/models and pick the lowest advertised
cost available. $0 in + $0 out models come first, in harness
order; if every $0 model fails (a whole $0 tier can share one
provider, and a provider in cooldown takes the tier with it —
seen live 2026-12-05, every $0 model 502ing while other
providers were back in rotation), fall through to the cheapest
paid models by input+output cost, at most 2 attempts. a paid
fallback turn costs a fraction of a cent (~1000 tokens at
~$0.03/$0.03 per 1m ≈ $0.00006). cost orders the candidates;
capability is the floor, and it is enforced empirically, not by
name: first valid dsl wins, and a model that 502s, times out, or
returns dsl the real validator rejects (after one repair
attempt) falls through to the next candidate. a leading "~" on
a harness model id is stripped before calling.
capability observation (dec 5 2026, no names kept on purpose —
the roster churns): some $0 models return valid dsl and some
return invented syntax and are unusable, so the fallback order
and the validator gate matter and are not cosmetic. which
models clear the floor is whatever negotiation + validation
finds on the day, never a list written down here.

the model's knowledge is the generated llm prompt
(llm-prompt.txt, bacchus-nauer spec §4.11 — full prim/parameter/
blend/keyword descriptions plus the declared rules block, derived
from the declaration in gigglebitch-core) and the generated help
topics (llm-help.json) behind dsl_help. no training, no
fine-tuning: the declaration is the system prompt. what stays
hand-written here is product policy only — the layer budget and
reply shape appended after the generated text, and the caller's
custom palettes, which the declaration cannot know.

the model also gets tools (BUILDER_TOOLS, run inside run_turn):
dsl_help looks up one effect or syntax topic, validate_dsl checks
a draft against the real validator mid-turn, and get_preset /
list_presets fetch shipped presets as worked examples. a model
that never calls a tool costs exactly one call, same as before;
a harness that rejects the tools param is probed once, then the
turn falls back to the plain flow with no behaviour change.
"""

import hashlib
import io
import json
import logging
import re
import secrets
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

# one-box wave4 thinning: httpx loads on first builder/harness use.
def _httpx():
    import httpx
    return httpx

from store import BUILDER_DIR as _DATA_BUILDER_DIR
from store import DATA_DIR

BASE_DIR = Path(__file__).resolve().parent

# builder logging (oz, dec 19 2026): there was supposed to be logging
# for the builders for exactly the night the harness wedged and every
# turn hung invisibly — no log lines existed, so nothing named the
# stuck dependency. every turn now logs start/end, each model attempt
# with duration and outcome, harness model negotiation, repair and
# validation outcomes. lines go to stderr (the journal under systemd)
# with a "builder:" prefix so `journalctl -u gigglebitch-api | grep
# builder:` reads as one story. no prompts, no message bodies, no
# secrets — lengths and ids only. logging must never break a turn:
# _blog swallows its own failures.
log = logging.getLogger("gigglebitch.builder")
if not log.handlers:
    _handler = logging.StreamHandler(sys.stderr)
    _handler.setFormatter(logging.Formatter("builder: %(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def _blog(msg: str, *args) -> None:
    try:
        log.info(msg, *args)
    except Exception:
        pass


def _registry_path() -> Path:
    """primitives.json lives in the installed gigglebitch package
    (package data, generated from the declaration — bacchus-nauer
    spec §4.12). there is no repo-root copy: a second file here
    would be a hand copy waiting to drift, which is how the
    frontend test once broke on a clean checkout."""
    import importlib.resources as _res
    path = _res.files("gigglebitch") / "primitives.json"
    if not path.is_file():
        raise FileNotFoundError(
            "installed gigglebitch package has no primitives.json — "
            "reinstall from gigglebitch-core main")
    return Path(str(path))


REGISTRY_PATH = _registry_path()
SESSION_DIR = _DATA_BUILDER_DIR
SESSION_INDEX = SESSION_DIR / "sessions.json"
SESSION_IMAGES = SESSION_DIR / "images"
DEMO_IMAGE = BASE_DIR / "assets" / "demo-tower.webp"

MAX_TURNS = 20
MAX_MESSAGE_CHARS = 1000
SESSION_TTL_S = 24 * 3600
MODEL_CACHE_S = 600
HARNESS_TIMEOUT_S = 120

_lock = threading.Lock()
_model_cache = {"at": 0.0, "models": []}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_registry() -> dict:
    return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))


PROMPT_PATH = BASE_DIR / "llm-prompt.txt"
HELP_PATH = BASE_DIR / "llm-help.json"

# product policy, not language: the generated prompt carries the
# grammar and the language rules (declared in gigglebitch-core's
# declaration.json, prompt section); the layer budget and reply
# shape are this builder's, so they are appended here and would be
# wrong in the declaration (bacchus-nauer spec §4.11).
HOST_POLICY = (
    "keep it to at most 4 layers unless the user asks for more; "
    "fewer, stronger layers beat a long pile of them. reply with "
    "ONLY the full updated DSL in one code block, no other text, "
    "no explanation."
)


def _generated_prompt_text() -> str:
    """llm-prompt.txt without its generated-by stamp line — the
    stamp is for drift checks, not for the model."""
    text = PROMPT_PATH.read_text(encoding="utf-8")
    first, _, rest = text.partition("\n")
    if first.startswith("# generated by bacchus-nauer"):
        text = rest
    return text.strip()


def registry_prompt_text() -> str:
    """the model system prompt: generated prompt + host policy."""
    return _generated_prompt_text() + "\n\n" + HOST_POLICY


_help_topics_cache: dict | None = None


def load_help_topics() -> dict:
    """generated dsl_help lookup (llm-help.json topics), cached."""
    global _help_topics_cache
    if _help_topics_cache is None:
        data = json.loads(HELP_PATH.read_text(encoding="utf-8"))
        _help_topics_cache = data.get("topics", {})
    return _help_topics_cache


# ---------- builder tools ----------
# function tools for the model, executed locally in-process: the
# builder runs inside the api, so the registry, the cheat sheet,
# the validator and the shipped presets are already here — no http
# round-trip to the api itself. results are kept small on purpose
# (one effect entry, one preset, one verdict), and the loop below
# caps the rounds, so a chatty model cannot burn the turn.

MAX_TOOL_ROUNDS = 3

TOOLS_HINT = (
    "\n\nTOOLS — use them instead of guessing when you are unsure: "
    "dsl_help(topic) looks up one effect's exact parameters or a syntax topic "
    "(sub, parens, blend, alias, use preset); validate_dsl(dsl) checks a draft "
    "with the real validator before you answer; get_preset(name) / list_presets() "
    "fetch shipped presets as worked examples. call a tool, read the result, "
    "then reply with the full updated DSL in one code block."
)

BUILDER_TOOLS = [
    {"type": "function", "function": {
        "name": "dsl_help",
        "description": "Look up DSL help: one effect's exact parameters (defaults, ranges, allowed values), a blend or keyword meaning, or the cheat-sheet section for a syntax topic. Use it instead of guessing when you are unsure about an effect, a parameter, or a syntax form.",
        "parameters": {"type": "object",
                       "properties": {"topic": {"type": "string",
                                                "description": "effect name (e.g. scanline), blend/keyword (e.g. sub, parens, blend), or a topic (e.g. alias, use preset)"}},
                       "required": ["topic"]}}},
    {"type": "function", "function": {
        "name": "validate_dsl",
        "description": "Check a DSL draft with the real engine validator before answering. Returns valid with the layer count, or the exact validation errors.",
        "parameters": {"type": "object",
                       "properties": {"dsl": {"type": "string",
                                              "description": "the full DSL draft to check"}},
                       "required": ["dsl"]}}},
    {"type": "function", "function": {
        "name": "get_preset",
        "description": "Fetch one shipped preset's DSL text as a worked example.",
        "parameters": {"type": "object",
                       "properties": {"name": {"type": "string",
                                              "description": "preset name, e.g. vhs_ghost"}},
                       "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "list_presets",
        "description": "List the shipped preset names (worked examples you can fetch with get_preset).",
        "parameters": {"type": "object", "properties": {}, "required": []}}},
]

CHEAT_SHEET_PATH = BASE_DIR / "DSL-CHEAT-SHEET.md"


def _cheat_sheet_text() -> str:
    """the served cheat sheet as text (generated by bacchus-nauer
    from the declaration in gigglebitch-core; read on demand)."""
    try:
        text = CHEAT_SHEET_PATH.read_text(encoding="utf-8")
    except Exception:
        return ""
    return text


def _shipped_preset_files():
    """shipped .glitch files — same sources as store.seed_globals:
    the installed engine package, else the repo data/presets/."""
    try:
        import importlib.resources as _res
        pkg_dir = _res.files("gigglebitch") / "shipped_presets"
        if pkg_dir.is_dir():
            return sorted(pkg_dir.glob("*.glitch"))
    except Exception:
        pass
    preset_dir = BASE_DIR / "data" / "presets"
    if preset_dir.exists():
        return sorted(preset_dir.glob("*.glitch"))
    return []


def shipped_preset_names() -> list[str]:
    """shipped preset names: the 8 builtins + the shipped .glitch files."""
    names = set()
    try:
        from gigglebitch.presets import PRESETS
        names.update(PRESETS)
    except Exception:
        pass
    for f in _shipped_preset_files():
        names.add(f.name[: -len(".glitch")])
    return sorted(names)


def shipped_preset_dsl(name: str) -> str | None:
    """one shipped preset's dsl text, or None when there is no such preset."""
    name = (name or "").strip().lower()
    if not name:
        return None
    try:
        from gigglebitch.presets import PRESETS
        if name in PRESETS:
            return PRESETS[name].strip() + "\n"
    except Exception:
        pass
    for f in _shipped_preset_files():
        if f.name[: -len(".glitch")] == name:
            return f.read_text(encoding="utf-8")
    return None


def tool_dsl_help(topic: str) -> str:
    """one help lookup: a generated help topic (effect, blend,
    keyword, statement shape, catalog — llm-help.json), or the
    cheat-sheet section for a multi-word topic. small by design:
    one entry, never the whole registry."""
    t = (topic or "").strip().lower()
    if not t:
        return ("no topic given — give an effect name (e.g. scanline), a keyword "
                "(e.g. sub, parens, blend), or a topic (e.g. alias, use preset).")
    topics = load_help_topics()
    if t in topics:
        return topics[t]
    text = _cheat_sheet_text()
    if text:
        sections = text.split("\n## ")
        for sec in sections[1:]:
            heading = sec.split("\n", 1)[0].strip().lower()
            if t in heading:
                return ("## " + sec)[:3000]
        for sec in sections[1:]:
            if t in sec.lower():
                return ("## " + sec)[:3000]
    return (f"no help found for {topic!r} — try an effect name, a keyword "
            f"(sub, alias, parens, blend, use, as, mode), or list_presets for examples.")


def tool_validate_dsl(dsl: str, validate) -> str:
    """a draft through the real validator: the verdict, not a guess."""
    try:
        _, layers = validate(dsl, 343)
        return f"valid: {len(layers)} layer(s)."
    except ValueError as e:
        return f"invalid: {e}"
    except Exception as e:
        return f"validation error: {e}"


def tool_list_presets() -> str:
    names = shipped_preset_names()
    if not names:
        return "no shipped presets found."
    return "shipped presets:\n" + ", ".join(names)


def tool_get_preset(name: str) -> str:
    dsl = shipped_preset_dsl(name)
    if dsl is None:
        return (f"no shipped preset named {(name or '').strip()!r} — "
                "use list_presets to see the names.")
    return f"preset {(name or '').strip().lower()}:\n{dsl}"


def execute_tool(name: str, args: dict | None, validate) -> str:
    """run one model tool call locally. never raises: a bad call or a
    failing lookup comes back as an error result the model can read,
    and the turn carries on."""
    try:
        args = args or {}
        if not isinstance(args, dict):
            return f"tool {name}: arguments must be an object, got {type(args).__name__}."
        if name == "dsl_help":
            return tool_dsl_help(str(args.get("topic", "")))
        if name == "validate_dsl":
            return tool_validate_dsl(str(args.get("dsl", "")), validate)
        if name == "get_preset":
            return tool_get_preset(str(args.get("name", "")))
        if name == "list_presets":
            return tool_list_presets()
        return (f"unknown tool {name!r} — available: dsl_help, validate_dsl, "
                "get_preset, list_presets.")
    except Exception as e:
        return f"tool {name} failed: {e}"


# ---------- harness ----------

def harness_headers() -> dict:
    import os
    tok = os.environ.get("HARNESS_API_TOKEN", "").strip()
    return {"Authorization": f"Bearer {tok}"} if tok else {}


def harness_url() -> str:
    import os
    return os.environ.get("HARNESS_URL", "http://127.0.0.1:18085").rstrip("/")


def _fetch_models(url: str | None = None) -> list[dict]:
    base = (url or harness_url()).rstrip("/")
    started = time.monotonic()
    try:
        with _httpx().Client(timeout=30, trust_env=False) as client:
            r = client.get(f"{base}/v1/models", headers=harness_headers())
            r.raise_for_status()
            models = r.json().get("data", [])
        _blog("harness models fetch ok url=%s count=%d dur=%.2fs",
              base, len(models), time.monotonic() - started)
        return models
    except Exception as e:
        _blog("harness models fetch FAILED url=%s dur=%.2fs error=%s: %s",
              base, time.monotonic() - started, type(e).__name__, e)
        return []


def _allow_local_models() -> bool:
    # oz, dec 19 2026: local ollama models are off for builder turns
    # "for now" — too weak/slow for the builder prompt, they ate the
    # first 3 candidate slots and minutes per turn. cloud models
    # only until he says otherwise; BUILDER_ALLOW_LOCAL_MODELS=1
    # re-enables without a code change.
    import os
    return os.environ.get("BUILDER_ALLOW_LOCAL_MODELS", "") == "1"


def _is_local_model(m: dict) -> bool:
    return (m.get("owned_by") == "local-ollama"
            or m.get("protocol") == "ollama")


def pick_free_models(url: str | None = None) -> list[str]:
    """negotiate /v1/models, return $0 in + $0 out model ids in harness order."""
    global _model_cache
    now = time.time()
    if _model_cache["models"] and now - _model_cache["at"] < MODEL_CACHE_S:
        return list(_model_cache["models"])
    out = []
    for m in _fetch_models(url):
        if _is_local_model(m) and not _allow_local_models():
            continue
        pricing = m.get("pricing") or {}
        inp = pricing.get("input_per_1m_usd")
        outp = pricing.get("output_per_1m_usd")
        if inp == 0 and outp == 0:
            mid = str(m.get("id", "")).lstrip("~")
            if mid and mid not in out:
                out.append(mid)
    _model_cache = {"at": now, "models": list(out)}
    return out


def pick_models_by_cost(url: str | None = None) -> list[str]:
    """all models, cheapest first: $0 models in harness order, then
    paid models sorted by input+output cost per 1m tokens. models
    with no advertised pricing sort last."""
    free = pick_free_models(url)
    paid = []
    for m in _fetch_models(url):
        if _is_local_model(m) and not _allow_local_models():
            continue
        pricing = m.get("pricing") or {}
        inp = pricing.get("input_per_1m_usd")
        outp = pricing.get("output_per_1m_usd")
        if inp is None or outp is None or (inp == 0 and outp == 0):
            continue
        mid = str(m.get("id", "")).lstrip("~")
        if mid and mid not in free and mid not in [p[1] for p in paid]:
            paid.append((inp + outp, mid))
    paid.sort()
    return free + [mid for _, mid in paid]


def harness_chat_message(model: str, messages: list[dict], url: str | None = None,
                         tools: list[dict] | None = None) -> tuple[str, list[dict]]:
    """one chat completion; returns (assistant text, tool_calls). the
    calls are the raw openai-style call dicts, [] when the model made
    none or no tools were sent. raises on failure, including a 400
    when the harness will not accept a tools param."""
    base = (url or harness_url()).rstrip("/")
    body = {
        "model": model,
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": 600,
    }
    if tools:
        body["tools"] = tools
    started = time.monotonic()
    try:
        with _httpx().Client(timeout=HARNESS_TIMEOUT_S, trust_env=False) as client:
            r = client.post(f"{base}/v1/chat/completions", json=body, headers=harness_headers())
            r.raise_for_status()
            data = r.json()
    except Exception as e:
        _blog("harness chat FAILED model=%s tools=%s dur=%.2fs error=%s: %s",
              model, bool(tools), time.monotonic() - started,
              type(e).__name__, e)
        raise
    choices = data.get("choices") or []
    if not choices:
        _blog("harness chat no-choices model=%s tools=%s dur=%.2fs",
              model, bool(tools), time.monotonic() - started)
        raise ValueError("harness returned no choices")
    message = choices[0].get("message", {}) or {}
    content = message.get("content", "") or ""
    calls = message.get("tool_calls") or []
    _blog("harness chat ok model=%s tools=%s dur=%.2fs reply_chars=%d tool_calls=%d",
          model, bool(tools), time.monotonic() - started, len(content), len(calls))
    return content, calls


def harness_chat(model: str, messages: list[dict], url: str | None = None,
                 tools: list[dict] | None = None) -> str:
    """one chat completion; returns the assistant text. raises on failure."""
    content, _ = harness_chat_message(model, messages, url=url, tools=tools)
    return content


def extract_dsl(text: str) -> str:
    """pull the dsl out of a model reply: prefer a fenced code block, else raw lines."""
    if not text:
        return ""
    m = re.search(r"```(?:dsl|glitch)?\s*\n?(.*?)```", text, re.DOTALL | re.IGNORECASE)
    body = m.group(1) if m else text
    lines = []
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # drop any prose lines that are not dsl (no effect name at the start).
        # a closing brace is a line of its own in a sub — keep it: the old
        # filter dropped it, so every model reply defining a sub came back
        # as "sub celshade is missing its closing }" and the turn 400'd
        # (live 2026-12-06, session bld-caac034a).
        if not re.match(r"^[a-z_]+(\s|$)", line) and line != "}":
            continue
        lines.append(line)
    return "\n".join(lines) + ("\n" if lines else "")


# ---------- sessions ----------

def _load_sessions() -> dict:
    if SESSION_INDEX.exists():
        try:
            return json.loads(SESSION_INDEX.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_sessions(sessions: dict) -> None:
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SESSION_INDEX.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(sessions, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(SESSION_INDEX)


def new_session_id() -> str:
    return "bld-" + secrets.token_hex(4)


def create_session(owner_id: str, guild_id: str | None, thread_id: str | None,
                   preview_source: str = "demo", preview_ref: str | None = None) -> dict:
    with _lock:
        sessions = _load_sessions()
        sid = new_session_id()
        while sid in sessions:
            sid = new_session_id()
        session = {
            "id": sid,
            "owner_id": str(owner_id),
            "guild_id": str(guild_id) if guild_id else None,
            "thread_id": str(thread_id) if thread_id else None,
            "dsl": "",
            "history": [],
            "turns": 0,
            "status": "open",
            "preview_source": preview_source,
            "preview_ref": preview_ref,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        sessions[sid] = session
        _save_sessions(sessions)
        return dict(session)


def get_session(session_id: str) -> dict | None:
    sessions = _load_sessions()
    s = sessions.get(session_id)
    return dict(s) if s else None


def find_session_by_thread(thread_id: str) -> dict | None:
    sessions = _load_sessions()
    for s in sessions.values():
        if s.get("thread_id") == str(thread_id) and s.get("status") == "open":
            return dict(s)
    return None


def _update_session(session: dict) -> None:
    with _lock:
        sessions = _load_sessions()
        sessions[session["id"]] = session
        _save_sessions(sessions)


def close_session(session_id: str, owner_id: str) -> dict | None:
    s = get_session(session_id)
    if s is None or str(s["owner_id"]) != str(owner_id):
        return None
    s["status"] = "closed"
    s["updated_at"] = now_iso()
    _update_session(s)
    return s


def reset_session(session_id: str, owner_id: str) -> dict | None:
    s = get_session(session_id)
    if s is None or str(s["owner_id"]) != str(owner_id):
        return None
    s["dsl"] = ""
    s["history"] = []
    s["turns"] = 0
    s["updated_at"] = now_iso()
    _update_session(s)
    return s


def session_preview_path(session_id: str) -> Path:
    return SESSION_DIR / "previews" / f"{session_id}.png"


def session_image_path(session_id: str) -> Path:
    return SESSION_IMAGES / f"{session_id}.png"


def session_age_ok(session: dict) -> bool:
    try:
        created = datetime.fromisoformat(session["created_at"])
        return (datetime.now(timezone.utc) - created).total_seconds() < SESSION_TTL_S
    except Exception:
        return True


# ---------- turns ----------

def build_turn_messages(session: dict, user_message: str, registry_text: str) -> list[dict]:
    """system prompt + history + current dsl + the new request. the model
    edits the current dsl; it never starts from scratch unless the dsl is empty."""
    current = session.get("dsl") or ""
    history_lines = []
    for h in session.get("history", [])[-6:]:
        who = "user" if h.get("role") == "user" else "assistant (previous dsl)"
        history_lines.append(f"{who}: {h.get('text', '')}")
    user_text = (
        f"Current DSL:\n{current if current.strip() else '(empty — start from scratch)'}\n\n"
        + (f"Earlier in this build:\n" + "\n".join(history_lines) + "\n\n" if history_lines else "")
        + f"User request: {user_message}\n\n"
        "Edit the current DSL to match the request. Keep the parts the user liked and "
        "change only what they ask about, unless they ask for a fresh start."
    )
    return [
        {"role": "system", "content": registry_text},
        {"role": "user", "content": user_text},
    ]


class _ToolsRejected(Exception):
    """the harness refused the tools param — fall back to plain calls."""


def _tool_loop(model: str, messages: list[dict], validate, tools_used: list) -> tuple[str, bool]:
    """up to MAX_TOOL_ROUNDS tool rounds, then the model's dsl reply.
    returns (reply text, tools still ok). raises _ToolsRejected when
    the harness refuses the tools param outright (400)."""
    msgs = list(messages)
    for _ in range(MAX_TOOL_ROUNDS):
        try:
            content, calls = harness_chat_message(model, msgs, tools=BUILDER_TOOLS)
        except _httpx().HTTPStatusError as e:
            if e.response is not None and e.response.status_code == 400:
                raise _ToolsRejected(str(e)) from e
            raise
        if not calls:
            return content, True
        msgs.append({"role": "assistant", "content": content or "", "tool_calls": calls})
        for call in calls:
            fn = (call or {}).get("function", {}) or {}
            call_id = call.get("id", "")
            try:
                args = json.loads(fn.get("arguments", "") or "{}")
            except Exception:
                args = None
            if args is None:
                result = f"tool {fn.get('name', '?')}: arguments were not valid JSON."
            else:
                result = execute_tool(fn.get("name", ""), args, validate)
            _blog("tool call model=%s tool=%s result_chars=%d",
                  model, fn.get("name", "?"), len(result))
            tools_used.append(fn.get("name", ""))
            msgs.append({"role": "tool", "tool_call_id": call_id, "content": result})
    # rounds exhausted with no plain reply yet: one final plain call so
    # the attempt still ends in dsl, not in a dangling tool call.
    return harness_chat(model, msgs), True


def _model_dsl_reply(model: str, messages: list[dict], validate,
                     tools_ok: bool = True) -> tuple[str, list, bool]:
    """one model attempt: a short tool loop, then the reply text.
    returns (reply, tools_used, tools_ok). a model that never calls a
    tool costs exactly one call, same as before. when the harness
    rejects the tools param, tools_ok comes back False and the attempt
    falls back to a plain call — the caller keeps that flag, so a
    harness without tool support is probed once per turn, not once
    per model."""
    tools_used: list = []
    if tools_ok:
        tool_msgs = [dict(messages[0], content=messages[0]["content"] + TOOLS_HINT)] + list(messages[1:])
        try:
            reply, _ = _tool_loop(model, tool_msgs, validate, tools_used)
            return reply, tools_used, True
        except _ToolsRejected:
            tools_ok = False
    return harness_chat(model, messages), tools_used, tools_ok


def run_turn(session: dict, user_message: str, validate, registry_text: str | None = None,
             models: list[str] | None = None) -> tuple[dict, str, list]:
    """run one builder turn. validate is compile_dsl-style: validate(dsl, seed)
    -> (pipeline, layers) or raises ValueError. returns (updated session,
    model used, tools_used). raises ValueError if no model produced a valid dsl."""
    if session.get("status") != "open":
        raise ValueError("this builder session is closed")
    if session.get("turns", 0) >= MAX_TURNS:
        raise ValueError(f"turn limit reached ({MAX_TURNS} turns) — start a new build with /preset build")
    if not session_age_ok(session):
        raise ValueError("this builder session expired (24h) — start a new build with /preset build")
    message = (user_message or "").strip()
    if not message:
        raise ValueError("empty message — tell me what you want the preset to do")
    if len(message) > MAX_MESSAGE_CHARS:
        raise ValueError(f"message too long (max {MAX_MESSAGE_CHARS} chars)")

    reg_text = registry_text or registry_prompt_text()
    if models is None:
        free = pick_free_models()
        by_cost = pick_models_by_cost()
        paid = [m for m in by_cost if m not in free][:2]
        models = list(free)[:3] + paid
    # try at most a handful of models per turn. the $0 list is long,
    # and hammering all of them on every failed turn burns the free
    # tier and trips the harness's provider cooldown (seen live
    # 2026-12-05: every provider in cooldown after repeated test
    # calls). the first few $0 models are the ones that work; the
    # cheapest paid models are a last resort, not a queue.
    models = list(models)[:5]
    turn_started = time.monotonic()
    _blog("turn start session=%s turn=%d msg_chars=%d candidates=%s",
          session.get("id"), session.get("turns", 0) + 1, len(message),
          ",".join(models) or "(none)")
    if not models:
        _blog("turn end session=%s outcome=no-models dur=%.2fs",
              session.get("id"), time.monotonic() - turn_started)
        raise ValueError("no model is available from the harness right now — try again in a bit")

    messages = build_turn_messages(session, message, reg_text)
    last_error = ""
    tools_ok = True
    for attempt, model in enumerate(models, 1):
        attempt_started = time.monotonic()
        _blog("attempt start session=%s attempt=%d/%d model=%s tools_ok=%s",
              session.get("id"), attempt, len(models), model, tools_ok)
        try:
            reply, tools_used, tools_ok = _model_dsl_reply(model, messages, validate, tools_ok)
        except Exception as e:
            last_error = f"{model}: {e}"
            _blog("attempt end session=%s attempt=%d model=%s outcome=call-failed "
                  "dur=%.2fs error=%s: %s",
                  session.get("id"), attempt, model,
                  time.monotonic() - attempt_started, type(e).__name__, e)
            continue  # model down / 502 — fall through to the next $0 model
        dsl_text = extract_dsl(reply)
        if not dsl_text.strip():
            last_error = f"{model}: no dsl in reply"
            _blog("attempt end session=%s attempt=%d model=%s outcome=no-dsl "
                  "dur=%.2fs reply_chars=%d",
                  session.get("id"), attempt, model,
                  time.monotonic() - attempt_started, len(reply))
            continue
        try:
            validate(dsl_text, 343)
            _blog("validation ok session=%s model=%s dsl_lines=%d",
                  session.get("id"), model, len(dsl_text.splitlines()))
        except ValueError as e:
            # one repair attempt with the same model, showing it the error
            last_error = f"{model}: invalid dsl: {e}"
            _blog("validation FAILED session=%s model=%s error=%s — repair attempt",
                  session.get("id"), model, e)
            repair_started = time.monotonic()
            try:
                repair = messages + [
                    {"role": "assistant", "content": reply},
                    {"role": "user", "content": (
                        f"That DSL was rejected: {e}. Fix it using only the effects, "
                        "parameters and blends in the registry, and reply with ONLY the "
                        "full corrected DSL in one code block."
                    )},
                ]
                reply2 = harness_chat(model, repair)
                dsl_text = extract_dsl(reply2)
                validate(dsl_text, 343)
                _blog("repair ok session=%s model=%s dur=%.2fs dsl_lines=%d",
                      session.get("id"), model,
                      time.monotonic() - repair_started,
                      len(dsl_text.splitlines()))
            except Exception as e2:
                last_error = f"{model}: repair failed: {e2}"
                _blog("attempt end session=%s attempt=%d model=%s "
                      "outcome=repair-failed dur=%.2fs error=%s: %s",
                      session.get("id"), attempt, model,
                      time.monotonic() - attempt_started,
                      type(e2).__name__, e2)
                continue
        # valid dsl — record the turn and keep it
        session["dsl"] = dsl_text
        session["history"] = (session.get("history") or []) + [
            {"role": "user", "text": message},
            {"role": "assistant", "text": dsl_text},
        ][-12:]
        session["turns"] = session.get("turns", 0) + 1
        session["updated_at"] = now_iso()
        _update_session(session)
        _blog("turn end session=%s outcome=ok model=%s attempts=%d "
              "tools_used=%s dur=%.2fs",
              session.get("id"), model, attempt,
              ",".join(tools_used) or "(none)",
              time.monotonic() - turn_started)
        return session, model, tools_used
    _blog("turn end session=%s outcome=all-models-failed attempts=%d "
          "dur=%.2fs last_error=%s",
          session.get("id"), len(models),
          time.monotonic() - turn_started, last_error)
    raise ValueError(f"no model produced a valid dsl — last error: {last_error}")
