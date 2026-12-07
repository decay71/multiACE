"""Every follow stop is measured: acknowledgement of the stop and the time
to the follow's end event. Deviations get one line each, a summary every
10 min. Background: a field report of a lane the unit kept busy after a
stop (ace2k issue 30); the measurement shows in normal prints whether a
stop goes unacknowledged or its end event is late or missing.
"""
import importlib
import logging

from . import harness as H


def _link(took=True):
    H.load_ace()
    L = importlib.import_module(H.PKG + '.ace_protocol_ace2k')
    clock = {'t': 100.0}

    class Link(L.Ace2kLink):
        def __init__(self):
            L.Ace2kLink.__init__(self, raw=None, clock=lambda: clock['t'],
                                 label='0:1.3.3:1.0')
            self._sensors = (100.0, 0b1111)
            self._feed = (100.0, {'mode': bytes([8, 0, 0, 0])})
            self.events = []

        def _stop_lane(self, lane):
            return took

        def _pump(self, timeout=0.0):
            clock['t'] += timeout

        def _work_events(self):
            for ev in self.events:
                self._on_event(ev)
            self.events = []

        def _start(self, lane, mode, length_mm, speed_mm_s, free_tip=0):
            self._check_stop_end(lane)
            return 9, 'ok'

    return Link(), L, clock


def _stopped(lane, seq, L):
    kind = [k for k, v in L.KIND_NAMES.items() if v == 'stopped'][0]
    return {'lane': lane, 'kind': kind, 'seq': seq, 'filament_um': 0}


def _msgs(caplog):
    return [r.getMessage() for r in caplog.records]


def test_stop_with_its_end_event_in_time_logs_nothing(caplog):
    link, L, clock = _link()
    link._follow[0] = 7
    link.events = [_stopped(0, 7, L)]
    with caplog.at_level(logging.INFO):
        link._stop_follow(0)
    assert not [m for m in _msgs(caplog) if 'follow stop' in m]
    assert link._stop_stats['n'] == 1 and len(link._stop_stats['lat']) == 1


def test_unacknowledged_stop_and_late_event(caplog):
    link, L, clock = _link(took=None)
    link._follow[0] = 7
    with caplog.at_level(logging.INFO):
        link._stop_follow(0)
        clock['t'] += 1.0
        link._on_event(_stopped(0, 7, L))
    m = _msgs(caplog)
    assert any('did not acknowledge' in x for x in m)
    assert any('came 1.30 s after the stop' in x for x in m)


def test_missing_end_event_found_at_next_start(caplog):
    link, L, clock = _link()
    link._follow[0] = 7
    with caplog.at_level(logging.INFO):
        link._stop_follow(0)
        clock['t'] += 30.0
        link._feed = (clock['t'], {'mode': bytes([8, 0, 0, 0])})
        link._start_follow(0)
    assert any('no end event' in x and 'mode following' in x
               for x in _msgs(caplog))
    assert link._stop_stats['missing'] == 1


def test_summary_every_ten_minutes(caplog):
    link, L, clock = _link()
    with caplog.at_level(logging.INFO):
        link._stop_summary(clock['t'])
        link._follow[0] = 7
        link.events = [_stopped(0, 7, L)]
        link._stop_follow(0)
        link._stop_summary(clock['t'] + 601)
    assert any('follow stops 10 min: 1' in x for x in _msgs(caplog))
    assert link._stop_stats['n'] == 0
