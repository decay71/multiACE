"""MMU commands of a print started during the startup connect wait for it."""
import importlib

from . import harness as H


def test_command_waits_until_the_startup_is_done():
    H.load_ace()
    A = importlib.import_module(H.PKG + '.ace')

    class R(object):
        t = 0.0

        def monotonic(self):
            return self.t

        def pause(self, until):
            self.t = max(self.t, until)
            if self.t >= 3.0:
                a._startup_pending = False

    class Ace(object):
        _await_startup = A.MultiAce._await_startup

    a = Ace()
    a.reactor = R()
    a._startup_pending = True
    a._await_startup('ACE_SWAP_HEAD')
    assert not a._startup_pending and 3.0 <= a.reactor.t < 3.5


def test_gives_up_after_the_limit():
    H.load_ace()
    A = importlib.import_module(H.PKG + '.ace')

    class R(object):
        t = 0.0

        def monotonic(self):
            return self.t

        def pause(self, until):
            self.t = max(self.t, until)

    class Ace(object):
        _await_startup = A.MultiAce._await_startup

    a = Ace()
    a.reactor = R()
    a._startup_pending = True
    a._await_startup('ACE_LOAD_HEAD')
    assert a.reactor.t >= A.STARTUP_AWAIT_S
