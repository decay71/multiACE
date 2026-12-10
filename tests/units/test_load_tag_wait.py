"""ACE_LOAD_HEAD waits for a tag only while the slot is reading one; a
slot without a tag no longer costs 3 s after every flush (issue #304)."""
import importlib

from . import harness as H


def _fn():
    H.load_ace()
    A = importlib.import_module(H.PKG + '.ace')
    return A.MultiAce._slot_tag_reading


def test_reading_states_wait():
    f = _fn()
    assert f({'rfid': 3}) is True
    assert f({'rfid': 0, 'status': 'identifying'}) is True


def test_no_tag_or_read_tag_does_not_wait():
    f = _fn()
    assert f({'rfid': 0, 'status': 'ready'}) is False
    assert f({'rfid': 1, 'status': 'ready'}) is False
    assert f({'rfid': 2, 'status': 'ready'}) is False
    assert f({}) is False
    assert f(None) is False
