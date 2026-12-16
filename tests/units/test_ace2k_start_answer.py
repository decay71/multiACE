"""ace2k_feed_start is not idempotent. A unit that took the block but
answered late got the start a second time and refused the copy as busy;
multiACE counted the first as failed ('unanswered', one attempt) or kept
retrying into the running follow (16x FORBIDDEN), and the print paused
although the unit was feeding (field report 2026-12-16, ace2k, multiACE
2.00). Now the start is sent once, a missing answer is looked up in the
next feed report, and a busy refusal of a follow start while the unit
already follows on that lane takes that follow over.
"""
import importlib
import logging

from . import harness as H


class _Dict(object):
    def has(self, name):
        return True

    def encode(self, name, **values):
        return (name, values)

    def constant(self, key, default=None):
        return default


def _link(xfer_answer=None, report=None, report_after=0.3):
    H.load_ace()
    L = importlib.import_module(H.PKG + '.ace_protocol_ace2k')

    class Link(L.Ace2kLink):
        def __init__(self):
            self.t = 100.0
            L.Ace2kLink.__init__(self, raw=None, clock=lambda: self.t,
                                 label='0:1.3.3:1.0')
            self.dictionary = _Dict()
            self.xfers = []
            self._sensors = (100.0, 0b1111)
            self._feed = (99.0, {'mode': bytes([0, 0, 0, 0]),
                                 'error': bytes([0, 0, 0, 0]),
                                 'seq': bytes([0, 0, 0, 0])})

        def _xfer(self, payload, want=None, timeout=None, again=True):
            self.xfers.append((payload, want, timeout, again))
            return xfer_answer

        def _pump(self, timeout=0.0):
            self.t += max(timeout, 0.2)
            if report is not None and self.t - 100.0 >= report_after:
                self._feed = (self.t, report)

        def _stop_lane(self, lane):
            pass

        def _check_stop_end(self, lane):
            pass

    return L, Link()


def _report(mode, seq, lane=0):
    m, s = [0, 0, 0, 0], [0, 0, 0, 0]
    m[lane], s[lane] = mode, seq
    return {'mode': bytes(m), 'error': bytes([0, 0, 0, 0]), 'seq': bytes(s)}


def test_start_is_sent_once_with_the_long_wait():
    L, link = _link(xfer_answer={'accepted': 1, 'reason': 0})
    seq, why = link._start(0, L.FEED_MODES['follow'], 0.0, 50.0)
    assert (seq, why) == (1, 'ok')
    assert len(link.xfers) == 1
    _payload, want, timeout, again = link.xfers[0]
    assert want == 'ace2k_feed_start_response'
    assert timeout == L.FEED_START_TIMEOUT and again is False


def test_missing_answer_but_report_names_the_start(caplog):
    L, link = _link(report=_report(8, 1))
    with caplog.at_level(logging.INFO):
        seq, why = link._start(0, L.FEED_MODES['follow'], 0.0, 50.0)
    assert (seq, why) == (1, 'ok')
    assert link._lane_seq[0] == 1
    assert any('taken as accepted' in r.getMessage() for r in caplog.records)


def test_missing_answer_and_report_names_another_start():
    L, link = _link(report=_report(0, 0))
    assert link._start(0, L.FEED_MODES['follow'], 0.0, 50.0) == (
        None, 'unanswered')


def test_missing_answer_and_no_report_at_all():
    L, link = _link(report=None)
    assert link._start(0, L.FEED_MODES['follow'], 0.0, 50.0) == (
        None, 'unanswered')


def test_busy_follow_start_takes_over_the_running_follow(caplog):
    L, link = _link(xfer_answer={'accepted': 0, 'reason': 1})
    link._feed = (100.0, _report(8, 7))
    with caplog.at_level(logging.INFO):
        reply = link._motion('start_feed_assist', {'index': 0}, 1)
    assert reply['code'] == 0
    assert link._follow[0] == 7 and link._lane_seq[0] == 7
    assert any('taken over' in r.getMessage() for r in caplog.records)


def test_busy_follow_start_on_an_idle_lane_stays_forbidden():
    L, link = _link(xfer_answer={'accepted': 0, 'reason': 1})
    link._feed = (100.0, _report(0, 3))
    reply = link._motion('start_feed_assist', {'index': 0}, 1)
    assert reply['msg'] == 'FORBIDDEN'
    assert 0 not in link._follow
