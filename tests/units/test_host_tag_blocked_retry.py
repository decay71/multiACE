"""An insert load the ace2k ends 'blocked' is tried again every 5 s for
up to 30 s."""
import importlib

from . import harness as H


def _rig(ends, gate_after=1):
    H.load_ace()
    A = importlib.import_module(H.PKG + '.ace')
    M = A.MultiAce

    class R(object):
        t = 0.0

        def monotonic(self):
            return self.t

        def pause(self, until):
            self.t = max(self.t, until)

    class Ace(object):
        HOST_TAG_BLOCKED_RETRY_S = M.HOST_TAG_BLOCKED_RETRY_S
        HOST_TAG_BLOCKED_WINDOW_S = M.HOST_TAG_BLOCKED_WINDOW_S
        _host_tag_read = M._host_tag_read

        def __init__(self):
            self.reactor = R()
            self.calls, self.logs = [], []
            self._gate_status_per_ace = {0: [gate_after] * 4}

        def _host_tag_read_once(self, idx, slot, load, manual):
            self.calls.append((idx, slot, load))
            self._host_tag_last_end = ends[min(len(self.calls), len(ends)) - 1]
            return self._host_tag_last_end == 'read', 'x'

        def _t(self, key, **kw):
            return key

        def _disp(self, n):
            return n + 1

        def log_always(self, m):
            self.logs.append(m)

        log_warn = log_always
    return A, Ace()


def test_blocked_insert_load_is_tried_again():
    A, a = _rig(['blocked', 'read'])
    ok, _ = a._host_tag_read(0, 2, load=True)
    assert ok and len(a.calls) == 2
    assert a.reactor.t >= 5.0
    assert 'msg.host_tag_blocked_retry' in a.logs


def test_retries_every_5_s_until_it_grips():
    A, a = _rig(['blocked', 'blocked', 'blocked', 'read'])
    ok, _ = a._host_tag_read(0, 2, load=True)
    assert ok and len(a.calls) == 4
    assert a.reactor.t == 15.0


def test_gives_up_after_30_s():
    A, a = _rig(['blocked'])
    ok, _ = a._host_tag_read(0, 2, load=True)
    assert not ok and len(a.calls) == 7
    assert a.reactor.t == 30.0
    assert a.logs[-1] == 'msg.host_tag_blocked_gave_up'


def test_no_retry_for_the_read_button_or_an_emptied_slot():
    A, a = _rig(['blocked'])
    a._host_tag_read(0, 2, load=False)
    assert len(a.calls) == 1
    A, a = _rig(['blocked'], gate_after=0)
    a._host_tag_read(0, 2, load=True)
    assert len(a.calls) == 1
