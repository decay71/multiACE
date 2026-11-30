"""install_multiace.sh places [include extended/ace.cfg] at the end of the
regular config, before Klipper's SAVE_CONFIG marker, never after it, and
moves an include an older installer appended behind it."""
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "multiace/install_multiace.sh"
INC = "[include extended/ace.cfg]"
MARK = "#*# <---------------------- SAVE_CONFIG ---------------------->"


def _func():
    text = INSTALLER.read_text()
    m = re.search(r"^place_ace_include\(\) \{.*?^\}\n", text, re.M | re.S)
    assert m, "place_ace_include not found"
    return m.group(0)


def _run(tmp_path, content):
    cfg = tmp_path / "printer.cfg"
    cfg.write_text(content)
    script = _func() + 'place_ace_include "$1" || exit 1\necho "$PLACE_RESULT"\n'
    out = subprocess.run(["sh", "-c", script, "sh", str(cfg)],
                         capture_output=True, text=True, check=True)
    return out.stdout.strip(), cfg.read_text()


SAVED = (MARK + "\n#*#\n#*# [extruder]\n#*# control = pid\n"
         "#*# pid_kp = 20.0\n")


def _before_marker(text):
    lines = text.splitlines()
    assert lines.count(INC) == 1
    if MARK in lines:
        assert lines.index(INC) < lines.index(MARK)
        assert lines[-1].startswith("#*#")


def test_normal_file_gets_it_at_the_end(tmp_path):
    res, text = _run(tmp_path, "# top\n[printer]\nkinematics: x\n")
    assert res == "added"
    assert text.splitlines()[-1] == INC
    assert text.splitlines()[:2] == ["# top", "[printer]"]


def test_file_with_save_config_keeps_the_block_last(tmp_path):
    res, text = _run(tmp_path, "[printer]\nkinematics: x\n\n" + SAVED)
    assert res == "added"
    _before_marker(text)
    lines = text.splitlines()
    assert lines.index(INC) > lines.index("[printer]")


def test_include_at_the_top_is_moved_to_the_end(tmp_path):
    src = INC + "\n\n[printer]\nkinematics: x\n\n" + SAVED
    res, text = _run(tmp_path, src)
    assert res == "moved"
    lines = text.splitlines()
    assert lines[0] == "[printer]"
    _before_marker(text)


def test_file_that_is_only_a_save_config_block(tmp_path):
    res, text = _run(tmp_path, SAVED)
    assert res == "added"
    assert text.splitlines()[0] == INC
    _before_marker(text)


def test_file_without_sections_gets_it_at_the_end(tmp_path):
    res, text = _run(tmp_path, "# only comments\n")
    assert res == "added"
    assert text.splitlines()[-1] == INC


def test_include_behind_the_marker_is_moved(tmp_path):
    res, text = _run(tmp_path, "[printer]\nkinematics: x\n" + SAVED
                     + "\n" + INC + "\n")
    assert res == "moved"
    _before_marker(text)


def test_a_good_include_is_kept_untouched(tmp_path):
    first, _ = _run(tmp_path, "[printer]\nkinematics: x\n\n" + SAVED)
    cfg = tmp_path / "printer.cfg"
    before = cfg.read_text()
    res, text = _run(tmp_path, before)
    assert res == "kept" and text == before
