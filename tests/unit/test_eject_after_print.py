"""preflight_core.append_eject: the eject-after-print pass shared by the
printer backend and the in-browser preflight."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _core():
    spec = importlib.util.spec_from_file_location(
        "preflight_core_ej", ROOT / "multiace/web/backend/preflight_core.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(tmp_path, src, slots):
    core = _core()
    a, b = tmp_path / "a.gcode", tmp_path / "b.gcode"
    a.write_text(src)
    core.append_eject(str(a), str(b), core.eject_slots(slots))
    return b.read_text()


def test_before_the_executable_block_end(tmp_path):
    out = _run(tmp_path, "G1 X1\n; EXECUTABLE_BLOCK_END\n; config\n",
               [[0, 1], "1_3"])
    assert out == ("G1 X1\n; multiACE eject after the print\n"
                   "ACE_EJECT ACE=0 SLOT=1\nACE_EJECT ACE=1 SLOT=3\n"
                   "; EXECUTABLE_BLOCK_END\n; config\n")


def test_at_the_end_without_marker(tmp_path):
    out = _run(tmp_path, "G1 X1\nM104 S0", [[2, 0]])
    assert out.endswith("M104 S0\n; multiACE eject after the print\n"
                        "ACE_EJECT ACE=2 SLOT=0\n")


def test_slot_list_is_cleaned():
    core = _core()
    assert core.eject_slots([[0, 1], "0_1", "x", [0, 9], [3, 2], None]) \
        == [(0, 1), (3, 2)]
    assert core.eject_slots(None) == []


def test_unload_after_the_print(tmp_path):
    core = _core()
    raw = ["unload"]
    assert core.eject_wants_unload(raw) is True
    assert core.eject_slots(raw) == []
    a, b = tmp_path / "a.gcode", tmp_path / "b.gcode"
    a.write_text("G1 X1\n; EXECUTABLE_BLOCK_END\n")
    core.append_eject(str(a), str(b), [], True)
    assert b.read_text() == ("G1 X1\n; multiACE unload the heads after the "
                             "print\nACE_UNLOAD_ALL_HEADS\n"
                             "; EXECUTABLE_BLOCK_END\n")
    assert core.eject_wants_unload([[0, 1]]) is False


def test_eject_all_after_the_print(tmp_path):
    core = _core()
    assert core.eject_wants_all(["all"]) is True
    assert core.eject_slots(["all"]) == []
    a, b = tmp_path / "a.gcode", tmp_path / "b.gcode"
    a.write_text("G1 X1\n")
    core.append_eject(str(a), str(b), [], False, True)
    assert b.read_text() == ("G1 X1\n; multiACE eject after the print\n"
                             "ACE_EJECT_ALL\n")
