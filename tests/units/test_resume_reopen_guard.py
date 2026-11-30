"""RESUME reopens a failed unit, the idle reconnect or the recovery ladder
may be opening the same unit at that moment (PR #227 review, reproduced
on main with a normal cable): two opens at once left two readers, two
writers and two transports. The resume path now holds the same per-unit
guard, waits for a running open and reopens only if the unit is still
down, so a failed reconnect still ends in the comms-loss pause."""
import importlib
import types

from . import harness as H


class _Reactor(object):
    def __init__(self, on_pause=None):
        self.now = 100.0
        self.on_pause = on_pause

    def monotonic(self):
        return self.now

    def pause(self, until):
        self.now = max(self.now, until)
        if self.on_pause:
            self.on_pause(self.now)


def _stub(reconnecting, other_result=None, finish_at=101.0):
    H.load_ace()
    A = importlib.import_module(H.PKG + '.ace')
    s = types.SimpleNamespace()
    s.RESUME_REOPEN_WAIT_S = A.MultiAce.RESUME_REOPEN_WAIT_S
    s._serial_failed_per_ace = {0: True}
    s._reconnecting_per_ace = {0: reconnecting}
    s.opens = []
    s.pauses = []
    s.guard_during_open = []

    def _other_finishes(now):
        # the other path's open ends at finish_at
        if s._reconnecting_per_ace.get(0) and now >= finish_at:
            s._reconnecting_per_ace[0] = False
            if other_result:
                s._serial_failed_per_ace[0] = False
    s.reactor = _Reactor(_other_finishes)

    def _open_ace(idx, on_ready=None):
        s.guard_during_open.append(s._reconnecting_per_ace.get(idx))
        s.opens.append(idx)
        return False
    s._open_ace = _open_ace
    s._rearm_fa_after_reconnect = lambda i: None
    s._raw = lambda n: n
    s._disp = lambda n: n + 1
    s.log_always = lambda m: None
    s.log_error = lambda m: None
    s._comms_loss_feeds = lambda idx: {0}
    s._schedule_comms_pause = lambda idx, feeds: s.pauses.append(idx)
    run = types.MethodType(A.MultiAce._reopen_failed_aces_on_resume, s)
    return s, run


def test_resume_holds_the_guard_while_it_opens():
    s, run = _stub(False)
    run()
    assert s.opens == [0]
    assert s.guard_during_open == [True]      # the idle tick sees it busy
    assert s._reconnecting_per_ace[0] is False
    assert s.pauses == [0]                    # still down -> comms pause


def test_resume_waits_for_a_running_reconnect_that_succeeds():
    s, run = _stub(True, other_result=True)
    run()
    assert s.opens == []                      # no second open
    assert s.pauses == []


def test_resume_reopens_after_a_running_reconnect_failed():
    # the caveat from the review: a failed idle reconnect schedules no
    # pause, so the resume must still try and then pause
    s, run = _stub(True, other_result=False)
    run()
    assert s.opens == [0]
    assert s.pauses == [0]


def test_resume_leaves_a_long_open_to_the_other_path():
    s, run = _stub(True, other_result=False, finish_at=1e9)
    run()
    assert s.opens == []
