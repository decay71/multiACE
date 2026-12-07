"""unload_probe_speed sets the speed of the short first retract of an
unload (the tip leaving the head). 0 = the unit's retract speed."""
import importlib

from . import harness as H


def _ace(probe, retract=80, per_ace=None):
    H.load_ace()
    A = importlib.import_module(H.PKG + '.ace')
    M = A.MultiAce

    class Ace(object):
        get_retract_speed = M.get_retract_speed
        get_unload_probe_speed = M.get_unload_probe_speed

    a = Ace()
    a.retract_speed = retract
    a.unload_probe_speed = probe
    a._ace_section_retract_speed = per_ace or {}
    return a


def test_zero_falls_back_to_retract_speed():
    assert _ace(0).get_unload_probe_speed(0) == 80


def test_zero_follows_per_unit_retract_speed():
    assert _ace(0, per_ace={1: 60}).get_unload_probe_speed(1) == 60


def test_set_value_wins():
    assert _ace(25, per_ace={1: 60}).get_unload_probe_speed(1) == 25


def test_shipped_cfg_names_the_option():
    import os
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    cfg = open(os.path.join(root, 'multiace', 'config', 'extended',
                            'ace.cfg')).read()
    assert '#unload_probe_speed: 0' in cfg
