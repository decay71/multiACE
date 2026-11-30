"""[ace] unload_cut_macro: a cutter mod replaces the tip forming. Every
inline unload goes through _run_tipform, which then only calls the macro
(with HEAD=n) and returns. A background unload needs the cut BEFORE the
head parks: the preflight stamps ACE_CUT_HEAD ahead of the T that releases
a cutter head, and the background swap then skips the tip forming."""
import ast
import importlib
import os
import types

from . import harness as H


def _ace(cut, heads=(), done=()):
    H.load_ace()
    A = importlib.import_module(H.PKG + '.ace')
    sent = []
    ace = types.SimpleNamespace(unload_cut_macro=cut,
                                unload_cut_heads=set(heads),
                                _cut_heads_done=set(done))
    ace.unload_cut_macro_for = types.MethodType(
        A.MultiAce.unload_cut_macro_for, ace)
    ace.head_was_cut = types.MethodType(A.MultiAce.head_was_cut, ace)
    ace._check_calibration_unload_cancel = lambda: None
    ace._disp = lambda h: h + 1
    ace.gcode = types.SimpleNamespace(
        run_script_from_command=lambda s: sent.append(s))
    ace._tipform_material_for = lambda *a: (_ for _ in ()).throw(
        AssertionError('tip forming must not run'))
    return types.MethodType(A.MultiAce._run_tipform, ace), sent


def test_cut_macro_replaces_the_tip_form():
    run, sent = _ace('CUT')
    run(2, 215, 0, 0.4)
    assert sent == ['CUT HEAD=2\r\n']


def test_heads_without_a_cutter_keep_the_tip_form():
    run, sent = _ace('CUT', heads={0, 1})
    try:
        run(3, 215, 0, 0.4)          # head 3 (display 4), not listed
    except AssertionError:
        pass                          # reached the tip forming: expected
    else:
        raise AssertionError('tip forming did not run on head 4')
    assert sent == []
    run(1, 215, 0, 0.4)              # head 1 (display 2), listed
    assert sent == ['CUT HEAD=1\r\n']


def test_bg_ops_refuse_with_a_cutter():
    path = os.path.join(H.EXTRAS, 'ace_bg_swap.py')
    tree = ast.parse(open(path, encoding='utf-8').read())
    for name in ('cmd_ACE_BG_SWAP', 'cmd_ACE_BG_UNLOAD'):
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef) and n.name == name)
        assert "'unload_cut_macro_for'" in ast.unparse(fn), name


def test_an_already_cut_head_forms_no_tip():
    run, sent = _ace('CUT', heads={3}, done={3})
    run(3, 215, 0, 0.4)
    assert sent == []                # neither the macro nor the tip form


# -- ACE_CUT_HEAD -----------------------------------------------------------

class _Gcmd(object):
    def __init__(self, head):
        self.head = head

    def get_int(self, name, default=None, minval=None, maxval=None):
        assert name == 'HEAD'
        return self.head


def _cutter(cut='CUT', heads=(3,), active=3, loaded=True, macro=True):
    H.load_ace()
    A = importlib.import_module(H.PKG + '.ace')
    sent = []
    ace = types.SimpleNamespace(unload_cut_macro=cut,
                                unload_cut_heads=set(heads),
                                _cut_heads_done=set())
    for name in ('unload_cut_macro_for', 'head_was_cut', 'forget_head_cut',
                 'cmd_ACE_CUT_HEAD'):
        setattr(ace, name, types.MethodType(getattr(A.MultiAce, name), ace))
    ace._disp = lambda h: h + 1
    ace.log_warn = lambda m: sent.append(('warn', m))
    ace._job_active_head = lambda: active
    ace._head_is_loaded = lambda h: loaded
    ace.printer = types.SimpleNamespace(
        lookup_object=lambda n, d=None: object() if macro else d)

    class _Excl(object):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    ace._object_exclusion_suspended = lambda what='': _Excl()
    ace.gcode = types.SimpleNamespace(
        run_script_from_command=lambda s: sent.append(s))
    return ace, sent


def test_cut_head_runs_the_macro_and_marks_the_head():
    ace, sent = _cutter()
    ace.cmd_ACE_CUT_HEAD(_Gcmd(3))
    assert len(sent) == 1 and 'CUT HEAD=3' in sent[0]
    assert 'SAVE_GCODE_STATE' in sent[0] and 'RESTORE_GCODE_STATE' in sent[0]
    assert ace.head_was_cut(3)
    ace.cmd_ACE_CUT_HEAD(_Gcmd(3))   # already cut: no second cut
    assert len(sent) == 1
    ace.forget_head_cut(3)           # a load starts a new strand
    assert not ace.head_was_cut(3)


def test_cut_head_skips_what_it_cannot_cut():
    for kw in (dict(heads=(0,)), dict(active=2), dict(loaded=False),
               dict(cut='')):
        ace, sent = _cutter(**kw)
        ace.cmd_ACE_CUT_HEAD(_Gcmd(3))
        assert sent == [] and not ace.head_was_cut(3), kw
    ace, sent = _cutter(macro=False)
    ace.cmd_ACE_CUT_HEAD(_Gcmd(3))
    assert sent and sent[0][0] == 'warn' and not ace.head_was_cut(3)


def test_bg_ops_accept_a_head_that_was_cut():
    path = os.path.join(H.EXTRAS, 'ace_bg_swap.py')
    src = open(path, encoding='utf-8').read()
    tree = ast.parse(src)
    for name in ('cmd_ACE_BG_SWAP', 'cmd_ACE_BG_UNLOAD'):
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef) and n.name == name)
        assert "'head_was_cut'" in ast.unparse(fn), name
    core = next(n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == '_unload_core')
    assert "'head_was_cut'" in ast.unparse(core)


# -- preflight stamp --------------------------------------------------------

def _pp():
    import importlib.util
    path = os.path.join(H.EXTRAS, '..', '..', 'tools',
                        'post_process_virtual_toolheads.py')
    spec = importlib.util.spec_from_file_location('multiace_cut_pp', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _gcode(tools):
    lines = ['; HEADER_BLOCK_START', '; filament_colour = '
             + ';'.join(['#FF0000', '#00FF00', '#0000FF', '#FFFFFF']),
             '; HEADER_BLOCK_END', 'T0', ';LAYER_CHANGE', ';Z:0.2']
    r = 60
    for t in tools:
        lines.append('M73 P0 R%d' % r)
        lines.append('; Change Tool 0 -> Tool %d' % t)
        lines.append('T%d' % t)
        lines.append('G1 X10 Y10 E1 F1200')
        r -= 5
    return '\n'.join(lines) + '\n'


# Head mode: head 3 swaps between slot 0 and slot 1 of MMU 3, head 1 prints
# its own colour in between.
ASSIGN = {
    0: {'kind': 'ace', 'head': 3, 'ace': 3, 'slot': 0},
    1: {'kind': 'ace', 'head': 1, 'ace': 1, 'slot': 0},
    2: {'kind': 'ace', 'head': 3, 'ace': 3, 'slot': 1},
}
TOOLS = [0, 1, 2, 1, 0, 1]


def _rewrite(tmp_path, cut_heads):
    pp = _pp()
    src = tmp_path / 'in.gcode'
    dst = tmp_path / ('out_%s.gcode' % bool(cut_heads))
    src.write_text(_gcode(TOOLS))
    kw = {'bg_heads': [1, 3], 'bg_stamps': True}
    if cut_heads is not None:
        kw['cut_heads'] = cut_heads
    pp.rewrite_head_mode_to_file(str(src), str(dst), ASSIGN, None, **kw)
    return dst.read_text().splitlines()


def test_preflight_cuts_before_the_releasing_t(tmp_path):
    out = _rewrite(tmp_path, [3])
    cuts = [i for i, l in enumerate(out) if l.startswith('ACE_CUT_HEAD')]
    bgs = [i for i, l in enumerate(out) if l.startswith('ACE_BG_SWAP HEAD=3')]
    assert cuts and len(cuts) == len(bgs)
    for c, b in zip(cuts, bgs):
        assert out[c] == 'ACE_CUT_HEAD HEAD=3'
        assert out[c + 1].startswith('T')      # the T that parks head 4
        assert c < b


def test_preflight_unchanged_without_a_cutter(tmp_path):
    plain = _rewrite(tmp_path, None)
    other = _rewrite(tmp_path, [0])            # cutter on a head never bg'd
    assert plain == other
    assert not [l for l in plain if l.startswith('ACE_CUT_HEAD')]
