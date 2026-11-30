"""The preflight carries the grams each slicer colour needs (slicer footer),
so the web preflight can warn like the Orca plugin when a spool holds less
than the plan takes from it."""
import importlib.util
import os
import sys

HERE = os.path.dirname(__file__)
ROOT = os.path.join(HERE, '..', '..')
PP = os.path.join(ROOT, 'multiace', 'tools',
                  'post_process_virtual_toolheads.py')
BACKEND = os.path.join(ROOT, 'multiace', 'web', 'backend')


def _pp():
    spec = importlib.util.spec_from_file_location('pp_need_g', PP)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _core():
    sys.path.insert(0, BACKEND)
    import preflight_core
    return preflight_core


def _lines(footer):
    return (["; filament_colour = #FFFFFF;#000000;#FF0000\n",
             "; filament_type = PLA;PLA;PLA\n", "T0\n", "G1 X1 E1\n",
             "T1\n", "G1 X1 E1\n"] + ["G1 X1\n"] * 50 + footer)


def test_grams_per_colour_from_the_footer():
    meta = _core().parse_meta(_pp(), iter(_lines(
        ["; filament used [g] = 12.34, 0.00, 7.5\n"])))[5]
    assert meta["grams"] == {0: 12.3, 2: 7.5}


def test_no_footer_no_grams():
    meta = _core().parse_meta(_pp(), iter(_lines([])))[5]
    assert meta["grams"] == {}


def test_frontend_checks_the_bound_spool():
    js = open(os.path.join(ROOT, 'multiace', 'web', 'frontend', 'app.js'),
              encoding='utf-8').read()
    for name in ('function pfShortT', 'function pfShortSummary',
                 'function pfRowsMulti', 'function pfRowsHead'):
        assert name in js
    html = open(os.path.join(ROOT, 'multiace', 'web', 'frontend',
                             'index.html'), encoding='utf-8').read()
    assert html.count('pfShortT(') >= 8 and html.count('pfShortSummary(') == 3
