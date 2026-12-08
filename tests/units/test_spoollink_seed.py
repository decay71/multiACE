"""SpoolLink seed: a bound Spoolman spool reaches the resolver even when
no identity push happens (after a restart, or when the slot was bound
after the load). Issue #302. The real _spoollink_seed_tick on a stub."""
import importlib

from . import harness as H


class FakeReactor:
    def __init__(self):
        self.t = 100.0

    def monotonic(self):
        return self.t


def _rig():
    H.load_ace()
    SP = importlib.import_module(H.PKG + '.ace_spool')

    class Ace(object):
        _spoollink_seed_tick = SP.SpoolMixin._spoollink_seed_tick

        def __init__(self):
            self.reactor = FakeReactor()
            self._spoollink_sent = {}
            self._spoollink_seed_tried = {}
            self._spoollink_seed_ts = 0.
            self.active = True
            self.smid = {0: 1}
            self.ptc = {0: 0, 1: 0, 2: 0, 3: 0}
            self.mmu_heads = {0, 1, 2, 3}
            self._head_source = {0: {'ace_index': 0, 'slot': 0}}
            self.feeding = set()
            self.sends = []
            self.send_ok = True

        def _spoollink_active(self):
            return self.active

        def _spoollink_smid_for(self, head):
            return self.smid.get(head, 0)

        def _ptc_spool_id_for(self, head):
            return self.ptc.get(head, 0)

        def head_uses_ace(self, head):
            return head in self.mmu_heads

        def _feed_op_running(self, head):
            return head in self.feeding

        def _spoollink_send(self, head, smid, why):
            self.sends.append((head, smid, why))
            if self.send_ok:
                self._spoollink_sent[head] = {'sid': smid, 't': 0., 'n': 1}
            return self.send_ok

        def tick(self, dt=2.5):
            self.reactor.t += dt
            self._spoollink_seed_tick()

    return Ace()


def test_loaded_head_with_bound_spool_is_seeded_once():
    ace = _rig()
    ace.tick()
    assert ace.sends == [(0, 1, 'seed')]
    ace.tick()
    assert ace.sends == [(0, 1, 'seed')]


def test_head_that_already_has_the_spool_is_left_alone():
    ace = _rig()
    ace.ptc[0] = 1
    ace.tick()
    assert ace.sends == []


def test_other_spool_id_on_an_mmu_head_is_replaced():
    ace = _rig()
    ace.ptc[0] = 7
    ace.tick()
    assert ace.sends == [(0, 1, 'seed')]


def test_failed_send_is_not_repeated_for_the_same_spool():
    ace = _rig()
    ace.send_ok = False
    ace.tick()
    ace.tick()
    assert ace.sends == [(0, 1, 'seed')]
    ace.smid[0] = 2
    ace.tick()
    assert ace.sends[-1] == (0, 2, 'seed')


def test_unloaded_failed_or_loading_mmu_head_waits():
    ace = _rig()
    ace._head_source = {}
    ace.tick()
    ace._head_source = {0: {'ace_index': 0, 'slot': 0, 'load_failed': True}}
    ace.tick()
    ace._head_source = {0: {'ace_index': 0, 'slot': 0}}
    ace.feeding = {0}
    ace.tick()
    assert ace.sends == []
    ace.feeding = set()
    ace.tick()
    assert ace.sends == [(0, 1, 'seed')]


def test_feeder_head_only_fills_a_gap():
    ace = _rig()
    ace.mmu_heads = {0, 1, 2}
    ace.smid = {3: 4}
    ace._head_source = {}
    ace.ptc[3] = 9
    ace.tick()
    assert ace.sends == []
    ace.ptc[3] = 0
    ace.tick()
    assert ace.sends == [(3, 4, 'seed')]


def test_not_in_spoollink_mode_or_throttled():
    ace = _rig()
    ace.active = False
    ace.tick()
    assert ace.sends == []
    ace.active = True
    ace.tick(dt=0.5)
    assert ace.sends == [(0, 1, 'seed')]
    ace._spoollink_sent.clear()
    ace._spoollink_seed_tried.clear()
    ace.tick(dt=0.5)
    assert ace.sends == [(0, 1, 'seed')]
