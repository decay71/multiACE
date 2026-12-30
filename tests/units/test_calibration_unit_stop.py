"""Calibration on units that report their moves (ace2k, CFS Nano).

Field case 2026-12-16 (ace2k): every 100 mm calibration step ended
'blocked after 0 mm', the calibration counted the commanded steps up to
the limit and failed with 'not reached before feed limit'. Now an ended
feed is read from the unit's report: its measured distance is booked,
and a feed the unit stopped itself ends the calibration with the reason.
The ace2k also reports the distance of a running feed from its lane
encoder, so it calibrates in one move like the CFS Nano.
"""
import importlib

from . import harness as H


def _rig():
    A = H.load_ace()

    class Ace(object):
        _calibration_motion = A.MultiAce._calibration_motion
        _calibration_unit_feed_end = A.MultiAce._calibration_unit_feed_end
    ace = Ace()
    ace._calibration = {'ace': 0}
    ace._info_per_ace = {0: {}}
    return ace


def _report(ace, seq, mm, running=False, stop=None, why=None, kind='feed'):
    m = {'seq': seq, 'slot': 0, 'kind': kind, 'mm': mm, 'running': running}
    if stop:
        m['stop'] = stop
    if why:
        m['why'] = why
    ace._info_per_ace[0] = {'motion': m}


def test_ended_feed_carries_distance_and_reason():
    ace = _rig()
    mv = {'motion_seq0': 4}
    _report(ace, 5, 0.0, stop='blocked', why='blocked')
    end = ace._calibration_unit_feed_end(0, mv)
    assert end['mm'] == 0.0 and end['stop'] == 'blocked'


def test_running_older_or_other_moves_are_not_an_end():
    ace = _rig()
    mv = {'motion_seq0': 4}
    _report(ace, 5, 120.0, running=True)
    assert ace._calibration_unit_feed_end(0, mv) is None
    _report(ace, 4, 900.0, stop='distance')
    assert ace._calibration_unit_feed_end(0, mv) is None
    _report(ace, 5, 50.0, kind='retract')
    assert ace._calibration_unit_feed_end(0, mv) is None
    # a move without a recorded start seq (units without reports)
    _report(ace, 5, 50.0, stop='blocked')
    assert ace._calibration_unit_feed_end(0, {}) is None


def test_ace2k_calibrates_in_one_move():
    H.load_ace()
    L = importlib.import_module(H.PKG + '.ace_protocol_ace2k')
    assert L.AceProtocolAce2k.CAPS_STATIC['calibration_feed'] == 'single'


def _link():
    H.load_ace()
    L = importlib.import_module(H.PKG + '.ace_protocol_ace2k')

    class Link(L.Ace2kLink):
        def __init__(self):
            self.t = 100.0
            L.Ace2kLink.__init__(self, raw=None, clock=lambda: self.t,
                                 label='0:1.3.3:1.0')
    return Link()


def _job(link, done=0.0):
    return {'kind': 'feed', 'slot': 1, 'target': 3000.0, 'done': done,
            'speed': 60.0, 'mseq': 7, 't0': 100.0, 'piece': 2000.0,
            'enc0': 5000}


def test_running_motion_adds_the_encoder_distance():
    link = _link()
    job = _job(link)
    link._enc = (101.0, [0, 5000 + 65000, 0, 0])
    link.t = 101.2
    m = link._running_motion(job)
    assert m['running'] and m['mm'] == 65.0
    # booked pieces plus the running one, capped at the piece
    job['done'] = 2000.0
    link._enc = (140.0, [0, 5000 + 2500000, 0, 0])
    link.t = 140.1
    assert link._running_motion(job)['mm'] == 4000.0


def test_running_motion_without_a_new_reading_keeps_the_booked_distance():
    link = _link()
    job = _job(link, done=12.0)
    link._enc = (99.0, [0, 9999999, 0, 0])   # read before the piece started
    link.t = 99.5
    assert link._running_motion(job)['mm'] == 12.0
    job['enc0'] = None
    link._enc = (101.0, [0, 9999999, 0, 0])
    link.t = 101.1
    assert link._running_motion(job)['mm'] == 12.0
