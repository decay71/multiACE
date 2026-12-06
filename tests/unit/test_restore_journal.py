"""The restore marks on hand-made passes: whatever a pass drops, inserts,
holds back or writes in pieces, the finished file restores to the input.
The marks come from comparing the result of the passes with the input, so
the passes themselves run on plain files."""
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


@pytest.mark.parametrize("seed", range(25))
def test_random_passes(pp, tmp_path, seed):
    rnd = random.Random(seed)
    lines = []
    for i in range(rnd.choice([0, 1, 2, 40, 400])):
        lines.append(rnd.choice(["G1 X%d E1" % i, "T%d" % (i % 4), "DROP %d" % i,
                                 "HOLD %d" % i, "", "; c %d" % i,
                                 "G92 E0", "M400"]))
    text = "\n".join(lines) + rnd.choice(["\n", ""])
    run(pp, tmp_path, text, [drop_and_insert, hold_back, pieces,
                             drop_and_insert])


def big_block(fin, fout):
    """A long inserted block, a long dropped stretch and a moved block."""
    moved = []
    for k, line in enumerate(fin):
        if k == 50:
            fout.writelines("; inserted %d\n" % i for i in range(300))
        if 200 <= k < 420:
            continue
        if 600 <= k < 640:
            moved.append(line)
            continue
        fout.write(line)
        if k == 1500:
            fout.writelines(moved)


def test_long_blocks_restore_and_stay_small(pp, tmp_path):
    lines = ["G1 X%d Y%d E0.1" % (i % 97, i % 89) if i % 7 else "G92 E0"
             for i in range(3000)]
    text = "\n".join(lines) + "\n"
    out = run(pp, tmp_path, text, [big_block])
    # the unchanged lines carry no mark: the marks stay near what changed
    marked = sum(1 for l in out.splitlines() if " ;MA" in l)
    assert marked < 700, marked


def every_line(fin, fout):
    for line in fin:
        fout.write("; x " + line)


def test_files_that_differ_everywhere_get_no_marks(pp, tmp_path):
    src = tmp_path / "src.gcode"
    src.write_text("".join("G1 X%d\n" % i for i in range(40000)),
                   encoding="utf-8")
    _pass(pp, src, tmp_path / "a.gcode", every_line)
    j = pp.RestoreJournal()
    assert j.finish(str(src), str(tmp_path / "a.gcode"),
                    str(tmp_path / "out.gcode")) is False
    assert "differ too much" in j.failed
    assert not (tmp_path / "out.gcode").exists()


def test_only_input_and_result_count(pp, tmp_path):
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
    # a line that already holds a mark cannot be told from ours on restore
    with open(tmp_path / "a.gcode", "a", encoding="utf-8") as f:
        f.write("G1 X1 ;MA+\n")
    assert j.finish(str(src), str(final), str(tmp_path / "out.gcode")) is False
    assert "restore mark" in j.failed
    assert not (tmp_path / "out.gcode").exists()
