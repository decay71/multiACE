"""Plans keep eject-locked spools where they are (head_ctx keep_locked,
default on): a locked spool serves only its own colour on its own slot,
and no other spool is planned into a locked slot."""
import importlib.util
import os
import sys

import pytest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, '..', '..', 'multiace', 'web',
                                'backend'))
import preflight_core as core  # noqa: E402

PP = os.path.join(HERE, '..', '..', 'multiace', 'tools',
                  'post_process_virtual_toolheads.py')


@pytest.fixture(scope='module')
def pp():
    spec = importlib.util.spec_from_file_location('pp_keep_locked', PP)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_locked_slots_follow_the_switch():
    live = [{"ace": 0, "slot": 1, "material": "PLA", "color": "#ff0000"}]
    hc = {"eject_lock": ["0_1", "1_2", "bad"]}
    out = core.locked_slots(hc, live)
    assert [(x["ace"], x["slot"]) for x in out] == [(0, 1), (1, 2)]
    assert out[0]["color"] == "#ff0000" and out[1]["material"] == ""
    assert core.locked_slots(dict(hc, keep_locked=False), live) == []


def test_reorder_keeps_the_locked_spool(pp):
    # head 0 on ACE 0: red locked in slot 0, blue loose in slot 1. The
    # print wants blue only: blue must not go to the locked red slot.
    live = [{"ace": 0, "slot": 0, "material": "PLA", "color": "#ff0000"},
            {"ace": 0, "slot": 1, "material": "PLA", "color": "#0000ff"}]
    locked = [live[0]]
    asg = {0: {"kind": "ace", "head": 0}}
    out = core.fit_to_loaded(pp, asg, {0: "0000ff"}, {0: "PLA"}, live,
                             {0: 0}, locked=locked)
    assert (out[0]["ace"], out[0]["slot"]) == (0, 1)
    # a green colour that fits no spool: the locked red slot is not offered
    asg = {0: {"kind": "ace", "head": 0}, 1: {"kind": "ace", "head": 0}}
    out = core.fit_to_loaded(pp, asg, {0: "00ff00", 1: "ffff00"},
                             {0: "PLA", 1: "PLA"}, live, {0: 0},
                             locked=locked)
    assert out is None


def test_all_scope_moves_colours_onto_and_off_locks(pp):
    # head mode, head 0 on ACE 0, 4 slots; slot 2 locked with red
    locked = [{"ace": 0, "slot": 2, "material": "PLA", "color": "#ff0000"}]
    asg = {0: {"kind": "ace", "head": 0, "ace": 0, "slot": 0},
           1: {"kind": "ace", "head": 0, "ace": 0, "slot": 1},
           2: {"kind": "ace", "head": 0, "ace": 0, "slot": 2}}
    colors = {0: "00ff00", 1: "ff0000", 2: "0000ff"}
    types = {t: "PLA" for t in colors}
    out = core.respect_locks(pp, asg, locked, colors, types, {0: 0},
                             {0: 0}, 4)
    assert (out[1]["ace"], out[1]["slot"]) == (0, 2)      # red on its lock
    used = {(e["ace"], e["slot"]) for e in out.values()}
    assert len(used) == 3 and (0, 2) in used
    # a lock nobody prints holds its slot: 4 colours do not fit any more
    locked = [{"ace": 0, "slot": 3, "material": "", "color": ""}]
    asg[3] = {"kind": "ace", "head": 0, "ace": 0, "slot": 3}
    colors[3] = "ffffff"
    types[3] = "PLA"
    assert core.respect_locks(pp, asg, locked, colors, types, {0: 0},
                              {0: 0}, 4) is None


def test_proposal_runs_with_locks(pp):
    events = [0, 1, 2, 0, 1, 2]
    colors = {0: "00ff00", 1: "ff0000", 2: "0000ff"}
    types = {t: "PLA" for t in colors}
    locked = [{"ace": 1, "slot": 0, "material": "PLA", "color": "#ff0000"}]
    topo = {0: 0, 1: 1}
    asg, swaps, why = core.proposal_assignment(
        pp, events, [], [0, 1], {0: 0, 1: 1}, 4, None, topology=topo,
        scope="all", slicer_colors=colors, slicer_types=types,
        locked=locked)
    assert asg is not None, why
    assert (asg[1]["head"], asg[1]["ace"], asg[1]["slot"]) == (1, 1, 0)
    others = {(e["ace"], e["slot"]) for t, e in asg.items() if t != 1}
    assert (1, 0) not in others


def test_a_locked_spool_serves_one_colour(pp):
    # two white colours, one of them support: only the support colour is
    # tied to the locked white support spool
    locked = [{"ace": 1, "slot": 0, "material": "PLA", "color": "#ffffff",
               "subtype": "Support"}]
    colors = {1: "ffffff", 9: "ffffff", 4: "0000ff"}
    types = {t: "PLA" for t in colors}
    out = core.pick_lock_colours(pp, locked, set(colors), colors, types,
                                 {9: "support"})
    assert out[0]["_t"] == 9
    assert core.lock_fits(out[0], 9, colors, types)
    assert not core.lock_fits(out[0], 1, colors, types)
    # without sub-types: the lowest T of the fitting colours, just one
    out = core.pick_lock_colours(pp, locked, set(colors), colors, types)
    assert out[0]["_t"] == 1
