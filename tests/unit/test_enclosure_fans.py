"""preflight_core.apply_enclosure: the enclosure-fan pass shared by the
printer backend, the in-browser preflight and the slicer plugin, plus the
send-prefs memory of the choice."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def core():
    return _load("preflight_core_enc", "multiace/web/backend/preflight_core.py")


@pytest.fixture(scope="module")
def pp():
    return _load("pp_enc", "multiace/tools/post_process_virtual_toolheads.py")


START = ("; header\nM106 S0\nPRINT_START\nM140 S65\n"
         "SET_PURIFIER_MODE MODE=1 DESIRE_TEMP=42 ALARM_TEMP=45 FAN_SPEED=0.6 DELAY_OFF=0\n"
         "G28 X Y\nWAIT_CHAMBER_TEMP TIMEOUT=180\nG1 X1 E1\n"
         "SET_PURIFIER_MODE MODE=0\n")


def _run(core, tmp_path, src, exhaust, inner):
    a, b = tmp_path / "a.gcode", tmp_path / "b.gcode"
    a.write_text(src)
    core.apply_enclosure(str(a), str(b), exhaust, inner)
    return b.read_text()


def test_choice(core):
    assert core.enclosure_choice(None) is None
    assert core.enclosure_choice({"mode": "auto", "exhaust": 50}) is None
    assert core.enclosure_choice({"mode": "off", "exhaust": 50}) == (0, 0)
    assert core.enclosure_choice(
        {"mode": "custom", "exhaust": 60.4, "inner": 130}) == (60, 100)
    assert core.enclosure_choice({"mode": "custom", "exhaust": "x"}) == (0, 0)
    assert core.enclosure_choice({"mode": "weird"}) is None


def test_slicer_mode_is_replaced(core, tmp_path):
    out = _run(core, tmp_path, START, 60, 20)
    assert ("; multiACE enclosure fans: SET_PURIFIER_MODE MODE=1 DESIRE_TEMP=42 "
            "ALARM_TEMP=45 FAN_SPEED=0.6 DELAY_OFF=0\n"
            "ACE_ENCLOSURE_FANS EXHAUST=60 INNER=20\nG28 X Y\n") in out
    # the end of print still turns the fans off
    assert out.endswith("G1 X1 E1\nSET_PURIFIER_MODE MODE=0\n")
    assert out.count("ACE_ENCLOSURE_FANS") == 1


def test_a_second_mode_is_commented_out(core, tmp_path):
    src = START + "SET_PURIFIER_MODE MODE=3 DESIRE_TEMP=50\n"
    out = _run(core, tmp_path, src, 0, 0)
    assert out.count("ACE_ENCLOSURE_FANS EXHAUST=0 INNER=0") == 1
    assert out.endswith("; multiACE enclosure fans: SET_PURIFIER_MODE MODE=3 "
                        "DESIRE_TEMP=50\n")


def test_without_a_slicer_mode_before_print_start(core, tmp_path):
    out = _run(core, tmp_path, "; h\nM106 S0\nPRINT_START\nG28\n", 40, 0)
    assert out == ("; h\nM106 S0\n; multiACE enclosure fans\n"
                   "ACE_ENCLOSURE_FANS EXHAUST=40 INNER=0\nPRINT_START\nG28\n")


def test_without_print_start_before_the_first_command(core, tmp_path):
    out = _run(core, tmp_path, "; h\n\nG28\nG1 X1", 40, 0)
    assert out == ("; h\n\n; multiACE enclosure fans\n"
                   "ACE_ENCLOSURE_FANS EXHAUST=40 INNER=0\nG28\nG1 X1")


def test_the_file_restores(core, pp, tmp_path):
    src = tmp_path / "src.gcode"
    src.write_text(START)
    j = pp.RestoreJournal()
    mid = tmp_path / "mid.gcode"
    j.run(core.apply_enclosure, str(src), str(mid), 60, 0)
    out = tmp_path / "out.gcode"
    assert j.finish(str(src), str(mid), str(out)), j.failed
    rest = tmp_path / "rest.gcode"
    ok, why = pp.restore_original_to_file(str(out), str(rest))
    assert ok, why
    assert rest.read_text() == START


def test_send_prefs_remember_the_choice(monkeypatch, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from .test_mock_mode import _load_main
    monkeypatch.setenv("MULTIACE_SEND_PREFS_FILE", str(tmp_path / "sp.json"))
    main = _load_main(monkeypatch, tmp_path, mock=False)
    clean = main._send_prefs_clean
    assert clean({})["enclosure"] == {"mode": "auto", "exhaust": 60, "inner": 0}
    assert clean({"enclosure": {"mode": "custom", "exhaust": 250,
                                "inner": "30"}})["enclosure"] \
        == {"mode": "custom", "exhaust": 100, "inner": 30}
    assert clean({"enclosure": {"mode": "nope"}})["enclosure"]["mode"] == "auto"
    assert clean(None)["enclosure"]["mode"] == "auto"
    with TestClient(main.app) as c:
        r = c.post("/api/send-prefs", json={"enclosure": {
            "mode": "custom", "exhaust": 40, "inner": 20}})
        assert r.json()["enclosure"] == {"mode": "custom", "exhaust": 40,
                                         "inner": 20}
        # only the mode: the sliders stay
        r = c.post("/api/send-prefs", json={"enclosure": {"mode": "off"}})
        assert r.json()["enclosure"] == {"mode": "off", "exhaust": 40,
                                         "inner": 20}
        assert c.get("/api/send-prefs").json()["enclosure"]["mode"] == "off"
