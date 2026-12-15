"""verify the gigglebitch preset builder against a running api.

self-contained: starts its own api server on port 8001 with
HARNESS_URL pointing at a stub harness (in-process), so no real
harness or discord is needed. the stub returns two $0 models —
stub-bad:free first (always invalid dsl, to prove fallback) and
stub-good:free (valid dsl, edits instead of re-rolling) — plus a
paid model that must never be picked.

checks (test user 111111, guild 333333 — presets cleaned up):
  - the builder prompt teaches the new syntax (sub, paren form,
    layer-optional, ? optional) and never the removed `block`
  - the model tools work in-process (dsl_help, validate_dsl,
    get_preset, list_presets) and a bad call is a result, not a raise
  - GET /builder/primitives covers all 29 engine effects + 20 blends,
    every parameter name matches the engine signature
  - GET /builder/models returns the $0 models in harness order, no paid ones
  - create session (demo preview), turn 1 -> valid 2-layer dsl + 1200px preview png
  - turn 2 edits the previous dsl (old lines kept, new layer added)
  - a turn that first returns invalid dsl is repaired, and the bad
    model falls through to the good one (model reported is stub-good)
  - a turn where the stub replies with a dsl_help tool call first
    completes with valid dsl and reports tools_used == ["dsl_help"];
    a plain turn after it reports tools_used == []
  - save -> preset exists in the user's layer; reset -> dsl empty;
    close -> further turns 400; wrong owner -> 403
  - image_id preview source: personal entry resolves (session remembers
    it, turns preview on it), unknown id -> 404, both image+image_id
    -> 400, neither -> demo tower; an iteration (tower/vhs_ghost) works
    as a source; a server-shared entry resolves for another user; a
    turn after the source entry is deleted fails cleanly (400, names
    the entry) and keeps the old dsl + turn count
  - bot command tree has /preset build, with an image_id param
  - the bot file compiles and the preset group lists build/save/list/delete/share

usage:  .venv/bin/python test_builder.py
exit 0 on all pass, 1 on any failure.
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
from PIL import Image

HERE = Path(__file__).resolve().parent
PORT = 8001
BASE = f"http://127.0.0.1:{PORT}"
STUB_PORT = 18099
STUB_URL = f"http://127.0.0.1:{STUB_PORT}"
USER = "111111"
GUILD = "333333"
TOKEN = "builder-test-token"

failures = []


def check(name, ok, detail=""):
    print(f"{'pass' if ok else 'FAIL'}  {name}  {detail}")
    if not ok:
        failures.append(name)


def png_ok(data: bytes) -> str:
    if not data.startswith(b"\x89PNG"):
        return "not a png"
    img = Image.open(io.BytesIO(data))
    img.load()
    return f"{img.format} {img.width}x{img.height}"


# ---------- stub harness ----------

class StubHarness(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/v1/models":
            self._json({"data": [
                {"id": "~stub-bad:free",
                 "pricing": {"input_per_1m_usd": 0.0, "output_per_1m_usd": 0.0}},
                {"id": "stub-good:free",
                 "pricing": {"input_per_1m_usd": 0.0, "output_per_1m_usd": 0.0}},
                {"id": "stub-paid",
                 "pricing": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
            ]})
        elif self.path == "/health":
            self._json({"status": "ok"})
        else:
            self._json({"detail": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        model = body.get("model", "")
        messages = body.get("messages", [])
        user_text = "\n".join(m.get("content", "") for m in messages if m.get("role") == "user")
        if model == "stub-bad:free":
            content = "```\nlayer frobnicate x 1 fade normal\n```"
        elif (model == "stub-good:free" and "User request: tool-time" in user_text
                and not any(m.get("role") == "tool" for m in messages)):
            # the model calls dsl_help once, then answers with dsl on
            # the next call (when the tool result is in the messages)
            self._json({"choices": [{"message": {"role": "assistant", "content": "",
                        "tool_calls": [{"id": "call_1", "type": "function",
                                        "function": {"name": "dsl_help",
                                                     "arguments": '{"topic": "scanline"}'}}]}}],
                        "model": model, "usage": {"total_tokens": 10}})
            return
        elif "sub-time" in user_text:
            # the dec 6 turn-400 reply, verbatim: a sub with its closing
            # brace on its own line — the old extract_dsl dropped it
            content = ('```\nsub celshade(edge: 0.3) {\nlayer edges mode sobel threshold $edge\n'
                       'layer invert\nlayer blur mode gaussian radius 8\n}\ncelshade blend soft_light 60%\n```')
        elif "was rejected" in user_text:
            content = '```\nlayer channel_shift amount 0.02 fade screen 0.8\nlayer scanline bands 10 fade normal\n```'
        elif "Current DSL:\n(empty" in user_text or "(empty" in user_text:
            content = '```\nlayer channel_shift amount 0.02 fade screen 0.8\nlayer scanline bands 10 fade normal\n```'
        else:
            # edit turn: keep the current dsl, append one layer
            m = re.search(r"Current DSL:\n(.*?)\n\n", user_text, re.DOTALL)
            current = m.group(1).strip() if m else ""
            lines = [l for l in current.splitlines() if l.strip()]
            if not any("jpeg_corrupt" in l for l in lines):
                lines.append('layer jpeg_corrupt hits 6 fade overlay 0.5')
            content = "```\n" + "\n".join(lines) + "\n```"
        self._json({"choices": [{"message": {"role": "assistant", "content": content}}],
                    "model": model, "usage": {"total_tokens": 10}})


def main():
    # registry cross-check against the engine, in-process
    sys.path.insert(0, str(HERE))
    import inspect
    import tempfile
    # isolated data dir for this run: sqlite + blobs + builder files
    # all live under it, and it is removed afterwards — nothing from
    # this test ever touches the project's data-local dir.
    data_dir = Path(tempfile.mkdtemp(prefix="giggle-builder-test-"))
    from gigglebitch import EFFECTS, BLENDS, DETECTORS
    from gigglebitch.filters.ascii import PALETTES
    from builder import load_registry
    reg = load_registry()
    check("registry: 29 effects", len(reg["effects"]) == 29, f"got {len(reg['effects'])}")
    check("registry: effects match engine",
          {e["name"] for e in reg["effects"]} == set(EFFECTS),
          f"missing {set(EFFECTS) - {e['name'] for e in reg['effects']}}")
    bad_params = []
    for e in reg["effects"]:
        sig = inspect.signature(EFFECTS[e["name"]].__init__)
        real = {p for p in sig.parameters if p != "self"}
        for p in e["params"]:
            if p["name"] not in real:
                bad_params.append(f"{e['name']}.{p['name']}")
    check("registry: params match engine signatures", not bad_params, str(bad_params))
    from gigglebitch.dsl import PERCENT_PARAMS
    reg_percent = {(e["name"], p["name"]) for e in reg["effects"]
                   for p in e["params"] if p.get("percent")}
    dsl_percent = {(fx, p) for fx, ps in PERCENT_PARAMS.items() for p in ps}
    check("registry: % markers match the generated percent table",
          reg_percent == dsl_percent,
          f"registry-only {reg_percent - dsl_percent} parser-only {dsl_percent - reg_percent}")
    from gigglebitch.dsl import PARAM_RANGES
    import re as _re

    def _reg_range(s):
        m = _re.match(r"^(-?[\d.]+) to (-?[\d.]+)$", s)
        if m:
            return (float(m.group(1)), float(m.group(2)))
        m = _re.match(r"^(-?[\d.]+) and up", s)
        if m:
            return (float(m.group(1)), None)
        return None

    reg_ranges = {(e["name"], p["name"]): _reg_range(p["range"])
                  for e in reg["effects"] for p in e["params"] if p.get("range")}
    dsl_ranges = {(fx, pn): (float(lo), float(hi) if hi is not None else None)
                  for fx, ps in PARAM_RANGES.items()
                  for pn, (lo, hi) in ps.items()}
    check("registry: ranges match the generated range table",
          reg_ranges == dsl_ranges,
          f"mismatch {[k for k in set(reg_ranges) | set(dsl_ranges) if reg_ranges.get(k) != dsl_ranges.get(k)]}")
    check("registry: % ranges match the parser's percent table",
          all(PERCENT_PARAMS[fx][pn] == PARAM_RANGES[fx][pn]
              for fx, pn in reg_percent),
          "a % param's range differs between the two generated tables")
    by_effect = {e["name"]: {p["name"]: p for p in e["params"]} for e in reg["effects"]}
    check("registry: % markers only on float params",
          all(by_effect[fx][pn]["type"] == "float" for fx, pn in reg_percent), "")
    check("registry: dsl_syntax mentions %",
          "60% is 0.6" in reg["dsl_syntax"] and "one line = one layer" in reg["dsl_syntax"], "")
    check("registry: 20 blends match engine",
          {b["name"] for b in reg["blends"]} == set(BLENDS))
    check("registry: detectors + palettes match engine",
          set(reg["detectors"]) == set(DETECTORS) and set(reg["palettes"]) == set(PALETTES))
    # cheat-sheet guard: DSL-CHEAT-SHEET.md is generated by
    # bacchus-nauer from the declaration in gigglebitch-core
    # (spec §5/§9 step 3) and hash-stamped in its header. the
    # coverage check stays — every registry
    # effect/blend/palette/detector/keyword name must be mentioned
    # in the sheet (word-boundary match so e.g. `scan` cannot pass
    # on `scanline` alone) — and the stamp checks below pin the
    # sheet and llm-prompt.txt to the declaration the installed
    # engine package carries.
    sheet = (HERE / "DSL-CHEAT-SHEET.md").read_text(encoding="utf-8")
    sheet_names = ([e["name"] for e in reg["effects"]]
                   + [b["name"] for b in reg["blends"]]
                   + list(reg["palettes"]) + list(reg["detectors"])
                   + [k["name"] for k in reg.get("keywords", [])
                      if k["name"].isalpha()])
    sheet_missing = [n for n in sheet_names
                     if not _re.search(rf"\b{_re.escape(n)}\b", sheet)]
    check("cheat sheet: mentions every registry effect/blend/palette/detector/keyword",
          not sheet_missing, f"missing {sheet_missing}")
    # generated-artifact stamps: sheet + llm prompt carry the
    # declaration hash; it must match the declaration.json shipped
    # in the installed gigglebitch package (core main). a mismatch
    # means regenerate from the declaration (see server.py
    # dsl_cheat_sheet) or reinstall the engine.
    import hashlib as _hashlib
    _stamp_re = _re.compile(r"hash ([0-9a-f]{16})")
    _sheet_stamp = _stamp_re.search(sheet)
    _prompt_text = (HERE / "llm-prompt.txt").read_text(encoding="utf-8")
    _prompt_stamp = _stamp_re.search(_prompt_text)
    try:
        import importlib.resources as _res
        _decl = (_res.files("gigglebitch") / "declaration.json").read_bytes()
        _decl_hash = _hashlib.sha256(_decl).hexdigest()[:16]
    except Exception:
        _decl_hash = None
    check("generated artifacts: cheat sheet + llm prompt stamps match declaration",
          _decl_hash is not None
          and _sheet_stamp is not None and _sheet_stamp.group(1) == _decl_hash
          and _prompt_stamp is not None and _prompt_stamp.group(1) == _decl_hash,
          f"declaration {_decl_hash} sheet "
          f"{_sheet_stamp.group(1) if _sheet_stamp else None} prompt "
          f"{_prompt_stamp.group(1) if _prompt_stamp else None}"
          + ("" if _decl_hash else
             " (installed gigglebitch has no declaration.json — "
             "reinstall from gigglebitch-core main)"))

    # stub harness first — the tiering check below calls it
    stub = ThreadingHTTPServer(("127.0.0.1", STUB_PORT), StubHarness)
    threading.Thread(target=stub.serve_forever, daemon=True).start()

    # model tiering against the stub: $0 first in harness order, then
    # cheapest paid by input+output cost
    import builder as _b
    _b._model_cache = {"at": 0.0, "models": []}
    check("model tiering: free first, cheapest paid after",
          _b.pick_models_by_cost(STUB_URL) == ["stub-bad:free", "stub-good:free", "stub-paid"],
          str(_b.pick_models_by_cost(STUB_URL)))
    _b._model_cache = {"at": 0.0, "models": []}

    # builder prompt + tools, in-process (no harness needed)
    prompt = _b.registry_prompt_text()
    check("prompt: teaches sub, not block",
          "sub <name>" in prompt and "`block <name>" not in prompt
          and "a block is" not in prompt and "never leave one unfilled" not in prompt,
          "")
    check("prompt: paren form + layer-optional + $ args",
          "blur(mode: gaussian, radius: 8)" in prompt
          and "keyword is optional" in prompt and "threshold $edge" in prompt, "")
    check("prompt: tools defined",
          {t["function"]["name"] for t in _b.BUILDER_TOOLS}
          == {"dsl_help", "validate_dsl", "get_preset", "list_presets"}, "")

    def _stub_validate(dsl, seed):
        if "frobnicate" in dsl:
            raise ValueError("unknown effect 'frobnicate'")
        return (None, [l for l in dsl.splitlines() if l.strip()])

    check("tools: dsl_help finds an effect",
          "scanline" in _b.tool_dsl_help("scanline"), "")
    check("tools: dsl_help finds a keyword",
          "sub" in _b.tool_dsl_help("sub"), "")
    check("tools: dsl_help misses cleanly",
          "no help found" in _b.tool_dsl_help("frobnicate"), "")
    check("tools: validate_dsl verdicts",
          _b.tool_validate_dsl("layer scanline bands 10 fade normal", _stub_validate).startswith("valid:")
          and _b.tool_validate_dsl("layer frobnicate x 1", _stub_validate).startswith("invalid:"), "")
    check("tools: get_preset / list_presets",
          "channel_shift" in _b.tool_get_preset("vhs_ghost")
          and "vhs_ghost" in _b.tool_list_presets()
          and "no shipped preset" in _b.tool_get_preset("nope"), "")
    check("tools: unknown tool + bad args are results, not raises",
          "unknown tool" in _b.execute_tool("nope", {}, _stub_validate)
          and "must be an object" in _b.execute_tool("dsl_help", ["x"], _stub_validate), "")
    check("extract_dsl keeps a sub's closing brace (turn-400 regression)",
          _b.extract_dsl("```\nsub celshade(edge: 0.3) {\nlayer invert\n}\ncelshade blend soft_light 60%\n```")
          == "sub celshade(edge: 0.3) {\nlayer invert\n}\ncelshade blend soft_light 60%\n", "")

    # api server (isolated data dir — see main())
    server_env = dict(os.environ, PYTHONHASHSEED="0", HARNESS_URL=STUB_URL,
                      GIGGLE_API_TOKEN=TOKEN, GIGGLE_API_URL=BASE,
                      GIGGLE_DATA_DIR=str(data_dir))
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "server:app", "--host", "127.0.0.1",
         "--port", str(PORT)],
        cwd=HERE, env=server_env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _run()
    finally:
        # clean up the test preset while the server is still up
        try:
            with httpx.Client(base_url=BASE, timeout=30, trust_env=False) as c:
                c.delete("/presets/builder_test_preset",
                         params={"scope": "user", "user_id": USER},
                         headers={"Authorization": f"Bearer {TOKEN}"})
        except Exception:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        stub.shutdown()
        # the whole isolated data dir (sqlite + blobs + builder files) goes
        shutil.rmtree(data_dir, ignore_errors=True)

    print()
    if failures:
        print(f"{len(failures)} FAILURES: {failures}")
        raise SystemExit(1)
    print("all builder checks passed")


def _run():
    headers = {"Authorization": f"Bearer {TOKEN}"}
    for _ in range(60):
        try:
            with httpx.Client(base_url=BASE, timeout=5, trust_env=False) as c:
                if c.get("/health").status_code == 200:
                    break
        except Exception:
            pass
        time.sleep(0.5)
    with httpx.Client(base_url=BASE, timeout=300, trust_env=False) as c:
        r = c.get("/builder/models", headers=headers)
        check("models: $0 only, harness order, paid excluded",
              r.status_code == 200 and r.json().get("models") == ["stub-bad:free", "stub-good:free"],
              r.text[:200])
        r = c.get("/builder/primitives", headers=headers)
        check("primitives endpoint", r.status_code == 200 and len(r.json().get("effects", [])) == 29)

        # validate diagnostics: stable codes alongside the unchanged
        # errors string list (bacchus-nauer spec §6.6/§7.1)
        r = c.post("/dsl/validate", json={"dsl": "layer scanlien bands 12\n"})
        v = r.json()
        check("validate: diagnostics carry stable code + suggestion",
              r.status_code == 200 and v.get("valid") is False
              and v.get("diagnostics") == [{
                  "code": "unknown-prim", "line": 1, "col": 7,
                  "message": v["diagnostics"][0]["message"],
                  "suggestion": "scanline"}]
              and v["errors"][0].startswith("dsl:1:7: unknown effect"),
              r.text[:300])
        r = c.post("/dsl/validate",
                   json={"dsl": "layer voronoi_shatter cells 99\n"})
        v = r.json()
        check("validate: out-of-range diagnostic code",
              v.get("diagnostics", [{}])[0].get("code") == "out-of-range",
              r.text[:300])
        r = c.post("/dsl/validate", json={"dsl": "layer scanline bands 12\n"})
        v = r.json()
        check("validate: valid dsl has empty diagnostics",
              v.get("valid") is True and v.get("diagnostics") == []
              and v.get("errors") == [],
              r.text[:300])

        r = c.post("/builder/sessions", data={"user_id": USER, "guild_id": GUILD}, headers=headers)
        check("create session", r.status_code in (200, 201), r.text[:200])
        sid = r.json()["id"]
        check("session starts empty", r.json()["dsl"] == "" and r.json()["turns"] == 0)

        r = c.post(f"/builder/sessions/{sid}/turn",
                   json={"user_id": USER, "message": "make it a VHS ghost look"},
                   headers=headers)
        check("turn 1: valid dsl", r.status_code == 200, r.text[:300])
        dsl1 = r.json().get("dsl", "")
        check("turn 1: 2 layers, model fell through to stub-good",
              r.json().get("model") == "stub-good:free" and dsl1.count("\n") >= 2,
              f"model={r.json().get('model')} dsl={dsl1!r}")
        r = c.get(f"/builder/sessions/{sid}/preview", headers=headers)
        check("turn 1: preview png at 1200px max",
              r.status_code == 200 and r.content.startswith(b"\x89PNG")
              and max(Image.open(io.BytesIO(r.content)).size) <= 1200,
              png_ok(r.content) if r.status_code == 200 else r.text[:200])

        r = c.post(f"/builder/sessions/{sid}/turn",
                   json={"user_id": USER, "message": "add a jpeg corruption layer"},
                   headers=headers)
        dsl2 = r.json().get("dsl", "")
        check("turn 2: edits, does not re-roll",
              r.status_code == 200 and all(l in dsl2 for l in dsl1.strip().splitlines())
              and "jpeg_corrupt" in dsl2,
              f"dsl={dsl2!r}")

        r = c.post(f"/builder/sessions/{sid}/turn",
                   json={"user_id": USER, "message": "badword please"},
                   headers=headers)
        check("turn 3: invalid first reply repaired to valid dsl",
              r.status_code == 200 and "channel_shift" in r.json().get("dsl", ""),
              r.text[:300])

        # --- the model can use tools: a turn whose stub replies with a
        # dsl_help call first, then valid dsl on the next call ---
        r = c.post("/builder/sessions", data={"user_id": USER, "guild_id": GUILD}, headers=headers)
        check("create tool-test session", r.status_code in (200, 201), r.text[:200])
        tool_sid = r.json()["id"]
        r = c.post(f"/builder/sessions/{tool_sid}/turn",
                   json={"user_id": USER, "message": "tool-time: make it a VHS ghost look"},
                   headers=headers)
        check("tools: turn with a dsl_help call completes with valid dsl",
              r.status_code == 200 and r.json().get("model") == "stub-good:free"
              and "channel_shift" in r.json().get("dsl", "")
              and r.json().get("tools_used") == ["dsl_help"],
              r.text[:300])
        r = c.post(f"/builder/sessions/{tool_sid}/turn",
                   json={"user_id": USER, "message": "add a jpeg corruption layer"},
                   headers=headers)
        check("tools: plain turn (no tool calls) reports no tools used",
              r.status_code == 200 and r.json().get("tools_used") == []
              and "jpeg_corrupt" in r.json().get("dsl", ""),
              r.text[:300])
        r = c.post(f"/builder/sessions/{tool_sid}/turn",
                   json={"user_id": USER, "message": "sub-time: add a cel-shading group to this preset"},
                   headers=headers)
        check("turn with a sub in the model reply keeps the closing brace",
              r.status_code == 200 and "sub celshade" in r.json().get("dsl", "")
              and "\n}\n" in r.json().get("dsl", ""),
              r.text[:300])
        c.post(f"/builder/sessions/{tool_sid}/close", json={"user_id": USER}, headers=headers)

        r = c.post(f"/builder/sessions/{sid}/turn",
                   json={"user_id": "999999", "message": "hi"}, headers=headers)
        check("turn by non-owner -> 403", r.status_code == 403, r.text[:200])

        r = c.post(f"/builder/sessions/{sid}/save",
                   json={"user_id": USER, "name": "builder_test_preset"}, headers=headers)
        check("save session as user preset", r.status_code in (200, 201), r.text[:200])
        r = c.get("/presets", params={"user_id": USER, "include": "user"}, headers=headers)
        check("saved preset resolvable",
              any(p["name"] == "builder_test_preset" for p in r.json().get("presets", [])))

        # a dsl that compiles but cannot render (malformed number kept as
        # a string by the parser) must be rejected, not saved
        r = c.post("/presets", json={"name": "builder_bad_value", "dsl": 'layer ghost_ascii dim 0.4. fade normal',
                                     "scope": "user", "user_id": USER}, headers=headers)
        check("malformed param value rejected (dim=0.4.)",
              r.status_code == 400, r.text[:200])

        # --- image_id as the preview source ---
        # a small solid-red png, distinct from the demo tower
        buf = io.BytesIO()
        Image.new("RGB", (400, 300), (200, 30, 30)).save(buf, format="PNG")
        red_png = buf.getvalue()
        r = c.post("/library", data={"user_id": USER, "id": "bldtest-tower"},
                   files={"image": ("tower.png", red_png, "image/png")}, headers=headers)
        check("library add for image_id tests", r.status_code in (200, 201), r.text[:200])

        r = c.post("/builder/sessions", data={"user_id": USER, "guild_id": GUILD,
                                              "image_id": "bldtest-tower"}, headers=headers)
        check("create session with image_id (personal entry)",
              r.status_code in (200, 201) and r.json().get("preview_source") == "library"
              and r.json().get("preview_ref") == "bldtest-tower", r.text[:300])
        sid2 = r.json()["id"]
        r = c.post(f"/builder/sessions/{sid2}/turn",
                   json={"user_id": USER, "message": "make it a VHS ghost look"}, headers=headers)
        check("turn on image_id session: valid dsl + preview",
              r.status_code == 200 and r.json().get("dsl", "").strip() != "", r.text[:300])
        r = c.get(f"/builder/sessions/{sid2}", headers=headers)
        check("session still remembers image_id preview source",
              r.json().get("preview_source") == "library"
              and r.json().get("preview_ref") == "bldtest-tower", r.text[:200])
        r = c.get(f"/builder/sessions/{sid2}/preview", headers=headers)
        check("preview renders from the library image",
              r.status_code == 200 and r.content.startswith(b"\x89PNG"), r.text[:200])

        r = c.post("/builder/sessions", data={"user_id": USER, "guild_id": GUILD,
                                              "image_id": "no-such-entry"}, headers=headers)
        check("unknown image_id -> 404, no session", r.status_code == 404, r.text[:200])

        r = c.post("/builder/sessions", data={"user_id": USER, "guild_id": GUILD,
                                              "image_id": "bldtest-tower"},
                   files={"image": ("tower.png", red_png, "image/png")}, headers=headers)
        check("both image and image_id -> 400", r.status_code == 400, r.text[:200])

        r = c.post("/builder/sessions", data={"user_id": USER, "guild_id": GUILD}, headers=headers)
        check("neither image nor image_id -> demo tower",
              r.status_code in (200, 201) and r.json().get("preview_source") == "demo", r.text[:200])
        demo_sid = r.json()["id"]

        # an iteration is a valid preview source too: reglitch the base
        # with save=true, then build on the stored iteration
        r = c.post("/render", data={"user_id": USER, "guild_id": GUILD,
                                    "image_id": "bldtest-tower", "preset": "vhs_ghost",
                                    "save": "true"}, headers=headers)
        iter_id = r.headers.get("X-Giggle-Entry-Id", "")
        check("iteration stored as bldtest-tower/vhs_ghost",
              r.status_code == 200 and iter_id == "bldtest-tower/vhs_ghost",
              f"status={r.status_code} entry={iter_id!r} {r.text[:200]}")
        r = c.post("/builder/sessions", data={"user_id": USER, "guild_id": GUILD,
                                              "image_id": "bldtest-tower/vhs_ghost"}, headers=headers)
        check("iteration as preview source",
              r.status_code in (200, 201) and r.json().get("preview_ref") == "bldtest-tower/vhs_ghost",
              r.text[:200])

        # a server-shared entry resolves for another user (no personal copy)
        r = c.post("/library/bldtest-tower/share",
                   json={"user_id": USER, "guild_id": GUILD}, headers=headers)
        check("share bldtest-tower to server library", r.status_code == 200, r.text[:200])
        r = c.post("/builder/sessions", data={"user_id": "222222", "guild_id": GUILD,
                                              "image_id": "bldtest-tower"}, headers=headers)
        check("server entry resolves for another user",
              r.status_code in (200, 201) and r.json().get("preview_source") == "library",
              r.text[:200])

        # deleting the preview source mid-session: the next turn must fail
        # cleanly, naming the entry, and keep the old dsl + turn count.
        # (a separate, never-shared entry: bldtest-tower still has a
        # server copy at this point, so deleting its personal copy
        # would resolve via the server library instead of failing.)
        r = c.post("/library", data={"user_id": USER, "id": "bldtest-gone"},
                   files={"image": ("gone.png", red_png, "image/png")}, headers=headers)
        check("library add for doomed session", r.status_code in (200, 201), r.text[:200])
        r = c.post("/builder/sessions", data={"user_id": USER, "guild_id": GUILD,
                                              "image_id": "bldtest-gone"}, headers=headers)
        sid3 = r.json()["id"]
        r = c.post(f"/builder/sessions/{sid3}/turn",
                   json={"user_id": USER, "message": "make it a VHS ghost look"}, headers=headers)
        check("turn 1 on doomed session works", r.status_code == 200, r.text[:200])
        dsl_before = r.json().get("dsl", "")
        r = c.delete("/library/bldtest-gone", params={"scope": "user", "owner_id": USER},
                     headers=headers)
        check("delete the preview source entry", r.status_code == 200, r.text[:200])
        r = c.post(f"/builder/sessions/{sid3}/turn",
                   json={"user_id": USER, "message": "add more scanlines"}, headers=headers)
        check("turn after source deleted -> 400 naming the entry",
              r.status_code == 400 and "bldtest-gone" in r.text
              and "no longer exists" in r.text, r.text[:300])
        r = c.get(f"/builder/sessions/{sid3}", headers=headers)
        check("deleted-source turn kept old dsl + turn count",
              r.json().get("dsl") == dsl_before and r.json().get("turns") == 1,
              f"dsl={r.json().get('dsl')!r} turns={r.json().get('turns')}")
        # clean up the test library entries (base + server copy + iteration)
        c.delete("/library/bldtest-tower", params={"scope": "user", "owner_id": USER},
                 headers=headers)
        c.post("/library/bldtest-tower/unshare",
               json={"user_id": USER, "guild_id": GUILD}, headers=headers)
        c.delete("/library/bldtest-tower/vhs_ghost",
                 params={"scope": "user", "owner_id": USER}, headers=headers)
        c.post(f"/builder/sessions/{sid2}/close", json={"user_id": USER}, headers=headers)
        c.post(f"/builder/sessions/{demo_sid}/close", json={"user_id": USER}, headers=headers)
        c.post(f"/builder/sessions/{sid3}/close", json={"user_id": USER}, headers=headers)

        r = c.post(f"/builder/sessions/{sid}/reset", json={"user_id": USER}, headers=headers)
        check("reset clears dsl + turns",
              r.status_code == 200 and r.json().get("dsl") == "" and r.json().get("turns") == 0,
              r.text[:200])

        r = c.post(f"/builder/sessions/{sid}/close", json={"user_id": USER}, headers=headers)
        check("close session", r.status_code == 200 and r.json().get("status") == "closed")
        r = c.post(f"/builder/sessions/{sid}/turn",
                   json={"user_id": USER, "message": "more"}, headers=headers)
        check("turn after close -> 400", r.status_code == 400, r.text[:200])


if __name__ == "__main__":
    main()
