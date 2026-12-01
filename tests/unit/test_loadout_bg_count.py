"""BG swap count of the Preflight's "Current loadout" card.

The server reports it as plans.loadout.bg; the browser re-rates it live
(headPlanBg) so it follows loadout edits and copies. Both must agree for
the same assignment, with copies off (the default) as well as on."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from .test_plan_scope import _client, _preview
from .test_preflight_need_g import _core, _pp

APP = (Path(__file__).resolve().parents[2] / "multiace" / "web" / "frontend"
       / "app.js")

C = ["#ffffff", "#000000", "#ff0000", "#0000ff"]
# Two MMUs, two colours each: a head has to swap between its own slots
# while the other head prints, so the loadout has background unloads.
SPLIT = [{"ace": 0, "slot": 0, "material": "PLA", "color": C[0]},
         {"ace": 0, "slot": 1, "material": "PLA", "color": C[1]},
         {"ace": 1, "slot": 0, "material": "PLA", "color": C[2]},
         {"ace": 1, "slot": 1, "material": "PLA", "color": C[3]}]


def _report(monkeypatch, tmp_path, slots=SPLIT, max_copies=1):
    main, client, src, _ = _client(monkeypatch, tmp_path, slots,
                                   [0, 1, 2, 3], mode="head")
    orig = main._head_mode_context

    async def head():
        ctx = await orig()
        ctx.update(bg_heads=[0, 1, 2, 3], bg_available=True,
                   max_copies=max_copies)
        return ctx

    monkeypatch.setattr(main, "_head_mode_context", head)
    with client as c:
        return _preview(c, src)


def _server_bg(rep, target_ids):
    """The server's own rating of an assignment given as {t: target_id}."""
    core, pp = _core(), _pp()
    asn = core.assignment_from_target_ids(
        {str(t): tid for t, tid in target_ids.items()}, rep["targets"])
    return core._bg_stats_for(pp, rep["events"], asn, rep["event_times"],
                              rep["bg_swap"]["enabled_heads"])


def _grab(src, name):
    """Source of `function name(...) {...}` by brace matching."""
    i = src.index("function %s(" % name)
    j = src.index("{", src.index(")", i))
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError(name)


_FUNCS = ("multiTopology", "headBgHeads", "headMaxCopies",
          "headCopiesEffective", "_targetsWithCopies", "simulateDynamicSwaps",
          "_keyLess", "_planCopiesGreedy", "planHeadCopies", "_bgStatsFor",
          "headPlanBg", "headTargets", "_headTargetById",
          "_headEffectiveAssignment", "slotHead", "proposalCopyPlan")


def _browser_bg(rep, edits, max_copies):
    """headPlanBg('loadout') of the real app.js on a server report, with
    `edits` ({t: target_id}) laid over the loadout, run in node."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    src = APP.read_text(encoding="utf-8")
    js = "\n".join([
        "const state = {preflight_max_copies: %d};" % max_copies,
        "const preflight = {report: null, copyPlan: null,"
        " proposalCopies: {}, headCopies: null};",
        "const IN = JSON.parse(require('fs').readFileSync(process.argv[1],"
        " 'utf8'));",
        "function headEffectiveTargetId(t) {",
        "  if (IN.edits[t]) return IN.edits[t];",
        "  const m = IN.report.plans.loadout.mapping.find(x => x.t === t);",
        "  return m ? m.target_id : null;",
        "}",
        "function forcaAllowedHeads() { return null; }",
        "function aceHeadForAce(a) { return a; }",
    ] + [_grab(src, n) for n in _FUNCS] + [
        "preflight.report = IN.report;",
        "preflight.copyPlan = planHeadCopies();",
        "process.stdout.write(JSON.stringify(headPlanBg('loadout')));",
    ])
    return js, node


def _run(tmp_path, rep, edits, max_copies):
    js, node = _browser_bg(rep, edits, max_copies)
    data = tmp_path / "in.json"
    data.write_text(json.dumps({"report": rep, "edits": edits}))
    out = subprocess.run([node, "-e", js, str(data)], capture_output=True,
                         text=True, check=True)
    return json.loads(out.stdout)


def _plain(st):
    return None if st is None else {k: st[k] for k in (
        "unloads", "bg_ok", "bg_small", "bg_unknown", "bg_disabled")}


def _asn(rep, edits):
    base = {m["t"]: m["target_id"] for m in rep["plans"]["loadout"]["mapping"]}
    base.update({int(t): tid for t, tid in edits.items()})
    return base


def test_server_loadout_plan_carries_the_bg_count(monkeypatch, tmp_path):
    rep = _report(monkeypatch, tmp_path)
    bg = rep["plans"]["loadout"]["bg"]
    assert bg["unloads"] > 0
    assert bg["bg_ok"] == bg["unloads"]


@pytest.mark.parametrize("max_copies", [1, 3])
def test_browser_rates_the_loadout_like_the_server(monkeypatch, tmp_path,
                                                   max_copies):
    """A min window of 0 (the post-processor's value) is a real window, not
    'unset': every unload is rated, none is 'too short'."""
    rep = _report(monkeypatch, tmp_path, max_copies=max_copies)
    assert rep["bg_swap"]["min_window_min"] == 0
    got = _run(tmp_path, rep, {}, max_copies)
    assert _plain(got) == _plain(rep["plans"]["loadout"]["bg"])
    assert got["bg_small"] == 0


@pytest.mark.parametrize("max_copies", [1, 3])
@pytest.mark.parametrize("edits", [
    {"1": "slot-1-0", "2": "slot-0-1"},
    {"0": "slot-1-0", "2": "slot-0-0"},
    {"0": "slot-0-1", "1": "slot-0-0"},
])
def test_edited_loadout_follows_the_edit(monkeypatch, tmp_path, edits,
                                         max_copies):
    """Editing the loadout table re-rates the BG swaps, also with copies
    off, where the planner has no live plan of its own."""
    rep = _report(monkeypatch, tmp_path, max_copies=max_copies)
    want = _server_bg(rep, _asn(rep, edits))
    got = _run(tmp_path, rep, edits, max_copies)
    want = want if want and want["unloads"] > 0 else None
    assert _plain(got) == _plain(want)


def test_an_edit_can_change_the_count(monkeypatch, tmp_path):
    """Guards the guard: some edit differs from the unedited count, so the
    parametrised test above can fail on a stale one."""
    rep = _report(monkeypatch, tmp_path)
    base = _plain(rep["plans"]["loadout"]["bg"])
    seen = [_plain(_server_bg(rep, _asn(rep, e))) for e in (
        {"1": "slot-1-0", "2": "slot-0-1"},
        {"0": "slot-1-0", "2": "slot-0-0"},
        {"0": "slot-0-1", "1": "slot-0-0"})]
    assert any(s != base for s in seen)
