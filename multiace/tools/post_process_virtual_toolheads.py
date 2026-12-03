#!/usr/bin/env python3

import sys, re, os, json
import urllib.request, urllib.error
from collections import defaultdict

def rewrite(gcode):

    def _fix_m104(m):
        return re.sub(r'T([4-9]|1[0-5])',
                      lambda t: 'T' + str(int(t.group(1)) % 4),
                      m.group(0))
    gcode = re.sub(r'^M10[49][^\n]*',
                   _fix_m104, gcode, flags=re.MULTILINE)

    gcode = re.sub(
        r'SM_PRINT_PREEXTRUDE_FILAMENT INDEX=([4-9]|1[0-5])\n?',
        '',
        gcode)

    split_re = re.compile(r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*\d+',
                          re.MULTILINE)
    m = split_re.search(gcode)
    if m is None:
        pre, body = gcode, ''
    else:
        pre, body = gcode[:m.start()], gcode[m.start():]

    pre = re.sub(r'^T([4-9]|1[0-5])\s*$',
                 lambda x: 'T' + str(int(x.group(1)) % 4),
                 pre, flags=re.MULTILINE)

    def _expand_swap(m):
        n = int(m.group(1))
        head = n % 4
        ace = n // 4
        return 'T%d\nACE_SWAP_HEAD HEAD=%d ACE=%d SLOT=%d' % (
            head, head, ace, head)

    body = re.sub(r'^T([4-9]|1[0-5])\s*$',
                  _expand_swap, body, flags=re.MULTILINE)

    head_loaded = {0: (0, 0), 1: (0, 1), 2: (0, 2), 3: (0, 3)}
    filtered_lines = []
    lines = body.splitlines()
    i = 0
    skipped = 0
    swapbacks = 0
    while i < len(lines):
        line = lines[i]

        m_t = re.match(r'^T([0-3])\s*$', line)
        if m_t:
            head = int(m_t.group(1))

            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and lines[j].startswith('ACE_SWAP_HEAD'):

                filtered_lines.append(line)
            else:

                initial_key = (0, head)
                if head_loaded.get(head) != initial_key:
                    filtered_lines.append(line)
                    filtered_lines.append(
                        'ACE_SWAP_HEAD HEAD=%d ACE=0 SLOT=%d' % (head, head))
                    swapbacks += 1
                    head_loaded[head] = initial_key
                else:
                    filtered_lines.append(line)
            i += 1
            continue
        m_s = re.match(
            r'^ACE_SWAP_HEAD HEAD=(\d+) ACE=(\d+) SLOT=(\d+)(?:\s+\S+=\S+)*\s*$',
            line)
        if m_s:
            head = int(m_s.group(1))
            ace = int(m_s.group(2))
            slot = int(m_s.group(3))
            key = (ace, slot)
            if head_loaded.get(head) == key:
                filtered_lines.append('; %s  ; skipped (already loaded)' % line)
                skipped += 1
                i += 1
                continue
            head_loaded[head] = key
        filtered_lines.append(line)
        i += 1
    body = '\n'.join(filtered_lines)

    total_active = len([l for l in filtered_lines if l.startswith('ACE_SWAP_HEAD')])
    return pre + body, total_active, skipped, swapbacks

def parse_toolchanges(gcode):
    """Yield the ORIGINAL T-index in order of appearance.

    Uses the "; Change Tool X -> Tool Y" comment as the source of
    truth for the target tool, since after post-processing the bare
    T<n> line always reads T<head> (head = original_T % 4) and the
    ACE-slot info is moved into ACE_SWAP_HEAD. The comment line is
    preserved in both pre- and post-rewrite gcode, so parsing it
    lets the analyzer work on either input."""
    change_re = re.compile(
        r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*(\d+)')
    bare_re = re.compile(r'^T(\d{1,2})\b')
    saw_change = False
    for line in gcode.splitlines():
        s = line.strip()
        if not s:
            continue
        m = change_re.match(s)
        if m:
            saw_change = True
            yield int(m.group(1))
            continue

        if saw_change or s.startswith(';'):
            continue
        mb = bare_re.match(s)
        if mb:
            yield int(mb.group(1))

def parse_toolchanges_with_times(gcode):
    """parse_toolchanges + the slicer's remaining print time per event: the
    last M73 R=<minutes> seen BEFORE each toolchange. Mirrors plan_loadout's
    body-split so the sequence aligns 1:1 with its 'events' (verify with a
    list compare before trusting the times). Returns (events, times); times
    entries are float minutes or None (no M73 yet / no M73 in the file)."""
    lines = gcode.splitlines()
    has_change = any(_TC_CHANGE_RE.match(l.strip()) for l in lines)
    return _toolchanges_with_times(lines, has_change)

def parse_toolchanges_with_times_from_file(in_path):
    """File variant of parse_toolchanges_with_times (streaming, two cheap
    line passes - the rewrite pipeline works on multi-MB files)."""
    with open(in_path, 'r', encoding='utf-8', errors='replace') as fin:
        has_change = any(_TC_CHANGE_RE.match(l.strip()) for l in fin)
    with open(in_path, 'r', encoding='utf-8', errors='replace') as fin:
        return _toolchanges_with_times(fin, has_change)

_TC_CHANGE_RE = re.compile(r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*(\d+)')
_TC_BARE_RE = re.compile(r'^T(\d{1,2})\b')

# Body-start detection + fallback (A1). The rewrites flip from "preamble"
# to "body" at the first '; Change Tool X -> Tool Y' marker. That marker
# comes from the slicer's filament-change gcode - a user-editable profile
# field that is empty in copied or hand-built profiles (a SnOrca 2.3.5
# export had 0 markers). Without it in_body never flips,
# every T lands in the pre-body branch (no swap), and inject_auto_load
# falls back to (0, head) -> a zero-swap file the printer refuses. FALLBACK:
# only when NO tool-change marker exists at all, the first layer-change
# marker is the body boundary. In every working file the tool-change marker
# precedes the first layer marker, so a file that has the marker is
# byte-identical - the fallback
# is dead code there.
_TC_MATCH_RE = re.compile(r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*\d+')
_LAYER_BOUNDARY_RE = re.compile(r'^;\s*(?:LAYER_CHANGE|CHANGE_LAYER)\b')


def _file_has_change_tool(in_path):
    """Cheap pre-scan: does the file carry any '; Change Tool X -> Tool Y'
    marker? Decides the body-start boundary shared by all three streaming
    passes (rewrite head / rewrite multi / _scan_body_tools)."""
    try:
        with open(in_path, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                if _TC_MATCH_RE.match(line.lstrip()):
                    return True
    except OSError:
        pass
    return False


def _body_start_re(in_path):
    """The line predicate that marks the body start: the tool-change marker
    when the file has one, else the first layer-change marker (A1)."""
    return _TC_MATCH_RE if _file_has_change_tool(in_path) else _LAYER_BOUNDARY_RE


def file_body_detectable(in_path):
    """True if the print body can be found by EITHER the tool-change marker
    or a layer-change marker. A multi-colour file where NEITHER exists
    yields zero swaps by any path (A1's fallback included) - the preflight
    should refuse it loudly rather than ship a file that silently prints
    one colour (A2). Public: called via the post_process module from
    preflight_core. An all-pinned head-mode print is NOT caught here: it has
    layer markers, so its body is detectable; its zero ACE swaps are
    legitimate."""
    try:
        with open(in_path, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                s = line.lstrip()
                if _TC_MATCH_RE.match(s) or _LAYER_BOUNDARY_RE.match(s):
                    return True
    except OSError:
        pass
    return False

_TC_M73_RE = re.compile(r'^M73\b.*?\bR(\d+(?:\.\d+)?)')

def _toolchanges_with_times(lines_iter, has_change):
    # With Change-Tool comments present, events = the comments only (the
    # body-split of plan_loadout drops any pre-body bare T); without them,
    # bare T lines (the parse_toolchanges fallback). M73 is tracked from
    # the FILE START either way (the slicer emits R before the first
    # toolchange).
    events = []
    times = []
    last_r = None
    for line in lines_iter:
        s = line.strip()
        if not s:
            continue
        mr = _TC_M73_RE.match(s)
        if mr:
            last_r = float(mr.group(1))
            continue
        mc = _TC_CHANGE_RE.match(s)
        if mc:
            events.append(int(mc.group(1)))
            times.append(last_r)
            continue
        if has_change or s.startswith(';'):
            continue
        mb = _TC_BARE_RE.match(s)
        if mb:
            events.append(int(mb.group(1)))
            times.append(last_r)
    return events, times

def lookup_live_slots(host, port=80, path='/multiace/api/state', timeout=5.0):
    """Query the printer's multiACE web for current slot occupation.

    host may include ":port" (e.g. "192.168.1.42:8080") which overrides
    the port arg. Returns a list of dicts:
        {'ace': N, 'slot': S, 'material': str, 'color': '#rrggbb' (lower)}
    for every non-empty slot, or None on any HTTP/parse error."""
    if ':' in host:
        host, _, port_str = host.partition(':')
        try:
            port = int(port_str)
        except ValueError:
            pass
    url = 'http://%s:%d%s' % (host, port, path)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8', errors='replace'))
    except (urllib.error.URLError, OSError, ValueError) as e:
        print('WARNING: live-lookup to %s failed: %s' % (url, e),
              file=sys.stderr)
        return None
    out = []
    for ace in data.get('aces', []) or []:
        ace_idx = ace.get('idx')
        # At most 4 units (T = ace*4 + slot, T0-T15); a 5th unit's slots
        # would become T16+ and print in the wrong colour.
        if not isinstance(ace_idx, int) or ace_idx > 3:
            continue
        for slot in ace.get('slots', []) or []:
            if slot.get('state') == 'empty':
                continue
            # Trust only physically-known identity (RFID tag or user
            # override); a 'derived' (job) label is not a real slot and
            # must not become a preflight target.
            # 'source' guarded for backward-compat: an older backend that
            # predates the field falls back to the legacy color/material
            # gate below.
            if 'source' in slot and slot['source'] not in ('rfid', 'override'):
                continue
            color = (slot.get('color') or '').strip().lower()
            material = (slot.get('material') or '').strip()
            if color or material:
                out.append({
                    'ace': ace_idx,
                    'slot': slot.get('idx'),
                    'material': material,
                    'color': color,
                })
    return out

def host_has_manual_head(host, port=80, path='/multiace/api/state', timeout=5.0):
    """True if the printer reports any toolhead set to manual/TPU. Kept
    SEPARATE from lookup_live_slots (which stays a pure slot fetch, reusable by
    the future Pro matcher that DOES place manual heads) so this guard is a
    one-line removal once manual heads are supported. Returns False on any
    HTTP/parse error (fail open - don't block on connectivity issues)."""
    if ':' in host:
        host, _, port_str = host.partition(':')
        try:
            port = int(port_str)
        except ValueError:
            pass
    url = 'http://%s:%d%s' % (host, port, path)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8', errors='replace'))
    except (urllib.error.URLError, OSError, ValueError):
        return False
    return any(th.get('manual') for th in (data.get('toolheads', []) or []))

def check_material_availability(filament_types, live_slots):
    """Pre-check before matching. Returns sorted list of materials that
    the slicer needs (per `filament_types`) but that aren't loaded in
    any slot on the printer. An empty list means every required
    material has at least one slot available - matching can proceed
    even if individual colours fall back."""
    loaded = set()
    for s in live_slots or []:
        m = (s.get('material') or '').strip().lower()
        if m:
            loaded.add(m)
    required = set()
    if filament_types:
        for v in filament_types.values():
            m = (v or '').strip().lower()
            if m:
                required.add(m)
    return sorted(required - loaded)

def _hex_to_rgb_internal(s):
    s = (s or '').strip().lower().lstrip('#')
    if len(s) < 6:
        return None
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except ValueError:
        return None

def _find_color_match(candidates, slicer_color, strict_color, fuzzy_max_distance):
    """Pick the best slot from `candidates` for `slicer_color`. Returns
    (slot_dict, tier_str) or (None, None). Tier is one of:
      'exact_hex' | 'name_exact' | 'name_base' | 'name_canon' | 'fuzzy'."""
    if not slicer_color:
        return None, None

    for s in candidates:
        if s['color'].lstrip('#') == slicer_color:
            return s, 'exact_hex'
    if strict_color:
        return None, None

    slicer_name = approx_color_name('#' + slicer_color) or ''
    if slicer_name and slicer_name != '?':
        slicer_base = _strip_color_qualifier(slicer_name)
        slicer_canon = _COLOR_SYNONYMS.get(slicer_base, slicer_base)
        for stage_tier in (('name_exact', 'exact'),
                           ('name_base',  'base'),
                           ('name_canon', 'canon')):
            tier, stage = stage_tier
            for s in candidates:
                slot_name = approx_color_name(s['color']) or ''
                if not slot_name or slot_name == '?':
                    continue
                if stage == 'exact':
                    ok = (slot_name == slicer_name)
                elif stage == 'base':
                    ok = (_strip_color_qualifier(slot_name) == slicer_base)
                else:
                    slot_base  = _strip_color_qualifier(slot_name)
                    slot_canon = _COLOR_SYNONYMS.get(slot_base, slot_base)
                    ok = (slot_canon == slicer_canon)
                if ok:
                    return s, tier

    if fuzzy_max_distance is not None:
        slicer_rgb = _hex_to_rgb_internal(slicer_color)
        if slicer_rgb is not None:
            best, best_d = None, None
            for s in candidates:
                sr = _hex_to_rgb_internal(s['color'])
                if sr is None:
                    continue
                d2 = ((sr[0] - slicer_rgb[0]) ** 2
                      + (sr[1] - slicer_rgb[1]) ** 2
                      + (sr[2] - slicer_rgb[2]) ** 2)
                if best_d is None or d2 < best_d:
                    best_d, best = d2, s
            if best is not None and best_d ** 0.5 <= fuzzy_max_distance:
                return best, 'fuzzy'
    return None, None

def match_colors_to_slots(color_names, live_slots, num_heads=4,
                          filament_types=None,
                          strict_color=False,
                          fuzzy_max_distance=None,
                          nozzle_groups=None,
                          head_of_ace=None,
                          filament_subtypes=None):
    """Build a remap {original_T -> synthetic_T} for the rewrite formula
    (ace = T // num_heads, slot = T % num_heads), choosing the physical
    slot whose colour best matches the slicer's colour for that T.

    Match algorithm is TIER-MAJOR: each tier is tried against EVERY
    still-unmatched slicer T-index globally before any later tier
    runs. That prevents the greedy-per-T failure mode where T0
    (Blue) grabs the only DarkBlue slot via the name_base fallback,
    leaving T1 (DarkBlue) - which would have matched exact_hex -
    stuck on a worse tier.

    Tier order (every tier stays within the slicer head's material -
    a different material is never substituted, even on fallback):
        1.  exact_hex                            every T tried
        2.  name_exact                           every T tried (skip if strict_color)
        3.  name_base   ('DarkRed' -> 'Red')     every T tried (skip if strict_color)
        4.  name_canon  (synonym table)          every T tried (skip if strict_color)
        5.  fuzzy RGB distance                   every T tried (skip if strict_color
                                                 or fuzzy_max_distance is None)
      Last resort (still material-matched):
        6.  any unclaimed slot of the same material  → tier='fallback'
        7.  share an already-claimed same-material slot → tier='duplicate'
        8.  nothing available                    → tier='no_slot'

    A slot is claimed once and removed from contention. T-indices
    whose matched physical slot equals their slicer index are
    omitted from the remap (no-op rewrite).

    Returns (remap, info, used_slots) where info[t_idx] = {
      'tier':       str   (see tier list above, or 'no_slot'),
      'slot':       dict  (the matched live_slot, or None),
      'loose_mat':  bool  (always False; kept for API compatibility),
    }."""
    filament_types = filament_types or {}
    # Sub-types (support, matte, ...): with the same material and colour the
    # slot of the same sub-type goes first; a slot whose known sub-type
    # differs from a known slicer sub-type comes last. Unknown on either
    # side = no preference, as before.
    t_sub = {t: subtype_key(v) for t, v in (filament_subtypes or {}).items()}

    def _sub_score(t, sm):
        a, b = t_sub.get(t, ""), sm.get("sub", "")
        if a and b:
            return 2 if a == b else 0
        return 1

    def _hex_to_rgb(s):
        s = (s or '').strip().lower().lstrip('#')
        if len(s) < 6:
            return None
        try:
            return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except ValueError:
            return None

    def _name_keys(hex_str):
        name = approx_color_name(hex_str) or ''
        if not name or name == '?':
            return '', '', ''
        base  = _strip_color_qualifier(name)
        canon = _COLOR_SYNONYMS.get(base, base)
        return name, base, canon

    t_meta = {}
    for t in sorted(color_names.keys()):
        c = (color_names[t] or '').strip().lower().lstrip('#')
        mat = (filament_types.get(t) or '').strip().lower()
        name, base, canon = _name_keys('#' + c) if c else ('', '', '')
        t_meta[t] = {
            'color': c, 'mat': mat,
            'name': name, 'base': base, 'canon': canon,
            'rgb': _hex_to_rgb(c) if c else None,
        }

    slot_meta = []
    for s in live_slots:
        c = (s.get('color') or '').strip().lower().lstrip('#')
        name, base, canon = _name_keys('#' + c) if c else ('', '', '')
        slot_meta.append({
            'slot':  s,
            'color': c,
            'mat':   (s.get('material') or '').lower(),
            'sub':   subtype_key(s.get('subtype')),
            'name':  name, 'base': base, 'canon': canon,
            'rgb':   _hex_to_rgb(c) if c else None,
        })

    used: set = set()
    info: dict = {}
    pending = list(t_meta.keys())

    def _head_of(s):
        """Which physical head a slot feeds - the axis the nozzle gate
        constrains. MULTI: head == slot index (synthetic_T = ace*4 + slot,
        and head = T % 4), so the slot index IS the head. HEAD MODE: each
        ACE is wired to exactly one head, so the head comes from
        head_of_ace and the slot index means nothing - using the slot index
        there would gate on the wrong axis entirely."""
        if head_of_ace:
            return head_of_ace.get(int(s['ace']))
        return s['slot']

    def _candidate_slots(t, strict_mat):
        """Iterate unclaimed slot_meta entries, optionally restricted
        to the slicer T's material.

        NOZZLE GATE: with mixed nozzles the slicer bakes each
        tool's own line WIDTH into that tool's extrusions, so a tool may
        only land on a head carrying the SAME nozzle diameter - the head
        is s['slot'] here (synthetic_T = ace*num_heads + slot, so slot IS
        the physical head). nozzle_groups maps head -> the heads sharing
        its diameter; None/empty (uniform nozzles, unknown diameters, or
        any non-FOrca file) means no constraint and this stays
        byte-identical. Without it an ordinary reload in a different slot
        order remapped 4 of 4 tools onto wrong-sized nozzles, silently."""
        t_mat = t_meta[t]['mat']
        allowed = nozzle_groups.get(t) if nozzle_groups else None
        for sm in slot_meta:
            s = sm['slot']
            if (s['ace'], s['slot']) in used:
                continue
            if allowed is not None and _head_of(s) not in allowed:
                continue
            if strict_mat and t_mat and sm['mat'] != t_mat:
                continue
            yield sm

    def _match_pass(tier_name, strict_mat, predicate):
        """Iterate all currently-pending T-indices, in T-order. For
        each, claim the first unclaimed slot satisfying `predicate`. A
        T with a known sub-type first takes a slot of the same sub-type
        (before any T claims a slot in this tier), then the rest go by
        sub-type score, the first slot of the best score."""
        for exact in (True, False):
            for t in list(pending):
                if exact and not t_sub.get(t):
                    continue
                _claim(t, tier_name, strict_mat, predicate, exact)

    def _claim(t, tier_name, strict_mat, predicate, exact):
        tm = t_meta[t]
        chosen, best = None, -1
        for sm in _candidate_slots(t, strict_mat):
            if not predicate(tm, sm):
                continue
            sc = _sub_score(t, sm)
            if exact and sc != 2:
                continue
            if sc > best:
                chosen, best = sm, sc
        if chosen is None:
            return
        s = chosen['slot']
        used.add((s['ace'], s['slot']))
        info[t] = {
            'tier': ('loose_' + tier_name) if not strict_mat else tier_name,
            'slot': s,
            'loose_mat': (not strict_mat) and bool(tm['mat']),
        }
        pending.remove(t)

    def _fuzzy_predicate(tm, sm):
        if fuzzy_max_distance is None:
            return False
        if tm['rgb'] is None or sm['rgb'] is None:
            return False
        d2 = ((tm['rgb'][0] - sm['rgb'][0]) ** 2
              + (tm['rgb'][1] - sm['rgb'][1]) ** 2
              + (tm['rgb'][2] - sm['rgb'][2]) ** 2)
        return d2 ** 0.5 <= fuzzy_max_distance

    color_tiers = [
        ('exact_hex',  False,
            lambda tm, sm: bool(tm['color']) and tm['color'] == sm['color']),
        ('name_exact', True,
            lambda tm, sm: bool(tm['name'])  and tm['name']  == sm['name']),
        ('name_base',  True,
            lambda tm, sm: bool(tm['base'])  and tm['base']  == sm['base']),
        ('name_canon', True,
            lambda tm, sm: bool(tm['canon']) and tm['canon'] == sm['canon']),
        ('fuzzy',      True, _fuzzy_predicate),
    ]

    for tier_name, skip_when_strict, pred in color_tiers:
        if skip_when_strict and strict_color:
            continue
        if tier_name == 'fuzzy' and fuzzy_max_distance is None:
            continue
        _match_pass(tier_name, True, pred)

    # No cross-material matching. Each slicer head keeps its own
    # material - substituting PETG for PLA (or vice versa) based on
    # name/colour similarity is exactly the kind of footgun this
    # preflight is supposed to prevent. Pass 2 (loose-mat color tiers)
    # used to live here and is intentionally gone.

    # Same-material fallback: if no colour tier matched, take any
    # unclaimed slot that at least carries the right material.
    #
    # NOZZLE GATE: this loop walks slot_meta DIRECTLY, not through
    # _candidate_slots, so it needs its own gate. It is the SAME gate as
    # everywhere else (heads of the right diameter) - no extra colour
    # condition: the view shows the chosen slot's colour in a dropdown, so a
    # fallback match is visible, marked by its tier and overridable, exactly
    # like a weak match on the normal path.
    for t in list(pending):
        tm = t_meta[t]
        t_mat = (tm.get('mat') or '').strip().lower()
        allowed = nozzle_groups.get(t) if nozzle_groups else None
        chosen, best = None, -1
        for sm in slot_meta:
            s = sm['slot']
            if (s['ace'], s['slot']) in used:
                continue
            if allowed is not None and _head_of(s) not in allowed:
                continue
            if t_mat and sm['mat'] and sm['mat'] != t_mat:
                continue
            sc = _sub_score(t, sm)
            if sc > best:
                chosen, best = sm, sc
        if chosen is None:
            continue
        s = chosen['slot']
        used.add((s['ace'], s['slot']))
        info[t] = {
            'tier': 'fallback',
            'slot': s,
            'loose_mat': False,
        }
        pending.remove(t)

    if pending:
        already = [sm for sm in slot_meta
                   if (sm['slot']['ace'], sm['slot']['slot']) in used]
        for t in list(pending):
            tm = t_meta[t]
            t_mat = (tm.get('mat') or '').strip().lower()
            # Restrict the doubling-up pool to slots that already carry
            # the slicer head's material; otherwise we'd quietly assign
            # a different material to this head. Under an active nozzle
            # gate, also to the heads this tool may legally print on -
            # sharing a lane across nozzle sizes would reintroduce the
            # wrong-width remap the gate exists to prevent.
            allowed = nozzle_groups.get(t) if nozzle_groups else None
            candidates = [sm for sm in already
                          if (not t_mat or not sm['mat']
                              or sm['mat'] == t_mat)
                          and (allowed is None
                               or _head_of(sm['slot']) in allowed)]
            best = None
            best_d = None
            if tm['rgb'] is not None:
                for sm in candidates:
                    if sm['rgb'] is None:
                        continue
                    d2 = ((tm['rgb'][0] - sm['rgb'][0]) ** 2
                          + (tm['rgb'][1] - sm['rgb'][1]) ** 2
                          + (tm['rgb'][2] - sm['rgb'][2]) ** 2)
                    if best_d is None or d2 < best_d:
                        best_d, best = d2, sm
            if best is None:
                best = candidates[0] if candidates else None
            if best is None:
                info[t] = {'tier': 'no_slot', 'slot': None, 'loose_mat': False}
                pending.remove(t)
                continue
            s = best['slot']
            info[t] = {
                'tier': 'duplicate',
                'slot': s,
                'loose_mat': False,
            }
            pending.remove(t)

    remap = {}
    for t, entry in info.items():
        s = entry['slot']
        if s is None:
            continue
        synthetic_T = s['ace'] * num_heads + s['slot']
        if synthetic_T != t:
            remap[t] = synthetic_T
    return remap, info, used

class MultiTopology(object):
    """Slot-to-head resolver for MULTI mode, usable wherever the head-mode
    family takes `ace_head_of_ace`: slot N of ANY ACE feeds head N. `heads`
    = the heads an ACE may feed (a manual/hand-fed head is excluded: its
    slot index is dead for ACE colours). Callable (ace, slot) -> head or
    None, and `heads` doubles as the ACE-head list."""
    def __init__(self, heads, num_aces=4):
        self.heads = sorted(int(h) for h in heads)
        self.num_aces = int(num_aces)

    def __call__(self, ace, slot):
        try:
            s = int(slot)
        except (TypeError, ValueError):
            return None
        return s if s in self.heads else None


def _head_of_fn(ace_head_of_ace):
    """(ace, slot) -> head resolver from either topology description:
    a callable (MultiTopology) or the head-mode {ace_index: head} dict."""
    if callable(ace_head_of_ace):
        return ace_head_of_ace
    head_of = {int(a): int(h) for a, h in (ace_head_of_ace or {}).items()}

    def fn(ace, slot):
        try:
            return head_of.get(int(ace))
        except (TypeError, ValueError):
            return None
    return fn


def _all_ace_slots(ace_head_of_ace, num_slots=4):
    """Every (ace, slot, head) an ACE colour could be loaded into, for the
    proposal copy planner. Head mode: the wired ACEs x num_slots; multi:
    every ACE x the ACE-fed heads (slot == head)."""
    out = []
    if isinstance(ace_head_of_ace, MultiTopology):
        for a in range(ace_head_of_ace.num_aces):
            for h in ace_head_of_ace.heads:
                out.append((a, h, h))
        return out
    head_of = _head_of_fn(ace_head_of_ace)
    for a in sorted(int(x) for x in (ace_head_of_ace or {})):
        for si in range(int(num_slots)):
            h = head_of(a, si)
            if h is not None:
                out.append((a, si, h))
    return out


def compute_head_mode_layout(slicer_colors, slicer_types, pinned_heads,
                             ace_slots, ace_head_of_ace, fuzzy_max_distance=None,
                             nozzle_groups=None, filament_subtypes=None):
    """Head-mode layout: K ACE-driven heads each print colours multiplexed via
    slot-swaps on THEIR OWN ACE (each ACE head is wired to exactly one ACE); the
    feeder heads are PINNED to a single fixed colour each (no swap).

    This is the "pinned heads + N swap heads" primitive - the same shape a
    future multi+manual matcher needs (a manual head = a pinned head).

    Args:
      slicer_colors:    {t: 'rrggbb'}   slicer tool colour per used T.
      slicer_types:     {t: material}   slicer material per T (material-strict).
      pinned_heads:     [{'head': int, 'material': str,
                          'color': 'rrggbb' | '#rrggbb'}]
                        the feeder heads' loaded identity; a slicer colour that
                        matches one (material-strict) pins to that head.
      ace_slots:        [{'ace','slot','material','color'}] - all loaded slots.
      ace_head_of_ace:  {ace_index: head} - which ACE head each ACE feeds. Only
                        slots on a wired ACE are usable; the matched slot's head
                        is looked up here.

    Returns dict with:
      'assignment': {t: entry}, entry one of
          {'kind':'pin', 'head':H,        'tier':str}
          {'kind':'ace', 'head':H, 'ace':a, 'slot':s, 'tier':str}
          {'kind':'none','tier':'no_slot'}      (no feeder AND no ACE slot)
      'feasible':   bool (no 'none' assignments)
      'infeasible': [t,...]
      'pinned':     sorted feeder heads actually used
      'ace_heads':  sorted ACE head indices
    """
    pins = {}
    for p in (pinned_heads or []):
        try:
            pins[int(p['head'])] = p
        except (KeyError, TypeError, ValueError):
            continue

    head_of = _head_of_fn(ace_head_of_ace)
    multi = isinstance(ace_head_of_ace, MultiTopology)
    head_of_ace = ({} if multi else
                   {int(a): int(h) for a, h in (ace_head_of_ace or {}).items()})

    assignment = {}
    pinned_t = set()

    # 1. Pin pass: prefer a feeder match (no swap) over an ACE slot. Same colour
    #    tiers as the ACE matcher (exact_hex -> name -> fuzzy), material-strict
    #    via candidate pre-filtering (a feeder can serve several T of its colour).
    for t in sorted(slicer_colors.keys()):
        c = (slicer_colors.get(t) or '').strip().lstrip('#').lower()
        if not c:
            continue
        mat = (slicer_types.get(t) or '').strip().lower()
        # NOZZLE GATE, pin half: a colour may only pin to a feeder head
        # whose nozzle matches the one it was sliced for - the line widths
        # baked into that tool's extrusions belong to that diameter. The
        # ACE half is gated inside match_colors_to_slots below.
        allowed = nozzle_groups.get(t) if nozzle_groups else None
        cands = []
        for head, p in pins.items():
            pmat = (p.get('material') or '').strip().lower()
            if mat and pmat and pmat != mat:
                continue
            if allowed is not None and head not in allowed:
                continue
            cands.append({'head': head,
                          'color': (p.get('color') or '').strip().lstrip('#').lower()})
        match, tier = _find_color_match(
            cands, c, strict_color=False, fuzzy_max_distance=fuzzy_max_distance)
        if match is not None:
            assignment[t] = {'kind': 'pin', 'head': match['head'], 'tier': tier}
            pinned_t.add(t)

    # 2. ACE-slot pass: the rest -> the ACE heads' slots via the existing
    #    material-strict tier matcher (slots claimed; duplicates last resort).
    #    Only slots on a wired ACE are usable; the matched slot's ACE head comes
    #    from ace_head_of_ace.
    usable_slots = [s for s in (ace_slots or [])
                    if head_of(s['ace'], s['slot']) is not None]
    rest_colors = {t: slicer_colors[t] for t in slicer_colors if t not in pinned_t}
    rest_types = {t: (slicer_types.get(t) or '') for t in rest_colors}
    # head_of_ace is MANDATORY in head mode: a slot's head comes from the
    # ACE it sits on, not from its slot index - without it the gate would
    # constrain the wrong axis. In multi the matcher's own slot == head
    # rule applies (head_of_ace None), the usable_slots filter above has
    # already dropped the slot indices of hand-fed heads.
    _remap, info, _used = match_colors_to_slots(
        rest_colors, usable_slots, num_heads=4,
        filament_types=rest_types, strict_color=False,
        fuzzy_max_distance=fuzzy_max_distance,
        nozzle_groups=nozzle_groups,
        head_of_ace=(None if multi else head_of_ace),
        filament_subtypes={t: v for t, v in (filament_subtypes or {}).items()
                           if t in rest_colors})
    for t, entry in info.items():
        s = entry.get('slot')
        if s is None:
            assignment[t] = {'kind': 'none', 'tier': entry.get('tier', 'no_slot')}
        else:
            assignment[t] = {'kind': 'ace', 'head': head_of(s['ace'], s['slot']),
                             'ace': s['ace'], 'slot': s['slot'],
                             'tier': entry.get('tier')}

    infeasible = sorted(t for t, e in assignment.items() if e['kind'] == 'none')
    pinned_used = sorted({e['head'] for e in assignment.values()
                          if e['kind'] == 'pin'})
    return {
        'assignment': assignment,
        'feasible': not infeasible,
        'infeasible': infeasible,
        'pinned': pinned_used,
        'ace_heads': (list(ace_head_of_ace.heads) if multi
                      else sorted(set(head_of_ace.values()))),
    }

def head_mode_swap_count(events, assignment, copies=None, bg_heads=None):
    """Swaps the ACE heads perform for a head-mode `assignment` over the slicer
    toolchange sequence `events`. Pinned colours never swap (they print on their
    own feeder head); only (ace,slot) changes on ACE-assigned colours count, per
    ACE head. The first load of a head is not a swap: the auto-load block
    does it before the print.

    `copies` ({t: [extra 'ace' entries]}, see detect_color_copies): a colour
    that may print from several heads is counted by the per-event choice of
    simulate_dynamic_swaps instead of the static walk."""
    if copies:
        targets = _targets_with_copies(assignment, copies)
        swaps, _plan = simulate_dynamic_swaps(events, targets, bg_heads)
        return swaps
    cur = {}
    swaps = 0
    for t in events:
        e = assignment.get(t)
        if not e or e.get('kind') != 'ace':
            continue
        head = e.get('head')
        key = (e['ace'], e['slot'])
        if head not in cur:
            cur[head] = key
        elif cur[head] != key:
            swaps += 1
            cur[head] = key
    return swaps


# --------------------------------------------------------------------------- #
# Colour copies: one colour on SEVERAL heads                                   #
# --------------------------------------------------------------------------- #
# Today every slicer colour has exactly ONE target for the whole print. A
# second spool of the same colour on another head lets the print pick, per
# toolchange, the head that already holds it (e.g. six colours, 28 swaps
# -> 7 with one duplicated spool). Three pure functions carry it: detect_color_copies finds the copies
# that are physically loaded, plan_color_copies suggests which colours to
# load a second time and where, simulate_dynamic_swaps makes the per-event
# choice (Belady: evict the head whose colour is needed furthest in the
# future) and is what the rewriter, the counter and the planner all share.
# Without copies every path is byte-identical to the static assignment.

def _targets_with_copies(assignment, copies):
    """{t: [primary entry, copy entries...]} for the simulation."""
    targets = {}
    for t, e in (assignment or {}).items():
        if e and e.get('kind') in ('ace', 'pin'):
            targets[t] = [dict(e)] + [dict(x) for x in (copies or {}).get(t, [])]
    return targets


def simulate_dynamic_swaps(events, targets_of, bg_heads=None):
    """Per-event head choice when a colour may print from several targets.
    A candidate head that already holds the colour costs nothing. Otherwise
    the candidate head whose CURRENT colour is needed furthest in the future
    is taken (an empty head first; among empty heads the one that can KEEP
    the colour longest, i.e. whose next event that only this head can
    print lies furthest ahead, then the primary target; then a bg-enabled
    head, then the fewest swaps so far, then list order). Pinned targets never swap and
    are never evicted. The first load of a head is not a swap, like
    head_mode_swap_count. Returns (swaps, plan) with plan[k] = the entry
    chosen for events[k] (None when the colour has no target)."""
    import bisect
    n = len(events)
    pos = {}
    for k, t in enumerate(events):
        pos.setdefault(t, []).append(k)

    def next_use(t, k):
        p = pos.get(t)
        if not p:
            return n
        i = bisect.bisect_right(p, k)
        return p[i] if i < len(p) else n

    # Per head: the positions of events only that head can print (every
    # ACE candidate of the colour sits on it). A colour with a copy
    # elsewhere forces nothing. Decides between EMPTY heads: the one whose
    # next forced event lies furthest ahead keeps the colour longest, so
    # loading it there saves the swap the other head would need later.
    forced = {}
    for k, t in enumerate(events):
        heads = set(e.get('head') for e in (targets_of.get(t) or [])
                    if e.get('kind') == 'ace')
        if len(heads) == 1:
            forced.setdefault(next(iter(heads)), []).append(k)

    def next_forced(h, k):
        p = forced.get(h)
        if not p:
            return n
        i = bisect.bisect_right(p, k)
        return p[i] if i < len(p) else n

    bg = set(int(h) for h in (bg_heads or ()))
    cur = {}            # ace head -> ((ace, slot), tool)
    swaps_by_head = {}
    swaps = 0
    plan = []
    for k, t in enumerate(events):
        cands = targets_of.get(t) or []
        if not cands:
            plan.append(None)
            continue
        chosen = None
        for e in cands:
            if e.get('kind') == 'pin':
                chosen = e                      # its own colour, always
                break
            c = cur.get(e.get('head'))
            if c is not None and c[0] == (e['ace'], e['slot']):
                chosen = e                      # already loaded there
                break
        if chosen is None:
            best, best_key = None, None
            for i, e in enumerate(cands):
                if e.get('kind') != 'ace':
                    continue
                h = e.get('head')
                c = cur.get(h)
                if c is None:
                    key = (-(n + 1), -next_forced(h, k), i, 0, i)
                else:
                    key = (-next_use(c[1], k), 0,
                           0 if h in bg else 1,
                           swaps_by_head.get(h, 0), i)
                if best_key is None or key < best_key:
                    best_key, best = key, e
            if best is None:
                plan.append(None)
                continue
            chosen = best
            h = chosen['head']
            if h in cur:
                swaps += 1
            swaps_by_head[h] = swaps_by_head.get(h, 0) + 1
            cur[h] = ((chosen['ace'], chosen['slot']), t)
        plan.append(chosen)
    return swaps, plan


def detect_color_copies(assignment, slicer_colors, slicer_types, ace_slots,
                        ace_head_of_ace, nozzle_groups=None, strict=False):
    """Loaded but UNCLAIMED slots holding the same colour and material as a
    slicer colour, on a head that colour does not target yet: the second
    spool. Same colour = the matcher's own tiers 1-4 (exact hex, then the
    colour name), never fuzzy; strict = exact hex only. Returns
    {t: ['ace' entries]}; empty when nothing is duplicated, which keeps
    every consumer byte-identical."""
    head_of = _head_of_fn(ace_head_of_ace)
    claimed = set()
    for e in (assignment or {}).values():
        if e and e.get('kind') == 'ace':
            claimed.add((int(e['ace']), int(e['slot'])))
    out = {}
    for t, e in (assignment or {}).items():
        if not e or e.get('kind') not in ('ace', 'pin'):
            continue
        c = (slicer_colors.get(t) or '').strip().lstrip('#').lower()
        if not c:
            continue
        mat = (slicer_types.get(t) or '').strip().lower()
        allowed = nozzle_groups.get(t) if nozzle_groups else None
        heads_used = {e.get('head')}
        for sl in (ace_slots or []):
            try:
                a, si = int(sl['ace']), int(sl['slot'])
            except (KeyError, TypeError, ValueError):
                continue
            h = head_of(a, si)
            if h is None:
                continue
            if (a, si) in claimed or h in heads_used:
                continue
            if allowed is not None and h not in allowed:
                continue
            smat = (sl.get('material') or '').strip().lower()
            if mat and smat and smat != mat:
                continue
            cand = {'color': (sl.get('color') or '').strip().lstrip('#').lower()}
            m, tier = _find_color_match([cand], c, bool(strict), None)
            if m is None:
                continue
            out.setdefault(t, []).append(
                {'kind': 'ace', 'head': h, 'ace': a, 'slot': si, 'tier': tier})
            heads_used.add(h)
    return out


def plan_color_copies(events, assignment, empty_slots, ace_head_of_ace,
                      max_copies, existing_copies=None, bg_heads=None,
                      nozzle_groups=None):
    """Loadout suggestion: which colours to load a second (third...) time,
    and into which EMPTY slot, to cut swaps. Greedy from the assignment plus
    the copies already present: repeatedly add the (colour, empty slot) pair
    that saves the most swaps in the simulation, until nothing saves one,
    every colour is at max_copies, or the empty slots on other heads are
    used up. Returns {'suggestions': [{'t','ace','slot','head','swaps'}],
    'swaps_before', 'swaps_after', 'targets': {t: [entries]}}."""
    head_of = _head_of_fn(ace_head_of_ace)
    targets = _targets_with_copies(assignment, existing_copies)
    before, _p = simulate_dynamic_swaps(events, targets, bg_heads)
    try:
        limit = max(1, int(max_copies))
    except (TypeError, ValueError):
        limit = 1
    free = []
    for sl in (empty_slots or []):
        try:
            a, si = int(sl['ace']), int(sl['slot'])
        except (KeyError, TypeError, ValueError):
            continue
        h = head_of(a, si)
        if h is not None:
            free.append((a, si, h))
    suggestions = []
    cur = before
    while free and limit > 1:
        best = None
        for t, lst in targets.items():
            if len(lst) >= limit:
                continue
            allowed = nozzle_groups.get(t) if nozzle_groups else None
            heads_used = {x.get('head') for x in lst}
            for (a, si, h) in free:
                if h in heads_used:
                    continue
                if allowed is not None and h not in allowed:
                    continue
                trial = dict(targets)
                trial[t] = lst + [{'kind': 'ace', 'head': h, 'ace': a,
                                   'slot': si, 'tier': 'copy'}]
                sw, _p = simulate_dynamic_swaps(events, trial, bg_heads)
                if sw < cur and (best is None or sw < best[0]):
                    best = (sw, t, a, si, h)
        if best is None:
            break
        sw, t, a, si, h = best
        targets[t] = targets[t] + [{'kind': 'ace', 'head': h, 'ace': a,
                                    'slot': si, 'tier': 'copy'}]
        free = [f for f in free if not (f[0] == a and f[1] == si)]
        suggestions.append({'t': t, 'ace': a, 'slot': si, 'head': h,
                            'swaps': sw})
        cur = sw
    return {'suggestions': suggestions, 'swaps_before': before,
            'swaps_after': cur, 'targets': targets}

def head_mode_flush_cost(events, assignment, flush_matrix):
    """Total same-nozzle transition volume (mm3, slicer flush matrix) a
    head-mode `assignment` incurs over the toolchange sequence - the colour
    objective of compute_head_mode_optimize(objective='color'), computable
    for ANY assignment so plans are comparable in the preview. Pinned
    colours and cross-head switches cost nothing; the first load on a head
    purges no old colour. None when no matrix."""
    if flush_matrix is None:
        return None
    cur = {}
    total = 0.0
    for t in events:
        e = assignment.get(t)
        if not e or e.get('kind') != 'ace':
            continue
        head = e.get('head')
        key = (e['ace'], e['slot'])
        if cur.get(head) is not None and cur[head][0] != key:
            p_t = cur[head][1]
            if (0 <= p_t < len(flush_matrix)
                    and 0 <= t < len(flush_matrix)):
                total += flush_matrix[p_t][t]
        cur[head] = (key, t)
    return total

def head_mode_bg_stats(events, assignment, event_times=None, bg_heads=None,
                       copies=None, bg_units=None):
    """Background-unload balance of a head-mode assignment: for every unload
    the rewrite WOULD stamp (same conditions as rewrite_head_mode_to_file -
    a released ACE head whose next arrival needs a different slot), classify
    the parked window:
      ok       - window >= BG_UNLOAD_MIN_WINDOW_MIN on a bg-enabled head
      small    - window known but too small (rewrite skips the stamp)
      unknown  - no M73 time info (stamped; engine abort = safety net)
      disabled - head not bg-enabled (no open dock declared)
    event_times = per-event remaining minutes (parse_toolchanges_with_times),
    bg_heads = bg-enabled head indices. bg_units = the MMUs a bg op may move
    (multi topology: the lane-concurrent ones), None = every unit (head
    mode); an unload whose old or new unit is outside counts as disabled
    (detail verdict 'unit'). Returns {'unloads','bg_ok','bg_small',
    'bg_unknown','bg_disabled','saved_s','details':[{head,window,verdict}]}."""
    if copies:
        # With colour copies the head printing an event is the per-event
        # choice of simulate_dynamic_swaps (the plan the rewriter stamps),
        # not the static entry. Split every event into (colour, chosen
        # target) so the static walk below sees one target per key; the
        # release/next-arrival conditions are unchanged.
        _sw, plan = simulate_dynamic_swaps(
            events, _targets_with_copies(assignment, copies), bg_heads)
        ev2, asn2 = [], {}
        for k, t in enumerate(events):
            e = plan[k] if k < len(plan) and plan[k] is not None \
                else assignment.get(t)
            if e and e.get('kind') in ('pin', 'ace'):
                key = (t, e.get('head'), e.get('ace'), e.get('slot'))
                asn2[key] = e
            else:
                key = (t, None, None, None)
            ev2.append(key)
        events, assignment = ev2, asn2
    bg_set = set(bg_heads or [])
    stats = {'unloads': 0, 'bg_ok': 0, 'bg_small': 0, 'bg_unknown': 0,
             'bg_disabled': 0, 'saved_s': 0, 'details': []}
    n_ev = len(events)
    have_t = bool(event_times) and len(event_times) == n_ev
    for i in range(1, n_ev):
        cur_e = assignment.get(events[i])
        rel_e = assignment.get(events[i - 1])
        if not cur_e or cur_e.get('kind') not in ('pin', 'ace'):
            continue                      # rewrite passes these through, no stamp
        if not rel_e or rel_e.get('kind') != 'ace':
            continue
        if events[i - 1] == events[i] or rel_e.get('head') == cur_e.get('head'):
            continue                      # same head keeps printing - no release
        loaded_now = (rel_e['ace'], rel_e['slot'])
        nxt = None
        nxt_j = None
        for j in range(i + 1, n_ev):
            e2 = assignment.get(events[j])
            if (e2 and e2.get('kind') == 'ace'
                    and e2.get('head') == rel_e['head']):
                nxt = (e2['ace'], e2['slot'])
                nxt_j = j
                break
        if nxt is None or nxt == loaded_now:
            continue                      # same slot next time / never again
        stats['unloads'] += 1
        head = rel_e['head']
        r_now = event_times[i] if have_t else None
        r_nxt = event_times[nxt_j] if have_t else None
        window = (r_now - r_nxt) if (r_now is not None
                                     and r_nxt is not None) else None
        if head not in bg_set:
            verdict = 'disabled'
            stats['bg_disabled'] += 1
        elif bg_units is not None and not (loaded_now[0] in bg_units
                                           and nxt[0] in bg_units):
            verdict = 'unit'
            stats['bg_disabled'] += 1
        elif window is None:
            verdict = 'unknown'
            stats['bg_unknown'] += 1
        elif window < BG_UNLOAD_MIN_WINDOW_MIN:
            verdict = 'small'
            stats['bg_small'] += 1
        else:
            verdict = 'ok'
            stats['bg_ok'] += 1
        stats['details'].append(
            {'head': head, 'window': window, 'verdict': verdict})
    stats['saved_s'] = stats['bg_ok'] * BG_UNLOAD_INLINE_SAVING_S
    return stats

def compute_head_mode_optimize(events, feeder_heads, ace_heads, ace_num_of_head,
                               num_slots, layer_color_sets=None, max_colors=12,
                               event_times=None, bg_heads=None,
                               flush_matrix=None, objective='time',
                               topology=None, allowed=None, capacity=None,
                               accept=None):
    """Head-mode loadout OPTIMIZER - the swap-minimal PROPOSED loadout that
    IGNORES the current physical load (plan 'optimize' + plan 'layer'/Belady).

    Cache model for the combiner hardware: each ACE head is a SINGLE active
    filament drawn from `num_slots` pre-loaded slots of ITS OWN ACE, and each
    feeder head holds one fixed colour:
      * F feeder "heads", capacity 1     -> a pinned colour, NEVER swaps.
      * K ACE heads, capacity num_slots  -> each swaps when ITS active colour
        changes; the <=num_slots distinct colours of that head sit pre-loaded in
        its ACE's slots so any switch is an automated combiner swap.
    This mirrors the multi optimizer (compute_swap_aware_layout) but with an
    asymmetric F-feeders + K-ACE-heads bin model; swaps are charged per ACE head.
    Brute-force over (F+K)^N (N = distinct colours, capped at `max_colors`).

    layer_color_sets (plan 'layer'/Belady): reject any assignment that routes
    2+ colours of a single layer through the SAME ACE head -> each ACE head only
    ever swaps at a layer boundary (Belady-/layer-optimal).

    Args:
      events:           toolchange sequence (slicer T-indices in print order).
      feeder_heads:     list of physical feeder (non-ACE) head indices to pin.
      ace_heads:        list of ACE-driven head indices (each a swap bin).
      ace_num_of_head:  {head: ace_index} - the ACE each ACE head feeds from.
      num_slots:        per-ACE slot capacity (pre-loadable colours, e.g. 4).
      layer_color_sets: per-layer colour sets; when given, layer-only swap mode.
      max_colors:       distinct-colour cap before bailing (brute-force guard).
      event_times:      per-event remaining minutes (parse_toolchanges_with_
                        times), for the bg-aware cost below. Optional.
      bg_heads:         bg-enabled (open-dock) head indices. Optional.
      allowed:          {colour: set(heads)} a colour may go to. With it
                        the feeder bins are the feeder heads in sorted
                        order (a colour is pinned to exactly that head).
      capacity:         {ace head: colours it can hold} instead of num_slots.
      accept:           callable({colour: head}) -> bool, a last veto on a
                        candidate (e.g. the loaded spools cannot carry it).

    Bg-aware cost (when event_times + bg_heads given): a swap whose unload
    can run in the BACKGROUND (released head, parked window >=
    BG_UNLOAD_MIN_WINDOW_MIN, head bg-enabled) costs BG_SWAP_COST_BG_S,
    every other swap BG_SWAP_COST_INLINE_S; the loadout with the lowest
    total print-stall cost wins (ties: fewer swaps, then fewer feeders).
    Without bg info every swap is inline and the ordering reduces to the
    old (swaps, pins) - byte-identical results.

    Returns (assignment, swaps) in the SAME format as compute_head_mode_layout
    (so head_mode_swap_count + rewrite_head_mode_to_file are reused unchanged):
      assignment[t] = {'kind':'pin','head':H,'tier':'optimize'}
                    | {'kind':'ace','head':H,'ace':a,'slot':s,'tier':'optimize'}
    or (None, None) when infeasible (too many colours for F + K*num_slots, too
    many colours to brute-force, or a layer needs >1 colour on one ACE head)."""
    from itertools import product

    colors_list = sorted(set(events))
    n = len(colors_list)
    feeders_sorted = sorted(feeder_heads)
    ace_sorted = sorted(ace_heads)
    F = len(feeders_sorted)
    K = len(ace_sorted)
    S = int(num_slots)
    if n == 0:
        return {}, 0
    if F <= 0 and K <= 0:
        return None, None
    if n > max_colors:
        return None, None

    # Bins: 0..F-1 = feeder heads (capacity 1, never swap),
    #       F..F+K-1 = ACE heads (capacity S each, swap on active-colour change).
    best_c2b = None
    best_key = None
    bin_head = feeders_sorted + ace_sorted
    cap = [S] * K
    if capacity is not None:
        cap = [int(capacity.get(h, 0)) for h in ace_sorted]
    allowed_bins = None
    if allowed is not None:
        allowed_bins = [
            frozenset(b for b in range(F + K)
                      if bin_head[b] in (allowed.get(c) or ()))
            for c in colors_list]
        if any(not a for a in allowed_bins):
            return None, None
    for combo in product(range(F + K), repeat=n):
        feeder_count = [0] * F
        ace_count = [0] * K
        ok = True
        for i, b in enumerate(combo):
            if allowed_bins is not None and b not in allowed_bins[i]:
                ok = False
                break
            if b < F:
                feeder_count[b] += 1
                if feeder_count[b] > 1:        # a feeder pins exactly one colour
                    ok = False
                    break
            else:
                ace_count[b - F] += 1
                if ace_count[b - F] > cap[b - F]:  # an ACE head's capacity
                    ok = False
                    break
        if not ok:
            continue

        c2b = {colors_list[i]: combo[i] for i in range(n)}
        if accept is not None and not accept(
                {c: bin_head[b] for c, b in c2b.items()}):
            continue

        # Layer-only swap mode: at most ONE colour per ACE head active per layer
        # (feeders are capacity-1 so distinct colours never collide on a feeder).
        if layer_color_sets is not None:
            conflict = False
            for lset in layer_color_sets:
                per_ace = {}
                for c in lset:
                    b = c2b.get(c)
                    if b is not None and b >= F:
                        per_ace[b] = per_ace.get(b, 0) + 1
                        if per_ace[b] > 1:
                            conflict = True
                            break
                if conflict:
                    break
            if conflict:
                continue

        # Swaps: per ACE head, count active-colour changes. The first load on
        # each ACE head is charged here too (the displayed count leaves it
        # out), so an all-pinned loadout correctly beats one that touches an
        # ACE for one colour. With bg info, swaps whose unload fits the released head's
        # parked window (>= BG_UNLOAD_MIN_WINDOW_MIN, bg-enabled head) are
        # charged the cheaper background cost.
        have_t = bool(event_times) and len(event_times) == len(events)
        bg_set = set(bg_heads or [])
        cur = {}
        released_r = {}   # ace bin -> R when its head parked (first release)
        prev_bin = None
        swaps = 0
        bg_ok = 0
        flush = 0.0
        for i, t in enumerate(events):
            b = c2b[t]
            r_now = event_times[i] if have_t else None
            if prev_bin is not None and prev_bin != b:
                released_r.setdefault(prev_bin, r_now)
            prev_bin = b
            if b < F:
                continue
            if cur.get(b) != t:
                swaps += 1
                if cur.get(b) is not None:      # not the first load
                    head = ace_sorted[b - F]
                    rr = released_r.get(b)
                    if (head in bg_set and rr is not None
                            and r_now is not None
                            and rr - r_now >= BG_UNLOAD_MIN_WINDOW_MIN):
                        bg_ok += 1
                    # Colour objective: the slicer's own contamination
                    # model - same-nozzle transition volume (mm3). Pinned
                    # colours and cross-head switches cost nothing (own
                    # nozzle); the first load purges no old colour.
                    if flush_matrix is not None:
                        p_t = cur.get(b)
                        if (0 <= p_t < len(flush_matrix)
                                and 0 <= t < len(flush_matrix)):
                            flush += flush_matrix[p_t][t]
                cur[b] = t
            released_r.pop(b, None)             # arrival consumes the release

        pins = sum(1 for b in combo if b < F)
        # Lowest print-stall cost first; then fewest swaps, fewest feeders.
        # objective='color' (needs flush_matrix): lowest same-nozzle flush
        # volume first - light/sensitive colours get pinned, expensive
        # pairs land on head boundaries; time cost stays the tiebreak.
        cost = ((swaps - bg_ok) * BG_SWAP_COST_INLINE_S
                + bg_ok * BG_SWAP_COST_BG_S)
        if objective == 'color' and flush_matrix is not None:
            key = (flush, cost, swaps, pins)
        else:
            key = (cost, swaps, pins)
        if best_key is None or key < best_key:
            best_key = key
            best_c2b = c2b

    if best_c2b is None:
        return None, None

    # Map the abstract bins to concrete output entries, in first-use order so the
    # proposed loadout reads in print order: feeder bins -> feeder_heads, each
    # ACE head's colours -> one slot each (slots 0..S-1 per head).
    feeder_bin_to_head = {}
    next_feeder = 0
    ace_color_to_slot = {}       # {(ace_head, color): slot}
    ace_next_slot = {}           # {ace_head: next free slot}
    assignment = {}
    for t in events:
        if t in assignment:
            continue
        b = best_c2b[t]
        if b >= F:
            head = ace_sorted[b - F]
            slot = ace_color_to_slot.get((head, t))
            if slot is None:
                slot = ace_next_slot.get(head, 0)
                ace_color_to_slot[(head, t)] = slot
                ace_next_slot[head] = slot + 1
            if isinstance(topology, MultiTopology):
                # multi: a head's k-th colour sits in slot <head> of the
                # k-th ACE (slot N of every ACE feeds head N).
                assignment[t] = {'kind': 'ace', 'head': head,
                                 'ace': slot, 'slot': head,
                                 'tier': 'optimize'}
            else:
                assignment[t] = {'kind': 'ace', 'head': head,
                                 'ace': int(ace_num_of_head.get(head, head)),
                                 'slot': slot, 'tier': 'optimize'}
        else:
            head = feeder_bin_to_head.get(b)
            if head is None and allowed is not None:
                head = feeders_sorted[b]
                feeder_bin_to_head[b] = head
            if head is None:
                head = feeders_sorted[next_feeder]
                feeder_bin_to_head[b] = head
                next_feeder += 1
            assignment[t] = {'kind': 'pin', 'head': head, 'tier': 'optimize'}

    return assignment, head_mode_swap_count(events, assignment)

# Cushion when NO explicit un-retract follows a toolchange (the slicer
# refills distributed over the wipe strokes instead - SnOrca layer 0): hand
# the head over nearly full, like stock's freshly-primed arrival (the stock
# preextrude ends -0.5), so the colour's first tower block doesn't start
# ~10mm lean. Big enough to survive the short return travel without drool.
ANTI_OOZE_NO_UNRETRACT = 1.0

# Background-unload look-ahead window (minutes of print time the released
# head stays parked, from the slicer's M73 R=<remaining minutes> lines).
# The FULL bg unload needs ~90s (heat ~30 + cold-pull ~20 +
# bulk ~40), but a PARTIAL run already pays: once heat+pull are done and
# the pick lands in the bulk phase, the engine does NOT abort - the
# arrival swap waits only the bulk remainder (<=~40s, picked nozzle is
# empty = no ooze) and skips the whole inline heat+INNER (~50s net win).
# M73 R has 1-minute granularity: delta>=2 GUARANTEES >=~1 real minute
# ("reaches the bulk" = heat+pull done, pick mid-bulk only WAITS); a
# delta of 1 is a lottery (real window ~5s..2min). Threshold 1 stamps
# everything except same-minute returns - a missed attempt costs ~nothing
# (the QUIET abort
# in HEAT/PULL donates its preheat to the inline swap, ~20s faster), it
# only adds sub-minute abort noise. Raise back to 2 (the smallest
# guarantee-based value) if that noise turns out to annoy in practice.
# Below the threshold the pick lands in HEAT/PULL and the engine aborts.
# Files without M73 stamp unconditionally (engine aborts stay the safety
# net).
# 0 since the arrival waits for the cold pull (ACE_BG_WAIT): a short
# window then costs at most the inline swap it replaces, so every tool
# change on a bg head is stamped.
BG_UNLOAD_MIN_WINDOW_MIN = 0
# Below this window (minutes, M73 resolution) a stamped swap loads only as
# far as the toolhead sensor (LOAD=transport): the unload and the bowden
# feed fit a short stay, the grip and the ~25 s prime do not, and a prime
# the pick cuts short leaves the arrival to finish it anyway. From here on
# the full background load. Files without M73 stamp the full load, as
# before. 0 (the default) turns the downgrade off: ACE_BG_WAIT decides at
# runtime whether the arrival waits for or aborts a bg swap, so the
# preflight does not guess from the window. Raise it (e.g. 2) to stamp
# LOAD=transport on short parked windows.
BG_FULL_LOAD_MIN_WINDOW_MIN = 0

# Bg-aware loadout scoring (compute_head_mode_optimize) + report estimate
# (head_mode_bg_stats). Measured stall per swap on a real print: a full
# inline swap 146 s, a background swap 56 s. Most background swaps end
# staged (the unload and the feed ran parked, the arrival still loads
# inline); a fully completed one is cheaper, but too rare to plan on.
# The report's saved_s uses the difference (~90 s per bg-ok swap).
BG_SWAP_COST_INLINE_S = 146
BG_SWAP_COST_BG_S = 56
BG_UNLOAD_INLINE_SAVING_S = BG_SWAP_COST_INLINE_S - BG_SWAP_COST_BG_S

# --------------------------------------------------------------------------
# Swap timeline for the preflight estimate
# --------------------------------------------------------------------------
# swap_cost.SwapCostModel is optional: with no model the timeline falls back
# to the constants above, and an older installed swap_cost.py simply yields
# a smaller estimate rather than failing a preflight.

def _model_cost(cost_model, kind, ace=None, slot=None):
    """Seconds for one swap of `kind`, model-first, constants otherwise."""
    if cost_model is not None:
        try:
            return float(cost_model.swap_seconds(kind, ace=ace, slot=slot))
        except Exception:
            pass
    if kind == 'head_change':
        return 4.2
    return float(BG_SWAP_COST_BG_S if kind == 'cross_ace_bg'
                 else BG_SWAP_COST_INLINE_S)


def _lower_load_mode(configured, requested):
    """The lighter of two background load modes ('full' > 'transport' >
    'none'): a stamp's LOAD= may only lower the configured one."""
    rank = {'none': 0, 'transport': 1, 'full': 2}
    return min(configured, requested, key=lambda m: rank.get(m, 2))


def _model_bg_cost(cost_model, ace, slot, window_min, load_mode='full'):
    """Seconds a background swap leaves on the critical path given its
    parked window: the handover, plus whatever the window was too short to
    hide, plus what a lighter background load leaves to the arrival. Falls
    back to the flat constant without a (new enough) model."""
    fn = getattr(cost_model, 'bg_swap_seconds', None)
    if fn is not None:
        try:
            return float(fn(ace=ace, slot=slot, window_min=window_min,
                            load_mode=load_mode))
        except TypeError:
            # a model from before load modes: the full-load cost
            try:
                return float(fn(ace=ace, slot=slot, window_min=window_min))
            except Exception:
                pass
        except Exception:
            pass
    return _model_cost(cost_model, 'cross_ace_bg', ace, slot)


def _model_purge_mm(cost_model, flush_matrix, from_t, to_t):
    """Millimetres to purge for one swap - the same number the rewrite
    stamps (see _matrix_purge_mm), resolved through the cost model so the
    estimate never shows a different purge than the engine extrudes."""
    if cost_model is None:
        return 0.0
    try:
        return float(cost_model.resolve_swap_purge_mm(
            stamp_mm=_matrix_purge_mm(flush_matrix, from_t, to_t)))
    except Exception:
        return 0.0


def build_swap_timeline(events, assignment, event_times=None, bg_heads=None,
                        cost_model=None, flush_matrix=None,
                        bg_purge_inline=False, copies=None,
                        bg_load_mode=None):
    """Per-toolchange trace of what the plan costs and why.

    One entry per toolchange:
      {i, t, from_t, head, ace, slot, kind, window_min, seconds, purge_mm,
       purge_inline, note}
    where `kind` is one of swap_cost.SWAP_KINDS. A toolchange that needs no
    filament change (onto a pinned feeder, or onto a head that already holds
    the right filament) is a 'head_change': only the pick and park, no
    purge. `flush_matrix` is the
    stamp-basis matrix (parse_flush_matrix_raw*): with it `purge_mm` is the
    stamp the engine will write for that (from_t, to_t) pair. With `copies`
    (colour copies on several heads, see detect_color_copies) the head of
    each event is the per-event choice of simulate_dynamic_swaps, the same
    one the rewriter makes.

    `bg_purge_inline` marks background swaps whose flush happens inline
    anyway (the background load is disabled, so the arrival loads inline).
    `bg_load_mode` ('full' | 'transport' | 'none', [ace_bg_swap]
    load_enabled) says how much of the load the engine does in the
    background: a lighter mode leaves the heat, grip, prime (and for 'none'
    the whole feed) to the arrival, so the swap costs more. A window shorter
    than BG_FULL_LOAD_MIN_WINDOW_MIN is stamped LOAD=transport by the
    rewrite, and is costed the same way. Each background entry names the
    mode it was costed with ('load_mode'); without `bg_load_mode` nothing
    changes (the old numbers).
    Returns [] rather than raising on anything it cannot classify: an
    estimate is never worth failing a preflight over.
    """
    bg_set = set(bg_heads or [])
    events = list(events or [])
    have_t = bool(event_times) and len(event_times) == len(events)

    head_key = {}        # head -> (ace, slot) currently loaded
    head_color = {}      # head -> the T last loaded there
    last_use = {}        # head -> index of its last event
    out = []
    chosen = None
    if copies:
        chosen = simulate_dynamic_swaps(
            events, _targets_with_copies(assignment, copies), bg_heads)[1]

    def head_change(i, t, e, note):
        return {
            'i': i, 't': t, 'from_t': head_color.get(e.get('head')),
            'head': e.get('head'), 'ace': e.get('ace'), 'slot': e.get('slot'),
            'kind': 'head_change', 'window_min': None,
            'seconds': round(_model_cost(cost_model, 'head_change'), 1),
            'purge_mm': 0.0, 'purge_inline': False, 'note': note}

    for i, t in enumerate(events):
        e = chosen[i] if chosen else (assignment or {}).get(t)
        if not e:
            continue
        if e.get('kind') == 'pin':
            out.append(head_change(i, t, e, 'pinned feeder'))
            continue
        if e.get('kind') != 'ace':
            continue
        head = e.get('head')
        key = (e.get('ace'), e.get('slot'))
        prev_key = head_key.get(head)
        if prev_key == key:
            out.append(head_change(i, t, e, 'head already holds it'))
            last_use[head] = i
            head_color[head] = t
            continue

        from_t = head_color.get(head)
        window = None
        if have_t:
            j = last_use.get(head)
            a = event_times[0 if j is None else j + 1]
            b = event_times[i]
            if a is not None and b is not None:
                window = a - b

        if prev_key is None:
            kind = 'first_load'
            note = 'first load of head %s' % head
        else:
            # Same rule as the rewrite's bg stamp: a bg-enabled head swaps
            # in the background when its parked window reaches
            # BG_UNLOAD_MIN_WINDOW_MIN, or when no M73 time is known (the
            # engine's abort is the safety net there).
            if head in bg_set and (window is None
                                   or window >= BG_UNLOAD_MIN_WINDOW_MIN):
                kind = 'cross_ace_bg'
                note = ('preloaded in the background (%.1f min window)'
                        % window if window is not None else
                        'background swap, window unknown (no M73 time)')
                if bg_load_mode is not None:
                    load_mode = bg_load_mode
                    if (window is not None
                            and window < BG_FULL_LOAD_MIN_WINDOW_MIN):
                        # the rewrite stamps LOAD=transport on a short stay
                        load_mode = _lower_load_mode(load_mode, 'transport')
                        if load_mode != bg_load_mode:
                            note += ' - short window: staged at the sensor only'
                    if load_mode == 'transport':
                        note += ' - the arrival heats, grips and primes'
                    elif load_mode == 'none':
                        note += (' - the arrival loads inline')
            elif prev_key[0] == key[0]:
                kind = 'same_ace'
                note = 'same ACE, different slot'
            else:
                kind = 'cross_ace_inline'
                note = ('no window before use - degrades to inline'
                        if head in bg_set else 'inline swap')

        ev_mode = (load_mode if kind == 'cross_ace_bg'
                   and bg_load_mode is not None else None)
        purge_inline = bool(kind == 'cross_ace_bg' and (
            bg_purge_inline if ev_mode is None else ev_mode != 'full'))
        out.append({
            'i': i, 't': t, 'from_t': from_t, 'head': head,
            'ace': e.get('ace'), 'slot': e.get('slot'), 'kind': kind,
            'window_min': (round(window, 2) if window is not None else None),
            'seconds': round(
                _model_bg_cost(cost_model, e.get('ace'), e.get('slot'),
                               window, ev_mode or 'full')
                if kind == 'cross_ace_bg' else
                _model_cost(cost_model, kind, e.get('ace'), e.get('slot')),
                1),
            'purge_mm': round(_model_purge_mm(
                cost_model, flush_matrix, from_t, t), 1),
            'purge_inline': purge_inline,
            'load_mode': ev_mode,
            'note': note})

        head_key[head] = key
        head_color[head] = t
        last_use[head] = i
    return out

# [PROTOTYPE] Background the initial-load phase. The auto-load
# block loads every initial ACE head sequentially inline (~90s each). With
# this on, every SECOND initial head (that is bg-enabled) is stamped as a
# leading ACE_BG_SWAP so it loads in the BACKGROUND while the previous head
# loads inline - pairs (h0 inline || h1 bg), (h2 inline || h3 bg), ~halving
# the start phase. Reuses the full bg-swap (unload-if-already-loaded + load
# + pick-check verify at first arrival) and the proven inline||bg
# concurrency. Two heaters at once is not a new risk: every mid-print bg
# swap already heats the parked head to load temp while the active head
# prints - the start phase is the same, just earlier.
BG_INITIAL_LOAD = True

# PER-PAIR PURGE (flush-matrix wiring): the
# inline flush is a flat top-up (stock 80mm) ON TOP of the wipe tower,
# which already purges the slicer's matrix-sized volume per colour pair -
# so the flat 80 heavily over-purges cheap pairs (white->dark needs
# 256mm3, we add 192mm3 more) while adding little for the expensive ones.
# Flush TIME is length-dependent: 80mm = 28.2s, 120mm = 34.85s measured
# = 0.166 s/mm + ~15s fixed choreography -> per-pair sizing saves time AND
# filament (on a long multi-colour print ~110g + ~1.5-2h). The rewriters stamp ACE_SET_PURGE LENGTH=<mm> before each
# emitted swap: our top-up = clamp(pair_mm * FRAC, MIN, MAX) with
# pair_mm = matrix_mm3 / 2.405 (1.75mm filament). The floor keeps the
# melt-zone clear + flow-verify function; the tower still does the real
# transition purge. bg swaps get the value as a PURGE= parameter on the
# ACE_BG_SWAP line instead - the bg prime reads get_purge_length MINUTES
# later (async greenlet), a global override stamped in gcode order would
# race with later inline stamps. No matrix in the file -> no stamps, old
# behaviour (slicer-authored swap lines also pass through unstamped). inject_auto_load stamps ACE_SET_PURGE RESET=1 at
# the block top so every processed print starts override-free.
# Processing-format version, stamped as "; multiACE processed: format=N"
# into the auto-load block. Re-processing an already-processed file is
# REFUSED by the preflight (pass 2 reads
# pass 1's "skipped" comments as unpaired bare Ts and invents wrong-slot
# swap-backs; the ACE_SET_PURGE stamps add a second trip hazard). A clean
# un-process is impossible - dropped preextrude lines and remapped
# M104/M109 targets are unrecoverable - so the answer is "upload the
# original slicer export". Files from builds BEFORE this constant carry
# only the auto-load marker (no format=) and are refused as "unknown older
# version". Bump on emitted-format changes.
# 2: standby temperatures that would cool the printing head are dropped
# instead of remapped (see scan_cooling_standbys). 3: purge stamps sized
# from the RAW flush matrix. 4: flush_multiplier inherited upward only.
# 5: the start tool's (ace, slot) is written after the pre-body T
# (START_TOOL_MARK) so a file whose body has no tool change still gets an
# auto-load block.
# 6: stamped ACE_BG_WAIT arrival holds before toolchanges.
# 7: flush_multiplier applied in both directions to the purge stamps.
# 8: ACE_BG_SWAP LOAD=transport on short parked windows.
# 9: multi files can carry ACE_BG_SWAP stamps (lane-concurrent units).
# 10: a cooldown of the printing head is dropped when the next toolchange
# stays on that head (scan_cooling_standbys).
# 11: the start tool's prime in the auto-load block carries TEMP=.
# 12: the same-head cooldown rule runs in the print body only; the start
# G-code keeps its cooldowns before cleaning, homing and probing.
# 13: multi: a start G-code pre-extrude ahead of the auto-load block moves
# behind the loads (it primed a head the block had not loaded yet).
# 14: a background swap for a cutter head gets ACE_CUT_HEAD before the
#     T that releases the head.
# 15: the file carries what it takes to restore the slicer export (inline
#     restore marks, RESTORE_* below), so it can be processed again.
PP_FORMAT_VERSION = 15

# Written by both rewrites right after the pre-body tool select. A one-colour
# export has no tool change in the body (Orca writes no change_filament_gcode
# then), so this is the only place the start tool's ACE slot survives into
# inject_auto_load_to_file.
START_TOOL_MARK = '; multiACE start tool: HEAD=%d ACE=%d SLOT=%d\n'
# Temperature of the start tool's prime in the auto-load block: the head's
# last heater target before the block, or (when that is only a preheat below
# BLOCK_PRIME_MIN_TEMP) its first target at or above it after the block; BLOCK_PRIME_DEFAULT_TEMP (stock's own
# fallback) when the file names none.
BLOCK_PRIME_MIN_TEMP = 180.0
BLOCK_PRIME_DEFAULT_TEMP = 220.0

START_TOOL_RE = re.compile(
    r'^;\s*multiACE start tool: HEAD=(\d+) ACE=(\d+) SLOT=(\d+)')

# --------------------------------------------------------------------------
# Restorable output. Every streaming pass writes its file through
# _journal_io; the journal records which input line each output line carries.
# The passes keep reading and writing clean gcode. Only at the very end the
# marks go into the finished file:
#   <line> ;MA+            an inserted line, dropped on restore
#   <line> ;MA~ <orig>...  an output line that carries the original line(s)
#                          (a replaced line, or lines a pass dropped)
#   <line>                 an unchanged original line
# plus a trailer line with the sha1 of the original text. Klipper ignores
# everything after ';', so printing is unchanged. restore_original_to_file
# rebuilds the export and checks it against the sha1.
# --------------------------------------------------------------------------
RESTORE_INS = ' ;MA+'
RESTORE_ORIG = ' ;MA~ '
RESTORE_TRAILER = '; multiACE original:'
_RESTORE_TRAILER_RE = re.compile(
    r'^; multiACE original: sha1=([0-9a-f]{40}) lines=(\d+) nl=([01])')

try:
    import threading as _threading
    _JLOCAL = _threading.local()
except Exception:            # no threads (Pyodide): a plain namespace
    class _JLocal(object):
        pass
    _JLOCAL = _JLocal()


class _PassJournal(object):
    """One streaming pass: per output line, which input line(s) it carries.
    car[j] >= 0: that input line; -1: none (inserted); -2: several, listed in
    extra[j]. Arrays keep it at a few bytes per line on the printer."""

    def __init__(self, fin, fout):
        from array import array
        self._fin = fin
        self._fout = fout
        self.in_name = getattr(fin, 'name', None)
        self.out_name = getattr(fout, 'name', None)
        self.car = array('l')
        self.extra = {}
        self.eof = []
        self._buf = ''
        self._cur = -1
        self._cur_text = None
        self._win = []           # (output index, text) written in the window
        self._pending = []       # earlier inputs with no output yet
        self._open_j = None      # a line already counted, still unterminated
        self._closed = False

    def _add(self, j, idxs):
        """Append input indices to output line j, keeping them in order."""
        v = self.car[j]
        have = [] if v == -1 else ([v] if v >= 0 else self.extra[j])
        allx = have + list(idxs)
        if not allx:
            return
        if len(allx) == 1:
            self.car[j] = allx[0]
            self.extra.pop(j, None)
        else:
            self.car[j] = -2
            self.extra[j] = allx

    def __iter__(self):
        close = self._close_window
        for line in self._fin:
            if self._cur_text is not None:
                close()
            self._cur += 1
            self._cur_text = line
            yield line
        close()

    def _close_window(self):
        if self._cur_text is None:
            return
        if self._buf and self._open_j is None:
            # an unterminated line written in this window belongs to it
            self._line_out(self._buf)
            self._open_j = len(self.car) - 1
        cur, text = self._cur, self._cur_text
        self._cur_text = None
        win, self._win = self._win, []
        if not win:
            self._pending.append(cur)
            return
        if len(win) == 1 and not self._pending and self.car[win[0][0]] == -1:
            self.car[win[0][0]] = cur          # the common case
            return
        pick = win[0][0]
        for j, t in win:
            if t == text:
                pick = j
                break
        first = win[0][0]
        if pick == first:
            self._add(first, self._pending + [cur])
        else:
            if self._pending:
                self._add(first, self._pending)
            self._add(pick, [cur])
        self._pending = []

    def write(self, s):
        self._fout.write(s)
        if (not self._buf and s and s[-1] == '\n'
                and s.find('\n') == len(s) - 1):
            # the common case: exactly one whole line
            self.car.append(-1)
            if self._cur_text is not None:
                self._win.append((len(self.car) - 1, s))
            return len(s)
        self._buf += s
        while True:
            k = self._buf.find('\n')
            if k < 0:
                break
            if self._open_j is not None:
                self._open_j = None      # counted when its window closed
            else:
                self._line_out(self._buf[:k + 1])
            self._buf = self._buf[k + 1:]
        return len(s)

    def _line_out(self, text):
        self.car.append(-1)
        if self._cur_text is not None:
            self._win.append((len(self.car) - 1, text))

    def writelines(self, lines):
        for l in lines:
            self.write(l)

    def finish(self):
        if self._closed:
            return
        self._closed = True
        if self._buf and self._open_j is None:
            self._line_out(self._buf)
        self._buf = ''
        self._close_window()
        self.eof = list(self._pending)
        self._pending = []

    def src(self, j):
        v = self.car[j]
        return [] if v == -1 else ([v] if v >= 0 else self.extra[j])

    def __getattr__(self, name):
        return getattr(self._fout, name)


class RestoreJournal(object):
    """Collects the passes of one preflight run (see _journal_io)."""

    def __init__(self):
        self.passes = []
        self.failed = None

    def run(self, fn, *args, **kwargs):
        """Call fn with this journal active in the current thread."""
        prev = getattr(_JLOCAL, 'journal', None)
        _JLOCAL.journal = self
        try:
            return fn(*args, **kwargs)
        finally:
            for p in self.passes:
                p.finish()
            _JLOCAL.journal = prev

    def new_pass(self, fin, fout):
        for p in self.passes:
            p.finish()
        p = _PassJournal(fin, fout)
        self.passes.append(p)
        return p, p

    def _chain(self, src_path, final_path):
        """The passes from src_path to final_path, in recording order. The
        temp files ping-pong (a, b, a), so the chain follows the order the
        passes ran in, not the file names alone."""
        def _same(x, y):
            try:
                return os.path.abspath(str(x)) == os.path.abspath(str(y))
            except Exception:
                return False
        start = None
        for k, p in enumerate(self.passes):
            if _same(p.in_name, src_path):
                start = k
        if start is None:
            return None
        chain = [self.passes[start]]
        for p in self.passes[start + 1:]:
            if _same(p.in_name, chain[-1].out_name):
                chain.append(p)
        while chain and not _same(chain[-1].out_name, final_path):
            chain.pop()
        return chain or None

    def compose(self, src_path, final_path):
        """The last pass of the chain, re-pointed at the ORIGINAL lines
        (car/extra/eof as in _PassJournal), or None when the passes do not
        chain from src_path to final_path."""
        from array import array
        chain = self._chain(src_path, final_path)
        if not chain:
            return None
        car, extra, eof = chain[0].car, dict(chain[0].extra), list(chain[0].eof)

        def _src(i):
            v = car[i]
            return [] if v == -1 else ([v] if v >= 0 else extra[i])

        for p in chain[1:]:
            ncar, nextra = array('l'), {}
            for j in range(len(p.car)):
                v = p.car[j]
                if v == -1:
                    ncar.append(-1)
                    continue
                if v >= 0:
                    w = car[v]
                    ncar.append(w)
                    if w == -2:
                        nextra[len(ncar) - 1] = extra[v]
                    continue
                acc = []
                for i in p.extra[j]:
                    acc.extend(_src(i))
                if not acc:
                    ncar.append(-1)
                elif len(acc) == 1:
                    ncar.append(acc[0])
                else:
                    ncar.append(-2)
                    nextra[len(ncar) - 1] = acc
            tail = []
            for i in p.eof:
                tail.extend(_src(i))
            car, extra, eof = ncar, nextra, tail + eof
        return car, extra, eof

    def finish(self, src_path, final_path, out_path):
        """Write final_path with restore marks to out_path. True on success;
        False leaves out_path unwritten (the caller keeps final_path)."""
        try:
            if self._finish(src_path, final_path, out_path):
                return True
        except Exception as e:
            self.failed = 'restore marks: %s' % e
        try:
            os.remove(str(out_path))
        except OSError:
            pass
        return False

    def _finish(self, src_path, final_path, out_path):
        import hashlib
        comp = self.compose(src_path, final_path)
        if comp is None:
            self.failed = 'passes do not chain'
            return False
        car, extra, eof = comp
        h = hashlib.sha1()
        nl = 1
        n_orig = 0
        with open(str(src_path), 'r', encoding='utf-8', errors='replace') as fo, \
             open(str(final_path), 'r', encoding='utf-8', errors='replace') as ff, \
             open(str(out_path), 'w', encoding='utf-8') as fw:
            want = 0
            orig_it = iter(fo)

            def _next_orig(idx):
                nonlocal want, nl, n_orig
                if idx != want:
                    raise ValueError('original lines out of order (%d/%d)'
                                     % (idx, want))
                o = next(orig_it)
                want += 1
                n_orig += 1
                h.update(o.encode('utf-8'))
                nl = 1 if o.endswith('\n') else 0
                o = o[:-1] if o.endswith('\n') else o
                if (RESTORE_ORIG.strip() in o or RESTORE_INS.strip() in o):
                    raise ValueError('original holds a restore mark')
                return o

            n_out = 0
            for j, line in enumerate(ff):
                n_out = j + 1
                if j >= len(car):
                    raise ValueError('more output lines than recorded')
                text = line[:-1] if line.endswith('\n') else line
                if (RESTORE_ORIG.strip() in text
                        or RESTORE_INS.strip() in text):
                    raise ValueError('output holds a restore mark')
                v = car[j]
                idxs = [] if v == -1 else ([v] if v >= 0 else extra[j])
                origs = [_next_orig(i) for i in idxs]
                if not origs:
                    fw.write(text + RESTORE_INS + '\n')
                elif len(origs) == 1 and origs[0] == text:
                    fw.write(text + '\n')
                else:
                    fw.write(text + ''.join(RESTORE_ORIG + o for o in origs)
                             + '\n')
            if n_out != len(car):
                raise ValueError('fewer output lines than recorded')
            for i in eof:
                fw.write(RESTORE_ORIG + _next_orig(i) + '\n')
            # anything the journal never saw (should not happen)
            for _rest in orig_it:
                raise ValueError('original lines not carried')
            fw.write('%s sha1=%s lines=%d nl=%d%s\n'
                     % (RESTORE_TRAILER, h.hexdigest(), n_orig, nl,
                        RESTORE_INS))
        return True


def _journal_io(fin, fout):
    """(fin, fout) for a streaming pass: the journal's wrappers when a
    RestoreJournal runs in this thread, else the files themselves."""
    j = getattr(_JLOCAL, 'journal', None)
    if j is None:
        return fin, fout
    return j.new_pass(fin, fout)


def has_restore_info(path):
    """True when a processed file carries the restore trailer."""
    try:
        with open(str(path), 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 4096))
            tail = f.read().decode('utf-8', errors='replace')
    except OSError:
        return False
    return RESTORE_TRAILER in tail


def restore_original_to_file(in_path, out_path):
    """Rebuild the slicer export from a processed file with restore marks.
    Returns (True, None) when out_path holds the export, checked against the
    sha1 in the trailer, else (False, reason) and out_path is left alone or
    removed."""
    import hashlib
    tmp = str(out_path) + '.part'
    try:
        h = hashlib.sha1()
        n = 0
        trailer = None
        last = None
        with open(str(in_path), 'r', encoding='utf-8', errors='replace') as fi, \
             open(tmp, 'w', encoding='utf-8') as fw:
            def _emit(o):
                nonlocal n, last
                if last is not None:
                    fw.write(last + '\n')
                    h.update((last + '\n').encode('utf-8'))
                last = o
                n += 1
            for line in fi:
                text = line[:-1] if line.endswith('\n') else line
                if text.startswith(RESTORE_TRAILER):
                    trailer = _RESTORE_TRAILER_RE.match(text)
                    continue
                if text.endswith(RESTORE_INS):
                    continue
                k = text.find(RESTORE_ORIG)
                if k >= 0:
                    for o in text[k + len(RESTORE_ORIG):].split(RESTORE_ORIG):
                        _emit(o)
                    continue
                _emit(text)
            if trailer is None:
                raise ValueError('no restore information in this file')
            if last is not None:
                tail = last + ('\n' if trailer.group(3) == '1' else '')
                fw.write(tail)
                h.update(tail.encode('utf-8'))
        if n != int(trailer.group(2)):
            raise ValueError('line count does not match (%d of %s)'
                             % (n, trailer.group(2)))
        if h.hexdigest() != trailer.group(1):
            raise ValueError('checksum does not match')
        os.replace(tmp, str(out_path))
        return True, None
    except Exception as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False, str(e)


def detect_processed(text):
    """(processed: bool, fmt: int|None) for a gcode HEAD chunk or plan
    proxy: fmt is the stamped PP_FORMAT_VERSION, None = processed by a
    pre-versioning build (only the auto-load marker present)."""
    m = re.search(r'^;\s*multiACE processed:\s*format=(\d+)', text, re.M)
    if m:
        return True, int(m.group(1))
    if re.search(r'^;\s*multiACE auto-load:', text, re.M):
        return True, None
    return False, None

# The printer refuses to extrude below min_extrude_temp (170 on the U1), so a
# target under it on the head that is about to PRINT is never legitimate.
STANDBY_MIN_EXTRUDE_C = 170

def scan_cooling_standbys(in_path, head_of_tool, reasons=None):
    """Line numbers of M104/M109 lines that PROVABLY leave the printing head
    below min_extrude_temp - the ones the rewrite has to drop.

    Slicers with ooze prevention set every INACTIVE tool to a standby
    temperature (OrcaSlicer: nozzle_temperature + standby_temperature_delta,
    e.g. 240-150=90). Those lines address a slicer TOOL, and the remap
    collapses several tools onto one physical head - so a standby meant for a
    parked colour can land on the head that prints the next one.

    Most of them are HARMLESS and must be kept: a pre-toolchange cooldown
    parks its own head (the anti-ooze measure against dock drooling),
    and even after a collision the arriving tool's M109 overrides it one line
    later. A 6-colour Snapmaker Orca file with the same setting and two
    colours on one head has 831 of them and 0 of 1,024,850 extrusions below
    the limit. Dangerous is only the case where nothing re-heats before the
    head extrudes again: at an object start in print-by-object mode the
    slicer sets all OTHER tools to standby AFTER the change, and the head
    then cools through the limit mid-object (one field file: 144
    extrusions at target 90 instead of 245, an under-temp error).

    Telling those apart needs the forward view, not a per-line test, so this
    replays the file: track the active head and each head's target, and when
    an extruding move runs on a head whose target is below the limit, blame
    the line that set it.

    A second case is dropped as well: a pre-toolchange cooldown of the
    PRINTING head when the next toolchange stays on that same physical head
    (two slicer tools remapped onto one head, i.e. a swap). The head never
    parks there, so the cooldown only costs a re-heat wait after the swap.
    A standby for a head that is not printing is never touched by this
    rule: that head sits in its dock and the cooldown is its ooze guard.
    The rule runs in the print body only. The start G-code cools the head
    on purpose before cleaning, Z homing and bed probing and picks the same
    head again afterwards; those cooldowns stay.

    `reasons`, when given a dict, receives line number -> 'cold' (the head
    would extrude below the limit) or 'swap' (cooldown before a swap on the
    same head), so the rewriter can say why it dropped the line.

    Only lines that match one of the two cases get dropped, so a file
    without them comes out byte-identical.
    """
    danger = set()
    # Per head, the sub-limit setters that have NOT been superseded by a
    # re-heat. A list, not one line: an object start emits a standby for
    # every other tool, so several of them can land on the same head and
    # dropping only the last would leave the head cold anyway.
    cold_setters = {}
    target = {}         # head -> current target
    active = None
    t_re = re.compile(r'^T(\d{1,2})\s*$')
    m_re = re.compile(r'^M10[49]\b')
    # First pass: the head of every toolchange, in file order, so the main
    # pass can ask which head the NEXT toolchange picks.
    t_heads = []        # (line_no, head)
    with open(in_path, 'r', encoding='utf-8', errors='replace') as fin:
        for no, line in enumerate(fin):
            mt = t_re.match(line.split(';')[0].strip())
            if mt:
                h = head_of_tool(int(mt.group(1)))
                if h is not None:
                    t_heads.append((no, h))
    t_pos = 0
    body_start = _body_start_re(in_path)
    in_body = False
    swap_drops = set()
    with open(in_path, 'r', encoding='utf-8', errors='replace') as fin:
        for no, line in enumerate(fin):
            if not in_body and body_start.match(line.strip()):
                in_body = True
            code = line.split(';')[0].strip()
            if not code:
                continue
            mt = t_re.match(code)
            if mt:
                h = head_of_tool(int(mt.group(1)))
                if h is not None:
                    active = h
                continue
            if m_re.match(code):
                ms = re.search(r'\bS(\d+)', code)
                if ms is None:
                    continue
                mh = re.search(r'\bT(\d{1,2})', code)
                h = head_of_tool(int(mh.group(1))) if mh else active
                if h is None:
                    continue
                val = int(ms.group(1))
                # Cooldown of the printing head although the next
                # toolchange stays on it: drop it and keep the target the
                # head had, so the replay below sees what the head will
                # really hold.
                if in_body and h == active and val > 0:
                    prev = target.get(h)
                    cooling = ('cooldown' in line.lower()
                               or (prev is not None and val < prev))
                    if cooling:
                        while (t_pos < len(t_heads)
                               and t_heads[t_pos][0] <= no):
                            t_pos += 1
                        if (t_pos < len(t_heads)
                                and t_heads[t_pos][1] == h):
                            danger.add(no)
                            swap_drops.add(no)
                            continue
                target[h] = val
                if 0 < val < STANDBY_MIN_EXTRUDE_C:
                    cold_setters.setdefault(h, []).append(no)
                else:
                    # A re-heat (or a shutdown, which is never blamed)
                    # clears the debt: everything before it is overridden.
                    cold_setters[h] = []
                continue
            if code[:2] in ('G0', 'G1') and active is not None:
                me = re.search(r'\bE(-?[\d.]+)', code)
                if me is None:
                    continue
                try:
                    if float(me.group(1)) <= 0:
                        continue
                except ValueError:
                    continue
                tg = target.get(active)
                # S=0 is a shutdown, not a standby - never blamed.
                if tg is not None and 0 < tg < STANDBY_MIN_EXTRUDE_C:
                    danger.update(cold_setters.get(active, ()))
    if reasons is not None:
        for no in danger:
            reasons[no] = 'swap' if no in swap_drops else 'cold'
    return danger


def _dropped_standby_comment(stripped, reason):
    """Comment line that replaces a dropped M104/M109."""
    if reason == 'swap':
        return ('; multiACE dropped: %s  ; cooldown before a swap on the '
                'same head\n' % stripped.strip())
    return ('; multiACE dropped: %s  ; would cool the printing head below '
            '%d C\n' % (stripped.strip(), STANDBY_MIN_EXTRUDE_C))

PURGE_MATRIX_ENABLE = True
FILAMENT_MM3_PER_MM = 2.405
# Share of a pair's RAW matrix value our swap flush adds on top of the wipe
# tower. 0.45 comes from the measured failure point: black->red (433 mm3
# raw = 180 mm) washed at a 40 mm top-up while a fixed 80 mm was clean, so
# f >= 80/180 at multiplier 1. The file's flush_multiplier scales the stamps
# in both directions, like the tower purge it also scales. The floor is
# [ace] swap_purge_floor (the same minimum the engine applies), 40 mm while
# it is 0; set_purge_floor() hands it in before a rewrite.
PURGE_MATRIX_TOPUP_FRAC = 0.45
PURGE_MATRIX_MIN_MM = 40.
PURGE_MATRIX_MAX_MM = 150.
_purge_floor_mm = None


def set_purge_floor(mm):
    """Smallest per-pair stamp in mm from the printer's swap_purge_floor;
    0/None/invalid = PURGE_MATRIX_MIN_MM. A stamp never goes below 1 mm:
    ACE_SET_PURGE LENGTH=0 and ACE_BG_SWAP PURGE=0 both mean 'stock 80'."""
    global _purge_floor_mm
    try:
        mm = float(mm)
    except (TypeError, ValueError):
        mm = 0.
    _purge_floor_mm = max(1., mm) if mm > 0 else None

_FLUSH_MATRIX_RE = re.compile(
    r'^;?\s*flush_volumes_matrix\s*=\s*([0-9.,\s]+)$')
_FLUSH_MULT_RE = re.compile(
    r'^;?\s*flush_multiplier\s*=\s*([0-9.]+)')

def parse_flush_matrix(gcode):
    """Text variant of parse_flush_matrix_from_file: same contract, takes
    the gcode as a string (e.g. the preflight's filtered plan proxy - the
    flush_ lines are on its keep-list)."""
    raw = None
    mult = 1.0
    for line in gcode.splitlines():
        m = _FLUSH_MATRIX_RE.match(line.strip())
        if m:
            raw = m.group(1)
            continue
        m = _FLUSH_MULT_RE.match(line.strip())
        if m:
            try:
                mult = float(m.group(1))
            except ValueError:
                pass
    return _flush_matrix_build(raw, mult)

def parse_flush_matrix_from_file(in_path):
    """Scan the slicer config block for flush_volumes_matrix (mm3, row-major
    NxN, row = from-tool) and flush_multiplier. Returns the multiplied NxN
    matrix as a list of lists, or None when the file carries none. Last
    occurrence wins (header copies exist in some slicer exports)."""
    raw = None
    mult = 1.0
    try:
        with open(in_path, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                m = _FLUSH_MATRIX_RE.match(line.strip())
                if m:
                    raw = m.group(1)
                    continue
                m = _FLUSH_MULT_RE.match(line.strip())
                if m:
                    try:
                        mult = float(m.group(1))
                    except ValueError:
                        pass
    except OSError:
        return None
    return _flush_matrix_build(raw, mult)

def parse_flush_matrix_raw(gcode):
    """Text variant of parse_flush_matrix_raw_from_file (the preflight's
    plan proxy keeps the flush_ lines)."""
    raw = None
    mult = 1.0
    for line in gcode.splitlines():
        s = line.strip()
        m = _FLUSH_MATRIX_RE.match(s)
        if m:
            raw = m.group(1)
            continue
        m = _FLUSH_MULT_RE.match(s)
        if m:
            try:
                mult = float(m.group(1))
            except ValueError:
                mult = 1.0
    return _flush_matrix_build(raw, mult)

def parse_flush_matrix_raw_from_file(in_path):
    """The stamp basis: pair values with the file's flush_multiplier
    applied in both directions, so the slicer's multiplier sizes our flush
    the same way it sizes the tower purge. The result equals
    parse_flush_matrix_from_file; the separate name stays because
    preflight_core calls both (version-skew contract)."""
    raw = None
    mult = 1.0
    try:
        with open(in_path, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                m = _FLUSH_MATRIX_RE.match(line.strip())
                if m:
                    raw = m.group(1)
                    continue
                mm = _FLUSH_MULT_RE.match(line.strip())
                if mm:
                    try:
                        mult = float(mm.group(1))
                    except ValueError:
                        mult = 1.0
    except OSError:
        return None
    return _flush_matrix_build(raw, mult)

def _flush_matrix_build(raw, mult):
    if not raw:
        return None
    try:
        vals = [float(v) for v in raw.replace(' ', '').split(',') if v != '']
    except ValueError:
        return None
    n = int(round(len(vals) ** 0.5))
    if n < 2 or n * n != len(vals):
        return None
    # A non-positive multiplier is treated as 1.0, i.e. the matrix is used as
    # authored. Multiplying by it would zero EVERY pair, so every swap lands
    # on PURGE_MATRIX_MIN_MM - which is BELOW the stock 80 mm the engine used
    # before this feature existed, so the "improvement" would silently halve
    # the purge on every swap and invite colour bleed. Seen on a real file:
    # `flush_multiplier = 0` with a fully populated
    # matrix of 203-733 mm3, all 28 stamps came out at 40. Our value is a
    # TOP-UP on top of the wipe tower, so a multiplier that scales all flush
    # volumes to nothing is not a purge instruction - it is an unset field,
    # and it arrives that way from foreign profiles (this file came from
    # another user; the same slicer's own default export carries 1).
    if not mult or mult <= 0:
        mult = 1.0
    return [[vals[i * n + j] * mult for j in range(n)] for i in range(n)]

def _matrix_purge_mm(matrix, t_from, t_to):
    """Per-pair top-up flush length in mm, or None when the pair is
    unknown/identity (caller then emits no stamp -> engine default)."""
    if (matrix is None or t_from is None or t_to is None
            or t_from == t_to):
        return None
    if not (0 <= t_from < len(matrix) and 0 <= t_to < len(matrix)):
        return None
    pair_mm = matrix[t_from][t_to] / FILAMENT_MM3_PER_MM
    mm = pair_mm * PURGE_MATRIX_TOPUP_FRAC
    floor = _purge_floor_mm if _purge_floor_mm else PURGE_MATRIX_MIN_MM
    mm = max(floor, min(PURGE_MATRIX_MAX_MM, mm))
    return max(1, int(round(mm)))

# Explicit toolchange un-retract: a pure-E positive move (no X/Y/Z), e.g.
# "G1 E10 F1800" (SnOrca, layer 1+) - tolerate F before or after E.
_UNRETRACT_RE = re.compile(
    r'^G[01]\s+(?:F[0-9.]+\s+)?E([0-9.]+)(?:\s+F[0-9.]+)?\s*$')

def _scan_post_t_unretracts(in_path):
    """Map line_no of each bare T<n> line in the ORIGINAL file -> the explicit
    toolchange un-retract value that follows it (float), or None when none
    appears before the first extruding move (= the profile refills distributed
    in the wipe; SnOrca layer 0). The rewrite mirrors this value in the swap's
    ANTI_OOZE stamp: the swap's end-retract must equal exactly what the slicer
    pushes back, or the wipe starts lean (cushion too big) / the un-retract
    blobs into a fuller nozzle (cushion too small)."""
    bare_t = re.compile(r'^T(\d{1,2})\s*$')
    result = {}
    open_t = None
    dist = 0
    with open(in_path, 'r', encoding='utf-8', errors='replace') as fin:
        for line_no, line in enumerate(fin):
            stripped = line.strip()
            if bare_t.match(stripped):
                open_t = line_no
                dist = 0
                continue
            if open_t is None:
                continue
            dist += 1
            m = _UNRETRACT_RE.match(stripped)
            if m:
                try:
                    result[open_t] = float(m.group(1))
                except ValueError:
                    pass
                open_t = None
            elif _is_extruding_move(stripped) or dist > 300:
                open_t = None   # no explicit un-retract -> distributed refill
    return result

def _fmt_anti_ooze(v):
    s = ('%.2f' % v).rstrip('0').rstrip('.')
    return s or '0'

def _scan_body_tools(in_path):
    """Body toolchange sequence (bare T values after the first Change-Tool
    marker), for the background-unload look-ahead: when a head is RELEASED
    and its NEXT arrival needs a different (ace,slot), the rewrite stamps
    ACE_BG_UNLOAD HEAD=<h> QUIET=1 so the unload runs while other heads
    print. Same in_body semantics as the main rewrite loop.

    Returns (tools, times, line_nos): per body T also the slicer's
    remaining print time at that point (last M73 R=<minutes> BEFORE the
    T; None when the file carries no M73) and the raw 0-based line number
    of the T line - the same numbering _scan_post_t_unretracts keys on,
    so the bg-swap stamp can look up the FUTURE arrival's un-retract
    (its ANTI_OOZE contract)."""
    change_t = re.compile(r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*\d+')
    bare_t = re.compile(r'^T(\d{1,2})\s*$')
    m73_r = re.compile(r'^M73\b.*?\bR(\d+(?:\.\d+)?)')
    tools = []
    times = []
    line_nos = []
    last_r = None
    in_body = False
    body_start = _body_start_re(in_path)
    with open(in_path, 'r', encoding='utf-8', errors='replace') as fin:
        for line_no, line in enumerate(fin):
            stripped = line.rstrip('\r\n')
            mr = m73_r.match(stripped)
            if mr:
                last_r = float(mr.group(1))
                continue
            if not in_body and body_start.match(stripped):
                in_body = True
                continue
            m = bare_t.match(stripped)
            if m and in_body:
                tools.append(int(m.group(1)))
                times.append(last_r)
                line_nos.append(line_no)
    return tools, times, line_nos

def rewrite_head_mode_to_file(in_path, out_path, assignment, ace_head=None,
                              progress=None, pickup_cleaning=False,
                              copies=None, bg_heads=None, bg_stamps=True,
                              bg_units=None, cut_heads=None):
    """Streaming head-mode rewrite of the ORIGINAL slicer gcode. Each slicer
    T<n> is rewritten per `assignment` (compute_head_mode_layout):
      - 'pin' -> T<pin_head>                       (feeder head, no swap)
      - 'ace' -> T<entry head> + ACE_SWAP_HEAD HEAD=<head> ACE=a SLOT=s
                 (deduped per ACE head on consecutive same (ace,slot))
    Each 'ace' entry carries its OWN ACE head (one ACE per head), so the swap is
    emitted for that head and the loaded-slot state is tracked per head.
    M104/M109 T<n> and the pre-body tool selection are remapped to the assigned
    physical head (no swap). SM_PRINT_PREEXTRUDE_FILAMENT for an ACE colour is
    DROPPED (a real swap flushes anyway; per-swap primes stacked ooze drops on
    the tower and their SKIP_POS_RESTORE coupling knocked docked heads off);
    instead each ACE head gets ONE forced prime at its first
    body use, and the initial tool gets its prime from the auto-load block
    (inject_auto_load_to_file). For a pinned colour the line is remapped to the
    head (stock, un-forced; first one FORCE=1). No apply_remap step is needed -
    the assignment IS the remap. (`ace_head` is unused, kept for signature
    compatibility.) Returns (active_swaps, skipped_swaps).

    `copies` ({t: [extra 'ace' entries]}, detect_color_copies): a colour with
    a second spool on another head is placed PER EVENT by
    simulate_dynamic_swaps over the body sequence, and every lookup below
    (M104/preextrude head, the body T, the bg look-ahead) reads that plan
    by position instead of the static entry. No copies -> the plan is the
    static assignment at every position, byte-identical output.

    `bg_units` (multi topology): the MMUs a background swap may move - one
    unit feeds several heads there, so only lane-concurrent units qualify.
    A swap whose old or new unit is outside gets no ACE_BG_SWAP stamp.
    None = every unit (head mode, one MMU per head).

    `cut_heads` (heads with a filament cutter, [ace] unload_cut_heads): a
    background swap stamped for such a head gets an ACE_CUT_HEAD HEAD=h line
    BEFORE the T that releases it - the cut needs the head on the gantry."""
    cut_set = set(int(x) for x in (cut_heads or ()))

    def head_of(n):
        e = assignment.get(n)
        if not e:
            return None
        if e.get('kind') in ('pin', 'ace'):
            return e.get('head')
        return None

    def ace_entry_of(n):
        e = assignment.get(n)
        if e and e.get('kind') == 'ace':
            return (e['head'], e['ace'], e['slot'])
        return None

    m104_re    = re.compile(r'^M10[49]\b')
    preextr_re = re.compile(r'^SM_PRINT_PREEXTRUDE_FILAMENT INDEX=(\d{1,2})\b')
    change_t   = re.compile(r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*\d+')
    bare_t     = re.compile(r'^T(\d{1,2})\s*$')

    def fix_m104(line):
        def repl(m):
            h = head_of_next(int(m.group(1)))
            return 'T' + str(h if h is not None else int(m.group(1)) % 4)
        return re.sub(r'T(\d{1,2})', repl, line)

    in_body = False
    body_start = _body_start_re(in_path)
    # Head mode collapses every ACE colour onto ONE head, so it is if
    # anything more exposed to the standby collision than multi.
    standby_reasons = {}
    cooling_standbys = scan_cooling_standbys(in_path, head_of,
                                             standby_reasons)
    cur = {}        # {ace_head: (ace, slot)} currently loaded per ACE head
    cur_tool = {}   # {ace_head: slicer tool} for the per-pair purge stamp
    active = 0
    skipped = 0
    primed_ace = set()  # ACE heads with one forced first-use prime emitted
    primed_pin = set()  # pinned/feeder heads whose first prime was forced
    # Per-toolchange look-ahead: each swap is stamped ANTI_OOZE=<the explicit
    # un-retract that actually follows this T in the file> (scanned up front,
    # keyed by raw line_no), or ANTI_OOZE_NO_UNRETRACT when none follows
    # (distributed wipe refill, SnOrca layer 0 - a big cushion there left the
    # colour's FIRST tower block ~10mm lean; stock arrives freshly primed).
    post_t_unret = _scan_post_t_unretracts(in_path)
    # Per-pair purge sizing (PURGE_MATRIX_* const note). None = no matrix in
    # the file -> no stamps, engine default (old behaviour).
    flush_matrix = (parse_flush_matrix_raw_from_file(in_path)
                    if PURGE_MATRIX_ENABLE else None)
    # Background-unload look-ahead: body tool sequence + a moving index, so
    # each toolchange knows which head it RELEASES and whether that head's
    # next arrival needs a different slot -> ACE_BG_UNLOAD HEAD=h QUIET=1
    # stamped right after the arrival (the engine gates by its own per-head
    # open-dock config and skips QUIET requests harmlessly; on a printer
    # without the module the line is just an "Unknown command" echo).
    body_tools, body_times, body_lines = _scan_body_tools(in_path)
    bt_idx = 0
    plan = None
    bg_waiting_heads = set()
    if copies:
        # bg_heads = the same tie-break the preview simulated with, so the
        # stamped plan is the previewed one.
        _sw, plan = simulate_dynamic_swaps(
            body_tools, _targets_with_copies(assignment, copies), bg_heads)

    def ent_at(j):
        """The entry printing the j-th body event (planned, else static)."""
        if plan is not None and 0 <= j < len(plan) and plan[j] is not None:
            return plan[j]
        if 0 <= j < len(body_tools):
            return assignment.get(body_tools[j])
        return None

    def head_at(j):
        e = ent_at(j)
        return e.get('head') if e and e.get('kind') in ('pin', 'ace') else None

    def ace_entry_at(j):
        e = ent_at(j)
        if e and e.get('kind') == 'ace':
            return (e['head'], e['ace'], e['slot'])
        return None

    def next_body_idx(n, j):
        for i in range(max(j, 0), len(body_tools)):
            if body_tools[i] == n:
                return i
        return None

    def head_of_next(n):
        """Head that will print tool n at its NEXT body use (M104 preheat and
        preextrude lines precede that use); static when none is left."""
        if plan is None:
            return head_of(n)
        i = next_body_idx(n, bt_idx)
        return head_at(i) if i is not None else head_of(n)

    def ace_entry_next(n):
        if plan is None:
            return ace_entry_of(n)
        i = next_body_idx(n, bt_idx)
        return ace_entry_at(i) if i is not None else ace_entry_of(n)
    total = os.path.getsize(in_path) or 1
    seen = 0
    last_pr = 0

    with open(in_path, 'r', encoding='utf-8', errors='replace') as fin, \
         open(out_path, 'w', encoding='utf-8') as fout:
        fin, fout = _journal_io(fin, fout)
        for line_no, line in enumerate(fin):
            seen += len(line.encode('utf-8', errors='ignore'))
            stripped = line.rstrip('\r\n')

            if m104_re.match(stripped):
                if line_no in cooling_standbys:
                    fout.write(_dropped_standby_comment(
                        stripped, standby_reasons.get(line_no)))
                else:
                    fout.write(fix_m104(line))
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            mp = preextr_re.match(stripped)
            if mp:
                n = int(mp.group(1))
                ae = ace_entry_next(n)
                if ae is not None:
                    # ACE colour: DROP the slicer preextrude line entirely. A real
                    # swap already flushes (INNER_FLUSH + wipe) right before
                    # returning, so a per-swap prime only re-pressurises a clean
                    # nozzle and leaves it nearly unretracted (macro retract 0.5mm
                    # vs the swap's 10mm anti-ooze) -> ooze drops stacked on the
                    # tower from layer 2. The one prime an ACE
                    # head genuinely needs - first use after sitting in the dock
                    # since its auto-load - is emitted at the head's first body
                    # T-line below (primed_ace); the initial tool's prime is
                    # appended to the auto-load block by inject_auto_load_to_file.
                    last_pr = _emit_progress(progress, seen, total, last_pr)
                    continue
                h = head_of_next(n)
                if h is None:
                    fout.write(line)
                elif h not in primed_pin:
                    # Feeder/pinned head: one fixed colour, no swap. Force its
                    # FIRST prime (FORCE=1) so the upload/SD path isn't gated ->
                    # otherwise a half prime line on the feeder too. Later
                    # appearances of the same feeder colour keep the stock
                    # un-forced line (already primed).
                    primed_pin.add(h)
                    fout.write(
                        'SM_PRINT_PREEXTRUDE_FILAMENT INDEX=%d FORCE=1\n' % h)
                else:
                    fout.write('SM_PRINT_PREEXTRUDE_FILAMENT INDEX=%d\n' % h)
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            if not in_body and body_start.match(stripped):
                in_body = True

            mt = bare_t.match(stripped)
            if mt:
                n = int(mt.group(1))
                _is_body_ev = (in_body and bt_idx < len(body_tools)
                               and body_tools[bt_idx] == n)
                h = head_at(bt_idx) if _is_body_ev else head_of(n)
                if h is None:
                    fout.write(line)             # infeasible/unknown: leave as-is
                    # keep the bg-unload look-ahead pointer in sync (this
                    # tool is in body_tools too)
                    if (in_body and bt_idx < len(body_tools)
                            and body_tools[bt_idx] == n):
                        bt_idx += 1
                    last_pr = _emit_progress(progress, seen, total, last_pr)
                    continue
                if in_body and h in bg_waiting_heads:
                    fout.write('ACE_BG_WAIT HEAD=%d\n' % h)
                    bg_waiting_heads.discard(h)

                # Background-unload stamp for the head this toolchange just
                # RELEASED - BEFORE the arrival's own ACE_SWAP_HEAD:
                # the arrival swap takes ~90 s during which the released head is
                # already parked; stamping after it wasted that window on every
                # swapping arrival. Safe to run in parallel: strict 1:1 head↔ACE
                # means the released head's ACE, heater and trapq are
                # disjoint from the arrival's; the stamp sits after the full T
                # (park done), and _wait_bg_op still serializes a feed op that
                # targets the bg head itself. Runs for EVERY body T incl. pin
                # arrivals - the released head may be an ACE head either way:
                # its currently loaded slot is by definition the released
                # tool's own assignment; if the head's NEXT body arrival needs
                # a DIFFERENT slot, unload it now, in the background. Same slot
                # next time (or never used again) -> no stamp.
                # (Decided BEFORE the T is written: a cutter head needs its
                # ACE_CUT_HEAD line ahead of the T that parks it.)
                bg_lines = []
                cut_head = None
                if (in_body and bt_idx < len(body_tools)
                        and body_tools[bt_idx] == n):
                    # bg_stamps False = no ACE_BG_SWAP lines at all (multi
                    # topology without lane-concurrent units).
                    if bt_idx > 0 and bg_stamps:
                        rel_tool = body_tools[bt_idx - 1]
                        ae_rel = ace_entry_at(bt_idx - 1)
                        if (ae_rel is not None and rel_tool != n
                                and ae_rel[0] != head_at(bt_idx)):
                            loaded_now = (ae_rel[1], ae_rel[2])
                            nxt = None
                            nxt_j = None
                            for j in range(bt_idx + 1, len(body_tools)):
                                e2 = ace_entry_at(j)
                                if e2 is not None and e2[0] == ae_rel[0]:
                                    nxt = (e2[1], e2[2])
                                    nxt_j = j
                                    break
                            if (nxt is not None and nxt != loaded_now
                                    and bg_units is not None
                                    and not (loaded_now[0] in bg_units
                                             and nxt[0] in bg_units)):
                                # Multi: a unit that cannot move one lane
                                # while another feeds stays inline.
                                bg_lines.append(
                                    '; multiACE bg-swap HEAD=%d skipped: '
                                    'MMU %d -> MMU %d not lane-concurrent\n'
                                    % (ae_rel[0], loaded_now[0] + 1,
                                       nxt[0] + 1))
                            elif nxt is not None and nxt != loaded_now:
                                # M73 window look-ahead: only stamp when the
                                # released head stays parked long enough (see
                                # BG_UNLOAD_MIN_WINDOW_MIN; the overlap with
                                # the arrival swap comes on top of the M73
                                # window, so this stays conservative).
                                r_now = body_times[bt_idx]
                                r_nxt = body_times[nxt_j]
                                window = None
                                if r_now is not None and r_nxt is not None:
                                    window = r_now - r_nxt
                                if (window is not None
                                        and window < BG_UNLOAD_MIN_WINDOW_MIN):
                                    bg_lines.append(
                                        '; multiACE bg-swap HEAD=%d '
                                        'skipped: parked window ~%dmin < '
                                        '%dmin\n'
                                        % (ae_rel[0], int(window),
                                           BG_UNLOAD_MIN_WINDOW_MIN))
                                else:
                                    # Full background SWAP (BG-Load v1):
                                    # unload + feed/grip/prime of the NEXT
                                    # slot; the arrival no-ops. ANTI_OOZE =
                                    # the FUTURE arrival's own un-retract
                                    # (post_t_unret keyed by its raw line
                                    # number) so the bg prime's end retract
                                    # matches what the slicer pushes back
                                    # (the arrival line's
                                    # stamp never runs - it no-ops).
                                    ao = post_t_unret.get(
                                        body_lines[nxt_j])
                                    if ao is None:
                                        ao = ANTI_OOZE_NO_UNRETRACT
                                    # Per-pair purge as an ON-LINE param:
                                    # the bg prime reads it minutes later
                                    # (async), a global ACE_SET_PURGE
                                    # stamped here would race with later
                                    # inline stamps (PURGE_MATRIX_* note).
                                    _bgp = _matrix_purge_mm(
                                        flush_matrix, rel_tool,
                                        body_tools[nxt_j])
                                    bg_lines.append(
                                        'ACE_BG_SWAP HEAD=%d ACE=%d '
                                        'SLOT=%d ANTI_OOZE=%s%s%s QUIET=1\n'
                                        % (ae_rel[0], nxt[0], nxt[1],
                                           _fmt_anti_ooze(ao),
                                           (' PURGE=%d' % _bgp)
                                           if _bgp is not None else '',
                                           ' LOAD=transport'
                                           if (window is not None
                                               and window < BG_FULL_LOAD_MIN_WINDOW_MIN)
                                           else ''))
                                    bg_waiting_heads.add(ae_rel[0])
                                    if ae_rel[0] in cut_set:
                                        # Cutter head: cut BEFORE the T
                                        # parks it (a parked head cannot
                                        # reach the cutter); the bg swap
                                        # then skips the tip forming.
                                        cut_head = ae_rel[0]

                if cut_head is not None:
                    fout.write('ACE_CUT_HEAD HEAD=%d\n' % cut_head)
                fout.write('T%d\n' % h)
                for _bl in bg_lines:
                    fout.write(_bl)
                if (in_body and bt_idx < len(body_tools)
                        and body_tools[bt_idx] == n):
                    ae = ace_entry_at(bt_idx)
                    bt_idx += 1
                else:
                    ae = ace_entry_of(n)
                if not in_body:
                    # Pre-body tool select = the initial tool. Its first prime is
                    # appended to the auto-load block by inject_auto_load_to_file
                    # (the head is not loaded yet at this file position) - mark it
                    # primed so the first swap BACK to it doesn't prime again.
                    if ae is not None:
                        primed_ace.add(ae[0])
                        fout.write(START_TOOL_MARK % ae)
                elif ae is not None:
                    head, a, s = ae
                    if cur.get(head) == (a, s):
                        fout.write('; ACE_SWAP_HEAD HEAD=%d ACE=%d SLOT=%d'
                                   '  ; skipped (already loaded)\n'
                                   % (head, a, s))
                        skipped += 1
                        cur_tool[head] = n
                        # Same-slot return = no swap = no cleaning move. Stamp a
                        # Pickup-Clean (no-op at runtime unless the feature is on).
                        if pickup_cleaning:
                            fout.write('ACE_PICKUP_CLEAN HEAD=%d\n' % head)
                    else:
                        # Plain swap with the FULL pos-restore. SKIP_POS_RESTORE=1
                        # here was a dead end: it promised "a prime follows", but
                        # the slicer only carries a preextrude line at a colour's
                        # FIRST use - on a repeat-colour swap nothing followed and
                        # the print resumed from the LOAD position (dock row
                        # Y~300): the next moves swept the dock line and knocked
                        # parked heads off. Never couple
                        # the restore to a line the slicer may not emit.
                        v = post_t_unret.get(line_no)
                        if v is None:
                            v = ANTI_OOZE_NO_UNRETRACT
                        # Per-pair flush top-up for the swap's INNER_FLUSH
                        # (PURGE_MATRIX_* const note). Synchronous gcode
                        # order: the swap reads get_purge_length during
                        # this very command - no race.
                        _pp = _matrix_purge_mm(flush_matrix,
                                               cur_tool.get(head), n)
                        if _pp is not None:
                            fout.write('ACE_SET_PURGE LENGTH=%d\n' % _pp)
                        fout.write('ACE_SWAP_HEAD HEAD=%d ACE=%d SLOT=%d'
                                   ' ANTI_OOZE=%s\n'
                                   % (head, a, s, _fmt_anti_ooze(v)))
                        cur[head] = (a, s)
                        cur_tool[head] = n
                        active += 1
                    if head not in primed_ace:
                        # First body use of this ACE head. Its auto-load flushed
                        # minutes ago (other heads loaded since, first layers
                        # printed) and a same-slot swap line no-ops in ace.py
                        # (already loaded, no flush) - the nozzle has drooled
                        # empty in the dock. One forced prime, once per head.
                        primed_ace.add(head)
                        fout.write('SM_PRINT_PREEXTRUDE_FILAMENT INDEX=%d '
                                   'FORCE=1\n' % head)
                elif pickup_cleaning:
                    # in_body pinned/feeder head (ae is None): a plain T with no
                    # swap -> a bare-T pick with no cleaning move.
                    fout.write('ACE_PICKUP_CLEAN HEAD=%d\n' % h)
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            fout.write(line)
            last_pr = _emit_progress(progress, seen, total, last_pr)

    if progress is not None:
        try:
            progress(total, total)
        except Exception:
            pass
    return active, skipped

# Sub-type words that name the same thing whatever the vendor or the place in
# the profile name ("Bambu Support For PLA", "Generic PLA Support" -> support).
SUBTYPE_KEYWORDS = ("support", "matte", "silk", "cf", "gf", "metal", "marble",
                    "wood", "glow", "translucent", "sparkle", "galaxy",
                    "tough", "rapid", "lite", "aero", "hf")
_SUBTYPE_NONE = ("generic", "basic", "none", "for", "default")


def subtype_key(text, material=None, profile=False):
    """A comparable sub-type: '' for none (basic/generic/empty), a keyword
    from SUBTYPE_KEYWORDS when one appears, else the remaining words.
    profile=True: text is a slicer profile name ('<Vendor> <Material>
    <Sub> @<printer>'), the vendor and the material are dropped."""
    s = str(text or "").split("@")[0].strip().lower()
    toks = [x for x in re.split(r"[^a-z0-9+]+", s) if x]
    for k in SUBTYPE_KEYWORDS:
        if k in toks:
            return k
    mat = {x for x in re.split(r"[^a-z0-9+]+",
                                str(material or "").lower()) if x}
    if profile and toks:
        idx = [i for i, x in enumerate(toks) if x in mat]
        toks = toks[idx[0] + 1:] if idx else toks[1:]
    return " ".join(x for x in toks if x not in mat and x not in _SUBTYPE_NONE)


_SETTINGS_ID_RE = re.compile(r';\s*filament_settings_id\s*=\s*(.*)$')


def parse_filament_profiles(gcode):
    """The slicer's filament profile names in T order, from the
    `filament_settings_id` line (the last one when there are several). []
    when the file has none. Takes the whole text or just that line."""
    names = []
    for line in reversed(gcode.splitlines()):
        m = _SETTINGS_ID_RE.match(line)
        if m:
            for q, plain in re.findall(r'"([^"]*)"|([^;]+)', m.group(1)):
                name = (q or plain).strip()
                if q or name:
                    names.append(name)
            break
    return names


def profile_subtype_label(name, material):
    """The words after the material in a profile name, without the printer
    suffix, for display: 'Generic PLA Support @U1' -> 'Support'; a name
    with the material last ('Bambu Support For PLA') keeps its words."""
    words = str(name or "").split("@")[0].split()
    mat = str(material or "").strip().upper()
    for i, w in enumerate(words):
        if mat and w.upper() == mat:
            rest = " ".join(words[i + 1:])
            return rest or " ".join(words[1:i])
    return ""


def parse_filament_subtypes(gcode, types=None):
    """T-index -> sub-type key from the slicer's filament profile names
    (`filament_settings_id`), see subtype_key. {} when the file has none."""
    types = types or {}
    return {i: subtype_key(n, types.get(i), profile=True)
            for i, n in enumerate(parse_filament_profiles(gcode))}


def parse_filament_types(gcode):
    """Best-effort lookup table T-index -> material name (PLA, PETG, …).
    Slicers emit `filament_type = PLA;PETG;PLA` similar to filament_colour."""
    types = {}
    all_lines = gcode.splitlines()
    scan = all_lines[:300] + all_lines[-2000:]
    for line in scan:
        m = re.search(r';\s*filament[_ ]type\s*[:=]\s*(.+)', line, re.I)
        if m:
            for i, p in enumerate(re.split(r'[;,]', m.group(1))):
                p = p.strip()
                if p:
                    types[i] = p
            if types:
                break
    return types

def parse_nozzle_diameters(gcode):
    """T-index -> nozzle diameter (mm) from the slicer header line
    `; nozzle_diameter = 0.2,0.8,0.4,0.6`.

    The parser itself is slicer-agnostic (every Orca/Prusa descendant
    emits the line), but the GATE that consumes it is deliberately scoped
    to FOrcaSlicer files. Rationale, verified in stock 1.5.2: a mixed-nozzle job
    cannot reach the machine any other way. Stock Orca emits
    SET_PRINT_TASK_PARAMETERS, whose guard compares the file's
    nozzle_diameter[0] - index 0 ALWAYS - against every USED extruder
    (print_task_config.py:1286, exception_code 14), so a file whose used
    heads have differing actual diameters is refused outright; no other
    reader consults the per-index list. FOrcaSlicer reaches the printer
    only because it omits that whole briefing line. Scoping the gate to
    FOrca therefore covers the entire exposed population while leaving
    the normal workflow provably untouched.

    Version drift, re-checked per firmware tree: on 1.5.2 and 1.6.0 that
    check sits behind 'if nozzle_diameter is not None', so a command
    without NOZZLE_DIAMETER_LIST skips it - FOrca's omission of the whole
    line still skips far more. 1.6.0 adds a second axis: the nozzle
    VOLUME TYPE (standard/high_flow, per-extruder, exception_code 19 on
    mismatch) with its own guard - gated on FILAMENT_VOLUME_TYPE being
    present, plus a SnapmakerOrca-only branch that demands all-standard
    when it is absent. FOrca's banner is not 'SnapmakerOrca', so neither
    branch fires for it today.

    Empty dict when the line is absent - callers must then treat the
    diameters as UNKNOWN and skip the gate, never assume uniformity.

    Why it matters (reproduced on FOrcaSlicer 2.3.2 cubes): with
    mixed nozzles the slicer bakes each tool's own line WIDTH into that
    tool's extrusions - T0 tops out at 0.274mm on a 0.2 nozzle while T1
    lays 0.8mm. match_colors_to_slots is colour/material driven and was
    diameter-blind, so a perfectly ordinary reload in a different slot
    order remapped all four tools onto wrong-sized nozzles (4/4) with no
    error - a silently ruined print."""
    dia = {}
    all_lines = gcode.splitlines()
    scan = all_lines[:300] + all_lines[-2000:]
    for line in scan:
        m = re.search(r';\s*nozzle[_ ]diameter\s*[:=]\s*(.+)', line, re.I)
        if not m:
            continue
        for i, p in enumerate(re.split(r'[;,]', m.group(1))):
            p = p.strip()
            if not p:
                continue
            try:
                v = float(p)
            except ValueError:
                continue
            if v > 0:
                dia[i] = v
        if dia:
            break
    return dia


def parse_slicer_name(gcode):
    """The slicer's own '; generated by <name> <version>' banner, or ''."""
    for line in gcode.splitlines()[:300]:
        m = re.search(r';\s*generated by\s+(.+?)\s+on\s', line, re.I)
        if m:
            return m.group(1).strip()
        m = re.search(r';\s*generated by\s+(.+)', line, re.I)
        if m:
            return m.group(1).strip()
    return ''


def is_forca_slicer(slicer_name):
    """True for a FOrcaSlicer banner. The mixed-nozzle handling hangs off
    this (see parse_nozzle_diameters for why that scoping is safe): FOrca
    is the only slicer that can put a mixed-nozzle job on the machine at
    all, so everything gated on it leaves the normal workflow untouched."""
    return 'forcaslicer' in (slicer_name or '').replace(' ', '').lower()


def nozzle_gate_groups(tool_dia, head_dia=None, num_heads=4):
    """{tool T -> set of heads that tool may print on}.

    TWO different things, deliberately kept apart:
      tool_dia  {T: mm}    DEMAND - which nozzle each FILAMENT was sliced for.
                           From the file's `nozzle_diameter` header, which is
                           indexed PER FILAMENT (10 filaments -> 10 entries,
                           every used tool matching its measured line width).
      head_dia  {head: mm} SUPPLY - which nozzle each HEAD actually carries.
                           From the printer. The file never states this: a
                           mixed file declared 0.2,0.8,0.4,0.6 and nothing in
                           it says whether that is the physical order.

    Reading the first four demand entries as "head 0..3" is the old behaviour
    and stays the FALLBACK when the printer could not be asked - it is right
    whenever the slicer profile happens to list the nozzles in machine order,
    and it is what shipped before, so falling back never makes things worse.

    Empty dict = no constraint (uniform machine, no data). A tool whose
    diameter is unknown is ABSENT from the result -> unconstrained, and the UI
    flags it. A tool whose diameter no head carries maps to an EMPTY set ->
    it cannot print anywhere, which the matcher turns into no_slot rather
    than a silent wrong-nozzle assignment."""
    if not tool_dia:
        return {}
    if not head_dia:
        head_dia = {h: tool_dia.get(h) for h in range(num_heads)
                    if tool_dia.get(h)}
    if not head_dia:
        return {}
    groups = {}
    for t, want in tool_dia.items():
        if not want:
            continue
        groups[t] = {h for h, have in head_dia.items()
                     if have and abs(have - want) < 0.001}
    # No constraint only when every tool may use EVERY head - i.e. a uniform
    # machine printing a file sliced for that same nozzle. "All heads equal"
    # alone is NOT enough: a file demanding 0.2/0.8/0.4/0.6 on a 4x0.4 machine
    # fits nowhere, and returning {} there would wave it through silently
    # (the line widths are baked in, so no head can print it). Such a tool
    # gets an EMPTY set instead, which the matcher turns into no_slot and the
    # UI reports as "needs a X mm nozzle - no head has one".
    every = set(head_dia)
    if all(v == every for v in groups.values()):
        return {}
    return groups


def parse_color_names(gcode):
    """Best-effort lookup table T-index -> color name. Orca writes
    the filament_colour line at the end of the gcode, Bambu/Prusa
    often near the top - scan both."""
    names = {}
    all_lines = gcode.splitlines()
    scan = all_lines[:300] + all_lines[-2000:]
    for line in scan:
        m = re.search(r';\s*filament[_ ]colou?r\s*[:=]\s*(.+)', line, re.I)
        if m:
            for i, p in enumerate(re.split(r'[;,]', m.group(1))):
                p = p.strip()
                if p and p != '#':
                    names[i] = p
            if names:
                break
    return names

_NAMED_COLORS = (
    ('Black',      (0x00, 0x00, 0x00)),
    ('White',      (0xFF, 0xFF, 0xFF)),
    ('Gray',       (0x80, 0x80, 0x80)),
    ('DarkGray',   (0x40, 0x40, 0x40)),
    ('LightGray',  (0xD3, 0xD3, 0xD3)),
    ('Silver',     (0xC0, 0xC0, 0xC0)),
    ('Red',        (0xE0, 0x20, 0x20)),
    ('DarkRed',    (0x8B, 0x00, 0x00)),
    ('Pink',       (0xFF, 0xC0, 0xCB)),
    ('Orange',     (0xFF, 0x8C, 0x00)),
    ('Yellow',     (0xFF, 0xE0, 0x20)),
    ('Gold',       (0xDA, 0xA5, 0x20)),
    ('Brown',      (0x8B, 0x45, 0x13)),
    ('Beige',      (0xE6, 0xD6, 0xA5)),
    ('Green',      (0x20, 0xA0, 0x20)),
    ('DarkGreen',  (0x00, 0x64, 0x00)),
    ('LightGreen', (0x90, 0xEE, 0x90)),
    ('Cyan',       (0x20, 0xD0, 0xD0)),
    ('Blue',       (0x30, 0x50, 0xF0)),
    ('DarkBlue',   (0x00, 0x00, 0x8B)),
    ('LightBlue',  (0xAD, 0xD8, 0xE6)),
    ('Purple',     (0x80, 0x20, 0x80)),
    ('Magenta',    (0xE0, 0x20, 0xE0)),
)

_COLOR_QUALIFIERS = ('Dark', 'Light')

_COLOR_SYNONYMS = {
    'Silver': 'Gray',
    'Gold':   'Yellow',
}

def _strip_color_qualifier(name):
    """'DarkRed' -> 'Red', 'LightBlue' -> 'Blue', otherwise unchanged."""
    if not name:
        return ''
    for q in _COLOR_QUALIFIERS:
        if name.startswith(q) and len(name) > len(q):
            return name[len(q):]
    return name

def _canonical_color_name(name):
    """Apply qualifier-strip + synonym table.
       'DarkRed' -> 'Red', 'Silver' -> 'Gray', 'LightGray' -> 'Gray'."""
    base = _strip_color_qualifier(name)
    return _COLOR_SYNONYMS.get(base, base)

def approx_color_name(hex_str):
    """Nearest named color from #RRGGBB, or hex unchanged if not parseable."""
    if not hex_str:
        return '?'
    s = hex_str.strip().lstrip('#')
    if len(s) < 6:
        return hex_str
    try:
        r, g, b = int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    except ValueError:
        return hex_str
    best, best_d = None, 1 << 30
    for name, (nr, ng, nb) in _NAMED_COLORS:
        d = (r - nr) ** 2 + (g - ng) ** 2 + (b - nb) ** 2
        if d < best_d:
            best_d, best = d, name
    return best

def _hex_to_rgb_tuple(hex_str):
    """('#rrggbb' or 'rrggbb') -> (r, g, b) ints, or None."""
    s = (hex_str or '').strip().lstrip('#')
    if len(s) < 6:
        return None
    try:
        return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    except ValueError:
        return None

def format_color_hex_rgb(hex_str):
    """'#831100' -> '#831100 RGB(131,17,0)' for paste-into-slicer convenience."""
    rgb = _hex_to_rgb_tuple(hex_str)
    if rgb is None:
        return hex_str or '?'
    return '%s RGB(%d,%d,%d)' % (hex_str.lower(), rgb[0], rgb[1], rgb[2])

def format_color(t_index, color_names):
    hex_val = color_names.get(t_index)
    if not hex_val:
        return '?'
    name = approx_color_name(hex_val)
    full = format_color_hex_rgb(hex_val)
    if hex_val.lstrip('#').lower() == name.lower():
        return full
    return '%s (%s)' % (name, full)

def infer_num_aces(gcode):
    """Detect how many ACEs the slicer's T-index assignment uses.

    For every used T<n> command (n >= 0), the canonical ACE is n // 4.
    Inferred count = max(ACE) + 1 across all used Ts. Returns at least
    1 (single-color prints have only T0 → ACE 0).

    This eliminates the need for a manual --aces flag: the slicer
    already knows which physical ACE/slot each colour lives in
    (because the user assigned cartridges that way), so the gcode
    itself is the source of truth.
    """
    lines = gcode.splitlines()
    max_ace = 0
    for line in lines:
        s = line.strip()
        m = re.match(r'^T(\d{1,2})\s*$', s)
        if m:
            ace = int(m.group(1)) // 4
            if ace > max_ace:
                max_ace = ace
    return max_ace + 1

def plan_loadout(gcode, num_aces=3):

    split_re = re.compile(r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*\d+',
                          re.MULTILINE)
    m = split_re.search(gcode)
    body_gcode = gcode[m.start():] if m else ''

    events = list(parse_toolchanges(body_gcode))
    if not events:
        return None
    color_names = parse_color_names(gcode)

    counts = defaultdict(int)
    for t in events:
        counts[t] += 1

    colors = sorted(counts.keys())
    plan = {}
    for c in colors:
        head = c % 4
        ace = c // 4
        if ace == 0:
            plan[c] = {'ace': 0, 'slot': head, 'head': head, 'role': 'initial'}
        else:
            plan[c] = {'ace': ace, 'slot': head, 'head': head, 'role': 'swap'}

    head_current = {h: h for h in range(4)}
    swaps = 0
    for t in events:
        info = plan.get(t)
        if info is None:
            continue
        h = info['head']
        if head_current.get(h) != t:
            swaps += 1
            head_current[h] = t

    layer_info = compute_layer_swap_plan(body_gcode, num_aces=num_aces)

    return {
        'plan': plan, 'counts': counts, 'color_names': color_names,
        'swaps': swaps,
        'total_changes': len(events), 'events': events,
        'layer_info': layer_info,
    }

def _suggest_layer_friendly_remap(layer_colors, num_aces):
    """When the current T-index assignment causes same-head conflicts in
    some layers, search for a remap of T-indices to head buckets that
    eliminates all conflicts while requiring minimal physical
    reordering.

    Each color (= existing T-index) lives at head c%4 today. We may
    reassign it to any head 0-3 (= new T-index k where k%4 = new_head).
    Constraints:
      - No two colors on the same head within any layer.
      - Per-head color count <= num_aces.
    Objective: minimize the number of colors moved off their current
    head (so the user has to physically rearrange as few cartridges as
    possible).

    Returns dict {old_T: new_T} or None if no feasible remap exists.
    Brute-force over 4^N head assignments where N = #colors. Practical
    up to ~12 colors (4^12 = ~17M).
    """
    colors = sorted({c for s in layer_colors for c in s})
    n = len(colors)
    if n == 0 or n > 12:
        return None
    current_head = {c: c % 4 for c in colors}

    from itertools import product

    best_assignment = None
    best_moved = n + 1

    layer_lists = [list(s) for s in layer_colors]

    for assignment in product(range(4), repeat=n):

        head_count = [0, 0, 0, 0]
        for h in assignment:
            head_count[h] += 1
        if any(c > num_aces for c in head_count):
            continue

        head_for_color = {colors[i]: assignment[i] for i in range(n)}

        conflict = False
        for layer_list in layer_lists:
            heads_used = set()
            for c in layer_list:
                h = head_for_color[c]
                if h in heads_used:
                    conflict = True
                    break
                heads_used.add(h)
            if conflict:
                break
        if conflict:
            continue

        moved = sum(1 for i, c in enumerate(colors)
                    if assignment[i] != current_head[c])
        if moved < best_moved:
            best_moved = moved
            best_assignment = assignment
            if moved == 0:
                break

    if best_assignment is None:
        return None

    head_groups = {h: [] for h in range(4)}
    for i, c in enumerate(colors):
        head_groups[best_assignment[i]].append(c)
    new_t = {}
    for h, cs in head_groups.items():
        used_aces = set()

        for c in cs:
            if c % 4 != h:
                continue
            cur_ace = c // 4
            if cur_ace not in used_aces and cur_ace < num_aces:
                new_t[c] = h + 4 * cur_ace
                used_aces.add(cur_ace)

        for c in cs:
            if c % 4 != h or c in new_t:
                continue
            for ace in range(num_aces):
                if ace not in used_aces:
                    new_t[c] = h + 4 * ace
                    used_aces.add(ace)
                    break

        for c in cs:
            if c in new_t:
                continue
            for ace in range(num_aces):
                if ace not in used_aces:
                    new_t[c] = h + 4 * ace
                    used_aces.add(ace)
                    break

    return new_t if any(v != k for k, v in new_t.items()) else None

def compute_swap_aware_layout(events, num_aces, num_heads=4,
                              layer_color_sets=None, allowed_heads=None):
    """Search head assignments per color (free distribution - colors
    are NOT bound to head=T%4) for the one that minimizes the runtime
    swap count.

    Swap count under a given assignment c->head:
      Per head, walk the toolchange sequence; each time the head's
      currently-loaded color differs from the next event on that head
      counts as 1 swap. The first appearance on each head is free
      (covered by auto-load, not a runtime swap).

    Args:
        events: toolchange sequence as a list of T-indices in print order
        num_aces: max colors per head (= ACE capacity)
        num_heads: 4 (physical extruders on Snapmaker U1)
        layer_color_sets: optional list of {colors in each layer} sets;
            when provided, assignments that put 2+ colors on the same
            head within ANY single layer are rejected (= layer-only
            swap mode, no mid-layer changes).
        allowed_heads: optional {T: set(heads)} from nozzle_gate_groups -
            the MIXED-NOZZLE constraint. A filament is sliced at the line
            width of one nozzle diameter and can only ever print on a head
            carrying that diameter; without this the optimizer is free to
            move it to a wrong-sized nozzle, which is a silently ruined
            print. None/empty (uniform machine, unknown diameters) leaves
            the search unconstrained, i.e. byte-identical to before.

    Returns:
        (color_to_head dict, swap_count) on success
        (None, None) if no assignment satisfies the constraints

    Brute-force over num_heads^N (N = distinct colors). Practical up
    to ~12 colors (4^12 ≈ 17M)."""
    from itertools import product

    colors_list = sorted(set(events))
    n = len(colors_list)
    if n == 0:
        return {}, 0
    if n > 12:
        return None, None

    # Per-color head whitelist, resolved once. A color the gate knows
    # nothing about stays unconstrained rather than being locked out.
    allow = None
    if allowed_heads:
        allow = []
        for c in colors_list:
            # MISSING key = the gate knows nothing about this filament ->
            # unconstrained. EMPTY set = the gate examined it and no head
            # carries its diameter -> nothing satisfies it, so the search
            # must come back infeasible instead of placing it anywhere.
            hs = allowed_heads.get(c, None)
            allow.append(None if hs is None else set(hs))
        if all(a is None for a in allow):
            allow = None

    best_assignment = None
    best_swaps = None

    for assignment in product(range(num_heads), repeat=n):
        if allow is not None:
            ok = True
            for i, h in enumerate(assignment):
                if allow[i] is not None and h not in allow[i]:
                    ok = False
                    break
            if not ok:
                continue
        head_count = [0] * num_heads
        for h in assignment:
            head_count[h] += 1
        if any(c > num_aces for c in head_count):
            continue

        c2h = {colors_list[i]: assignment[i] for i in range(n)}

        if layer_color_sets is not None:
            conflict = False
            for lset in layer_color_sets:
                heads_used = set()
                for c in lset:
                    h = c2h.get(c)
                    if h is None:
                        continue
                    if h in heads_used:
                        conflict = True
                        break
                    heads_used.add(h)
                if conflict:
                    break
            if conflict:
                continue

        head_current = [None] * num_heads
        swaps = 0
        for t in events:
            h = c2h[t]
            if head_current[h] != t:
                if head_current[h] is not None:
                    swaps += 1
                head_current[h] = t

        if best_swaps is None or swaps < best_swaps:
            best_swaps = swaps
            best_assignment = c2h

    if best_assignment is None:
        return None, None
    return best_assignment, best_swaps


def compute_layer_swap_plan(body_gcode, num_aces=4):
    """Analyze whether the print can be served with layer-boundary-only
    swaps (no mid-layer toolchanges) on a 4-slot printhead with at most
    `num_aces` physical ACE units.

    Walks the body gcode layer-by-layer (;LAYER_CHANGE markers), tracks
    the set of distinct colors active within each layer, then - if every
    layer fits in 4 slots - runs a budget-aware Belady cache-replacement
    that prefers to spread swaps across heads so no head's ACE index
    exceeds num_aces - 1.

    Returns a dict: {feasible, max_per_layer, num_layers, layer_swaps,
    aces_needed, initial_loadout, events, color_slots, histogram}.
    """

    lines = body_gcode.splitlines()
    current = None
    mfirst = re.match(r';\s*Change Tool\s*\d+\s*->\s*Tool\s*(\d+)',
                      lines[0] if lines else '')
    if mfirst:
        current = int(mfirst.group(1))

    change_re = re.compile(
        r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*(\d+)')

    layer_seqs = []
    cur = None
    for line in lines:
        s = line.strip()
        if s.startswith(';LAYER_CHANGE'):
            if cur is not None:
                layer_seqs.append(cur)
            cur = []
            if current is not None:
                cur.append(current)
            continue
        mc = change_re.match(s)
        if mc:
            current = int(mc.group(1))
            if cur is not None:
                cur.append(current)
    if cur is not None:
        layer_seqs.append(cur)

    layer_colors = [set(seq) for seq in layer_seqs]
    n_layers = len(layer_colors)
    if n_layers == 0:
        return {'feasible': False, 'num_layers': 0, 'max_per_layer': 0,
                'layer_swaps': None, 'initial_loadout': None,
                'histogram': {}}

    max_per_layer = max(len(s) for s in layer_colors)
    histogram = {}
    for s in layer_colors:
        histogram[len(s)] = histogram.get(len(s), 0) + 1

    if max_per_layer > 4:
        return {'feasible': False, 'num_layers': n_layers,
                'max_per_layer': max_per_layer, 'layer_swaps': None,
                'initial_loadout': None, 'histogram': histogram,
                'reason': 'too_many_colors',
                'reason_detail': '>4 distinct colors in some layer',
                'layer_color_sets': [sorted(s) for s in layer_colors]}

    head_conflict_layers = []
    for li, layer_set in enumerate(layer_colors):
        per_head = {}
        for c in layer_set:
            per_head.setdefault(c % 4, []).append(c)
        conflicts = {h: cs for h, cs in per_head.items() if len(cs) > 1}
        if conflicts:
            head_conflict_layers.append((li, conflicts))
    if head_conflict_layers:

        examples = []
        for li, conflicts in head_conflict_layers[:3]:
            parts = ['head %d: %s' % (
                h, ', '.join('T%d' % c for c in sorted(cs)))
                for h, cs in sorted(conflicts.items())]
            examples.append('layer %d (%s)' % (li, '; '.join(parts)))
        more = (' +%d more' % (len(head_conflict_layers) - 3)
                if len(head_conflict_layers) > 3 else '')

        suggestion = _suggest_layer_friendly_remap(
            layer_colors, num_aces)
        return {'feasible': False, 'num_layers': n_layers,
                'max_per_layer': max_per_layer, 'layer_swaps': None,
                'initial_loadout': None, 'histogram': histogram,
                'reason': 'head_conflict',
                'reason_detail': 'same-head conflict in %d layer(s): %s%s' % (
                    len(head_conflict_layers), '; '.join(examples), more),
                'suggestion': suggestion,
                'layer_color_sets': [sorted(s) for s in layer_colors]}

    def next_use(col, since):
        for j in range(since, n_layers):
            if col in layer_colors[j]:
                return j
        return 1 << 30

    all_colors = sorted({c for s in layer_colors for c in s})

    def simulate(fixed_initial):
        """Strict-c%4 simulator. Each color c lives on head c%4 (its
        physical destination - ACE c//4 / Slot c%4 feeds head c%4).
        No free choice of head: when a layer needs c and head c%4 is
        occupied by another color c', evict c' and load c. If c' is
        also needed in the same layer (= layer uses two colors with
        the same %4), the print is infeasible at layer granularity
        (would need a mid-layer swap, which our caller filters out
        via max_per_layer check).

        Each color is loaded into its slicer-canonical ACE position
        (c // 4). Feasibility: c // 4 must be < num_aces. Distinct
        colors per head (= aces_needed) is the count that matters,
        not the total number of swaps - the same two colors can
        cycle on a head infinitely with only 2 ACE slots.

        Returns (swaps, aces_needed, events, color_slots,
        materialized_initial_loadout) or None if infeasible.
        """
        cache = [None, None, None, None]
        init_loadout = {}
        for c, h in fixed_initial.items():
            if h != c % 4:
                return None
            if cache[h] is not None:
                return None
            if c // 4 >= num_aces:
                return None
            cache[h] = c
            init_loadout[c] = h

        head_distinct_colors = [set(), set(), set(), set()]
        for c in init_loadout:
            head_distinct_colors[c % 4].add(c)

        events = []
        color_slots = {c: [(0, h, c // 4)] for c, h in init_loadout.items()}
        swaps = 0

        for i, needed in enumerate(layer_colors):
            loaded = set(c for c in cache if c is not None)
            for c in sorted(needed - loaded):
                h = c % 4
                if cache[h] is None:

                    if c // 4 >= num_aces:
                        return None
                    cache[h] = c
                    init_loadout[c] = h
                    head_distinct_colors[h].add(c)
                    color_slots.setdefault(c, []).append((i, h, c // 4))
                    continue
                if cache[h] in needed:

                    return None

                if c // 4 >= num_aces:
                    return None

                evicted = cache[h]
                cache[h] = c
                head_distinct_colors[h].add(c)
                events.append((i, c, evicted, h))
                color_slots.setdefault(c, []).append((i, h, c // 4))
                swaps += 1
                loaded = set(c for c in cache if c is not None)

        aces_needed = max(len(s) for s in head_distinct_colors)
        return (swaps, aces_needed, events, color_slots, init_loadout)

    fixed_initial = {}
    used_heads = set()
    seen = set()
    for layer_set in layer_colors:
        if len(used_heads) == 4:
            break
        for c in sorted(layer_set):
            if c in seen:
                continue
            seen.add(c)
            h = c % 4
            if h in used_heads:
                continue
            fixed_initial[c] = h
            used_heads.add(h)
            if len(used_heads) == 4:
                break

    best = simulate(fixed_initial)
    if best is None:

        best = simulate({})
    if best is None:
        return {'feasible': False, 'num_layers': n_layers,
                'max_per_layer': max_per_layer, 'layer_swaps': None,
                'initial_loadout': None, 'histogram': histogram}

    swaps, aces_needed, events, color_slots, initial_loadout = best

    return {'feasible': True, 'num_layers': n_layers,
            'max_per_layer': max_per_layer, 'layer_swaps': swaps,
            'initial_loadout': initial_loadout, 'events': events,
            'color_slots': color_slots, 'aces_needed': aces_needed,
            'histogram': histogram,
            'layer_color_sets': [sorted(s) for s in layer_colors]}

def compute_optimal_remap(result):
    """Return ({old_T: new_T}, best_swaps) that minimizes mid-print swaps,
    or (None, None) if no improvement is possible over the slicer's
    layout. Mirrors the optimizer loop used for printing recommendations,
    then converts the chosen primary/extra assignments into concrete
    T-index targets (primaries go to T0..T3, extras to T<head + 4*ace>).
    """
    from itertools import combinations
    counts = result['counts']
    colors = sorted(counts.keys())
    if len(colors) <= 4:
        return None, None

    best_swaps = sum(counts.values()) + 1
    best_primaries = None
    for primaries in combinations(colors, 4):
        primary_set = set(primaries)
        head_for_color = {c: i for i, c in enumerate(primaries)}
        head_extra_count = [0] * 4
        for c in sorted((c for c in colors if c not in primary_set),
                        key=lambda x: -counts[x]):
            h = min(range(4), key=lambda h: head_extra_count[h])
            head_for_color[c] = h
            head_extra_count[h] += 1
        head_loaded = {}
        sim_swaps = 0
        for t in result.get('events', []):
            if t not in head_for_color:
                continue
            h = head_for_color[t]
            if head_loaded.get(h) is None:
                head_loaded[h] = t
            elif head_loaded[h] != t:
                sim_swaps += 1
                head_loaded[h] = t
        if sim_swaps < best_swaps:
            best_swaps = sim_swaps
            best_primaries = primaries

    if best_primaries is None or best_swaps >= result['swaps']:
        return None, None

    primary_set = set(best_primaries)
    remap = {c: i for i, c in enumerate(best_primaries)}
    head_extra_count = [0] * 4
    for c in sorted((c for c in colors if c not in primary_set),
                    key=lambda x: -counts[x]):
        h = min(range(4), key=lambda h: head_extra_count[h])
        head_extra_count[h] += 1
        remap[c] = h + 4 * head_extra_count[h]

    if all(k == v for k, v in remap.items()):
        return None, None
    return remap, best_swaps

def apply_remap(gcode, remap):
    """Rewrite every T-index reference in the gcode according to the
    permutation `remap` ({old_T: new_T}). Touches bare T<n> lines,
    M104/M109 T<n> heater commands and SM_PRINT_PREEXTRUDE_FILAMENT
    INDEX=<n>. The `; Change Tool<a> -> Tool<b>` comments are left
    untouched so they remain the canonical source of the original
    slicer tool indices - this keeps the analyzer/optimizer idempotent
    across repeated runs on the same file. The downstream rewrite()
    logic only uses those comments as split markers and doesn't care
    about the numbers.
    """
    if not remap:
        return gcode

    def rm(n):
        return remap.get(int(n), int(n))

    def _bare_t(m):
        return 'T%d' % rm(m.group(1))

    def _m104_m109(m):
        return re.sub(r'T(\d+)',
                      lambda t: 'T%d' % rm(t.group(1)),
                      m.group(0))

    def _preextrude(m):
        return 'SM_PRINT_PREEXTRUDE_FILAMENT INDEX=%d' % rm(m.group(1))

    gcode = re.sub(r'^T(\d{1,2})\s*$', _bare_t,
                   gcode, flags=re.MULTILINE)
    gcode = re.sub(r'^M10[49][^\n]*', _m104_m109,
                   gcode, flags=re.MULTILINE)
    gcode = re.sub(r'SM_PRINT_PREEXTRUDE_FILAMENT INDEX=(\d+)',
                   _preextrude, gcode)
    return gcode

def apply_layer_remap(gcode, layer_info):
    """Rewrite T-references so the print uses layer-boundary-only swaps.

    Strategy: walk the gcode, tracking the current layer index via
    ;LAYER_CHANGE markers. For each `; Change Tool X -> Tool Y` we look
    up Tool Y's current (head, ace) slot from the Belady schedule and
    rewrite the bare T<Y> (and any following M104/M109 T<Y>) inside
    that toolchange block to T<head + 4*ace>. The downstream rewrite()
    step then emits ACE_SWAP_HEAD with HEAD=head SLOT=head ACE=ace, and
    its built-in skip logic marks the ~115 non-swap toolchanges as
    `; skipped (already loaded)` - leaving only the Belady-optimal
    swaps as real filament changes.

    Returns (rewritten_gcode, physical_loadout) where physical_loadout
    is a dict (ace, slot) -> original T index, so we can print the
    physical cartridge plan for the user.
    """
    if not layer_info or not layer_info.get('feasible'):
        return gcode, None

    split_re = re.compile(r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*\d+',
                          re.MULTILINE)
    m = split_re.search(gcode)
    if m is None:
        return gcode, None
    pre, body = gcode[:m.start()], gcode[m.start():]

    initial = layer_info['initial_loadout']
    events = layer_info['events']

    current_slot = {c: (h, c // 4) for c, h in initial.items()}

    events_by_layer = {}
    head_ace_counter = [0, 0, 0, 0]
    for i, c_in, c_out, h in events:
        events_by_layer.setdefault(i, []).append((c_in, c_out, h))

    loadout = {}
    for c, h in initial.items():
        loadout[(0, h)] = c

    ace_counter_pre = [0, 0, 0, 0]

    for (i, c_in, c_out, h) in events:
        ace_counter_pre[h] += 1
        loadout[(ace_counter_pre[h], h)] = c_in

    body_lines = body.splitlines()
    out = []
    layer_idx = 0

    pending_target = None

    change_re = re.compile(
        r'^(;\s*Change Tool\s*\d+\s*->\s*Tool\s*)(\d+)(.*)$')
    bare_re = re.compile(r'^T(\d{1,2})\s*$')
    m104_re = re.compile(r'^(M10[49]\b.*)$')

    def advance_to_layer(new_idx):
        for ll in range(layer_idx + 1, new_idx + 1):
            for c_in, c_out, h in events_by_layer.get(ll, []):
                head_ace_counter[h] += 1
                ace = head_ace_counter[h]
                current_slot[c_in] = (h, ace)

    for line in body_lines:
        s = line.strip()
        if s.startswith(';LAYER_CHANGE'):

            advance_to_layer(layer_idx + 1)
            layer_idx += 1
            out.append(line)
            continue

        mc = change_re.match(s)
        if mc:
            orig_y = int(mc.group(2))
            pending_target = orig_y

            out.append(line)
            continue

        mb = bare_re.match(s)
        if mb and pending_target is not None:

            h, ace = current_slot.get(pending_target,
                                      (pending_target % 4,
                                       pending_target // 4))
            out.append('T%d' % (h + 4 * ace))
            pending_target = None
            continue

        mh = m104_re.match(s)
        if mh:
            def _repl(mm, pt=pending_target):
                n = int(mm.group(1))

                if pt is not None and n == pt:
                    h, ace = current_slot.get(pt,
                                              (pt % 4, pt // 4))
                    return 'T%d' % (h + 4 * ace)
                return mm.group(0)
            out.append(re.sub(r'T(\d{1,2})', _repl, line))
            continue

        out.append(line)

    return pre + '\n'.join(out), loadout

def print_recommendation(result, num_aces, file=None):
    from itertools import combinations

    def p(*args):
        if file is not None:
            print(*args, file=file)
        else:
            print(*args)

    counts = result['counts']
    colors = sorted(counts.keys())
    n_colors = len(colors)
    max_slots = num_aces * 4
    color_names = result.get('color_names', {})

    p('=' * 60)
    p('multiACE plan')
    p('=' * 60)
    p('Colors: %d   Toolchanges: %d   Mid-print swaps: %d (~%.1f min)' % (
        n_colors, result['total_changes'], result['swaps'],
        result['swaps'] * 3.8))

    overflow = [c for c, info in result['plan'].items() if info.get('role') == 'OVERFLOW']
    if overflow:
        p()
        p('!! WARNING: %d color(s) exceed MMU capacity (%d slots, %d MMUs)' % (
            n_colors, max_slots, num_aces))
        p('!! Exceeding colors will NOT be printed.')

    p()
    p('Slicer Loadout:')
    for c in colors:
        info = result['plan'].get(c, {})
        ace = info.get('ace', c // 4)
        slot = info.get('slot', c % 4)
        role = info.get('role', '')
        p('  MMU %d Slot %d  T%-2d  %s  (%dx%s)' % (
            ace, slot, c, format_color(c, color_names),
            counts[c], '' if role != 'OVERFLOW' else ' OVERFLOW'))

    if n_colors > 4:
        best_swaps = sum(counts.values())
        best_primaries = None

        for primaries in combinations(colors, min(4, n_colors)):

            head_color = {}
            primary_set = set(primaries)
            head_for_color = {}
            for i, c in enumerate(primaries):
                head_for_color[c] = i

            non_primaries = [c for c in colors if c not in primary_set]
            primary_by_head = {i: primaries[i] for i in range(len(primaries))}

            head_extra_count = [0] * 4
            for c in sorted(non_primaries, key=lambda x: -counts[x]):
                h = min(range(4), key=lambda h: head_extra_count[h])
                head_for_color[c] = h
                head_extra_count[h] += 1

            head_loaded = {}
            sim_swaps = 0
            for t in result.get('events', []):
                if t not in head_for_color:
                    continue
                h = head_for_color[t]
                if head_loaded.get(h) is None:
                    head_loaded[h] = t
                elif head_loaded[h] != t:
                    sim_swaps += 1
                    head_loaded[h] = t

            if sim_swaps < best_swaps:
                best_swaps = sim_swaps
                best_primaries = primaries

        if best_primaries is not None:
            p()
            savings = result['swaps'] - best_swaps
            if savings > 0:
                p('--- OPTIMIZER: %d swaps possible (%d fewer, %.0f%% less) ---' % (
                    best_swaps, savings,
                    savings / result['swaps'] * 100 if result['swaps'] > 0 else 0))

                primary_set = set(best_primaries)
                head_for_color = {c: i for i, c in enumerate(best_primaries)}
                head_extra_count = [0] * 4
                non_p = [c for c in colors if c not in primary_set]

                extras_order = sorted(non_p, key=lambda x: -counts[x])
                extra_ace_of_color = {}
                for c in extras_order:
                    h = min(range(4), key=lambda h: head_extra_count[h])
                    head_for_color[c] = h
                    head_extra_count[h] += 1
                    extra_ace_of_color[c] = head_extra_count[h]
                p('Optimized Print Loadout:')

                rows = []
                for c in best_primaries:
                    rows.append((0, head_for_color[c], c, 'primary'))
                for c in extras_order:
                    rows.append((extra_ace_of_color[c], head_for_color[c], c, 'swap'))
                for ace, slot, c, role in sorted(rows):
                    p('  MMU %d Slot %d  T%-2d  %s  (%s, %dx)' % (
                        ace, slot, c, format_color(c, color_names),
                        role, counts[c]))
            else:
                p('--- OPTIMIZER: current assignment is already optimal ---')

    layer_info = result.get('layer_info')
    if layer_info:
        p()
        p('Layer-only swap analysis:')
        p('  Layers: %d   Max colors/layer: %d' % (
            layer_info['num_layers'], layer_info['max_per_layer']))
        if layer_info['feasible']:
            aces_needed = layer_info.get('aces_needed', 0)
            fits = aces_needed <= num_aces
            p('  Feasible: YES  Minimum layer-only swaps: %d (~%.1f min)' % (
                layer_info['layer_swaps'],
                layer_info['layer_swaps'] * 3.8))
            if fits:
                p('  MMUs needed: %d (you have %d - fits)' % (
                    aces_needed, num_aces))
            else:
                p('  MMUs needed: %d (you have %d - DOES NOT FIT, --layer will be skipped)' % (
                    aces_needed, num_aces))
            preload = layer_info.get('initial_loadout') or {}
            if preload:

                p('  Pre-load these colors before print:')
                for c, h in sorted(preload.items(), key=lambda kv: kv[1]):
                    p('    MMU %d Slot %d  T%-2d  %s' % (
                        c // 4, c % 4, c, format_color(c, color_names)))
            events = layer_info.get('events') or []
            if events:

                p('  Additional swap cartridges:')
                seen = set(preload.keys())
                for _lyr, c_in, _c_out, h in events:
                    if c_in in seen:
                        continue
                    seen.add(c_in)
                    p('    MMU %d Slot %d  T%-2d  %s' % (
                        c_in // 4, c_in % 4, c_in,
                        format_color(c_in, color_names)))
        else:
            reason = layer_info.get('reason')
            detail = layer_info.get('reason_detail', '')
            if reason == 'too_many_colors':
                p('  Feasible: NO  (%s - needs mid-layer swaps)' % detail)
            elif reason == 'head_conflict':
                p('  Feasible: NO  (%s)' % detail)
                p('    Each head N can only hold one color at a time;')
                p('    colors with the same N (where N = T%%4) compete:')
                p('    head 0: T0, T4, T8, T12   head 1: T1, T5, T9, T13')
                p('    head 2: T2, T6, T10, T14  head 3: T3, T7, T11, T15')
                suggestion = layer_info.get('suggestion')
                if suggestion:
                    moves = [(old, new) for old, new in sorted(suggestion.items())
                             if old != new]
                    p('')
                    p('  Suggested rearrangement (minimal moves to enable layer mode):')
                    for old, new in moves:
                        old_ace, old_slot = old // 4, old % 4
                        new_ace, new_slot = new // 4, new % 4
                        p('    T%-2d  %s   MMU %d Slot %d  →  MMU %d Slot %d  (T%d)' % (
                            old, format_color(old, color_names),
                            old_ace, old_slot,
                            new_ace, new_slot, new))
                    p('    %d color(s) need to move; reslice with the new T-indices' % len(moves))
                    p('    or physically swap cartridges to the suggested MMU/slot.')
                else:
                    p('')
                    p('  No conflict-free remap found within %d MMU budget.' % num_aces)
                    p('  Either reduce the number of colors or increase --aces.')
            else:
                p('  Feasible: NO')

    p('=' * 60)

_E_VAL_RE = re.compile(r'\bE(-?\d*\.?\d+)')

def _is_extruding_move(line):
    """True for a G0/G1 move that advances the extruder (positive E). The
    language-independent boundary for the auto-load: the heads must be loaded
    before ANY filament is extruded (the prime/draw-line). Retracts (E<0) and
    non-move lines are ignored."""
    s = line.strip()
    if not (s.startswith('G1') or s.startswith('G0')):
        return False
    m = _E_VAL_RE.search(s)
    if not m:
        return False
    try:
        return float(m.group(1)) > 0
    except ValueError:
        return False

def _structural_inject_idx(lines):
    """Section boundary right before the first extruding move - the geometry-
    safe, slicer/locale-independent auto-load anchor. We inject at the boundary
    (nearest preceding blank line or ;===== section header) rather than right at
    the extrusion so the prime's own positioning move still runs AFTER the
    auto-load. Returns an index or None (no extrusion found / no boundary)."""
    ext_idx = None
    for idx, line in enumerate(lines):
        if _is_extruding_move(line):
            ext_idx = idx
            break
    if ext_idx is None:
        return None
    for j in range(ext_idx - 1, max(-1, ext_idx - 200), -1):
        s = lines[j].strip()
        if s == '' or (s.startswith(';') and '=====' in s):
            return j
    return ext_idx

def inject_auto_load(gcode):
    """Insert ACE_SWAP_HEAD calls for each used head AT the safest point
    that is past G28 + heating but before the first move that needs the
    initial tool's filament.

    Use case: replace the manual preload step before a multi-color
    print. The slicer's start gcode emits heating + G28 + bed leveling
    (and a bare T<initial_extruder> command for heater selection that
    can come BEFORE G28 - that's why we don't inject before the first
    T).

    Injection-point fallback chain (highest priority first):

      1. Right BEFORE the first SM_PRINT_PREEXTRUDE_FILAMENT line.
         This is Snapmaker's stock prime move - it lives AFTER G28 +
         M109 in the slicer's start gcode and BEFORE the first body
         move. It also extrudes from the initial tool, so the initial
         tool's filament must be loaded by then or the runout sensor
         triggers an id=523 pause. This is
         the safest anchor for prints that use a single tool or whose
         initial tool is never targeted by a `; Change Tool` marker.

      2. Right BEFORE the first '; Change Tool X -> Tool Y' marker
         (Orca multi-tool prints). This anchor is the boundary between
         start_gcode and the print body - but it is AFTER any prior
         SM_PRINT_PREEXTRUDE_FILAMENT, which is why it is fallback 2,
         not 1.

      3. Right BEFORE the first ACE_SWAP_HEAD HEAD= line. Catches
         single-color prints where rewrite() generated swaps.

    cmd_ACE_SWAP_HEAD's empty-head detection (ace.py) makes this work
    for fresh / unloaded heads - the unload phase is skipped when the
    sensor reports no filament and head_source is None, so the swap
    reduces to a pure load. Already-loaded heads with the correct
    (ACE, slot) hit the 'already on' short-circuit (no-op). Mismatched
    loaded heads get unloaded + reloaded.

    Initial mapping per head is discovered from the first ACE_SWAP_HEAD
    line for that head. Heads that appear only as bare T<n> get the
    default mapping (ACE 0, slot=head) - that's the state the rewrite
    assumes for the initial loadout.

    Returns (gcode_with_injection, count_of_heads_loaded).
    """
    lines = gcode.split('\n')

    cleaned = []
    in_block = False
    for ln in lines:
        ls = ln.strip()
        if ls.startswith('; multiACE auto-load: load'):
            in_block = True
            continue
        if in_block:
            if ls.startswith('; multiACE auto-load: end'):
                in_block = False
            continue
        cleaned.append(ln)
    lines = cleaned
    # Primary: structural anchor (section boundary before the first extrusion);
    # slicer/locale-independent. Comment anchors below stay as fallback.
    inject_idx = _structural_inject_idx(lines)

    if inject_idx is None:
        for idx, line in enumerate(lines):
            if '画起始线' in line or 'draw the starting line' in line.lower():
                inject_idx = idx
                break

    if inject_idx is None:
        for idx, line in enumerate(lines):
            if re.match(r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*\d+',
                        line.strip()):
                inject_idx = idx
                break

    if inject_idx is None:
        for idx, line in enumerate(lines):
            if 'SM_PRINT_PREEXTRUDE_FILAMENT' in line:
                inject_idx = idx
                break

    if inject_idx is None:
        for idx, line in enumerate(lines):
            if line.strip().startswith('ACE_SWAP_HEAD HEAD='):
                inject_idx = idx
                break
    initial = {}
    used_heads = set()

    body_start = inject_idx if inject_idx is not None else 0
    # Pre-anchor start-selection scan - the in-memory twin of the streaming
    # variant's scan (see inject_auto_load_to_file): a swap
    # the rewrite emitted BEFORE the anchor is the start selection; last
    # one per head wins, lines inside an old auto-load block are skipped
    # (this twin never had block stripping, so a stale INITIAL=1 line
    # would otherwise seed itself). No-op for standard exports.
    _in_old_block = False
    for i in range(0, body_start):
        ls_pre = lines[i].strip()
        if _in_old_block:
            if ls_pre.startswith('; multiACE auto-load: end'):
                _in_old_block = False
            continue
        if ls_pre.startswith('; multiACE auto-load: load'):
            _in_old_block = True
            continue
        m_pre = re.match(
            r'^ACE_SWAP_HEAD HEAD=(\d+) ACE=(\d+) SLOT=(\d+)'
            r'(?:\s+\S+=\S+)*\s*$', ls_pre)
        if m_pre:
            initial[int(m_pre.group(1))] = (int(m_pre.group(2)),
                                            int(m_pre.group(3)))
    for i in range(body_start, len(lines)):
        line = lines[i]
        ls = line.strip()
        m_t = re.match(r'^T([0-3])\s*$', ls)
        if m_t:
            head = int(m_t.group(1))
            used_heads.add(head)
            if head not in initial:

                j = i + 1
                # Skip blank/comment lines and head-mode background-swap stamps
                # (ACE_BG_SWAP/UNLOAD for the RELEASED head) between the bare T
                # and the arriving head's ACE_SWAP_HEAD - else this falls to the
                # (0, head) fallback and auto-loads the wrong ACE. Multi
                # emits no ACE_BG_ lines -> no-op there.
                while j < len(lines):
                    sj = lines[j].strip()
                    if (sj == '' or sj.startswith(';')
                            or sj.startswith('ACE_BG_')
                            or sj.startswith('ACE_SET_PURGE')):
                        j += 1
                        continue
                    break
                ace_m = None
                if j < len(lines):
                    ace_m = re.match(
                        r'^ACE_SWAP_HEAD HEAD=(\d+) ACE=(\d+) SLOT=(\d+)'
                        r'(?:\s+\S+=\S+)*\s*$',
                        lines[j].strip())
                if ace_m and int(ace_m.group(1)) == head:
                    initial[head] = (int(ace_m.group(2)), int(ace_m.group(3)))
                else:
                    initial[head] = (0, head)
            continue
        m = re.match(
            r'^ACE_SWAP_HEAD HEAD=(\d+) ACE=(\d+) SLOT=(\d+)(?:\s+\S+=\S+)*\s*$',
            ls)
        if m:
            head = int(m.group(1))
            used_heads.add(head)
            if head not in initial:
                initial[head] = (int(m.group(2)), int(m.group(3)))

    for head in used_heads:
        if head not in initial:
            initial[head] = (0, head)
    if inject_idx is None or not initial:
        return gcode, 0
    inject = ['', '; multiACE auto-load: load initial filaments']
    for head in sorted(initial):
        ace, slot = initial[head]
        # INITIAL=1: block-only flag, swap tail parks at discard instead of
        # restoring to the meaningless pre-block position (see the streaming
        # twin in inject_auto_load_to_file).
        inject.append('ACE_SWAP_HEAD HEAD=%d ACE=%d SLOT=%d INITIAL=1'
                      % (head, ace, slot))
    inject.append('; multiACE auto-load: end')
    inject.append('')
    new_lines = lines[:inject_idx] + inject + lines[inject_idx:]
    return '\n'.join(new_lines), len(initial)

def rewrite_for_mode(gcode, result, mode='optimize', num_aces=None):
    """Server-side entry point: apply the optimize or layer remap to
    an already-live-lookup-rewritten gcode body. `result` is what
    plan_loadout() returned for that body.

    Returns the rewritten gcode (string). Raises ValueError for
    invalid mode or when layer mode isn't feasible for this gcode."""
    if mode not in ('slicer', 'optimize', 'layer'):
        raise ValueError('mode must be slicer/optimize/layer')
    if mode == 'slicer':
        return gcode
    if mode == 'layer':
        layer_info = (result or {}).get('layer_info') or {}
        if not layer_info.get('feasible'):
            raise ValueError('layer mode not feasible for this gcode')
        if num_aces is not None and layer_info.get('aces_needed', 0) > num_aces:
            raise ValueError('layer mode needs %d MMUs, have %d' % (
                layer_info['aces_needed'], num_aces))
        new_gcode, _loadout = apply_layer_remap(gcode, layer_info)
        return new_gcode

    remap, _opt_swaps = compute_optimal_remap(result)
    if remap:
        return apply_remap(gcode, remap)
    return gcode

def _emit_progress(progress, seen, total, last_pr):
    """Helper: invoke `progress` if at least 1 MB has elapsed since
    `last_pr`. Returns the new last_pr value."""
    if progress is None or seen < last_pr + (1 << 20):
        return last_pr
    try:
        progress(seen, total)
    except Exception:
        pass
    return seen

def plan_loadout_from_file(in_path, num_aces=3, progress=None):
    """Memory-efficient wrapper around plan_loadout(). Streams the file
    line-by-line and keeps ONLY the lines plan_loadout actually parses:
    `; Change Tool X -> Tool Y` markers, `;LAYER_CHANGE` markers, the
    `; filament_colour = ...` / `; filament_type = ...` header lines,
    and bare `T<n>` commands. For a typical multi-color gcode this
    proxy is well under 1 % of the source size, so plan_loadout's
    in-memory analysis runs on hundreds of KB instead of tens of MB.

    Returns the same dict shape as plan_loadout() - None when no
    body toolchanges are found."""
    keep_re = re.compile(
        r'^(;\s*Change Tool|;\s*LAYER_CHANGE|;\s*filament\b|T\d{1,2}\s*$)',
        re.IGNORECASE)
    parts = []
    total = os.path.getsize(in_path) or 1
    seen = 0
    last_pr = 0
    with open(in_path, 'r', encoding='utf-8', errors='replace') as f:
        for line in f:
            seen += len(line.encode('utf-8', errors='ignore'))
            if keep_re.match(line):
                parts.append(line.rstrip('\n'))
            last_pr = _emit_progress(progress, seen, total, last_pr)
    proxy = '\n'.join(parts)
    del parts
    if progress is not None:
        try:
            progress(total, total)
        except Exception:
            pass
    return plan_loadout(proxy, num_aces=num_aces)

def apply_remap_to_file(in_path, out_path, remap, progress=None):
    """Streaming equivalent of apply_remap(gcode, remap). When remap
    is empty the input is just copied unchanged."""
    import shutil
    if not remap:
        if getattr(_JLOCAL, 'journal', None) is not None:
            # line by line, so the restore journal sees the copy
            with open(in_path, 'r', encoding='utf-8', errors='replace') as fin, \
                 open(out_path, 'w', encoding='utf-8') as fout:
                fin, fout = _journal_io(fin, fout)
                for line in fin:
                    fout.write(line)
        else:
            shutil.copyfile(in_path, out_path)
        if progress is not None:
            try:
                size = os.path.getsize(in_path)
                progress(size, size)
            except Exception:
                pass
        return

    def rm(s):
        try:
            return remap.get(int(s), int(s))
        except (TypeError, ValueError):
            return s

    bare_t_re      = re.compile(r'^T(\d{1,2})\s*$')
    m104_re        = re.compile(r'^M10[49]\b')
    pre_extrude_re = re.compile(r'SM_PRINT_PREEXTRUDE_FILAMENT INDEX=(\d+)')

    total = os.path.getsize(in_path) or 1
    seen = 0
    last_pr = 0
    with open(in_path, 'r', encoding='utf-8', errors='replace') as fin, \
         open(out_path, 'w', encoding='utf-8') as fout:
        fin, fout = _journal_io(fin, fout)
        for line in fin:
            seen += len(line.encode('utf-8', errors='ignore'))
            stripped = line.rstrip('\r\n')
            m = bare_t_re.match(stripped)
            if m:
                fout.write('T%d\n' % rm(m.group(1)))
            elif m104_re.match(stripped):
                fout.write(re.sub(
                    r'T(\d+)', lambda t: 'T%d' % rm(t.group(1)), line))
            else:
                fout.write(pre_extrude_re.sub(
                    lambda mm: 'SM_PRINT_PREEXTRUDE_FILAMENT INDEX=%d' % rm(mm.group(1)),
                    line))
            last_pr = _emit_progress(progress, seen, total, last_pr)
    if progress is not None:
        try:
            progress(total, total)
        except Exception:
            pass

def rewrite_to_file(in_path, out_path, progress=None, pickup_cleaning=False):
    """Streaming equivalent of rewrite(gcode). Same M104/M109 +
    SM_PRINT_PREEXTRUDE_FILAMENT handling, same body T4-T15 expansion
    + ACE_SWAP_HEAD dedupe + swap-back insertion. Returns
    (active_swaps, skipped_swaps, swapback_count) matching the
    in-memory version's contract."""
    m104_re   = re.compile(r'^M10[49]\b')
    drop_pre  = re.compile(r'^SM_PRINT_PREEXTRUDE_FILAMENT INDEX=([4-9]|1[0-5])\b')
    low_pre   = re.compile(r'^SM_PRINT_PREEXTRUDE_FILAMENT INDEX=([0-3])\b')
    change_t  = re.compile(r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*\d+')
    # Same marker, but capturing the ARRIVING slicer tool. apply_remap leaves
    # these comments intact precisely so downstream stages have a canonical
    # slicer-T source - and the flush matrix is indexed by slicer
    # filament, so this is the only correct key for the per-pair purge.
    change_to = re.compile(r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*(\d+)')
    bare_hi   = re.compile(r'^T([4-9]|1[0-5])\s*$')
    bare_lo   = re.compile(r'^T([0-3])\s*$')
    swap_re   = re.compile(
        r'^ACE_SWAP_HEAD HEAD=(\d+) ACE=(\d+) SLOT=(\d+)(?:\s+\S+=\S+)*\s*$')

    def fix_m104(line):
        return re.sub(r'T([4-9]|1[0-5])',
                      lambda t: 'T' + str(int(t.group(1)) % 4),
                      line)

    in_body = False
    body_start = _body_start_re(in_path)
    head_loaded = {0: (0, 0), 1: (0, 1), 2: (0, 2), 3: (0, 3)}
    # Which SLICER filament each head currently holds - the key the flush
    # matrix is indexed by, and the ONLY correct one for the per-pair purge
    # (PURGE_MATRIX_* const note).
    #
    # This used to be reconstructed as head_loaded[h][0]*4 + h, on the
    # assumption "slicer tool n <-> (ace=n//4, slot=n%4)". That holds only
    # when the slicer emits the multiACE virtual convention itself. After the
    # preflight's remap it does NOT: the matcher assigns colours to slots by
    # material/colour, so the virtual index and the slicer filament index are
    # different numbers and the lookup landed in the wrong row (on a real
    # 6-colour file 43% short on the most demanding transition, hidden
    # while every value clamped to the floor).
    # rewrite_head_mode_to_file never had this - it tracks cur_tool[head].
    head_slicer = {}
    # Per-pair purge sizing, PURGE_MATRIX_TOPUP_FRAC note.
    flush_matrix = (parse_flush_matrix_raw_from_file(in_path)
                    if PURGE_MATRIX_ENABLE else None)
    active = 0
    skipped = 0
    swapbacks = 0
    # Standby lines that provably leave the printing head below
    # min_extrude_temp (see scan_cooling_standbys). Empty for every file
    # without the collision, which then comes out byte-identical.
    standby_reasons = {}
    cooling_standbys = scan_cooling_standbys(in_path, lambda n: n % 4,
                                             standby_reasons)
    # Heads that already got their ONE forced prime (first use), as in the
    # head-mode preextrude scheme: per-swap FORCE primes are REDUNDANT (every
    # real swap already flushes 80mm + wipes via INNER_FLUSH) and HARMFUL -
    # the prime macro ends with only ~0.5mm retract vs the swap's 10mm
    # anti-ooze, so the head returns pressurised and drools blobs onto the
    # wipe tower. Only the FIRST prime per head is still needed (stock's
    # persisted once-per-index gate would skip it on upload/SD starts ->
    # half prime line); every later colour change is covered by the swap's
    # own flush.
    primed_first = set()

    # ANTI_OOZE look-ahead (second half of the head-mode preextrude scheme;
    # the prime removal above EXPOSES this): the swap's end-retract
    # must equal exactly what the slicer pushes back after the toolchange.
    # The old per-swap prime refilled the nozzle regardless and masked any
    # mismatch; without it, a toolchange the slicer does NOT un-retract
    # after (distributed wipe refill - straight into "CP TOOLCHANGE WIPE")
    # starts ~10mm lean with the fixed swap_anti_ooze_retract cushion.
    # Stamp each emitted swap with the ACTUAL un-retract
    # that follows its T (or ANTI_OOZE_NO_UNRETRACT when none does);
    # cmd_ACE_SWAP_HEAD reads the value mode-independently.
    post_t_unret = _scan_post_t_unretracts(in_path)

    def _ao_for(t_line_no):
        v = post_t_unret.get(t_line_no)
        return _fmt_anti_ooze(v if v is not None else ANTI_OOZE_NO_UNRETRACT)

    pending_head = None
    pending_line_no = None
    pending_blanks: list[str] = []
    # Last '; Change Tool X -> Tool Y' seen (Y), and its snapshot taken when
    # the bare T was parked - flush_pending_* runs one or more lines later.
    pending_slicer = None
    pending_slicer_tool = None

    def _purge_pair(head, arriving_virtual, arriving_slicer):
        """(t_from, t_to) for the flush matrix, as SLICER filament indices.

        With '; Change Tool' data present those indices are authoritative,
        so they are used even when the head's previous filament is not known
        yet (first arrival) - _matrix_purge_mm then returns None and the swap
        goes out unstamped, i.e. on the engine default. That is deliberate:
        the default is the value with field history behind it, so an unknown
        pair falls back to what has always been printed rather than to a
        guess from the wrong row."""
        if arriving_slicer is not None:
            return head_slicer.get(head), arriving_slicer
        # No Change Tool markers (single-tool export, or a slicer emitting
        # the multiACE virtual convention directly). There the old
        # reconstruction is correct, so those files stay byte-identical.
        prev = head_loaded.get(head)
        return ((prev[0] * 4 + head) if prev else None), arriving_virtual

    total = os.path.getsize(in_path) or 1
    seen = 0
    last_pr = 0

    def flush_pending_unmatched(fout):
        """Pending bare T<n> wasn't followed by ACE_SWAP_HEAD - emit
        it as a swap-back if the head currently holds a non-initial
        color. Swap-backs also count toward `active` because the
        in-memory rewrite() counts every ACE_SWAP_HEAD line in the
        output, regardless of provenance."""
        nonlocal pending_head, pending_line_no, swapbacks, active
        nonlocal pending_slicer_tool
        if pending_head is None:
            return
        head = pending_head
        t_no = pending_line_no
        arriving = pending_slicer_tool
        pending_head = None
        pending_line_no = None
        pending_slicer_tool = None
        initial_key = (0, head)
        fout.write('T%d\n' % head)
        for b in pending_blanks:
            fout.write(b)
        pending_blanks.clear()
        # Resolve the pair BEFORE recording the arrival - _purge_pair reads
        # what the head held until now. The arrival is recorded either way:
        # a same-colour return emits no swap but the head still holds it.
        _pf, _pt = _purge_pair(head, head, arriving)
        if arriving is not None:
            head_slicer[head] = arriving
        if head_loaded.get(head) != initial_key:
            _pp = _matrix_purge_mm(flush_matrix, _pf, _pt)
            if _pp is not None:
                fout.write('ACE_SET_PURGE LENGTH=%d\n' % _pp)
            fout.write('ACE_SWAP_HEAD HEAD=%d ACE=0 SLOT=%d ANTI_OOZE=%s\n'
                       % (head, head, _ao_for(t_no)))
            swapbacks += 1
            active += 1
            head_loaded[head] = initial_key
        elif pickup_cleaning:
            # Bare-T same-colour return (head at its initial slot, no swap-back)
            # = no cleaning move. Stamp a Pickup-Clean (no-op unless enabled).
            fout.write('ACE_PICKUP_CLEAN HEAD=%d\n' % head)

    def flush_pending_paired(fout):
        """Pending bare T was followed by ACE_SWAP_HEAD - emit it
        and let the swap handler update head_loaded."""
        nonlocal pending_head, pending_line_no, pending_slicer_tool
        if pending_head is None:
            return
        head = pending_head
        if pending_slicer_tool is not None:
            head_slicer[head] = pending_slicer_tool
        pending_head = None
        pending_line_no = None
        pending_slicer_tool = None
        fout.write('T%d\n' % head)
        for b in pending_blanks:
            fout.write(b)
        pending_blanks.clear()

    with open(in_path, 'r', encoding='utf-8', errors='replace') as fin, \
         open(out_path, 'w', encoding='utf-8') as fout:
        fin, fout = _journal_io(fin, fout)
        for _raw_no, line in enumerate(fin):
            seen += len(line.encode('utf-8', errors='ignore'))
            stripped = line.rstrip('\r\n')

            if m104_re.match(stripped):
                if pending_head is not None:
                    flush_pending_unmatched(fout)
                if _raw_no in cooling_standbys:
                    fout.write(_dropped_standby_comment(
                        stripped, standby_reasons.get(_raw_no)))
                else:
                    fout.write(fix_m104(line))
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            mdp = drop_pre.match(stripped)
            if mdp:
                if pending_head is not None:
                    flush_pending_unmatched(fout)
                # A swapped colour's preextrude (INDEX 4-15): dropped. Only
                # the head's very FIRST prime is emitted (FORCE=1 - stock's
                # persisted once-per-index gate would skip an un-forced one
                # on upload/SD starts -> half prime line); every later swap
                # is covered by the swap's own 80mm flush + wipe. See the
                # primed_first comment above (head-mode scheme port).
                hpre = int(mdp.group(1)) % 4
                if hpre not in primed_first:
                    primed_first.add(hpre)
                    fout.write(
                        'SM_PRINT_PREEXTRUDE_FILAMENT INDEX=%d FORCE=1\n' % hpre)
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            if not in_body and body_start.match(stripped):
                in_body = True

            # Track the arriving slicer filament for the per-pair purge. Has
            # to be matched on EVERY line, not inside the in_body guard above:
            # that one fires exactly once, on the transition. Matched before
            # the pre-body branch too, so the initial tool seeds head_slicer.
            _mct = change_to.match(stripped)
            if _mct:
                pending_slicer = int(_mct.group(1))

            if not in_body:
                if pending_head is not None:
                    flush_pending_unmatched(fout)
                m = bare_hi.match(stripped)
                if m:
                    n = int(m.group(1))
                    fout.write('T%d\n' % (n % 4))
                    fout.write(START_TOOL_MARK % (n % 4, n // 4, n % 4))
                else:
                    fout.write(line)
                    m = bare_lo.match(stripped)
                    if m:
                        n = int(m.group(1))
                        fout.write(START_TOOL_MARK % (n, 0, n))
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            if pending_head is not None:
                if not stripped.strip():

                    pending_blanks.append(line)
                    last_pr = _emit_progress(progress, seen, total, last_pr)
                    continue
                if stripped.startswith('ACE_SWAP_HEAD'):
                    flush_pending_paired(fout)

                else:
                    flush_pending_unmatched(fout)

            # An initial-slot colour's preextrude (INDEX 0-3). First
            # occurrence per head -> FORCE=1 (covers the FIRST load of each
            # head, the reported "no swaps, 4 ACE colours, prime skipped per
            # head" case - stock's persisted gate skips un-forced lines on
            # upload/SD starts). Every later occurrence (swap-backs) is
            # DROPPED: the swap-back's own flush covers it, and a stock
            # un-forced line with a fresh gate would re-pressurise the head
            # right after the anti-ooze retract (the tower-blob mechanism,
            # see primed_first above).
            mlp = low_pre.match(stripped)
            if mlp:
                h = int(mlp.group(1))
                if h not in primed_first:
                    primed_first.add(h)
                    fout.write(
                        'SM_PRINT_PREEXTRUDE_FILAMENT INDEX=%d FORCE=1\n' % h)
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            m = swap_re.match(stripped)
            if m:
                head = int(m.group(1)); ace = int(m.group(2)); slot = int(m.group(3))
                key = (ace, slot)
                if head_loaded.get(head) == key:
                    fout.write('; ' + stripped + '  ; skipped (already loaded)\n')
                    skipped += 1
                else:
                    head_loaded[head] = key
                    fout.write(line if line.endswith('\n') else (line + '\n'))
                    active += 1
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            m = bare_hi.match(stripped)
            if m:
                n = int(m.group(1))
                head = n % 4
                ace = n // 4
                fout.write('T%d\n' % head)
                key = (ace, head)
                # Pair before arrival (see flush_pending_unmatched).
                _pf, _pt = _purge_pair(head, n, pending_slicer)
                if pending_slicer is not None:
                    head_slicer[head] = pending_slicer
                if head_loaded.get(head) == key:
                    fout.write('; ACE_SWAP_HEAD HEAD=%d ACE=%d SLOT=%d  ; skipped (already loaded)\n' % (
                        head, ace, head))
                    skipped += 1
                else:
                    _pp = _matrix_purge_mm(flush_matrix, _pf, _pt)
                    if _pp is not None:
                        fout.write('ACE_SET_PURGE LENGTH=%d\n' % _pp)
                    fout.write('ACE_SWAP_HEAD HEAD=%d ACE=%d SLOT=%d '
                               'ANTI_OOZE=%s\n' % (
                        head, ace, head, _ao_for(_raw_no)))
                    head_loaded[head] = key
                    active += 1
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            m = bare_lo.match(stripped)
            if m:
                pending_head = int(m.group(1))
                pending_line_no = _raw_no
                # Snapshot: flush_pending_* runs one or more lines later.
                pending_slicer_tool = pending_slicer
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            fout.write(line)
            last_pr = _emit_progress(progress, seen, total, last_pr)

        if pending_head is not None:
            flush_pending_unmatched(fout)

    if progress is not None:
        try:
            progress(total, total)
        except Exception:
            pass
    return active, skipped, swapbacks

def inject_auto_load_to_file(in_path, out_path, progress=None, only_heads=None,
                             bg_heads=None, bg_units=None, bg_initial=None):
    """Streaming equivalent of inject_auto_load(gcode).

    Three passes:
      A. Find the injection anchor (highest priority across the four
         anchor types) and the byte ranges of any pre-existing auto-
         load block(s) to strip.
      B. Re-scan from the anchor onwards (skipping stripped ranges) to
         build initial[head] = (ace, slot) with the same logic as the
         in-memory inject_auto_load: bare T<head> peeks ahead for a
         paired ACE_SWAP_HEAD HEAD=<head>; if absent the head defaults
         to (0, head). Heads first seen as a direct ACE_SWAP_HEAD use
         that swap's (ace, slot).
      C. Write the output, injecting the auto-load block right before
         the anchor line and dropping any old-block lines.

    The previous single-pass implementation took the file's first
    ACE_SWAP_HEAD HEAD=X anywhere as initial[X]. That meant the bare
    T<head> at print start (no following swap) was ignored and
    initial[head] inherited from a much later mid-print swap - wrong
    cartridge auto-loaded for the print's initial tool.

    Anchor priority (must match the in-memory inject_auto_load):
      1. First line containing the Snapmaker prime-line section header
         ('画起始线') - anchors BEFORE the inline prime so the auto-
         load completes before the runout sensor fires on prime.
      2. First '; Change Tool X -> Tool Y' marker (Orca multi-tool).
      3. First SM_PRINT_PREEXTRUDE_FILAMENT line (fallback for
         single-tool prints without Change Tool markers).
      4. First ACE_SWAP_HEAD HEAD= line."""
    preextr_re = re.compile(r'^SM_PRINT_PREEXTRUDE_FILAMENT\b')
    chg_re     = re.compile(r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*(\d+)')
    # Tolerate trailing KEY=VAL flags: the head-mode rewrite emits
    # "ACE_SWAP_HEAD ... SKIP_POS_RESTORE=1". The old $-anchored
    # pattern silently missed those swaps, so pass B never saw the paired
    # swap and every head fell back to the (0, head) default -> the injected
    # auto-load block loaded ACE 0 / slot==head instead of the assignment
    # (wrong ACE at print start, head_source wrong, FA armed on the wrong
    # ACE). Plain multi swaps (no flags) match exactly as before.
    swap_re    = re.compile(
        r'^ACE_SWAP_HEAD HEAD=(\d+) ACE=(\d+) SLOT=(\d+)(?:\s+\S+=\S+)*\s*$')
    bare_t_re  = re.compile(r'^T([0-3])\s*$')
    auto_load_re = re.compile(r'^;\s*multiACE auto-load:\s')
    heat_re    = re.compile(r'^M10[49]\b[^;]*?\bS(\d+(?:\.\d+)?)')
    heat_t_re  = re.compile(r'^M10[49]\b[^;]*?\bT(\d+)')
    # First print temperature per head after the anchor (None = no T given).
    print_temp: dict = {}
    # Last heater target per head before the anchor.
    pre_temp: dict = {}

    first_huaqi   = None
    first_chg     = None
    first_preextr = None
    first_swap    = None
    # structural anchor: nearest section boundary before the first extrusion
    first_ext     = None   # line_no of the first extruding move
    ext_boundary  = None   # boundary line_no captured when first_ext was hit
    last_boundary = None   # running nearest blank / ;===== header

    in_old_block = False
    old_block_ranges: list[tuple[int, int]] = []
    block_start = None
    last_line_no = -1
    total = os.path.getsize(in_path) or 1

    with open(in_path, 'r', encoding='utf-8', errors='replace') as fin:
        for line_no, line in enumerate(fin):
            last_line_no = line_no
            stripped = line.rstrip('\r\n')
            ls_strip = stripped.strip()

            if in_old_block:
                if ls_strip.startswith('; multiACE auto-load: end'):
                    old_block_ranges.append((block_start, line_no))
                    in_old_block = False
                    block_start = None
                continue
            if ls_strip.startswith('; multiACE auto-load: load'):
                in_old_block = True
                block_start = line_no
                continue

            if first_ext is None:
                if ls_strip == '' or (ls_strip.startswith(';') and '=====' in ls_strip):
                    last_boundary = line_no
                elif _is_extruding_move(stripped):
                    first_ext = line_no
                    ext_boundary = last_boundary

            if first_huaqi is None and ('画起始线' in stripped
                    or 'draw the starting line' in stripped.lower()):
                first_huaqi = line_no
            if first_chg is None and chg_re.match(stripped):
                first_chg = line_no
            if first_preextr is None and preextr_re.match(stripped):
                first_preextr = line_no
            if first_swap is None and stripped.startswith('ACE_SWAP_HEAD HEAD='):
                first_swap = line_no

    if in_old_block and block_start is not None:
        old_block_ranges.append((block_start, last_line_no))

    # Primary: structural anchor (section boundary before the first extrusion).
    # If an extrusion was found but no boundary precedes it, fall back to the
    # extrusion line itself; then the locale-specific comment anchors.
    structural = ext_boundary if ext_boundary is not None else first_ext
    anchor_line_no = None
    for candidate in (structural, first_huaqi, first_chg, first_preextr, first_swap):
        if candidate is not None:
            anchor_line_no = candidate
            break

    in_block_set = set()
    for (a, b) in old_block_ranges:
        for j in range(a, b + 1):
            in_block_set.add(j)

    initial: dict[int, tuple[int, int]] = {}
    used_heads: set[int] = set()
    pending_t_head: int | None = None
    first_seen_head: int | None = None  # first tool used after the anchor
    # Start tool selected before the anchor (START_TOOL_MARK), LAST per head.
    start_sel: dict[int, tuple[int, int]] = {}
    # Pre-extrude lines ahead of the anchor: {line_no: head}. In multi mode
    # they would prime a head the block below has not loaded yet.
    pre_preextr: dict[int, int] = {}
    pre_idx_re = re.compile(r'^SM_PRINT_PREEXTRUDE_FILAMENT\b.*?\bINDEX=(\d+)')

    if anchor_line_no is not None:
        # Pre-anchor start-selection scan (head mode): a MODIFIED start
        # gcode can emit the
        # '; Change Tool' marker before the anchor - the rewrite then
        # flips in_body there and emits a REAL swap for the start tool,
        # which pass B below never sees (line_no < anchor skip). The head
        # fell back to the (0, head) default and the injected block
        # OVERWROTE the correct pre-anchor load (load right, unload, load
        # wrong). A swap the rewrite emitted before the anchor IS the
        # state at the anchor - read it instead of guessing. Rules:
        #  - LAST swap per head wins (the state AT the anchor, mirroring
        #    the runtime), pass B's first-wins guards then keep it;
        #  - old auto-load block ranges are skipped like everywhere else;
        #  - standard exports have NO pre-anchor swaps (in_body flips
        #    after the anchor), so this is a byte-identical no-op there.
        # This is NOT the old 'first ACE_SWAP_HEAD anywhere' logic whose
        # regression the swap_re comment documents - the restriction to
        # the pre-anchor region is the whole difference: a swap there is
        # by definition the start selection.
        with open(in_path, 'r', encoding='utf-8', errors='replace') as fin:
            for line_no, line in enumerate(fin):
                if line_no >= anchor_line_no:
                    break
                if line_no in in_block_set:
                    continue
                m_h = heat_re.match(line.strip())
                if m_h:
                    # LAST target before the block = what the head is at.
                    m_ht = heat_t_re.match(line.strip())
                    pre_temp[int(m_ht.group(1)) if m_ht else None] = (
                        float(m_h.group(1)))
                m_s = swap_re.match(line.strip())
                if m_s:
                    initial[int(m_s.group(1))] = (int(m_s.group(2)),
                                                  int(m_s.group(3)))
                m_st = START_TOOL_RE.match(line.strip())
                if m_st:
                    start_sel[int(m_st.group(1))] = (int(m_st.group(2)),
                                                     int(m_st.group(3)))
                m_px = pre_idx_re.match(line.strip())
                if m_px:
                    pre_preextr[line_no] = int(m_px.group(1)) % 4
        with open(in_path, 'r', encoding='utf-8', errors='replace') as fin:
            for line_no, line in enumerate(fin):
                if line_no < anchor_line_no:
                    continue
                if line_no in in_block_set:
                    continue
                stripped = line.strip()

                m_h = heat_re.match(stripped)
                if m_h and float(m_h.group(1)) >= BLOCK_PRIME_MIN_TEMP:
                    m_ht = heat_t_re.match(stripped)
                    print_temp.setdefault(
                        int(m_ht.group(1)) if m_ht else None,
                        float(m_h.group(1)))

                if pending_t_head is not None:
                    # Skip blank/comment lines AND the head-mode background-swap
                    # stamps (ACE_BG_SWAP/ACE_BG_UNLOAD for the RELEASED head)
                    # that sit between the bare T and the arriving head's
                    # ACE_SWAP_HEAD - otherwise the parser bails to the
                    # (0, head) fallback below and the auto-load loads the
                    # arriving head from the WRONG ACE (the 1:1 guard then
                    # refuses the swap and the print halts). Multi emits no
                    # ACE_BG_ lines so
                    # this is a no-op there (byte-identical, no gating needed).
                    m_st = START_TOOL_RE.match(stripped)
                    if m_st and int(m_st.group(1)) == pending_t_head:
                        # The start tool select sits after the anchor: its
                        # mark is the pairing a body T gets from its swap.
                        if pending_t_head not in initial:
                            initial[pending_t_head] = (int(m_st.group(2)),
                                                       int(m_st.group(3)))
                        used_heads.add(pending_t_head)
                        pending_t_head = None
                        continue
                    if (stripped == '' or stripped.startswith(';')
                            or stripped.startswith('ACE_BG_')
                            or stripped.startswith('ACE_SET_PURGE')):
                        continue
                    m_s = swap_re.match(stripped)
                    if m_s and int(m_s.group(1)) == pending_t_head:
                        if pending_t_head not in initial:
                            initial[pending_t_head] = (int(m_s.group(2)),
                                                       int(m_s.group(3)))
                        used_heads.add(pending_t_head)
                        pending_t_head = None
                        continue
                    if pending_t_head not in initial:
                        initial[pending_t_head] = (0, pending_t_head)
                    used_heads.add(pending_t_head)
                    pending_t_head = None

                m_t = bare_t_re.match(stripped)
                if m_t:
                    head = int(m_t.group(1))
                    used_heads.add(head)
                    if first_seen_head is None:
                        first_seen_head = head
                    if head not in initial:
                        pending_t_head = head
                    continue

                m_s = swap_re.match(stripped)
                if m_s:
                    head = int(m_s.group(1))
                    used_heads.add(head)
                    if first_seen_head is None:
                        first_seen_head = head
                    if head not in initial:
                        initial[head] = (int(m_s.group(2)), int(m_s.group(3)))

        if pending_t_head is not None and pending_t_head not in initial:
            initial[pending_t_head] = (0, pending_t_head)
            used_heads.add(pending_t_head)

    # The start tool prints (prime line, first layer) even when the body never
    # changes tool - a one-colour export has no T after the anchor at all, so
    # without this the start head got no auto-load and printed whatever it
    # held. Only heads the body did not resolve take the mark.
    for head, sel in start_sel.items():
        if head not in used_heads:
            used_heads.add(head)
            initial.setdefault(head, sel)
            if first_seen_head is None:
                first_seen_head = head

    for head in used_heads:
        if head not in initial:
            initial[head] = (0, head)

    # Head mode: only the ACE-driven (swap) head is auto-loaded via ACE_SWAP_HEAD;
    # feeder/pinned heads are loaded natively (side feeder) before the print, not
    # in the gcode - so drop them from the auto-load block. only_heads=None keeps
    # the multi behaviour (all used heads).
    if only_heads is not None:
        initial = {h: v for h, v in initial.items() if h in only_heads}
    # Multi mode: a start G-code pre-extrude ahead of the block primes a
    # head the block has not loaded yet; on an empty head the stock runout
    # check stops the print before the block runs. Move it behind the loads,
    # like head mode does with its start-tool prime. Head mode already drops
    # these lines in its rewrite, so only multi is touched.
    moved_preextr: dict[int, int] = {}
    if only_heads is None:
        moved_preextr = {ln: h for ln, h in pre_preextr.items()
                         if h in initial and ln not in in_block_set}

    inject_block: list[str] = []
    if initial:
        inject_heads = sorted(initial.keys())
        inject_block.append('; multiACE auto-load: load %d head(s)\n' %
                            len(inject_heads))
        inject_block.append('; multiACE processed: format=%d\n'
                            % PP_FORMAT_VERSION)
        # Clear any stale per-pair purge override from a previous print
        # (PURGE_MATRIX_* const note): the override is process-lifetime in
        # Klipper, so a processed print always starts from the config
        # default and only its own stamps apply.
        inject_block.append('ACE_SET_PURGE RESET=1\n')
        # [PROTOTYPE] Background the initial-load phase (BG_INITIAL_LOAD): pair
        # (inline head, bg-enabled next head) so the second loads in the
        # background while the first loads inline. The leading ACE_BG_SWAP
        # kicks off the async bg-load (unload-if-loaded + load + prime); the
        # head's own ACE_SWAP_HEAD below is then a no-op arrival that the
        # pick-check verifies at first body use. Only bg-enabled heads (open
        # dock) are backgrounded; a busy engine makes the bg refuse -> the
        # arrival ACE_SWAP_HEAD loads it inline (graceful). Head mode only
        # (only_heads set); multi keeps the plain sequential block.
        # bg_initial: the printer's [ace_bg_swap] initial_load (None = the
        # module default). bg_units: multi mode, the MMUs that move one lane
        # while another runs (ace2k); a head whose initial spool sits on any
        # other unit loads inline. None = no limit (head mode).
        _bg_set = set(bg_heads or ())
        _bg_on = BG_INITIAL_LOAD if bg_initial is None else bool(bg_initial)
        _use_bg = (_bg_on and only_heads is not None and bool(_bg_set))
        if _use_bg:
            # The head the start gcode selects is the ACTIVE toolhead when
            # the block runs, and a bg swap refuses the active head (HW
            # 2026-11-28: the start tool was the bg partner, its bg swap
            # skipped, it loaded inline after its pair partner). It loads
            # first and inline; the others pair up behind it.
            if start_sel:
                _active = set(start_sel)
            elif first_seen_head is not None:
                _active = {first_seen_head}
            else:
                _active = set()
            _bg_set -= _active
            inject_heads = ([h for h in inject_heads if h in _active]
                            + [h for h in inject_heads if h not in _active])
        i = 0
        while i < len(inject_heads):
            h = inject_heads[i]
            a, s = initial[h]
            hb = inject_heads[i + 1] if i + 1 < len(inject_heads) else None
            if (_use_bg and hb is not None and hb in _bg_set
                    and (bg_units is None or initial[hb][0] in bg_units)):
                ab, sb = initial[hb]
                inject_block.append(
                    'ACE_BG_SWAP HEAD=%d ACE=%d SLOT=%d ANTI_OOZE=%s QUIET=1\n'
                    % (hb, ab, sb, _fmt_anti_ooze(ANTI_OOZE_NO_UNRETRACT)))
                # INITIAL=1: the swap tail parks at the discard position
                # instead of restoring to the meaningless pre-block pos
                # (the bed CENTER - the primed head stood there oozing while
                # the bg partner's arrival waited). Block-only flag; body
                # swaps keep the full pos-restore semantics.
                inject_block.append(
                    'ACE_SWAP_HEAD HEAD=%d ACE=%d SLOT=%d INITIAL=1\n'
                    % (h, a, s))
                inject_block.append(
                    'ACE_SWAP_HEAD HEAD=%d ACE=%d SLOT=%d INITIAL=1\n'
                    % (hb, ab, sb))
                i += 2
            else:
                inject_block.append(
                    'ACE_SWAP_HEAD HEAD=%d ACE=%d SLOT=%d INITIAL=1\n'
                    % (h, a, s))
                i += 1
        # Head mode: the initial tool prints right after this block, but its
        # slicer preextrude line was dropped by rewrite_head_mode_to_file (it
        # sits BEFORE this block in the file, when the head is not loaded yet).
        # Prime it here, after all loads - it never got one otherwise (the
        # never-primed-initial-head bug). Inside the
        # block markers so a re-process strips + re-adds it (idempotent).
        # only_heads gate keeps multi byte-identical (multi keeps the slicer's
        # own start-gcode preextrude line instead).
        def _block_prime_temp(h):
            t = pre_temp.get(h, pre_temp.get(None))
            if t is None or t < BLOCK_PRIME_MIN_TEMP:
                t = print_temp.get(h, print_temp.get(None,
                                                     BLOCK_PRIME_DEFAULT_TEMP))
            return int(round(t))
        for h in sorted(set(moved_preextr.values())):
            inject_block.append('SM_PRINT_PREEXTRUDE_FILAMENT INDEX=%d '
                                'FORCE=1 TEMP=%d\n' % (h, _block_prime_temp(h)))
        if (only_heads is not None and first_seen_head is not None
                and first_seen_head in initial):
            # TEMP= makes stock heat before it extrudes. Without it stock
            # primes at the current target, and a start gcode that only
            # preheated the head sits right at min_extrude_temp there.
            prime_temp = pre_temp.get(first_seen_head, pre_temp.get(None))
            if prime_temp is None or prime_temp < BLOCK_PRIME_MIN_TEMP:
                prime_temp = print_temp.get(
                    first_seen_head,
                    print_temp.get(None, BLOCK_PRIME_DEFAULT_TEMP))
            inject_block.append('SM_PRINT_PREEXTRUDE_FILAMENT INDEX=%d '
                                'FORCE=1 TEMP=%d\n'
                                % (first_seen_head, int(round(prime_temp))))
        inject_block.append('; multiACE auto-load: end\n')

    seen = 0
    last_pr = 0
    injected = False
    with open(in_path, 'r', encoding='utf-8', errors='replace') as fin, \
         open(out_path, 'w', encoding='utf-8') as fout:
        fin, fout = _journal_io(fin, fout)
        for line_no, line in enumerate(fin):
            seen += len(line.encode('utf-8', errors='ignore'))
            if line_no in in_block_set:
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue
            if line_no in moved_preextr and injected is False:
                fout.write('; multiACE moved into the auto-load block: %s\n'
                           % line.strip())
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue
            if (not injected and anchor_line_no is not None
                    and line_no == anchor_line_no and inject_block):
                for b in inject_block:
                    fout.write(b)
                injected = True
            fout.write(line)
            last_pr = _emit_progress(progress, seen, total, last_pr)
    if progress is not None:
        try:
            progress(total, total)
        except Exception:
            pass
    return len(initial)

def apply_layer_remap_to_file(in_path, out_path, layer_info, progress=None):
    """Streaming equivalent of apply_layer_remap. Mirrors the in-memory
    semantics exactly: parses the original target Y from each
    `; Change Tool X -> Tool Y` comment, and on the NEXT bare T or
    M104/M109 line rewrites the T value to `T<head + 4*ace>` derived
    from current_slot[Y] (which advances as layer events fire on
    each ;LAYER_CHANGE)."""
    if not layer_info or not layer_info.get('feasible'):
        total = os.path.getsize(in_path) or 1
        seen = 0
        last_pr = 0
        with open(in_path, 'r', encoding='utf-8', errors='replace') as fin, \
             open(out_path, 'w', encoding='utf-8') as fout:
            fin, fout = _journal_io(fin, fout)
            for line in fin:
                seen += len(line.encode('utf-8', errors='ignore'))
                fout.write(line)
                last_pr = _emit_progress(progress, seen, total, last_pr)
        if progress is not None:
            try:
                progress(total, total)
            except Exception:
                pass
        return None

    initial = dict(layer_info.get('initial_loadout') or {})
    events = list(layer_info.get('events') or [])

    current_slot = {c: (h, c // 4) for c, h in initial.items()}
    events_by_layer: dict[int, list[tuple[int, int, int]]] = {}
    for i, c_in, c_out, h in events:
        events_by_layer.setdefault(i, []).append((c_in, c_out, h))

    loadout: dict[tuple[int, int], int] = {}
    for c, h in initial.items():
        loadout[(0, h)] = c
    ace_counter_pre = [0, 0, 0, 0]
    for (i, c_in, c_out, h) in events:
        ace_counter_pre[h] += 1
        loadout[(ace_counter_pre[h], h)] = c_in

    change_re = re.compile(
        r'^(;\s*Change Tool\s*\d+\s*->\s*Tool\s*)(\d+)(.*)$')
    bare_re   = re.compile(r'^T(\d{1,2})\s*$')
    m104_re   = re.compile(r'^(M10[49]\b.*)$')
    layer_re  = re.compile(r'^;\s*LAYER_CHANGE')
    chg_t_re  = re.compile(r'^;\s*Change Tool\s*\d+\s*->\s*Tool\s*\d+')

    layer_idx = 0
    pending_target: int | None = None
    head_ace_counter = [0, 0, 0, 0]
    in_body = False

    def advance_to_layer(new_idx: int) -> None:
        nonlocal layer_idx
        for ll in range(layer_idx + 1, new_idx + 1):
            for c_in, c_out, h in events_by_layer.get(ll, []):
                head_ace_counter[h] += 1
                ace = head_ace_counter[h]
                current_slot[c_in] = (h, ace)
        layer_idx = new_idx

    def m104_repl(line: str, pt: int) -> str:
        h, ace = current_slot.get(pt, (pt % 4, pt // 4))
        target = 'T%d' % (h + 4 * ace)
        def _r(mm):
            return target if int(mm.group(1)) == pt else mm.group(0)
        return re.sub(r'T(\d{1,2})', _r, line)

    total = os.path.getsize(in_path) or 1
    seen = 0
    last_pr = 0
    with open(in_path, 'r', encoding='utf-8', errors='replace') as fin, \
         open(out_path, 'w', encoding='utf-8') as fout:
        fin, fout = _journal_io(fin, fout)
        for line in fin:
            seen += len(line.encode('utf-8', errors='ignore'))
            stripped = line.rstrip('\r\n')
            s = stripped.strip()

            if not in_body:
                if chg_t_re.match(s):
                    in_body = True
                else:
                    fout.write(line)
                    last_pr = _emit_progress(progress, seen, total, last_pr)
                    continue

            if layer_re.match(s):
                advance_to_layer(layer_idx + 1)
                fout.write(line)
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            mc = change_re.match(s)
            if mc:
                pending_target = int(mc.group(2))
                fout.write(line)
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            mb = bare_re.match(s)
            if mb and pending_target is not None:
                h, ace = current_slot.get(pending_target,
                                          (pending_target % 4,
                                           pending_target // 4))
                fout.write('T%d\n' % (h + 4 * ace))
                pending_target = None
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            mh = m104_re.match(s)
            if mh and pending_target is not None:
                fout.write(m104_repl(line.rstrip('\n'), pending_target) + '\n')
                last_pr = _emit_progress(progress, seen, total, last_pr)
                continue

            fout.write(line)
            last_pr = _emit_progress(progress, seen, total, last_pr)
    if progress is not None:
        try:
            progress(total, total)
        except Exception:
            pass
    return loadout

def main():

    args = sys.argv[1:]
    num_aces = None
    optimize = False
    layer_mode = False
    auto_load = True
    live_lookup_host = None
    strict_color = False
    fuzzy_max_distance = None
    if '--aces' in args:
        i = args.index('--aces')
        num_aces = int(args[i + 1])
        del args[i:i + 2]
    if '--optimize' in args:
        args.remove('--optimize')
        optimize = True
    if '--layer' in args:
        args.remove('--layer')
        layer_mode = True
    if '--no-auto-load' in args:
        args.remove('--no-auto-load')
        auto_load = False
    if '--auto-load' in args:

        args.remove('--auto-load')
        auto_load = True
    if '--live-lookup' in args:
        i = args.index('--live-lookup')

        next_arg = args[i + 1] if i + 1 < len(args) else None
        if next_arg and not next_arg.lower().endswith(('.gcode', '.gco', '.g')):
            live_lookup_host = next_arg
            del args[i:i + 2]
        else:
            live_lookup_host = os.environ.get('MULTIACE_HOST', '127.0.0.1')
            del args[i]
    if '--strict-material' in args:

        args.remove('--strict-material')
    if '--strict-color' in args:
        args.remove('--strict-color')
        strict_color = True
    if '--fuzzy-color' in args:
        i = args.index('--fuzzy-color')
        next_arg = args[i + 1] if i + 1 < len(args) else None
        if next_arg and not next_arg.lower().endswith(('.gcode', '.gco', '.g')):
            try:
                fuzzy_max_distance = int(next_arg)
                del args[i:i + 2]
            except ValueError:
                fuzzy_max_distance = 30
                del args[i]
        else:
            fuzzy_max_distance = 30
            del args[i]
    filepath = args[0]

    with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
        gcode = f.read()

    if num_aces is None:
        num_aces = infer_num_aces(gcode)
        print('Auto-detected %d MMU(s) from slicer T-index assignment '
              '(override with --aces N if needed)' % num_aces)

    if live_lookup_host is not None:
        # Manual/TPU head set -> live-lookup colour matching is disabled (it
        # works off ACE slots and can't place a hand-fed manual head). Abort
        # here, consistent with the web preflight; lookup_live_slots itself is
        # left untouched (Pro matcher reuses it).
        if host_has_manual_head(live_lookup_host):
            print('ERROR: a toolhead is set to manual - live-lookup '
                  'colour matching is disabled (cannot place a hand-fed manual '
                  'head). Switch the head back to auto, or run without '
                  '--live-lookup.', file=sys.stderr)
            sys.exit(2)
        live_slots = lookup_live_slots(live_lookup_host)
        if live_slots is None:
            print('ERROR: live-lookup failed (printer unreachable). '
                  'Either fix connectivity or remove --live-lookup.',
                  file=sys.stderr)
            sys.exit(1)
        if not live_slots:
            print('ERROR: live-lookup returned 0 loaded slots - load filaments '
                  'first (e.g. ACEB__Load_All) and try again.',
                  file=sys.stderr)
            sys.exit(1)

        print('Read printer loadout (live, %d slot(s)):' % len(live_slots))
        for s in sorted(live_slots, key=lambda x: (x['ace'], x['slot'])):
            color_str = format_color_hex_rgb(s['color']) if s['color'] else '(no color)'
            material = s['material'] or '?'
            name = approx_color_name(s['color']) if s['color'] else ''
            label = (' %s' % name) if name and name.lower() != (s['color'] or '').lstrip('#').lower() else ''
            print('  MMU %d Slot %d  %-6s %s%s' % (
                s['ace'], s['slot'], material, color_str, label))
        slicer_colors = parse_color_names(gcode)
        slicer_types = parse_filament_types(gcode)

        missing_mats = check_material_availability(slicer_types, live_slots)
        if missing_mats:
            print('ERROR: the slicer needs filament(s) of material(s) '
                  'that are not loaded anywhere on the printer:',
                  file=sys.stderr)
            for m in missing_mats:

                ts = sorted(t for t, mat in slicer_types.items()
                            if (mat or '').strip().lower() == m)
                ts_str = ', '.join('T%d' % t for t in ts) if ts else ''
                print('  %s%s' % (m.upper(),
                                   ('  (needed by ' + ts_str + ')') if ts_str else ''),
                      file=sys.stderr)
            print('Load filament of the missing material(s) into any slot '
                  '(e.g. ACEB__Load_All) and re-run.', file=sys.stderr)
            sys.exit(1)

        live_remap, match_info, _ = match_colors_to_slots(
            slicer_colors, live_slots, num_heads=4,
            filament_types=slicer_types,
            strict_color=strict_color,
            fuzzy_max_distance=fuzzy_max_distance)

        _tier_label = {
            'exact_hex':         'Exact match',
            'name_exact':        'Name match (exact)',
            'name_base':         'Name match (qualifier)',
            'name_canon':        'Name match (synonym)',
            'fuzzy':             'Fuzzy match',
            'loose_exact_hex':   'Loose-material exact',
            'loose_name_exact':  'Loose-material name',
            'loose_name_base':   'Loose-material name (qualifier)',
            'loose_name_canon':  'Loose-material name (synonym)',
            'loose_fuzzy':       'Loose-material fuzzy',
            'fallback':          'Fallback (no colour match)',
            'duplicate':         'Duplicate (shared slot - wrong colour)',
            'no_slot':           'No slot available',
        }
        _tier_warn = {'loose_exact_hex', 'loose_name_exact', 'loose_name_base',
                      'loose_name_canon', 'loose_fuzzy', 'fallback',
                      'duplicate', 'no_slot'}

        by_tier = {}
        for t in sorted(match_info.keys()):
            by_tier.setdefault(match_info[t]['tier'], []).append(t)
        print('Live-lookup match (slicer T -> physical MMU/Slot):')

        order = ('exact_hex', 'name_exact', 'name_base', 'name_canon',
                 'fuzzy', 'loose_exact_hex', 'loose_name_exact',
                 'loose_name_base', 'loose_name_canon', 'loose_fuzzy',
                 'fallback', 'no_slot')
        any_warn = False
        for tier in order:
            ts = by_tier.get(tier)
            if not ts:
                continue
            mark = '! ' if tier in _tier_warn else '  '
            if tier in _tier_warn:
                any_warn = True
            print('  [%s]' % _tier_label[tier])
            for t in ts:
                hex_c = slicer_colors.get(t, '?')
                mat = slicer_types.get(t, '?')
                inf = match_info[t]
                if inf['slot'] is None:
                    print('  %sT%-2d %-6s %s  ->  (no unclaimed slot left)' % (
                        mark, t, mat, format_color_hex_rgb(hex_c)))
                    continue
                s = inf['slot']
                slot_mat = s['material'] or '?'
                slot_hex = s['color']
                print('  %sT%-2d %-6s %s  ->  MMU %d Slot %d  %-6s %s' % (
                    mark, t, mat, format_color_hex_rgb(hex_c),
                    s['ace'], s['slot'], slot_mat,
                    format_color_hex_rgb(slot_hex)))
        if any_warn:
            print('  Note: tiers marked ! are degraded matches - the '
                  'print will proceed but colours/materials at those '
                  'tools will differ from what the slicer assumed.')

        no_slot_ts = by_tier.get('no_slot') or []
        if no_slot_ts:
            print('ERROR: too few loaded slots - the slicer uses %d '
                  'tools but only %d slots are loaded. Load more '
                  'filament and re-run.' % (
                      len(match_info), len(live_slots)),
                  file=sys.stderr)
            sys.exit(1)

        if live_remap:
            gcode = apply_remap(gcode, live_remap)

    result = plan_loadout(gcode, num_aces=num_aces)
    if result is not None:
        print_recommendation(result, num_aces)

    remap_info = None
    layer_remap_applied = False
    if layer_mode and result is not None:
        layer_info = result.get('layer_info')
        if (layer_info and layer_info.get('feasible')
                and layer_info.get('aces_needed', 0) <= num_aces):
            gcode, _loadout = apply_layer_remap(gcode, layer_info)
            layer_remap_applied = True
            print()
            print('--- LAYER MODE applied: %d swaps -> %d (%d saved) ---' % (
                result['swaps'], layer_info['layer_swaps'],
                result['swaps'] - layer_info['layer_swaps']))
            print('Load cartridges per the Pre-load + Additional swap lists above.')
        elif layer_info and layer_info.get('feasible'):
            print()
            print('--- LAYER MODE skipped: plan needs %d MMUs, you have %d (pass --aces %d to enable) ---' % (
                layer_info['aces_needed'], num_aces, layer_info['aces_needed']))

    if optimize and not layer_remap_applied and result is not None:
        remap, opt_swaps = compute_optimal_remap(result)
        if remap:
            gcode = apply_remap(gcode, remap)
            remap_info = (remap, result['swaps'], opt_swaps)
            print()
            print('--- AUTO-REMAP applied: %d swaps -> %d (%d saved) ---' % (
                result['swaps'], opt_swaps, result['swaps'] - opt_swaps))
            print('Load filaments per the Optimized Print Loadout above.')
            print('T remap (old -> new): %s' % ', '.join(
                'T%d->T%d' % (k, v) for k, v in sorted(remap.items())))

    gcode, active_swaps, skipped_swaps, swapback_count = rewrite(gcode)
    if active_swaps + skipped_swaps + swapback_count > 0:
        print('Rewrite: %d active ACE_SWAP_HEAD, %d skipped, %d swap-backs inserted' % (
            active_swaps, skipped_swaps, swapback_count))

    auto_load_count = 0
    if auto_load:
        gcode, auto_load_count = inject_auto_load(gcode)
        if auto_load_count > 0:
            print('Auto-load: injected ACE_SWAP_HEAD for %d head(s) before first T command' % auto_load_count)

    with open(filepath, 'w', encoding='utf-8') as f:
        f.write(gcode)

    script_dir = os.path.dirname(os.path.abspath(__file__))
    logpath = os.path.join(script_dir, 'multiace_postprocess.log')
    try:
        import io
        from datetime import datetime
        logbuf = io.StringIO()
        ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        print('=== %s  %s ===' % (ts, os.path.abspath(filepath)), file=logbuf)
        if result is not None:
            print_recommendation(result, num_aces, file=logbuf)
        if layer_remap_applied and result is not None:
            li = result['layer_info']
            print('--- LAYER MODE applied: %d swaps -> %d (%d saved) ---' % (
                result['swaps'], li['layer_swaps'],
                result['swaps'] - li['layer_swaps']), file=logbuf)
        if remap_info is not None:
            print('--- AUTO-REMAP applied: %d swaps -> %d (%d saved) ---' % (
                remap_info[1], remap_info[2], remap_info[1] - remap_info[2]),
                file=logbuf)
            print('T remap (old -> new): %s' % ', '.join(
                'T%d->T%d' % (k, v) for k, v in sorted(remap_info[0].items())),
                file=logbuf)
        if active_swaps + skipped_swaps + swapback_count > 0:
            print('Rewrite: %d active ACE_SWAP_HEAD, %d skipped, %d swap-backs inserted' % (
                active_swaps, skipped_swaps, swapback_count), file=logbuf)
        if auto_load_count > 0:
            print('Auto-load: injected ACE_SWAP_HEAD for %d head(s) before first T command' % auto_load_count, file=logbuf)
        with open(logpath, 'a', encoding='utf-8') as f:
            f.write(logbuf.getvalue())
            if not logbuf.getvalue().endswith('\n'):
                f.write('\n')
    except Exception:
        pass

if __name__ == '__main__':
    main()
