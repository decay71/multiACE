"""The `ace` status carries the elapsed time and ETA of the running job, so
a screen that reads Klipper objects through Moonraker (HelixScreen) shows the
same number as the web UI.

Stubs: the three methods run against a bare object, as in
test_head_loaded_pin.py; print_stats and virtual_sdcard are fakes.
"""
import importlib
import time

import pytest

from . import harness as H


class FakeStats:
    def __init__(self, **kw):
        self.s = dict({'state': 'printing', 'filename': 'a.gcode',
                       'total_duration': 700.0, 'print_duration': 500.0}, **kw)

    def get_status(self, eventtime):
        return dict(self.s)


class FakeSdcard:
    def __init__(self, progress):
        self.progress = progress

    def get_status(self, eventtime):
        return {'progress': self.progress}


class FakeReactor:
    def monotonic(self):
        return 1.0


@pytest.fixture
def rig(tmp_path, monkeypatch):
    H.load_ace()
    A = importlib.import_module(H.PKG + '.ace')
    monkeypatch.setenv('MULTIACE_DATA_DIR', str(tmp_path))

    class Ace(object):
        _job_history = A.MultiAce._job_history
        _own_print_estimate = A.MultiAce._own_print_estimate
        _print_timing_status = A.MultiAce._print_timing_status

    class Printer(object):
        objects = {}

        def lookup_object(self, name, default=None):
            return self.objects.get(name, default)

    ace = Ace()
    ace._job_history_mod = None
    ace._web_dir = str(tmp_path / 'no-web')
    ace.paths = {'config_dir': str(tmp_path / 'cfg'),
                 'printer_data': str(tmp_path)}
    ace.reactor = FakeReactor()
    ace.printer = Printer()
    ace.set = lambda stats=None, progress=0.0: ace.printer.objects.update(
        print_stats=stats, virtual_sdcard=FakeSdcard(progress))
    ace.hist = ace._job_history()
    ace.data_dir = str(tmp_path)
    return ace


def test_idle_printer_has_nothing(rig):
    rig.set(FakeStats(state='standby', total_duration=0.0, print_duration=0.0))
    assert rig._print_timing_status() == {
        'elapsed_s': None, 'print_s': None, 'eta_s': None, 'eta_source': None}


def test_own_estimate_scaled_by_progress(rig):
    rig.hist.record_estimate(rig.data_dir, 'a.gcode', 4000,
                             ts=time.time() - 600)
    rig.set(FakeStats(), progress=0.25)
    assert rig._print_timing_status() == {
        'elapsed_s': 700.0, 'print_s': 500.0, 'eta_s': 3000,
        'eta_source': 'multiace'}


def test_without_an_estimate_it_extrapolates(rig):
    rig.set(FakeStats(print_duration=600.0), progress=0.25)
    t = rig._print_timing_status()
    assert (t['eta_s'], t['eta_source']) == (1800, 'progress')


def test_too_early_and_no_estimate_means_no_eta(rig):
    rig.set(FakeStats(print_duration=20.0), progress=0.02)
    t = rig._print_timing_status()
    assert t['eta_s'] is None and t['elapsed_s'] == 700.0


def test_the_estimates_file_is_not_read_on_every_poll(rig, monkeypatch):
    reads = []
    orig = rig.hist.load_estimates
    monkeypatch.setattr(rig.hist, 'load_estimates',
                        lambda d: reads.append(d) or orig(d))
    rig.set(FakeStats(total_duration=100.0), progress=0.1)
    for n in range(5):
        rig.printer.objects['print_stats'].s['total_duration'] = 100.0 + n
        rig._print_timing_status()
    assert len(reads) == 1


def test_a_new_job_of_the_same_file_reads_again(rig, monkeypatch):
    reads = []
    orig = rig.hist.load_estimates
    monkeypatch.setattr(rig.hist, 'load_estimates',
                        lambda d: reads.append(d) or orig(d))
    rig.set(FakeStats(total_duration=900.0), progress=0.5)
    rig._print_timing_status()
    rig.printer.objects['print_stats'].s['total_duration'] = 5.0
    rig._print_timing_status()
    assert len(reads) == 2


def test_it_never_raises(rig):
    class Boom(object):
        def lookup_object(self, name, default=None):
            raise RuntimeError('printer not ready')
    rig.printer = Boom()
    assert rig._print_timing_status()['eta_s'] is None
