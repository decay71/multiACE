"""Optimize and Layer keep the loaded spools when they gain nothing over
them: no "spools to move" for an equally good layout."""
from multiace.tools import post_process_virtual_toolheads as pp
from multiace.web.backend import preflight_core as pc

HEADER = (
    "; filament_colour = #FF0000;#00FF00;#0000FF;#FFFF00\n"
    "; filament_type = PLA;PLA;PLA;PLA\n"
    "; filament used [mm] = 1000.0, 1000.0, 1000.0, 1000.0\n"
    "; filament used [g] = 3.0, 3.0, 3.0, 3.0\n"
    "; total filament used [g] = 12\n"
    "; estimated printing time (normal mode) = 1h 0m 0s\n")


def _gcode(seq):
    lines = [HEADER, "T%d\n" % seq[0]]
    for i, (a, b) in enumerate(zip(seq, seq[1:])):
        lines.append(";LAYER_CHANGE\n; Change Tool %d -> Tool %d\n" % (a, b))
        lines.append("T%d\nM73 P%d R%d\n" % (b, i + 1, 50 - i))
    return "".join(lines)


def _report(gcode, live, head_ctx):
    lines = gcode.splitlines(keepends=True)
    colors, types, naces, _u, proxy, meta, header = pc.parse_meta(
        pp, lines, with_header=True)
    return pc.build_report(
        pp, slicer_colors=colors, slicer_types=types, num_aces=naces,
        plan_proxy=proxy, live_slots=live, head_ctx=head_ctx, token="t",
        filename="a.gcode", size=len(gcode), meta=meta, header_text=header)


# the four colours loaded one per head, in the slicer's order of use
LIVE = [{"ace": 0, "slot": i, "material": "PLA", "color": c}
        for i, c in enumerate(["#FFFF00", "#0000FF", "#00FF00", "#FF0000"])]
SEQ = [3, 2, 1, 0] * 6


def _slots(plan):
    return sorted((m["t"], m.get("ace"), m.get("slot"))
                  for m in plan["mapping"])


def _loaded(rep):
    out = []
    for m in rep["plans"]["loadout"]["mapping"]:
        _k, ace, slot = m["target_id"].split("-")
        out.append((m["t"], int(ace), int(slot)))
    return sorted(out)


def test_optimize_keeps_the_loaded_spools_on_a_tie():
    rep = _report(_gcode(SEQ), LIVE, {"mode": "multi"})
    assert rep["plans"]["loadout"]["swaps"] == 0
    for plans in (rep["plans"], rep["plans_reorder"]):
        for name in ("optimize", "layer"):
            assert plans[name]["swaps"] == 0, name
            assert _slots(plans[name]) == _loaded(rep), name


def test_a_better_free_plan_stays():
    free = {"feasible": True, "swaps": 2, "estimate": {"total_s": 100}}
    loaded = {"feasible": True, "swaps": 5, "estimate": {"total_s": 200}}
    plans = {"optimize": free}
    pc.prefer_loaded_on_tie(plans, loaded)
    assert plans["optimize"] is free


def test_a_tie_takes_the_loaded_plan_but_layer_only_without_swaps():
    free = {"feasible": True, "swaps": 1, "estimate": {"total_s": 100}}
    loaded = {"feasible": True, "swaps": 1, "estimate": {"total_s": 100}}
    plans = {"optimize": free, "layer": free}
    pc.prefer_loaded_on_tie(plans, loaded)
    assert plans["optimize"] is loaded and plans["layer"] is free


def test_a_cheaper_purge_keeps_the_colour_plan():
    free = {"feasible": True, "swaps": 0, "flush_g": 1.0}
    loaded = {"feasible": True, "swaps": 0, "flush_g": 3.0}
    plans = {"color": free}
    pc.prefer_loaded_on_tie(plans, loaded)
    assert plans["color"] is free
