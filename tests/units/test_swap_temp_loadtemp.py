"""_get_swap_temp of ace_swap.py: the tipform loadtemp goes before the DB
load temp, the same chain the load runs on. Real method on stubs.

Issue #306: at print start (heater target 140) the preheat and the wipe
around a load went to the DB temp (Generic PLA 250) while the load itself
ran at loadtemp 215."""
import importlib

from . import harness as H


class PTC:
    def get_status(self, eventtime=None):
        return {'filament_vendor': ['Generic'] * 4,
                'filament_type': ['PLA'] * 4,
                'filament_sub_type': ['Basic'] * 4}


class DB:
    def __init__(self, load):
        self.load = load

    def get_load_temp(self, v, t, s):
        return self.load

    def get_is_soft(self, v, t, s):
        return False


class Heater:
    def __init__(self, target):
        self.target_temp = target


class Extruder:
    def __init__(self, target):
        self.heater = Heater(target)

    def get_heater(self):
        return self.heater


class Printer:
    def __init__(self, load, target):
        self.objs = {'print_task_config': PTC(),
                     'filament_parameters': DB(load),
                     'extruder': Extruder(target)}

    def lookup_object(self, name, default=None):
        return self.objs.get(name, default)


def _ace(load=250, target=140, loadtemp=None, raises=False):
    H.load_ace()
    S = importlib.import_module(H.PKG + '.ace_swap')

    class Ace(object):
        _get_swap_temp = S.SwapMixin._get_swap_temp
        swap_default_temp = 250

        def tipform_load_temp_for(self, head, soft=False):
            if raises:
                raise RuntimeError('boom')
            return loadtemp
    ace = Ace()
    ace.printer = Printer(load, target)
    return ace


def test_no_loadtemp_keeps_db_at_print_start():
    assert _ace()._get_swap_temp(0) == 250


def test_loadtemp_wins_at_print_start():
    assert _ace(loadtemp=215)._get_swap_temp(0) == 215


def test_loadtemp_floor():
    assert _ace(loadtemp=160)._get_swap_temp(0) == 175


def test_cap_at_print_target_still_applies():
    # print target below the loadtemp: hold at the print target
    assert _ace(target=210, loadtemp=215)._get_swap_temp(0) == 210
    assert _ace(target=220)._get_swap_temp(0) == 220


def test_loadtemp_below_print_target_is_kept():
    # the load runs at 215 as well, the swap is isothermal
    assert _ace(target=220, loadtemp=215)._get_swap_temp(0) == 215


def test_lookup_error_falls_back_to_db():
    assert _ace(raises=True)._get_swap_temp(0) == 250
