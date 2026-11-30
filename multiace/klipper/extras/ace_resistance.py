"""Resistance watch and air-print detection (mixin of MultiAce).

The coil-delta upper-bound watch on passing load-time measurements
(`_resistance_note`), the print-time airlog sampler (`_airlog_tick`) and
the chew detector riding it (`_airlog_chew_eval`). State lives on the
MultiAce instance (initialised in ace.py); this module holds the code and
its constants. First module of the R1 split (UNIT_DRIVER_DESIGN.md §11):
every method here is byte-identical to its former place in ace.py, proven
by tests/units/tools/move_check.py.
"""
import logging

# [diag, LOG-ONLY] Air-print baseline sampler. Passively samples
# the ACTIVE extruder's eddy-coil freq + live extruder velocity while a print
# runs and emits one compact wiggle-log line per window. Purpose: learn
# whether printing flow and air separate in coil data at print speeds, and
# timestamp a flow death between swaps, where nothing else watches. Costs
# one coil + motion_report read per AIRLOG_SAMPLE_S while the extruder
# MOVES (the coil is also the bed probe, see _airlog_tick); nothing gates,
# nothing pauses. TOGGLE: [ace] airlog (default False, read unconditionally).
AIRLOG_SAMPLE_S = 2.0
AIRLOG_EMIT_S = 10.0
# --- Airlog CHEW detector (rides the sampler, so it needs BOTH [ace]
# airlog: true AND [ace] resistance_pause: true to pause - with
# resistance_pause off it warns only). Trigger: >= AIRLOG_CHEW_WINDOWS
# consecutive emit-windows of the ACTIVE head with coil_delta >=
# AIRLOG_CHEW_DELTA and moving >= AIRLOG_CHEW_MIN_MOVING. Confirmed chew
# windows read well above the largest legitimate printing window, so the
# threshold separates alone. There is deliberately no velocity gate: chew
# windows carry travel moves too, a velocity cap would blind the detector.
# Suppression: never evaluate during a swap or the bg pick-check, whose own
# push reads as turbulence. Pause latch: once per head per print, reset at
# print start/resume (a resume into a still-chewing lane re-pauses after
# fresh windows - that is protection, not nagging).
AIRLOG_CHEW_DELTA = 25000.
AIRLOG_CHEW_WINDOWS = 2
AIRLOG_CHEW_MIN_MOVING = 3
# --- Airlog AIR detector: the low side of the same windows. A head that
# extrudes with almost no back-pressure prints air (strand not gripped or
# broken above the extruder). Trigger: AIRLOG_AIR_WINDOWS windows of one
# head with coil_delta < AIRLOG_AIR_DELTA while the extruder moved in at
# least AIRLOG_AIR_MIN_MOVING samples at a mean of AIRLOG_AIR_MIN_VEL mm/s
# or more. Slow or mostly idle windows read low on a healthy head too, so
# they neither count nor reset; a window with normal back-pressure resets.
# Same suppression, latch and pause switch as the chew detector.
AIRLOG_AIR_DELTA = 500.
AIRLOG_AIR_WINDOWS = 3
AIRLOG_AIR_MIN_MOVING = 5
AIRLOG_AIR_MIN_VEL = 2.0
# Level gate: a low delta alone also fits a long even path (constant
# back-pressure, little swing). Air only counts when the window's coil_min
# also sits near the head's rest level: rest = highest coil_max of this
# head over the last AIRLOG_REST_S, seen for at least AIRLOG_REST_MIN_S
# (cleared when the head was away), dip = rest - coil_min. Replay over the
# airlog data 11-10..11-19: the even PETG path read dip 5900, every other
# air window 750-3100; 3500-5000 separated the same way.
AIRLOG_AIR_DIP = 4000.
AIRLOG_REST_S = 180.
AIRLOG_REST_MIN_S = 30.
# A run of AIR windows is kept across head changes up to this absence.
AIRLOG_AIR_KEEP_S = 3600.
# Back-pressure drop (log only, being measured): AIRLOG_LOW_WINDOWS counted
# windows in a row whose dip is below AIRLOG_LOW_FRAC of the head's median
# dip over AIRLOG_LOW_BASE_S (at least AIRLOG_LOW_MIN_BASE windows). Catches
# under-extrusion that keeps the swing (delta) high, e.g. a held spool.
AIRLOG_LOW_FRAC = 0.55
AIRLOG_LOW_WINDOWS = 2
AIRLOG_LOW_BASE_S = 900.
AIRLOG_LOW_MIN_BASE = 8
# --- Resistance watch -------------------------------------------------------
# The coil measures the binding lever = BACK-PRESSURE, so a load-time delta
# far ABOVE a lane's own baseline is not "excellent flow" but the extruder
# hammering against resistance (audible as gear clicking) - the chew phase
# that precedes an airprint, and which a one-sided delta>threshold test
# passes as FLOW. _resistance_note() keeps a per-(site,head,ace,slot,push)
# EMA baseline learned ONLY from unsuspicious reads (a ramp must not drag
# its own baseline up) and flags a measurement as SUSPECT when delta >=
# RESISTANCE_WARN_ABS *and* (no baseline yet or delta >= RESISTANCE_WARN_RATIO
# x baseline). The AND kills both false modes: abs alone would flag
# high-baseline lanes (noise), ratio alone would flag absolutely-healthy
# jumps on low-baseline lanes. Always log-only WARN + strike bookkeeping;
# with [ace] resistance_pause >= RESISTANCE_PAUSE_STRIKES suspects on the
# SAME (ace,slot) lane within one print (not necessarily consecutive, see
# STRIKE DECAY below) escalate ONCE per lane per print to a resumable pause.
# NOISY MEASUREMENT POINTS: phase3's retry-0 probe reads a FRESH melt zone
# (post load+seat press, nothing ever extruded) = the tip's melt/press
# state, not lane resistance, and spreads far wider than the same lane at
# retry >= 1. It is not pure noise though (a real episode can show only in
# retry-0 data), so such a point is passed with noisy=True: it keeps its OWN
# baseline (a noisy source must never blur the clean reference) and must
# clear the much higher RESISTANCE_WARN_ABS_NOISY. Pickchecks have no retry
# concept and are always judged as clean. Long version at the phase3 call
# site in filament_feed_ace.py.
# STRIKE DECAY: strikes are cleared by SUCCESSFUL READS, not time, so a
# lane that loads rarely keeps stacking while a stale artefact cannot
# combine with a fresh one hours later. RESISTANCE_STRIKE_CLEAR_READS
# consecutive healthy _resistance_note calls on a lane clear that lane's
# strikes; same per head (any lane of the head counts, which keeps the
# head-wide aggregation intact). A suspect resets the counters.
RESISTANCE_WARN_ABS = 15000.
RESISTANCE_WARN_ABS_NOISY = 25000.
RESISTANCE_WARN_RATIO = 2.0
RESISTANCE_BASELINE_ALPHA = 0.3
RESISTANCE_PAUSE_STRIKES = 2
RESISTANCE_STRIKE_CLEAR_READS = 5
# The first reads of a measuring point only learn its baseline, also when
# they lie above RESISTANCE_WARN_ABS: a machine whose healthy loads read
# 17,000-37,000 (field report 2026-11-28, 1.94, multi) never learned one,
# every load stayed a no-baseline suspect and each second swap on a head
# paused. After RESISTANCE_SEED_READS reads the ratio rule decides.
RESISTANCE_SEED_READS = 3
# The seed reads must agree: a healthy lane reads steadily (rolling CV
# 0.01-0.04), a chewing one jumps. Three reads whose largest is more than
# RESISTANCE_SEED_SPREAD times the smallest are not taken; the lane keeps
# no baseline, warns on reads above the floor but never strikes, and
# tries again with each new read (the last three count). The retry-0
# probe (noisy point) is wide by nature and is not held to this.
RESISTANCE_SEED_SPREAD = 1.6


class ResistanceMixin:
    """Methods mixed into MultiAce; `self` is the MultiAce instance."""

    def _airlog_tick(self, eventtime):
        # [diag, LOG-ONLY] see the AIRLOG_* const note. Window-accumulates
        # coil min/max + |extruder vel| stats for the ACTIVE extruder while
        # printing; one wiggle-log line per emit window. A head switch resets
        # the window (per-head baselines must not mix). Never raises, never
        # gates - pure data collection for the future air-print detector.
        if getattr(self, '_fa_context', 'idle') != 'print':
            self._airlog_state = None
            return eventtime + AIRLOG_EMIT_S
        try:
            ext = self.toolhead.get_extruder()
            name = ext.get_name()
            head = 0 if name == 'extruder' else int(
                name.replace('extruder', '') or 0)
            # Velocity FIRST - it gates the coil read below.
            vel = 0.0
            try:
                mr = self.printer.lookup_object('motion_report', None)
                if mr is not None:
                    vel = abs(float(mr.get_status(eventtime).get(
                        'live_extruder_velocity', 0.0) or 0.0))
            except Exception:
                pass
            # Coil read ONLY while the extruder is actually moving. The eddy
            # coil is ALSO the bed probe: Z-homing / BED_MESH_CALIBRATE query
            # the same MCU oid via the same get_response path, and serialhdl
            # assumes ONE outstanding query per oid - the airlog firing a
            # get_coil_freq() while a probe query is in flight double-frees
            # the response handler -> KeyError('inductance_coil_info') ->
            # SHUTDOWN. Every probe/
            # homing path runs with a STATIONARY extruder, so gating on
            # extruder motion structurally excludes them; it also matches the
            # airlog's purpose (flow only exists during extrusion). Idle
            # windows just carry no coil data.
            freq = None
            if vel >= 0.3:
                try:
                    freq = float(ext.binding_probe.sensor.get_coil_freq())
                except Exception:
                    freq = None
            st = self._airlog_state
            if st is None or st['head'] != head:
                st = self._airlog_state = {
                    'head': head, 'start': eventtime, 'n': 0,
                    'cmin': None, 'cmax': None,
                    'vsum': 0.0, 'vmax': 0.0, 'nmove': 0}
            st['n'] += 1
            if freq is not None:
                st['cmin'] = (freq if st['cmin'] is None
                              else min(st['cmin'], freq))
                st['cmax'] = (freq if st['cmax'] is None
                              else max(st['cmax'], freq))
            st['vsum'] += vel
            st['vmax'] = max(st['vmax'], vel)
            if vel >= 0.3:
                st['nmove'] += 1
            if eventtime - st['start'] >= AIRLOG_EMIT_S and st['n'] > 0:
                delta = (st['cmax'] - st['cmin']
                         if st['cmin'] is not None else None)
                self._wiggle_log.info(
                    'airlog head=%d win=%.0fs n=%d moving=%d vel_mean=%.1f '
                    'vel_max=%.1f coil_min=%s coil_max=%s coil_delta=%s',
                    st['head'], eventtime - st['start'], st['n'],
                    st['nmove'], st['vsum'] / st['n'], st['vmax'],
                    ('%.0f' % st['cmin']) if st['cmin'] is not None else '-',
                    ('%.0f' % st['cmax']) if st['cmax'] is not None else '-',
                    ('%.0f' % delta) if delta is not None else '-')
                self._airlog_chew_eval(head, delta, st['nmove'], eventtime)
                self._airlog_air_eval(head, delta, st['nmove'],
                                      st['vsum'] / st['n'], eventtime,
                                      st['cmin'], st['cmax'])
                self._airlog_state = None
        except Exception:
            logging.exception('[multiACE] airlog tick failed')
            self._airlog_state = None
        return eventtime + AIRLOG_SAMPLE_S

    def _airlog_not_printing(self, head):
        """The extruder moves, but not for the print: the print is paused
        (a load or unload by hand runs its tip form and probes there), or
        a load is running on this head. Such windows are no flow reading."""
        try:
            if not self._is_actively_printing():
                return True
            return head in (getattr(self, '_loading_heads', None) or ())
        except Exception:
            return False

    def _airlog_chew_eval(self, head, delta, nmove, eventtime=None):
        """CHEW detector on a closed airlog window (AIRLOG_CHEW_* const
        note). >= AIRLOG_CHEW_WINDOWS consecutive windows with a delta >=
        AIRLOG_CHEW_DELTA while the head genuinely extrudes = the lever
        hammering against a bind (white stripe #2 read 7x 40-48k while the
        stripe printed). WARN always; resumable PAUSE only with [ace]
        resistance_pause on. Never raises."""
        try:
            if self._airlog_not_printing(head):
                self._airlog_chew_run.pop(head, None)
                return
            if eventtime is not None:
                # Only back-to-back windows form a run. A head that was
                # parked in between starts over: its first windows after
                # a pick carry the pick-up travel (HW 2026-11-19, head 0
                # read ~30k on every visit and two visits 4.5 min apart
                # paused the print).
                seen = getattr(self, '_airlog_chew_seen', None)
                if seen is None:
                    seen = self._airlog_chew_seen = {}
                prev = seen.get(head)
                seen[head] = eventtime
                if prev is None or eventtime - prev > 2.5 * AIRLOG_EMIT_S:
                    self._airlog_chew_run.pop(head, None)
            if (self._swap_in_progress or self._pickcheck_active
                    or getattr(self, '_swap_phase', 'idle')
                    not in ('idle', 'done')):
                # A swap flush / pick-check push reads as turbulence (3x
                # 29-47k windows DURING the 14:51 NO_FLOW check) - those
                # phases have their own verdicts. Reset, don't count.
                self._airlog_chew_run.pop(head, None)
                return
            if (delta is None or nmove < AIRLOG_CHEW_MIN_MOVING
                    or delta < AIRLOG_CHEW_DELTA):
                self._airlog_chew_run.pop(head, None)
                return
            run = self._airlog_chew_run.get(head, 0) + 1
            self._airlog_chew_run[head] = run
            logging.warning(
                '[multiACE] [airlog] CHEW window head=%d delta=%.0f '
                'run=%d/%d' % (head, delta, run, AIRLOG_CHEW_WINDOWS))
            if run < AIRLOG_CHEW_WINDOWS or head in self._airlog_chew_latched:
                return
            self._airlog_chew_latched.add(head)
            self._ace_event('airlog_chew', head=head, delta=int(delta),
                            run=run)
            if not self.resistance_pause:
                # NO web/console notice at all - not even amber:
                # notifications are for real errors only. With Air-Print
                # Detection off
                # this is data collection: klippy.log keeps the trail (the
                # per-window CHEW lines above + this latched summary), the
                # airlog_chew engine event stays for API hosts, and the
                # web notification strip stays empty.
                logging.warning(
                    '[multiACE] [airlog] chew episode latched head=%d '
                    'delta=%.0f (Air-Print Detection off - log only)'
                    % (head, delta))
                return
            ended = self._chew_spool_ended(head)
            if ended is not None:
                # The spool of this head has run out at the MMU: the
                # extruder drags the rest of the strand through the tube
                # with nothing pushing (HW 2026-11-30). Same pause, a text
                # that points at the spool instead of a grinding nozzle.
                self._airlog_pause(head, self._t(
                    'msg.airlog_chew_spool_end', head=self._disp(head),
                    ace=self._disp(ended[0]), slot=self._disp(ended[1])),
                    'airlog-chew')
                return
            self._airlog_pause(head, self._t(
                'msg.airlog_chew_pause', head=self._disp(head),
                delta=int(delta)), 'airlog-chew')
        except Exception:
            logging.exception('[multiACE] airlog chew eval failed')

    def _chew_spool_ended(self, head):
        """(ace, slot) when the slot feeding this head reads empty at the
        MMU gate (the spool ran out, the rest of the strand is still in
        the tube), else None."""
        try:
            src = (getattr(self, '_head_source', {}) or {}).get(head) or {}
            ace, slot = src.get('ace_index'), src.get('slot')
            if ace is None or slot is None:
                return None
            gates = (getattr(self, '_gate_status_per_ace', {}) or {}).get(ace)
            if gates is None or gates[slot] != 0:
                return None
            return (int(ace), int(slot))
        except Exception:
            return None

    def _airlog_rest_dip(self, head, cmin, cmax, eventtime, fresh):
        """Track the head's rest level and return rest - cmin, or None
        while the rest is not known yet (head just arrived)."""
        rest = getattr(self, '_airlog_rest', None)
        if rest is None:
            rest = self._airlog_rest = {}
        hist = [] if fresh else rest.get(head, [])
        if cmax is not None:
            hist.append((eventtime, cmax))
        hist = [x for x in hist if eventtime - x[0] <= AIRLOG_REST_S]
        rest[head] = hist
        if (cmin is None or not hist
                or hist[-1][0] - hist[0][0] < AIRLOG_REST_MIN_S):
            return None
        return max(c for _, c in hist) - cmin

    def _airlog_low_eval(self, head, dip, eventtime, gone):
        """Back-pressure drop, log only: the window's distance to the rest
        level (dip) falls below AIRLOG_LOW_FRAC of the head's own median over
        the last AIRLOG_LOW_BASE_S. Called for counted windows only (moving,
        fast enough, no swap or pick-check). Low windows stay out of the
        median."""
        st = getattr(self, '_airlog_low', None)
        if st is None:
            st = self._airlog_low = {}
        if dip is None:
            return
        rec = st.get(head)
        if rec is None or gone:
            rec = st[head] = {'base': [], 'run': 0}
        base = [x for x in rec['base']
                if eventtime - x[0] <= AIRLOG_LOW_BASE_S]
        rec['base'] = base
        if len(base) >= AIRLOG_LOW_MIN_BASE:
            vals = sorted(x[1] for x in base)
            med = vals[len(vals) // 2]
            if dip < AIRLOG_LOW_FRAC * med:
                rec['run'] += 1
                logging.warning(
                    '[multiACE] [airlog] LOW window head=%d dip=%.0f '
                    'median=%.0f run=%d/%d'
                    % (head, dip, med, rec['run'], AIRLOG_LOW_WINDOWS))
                if rec['run'] == AIRLOG_LOW_WINDOWS:
                    logging.warning(
                        '[multiACE] [airlog] low back-pressure episode '
                        'head=%d dip=%.0f median=%.0f (log only)'
                        % (head, dip, med))
                return
        rec['run'] = 0
        base.append((eventtime, dip))

    def _airlog_air_eval(self, head, delta, nmove, vel_mean, eventtime,
                         cmin=None, cmax=None):
        """AIR detector on a closed airlog window (AIRLOG_AIR_* const note).
        WARN always; resumable PAUSE only with [ace] resistance_pause on.
        Never raises."""
        try:
            runs = self._airlog_air_run
            if self._airlog_not_printing(head):
                runs.pop(head, None)
                self._airlog_air_seen.pop(head, None)
                return
            prev = self._airlog_air_seen.get(head)
            self._airlog_air_seen[head] = eventtime
            # Rest level and run survive a short absence: in a multicolour
            # print a head is often active for only 2-3 windows per visit,
            # which never reached AIRLOG_REST_MIN_S nor AIRLOG_AIR_WINDOWS.
            gone = prev is None or eventtime - prev > AIRLOG_AIR_KEEP_S
            dip = self._airlog_rest_dip(
                head, cmin, cmax, eventtime,
                prev is None or eventtime - prev > AIRLOG_REST_S)
            if (gone
                    or self._swap_in_progress or self._pickcheck_active
                    or getattr(self, '_swap_phase', 'idle')
                    not in ('idle', 'done')):
                # The head was away a long time, or a swap / pick-check owns
                # the nozzle.
                runs.pop(head, None)
                if (self._swap_in_progress or self._pickcheck_active
                        or getattr(self, '_swap_phase', 'idle')
                        not in ('idle', 'done')):
                    return
            if (delta is None or nmove < AIRLOG_AIR_MIN_MOVING
                    or vel_mean < AIRLOG_AIR_MIN_VEL):
                return
            self._airlog_low_eval(head, dip, eventtime, gone)
            if delta >= AIRLOG_AIR_DELTA:
                runs.pop(head, None)
                return
            if dip is None:
                return
            if dip >= AIRLOG_AIR_DIP:
                runs.pop(head, None)
                return
            run = runs.get(head, 0) + 1
            runs[head] = run
            logging.warning(
                '[multiACE] [airlog] AIR window head=%d delta=%.0f dip=%.0f '
                'vel=%.1f run=%d/%d'
                % (head, delta, dip, vel_mean, run, AIRLOG_AIR_WINDOWS))
            if run < AIRLOG_AIR_WINDOWS or head in self._airlog_air_latched:
                return
            self._airlog_air_latched.add(head)
            self._ace_event('airlog_air', head=head, delta=int(delta),
                            run=run)
            if not self.resistance_pause:
                logging.warning(
                    '[multiACE] [airlog] air episode latched head=%d '
                    'delta=%.0f (Air-Print Detection off - log only)'
                    % (head, delta))
                return
            # klippy.log only, no pause and no web notice: on even paths the
            # coil reads the same for flow and air (HW 2026-11-20, head 3
            # paused at dip 3000-3200 while coil_min matched the flowing
            # windows). The detector is still being measured.
            logging.warning(self._t('msg.airlog_air_warn',
                                    head=self._disp(head),
                                    delta=int(delta)))
        except Exception:
            logging.exception('[multiACE] airlog air eval failed')

    def _airlog_pause(self, head, detail, what):
        """Resumable pause from the airlog timer: RESPOND + structured
        exception + PAUSE, marshalled to a reactor timer."""
        # Whose pause: the resume clears only this head's strikes/latches
        # (per-head reset in _on_print_start).
        self._resistance_pause_source_head = head

        def _do_pause(eventtime):
            try:
                self.gcode.run_script(
                    'RESPOND TYPE=error MSG="%s"'
                    % detail.replace('"', "'"))
            except Exception:
                pass
            try:
                em = self.printer.lookup_object(
                    'exception_manager', None)
                if em is not None:
                    em.raise_exception_async(
                        id=em.list.MODULE_ID_FEEDING, index=head,
                        code=210, message=detail, oneshot=1, level=2)
            except Exception:
                pass
            try:
                self.gcode.run_script('PAUSE')
            except Exception as pe:
                logging.info(
                    '[multiACE] %s PAUSE failed: %s' % (what, str(pe)))
            return self.reactor.NEVER
        self.reactor.register_timer(_do_pause, self.reactor.NOW)

    def _resistance_note(self, site, head, ace_idx, slot, delta, push=0,
                         noisy=False):
        """Upper-bound watch on a PASSING load-time coil delta (see the
        RESISTANCE_* const block). Call ONLY with measurements that passed
        their own flow gate (pickcheck FLOW / phase3 SUCCESS) - low/failed
        deltas have their own paths and must not poison the baseline.

        `noisy=True` marks a measurement point known to be unstable (the
        phase3 retry-0 probe: fresh melt zone, nothing ever extruded). Such
        a point keeps its OWN baseline (never mixed into the clean one) and
        must clear the much higher RESISTANCE_WARN_ABS_NOISY before it may
        flag anything - see the const block for the field data behind it.

        Returns (verdict, baseline, ratio): verdict is 'ok', 'suspect', or
        'pause_due' (= the caller should escalate to a resumable pause at
        its next safe point; only ever returned once per lane per print,
        only with [ace] resistance_pause on, only while a print is active).
        Never raises - a watch must not break a working load path."""
        try:
            delta = float(delta)
            if delta <= 0:
                return ('ok', None, None)
            key = (str(site), int(head),
                   -1 if ace_idx is None else int(ace_idx),
                   -1 if slot is None else int(slot),
                   int(round(float(push or 0))),
                   bool(noisy))
            lane = (key[2], key[3])
            baseline = self._coil_baseline.get(key)
            ratio = (delta / baseline) if baseline else None
            abs_thr = (RESISTANCE_WARN_ABS_NOISY if noisy
                       else RESISTANCE_WARN_ABS)
            seeds = getattr(self, '_coil_seed_n', None)
            if seeds is None:
                seeds = self._coil_seed_n = {}
            vals = seeds.get(key)
            if not isinstance(vals, list):
                vals = seeds[key] = []
            if baseline is None or len(vals) < RESISTANCE_SEED_READS:
                # Seeding: learn only from three reads that agree.
                vals.append(delta)
                del vals[:-RESISTANCE_SEED_READS]
                if len(vals) < RESISTANCE_SEED_READS:
                    return ('ok', None, None)
                lo, hi = min(vals), max(vals)
                if noisy or (lo > 0 and hi / lo <= RESISTANCE_SEED_SPREAD):
                    base = sum(vals) / len(vals)
                    self._coil_baseline[key] = base
                    logging.info(
                        '[multiACE] [resistance] lane MMU %d/Slot %d: '
                        'baseline %.0f learned from %s (%s%s)'
                        % (self._raw(lane[0]), self._raw(lane[1]), base,
                           '/'.join('%.0f' % v for v in vals), site,
                           ' noisy pt' if noisy else ''))
                    return ('ok', base, delta / base)
                logging.warning(
                    '[multiACE] [resistance] lane MMU %d/Slot %d: reads %s '
                    'disagree (x%.1f) - no baseline yet, warn only (%s)'
                    % (self._raw(lane[0]), self._raw(lane[1]),
                       '/'.join('%.0f' % v for v in vals), hi / lo, site))
                if delta >= abs_thr:
                    self.log_always(self._t('msg.resistance_unsettled',
                        ace=self._disp(lane[0]), slot=self._disp(lane[1]),
                        head=self._disp(head), delta=int(delta)))
                return ('ok', None, None)
            suspect = (delta >= abs_thr
                       and delta >= RESISTANCE_WARN_RATIO * baseline)
            if not suspect:
                # Learn only from unsuspicious reads - a chew ramp must not
                # drag its own baseline up until it reads "normal".
                if baseline is None:
                    self._coil_baseline[key] = delta
                else:
                    self._coil_baseline[key] = (
                        (1. - RESISTANCE_BASELINE_ALPHA) * baseline
                        + RESISTANCE_BASELINE_ALPHA * delta)
                # Strikes are NOT cleared by a single healthy read (the blue
                # ramp alternated suspect(push20)/normal(push100) - episodic
                # chew; a reset-on-healthy rule would have delayed the pause
                # from 12:32 to 13:03, 100s before the air). But they DECAY
                # after RESISTANCE_STRIKE_CLEAR_READS consecutive healthy
                # reads (see the const block: every confirmed episode had
                # <=2 healthy reads between its strikes, the 07-30 false
                # alarm had 13 across 80 min). Counted in READS, not time -
                # a sparse lane with 0 healthy reads between suspects keeps
                # stacking regardless of the clock.
                ok_l = self._resistance_lane_ok.get(lane, 0) + 1
                self._resistance_lane_ok[lane] = ok_l
                ok_h = self._resistance_head_ok.get(head, 0) + 1
                self._resistance_head_ok[head] = ok_h
                if (ok_l >= RESISTANCE_STRIKE_CLEAR_READS
                        and self._resistance_strikes.get(lane)):
                    logging.info(
                        '[multiACE] [resistance] lane MMU %d/Slot %d: %d '
                        'strike(s) cleared after %d consecutive healthy reads'
                        % (self._raw(lane[0]), self._raw(lane[1]),
                           self._resistance_strikes.get(lane, 0), ok_l))
                    self._resistance_strikes.pop(lane, None)
                if (ok_h >= RESISTANCE_STRIKE_CLEAR_READS
                        and self._resistance_head_strikes.get(head)):
                    logging.info(
                        '[multiACE] [resistance] head %d: %d head strike(s) '
                        'cleared after %d consecutive healthy reads'
                        % (self._raw(head),
                           self._resistance_head_strikes.get(head, 0), ok_h))
                    self._resistance_head_strikes.pop(head, None)
                if (self._resistance_strikes.get(lane)
                        or self._resistance_head_strikes.get(head)):
                    logging.info(
                        '[multiACE] [resistance] lane MMU %d/Slot %d read '
                        'normal (delta=%.0f baseline=%.0f) - lane strikes=%d '
                        'head strikes=%d kept (%d/%d healthy reads toward '
                        'clear)'
                        % (self._raw(lane[0]), self._raw(lane[1]), delta,
                           baseline if baseline else 0.,
                           self._resistance_strikes.get(lane, 0),
                           self._resistance_head_strikes.get(head, 0),
                           min(ok_l, ok_h), RESISTANCE_STRIKE_CLEAR_READS))
                return ('ok', baseline, ratio)
            # A suspect resets the healthy-read decay counters: the suspect
            # lane's own AND the head's (a head-wide episode must not inherit
            # decay progress another lane accumulated before it started).
            self._resistance_lane_ok[lane] = 0
            self._resistance_head_ok[head] = 0
            self._resistance_lane_head[lane] = head
            strikes = self._resistance_strikes.get(lane, 0) + 1
            self._resistance_strikes[lane] = strikes
            # HEAD-level aggregation: a
            # head-wide episode distributed its suspects 1+1 across the
            # head's TWO lanes (pickcheck on slot A, phase3 on slot B
            # within 3 min) and the per-lane counter never paused. Both
            # slots share the head's path, so suspects on ANY lane of one
            # head also count toward that head.
            h_strikes = self._resistance_head_strikes.get(head, 0) + 1
            self._resistance_head_strikes[head] = h_strikes
            self.log_always(self._t('msg.resistance_warn',
                ace=self._disp(lane[0]), slot=self._disp(lane[1]),
                head=self._disp(head), delta=int(delta),
                baseline=(int(baseline) if baseline else 0),
                strikes=strikes))
            logging.warning(
                '[multiACE] [resistance] SUSPECT site=%s%s head=%d lane=MMU '
                '%d/Slot %d delta=%.0f baseline=%s ratio=%s thr=%d strike=%d '
                'head_strikes=%d'
                % (site, ' (noisy pt)' if noisy else '', head,
                   self._raw(lane[0]), self._raw(lane[1]),
                   delta, ('%.0f' % baseline) if baseline else '-',
                   ('%.2f' % ratio) if ratio else '-', int(abs_thr), strikes,
                   h_strikes))
            self._ace_event('resistance_suspect', head=head, ace=lane[0],
                            slot=lane[1], site=site, delta=int(delta),
                            baseline=(int(baseline) if baseline else 0),
                            strikes=strikes, head_strikes=h_strikes)
            verdict = 'suspect'
            lane_due = (strikes >= RESISTANCE_PAUSE_STRIKES
                        and lane not in self._resistance_paused_lanes)
            head_due = (h_strikes >= RESISTANCE_PAUSE_STRIKES
                        and head not in self._resistance_paused_heads)
            if self.resistance_pause and (lane_due or head_due):
                printing = False
                try:
                    ps = self.printer.lookup_object('print_stats', None)
                    printing = (ps is not None and ps.get_status(
                        self.reactor.monotonic()).get('state') == 'printing')
                except Exception:
                    printing = False
                if printing:
                    # Latch BOTH scopes so one episode never double-pauses
                    # (lane trigger then head trigger on the next suspect).
                    self._resistance_paused_lanes.add(lane)
                    self._resistance_paused_heads.add(head)
                    # Remember whose pause this is: the resume clears ONLY
                    # this head's strikes (per-head reset, _on_print_start).
                    self._resistance_pause_source_head = head
                    verdict = 'pause_due'
            return (verdict, baseline, ratio)
        except Exception as e:
            logging.info('[multiACE] [resistance] note failed (ignored): %s'
                         % e)
            return ('ok', None, None)
