"""Processed files carry what it takes to restore the slicer export
(PP_FORMAT_VERSION 15): every preflight run, through the server path, must
come back byte for byte as the uploaded text, and a processed file can be
uploaded again and planned like an original."""
import importlib.util
import os
import time

import pytest

from .test_mock_mode import FIXTURES, _load_main  # noqa: F401

SAMPLE = FIXTURES / "sample_4color.gcode"
SLOTS = [
    {"ace": 0, "slot": 0, "material": "PLA", "color": "#ffffff"},
    {"ace": 0, "slot": 1, "material": "PLA", "color": "#000000"},
    {"ace": 0, "slot": 2, "material": "PLA", "color": "#ff0000"},
    {"ace": 0, "slot": 3, "material": "PLA", "color": "#0000ff"},
    {"ace": 1, "slot": 0, "material": "PLA", "color": "#00ff00"},
    {"ace": 1, "slot": 1, "material": "PLA", "color": "#ffff00"},
]
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
PP = os.path.join(ROOT, "multiace", "tools", "post_process_virtual_toolheads.py")

MULTI = {"mode": "multi"}
HEAD = {"mode": "head", "ace_head": 0, "ace_heads": [0, 1],
        "head_ace": {0: 0, 1: 1},
        "feeders": [{"head": 2, "material": "PLA", "color": "#ff0000"},
                    {"head": 3, "material": "PLA", "color": "#0000ff"}],
        "connected_aces": [0, 1]}
HEAD_BG = dict(HEAD, bg_heads=[0, 1], bg_available=True)
MULTI_COPIES = {"mode": "multi", "max_copies": 2, "ace_head": 3,
                "ace_heads": [0, 1, 2, 3],
                "head_ace": {0: 0, 1: 1, 2: 2, 3: 3}}


def _pp():
    spec = importlib.util.spec_from_file_location("pp_restore_rt", PP)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def pf(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    main = _load_main(monkeypatch, tmp_path, mock=False)
    monkeypatch.setattr(main, "_PREFLIGHT_DIR", tmp_path / "pf")
    box = {"ctx": MULTI}

    async def live():
        return [dict(s) for s in SLOTS]

    async def head():
        return dict(box["ctx"])

    async def state():
        return {}

    monkeypatch.setattr(main, "_live_slots_async", live)
    monkeypatch.setattr(main, "_head_mode_context", head)
    monkeypatch.setattr(main, "_query_state_gated", state)
    with TestClient(main.app) as c:
        yield main, c, box


def _upload(c, data, name="sample.gcode"):
    r = c.post("/api/preflight",
               files={"file": (name, data, "application/octet-stream")})
    assert r.status_code == 200, r.text
    return r.json()


def _print(c, rep, **body):
    req = {"token": rep["token"], "deliver": "return"}
    req.update(body)
    r = c.post("/api/preflight/print", json=req)
    assert r.status_code == 200, r.text
    job = r.json()["job_id"]
    for _ in range(600):
        st = c.get("/api/preflight/print/status",
                   params={"job_id": job}).json()
        if st["done"]:
            break
        time.sleep(0.05)
    assert not st.get("error"), st
    return c.get("/api/preflight/result", params={"job_id": job}).text


def _restore(tmp_path, text):
    pp = _pp()
    src = tmp_path / "processed.gcode"
    out = tmp_path / "restored.gcode"
    src.write_text(text, encoding="utf-8")
    ok, why = pp.restore_original_to_file(str(src), str(out))
    assert ok, why
    return out.read_text(encoding="utf-8")


ORIGINAL = SAMPLE.read_text(encoding="utf-8")


def _dense():
    """The sample with its multi-colour layers repeated, so the rewrite sees
    many more tool changes, and a last line without a newline."""
    lines = ORIGINAL.splitlines(True)
    a = next(i for i, l in enumerate(lines)
             if l.startswith("; Change Tool0 -> Tool3"))
    b = next(i for i, l in enumerate(lines)
             if l.startswith("; truncated to the first"))
    text = "".join(lines[:a] + lines[a:b] * 6 + lines[b:])
    return text.rstrip("\n")


DENSE = _dense()

CASES = [
    ("multi-slicer", MULTI, {"mode": "slicer"}),
    ("multi-optimize", MULTI, {"mode": "optimize"}),
    ("multi-layer", MULTI, {"mode": "layer"}),
    ("multi-prefs-eject", MULTI, {"mode": "slicer", "bed_mesh": True,
                                  "camera": True, "eject": ["all"]}),
    ("multi-unload", MULTI, {"mode": "slicer", "eject": ["unload"]}),
    ("head-loadout", HEAD, {"mode": "head", "head_plan": "loadout"}),
    ("head-optimize", HEAD, {"mode": "head", "head_plan": "optimize"}),
    ("head-color", HEAD, {"mode": "head", "head_plan": "color"}),
    ("head-bg", HEAD_BG, {"mode": "head", "head_plan": "optimize"}),
    ("multi-copies", MULTI_COPIES, {"mode": "head", "head_plan": "loadout"}),
]


@pytest.mark.parametrize("name,ctx,body", CASES, ids=[c[0] for c in CASES])
def test_every_plan_restores_the_export(pf, tmp_path, name, ctx, body):
    main, c, box = pf
    box["ctx"] = ctx
    rep = _upload(c, SAMPLE.read_bytes())
    out = _print(c, rep, **body)
    assert "; multiACE processed: format=%d" % _pp().PP_FORMAT_VERSION in out
    assert "; multiACE original: sha1=" in out
    assert _restore(tmp_path, out) == ORIGINAL


DENSE_CASES = [c for c in CASES if c[0] in (
    "multi-slicer", "multi-prefs-eject", "head-optimize", "head-bg",
    "multi-copies")]


@pytest.mark.parametrize("name,ctx,body", DENSE_CASES,
                         ids=["dense-" + c[0] for c in DENSE_CASES])
def test_many_tool_changes_restore(pf, tmp_path, name, ctx, body):
    main, c, box = pf
    box["ctx"] = ctx
    rep = _upload(c, DENSE.encode("utf-8"))
    out = _print(c, rep, **body)
    assert out.count(" ;MA~ ") + out.count(" ;MA+") > 5
    assert not out.rstrip("\n").splitlines()[-2].startswith(" ;MA~")
    assert _restore(tmp_path, out) == DENSE


def test_a_processed_upload_is_planned_again(pf, tmp_path):
    main, c, box = pf
    first = _print(c, _upload(c, SAMPLE.read_bytes()), mode="slicer")
    rep = _upload(c, first.encode("utf-8"), name="again.gcode")
    assert rep.get("restored") is True
    second = _print(c, rep, mode="optimize")
    assert _restore(tmp_path, second) == ORIGINAL


def test_an_old_processed_file_is_still_refused(pf):
    main, c, box = pf
    old = ("; multiACE auto-load: begin\n; multiACE processed: format=14\n"
           "; multiACE auto-load: end\nG28\n")
    r = c.post("/api/preflight", files={
        "file": ("old.gcode", old.encode(), "application/octet-stream")})
    assert r.status_code == 409 and "already been processed" in r.text


def test_a_tampered_file_is_not_restored(pf, tmp_path):
    main, c, box = pf
    out = _print(c, _upload(c, SAMPLE.read_bytes()), mode="slicer")
    lines = out.splitlines(True)
    k = next(i for i, l in enumerate(lines) if l.startswith("G1 X"))
    lines[k] = "G1 X1 Y1\n"
    pp = _pp()
    src = tmp_path / "t.gcode"
    src.write_text("".join(lines), encoding="utf-8")
    ok, why = pp.restore_original_to_file(str(src), str(tmp_path / "r.gcode"))
    assert not ok and "checksum" in why
    assert not (tmp_path / "r.gcode").exists()


def test_printed_lines_are_unchanged_by_the_marks(pf):
    """Klipper reads up to the first ';': with the marks cut off the file
    is the same gcode the pipeline produced."""
    main, c, box = pf
    out = _print(c, _upload(c, SAMPLE.read_bytes()), mode="slicer")
    for line in out.splitlines():
        if " ;MA" in line and not line.lstrip().startswith(";"):
            code = line.split(";", 1)[0].rstrip()
            assert code, line


def test_the_inbox_takes_restorable_files_only(pf, tmp_path, monkeypatch):
    main, c, box = pf
    monkeypatch.setattr(main, "_INBOX_DIR", tmp_path / "inbox")
    processed = _print(c, _upload(c, SAMPLE.read_bytes()), mode="slicer")
    r = c.post("/api/preflight/inbox", files={
        "file": ("p.gcode", processed.encode(), "application/octet-stream")})
    assert r.status_code == 200, r.text
    old = ("; multiACE auto-load: begin\n; multiACE processed: format=14\n"
           "; multiACE auto-load: end\nG28\n")
    r = c.post("/api/preflight/inbox", files={
        "file": ("o.gcode", old.encode(), "application/octet-stream")})
    assert r.status_code == 409
