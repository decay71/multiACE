"""The matcher prefers a slot of the same sub-type (support, matte, ...)
when material and colour match: PLA white and PLA white Support were
swapped in a field print because only material and colour counted."""
import importlib.util
import os

import pytest

HERE = os.path.dirname(__file__)
PP = os.path.join(HERE, '..', '..', 'multiace', 'tools',
                  'post_process_virtual_toolheads.py')
PLUGIN = os.path.join(HERE, '..', '..', 'multiace', 'web', 'backend',
                      'orca_plugin', 'multiace_orca.py')


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope='module')
def pp():
    return _load('pp_subtype', PP)


NAMES = [("Generic PLA Support @Snapmaker U1", "PLA", "support"),
         ("Bambu PLA Support @U1", "PLA", "support"),
         ("Bambu Support For PLA @U1", "PLA", "support"),
         ("Bambu PLA Basic @U1", "PLA", ""),
         ("Generic PLA @U1", "PLA", ""),
         ("Polymaker PLA Matte @U1", "PLA", "matte"),
         ("Generic PETG-CF @U1", "PETG-CF", "cf"),
         ("Elegoo PLA Galaxy Sparkle @U1", "PLA", "sparkle")]


@pytest.mark.parametrize("name,mat,want", NAMES)
def test_profile_names(pp, name, mat, want):
    assert pp.subtype_key(name, mat, profile=True) == want


def test_slot_side_and_none(pp):
    assert pp.subtype_key("Support") == "support"
    assert pp.subtype_key("Basic") == ""
    assert pp.subtype_key("") == ""
    assert pp.subtype_key("Matte") == "matte"


def test_plugin_uses_the_same_rule(pp):
    plugin = _load('plugin_subtype', PLUGIN)
    for name, mat, want in NAMES:
        assert plugin.sub_key(name, mat, profile=True) == want
    assert plugin.SUBTYPE_KEYWORDS == pp.SUBTYPE_KEYWORDS


def test_parse_from_the_gcode(pp):
    g = ('; filament_type = PLA;PLA\n'
         '; filament_settings_id = "Bambu PLA Basic @U1";'
         '"Generic PLA Support @U1"\n')
    assert pp.parse_filament_subtypes(g, pp.parse_filament_types(g)) == {
        0: "", 1: "support"}


SLOTS = [{"ace": 0, "slot": 0, "material": "PLA", "color": "#ffffff",
          "subtype": "Support"},
         {"ace": 0, "slot": 1, "material": "PLA", "color": "#ffffff",
          "subtype": ""}]


def _slot_of(info, t):
    s = info[t]["slot"]
    return (s["ace"], s["slot"])


def test_same_subtype_goes_first(pp):
    colors = {0: "ffffff", 1: "ffffff"}
    types = {0: "PLA", 1: "PLA"}
    _r, info, _u = pp.match_colors_to_slots(
        colors, SLOTS, filament_types=types,
        filament_subtypes={0: "", 1: "support"})
    assert _slot_of(info, 1) == (0, 0) and _slot_of(info, 0) == (0, 1)


def test_without_subtypes_unchanged(pp):
    colors = {0: "ffffff", 1: "ffffff"}
    types = {0: "PLA", 1: "PLA"}
    _r, info, _u = pp.match_colors_to_slots(colors, SLOTS,
                                            filament_types=types)
    assert _slot_of(info, 0) == (0, 0) and _slot_of(info, 1) == (0, 1)


def test_known_mismatch_goes_last_on_fallback(pp):
    slots = [{"ace": 0, "slot": 0, "material": "PLA", "color": "#000000",
              "subtype": "Matte"},
             {"ace": 0, "slot": 1, "material": "PLA", "color": "#123456",
              "subtype": "Support"}]
    _r, info, _u = pp.match_colors_to_slots(
        {0: "ffffff"}, slots, filament_types={0: "PLA"},
        filament_subtypes={0: "support"})
    assert _slot_of(info, 0) == (0, 1)


def test_reorder_plan_fits_the_same_subtype(pp):
    sys_path = os.path.join(HERE, '..', '..', 'multiace', 'web', 'backend')
    import sys
    sys.path.insert(0, sys_path)
    import preflight_core as core
    slots = [{"ace": 0, "slot": 0, "material": "PLA", "color": "#ffffff",
              "subtype": "Support"},
             {"ace": 0, "slot": 1, "material": "PLA", "color": "#ffffff",
              "subtype": ""}]
    asg = {0: {"kind": "ace", "head": 0}, 1: {"kind": "ace", "head": 0}}
    colors, types = {0: "ffffff", 1: "ffffff"}, {0: "PLA", 1: "PLA"}
    out = core.fit_to_loaded(pp, asg, colors, types, slots, {0: 0},
                             {0: "", 1: "support"})
    assert (out[1]["slot"], out[0]["slot"]) == (0, 1)
    out = core.fit_to_loaded(pp, asg, colors, types, slots, {0: 0},
                             {0: "support", 1: ""})
    assert (out[0]["slot"], out[1]["slot"]) == (0, 1)


def test_labels_and_settings_far_from_the_end(pp):
    assert pp.profile_subtype_label("Generic PLA Support @U1", "PLA") \
        == "Support"
    assert pp.profile_subtype_label("Bambu Support For PLA @U1", "PLA") \
        == "Support For"
    assert pp.profile_subtype_label("Generic PLA @U1", "PLA") == ""
    import sys
    sys.path.insert(0, os.path.join(HERE, '..', '..', 'multiace', 'web',
                                    'backend'))
    import preflight_core as core
    # the profile names sit neither in the head nor in the tail window
    lines = (["; filament_colour = #FFFFFF;#FFFFFF\n",
              "; filament_type = PLA;PLA\n"] + ["G1 X1\n"] * 3000
             + ["; filament_settings_id = \"Generic PLA @U1\";"
                "\"Bambu Support For PLA @U1\"\n"]
             + ["G1 X1\n"] * 3000)
    meta = core.parse_meta(pp, iter(lines))[5]
    assert meta["subtypes"] == {0: "", 1: "support"}
    assert meta["sub_labels"] == {0: "", 1: "Support For"}
