"""The restore journal on hand-made passes: whatever a pass drops, inserts,
holds back or writes in pieces, the finished file restores to the input."""
import importlib.util
import os
import random

import pytest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
PP = os.path.join(ROOT, "multiace", "tools", "post_process_virtual_toolheads.py")


@pytest.fixture(scope="module")
def pp():
    spec = importlib.util.spec_from_file_location("pp_restore_j", PP)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pass(pp, src, dst, fn):
    with open(src, "r", encoding="utf-8", errors="replace") as fin, \
         open(dst, "w", encoding="utf-8") as fout:
        fin, fout = pp._journal_io(fin, fout)
        fn(fin, fout)


def drop_and_insert(fin, fout):
    fout.write("; header\n")
    for line in fin:
        if line.startswith("DROP"):
            continue
        if line.startswith("T"):
            fout.write("ACE_SWAP_HEAD HEAD=0 ACE=0 SLOT=1\n")
            fout.write("T9\n")
            continue
        fout.write(line)
    fout.write("; footer\n")


def hold_back(fin, fout):
    held = []
    for line in fin:
        if line.startswith("HOLD"):
            held.append(line)
            continue
        fout.write(line)
        if held and line.startswith("G1"):
            fout.writelines(held)
            held = []
    fout.writelines(held)


def pieces(fin, fout):
    for line in fin:
        for ch in line:
            fout.write(ch)


def run(pp, tmp_path, text, passes):
    src = tmp_path / "src.gcode"
    src.write_bytes(text.encode("utf-8"))
    j = pp.RestoreJournal()
    names = [tmp_path / "a.gcode", tmp_path / "b.gcode"]

    def pipeline():
        cur = src
        for k, fn in enumerate(passes):
            nxt = names[k % 2]
            _pass(pp, cur, nxt, fn)
            cur = nxt
        return cur

    final = j.run(pipeline)
    out = tmp_path / "out.gcode"
    assert j.finish(str(src), str(final), str(out)), j.failed
    rest = tmp_path / "rest.gcode"
    ok, why = pp.restore_original_to_file(str(out), str(rest))
    assert ok, why
    with open(src, "r", encoding="utf-8", errors="replace") as f:
        want = f.read()
    assert rest.read_text(encoding="utf-8") == want
    return out.read_text(encoding="utf-8")


TEXT = ("G28\nT0\nG1 X1 E1\nDROP me\nHOLD a\nHOLD b\nG1 X2 E1\n\n"
        "; comment ; with semicolons\nT1\nG1 X3 E1\nDROP end")


@pytest.mark.parametrize("passes", [
    [drop_and_insert],
    [hold_back],
    [pieces],
    [drop_and_insert, hold_back, pieces],
    [hold_back, drop_and_insert, drop_and_insert],
])
def test_passes_restore(pp, tmp_path, passes):
    run(pp, tmp_path, TEXT, passes)


def test_unchanged_lines_carry_no_mark(pp, tmp_path):
    out = run(pp, tmp_path, TEXT, [drop_and_insert])
    assert "G28\n" in out and "G1 X1 E1\n" in out
    assert "T9 ;MA~ T0" in out or "ACE_SWAP_HEAD HEAD=0 ACE=0 SLOT=1 ;MA~ T0" in out


def test_crlf_and_trailing_newline(pp, tmp_path):
    run(pp, tmp_path, "G28\r\nT0\r\nG1 X1\r\n", [drop_and_insert])
    run(pp, tmp_path, "G28\nT0\nG1 X1\n", [drop_and_insert, hold_back])


def test_random_passes(pp, tmp_path):
    rnd = random.Random(7)
    lines = []
    for i in range(400):
        lines.append(rnd.choice(["G1 X%d E1" % i, "T%d" % (i % 4), "DROP %d" % i,
                                 "HOLD %d" % i, "", "; c %d" % i]))
    text = "\n".join(lines) + "\n"
    run(pp, tmp_path, text, [drop_and_insert, hold_back, pieces,
                             drop_and_insert])


def test_a_pass_outside_the_chain_is_ignored(pp, tmp_path):
    src = tmp_path / "src.gcode"
    src.write_text(TEXT, encoding="utf-8")
    j = pp.RestoreJournal()

    def pipeline():
        _pass(pp, src, tmp_path / "scratch.gcode", pieces)
        _pass(pp, src, tmp_path / "a.gcode", drop_and_insert)
        return tmp_path / "a.gcode"

    final = j.run(pipeline)
    out = tmp_path / "out.gcode"
    assert j.finish(str(src), str(final), str(out)), j.failed
    ok, why = pp.restore_original_to_file(str(out), str(tmp_path / "r.gcode"))
    assert ok, why


def test_without_a_journal_nothing_changes(pp, tmp_path):
    src = tmp_path / "src.gcode"
    src.write_text(TEXT, encoding="utf-8")
    _pass(pp, src, tmp_path / "a.gcode", drop_and_insert)
    assert ";MA" not in (tmp_path / "a.gcode").read_text(encoding="utf-8")


def test_a_failed_finish_leaves_no_output(pp, tmp_path):
    src = tmp_path / "src.gcode"
    src.write_text(TEXT, encoding="utf-8")
    j = pp.RestoreJournal()
    final = j.run(lambda: (_pass(pp, src, tmp_path / "a.gcode",
                                 drop_and_insert), tmp_path / "a.gcode")[1])
    (tmp_path / "a.gcode").write_text("changed behind the journal\n")
    assert j.finish(str(src), str(final), str(tmp_path / "out.gcode")) is False
    assert j.failed
    assert not (tmp_path / "out.gcode").exists()
