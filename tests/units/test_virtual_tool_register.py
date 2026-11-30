"""T4.. are registered at klippy:connect, after every config section: a
stock macro that already holds the name keeps it, no halt."""
import importlib

from . import harness as H


def test_taken_names_are_left_to_the_stock_macros():
    H.load_ace()
    A = importlib.import_module(H.PKG + '.ace')

    class G(object):
        def __init__(self):
            self.cmds = {'T4': 'macro', 'T5': 'macro'}

        def register_command(self, name, fn, desc=None):
            if name in self.cmds:
                raise Exception('gcode command %s already registered' % name)
            self.cmds[name] = fn

    class Ace(object):
        cmd_ACE_TOOL_virtual = None

    a = Ace()
    a.gcode = G()
    A.MultiAce._register_virtual_tools(a)
    assert a.gcode.cmds['T4'] == 'macro'
    assert 'T6' in a.gcode.cmds and 'T%d' % A.VIRTUAL_TOOL_MAX in a.gcode.cmds
