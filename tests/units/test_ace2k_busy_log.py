"""A follow start the unit refuses busy while nothing of the host runs on
the lane logs one line per episode with what the unit reports for the
lane, and the accepted start after it says how many refusals there were.
Field report 2026-12-04: one ace2k, 16 busy refusals on a lane stopped 34 s
before, only a power cycle of the unit cleared it; nothing in the log said
what held the lane.
"""
import importlib
import logging

from . import harness as H


def _link(answers):
    H.load_ace()
    L = importlib.import_module(H.PKG + '.ace_protocol_ace2k')

    class Link(L.Ace2kLink):
        def __init__(self):
            L.Ace2kLink.__init__(self, raw=None, clock=lambda: 100.0,
                                 label='0:1.3.3:1.0')
            self.answers = list(answers)
            self._sensors = (100.0, 0b1111)
            self._feed = (100.0, {'mode': bytes([0, 0, 0, 0]),
                                  'error': bytes([0, 0, 0, 0]),
                                  'seq': bytes([0, 0, 0, 0])})

        def _pump(self, timeout=0.0):
            pass

        def _stop_lane(self, lane):
            pass

        def _start(self, lane, mode, length_mm, speed_mm_s, free_tip=0):
            return self.answers.pop(0)

    return Link()


def _arm(link):
    return link._motion('start_feed_assist', {'index': 0}, 1)


def test_busy_episode_logs_once_and_the_count(caplog):
    link = _link([(None, 'busy')] * 3 + [(5, 'ok')])
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            assert _arm(link)['msg'] == 'FORBIDDEN'
        assert _arm(link)['code'] == 0
    busy = [r.getMessage() for r in caplog.records
            if 'refused busy' in r.getMessage()]
    assert len(busy) == 1
    assert 'lane 0' in busy[0] and 'mode idle' in busy[0]
    assert 'host: none' in busy[0]
    assert any('accepted after 3 busy refusal' in r.getMessage()
               for r in caplog.records)


def test_plain_start_logs_nothing(caplog):
    link = _link([(5, 'ok')])
    with caplog.at_level(logging.INFO):
        assert _arm(link)['code'] == 0
    assert not [r for r in caplog.records if 'busy' in r.getMessage()]
