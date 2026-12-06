"""ACE_EJECT winds a spool out of its slot in short steps until the
slot's input gate reads empty, then pulls eject_pull mm more. A head fed
from the slot is unloaded first; a head holding filament that may come
from the slot without a stamp blocks the eject."""
import importlib

import pytest

from . import harness as H


class _Err(Exception):
    pass


def _rig(empty_after=3, head_source=None, unload_ok=True, mode='multi',
         stray=False):
    H.load_ace()
    A = importlib.import_module(H.PKG + '.ace')
    M = A.MultiAce

    class Reactor(object):
        t = 0.0

        def monotonic(self):
            return self.t

        def pause(self, until):
            self.t = max(self.t, until)

    class Sensor(object):
        def get_status(self, _):
            return {'filament_detected': stray}

    class Printer(object):
        def lookup_object(self, name, default=None):
            if name.startswith('filament_motion_sensor'):
                return Sensor()
            return default

    class Gcode(object):
        def __init__(self, ace):
            self.ace = ace

        def run_script_from_command(self, line):
            self.ace.scripts.append(line)
            if line.startswith('ACE_UNLOAD_HEAD'):
                h = int(line.split('=')[1])
                self.ace._last_unload_ok = unload_ok
                if unload_ok:
                    self.ace._head_source[h] = None

    class Ace(object):
        EJECT_STEP_MM = M.EJECT_STEP_MM
        EJECT_GATE_WAIT = M.EJECT_GATE_WAIT
        EJECT_EXTRA_MM = M.EJECT_EXTRA_MM
        _eject_gate = M._eject_gate
        _eject_heads_for = M._eject_heads_for
        _eject_unmapped_head = M._eject_unmapped_head
        _eject_one = M._eject_one
        EJECT_STUCK_ENDS = M.EJECT_STUCK_ENDS
        EJECT_QUIET_BELOW_MM = M.EJECT_QUIET_BELOW_MM
        _eject_wait_gate = M._eject_wait_gate
        _eject_pull_steps = M._eject_pull_steps
        _eject_pull_continuous = M._eject_pull_continuous
        _eject_continuous_ok = M._eject_continuous_ok
        _eject_prepare = M._eject_prepare
        _eject_finish = M._eject_finish
        _eject_cap = M._eject_cap
        _eject_pull_parallel = M._eject_pull_parallel
        _eject_unit_parallel = M._eject_unit_parallel
        _unload_all_cancel = False
        reports = False
        v2 = False

        def __init__(self):
            self.reactor = Reactor()
            self.printer = Printer()
            self.gcode = Gcode(self)
            self.scripts, self.retracts, self.logs = [], [], []
            self.sent, self.report = [], None
            self._connected_per_ace = {0: True}
            self._gate_status_per_ace = {0: [A.GATE_AVAILABLE] * 4}
            self._head_source = {0: None, 1: None, 2: None, 3: None}
            self._head_source.update(head_source or {})
            self._bg_staged = {}
            self._ace_mode = mode
            self._last_unload_ok = True

        def _t(self, key, **kw):
            return key

        def _disp(self, n):
            return n + 1

        def _ace_error(self, gcmd, msg, code=None):
            return _Err(msg)

        def log_always(self, m):
            self.logs.append(m)

        log_error = log_always
        log_warn = log_always

        def head_uses_ace(self, h):
            return True

        def head_ace_for(self, h):
            return h

        def _head_filament_present(self, sensor, head=None):
            return sensor.get_status(0)['filament_detected']

        def get_retract_speed(self, ace):
            return 80

        def get_load_length(self, ace, slot):
            return 1000

        def _unit_reports_moves(self, idx):
            return self.reports

        def _cap(self, idx, name):
            return self.v2 if name == 'v2_command_set' else False

        def wait_ace_ready_on(self, idx):
            pass

        def _move_report_seq(self, idx, slot):
            return 0

        def _move_report(self, idx, slot):
            return self.report

        def _retract(self, slot, length, speed, head=None, ace=None):
            self.retracts.append(length)
            if (empty_after is not None
                    and len(self.retracts) >= empty_after):
                self._gate_status_per_ace[0][slot] = A.GATE_EMPTY

    return A, Ace()


def test_steps_until_empty_then_pull():
    A, a = _rig(empty_after=3)
    assert a._eject_one(None, 0, 1, 50) is True
    assert a.retracts == [80, 80, 80, 50]
    assert a.logs[-1] == 'msg.eject_done'


def test_already_empty_does_nothing():
    A, a = _rig()
    a._gate_status_per_ace[0][2] = A.GATE_EMPTY
    assert a._eject_one(None, 0, 2, 50) is True
    assert a.retracts == []


def test_gives_up_at_the_cap():
    A, a = _rig(empty_after=None)
    assert a._eject_one(None, 0, 0, 50) is False
    assert sum(a.retracts) == 1300
    assert a.logs[-1] == 'msg.eject_stuck'


def test_fed_head_is_unloaded_first():
    A, a = _rig(empty_after=1,
                head_source={2: {'ace_index': 0, 'slot': 3}})
    assert a._eject_one(None, 0, 3, 0) is True
    assert a.scripts == ['ACE_UNLOAD_HEAD HEAD=2']
    assert a.retracts == [80]


def test_failed_unload_stops_the_eject():
    A, a = _rig(head_source={1: {'ace_index': 0, 'slot': 1}},
                unload_ok=False)
    with pytest.raises(_Err):
        a._eject_one(None, 0, 1, 50)
    assert a.retracts == []


def test_unmapped_loaded_head_blocks():
    A, a = _rig(stray=True)
    with pytest.raises(_Err):
        a._eject_one(None, 0, 2, 50)
    assert a.retracts == []


def test_not_connected_refuses():
    A, a = _rig()
    a._connected_per_ace[0] = False
    with pytest.raises(_Err):
        a._eject_one(None, 0, 0, 50)


def _cont(A, a, ends=None, empty_at=None, mm=0):
    """A unit that reports its moves: the unwind runs until `empty_at`
    seconds (gate empties) or ends itself at once with reason `ends`."""
    a.reports = True

    def tipform_send(idx, req, timeout):
        a.sent.append(req['method'])
        if ends is not None:
            a.report = {'kind': 'retract', 'seq': 1, 'running': False,
                        'stop': ends, 'mm': mm}
        else:
            a.report = {'kind': 'retract', 'seq': 1, 'running': True,
                        'mm': 0}
        return {'code': 0}

    def send_request_to(idx, req, cb):
        a.sent.append(req['method'])
        if req['method'] == 'stop_unwind_filament':
            a.report = {'kind': 'retract', 'seq': 1, 'running': False,
                        'stop': 'stopped', 'mm': mm}
    a._tipform_send = tipform_send
    a._tipform_rejected = lambda r: False
    a.send_request_to = send_request_to
    if empty_at is not None:
        real = a.reactor.pause

        def pause(until):
            real(until)
            if a.reactor.t >= empty_at:
                a._gate_status_per_ace[0][1] = A.GATE_EMPTY
        a.reactor.pause = pause


def test_continuous_stops_when_gate_empties():
    A, a = _rig(empty_after=None)
    _cont(A, a, empty_at=10.0, mm=760)
    assert a._eject_one(None, 0, 1, 50) is True
    assert a.sent == ['unwind_filament', 'stop_unwind_filament']
    assert a.retracts == [50]
    assert a.logs[-1] == 'msg.eject_done'


def test_continuous_end_stuck_in_inlet_stops_at_once():
    A, a = _rig(empty_after=None)
    _cont(A, a, ends='unload_incomplete', mm=44)
    t0 = a.reactor.t
    assert a._eject_one(None, 0, 1, 50) is False
    assert a.reactor.t - t0 <= M_GATE_WAIT + 1
    assert a.sent == ['unwind_filament']
    assert a.retracts == []
    assert a.logs[-1] == 'msg.eject_end_at_inlet'


def test_end_already_at_inlet_says_nothing_on_the_console():
    # under 10 mm the end sat behind the wheel before the eject: the slot
    # stays occupied, klippy.log has it, no amber line
    A, a = _rig(empty_after=None)
    _cont(A, a, ends='unload_incomplete', mm=4)
    assert a._eject_one(None, 0, 1, 50) is False
    assert 'msg.eject_end_at_inlet' not in a.logs


M_GATE_WAIT = 2.5


class _Gcmd(object):
    def __init__(self, **kw):
        self.kw = kw

    def get_int(self, name, default=None, **_):
        return int(self.kw.get(name, default))

    def get_command(self):
        return 'ACE_EJECT'


def _lockable(A, a, locked):
    M = A.MultiAce
    a._eject_lock = {k: True for k in locked}
    a._eject_locked = M._eject_locked.__get__(a)
    a._eject_blocked_by_print = lambda gcmd: False
    a.eject_pull = 50
    a._ace_devices = ['/dev/x']
    a.ejected = []
    a.log_warn = a.logs.append
    a._eject_one = lambda gcmd, ace, slot, pull: a.ejected.append(
        (ace, slot)) or True
    return M


def test_locked_slot_is_not_ejected():
    A, a = _rig()
    M = _lockable(A, a, ['0_1'])
    M.cmd_ACE_EJECT(a, _Gcmd(ACE=0, SLOT=1))
    assert a.ejected == []
    assert a.logs[-1] == 'msg.eject_locked'
    M.cmd_ACE_EJECT(a, _Gcmd(ACE=0, SLOT=2))
    assert a.ejected == [(0, 2)]


def test_eject_all_skips_locked_slots():
    A, a = _rig()
    M = _lockable(A, a, ['0_0', '0_3'])
    M.cmd_ACE_EJECT_ALL(a, _Gcmd())
    assert a.ejected == [(0, 1), (0, 2)]


def test_force_ejects_a_locked_slot():
    A, a = _rig()
    M = _lockable(A, a, ['0_1'])
    M.cmd_ACE_EJECT(a, _Gcmd(ACE=0, SLOT=1, FORCE=1))
    assert a.ejected == [(0, 1)]


def _par(A, a, empty_at, ends=None):
    """ace2k-like unit, lanes at once: lane s empties at empty_at[s]
    seconds; a lane in `ends` ends itself at once with that reason."""
    a.reports = True
    ends = ends or {}
    a.reports_by = {}
    a._move_report_seq = lambda idx, slot: 0
    a._move_report = lambda idx, slot: a.reports_by.get(slot)

    def tipform_send(idx, req, timeout):
        sl = req['params']['index']
        a.sent.append((req['method'], sl, a.reactor.t))
        if sl in ends:
            a.reports_by[sl] = {'kind': 'retract', 'seq': 1,
                                'running': False, 'stop': ends[sl], 'mm': 30}
        else:
            a.reports_by[sl] = {'kind': 'retract', 'seq': 1, 'running': True,
                                'mm': 0}
        return {'code': 0}

    def send_request_to(idx, req, cb):
        sl = req['params']['index']
        a.sent.append((req['method'], sl, a.reactor.t))
        if req['method'] == 'stop_unwind_filament':
            a.reports_by[sl] = {'kind': 'retract', 'seq': 1,
                                'running': False, 'stop': 'stopped',
                                'mm': 700 + sl}
    a._tipform_send = tipform_send
    a._tipform_rejected = lambda r: False
    a.send_request_to = send_request_to
    real = a.reactor.pause

    def pause(until):
        real(until)
        for sl, t in empty_at.items():
            if a.reactor.t >= t:
                a._gate_status_per_ace[0][sl] = A.GATE_EMPTY
    a.reactor.pause = pause


def test_parallel_lanes_start_together_and_stop_one_by_one():
    A, a = _rig(empty_after=None)
    _par(A, a, {0: 5.0, 2: 12.0, 3: 8.0})
    failed = a._eject_unit_parallel(None, 0, [0, 2, 3], 50)
    assert failed == []
    starts = [(sl, t) for m, sl, t in a.sent if m == 'unwind_filament']
    assert [sl for sl, _ in starts] == [0, 2, 3]
    assert max(t for _, t in starts) - min(t for _, t in starts) < 0.01
    stops = [(sl, t) for m, sl, t in a.sent if m == 'stop_unwind_filament']
    assert [sl for sl, _ in stops] == [0, 3, 2]
    assert stops[0][1] < 6 and stops[2][1] >= 12
    assert a.retracts == [50, 50, 50]


def test_parallel_stuck_lane_fails_others_finish():
    A, a = _rig(empty_after=None)
    _par(A, a, {0: 5.0, 1: 6.0}, ends={3: 'unload_incomplete'})
    assert a._eject_unit_parallel(None, 0, [0, 1, 3], 50) == [3]
    assert 'msg.eject_end_at_inlet' in a.logs
    assert a.retracts == [50, 50]


def test_eject_all_runs_ace2k_lanes_in_parallel():
    A, a = _rig(empty_after=None)
    M = A.MultiAce
    a._eject_lock = {'0_1': True}
    a._eject_locked = M._eject_locked.__get__(a)
    a._eject_blocked_by_print = lambda gcmd: False
    a.eject_pull = 50
    a._ace_devices = ['/dev/x']
    seen = []
    a._eject_unit_parallel = lambda g, ace, slots, pull: seen.append(
        (ace, slots)) or []
    a._cap = lambda idx, name: True if name == 'lanes_concurrent' else False
    a.reports = True
    M.cmd_ACE_EJECT_ALL(a, _Gcmd())
    assert seen == [(0, [0, 2, 3])]


def test_fresh_ace2k_counts_as_reporting_before_its_first_move():
    A, a = _rig()
    M = A.MultiAce
    a._info_per_ace = {0: {'slots': [{}, {}, {}, {}]}}
    a._cap = lambda idx, name: name == 'move_reports'
    assert M._unit_reports_moves(a, 0) is True
    a._cap = lambda idx, name: False
    assert M._unit_reports_moves(a, 0) is False


def test_eject_all_of_one_mmu_only():
    A, a = _rig()
    M = _lockable(A, a, [])
    a._ace_devices = ['/dev/x', '/dev/y']
    a._connected_per_ace = {0: True, 1: True}
    a._gate_status_per_ace[1] = [A.GATE_AVAILABLE] * 4
    M.cmd_ACE_EJECT_ALL(a, _Gcmd(ACE=1))
    assert a.ejected == [(1, 0), (1, 1), (1, 2), (1, 3)]
