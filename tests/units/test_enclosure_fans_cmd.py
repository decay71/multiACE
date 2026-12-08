"""ACE_ENCLOSURE_FANS: the command the preflight stamps for the enclosure
fans. The real method on a stub; a print must never stop on it."""
import importlib

from . import harness as H


class FakeGcmd:
    def __init__(self, **params):
        self.params = params

    def get_float(self, name, default, minval=None, maxval=None):
        v = float(self.params.get(name, default))
        if minval is not None:
            v = max(minval, v)
        if maxval is not None:
            v = min(maxval, v)
        return v


class FakePurifier:
    def __init__(self, attached):
        self.attached = attached

    def get_status(self, eventtime):
        return {'power_detected': self.attached}


class FakeGcode:
    def __init__(self, fail=None):
        self.scripts = []
        self.fail = fail

    def run_script_from_command(self, script):
        if self.fail and self.fail in script:
            raise RuntimeError('refused')
        self.scripts.append(script)


class FakePrinter:
    def __init__(self, purifier):
        self.purifier = purifier

    def lookup_object(self, name, default=None):
        return self.purifier if name == 'purifier' else default


class FakeReactor:
    def monotonic(self):
        return 1.0


def _rig(purifier, fail=None):
    H.load_ace()
    A = importlib.import_module(H.PKG + '.ace')

    class Ace(object):
        cmd_ACE_ENCLOSURE_FANS = A.MultiAce.cmd_ACE_ENCLOSURE_FANS

        def __init__(self):
            self.printer = FakePrinter(purifier)
            self.gcode = FakeGcode(fail)
            self.reactor = FakeReactor()
            self.said = []
            self.warned = []

        def _t(self, key, **kw):
            return '%s %s' % (key, sorted(kw.items()))

        def log_always(self, msg):
            self.said.append(msg)

        def log_warn(self, msg):
            self.warned.append(msg)

    return Ace()


def test_sets_idle_and_both_fans():
    ace = _rig(FakePurifier(True))
    ace.cmd_ACE_ENCLOSURE_FANS(FakeGcmd(EXHAUST=60, INNER=30))
    assert ace.gcode.scripts == ['SET_PURIFIER_MODE MODE=0',
                                 'SET_PURIFIER FAN=exhaust SPEED=0.60',
                                 'SET_PURIFIER FAN=inner SPEED=0.30']
    assert 'msg.enclosure_fans_set' in ace.said[0]


def test_off_only_sets_idle():
    ace = _rig(FakePurifier(True))
    ace.cmd_ACE_ENCLOSURE_FANS(FakeGcmd(EXHAUST=0, INNER=0))
    assert ace.gcode.scripts == ['SET_PURIFIER_MODE MODE=0']


def test_no_enclosure_is_skipped():
    for purifier in (FakePurifier(False), None):
        ace = _rig(purifier)
        ace.cmd_ACE_ENCLOSURE_FANS(FakeGcmd(EXHAUST=60, INNER=0))
        assert ace.gcode.scripts == []
        assert 'msg.enclosure_fans_absent' in ace.said[0]


def test_a_refused_fan_command_does_not_raise():
    ace = _rig(FakePurifier(True), fail='FAN=exhaust')
    ace.cmd_ACE_ENCLOSURE_FANS(FakeGcmd(EXHAUST=60, INNER=0))
    assert 'msg.enclosure_fans_failed' in ace.warned[0]
