"""get_status 'head_loading': true while a load runs for a head (inline or
the load half of a background swap)."""
from . import scenarios as S


class FakeBg:
    def __init__(self, busy, state):
        self._busy = set(busy)
        self.state = dict(state)

    def is_busy(self, head):
        return head in self._busy


def _ace():
    def make(clock):
        return [S.unit_v2(clock, 'v2a', S.PATH_V2_A)]
    h = S._harness(make, 1)
    h.build()
    h.ready()
    h.run(1.0)
    return h, h.inst


def test_idle_reports_no_loading():
    h, ace = _ace()
    st = ace.get_status(0)
    assert st['head_loading'] == {'0': False, '1': False, '2': False,
                                  '3': False}
    h.finish()


def test_inline_load_and_bg_load_half():
    h, ace = _ace()
    ace._loading_heads.add(2)
    h.printer.objects['ace_bg_swap'] = FakeBg({0, 1},
                                              {0: 'LD_GRIP', 1: 'RETRACT'})
    st = ace.get_status(0)['head_loading']
    assert st == {'0': True, '1': False, '2': True, '3': False}
    ace._loading_heads.discard(2)
    del h.printer.objects['ace_bg_swap']
    h.finish()
