# /// script
# requires-python = ">=3.10"
# dependencies = []
# [tool.orcaslicer.plugin]
# name = "multiACE+"
# description = "Preview. Assign slicer colours to the spools loaded in multiACE+ before a print is sent to a Snapmaker U1. Needs multiACE+ 1.94 or newer on the printer."
# version = "1.97.7"
# author = "decay71"
# ///
# SPDX-License-Identifier: GPL-3.0-only
"""multiACE+ plugin for OrcaSlicer 2.5.

Two parts:

* a page that shows the printer's multiACE web interface, and
* a window before a print is sent: one row per slicer colour with the
  spools loaded on the printer, prefilled with the printer's own proposal.

The plugin holds no assignment or rewrite logic. The printer analyses the
file (POST /multiace/api/preflight), rewrites it with the chosen assignment
(POST /multiace/api/preflight/print, deliver=return) and hands the result
back; OrcaSlicer then uploads and starts that file as usual. See
multiace/docs/LOADOUT_API.md, section 6.

The window step runs at Step.psGCodePostProcess. OrcaSlicer only calls it
when "multiACE+ - assign and send" is listed under the process option
"slicing_pipeline_plugin".
"""
import base64
import json
import os
import queue
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import threading
import types
import uuid

try:
    import orca
except ImportError:      # imported outside OrcaSlicer (tests)
    orca = None

VERSION = "1.97.7"
PROCESSED_MARKER = b"; multiACE processed:"
SEND_NAME = "multiACE+ - assign and send"
OLD_SEND_NAME = "multiACE - assign and send"      # before 1.95.60
PAGE_NAME = "multiACE+"

HTTP_TIMEOUT = 20.0
SWITCH_TIMEOUT = 3.0          # another U1 in the window: answer quickly or offline
OFFLINE_TEXT = "%s does not answer. Is it switched off or offline?"
UPLOAD_TIMEOUT = 600.0
JOB_TIMEOUT = 900.0
POLL_S = 0.5
QUEUE_DIR = "multiace_queue"


class PrinterError(Exception):
    """A request to the printer failed; str() is the text for the user."""


# --- address ---------------------------------------------------------------

def printer_base(print_host):
    """'http://<host>[:port]/multiace' from OrcaSlicer's print_host, or ''.

    multiACE is served by the printer's web server, not by Moonraker, so a
    Moonraker port (7125) is dropped."""
    raw = str(print_host or "").strip().strip('"').strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "http://" + raw
    parts = urllib.parse.urlsplit(raw)
    host = parts.hostname or ""
    if not host:
        return ""
    if ":" in host:
        host = "[%s]" % host
    try:
        port = parts.port
    except ValueError:
        port = None
    if port in (None, 80, 7125):
        netloc = host
    else:
        netloc = "%s:%d" % (host, port)
    scheme = parts.scheme if parts.scheme in ("http", "https") else "http"
    return "%s://%s/multiace" % (scheme, netloc)


# --- HTTP ------------------------------------------------------------------

def _detail(body):
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return body.decode("utf-8", "replace").strip()[:300]
    if isinstance(data, dict) and "detail" in data:
        return str(data["detail"])
    return str(data)[:300]


class Printer:
    """The few multiACE calls the plugin makes."""

    def __init__(self, base):
        self.base = base.rstrip("/")
        parts = urllib.parse.urlsplit(self.base)
        # Moonraker is served by the same web server, one level up
        self.origin = "%s://%s" % (parts.scheme, parts.netloc)

    def _open(self, req, timeout):
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            err = PrinterError(_detail(e.read()) or "HTTP %d" % e.code)
            err.status = e.code
            raise err
        except Exception as e:
            # URLError/OSError, and whatever OrcaSlicer's permission audit
            # raises for a host the user has not allowed yet.
            err = PrinterError("printer not reachable at %s: %s"
                               % (req.full_url, getattr(e, "reason", e)))
            err.status = None
            raise err

    def grant(self, timeout=5.0):
        """Touch the bare printer address so OrcaSlicer asks ONCE for the
        whole host. A permission given for a URL with a path or query only
        covers that exact URL, and the status URL changes with every job.
        Call it on the UI thread: there the question is asked inline, on a
        worker thread the request is refused and asked afterwards."""
        parts = urllib.parse.urlsplit(self.base)
        host = parts.hostname or ""
        if ":" in host:
            host = "[%s]" % host
        try:
            urllib.request.urlopen(urllib.request.Request(
                "%s://%s" % (parts.scheme, host), method="HEAD"),
                timeout=timeout).close()
        except Exception:
            pass

    def _image(self, url, etag=None, timeout=4.0):
        """(bytes, content type, etag) of an image; bytes None when the
        printer says it has not changed."""
        req = urllib.request.Request(url)
        if etag:
            req.add_header("If-None-Match", etag)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return (r.read(), r.headers.get("Content-Type")
                        or "image/jpeg", r.headers.get("ETag"))
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return None, None, etag
            raise PrinterError("HTTP %d" % e.code)
        except Exception as e:
            raise PrinterError(str(getattr(e, "reason", e)))

    def live_sources(self):
        """What the window can show live: the touchscreen, the cameras."""
        out = {"screen": False, "cams": [], "light": None,
               "panel": self.base + "/?panel=1"}
        try:
            out["screen"] = bool(self.get_json(
                "/api/screen-available", timeout=4.0).get("available"))
        except PrinterError:
            pass
        try:
            out["light"] = self.light()
        except PrinterError:
            pass
        try:
            info = self.get_json("/api/webcam/info", timeout=6.0)
            out["cams"] = [str(c.get("name") or "")
                           for c in info.get("cameras") or []
                           if c.get("kind") != "iframe"]
        except PrinterError:
            pass
        return out

    def light(self):
        """Chamber light in percent, None when the printer has none."""
        return self.get_json("/api/print-control", timeout=4.0).get("light")

    def set_light(self, on):
        self.post_json("/api/print-control",
                       {"verb": "light", "value": 100 if on else 0},
                       timeout=6.0)
        return self.light()

    def screen_frame(self, etag=None):
        return self._image(self.origin + "/screen/snapshot", etag)

    def cam_frame(self, name):
        return self._image(self.base + "/api/webcam/snapshot?cam="
                           + urllib.parse.quote(name or ""), timeout=8.0)

    def touch(self, action, x, y):
        req = urllib.request.Request(
            "%s/screen/touch?a=%s&x=%d&y=%d" % (
                self.origin, urllib.parse.quote(str(action)), int(x),
                int(y)), data=b"", method="POST")
        try:
            urllib.request.urlopen(req, timeout=3.0).close()
        except Exception:
            pass

    def get_json(self, path, timeout=HTTP_TIMEOUT):
        with self._open(urllib.request.Request(self.base + path),
                        timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def post_json(self, path, body, timeout=HTTP_TIMEOUT):
        req = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with self._open(req, timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def upload(self, path, file_path, name, fields=None, base=None):
        """Multipart upload of one file (field "file"), streamed. fields:
        plain form fields sent before the file."""
        boundary = "multiace" + uuid.uuid4().hex
        safe = os.path.basename(name).replace('"', "") or "print.gcode"
        pre = "".join(
            "--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n"
            "%s\r\n" % (boundary, k, v) for k, v in (fields or {}).items())
        head = (pre + "--%s\r\nContent-Disposition: form-data; "
                "name=\"file\"; "
                "filename=\"%s\"\r\nContent-Type: application/octet-stream"
                "\r\n\r\n" % (boundary, safe)).encode("utf-8")
        tail = ("\r\n--%s--\r\n" % boundary).encode("ascii")
        size = os.path.getsize(file_path)

        def body():
            yield head
            with open(file_path, "rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk
            yield tail

        req = urllib.request.Request(
            (base or self.base) + path, data=body(), method="POST",
            headers={"Content-Type":
                     "multipart/form-data; boundary=" + boundary,
                     "Content-Length": str(len(head) + size + len(tail))})
        with self._open(req, UPLOAD_TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8"))

    def download(self, path, dest):
        with self._open(urllib.request.Request(self.base + path),
                        UPLOAD_TIMEOUT) as r, open(dest, "wb") as out:
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)

    # the calls
    def has_multiace(self, timeout=HTTP_TIMEOUT):
        """True when the address answers as multiACE. A printer without it
        (404) is False; one that cannot be reached raises."""
        try:
            return isinstance(self.get_json("/api/version", timeout), dict)
        except PrinterError as e:
            if getattr(e, "status", None) is None:
                raise
            return False

    def preflight(self, file_path, name):
        return self.upload("/api/preflight", file_path, name)

    def to_inbox(self, file_path, name):
        return self.upload("/api/preflight/inbox", file_path, name)

    def spools(self):
        """{target id: {weight_g, pct, sub}}: weight of the bound spool and
        the filament's sub-type, each where known; {} when the printer's
        multiACE does not offer it."""
        try:
            got = self.get_json("/api/orca/spools")
        except PrinterError:
            return {}
        got = got.get("spools") if isinstance(got, dict) else None
        return got if isinstance(got, dict) else {}

    def stage_in_queue(self, file_path, staged_name):
        """Put a finished file into the print queue folder on the printer
        (Moonraker upload, not started)."""
        return self.upload("/server/files/upload", file_path, staged_name,
                           fields={"root": "gcodes", "path": QUEUE_DIR,
                                   "print": "false"}, base=self.origin)

    def unstage(self, staged_name):
        req = urllib.request.Request(
            "%s/server/files/gcodes/%s/%s" % (
                self.origin, QUEUE_DIR, urllib.parse.quote(staged_name)),
            method="DELETE")
        try:
            self._open(req, HTTP_TIMEOUT).close()
        except PrinterError:
            pass

    def options(self):
        """Current printer settings for the window. {} when the printer's
        multiACE does not offer them yet."""
        try:
            got = self.get_json("/api/orca/options")
        except PrinterError:
            return {}
        return got if isinstance(got, dict) else {}

    def set_options(self, options):
        return self.post_json("/api/orca/options", options)

    def upload_and_print(self, file_path, name):
        """Hand a finished file to this printer and start it (Moonraker),
        for a U1 other than the one OrcaSlicer itself sends to."""
        return self.upload("/server/files/upload", file_path, name,
                           fields={"root": "gcodes", "print": "true"},
                           base=self.origin)

    def send_prefs(self):
        """Remembered send-window choices the printer keeps for the web
        and the plugin alike. None when its multiACE has no such store."""
        try:
            got = self.get_json("/api/send-prefs")
        except PrinterError:
            return None
        return got if isinstance(got, dict) else None

    def save_send_prefs(self, prefs):
        """Store the choices; a failure only costs the remembered values."""
        try:
            self.post_json("/api/send-prefs", prefs)
        except PrinterError:
            pass

    def start(self, body):
        return self.post_json("/api/preflight/print", body)

    def status(self, job_id):
        return self.get_json("/api/preflight/print/status?job_id="
                             + urllib.parse.quote(job_id))

    def fetch(self, job_id, dest):
        self.download("/api/preflight/result?job_id="
                      + urllib.parse.quote(job_id), dest)


# --- the table -------------------------------------------------------------

def _mat(value):
    return str(value or "").strip().lower()


def build_view(report, unset=None):
    """What the window shows, from the printer's preflight report.

    rows: one per slicer colour, each with its selectable targets (same
    material only) and the printer's proposal as the default.
    unset: "a_s" keys of occupied slots without a known material (the
    tiles show them as "occupied, not set", never as empty)."""
    if unset is None:
        unset = _slot_keys(report.get("unset_slots"))
    head = bool(report.get("head_mode"))
    if head:
        targets = [dict(t) for t in report.get("targets") or []]
        plan = (report.get("plans") or {}).get("loadout") or {}
        default = {m.get("t"): m.get("target_id")
                   for m in plan.get("mapping") or []}
    else:
        targets = []
        for s in report.get("live_slots") or []:
            targets.append({
                "id": "slot-%d-%d" % (s["ace"], s["slot"]), "kind": "ace",
                "ace": s["ace"], "slot": s["slot"], "head": s["slot"],
                "material": s.get("material") or "",
                "color": s.get("color") or "", "name": s.get("name") or "",
                "subtype": s.get("subtype") or ""})
        plan = (report.get("plans") or {}).get("slicer") or {}
        default = {}
        for m in plan.get("mapping") or []:
            slot = m.get("slot")
            if slot:
                default[m.get("t")] = "slot-%d-%d" % (slot["ace"],
                                                      slot["slot"])
    rows = []
    for c in report.get("slicer_colors") or []:
        t = c.get("t")
        mat = _mat(c.get("material"))
        opts = [x["id"] for x in targets
                if not mat or not _mat(x.get("material"))
                or _mat(x.get("material")) == mat]
        pick = default.get(t)
        rows.append({"t": t, "hex": c.get("hex") or "",
                     "name": c.get("name") or "",
                     "material": c.get("material") or "",
                     "options": opts,
                     "default": pick if pick in opts else ""})
    est = plan.get("estimate") if isinstance(plan.get("estimate"),
                                              dict) else {}
    need = {}
    for c in est.get("per_color") or []:
        try:
            need[c.get("t")] = round(float(c.get("print_g") or 0)
                                     + float(c.get("purge_g") or 0), 1)
        except (TypeError, ValueError):
            pass
    for row in rows:
        row["need_g"] = need.get(row["t"])
    bg = plan.get("bg") if isinstance(plan.get("bg"), dict) else {}
    plans = [_plan_card("loaded", plan,
                        {r["t"]: r["default"] for r in rows if r["default"]})]
    if head:
        by_t = {r["t"]: r for r in rows}
        for key in PLAN_KEYS:
            p = (report.get("plans_reorder") or {}).get(key)
            pick = _plan_choice(p, by_t)
            if pick is None:
                off = _off_card(key, p, "reorder")
                if off is not None:
                    plans.append(off)
            else:
                card = _plan_card(key, p, pick)
                card["moves"] = _plan_moves(p, pick, by_t)
                card["todo"] = [{"tid": pick[int(t)], "t": int(t),
                                 "why": "swap"} for t in card["moves"]]
                plans.append(card)
        # scope 'all': the load proposal over every slot of the connected
        # MMUs, empty ones included; it prints once the spools lie so
        planned = {x["id"]: x for x in targets}
        for key in PLAN_KEYS:
            p = (report.get("plans") or {}).get(key)
            card = _all_scope_card(key, p, by_t, planned, targets, unset)
            if card is None:
                card = _off_card(key, p, "all")
            if card is not None:
                plans.append(card)
    return {"head_mode": head, "rows": rows, "targets": targets,
            "unset_slots": sorted(unset),
            "plans": plans if len(plans) > 1 else [],
            "summary": {"swaps": plan.get("swaps"),
                        "bg_ok": bg.get("bg_ok"),
                        "bg_of": bg.get("unloads"),
                        "total_s": est.get("total_s"),
                        "grams": (round(sum(need.values()), 1)
                                  if need else None)},
            "plan": {"estimate": plan.get("estimate"),
                     "swaps": plan.get("swaps")},
            "filename": report.get("filename") or "",
            "missing_materials": report.get("missing_materials") or [],
            "unconnected_heads": report.get("unconnected_heads") or []}


PLAN_KEYS = ("optimize", "layer", "color")


def _plan_choice(plan, by_t):
    """{t: target_id} of a printer plan on the loaded spools, or None when
    the plan cannot be shown as a choice in the window."""
    if not isinstance(plan, dict) or not plan.get("feasible"):
        return None
    pick = {}
    for m in plan.get("mapping") or []:
        if m.get("tier") == "copy":
            continue
        try:
            if m.get("kind") == "pin":
                tid = "feeder-%d" % int(m["head"])
            elif m.get("kind") == "ace":
                tid = "slot-%d-%d" % (int(m["ace"]), int(m["slot"]))
            else:
                return None
        except (KeyError, TypeError, ValueError):
            return None
        row = by_t.get(m.get("t"))
        if row is None or tid not in row["options"]:
            return None
        pick[m.get("t")] = tid
    return pick if len(pick) == len(by_t) else None


def _plan_moves(plan, pick, by_t):
    """The slicer colours whose spool has to be moved into the plan's slot
    first: the slot holds a spool of another colour (the printer's tier
    'fallback') and it is not where the colour prints as loaded."""
    out = []
    for m in plan.get("mapping") or []:
        t = m.get("t")
        if m.get("tier") != "fallback" or t not in pick:
            continue
        if pick[t] != (by_t[t].get("default") or ""):
            out.append(str(t))
    return sorted(set(out), key=int)


def _rgb_hex(value):
    h = str(value or "").strip().lstrip("#")
    if len(h) in (3, 4):
        h = "".join(c * 2 for c in h[:3])
    if len(h) < 6:
        return None
    try:
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def _near(a, b, limit=60.0):
    ra, rb = _rgb_hex(a), _rgb_hex(b)
    if ra is None or rb is None:
        return False
    return sum((x - y) ** 2 for x, y in zip(ra, rb)) ** 0.5 <= limit


def _slot_keys(raw):
    """{"a_s", ...} from a list of {"ace": a, "slot": s}."""
    out = set()
    for e in raw or []:
        try:
            out.add("%d_%d" % (int(e["ace"]), int(e["slot"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _all_scope_card(key, plan, by_t, planned, targets, unset=()):
    """A load proposal ('use all slots') as a plan card, or None. Slots the
    window does not know yet (empty ones) are added to `targets` as
    placeholders. `todo` names every slot that needs a spool first: 'load'
    for an empty slot, 'set' for one holding a spool without a known
    material (replace it or set its material), 'swap' for one holding
    another material or colour."""
    if not isinstance(plan, dict) or not plan.get("feasible"):
        return None
    pick, extra = {}, []
    for m in plan.get("mapping") or []:
        t = m.get("t")
        if t not in by_t:
            continue
        try:
            if m.get("kind") == "pin":
                tid = "feeder-%d" % int(m["head"])
            elif m.get("kind") == "ace":
                tid = "slot-%d-%d" % (int(m["ace"]), int(m["slot"]))
            else:
                return None
        except (KeyError, TypeError, ValueError):
            return None
        if tid not in planned:
            if m.get("kind") != "ace":
                return None
            ghost = {"id": tid, "kind": "ace", "ace": int(m["ace"]),
                     "slot": int(m["slot"]), "head": m.get("head"),
                     "material": "", "color": "", "name": "", "ghost": True}
            if "%d_%d" % (ghost["ace"], ghost["slot"]) in unset:
                ghost["unset"] = True
            planned[tid] = ghost
            targets.append(ghost)
        if m.get("tier") == "copy":
            extra.append({"t": t, "tid": tid})
        elif t not in pick:
            pick[t] = tid
    if len(pick) != len(by_t):
        return None
    todo = []
    for t, tid in list(pick.items()) + [(e["t"], e["tid"]) for e in extra]:
        x, row = planned[tid], by_t[t]
        if x.get("ghost"):
            todo.append({"tid": tid, "t": t,
                         "why": "set" if x.get("unset") else "load"})
        elif (_mat(x.get("material")) != _mat(row.get("material"))
              or not _near(x.get("color"), row.get("hex"))):
            todo.append({"tid": tid, "t": t, "why": "swap"})
    card = _plan_card(key, plan, pick)
    card.update({"id": "all-" + key, "scope": "all", "todo": todo,
                 "extra": [{"t": e["t"], "tid": e["tid"]} for e in extra],
                 "moves": sorted({str(e["t"]) for e in todo}, key=int)})
    return card


def _off_card(key, plan, scope):
    """A plan the printer could not make, shown greyed with its reason.
    None when there is no such plan at all."""
    if not isinstance(plan, dict) or plan.get("feasible"):
        return None
    return {"id": ("all-" if scope == "all" else "") + key + "-off",
            "key": key, "scope": scope, "off": True, "choice": {},
            "todo": [], "swaps": None,
            "reason": str(plan.get("reason") or "")}


def _plan_card(key, plan, pick):
    plan = plan if isinstance(plan, dict) else {}
    est = plan.get("estimate") if isinstance(plan.get("estimate"),
                                              dict) else {}
    bg = plan.get("bg") if isinstance(plan.get("bg"), dict) else {}
    need = {}
    for c in est.get("per_color") or []:
        try:
            need[str(c.get("t"))] = round(float(c.get("print_g") or 0)
                                          + float(c.get("purge_g") or 0), 1)
        except (TypeError, ValueError):
            pass
    return {"key": key, "id": key, "scope": "reorder", "todo": [],
            "extra": [],
            "choice": {str(t): v for t, v in pick.items()},
            "swaps": plan.get("swaps"), "bg_ok": bg.get("bg_ok"),
            "bg_of": bg.get("unloads"), "total_s": est.get("total_s"),
            "need": need, "moves": [],
            "grams": round(sum(need.values()), 1) if need else None,
            "estimate": plan.get("estimate")}


def plan_for_choice(view, choice, plan=None):
    """The plan card the choice equals (the loaded one first; with `plan`
    that card when it matches), or None."""
    want = {str(r["t"]): str((choice or {}).get(str(r["t"])) or "")
            for r in view["rows"]}
    cards = view.get("plans") or []
    if plan:
        cards = [p for p in cards if p.get("id") == plan] + cards
    for p in cards:
        if p.get("off"):
            continue
        if {k: str(p["choice"].get(k) or "") for k in want} == want:
            return p
    return None


PREF_KEYS = ("bed_mesh", "camera", "flow_cal")
OPTION_KEYS = ("airprint", "quad", "replenish", "noodle", "clean_bed",
               "led_off")
SENS_KEYS = ("noodle_sens", "clean_bed_sens")


def wanted_options(options):
    """The printer settings from the window: on/off switches as bools,
    detection sensitivities as 'high'/'low'."""
    out = {k: bool(v) for k, v in (options or {}).items()
           if k in OPTION_KEYS}
    out.update({k: v for k, v in (options or {}).items()
                if k in SENS_KEYS and v in ("high", "low")})
    return out


ENCLOSURE_MODES = ("auto", "custom", "off")


def enclosure_clean(raw):
    """{"mode", "exhaust", "inner"} from the window, or None when it sent
    nothing usable. Speeds are whole percent, 0-100."""
    if not isinstance(raw, dict):
        return None
    mode = str(raw.get("mode") or "").strip().lower()
    if mode not in ENCLOSURE_MODES:
        return None

    def pct(v, default):
        try:
            return max(0, min(100, int(round(float(v)))))
        except (TypeError, ValueError):
            return default
    return {"mode": mode, "exhaust": pct(raw.get("exhaust"), 60),
            "inner": pct(raw.get("inner"), 0)}


def print_body(report, view, choice, prefs=None, plan=None, eject=None,
               enclosure=None):
    """The /api/preflight/print body for the chosen {t: target_id}.
    prefs: the per-print switches (bed mesh, timelapse, flow calibration).
    eject: after the print, ["a_s", ...] slots to wind out, ["all"] every
    unlocked spool, or ["unload"] the heads only.
    enclosure: {"mode": "auto"|"custom"|"off", "exhaust", "inner"}; the
    printer stamps the fans, auto (or none) leaves the file as sliced.
    plan: the id of the plan card the window showed; a load proposal
    ('use all slots') that was not edited prints as that plan, so the
    printer places its copies and checks the spools itself."""
    body = {"token": report["token"], "deliver": "return"}
    for key in PREF_KEYS:
        if (prefs or {}).get(key):
            body[key] = True
    ej = [str(k) for k in (eject or []) if isinstance(k, str)
          and re.match(r"^(\d+_\d+|unload|all)$", k)]
    if ej:
        body["eject"] = ej
    enc = enclosure_clean(enclosure)
    if enc is not None:
        body["enclosure"] = enc
    card = plan_for_choice(view, choice, plan) if plan else None
    if card is not None and card.get("id") == plan \
            and card.get("scope") == "all" and view["head_mode"]:
        body.update({"mode": "head", "head_plan": card["key"],
                     "head_scope": "all",
                     "head_assignment": dict(card["choice"])})
        return body
    by_id = {x["id"]: x for x in view["targets"]}
    picked = {}
    for row in view["rows"]:
        tid = (choice or {}).get(str(row["t"]))
        if tid is None:
            tid = (choice or {}).get(row["t"])
        if tid and (by_id.get(tid) or {}).get("ghost"):
            raise PrinterError("colour %d still points at an empty slot: "
                               "load the spool or pick a loaded one"
                               % (int(row["t"]) + 1))
        if not tid or tid not in row["options"]:
            raise PrinterError("no spool chosen for colour %d"
                               % (int(row["t"]) + 1))
        picked[row["t"]] = tid
    if view["head_mode"]:
        body["mode"] = "head"
        body["head_plan"] = "loadout"
        body["head_assignment"] = {str(t): tid for t, tid in picked.items()}
    else:
        body["mode"] = "slicer"
        remap = {}
        for t, tid in picked.items():
            x = by_id[tid]
            synth = int(x["ace"]) * 4 + int(x["slot"])
            if synth != int(t):
                remap[str(t)] = synth
        body["remap"] = remap
    return body


def rewrite_into(printer, report, view, choice, gcode_path,
                 progress=None, cancelled=None, sleep=time.sleep,
                 prefs=None, options=None, plan=None, eject=None,
                 enclosure=None):
    """Have the printer rewrite the file and put the result at gcode_path.
    options: printer settings from the window, applied first."""
    body = print_body(report, view, choice, prefs, plan, eject, enclosure)
    wanted = wanted_options(options)
    if wanted:
        printer.set_options(wanted)
    job = printer.start(body)["job_id"]
    deadline = time.time() + JOB_TIMEOUT
    while True:
        st = printer.status(job)
        if progress:
            progress(st.get("percent") or 0.0, st.get("stage") or "")
        if st.get("done"):
            break
        if cancelled and cancelled():
            raise PrinterError("cancelled")
        if time.time() > deadline:
            raise PrinterError("the printer did not finish the file")
        sleep(POLL_S)
    if st.get("error"):
        raise PrinterError(st["error"])
    tmp = gcode_path + ".multiace"
    try:
        printer.fetch(job, tmp)
        with open(tmp, "rb") as fh:
            if PROCESSED_MARKER not in fh.read(1 << 20):
                raise PrinterError("the printer returned an unprocessed "
                                   "file")
        if cancelled and cancelled():
            raise PrinterError("cancelled")
        os.replace(tmp, gcode_path)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


# --- local engine ------------------------------------------------------------

ENGINE_MODULES = (("swap_cost", "swap_cost"),
                  ("post_process_virtual_toolheads", "postprocess"),
                  ("preflight_core", "core"))


def load_engine_modules(sources):
    """The printer's preflight code as modules: {name: module}. They are
    private to this plugin: nothing is registered with Python's import
    system. preflight_core finds its estimate model through its own
    module variable."""
    mods = {}
    for name, key in ENGINE_MODULES:
        src = sources.get(key)
        if not src:
            if key == "swap_cost":           # optional on the printer too
                continue
            raise PrinterError("the printer sent no %s source" % key)
        mod = types.ModuleType(name)
        mod.__file__ = "<printer>/%s.py" % name
        exec(compile(src, mod.__file__, "exec"), mod.__dict__)
        mods[name] = mod
    core = mods["preflight_core"]
    if "swap_cost" in mods and getattr(core, "_swap_cost", None) is None:
        core._swap_cost = mods["swap_cost"]
    return mods


class LocalEngine:
    """The printer's preflight, run here: the code and the loaded spools
    come from the printer, the file never leaves this machine until
    OrcaSlicer uploads the finished print."""

    def __init__(self, printer):
        mods = load_engine_modules(printer.get_json("/api/preflight/pysrc"))
        self.pp = mods["post_process_virtual_toolheads"]
        self.core = mods["preflight_core"]
        self.sig = self._take(printer.get_json("/api/preflight/livedata"))
        self.parsed = None
        self.capture = {}

    def _take(self, live):
        self.live_slots = live.get("live_slots") or []
        self.head_ctx = live.get("head_ctx") or {"mode": "multi"}
        self.cost_params = live.get("cost_params") or {}
        self._take_eject(live)
        return json.dumps([self.live_slots, self.head_ctx], sort_keys=True)

    def _take_eject(self, live):
        """The slots "eject all after the print" winds out, as the printer
        counts them (occupied, not eject-locked); None from a printer
        that does not send the list (before the eject lock)."""
        raw = live.get("eject_slots")
        self.eject_slots = (None if not isinstance(raw, list) else
                            [str(k) for k in raw if isinstance(k, str)])
        self.eject_lock = [str(k) for k in (live.get("eject_lock") or [])
                           if isinstance(k, str)]

    def changed(self, printer):
        """True when the loaded spools or the heads changed on the printer
        since they were last read; the new state is then taken over."""
        live = printer.get_json("/api/preflight/livedata", timeout=3.0)
        sig = json.dumps([live.get("live_slots") or [],
                          live.get("head_ctx") or {"mode": "multi"}],
                         sort_keys=True)
        if sig == self.sig:
            self._take_eject(live)
            return False
        self.sig = self._take(live)
        self.capture = {}
        return True

    def _parse(self, gcode_path):
        with open(gcode_path, "r", encoding="utf-8",
                  errors="replace") as fh:
            return self.core.parse_meta(self.pp, fh, with_header=True)

    def restore(self, gcode_path):
        """A file multiACE already processed, turned back into the slicer
        export in place: "none" (not processed), "restored", or
        "failed: <reason>" (the printer's code cannot, or the file has no
        restore information)."""
        fn = getattr(self.core, "restore_if_processed", None)
        if fn is None:
            return "failed: this multiACE cannot restore a processed file"
        return fn(self.pp, gcode_path)

    def report(self, gcode_path, name):
        colors, types_, naces, _used, plan, meta, header = \
            self._parse(gcode_path)
        self.parsed = (colors, types_, naces, meta)
        return self.core.build_report(
            self.pp, slicer_colors=colors, slicer_types=types_,
            num_aces=naces, plan_proxy=plan, live_slots=self.live_slots,
            head_ctx=self.head_ctx, token="", filename=name,
            size=os.path.getsize(gcode_path), meta=meta,
            header_text=header, cost_params=self.cost_params,
            estimate_capture=self.capture)

    def can_count(self):
        return bool(self.capture.get("ctx"))

    def numbers(self, view, choice):
        """The plan card (swaps, background swaps, time, filament) of a
        hand-made choice, or None when it cannot be worked out here."""
        ctx = self.capture.get("ctx")
        if not ctx or not view.get("head_mode"):
            return None
        try:
            pick = {str(r["t"]): str((choice or {})[str(r["t"])])
                    for r in view["rows"]}
            core, pp = self.core, self.pp
            assignment = core.assignment_from_target_ids(
                pick, self.capture.get("targets") or [])
            if any(e.get("kind") == "none" for e in assignment.values()):
                return None
            events = self.capture.get("events") or []
            plan = {"swaps": pp.head_mode_swap_count(events, assignment)}
            bg = core._bg_stats_for(
                pp, events, assignment, ctx.get("event_times"),
                ctx.get("bg_heads"),
                bg_units=core.multi_bg_units(self.head_ctx))
            if bg is not None:
                plan["bg"] = bg
            est = core.recompute_estimate(self.capture, target_ids=pick)
            plan["estimate"] = (est or {}).get("estimate")
            return _plan_card("custom", plan, pick)
        except Exception:
            return None

    def rewrite(self, body, gcode_path, progress=None, cancelled=None):
        """Rewrite gcode_path in place for the /api/preflight/print body.
        cancelled() is asked at every stage and before the file is put in
        place; a cancel leaves gcode_path untouched."""
        colors, types_, naces, meta = self.parsed

        def stage(st, pc):
            if cancelled and cancelled():
                raise PrinterError("cancelled")
            if progress:
                progress(pc, st)
        tmp_a, tmp_b = gcode_path + ".ma_a", gcode_path + ".ma_b"
        core = self.core
        # restore marks like the printer writes them (multiACE+ 1.99); an
        # older printer's code has no journal and writes the file without
        journal = (core.restore_journal(self.pp)
                   if hasattr(core, "restore_journal") else None)
        run = getattr(core, "run_journaled", None) or (
            lambda jj, fn, *a, **k: fn(*a, **k))
        try:
            final = run(
                journal, core.rewrite_pipeline,
                self.pp, src_path=gcode_path, tmp_a=tmp_a, tmp_b=tmp_b,
                slicer_colors=colors, slicer_types=types_, num_aces=naces,
                live_slots=self.live_slots, head_ctx=self.head_ctx,
                mode=body["mode"], remap_override=body.get("remap"),
                head_assignment=body.get("head_assignment"),
                head_plan=body.get("head_plan", "loadout"), meta=meta,
                set_stage=stage, head_scope=body.get("head_scope", "all"))
            prefs = [bool(body.get(k)) for k in PREF_KEYS]
            if any(prefs):
                other = tmp_b if final == tmp_a else tmp_a
                run(journal, core.prepend_print_prefs, final, other, *prefs)
                final = other
            # enclosure fans (multiACE+ 1.99): an older printer's code has
            # no enclosure_choice/apply_enclosure, the file stays as sliced
            enc = (core.enclosure_choice(body.get("enclosure"))
                   if hasattr(core, "enclosure_choice") else None)
            if enc is not None and hasattr(core, "apply_enclosure"):
                other = tmp_b if final == tmp_a else tmp_a
                run(journal, core.apply_enclosure, final, other,
                    enc[0], enc[1])
                final = other
            if body.get("eject"):
                unload = "unload" in body["eject"]
                if not hasattr(self.core, "append_eject") or (
                        unload and not hasattr(self.core,
                                               "eject_wants_unload")):
                    raise PrinterError("this multiACE cannot unload or eject "
                                       "after the print, update it first")
                other = tmp_b if final == tmp_a else tmp_a
                if unload:
                    run(journal, core.append_eject, final, other, [], True)
                elif "all" in body["eject"]:
                    if not hasattr(self.core, "eject_wants_all"):
                        raise PrinterError("this multiACE cannot eject all "
                                           "after the print, update it first")
                    run(journal, core.append_eject, final, other, [], False,
                        True)
                else:
                    run(journal, core.append_eject, final, other,
                        core.eject_slots(body["eject"]))
                final = other
            if journal is not None:
                # last step, after prefs and eject: the marks read the export
                other = tmp_b if final == tmp_a else tmp_a
                final = core.finish_restore(journal, gcode_path, final, other)
            with open(final, "rb") as fh:
                if PROCESSED_MARKER not in fh.read(1 << 20):
                    raise PrinterError("the file came out unprocessed")
            if cancelled and cancelled():
                raise PrinterError("cancelled")
            os.replace(final, gcode_path)
        finally:
            for tmp in (tmp_a, tmp_b):
                try:
                    os.remove(tmp)
                except OSError:
                    pass


def make_engine(printer):
    """The local engine, or None when it cannot be set up (a printer whose
    multiACE does not hand out its code, code this Python cannot run):
    the printer then does the work itself."""
    try:
        return LocalEngine(printer)
    except Exception:
        return None


def rewrite_local(engine, printer, report, view, choice, gcode_path,
                  progress=None, prefs=None, options=None, cancelled=None,
                  plan=None, eject=None, enclosure=None):
    """rewrite_into, computed here. The settings and the per-print
    switches still go to the printer."""
    body = print_body(report, view, choice, prefs, plan, eject, enclosure)
    wanted = wanted_options(options)
    if wanted:
        printer.set_options(wanted)
    try:
        engine.rewrite(body, gcode_path, progress, cancelled)
    except PrinterError:
        raise
    except Exception as exc:
        raise PrinterError(str(exc) or type(exc).__name__)
    sent = {k: True for k in PREF_KEYS if body.get(k)}
    if sent:
        try:
            printer.post_json("/api/preflight/prefs", sent)
        except PrinterError:
            pass             # refused while a print runs, as on the printer


def is_default_choice(view, choice):
    return all(str((choice or {}).get(str(r["t"])) or "") == (r["default"]
               or "") for r in view["rows"])


def queue_local(engine, printer, report, view, choice, gcode_path, name,
                progress=None, prefs=None, options=None, cancelled=None,
                plan=None, eject=None, enclosure=None):
    """Rewrite the file here and stage it in the printer's print queue.
    The per-print switches travel in the file's marker; the queue applies
    them when the entry is started."""
    body = print_body(report, view, choice, prefs, plan, eject, enclosure)
    wanted = wanted_options(options)
    if wanted:
        printer.set_options(wanted)
    try:
        engine.rewrite(body, gcode_path, progress, cancelled)
        used = engine.core.used_ace_slots_file(gcode_path)
    except PrinterError:
        raise
    except Exception as exc:
        raise PrinterError(str(exc) or type(exc).__name__)
    base_name = os.path.basename(name).replace('"', "") or "print.gcode"
    staged = uuid.uuid4().hex[:12] + "_" + base_name
    if cancelled and cancelled():
        raise PrinterError("cancelled")
    printer.stage_in_queue(gcode_path, staged)
    entry = {"filename": base_name, "path": QUEUE_DIR + "/" + staged,
             "mode": body["mode"], "used_slots": used}
    shown = plan_for_choice(view, choice, plan)   # the numbers it showed
    if shown is None:
        shown = engine.numbers(view, choice)
    if shown is None and is_default_choice(view, choice):
        shown = view.get("plan") or {}
    if shown:
        entry.update({k: shown.get(k) for k in ("estimate", "swaps")
                      if shown.get(k) is not None})
    try:
        printer.post_json("/api/queue", entry)
    except PrinterError:
        printer.unstage(staged)
        raise


THUMB_RE = re.compile(
    r"^; thumbnail(?:_PNG)? begin (\d+)x(\d+) \d+\s*$(.*?)^; thumbnail"
    r"(?:_PNG)? end", re.S | re.M)


_SETTINGS_ID_RE = re.compile(rb"^;\s*filament_settings_id\s*=\s*(.*)$",
                             re.MULTILINE)
_SUBS_CACHE = {}


def _split_ids(raw):
    """'"A";"B C"' or 'A;B' -> ['A', 'B C']."""
    out = []
    for part in re.findall(r'"([^"]*)"|([^;]+)', raw):
        name = (part[0] or part[1]).strip()
        if part[0] or name:
            out.append(name)
    return out


# The same comparable sub-type as the printer's matcher (post-processor
# subtype_key): vendor and place in the name do not matter, basic/generic
# count as none.
SUBTYPE_KEYWORDS = ("support", "matte", "silk", "cf", "gf", "metal", "marble",
                    "wood", "glow", "translucent", "sparkle", "galaxy",
                    "tough", "rapid", "lite", "aero", "hf")
_SUBTYPE_NONE = ("generic", "basic", "none", "for", "default")


def sub_key(text, material=None, profile=False):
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


def _profile_sub(name, material):
    """The words after the material in a filament profile name, without
    the printer suffix: 'Generic PLA Support @U1' -> 'Support'."""
    base = name.split("@")[0].strip()
    words = base.split()
    mat = (material or "").strip().upper()
    for i, w in enumerate(words):
        if mat and w.upper() == mat:
            return " ".join(words[i + 1:])
    return ""


def slicer_profiles(gcode_path, tail=2 << 20, head=1 << 20):
    """The slicer's filament profile names per filament, from the
    filament_settings_id line (config block at the end, some slicers put
    it in the header). [] when the file has none."""
    try:
        st = os.stat(gcode_path)
        key = (gcode_path, st.st_mtime, st.st_size)
        if key in _SUBS_CACHE:
            return _SUBS_CACHE[key]
        with open(gcode_path, "rb") as fh:
            chunks = [fh.read(head)]
            if st.st_size > head:
                fh.seek(max(head, st.st_size - tail))
                chunks.append(fh.read())
    except OSError:
        return []
    names = []
    for chunk in reversed(chunks):
        m = _SETTINGS_ID_RE.search(chunk)
        if m:
            names = _split_ids(m.group(1).decode("utf-8", "replace").strip())
            break
    _SUBS_CACHE.clear()
    _SUBS_CACHE[key] = names
    return names


def extract_thumbnail(gcode_path, limit=4 << 20):
    """The largest PNG preview the slicer embedded in the file head, as a
    data URL, or ''."""
    try:
        with open(gcode_path, "r", encoding="utf-8",
                  errors="replace") as fh:
            head = fh.read(limit)
    except OSError:
        return ""
    best, area = "", 0
    for m in THUMB_RE.finditer(head):
        size = int(m.group(1)) * int(m.group(2))
        if size <= area or size > 1024 * 1024:
            continue
        b64 = "".join(line.lstrip(";").strip()
                      for line in m.group(3).splitlines())
        if not b64.startswith("iVBOR"):          # PNG only
            continue
        best, area = b64, size
    return "data:image/png;base64," + best if best else ""


class ProcessedRefused(PrinterError):
    """The file was already processed by multiACE and cannot be turned back
    into the slicer export: it is sent as it is, like before."""


def already_processed(path):
    try:
        with open(path, "rb") as fh:
            return PROCESSED_MARKER in fh.read(1 << 20)
    except OSError:
        return False


# --- window ----------------------------------------------------------------

POP_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8"><style>
:root{color-scheme:dark}
html,body{margin:0;padding:0;height:100%;background:#000 !important;color:#8a9497;font:12px system-ui,sans-serif;overflow:hidden}
#tabs{position:absolute;top:0;left:0;right:0;height:34px;display:flex;gap:6px;align-items:center;padding:0 8px;background:#0b0d0e;border-bottom:1px solid #22282b}
#tabs button{padding:4px 12px;border:1px solid #2c3437;background:#0b0d0e;color:#e4e8e9;font:inherit;cursor:pointer}
#tabs button.on{border-color:#15bdc6;color:#15bdc6}
#tabs[hidden]{display:none}
#tabs .sp{flex:1}
#lt{display:flex;align-items:center;gap:6px;color:#e4e8e9;cursor:pointer}
#lt[hidden]{display:none}
#lt input{display:none}
#lt i{width:30px;height:18px;border-radius:9px;background:#2c3437;position:relative}
#lt i::after{content:"";position:absolute;top:2px;left:2px;width:14px;height:14px;border-radius:50%;background:#e4e8e9;transition:left .15s}
#lt input:checked + i{background:#15bdc6}
#lt input:checked + i::after{left:14px;background:#001619}
#box{position:absolute;inset:34px 0 0 0;background:#000}
#tabs[hidden] + #box{top:0}
#img,#fr{position:absolute;inset:0;width:100%;height:100%;border:0;display:block}
#img{object-fit:contain;user-select:none;touch-action:none;background:#000}
#img.touch{cursor:pointer}
#img[hidden],#fr[hidden]{display:none}
#msg{position:absolute;left:0;right:0;bottom:8px;text-align:center;pointer-events:none}
</style></head><body>
<div id="tabs" hidden><span id="tb"></span><span class="sp"></span><label id="lt" hidden><input type="checkbox" id="ltin"><i></i><span id="lttx"></span></label></div><div id="box"><img id="img" alt="" draggable="false" hidden><iframe id="fr" hidden></iframe><div id="msg"></div></div>
<script>
const $ = id => document.getElementById(id), DE = (navigator.language || "").toLowerCase().startsWith("de");
let kind = "", cam = "", down = false, srcs = [], light = null;
function tabs(){ $("tabs").hidden = srcs.length < 2 && !(kind === "cam" && light != null);
  $("lt").hidden = !(kind === "cam" && light != null); $("ltin").checked = light > 0; $("lttx").textContent = DE ? "Licht" : "Light";
  $("tb").innerHTML = srcs.map((x, i) => '<button type="button" data-i="' + i + '"' + (x.kind === kind && (x.cam || "") === cam ? ' class="on"' : "") + ">" + String(x.label || x.kind).replace(/[&<>"]/g, c => "&#" + c.charCodeAt(0) + ";") + "</button>").join("");
  document.querySelectorAll("#tabs button").forEach(b => b.onclick = () => { const x = srcs[+b.dataset.i]; if (x) window.orca.postMessage({action:"source", kind: x.kind, cam: x.cam || ""}); }); }
let sz = 0;
window.addEventListener("resize", () => { clearTimeout(sz); sz = setTimeout(() => window.orca.postMessage({action:"size", w: window.innerWidth, h: window.innerHeight}), 400); });
window.orca.onMessage(m => {
  if (!m || typeof m !== "object") return;
  if (m.type === "setup") {
    kind = m.kind; cam = m.cam || ""; if (m.sources) srcs = m.sources; if ("light" in m) light = m.light; tabs();
    $("img").removeAttribute("src"); $("fr").src = "about:blank";
    const panel = kind === "panel";
    $("fr").hidden = !panel; $("img").hidden = panel; $("img").className = kind === "screen" ? "touch" : "";
    $("msg").textContent = panel ? "" : (DE ? "Warte auf Bild ..." : "Waiting for a picture ...");
    if (panel) { const dark = !(window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches);
      $("fr").src = m.panel + (m.panel.includes("?") ? "&" : "?") + "theme=" + (dark ? "dark" : "light"); }
  } else if (m.type === "light") {
    $("ltin").disabled = false;
    if (m.error) { $("ltin").checked = light > 0; $("msg").textContent = m.error; return; }
    light = m.value; $("ltin").checked = light > 0;
  } else if (m.type === "frame" && m.kind === kind && (m.cam || "") === cam) {
    if (m.error) { $("msg").textContent = (DE ? "Kein Bild: " : "No picture: ") + m.error; return; }
    $("img").src = m.data; $("msg").textContent = "";
  }
});
function point(a, ev){
  if (kind !== "screen") return;
  const im = $("img"), r = im.getBoundingClientRect();
  if (!im.naturalWidth || !r.width) return;
  ev.preventDefault();
  const k = Math.min(r.width / im.naturalWidth, r.height / im.naturalHeight);
  const x = (ev.clientX - r.left - (r.width - im.naturalWidth * k) / 2) / k;
  const y = (ev.clientY - r.top - (r.height - im.naturalHeight * k) / 2) / k;
  if (x < 0 || y < 0 || x > im.naturalWidth || y > im.naturalHeight) return;
  window.orca.postMessage({action:"touch", a, x: Math.round(x), y: Math.round(y)});
}
$("img").addEventListener("pointerdown", e => { down = true; try { $("img").setPointerCapture(e.pointerId); } catch (x) {} point("down", e); });
$("img").addEventListener("pointermove", e => { if (down) point("move", e); });
["pointerup", "pointercancel"].forEach(n => $("img").addEventListener(n, e => { if (down) { down = false; point("up", e); } }));
$("ltin").onchange = () => { $("ltin").disabled = true; window.orca.postMessage({action:"light", on: $("ltin").checked}); };
window.orca.postMessage({action:"ready"});
</script></body></html>
"""

POP_SIZE = (896, 538)             # 16:9 picture (896x504) + the source tabs,
                                  # when the display's size is not known
POP_TABS_H = 34
POP_TITLE_H = 30                  # the window's title bar eats this much height
_pop_size = {}


def image_size(data):
    """(width, height) of a PNG or JPEG, None when it cannot be read."""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return (int.from_bytes(data[16:20], "big"),
                    int.from_bytes(data[20:24], "big"))
        if data[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                mark = data[i + 1]
                if mark in (0xC0, 0xC1, 0xC2):
                    return (int.from_bytes(data[i + 7:i + 9], "big"),
                            int.from_bytes(data[i + 5:i + 7], "big"))
                i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    except Exception:
        pass
    return None


def pop_start_size(printer):
    """Start size of the extra window: the size it was left at, else the
    touchscreen picture scaled to a usable size, else 16:9."""
    if _pop_size.get("wh"):
        return _pop_size["wh"]
    wh = _pop_size.get("screen")
    if wh is None:
        try:
            data = printer.screen_frame()[0]
            wh = image_size(data) if data else None
        except Exception:
            wh = None
        _pop_size["screen"] = wh or ()
    if not wh:
        return POP_SIZE
    w, h = wh
    if w < 100 or h < 100:
        return POP_SIZE
    k = min(900.0 / w, 600.0 / h)
    # the height given includes the title bar: narrow the window by as
    # much, so the picture fills it edge to edge
    return (int(round((h * k - POP_TITLE_H) * w / h)),
            int(round(h * k)) + POP_TABS_H)


class PopOut:
    """One extra, non-modal window beside the send window that shows the
    touchscreen, a camera or the compact multiACE view. Its clicks go into
    the send window's queue; frames come from a feed of its own."""

    def __init__(self, ui, printer, inbox):
        self.ui, self.printer, self.inbox = ui, printer, inbox
        self.win = None
        self.want = None
        self.feed = LiveFeed(printer, self._post)

    @staticmethod
    def possible(ui):
        return getattr(ui, "WINDOW_MODELESS", None) is not None

    def _post(self, m):
        w = self.win
        if w is not None:
            w.post(m)

    KINDS = ("screen", "cam", "panel")

    def open(self, kind, cam, title, panel_url, sources=None, light=None):
        if kind not in self.KINDS or not self.possible(self.ui):
            return False
        if self.win is not None and self.want is not None:
            self.switch(kind, cam)        # already open: show the new source
            return True
        self.close()
        self.want = {"type": "setup", "kind": kind, "cam": cam or "",
                     "panel": panel_url or "", "light": light,
                     "sources": [{"kind": str(x.get("kind") or ""),
                                  "cam": str(x.get("cam") or ""),
                                  "label": str(x.get("label") or "")}
                                 for x in (sources or [])
                                 if isinstance(x, dict)]}
        width, height = pop_start_size(self.printer)
        box = {}

        def on_message(msg):
            if not isinstance(msg, dict) or box.get("win") is not self.win:
                return
            self.inbox.put(dict(msg, src="pop"))

        def on_close():
            if box.get("win") is self.win:
                self.inbox.put({"action": "closed", "src": "pop"})

        box["win"] = self.win = self.ui.create_window(
            html=POP_HTML, title=title, width=width, height=height,
            on_message=on_message, on_close=on_close,
            style=self.ui.WINDOW_MODELESS)
        return True

    def ready(self):
        """The page is up: hand it what to show and start its frames."""
        if self.win is None or self.want is None:
            return
        self.win.post(self.want)
        self.feed.show(self.want["kind"], self.want["cam"])

    def switch(self, kind, cam):
        """The window's own source choice."""
        if self.win is None or self.want is None or kind not in self.KINDS:
            return
        self.want = dict(self.want, kind=kind, cam=cam or "")
        self.ready()

    @staticmethod
    def remember(w, h):
        try:
            w, h = int(w), int(h)
        except (TypeError, ValueError):
            return
        if 240 <= w <= 4000 and 180 <= h <= 3000:
            _pop_size["wh"] = (w, h)

    def closed(self):
        self.feed.close()
        self.feed = LiveFeed(self.printer, self._post)
        self.win, self.want = None, None

    def close(self):
        w = self.win
        self.closed()
        if w is not None:
            try:
                w.close()
            except Exception:
                pass


WINDOW_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8">
<style>
:root{--bg:#0b0d0e;--card:#0f1213;--fg:#e4e8e9;--mut:#8a9497;--line:#22282b;--line2:#1b2023;--ctl:#2c3437;--acc:#15bdc6;--accfg:#001619;--err:#ff6b6b;--warn:#ffbb66;--sel:#12181a;--core:#131719;--edge:#1e2427;--fa:#56626a;--fb:#2a3236;--label:#6f797c}
@media (prefers-color-scheme: light){:root{--bg:#eef1f2;--card:#fff;--fg:#161b1d;--mut:#5d676a;--line:#d2d9db;--line2:#e1e6e8;--ctl:#c2cacd;--acc:#08767d;--accfg:#fff;--err:#c62828;--warn:#b9770e;--sel:#e6f3f4;--core:#e9edee;--edge:#d2d9db;--fa:#aeb8bc;--fb:#8a9599;--label:#626c6f}}
*{box-sizing:border-box}
html,body{height:100%}
html,body{background:var(--bg) !important;color:var(--fg) !important}
body{margin:0;font:13px/1.35 "Segoe UI",system-ui,sans-serif;display:flex;flex-direction:column}
header,main,footer{background:var(--bg)}
header{display:flex;align-items:center;gap:14px;padding:12px 18px;border-bottom:1px solid var(--line)}
.logo{font-size:20px;font-weight:600;flex:none}
.logo span{color:var(--acc)}
#tgt{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:4px 8px;font:inherit;font-size:13px;max-width:240px}
#tgt[hidden]{display:none}
#file{color:var(--mut);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.sum{display:flex;gap:18px;margin-left:auto;color:var(--mut);font-size:12px;flex:none}
.sum b{color:var(--fg);font-weight:600;font-size:14px;display:block}
main{flex:1;overflow:auto;padding:12px 18px}
.sec{font-size:11px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;color:var(--mut);margin:0 0 8px}
.sec.gap{margin-top:14px}
.cols{display:grid;gap:8px;grid-template-columns:repeat(auto-fill,minmax(168px,1fr))}
.col{display:flex;align-items:center;gap:8px;padding:5px 12px 5px 5px;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;border:1px solid var(--line);border-radius:18px;background:var(--card);cursor:pointer;color:var(--fg);font:inherit;font-weight:400}
.plans{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 12px}
.pl{display:flex;align-items:baseline;gap:6px;padding:6px 12px;border:1px solid var(--line);border-radius:8px;background:var(--card);cursor:pointer;color:var(--fg);font:inherit;font-weight:600}
.pl small{color:var(--mut);font-weight:400}
.pl.off{opacity:.45;cursor:default;font-weight:400}
.pl.rf{margin-left:auto;color:var(--acc);border-color:var(--acc)}
.pl.on{border-color:var(--acc);box-shadow:0 0 0 1px var(--acc);color:var(--acc)}
.col.sel{border-color:var(--acc);box-shadow:0 0 0 1px var(--acc)}
.col.todo{border-style:dashed;border-color:var(--warn)}
.col small{color:var(--mut);margin-left:auto}
.ct{display:flex;flex-direction:column;align-items:flex-start;text-align:left;min-width:0;line-height:1.2}
.ct>span,.ct>i{overflow:hidden;text-overflow:ellipsis}
.ct>i{font-style:normal;font-size:11px;color:var(--mut)}
.dot{width:22px;height:22px;border-radius:50%;border:1px solid var(--ctl);display:inline-flex;align-items:center;justify-content:center;font-size:11px;font-weight:700;flex:none}
.top{display:flex;gap:14px;align-items:flex-start}
.tl{flex:1;min-width:0}
.tb{flex:none;width:150px;height:150px;position:relative}
#thumb{width:150px;height:150px;display:block;background:var(--card);border:1px solid var(--line);cursor:zoom-in}
.tb.big #thumb{position:fixed;left:50%;top:50%;transform:translate(-50%,-50%);width:min(82vw,82vh);height:min(82vw,82vh);z-index:50;cursor:zoom-out;box-shadow:0 0 0 100vmax rgba(0,0,0,.72)}
#tnote{position:absolute;top:4px;right:4px;width:18px;height:18px;border-radius:50%;background:var(--warn);color:#000;font-size:12px;font-weight:700;line-height:18px;text-align:center;cursor:pointer}
body.recalc #plans,body.recalc #cols,body.recalc #mmus{opacity:.5;pointer-events:none;transition:opacity .15s}
.prog.spin i{width:30% !important;animation:pspin 1.1s ease-in-out infinite}
@keyframes pspin{0%{margin-left:-30%}100%{margin-left:100%}}
.mmus{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.mmu{border:1px solid var(--line);background:var(--card)}
.mh{display:flex;align-items:center;gap:8px;padding:7px 10px;border-bottom:1px solid var(--line);font-weight:600}
.mh i{width:8px;height:8px;background:var(--acc);display:block}
.slots{display:grid;grid-template-columns:repeat(4,1fr)}
.slot{position:relative;border:0;border-radius:0;border-right:1px solid var(--line);padding:0 0 6px;background:var(--card);color:var(--fg);font:inherit;text-align:left;cursor:pointer;min-width:0}
.ejl{position:absolute;right:6px;bottom:4px;font-size:15px;line-height:18px;width:18px;text-align:center;color:var(--mut)}
.ejl::after{content:"";position:absolute;left:1px;right:1px;top:50%;border-top:2px solid #c62828;transform:rotate(-40deg)}
.slot:last-child{border-right:0}
.slot.dim{opacity:.32;cursor:default}
.slot.none{cursor:default}
.slot.on{box-shadow:inset 0 -2px 0 var(--acc)}
.slot:not(.dim):not(.none):hover{outline:1px solid var(--acc);outline-offset:-1px}
.img{position:relative;height:74px;display:flex;align-items:center;justify-content:center;border-bottom:1px solid var(--line2)}
.n{position:absolute;top:5px;left:7px;font-size:11px;color:var(--label)}
.pct{position:absolute;top:5px;right:7px;font-size:11px;color:var(--mut)}
.spool{display:flex;align-items:stretch;height:56px;margin-top:8px}
.spool>i{display:block;width:3px;border-radius:2px;background:linear-gradient(180deg,var(--fa),var(--fb))}
.core{display:flex;flex-direction:column;justify-content:center;width:20px;margin:5px 2px;background:var(--core);border-radius:3px;overflow:hidden;box-shadow:inset 0 0 0 1px var(--edge)}
.fill{display:block;width:100%;border-radius:2px;background-color:var(--c);box-shadow:0 0 12px -2px var(--c);background-image:repeating-linear-gradient(90deg,rgba(0,0,0,.30) 0 1px,transparent 1px 3px),linear-gradient(90deg,rgba(0,0,0,.22),rgba(255,255,255,.14) 45%,rgba(0,0,0,.18))}
.tags{position:absolute;left:6px;bottom:4px;display:flex;gap:3px}
.tags .dot{width:20px;height:20px;box-shadow:0 0 0 2px var(--card)}
.mv{position:absolute;right:6px;top:22px;color:var(--acc);font-size:17px;font-weight:700}
.pl small.m{color:var(--warn)}
.scope{display:inline-flex;margin-right:8px}
.sc{padding:6px 12px;border:1px solid var(--line);background:var(--card);color:var(--mut);font:inherit;cursor:pointer}
.sc+.sc{border-left:0}
.plans .prow{flex-basis:100%;display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.plans label.kl{border:0;background:none;padding:0 6px;font-weight:400}
.sc.on{color:var(--fg);background:var(--sel);border-color:var(--acc)}
.tags .cp{color:var(--acc);font-weight:700;font-size:12px;margin-left:2px}
.sw{color:var(--warn);font-size:13px;font-weight:400}
.wn{position:absolute;right:6px;top:22px;color:var(--warn);font-size:15px}
.mat{padding:5px 8px 0;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.w{padding:0 8px;color:var(--mut);font-size:12px;display:flex;justify-content:space-between;gap:4px}
.w .hd{color:var(--label);white-space:nowrap}
.need{padding:1px 8px 0;font-size:11px;color:var(--mut);min-height:16px}
.need.bad{color:var(--warn)}
.opts{display:grid;grid-template-columns:repeat(4,1fr);gap:6px}
label.opt{display:flex;align-items:center;gap:8px;background:var(--card);border:1px solid var(--line);padding:6px 8px;cursor:pointer;user-select:none;min-width:0}
label.opt input{position:absolute;opacity:0;pointer-events:none}
label.opt span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
label.opt b.hl{margin-left:auto;flex:none;min-width:20px;padding:0 5px;border:1px solid var(--line);border-radius:9px;font-size:11px;line-height:16px;text-align:center;color:var(--fg);cursor:pointer}
.tg{width:30px;height:18px;border-radius:9px;background:var(--ctl);position:relative;flex:none;transition:background .15s}
.tg::after{content:"";position:absolute;top:2px;left:2px;width:14px;height:14px;border-radius:50%;background:var(--fg);transition:left .15s}
label.opt input:checked + .tg{background:var(--acc)}
label.opt input:checked + .tg::after{left:14px;background:var(--accfg)}
label.opt input:focus-visible + .tg{outline:2px solid var(--acc);outline-offset:2px}
#live{position:fixed;inset:0;z-index:60;background:rgba(0,0,0,.78);display:flex;align-items:center;justify-content:center}
#live[hidden]{display:none}
.lv{width:min(94vw,860px);background:var(--bg);border:1px solid var(--line)}
.lh{display:flex;align-items:center;gap:8px;padding:8px 10px;border-bottom:1px solid var(--line)}
.lh .b{padding:5px 12px}
.lh .b.on{border-color:var(--acc);color:var(--acc)}
.lh .sp{flex:1}
.lb{position:relative;height:min(74vh,540px);display:flex;align-items:center;justify-content:center;background:#000}
#limg{width:100%;height:100%;object-fit:contain;display:block;user-select:none;touch-action:none}
#limg.touch{cursor:pointer}
#lfr{border:0;width:100%;height:100%;background:#000}
#lfr[hidden],#limg[hidden],#llight[hidden]{display:none}
#llight{padding:4px 8px}
#lmsg{position:absolute;left:0;right:0;bottom:8px;text-align:center;color:var(--mut);font-size:12px;pointer-events:none}
footer{border-top:1px solid var(--line);padding:10px 18px 12px}
#msg{min-height:19px;font-size:12.5px;color:var(--mut);white-space:pre-wrap;margin-bottom:6px}
#msg.err{color:var(--err)}
#msg.warn{color:var(--warn)}
.prog{height:3px;background:var(--line);overflow:hidden;margin-bottom:8px;visibility:hidden}
.prog i{display:block;height:100%;width:0;background:var(--acc);transition:width .3s}
.bar{display:flex;gap:8px;align-items:center}
.bar .sp{flex:1}
button.b{padding:8px 14px;border:1px solid var(--ctl);border-radius:0;background:var(--bg);color:var(--fg);font:inherit;cursor:pointer}
button.b:hover:not(:disabled){border-color:var(--acc)}
button.b.go{background:var(--acc);border-color:var(--acc);color:var(--accfg);font-weight:600}
button.b:disabled{opacity:.45;cursor:default}
.enc-h{cursor:pointer;user-select:none;display:flex;gap:8px;align-items:baseline}
.enc-h .car{display:inline-block;width:10px;transition:transform .15s}
.enc-h.open .car{transform:rotate(90deg)}
.enc-h .encs{color:var(--fg);text-transform:none;letter-spacing:0;font-weight:400}
.seg{display:flex;margin-bottom:8px}
.seg button{flex:1;padding:6px 8px;border:1px solid var(--line);margin-left:-1px;background:var(--card);color:var(--fg);font:inherit;cursor:pointer}
.seg button:first-child{margin-left:0}
.seg button.on{background:var(--acc);border-color:var(--acc);color:var(--accfg);font-weight:600}
.seg button:disabled{opacity:.45;cursor:default}
label.sl{display:grid;grid-template-columns:150px 1fr 48px;gap:8px;align-items:center;margin:4px 0}
label.sl b{text-align:right;font-weight:400}
label.sl input{width:100%}
</style></head><body>
<header><div class="logo">m<span>U</span>lt<span>1</span>ACE<span>+</span></div><select id="tgt" hidden></select><div id="file"></div><div class="sum" id="sum"></div></header>
<main>
 <div class="plans" id="plans" hidden></div>
 <div class="top"><div class="tl">
 <div class="sec" id="h0"></div>
 <div class="cols" id="cols"></div>
 </div><div class="tb"><canvas id="thumb" width="300" height="300" hidden></canvas><div id="tnote" hidden></div></div></div>
 <div class="sec gap" id="h1"></div>
 <div class="mmus" id="mmus"></div>
 <div id="optbox" hidden>
  <div class="sec gap" id="h2"></div><div class="opts" id="prefs"></div>
  <div class="sec gap" id="h3"></div><div class="opts" id="sets"></div>
  <div id="encbox" hidden>
   <div class="sec gap enc-h" id="ench"><span class="car" id="encc">&#9656;</span><span id="enct"></span><span class="encs" id="encs"></span></div>
   <div id="encbody" hidden>
    <div class="seg" id="encm"><button type="button" data-m="auto"></button><button type="button" data-m="custom"></button><button type="button" data-m="off"></button></div>
    <div id="encsl" hidden>
     <label class="sl"><span id="encxt"></span><input type="range" id="encx" min="0" max="100" step="10"><b id="encxv"></b></label>
     <label class="sl"><span id="encit"></span><input type="range" id="enci" min="0" max="100" step="10"><b id="enciv"></b></label>
    </div>
   </div>
  </div>
 </div>
</main>
<footer>
 <div id="msg"></div><div class="prog" id="prog"><i></i></div>
 <div class="bar">
  <button class="b" id="pre"></button><button class="b" id="look" hidden></button><span class="sp"></span>
  <button class="b" id="cancel"></button><button class="b" id="queue"></button><button class="b go" id="go"></button>
 </div>
</footer>
<div id="live" hidden><div class="lv">
 <div class="lh"><span id="ltabs"></span><span class="sp"></span><label class="opt" id="llight" hidden><input type="checkbox" id="llin"><i class="tg"></i><span id="lltx"></span></label><button class="b" id="lx">&times;</button></div>
 <div class="lb"><img id="limg" alt="" draggable="false"><iframe id="lfr" hidden></iframe><div id="lmsg"></div></div>
</div></div>
<script>
const DE = (navigator.language || "").toLowerCase().startsWith("de");
const T = DE ? {
  pl_loaded:"Wie geladen", pl_optimize:"Optimize", pl_layer:"Layer", pl_color:"Color",
  h0:"Slicer-Farben  ·  Farbe wählen, dann Spule anklicken", h1:"Geladene Spulen",
  h2:"Für diesen Druck", h3:"Druckereinstellungen (bleiben gespeichert)",
  go:"Übernehmen und senden", cancel:"Abbrechen", pre:"Im Preflight öffnen", queue:"In die Warteschlange",
  load:"Datei wird gelesen ...", work:"Datei wird vorbereitet", stop:"Wird abgebrochen ...",
  inbox:"Datei wird an den Preflight übergeben ...", head:"Kopf", feeder:"Feeder", empty:"leer", unset:"nicht gesetzt", sethere:"Spule für Farbe {n} hier einlegen oder Material setzen",
  llight:"Licht", look:"Drucker ansehen", lscreen:"Display", lcam:"Kamera", lpanel:"multiACE mini", lwait:"Warte auf Bild ...", lerr:"Kein Bild",
  mv:"umlegen", mvhere:"Farbe {n} hierher umlegen", ld:"einlegen", ldhere:"Spule für Farbe {n} hier einlegen", copy:"zweite Spule",
  sc_reorder:"Nur umsortieren", sc_all:"Alle Slots nutzen", printon:"Drucken auf", offline:"offline", recalc:"Pläne werden neu berechnet ...", notpossible:"nicht möglich", off_layer:"Keine Aufteilung, bei der jeder Kopf pro Schicht nur eine Farbe druckt.", off_loaded:"Passt nicht auf die geladenen Spulen. Mit \u201eAlle Slots nutzen\u201c schlägt der Plan vor, welche Spule wohin gehört.", off_many:"Zu viele Farben für die Köpfe und Slots.", keeplock:"Gesperrte Spulen nicht bewegen", keeplock_tip:"Spulen mit Eject-Sperre bleiben, wo sie sind: kein Plan legt sie um oder etwas anderes in ihren Slot.", subwarn:"Untertyp passt nicht: Slicer {a}, Spule {b}", rf:"Neu berechnen", rftip:"Die Spulen haben sich geändert. Der gewählte Plan bleibt stehen, bis du neu berechnest.",
  ldask:"Dieser Plan braucht noch {n} Spule(n) an anderer Stelle, siehe ⇄. Erst einlegen, das Fenster sieht es von selbst. Nochmal klicken sendet trotzdem, der Drucker lehnt dann ab, solange Spulen fehlen.",
  mvask:"Dieser Plan braucht noch {n} umgelegte Spule(n), siehe ⇄. Erst umlegen und neu senden. Nochmal klicken druckt mit den Spulen, wie sie jetzt liegen.",
  needs:"braucht", has:"Spule hat noch", todo:"Noch nicht zugeordnet: Farbe", nofit:"keine passende Spule geladen",
  colors:"Farben", swaps:"Wechsel", bg:"BG-Swaps", time:"mit Wechseln", fil:"Filament",
  bed_mesh:"Bed-Mesh", camera:"Timelapse", flow_cal:"Flow-Kalibrierung",
  ejall:"Am Ende alle auswerfen", unl:"Am Ende entladen", ejlock:"Eject-Sperre: wird nicht ausgeworfen",
  airprint:"Air-Print", quad:"Quad Replenish", replenish:"Stock-Replenish",
  noodle:"Spaghetti-Erkennung", clean_bed:"Fremdkörper auf dem Bett", led_off:"Licht aus am Ende",
  sens_high:"Empfindlichkeit hoch (klicken für niedrig)", sens_low:"Empfindlichkeit niedrig (klicken für hoch)",
  twin:"Filament {n}: gleiche Farbe, im Bild nicht zu trennen",
  enc:"Gehäuselüfter", enc_auto:"Auto", enc_custom:"Eigene", enc_off:"Aus", enc_x:"Abluft", enc_i:"Umluft",
  enc_tip:"Auto: der Modus aus dem Slicer-Profil. Aus: beide Gehäuselüfter bleiben aus. Eigene: beide Lüfter laufen den ganzen Druck mit der eingestellten Drehzahl. Braucht ein angeschlossenes Gehäuse; am Druckende gehen die Lüfter aus."
} : {
  pl_loaded:"As loaded", pl_optimize:"Optimize", pl_layer:"Layer", pl_color:"Color",
  h0:"Slicer colours  ·  pick a colour, then click a spool", h1:"Loaded spools",
  h2:"For this print", h3:"Printer settings (stay saved)",
  go:"Apply and send", cancel:"Cancel", pre:"Open in preflight", queue:"Add to queue",
  load:"Reading the file ...", work:"Preparing the file", stop:"Cancelling ...",
  inbox:"Handing the file to the preflight ...", head:"Head", feeder:"Feeder", empty:"empty", unset:"not set", sethere:"load a spool for colour {n} here or set its material",
  llight:"Light", look:"Look at the printer", lscreen:"Display", lcam:"Camera", lpanel:"multiACE mini", lwait:"Waiting for a picture ...", lerr:"No picture",
  mv:"to move", mvhere:"move colour {n} here", ld:"to load", ldhere:"load a spool for colour {n} here", copy:"second spool",
  sc_reorder:"Only reorder", sc_all:"Use all slots", printon:"Print on", offline:"offline", recalc:"Recalculating the plans ...", notpossible:"not possible", off_layer:"No split where each head prints only one colour per layer.", off_loaded:"Does not fit the loaded spools. 'Use all slots' proposes where each spool goes.", off_many:"Too many colours for the heads and slots.", keeplock:"Don't move locked spools", keeplock_tip:"Spools with an eject lock stay where they are: no plan moves them or puts anything else into their slot.", subwarn:"Sub-type differs: slicer {a}, spool {b}", rf:"Recalculate", rftip:"The spools changed. The chosen plan stays as it is until you recalculate.",
  ldask:"This plan still needs {n} spool(s) elsewhere, see ⇄. Load them first, the window picks it up. Click once more to send anyway; the printer refuses while spools are missing.",
  mvask:"This plan still needs {n} spool(s) moved, see ⇄. Move them and send again. Click once more to print with the spools as they lie now.",
  needs:"needs", has:"spool has", todo:"Not assigned yet: colour", nofit:"no matching spool loaded",
  colors:"colours", swaps:"swaps", bg:"BG swaps", time:"with swaps", fil:"filament",
  bed_mesh:"Bed mesh", camera:"Timelapse", flow_cal:"Flow calibration",
  ejall:"Eject all when done", unl:"Unload when done", ejlock:"Eject lock: not ejected",
  airprint:"Air print", quad:"Quad Replenish", replenish:"Stock replenish",
  noodle:"Spaghetti detection", clean_bed:"Objects on the bed", led_off:"Light off when done",
  sens_high:"Sensitivity high (click for low)", sens_low:"Sensitivity low (click for high)",
  twin:"Filament {n}: same colour, the image cannot tell them apart",
  enc:"Enclosure fans", enc_auto:"Auto", enc_custom:"Custom", enc_off:"Off", enc_x:"Exhaust fan speed", enc_i:"Recirculation fan speed",
  enc_tip:"Auto: the mode from the slicer profile. Off: both enclosure fans stay off. Custom: both fans run at the set speed for the whole print. Needs an attached enclosure; the fans turn off when the print ends."
};
const PREFS = ["bed_mesh", "camera", "flow_cal"];
const SETS = ["airprint", "quad", "replenish", "noodle", "clean_bed", "led_off"];
const SENS = ["noodle_sens", "clean_bed_sens"];
let sens = {};                // detection sensitivity per switch, "high"/"low"
const KEY = "multiace.orca.prefs";
const $ = id => document.getElementById(id);
["h0","h1","h2","h3"].forEach(k => $(k).textContent = T[k]);
$("go").textContent = T.go; $("cancel").textContent = T.cancel; $("pre").textContent = T.pre; $("queue").textContent = T.queue;
let view = null, busy = false, choice = {}, sel = null, by = {};
function profShort(p){   // without the project name Orca appends and the printer suffix
  return String(p || "").replace(/\s*\([^)]*\.3mf\)/gi, "").split("@")[0].trim(); }
function esc(s){return String(s == null ? "" : s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));}
function hex(c){ c = String(c || ""); return c ? (c[0] === "#" ? c : "#" + c) : "#444"; }
function ink(c){ const h = hex(c).slice(1); if (h.length < 6) return "#fff";
  const l = (parseInt(h.slice(0,2),16)*299 + parseInt(h.slice(2,4),16)*587 + parseInt(h.slice(4,6),16)*114) / 1000;
  return l > 150 ? "#000" : "#fff"; }
// keep eject-locked spools where they are: a printer setting (send-prefs),
// shown when there are locked slots and plans to move spools
function keepLocked(){ const sp = view.send_prefs; return !sp || sp.keep_locked !== false; }
function klShow(){ return !!view.send_prefs && !!view.can_queue && (view.eject_lock || []).length > 0 && (view.plans || []).length > 1; }
function offWhy(r){ const k = String(r || "").toLowerCase();       // the printer's reason, in the window's language
  if (k.includes("layer")) return T.off_layer;
  if (k.includes("loaded spools") || k.includes("do not fit")) return T.off_loaded;
  if (k.includes("too many colours")) return T.off_many;
  return r || T.notpossible; }
function subOff(r){ const x = by[choice[r.t]];        // a known sub-type on both sides that differs
  return !!x && !!r.subkey && !!x.subkey && r.subkey !== x.subkey; }
function dot(r){ return '<span class="dot" style="background:' + esc(hex(r.hex)) + ";color:" + ink(r.hex) + '">' + (r.t + 1) + "</span>"; }
function say(text, cls){ const m = $("msg"); m.textContent = text || ""; m.className = cls || ""; }
let recalcing = false;      // a recalculation is on its way: say so, dim the plans
function recalc(on){
  if (on === recalcing) return; recalcing = on;
  document.body.classList.toggle("recalc", on);
  if (on) { say(T.recalc); prog(0); $("prog").classList.add("spin"); }
  else { if ($("msg").textContent === T.recalc) say(""); $("prog").classList.remove("spin"); if (!busy) prog(null); }
}
function prog(p){ const b = $("prog"); b.style.visibility = p == null ? "hidden" : "visible"; b.firstChild.style.width = (p || 0) + "%"; }
function g(v){ return (Math.round(v * 10) / 10) + " g"; }
function dur(s){ s = Math.round(s / 60); const h = Math.floor(s / 60), m = s % 60; return (h ? h + " h " : "") + m + " min"; }
function row(t){ return view.rows.find(r => r.t === t); }
let custom = null, asked = "", pending = null;   // pending: newer printer data held back while a plan is chosen
function ckey(){ return view.rows.map(r => choice[r.t] || "").join("|"); }
function fits(p){ return !p.off && view.rows.every(r => (choice[r.t] || "") === (p.choice[r.t] || "")); }
let scope = (() => { try { return localStorage.getItem("multiace.orca.scope") === "all" ? "all" : "reorder"; } catch (e) { return "reorder"; } })();
function hasAll(){ return (view.plans || []).some(p => p.scope === "all"); }
function shown(){ return (view.plans || []).filter(p => p.key === "loaded" || p.scope === (hasAll() ? scope : "reorder")); }
function cur(){ return shown().find(fits) || (custom && fits(custom) ? custom : null); }
function count(){            // numbers of a hand-made choice: ask the plugin
  if (!view.can_calc || cur() || !view.rows.every(r => choice[r.t])) return;
  const k = ckey(); if (k === asked) return; asked = k;
  const c = {}; view.rows.forEach(r => c[String(r.t)] = choice[r.t]);
  window.orca.postMessage({action:"calc", key:k, choice:c});
}
function need(r){ const p = cur(); return p && p.need && p.need[r.t] != null ? p.need[r.t] : r.need_g; }
function needOn(id){ let n = 0, any = false;
  view.rows.forEach(r => { const v = need(r); if (choice[r.t] === id && v != null) { n += v; any = true; } });
  return any ? n : null; }
function rgb(c){ let h = String(c || "").trim().replace(/^#/, ""); if (h.length === 3 || h.length === 4) h = h.slice(0, 3).split("").map(x => x + x).join("");
  if (h.length < 6) return null; const v = [0, 2, 4].map(i => parseInt(h.slice(i, i + 2), 16)); return v.some(isNaN) ? null : v; }
function near(a, b){ const x = rgb(a), y = rgb(b); return !!x && !!y && Math.hypot(x[0] - y[0], x[1] - y[1], x[2] - y[2]) <= 60; }
function isDone(e){ const x = by[e.tid], r = row(e.t);      // the slot already holds what the plan wants there
  return !!x && !!r && !x.ghost && String(x.material || "").trim().toLowerCase() === String(r.material || "").trim().toLowerCase() && near(x.color, r.hex)
    && !(r.subkey && x.subkey && r.subkey !== x.subkey); }
function todo(){ const p = cur(); return (p && p.todo || []).filter(e => !isDone(e)); }
function moved(t){ return todo().some(e => e.t === t && e.tid === choice[t]); }
function todoAt(id){ return todo().filter(e => e.tid === id); }
function movedTo(id){ return todoAt(id).map(e => row(e.t)).filter(Boolean); }
function extraAt(id){ const p = cur(); return (p && p.extra || []).filter(e => e.tid === id).map(e => row(e.t)).filter(Boolean); }
function short(id){ const x = by[id], n = needOn(id);
  if (movedTo(id).length) return false;      // another spool goes in here
  return x && n != null && x.weight_g != null && n > x.weight_g; }
function place(x){ return x.kind === "pin" ? T.feeder + " " + T.head + " " + (x.head + 1)
  : "MMU " + (x.ace + 1) + " / Slot " + (x.slot + 1); }
function mvText(id){ const w = todoAt(id).map(e => e.why);
  return place(by[id]) + ": " + (w.includes("set") ? T.sethere : w.includes("load") ? T.ldhere : T.mvhere).replace("{n}", todoAt(id).map(e => e.t + 1).join(", ")); }
function isDefault(){ return view.rows.every(r => (choice[r.t] || "") === (r.default || "")); }
function refresh(){
  const all = view && view.rows.length && view.rows.every(r => choice[r.t]);
  $("go").disabled = busy || !all;
  $("queue").disabled = busy || !all;
  $("pre").disabled = busy || !view;
  document.querySelectorAll("label.opt input").forEach(x => x.disabled = busy);
  if (typeof encDraw === "function") encDraw();
}
function isUnset(a, s){ return a != null && (view.unset_slots || []).includes(a + "_" + s); }
function tile(x, n, a){
  if (x && x.ghost && !todoAt(x.id).length) x = null;     // empty, not planned
  if (!x) return '<div class="slot none"><div class="img"><span class="n">S' + n + '</span></div><div class="mat" style="color:var(--label);font-weight:400">' + esc(isUnset(a, n - 1) ? T.unset : T.empty) + '</div><div class="w">&nbsp;</div><div class="need"></div></div>';
  const r = sel == null ? null : row(sel);
  const fits = !r || r.options.includes(x.id);
  const mine = view.rows.filter(q => choice[q.t] === x.id), more = extraAt(x.id);
  const n1 = needOn(x.id), bad = short(x.id), mv = movedTo(x.id);
  const pct = x.pct == null ? 100 : x.pct;
  return '<button type="button" class="slot' + (fits || x.ghost ? "" : " dim") + (mine.length ? " on" : "") + '" data-id="' + esc(x.id) + '"' + (fits && !busy ? "" : ' aria-disabled="true" data-off="1"') + '>' +
    '<div class="img"><span class="n">' + (x.kind === "pin" ? "T" + (x.head + 1) : "S" + n) + '</span>' +
    (x.pct == null ? "" : '<span class="pct">' + x.pct + " %</span>") +
    '<span class="spool"><i></i><span class="core"><span class="fill" style="--c:' + esc(hex(x.color)) + ";height:" + Math.max(pct, 14) + '%"></span></span><i></i></span>' +
    ((mine.length || more.length) ? '<span class="tags">' + mine.map(dot).join("") + more.map(r => '<span class="cp" title="' + esc(T.copy) + '">+</span>' + dot(r)).join("") + "</span>" : "") +
    (bad ? '<span class="wn">&#9888;</span>' : "") +
    (mv.length ? '<span class="mv" title="' + esc(mvText(x.id)) + '">&#8644;</span>' : "") +
    (view.can_eject && x.kind === "ace" && !x.ghost && (view.eject_lock || []).includes(x.ace + "_" + x.slot) ? '<span class="ejl" title="' + esc(T.ejlock) + '">&#x23CF;&#xFE0E;</span>' : "") + "</div>" +
    (x.ghost ? '<div class="mat" style="color:var(--label);font-weight:400">' + esc(x.unset ? T.unset : T.empty) + "</div>" :
    '<div class="mat" title="' + esc(x.name || "") + '">' + esc(x.material || "?") + ((x.sub || x.name) ? " " + esc(x.sub || x.name) : "") + "</div>") +
    '<div class="w"><span>' + (x.weight_g == null ? "&nbsp;" : Math.round(x.weight_g) + " g") + '</span><span class="hd">' + (x.head == null ? "" : esc(T.head) + " " + (x.head + 1)) + "</span></div>" +
    '<div class="need' + (bad ? " bad" : "") + '">' + (n1 == null ? "" : esc(T.needs) + " " + g(n1)) + "</div></button>";
}
function render(){
  $("file").textContent = view.filename || "";
  const pr = view.printers || [];          // print on another U1 OrcaSlicer knows
  $("tgt").hidden = pr.length < 2; $("tgt").title = T.printon; $("tgt").disabled = busy;
  if (pr.length > 1 && $("tgt").dataset.sig !== JSON.stringify(pr)) {
    $("tgt").dataset.sig = JSON.stringify(pr);
    $("tgt").innerHTML = pr.map(p => '<option value="' + esc(p.base) + '"' + (p.on ? " selected" : "") + ">" + esc(p.name) + (p.offline ? " (" + T.offline + ")" : "") + "</option>").join(""); }
  const prOn = pr.find(p => p.on); if (prOn) $("tgt").value = prOn.base;
  count();
  const p0 = cur(), same = !!p0 || isDefault(), s = p0 || view.summary || {};
  const parts = [[view.rows.length, T.colors]];
  if (same && s.swaps != null) parts.push([s.swaps, T.swaps]);
  if (same && s.bg_ok != null && s.bg_of) parts.push([s.bg_ok + "/" + s.bg_of, T.bg]);
  if (same && s.total_s) parts.push([dur(s.total_s), T.time]);
  const gr = s.grams != null ? s.grams : (view.summary || {}).grams;
  if (gr != null) parts.push([g(gr), T.fil]);
  const pls = shown();
  $("plans").hidden = pls.length < 2 && !hasAll();
  const sw0 = (hasAll() ? '<span class="scope">' + ["reorder", "all"].map(k => '<button type="button" class="sc' + (scope === k ? " on" : "") + '" data-s="' + k + '"' + (busy ? " disabled" : "") + ">" + esc(T["sc_" + k]) + "</button>").join("") + "</span>" : "") +
    (klShow() ? '<label class="opt kl" title="' + esc(T.keeplock_tip) + '"><input type="checkbox" id="kl"' + (keepLocked() ? " checked" : "") + (busy ? " disabled" : "") + '><i class="tg"></i><span>' + esc(T.keeplock) + "</span></label>" : "");
  const sw = sw0 ? '<div class="prow">' + sw0 + "</div>" : "";      // scope + switch on their own row, all plans below
  $("plans").innerHTML = sw + pls.map(p => p.off ? '<button type="button" class="pl off" disabled title="' + esc(offWhy(p.reason)) + '">' + esc(T["pl_" + p.key] || p.key) + ' <small>' + esc(T.notpossible) + "</small></button>" :
    '<button type="button" class="pl' + (p === p0 ? " on" : "") + '" data-p="' + esc(p.id) + '"' + (busy ? " disabled" : "") + ">" +
    esc(T["pl_" + p.key] || p.key) + (p.swaps == null ? "" : " <small>" + p.swaps + " " + esc(T.swaps) + "</small>") +
    ((p.todo || []).length ? ' <small class="m">&#8644; ' + (p === p0 ? todo() : p.todo).length + " " + esc(p.scope === "all" ? T.ld : T.mv) + "</small>" : "") + "</button>").join("") +
    (pending ? '<button type="button" class="pl rf" id="rf" title="' + esc(T.rftip) + '"' + (busy ? " disabled" : "") + ">&#8635; " + esc(T.rf) + "</button>" : "");
  if ($("kl")) $("kl").onchange = () => { $("kl").disabled = true; recalc(true); window.orca.postMessage({action:"keep_locked", on: $("kl").checked}); };
  if ($("rf")) $("rf").onclick = () => { const was = cur(), lv = view.live; view = pending; pending = null; if (live) view.live = lv; resync(was); };
  document.querySelectorAll("button.pl[data-p]").forEach(b => b.onclick = () => {
    const p = pls.find(q => q.id === b.dataset.p); if (!p) return;
    choice = {}; view.rows.forEach(r => { if (p.choice[r.t]) choice[r.t] = p.choice[r.t]; });
    render(); });
  document.querySelectorAll("button.sc").forEach(b => b.onclick = () => {
    if (scope === b.dataset.s) return;
    const was = cur();
    scope = b.dataset.s; try { localStorage.setItem("multiace.orca.scope", scope); } catch (e) {}
    if (was && was.key !== "loaded") {           // the plan of the other scope
      const p = shown().find(q => q.key === was.key && !q.off) || shown().find(q => !q.off);
      choice = {}; view.rows.forEach(r => { if (p.choice[r.t]) choice[r.t] = p.choice[r.t]; });
    }
    render(); });
  $("sum").innerHTML = parts.map(p => "<div><b>" + esc(p[0]) + "</b>" + esc(p[1]) + "</div>").join("");
  $("cols").innerHTML = view.rows.map(r =>
    '<button type="button" class="col' + (sel === r.t ? " sel" : "") + (choice[r.t] ? "" : " todo") + '" data-t="' + r.t + '"' + (busy ? " disabled" : "") + (r.profile ? ' title="' + esc(r.profile) + '"' : "") + ">" + dot(r) +
    '<span class="ct"><span>' + esc(r.material) + " " + esc(r.name || r.hex) + "</span>" +
    (profShort(r.profile) ? "<i>" + esc(profShort(r.profile)) + "</i>" : "") + "</span>" +
    (need(r) == null ? "" : " <small>" + g(need(r)) + "</small>") +
    (subOff(r) ? ' <b class="sw" title="' + esc(T.subwarn.replace("{a}", r.sub || r.subkey).replace("{b}", by[choice[r.t]].sub || by[choice[r.t]].subtype || by[choice[r.t]].subkey)) + '">&#9888;</b>' : "") + "</button>").join("");
  const aces = [...new Set(view.targets.filter(x => x.kind !== "pin").map(x => x.ace)
    .concat((view.unset_slots || []).map(k => +k.split("_")[0])))].sort((a, b) => a - b);
  let html = aces.map(a => { const n = Math.max(4, ...view.targets.filter(x => x.kind !== "pin" && x.ace === a).map(x => x.slot + 1));
    let cells = ""; for (let i = 0; i < n; i++) cells += tile(view.targets.find(x => x.kind !== "pin" && x.ace === a && x.slot === i), i + 1, a);
    return '<div class="mmu"><div class="mh"><i></i>MMU ' + (a + 1) + '</div><div class="slots">' + cells + "</div></div>"; }).join("");
  const pins = view.targets.filter(x => x.kind === "pin").sort((a, b) => a.head - b.head);
  if (pins.length) { let cells = pins.map(x => tile(x, 0)).join(""); for (let i = pins.length; i < 4; i++) cells += '<div class="slot none"></div>';
    html += '<div class="mmu"><div class="mh"><i></i>' + esc(T.feeder) + '</div><div class="slots">' + cells + "</div></div>"; }
  $("mmus").innerHTML = html;
  document.querySelectorAll("button.col").forEach(b => b.onclick = () => { sel = Number(b.dataset.t); render(); });
  document.querySelectorAll("button.slot").forEach(b => b.onclick = e => {
    if (b.dataset.off || sel == null) return;
    choice[sel] = b.dataset.id;
    const next = view.rows.find(r => !choice[r.t]);
    if (next) sel = next.t;
    render(); });
  if (!busy) {
    const open = view.rows.filter(r => !choice[r.t]);
    const bad = Object.keys(by).filter(short);
    const mvs = Object.keys(by).filter(id => movedTo(id).length);
    if (open.length) say(open.map(r => T.todo + " " + (r.t + 1) + (r.options.length ? "" : " (" + T.nofit + ")")).join("\n"), "warn");
    else if (mvs.length || bad.length) say(mvs.map(id => "⇄ " + mvText(id)).concat(bad.map(id => "⚠ " + place(by[id]) + ": " + T.needs + " " + g(needOn(id)) + ", " + T.has + " " + Math.round(by[id].weight_g) + " g")).join("\n"), "warn");
    else say("");
  }
  const tbx = document.querySelector(".tb"), tl = document.querySelector(".tl");
  if (tbx && tl) tbx.style.marginTop = Math.max(0, $("cols").offsetTop - tl.offsetTop) + "px";   // top level with the first slicer colour
  paintThumb();
  refresh();
}
// --- preview: the slicer's own thumbnail, recoloured to the chosen spools
let thumb = null;
function rgb(c){ const h = hex(c).slice(1); return h.length < 6 ? [68,68,68]
  : [parseInt(h.slice(0,2),16), parseInt(h.slice(2,4),16), parseInt(h.slice(4,6),16)]; }
function lift(c){ return c.map(v => Math.max(v, 28)); }
function loadThumb(){
  const cv = $("thumb");
  if (!view.thumb) { cv.hidden = true; return; }
  const img = new Image();
  img.onload = () => {
    try {
      // cut the empty margin away so the model fills the square
      const tw0 = img.naturalWidth, th0 = img.naturalHeight;
      const tc = document.createElement("canvas"); tc.width = tw0; tc.height = th0;
      const tx = tc.getContext("2d"); tx.drawImage(img, 0, 0);
      const a = tx.getImageData(0, 0, tw0, th0).data;
      let x0 = tw0, y0 = th0, x1 = -1, y1 = -1;
      for (let y = 0; y < th0; y++) for (let x = 0; x < tw0; x++)
        if (a[(y * tw0 + x) * 4 + 3] >= 16) { if (x < x0) x0 = x; if (x > x1) x1 = x; if (y < y0) y0 = y; if (y > y1) y1 = y; }
      if (x1 < 0) { x0 = 0; y0 = 0; x1 = tw0 - 1; y1 = th0 - 1; }
      const side = Math.max(x1 - x0 + 1, y1 - y0 + 1), pad = Math.round(side * 0.06), sq = side + 2 * pad;
      cv.width = sq; cv.height = sq;
      const cx = cv.getContext("2d");
      cx.clearRect(0, 0, sq, sq);
      cx.drawImage(img, pad + Math.round((side - (x1 - x0 + 1)) / 2) - x0, pad + Math.round((side - (y1 - y0 + 1)) / 2) - y0);
      const d = cx.getImageData(0, 0, cv.width, cv.height);
      const n = cv.width * cv.height, src = d.data;
      const base = view.rows.map(r => lift(rgb(r.hex)));
      const idx = new Int8Array(n), k = new Float32Array(n);
      for (let i = 0; i < n; i++) {
        const o = i * 4; idx[i] = -1;
        if (src[o + 3] < 16) continue;
        let best = 8100 * 3, bi = -1, bk = 1;       // further off: leave as is
        for (let j = 0; j < base.length; j++) {
          const c = base[j];
          let f = (src[o]*c[0] + src[o+1]*c[1] + src[o+2]*c[2]) / (c[0]*c[0] + c[1]*c[1] + c[2]*c[2]);
          f = Math.max(0.3, Math.min(1.25, f));
          const e = (src[o]-f*c[0])**2 + (src[o+1]-f*c[1])**2 + (src[o+2]-f*c[2])**2;
          if (e < best) { best = e; bi = j; bk = f; }
        }
        idx[i] = bi; k[i] = bk;
      }
      thumb = {cx, w: cv.width, h: cv.height, src: new Uint8ClampedArray(src), idx, k};
      cv.hidden = false; paintThumb();
    } catch (e) { cv.hidden = true; }
  };
  img.onerror = () => { cv.hidden = true; };
  img.src = view.thumb;
}
function twins(){            // slicer filaments that share one colour
  const seen = {}, out = [];
  view.rows.forEach(r => { const h = hex(r.hex).toLowerCase(); (seen[h] = seen[h] || []).push(r.t + 1); });
  Object.keys(seen).forEach(h => { if (seen[h].length > 1) out.push(seen[h].join(" + ")); });
  return out;
}
function paintThumb(){
  const tw = thumb ? twins() : [];
  $("tnote").hidden = !tw.length;
  $("tnote").textContent = "!";
  $("tnote").title = tw.length ? T.twin.replace("{n}", tw.join(", ")) : "";
  if (!thumb) return;
  const out = new Uint8ClampedArray(thumb.src);
  const to = view.rows.map(r => { const x = by[choice[r.t]];
    if (!x || !x.color || moved(r.t) || hex(x.color).toLowerCase() === hex(r.hex).toLowerCase()) return null;
    return lift(rgb(x.color)); });
  for (let i = 0; i < thumb.idx.length; i++) {
    const j = thumb.idx[i]; if (j < 0 || !to[j]) continue;
    const o = i * 4, f = thumb.k[i], c = to[j];
    out[o] = f * c[0]; out[o+1] = f * c[1]; out[o+2] = f * c[2];
  }
  thumb.cx.putImageData(new ImageData(out, thumb.w, thumb.h), 0, 0);
}
function toggle(key, on){
  const sk = key + "_sens", sv = sens[sk];
  const hl = sv ? '<b class="hl" data-s="' + sk + '" title="' + esc(T["sens_" + sv]) + '">' + (sv === "high" ? "H" : "L") + "</b>" : "";
  return '<label class="opt"><input type="checkbox" data-k="' + key + '"' + (on ? " checked" : "") + '><i class="tg"></i><span>' + esc(T[key]) + "</span>" + hl + "</label>";
}
function resync(was){       // the printer's spools changed: keep what still fits
  by = {}; view.targets.forEach(x => by[x.id] = x);
  const old = choice; choice = {};
  const same = was && was !== custom && (view.plans || []).find(p => p.id === was.id);
  if (same && was.key !== "loaded")            // a chosen plan stays chosen
    view.rows.forEach(r => { if (same.choice[r.t]) choice[r.t] = same.choice[r.t]; });
  else view.rows.forEach(r => { const c = old[r.t];
    if (c && r.options.includes(c)) choice[r.t] = c; else if (r.default) choice[r.t] = r.default; });
  if (sel == null || !row(sel)) { const f = view.rows.find(r => !choice[r.t]) || view.rows[0]; sel = f ? f.t : null; }
  custom = null; asked = ""; armed = "";
  $("queue").hidden = !view.can_queue;
  if (busy) refresh(); else render();
}
var enc = null, encOpen = false;      // enclosure fans for this print; null = the printer has no such choice
function encDraw(){
  const box = $("encbox"); box.hidden = !enc; if (!enc) return;
  $("ench").classList.toggle("open", encOpen); $("encbody").hidden = !encOpen;
  $("encs").textContent = T["enc_" + enc.mode] + (enc.mode === "custom" ? "  ·  " + enc.exhaust + " % / " + enc.inner + " %" : "");
  document.querySelectorAll("#encm button").forEach(b => { b.classList.toggle("on", b.dataset.m === enc.mode); b.disabled = busy; });
  $("encsl").hidden = enc.mode !== "custom";
  $("encx").value = enc.exhaust; $("enci").value = enc.inner; $("encx").disabled = busy; $("enci").disabled = busy;
  $("encxv").textContent = enc.exhaust + " %"; $("enciv").textContent = enc.inner + " %";
}
function encInit(sp){
  const e = sp && sp.enclosure && typeof sp.enclosure === "object" ? sp.enclosure : null;
  const pc = (v, d) => { const n = Math.round(Number(v)); return isFinite(n) ? Math.max(0, Math.min(100, n)) : d; };
  enc = e ? {mode: ["auto", "custom", "off"].includes(e.mode) ? e.mode : "auto", exhaust: pc(e.exhaust, 60), inner: pc(e.inner, 0)} : null;
  encOpen = false; encDraw();
}
$("enct").textContent = T.enc; $("ench").title = T.enc_tip;
$("encxt").textContent = T.enc_x; $("encit").textContent = T.enc_i;
document.querySelectorAll("#encm button").forEach(b => { b.textContent = T["enc_" + b.dataset.m]; b.title = T.enc_tip;
  b.onclick = () => { if (!enc || busy) return; enc.mode = b.dataset.m; encDraw(); }; });
$("ench").onclick = () => { encOpen = !encOpen; encDraw(); };
$("encx").oninput = () => { if (enc) { enc.exhaust = +$("encx").value; encDraw(); } };
$("enci").oninput = () => { if (enc) { enc.inner = +$("enci").value; encDraw(); } };
function setup(){
  by = {}; view.targets.forEach(x => by[x.id] = x);
  choice = {}; view.rows.forEach(r => { if (r.default) choice[r.t] = r.default; });
  const first = view.rows.find(r => !choice[r.t]) || view.rows[0];
  sel = first ? first.t : null;
  const o = view.options || {};
  const sp = view.send_prefs && typeof view.send_prefs === "object" ? view.send_prefs : null;   // the printer's memory, shared with the web
  let last = {}; if (sp) last = sp; else try { last = JSON.parse(localStorage.getItem(KEY) || "{}") || {}; } catch (e) {}
  const ap = sp ? sp.after_print : "";
  $("prefs").innerHTML = PREFS.map(k => toggle(k, k in last ? !!last[k] : !!o[k])).join("") + (view.can_unload ? toggle("unl", ap === "unload") : "") + (view.can_eject ? toggle("ejall", ap === "eject") : "");
  const after = ["unl", "ejall"].map(k => document.querySelector('input[data-k="' + k + '"]')).filter(Boolean);
  after.forEach(x => x.onchange = () => { if (x.checked) after.forEach(y => { if (y !== x) y.checked = false; }); });   // one or the other
  const have = SETS.filter(k => k in o);
  sens = {}; SENS.forEach(k => { if (o[k] === "high" || o[k] === "low") sens[k] = o[k]; });
  $("sets").innerHTML = have.map(k => toggle(k, !!o[k])).join("");
  document.querySelectorAll("b.hl").forEach(b => b.onclick = e => {
    e.preventDefault(); e.stopPropagation(); if (busy) return;
    const k = b.dataset.s; sens[k] = sens[k] === "high" ? "low" : "high";
    b.textContent = sens[k] === "high" ? "H" : "L"; b.title = T["sens_" + sens[k]]; });
  $("h3").hidden = !have.length;
  encInit(sp);
  $("optbox").hidden = false;
  $("queue").hidden = !view.can_queue;
  $("look").hidden = !liveSources().length; $("look").textContent = T.look;
  thumb = null; loadThumb();
  render();
}
function picked(keys){
  const out = {};
  document.querySelectorAll("label.opt input").forEach(x => { if (keys.includes(x.dataset.k)) out[x.dataset.k] = x.checked; });
  return out;
}
function lock(on){ busy = on; if (view) render(); else refresh(); }
let armed = "";
function fire(action){
  const p = cur(), n = todo().length;
  if (n && action !== "preflight" && armed !== ckey()) {   // spools still to move
    armed = ckey(); say((p.scope === "all" ? T.ldask : T.mvask).replace("{n}", n), "warn"); return; }
  const c = {}; view.rows.forEach(r => c[String(r.t)] = choice[r.t]);
  const prefs = picked(PREFS), options = Object.assign(picked(SETS), sens);
  if (!view.send_prefs) try { localStorage.setItem(KEY, JSON.stringify(prefs)); } catch (e) {}
  lock(true); say(T.work); prog(0);
  const eja = document.querySelector('input[data-k="ejall"]'), unl = document.querySelector('input[data-k="unl"]');
  const eject = view.can_unload && unl && unl.checked ? ["unload"]
    : view.can_eject && eja && eja.checked ? (view.can_eject_all ? ["all"] : (view.eject_slots || [])) : [];
  const after_print = !(unl && eja) ? undefined : unl.checked ? "unload" : eja.checked ? "eject" : "none";   // only when both choices are shown
  const enclosure = enc ? {mode: enc.mode, exhaust: enc.exhaust, inner: enc.inner} : undefined;   // only when the printer offers it
  window.orca.postMessage({action, choice: c, prefs, options, plan: p ? p.id : "", eject, after_print, enclosure});
}
window.orca.onMessage(m => {
  if (!m || typeof m !== "object") return;
  if (m.type === "frame"){ liveFrame(m); return; }
  if (m.type === "caps"){ canPop = !!m.popout; return; }
  if (m.type === "light"){ if (view && view.live) liveLight(m); return; }
  if (m.type === "calc"){ if (view && m.card && m.key === ckey()) { custom = m.card; render(); } return; }
  if (m.type === "recalc"){ recalc(true); return; }
  if (m.type === "recalc_end"){ recalc(false); return; }
  if (m.type === "view") recalc(false);
  if (m.type === "view" && m.keep && view){ const lv = view.live, was = cur();
    if (!m.force && was && was !== custom && was.key !== "loaded") {    // a chosen plan stays as it is: fresh slot data, markers stay
      pending = m.view; const nb = {}; pending.targets.forEach(x => nb[x.id] = x);
      const gone = x => x.kind === "pin" ? x : Object.assign({}, x, {ghost: true, material: "", color: "", name: "", sub: "", weight_g: null, pct: null,
        unset: (pending.unset_slots || []).includes(x.ace + "_" + x.slot)});   // spool taken out: the slot shows empty
      view.targets = view.targets.map(x => nb[x.id] && !nb[x.id].ghost ? Object.assign({}, nb[x.id]) : x.ghost ? x : gone(x));
      by = {}; view.targets.forEach(x => by[x.id] = x); view.unset_slots = pending.unset_slots;
      if (busy) refresh(); else render(); return; }
    pending = null; view = m.view; if (live) view.live = lv; resync(was); return; }
  if (m.type === "view"){ view = m.view; pending = null; custom = null; asked = ""; busy = false; prog(null); say(""); setup(); }
  else if (m.type === "progress"){ say(T.work + " (" + Math.round(m.percent || 0) + " %)"); prog(m.percent || 0); }
  else if (m.type === "error"){ recalc(false); prog(null); busy = false; if (view) render(); else refresh(); say(m.text, "err"); }
  else if (m.type === "info"){ recalc(false); say(m.text); }
});
// --- look at the printer: its touchscreen, a camera, the compact multiACE view
let live = null;             // {kind, cam}
let canPop = false;          // the host can open a second, non-modal window
function liveSources(){
  const l = view && view.live || {}, out = [];
  if (l.screen) out.push({kind:"screen", cam:"", label:T.lscreen});
  (l.cams || []).forEach((c, i) => out.push({kind:"cam", cam:c, label:(l.cams.length > 1 && c) ? c : T.lcam}));
  if (l.panel) out.push({kind:"panel", cam:"", label:T.lpanel});
  return out;
}
function liveShow(src){
  live = src;
  $("live").hidden = !src;
  if (!src) { $("lfr").src = "about:blank"; window.orca.postMessage({action:"live", kind:"", open:false}); return; }
  $("ltabs").innerHTML = liveSources().map((s, i) => '<button type="button" class="b' + (s.kind === src.kind && s.cam === src.cam ? " on" : "") + '" data-i="' + i + '">' + esc(s.label) + "</button>").join(" ");
  document.querySelectorAll("#ltabs button").forEach(b => b.onclick = () => liveShow(liveSources()[Number(b.dataset.i)]));
  const panel = src.kind === "panel";
  $("lfr").hidden = !panel; $("limg").hidden = panel;
  $("limg").removeAttribute("src"); $("limg").className = src.kind === "screen" ? "touch" : "";
  $("lmsg").textContent = panel ? "" : T.lwait;
  // the shade this window really shows, read off its own background
  const bgc = /rgba?\((\d+),\s*(\d+),\s*(\d+)/.exec(getComputedStyle(document.body).backgroundColor);
  const dark = bgc ? (bgc[1] * 299 + bgc[2] * 587 + bgc[3] * 114) / 1000 < 128
    : !!(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  if (panel) $("lfr").src = view.live.panel + (view.live.panel.includes("?") ? "&" : "?") + "theme=" + (dark ? "dark" : "light");
  else $("lfr").src = "about:blank";
  const lv = (view.live || {}).light;
  $("llight").hidden = !(src.kind === "cam" && lv != null);
  $("llin").checked = lv > 0; $("lltx").textContent = T.llight;
  window.orca.postMessage({action:"live", kind: panel ? "" : src.kind, cam: src.cam, open:true});
}
function liveFrame(m){
  if (!live || m.kind !== live.kind || (m.cam || "") !== live.cam) return;
  if (m.error) { $("lmsg").textContent = T.lerr + ": " + m.error; return; }
  $("limg").src = m.data; $("lmsg").textContent = "";
}
function livePoint(a, ev){
  if (!live || live.kind !== "screen") return;
  const im = $("limg"), r = im.getBoundingClientRect();
  if (!im.naturalWidth || !r.width) return;
  ev.preventDefault();
  // the picture is fitted into the box: map through its drawn rectangle
  const k = Math.min(r.width / im.naturalWidth, r.height / im.naturalHeight);
  const x = (ev.clientX - r.left - (r.width - im.naturalWidth * k) / 2) / k;
  const y = (ev.clientY - r.top - (r.height - im.naturalHeight * k) / 2) / k;
  if (x < 0 || y < 0 || x > im.naturalWidth || y > im.naturalHeight) return;
  window.orca.postMessage({action:"touch", a, x: Math.round(x), y: Math.round(y)});
}
let lvDown = false;
$("limg").addEventListener("pointerdown", e => { lvDown = true; try { $("limg").setPointerCapture(e.pointerId); } catch (x) {} livePoint("down", e); });
$("limg").addEventListener("pointermove", e => { if (lvDown) livePoint("move", e); });
["pointerup", "pointercancel"].forEach(n => $("limg").addEventListener(n, e => { if (lvDown) { lvDown = false; livePoint("up", e); } }));
$("look").onclick = () => { const s = liveSources(); if (!s.length) return;
  if (canPop) popOpen(s.find(x => popLast && x.kind === popLast.kind && x.cam === popLast.cam) || s.find(x => x.kind === "panel") || s[0]);
  else liveShow(s[0]); };     // a host without non-modal windows: the view inside this window
$("lx").onclick = () => liveShow(null);
let popLast = null;           // the source the extra window showed last
function popOpen(src){ if (!src) return; popLast = src;
  window.orca.postMessage({action:"popout", kind: src.kind, cam: src.cam, sources: liveSources()}); }

$("llin").onchange = () => { $("llin").disabled = true; window.orca.postMessage({action:"light", on: $("llin").checked}); };
function liveLight(m){
  $("llin").disabled = false;
  if (m.error) { $("llin").checked = (view.live.light || 0) > 0; $("lmsg").textContent = m.error; return; }
  view.live.light = m.value; $("llin").checked = m.value > 0;
}
$("live").addEventListener("pointerdown", e => { if (e.target === $("live")) liveShow(null); });
$("thumb").onclick = () => $("thumb").parentNode.classList.toggle("big");
document.addEventListener("keydown", e => { if (e.key === "Escape") { $("thumb").parentNode.classList.remove("big"); if (live) liveShow(null); } });
$("tnote").onclick = () => { if (!busy && $("tnote").title) say($("tnote").title, "warn"); };
$("tgt").onchange = () => { recalc(true); window.orca.postMessage({action:"printer", base: $("tgt").value}); };
$("go").onclick = () => fire("send");
$("queue").onclick = () => fire("queue");
$("pre").onclick = () => { lock(true); say(T.inbox); window.orca.postMessage({action:"preflight"}); };
$("cancel").onclick = () => { if (busy) say(T.stop); $("cancel").disabled = true; window.orca.postMessage({action:"cancel"}); };
say(T.load); busy = true; refresh(); $("queue").hidden = true;
window.orca.postMessage({action:"ready"});
</script></body></html>
"""

PAGE_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8">
<style>
html,body{margin:0;height:100%;background:#1e2227;color:#e6e8eb;font:14px system-ui,sans-serif}
#bar{display:flex;gap:8px;padding:6px 8px;align-items:center;border-bottom:1px solid #343a42}
#bar input{flex:1;padding:5px 8px;background:#15181c;color:inherit;border:1px solid #343a42;border-radius:6px;font:inherit}
#bar button{padding:5px 12px;border-radius:6px;border:1px solid #343a42;background:transparent;color:inherit;font:inherit;cursor:pointer}
iframe{border:0;width:100%;height:calc(100% - 42px);background:#fff}
#hint{padding:24px;color:#9aa3ad}
</style></head><body>
<div id="bar"><input id="url" placeholder="http://printer/multiace/"><button id="go">Open</button></div>
<div id="hint"></div><iframe id="f" style="display:none"></iframe>
<script>
const KEY = "multiace.url";
const DE = (navigator.language || "").toLowerCase().startsWith("de");
const $ = id => document.getElementById(id);
$("hint").textContent = DE
  ? "Adresse des Druckers eintragen oder ein Snapmaker-U1-Profil mit Druckeradresse wählen."
  : "Enter the printer address or select a Snapmaker U1 profile with a printer address.";
function norm(u){
  u = (u || "").trim(); if (!u) return "";
  if (!/^https?:\/\//i.test(u)) u = "http://" + u;
  if (!/\/multiace\/?$/.test(u.split("?")[0])) u = u.replace(/\/+$/, "") + "/multiace";
  return u.replace(/\/+$/, "") + "/";
}
function show(u, keep){
  u = norm(u); if (!u) return;
  $("url").value = u; $("f").src = u; $("f").style.display = ""; $("hint").style.display = "none";
  if (keep) try { localStorage.setItem(KEY, u); } catch (e) {}
}
$("go").onclick = () => show($("url").value, true);
$("url").onkeydown = e => { if (e.key === "Enter") show($("url").value, true); };
let stored = ""; try { stored = localStorage.getItem(KEY) || ""; } catch (e) {}
if (stored) show(stored, false);
window.orca.onMessage(m => {
  if (!m || typeof m !== "object") return;
  if (m.type === "url" && m.url && (!stored || m.force)) show(m.url, false);
});
window.orca.postMessage({action:"ready"});
</script></body></html>
"""

# The address the last send used; the page falls back to it.
_last_base = {"url": ""}




def with_send_step(current):
    """The process option 'slicing_pipeline_plugin' with our send step in
    it. `current` is OrcaSlicer's serialized list (entries separated by
    ';', quoted when they hold spaces). An entry under the name the step
    had before 1.95.60 is renamed. Returns None when nothing changes."""
    current = str(current or "").strip()
    quoted = '"%s"' % SEND_NAME
    renamed = current.replace('"%s"' % OLD_SEND_NAME, quoted)
    if quoted in renamed or SEND_NAME in renamed.split(";"):
        return None if renamed == current else renamed
    return quoted if not renamed else renamed + ";" + quoted



# --- settings kept on this computer, and the automatic send step ---------
STEP_WATCH_S = 2.0           # how often the profiles in use are looked at
STEP_KEY = "slicing_pipeline_plugin"
_SETTINGS_DEFAULT = {"auto_step": True, "seen_options": False}
_settings_lock = threading.Lock()


def settings_path():
    """settings.json in the plugin's own storage folder (OrcaSlicer gives
    each plugin one); '' when OrcaSlicer offers none."""
    try:
        root = orca.host.plugin.storage()
    except Exception:
        return ""
    if not root:
        return ""
    try:
        os.makedirs(root, exist_ok=True)
    except OSError:
        return ""
    return os.path.join(root, "settings.json")


def load_settings():
    out = dict(_SETTINGS_DEFAULT)
    path = settings_path()
    if not path:
        return out
    try:
        with open(path, "r", encoding="utf-8") as fh:
            got = json.load(fh)
        for k in _SETTINGS_DEFAULT:
            if isinstance(got.get(k), bool):
                out[k] = got[k]
    except (OSError, ValueError, AttributeError):
        pass
    return out


def save_settings(changes):
    with _settings_lock:
        cur = load_settings()
        cur.update({k: bool(v) for k, v in changes.items()
                    if k in _SETTINGS_DEFAULT})
        path = settings_path()
        if path:
            tmp = path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(cur, fh)
                os.replace(tmp, path)
            except OSError:
                pass
        return cur


def step_status(add=False):
    """Is the send step in the process profile in use? With add, it is put
    in when missing (only for a U1 printer profile). Returns one of
    'not_u1', 'present', 'added', 'missing' or 'error: ...'."""
    try:
        bundle = orca.host.preset_bundle()
        model = bundle.current_printer_preset().config_value(
            "printer_model") or ""
        if "U1" not in str(model):
            return "not_u1"
        value = with_send_step(bundle.full_config_value(STEP_KEY))
        if value is None:
            return "present"
        if not add:
            return "missing"
        orca.host.preset.process.update(STEP_KEY, value)
        return "added"
    except Exception as exc:
        return "error: %s" % exc


def current_profiles():
    """(printer profile name, process profile name) in use, or None."""
    try:
        bundle = orca.host.preset_bundle()
        return (str(bundle.current_printer_preset().name),
                str(bundle.prints.selected_preset_name()))
    except Exception:
        return None


class StepWatch:
    """Puts the send step into the U1 process profile in use. OrcaSlicer 2.5
    sends no event when a profile is picked, so it looks every STEP_WATCH_S.
    It writes only right after the printer or process profile changed, and
    once per change: a profile edit makes OrcaSlicer drop a slice that is
    running, so it must not happen while the user slices, nor again and
    again when the user discarded it. Off when the user switched it off."""

    def __init__(self):
        self.stop = threading.Event()
        self.thread = None
        self.last = ""
        self.seen = None            # the profiles the step was handled for

    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return
        self.stop.clear()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def tick(self):
        if not load_settings().get("auto_step"):
            return
        now = current_profiles()
        if now is None or now == self.seen:
            return
        self.seen = now
        self.last = step_status(add=True)

    def _run(self):
        while not self.stop.wait(STEP_WATCH_S):
            self.tick()

    def close(self):
        self.stop.set()


_STEP_WATCH = StepWatch()


OPTIONS_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8"><style>
:root{--bg:#0b0d0e;--card:#0f1213;--fg:#e4e8e9;--mut:#8a9497;--line:#22282b;--acc:#15bdc6;--accfg:#001619;--warn:#ffbb66;--ctl:#2c3437}
@media (prefers-color-scheme: light){:root{--bg:#eef1f2;--card:#fff;--fg:#161b1d;--mut:#5d676a;--line:#d2d9db;--acc:#08767d;--accfg:#fff;--warn:#b9770e;--ctl:#c2cacd}}
html,body{margin:0;background:var(--bg);color:var(--fg);font:13px system-ui,sans-serif}
main{padding:18px}
h1{font-size:15px;margin:0 0 14px}
label.opt{display:flex;gap:10px;align-items:flex-start;padding:10px 12px;border:1px solid var(--line);background:var(--card);border-radius:8px;cursor:pointer}
label.opt input{display:none}
.tg{width:30px;height:18px;border-radius:9px;background:var(--ctl);position:relative;flex:none;margin-top:1px}
.tg::after{content:"";position:absolute;top:2px;left:2px;width:14px;height:14px;border-radius:50%;background:var(--fg);transition:left .15s}
label.opt input:checked + .tg{background:var(--acc)}
label.opt input:checked + .tg::after{left:14px;background:var(--accfg)}
.t b{display:block;margin-bottom:3px}
.t span{color:var(--mut);font-size:12px}
#st{margin-top:12px;color:var(--mut);font-size:12px;min-height:16px}
#st.warn{color:var(--warn)}
.bar{margin-top:16px;text-align:right}
button{padding:7px 16px;border:1px solid var(--acc);background:var(--acc);color:var(--accfg);font:inherit;font-weight:600;cursor:pointer}
</style></head><body><main>
<h1 id="h"></h1>
<label class="opt"><input type="checkbox" id="auto"><i class="tg"></i><span class="t"><b id="at"></b><span id="ad"></span></span></label>
<div id="st"></div>
<div class="bar"><button id="ok"></button></div>
</main><script>
const DE = (navigator.language || "").toLowerCase().startsWith("de");
const T = DE ? {h:"multiACE+ Optionen", at:"Sendeschritt automatisch eintragen", ad:"Bei einem U1-Druckerprofil trägt das Plugin seinen Schritt in das Prozessprofil ein (Others > Slicing Pipeline Plugin). Danach das Prozessprofil einmal speichern.", ok:"Fertig",
  present:"Der Schritt steht im aktuellen Prozessprofil.", added:"Der Schritt wurde eingetragen. Bitte das Prozessprofil speichern.", missing:"Der Schritt fehlt im aktuellen Prozessprofil.", not_u1:"Das aktuelle Druckerprofil ist keine U1.", error:"Konnte das Profil nicht lesen: "}
 : {h:"multiACE+ options", at:"Add the send step automatically", ad:"With a U1 printer profile the plugin puts its step into the process profile (Others > Slicing Pipeline Plugin). Save the process profile once afterwards.", ok:"Done",
  present:"The step is in the current process profile.", added:"The step was added. Please save the process profile.", missing:"The step is missing in the current process profile.", not_u1:"The current printer profile is not a U1.", error:"Could not read the profile: "};
const $ = id => document.getElementById(id);
$("h").textContent = T.h; $("at").textContent = T.at; $("ad").textContent = T.ad; $("ok").textContent = T.ok;
function show(st){ const e = String(st || ""); $("st").className = e === "added" || e === "missing" || e.startsWith("error") ? "warn" : "";
  $("st").textContent = e.startsWith("error") ? T.error + e.slice(7) : (T[e] || ""); }
window.orca.onMessage(m => { if (!m || typeof m !== "object") return;
  if (m.type === "state") { $("auto").checked = !!m.auto_step; show(m.step); } });
$("auto").onchange = () => window.orca.postMessage({action:"set", auto_step: $("auto").checked});
$("ok").onclick = () => window.orca.postMessage({action:"close"});
window.orca.postMessage({action:"ready"});
</script></body></html>
"""


class OptionsWindow:
    """The plugin's own options, in a small window of its own."""

    def __init__(self):
        self.win = None

    def open(self, ui=None):
        ui = ui or orca.host.ui
        if self.win is not None:
            try:
                if self.win.is_open():
                    return
            except Exception:
                pass
        save_settings({"seen_options": True})
        holder = {}

        def state(add=False):
            st = load_settings()
            step = step_status(add=add and st["auto_step"])
            return {"type": "state", "auto_step": st["auto_step"],
                    "step": step}

        def on_message(msg):
            if not isinstance(msg, dict):
                return
            w = holder.get("win")
            act = msg.get("action")
            # profile reads/writes run beside the UI thread
            if act == "ready":
                threading.Thread(target=lambda: w.post(state(True)),
                                 daemon=True).start()
            elif act == "set":
                save_settings({"auto_step": bool(msg.get("auto_step"))})
                threading.Thread(target=lambda: w.post(state(True)),
                                 daemon=True).start()
            elif act == "close":
                try:
                    w.close()
                except Exception:
                    pass

        style = getattr(ui, "WINDOW_MODELESS", None)
        kw = {} if style is None else {"style": style}
        holder["win"] = self.win = ui.create_window(
            html=OPTIONS_HTML, title="multiACE+", width=520, height=320,
            on_message=on_message, on_close=lambda: None, **kw)


_OPTIONS = OptionsWindow()


def u1_profiles(current=""):
    """The U1s OrcaSlicer knows: every printer profile with a printer
    address, one entry per address (the first profile's name), as
    [{"base", "name"}]. The current address is always in it."""
    out, seen = [], set()
    try:
        pc = orca.host.preset_bundle().printers
        for i in range(pc.size()):
            pr = pc.preset(i)
            if getattr(pr, "is_default", False):
                continue
            base = printer_base(pr.config_value("print_host"))
            if not base or base in seen:
                continue
            seen.add(base)
            try:
                name = pr.label(True)
            except Exception:
                name = getattr(pr, "name", "") or base
            out.append({"base": base, "name": str(name or base)})
    except Exception:
        out = []
    if current and current not in seen:
        out.insert(0, {"base": current, "name": current})
    return out


def _profile_base():
    """multiACE address of the selected printer profile, '' if unknown."""
    try:
        bundle = orca.host.preset_bundle()
        return printer_base(bundle.full_config_value("print_host"))
    except Exception:
        return ""


def window_view(printer, engine, report, gcode_path, thumb=None):
    """The view message for a report: the table plus what the window needs
    around it (printer settings, weights, preview, live sources)."""
    unset = _slot_keys(report.get("unset_slots"))
    if not unset and engine is not None:
        unset = _slot_keys((getattr(engine, "head_ctx", None) or {})
                           .get("unset_slots"))
    view = build_view(report, unset)
    profiles = slicer_profiles(gcode_path)
    for r in view["rows"]:
        try:
            name = profiles[int(r["t"])]
        except (IndexError, TypeError, ValueError):
            continue
        r["profile"] = name
        r["sub"] = _profile_sub(name, r.get("material"))
        r["subkey"] = sub_key(name, r.get("material"), profile=True)
    view["options"] = printer.options()
    # remembered choices from the printer (shared with the web preflight);
    # None = an older printer, the window falls back to its own memory
    sp = getattr(printer, "send_prefs", None)
    try:
        view["send_prefs"] = sp() if callable(sp) else None
    except Exception:
        view["send_prefs"] = None
    view["can_queue"] = engine is not None
    # eject after the print needs the printer's code to know append_eject
    # (multiACE+ 1.95 on); an older printer gets no eject symbols
    ej = getattr(engine, "eject_slots", None)
    view["can_eject"] = bool(engine is not None and ej is not None
                             and hasattr(getattr(engine, "core", None),
                                         "append_eject"))
    # unload the heads after the print: printer code with the after-print
    # choice (multiACE+ 1.95 on)
    view["can_unload"] = bool(engine is not None
                              and hasattr(getattr(engine, "core", None),
                                          "eject_wants_unload"))
    # one ACE_EJECT_ALL instead of a line per slot (multiACE+ 1.97 on): it
    # skips locked slots itself and runs the lanes of an ace2k together
    view["can_eject_all"] = bool(view["can_eject"] and hasattr(
        getattr(engine, "core", None), "eject_wants_all"))
    # every occupied, unlocked slot as the printer counts it
    view["eject_slots"] = list(ej or [])
    # locked slots: the tile shows a struck-through eject symbol
    view["eject_lock"] = list(getattr(engine, "eject_lock", None) or [])
    view["can_calc"] = bool(engine is not None and view["head_mode"]
                            and engine.can_count())
    view["thumb"] = (extract_thumbnail(gcode_path) if thumb is None
                     else thumb)
    try:
        view["live"] = printer.live_sources()
    except Exception:
        view["live"] = {}
    weights = printer.spools()
    for x in view["targets"]:
        x.update(weights.get(x["id"]) or {})
        x["subkey"] = sub_key(x.get("sub") or x.get("subtype"),
                              x.get("material"))
    return view


def remember_send_prefs(printer, view, msg):
    """Hand the window's choices to the printer when it keeps them."""
    if not isinstance(view.get("send_prefs"), dict):
        return
    save = getattr(printer, "save_send_prefs", None)
    if not callable(save):
        return
    prefs = msg.get("prefs") or {}
    out = {k: bool(prefs.get(k)) for k in ("bed_mesh", "camera", "flow_cal")}
    after = msg.get("after_print")
    if after in ("none", "unload", "eject"):
        out["after_print"] = after
    enc = enclosure_clean(msg.get("enclosure"))
    if enc is not None and isinstance(view["send_prefs"].get("enclosure"),
                                      dict):
        out["enclosure"] = enc
    try:
        save(out)
    except Exception:
        pass


SPOOL_WATCH_S = 3.0          # how often the open window asks for changes


class LiveFeed:
    """Frames of the printer's touchscreen or a camera for the window,
    fetched beside the window loop while the window asks for them."""
    PERIOD = {"screen": 0.25, "cam": 0.6}

    def __init__(self, printer, post):
        self.printer, self.post = printer, post
        self.want = None
        self.stop = threading.Event()
        self.thread = None

    def show(self, kind, cam=""):
        self.want = (kind, cam or "") if kind in self.PERIOD else None
        if self.want and (self.thread is None or not self.thread.is_alive()):
            self.stop.clear()
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def close(self):
        self.want = None
        self.stop.set()

    def frame(self, want, etag):
        """One message for the window, and the etag to send next."""
        kind, cam = want
        if kind == "screen":
            data, ctype, etag = self.printer.screen_frame(etag)
        else:
            data, ctype, _ = self.printer.cam_frame(cam)
        if data is None:
            return None, etag
        return {"type": "frame", "kind": kind, "cam": cam,
                "data": "data:%s;base64,%s" % (
                    ctype, base64.b64encode(data).decode("ascii"))}, etag

    def _run(self):
        last, etag, fails = None, None, 0
        while not self.stop.is_set():
            want = self.want
            if not want:
                return
            if want != last:
                last, etag, fails = want, None, 0
            try:
                msg, etag = self.frame(want, etag)
                fails = 0
                if msg and self.want == want:
                    self.post(msg)
            except PrinterError as e:
                fails += 1
                if fails == 3 and self.want == want:
                    self.post({"type": "frame", "kind": want[0],
                               "cam": want[1], "error": str(e)})
            except Exception:
                return
            self.stop.wait(self.PERIOD[want[0]])


def run_window(ctx, printer, gcode_path, name, known=None, ui=None,
               profiles=None, make_printer=None, processed=False):
    """Show the assignment window and act on it.

    Returns ('ok'|'stop'|'skip', text). known: True when the printer has
    already answered as multiACE, None when that could not be asked yet.

    Printer calls run here, on the thread OrcaSlicer called us on; the
    window's callbacks only queue what the user clicked. The one exception
    is the permission touch (Printer.grant), which has to run on the UI
    thread and does so in the callback of the page's first message."""
    ui = ui or orca.host.ui
    inbox = queue.Queue()
    # the U1s to choose from (more than one: a choice box in the window);
    # OrcaSlicer itself only sends to the profile's own address
    home = printer.base
    if profiles is None:
        profiles = u1_profiles(home)
    allowed = {p["base"] for p in profiles}
    offline = set()            # U1s that did not answer a switch
    make_printer = make_printer or Printer

    def on_message(msg):
        if isinstance(msg, dict) and msg.get("action") == "ready":
            printer.grant()
        if isinstance(msg, dict) and msg.get("action") == "printer":
            # another U1: built and granted here, on the UI thread
            base = str(msg.get("base") or "")
            if base not in allowed:
                return
            other = make_printer(base)
            try:
                other.grant(SWITCH_TIMEOUT)     # on the UI thread: keep it short
            except TypeError:
                other.grant()
            except Exception:
                pass
            msg = dict(msg, _printer=other)
        inbox.put(msg)

    win = ui.create_window(
        html=WINDOW_HTML, title="multiACE+", width=900, height=760,
        on_message=on_message,
        on_close=lambda: inbox.put({"action": "closed"}),
        style=ui.WINDOW_MODAL)
    outcome = ("stop", "Not an error. Sending stopped on purpose: "
               "cancelled in the multiACE window.")
    report = view = engine = None
    feed = LiveFeed(printer, lambda m: win.post(m))
    pop = PopOut(ui, printer, inbox)
    looking, next_watch = False, 0.0
    restore = {"pending": bool(processed)}

    def load(pr, thumb=None):
        """(engine, report, view) for this U1 and the sliced file."""
        eng = make_engine(pr)
        if restore["pending"] and eng is not None:
            # a file multiACE already processed: back to the slicer export,
            # then planned like any other (without the printer's code, the
            # printer itself restores the upload)
            done = eng.restore(gcode_path)
            if done.startswith("failed"):
                raise ProcessedRefused("already processed by multiACE ("
                                       + done[len("failed: "):] + ")")
            restore["pending"] = False
        rep = None
        if eng is not None:
            try:
                rep = eng.report(gcode_path, name)
            except ValueError as e:      # a refusal with a reason
                raise PrinterError(str(e))
            except Exception:
                eng = None
        if rep is None:
            rep = pr.preflight(gcode_path, name)
        v = window_view(pr, eng, rep, gcode_path, thumb)
        if not v["rows"]:
            raise PrinterError("the printer found no slicer colours in "
                               "this file")
        return eng, rep, mark(v, pr)

    def mark(v, pr):
        """The choice of U1s for the window (only with more than one)."""
        if len(profiles) > 1:
            v["printers"] = [dict(p, on=p["base"] == pr.base,
                                  offline=p["base"] in offline)
                             for p in profiles]
        return v

    def _name_of(base):
        return next((p["name"] for p in profiles if p["base"] == base), base)
    try:
        while True:
            if ctx.cancelled():
                break
            try:
                msg = inbox.get(timeout=0.15)
            except queue.Empty:
                if not win.is_open():
                    break
                # spools changed on the printer while the window is open
                # (in the compact view, at the machine): show them
                if (view is not None and engine is not None and not looking
                        and time.time() >= next_watch):
                    next_watch = time.time() + SPOOL_WATCH_S
                    try:
                        if engine.changed(printer):
                            win.post({"type": "recalc"})
                            report = engine.report(gcode_path, name)
                            fresh = mark(window_view(printer, engine, report,
                                                     gcode_path,
                                                     view["thumb"]), printer)
                            if fresh["rows"]:
                                view = fresh
                                win.post({"type": "view", "view": view,
                                          "keep": True})
                            else:
                                win.post({"type": "recalc_end"})
                    except Exception:
                        win.post({"type": "recalc_end"})
                continue
            action = msg.get("action") if isinstance(msg, dict) else None
            if isinstance(msg, dict) and msg.get("src") == "pop":
                # the extra live window: ready, closed, touches
                if action == "ready":
                    pop.ready()
                elif action == "closed":
                    pop.closed()
                elif action == "source":
                    pop.switch(str(msg.get("kind") or ""),
                               str(msg.get("cam") or ""))
                elif action == "size":
                    pop.remember(msg.get("w"), msg.get("h"))
                elif action == "light":
                    try:
                        val = printer.set_light(bool(msg.get("on")))
                        pop._post({"type": "light", "value": val})
                        if view is not None and view.get("live"):
                            view["live"]["light"] = val
                    except PrinterError as e:
                        pop._post({"type": "light", "error": str(e)})
                elif action == "touch":
                    try:
                        printer.touch(msg.get("a"), msg.get("x") or 0,
                                      msg.get("y") or 0)
                    except Exception:
                        pass
                continue
            if action == "ready":
                if PopOut.possible(ui):     # a host that can open a second window
                    win.post({"type": "caps", "popout": True})
                if view is not None:
                    win.post({"type": "view", "view": view})
                    continue
                try:
                    if not known and not printer.has_multiace():
                        outcome = ("skip", "no multiACE at " + printer.base)
                        break
                    known = True
                    _last_base["url"] = printer.base
                    engine, report, view = load(printer)
                except ProcessedRefused as e:
                    outcome = ("skip", str(e))
                    break
                except PrinterError as e:
                    win.post({"type": "error", "text": str(e)})
                    continue
                win.post({"type": "view", "view": view})
            elif action == "printer" and msg.get("_printer") is not None:
                # print on another U1: its spools, its plans, the same file
                other = msg["_printer"]
                try:
                    try:
                        found = other.has_multiace(SWITCH_TIMEOUT)
                    except TypeError:
                        found = other.has_multiace()
                    except PrinterError:
                        # not answering: marked offline, the old U1 stays
                        offline.add(other.base)
                        raise PrinterError(OFFLINE_TEXT % _name_of(other.base))
                    if not found:
                        raise PrinterError("no multiACE+ at " + other.base)
                    offline.discard(other.base)
                    eng2, rep2, view2 = load(other, view["thumb"]
                                             if view else None)
                except PrinterError as e:
                    if view is not None:
                        view = mark(view, printer)
                        win.post({"type": "view", "view": view, "keep": True,
                                  "force": True})
                    win.post({"type": "error", "text": str(e)})
                    continue
                feed.close()
                pop.close()
                printer, engine, report, view = other, eng2, rep2, view2
                feed = LiveFeed(printer, lambda m: win.post(m))
                pop = PopOut(ui, printer, inbox)
                win.post({"type": "view", "view": view})
            elif action in ("cancel", "closed"):
                break
            elif action == "keep_locked" and view is not None:
                # plans keep eject-locked spools in place: stored on the
                # printer (send-prefs, shared with the web), plans rebuilt
                try:
                    printer.save_send_prefs({"keep_locked":
                                             bool(msg.get("on"))})
                    if engine is not None:
                        engine.changed(printer)
                        report = engine.report(gcode_path, name)
                    view = mark(window_view(printer, engine, report,
                                            gcode_path, view["thumb"]),
                                printer)
                    win.post({"type": "view", "view": view, "keep": True,
                              "force": True})
                except Exception as e:
                    win.post({"type": "info", "text": str(e)})
            elif action == "popout":
                live = (view or {}).get("live") or {}
                kind = str(msg.get("kind") or "")
                try:
                    pop.open(kind, str(msg.get("cam") or ""), "multiACE+",
                             live.get("panel") or "", msg.get("sources"),
                             live.get("light"))
                except Exception as e:
                    win.post({"type": "info", "text": str(e)})
            elif action == "live":
                feed.show(msg.get("kind"), msg.get("cam"))
                looking = bool(msg.get("open"))
                if not looking:
                    next_watch = 0.0         # look for changes right away
            elif action == "light":
                try:
                    win.post({"type": "light",
                              "value": printer.set_light(bool(msg.get("on")))})
                except PrinterError as e:
                    win.post({"type": "light", "error": str(e)})
            elif action == "touch":
                try:
                    printer.touch(msg.get("a"), msg.get("x") or 0,
                                  msg.get("y") or 0)
                except Exception:
                    pass
            elif action == "calc":
                card = None
                if engine is not None and view is not None:
                    card = engine.numbers(view, msg.get("choice") or {})
                win.post({"type": "calc", "key": msg.get("key"),
                          "card": card})
            elif action == "preflight":
                try:
                    printer.to_inbox(gcode_path, name)
                except PrinterError as e:
                    win.post({"type": "error", "text": str(e)})
                    continue
                outcome = ("stop", "Not an error. Sending stopped on "
                           "purpose: the file is waiting in the multiACE "
                           "preflight. Open the multiACE page to continue.")
                break
            elif action in ("send", "queue") and view is not None:
                to_queue = action == "queue" and engine is not None
                # The rewrite runs beside this loop, so Cancel and closing
                # the window still work while it is busy.
                stop = threading.Event()
                done = {}
                args = dict(
                    progress=lambda p, st: win.post(
                        {"type": "progress", "percent": p, "stage": st}),
                    prefs=msg.get("prefs") or {},
                    options=msg.get("options") or {},
                    plan=str(msg.get("plan") or ""),
                    eject=list(msg.get("eject") or []),
                    enclosure=msg.get("enclosure"),
                    cancelled=lambda: stop.is_set() or ctx.cancelled())
                choice = msg.get("choice") or {}
                remember_send_prefs(printer, view, msg)

                def work():
                    try:
                        if to_queue:
                            queue_local(engine, printer, report, view,
                                        choice, gcode_path, name, **args)
                        elif engine is not None:
                            rewrite_local(engine, printer, report, view,
                                          choice, gcode_path, **args)
                        else:
                            rewrite_into(printer, report, view, choice,
                                         gcode_path, **args)
                    except PrinterError as e:
                        done["error"] = str(e)
                    except Exception as e:
                        done["error"] = str(e) or type(e).__name__
                    finally:
                        done["end"] = True

                worker = threading.Thread(target=work, daemon=True)
                worker.start()
                while not done.get("end"):
                    try:
                        m = inbox.get(timeout=0.1)
                    except queue.Empty:
                        if ctx.cancelled() or not win.is_open():
                            stop.set()
                        if stop.is_set():
                            break
                        continue
                    act = m.get("action") if isinstance(m, dict) else None
                    if act in ("cancel", "closed"):
                        stop.set()
                        break
                if stop.is_set():
                    worker.join(10.0)
                    if not (done.get("end") and "error" not in done):
                        break            # cancelled: the file is untouched
                if done.get("error"):
                    win.post({"type": "error", "text": done["error"]})
                    continue
                if to_queue:
                    outcome = ("stop", "Not an error. Sending stopped on "
                               "purpose: the file is in the multiACE print "
                               "queue.")
                elif printer.base != home:
                    # another U1 than the profile's: send it there ourselves
                    try:
                        printer.upload_and_print(gcode_path, name)
                    except PrinterError as e:
                        win.post({"type": "error", "text": str(e)})
                        continue
                    outcome = ("stop", "Not an error. Sending stopped on "
                               "purpose: the print was sent to %s."
                               % printer.base)
                else:
                    outcome = ("ok", "multiACE: file prepared.")
                break
    finally:
        feed.close()
        pop.close()
        try:
            win.close()
        except Exception:
            pass
        for _ in range(20):
            try:
                if not win.is_open():
                    break
            except Exception:
                break
            time.sleep(0.05)
    return outcome


def send_step(ctx, make_printer=Printer, ui=None):
    """The psGCodePostProcess step. Returns ('skip'|'ok'|'stop', text)."""
    if str(ctx.host or "File").strip().lower() == "file":
        return ("skip", "file export")
    path = os.fspath(ctx.gcode_path) if ctx.gcode_path else ""
    if not path or not os.path.isfile(path):
        return ("skip", "no g-code file")
    processed = already_processed(path)
    base = printer_base(ctx.config_value("print_host"))
    if not base:
        return ("skip", "no printer address in the profile")
    printer = make_printer(base)
    try:
        known = printer.has_multiace()
    except PrinterError:
        known = None      # not reachable, or not allowed yet: the window asks
    if known is False:
        return ("skip", "no multiACE at " + base)
    name = os.path.basename(str(ctx.output_name or "")) or "print.gcode"
    if not name.lower().endswith((".gcode", ".gco", ".g")):
        name += ".gcode"
    return run_window(ctx, printer, path, name, known=known, ui=ui,
                      make_printer=make_printer, processed=processed)


if orca is not None:
    class MultiAceSend(orca.slicing.SlicingPipelineCapabilityBase):
        def get_name(self):
            return SEND_NAME

        def execute(self, ctx):
            if ctx.step != orca.slicing.Step.psGCodePostProcess:
                return orca.ExecutionResult.skipped()
            try:
                kind, text = send_step(ctx)
            except Exception as exc:          # never send a half-done file
                kind, text = "stop", "multiACE: %s" % exc
            if kind == "skip":
                return orca.ExecutionResult.skipped(text)
            if kind == "ok":
                return orca.ExecutionResult.success(text)
            return orca.ExecutionResult.failure(
                orca.PluginResult.FatalError, text)

    _capabilities = [MultiAceSend]

    if hasattr(getattr(orca, "pages", None), "PagesPluginCapabilityBase"):
        class MultiAcePage(orca.pages.PagesPluginCapabilityBase):
            def get_name(self):
                return PAGE_NAME

            def get_icon(self):
                return ""

            def get_ui(self):
                return PAGE_HTML

            def on_message(self, message):
                if isinstance(message, dict) and \
                        message.get("action") == "ready":
                    url = _profile_base() or _last_base["url"]
                    if url:
                        self.post_message({"type": "url", "url": url})

        _capabilities.append(MultiAcePage)

    if hasattr(getattr(orca, "script", None), "ScriptPluginCapabilityBase"):
        class MultiAceOptions(orca.script.ScriptPluginCapabilityBase):
            """Plugins > "multiACE+ - options": the plugin's options window.
            Loaded with the plugin, it also starts the send-step watch and
            opens the options once after the first install."""

            def get_name(self):
                return "multiACE+ - options"

            def on_load(self):
                _STEP_WATCH.start()
                if not load_settings().get("seen_options"):
                    try:
                        _OPTIONS.open()
                    except Exception:
                        pass

            def on_unload(self):
                _STEP_WATCH.close()

            def execute(self):
                try:
                    _OPTIONS.open()
                except Exception as exc:
                    text = "multiACE+ options: %s" % exc
                    return orca.ExecutionResult.failure(
                        orca.PluginResult.FatalError, text)
                return orca.ExecutionResult.success("multiACE+ options")

        _capabilities.append(MultiAceOptions)

    @orca.plugin
    class MultiAcePlugin(orca.base):
        def register_capabilities(self):
            for cap in _capabilities:
                orca.register_capability(cap)
