"""multiACE print history: the store, the Moonraker join, and calibration
(plan §4).

Moonraker already keeps job history, and it is authoritative for duration
and result. multiACE keeps the half Moonraker cannot know: which plan ran,
where each colour was, how many swaps really happened, how long they took,
which of them backgrounded, and how many load retries and neighbour
retracts it cost. This module holds both halves and the rule for joining
them - it does NOT duplicate Moonraker's data.

Pure stdlib, no Klipper and no FastAPI imports: ace.py appends to it from
the printer side and the web backend reads it, and both have to be able to
without dragging the other's dependencies in.
"""
from __future__ import annotations

import json
import os
import re
import time

#: Bounded on purpose - this lives on the printer's flash.
MAX_JOBS = 200
MAX_BYTES = 2 * 1024 * 1024

#: ±90 s around the start time, per §4.2. Wide enough for the lag between
#: Klipper starting the job and Moonraker recording it; narrow enough that
#: two unrelated prints of the same file rarely collide.
JOIN_WINDOW_S = 90.0

#: §4.3 will not call a kind calibrated on fewer samples than this.
MIN_CALIBRATION_SAMPLES = 5

#: A per-job events array lives on the printer's flash too (plan §2.1) -
#: bounded the same way jobs.jsonl is, with a drop policy rather than a
#: hard truncation: every error/pause/resume/print_* survives, only the
#: high-volume toolhead_change kind gets downsampled.
MAX_EVENTS = 400

#: Print-analysis plan §2.2 - a whitelist, not the whole Moonraker
#: metadata blob (~2 KB/job, which would mean ~100 KB on every History
#: load on a printer SoC).
META_KEYS = ("estimated_time", "layer_count", "object_height", "size",
             "filament_total", "filament_weight_total", "filament_used_mm",
             "filament_colour", "filament_type", "filament_name",
             "thumbnails", "nozzle_diameter", "layer_height", "slicer",
             "slicer_version")

#: Favourites plan §5.2 - bounded the same way jobs.jsonl is: a star set
#: is deliberate, user-kept state with no natural expiry, but it still
#: has to fit on the printer's own flash.
MAX_FAVORITES = 200


def _jobs_path(data_dir):
    return os.path.join(data_dir, "jobs.jsonl")


def _stats_path(data_dir):
    return os.path.join(data_dir, "swap_stats.json")


def _favorites_path(data_dir):
    return os.path.join(data_dir, "favorites.json")


def _estimates_path(data_dir):
    return os.path.join(data_dir, "estimates.json")


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def append_record(data_dir, record):
    """Append one job record. Append-only JSONL, never rewritten in place:
    a partial rewrite of a history file on a printer that lost power is a
    lost history file.

    Returns the record (with `id` filled in) or None when it could not be
    written - history is never worth failing a print over.
    """
    try:
        os.makedirs(data_dir, exist_ok=True)
        rec = dict(record)
        rec.setdefault("id", "%d-%s" % (int(time.time() * 1000),
                                        os.urandom(3).hex()))
        rec.setdefault("ts", time.time())
        with open(_jobs_path(data_dir), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
        rotate(data_dir)
        return rec
    except Exception:
        return None


def update_record(data_dir, job_id, **fields):
    """Close out a record by appending a follow-up entry with the same id.

    Append rather than edit: the reader folds entries sharing an id into
    one, so a completion never has to seek into a file that another process
    may be writing.
    """
    if not job_id:
        return None
    return append_record(data_dir, dict(fields, id=job_id))


def rotate(data_dir):
    """Trim the file to MAX_JOBS records / MAX_BYTES, newest kept."""
    path = _jobs_path(data_dir)
    try:
        if os.path.getsize(path) <= MAX_BYTES:
            with open(path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            if len(lines) <= MAX_JOBS * 2:
                return
        else:
            with open(path, "r", encoding="utf-8") as f:
                lines = f.readlines()
    except OSError:
        return
    keep = lines[-(MAX_JOBS * 2):]
    while keep and sum(len(l.encode("utf-8")) for l in keep) > MAX_BYTES:
        keep = keep[len(keep) // 4 or 1:]
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(keep)
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def load_records(data_dir, limit=None):
    """Every multiACE job record, newest first, follow-ups folded in.

    A corrupt line (half-written when the printer lost power) is skipped
    rather than failing the read - one bad line must not hide the history.
    """
    try:
        with open(_jobs_path(data_dir), "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return []
    merged = {}
    order = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        key = rec.get("id")
        if key is None:
            continue
        if key in merged:
            merged[key].update(rec)
        else:
            merged[key] = rec
            order.append(key)
    out = [merged[k] for k in reversed(order)]
    return out[:limit] if limit else out


def delete_record(data_dir, job_id):
    """Drop every entry for one job. Returns True when something went."""
    path = _jobs_path(data_dir)
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return False
    keep = []
    removed = False
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            keep.append(line)
            continue
        if isinstance(rec, dict) and rec.get("id") == job_id:
            removed = True
            continue
        keep.append(line)
    if not removed:
        return False
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.writelines(keep)
    os.replace(tmp, path)
    return True


def bound_events(events):
    """Apply the §2.1 drop policy once an events list is over MAX_EVENTS.

    Every error/pause/resume/print_* survives untouched; only
    `toolhead_change` - the kind that can run into the thousands on one
    print - gets folded into per-minute `toolhead_change_agg` entries
    (`{"kind": "toolhead_change_agg", "n": ..., "s": ...}`), so the totals
    stay exact even once the individual events are gone.
    """
    events = list(events or [])
    if len(events) <= MAX_EVENTS:
        return events
    keep = [e for e in events if e.get("kind") != "toolhead_change"]
    toolhead = [e for e in events if e.get("kind") == "toolhead_change"]
    buckets = {}
    order = []
    for e in toolhead:
        try:
            minute = int(float(e.get("t") or 0.0) // 60)
        except (TypeError, ValueError):
            minute = 0
        if minute not in buckets:
            buckets[minute] = {"kind": "toolhead_change_agg",
                               "t": e.get("t"), "n": 0, "s": 0.0}
            order.append(minute)
        b = buckets[minute]
        b["n"] += 1
        try:
            b["s"] += float(e.get("s") or 0.0)
        except (TypeError, ValueError):
            pass
    agg = []
    for minute in order:
        b = buckets[minute]
        b["s"] = round(b["s"], 1)
        agg.append(b)
    out = keep + agg
    out.sort(key=lambda e: float(e.get("t") or 0.0))
    return out


def clear_records(data_dir):
    try:
        os.remove(_jobs_path(data_dir))
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# The join (§4.2)
# ---------------------------------------------------------------------------

def _basename(name):
    return os.path.basename(str(name or "").replace("\\", "/"))


def join_history(moonraker_jobs, multiace_records, window_s=JOIN_WINDOW_S):
    """Merge Moonraker's job list with multiACE's own records.

    The join key is basename(filename) + start time within ±window_s, taking
    the nearest candidate. When two jobs of the same file start inside that
    window, both are marked `ambiguous` and the multiACE record is shown
    UNJOINED rather than attached to a guess - a plan shown against the
    wrong print is worse than a plan shown against no print.

    Moonraker is authoritative for duration and result; multiACE is
    authoritative for everything multiACE knows (plan, assignment, swaps).
    If a job_id ever becomes reachable from the Klipper side it becomes the
    preferred key with this matcher as the fallback - no schema change.
    """
    remaining = list(multiace_records or [])
    out = []
    used = set()

    for job in (moonraker_jobs or []):
        name = _basename(job.get("filename"))
        start = float(job.get("start_time") or 0.0)
        md = job.get("metadata") or {}
        cands = []
        for i, rec in enumerate(remaining):
            if i in used:
                continue
            if _basename(rec.get("filename")) != name:
                continue
            rec_start = float(rec.get("start_time") or rec.get("ts") or 0.0)
            delta = abs(rec_start - start)
            if delta <= window_s:
                cands.append((delta, i))
        cands.sort()
        row = {
            "source":     "moonraker",
            "job_id":     job.get("job_id"),
            "filename":   job.get("filename"),
            "start_time": job.get("start_time"),
            "end_time":   job.get("end_time"),
            "duration":   job.get("total_duration"),
            "print_duration": job.get("print_duration"),
            "status":     job.get("status"),
            "filament_used": job.get("filament_used"),
            "meta":       {k: md[k] for k in META_KEYS if k in md},
            "multiace":   None,
            "ambiguous":  False,
        }
        if len(cands) > 1 and cands[0][0] == cands[1][0]:
            row["ambiguous"] = True
        elif cands:
            idx = cands[0][1]
            used.add(idx)
            row["multiace"] = remaining[idx]
            row["id"] = remaining[idx].get("id")
        out.append(row)

    # multiACE records Moonraker never saw (a print started before its
    # history was recording, or a mocked run) still belong in the list.
    for i, rec in enumerate(remaining):
        if i in used:
            continue
        out.append({
            "source":     "multiace",
            "job_id":     None,
            "id":         rec.get("id"),
            "filename":   rec.get("filename"),
            "start_time": rec.get("start_time") or rec.get("ts"),
            "end_time":   rec.get("end_time"),
            "duration":   rec.get("duration"),
            "status":     rec.get("result"),
            "multiace":   rec,
            "ambiguous":  False,
        })

    out.sort(key=lambda r: float(r.get("start_time") or 0.0), reverse=True)
    return out


# ---------------------------------------------------------------------------
# Calibration (§4.3)
# ---------------------------------------------------------------------------

def _median(values):
    ordered = sorted(values)
    n = len(ordered)
    if not n:
        return None
    mid = n // 2
    if n % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def aggregate_swap_stats(records):
    """Measured medians per swap kind, across completed jobs.

    Medians rather than means: one 40-minute swap where somebody walked up
    and cleared a jam by hand should not move the model.
    """
    by_kind = {}
    for rec in records or []:
        for swap in rec.get("swaps") or []:
            kind = swap.get("kind")
            seconds = swap.get("seconds")
            if not kind or seconds is None:
                continue
            try:
                by_kind.setdefault(kind, []).append(float(seconds))
            except (TypeError, ValueError):
                continue
    out = {}
    for kind, values in by_kind.items():
        out[kind] = {
            "median_s": _median(values),
            "n":        len(values),
            "min_s":    min(values),
            "max_s":    max(values),
            "calibrated": len(values) >= MIN_CALIBRATION_SAMPLES,
        }
    return out


def write_swap_stats(data_dir, stats):
    try:
        os.makedirs(data_dir, exist_ok=True)
        tmp = _stats_path(data_dir) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(stats, f, indent=2, sort_keys=True)
        os.replace(tmp, _stats_path(data_dir))
        return True
    except Exception:
        return False


def refresh_swap_stats(data_dir):
    """Recompute swap_stats.json from the history. Returns the stats."""
    stats = aggregate_swap_stats(load_records(data_dir))
    write_swap_stats(data_dir, stats)
    return stats


def estimate_accuracy(record):
    """How the estimate did against reality, for one job.

    Returns None when the job carries no estimate or never finished - an
    accuracy line invented from a missing number would be worse than no
    line at all.
    """
    est = (record or {}).get("estimate") or {}
    predicted = est.get("total_s")
    actual = (record or {}).get("duration")
    if not predicted or not actual:
        return None
    try:
        predicted, actual = float(predicted), float(actual)
    except (TypeError, ValueError):
        return None
    if predicted <= 0:
        return None
    return {
        "predicted_s": predicted,
        "actual_s":    actual,
        "error_s":     actual - predicted,
        "error_pct":   round(100.0 * (actual - predicted) / predicted, 1),
    }


# ---------------------------------------------------------------------------
# Estimates sent with a print
# ---------------------------------------------------------------------------
#
# The estimate a print was sent with lives only in the browser at preflight
# time, and the record ace.py writes when the print ends does not carry it.
# Rather than add a hook to the print path, the web backend remembers it by
# file name when the print is sent or queued and joins it back onto the
# History row by start time. Moonraker still supplies the real duration.

#: Bounded like the other multiACE data files.
MAX_ESTIMATES = 200

#: A print counts as started after its estimate was filed. Allow for the
#: clock of the browser's request against Moonraker's start_time.
ESTIMATE_SLACK_S = 120.0


#: The print queue stages a file as "<12 hex>_<name>" (both upload paths), and
#: that is the name Moonraker's history then carries. Estimates are filed
#: under the plain name, so matching drops the prefix on both sides.
_STAGED_PREFIX_RE = re.compile(r"^[0-9a-f]{12}_")


def _estimate_key(name):
    return _STAGED_PREFIX_RE.sub("", _basename(name))


def load_estimates(data_dir):
    """Every remembered estimate, oldest first. A missing or corrupt file
    reads as none, like load_favorites."""
    try:
        with open(_estimates_path(data_dir), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    items = (data or {}).get("estimates") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    out = [e for e in items if isinstance(e, dict) and e.get("filename")
           and e.get("total_s")]
    out.sort(key=lambda e: float(e.get("ts") or 0.0))
    return out


def record_estimate(data_dir, filename, total_s, base_s=None, ts=None):
    """Remember the estimate a file was sent with. Returns the entry, or
    None when there is nothing usable to remember (an estimate invented
    from a missing number would be worse than none) or it could not be
    written."""
    try:
        total = float(total_s)
    except (TypeError, ValueError):
        return None
    name = _estimate_key(filename)
    if not name or not total > 0:
        return None
    try:
        base = float(base_s) if base_s is not None else None
    except (TypeError, ValueError):
        base = None
    entry = {"filename": name, "total_s": total, "base_s": base,
             "ts": float(ts) if ts is not None else time.time()}
    items = load_estimates(data_dir) + [entry]
    items = items[-MAX_ESTIMATES:]
    try:
        os.makedirs(data_dir, exist_ok=True)
        tmp = _estimates_path(data_dir) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"estimates": items}, f, indent=2, sort_keys=True)
        os.replace(tmp, _estimates_path(data_dir))
    except Exception:
        return None
    return entry


def find_estimate(estimates, filename, start_time):
    """The latest estimate filed for `filename` before a job started at
    `start_time` (epoch seconds), or None. The same rule attach_estimates
    applies to a finished job, usable for the one that is running."""
    try:
        start = float(start_time)
    except (TypeError, ValueError):
        return None
    key = _estimate_key(filename)
    fitting = []
    for e in estimates or []:
        if _estimate_key(e.get("filename")) != key:
            continue
        if float(e.get("ts") or 0.0) <= start + ESTIMATE_SLACK_S:
            fitting.append(e)
    return max(fitting, key=lambda e: float(e.get("ts") or 0.0)) if fitting else None


# Elapsed time and ETA of the running job. Shared by the web backend and the
# Klipper `ace` status object, so every screen shows the same number.
PRINT_ACTIVE_STATES = ("printing", "paused")
#: File progress below this is too noisy to extrapolate from.
ETA_MIN_PROGRESS = 0.05


def positive_seconds(v):
    """A positive, finite number of seconds, or None."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if 0 < f < float("inf") else None


def print_timing(stats, progress, own_total_s=None, meta_total_s=None):
    """Elapsed time and ETA of the job Klipper is running.

    `stats` is print_stats' status, `progress` the file progress as a
    fraction (virtual_sdcard).

    elapsed_s   print_stats.total_duration: since the job started, heating
                and pauses included.
    print_s     print_stats.print_duration: time spent actually printing.
    eta_s       seconds left, only while printing or paused.
    eta_source  where eta_s came from, best first:
                "multiace"  multiACE's own estimate for this file (it
                            includes the swap time), scaled by progress;
                "progress"  file-progress extrapolation, once the print is
                            far enough along for it to mean something;
                "slicer"    the slicer's estimate from the file metadata
                            (no swap time), scaled by progress.
    """
    stats = stats or {}
    out = {"elapsed_s": positive_seconds(stats.get("total_duration")),
           "print_s": positive_seconds(stats.get("print_duration")),
           "eta_s": None, "eta_source": None}
    if stats.get("state") not in PRINT_ACTIVE_STATES:
        return out
    try:
        progress = float(progress or 0.0)
    except (TypeError, ValueError):
        progress = 0.0
    progress = min(max(progress, 0.0), 1.0)
    if progress >= 1.0:
        return out
    own, meta = positive_seconds(own_total_s), positive_seconds(meta_total_s)
    if own:
        out["eta_s"], out["eta_source"] = own * (1.0 - progress), "multiace"
    elif out["print_s"] and progress >= ETA_MIN_PROGRESS:
        out["eta_s"] = out["print_s"] / progress - out["print_s"]
        out["eta_source"] = "progress"
    elif meta:
        out["eta_s"], out["eta_source"] = meta * (1.0 - progress), "slicer"
    if out["eta_s"] is not None:
        out["eta_s"] = round(out["eta_s"])
    return out


def attach_estimates(rows, estimates):
    """Add `estimate` and `accuracy` to every History row that has a
    remembered estimate: the latest one filed for that file name before
    the job started. Rows are changed in place and returned.

    `accuracy` only exists for a completed job - one that was cancelled or
    failed ran for a different length of time than it was estimated for.
    It compares against Moonraker's print_duration (the time spent
    printing) when there is one, else the job's duration.
    """
    by_name = {}
    for e in estimates or []:
        by_name.setdefault(_estimate_key(e.get("filename")), []).append(e)
    for row in rows or []:
        cands = by_name.get(_estimate_key(row.get("filename")))
        start = row.get("start_time")
        if not cands or start is None:
            continue
        try:
            start = float(start)
        except (TypeError, ValueError):
            continue
        fitting = [e for e in cands
                   if float(e.get("ts") or 0.0) <= start + ESTIMATE_SLACK_S]
        if not fitting:
            continue
        est = max(fitting, key=lambda e: float(e.get("ts") or 0.0))
        row["estimate"] = {"total_s": est.get("total_s"),
                           "base_s": est.get("base_s")}
        if row.get("status") == "completed":
            row["accuracy"] = estimate_accuracy({
                "estimate": row["estimate"],
                "duration": row.get("print_duration") or row.get("duration"),
            })
    return rows


# ---------------------------------------------------------------------------
# Favourites (§5.2)
# ---------------------------------------------------------------------------
#
# Server-side, not localStorage: a star set on the desktop must show on
# the phone, and must survive a cleared browser - localStorage is correct
# for view state (the rail's collapse flag, the active tab) but a
# favourite is data.
#
# Keyed by `key` ("mr:"+job_id when Moonraker has one, else "ma:"+id),
# NOT by row.id alone - row.id only exists once a multiACE record joins,
# job_id vanishes if Moonraker's own DB is reset, and an `ambiguous` row
# carries neither. `filename`/`start_time` ride along so a favourite can
# still be re-matched by the join_history rule if its key ever
# disappears; a favourite whose job cannot be re-matched is kept and
# rendered as a tombstone rather than silently dropped.

def load_favorites(data_dir):
    """Every starred print, newest first. A missing or corrupt file reads
    as no favourites rather than an error - the same reasoning
    load_records applies to a corrupt history line."""
    try:
        with open(_favorites_path(data_dir), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    favs = (data or {}).get("favorites") if isinstance(data, dict) else None
    if not isinstance(favs, list):
        return []
    out = [f for f in favs if isinstance(f, dict) and f.get("key")]
    out.sort(key=lambda f: float(f.get("ts") or 0.0), reverse=True)
    return out


def write_favorites(data_dir, favorites):
    """Atomic tmp+os.replace, same pattern as write_swap_stats - a
    half-written favourites file on a printer that lost power must never
    be read back as valid."""
    try:
        os.makedirs(data_dir, exist_ok=True)
        tmp = _favorites_path(data_dir) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"favorites": favorites}, f, indent=2, sort_keys=True)
        os.replace(tmp, _favorites_path(data_dir))
        return True
    except Exception:
        return False


def toggle_favorite(data_dir, key, on, filename=None, start_time=None):
    """Star/unstar one print by its stable key. Returns the updated list,
    newest first.

    Bounded at MAX_FAVORITES by dropping the oldest once a new star would
    exceed it - same reasoning as MAX_JOBS, applied to a list instead of
    a rotated file.
    """
    favs = [f for f in load_favorites(data_dir) if f.get("key") != key]
    if on:
        favs.insert(0, {"key": key, "filename": filename or "",
                        "start_time": start_time, "ts": time.time()})
        favs = favs[:MAX_FAVORITES]
    write_favorites(data_dir, favs)
    return favs


# ---------------------------------------------------------------------------
# Print queue
# ---------------------------------------------------------------------------
#
# A queue entry is a file that preflight already rewrote for the loadout
# of that moment and left on the printer, not started. It is NOT a job
# queue: launching one starts that single file, nothing advances on its
# own, and Moonraker's own queue is not involved. It exists because the
# rewrite is only valid for the spools it was prepared against, so the
# entry remembers material and colour of every slot the file uses, and a
# launch is refused if any of them has changed since.

#: Bounded like the other multiACE data files - each entry also keeps a
#: gcode file on the printer's storage, so the cap is deliberately small.
MAX_QUEUE = 25


def _queue_path(data_dir):
    return os.path.join(data_dir, "queue.json")


def load_queue(data_dir):
    """Every staged entry, oldest first. A missing or corrupt file reads
    as an empty queue, like load_favorites."""
    try:
        with open(_queue_path(data_dir), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    items = (data or {}).get("queue") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [e for e in items if isinstance(e, dict) and e.get("id")]


def write_queue(data_dir, entries):
    """Atomic tmp+os.replace, same as write_favorites."""
    try:
        os.makedirs(data_dir, exist_ok=True)
        tmp = _queue_path(data_dir) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"queue": entries}, f, indent=2, sort_keys=True)
        os.replace(tmp, _queue_path(data_dir))
        return True
    except Exception:
        return False


def add_queue_entry(data_dir, entry):
    """Append one entry. Returns False when the queue is full or the
    write failed; the caller then has a file on the printer to clean up."""
    entries = load_queue(data_dir)
    if len(entries) >= MAX_QUEUE:
        return False
    entries.append(entry)
    return write_queue(data_dir, entries)


def remove_queue_entry(data_dir, queue_id):
    """Drop one entry; returns it (so the caller can delete its file), or
    None if it was not there."""
    entries = load_queue(data_dir)
    gone = [e for e in entries if e.get("id") == queue_id]
    if not gone:
        return None
    write_queue(data_dir, [e for e in entries if e.get("id") != queue_id])
    return gone[0]


def _norm_color(c):
    return str(c or "").strip().lstrip("#").lower()[:6]


def loadout_changes(expected, live_slots):
    """The slots whose spool is no longer the one the file was prepared
    for. `expected` is the entry's snapshot ({ace, slot, material,
    color}); `live_slots` is the printer's identified slots in the same
    shape. A slot that is empty or unidentified now counts as changed."""
    live = {(s.get("ace"), s.get("slot")): s for s in (live_slots or [])}
    out = []
    for e in (expected or []):
        key = (e.get("ace"), e.get("slot"))
        now = live.get(key)
        want = {"material": e.get("material") or "",
                "color": _norm_color(e.get("color"))}
        if now is None:
            out.append({"ace": key[0], "slot": key[1],
                        "expected": want, "now": None})
            continue
        have = {"material": (now.get("material") or "").strip(),
                "color": _norm_color(now.get("color"))}
        if (want["material"].lower() != have["material"].lower()
                or want["color"] != have["color"]):
            out.append({"ace": key[0], "slot": key[1],
                        "expected": want, "now": have})
    return out
