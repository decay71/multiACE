"""[ace_tipform] get_status 'stock_pull': the firmware's stock pull as table
text for the web editor's Stock button, read at ready via ace."""
import importlib

from . import harness as H


class FakeAce:
    def __init__(self, normal, soft):
        self._r = {False: normal, True: soft}

    def _stock_pull_moves(self, head, soft):
        moves = self._r[soft]
        return (moves, None) if moves else (None, 'no macro')


class FakePrinter:
    def __init__(self, ace):
        self.ace = ace

    def lookup_object(self, name, default=None):
        return self.ace if name == 'ace' else default


def _tf(ace):
    H.load_ace()
    T = importlib.import_module(H.PKG + '.ace_tipform')
    tf = object.__new__(T.AceTipform)
    tf._apply('custom', [])
    tf.printer = FakePrinter(ace)
    tf._stock_pull = {}
    return tf


def test_reads_both_sequences():
    tf = _tf(FakeAce([(20.0, 400.0), (-35.0, 3000.0), (-5.5, 40.0)],
                     [(5.0, 600.0), (-27.0, 2700.0)]))
    tf._read_stock_pull()
    st = tf.get_status(0)['stock_pull']
    assert st == {'normal': '20@400, -35@3000, -5.5@40',
                  'soft': '5@600, -27@2700'}


def test_unreadable_macro_leaves_it_out():
    tf = _tf(FakeAce(None, None))
    tf._read_stock_pull()
    assert tf.get_status(0)['stock_pull'] == {}


def test_no_ace_object():
    tf = _tf(None)
    tf._read_stock_pull()
    assert tf.get_status(0)['stock_pull'] == {}
