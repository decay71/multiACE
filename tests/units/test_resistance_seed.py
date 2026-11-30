"""The first reads of a measuring point only learn its baseline, also
above RESISTANCE_WARN_ABS (machines whose healthy loads read high)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..',
                                'multiace', 'klipper'))
from tests.units import harness  # noqa: E402,F401
from extras import ace_resistance as R  # noqa: E402


class _Ace(R.ResistanceMixin):
    def __init__(self):
        self._coil_baseline = {}
        self._coil_seed_n = {}
        self._resistance_strikes = {}
        self._resistance_head_strikes = {}
        self._resistance_lane_ok = {}
        self._resistance_head_ok = {}
        self._resistance_lane_head = {}
        self._resistance_paused_lanes = set()
        self._resistance_paused_heads = set()
        self._resistance_pause_source_head = {}
        self.resistance_pause = False
        self.printer = None
        self.reactor = None

    def _t(self, k, **kw):
        return k

    def _disp(self, n):
        return n + 1

    def _raw(self, n):
        return n

    def log_always(self, m):
        pass

    def _ace_event(self, *a, **kw):
        pass


def test_high_healthy_machine_learns_and_stays_quiet():
    a = _Ace()
    verdicts = [a._resistance_note('phase3', 0, 0, 0, d)[0]
                for d in (22000, 25000, 19000, 24000, 21000, 26000)]
    assert verdicts == ['ok'] * 6
    assert not a._resistance_strikes


def test_after_seeding_a_doubling_is_suspect():
    a = _Ace()
    for d in (20000, 21000, 19000):
        a._resistance_note('phase3', 0, 0, 0, d)
    assert a._resistance_note('phase3', 0, 0, 0, 60000)[0] == 'suspect'


def test_low_machine_unchanged_after_seeding():
    a = _Ace()
    for d in (5000, 5200, 4800):
        a._resistance_note('phase3', 0, 0, 0, d)
    assert a._resistance_note('phase3', 0, 0, 0, 16000)[0] == 'suspect'


def test_disagreeing_seed_reads_learn_nothing_and_never_strike():
    a = _Ace()
    for d in (18000, 45000, 22000, 50000, 19000):
        assert a._resistance_note('phase3', 0, 0, 0, d)[0] == 'ok'
    assert not a._resistance_strikes and not a._resistance_head_strikes
    assert not a._coil_baseline


def test_unsettled_lane_settles_once_three_reads_agree():
    a = _Ace()
    for d in (18000, 45000, 20000, 21000, 19500):
        a._resistance_note('phase3', 0, 0, 0, d)
    base = list(a._coil_baseline.values())
    assert base and 19000 < base[0] < 21000
    assert a._resistance_note('phase3', 0, 0, 0, 50000)[0] == 'suspect'


def test_noisy_point_is_not_held_to_the_spread():
    a = _Ace()
    for d in (2000, 9000, 20000):
        a._resistance_note('phase3', 0, 0, 0, d, noisy=True)
    assert a._coil_baseline
