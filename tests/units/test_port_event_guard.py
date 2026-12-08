"""Side-feeder port events during an MMU feed: the real _port_event_handler
and _ace_feed_owns_port of filament_feed_ace.py on a stub (no printer).

Filament routed from the MMU through the side feeder trips the port sensor
while the MMU load runs. The stock preload queued from that edge ran after
our load and failed with residual_filament, and the load was reported as
failed. Issue #301.
"""
import importlib
import sys
import types

from . import harness as H


def _feed_module():
    H.load_ace()
    name = H.PKG + '.pulse_counter'
    if name not in sys.modules:
        sys.modules[name] = types.ModuleType(name)
    return importlib.import_module(H.PKG + '.filament_feed_ace')


class FakeSensor:
    def get_status(self, eventtime):
        return {'enabled': True, 'filament_detected': True}


class FakePrinter:
    def __init__(self):
        self.events = []

    def send_event(self, *args):
        self.events.append(args)


class FakeReactor:
    def __init__(self):
        self.callbacks = []

    def register_async_callback(self, cb):
        self.callbacks.append(cb)


class FakeAce:
    def __init__(self, uses_ace):
        self.uses_ace = uses_ace

    def head_uses_ace(self, head):
        return self.uses_ace


def _feed(uses_ace=True, active=0, ace=True):
    F = _feed_module()

    class Feed(object):
        _port_event_handler = F.FilamentFeed._port_event_handler
        _ace_feed_owns_port = F.FilamentFeed._ace_feed_owns_port

        def __init__(self):
            self.config = {'auto_mode': [True, True]}
            self.module_exist = [True, True]
            self.printer = FakePrinter()
            self.runout_sensor = [FakeSensor(), FakeSensor()]
            self.manual_feeding = [False, False]
            self.channel_state = [F.FEED_STA_LOAD_FEEDING, F.FEED_STA_NONE]
            self.channel_active = active
            self.filament_ch = [2, 3]
            self.reactor = FakeReactor()
            self.ace = FakeAce(uses_ace) if ace else None
            self.states = []
            self.lights = []

        def _set_channel_state(self, ch, state, *a):
            self.channel_state[ch] = state
            self.states.append((ch, state))

        def _set_light_state(self, ch, state):
            self.lights.append((ch, state))

        def _do_feed(self, ch, action):
            pass

    return F, Feed()


def test_mmu_head_feed_skips_the_stock_preload():
    F, feed = _feed(uses_ace=True, active=0)
    feed._port_event_handler(True, 0)
    assert feed.reactor.callbacks == []
    assert feed.states == []
    assert feed.channel_state[0] == F.FEED_STA_LOAD_FEEDING
    # print_task_config still hears about the port edge
    assert feed.printer.events == [('filament_feed:port', 2, True)]


def test_feeder_head_keeps_the_stock_preload():
    F, feed = _feed(uses_ace=False, active=0)
    feed._port_event_handler(True, 0)
    assert feed.states == [(0, F.FEED_STA_PRELOAD_PREPARE)]
    assert len(feed.reactor.callbacks) == 1


def test_mmu_head_without_a_running_feed_keeps_the_stock_preload():
    F, feed = _feed(uses_ace=True, active=None)
    feed._port_event_handler(True, 0)
    assert feed.states == [(0, F.FEED_STA_PRELOAD_PREPARE)]
    assert len(feed.reactor.callbacks) == 1


def test_feed_on_the_other_channel_does_not_count():
    F, feed = _feed(uses_ace=True, active=1)
    feed._port_event_handler(True, 0)
    assert feed.states == [(0, F.FEED_STA_PRELOAD_PREPARE)]


def test_removal_edge_is_unchanged():
    F, feed = _feed(uses_ace=True, active=0)
    feed._port_event_handler(False, 0)
    assert len(feed.reactor.callbacks) == 1


def test_no_ace_object_is_stock():
    F, feed = _feed(ace=False, active=0)
    feed._port_event_handler(True, 0)
    assert feed.states == [(0, F.FEED_STA_PRELOAD_PREPARE)]
