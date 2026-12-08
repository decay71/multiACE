# multiACE preflight core - PURE preflight logic, shared by the FastAPI
# backend (main.py) AND the in-browser Pyodide worker.
#
# WHY this module exists
# ----------------------
# The preflight analysis (build the report: slicer colours, live slots, the
# slicer/optimize/layer plans, or the head-mode preview) and the rewrite
# pipeline (apply_remap -> rewrite -> inject_auto_load -> head-mode variants)
# used to live INSIDE main.py, tangled with FastAPI, the printer fetch,
# Moonraker upload and the async job state. That made it impossible to run the
# SAME logic in the browser without re-implementing it in JavaScript (a second
# source of truth that silently drifts - exactly the trap a community JS port
# fell into, see the compare_browser_preflight.js differ they had to add).
#
# So the pure parts are factored out here. They take:
#   - pp          : the post_process_virtual_toolheads module (the primitives)
#   - gcode lines / a src path : the input
#   - live_slots  : the ACE/slot identities (caller fetches them - printer in
#                   the backend, /multiace/api/state in the browser)
#   - head_ctx    : {"mode","ace_head","feeders"} (caller resolves it)
# and return plain dicts / write plain files. No FastAPI, no httpx, no asyncio,
# no printer access. Everything here runs unchanged under CPython on the printer
# AND under Pyodide (CPython-WASM) in the browser.
#
# main.py keeps the I/O shell (HTTP, file read/write, _live_slots_async,
# _head_mode_context, Moonraker upload, job progress) and calls in here.

from __future__ import annotations

import os
import re
from collections import deque

# The preflight estimate. Imported softly on purpose: preflight_core runs in
# the backend (package import), on the printer (flat files in tools/) and in
# the browser's Pyodide worker (flat files in MEMFS). A missing swap_cost
# degrades to "no estimate", never fails a preflight.
try:                                    # backend / dev checkout
    from multiace.tools import swap_cost as _swap_cost
except ImportError:                     # pragma: no cover - install layouts
    try:
        import swap_cost as _swap_cost
    except ImportError:
        _swap_cost = None


def load_swap_cost(path):
    """Load swap_cost.py by file path when neither the package nor a flat
    sibling import found it - the backend on a printer, where the caller
    resolves the installed copy (see main.py's _swap_cost_path). Returns the
    module, or None when it cannot be loaded: no estimate, never a failure."""
    global _swap_cost
    if _swap_cost is not None:
        return _swap_cost
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "multiace_swap_cost", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _swap_cost = mod
    except Exception:
        return None
    return _swap_cost

# Default fuzzy colour-match distance (main.py's _PREFLIGHT_FUZZY). Callers pass
# their own; this is only the fallback so the module is usable standalone.
DEFAULT_FUZZY = 30

# "; Change Tool X -> Tool Y" - the canonical slicer-T transition source. Union
# of X and Y over the whole file = every T-index the print actually touches.
_TOOLCHANGE_RE = re.compile(
    r"^;\s*Change Tool\s*(\d+)\s*->\s*Tool\s*(\d+)", re.MULTILINE)
_BARE_T_RE = re.compile(r"^T(\d{1,2})\s*$")
_FILAMENT_USED_G_RE = re.compile(r"^;\s*filament used \[g\]\s*=\s*([0-9., ]+)",
                                 re.MULTILINE)

# Lines worth keeping as the "plan proxy" - a tiny stand-in for the full body
# that plan_loadout()/parse_toolchanges() can read without holding 100+ MB.
_PLAN_KEEP_RE = re.compile(
    r'^(;\s*Change Tool|;\s*LAYER_CHANGE|;\s*filament\b|T\d{1,2}\s*$|M73\b'
    r'|;?\s*flush_(volumes_matrix|multiplier)\s*='
    r'|;\s*multiACE (processed:|auto-load:))',
    re.IGNORECASE)
# M73 kept for the bg-unload window look-ahead (parse_toolchanges_with_times
# reads the remaining-minutes R off the plan proxy); the toolchange/layer
# parsers ignore M73 lines, so keeping them is side-effect-free.


# Slicer preview images sit in the header as base64 comment blocks:
#   ; thumbnail begin 300x300 12345      (PNG; Prusa/Orca/Klipper style)
#   ; thumbnail_JPG begin 300x300 12345
#   ; <base64 line>  ...
#   ; thumbnail end
# A 300x300 PNG is hundreds of lines, so it can't ride in the 300-line head
# window parse_meta keeps for the metadata - it is captured on the way past.
# Only the first THUMB_SCAN_LINES lines are looked at (the header), and an
# image over THUMB_MAX_B64 characters is skipped rather than shipped with
# every report.
_THUMB_BEGIN_RE = re.compile(
    r"^;\s*thumbnail(_JPG)?\s+begin\s+(\d+)x(\d+)\s+(\d+)", re.IGNORECASE)
THUMB_SCAN_LINES = 6000
THUMB_MAX_B64 = 300_000


def _pick_thumbnail(found):
    """Largest of the captured images, as {mime, w, h, b64} (or None)."""
    if not found:
        return None
    mime, w, h, parts = max(found, key=lambda t: t[1] * t[2])
    return {"mime": mime, "w": w, "h": h, "b64": "".join(parts)}


class PreflightRejected(ValueError):
    """The FILE is unacceptable and no amount of retrying will change that -
    as opposed to the environment failing to process an acceptable one.

    The distinction is not cosmetic. The browser path used to treat every
    exception as "the browser could not manage it" and offered the in-printer
    preflight as a fallback - but that path runs this very function, so it
    refuses identically, just slower and after a large upload. Subclasses
    ValueError so the backend's existing handler still turns it into a 409
    with the message as detail."""


# --------------------------------------------------------------------------- #
# meta extraction                                                             #
# --------------------------------------------------------------------------- #

def _subtype_kw(meta):
    """filament_subtypes for the matcher when the file named any."""
    subs = (meta or {}).get("subtypes") or {}
    return {"filament_subtypes": subs} if any(subs.values()) else {}


def parse_meta(pp, line_iter, with_header=False):
    """One streaming pass over the gcode lines → everything the report/rewrite
    need from the file metadata. Works on any iterable of lines, so the backend
    can pass an open file handle (memory-friendly for huge files) and the
    browser worker can pass text.splitlines(keepends=True).

    Returns (slicer_colors, slicer_types, num_aces, used, plan_proxy, meta),
    or the same tuple plus the raw head+tail metadata buffer as a 7th element
    when `with_header` is set (the estimate needs the filament/time header
    lines, and re-reading a multi-MB file just to find them would be
    wasteful).

    `meta` is a DICT on purpose (it carries the FOrca mixed-nozzle
    gate): parse_meta has four call sites - two here in the backend and two
    in the browser's Pyodide worker - and a positional 6th element would
    have to be threaded through all of them again on the next addition.
    Keys: 'slicer' (banner text), 'forca' (bool), 'nozzles' ({T: mm}),
    'thumbnail' (the largest header preview as {mime, w, h, b64}, or None).
    """
    head_lines: list = []
    tail_lines: deque = deque(maxlen=2000)
    plan_lines: list = []
    used: set = set()
    thumbs: list = []      # finished (mime, w, h, [b64 lines])
    thumb = None           # the block being read, same shape
    settings_id = ""       # the slicer's filament profile names, anywhere
    for i, line in enumerate(line_iter):
        if line.startswith("; filament_settings_id"):
            settings_id = line
        if i < 300:
            head_lines.append(line)
        else:
            tail_lines.append(line)
        if i < THUMB_SCAN_LINES and line[:1] == ";":
            if thumb is None:
                tm = _THUMB_BEGIN_RE.match(line)
                if tm and int(tm.group(4)) <= THUMB_MAX_B64:
                    thumb = ("image/jpeg" if tm.group(1) else "image/png",
                             int(tm.group(2)), int(tm.group(3)), [])
            elif "thumbnail" in line and "end" in line:
                thumbs.append(thumb)
                thumb = None
            else:
                thumb[3].append(line[1:].strip())
        m = _TOOLCHANGE_RE.match(line)
        if m:
            used.add(int(m.group(1)))
            used.add(int(m.group(2)))
        if _PLAN_KEEP_RE.match(line):
            plan_lines.append(line.rstrip('\n'))
    meta_buf = "".join(head_lines) + "".join(tail_lines)
    plan_proxy = "\n".join(plan_lines)

    slicer_colors = pp.parse_color_names(meta_buf)
    slicer_types  = pp.parse_filament_types(meta_buf)
    num_aces      = pp.infer_num_aces(meta_buf)
    # Slicers declare a colour for every profile extruder even if unused; keep
    # only the T-indices the print actually activates. A single-tool print
    # has no 'Change Tool' comment at all: then the bare T lines (the start
    # gcode selects the initial tool) and the footer's per-tool usage decide,
    # else every declared filament of a multi-plate project would count as
    # required (a PETG-only plate was refused for the TPU of another plate).
    if not used:
        for pl in plan_lines:
            m = _BARE_T_RE.match(pl)
            if m:
                used.add(int(m.group(1)))
        m = _FILAMENT_USED_G_RE.search(meta_buf)
        if m:
            for i, v in enumerate(m.group(1).split(',')):
                try:
                    if float(v.strip()) > 0:
                        used.add(i)
                except ValueError:
                    pass
    if used:
        slicer_colors = {t: c for t, c in slicer_colors.items() if t in used}
        slicer_types  = {t: m for t, m in slicer_types.items() if t in used}
    slicer_name = ''
    nozzles = {}
    try:
        slicer_name = pp.parse_slicer_name(meta_buf)
        nozzles = pp.parse_nozzle_diameters(meta_buf)
    except AttributeError:
        # Older post-processor on the printer (the tool file syncs
        # separately from the backend): degrade to
        # today's behaviour rather than 500 - no banner, no gate.
        pass
    subtypes, sub_labels = {}, {}
    if hasattr(pp, 'parse_filament_subtypes'):
        src = settings_id or meta_buf
        subtypes = {t: v for t, v in
                    pp.parse_filament_subtypes(src, slicer_types).items()
                    if not used or t in used}
        if hasattr(pp, 'parse_filament_profiles'):
            for t, n in enumerate(pp.parse_filament_profiles(src)):
                if not used or t in used:
                    sub_labels[t] = pp.profile_subtype_label(
                        n, slicer_types.get(t))
    # grams per filament from the slicer footer ('; filament used [g] =')
    grams = {}
    m = _FILAMENT_USED_G_RE.search(meta_buf)
    if m:
        for i, v in enumerate(m.group(1).split(',')):
            try:
                g = float(v.strip())
            except ValueError:
                continue
            if g > 0:
                grams[i] = round(g, 1)
    meta = {
        'grams': grams,
        'subtypes': subtypes,
        'sub_labels': sub_labels,
        'slicer':  slicer_name,
        'forca':   bool(slicer_name) and pp.is_forca_slicer(slicer_name)
                   if hasattr(pp, 'is_forca_slicer') else False,
        'nozzles': nozzles,
        'thumbnail': _pick_thumbnail(thumbs),
    }
    if with_header:
        return (slicer_colors, slicer_types, num_aces, used, plan_proxy,
                meta, meta_buf)
    return slicer_colors, slicer_types, num_aces, used, plan_proxy, meta


def nozzle_context(pp, meta, head_ctx=None, num_heads=4):
    """(groups, mixed) for the matcher gate - the ONE place that decides
    whether the mixed-nozzle constraint applies, so preview and rewrite can
    never disagree (preview == print).

    Demand comes from the file (meta['nozzles'], per FILAMENT), supply from
    the printer (head_ctx['head_nozzles'], per HEAD). Without the printer's
    answer the gate falls back to reading the file's first four entries as
    heads - the older behaviour, right whenever the slicer lists the
    nozzles in machine order.

    Scoped to FOrca files by design (see pp.parse_nozzle_diameters): no other
    slicer can put a mixed-nozzle job on this machine, so the normal workflow
    stays byte-identical - groups is empty for every non-FOrca file, for a
    uniform machine, and when the header carries no diameters at all."""
    if not meta or not meta.get('forca'):
        return None, False
    head_dia = {}
    for k, v in ((head_ctx or {}).get('head_nozzles') or {}).items():
        try:
            head_dia[int(k)] = float(v)
        except (TypeError, ValueError):
            continue
    try:
        groups = pp.nozzle_gate_groups(
            meta.get('nozzles') or {}, head_dia or None, num_heads)
    except (AttributeError, TypeError):
        # Older post-processor: either the helper is missing entirely, or it
        # still has the one-argument signature. Degrade to no gate rather
        # than 500 - the tool file syncs separately from the backend, so
        # the two can lag each other.
        return None, False
    return (groups or None), bool(groups)


def used_tool_indices(pp, gcode: str) -> set:
    """The set of T-indices actually activated by the gcode (union of every
    'Change Tool X -> Tool Y'); falls back to the post-processor's bare-T scan
    for single-tool prints with no transitions."""
    used: set = set()
    for m in _TOOLCHANGE_RE.finditer(gcode):
        used.add(int(m.group(1)))
        used.add(int(m.group(2)))
    if not used:
        try:
            used = set(pp.parse_toolchanges(gcode))
        except Exception:
            used = set()
    return used


_ACE_SLOT_RE = re.compile(
    r"^ACE_(?:SWAP_HEAD|BG_SWAP)\s+HEAD=\d+\s+ACE=(\d+)\s+SLOT=(\d+)")


def used_ace_slots_file(path: str) -> list:
    """The (ace, slot) pairs a rewritten file draws filament from, as a
    sorted [[ace, slot], ...]: the ACE= / SLOT= of its ACE_SWAP_HEAD and
    ACE_BG_SWAP lines. Not the slicer's T numbers - the rewrite keeps those
    in its '; Change Tool' comments on purpose and they say nothing about
    which physical slot is used. Streamed line by line, and commented-out
    swaps (the skipped 'already loaded' ones) do not count. Used by the
    print queue to know which spools a prepared file depends on."""
    used: set = set()
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if line[:4] == "ACE_":
                m = _ACE_SLOT_RE.match(line)
                if m:
                    used.add((int(m.group(1)), int(m.group(2))))
    return [list(p) for p in sorted(used)]


# --------------------------------------------------------------------------- #
# mapping / plan helpers (pure)                                               #
# --------------------------------------------------------------------------- #

def _stamp_matrix(pp, plan_proxy):
    """The flush matrix on the rewrite's basis (what the engine stamps);
    None on an older post-processor without the text parser, in which case
    the timeline falls back to the optimizer's matrix."""
    fn = getattr(pp, "parse_flush_matrix_raw", None)
    if fn is None:
        return None
    try:
        return fn(plan_proxy)
    except Exception:
        return None


def _bg_purge_inline(main):
    """True unless the background swap is a full one (load_enabled true)."""
    return str(main.get("bg_load", "true")).strip().lower() != "true"


def _bg_load_mode(main):
    """[ace_bg_swap] load_enabled as the engine's load mode: "full"
    (true, the default), "transport" or "none" (false)."""
    v = str(main.get("bg_load", "true")).strip().lower()
    if v == "transport":
        return "transport"
    if v == "true":
        return "full"
    return "none"


def make_estimate_ctx(pp, header_text, *, cost_params=None, calibration=None,
                      event_times=None, bg_heads=None, flush_matrix=None,
                      stamp_matrix=None):
    """Everything the per-plan estimate needs, built once per preflight.

    Returns None when the estimate cannot be produced (no header text, no
    swap_cost module, or a post-processor too old to build a timeline).
    Every caller treats None as "no estimate", so a preflight never fails
    over a number that is informational by definition.

    `stamp_matrix` is the flush matrix on the REWRITE's basis
    (parse_flush_matrix_raw): the timeline sizes purge from it when given,
    so the estimate cannot disagree with the stamps; `flush_matrix` stays
    the optimizer's (tower-model) matrix.
    """
    if (header_text is None or _swap_cost is None
            or not hasattr(pp, "build_swap_timeline")):
        return None
    try:
        params = cost_params or {}
        # Accept both the flat {key: value} shape and the backend's
        # {"main": ..., "per_ace": ...} split.
        if "main" in params or "per_ace" in params:
            main, per_ace = params.get("main") or {}, params.get("per_ace") or {}
        else:
            main, per_ace = params, {}
        model = _swap_cost.SwapCostModel.from_params(main, per_ace)
        if calibration:
            model = model.with_calibration(calibration)
        header = _swap_cost.parse_header(header_text)
    except Exception:
        return None
    return {
        "_pp":          pp,
        "model":        model,
        "header":       header,
        "materials":    {},
        "event_times":  event_times,
        "bg_heads":     list(bg_heads or []),
        # Anything but a full background swap ([ace_bg_swap] load_enabled
        # False or transport): the arrival loads inline with the full
        # flush, so a bg swap's purge is on the critical path.
        "bg_purge_inline": _bg_purge_inline(main),
        # How much of the load the engine does on the parked head: a
        # lighter mode leaves heat/grip/prime (or the whole feed) to the
        # arrival, which the timeline bills (see build_swap_timeline).
        "bg_load_mode": _bg_load_mode(main),
        "flush_matrix": flush_matrix,
        "stamp_matrix": stamp_matrix,
        #: id(plan dict) -> {events, assignment, copies}: what each plan was
        #: estimated from, so a cost setting change can re-run every plan
        #: without re-parsing the gcode. Shared (by reference) with every
        #: ctx derived through ctx_with_params.
        "plan_inputs":  {},
    }


def ctx_timeline(ctx, events, assignment, copies=None):
    matrix = ctx.get("stamp_matrix")
    if matrix is None:
        matrix = ctx.get("flush_matrix")
    kw = dict(event_times=ctx["event_times"],
              bg_heads=ctx["bg_heads"], cost_model=ctx["model"],
              flush_matrix=matrix, bg_purge_inline=ctx["bg_purge_inline"],
              copies=copies or None)
    try:
        return ctx["_pp"].build_swap_timeline(
            events, assignment, bg_load_mode=ctx.get("bg_load_mode"), **kw)
    except TypeError:
        # a post-processor from before the load modes
        return ctx["_pp"].build_swap_timeline(events, assignment, **kw)


def attach_estimate(ctx, plan, events, assignment, copies=None):
    """Add `timeline` and `estimate` to one plan, in place. With `copies`
    the timeline follows the per-event head choice of the copy plan.

    Plans are compared in minutes and grams rather than swap counts, which
    is the point: a plan with more swaps but all of them backgrounded can be
    the faster one.
    """
    if not ctx or assignment is None or not plan.get("feasible", True):
        return plan
    ctx["plan_inputs"][id(plan)] = {
        "events": events, "assignment": assignment, "copies": copies}
    try:
        timeline = ctx_timeline(ctx, events, assignment, copies)
        plan["timeline"] = timeline
        plan["estimate"] = _swap_cost.build_estimate(
            ctx["model"], ctx["header"], timeline,
            materials=ctx["materials"])
    except Exception:
        # An estimate is informational; a plan without one is still a plan.
        plan.pop("timeline", None)
        plan.pop("estimate", None)
    return plan


def recompute_estimate(capture, *, mapping=None, target_ids=None,
                       copy_ids=None, plan=None):
    """Recompute {estimate, timeline} for a user-edited mapping, reusing the
    estimate ctx captured at analyze time (`estimate_capture` on
    build_report): `mapping` is a multi-mode mapping, `target_ids` the
    head-mode {t: target_id} (with `copy_ids` for colour copies).

    It is the time counterpart of the live swap-count recalc the frontend
    runs on every mapping change. Returns None when no ctx was captured
    (an older post-processor, or the file's header did not parse), like
    attach_estimate's soft-degrade.

    `plan` names the plan being edited ("slicer"/"loadout"): its stored
    inputs are replaced by the edited ones, so a later cost change
    (recompute_all_estimates) re-runs the user's mapping, not the original.
    """
    ctx = (capture or {}).get("ctx")
    if not ctx:
        return None
    copies = None
    if target_ids is not None:
        targets = capture.get("targets") or []
        assignment = assignment_from_target_ids(target_ids, targets)
        if copy_ids:
            copies = copies_from_target_ids(copy_ids, assignment, targets)
    else:
        assignment = assignment_from_mapping(mapping or [])
    scratch = {"feasible": True}
    events = capture.get("events") or []
    attach_estimate(ctx, scratch, events, assignment, copies)
    ctx["plan_inputs"].pop(id(scratch), None)
    live = (capture.get("plans") or {}).get(plan) if plan else None
    if live is not None:
        ctx["plan_inputs"][id(live)] = {
            "events": events, "assignment": assignment, "copies": copies}
    return {"estimate": scratch.get("estimate"),
            "timeline": scratch.get("timeline")}


def ctx_with_params(ctx, cost_params):
    """A copy of `ctx` whose cost model is rebuilt from new cost params -
    everything parsed from the gcode is reused, and `plan_inputs` stays
    shared so edits keep landing."""
    params = cost_params or {}
    if "main" in params or "per_ace" in params:
        main, per_ace = params.get("main") or {}, params.get("per_ace") or {}
    else:
        main, per_ace = params, {}
    out = dict(ctx)
    out["model"] = _swap_cost.SwapCostModel.from_params(main, per_ace)
    out["bg_purge_inline"] = _bg_purge_inline(main)
    out["bg_load_mode"] = _bg_load_mode(main)
    return out


def recompute_all_estimates(capture, cost_params):
    """Re-run EVERY plan's estimate and timeline against new cost params, so
    the plans stay comparable with each other while the numbers move.
    Returns {plan_name: {estimate, timeline}}; None when no ctx was
    captured."""
    ctx = (capture or {}).get("ctx")
    if not ctx or _swap_cost is None:
        return None
    new_ctx = ctx_with_params(ctx, cost_params)
    capture["ctx"] = new_ctx
    out = {}
    for name, plan in (capture.get("plans") or {}).items():
        inputs = ctx["plan_inputs"].get(id(plan))
        if not inputs:
            continue
        scratch = {"feasible": True}
        attach_estimate(new_ctx, scratch, inputs["events"],
                        inputs["assignment"], inputs["copies"])
        new_ctx["plan_inputs"].pop(id(scratch), None)
        res = {"estimate": scratch.get("estimate"),
               "timeline": scratch.get("timeline")}
        plan.update({k: v for k, v in res.items() if v is not None})
        out[name] = res
    return out


def assignment_from_mapping(mapping):
    """Multi-mode `mapping` rows -> the {t: entry} shape the timeline wants.

    In multi mode a colour's head IS its slot index (that is what the remap
    encodes), so head and slot are the same number here by construction.
    """
    out = {}
    for row in mapping or []:
        slot = row.get("slot")
        if not slot or slot.get("ace") is None or slot.get("slot") is None:
            continue
        out[row["t"]] = {"kind": "ace", "head": slot["slot"],
                         "ace": slot["ace"], "slot": slot["slot"]}
    return out


def _slot_to_dict(s):
    if s is None:
        return None
    return {
        "ace":      s.get("ace"),
        "slot":     s.get("slot"),
        "material": s.get("material") or "",
        "color":    s.get("color") or "",
    }


def mapping_from_info(info: dict) -> list:
    out = []
    for t in sorted(info.keys()):
        out.append({
            "t":         t,
            "slot":      _slot_to_dict(info[t]["slot"]),
            "tier":      info[t]["tier"],
            "loose_mat": bool(info[t].get("loose_mat")),
        })
    return out


def _real_swap_count(events, mapping):
    """Mid-print swaps of a multi plan. A head's first slot is loaded by
    the auto-load block before the print, so it is free, whichever MMU it
    comes from (the optimizer counts the same way)."""
    by_t = {m["t"]: m["slot"] for m in mapping if m.get("slot")}
    head_current = {}
    swaps = 0
    for t in events:
        slot = by_t.get(t)
        if slot is None:
            continue
        h = slot["slot"]
        key = (slot["ace"], slot["slot"])
        if h not in head_current:
            head_current[h] = key
        elif head_current[h] != key:
            swaps += 1
            head_current[h] = key
    return swaps


def _check_remap_materials(remap, slicer_types, live_slots):
    """Last check before a multi print: every remapped filament must land
    on a loaded slot carrying its material. A slot the printer did not
    report is left to the load itself (it refuses an empty gate)."""
    by_key = {}
    for sl in live_slots or []:
        try:
            by_key[(int(sl["ace"]), int(sl["slot"]))] = (
                sl.get("material") or "").strip().lower()
        except (KeyError, TypeError, ValueError):
            continue
    bad = []
    for c, target in (remap or {}).items():
        want = ((slicer_types or {}).get(c) or "").strip().lower()
        try:
            key = (int(target) // 4, int(target) % 4)
        except (TypeError, ValueError):
            continue
        have = by_key.get(key)
        if want and have and have != want:
            bad.append("T%s %s -> MMU %d slot %d (%s)"
                       % (c, want.upper(), key[0] + 1, key[1] + 1,
                          have.upper()))
    if bad:
        raise PreflightRejected(
            "material mismatch, the print would load the wrong filament: "
            + "; ".join(bad))


def material_gate(slicer_types, live_slots, nozzle_groups=None,
                  skip_heads=()):
    """{T: set(heads)} for the multi optimize/layer search. In multi mode
    slot N feeds head N, so a filament can only go to a head whose slot
    index carries its material on some MMU. Intersected with the mixed-
    nozzle gate. A filament without a material may go to any head with a
    loaded slot; skip_heads (hand-fed heads) never take an MMU colour."""
    loaded = {h: set() for h in range(4)}
    for sl in live_slots or []:
        try:
            h = int(sl.get("slot"))
        except (TypeError, ValueError):
            continue
        if h in loaded and h not in skip_heads:
            loaded[h].add((sl.get("material") or "").strip().lower())
    gate = {}
    for t, typ in (slicer_types or {}).items():
        m = (typ or "").strip().lower()
        heads = {h for h, mats in loaded.items()
                 if mats and (not m or m in mats)}
        if nozzle_groups and t in nozzle_groups:
            heads &= set(nozzle_groups[t])
        gate[t] = heads
    for t, hs in (nozzle_groups or {}).items():
        if t not in gate:
            gate[t] = set(hs) - set(skip_heads)
    return gate


def _rgb(hexs):
    s = (hexs or "").strip().lower().lstrip("#")
    if len(s) < 6:
        return None
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except ValueError:
        return None


def _live_layout(c2h, slicer_colors, slicer_types, live_slots):
    """{color: head} -> {color: live slot dict}. The colours of one head go
    to distinct MMUs at that slot index, material-strict, closest colour
    first. None when the loaded spools cannot carry this head assignment."""
    from itertools import permutations
    per_head = {}
    for c, h in c2h.items():
        per_head.setdefault(h, []).append(c)
    out = {}
    for h, cols in per_head.items():
        cols = sorted(cols)
        cands = [sl for sl in (live_slots or []) if sl.get("slot") == h]
        best = None
        for perm in permutations(cands, len(cols)):
            cost = 0
            for c, sl in zip(cols, perm):
                m = (slicer_types.get(c) or "").strip().lower()
                if m and (sl.get("material") or "").strip().lower() != m:
                    cost = None
                    break
                a, b = _rgb(slicer_colors.get(c)), _rgb(sl.get("color"))
                cost += (sum((x - y) ** 2 for x, y in zip(a, b))
                         if a and b else 3 * 255 ** 2)
            if cost is not None and (best is None or cost < best[0]):
                best = (cost, perm)
        if best is None:
            return None
        for c, sl in zip(cols, best[1]):
            out[c] = sl
    return out


def _layout_from_live(c2h, slicer_colors, slicer_types, live_slots):
    """Mapping rows for a multi optimize/layer plan from the loaded spools,
    or None when the head assignment does not fit them."""
    picked = _live_layout(c2h, slicer_colors, slicer_types, live_slots)
    if picked is None:
        return None
    rows = []
    for c, sl in picked.items():
        same = ((_rgb(slicer_colors.get(c)) or 0)
                == (_rgb(sl.get("color")) or 1))
        rows.append((sl["ace"], sl["slot"], c, {
            "t":    c,
            "slot": {
                "ace":      sl["ace"],
                "slot":     sl["slot"],
                "material": sl.get("material") or "",
                "color":    (sl.get("color") or "").lower(),
            },
            "tier":      "exact_hex" if same else "fallback",
            "loose_mat": False,
        }))
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    return [r[3] for r in rows]


def _layout_from_head_assignment(c2h, slicer_colors, slicer_types):
    """{color: head} → a mapping list with (ace, slot=head) per colour. ACE
    within each head is first-come-first-served (sorted by T-index)."""
    head_ace = {h: 0 for h in range(4)}
    rows = []
    for c in sorted(c2h.keys(), key=lambda x: (c2h[x], x)):
        h = c2h[c]
        ace = head_ace[h]
        head_ace[h] += 1
        rows.append((ace, h, c, {
            "t":         c,
            "slot": {
                "ace":      ace,
                "slot":     h,
                "material": (slicer_types.get(c) or "") or "",
                "color":    (slicer_colors.get(c) or "").lower(),
            },
            "tier":      "planned",
            "loose_mat": False,
        }))
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    return [r[3] for r in rows]


def _swap_aware(pp, events, *, num_aces, layer_color_sets=None,
                allowed_heads=None):
    """compute_swap_aware_layout with the nozzle gate, tolerating an older
    post-processor on the printer: without the parameter the
    call degrades to today's unconstrained search rather than a 500."""
    kw = {"num_aces": num_aces}
    if layer_color_sets:
        kw["layer_color_sets"] = layer_color_sets
    if allowed_heads:
        try:
            return pp.compute_swap_aware_layout(
                events, allowed_heads=allowed_heads, **kw)
        except TypeError:
            pass
    return pp.compute_swap_aware_layout(events, **kw)


def build_one_plan(pp, plan_name, result, mapping,
                   slicer_colors=None, slicer_types=None, num_aces=4,
                   nozzle_groups=None, estimate_ctx=None,
                   live_slots=None, skip_heads=()):
    """One of the three multi-mode plans (slicer / optimize / layer).

    nozzle_groups ({T: allowed heads}) is the mixed-nozzle gate. The slicer
    plan gets it through match_colors_to_slots; optimize and layer build
    their own layout and would otherwise be free to move a filament onto a
    wrong-diameter nozzle.

    live_slots: with them, optimize and layer plan on the loaded spools
    (material gate per head, then a real slot per colour) and are printable
    as shown. Without them (old callers) they stay a loadout suggestion.
    """
    slicer_colors = slicer_colors or {}
    slicer_types  = slicer_types  or {}
    if live_slots is not None and plan_name != "slicer":
        nozzle_groups = material_gate(slicer_types, live_slots,
                                      nozzle_groups, skip_heads)

    def _mapping_for(c2h):
        if live_slots is None:
            return _layout_from_head_assignment(
                c2h, slicer_colors, slicer_types)
        return _layout_from_live(c2h, slicer_colors, slicer_types,
                                 live_slots)

    def _no_fit(reason):
        return {
            "feasible":     False,
            "swaps":        0,
            "tool_changes": tool_changes,
            "mapping":      [],
            "reason":       reason,
        }
    events = result.get("events") or []
    tool_changes = int(result.get("total_changes") or 0)

    if plan_name == "slicer":
        return attach_estimate(
            estimate_ctx,
            {
                "feasible":     True,
                "swaps":        _real_swap_count(events, mapping),
                "tool_changes": tool_changes,
                "mapping":      mapping,
            },
            events, assignment_from_mapping(mapping))

    if plan_name == "optimize":
        try:
            c2h, swaps = _swap_aware(pp, events, num_aces=num_aces,
                                     allowed_heads=nozzle_groups)
        except Exception:
            c2h, swaps = None, None
        if c2h is None:
            return {
                "feasible":     False,
                "swaps":        0,
                "tool_changes": tool_changes,
                "mapping":      [],
                "reason":       "no feasible head assignment",
            }
        opt_mapping = _mapping_for(c2h)
        if opt_mapping is None:
            return _no_fit("loaded spools do not fit this layout")
        return attach_estimate(
            estimate_ctx,
            {
                "feasible":     True,
                "swaps":        swaps,
                "tool_changes": tool_changes,
                "mapping":      opt_mapping,
            },
            events, assignment_from_mapping(opt_mapping))

    # plan_name == "layer"
    layer_info = result.get("layer_info") or {}
    layer_color_sets_raw = layer_info.get("layer_color_sets") or []
    layer_color_sets = [set(s) for s in layer_color_sets_raw]
    try:
        c2h, swaps = _swap_aware(
            pp, events, num_aces=num_aces,
            layer_color_sets=layer_color_sets if layer_color_sets else None,
            allowed_heads=nozzle_groups)
    except Exception:
        c2h, swaps = None, None
    if c2h is None:
        reason = "no layer-feasible head assignment"
        max_per = layer_info.get("max_per_layer", 0)
        if max_per > 4:
            reason = ">4 colors in some layer"
        return {
            "feasible":     False,
            "swaps":        0,
            "tool_changes": tool_changes,
            "mapping":      [],
            "reason":       reason,
        }
    layer_mapping = _mapping_for(c2h)
    if layer_mapping is None:
        return _no_fit("loaded spools do not fit this layout")
    return attach_estimate(
        estimate_ctx,
        {
            "feasible":     True,
            "swaps":        swaps,
            "tool_changes": tool_changes,
            "mapping":      layer_mapping,
            "reason":       "",
        },
        events, assignment_from_mapping(layer_mapping))


# --------------------------------------------------------------------------- #
# head-mode helpers (pure)                                                    #
# --------------------------------------------------------------------------- #

# Head-mode primitives the post-processor must provide. A post-processor older
# than the backend (e.g. a leftover in printer_data/config/tools/ on an install
# without the copy next to the backend) would raise a bare AttributeError ->
# HTTP 500. Check up front and raise a clear, actionable message instead.
_HEAD_MODE_PP_FUNCS = (
    "compute_head_mode_layout", "compute_head_mode_optimize",
    "head_mode_swap_count", "rewrite_head_mode_to_file")

def ensure_head_mode_support(pp):
    missing = [f for f in _HEAD_MODE_PP_FUNCS if not hasattr(pp, f)]
    if missing:
        raise RuntimeError(
            "post-processor is outdated (missing head-mode support: "
            + ", ".join(missing)
            + "). Re-run install_multiace.sh so the shipped "
              "post_process_virtual_toolheads.py is installed next to the "
              "web backend.")


def is_multi_ctx(head_ctx) -> bool:
    return (head_ctx or {}).get("mode") == "multi"


def manual_head_list(head_ctx) -> list:
    """[{head, material, color}] of the hand-fed (manual) heads in multi
    mode, identity possibly empty (then the head cannot pin, but its slot
    index is still dead for ACE colours)."""
    out = []
    for m in ((head_ctx or {}).get("manual_heads") or []):
        try:
            out.append({"head": int(m["head"]),
                        "material": (m.get("material") or "").strip(),
                        "color": (m.get("color") or "").strip()})
        except (KeyError, TypeError, ValueError):
            continue
    return out


# True brings the classic synthetic-T pipeline back for multi prints without
# colour copies, hand-fed heads or background swaps.
MULTI_CLASSIC_PIPELINE = False


def multi_assignment_shape(head_ctx) -> bool:
    """Multi mode uses the head-mode assignment pipeline (one target per
    colour, copies, pins, background-swap stamps). The classic synthetic-T
    pipeline only runs with MULTI_CLASSIC_PIPELINE."""
    if not is_multi_ctx(head_ctx):
        return False
    if not MULTI_CLASSIC_PIPELINE:
        return True
    return (max_copies(head_ctx) > 1 or bool(manual_head_list(head_ctx))
            or multi_bg_possible(head_ctx))


def bg_initial_load(head_ctx) -> bool:
    """[ace_bg_swap] initial_load of the printer (background load at print
    start). Missing (older engine) = on, the behaviour before the switch."""
    v = (head_ctx or {}).get("bg_initial_load")
    return True if v is None else bool(v)


def multi_bg_units(head_ctx):
    """Multi mode: the connected MMUs a background swap may move, i.e. the
    lane-concurrent ones (one unit feeds several heads there, so a bg op
    can run next to the printing lane only on such a unit). None in head
    mode = no limit (one MMU per head)."""
    if not is_multi_ctx(head_ctx):
        return None
    try:
        units = {int(a) for a in
                 ((head_ctx or {}).get("concurrent_aces") or [])}
    except (TypeError, ValueError):
        return set()
    conn = connected_aces(head_ctx)
    if conn is not None:
        units &= conn
    return units


def multi_bg_possible(head_ctx) -> bool:
    """Multi mode with background swaps: a swap there moves two units (old
    and new slot of the head), both lane-concurrent - so at least two such
    units, the bg engine and a bg-enabled head."""
    if not is_multi_ctx(head_ctx):
        return False
    ctx = head_ctx or {}
    return (bool(ctx.get("bg_available")) and bool(ctx.get("bg_heads"))
            and len(multi_bg_units(ctx) or ()) >= 2)


def bg_heads_of(head_ctx) -> list:
    """The bg-enabled heads a plan may use: the persisted list, empty in
    multi mode unless background swaps are possible there."""
    heads = []
    for h in ((head_ctx or {}).get("bg_heads") or []):
        try:
            heads.append(int(h))
        except (TypeError, ValueError):
            continue
    if is_multi_ctx(head_ctx) and not multi_bg_possible(head_ctx):
        return []
    return heads


def connected_aces(head_ctx: dict):
    """Set of connected MMU indices from head_ctx, or None when the context
    carries no unit list (older backend, Klipper not answering): callers
    then plan as before."""
    conn = (head_ctx or {}).get("connected_aces")
    if conn is None:
        return None
    try:
        return {int(a) for a in conn}
    except (TypeError, ValueError):
        return None


def unconnected_heads(head_ctx: dict) -> list:
    """Head mode: the MMU-fed heads whose wired MMU is not connected, as
    [{'head': h, 'ace': a}]. They get no targets; the preview names them
    so the user can connect the unit or switch the head to feeder."""
    head_ctx = head_ctx or {}
    conn = connected_aces(head_ctx)
    if conn is None or is_multi_ctx(head_ctx):
        return []
    raw = head_ctx.get("head_ace") or {}
    out = []
    for h in sorted({int(x) for x in (head_ctx.get("ace_heads") or [])}):
        try:
            a = int(raw.get(str(h), raw.get(h, h)))
        except (TypeError, ValueError):
            a = h
        if a not in conn:
            out.append({"head": h, "ace": a})
    return out


def head_maps(head_ctx: dict, pp=None) -> tuple:
    """Resolve the ACE-head topology from head_ctx into the maps the matcher
    needs: (ace_heads, ace_head_of_ace, ace_num_of_head, feeder_heads).
      ace_heads        - sorted list of ACE-driven head indices.
      ace_head_of_ace  - {ace_index: head} (each ACE feeds exactly one head).
      ace_num_of_head  - {head: ace_index} (the inverse, for output entries).
      feeder_heads     - the non-ACE heads available to pin.
    Falls back to the legacy single ACE head (head_ctx['ace_head']) when no
    ace_heads list is present, so an older context still works.

    MULTI (head_ctx mode 'multi', pp given): slot N of every ACE feeds
    head N, so ace_head_of_ace is a pp.MultiTopology resolver over the
    non-manual heads, ace_num_of_head is a placeholder and feeder_heads
    are the manual (hand-fed) heads = the pin candidates."""
    head_ctx = head_ctx or {}
    if is_multi_ctx(head_ctx):
        topo_cls = getattr(pp, "MultiTopology", None)
        if topo_cls is None:
            raise RuntimeError(
                "post-processor outdated: multi-mode colour copies / manual "
                "heads need a newer post_process_virtual_toolheads.py")
        manual = sorted({m["head"] for m in manual_head_list(head_ctx)})
        ace_heads = [h for h in range(4) if h not in manual]
        # Every connected MMU counts, also one with no spool in it yet (a
        # proposal may ask for spools there).
        num_aces = int(head_ctx.get("num_aces") or 4)
        conn = connected_aces(head_ctx)
        if conn:
            num_aces = max(conn) + 1
        topo = topo_cls(ace_heads, num_aces)
        return ace_heads, topo, {h: 0 for h in ace_heads}, manual
    ace_heads = [int(h) for h in (head_ctx.get("ace_heads") or [])]
    raw = head_ctx.get("head_ace") or {}
    head_ace = {}
    for h in range(4):
        try:
            head_ace[h] = int(raw.get(str(h), raw.get(h, h)))
        except (TypeError, ValueError):
            head_ace[h] = h
    if not ace_heads:
        ace_heads = [int(head_ctx.get("ace_head", 3) or 3)]
    ace_heads = sorted(set(ace_heads))
    # A head whose wired MMU is not connected is neither an MMU head (no
    # slots to plan) nor a feeder (the user did not declare one).
    conn = connected_aces(head_ctx)
    dead = ({h for h in ace_heads if head_ace.get(h, h) not in conn}
            if conn is not None else set())
    ace_heads = [h for h in ace_heads if h not in dead]
    ace_num_of_head = {h: head_ace.get(h, h) for h in ace_heads}
    ace_head_of_ace = {ace_num_of_head[h]: h for h in ace_heads}
    feeder_heads = [h for h in range(4)
                    if h not in ace_heads and h not in dead]
    return ace_heads, ace_head_of_ace, ace_num_of_head, feeder_heads


def _slot_head_fn(pp, ace_head_of_ace):
    """(ace, slot) -> head or None, from the post-processor's resolver
    when it has one (multi topology needs it), else the head-mode dict."""
    fn = getattr(pp, "_head_of_fn", None)
    if fn is not None:
        return fn(ace_head_of_ace)
    head_of_ace = {int(a): int(h) for a, h in (ace_head_of_ace or {}).items()}
    return lambda a, s: head_of_ace.get(int(a))


def head_mode_targets(pp, feeders: list, ace_slots: list,
                      ace_head_of_ace: dict) -> list:
    """The dropdown universe: each pin-able feeder + each ACE slot on a wired
    ACE (tagged with the ACE head that feeds it), with an id."""
    targets = []
    for f in feeders:
        targets.append({
            "id": "feeder-%d" % f["head"], "kind": "pin", "head": f["head"],
            "material": f["material"], "color": (f["color"] or "").lower(),
            "name": pp.approx_color_name(f["color"]) or ""})
    head_of = _slot_head_fn(pp, ace_head_of_ace)
    for s in sorted(ace_slots, key=lambda x: (x["ace"], x["slot"])):
        h = head_of(s["ace"], s["slot"])
        if h is None:
            continue                       # slot no ACE-fed head can use
        targets.append({
            "id": "slot-%d-%d" % (s["ace"], s["slot"]), "kind": "ace",
            "head": h,
            "ace": s["ace"], "slot": s["slot"],
            "material": s["material"], "color": (s["color"] or "").lower(),
            "subtype": s.get("subtype") or "",
            "name": pp.approx_color_name(s["color"]) or ""})
    return targets


def head_target_id(e: dict):
    if not e:
        return None
    if e.get("kind") == "pin":
        return "feeder-%d" % e["head"]
    if e.get("kind") == "ace":
        return "slot-%d-%d" % (e["ace"], e["slot"])
    return None


def assignment_from_target_ids(target_ids: dict, targets: list) -> dict:
    """Rebuild {t: entry} from the frontend's {t: target_id} via the universe.
    The ACE head of an 'ace' target comes from the target itself (each ACE is
    wired to one head)."""
    by_id = {t["id"]: t for t in targets}
    out = {}
    for k, tid in (target_ids or {}).items():
        try:
            t = int(k)
        except (TypeError, ValueError):
            continue
        tgt = by_id.get(tid)
        if tgt is None:
            out[t] = {"kind": "none"}
        elif tgt["kind"] == "pin":
            out[t] = {"kind": "pin", "head": tgt["head"]}
        else:
            out[t] = {"kind": "ace", "head": tgt["head"],
                      "ace": tgt["ace"], "slot": tgt["slot"]}
    return out


def max_copies(head_ctx) -> int:
    """The printer's preflight_max_copies setting (1 = one target per colour,
    today's behaviour), carried in head_ctx like pickup_cleaning."""
    try:
        return max(1, min(4, int((head_ctx or {}).get("max_copies", 1) or 1)))
    except (TypeError, ValueError):
        return 1


def color_copies(pp, assignment, slicer_colors, slicer_types, ace_slots,
                 ace_head_of_ace, head_ctx, nozzle_groups=None) -> dict:
    """{t: [extra 'ace' entries]}: second spools of a slicer colour that are
    LOADED on another head and unclaimed by the assignment, capped by the
    max_copies setting (1 -> {} and every consumer stays byte-identical).
    Soft-degrading: an older post-processor without detect_color_copies
    yields {}."""
    limit = max_copies(head_ctx)
    if limit <= 1:
        return {}
    det = getattr(pp, "detect_color_copies", None)
    if det is None:
        return {}
    strict = bool((head_ctx or {}).get("copies_strict"))
    try:
        try:
            found = det(assignment, slicer_colors, slicer_types, ace_slots,
                        ace_head_of_ace, nozzle_groups=nozzle_groups,
                        strict=strict) or {}
        except TypeError:
            # older post-processor without the strict kwarg
            found = det(assignment, slicer_colors, slicer_types, ace_slots,
                        ace_head_of_ace, nozzle_groups=nozzle_groups) or {}
    except Exception:
        return {}
    return {t: list(lst[:limit - 1]) for t, lst in found.items() if lst}


def copies_from_target_ids(copy_ids: dict, assignment: dict, targets: list,
                           head_ctx) -> dict:
    """Rebuild {t: [entries]} from the frontend's {t: [target_id, ...]}
    (the copies the preview showed, sent verbatim so the print matches it).
    Only ACE targets count, never the colour's own primary target or a
    target on the primary's head, capped by max_copies."""
    limit = max_copies(head_ctx)
    out = {}
    if limit <= 1:
        return out
    by_id = {t["id"]: t for t in targets}
    for k, ids in (copy_ids or {}).items():
        try:
            t = int(k)
        except (TypeError, ValueError):
            continue
        prim = (assignment or {}).get(t) or {}
        if prim.get("kind") not in ("ace", "pin"):
            continue
        heads = {prim.get("head")}
        lst = []
        for tid in (ids or []):
            tg = by_id.get(tid)
            if not tg or tg.get("kind") != "ace" or tg["head"] in heads:
                continue
            lst.append({"kind": "ace", "head": tg["head"],
                        "ace": tg["ace"], "slot": tg["slot"]})
            heads.add(tg["head"])
            if len(lst) >= limit - 1:
                break
        if lst:
            out[t] = lst
    return out


def head_swaps_with_copies(pp, events, assignment, copies, bg_heads=None):
    """head_mode_swap_count honoring copies where the post-processor can
    (bg_heads = the plan's tie-break, same as the rewriter)."""
    if copies:
        try:
            return pp.head_mode_swap_count(events, assignment, copies,
                                           bg_heads=bg_heads)
        except TypeError:
            pass
        try:
            return pp.head_mode_swap_count(events, assignment, copies)
        except TypeError:
            pass
    return pp.head_mode_swap_count(events, assignment)


def _estimate_summary(ctx, events, assignment, copies):
    """{added_s, total_s} of one plan, or None without an estimate."""
    plan = attach_estimate(ctx, {"feasible": True}, events, assignment,
                           copies)
    est = plan.get("estimate")
    if not est:
        return None
    return {"added_s": est["added_s"], "total_s": est["total_s"]}


def copy_plan(pp, events, assignment, head_ctx, ace_head_of_ace, copies,
              bg_heads=None, nozzle_groups=None, estimate_ctx=None) -> dict:
    """The loadout suggestion for the Multifilament row: which colours to
    load once more, into which EMPTY slot (head_ctx['empty_slots']), and
    the swap count and, with an estimate context, the time before/after.
    max_copies 1 -> no suggestion."""
    limit = max_copies(head_ctx)
    out = {"max_copies": limit, "suggestions": [],
           "swaps_before": None, "swaps_after": None}
    fn = getattr(pp, "plan_color_copies", None)
    if limit <= 1 or fn is None:
        return out
    try:
        res = fn(events, assignment,
                 list((head_ctx or {}).get("empty_slots") or []),
                 ace_head_of_ace, limit, existing_copies=copies,
                 bg_heads=bg_heads, nozzle_groups=nozzle_groups) or {}
    except Exception:
        return out
    out["swaps_before"] = res.get("swaps_before")
    out["swaps_after"] = res.get("swaps_after")
    out["suggestions"] = [
        {"t": int(s["t"]), "ace": int(s["ace"]), "slot": int(s["slot"]),
         "head": int(s["head"]), "swaps": int(s["swaps"])}
        for s in (res.get("suggestions") or [])]
    if estimate_ctx and out["suggestions"]:
        # The same plan with the suggested copies loaded: what they buy in
        # minutes, not only in swaps.
        suggested = {t: [dict(x) for x in lst[1:]]
                     for t, lst in (res.get("targets") or {}).items()
                     if len(lst) > 1}
        out["estimate_before"] = _estimate_summary(
            estimate_ctx, events, assignment, copies)
        out["estimate_after"] = _estimate_summary(
            estimate_ctx, events, assignment, suggested)
    return out


def proposal_copies(pp, events, assignment, head_ctx, ace_head_of_ace,
                    num_slots=4, bg_heads=None, nozzle_groups=None) -> dict:
    """Colour copies for a PROPOSED loadout (optimize / layer / color): the
    proposal ignores the current load, so every slot of an ACE head that the
    proposal leaves free is a candidate for a second spool of a colour.
    Same greedy as the loadout suggestion. Returns {t: [copy entries]};
    {} when max_copies is 1 or nothing saves a swap. Preview and print call
    this with the same inputs, so both see the same copies."""
    limit = max_copies(head_ctx)
    fn = getattr(pp, "plan_color_copies", None)
    if limit <= 1 or fn is None or not assignment:
        return {}
    used = set()
    for e in assignment.values():
        if e and e.get("kind") == "ace":
            used.add((int(e["ace"]), int(e["slot"])))
    _all = getattr(pp, "_all_ace_slots", None)
    if _all is not None:
        free = [{"ace": int(a), "slot": int(si)}
                for a, si, _h in _all(ace_head_of_ace, num_slots)
                if (int(a), int(si)) not in used]
    else:
        free = [{"ace": int(a), "slot": si}
                for a in (ace_head_of_ace or {}) for si in range(num_slots)
                if (int(a), si) not in used]
    try:
        res = fn(events, assignment, free, ace_head_of_ace, limit,
                 existing_copies={}, bg_heads=bg_heads,
                 nozzle_groups=nozzle_groups) or {}
    except Exception:
        return {}
    out = {}
    for t, lst in (res.get("targets") or {}).items():
        if len(lst) > 1:
            out[t] = [dict(x) for x in lst[1:]]
    return out


def _bg_context(pp, head_ctx, plan_proxy, events):
    """(event_times, bg_heads, bg_available) for the bg-aware preflight
    bits, all soft-degrading: an older post-processor without the time
    parser, a file without M73, or a misaligned event list simply yield
    event_times=None (bg windows unknown - everything reports/optimizes
    like before)."""
    bg_heads = bg_heads_of(head_ctx)
    bg_available = bool((head_ctx or {}).get("bg_available"))
    if is_multi_ctx(head_ctx) and not multi_bg_possible(head_ctx):
        # Multi: one MMU feeds several heads, so background swaps need two
        # lane-concurrent units; without them none, even when the persisted
        # bg head list still carries ticks.
        bg_available = False
    parse_t = getattr(pp, "parse_toolchanges_with_times", None)
    event_times = None
    if parse_t is not None:
        try:
            ev_t, times = parse_t(plan_proxy)
            if list(ev_t) == list(events) and any(
                    t is not None for t in times):
                event_times = times
        except Exception:
            event_times = None
    return event_times, bg_heads, bg_available


def _bg_stamp_kw(bg_stamps, bg_units, cut_heads=None):
    """Rewriter kwargs for the bg stamps: bg_units only when there is a
    limit (multi), cut_heads only when a head has a cutter, so a
    post-processor without the params still runs the head-mode rewrite
    unchanged."""
    kw = {"bg_stamps": bool(bg_stamps)}
    if bg_units is not None:
        kw["bg_units"] = sorted(bg_units)
    if cut_heads:
        kw["cut_heads"] = sorted(int(h) for h in cut_heads)
    return kw


def _bg_stats_for(pp, events, assignment, event_times, bg_heads,
                  copies=None, bg_units=None):
    """head_mode_bg_stats, soft-degrading (older pp -> None). Details are
    dropped from the wire format (the counts drive the UI line). With
    copies the stats follow the dynamic plan (an older pp without the
    kwarg falls back to the static walk)."""
    fn = getattr(pp, "head_mode_bg_stats", None)
    if fn is None or assignment is None:
        return None
    try:
        try:
            if bg_units is not None:
                st = fn(events, assignment, event_times=event_times,
                        bg_heads=bg_heads, copies=copies,
                        bg_units=bg_units)
            else:
                st = fn(events, assignment, event_times=event_times,
                        bg_heads=bg_heads, copies=copies)
        except TypeError:
            st = fn(events, assignment, event_times=event_times,
                    bg_heads=bg_heads)
        st.pop("details", None)
        return st
    except Exception:
        return None


def plan_scope(value) -> str:
    """'reorder' (plan on the loaded spools) or 'all' (a load proposal over
    every slot of the connected MMUs). Anything else reads as 'all', the
    behaviour before the switch."""
    return "reorder" if str(value or "").strip().lower() == "reorder" \
        else "all"


def _mat(value) -> str:
    return (value or "").strip().lower()


LOCK_NEAR = 60.0          # a colour this close is the locked spool's own


def locked_slots(head_ctx, live_slots):
    """The slots a plan must leave as they are: eject-locked slots, when
    head_ctx keep_locked is on (default). Each as its live slot (identity),
    or a bare {ace, slot} when it has no declared spool."""
    hc = head_ctx or {}
    if not hc.get("keep_locked", True):
        return []
    by = {}
    for sl in live_slots or []:
        try:
            by["%d_%d" % (int(sl["ace"]), int(sl["slot"]))] = sl
        except (KeyError, TypeError, ValueError):
            continue
    out = []
    for k in sorted({str(x) for x in hc.get("eject_lock") or []}):
        try:
            a, sl = (int(x) for x in k.split("_"))
        except ValueError:
            continue
        out.append(by.get(k) or {"ace": a, "slot": sl, "material": "",
                                 "color": ""})
    return out


def lock_fits(sl, t, slicer_colors, slicer_types):
    """True when slicer colour t is what the locked slot holds. After
    pick_lock_colours a locked slot serves exactly its one picked colour."""
    if "_t" in sl:
        return sl["_t"] == t
    a, b = _rgb((slicer_colors or {}).get(t)), _rgb(sl.get("color"))
    if not a or not b:
        return False
    m = _mat((slicer_types or {}).get(t))
    if m and _mat(sl.get("material")) != m:
        return False
    return sum((x - y) ** 2 for x, y in zip(a, b)) ** 0.5 <= LOCK_NEAR


def pick_lock_colours(pp, locked, colours, slicer_colors, slicer_types,
                      slicer_subtypes=None):
    """Each locked spool serves ONE colour: of the colours that fit it, the
    one of the same sub-type first, then the closest colour, then the lowest
    T. Two white colours (one of them support) must not both be tied to a
    locked white support spool. Returns the slots with "_t" set (None when
    no colour of this print is its own)."""
    sub = getattr(pp, "subtype_key", None)
    t_sub = ({t: sub(v) for t, v in (slicer_subtypes or {}).items()}
             if sub else {})
    taken, out = set(), []
    for sl in locked or []:
        s_sub = sub(sl.get("subtype")) if sub else ""
        best = None
        for t in sorted(colours):
            if t in taken or not lock_fits(sl, t, slicer_colors,
                                           slicer_types):
                continue
            a, b = t_sub.get(t, ""), s_sub
            score = 2 if a and b and a == b else (0 if a and b else 1)
            ca = _rgb((slicer_colors or {}).get(t))
            cb = _rgb(sl.get("color"))
            dist = sum((x - y) ** 2 for x, y in zip(ca, cb))
            key = (-score, dist, t)
            if best is None or key < best[0]:
                best = (key, t)
        t = best[1] if best else None
        if t is not None:
            taken.add(t)
        out.append(dict(sl, _t=t))
    return out


def _lock_heads(pp, locked, colours, slicer_colors, slicer_types, topology):
    """(lock_of_t {t: set(heads)}, unused {head: count}): the heads a colour
    must print on because its spool is locked there, and per head the
    locked slots no colour of this print can use (they hold a slot)."""
    slot_head = _slot_head_fn(pp, topology)
    lock_of_t, unused = {}, {}
    for sl in locked or []:
        try:
            h = slot_head(int(sl["ace"]), int(sl["slot"]))
        except (KeyError, TypeError, ValueError):
            continue
        if h is None:
            continue
        mine = [t for t in colours
                if lock_fits(sl, t, slicer_colors, slicer_types)]
        for t in mine:
            lock_of_t.setdefault(t, set()).add(h)
        if not mine:
            unused[h] = unused.get(h, 0) + 1
    return lock_of_t, unused


def respect_locks(pp, assignment, locked, slicer_colors, slicer_types,
                  topology, ace_num_of_head, num_slots):
    """Scope 'all': put each colour whose spool is locked onto that slot
    and keep every other colour off locked slots. None when a head runs
    out of free slots."""
    if not locked or not assignment:
        return assignment
    slot_head = _slot_head_fn(pp, topology)
    multi = type(topology).__name__ == "MultiTopology"
    lock_by_head = {}
    for sl in locked:
        try:
            h = slot_head(int(sl["ace"]), int(sl["slot"]))
        except (KeyError, TypeError, ValueError):
            continue
        if h is not None:
            lock_by_head.setdefault(h, []).append(sl)
    out = dict(assignment)
    per_head = {}
    for t, e in assignment.items():
        if (e or {}).get("kind") == "ace":
            per_head.setdefault(e["head"], []).append(t)
    for h, cols in per_head.items():
        locks = lock_by_head.get(h) or []
        if not locks:
            continue
        if multi:
            spots = [(a, h) for a in range(int(num_slots))]
        else:
            a0 = int((ace_num_of_head or {}).get(h, h))
            spots = [(a0, sl) for sl in range(int(num_slots))]
        lockset = {(int(x["ace"]), int(x["slot"])) for x in locks}
        place, left = {}, []
        for t in sorted(cols, key=lambda c: (out[c].get("ace"),
                                             out[c].get("slot"))):
            hit = next((x for x in locks
                        if (int(x["ace"]), int(x["slot"])) not in
                        place.values()
                        and lock_fits(x, t, slicer_colors, slicer_types)),
                       None)
            if hit is not None:
                place[t] = (int(hit["ace"]), int(hit["slot"]))
            else:
                left.append(t)
        free = [p for p in spots if p not in lockset
                and p not in place.values()]
        if len(left) > len(free):
            return None
        for t, p in zip(left, free):
            place[t] = p
        for t, (a, sl) in place.items():
            out[t] = dict(out[t], ace=a, slot=sl)
    return out


def reorder_inputs(pp, colours, slicer_types, feeders, ace_heads,
                   ace_head_of_ace, live_slots, nozzle_groups=None,
                   locked=None, slicer_colors=None):
    """(allowed, capacity, accept) for compute_head_mode_optimize so a
    proposal only uses the loaded spools: a colour may go to an MMU head
    that has a loaded slot of its material, or to a hand-fed/feeder head
    declared with it; a head holds as many colours as it has loaded slots,
    material by material."""
    slot_head = _slot_head_fn(pp, ace_head_of_ace)
    mats = {int(h): [] for h in ace_heads}
    lockset = {(int(x["ace"]), int(x["slot"])) for x in locked or []}
    lock_of_t, _unused = _lock_heads(pp, locked, colours, slicer_colors,
                                     slicer_types, ace_head_of_ace)
    for sl in live_slots or []:
        try:
            h = slot_head(int(sl["ace"]), int(sl["slot"]))
            key = (int(sl["ace"]), int(sl["slot"]))
        except (KeyError, TypeError, ValueError):
            continue
        # a locked spool no colour of this print matches holds its slot
        if key in lockset and not any(
                lock_fits(sl, t, slicer_colors, slicer_types)
                for t in colours):
            continue
        if h in mats:
            mats[h].append(_mat(sl.get("material")))
    feeder_mat = {}
    for f in feeders or []:
        try:
            feeder_mat[int(f["head"])] = _mat(f.get("material"))
        except (KeyError, TypeError, ValueError):
            continue
    allowed = {}
    for t in colours:
        m = _mat((slicer_types or {}).get(t))
        heads = {h for h, ms in mats.items() if ms and (not m or m in ms)}
        heads |= {h for h, fm in feeder_mat.items()
                  if fm and (not m or fm == m)}
        if nozzle_groups and t in nozzle_groups:
            heads &= set(nozzle_groups[t])
        if t in lock_of_t:
            # its spool is locked: only that head (or a feeder that holds
            # the same material - a different spool, nothing moves)
            heads &= lock_of_t[t] | set(feeder_mat)
        allowed[t] = heads
    capacity = {h: len(ms) for h, ms in mats.items()}

    def accept(c2h):
        need = {}
        for t, h in c2h.items():
            if h in mats:
                need.setdefault(h, []).append(_mat((slicer_types or {}).get(t)))
        for h, wants in need.items():
            have = list(mats[h])
            for m in sorted(wants, key=lambda x: not x):
                if m:
                    if m not in have:
                        return False
                    have.remove(m)
                elif have:
                    have.pop()
                else:
                    return False
        return True

    return allowed, capacity, accept


SUBTYPE_MISMATCH_COST = 3 * 255 ** 2   # a known different sub-type comes last


def fit_to_loaded(pp, assignment, slicer_colors, slicer_types, live_slots,
                  ace_head_of_ace, slicer_subtypes=None, locked=None):
    """Give every MMU colour of a proposal a loaded slot of its head:
    material-strict, closest colour first, a slot of a known different
    sub-type (support, matte, ...) only as a last resort. None when the
    loaded spools cannot carry it."""
    sub_key = getattr(pp, "subtype_key", None)
    t_sub = ({t: sub_key(v) for t, v in (slicer_subtypes or {}).items()}
             if sub_key else {})
    if not any(t_sub.values()):
        sub_key = None                 # the file names no sub-type: as before
    from itertools import permutations
    slot_head = _slot_head_fn(pp, ace_head_of_ace)
    lockset = {(int(x["ace"]), int(x["slot"])) for x in locked or []}
    by_head = {}
    for sl in live_slots or []:
        try:
            h = slot_head(int(sl["ace"]), int(sl["slot"]))
        except (KeyError, TypeError, ValueError):
            continue
        if h is not None:
            by_head.setdefault(h, []).append(sl)
    per_head = {}
    for t, e in (assignment or {}).items():
        if (e or {}).get("kind") == "ace":
            per_head.setdefault(e["head"], []).append(t)
    out = dict(assignment)
    for h, cols in per_head.items():
        cols = sorted(cols)
        best = None
        for perm in permutations(by_head.get(h, []), len(cols)):
            cost = 0
            for c, sl in zip(cols, perm):
                m = _mat((slicer_types or {}).get(c))
                if m and _mat(sl.get("material")) != m:
                    cost = None
                    break
                if lockset:
                    here = (int(sl["ace"]), int(sl["slot"])) in lockset
                    fits = here and lock_fits(sl, c, slicer_colors,
                                              slicer_types)
                    mine = any(lock_fits(x, c, slicer_colors, slicer_types)
                               and slot_head(int(x["ace"]),
                                             int(x["slot"])) == h
                               for x in locked)
                    # a locked spool serves only its own colour, and that
                    # colour takes its locked spool, not another one
                    if (here and not fits) or (mine and not fits):
                        cost = None
                        break
                a, b = _rgb((slicer_colors or {}).get(c)), _rgb(sl.get("color"))
                cost += (sum((x - y) ** 2 for x, y in zip(a, b))
                         if a and b else 3 * 255 ** 2)
                ts = t_sub.get(c) if sub_key else ""
                ss = sub_key(sl.get("subtype")) if sub_key else ""
                if ts and ss:
                    cost += 0 if ts == ss else SUBTYPE_MISMATCH_COST
                elif ts or ss:
                    cost += 1          # one side unknown: the exact pair wins
            if cost is not None and (best is None or cost < best[0]):
                best = (cost, perm)
        if best is None:
            return None
        for c, sl in zip(cols, best[1]):
            same = ((_rgb((slicer_colors or {}).get(c)) or 0)
                    == (_rgb(sl.get("color")) or 1))
            out[c] = {"kind": "ace", "head": h, "ace": int(sl["ace"]),
                      "slot": int(sl["slot"]),
                      "tier": "exact_hex" if same else "fallback"}
    return out


NO_FIT_REASON = "loaded spools do not fit this layout"


def proposal_assignment(pp, events, feeder_heads, ace_heads, ace_num_of_head,
                        num_slots, layer_sets, *, event_times=None,
                        bg_heads=None, flush_matrix=None, objective="time",
                        topology=None, scope="all", feeders=None,
                        live_slots=None, slicer_colors=None,
                        slicer_types=None, nozzle_groups=None,
                        slicer_subtypes=None, locked=None):
    """The optimize / layer / colour plan as (assignment, swaps, reason).
    locked: slots whose spool stays put (locked_slots).
    scope 'all': the free load proposal. scope 'reorder': the same search
    limited to the loaded spools, every colour on a real loaded slot.
    Preview and print both call this, so they agree."""
    args = (events, feeder_heads, ace_heads, ace_num_of_head, num_slots)
    if locked:
        locked = pick_lock_colours(
            pp, locked, set(slicer_colors or {}) | set(events or []),
            slicer_colors, slicer_types, slicer_subtypes)
    kw = dict(layer_color_sets=layer_sets, event_times=event_times,
              bg_heads=bg_heads, flush_matrix=flush_matrix,
              objective=objective, topology=topology)
    if plan_scope(scope) == "reorder":
        colours = set(slicer_colors or {}) | set(events or [])
        allowed, capacity, accept = reorder_inputs(
            pp, colours, slicer_types, feeders, ace_heads, topology,
            live_slots, nozzle_groups, locked, slicer_colors)
        try:
            assignment, _swaps = pp.compute_head_mode_optimize(
                *args, allowed=allowed, capacity=capacity, accept=accept,
                **kw)
        except TypeError:
            return None, None, "post-processor outdated"
        if assignment is not None:
            assignment = fit_to_loaded(pp, assignment, slicer_colors,
                                       slicer_types, live_slots, topology,
                                       slicer_subtypes, locked)
        if assignment is None:
            return None, None, (
                "no layer-feasible loadout on the loaded spools"
                if layer_sets else NO_FIT_REASON)
        return assignment, pp.head_mode_swap_count(events, assignment), ""
    if locked:
        # locked spools stay: a head holds fewer free slots, a colour whose
        # spool is locked prints on that head
        colours = set(slicer_colors or {}) | set(events or [])
        lock_of_t, unused = _lock_heads(pp, locked, colours, slicer_colors,
                                        slicer_types, topology)
        kw["capacity"] = {h: max(0, int(num_slots) - unused.get(h, 0))
                          for h in ace_heads}
        if lock_of_t:
            heads = set(ace_heads) | set(feeder_heads)
            kw["allowed"] = {t: (lock_of_t[t] | set(feeder_heads))
                             if t in lock_of_t else set(heads)
                             for t in colours}
            if nozzle_groups:
                for t in kw["allowed"]:
                    if t in nozzle_groups:
                        kw["allowed"][t] &= set(nozzle_groups[t])
    try:
        assignment, swaps = pp.compute_head_mode_optimize(*args, **kw)
    except TypeError:
        # older post-processor without the newer kwargs
        assignment, swaps = pp.compute_head_mode_optimize(
            *args, layer_color_sets=layer_sets)
    if assignment is not None and locked:
        assignment = respect_locks(pp, assignment, locked, slicer_colors,
                                   slicer_types, topology, ace_num_of_head,
                                   num_slots)
        if assignment is not None:
            swaps = pp.head_mode_swap_count(events, assignment)
    if assignment is None:
        return None, None, ("no layer-feasible loadout" if layer_sets
                            else "too many colours for the loadout")
    return assignment, swaps, ""


def check_plan_loaded(assignment, copies, slicer_types, live_slots, feeders):
    """Last check before a proposed plan prints: every slot it uses must
    hold a declared spool of the colour's material, every pinned head its
    material. Otherwise the print would load the wrong filament or stop at
    the first swap."""
    by_key = {}
    for sl in live_slots or []:
        try:
            by_key[(int(sl["ace"]), int(sl["slot"]))] = _mat(sl.get("material"))
        except (KeyError, TypeError, ValueError):
            continue
    feeder_mat = {}
    for f in feeders or []:
        try:
            feeder_mat[int(f["head"])] = _mat(f.get("material"))
        except (KeyError, TypeError, ValueError):
            continue
    rows = [(t, e) for t, e in sorted((assignment or {}).items())]
    for t, lst in sorted((copies or {}).items()):
        rows.extend((t, e) for e in lst)
    bad = []
    for t, e in rows:
        want = _mat((slicer_types or {}).get(t))
        kind = (e or {}).get("kind")
        try:
            if kind == "ace":
                key = (int(e["ace"]), int(e["slot"]))
                where = "MMU %d slot %d" % (key[0] + 1, key[1] + 1)
                have = by_key.get(key)
                if have is None:
                    bad.append("T%d %s -> %s (no declared spool)"
                               % (int(t) + 1, want.upper() or "?", where))
                elif want and have and have != want:
                    bad.append("T%d %s -> %s (%s)" % (
                        int(t) + 1, want.upper(), where, have.upper()))
            elif kind == "pin":
                have = feeder_mat.get(int(e["head"]))
                if want and have and have != want:
                    bad.append("T%d %s -> head %d (%s)" % (
                        int(t) + 1, want.upper(), int(e["head"]) + 1,
                        have.upper()))
        except (KeyError, TypeError, ValueError):
            continue
    if bad:
        raise PreflightRejected(
            "the loaded spools do not match this plan, load them as shown "
            "first: " + "; ".join(bad))


def _not_worse(a, b):
    """a's value is not above b's; a missing value on either side counts
    as no difference."""
    if a is None or b is None:
        return True
    return a <= b + 1e-9


def _loaded_as_proposal(pp, loadout, assignment, copies, slicer_colors,
                        events, estimate_ctx, flush_matrix):
    """The plan as loaded, in the shape of a proposal plan (mapping rows with
    head / ace / slot), or None when it does not cover every colour."""
    if not loadout.get("feasible"):
        return None
    mapping = []
    for t in sorted(slicer_colors.keys()):
        e = assignment.get(t)
        if not e or e.get("kind") not in ("ace", "pin"):
            return None
        mapping.append({"t": t, "kind": e["kind"], "head": e.get("head"),
                        "ace": e.get("ace"), "slot": e.get("slot"),
                        "tier": e.get("tier")})
    for t, lst in (copies or {}).items():
        for e in lst:
            mapping.append({"t": t, "kind": "ace", "head": e.get("head"),
                            "ace": e.get("ace"), "slot": e.get("slot"),
                            "tier": "copy"})
    _kind_rank = {"pin": 0, "ace": 1}
    mapping.sort(key=lambda m: (
        _kind_rank.get(m.get("kind"), 2),
        m.get("ace") if m.get("ace") is not None else 99,
        m.get("slot") if m.get("slot") is not None else 99,
        m.get("head") if m.get("head") is not None else 99,
        m.get("t", 0)))
    out = {"feasible": True, "swaps": loadout.get("swaps"),
           "mapping": mapping}
    if loadout.get("bg") is not None:
        out["bg"] = loadout["bg"]
    fc_fn = getattr(pp, "head_mode_flush_cost", None)
    if flush_matrix is not None and fc_fn is not None:
        try:
            fc = fc_fn(events, assignment, flush_matrix)
            if fc is not None:
                out["flush_g"] = round(fc * 1.24 / 1000.0, 1)
        except Exception:
            pass
    attach_estimate(estimate_ctx, out, events, assignment, copies)
    return out


def prefer_loaded_on_tie(plans, loaded, keys=("optimize", "layer", "color")):
    """A proposal over all slots that gains nothing over the spools as
    loaded (swaps, time and, for the colour plan, purge) is replaced by the
    plan as loaded: no spool to move. Without this a tie picks any equally
    good layout and asks the user to re-stick spools for nothing. Layer
    only takes it when the loaded spools need no swap at all (the loaded
    plan may swap mid-layer)."""
    if not loaded:
        return
    for key in keys:
        free = plans.get(key)
        if not isinstance(free, dict) or not free.get("feasible"):
            continue
        if key == "layer" and loaded.get("swaps"):
            continue
        if not _not_worse(loaded.get("swaps"), free.get("swaps")):
            continue
        if not _not_worse((loaded.get("estimate") or {}).get("total_s"),
                          (free.get("estimate") or {}).get("total_s")):
            continue
        if not _not_worse(loaded.get("flush_g"), free.get("flush_g")):
            continue
        plans[key] = loaded


def _head_proposal_plan(pp, events, slicer_colors, feeder_heads, ace_heads,
                        ace_num_of_head, num_slots, layer_sets,
                        event_times=None, bg_heads=None,
                        flush_matrix=None, objective="time",
                        head_ctx=None, ace_head_of_ace=None,
                        nozzle_groups=None, estimate_ctx=None,
                        scope="all", feeders=None, live_slots=None,
                        slicer_types=None, slicer_subtypes=None,
                        locked=None) -> dict:
    """A head-mode PROPOSED-loadout plan (optimize / layer-Belady): the
    swap-minimal FREE assignment that ignores the current physical load. The
    user arranges spools to match before printing → read-only table. With
    event_times/bg_heads the optimizer prefers routing swap chains through
    bg-enabled heads (background unloads instead of inline stalls)."""
    reorder = plan_scope(scope) == "reorder"
    try:
        assignment, swaps, reason = proposal_assignment(
            pp, events, feeder_heads, ace_heads, ace_num_of_head, num_slots,
            layer_sets, event_times=event_times, bg_heads=bg_heads,
            flush_matrix=flush_matrix, objective=objective,
            topology=ace_head_of_ace, scope=scope, feeders=feeders,
            live_slots=live_slots, slicer_colors=slicer_colors,
            slicer_types=slicer_types, nozzle_groups=nozzle_groups,
            slicer_subtypes=slicer_subtypes, locked=locked)
    except Exception:
        assignment, swaps = None, None
        reason = ("no layer-feasible loadout" if layer_sets
                  else "too many colours for the loadout")
    if assignment is None:
        return {"feasible": False, "swaps": 0, "mapping": [], "reason": reason}
    mapping = []
    feasible = True
    for t in sorted(slicer_colors.keys()):
        e = assignment.get(t)
        if not e or e.get("kind") == "none":
            feasible = False
            mapping.append({"t": t, "kind": "none"})
        else:
            mapping.append({"t": t, "kind": e["kind"], "head": e.get("head"),
                            "ace": e.get("ace"), "slot": e.get("slot"),
                            "tier": e.get("tier")})
    # Colour copies in the proposal: a second spool of a colour in a slot
    # the proposal leaves free (rows tagged tier 'copy'); the swap count is
    # the simulation with those copies, so the header matches the table.
    # A reorder plan stays on the loaded spools and plans no copies.
    copies = {} if reorder else proposal_copies(
        pp, events, assignment, head_ctx, ace_head_of_ace, num_slots,
        bg_heads, nozzle_groups)
    if copies:
        for t, lst in copies.items():
            for e in lst:
                mapping.append({"t": t, "kind": "ace", "head": e.get("head"),
                                "ace": e.get("ace"), "slot": e.get("slot"),
                                "tier": "copy"})
        swaps = head_swaps_with_copies(pp, events, assignment, copies,
                                       bg_heads)
    # Proposal tables read like a re-stick instruction: feeders first (by
    # head), then ACE slots by (ace, slot); infeasible rows last. The
    # editable loadout table is slicer-T-keyed and stays unsorted.
    _kind_rank = {"pin": 0, "ace": 1}
    mapping.sort(key=lambda m: (
        _kind_rank.get(m.get("kind"), 2),
        m.get("ace") if m.get("ace") is not None else 99,
        m.get("slot") if m.get("slot") is not None else 99,
        m.get("head") if m.get("head") is not None else 99,
        m.get("t", 0)))
    out = {"feasible": feasible, "swaps": swaps, "mapping": mapping}
    bg = _bg_stats_for(pp, events, assignment, event_times, bg_heads, copies,
                       bg_units=multi_bg_units(head_ctx))
    if bg is not None:
        out["bg"] = bg
    # Same-nozzle transition volume (colour objective) for plan comparison:
    # grams at 1.24 g/cm3 PLA-ish density - a UI label, not an exact scale.
    fc_fn = getattr(pp, "head_mode_flush_cost", None)
    if flush_matrix is not None and fc_fn is not None:
        try:
            fc = fc_fn(events, assignment, flush_matrix)
            if fc is not None:
                out["flush_g"] = round(fc * 1.24 / 1000.0, 1)
        except Exception:
            pass
    attach_estimate(estimate_ctx, out, events, assignment, copies)
    return out


def head_mode_preview(pp, token, safe_name, upload_size, slicer_colors,
                      slicer_types, head_ctx, ace_slots, plan_proxy,
                      fuzzy=DEFAULT_FUZZY, meta=None, header_text=None,
                      cost_params=None, calibration=None,
                      estimate_capture=None) -> dict:
    """The head-mode preflight preview: THREE plans, mirroring multi:
      loadout  - match against the currently-loaded feeders + ACE slots (editable)
      optimize - swap-minimal proposed loadout (free, Belady per ACE head)
      layer    - same with layer-only swaps (Belady-/layer-optimal)
    Plus the colour grids at the top (available targets + slicer colours).
    """
    _apply_pp_settings(pp, head_ctx)
    multi = is_multi_ctx(head_ctx)
    feeders = (manual_head_list(head_ctx) if multi
               else ((head_ctx or {}).get("feeders") or []))
    ace_heads, ace_head_of_ace, ace_num_of_head, feeder_heads = \
        head_maps(head_ctx, pp)
    targets = head_mode_targets(pp, feeders, ace_slots, ace_head_of_ace)
    # events + per-layer colour sets (the Belady/layer plan needs them).
    try:
        result = pp.plan_loadout(plan_proxy) or {}
    except Exception:
        result = {}
    events = list(result.get("events") or [])
    if not events:
        try:
            events = list(pp.parse_toolchanges(plan_proxy))
        except Exception:
            events = []
    lcs = (result.get("layer_info") or {}).get("layer_color_sets") or []
    layer_sets = [set(s) for s in lcs] if lcs else None

    # Background-swap context: M73 window times + the bg-enabled heads, for
    # the per-plan bg balance and the bg-aware optimizer (soft-degrading).
    event_times, bg_heads, bg_available = _bg_context(
        pp, head_ctx, plan_proxy, events)

    # The slicer's flush matrix (kept on the plan proxy): the colour objective
    # reads it, and the estimate's timeline sizes purge from the stamp basis.
    flush_matrix = None
    _pfm = getattr(pp, "parse_flush_matrix", None)
    if _pfm is not None:
        try:
            flush_matrix = _pfm(plan_proxy)
        except Exception:
            flush_matrix = None
    estimate_ctx = make_estimate_ctx(
        pp, header_text, cost_params=cost_params, calibration=calibration,
        event_times=event_times, bg_heads=bg_heads, flush_matrix=flush_matrix,
        stamp_matrix=_stamp_matrix(pp, plan_proxy))
    if estimate_ctx:
        estimate_ctx["materials"] = dict(slicer_types or {})

    # Plan 1 - loadout (as currently loaded), the editable table.
    nz_groups, nz_mixed = nozzle_context(pp, meta, head_ctx)
    layout = pp.compute_head_mode_layout(
        slicer_colors, slicer_types, feeders, ace_slots, ace_head_of_ace,
        fuzzy_max_distance=fuzzy, nozzle_groups=nz_groups,
        **_subtype_kw(meta))
    assignment = layout["assignment"]
    loadout_mapping = []
    for t in sorted(slicer_colors.keys()):
        e = assignment.get(t) or {}
        loadout_mapping.append({"t": t, "target_id": head_target_id(e),
                                "tier": e.get("tier", "no_slot")})
    # Colour copies (Multifilament-Optimierung): the same colour loaded on
    # a second head. Detected from the loaded slots, capped by the printer's
    # max_copies setting (1 = off -> {} -> identical to before).
    copies = color_copies(pp, assignment, slicer_colors, slicer_types,
                          ace_slots, ace_head_of_ace, head_ctx, nz_groups)
    plans = {
        "loadout": {
            "feasible": layout["feasible"],
            "swaps": head_swaps_with_copies(pp, events, assignment, copies,
                                            bg_heads),
            "mapping": loadout_mapping},
    }
    bg_loadout = _bg_stats_for(pp, events, assignment, event_times, bg_heads,
                               copies, bg_units=multi_bg_units(head_ctx))
    if bg_loadout is not None:
        plans["loadout"]["bg"] = bg_loadout
    attach_estimate(estimate_ctx, plans["loadout"], events, assignment,
                    copies)

    # Plans 2+3 - proposed loadout (ignore current load). Per ACE head:
    # 4 slots of its own ACE (head mode), or one slot per ACE (multi).
    num_slots = (getattr(ace_head_of_ace, "num_aces", 4) if multi else 4)
    # Colour objective context: flush_matrix (None -> no "color" plan, old
    # preview shape).
    _cp = dict(head_ctx=head_ctx, ace_head_of_ace=ace_head_of_ace,
               nozzle_groups=nz_groups, estimate_ctx=estimate_ctx,
               locked=locked_slots(head_ctx, ace_slots),
               slicer_types=slicer_types)
    plans["optimize"] = _head_proposal_plan(
        pp, events, slicer_colors, feeder_heads, ace_heads, ace_num_of_head,
        num_slots, None, event_times=event_times, bg_heads=bg_heads,
        flush_matrix=flush_matrix, **_cp)
    plans["layer"] = _head_proposal_plan(
        pp, events, slicer_colors, feeder_heads, ace_heads, ace_num_of_head,
        num_slots, layer_sets, event_times=event_times, bg_heads=bg_heads,
        flush_matrix=flush_matrix, **_cp)
    if flush_matrix is not None:
        # Fourth plan - colour-optimised: minimise same-nozzle contamination
        # volume (sensitive colours get pinned, expensive pairs move onto
        # head boundaries); time cost is the tiebreak. Honest trade-off
        # display: swaps may go UP while flush_g goes down.
        plans["color"] = _head_proposal_plan(
            pp, events, slicer_colors, feeder_heads, ace_heads,
            ace_num_of_head, num_slots, None,
            event_times=event_times, bg_heads=bg_heads,
            flush_matrix=flush_matrix, objective="color", **_cp)
    # The same three plans limited to the loaded spools (scope 'reorder'):
    # printable as they lie, no spool has to be moved or added.
    _rp = dict(_cp, scope="reorder", feeders=feeders, live_slots=ace_slots,
               slicer_subtypes=(meta or {}).get("subtypes"))
    plans_reorder = {
        "optimize": _head_proposal_plan(
            pp, events, slicer_colors, feeder_heads, ace_heads,
            ace_num_of_head, num_slots, None, event_times=event_times,
            bg_heads=bg_heads, flush_matrix=flush_matrix, **_rp),
        "layer": _head_proposal_plan(
            pp, events, slicer_colors, feeder_heads, ace_heads,
            ace_num_of_head, num_slots, layer_sets, event_times=event_times,
            bg_heads=bg_heads, flush_matrix=flush_matrix, **_rp),
    }
    if flush_matrix is not None:
        plans_reorder["color"] = _head_proposal_plan(
            pp, events, slicer_colors, feeder_heads, ace_heads,
            ace_num_of_head, num_slots, None, event_times=event_times,
            bg_heads=bg_heads, flush_matrix=flush_matrix, objective="color",
            **_rp)

    _loaded = _loaded_as_proposal(
        pp, plans["loadout"], assignment, copies, slicer_colors, events,
        estimate_ctx, flush_matrix)
    prefer_loaded_on_tie(plans, _loaded)
    prefer_loaded_on_tie(plans_reorder, _loaded)

    if estimate_capture is not None:
        estimate_capture.update(ctx=estimate_ctx, events=events,
                                targets=targets, plans=plans)
    return {
        "token": token, "filename": safe_name, "size": upload_size,
        "head_mode": True, "ace_head": (ace_heads[0] if ace_heads else 3),
        "ace_heads": ace_heads,
        "unconnected_heads": unconnected_heads(head_ctx),
        # 'multi': the assignment pipeline on the multi topology (slot N
        # feeds head N, pins = hand-fed heads); 'head': the wired 1:1 one.
        "topology": ("multi" if multi else "head"),
        "manual_heads": [int(h) for h in feeder_heads] if multi else [],
        "num_aces": (getattr(ace_head_of_ace, "num_aces", None)
                     if multi else None),
        # Head mode returns EARLY, before the multi block that sets
        # these - so it has to carry the display fields itself, or the UI
        # would never see a nozzle table in head mode.
        "slicer": (meta or {}).get("slicer") or "",
        "thumbnail": (meta or {}).get("thumbnail"),
        "forca": bool((meta or {}).get("forca")),
        "nozzles": {str(t): d
                    for t, d in ((meta or {}).get("nozzles") or {}).items()},
        "head_nozzles": dict((head_ctx or {}).get("head_nozzles") or {}),
        "nozzles_mixed": nz_mixed,
        # The mixed-nozzle view needs to say WHERE a colour currently sits
        # ("in ACE 2 / slot 1, move it to slot 3") instead of the misleading
        # "not loaded" - it usually IS loaded, just in a lane feeding the
        # wrong nozzle size. multi already ships live_slots; head mode did
        # not, so it does now.
        "live_slots": [
            {"ace": s["ace"], "slot": s["slot"],
             "material": s["material"], "color": s["color"],
             "name": pp.approx_color_name(s["color"]) or ""}
            for s in sorted(ace_slots or [],
                            key=lambda x: (x["ace"], x["slot"]))],
        "bg_swap": {"available": bg_available, "enabled_heads": bg_heads,
                    # multi: the MMUs a bg swap may move (None = all)
                    "units": (sorted(multi_bg_units(head_ctx))
                              if multi else None),
                    "have_times": event_times is not None,
                    "min_window_min": getattr(
                        pp, "BG_UNLOAD_MIN_WINDOW_MIN", 3),
                    "inline_saving_s": getattr(
                        pp, "BG_UNLOAD_INLINE_SAVING_S", 90)},
        # Remaining minutes per toolchange (M73), so the browser can rate
        # the bg windows of a live-edited plan like the server does.
        "event_times": (list(event_times) if event_times is not None
                        else None),
        "slicer_colors": [
            {"t": t, "hex": (slicer_colors[t] or "").lower(),
             "name": pp.approx_color_name(slicer_colors[t]) or "",
             "material": slicer_types.get(t, "") or "",
             # sub-type from the slicer profile (support, matte, ...):
             # label for display, key for the comparison with a slot
             "subtype": ((meta or {}).get("sub_labels") or {}).get(t, ""),
             "subkey": ((meta or {}).get("subtypes") or {}).get(t, ""),
             # grams this colour needs (slicer footer), None when unknown
             "need_g": ((meta or {}).get("grams") or {}).get(t)}
            for t in sorted(slicer_colors.keys())],
        "targets": targets,
        "events": events,
        "plans": plans,
        # optimize / layer / color once more for scope 'reorder'; "plans"
        # holds scope 'all'. The print names the scope it previewed.
        "plans_reorder": plans_reorder,
        # Multifilament row: the copies in use (target ids per slicer T, all
        # loaded slots so the universe resolves them) + the suggestion.
        "copies": {str(t): [head_target_id(e) for e in lst]
                   for t, lst in copies.items()},
        "copy_plan": copy_plan(pp, events, assignment, head_ctx,
                               ace_head_of_ace, copies, bg_heads=bg_heads,
                               nozzle_groups=nz_groups,
                               estimate_ctx=estimate_ctx),
        "empty_slots": [{"ace": int(e["ace"]), "slot": int(e["slot"])}
                        for e in ((head_ctx or {}).get("empty_slots") or [])
                        if e.get("ace") is not None
                        and e.get("slot") is not None],
    }


# --------------------------------------------------------------------------- #
# report builder (analyze)                                                    #
# --------------------------------------------------------------------------- #

def build_report(pp, *, slicer_colors, slicer_types, num_aces, plan_proxy,
                 live_slots, head_ctx, token, filename, size,
                 fuzzy=DEFAULT_FUZZY, meta=None, header_text=None,
                 cost_params=None, calibration=None,
                 estimate_capture=None) -> dict:
    """Build the full preflight report dict (the /api/preflight payload).

    Refuses an ALREADY-PROCESSED file (the "; multiACE processed:" /
    auto-load marker, kept on the plan proxy): re-processing scrambles the
    swaps and a clean un-process is impossible. One
    checkpoint covers the server AND the in-browser Pyodide path.

    head_ctx = {"mode": "normal"|"multi"|"head", "ace_head": int,
                "feeders": [{"head","material","color"}, ...]}.
    The caller has already fetched live_slots and resolved head_ctx (printer in
    the backend, /multiace/api/state in the browser). Mirrors main.py's old
    inline /api/preflight body 1:1 so backend and Pyodide produce identical
    reports.
    """
    _apply_pp_settings(pp, head_ctx)
    _dp = getattr(pp, "detect_processed", None)
    if _dp is not None:
        try:
            _proc, _fmt = _dp(plan_proxy)
        except Exception:
            _proc, _fmt = False, None
        if _proc:
            # Lead with what the file IS - ready to print - because that is
            # the likeliest thing the user wants and it needs no preflight at
            # all. The constraint follows; telling them only "upload the
            # original" reads as a dead end when the file in their hand is
            # perfectly printable.
            raise PreflightRejected(
                "This file has already been processed by multiACE (%s), so "
                "it is ready to print as it is - upload it in Fluidd."
                % ("format %d" % _fmt if _fmt is not None
                   else "an older version, no format marker"))
    num_aces = max(num_aces, max((s["ace"] for s in live_slots), default=0) + 1)
    # Never plan onto an MMU that is not connected (the slicer's T numbers
    # alone can name a fourth unit on a three-unit printer).
    _conn = connected_aces(head_ctx)
    if _conn:
        num_aces = min(num_aces, max(_conn) + 1)

    if (head_ctx or {}).get("mode") == "head":
        ensure_head_mode_support(pp)
        return head_mode_preview(
            pp, token, filename, size, slicer_colors, slicer_types,
            head_ctx, live_slots, plan_proxy, fuzzy=fuzzy, meta=meta,
            header_text=header_text, cost_params=cost_params,
            calibration=calibration, estimate_capture=estimate_capture)
    if multi_assignment_shape(head_ctx):
        # Multi with colour copies or a hand-fed head: the assignment
        # pipeline on the multi topology. Without either the classic
        # synthetic-T pipeline below runs, byte-identical to before.
        ensure_head_mode_support(pp)
        return head_mode_preview(
            pp, token, filename, size, slicer_colors, slicer_types,
            dict(head_ctx or {}, num_aces=num_aces), live_slots, plan_proxy,
            fuzzy=fuzzy, meta=meta, header_text=header_text,
            cost_params=cost_params, calibration=calibration,
            estimate_capture=estimate_capture)

    missing_mats = pp.check_material_availability(slicer_types, live_slots)

    out = {
        "token":         token,
        "filename":      filename,
        "size":          size,
        "num_aces":      num_aces,
        "slicer_colors": [
            {"t": t, "hex": (slicer_colors[t] or "").lower(),
             "name": pp.approx_color_name(slicer_colors[t]) or "",
             "material": slicer_types.get(t, "") or "",
             # sub-type from the slicer profile (support, matte, ...):
             # label for display, key for the comparison with a slot
             "subtype": ((meta or {}).get("sub_labels") or {}).get(t, ""),
             "subkey": ((meta or {}).get("subtypes") or {}).get(t, ""),
             # grams this colour needs (slicer footer), None when unknown
             "need_g": ((meta or {}).get("grams") or {}).get(t)}
            for t in sorted(slicer_colors.keys())
        ],
        "live_slots": [
            {"ace": s["ace"], "slot": s["slot"],
             "material": s["material"], "color": s["color"],
             "subtype": s.get("subtype") or "",
             "name": pp.approx_color_name(s["color"]) or ""}
            for s in sorted(live_slots, key=lambda x: (x["ace"], x["slot"]))
        ],
        "missing_materials": missing_mats,
        "plans": {},
    }
    nz_groups, nz_mixed = nozzle_context(pp, meta, head_ctx)
    out["slicer"] = (meta or {}).get("slicer") or ""
    out["thumbnail"] = (meta or {}).get("thumbnail")
    out["forca"] = bool((meta or {}).get("forca"))
    out["nozzles"] = {str(t): d
                      for t, d in ((meta or {}).get("nozzles") or {}).items()}
    out["head_nozzles"] = dict((head_ctx or {}).get("head_nozzles") or {})
    out["nozzles_mixed"] = nz_mixed
    if not missing_mats:
        remap, info, _ = pp.match_colors_to_slots(
            slicer_colors, live_slots, num_heads=4,
            filament_types=slicer_types,
            strict_color=False,
            fuzzy_max_distance=fuzzy,
            nozzle_groups=nz_groups,
            **_subtype_kw(meta),
        )
        mapping = mapping_from_info(info)
        proxy_remapped = pp.apply_remap(plan_proxy, remap) if remap else plan_proxy
        result = pp.plan_loadout(proxy_remapped, num_aces=num_aces) or {}
        # Original slicer-T toolchange sequence (original T-indices, same key
        # space as each plan's mapping[].t). The frontend replays it to recompute
        # the slicer-plan swap count after a manual reassignment with no round-trip.
        out["events"] = list(result.get("events") or [])
        ev_times, bg_heads, _bg_av = _bg_context(
            pp, head_ctx, proxy_remapped, out["events"])
        # events/mapping are keyed by the ORIGINAL slicer T (the "; Change
        # Tool" comments survive the remap), which is exactly how
        # flush_volumes_matrix is indexed too, so it is safe to read straight
        # off plan_proxy here.
        flush_matrix = None
        _pfm = getattr(pp, "parse_flush_matrix", None)
        if _pfm is not None:
            try:
                flush_matrix = _pfm(plan_proxy)
            except Exception:
                flush_matrix = None
        estimate_ctx = make_estimate_ctx(
            pp, header_text, cost_params=cost_params, calibration=calibration,
            event_times=ev_times, bg_heads=bg_heads, flush_matrix=flush_matrix,
            stamp_matrix=_stamp_matrix(pp, plan_proxy))
        if estimate_ctx:
            estimate_ctx["materials"] = dict(slicer_types or {})
        if estimate_capture is not None:
            estimate_capture.update(ctx=estimate_ctx, events=out["events"],
                                    plans=out["plans"])
        for mode in ("slicer", "optimize", "layer"):
            out["plans"][mode] = build_one_plan(
                pp, mode, result, mapping,
                slicer_colors=slicer_colors, slicer_types=slicer_types,
                num_aces=num_aces, nozzle_groups=nz_groups,
                estimate_ctx=estimate_ctx, live_slots=live_slots,
                skip_heads={m["head"] for m in manual_head_list(head_ctx)})
    return out



# --------------------------------------------------------------------------- #
# rewrite pipeline (produce the print-ready gcode)                            #
# --------------------------------------------------------------------------- #

def _apply_pp_settings(pp, head_ctx):
    """Printer settings the post-processor reads at module level. Set before
    every report and every rewrite so preview and print use the same values;
    an older post-processor without the setter keeps its defaults."""
    _spf = getattr(pp, "set_purge_floor", None)
    if callable(_spf):
        _spf((head_ctx or {}).get("purge_floor"))


def _noop_stage(stage, percent):
    pass


def _noop_stage_cb(base, span):
    def cb(done, total):
        pass
    return cb


def rewrite_pipeline(pp, *, src_path, tmp_a, tmp_b, slicer_colors, slicer_types,
                     num_aces, live_slots, head_ctx, mode,
                     remap_override=None, head_assignment=None,
                     head_plan="loadout", fuzzy=DEFAULT_FUZZY,
                     set_stage=None, stage_cb=None, meta=None,
                     head_copies=None, head_scope="all") -> str:
    """Run the rewrite pipeline on src_path, ping-ponging between tmp_a/tmp_b,
    and return the path holding the final print-ready gcode.

    Pure: operates only on file paths (real temp files in the backend, MEMFS
    paths under Pyodide) + the post-processor primitives. The caller handles
    the Moonraker upload and any SET_PRINT_PREFERENCES prepend afterwards.

    set_stage(stage, percent)  - coarse stage marker (optional).
    stage_cb(base, span) -> (done,total)->None - fine per-stage progress factory
    that the streaming *_to_file functions call (optional).
    Raises RuntimeError on an infeasible plan / missing material.
    """
    set_stage = set_stage or _noop_stage
    stage_cb  = stage_cb  or _noop_stage_cb
    _apply_pp_settings(pp, head_ctx)

    # A2: a multi-colour file whose body cannot be found by any marker (no
    # '; Change Tool' AND no layer-change marker) stamps zero swaps and
    # would silently print one colour. Refuse it with an actionable message
    # instead of shipping it. Soft-degrades on an older post-processor.
    _detectable = getattr(pp, "file_body_detectable", None)
    if callable(_detectable) and len(slicer_colors or []) > 1 \
            and not _detectable(str(src_path)):
        raise RuntimeError(
            "This %d-colour file has no tool-change markers and no "
            "layer-change markers, so no tool changes can be detected - it "
            "would print as a single colour. The slicer's tool-change gcode "
            "('; Change Tool X -> Tool Y') is usually missing from the "
            "filament/printer profile. Check that field, then re-slice and "
            "upload the original export." % len(slicer_colors))
    # Defensive twin of the build_report refusal (an old client could reach
    # the print endpoint without the analyze step): never re-process an
    # already-processed file. First 512KB covers the auto-load block.
    _dp = getattr(pp, "detect_processed", None)
    if _dp is not None:
        try:
            with open(str(src_path), "r", encoding="utf-8",
                      errors="replace") as _f:
                _proc, _fmt = _dp(_f.read(512 * 1024))
        except OSError:
            _proc, _fmt = False, None
        if _proc:
            raise RuntimeError(
                "refusing to re-process: file is already multiACE-processed "
                "(%s) - upload the original slicer export"
                % ("format %d" % _fmt if _fmt is not None
                   else "older version"))
    num_aces = max(num_aces, max((s["ace"] for s in live_slots), default=0) + 1)
    # Never plan onto an MMU that is not connected (the slicer's T numbers
    # alone can name a fourth unit on a three-unit printer).
    _conn = connected_aces(head_ctx)
    if _conn:
        num_aces = min(num_aces, max(_conn) + 1)

    if mode != "head":
        # Head mode pins colours to feeders too (materials not in an ACE slot),
        # so this ACE-slot-only availability check would false-fail there.
        missing_mats = pp.check_material_availability(slicer_types, live_slots)
        if missing_mats:
            raise RuntimeError(
                "required material(s) not loaded: " + ", ".join(missing_mats))

    if mode == "head":
        ensure_head_mode_support(pp)
        # mode 'head' = the assignment pipeline; in multi it runs on the
        # multi topology (a report with topology 'multi' prints this way).
        hm_multi = is_multi_ctx(head_ctx)
        if hm_multi:
            head_ctx = dict(head_ctx or {}, num_aces=num_aces)
        feeders = (manual_head_list(head_ctx) if hm_multi
                   else ((head_ctx or {}).get("feeders") or []))
        ace_heads, ace_head_of_ace, ace_num_of_head, feeder_heads = \
            head_maps(head_ctx, pp)
        hm_slots = (getattr(ace_head_of_ace, "num_aces", 4) if hm_multi
                    else 4)
        targets = head_mode_targets(pp, feeders, live_slots, ace_head_of_ace)
        # bg-enabled heads (for the optimizer AND the bg initial-load) - defined
        # for every head plan so the inject_auto_load call below always has it.
        hm_bg_heads = bg_heads_of(head_ctx)
        # multi: only lane-concurrent units carry bg stamps (None = all)
        hm_bg_units = multi_bg_units(head_ctx)
        hm_bg_stamps = (not hm_multi) or bool(hm_bg_heads)
        if head_plan in ("optimize", "layer", "color"):
            set_stage(head_plan, 1.0)
            hm_result = pp.plan_loadout_from_file(str(src_path), num_aces) or {}
            hm_events = list(hm_result.get("events") or [])
            hm_layer_sets = None
            if head_plan == "layer":
                lcs = (hm_result.get("layer_info") or {}).get(
                    "layer_color_sets") or []
                hm_layer_sets = [set(s) for s in lcs] if lcs else None
            # Bg-aware optimize (same context the preview used, so the
            # printed layout matches the previewed one) - soft-degrading.
            hm_times = None
            parse_tf = getattr(pp, "parse_toolchanges_with_times_from_file",
                               None)
            if parse_tf is not None:
                try:
                    ev_t, times = parse_tf(str(src_path))
                    if (list(ev_t) == hm_events
                            and any(t is not None for t in times)):
                        hm_times = times
                except Exception:
                    hm_times = None
            hm_matrix = None
            if head_plan == "color":
                _pfmf = getattr(pp, "parse_flush_matrix_from_file", None)
                if _pfmf is not None:
                    try:
                        hm_matrix = _pfmf(str(src_path))
                    except Exception:
                        hm_matrix = None
            assignment, _hm_swaps, _hm_reason = proposal_assignment(
                pp, hm_events, feeder_heads, ace_heads, ace_num_of_head,
                hm_slots, hm_layer_sets, event_times=hm_times,
                bg_heads=hm_bg_heads, flush_matrix=hm_matrix,
                objective=("color" if head_plan == "color" else "time"),
                topology=ace_head_of_ace, scope=head_scope, feeders=feeders,
                live_slots=live_slots, slicer_colors=slicer_colors,
                slicer_types=slicer_types,
                nozzle_groups=nozzle_context(pp, meta, head_ctx)[0],
                slicer_subtypes=(meta or {}).get("subtypes"),
                locked=locked_slots(head_ctx, live_slots))
            if assignment is None:
                raise RuntimeError(
                    "no feasible head-mode loadout for %s plan (%s)"
                    % (head_plan, _hm_reason))
        elif head_assignment:
            assignment = assignment_from_target_ids(head_assignment, targets)
        else:
            layout = pp.compute_head_mode_layout(
                slicer_colors, slicer_types, feeders, live_slots,
                ace_head_of_ace, fuzzy_max_distance=fuzzy,
                nozzle_groups=nozzle_context(pp, meta, head_ctx)[0],
                **_subtype_kw(meta))
            assignment = layout["assignment"]

        # Colour copies (Multifilament-Optimierung). Proposed plans: the
        # same greedy over the slots the proposal leaves free as the preview
        # (preview == print). Loadout plan: the web sends the copies its
        # preview used verbatim; an older frontend sends none -> detect from
        # the loaded slots. max_copies 1 -> {} -> byte-identical rewrite.
        copies = {}
        if head_plan in ("optimize", "layer", "color") \
                and plan_scope(head_scope) == "reorder":
            pass
        elif head_plan in ("optimize", "layer", "color"):
            if head_copies:
                # The preview planned its copies live (max-copies setting
                # of that moment); take them verbatim. Any slot of a wired
                # ACE is a legal copy target here, loaded or not.
                _all = getattr(pp, "_all_ace_slots", None)
                if _all is not None:
                    all_slots = [
                        {"id": "slot-%d-%d" % (int(a), int(si)),
                         "kind": "ace", "head": int(h), "ace": int(a),
                         "slot": int(si)}
                        for a, si, h in _all(ace_head_of_ace, hm_slots)]
                else:
                    all_slots = [
                        {"id": "slot-%d-%d" % (int(a), si), "kind": "ace",
                         "head": int(h), "ace": int(a), "slot": si}
                        for a, h in (ace_head_of_ace or {}).items()
                        for si in range(4)]
                copies = copies_from_target_ids(head_copies, assignment,
                                                all_slots, head_ctx)
            else:
                copies = proposal_copies(
                    pp, hm_events, assignment, head_ctx, ace_head_of_ace,
                    hm_slots, hm_bg_heads, nozzle_context(pp, meta, head_ctx)[0])
        else:
            if head_copies:
                copies = copies_from_target_ids(head_copies, assignment,
                                                targets, head_ctx)
            else:
                copies = color_copies(
                    pp, assignment, slicer_colors, slicer_types, live_slots,
                    ace_head_of_ace, head_ctx,
                    nozzle_context(pp, meta, head_ctx)[0])

        if head_plan in ("optimize", "layer", "color"):
            check_plan_loaded(assignment, copies, slicer_types, live_slots,
                              feeders)

        set_stage("rewrite", 10.0)
        _pc = bool((head_ctx or {}).get("pickup_cleaning"))
        try:
            if copies:
                try:
                    pp.rewrite_head_mode_to_file(
                        str(src_path), str(tmp_a), assignment, None,
                        stage_cb(10.0, 60.0), pickup_cleaning=_pc,
                        copies=copies, bg_heads=hm_bg_heads,
                        **_bg_stamp_kw(hm_bg_stamps, hm_bg_units,
                                       (head_ctx or {}).get("cut_heads")))
                except TypeError:
                    # Older post-processor: plan without the bg tie-break.
                    pp.rewrite_head_mode_to_file(
                        str(src_path), str(tmp_a), assignment, None,
                        stage_cb(10.0, 60.0), pickup_cleaning=_pc,
                        copies=copies)
            else:
                try:
                    pp.rewrite_head_mode_to_file(
                        str(src_path), str(tmp_a), assignment, None,
                        stage_cb(10.0, 60.0), pickup_cleaning=_pc,
                        **_bg_stamp_kw(hm_bg_stamps, hm_bg_units,
                                       (head_ctx or {}).get("cut_heads")))
                except TypeError:
                    pp.rewrite_head_mode_to_file(
                        str(src_path), str(tmp_a), assignment, None,
                        stage_cb(10.0, 60.0), pickup_cleaning=_pc)
        except TypeError:
            # Older post-processor without pickup_cleaning/copies - no stamps,
            # one target per colour.
            pp.rewrite_head_mode_to_file(
                str(src_path), str(tmp_a), assignment, None,
                stage_cb(10.0, 60.0))
        cur, nxt = tmp_a, tmp_b

        set_stage("inject_auto_load", 70.0)
        try:
            pp.inject_auto_load_to_file(
                str(cur), str(nxt), stage_cb(70.0, 12.0), set(ace_heads),
                bg_heads=set(hm_bg_heads), bg_units=hm_bg_units,
                bg_initial=bg_initial_load(head_ctx))
        except TypeError:
            # Older post-processor without the bg_heads param (bg initial-load
            # not available on this build) - soft-degrade to the inline block.
            pp.inject_auto_load_to_file(
                str(cur), str(nxt), stage_cb(70.0, 12.0), set(ace_heads))
        cur, nxt = nxt, cur
        return str(cur)

    # ------- multi mode (slicer / optimize / layer) -------
    if mode == "slicer":
        if remap_override is not None:
            # User-edited slot assignment from the web - verbatim so the print
            # matches the preview. Keys/values arrive as JSON strings.
            remap = {}
            for k, v in remap_override.items():
                try:
                    ik, iv = int(k), int(v)
                except (TypeError, ValueError):
                    continue
                if 0 <= iv <= 15 and ik != iv:
                    remap[ik] = iv
        else:
            remap, _info, _ = pp.match_colors_to_slots(
                slicer_colors, live_slots, num_heads=4,
                filament_types=slicer_types,
                strict_color=False,
                fuzzy_max_distance=fuzzy,
                nozzle_groups=nozzle_context(pp, meta, head_ctx)[0],
                **_subtype_kw(meta),
            )
    else:
        set_stage(mode, 1.0)
        sa_result = pp.plan_loadout_from_file(str(src_path), num_aces) or {}
        sa_events = sa_result.get("events") or []
        sa_layer_sets = None
        if mode == "layer":
            lcs = (sa_result.get("layer_info") or {}).get("layer_color_sets") or []
            sa_layer_sets = [set(s) for s in lcs] if lcs else None
        # Same gate and slot choice as build_one_plan, so the print loads
        # exactly the slots the preview showed.
        skip = {m["head"] for m in manual_head_list(head_ctx)}
        c2h, _sa_swaps = _swap_aware(
            pp, sa_events, num_aces=num_aces,
            layer_color_sets=sa_layer_sets,
            allowed_heads=material_gate(
                slicer_types, live_slots,
                nozzle_context(pp, meta, head_ctx)[0], skip))
        if c2h is None:
            raise RuntimeError("no feasible head assignment for %s mode" % mode)
        picked = _live_layout(c2h, slicer_colors or {}, slicer_types or {},
                              live_slots)
        if picked is None:
            raise RuntimeError("loaded spools do not fit the %s layout"
                               % mode)
        remap = {c: sl["ace"] * 4 + sl["slot"] for c, sl in picked.items()}

    _check_remap_materials(remap, slicer_types, live_slots)

    set_stage("apply_remap", 5.0)
    pp.apply_remap_to_file(str(src_path), str(tmp_a), remap, stage_cb(5.0, 25.0))
    cur, nxt = tmp_a, tmp_b

    set_stage("rewrite", 45.0)
    try:
        pp.rewrite_to_file(
            str(cur), str(nxt), stage_cb(45.0, 30.0),
            pickup_cleaning=bool((head_ctx or {}).get("pickup_cleaning")))
    except TypeError:
        pp.rewrite_to_file(str(cur), str(nxt), stage_cb(45.0, 30.0))
    cur, nxt = nxt, cur

    set_stage("inject_auto_load", 75.0)
    pp.inject_auto_load_to_file(str(cur), str(nxt), stage_cb(75.0, 10.0))
    cur, nxt = nxt, cur
    return str(cur)


# --- Print preferences (bed mesh / camera / flow calibration) ---------------
# Shared by the printer backend and the in-browser (Pyodide) preflight, so the
# two paths write the same file. Both stream: the browser runs this on files
# of several hundred MB.

FLOW_CAL_LINE_RE = re.compile(r"^\s*SM_PRINT_FLOW_CALIBRATE\b", re.IGNORECASE)
AUTO_LOAD_END_RE = re.compile(r"^\s*;\s*multiACE auto-load: end\b")
BARE_T_RE = re.compile(r"^\s*T(\d+)\s*(?:;.*)?$")

# Marker line a preflight writes at the top of a file whose print
# preferences were chosen in the preflight. The preferences themselves are
# sent to Klipper BEFORE the print starts (see print_prefs_line); the marker
# lets a later start of the same file (queue, reprint) send them again.
PRINT_PREFS_MARK = "; multiACE preflight prefs: "
_PRINT_PREFS_KEYS = ("BED_LEVEL", "FLOW_CALIBRATE", "TIME_LAPSE_CAMERA")


def print_prefs_args(bed_mesh: bool, camera: bool,
                     flow_cal: bool = False) -> str:
    return ("BED_LEVEL=%d FLOW_CALIBRATE=%d TIME_LAPSE_CAMERA=%d"
            % (1 if bed_mesh else 0, 1 if flow_cal else 0,
               1 if camera else 0))


def print_prefs_line(bed_mesh: bool, camera: bool,
                      flow_cal: bool = False) -> str:
    """The SET_PRINT_PREFERENCES command for the chosen preflight toggles.
    It is sent while the printer is idle, before the print starts: stock
    refuses a preference change once print_stats is printing, so a line
    inside the file cancels the print there (error 531). FORCE=1 gets past
    that only on the paxx Extended firmware, which patches it in; official
    firmware never took it. Stock keeps the preferences until the print
    ends.

    FLOW_CALIBRATE: stock's "flow calibration" is the per-head pressure-
    advance measurement (flow_calibrator.FLOW_CALIBRATE). With the flag on,
    stock also IGNORES every SET_PRESSURE_ADVANCE from the slicer while
    printing (kinematics/extruder.py); with it off, the slicer's own line
    is what prints. The start gcode's own SM_PRINT_FLOW_CALIBRATE lines sit
    BEFORE our auto-load block (heads still empty), so prepend_print_prefs
    moves the calibration behind the block when the toggle is on."""
    return "SET_PRINT_PREFERENCES " + print_prefs_args(bed_mesh, camera,
                                                        flow_cal)


def read_print_prefs(head_text: str):
    """The SET_PRINT_PREFERENCES command a file's marker line asks for, or
    None. head_text is the start of the file; only its first lines are
    looked at."""
    for line in (head_text or "").splitlines()[:8]:
        line = line.strip()
        if not line.startswith(PRINT_PREFS_MARK.strip()):
            continue
        vals = {}
        for tok in line[len(PRINT_PREFS_MARK.strip()):].split():
            key, sep, val = tok.partition("=")
            if sep and key in _PRINT_PREFS_KEYS and val in ("0", "1"):
                vals[key] = val
        if len(vals) != len(_PRINT_PREFS_KEYS):
            return None
        return "SET_PRINT_PREFERENCES " + " ".join(
            "%s=%s" % (k, vals[k]) for k in _PRINT_PREFS_KEYS)
    return None

def flow_cal_block(lines) -> tuple:
    """(insert_index, block_lines) for the relocated flow calibration, or
    (None, []) when the file has no auto-load block to anchor on (then the
    slicer's lines stay where they are = stock placement).

    One T<h> A0 + FLOW_CALIBRATE pair per PHYSICAL head the processed file
    actually prints with (bare T lines), NOT the stock SM_PRINT_FLOW_
    CALIBRATE wrapper: that wrapper skips heads stock believes unused, and
    stock derives 'used' from the slicer header's per-LOGICAL-T grams via
    its map table - which no longer matches the physical heads after our
    remap (issue #115 file: head 0 printed but read as unused). The pair
    is exactly what the wrapper runs internally (print_stats.py). Ends by
    re-selecting the tool the start gcode had selected before the block,
    mirroring stock's own re-select after its calibration, because the
    prime line follows right after the block with the active tool."""
    end_idx = None
    initial = None
    heads = set()
    for i, line in enumerate(lines):
        m = BARE_T_RE.match(line)
        if m:
            h = int(m.group(1))
            if 0 <= h <= 3:
                heads.add(h)
                if end_idx is None:
                    initial = h
            continue
        if end_idx is None and AUTO_LOAD_END_RE.match(line):
            end_idx = i
    if end_idx is None or not heads:
        return None, []
    if initial is None:
        initial = min(heads)
    block = ["; multiACE preflight: flow calibration (moved behind the "
             "auto-load, heads loaded)\n"]
    # Start tool LAST: the block ends with the head the start line needs
    # already in the gripper, so the closing re-select is a no-op instead
    # of one more tool change.
    order = sorted(h for h in heads if h != initial) + \
        ([initial] if initial in heads else [])
    for h in order:
        block.append("T%d A0\n" % h)
        block.append("FLOW_CALIBRATE EXTRUDER=%d\n" % h)
    block.append("T%d\n" % initial)
    block.append("; multiACE preflight: flow calibration end\n")
    return end_idx + 1, block

EJECT_BLOCK_HEAD = "; multiACE eject after the print\n"
UNLOAD_BLOCK_HEAD = "; multiACE unload the heads after the print\n"
_EXEC_END_RE = re.compile(r"^\s*;\s*EXECUTABLE_BLOCK_END\b", re.IGNORECASE)


def eject_slots(raw) -> list:
    """The (ace, slot) pairs a print request asks to eject after the print,
    deduplicated in order. Accepts [[a, s], ...] or ["a_s", ...]; anything
    else is dropped."""
    out = []
    for item in raw or []:
        try:
            if isinstance(item, str):
                a, sl = item.split("_")
            else:
                a, sl = item
            a, sl = int(a), int(sl)
        except (TypeError, ValueError):
            continue
        if 0 <= a <= 7 and 0 <= sl <= 3 and (a, sl) not in out:
            out.append((a, sl))
    return out


def eject_wants_unload(raw) -> bool:
    """True when the print request asks to unload the heads after the print
    (the after-print choice 'unload', sent as ["unload"] in the eject list)
    instead of ejecting spools."""
    return any(isinstance(x, str) and x.strip().lower() == "unload"
               for x in (raw or []))


def eject_wants_all(raw) -> bool:
    """True when the print request asks to eject every spool after the
    print (["all"]): one ACE_EJECT_ALL, which skips slots locked against
    eject and ejects the lanes of an ace2k at the same time."""
    return any(isinstance(x, str) and x.strip().lower() == "all"
               for x in (raw or []))


def restore_journal(pp):
    """The object that writes the restore marks of one preflight run, or
    None on a post-processor without them (the file is then written
    without restore marks)."""
    cls = getattr(pp, "RestoreJournal", None)
    return cls() if cls is not None else None


def run_journaled(journal, fn, *args, **kwargs):
    """fn(*args, **kwargs) with the journal active (plain call without)."""
    if journal is None:
        return fn(*args, **kwargs)
    return journal.run(fn, *args, **kwargs)


def finish_restore(journal, src_path, cur, nxt) -> str:
    """Write the finished file with its restore marks into nxt and return
    nxt; on any failure return cur unchanged (the print is not affected,
    the file just cannot be restored)."""
    if journal is None:
        return str(cur)
    try:
        if journal.finish(str(src_path), str(cur), str(nxt)):
            return str(nxt)
    except Exception:
        pass
    return str(cur)


def restore_if_processed(pp, path: str, out_path: str = None) -> str:
    """An uploaded file that multiACE already processed is turned back into
    the slicer export when it carries restore information: in place, or into
    out_path when given (a read-only source in the browser). Returns "none"
    (not processed), "restored", or "failed: <reason>" (the caller's
    processed-file refusal then applies as before)."""
    dp = getattr(pp, "detect_processed", None)
    if dp is None:
        return "none"
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            proc, _fmt = dp(f.read(512 * 1024))
    except OSError:
        return "none"
    if not proc:
        return "none"
    fn = getattr(pp, "restore_original_to_file", None)
    if fn is None:
        return "failed: post-processor cannot restore"
    tmp = out_path or (path + ".restored")
    ok, why = fn(path, tmp)
    if not ok:
        return "failed: %s" % why
    if out_path is None:
        os.replace(tmp, path)
    return "restored"


def append_eject(in_path: str, out_path: str, slots,
                 unload: bool = False, eject_all: bool = False) -> None:
    """Stream-copy in_path to out_path with the after-print block after the
    end of the print: before the slicer's EXECUTABLE_BLOCK_END marker when
    the file has one, else at the very end. unload: one
    ACE_UNLOAD_ALL_HEADS (the spools stay in the MMUs). Otherwise one
    ACE_EJECT per slot, each unloading the head the slot feeds and winding
    the spool out of its MMU."""
    if unload:
        block = [UNLOAD_BLOCK_HEAD, "ACE_UNLOAD_ALL_HEADS\n"]
    elif eject_all:
        block = [EJECT_BLOCK_HEAD, "ACE_EJECT_ALL\n"]
    else:
        block = [EJECT_BLOCK_HEAD] + ["ACE_EJECT ACE=%d SLOT=%d\n" % (a, sl)
                                      for a, sl in slots]
    done = False
    last = "\n"
    with open(in_path, "r", encoding="utf-8", errors="replace") as src, \
            open(out_path, "w", encoding="utf-8", errors="replace") as out:
        for line in src:
            if not done and _EXEC_END_RE.match(line):
                out.writelines(block)
                done = True
            out.write(line)
            last = line
        if not done:
            if not last.endswith("\n"):
                out.write("\n")
            out.writelines(block)


ENCLOSURE_CMD = "ACE_ENCLOSURE_FANS"
_PURIFIER_MODE_RE = re.compile(r"^\s*SET_PURIFIER_MODE\b(.*)$", re.IGNORECASE)
_PURIFIER_MODE_ARG_RE = re.compile(r"\bMODE\s*=\s*(\d+)", re.IGNORECASE)
_PRINT_START_RE = re.compile(r"^\s*PRINT_START\b", re.IGNORECASE)


def enclosure_choice(raw):
    """(exhaust %, recirculation %) a print request asks for, or None for
    auto (the slicer's enclosure mode stays as it is). raw is
    {"mode": "auto"|"custom"|"off", "exhaust": 0-100, "inner": 0-100};
    off is (0, 0). Anything unreadable counts as auto."""
    if not isinstance(raw, dict):
        return None
    mode = str(raw.get("mode") or "auto").strip().lower()
    if mode == "off":
        return (0, 0)
    if mode != "custom":
        return None

    def _pct(v):
        try:
            return max(0, min(100, int(round(float(v)))))
        except (TypeError, ValueError):
            return 0
    return (_pct(raw.get("exhaust")), _pct(raw.get("inner")))


def _purifier_mode_set(line):
    """True for a SET_PURIFIER_MODE line that switches a mode on (MODE
    other than 0); MODE=0 lines turn the fans off and stay."""
    m = _PURIFIER_MODE_RE.match(line)
    if not m:
        return False
    a = _PURIFIER_MODE_ARG_RE.search(m.group(1))
    return a is not None and int(a.group(1)) != 0


def apply_enclosure(in_path: str, out_path: str, exhaust: int,
                    inner: int) -> None:
    """Stream-copy in_path to out_path with the enclosure fans fixed for
    the print: the first SET_PURIFIER_MODE that switches a mode on becomes
    one ACE_ENCLOSURE_FANS line, further ones are commented out. Without
    such a line the command goes before PRINT_START, else before the first
    command of the file. ACE_ENCLOSURE_FANS sets the purifier to idle and
    runs both fans at the given speed; the end macro turns them off."""
    cmd = "%s EXHAUST=%d INNER=%d\n" % (ENCLOSURE_CMD, int(exhaust), int(inner))
    found = False
    ins_idx = None
    first_cmd = None
    with open(in_path, "r", encoding="utf-8", errors="replace") as src:
        for i, line in enumerate(src):
            if _purifier_mode_set(line):
                found = True
                break
            if ins_idx is None and _PRINT_START_RE.match(line):
                ins_idx = i
            if first_cmd is None:
                s = line.strip()
                if s and not s.startswith(";"):
                    first_cmd = i
    if ins_idx is None:
        ins_idx = first_cmd
    done = False
    with open(in_path, "r", encoding="utf-8", errors="replace") as src, \
            open(out_path, "w", encoding="utf-8", errors="replace") as out:
        i = -1
        for i, line in enumerate(src):
            if found and _purifier_mode_set(line):
                out.write("; multiACE enclosure fans: " + line.lstrip())
                if not done:
                    out.write(cmd)
                    done = True
                continue
            if not found and not done and ins_idx is not None and i == ins_idx:
                out.write("; multiACE enclosure fans\n")
                out.write(cmd)
                done = True
            out.write(line)
        if not done:
            out.write("; multiACE enclosure fans\n")
            out.write(cmd)


def prepend_print_prefs(in_path: str, out_path: str,
                         bed_mesh: bool = False, camera: bool = False,
                         flow_cal: bool = False) -> None:
    """Stream-copy in_path to out_path with the print-preference marker
    at the very top. The preferences are not set from inside the file (a
    running print may not change them); whoever starts the file sends
    print_prefs_line first. Any SET_PRINT_PREFERENCES the slicer already
    emits is commented out for the same reason. With flow_cal
    the slicer's SM_PRINT_FLOW_CALIBRATE lines are commented out and the
    calibration is re-emitted behind the auto-load block (see
    flow_cal_block); the file is read twice for that (anchor + heads),
    streamed both times, so memory does not grow with the file."""
    ins_idx, block = None, []
    if flow_cal:
        with open(in_path, "r", encoding="utf-8", errors="replace") as src:
            ins_idx, block = flow_cal_block(src)
    with open(out_path, "w", encoding="utf-8", errors="replace") as out, \
            open(in_path, "r", encoding="utf-8", errors="replace") as src:
        out.write("; multiACE preflight: print preferences\n")
        out.write(PRINT_PREFS_MARK
                  + print_prefs_args(bed_mesh, camera, flow_cal) + "\n")
        i = -1
        for i, line in enumerate(src):
            if ins_idx is not None and i == ins_idx:
                out.writelines(block)
            if line.lstrip().upper().startswith("SET_PRINT_PREFERENCES"):
                out.write("; multiACE disabled: " + line.lstrip())
                continue
            if ins_idx is not None and FLOW_CAL_LINE_RE.match(line):
                out.write("; multiACE moved: " + line.lstrip())
                continue
            out.write(line)
        if ins_idx is not None and ins_idx >= i + 1:
            out.writelines(block)
