"""
multiACE Web - FastAPI backend.

Serves the REST + WebSocket API consumed by both the bundled Vue/CDN
frontend and any future mobile app. Auth is delegated to nginx
(auth_request /auth_check → Moonraker /access/user), so this service
trusts every request that reaches it.

Environment variables:
  MOONRAKER_URL          default http://127.0.0.1:7125
  MULTIACE_CONFIG_DIR    printer_data/config directory
  MULTIACE_PRINTER_DATA  printer data root
  MULTIACE_CFG_PATH      legacy explicit config-file override
  MULTIACE_POST_PROCESS_SCRIPT  override path to post_process_virtual_toolheads.py
  MULTIACE_FRONTEND_DIR  default ../frontend (relative to this file)
  MULTIACE_MANAGED       set to 1 when the platform owns installation/updates
  MULTIACE_MANAGED_MARKER durable neutral managed-install marker path
  MULTIACE_WEB_VERSION   default "0.1.0"
"""
from __future__ import annotations

import ast
import hashlib
import html
import asyncio
import json
import logging
import os
import re
import shutil
import sys
import time
import urllib.parse
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Optional

import websockets

_trace = logging.getLogger("multiace")
_trace.setLevel(logging.INFO)
if not _trace.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("[multiace] %(message)s"))
    _trace.addHandler(_h)
    _trace.propagate = False

import httpx
from fastapi import FastAPI, File, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from pydantic import BaseModel

import preflight_core
from i18n_path import resolve_i18n_dir

MOONRAKER_URL = os.environ.get("MOONRAKER_URL", "http://127.0.0.1:7125")

#: Dev/demo mode: serve fixtures instead of talking to Moonraker, so the
#: web UI can be worked on and reviewed without a printer.
MOCK_MODE = os.environ.get("MULTIACE_MOCK_MODE", "").strip().lower() in (
    "1", "true", "yes", "on")
MOCK_DATA_DIR = os.environ.get(
    "MULTIACE_MOCK_DIR",
    str(Path(__file__).resolve().parents[3] / "tests" / "fixtures"),
)
#: Which fixture under MOCK_DATA_DIR is served as /api/state. Point it at
#: mock_state_head.json to develop against a head-mode printer.
MOCK_STATE_FILE = os.environ.get("MULTIACE_MOCK_STATE_FILE", "mock_state.json")


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in (
        "1", "true", "yes", "on")


MULTIACE_MANAGED_MARKER = os.environ.get(
    "MULTIACE_MANAGED_MARKER", "").strip() or os.path.join(
        os.environ.get("MULTIACE_CONFIG_DIR", "/home/lava/printer_data/config"),
        "extended", "multiace", ".multiace-managed")
MULTIACE_MANAGED = (
    _env_flag("MULTIACE_MANAGED")
    or os.path.exists(MULTIACE_MANAGED_MARKER))


def _user_paths(rel: str) -> list[str]:
    """Ordered candidates for a path under the Klipper user's home.

    The U1 location stays FIRST, so nothing about a Snapmaker changes; the
    home of whoever runs the service is appended for a generic Klipper host,
    where there is no 'lava' user. Every caller keeps
    its own further candidates after these."""
    out = ["/home/lava/" + rel]
    home = os.path.expanduser("~")
    if home and home not in ("/", "/home/lava"):
        out.append(os.path.join(home, rel))
    return out


def _first_existing(candidates: list[str]) -> str:
    """First candidate that exists, else the first one - so an install that
    is simply missing still reports the path it was looked for under."""
    for cand in candidates:
        if os.path.exists(cand):
            return cand
    return candidates[0]


# These two roots are the shared host-path contract. Keep fallback discovery
# for standalone installs, but let managed platforms supply canonical paths.
_CONFIG_DIR_ENV = os.environ.get("MULTIACE_CONFIG_DIR", "").strip()
_PRINTER_DATA_ENV = os.environ.get("MULTIACE_PRINTER_DATA", "").strip()
if _PRINTER_DATA_ENV:
    MULTIACE_PRINTER_DATA = os.path.abspath(_PRINTER_DATA_ENV)
elif _CONFIG_DIR_ENV:
    MULTIACE_PRINTER_DATA = os.path.dirname(os.path.abspath(_CONFIG_DIR_ENV))
else:
    MULTIACE_PRINTER_DATA = _first_existing(_user_paths("printer_data"))
_CFG_DIR = os.path.abspath(_CONFIG_DIR_ENV) if _CONFIG_DIR_ENV else os.path.join(
    MULTIACE_PRINTER_DATA, "config")
_CFG_EXT_DIR = os.path.join(_CFG_DIR, "extended")

def _resolve_cfg_path() -> str:
    env_path = os.environ.get("MULTIACE_CFG_PATH")
    if env_path:
        return env_path
    
    candidates = [
        os.path.join(_CFG_EXT_DIR, "ace.cfg"),
        os.path.join(_CFG_DIR, "ace.cfg"),
    ]
    return _first_existing(candidates)

MULTIACE_CFG_PATH = _resolve_cfg_path()
# multiACE's own runtime data (print history, swap calibration), written by
# ace.py and read here.
MULTIACE_DATA_DIR = os.environ.get(
    "MULTIACE_DATA_DIR", os.path.join(MULTIACE_PRINTER_DATA, "multiace"))
SNAPSHOT_DIR = os.environ.get(
    "MULTIACE_SNAPSHOT_DIR",
    os.path.join(_CFG_EXT_DIR, "multiace", "filament_snapshots"),
)
OVERRIDE_FILE = os.environ.get(
    "MULTIACE_OVERRIDE_FILE",
    os.path.join(_CFG_EXT_DIR, "multiace", "slot_overrides.json"),
)
# Firmware filament database (Snapmaker's filament_parameters.py). This is the
# single source of truth for selectable materials + their subtypes; the web
# dropdown is built from it. We parse the module's FILAMENT_PARA_CFG_DEFAULT
# literal with ast (no import - the module needs a Klipper printer object) and
# only read the dict KEYS, never the values (which reference module constants).
FILAMENT_PARAMS_PATHS = tuple(
    os.environ.get(
        "MULTIACE_FILAMENT_PARAMS",
        ":".join(
            _user_paths("klipper/klippy/extras/filament_parameters.py")
            + ["/home/printer_data/klipper/klippy/extras/"
               "filament_parameters.py",
               "/usr/share/klipper/klippy/extras/filament_parameters.py"]
        ),
    ).split(":")
)
# Keys in FILAMENT_PARA_CFG_DEFAULT that are NOT materials.
_FIL_DB_META_KEYS = {
    "version", "hard_filaments_max_flow_k", "soft_filaments_max_flow_k",
}
# Fallback list if the firmware DB can't be read (e.g. unusual install path).
# Kept so the UI is never empty; the firmware DB supersedes it when present.
DEFAULT_MATERIALS = [
    "PLA", "PLA-CF",
    "PETG", "PETG-CF", "PETG-HF",
    "ABS", "ASA",
    "TPU",
    "PA", "PA-CF", "PA-GF", "PA6-CF", "PA6-GF",
    "PC", "PC-ABS",
    "PVA",
]
I18N_DIR = str(resolve_i18n_dir(__file__))
SCREEN_PROBE_URL = os.environ.get("SCREEN_PROBE_URL", "http://127.0.0.1:8092/snapshot")

# 0003 mitigation: ace.py (the Klipper module) touches this tmpfs flag on
# every homing/probe move. While the flag is fresh we pause our periodic
# Moonraker polling so the web's I/O load doesn't evict klippy code pages
# during the ~50ms homing-probe window (which made toolhead e3 miss the
# trsync window -> "Communication timeout during homing" on eMMC-overlay
# SSH installs). TTL covers the gap between consecutive bed-mesh probe
# points; a stale flag (klippy crashed mid-home) is ignored after it.
HOMING_FLAG_PATH = os.environ.get(
    "MULTIACE_HOMING_FLAG", "/tmp/multiace_homing_active")
HOMING_GATE_TTL = float(os.environ.get("MULTIACE_HOMING_GATE_TTL", "2.0"))

def _homing_active() -> bool:
    """True if ace.py signalled an in-progress homing/probe move recently
    (flag mtime within TTL). Best-effort; any error -> not gating."""
    try:
        age = time.time() - os.path.getmtime(HOMING_FLAG_PATH)
    except OSError:
        return False
    return 0.0 <= age < HOMING_GATE_TTL

# Last-good status cache for the homing gate. _query_state() hits Moonraker,
# which is the I/O path that competes with klippy's homing-probe window. When
# the flag is set we serve the most recent cached result instead of hitting
# Moonraker; if there is no cache yet we briefly wait for the window to close
# (capped) and only then fall through to a real query.
_LAST_STATUS: dict = {}
_LAST_STATUS_TS: float = 0.0
_STATUS_CACHE_TTL = float(os.environ.get("MULTIACE_STATUS_CACHE_TTL", "5.0"))
_GATE_WAIT_MAX = float(os.environ.get("MULTIACE_GATE_WAIT_MAX", "0.5"))

async def _query_state_gated() -> dict:
    """Homing-gated wrapper around _query_state. Serves the last cached
    status during a homing window so on-demand HTTP routes don't add
    Moonraker poll load while the multi-MCU homing-probe is running."""
    global _LAST_STATUS, _LAST_STATUS_TS
    now = time.time()
    if _homing_active():
        if _LAST_STATUS and (now - _LAST_STATUS_TS) <= _STATUS_CACHE_TTL:
            return _LAST_STATUS
        # No usable cache - wait briefly for the homing window to close.
        deadline = now + _GATE_WAIT_MAX
        while _homing_active() and time.time() < deadline:
            await asyncio.sleep(0.05)
    status = await _query_state()
    _LAST_STATUS = status
    _LAST_STATUS_TS = time.time()
    return status

PLUGIN_PORT_RANGE = os.environ.get("MULTIACE_PLUGIN_PORTS", "8089-8098")
PLUGIN_DISCOVERY_TTL = float(os.environ.get("MULTIACE_PLUGIN_TTL", "30"))
DEFAULT_FRONTEND = str((Path(__file__).resolve().parent.parent / "frontend"))
FRONTEND_DIR = os.environ.get("MULTIACE_FRONTEND_DIR", DEFAULT_FRONTEND)
def _resolve_version() -> str:
    v = os.environ.get("MULTIACE_WEB_VERSION", "")
    if v:
        return v
    for path in (_user_paths("klipper/klippy/extras/ace.py")
                 + ["/home/printer_data/klipper/klippy/extras/ace.py",
                    "/usr/share/klipper/klippy/extras/ace.py"]):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                head = f.read(4096)
        except OSError:
            continue
        m_ver = re.search(r'^MULTIACE_VERSION\s*=\s*["\']([^"\']+)["\']',
                          head, re.MULTILINE)
        m_tag = re.search(r'^MULTIACE_BUILD_TAG\s*=\s*["\']([^"\']+)["\']',
                          head, re.MULTILINE)
        if m_ver:
            return ('%s+%s' % (m_ver.group(1), m_tag.group(1))
                    if m_tag else m_ver.group(1))
    return "0.2.0"


VERSION = _resolve_version()

ACE_OBJECTS = [
    "ace",
    "filament_feed left",
    "filament_feed right",
    "save_variables",
    "print_task_config",
    "print_stats",
    "idle_timeout",
    # optional background-swap module; an unregistered object queries as {}
    "ace_bg_swap",
    # optional per-material tip-forming module (same {} semantics)
    "ace_tipform",
]

def _slot_state_name(v: Any) -> str:
    if v is None:
        return "unknown"
    return {
        0: "empty", 1: "ready", 2: "loading", 3: "unloading",
        4: "error", 5: "feeding", 6: "assist",
    }.get(v, str(v))

def _resolve_head_source(src: Any) -> tuple[int | None, int | None]:
    """head_source[toolhead] can be null, an int (slot, device implied),
    a list [device, slot] or a dict with 'ace_index'+'slot' keys (the
    shape ace.py emits at LOAD_HEAD time)."""
    if src is None:
        return (None, None)
    if isinstance(src, int):
        return (None, src)
    if isinstance(src, (list, tuple)) and len(src) >= 2:
        return (src[0], src[1])
    if isinstance(src, dict):

        d = src["ace_index"] if "ace_index" in src else src.get("device")
        return (d, src.get("slot"))
    return (None, None)

def _color_to_hex(c: Any, declared: bool = False) -> str | None:
    """[r,g,b] (0-255) -> '#rrggbb', or None for missing.

    All-zero is ambiguous: an EMPTY slot reports (0,0,0), a tag may
    declare black. Stock's discriminator (ace._device_color_hex) decides
    by the TYPE: with a declared type the zeros are the tag's black and are
    kept, without one they mean "nothing known". Callers pass
    declared=bool(type); dropping every (0,0,0) showed a black tag grey."""
    if not isinstance(c, (list, tuple)) or len(c) < 3:
        return None
    r, g, b = int(c[0]), int(c[1]), int(c[2])
    if r == 0 and g == 0 and b == 0 and not declared:
        return None
    return f"#{r:02x}{g:02x}{b:02x}"

def _int_or(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _tag_read_possible(a: dict, caps: dict | None = None) -> bool:
    """Tag READ possible on this unit. From the capability block when the
    engine sends one (ACE2-Open tunnel or a probed Gen-1 tunnel); an unprobed
    Gen-1 community-firmware unit still shows the button until its probe
    says no. Without caps the firmware-string rules of older engines."""
    avail = (a.get("tag_tunnel") or {}).get("available")
    if caps is not None:
        if (caps.get("rc522_tunnel") or caps.get("gen1_tunnel")
                or caps.get("host_tag_session")):
            return True
        if avail is not None:
            return bool(avail)
        return caps.get("community_fw") == "gen1_cfw"
    fw = str(a.get("firmware", "") or "").strip().upper()
    if fw.endswith("O"):
        return True
    if avail is not None:
        return bool(avail)
    return fw.startswith("CV")


_FLASH_ENGINE_BY_PROTOCOL = {"v1": "iap_v1", "v2": "ota_v2"}


def _unit_caps(a: dict) -> dict | None:
    """The engine's capability block of a CONNECTED unit, else None (older
    ace.py, or a unit whose record is the empty NO_CAPS while disconnected -
    the firmware-string rules then describe it as before)."""
    caps = a.get("caps")
    if isinstance(caps, dict) and a.get("connected"):
        return caps
    return None


def _community_fw_kind(fw):
    """Same rule as ace._community_fw_kind, for status from an older ace.py."""
    fw = str(fw or "").strip().upper()
    if not fw:
        return ""
    if fw.endswith("O"):
        return "ace2_open"
    if fw.startswith("CV"):
        return "gen1_cfw"
    return ""


def _parse_state(status: dict) -> dict:
    """
    Translate the raw multi-object status block into the dashboard schema.

    With ace.py's extended get_status() we now have aces[] with per-ACE
    per-slot detail (RFID, material, brand, colour). The toolheads table
    is enriched from filament_feed left/right + head_source, and we add
    a wiring[] list that shows only loaded source→toolhead links for the
    SVG diagram.
    """

    _reload_overrides_if_changed()

    ace = status.get("ace", {}) or {}
    fl = status.get("filament_feed left",  {}) or {}
    fr = status.get("filament_feed right", {}) or {}
    bg = status.get("ace_bg_swap", {}) or {}
    tf = status.get("ace_tipform", {}) or {}
    # Opt-in (default OFF = the old behaviour: a slot that stays empty drops
    # its hand-set label). An older ace.py has no field -> off.
    remember_filament = bool(ace.get("remember_filament", False))

    device_count = int(ace.get("device_count", 1))
    active_device = int(ace.get("active_device", 0))
    head_source = ace.get("head_source", {}) or {}
    head_manual = ace.get("head_manual", {}) or {}
    head_feeder = ace.get("head_feeder", {}) or {}
    # Reader-resolved spool id per non-ACE head (SpoolLink stamped it from
    # the feeder reader's card UID; Moonraker counts that spool). Rendered
    # as the SL badge on the feeder tile - per-head counting authority.
    head_reader = ace.get("head_reader_spool", {}) or {}
    raw_aces = ace.get("aces", []) or []

    ptc = status.get("print_task_config", {}) or {}
    ptc_types  = ptc.get("filament_type", []) or []
    ptc_subs   = ptc.get("filament_sub_type", []) or []
    ptc_vendors = ptc.get("filament_vendor", []) or []
    ptc_rgbas  = ptc.get("filament_color_rgba", []) or []

    def _ptc_at(n: int) -> dict | None:
        if not (n < len(ptc_types) and n < len(ptc_rgbas)):
            return None
        mat = (ptc_types[n] or "").strip()
        rgba = (ptc_rgbas[n] or "").strip()
        if not mat and not rgba:
            return None

        if mat in ("", "NONE") and rgba in ("", "00000000", "000000FF"):
            return None
        color_hex = None
        if rgba and len(rgba) >= 6 and rgba.upper() != "00000000":
            color_hex = "#" + rgba[:6].lower()
        sub = (ptc_subs[n] or "").strip() if n < len(ptc_subs) else ""
        vendor = (ptc_vendors[n] or "").strip() if n < len(ptc_vendors) else ""
        return {
            "material": mat if mat != "NONE" else "",
            # Same stock placeholder as material/vendor: print_task_config
            # initialises every field with the string "NONE", so the subtype
            # needs the same filter as material and vendor.
            "sku":      sub if sub != "NONE" else "",
            "brand":    vendor if vendor != "NONE" else "",
            "color":    color_hex,
        }

    SLOT_COUNT = 4
    by_idx = {a.get("idx", n): a for n, a in enumerate(raw_aces) if isinstance(a, dict)}

    def _head_in_op(t: int) -> bool:

        feed = (fl if t < 2 else fr).get(
            f"extruder{t}" if t > 0 else "extruder0", {}) or {}
        cs = (feed.get("channel_state") or "")
        if cs and not (cs.endswith("_finish") or cs.endswith("_fail")
                       or cs in ("wait_insert", "inited", "test")):
            if (cs.startswith("load_") or cs.startswith("unload_")
                    or cs.startswith("preload_") or cs.startswith("manual_sta_")):
                return True
        src = head_source.get(str(t)) or head_source.get(t)
        if isinstance(src, dict):
            # A half-written capture still means "operation running". The
            # test is on TYPE only: the colour used to count 000000 as
            # incomplete, which pinned a head whose spool is genuinely
            # black as permanently in-op (buttons disabled). '' is the
            # only "unknown" colour since ace._device_color_hex.
            if not (src.get("type") or "").strip():
                return True
        return False

    def _head_has_filament(t: int):
        feed = (fl if t < 2 else fr).get(
            f"extruder{t}" if t > 0 else "extruder0", {}) or {}
        return feed.get("filament_at_extruder")

    loaded_by_source: dict[tuple[int, int], int] = {}
    for t_key, src in (head_source or {}).items():
        d_l, sl_l = _resolve_head_source(src)
        if d_l is None or sl_l is None:
            continue
        try:
            t_idx = int(t_key)
        except (TypeError, ValueError):
            continue
        if _head_in_op(t_idx):
            continue
        # head_source survives a RUNOUT on purpose (the reload needs the
        # slot, and FA re-arms from it on resume) - it is cleared only by a
        # VERIFIED unload. So it alone does not prove the head still holds
        # filament, and using it alone made an emptied slot claim it still
        # feeds a head: after a runout the slot's label kept coming from
        # that head's print_task_config ("Job"), which then described the
        # spool that had just run out - and kept describing it after a
        # fresh spool went in. Sensor truth decides, same rule the load
        # buttons already use; None (sensor unknown/offline) stays
        # permissive so this can only ever remove a wrong claim.
        if _head_has_filament(t_idx) is False:
            continue
        loaded_by_source[(int(d_l), int(sl_l))] = t_idx

    aces_out: list[dict] = []
    overrides_dirty = False
    for i in range(device_count):
        a = by_idx.get(i, {})
        gate_status = a.get("gate_status") or (
            ace.get("gate_status", []) if i == active_device else []
        )
        ace_slots = a.get("slots", []) or []
        slots_by_idx = {s.get("index", n): s for n, s in enumerate(ace_slots)}
        # A unit without a presence sensor (caps.presence_sensor False) has
        # no gate truth; its lanes render "no sensor" and are not loadable
        # from the web nor preflight targets. V1/V2 both have the gate.
        _caps_here = _unit_caps(a)
        _no_sensor = bool(_caps_here) and _caps_here.get("presence_sensor") is False
        slots_out = []
        for s in range(SLOT_COUNT):
            sd = slots_by_idx.get(s, {}) or {}
            gate = gate_status[s] if s < len(gate_status) else None
            raw_status = sd.get("status", "") or ""

            is_empty = (
                gate == 0
                or raw_status.startswith("empty")
                or (raw_status == "" and gate is None)
            )

            # An override dies with its spool: a CONFIRMED gate==0 (never the
            # 'empty1' default status) drops the label, else a hand-pulled
            # spool keeps showing the old material/colour. A new RFID spool
            # brings its own identity and an undeclared one gets declared by
            # hand. Quad replenish gets its want-side from the head_source
            # capture inheritance (_inherit_prev_capture), not from a label
            # outliving the spool.
            if gate == 0:
                _now = time.time()
                _pending = _eject_pending_since.get((i, s))
                if _pending is None:
                    _eject_pending_since[(i, s)] = _now
                elif _now - _pending >= EJECT_DEBOUNCE_S:
                    if not remember_filament and _drop_override_if_present(i, s):
                        overrides_dirty = True
                    if remember_filament:
                        # the kept label's spool is gone: a tagged spool
                        # read here next is a refill (see below)
                        _kept_slot_emptied.add((i, s))
                    _eject_pending_since.pop((i, s), None)
            else:
                _eject_pending_since.pop((i, s), None)
            rfid_status = sd.get("rfid", 0)
            # "Remember last filament" only: a chip read wins over the kept
            # label when the slot was seen EMPTY since (a refill with a
            # tagged spool, which would otherwise be shadowed by the old
            # label). Not on any 0 -> 2 change: after a backend restart or a
            # unit reconnect the first read of an unchanged spool looks like
            # one, and would drop a label the user set by hand to correct
            # the chip. Off: gate == 0 already dropped the label.
            if (remember_filament and rfid_status == 2
                    and _last_rfid_status.get((i, s)) != 2
                    and (i, s) in _kept_slot_emptied):
                _kept_slot_emptied.discard((i, s))
                if _drop_override_if_present(i, s):
                    overrides_dirty = True
            _last_rfid_status[(i, s)] = rfid_status
            rfid_data = None
            if rfid_status == 2:
                rfid_data = {
                    "material": sd.get("material", "") or sd.get("type", ""),
                    "brand":    sd.get("brand", ""),
                    "sku":      sd.get("sku", ""),
                    "subtype":  sd.get("subtype", ""),
                    "color":    _color_to_hex(
                        sd.get("color"),
                        declared=bool((sd.get("material", "")
                                       or sd.get("type", "")).strip())),
                }

            override = _override_for(i, s)
            loaded_t = loaded_by_source.get((i, s))
            # Identity precedence: Override > RFID > (only if loaded into a
            # head) job config > none. `source` exposes provenance to the UI
            # badge.
            if override is not None:
                ptc_overlay = {
                    "material": override.get("material", ""),
                    # subtype rides in the dedicated 'subtype' field (below);
                    # don't also stuff it into sku or the card shows it twice.
                    "sku":      "",
                    "brand":    override.get("brand", ""),
                    "color":    override.get("color") or None,
                }
                source = "override"
            elif rfid_data is not None and not is_empty:
                ptc_overlay = {
                    "material": rfid_data["material"],
                    "sku":      rfid_data["sku"],
                    "brand":    rfid_data["brand"],
                    "color":    rfid_data["color"],
                }
                source = "rfid"
            elif loaded_t is not None:
                ptc_overlay = _ptc_at(loaded_t)
                source = "derived" if ptc_overlay is not None else None
            else:
                ptc_overlay = None
                source = None

            # Sub-type to display (e.g. RFID 'PLA Glow' -> material 'PLA',
            # subtype 'Glow'). Same precedence as the identity above.
            if override is not None:
                disp_subtype = (override.get("subtype") or "").strip()
            elif rfid_data is not None and not is_empty:
                disp_subtype = (sd.get("subtype") or "").strip()
            elif loaded_t is not None and loaded_t < len(ptc_subs):
                disp_subtype = (ptc_subs[loaded_t] or "").strip()
            else:
                disp_subtype = ""

            if is_empty and ptc_overlay is None:
                slots_out.append({
                    "idx":       s,
                    "state":     "nosensor" if _no_sensor else "empty",
                    "raw":       gate,
                    "status":    raw_status,
                    "rfid":      0,
                    "material":  "",
                    "brand":     "",
                    "sku":       "",
                    "subtype":   "",
                    "color":     None,
                    "color_rgb": None,
                    "uid":       "",
                    "tag_format": "",
                    "ident_src": "",
                    "rfid_data": rfid_data,
                    "source":    "empty",
                })
            else:

                if ptc_overlay is not None:
                    slots_out.append({
                        "idx":       s,
                        "state":     ("nosensor" if _no_sensor
                                      else "ready" if not is_empty else "empty"),
                        "raw":       gate,
                        "status":    raw_status,
                        "rfid":      rfid_status,
                        "material":  ptc_overlay["material"],
                        "brand":     ptc_overlay["brand"],
                        "sku":       ptc_overlay["sku"],
                        "subtype":   disp_subtype,
                        "color":     ptc_overlay["color"],
                        "color_rgb": None,
                        # Same two fields as the no-identity branch below:
                        # a slot WITH an identity (RFID/override/spool)
                        # took this branch and lost uid + tag_format -
                        # MIFARE (no identity) showed its format, an
                        # OpenSpool/Anycubic tag showed none.
                        "uid":       (sd.get("uid") or ""),
                        "tag_format": (sd.get("tag_format") or ""),
                        # 'spool': the card carries no identity, Klipper
                        # filled it from the bound spool (table data).
                        "ident_src": (sd.get("ident_src") or ""),
                        "rfid_data": rfid_data,
                        "source":    source,
                    })
                else:
                    slots_out.append({
                        "idx":       s,
                        "state":     ("nosensor" if _no_sensor
                                      else _slot_state_name(gate)),
                        "raw":       gate,
                        "status":    raw_status,
                        "rfid":      rfid_status,
                        "material":  sd.get("material", "") or sd.get("type", ""),
                        "brand":     sd.get("brand", ""),
                        "sku":       sd.get("sku", ""),
                        "subtype":   disp_subtype,
                        "color":     _color_to_hex(
                            sd.get("color"),
                            declared=bool((sd.get("material", "")
                                           or sd.get("type", "")).strip())),
                        "color_rgb": sd.get("color"),
                        # Card UID of the last host read (also for a
                        # UID-only read without identity) - seeds a new
                        # spool's sku from the picker.
                        "uid":       (sd.get("uid") or ""),
                        # anycubic / openspool / mifare / unknown
                        "tag_format": (sd.get("tag_format") or ""),
                        "ident_src": (sd.get("ident_src") or ""),
                        "rfid_data": rfid_data,
                        "source":    source,
                    })
        caps = _unit_caps(a)
        proto_l = str(a.get("protocol", "") or "").lower()
        aces_out.append({
            "idx":          i,
            "connected":    a.get("connected"),
            # Last connect failure (Klipper, since 1.20b), e.g.
            # "[Errno 13] Permission denied"; '' when none or older ace.py.
            "connect_error": a.get("connect_error") or "",
            "protocol":     a.get("protocol", ""),
            # Unit kind + capability block (engine, additive since 1.30b).
            # Every flag below reads caps when present and falls back to
            # the protocol/firmware rules of older engines; a V1/V2 unit
            # renders identically either way (tests/unit/test_web_golden.py).
            "kind":         a.get("kind") or a.get("protocol", ""),
            "caps":         caps,
            # D4 unit places (engine, additive since 1.30b): the saved place
            # this index holds and its free display name ('' = none).
            "unit_place":   a.get("unit_place", i),
            "unit_name":    str(a.get("unit_name") or ""),
            # D11: the unit key filed at this place and whether a unit is
            # on the bus for it (older ace.py: no field -> present).
            "unit_key":     str(a.get("unit_key") or ""),
            "unit_present": bool(a.get("unit_present", True)),
            "unit_removed": bool(a.get("unit_removed", False)),
            "presence_sensor": (bool(caps.get("presence_sensor", True))
                                if caps else True),
            "flash_engine": (str(caps.get("flash_engine") or "") if caps
                             else _FLASH_ENGINE_BY_PROTOCOL.get(proto_l, "")),
            "has_dryer":    (bool(caps.get("has_dryer")) if caps
                             else proto_l in ("v1", "v2")),
            "has_decoder":  (bool(caps.get("has_decoder")) if caps
                             else proto_l == "v2"),
            "has_humidity": (bool(caps.get("has_humidity")) if caps
                             else proto_l == "v2"),
            "model":        a.get("model", ""),
            "firmware":     a.get("firmware", ""),
            # ACE2-Open firmware (Simon-CR): the RC522 tunnel, where tag
            # read/write live. caps.rc522_tunnel, or the string rule (ends
            # in the letter O, V1.1.3O) for an older engine.
            "open_fw":      (bool(caps.get("rc522_tunnel")) if caps else
                             str(a.get("firmware", "") or "").strip().upper().endswith("O")),
            # Tag READ possible on this unit: ACE2-Open, or an ACE Pro on
            # community firmware (CV...). The tunnel probe runs on the first
            # read, so an unprobed CV unit shows the button; a failed probe
            # (available False) hides it again.
            "tag_read":     _tag_read_possible(a, caps),
            # Display-only badge: 'ace2_open' | 'gen1_cfw' | ''. Klipper sends
            # it since 1.20b; derived here from the firmware string for an
            # older ace.py (same rules).
            "community_fw": (a.get("community_fw")
                             if a.get("community_fw") is not None
                             else _community_fw_kind(a.get("firmware", ""))),
            "status":       a.get("status"),
            "temp":         a.get("temp"),

            "humidity":     a.get("humidity"),
            # Pushed external humidity (Klipper ACE_SET_HUMIDITY): last
            # value, age, freshness, source and whether it drives a running
            # cycle. 'humidity' above stays the DEVICE's own sensor value;
            # 'humidity_effective' is what control actually uses. Additive -
            # an older Klipper just yields None/False here.
            "external_humidity": a.get("external_humidity"),
            "external_humidity_age": a.get("external_humidity_age"),
            "external_humidity_fresh": bool(a.get("external_humidity_fresh")),
            "external_humidity_cycle": bool(a.get("external_humidity_cycle")),
            "humidity_source": a.get("humidity_source"),
            "humidity_effective": a.get("humidity_effective"),
            "auto_dry":     a.get("auto_dry"),
            "auto_dry_running": bool(a.get("auto_dry_running")),
            "dryer":        a.get("dryer_status") or {},
            "feed_assist":  a.get("feed_assist", -1),
            # For the ACE 2 OTA updater: which device node to open once the
            # port is released, and whether the release hold is active.
            # _parse_state REBUILDS this dict field by field, so a field
            # added to Klipper's get_status does not exist here until it is
            # passed through explicitly.
            "serial_path":  a.get("serial_path", ""),
            # ACE 2 daisy chain (v2_chain): a unit on a chain bus has the
            # virtual path '<cable>@<uid>', no device node. It cannot be
            # flashed from here; chain_units = units sharing its cable.
            "chained":      "@" in str(a.get("serial_path", "") or ""),
            "chain_units":  0,
            "fw_hold":      bool(a.get("fw_hold")),
            "slots":        slots_out,
        })

    _cables: dict = {}
    for _a in aces_out:
        if _a.get("chained"):
            _c = str(_a.get("serial_path") or "").rpartition("@")[0]
            _cables[_c] = _cables.get(_c, 0) + 1
    for _a in aces_out:
        if _a.get("chained"):
            _a["chain_units"] = _cables.get(
                str(_a.get("serial_path") or "").rpartition("@")[0], 0)

    if overrides_dirty:
        _save_overrides_to_disk()

    toolheads = []
    wiring = []
    for t in range(4):
        ext_key = f"extruder{t}" if t > 0 else "extruder0"
        feed = (fl if t < 2 else fr).get(ext_key, {}) or {}

        _src_raw = head_source.get(str(t)) or head_source.get(t)
        d_explicit, sl_explicit = _resolve_head_source(_src_raw)
        # ace.py keeps head_source on a FAILED load (the retry-unload needs the
        # slot) but stamps load_failed=True. Surface it so the UI can render
        # "load failed" instead of "loaded" and allow a direct retry.
        load_failed = bool(isinstance(_src_raw, dict)
                           and _src_raw.get("load_failed"))
        loaded = bool(feed.get("filament_detected"))
        color = None
        material = ""
        subtype = ""
        sku = ""
        brand = ""
        source = None
        ace_field = None
        slot_field = None
        if d_explicit is not None and sl_explicit is not None:
            ace_field = d_explicit
            slot_field = sl_explicit
            if 0 <= d_explicit < len(aces_out):
                slots_arr = aces_out[d_explicit]["slots"]
                if 0 <= sl_explicit < len(slots_arr):
                    slot_obj = slots_arr[sl_explicit]
                    color = slot_obj.get("color")
                    material = slot_obj.get("material", "")
                    # Display the resolved SUBTYPE (override>rfid>derived), not
                    # the raw spool SKU - the toolhead card was showing e.g.
                    # 'AHPLBK-101' as if it were a subtype. sku stays available
                    # for matching but is no longer the displayed sub-line.
                    subtype = slot_obj.get("subtype", "")
                    sku = slot_obj.get("sku", "")
                    source = slot_obj.get("source")
        is_manual = bool(head_manual.get(str(t), head_manual.get(t, False)))
        # head mode: each head is individually ACE or a stock feeder
        # (head_feeder flag). A feeder head has no ACE source - render it like a
        # manual head (identity from print_task_config, no ACE/slot wiring),
        # just flagged "feeder".
        op_mode = ace.get("mode", "multi")
        is_feeder = (op_mode == "head"
                     and bool(head_feeder.get(str(t), head_feeder.get(t, False)))
                     and not is_manual)
        if is_manual or is_feeder:
            # Manual/TPU or feeder head: never show an ACE/slot mapping (even a
            # stale head_source a pre-fix display load may have stamped on).
            # Show the filament the user set at the display (print_task_config).
            # Also drop d_explicit/sl_explicit so the wiring SVG (built from
            # them below) draws no ACE->head line.
            d_explicit = sl_explicit = None
            ace_field = slot_field = None
            color = None
            material = subtype = sku = brand = ""
            source = None
            ptc_id = _ptc_at(t)
            if ptc_id:
                material = ptc_id.get("material", "") or ""
                color = ptc_id.get("color")
                subtype = ptc_id.get("sku", "") or ""
                brand = ptc_id.get("brand", "") or ""
        toolheads.append({
            "idx":                t,
            "name":               f"T{t}",
            "ace":                ace_field,
            "slot":               slot_field,
            "filament_detected":  feed.get("filament_detected"),
            "filament_in_ace":      feed.get("filament_in_ace"),
            "filament_in_toolhead": feed.get("filament_in_toolhead"),
            "filament_at_extruder": feed.get("filament_at_extruder"),
            "channel_state":      feed.get("channel_state"),
            "channel_error":      feed.get("channel_error"),
            "module_exist":       feed.get("module_exist"),
            "color":              color,
            "material":           material,
            "subtype":            subtype,
            "sku":                sku,
            "brand":              brand,
            "head_source_known":  (d_explicit is not None) and not is_manual and not is_feeder,
            "load_failed":        load_failed and not is_manual and not is_feeder,
            "manual":             is_manual,
            "feeder":             is_feeder,
            "reader_spool_id":    (int(head_reader.get(str(t),
                                                       head_reader.get(t, 0))
                                       or 0)
                                   if (is_manual or is_feeder) else 0),
            "source":             source,
        })

        if d_explicit is not None and sl_explicit is not None:
            wiring.append({
                "ace": d_explicit, "slot": sl_explicit, "toolhead": t,
                "color": color, "material": material,
            })

    sv = status.get("save_variables", {})
    sv_vars = sv.get("variables", {}) if isinstance(sv, dict) else {}
    mode = sv_vars.get("ace__mode", "normal")

    ps = status.get("print_stats", {}) or {}
    it = status.get("idle_timeout", {}) or {}
    ps_state = (ps.get("state") or "").lower()
    if ps_state in ("printing", "paused", "complete", "error"):

        printer_state = ps_state
    else:

        raw_it = (it.get("state") or "Idle").lower()
        printer_state = "busy" if raw_it == "printing" else raw_it
    language = sv_vars.get("ace__language", os.environ.get("MULTIACE_LANGUAGE", "en"))
    idx_base = _read_display_index_base()
    return {
        'calibration':        ace.get('calibration') or {'state': 'idle'},
        "unload_all_active":  bool(ace.get("unload_all_active", False)),
        "ace_status":         ace.get("status"),
        "ace_temp":           ace.get("temp"),
        "printer_state":      printer_state,
        "active_device":      active_device,
        "device_count":       device_count,
        "mode":               mode,
        "pickup_cleaning":    bool(ace.get("pickup_cleaning", False)),
        "confirm_commands":   bool(ace.get("confirm_commands", False)),
        "airprint_detection": bool(ace.get("airprint_detection", False)),
        "quad_replenish": bool(ace.get("quad_replenish", False)),
        "purge_matrix": bool(ace.get("purge_matrix", True)),
        "purge_scale": _int_or(ace.get("purge_scale", 100), 100),
        "purge_custom": bool(ace.get("purge_custom", False)),
        "purge_floor": _int_or(ace.get("purge_floor", 0), 0),
        "purge_cap": _int_or(ace.get("purge_cap", 0), 0),
        # Multifilament-Optimierung: targets per slicer colour (1 = off).
        # An older ace.py has no field -> 1, today's behaviour.
        "preflight_max_copies": _int_or(ace.get("preflight_max_copies", 1), 1),
        "preflight_copies_strict": bool(ace.get("preflight_copies_strict", False)),
        # Virtual slicer tools: explicit tool -> [ace, slot] (0-based);
        # unlisted tools follow the formula. Older ace.py: no field -> {}.
        "tool_map": (ace.get("tool_map") if isinstance(ace.get("tool_map"), dict)
                     else {}),
        # Default TRUE like the engine; an older ace.py has no field.
        "pa_sync": bool(ace.get("pa_sync", True)),
        # Opt-in switch, default OFF; an older ace.py has no field.
        "remember_filament": remember_filament,
        # Heads with a filament cutter; older ace.py: no field -> none.
        "cut_heads": [int(h) for h in (ace.get("cut_heads") or [])],
        # Slots locked against eject, ["<ace>_<slot>", ...] (0-based).
        # Older ace.py: no field -> nothing locked.
        "eject_lock": [str(k) for k in (ace.get("eject_lock") or [])
                       if isinstance(k, str)],
        # RC522 tag read/write enabled - gates the picker "write to tag" button.
        "rc522": bool(ace.get("rc522", False)),
        # D11 Devices list (engine, additive since 1.30b): every place of
        # the unit table and every detected unit without a place, plus the
        # "table edited, restart to apply" flag. Older ace.py: empty list.
        "devices": [d for d in (ace.get("devices") or []) if isinstance(d, dict)],
        "units_restart_needed": bool(ace.get("units_restart_needed", False)),
        # Driver switches (engine, additive): configured vs running state,
        # test note, places served. Older ace.py: empty list, no block.
        "driver_switches": [d for d in (ace.get("driver_switches") or [])
                            if isinstance(d, dict)],
        # v2_chain switch (Devices): configured vs running, ACE 2 driver on,
        # cables with more than one unit. Older ace.py: None, no row.
        "chain_switch": (ace.get("chain_switch")
                         if isinstance(ace.get("chain_switch"), dict) else None),
        "locate_busy": bool(ace.get("locate_busy", False)),
        # [ace] tag_write_format - the picker's preselected write format.
        "tag_write_format": str(ace.get("tag_write_format") or "openspool"),
        "tag_write_uid_sku": bool(ace.get("tag_write_uid_sku", True)),
        # Running tag op {busy, kind} - drives the "writing..." bar.
        "tag_op": dict(ace.get("tag_op") or {}),
        # '{dia}_{volume_type}' per head (list, unset heads dropped) - the
        # PA dialog's selectable keys. Cheap engine-side lookups.
        "nozzle_keys": ace.get("nozzle_keys", []) or [],
        "quad_first": bool(ace.get("quad_first", False)),
        # ACE 2 indices a follower may point at (only they report humidity).
        "auto_dry_masters":   ace.get("auto_dry_masters", []) or [],
        # Spool table (Klipper-owned; the UI edits via gcode only).
        "spools": ace.get("spools", {}) or {},
        "spool_binding": ace.get("spool_binding", {}) or {},
        # Last feeder-reader code per non-ACE head (card UID hex / M1 SKU
        # int as string) - source of the tag sweep's head loop.
        "head_tag_seen": ace.get("head_tag_seen", {}) or {},
        # Physical chip UIDs only; head_tag_seen can also be an M1 SKU.
        "head_tag_uid": ace.get("head_tag_uid", {}) or {},
        "spoolman_url": _spoolman_norm_url(ace.get("spoolman_url", "")),
        "spoolman_auto": bool(ace.get("spoolman_auto", False)),
        # The spool world switch (local|spoolman|spoollink). An older
        # ace.py has no field - derive its world the pre-switch way (URL
        # set = spoolman) so a mixed deploy keeps behaving.
        "spool_mode": (ace.get("spool_mode")
                       or ("spoolman" if (ace.get("spoolman_url") or "")
                           else "local")),
        # SpoolLink world live (drives the red no-uuid badge) + whether
        # the resolver agent is registered (gates offering the mode).
        "spoollink": bool(ace.get("spoollink", False)),
        "spoollink_agent": bool(ace.get("spoollink_agent", False)),
        "ace_head":           int(ace.get("ace_head", 3) or 3),
        "ace_heads":          ace.get("ace_heads", []) or [],
        "head_feeder":        head_feeder,
        "head_ace":           ace.get("head_ace", {}) or {},
        "language":           language,
        "display_index_base": idx_base,
        "dryer":              ace.get("dryer_status"),
        "swap_in_progress":   bool(ace.get("swap_in_progress", False)),
        "aces":               aces_out,
        "toolheads":          toolheads,
        "wiring":             wiring,
        "save_variables":     sv_vars,
        # Background-swap module ([ace_bg_swap]). Klipper answers {} for an
        # unregistered object (webhooks QueryStatusHelper), so a printer
        # without the section reports available=False here - no error path.
        "bg_swap": {
            "available":     bool(bg.get("version")),
            "version":       bg.get("version"),
            "enabled_heads": bg.get("enabled_heads", []) or [],
            "busy":          bg.get("busy", []) or [],
            "load_mode":     bg.get("load_mode"),
            # background load at print start; older engine: None
            "initial_load":  bg.get("initial_load"),
        },
        # Per-material tip forming ([ace_tipform]) - the LIVE state (what
        # Klipper currently runs). The cfg may differ until a restart; the
        # tipform editor compares both to show "restart pending".
        "tipform": {
            "available": bool(tf.get("mode")),
            "mode":      tf.get("mode"),
            "tables":    tf.get("tables", []) or [],
            # firmware stock pull as table text ({normal, soft}); {} on an
            # older build or when the macro could not be read
            "stock_pull": tf.get("stock_pull", {}) or {},
        },
        # Send-to-multiACE inbox: a slicer-pushed file waiting for pickup.
        # Local disk stat only - piggybacked here so the UI needs no extra
        # poll to notice a delivery.
        "preflight_inbox": _inbox_status(),
    }

async def _query_state() -> dict:
    qs = "&".join(o.replace(" ", "%20") for o in ACE_OBJECTS)
    data = await _mr_get(f"/printer/objects/query?{qs}")
    return data.get("result", {}).get("status", {})


async def _machine_nozzles() -> dict:
    """{head: nozzle diameter mm} straight from Klipper's extruder objects.

    WHY this is not derived from the gcode: the file's `nozzle_diameter` list
    says which diameter each FILAMENT was sliced for (a FOrcaSlicer file with
    10 filaments carries 10 entries, every used tool matching its measured
    line width). It does NOT say which HEAD carries which nozzle.
    Reading the first four entries as "head 0..3" happens to work when the
    slicer profile lists them in machine order and breaks silently otherwise -
    a mixed file declared 0.2,0.8,0.4,0.6 and nothing in it states whether that
    is the physical order. So the file supplies demand, the printer supplies
    supply, and the gate matches the two.

    Deliberately NOT in ACE_OBJECTS: that list is pulled on every status poll,
    while nozzle diameters only matter per preflight. Empty dict on any failure
    -> callers fall back to the file-derived reading rather than blocking."""
    try:
        objs = ["extruder"] + ["extruder%d" % i for i in range(1, 4)]
        qs = "&".join(objs)
        data = await _mr_get(f"/printer/objects/query?{qs}")
        st = data.get("result", {}).get("status", {})
    except Exception as e:
        logging.info("[multiace] nozzle query failed (ignored): %s", e)
        return {}
    out = {}
    for i, name in enumerate(objs):
        d = (st.get(name) or {}).get("nozzle_diameter")
        try:
            d = float(d)
        except (TypeError, ValueError):
            continue
        if d > 0:
            out[i] = d
    return out

async def _machine_nozzle_types() -> dict:
    """{head: 'standard'|'high_flow'} from the extruder status objects.

    Firmware 1.6.0 introduced the nozzle VOLUME TYPE next to the diameter
    (per-extruder JSON, SET_NOZZLE_PROPERTIES, sts['nozzle_volume_type']) -
    the supply side of the HF/standard axis that previously had no source
    at all. Empty dict on pre-1.6.0 firmware (the field is simply absent) -
    callers must treat missing as unknown, never as 'standard'."""
    try:
        objs = ["extruder"] + ["extruder%d" % i for i in range(1, 4)]
        data = await _mr_get("/printer/objects/query?" + "&".join(objs))
        st = data.get("result", {}).get("status", {})
    except Exception as e:
        logging.info("[multiace] nozzle type query failed (ignored): %s", e)
        return {}
    out = {}
    for i, name in enumerate(objs):
        vt = (st.get(name) or {}).get("nozzle_volume_type")
        if isinstance(vt, str) and vt:
            out[i] = vt
    return out

app = FastAPI(title="multiACE Web", version=VERSION)

class MacroRequest(BaseModel):
    name: str
    args: dict[str, Any] | None = None

class MacroBatchRequest(BaseModel):
    commands: list[MacroRequest]

class ConfigUpdate(BaseModel):
    content: str
    restart_klipper: bool = False
    # Optimistic-concurrency token: the sha1 the browser got from GET
    # /api/config. The config FORM patches its cached copy of the file
    # (formToCfgContent), so a stale tab silently writes back an old
    # revision and can revert a cfg repaired via SSH. None = no check (raw
    # editor / old
    # frontend), so this stays backward compatible.
    base_sha1: str | None = None

class TipformUpdate(BaseModel):
    mode: str
    tables: dict[str, str]
    restart_klipper: bool = False


class CalibrationStart(BaseModel):
    ace: int
    slot: int
    head: int
    scope: str = 'ace'

class CalibrationAction(BaseModel):
    action: str
    length: int | None = None
    session_id: int | None = None
    ace: int | None = None
    slot: int | None = None
    head: int | None = None
    scope: str | None = None
    # verify_start: the values to test (what Save would write)
    load_budget: int | None = None
    swap: int | None = None
    retract: int | None = None

class SnapshotSave(BaseModel):
    name: str
    description: str | None = None
    mode: str | None = None    # "head" -> stored separately from multi

class HeadManual(BaseModel):
    head: int
    enable: bool

class HeadFeeder(BaseModel):
    head: int
    enable: bool

class HeadAce(BaseModel):
    head: int
    ace: int

class SlotOverride(BaseModel):
    ace: int
    slot: int
    material: str | None = ""
    brand: str | None = ""
    subtype: str | None = ""
    color: str | None = ""

async def _mr_get(path: str) -> dict:
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(f"{MOONRAKER_URL}{path}")
        r.raise_for_status()
        return r.json()

async def _mr_post(path: str, body: dict | None = None, timeout: float = 30.0) -> dict:
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.post(f"{MOONRAKER_URL}{path}", json=body or {})
        r.raise_for_status()
        return r.json()

_mock_cache: dict[str, tuple[float, Any]] = {}

def _mock_load(name: str, default: Any = None) -> Any:
    """Read tests/fixtures/<name>. mtime-aware so a dev can edit the
    fixture and just refresh the browser."""
    p = Path(MOCK_DATA_DIR) / name
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return default
    hit = _mock_cache.get(name)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default
    _mock_cache[name] = (mtime, data)
    return data

def _mock_enabled(request: Request | None = None) -> bool:
    """Mock mode is process-wide (env). While it is on, a request can
    compare against live data with ?mock=0 / ?mock=1; with mock mode off
    the query is ignored, so a real printer never serves fixture data."""
    if request is not None and MOCK_MODE:
        q = request.query_params.get("mock")
        if q is not None:
            return q.strip().lower() in ("1", "true", "yes", "on")
    return MOCK_MODE

@app.get("/api/health")
async def health() -> dict:
    return {"status": "ok", "version": VERSION, "ts": time.time(),
            "mock_mode": MOCK_MODE}

@app.get("/api/version")
async def version(request: Request) -> dict:
    if _mock_enabled(request):
        return {**(_mock_load("mock_version.json") or {}),
                "web": VERSION, "mock": True}

    printer = {}
    try:
        sysinfo = await _mr_get("/machine/system_info")
        pi = (sysinfo.get("result", {})
                     .get("system_info", {})
                     .get("product_info", {})) or {}
        printer = {
            "device_name":      pi.get("device_name"),
            "machine_type":     pi.get("machine_type"),
            "firmware_version": pi.get("firmware_version"),
        }
    except Exception:
        pass
    return {
        "web": VERSION,
        "moonraker_url": MOONRAKER_URL,
        "config_path": _resolve_cfg_path(),
        "frontend_dir": FRONTEND_DIR,
        "printer": printer,
    }

_PREFLIGHT_DIR = Path("/tmp/multiace-preflight")
_PREFLIGHT_TTL = 86400.0
_PREFLIGHT_FUZZY = 30

_PREFLIGHT_MAX_SIZE = int(os.environ.get(
    "MULTIACE_PREFLIGHT_MAX_MB", "110")) * 1024 * 1024

# --- Send-to-multiACE inbox -------------------------------------------------
# A store-only drop point for an external tool (slicer "Send to multiACE").
# Deliberately NOT /api/preflight: that endpoint analyses on the printer's
# slow CPU. The inbox just keeps the raw file; the browser picks it up via
# the normal Pyodide preflight flow, so the analysis runs on the user's PC
# and against the slot state at pickup time, not at send time. One slot,
# newest wins, one-shot delivery (the UI deletes on pickup).
# The size cap is larger than _PREFLIGHT_MAX_SIZE on purpose - storage is
# cheap, only server-side ANALYSIS is slow. Streamed to disk in chunks so a
# big upload never sits in RAM on the U1.
_INBOX_DIR = _PREFLIGHT_DIR / "inbox"

def _inbox_max_size() -> int:
    """Upload cap in bytes. [ace] inbox_max_mb from ace.cfg wins (the
    display_index_base pattern - ace.py reads the option too, purely so
    Klipper's option check passes), env var as fallback, default 256 MB.
    Read per upload, so a cfg edit applies without a web restart."""
    raw = _read_cfg_scalars().get("inbox_max_mb")
    if raw is None:
        raw = os.environ.get("MULTIACE_INBOX_MAX_MB", "256")
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        v = 256
    return max(1, min(v, 4096)) * 1024 * 1024
# Already-processed files are refused at the door (re-processing
# scrambles the swaps). Two markers: format-stamped output (>= PP_FORMAT_VERSION builds)
# and the plain auto-load comment older builds emitted.
_INBOX_PROCESSED_MARKERS = (b"; multiACE processed:", b"; multiACE auto-load:")
# From format 15 on a processed file carries restore marks: the preflight
# turns it back into the slicer export, so the inbox takes it.
_INBOX_RESTORABLE_FORMAT = 15
_INBOX_FORMAT_RE = re.compile(rb"; multiACE processed:\s*format=(\d+)")


def _inbox_restorable(head: bytes) -> bool:
    m = _INBOX_FORMAT_RE.search(head)
    return bool(m) and int(m.group(1)) >= _INBOX_RESTORABLE_FORMAT

def _inbox_paths():
    return (_INBOX_DIR / "pending.gcode", _INBOX_DIR / "pending.name")

def _inbox_status() -> dict:
    gpath, npath = _inbox_paths()
    try:
        st = gpath.stat()
    except OSError:
        return {"pending": False, "name": None, "size": 0, "ts": 0}
    name = ""
    try:
        name = npath.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return {"pending": True, "name": name or "upload.gcode",
            "size": st.st_size, "ts": st.st_mtime}

def _inbox_clear():
    for p in _inbox_paths():
        try:
            p.unlink()
        except OSError:
            pass

_pp_module = None
_pp_src_sig = None

def post_process_script_path() -> Optional[Path]:
    """Resolve the active post_process_virtual_toolheads.py script path.

    Precedence:
      1. MULTIACE_POST_PROCESS_SCRIPT environment variable (if file exists)
      2. next to this file (the installer and the bake copy it there)
      3. _CFG_DIR / tools / post_process_virtual_toolheads.py (older
         installs; a leftover there must not beat the installed copy)
      4. Package tools/ directory relative to this file
    """
    override = os.environ.get("MULTIACE_POST_PROCESS_SCRIPT", "").strip()
    if override and os.path.isfile(override):
        return Path(override)
    candidates = [
        Path(__file__).resolve().parent / "post_process_virtual_toolheads.py",
        Path(_CFG_DIR) / "tools" / "post_process_virtual_toolheads.py",
        Path(__file__).resolve().parent.parent.parent / "tools" / "post_process_virtual_toolheads.py",
    ]
    return next((p for p in candidates if p.is_file()), None)


def _load_post_processor():
    """Lazy-load the post-processor as a Python module so its parsing
    and remap helpers can be reused server-side without a subprocess.
    mtime-aware: a multiACE update only restarts Klipper, NOT this uvicorn
    process - a process-lifetime cache made every preflight after an update
    silently run the OLD post-processor until the next reboot. Reload
    whenever
    the source file changed (path/mtime/size signature)."""
    global _pp_module, _pp_src_sig
    src = post_process_script_path()
    if src is None:
        raise HTTPException(status_code=503,
                            detail="post-processor script not installed")
    try:
        st = src.stat()
        sig = (str(src), st.st_mtime_ns, st.st_size)
    except OSError:
        sig = (str(src), 0, 0)
    if _pp_module is not None and sig == _pp_src_sig:
        return _pp_module
    import importlib.util
    spec = importlib.util.spec_from_file_location("multiace_postprocess", src)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:
        raise HTTPException(status_code=503,
                            detail=f"post-processor failed to load: {exc}")
    _pp_module = mod
    _pp_src_sig = sig
    return mod

def _cleanup_preflight_dir() -> None:
    if not _PREFLIGHT_DIR.is_dir():
        return
    now = time.time()
    for p in _PREFLIGHT_DIR.iterdir():
        try:
            if now - p.stat().st_mtime > _PREFLIGHT_TTL:
                p.unlink()
        except Exception:
            pass

async def _live_slots_async() -> list[dict]:
    status = await _query_state_gated()
    out = []
    parsed = _parse_state(status)
    for ace in parsed.get("aces", []) or []:
        # The preflight addresses at most 4 units (T = ace*4 + slot, T0-T15).
        # A 5th unit's slots would become T16+, which the rewrite passes
        # through raw and the stock T16 lands on extruder 0: wrong colour.
        if not isinstance(ace.get("idx"), int) or ace.get("idx") > 3:
            continue
        if ace.get("presence_sensor") is False:
            continue
        for slot in ace.get("slots", []) or []:
            if slot.get("state") == "empty":
                continue
            # Preflight trusts only physically-known identity: an RFID tag
            # or a user override. A 'derived' (job print_task_config) label
            # is not a real slot identity and must not become a selectable,
            # colored preflight target.
            if slot.get("source") not in ("rfid", "override"):
                continue
            out.append({
                "ace":      ace.get("idx"),
                "slot":     slot.get("idx"),
                "material": (slot.get("material") or "").strip(),
                "color":    (slot.get("color") or "").strip().lower(),
                # sub-type (support, matte, ...): the matcher prefers the
                # slot whose sub-type matches the slicer profile's
                "subtype":  (slot.get("subtype") or "").strip(),
            })
    return out


async def _eject_live_async() -> dict:
    """{"eject_slots", "eject_lock"} for the livedata; {} when the printer
    cannot be read (the plugin then offers no eject)."""
    try:
        parsed = _parse_state(await _query_state_gated())
    except Exception:
        return {}
    return {"eject_slots": _eject_candidates(parsed),
            "eject_lock": list(parsed.get("eject_lock") or [])}


def _eject_candidates(parsed: dict) -> list[str]:
    """Slots the after-print eject winds out, ["<ace>_<slot>", ...]."""
    locked = set(parsed.get("eject_lock") or [])
    out = []
    for ace in parsed.get("aces", []) or []:
        idx = ace.get("idx")
        if not isinstance(idx, int) or ace.get("connected") is False:
            continue
        for slot in ace.get("slots", []) or []:
            if slot.get("state") in ("empty", "nosensor"):
                continue
            key = "%d_%s" % (idx, slot.get("idx"))
            if key not in locked:
                out.append(key)
    return out


def _remap_mapping(base_mapping: list[dict], remap_t_to_t: dict[int, int]) -> list[dict]:
    """Apply a T-index → T-index remap on top of an existing slicer-T →
    physical-slot mapping. The remap is the format that
    compute_optimal_remap()/apply_layer_remap() emit: keys are
    post-live-lookup T-indices (= ace*4+slot), values are the
    optimized T-indices the rewritten gcode will use. We translate
    each base entry's slot back through that to land on the
    physical ACE/slot the new gcode will actually target."""
    out = []
    for m in base_mapping:
        if m["slot"] is None:
            out.append(m)
            continue
        live_t = m["slot"]["ace"] * 4 + m["slot"]["slot"]
        new_t = remap_t_to_t.get(live_t, live_t)
        new_slot = dict(m["slot"])
        new_slot["ace"]  = new_t // 4
        new_slot["slot"] = new_t % 4
        new_m = dict(m)
        new_m["slot"] = new_slot
        out.append(new_m)
    return out


async def _head_mode_context() -> dict:
    """Head-mode preflight context: mode, the ACE head list + each head's ACE,
    and the loaded feeders (pin candidates). ace_head/ace_heads/head_ace let the
    matcher build one swap bin per ACE head from its own ACE's slots."""
    status = await _query_state_gated()
    parsed = _parse_state(status)
    mode = parsed.get("mode") or "normal"
    ace_head = int(parsed.get("ace_head", 3) or 3)
    ace_heads = [int(h) for h in (parsed.get("ace_heads") or [])]
    raw_head_ace = parsed.get("head_ace", {}) or {}
    head_ace = {}
    for h in range(4):
        try:
            head_ace[h] = int(raw_head_ace.get(str(h), raw_head_ace.get(h, h)))
        except (TypeError, ValueError):
            head_ace[h] = h
    feeders = []
    for th in parsed.get("toolheads", []) or []:
        if not th.get("feeder"):
            continue
        if not th.get("filament_detected"):
            continue                       # empty feeder (no spool fed) can't pin
        mat = (th.get("material") or "").strip()
        col = (th.get("color") or "").strip()
        if not mat and not col:
            continue                       # present but no identity -> can't pin
        feeders.append({"head": int(th["idx"]), "material": mat, "color": col})
    # Hand-fed (manual) heads, multi mode: pin candidates like the feeders
    # in head mode, identity from print_task_config (what the user set at
    # the display), presence = the toolhead sensor. Listed even WITHOUT an
    # identity: the head cannot pin then, but its slot index is dead for
    # ACE colours and the planner must know.
    manual_heads = []
    for th in parsed.get("toolheads", []) or []:
        if not th.get("manual"):
            continue
        has_fil = th.get("filament_at_extruder") is not False
        manual_heads.append({
            "head": int(th["idx"]),
            "material": (th.get("material") or "").strip() if has_fil else "",
            "color": (th.get("color") or "").strip() if has_fil else ""})
    bgs = parsed.get("bg_swap") or {}
    # Colour copies (Multifilament-Optimierung): the EMPTY slots the planner
    # may suggest a second spool for, and the max targets per colour. Empty
    # = the slot's own presence gate reads empty (not merely "no identity").
    # MMUs that are connected right now. A head-mode head wired to any
    # other place gets no targets (its unit is absent, removed or not
    # assigned), and multi plans only over these units. None = no unit
    # list at all (Klipper not answering): the preflight then plans as
    # before instead of dropping every head.
    _aces = [a for a in (parsed.get("aces", []) or []) if isinstance(a, dict)]
    connected_aces = ([int(a["idx"]) for a in _aces
                       if isinstance(a.get("idx"), int)
                       and a.get("connected")
                       and a.get("unit_present", True)]
                      if _aces else None)
    # Multi mode background swaps: the connected units that move one lane
    # while another feeds (caps lanes_concurrent, ace2k). Only those may
    # carry a bg swap there - one MMU feeds several heads.
    concurrent_aces = [int(a["idx"]) for a in _aces
                       if isinstance(a.get("idx"), int)
                       and a.get("connected")
                       and a.get("unit_present", True)
                       and isinstance(a.get("caps"), dict)
                       and a["caps"].get("lanes_concurrent") is True]
    empty_slots = []
    # Occupied slots with no known material (no tag read, nothing set):
    # not a preflight target, but not empty either - the views show them as
    # "not set" instead of "empty", and a load proposal must not ask for a
    # spool there.
    unset_slots = []
    for a in parsed.get("aces", []) or []:
        for sl in a.get("slots", []) or []:
            if sl.get("state") == "empty":
                empty_slots.append({"ace": a.get("idx"), "slot": sl.get("idx")})
            elif (a.get("connected") is not False
                  and a.get("presence_sensor") is not False
                  and sl.get("state") != "nosensor"
                  and sl.get("source") not in ("rfid", "override")):
                unset_slots.append({"ace": a.get("idx"), "slot": sl.get("idx")})
    # Per-head nozzle diameters for the mixed-nozzle gate. Carried in head_ctx
    # rather than fetched separately because head_ctx is the ONE object both
    # preflight paths already receive - the backend passes it straight in, and
    # /api/preflight/context hands the identical dict to the browser worker.
    # A separate channel would have had to be plumbed twice and could drift.
    # Not mode-specific despite the function name: multi needs it just as much.
    return {"mode": mode, "ace_head": ace_head, "ace_heads": ace_heads,
            "head_ace": head_ace, "feeders": feeders,
            "manual_heads": manual_heads,
            "head_nozzles": {str(h): d
                             for h, d in (await _machine_nozzles()).items()},
            # 1.6.0+: per-head nozzle volume type (standard/high_flow).
            # Empty on older firmware - consumers must read absence as
            # UNKNOWN, not as standard: do not invent a value the machine
            # never declared).
            "head_nozzle_types": {str(h): v
                                  for h, v in
                                  (await _machine_nozzle_types()).items()},
            "pickup_cleaning": bool(parsed.get("pickup_cleaning")),
            # [ace] swap_purge_floor: the smallest per-pair purge the
            # rewrite stamps (0 = the post-processor default).
            "purge_floor": _int_or(parsed.get("purge_floor", 0), 0),
            "max_copies": _int_or(parsed.get("preflight_max_copies", 1), 1),
            "copies_strict": bool(parsed.get("preflight_copies_strict")),
            "empty_slots": empty_slots,
            "unset_slots": unset_slots,
            # eject-locked slots and whether the plans keep their spools
            # where they are (send-prefs keep_locked, default on)
            "eject_lock": list(parsed.get("eject_lock") or []),
            "keep_locked": bool(_send_prefs_load().get("keep_locked", True)),
            "connected_aces": connected_aces,
            "concurrent_aces": concurrent_aces,
            "bg_available": bool(bgs.get("available")),
            # [ace_bg_swap] initial_load; older engine: no key -> on
            "bg_initial_load": bool(bgs.get("initial_load", True)),
            "cut_heads": list(parsed.get("cut_heads") or []),
            "bg_heads": [int(h) for h in (bgs.get("enabled_heads") or [])]}


@app.post("/api/preflight")
async def preflight(file: UploadFile = File(...)) -> dict:
    raw_name = file.filename or ""
    safe_name = os.path.basename(raw_name)
    if not safe_name or safe_name in (".", "..") or "/" in safe_name or "\\" in safe_name:
        raise HTTPException(status_code=400, detail="invalid filename")
    if not safe_name.lower().endswith((".gcode", ".gco", ".g")):
        raise HTTPException(status_code=400, detail="not a g-code file")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="empty file")
    if len(data) > _PREFLIGHT_MAX_SIZE:
        raise HTTPException(
            status_code=413,
            detail=(f"This g-code is too large for in-printer preflight "
                    f"({len(data)//1024//1024} MB > "
                    f"{_PREFLIGHT_MAX_SIZE//1024//1024} MB limit). The "
                    f"Snapmaker U1 is too slow to analyse files this large. "
                    f"Use the preflight in the browser instead - it runs the "
                    f"same analysis on your PC. "
                    f"Advanced: raise the limit via the "
                    f"MULTIACE_PREFLIGHT_MAX_MB env var."))

    _cleanup_preflight_dir()
    _PREFLIGHT_DIR.mkdir(parents=True, exist_ok=True)
    import uuid as _uuid
    token = _uuid.uuid4().hex
    upload_size = len(data)
    src_path = _PREFLIGHT_DIR / (token + ".gcode")
    src_path.write_bytes(data)
    (_PREFLIGHT_DIR / (token + ".name")).write_text(safe_name, encoding="utf-8")
    del data

    pp = _load_post_processor()
    _ensure_swap_cost()

    # A file multiACE already processed is turned back into the slicer
    # export when it carries restore information, then planned like any
    # upload. Without it the processed-file refusal below applies.
    _rip = getattr(preflight_core, "restore_if_processed", None)
    restored = await asyncio.to_thread(_rip, pp, str(src_path)) \
        if _rip is not None else "none"
    if restored != "none":
        _trace.info("preflight %s: processed upload, restore %s",
                    safe_name, restored)

    with open(src_path, "r", encoding="utf-8", errors="replace") as f:
        (slicer_colors, slicer_types, num_aces, _used, plan_proxy, meta,
         header_text) = preflight_core.parse_meta(pp, f, with_header=True)

    live_slots = await _live_slots_async()
    if not live_slots:
        raise HTTPException(status_code=409,
                            detail="no slots are loaded on the printer")
    head_ctx = await _head_mode_context()

    # The report build (multi plans OR the head-mode preview) lives in
    # preflight_core, shared verbatim with the in-browser Pyodide path - one
    # source of truth, no JS re-port / drift.
    try:
        report = preflight_core.build_report(
            pp, slicer_colors=slicer_colors, slicer_types=slicer_types,
            num_aces=num_aces, plan_proxy=plan_proxy, live_slots=live_slots,
            head_ctx=head_ctx, token=token, filename=safe_name, size=upload_size,
            fuzzy=_PREFLIGHT_FUZZY, meta=meta, header_text=header_text,
            cost_params=_swap_cost_params())
        if restored == "restored" and isinstance(report, dict):
            report["restored"] = True
        return report
    except ValueError as e:
        # e.g. an already-processed file (re-processing scrambles the swaps):
        # a user error with a clear fix, not a server fault.
        raise HTTPException(status_code=409, detail=str(e))
    except RuntimeError as e:
        # e.g. a stale post-processor without head-mode support (PAXX-bin
        # upgrade): surface a clear, actionable message instead of a bare 500.
        raise HTTPException(status_code=503, detail=str(e))

_PREFLIGHT_JOBS: dict[str, dict] = {}
_PREFLIGHT_JOBS_LOCK = asyncio.Lock()
_PREFLIGHT_JOB_TTL = 600.0

def _set_stage(state: dict, stage: str, percent: float) -> None:
    state["stage"]   = stage
    state["percent"] = max(0.0, min(100.0, percent))
    state["ts"]      = time.time()

def _stage_progress(state: dict, base: float, span: float):
    """Return a (bytes_done, bytes_total) callable that maps the
    streaming-fn's progress into the job's overall percent track."""
    def cb(done: int, total: int) -> None:
        if total <= 0:
            return
        state["percent"] = max(state.get("percent", 0.0),
                                base + span * (done / total))
        state["ts"] = time.time()
    return cb

# Print preferences live in preflight_core (shared with the browser).
_print_prefs_line = preflight_core.print_prefs_line
_flow_cal_block = preflight_core.flow_cal_block
_prepend_print_prefs = preflight_core.prepend_print_prefs


async def _send_print_prefs(line: str) -> None:
    """Send a SET_PRINT_PREFERENCES command to Klipper. Called while the
    printer is idle, right before a print is started: stock refuses the
    command once the print runs."""
    try:
        await _mr_post("/printer/gcode/script", {"script": line},
                       timeout=30.0)
    except httpx.HTTPStatusError as e:
        raise RuntimeError("print preferences not accepted: %s"
                           % (e.response.text or "").strip()[:300])
    except httpx.HTTPError as e:
        raise RuntimeError(f"moonraker: {e}")
    _trace.info("print preferences sent: %s", line)


async def _file_print_prefs(path: str):
    """The preference command the marker of a gcode file asks for (path
    relative to the gcodes root), or None. Reads only the file's head."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            async with client.stream(
                    "GET", f"{MOONRAKER_URL}/server/files/gcodes/"
                    + urllib.parse.quote(path),
                    headers={"Range": "bytes=0-2047"}) as r:
                if r.status_code >= 400:
                    return None
                head = b""
                async for chunk in r.aiter_bytes():
                    head += chunk
                    if len(head) >= 2048:
                        break
    except Exception as e:
        # Reading the marker must never keep a file from starting.
        _trace.info("print preferences marker of %s not read: %s", path, e)
        return None
    return preflight_core.read_print_prefs(
        head[:2048].decode("utf-8", "replace"))


async def _start_print_file(path: str) -> None:
    """Start a file that is already on the printer; a preflight marker in
    it gets its print preferences sent first."""
    line = await _file_print_prefs(path)
    if line:
        try:
            await _send_print_prefs(line)
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e))
    await _mr_post("/printer/print/start", {"filename": path})

def _prune_old_jobs() -> None:
    now = time.time()
    dead = [j for j, s in _PREFLIGHT_JOBS.items()
            if s.get("done") and now - s.get("ts", 0) > _PREFLIGHT_JOB_TTL]
    for j in dead:

        for k in ("tmp_in", "tmp_a", "tmp_b", "tmp_out"):
            p = _PREFLIGHT_JOBS[j].get(k)
            if p:
                try: Path(p).unlink()
                except Exception: pass
        del _PREFLIGHT_JOBS[j]

async def _run_preflight_pipeline(job_id: str, token: str, mode: str,
                                  safe_name: str,
                                  bed_mesh: bool = False,
                                  camera: bool = False,
                                  remap_override: dict | None = None,
                                  head_assignment: dict | None = None,
                                  head_plan: str = "loadout",
                                  flow_cal: bool = False,
                                  head_copies: dict | None = None,
                                  queue: bool = False,
                                  queue_snapshot: dict | None = None,
                                  queue_replaces: str | None = None,
                                  deliver: str = "print",
                                  head_scope: str = "all",
                                  eject: list | None = None,
                                  queue_need: dict | None = None,
                                  enclosure: dict | None = None) -> None:
    state = _PREFLIGHT_JOBS[job_id]
    pp = _load_post_processor()
    src = _PREFLIGHT_DIR / (token + ".gcode")

    tmp_a = _PREFLIGHT_DIR / (job_id + ".a.gcode")
    tmp_b = _PREFLIGHT_DIR / (job_id + ".b.gcode")
    state["tmp_a"] = str(tmp_a)
    state["tmp_b"] = str(tmp_b)

    try:

        _set_stage(state, "analyze", 0.0)

        with open(src, "r", encoding="utf-8", errors="replace") as f:
            slicer_colors, slicer_types, num_aces, _used, _plan, meta = \
                preflight_core.parse_meta(pp, f)

        live_slots = await _live_slots_async()
        if mode == "head":
            # 'head' names the assignment pipeline. In multi mode it runs
            # on the multi topology (slot N feeds head N), so the printer's
            # own mode stays in the context.
            head_ctx = await _head_mode_context()
            if head_ctx.get("mode") != "multi":
                head_ctx["mode"] = "head"
        else:
            head_ctx = {"mode": "multi"}
        # Pickup-Cleaning is a global setting (both modes): the rewrite stamps
        # ACE_PICKUP_CLEAN after bare-T picks with no cleaning move only when it
        # is on (the runtime command also no-ops unless enabled). Read from the
        # live state that _parse_state surfaces.
        if "pickup_cleaning" not in head_ctx or "purge_floor" not in head_ctx:
            try:
                _st = _parse_state(await _query_state_gated())
            except Exception:
                _st = {}
            head_ctx.setdefault("pickup_cleaning",
                                bool(_st.get("pickup_cleaning")))
            head_ctx.setdefault("purge_floor",
                                _int_or(_st.get("purge_floor", 0), 0))

        # The rewrite pipeline (apply_remap -> rewrite -> inject_auto_load, the
        # head-mode variants and the slicer/optimize/layer dispatch) lives in
        # preflight_core, shared verbatim with the in-browser Pyodide path. Run
        # it off the event loop; it ping-pongs tmp_a/tmp_b and returns the final
        # path (the material-availability check + infeasible-plan raises happen
        # inside, surfacing as RuntimeError just like before).
        # Restore marks: the finished file carries what it takes to turn
        # it back into the slicer export (soft: None on an older
        # post-processor, then the file is written without it).
        _rj = getattr(preflight_core, "restore_journal", None)
        journal = _rj(pp) if _rj is not None else None
        _run = (getattr(preflight_core, "run_journaled", None)
                or (lambda j, fn, *a, **k: fn(*a, **k)))
        final = await asyncio.to_thread(
            _run, journal, preflight_core.rewrite_pipeline, pp,
            src_path=str(src), tmp_a=str(tmp_a), tmp_b=str(tmp_b),
            slicer_colors=slicer_colors, slicer_types=slicer_types,
            num_aces=num_aces, live_slots=live_slots, head_ctx=head_ctx,
            mode=mode, remap_override=remap_override,
            head_assignment=head_assignment, head_plan=head_plan,
            fuzzy=_PREFLIGHT_FUZZY, meta=meta, head_copies=head_copies,
            head_scope=head_scope,
            set_stage=lambda s, p: _set_stage(state, s, p),
            stage_cb=lambda base, span: _stage_progress(state, base, span))
        cur = Path(final)
        nxt = tmp_b if cur == tmp_a else tmp_a

        if bed_mesh or camera or flow_cal:
            _set_stage(state, "print_prefs", 84.0)
            await asyncio.to_thread(
                _run, journal, _prepend_print_prefs, str(cur), str(nxt),
                bed_mesh, camera, flow_cal)
            cur, nxt = nxt, cur

        _enc = getattr(preflight_core, "enclosure_choice", lambda r: None)(
            enclosure)
        if _enc is not None:
            await asyncio.to_thread(
                _run, journal, preflight_core.apply_enclosure, str(cur),
                str(nxt), _enc[0], _enc[1])
            cur, nxt = nxt, cur

        ej = preflight_core.eject_slots(eject)
        unload_after = preflight_core.eject_wants_unload(eject)
        eject_all = preflight_core.eject_wants_all(eject)
        if ej or unload_after or eject_all:
            await asyncio.to_thread(
                _run, journal, preflight_core.append_eject, str(cur), str(nxt),
                ej, unload_after, eject_all)
            cur, nxt = nxt, cur

        if journal is not None:
            done = Path(await asyncio.to_thread(
                preflight_core.finish_restore, journal, str(src), str(cur),
                str(nxt)))
            if done != cur:
                cur, nxt = done, cur
            elif getattr(journal, "failed", None):
                _trace.info("preflight %s: no restore marks (%s)",
                            job_id, journal.failed)

        prefs_line = (_print_prefs_line(bed_mesh, camera, flow_cal)
                      if (bed_mesh or camera or flow_cal) else None)

        if deliver == "return":
            # The caller starts the file itself, shortly after: the
            # preferences go to Klipper now. A refusal (a print is running)
            # is logged, the file is still handed out.
            if prefs_line:
                try:
                    await _send_print_prefs(prefs_line)
                except RuntimeError as e:
                    _trace.info("print preferences for a returned file: %s", e)
            # The caller (a slicer plugin) fetches the rewritten file and
            # sends it itself: nothing goes to Moonraker. Kept under the job
            # id until it is fetched or the job is pruned.
            out = _PREFLIGHT_DIR / (job_id + ".out.gcode")
            await asyncio.to_thread(os.replace, str(cur), str(out))
            state["tmp_out"] = str(out)
            state["size"] = out.stat().st_size
            _set_stage(state, "done", 100.0)
            state["filename"] = safe_name
            state["mode"]     = mode
            state["done"]     = True
            return

        _set_stage(state, "upload", 85.0)
        upload_name = safe_name
        payload = {"root": "gcodes", "print": "true"}
        if prefs_line and not queue:
            # Before the upload starts the print; a queued file gets them
            # from its marker when it is started.
            await _send_print_prefs(prefs_line)
        if queue:
            # Staged, not started: parked under its own folder with a unique
            # name, so two preparations of the same file never overwrite
            # each other.
            upload_name = f"{uuid.uuid4().hex[:12]}_{safe_name}"
            payload = {"root": "gcodes", "path": _QUEUE_DIR, "print": "false"}
        with open(cur, "rb") as fh:
            files = {"file": (upload_name, fh, "application/octet-stream")}
            try:
                async with httpx.AsyncClient(timeout=600.0) as client:
                    r = await client.post(
                        f"{MOONRAKER_URL}/server/files/upload",
                        data=payload, files=files)
                    r.raise_for_status()
                    state["moonraker"] = r.json()
            except httpx.HTTPStatusError as e:
                raise RuntimeError(f"moonraker {e.response.status_code}: "
                                   f"{e.response.text}")
            except httpx.HTTPError as e:
                raise RuntimeError(f"moonraker: {e}")

        if queue:
            used_slots = await asyncio.to_thread(
                preflight_core.used_ace_slots_file, str(cur))
            try:
                await _queue_enqueue(safe_name, f"{_QUEUE_DIR}/{upload_name}",
                                     mode, used_slots, queue_snapshot,
                                     replaces=queue_replaces, original_src=src,
                                     **({"need": queue_need} if queue_need else {}))
            except HTTPException as e:
                raise RuntimeError(str(e.detail))

        _set_stage(state, "done", 100.0)
        state["filename"] = safe_name
        state["mode"]     = mode
        state["done"]     = True
    except Exception as exc:
        state["error"] = str(exc)
        state["done"]  = True
        state["ts"]    = time.time()
    finally:

        for p in (tmp_a, tmp_b):
            try: p.unlink()
            except Exception: pass

class _PreflightPrint(BaseModel):
    token: str
    mode:  str
    # Preflight print-preference toggles (default off). Inject a
    # SET_PRINT_PREFERENCES line before PRINT_START so an upload/SD start can
    # run bed mesh / timelapse camera (which stock only does on the official
    # start). Flow-calibrate/PA are intentionally not exposed here.
    bed_mesh: bool = False
    camera:   bool = False
    flow_cal: bool = False
    # After the print: slots to eject, [[ace, slot], ...] or ["a_s", ...],
    # each an ACE_EJECT line after the end of the print; or ["unload"] =
    # one ACE_UNLOAD_ALL_HEADS (the spools stay in the MMUs); or ["all"] =
    # one ACE_EJECT_ALL (skips locked slots, parallel on an ace2k).
    eject: list | None = None
    # Enclosure fans for this print: {"mode": "auto"|"custom"|"off",
    # "exhaust": 0-100, "inner": 0-100}. None or auto leaves the slicer's
    # SET_PURIFIER_MODE as it is.
    enclosure: dict | None = None
    # Optional explicit slicer-T -> synthetic-T remap (ace*4+slot), set by the
    # web when the user manually reassigns slots in the slicer plan. When given
    # for mode=="slicer" the pipeline uses it verbatim instead of re-running the
    # auto colour matcher, so the print matches exactly what the preview showed.
    # Ignored for optimize/layer (those stay auto-optimized).
    remap: dict[str, int] | None = None
    # Head-mode only: explicit slicer-T -> target-id assignment ("feeder-N" /
    # "slot-A-S"), set by the head-mode table when the user reassigns a colour.
    # When given (mode=="head") the pipeline uses it verbatim instead of the
    # auto head-mode layout, so the print matches the preview.
    head_assignment: dict[str, str] | None = None
    # Head-mode plan selector (mode=="head"): which of the three head plans to
    # print - "loadout" (as loaded, uses head_assignment), "optimize" or "layer"
    # (proposed loadout, recomputed server-side; head_assignment ignored).
    head_plan: str = "loadout"
    # optimize / layer / color only: "reorder" plans on the loaded spools,
    # "all" (default, also for an older frontend) is the load proposal over
    # every slot.
    head_scope: str = "all"
    # Head-mode loadout only: the colour copies the preview used, as
    # {slicer-T: [target_id, ...]} - sent verbatim so the print's per-event
    # head choice matches the previewed swap count. None (older frontend)
    # -> the pipeline detects them from the loaded slots itself.
    head_copies: dict[str, list[str]] | None = None
    # The estimate the preview showed, kept with a queued file (see
    # _queue_snapshot). Ignored unless queue is set.
    estimate: Any = None
    swaps: Any = None
    # Queue only: grams the file takes from each target, {"slot-A-S": g,
    # "feeder-N": g} (see _queue_need).
    need: Any = None
    # Stage the rewritten file in the print queue instead of starting it.
    queue: bool = False
    # Queue only: id of the entry this one replaces (Reassign). The old
    # entry, its staged file and its stored original go once the new one is
    # in.
    replaces: str | None = None
    # "print" (default): upload the rewritten file to Moonraker and start it.
    # "return": keep it for one GET /api/preflight/result, nothing is
    # uploaded or started. Not combinable with queue.
    deliver: str = "print"

@app.post("/api/preflight/print")
async def preflight_print(req: _PreflightPrint) -> dict:
    if req.mode not in ("slicer", "optimize", "layer", "head"):
        raise HTTPException(status_code=400, detail="invalid mode")
    if not re.fullmatch(r"[0-9a-f]{32}", req.token or ""):
        raise HTTPException(status_code=400, detail="invalid token")
    if req.deliver not in ("print", "return"):
        raise HTTPException(status_code=400, detail="invalid deliver")
    if req.deliver == "return" and req.queue:
        raise HTTPException(status_code=400,
                            detail="deliver=return cannot be queued")
    gpath = _PREFLIGHT_DIR / (req.token + ".gcode")
    npath = _PREFLIGHT_DIR / (req.token + ".name")
    if not gpath.is_file():
        raise HTTPException(status_code=404,
                            detail="preflight token expired or unknown")
    safe_name = (npath.read_text(encoding="utf-8").strip()
                 if npath.is_file() else (req.token + ".gcode"))

    _prune_old_jobs()
    import uuid as _uuid
    job_id = _uuid.uuid4().hex
    _PREFLIGHT_JOBS[job_id] = {
        "stage":    "queued",
        "percent":  0.0,
        "done":     False,
        "error":    None,
        "filename": safe_name,
        "mode":     req.mode,
        "deliver":  req.deliver,
        "ts":       time.time(),
    }
    head_plan = req.head_plan if req.head_plan in (
        "loadout", "optimize", "layer", "color") else "loadout"
    asyncio.create_task(_run_preflight_pipeline(
        job_id, req.token, req.mode, safe_name, req.bed_mesh, req.camera,
        req.remap, req.head_assignment, head_plan, req.flow_cal,
        req.head_copies, req.queue,
        _queue_snapshot(req.estimate, req.swaps) if req.queue else None,
        req.replaces if req.queue else None, req.deliver,
        preflight_core.plan_scope(req.head_scope), req.eject,
        _queue_need(req.need) if req.queue else None, req.enclosure))
    return {"job_id": job_id, "filename": safe_name, "mode": req.mode,
            "deliver": req.deliver}

@app.get("/api/preflight/print/status")
async def preflight_print_status(job_id: str) -> dict:
    state = _PREFLIGHT_JOBS.get(job_id)
    if state is None:
        raise HTTPException(status_code=404, detail="job not found")

    return {
        "job_id":  job_id,
        "stage":   state.get("stage"),
        "percent": round(state.get("percent", 0.0), 1),
        "done":    bool(state.get("done")),
        "error":   state.get("error"),
        "filename": state.get("filename"),
        "mode":    state.get("mode"),
        "deliver": state.get("deliver", "print"),
        # deliver=return only: the rewritten file waits for one fetch.
        "result":  bool(state.get("tmp_out")),
        "size":    state.get("size"),
    }

@app.get("/api/preflight/result")
async def preflight_result(job_id: str) -> FileResponse:
    """The rewritten file of a deliver=return job, served once: the file and
    the job entry go after the response is sent."""
    state = _PREFLIGHT_JOBS.get(job_id)
    if state is None:
        raise HTTPException(status_code=404, detail="job not found")
    if state.get("deliver") != "return":
        raise HTTPException(status_code=409,
                            detail="job was not started with deliver=return")
    if not state.get("done"):
        raise HTTPException(status_code=409, detail="job not finished")
    if state.get("error"):
        raise HTTPException(status_code=409, detail=state["error"])
    out = state.get("tmp_out")
    if not out or not Path(out).is_file():
        raise HTTPException(status_code=410, detail="result already fetched")
    # Claimed before the response starts, so a second request cannot get it.
    state["tmp_out"] = None

    def _drop() -> None:
        try: Path(out).unlink()
        except Exception: pass

    return FileResponse(out, media_type="text/plain; charset=utf-8",
                        filename=state.get("filename") or "print.gcode",
                        background=BackgroundTask(_drop))

@app.get("/api/preflight/pysrc")
async def preflight_pysrc() -> dict:
    """The two Python sources the in-browser Pyodide worker runs: the
    unmodified post-processor + preflight_core. Served so the browser executes
    the SAME code as the backend (one source of truth, no JS re-port/drift)."""
    pp_src = post_process_script_path()
    if pp_src is None:
        raise HTTPException(status_code=503,
                            detail="post-processor script not installed")
    core_src = Path(__file__).resolve().parent / "preflight_core.py"
    if not core_src.is_file():
        raise HTTPException(status_code=503,
                            detail="preflight_core not installed")
    cost_src = _swap_cost_path()
    try:
        out = {
            "postprocess": pp_src.read_text(encoding="utf-8"),
            "core":        core_src.read_text(encoding="utf-8"),
        }
        # swap_cost is optional on purpose: an install that predates it still
        # gets a working preflight, just without the estimate. Adding a
        # module here means adding it to the worker's init too.
        if cost_src is not None:
            out["swap_cost"] = cost_src.read_text(encoding="utf-8")
        return out
    except Exception as exc:
        raise HTTPException(status_code=503,
                            detail=f"cannot read sources: {exc}")

@app.get("/api/preflight/livedata")
async def preflight_livedata() -> dict:
    """Live ACE/slot identities + head-mode context for the in-browser
    preflight, in the exact shape preflight_core.build_report expects. Keeps the
    slot filtering (rfid/override only) and head-mode resolution single-source on
    the backend - the browser never re-derives it."""
    live_slots = await _live_slots_async()
    head_ctx = await _head_mode_context()
    return {
        "live_slots": live_slots,
        "head_ctx":   head_ctx,
        # What "eject all after the print" winds out (every occupied slot
        # of a connected unit, minus the eject lock; same rule as the web
        # preflight's ejectSpools) and the locked slots themselves.
        **(await _eject_live_async()),
        # The estimate's inputs, read fresh from ace.cfg on every run: the
        # worker outlives many preflights in one tab.
        "cost_params": _swap_cost_params(),
    }

_cfg_scalar_cache: dict = {"mtime": 0.0, "values": {}}

def _read_cfg_scalars() -> dict:
    try:
        st = Path(_resolve_cfg_path()).stat()
    except OSError:
        return _cfg_scalar_cache["values"]
    if st.st_mtime == _cfg_scalar_cache["mtime"]:
        return _cfg_scalar_cache["values"]
    try:
        text = Path(_resolve_cfg_path()).read_text(encoding="utf-8")
        main, _per_ace = _extract_params(text)
    except Exception:
        return _cfg_scalar_cache["values"]
    _cfg_scalar_cache["mtime"] = st.st_mtime
    _cfg_scalar_cache["values"] = main
    return main

def _read_display_index_base() -> int:
    """ace.cfg is the source of truth, with the env-var (passed by the
    Klipper-side spawn) as a fallback for setups where multiace-web
    was started by /etc/init.d/S98multiace-web (which doesn't forward
    the cfg value) instead of by ace.py's _spawn_multiace_web."""
    scalars = _read_cfg_scalars()
    raw = scalars.get("display_index_base")
    if raw is None:
        raw = os.environ.get("MULTIACE_DISPLAY_INDEX_BASE", "0")
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return 0
    return 0 if v < 0 else (1 if v > 1 else v)

# Former shipped [ace] update_url_base (static mirror), read as unset.
_LEGACY_UPDATE_URL_BASE = "https://postapocalyptic-diy.com/software/updates"


def _read_update_cfg() -> dict[str, str]:
    """Pull update_repo, update_prerelease and update_url_base from
    ace.cfg so the Web backend uses the same source as the gcode
    ACE_UPDATE_* commands. Falls back to defaults if the cfg isn't
    parseable or keys are missing."""
    repo = "decay71/multiACE"
    prerelease = "0"
    url_base = ""
    try:
        text = Path(_resolve_cfg_path()).read_text(encoding="utf-8")
        main, _per_ace = _extract_params(text)
        if "update_repo" in main and main["update_repo"]:
            repo = main["update_repo"]
        v = main.get("update_prerelease", "").strip().lower()
        if v in ("true", "1", "yes", "on"):
            prerelease = "1"
        if "update_url_base" in main and main["update_url_base"]:
            url_base = main["update_url_base"].strip()
        # The old shipped static mirror counts as unset: updates come from
        # GitHub without anyone editing ace.cfg (same rule as ace.py).
        if url_base.rstrip("/").lower() == _LEGACY_UPDATE_URL_BASE:
            url_base = ""
    except Exception:
        pass
    return {
        "MULTIACE_UPDATE_REPO":      repo,
        "MULTIACE_UPDATE_PRERELEASE": prerelease,
        "MULTIACE_UPDATE_URL_BASE":  url_base,
    }

async def _run_update_script(args: list[str], timeout: float) -> dict:
    """Exec the bundled multiace_update.sh and capture stdout+rc."""

    if MULTIACE_MANAGED:
        raise HTTPException(
            status_code=409,
            detail="multiACE updates are managed by the platform.",
        )

    # The installed updater is preferred. The legacy
    # /home/lava/multiace/tools/multiace_update.sh path comes from the
    # firmware image and is not refreshed by online updates, so it serves
    # only as a last-resort standalone fallback.
    # The two U1 entries keep their exact order; the home-relative
    # pair is appended for a generic Klipper host and can never reorder them.
    update_script = None
    for candidate in (
        ["/home/lava/multiace_update.sh",
         "/home/lava/multiace/tools/multiace_update.sh"]
        + _user_paths("multiace_update.sh")[1:]
        + _user_paths("multiace/tools/multiace_update.sh")[1:]
    ):
        if Path(candidate).is_file():
            update_script = candidate
            break
    if update_script is None:
        raise HTTPException(
            status_code=503,
            detail=("Updater script not found at "
                    "/home/lava/multiace/tools/multiace_update.sh "
                    "or /home/lava/multiace_update.sh. "
                    "Re-run install_multiace.sh from the repo to ship it."))
    env = os.environ.copy()
    env.update(_read_update_cfg())
    # Tells install_multiace.sh that its caller IS the web backend: it must
    # not SIGTERM this process (the backend re-execs itself afterwards).
    env["MULTIACE_WEB_PID"] = str(os.getpid())
    try:
        proc = await asyncio.create_subprocess_exec(
            "bash", update_script, *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(),
                                               timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise HTTPException(status_code=504,
                                detail=f"Updater timed out after {timeout}s")
    except FileNotFoundError:
        raise HTTPException(status_code=500,
                            detail="bash not on PATH on this host")
    out = (stdout or b"").decode("utf-8", "replace")
    return {
        "ok": proc.returncode == 0,
        "rc": proc.returncode,
        "stdout": out,

        "status_lines": [
            line.split("STATUS:", 1)[1].strip()
            for line in out.splitlines() if "STATUS:" in line
        ],
    }

@app.post("/api/preflight/inbox")
async def preflight_inbox_put(file: UploadFile = File(...)) -> dict:
    """Store-only drop point for "Send to multiACE" (see _INBOX_DIR notes).
    Validates like /api/preflight but never analyses - the browser runs the
    normal Pyodide preflight on pickup."""
    raw_name = file.filename or ""
    safe_name = os.path.basename(raw_name)
    if not safe_name or safe_name in (".", "..") or "/" in safe_name or "\\" in safe_name:
        raise HTTPException(status_code=400, detail="invalid filename")
    if not safe_name.lower().endswith((".gcode", ".gco", ".g")):
        raise HTTPException(status_code=400, detail="not a g-code file")
    _INBOX_DIR.mkdir(parents=True, exist_ok=True)
    gpath, npath = _inbox_paths()
    tmp = _INBOX_DIR / "incoming.tmp"
    limit = _inbox_max_size()
    size = 0
    first = b""
    try:
        with tmp.open("wb") as fh:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                if not first:
                    first = chunk
                    for marker in _INBOX_PROCESSED_MARKERS:
                        if marker in first and not _inbox_restorable(first):
                            raise HTTPException(
                                status_code=409,
                                detail=("this file is already multiACE-"
                                        "processed - send the ORIGINAL "
                                        "slicer export, never a processed "
                                        "one (double-processing corrupts "
                                        "the swaps)"))
                size += len(chunk)
                if size > limit:
                    raise HTTPException(
                        status_code=413,
                        detail=(f"file too large for the inbox "
                                f"(> {limit//1024//1024} MB; raise via "
                                f"[ace] inbox_max_mb in ace.cfg)"))
                fh.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="empty file")
        os.replace(tmp, gpath)
        npath.write_text(safe_name, encoding="utf-8")
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    logging.info("[inbox] stored %s (%d bytes)", safe_name, size)
    return {"ok": True, "name": safe_name, "size": size}

@app.get("/api/preflight/inbox")
async def preflight_inbox_status() -> dict:
    return _inbox_status()

@app.get("/api/preflight/inbox/file")
async def preflight_inbox_file() -> Response:
    # FileResponse streams from disk - a 100+ MB gcode must never sit in the
    # U1's RAM (memavail ~600 MB) just to hand it to the browser.
    gpath, _ = _inbox_paths()
    st = _inbox_status()
    if not st["pending"]:
        raise HTTPException(status_code=404, detail="inbox empty")
    return FileResponse(gpath, media_type="text/plain; charset=utf-8",
                        filename=st["name"])

@app.delete("/api/preflight/inbox")
async def preflight_inbox_clear() -> dict:
    _inbox_clear()
    return {"ok": True}

@app.get("/api/update/check")
async def update_check() -> dict:
    return await _run_update_script(["check"], timeout=30.0)

@app.get("/api/update/status")
async def update_status() -> dict:
    return {
        "managed": MULTIACE_MANAGED,
        "owner": "platform" if MULTIACE_MANAGED else "multiACE",
    }

@app.post("/api/update/apply")
async def update_apply(force: bool = False) -> dict:

    if MULTIACE_MANAGED:
        raise HTTPException(
            status_code=409,
            detail="multiACE updates are managed by the platform.",
        )

    if not _DEBUG_FLAG_PATH.exists():
        raise HTTPException(
            status_code=409,
            detail=("Persistent updates disabled. Enable debug mode "
                    "(touch /oem/.debug) and reboot before applying "
                    "updates, otherwise the install is wiped on next "
                    "boot."))
    args = ["apply"]
    if force:
        args.append("--force")
    result = await _run_update_script(args, timeout=600.0)
    if result.get("ok") and any(
            l.startswith("done") for l in result.get("status_lines", [])):
        # The installer replaced our own files; the init script cannot be
        # driven from a lava-owned instance and SIGTERM without a restart
        # left the web dead (HW 2026-10-10). Re-exec this very process
        # with its own command line: same PID (S98's pidfile stays valid),
        # works as root and as lava. Delayed so the response gets out.
        result["web_restart"] = True
        asyncio.get_running_loop().call_later(1.5, _self_reexec)
    return result

def _self_reexec() -> None:
    """Replace this process with a fresh copy of itself (new code)."""
    argv: list[str] = []
    try:
        with open("/proc/self/cmdline", "rb") as f:
            argv = [a.decode("utf-8", "replace")
                    for a in f.read().split(b"\0") if a]
    except Exception:
        argv = []
    if not argv or not os.path.isabs(argv[0]):
        argv = [sys.executable, "-m", "uvicorn"] + sys.argv[1:]
    _trace.info("multiace web: re-exec after update: %s", " ".join(argv))
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    try:
        os.execv(argv[0], argv)
    except Exception as e:
        _trace.error("multiace web: re-exec failed (%s) - restart "
                     "S98multiace-web or reboot", e)

_DEBUG_FLAG_PATH = Path("/oem/.debug")

async def _sudo_run(argv: list[str], timeout: float = 5.0) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return 124, "timeout"
        return proc.returncode or 0, (out or b"").decode("utf-8", "replace")
    except FileNotFoundError:
        return 127, "sudo not on PATH"

@app.get("/api/debug-mode")
async def debug_mode_get() -> dict:
    return {"enabled": _DEBUG_FLAG_PATH.exists()}

async def _set_debug_flag(enable: bool) -> str:
    """Create or remove /oem/.debug. The service normally runs as root
    (S98), so the direct file operation is the primary path; sudo with
    the multiace-debug sudoers rule is the fallback for a service that
    runs as lava."""
    try:
        if enable:
            _DEBUG_FLAG_PATH.touch()
        else:
            _DEBUG_FLAG_PATH.unlink()
        return "direct"
    except FileNotFoundError:
        return "already removed"
    except PermissionError:
        pass
    argv = (["/usr/bin/touch", str(_DEBUG_FLAG_PATH)] if enable
            else ["/bin/rm", "-f", str(_DEBUG_FLAG_PATH)])
    rc, out = await _sudo_run(argv)
    if rc != 0:
        raise HTTPException(
            status_code=500,
            detail=(f"{'touch' if enable else 'rm'} /oem/.debug failed: no "
                    f"write access as this user and sudo failed (rc={rc}): "
                    f"{out.strip()}. Either run the web service as root "
                    "(S98 default) or install the sudoers drop-in "
                    "/etc/sudoers.d/multiace-debug via install_multiace.sh."))
    return out

@app.post("/api/debug-mode/enable")
async def debug_mode_enable() -> dict:
    out = await _set_debug_flag(True)
    return {"enabled": _DEBUG_FLAG_PATH.exists(), "stdout": out}

@app.post("/api/debug-mode/disable")
async def debug_mode_disable() -> dict:
    if not _DEBUG_FLAG_PATH.exists():
        return {"enabled": False, "stdout": "already disabled"}
    out = await _set_debug_flag(False)
    return {"enabled": _DEBUG_FLAG_PATH.exists(), "stdout": out}

@app.post("/api/reboot")
async def reboot() -> dict:

    try:
        result = await _mr_post("/machine/reboot", timeout=10.0)
        return {"ok": True, "moonraker": result}
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502,
                            detail=f"moonraker reboot failed: {e}")

FLUIDD_CAMERA_NAME = "multiACE"
# Mirrors what Fluidd itself writes for an "HTTP Page" camera (read back
# from a hand-made entry): service 'iframe', location 'printer'. 'uid' and
# 'source' are server-managed and must NOT be sent. The URL stays RELATIVE
# so it is the same origin as Fluidd and goes through our nginx block,
# inheriting the Moonraker-managed auth - an absolute http:// one breaks
# as soon as the user reaches Fluidd over https. 16:9 is Fluidd's own
# default and what the other cameras in the row use, so the card lines up
# with them; the panel handles the reduced height by itself (the loadout
# row steps aside below 200px, the cards below that). Only ever applied to
# a NEW entry - an existing camera keeps whatever the user set.
FLUIDD_CAMERA = {
    "name": FLUIDD_CAMERA_NAME,
    "location": "printer",
    "service": "iframe",
    "stream_url": "/multiace/?panel=1",
    "snapshot_url": "",
    "aspect_ratio": "16:9",
    "target_fps": 15,
    "target_fps_idle": 5,
    "enabled": True,
    "icon": "mdiWebcam",
}

@app.post("/api/fluidd-camera")
async def fluidd_camera() -> dict:
    """Register the panel as a camera in Fluidd, via Moonraker.

    Fluidd keeps cameras in Moonraker's database, so this is a plain
    POST - no config file to edit and nothing to restart. Deliberately a
    button rather than something the installer does: it changes the
    user's own Fluidd dashboard, and nobody should find a camera there
    they did not ask for.

    Idempotent: an existing entry of the same name is reported and left
    alone, so a second click cannot overwrite a URL or aspect ratio the
    user has adjusted by hand.
    """
    try:
        listing = await _mr_get("/server/webcams/list")
        cams = (listing.get("result") or {}).get("webcams") or []
        for cam in cams:
            if str(cam.get("name", "")).strip().lower() \
                    == FLUIDD_CAMERA_NAME.lower():
                return {"ok": True, "existed": True,
                        "stream_url": cam.get("stream_url", "")}
        result = await _mr_post("/server/webcams/item", FLUIDD_CAMERA,
                                timeout=10.0)
        return {"ok": True, "existed": False, "moonraker": result}
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502,
                            detail=f"moonraker: {e}")

WEBCAM_BASE = os.environ.get("MULTIACE_WEBCAM_BASE", "")

def _webcam_base() -> str:
    """Where a relative camera URL ('/webcam/?action=stream') points.

    Moonraker stores those relative to the printer's own web root, not to
    Moonraker's port, so strip the port off MOONRAKER_URL rather than
    reusing it whole."""
    if WEBCAM_BASE:
        return WEBCAM_BASE.rstrip("/")
    m = re.match(r"^(https?)://([^/:]+)", MOONRAKER_URL)
    if not m:
        return "http://127.0.0.1"
    return f"{m.group(1)}://{m.group(2)}"

def _abs_webcam_url(url: str) -> str:
    if not url:
        return ""
    if url.startswith(("http://", "https://")):
        return url
    return f"{_webcam_base()}/{url.lstrip('/')}"

def _webcam_kind(service: str) -> str:
    svc = service.lower()
    if svc == "iframe":
        return "iframe"
    if "webrtc" in svc:
        return "webrtc"
    return "mjpeg"

def _iframe_url(url: str) -> str:
    """An iframe camera is a page the BROWSER loads, so it keeps a
    relative URL relative to the printer's web root (same host as this
    UI behind nginx) instead of the backend's view of the host."""
    if url.startswith(("http://", "https://")):
        return url
    return "/" + url.lstrip("/")

async def _list_webcams() -> tuple[list, str]:
    """Every camera the Control tab can show, in Moonraker's order.

    Our own Fluidd panel entry is never listed: it is an iframe pointing
    back at this UI, and embedding it in the UI's own page would be a
    mirror tunnel rather than a camera. Disabled and URL-less entries are
    skipped too. Returns (cameras, reason-if-none)."""
    try:
        listing = await _mr_get("/server/webcams/list")
    except Exception as e:
        # httpx timeouts have an empty message: name the error then.
        return [], f"moonraker: {str(e) or type(e).__name__}"
    out = []
    for cam in (listing.get("result") or {}).get("webcams") or []:
        name = str(cam.get("name", ""))
        if name.strip().lower() == FLUIDD_CAMERA_NAME.lower():
            continue
        if cam.get("enabled") is False:
            continue
        stream = str(cam.get("stream_url") or "")
        if not stream:
            continue
        service = str(cam.get("service") or "mjpegstreamer")
        kind = _webcam_kind(service)
        out.append({
            "available": True,
            "name": name,
            "service": service,
            "kind": kind,
            "webrtc": kind == "webrtc",
            "stream_url": (_iframe_url(stream) if kind == "iframe"
                           else _abs_webcam_url(stream)),
            "snapshot_url": _abs_webcam_url(str(cam.get("snapshot_url") or "")),
            "aspect_ratio": cam.get("aspect_ratio") or "16:9",
        })
    return out, ("" if out else "no camera configured in Moonraker")

async def _resolve_webcam(name: str = "") -> dict:
    """The camera called `name`, else the first real one.

    The default prefers a streamed camera over an iframe page; an
    unknown name (camera removed or renamed in Fluidd) falls back to the
    default instead of failing, so a stale browser choice heals itself.
    """
    cams, reason = await _list_webcams()
    if not cams:
        return {"available": False, "reason": reason}
    want = (name or "").strip().lower()
    if want:
        for cam in cams:
            if cam["name"].strip().lower() == want:
                return cam
    for cam in cams:
        if cam["kind"] != "iframe":
            return cam
    return cams[0]

@app.get("/api/webcam/info")
async def webcam_info(request: Request, cam: str = "") -> dict:
    if _mock_enabled(request):
        return {**(_mock_load("mock_webcam.json") or {"available": False,
                                                      "reason": "no fixture"}),
                "mock": True}
    cams, _ = await _list_webcams()
    info = dict(await _resolve_webcam(cam))
    # The picker's list: names and kinds only, never addresses.
    info["cameras"] = [{"name": c["name"], "kind": c["kind"]} for c in cams]
    if info.get("available") and info.get("kind") == "iframe":
        # An iframe page is loaded by the browser itself; there is no
        # stream to proxy.
        info["iframe_url"] = info.pop("stream_url", "")
        info.pop("snapshot_url", None)
    elif info.get("available"):
        # The browser always goes through our proxy: the camera may live
        # on a host/port the UI's origin cannot reach, and https pages
        # refuse plain-http streams. The path is relative to the client's
        # own API base (the UI is mounted at /multiace behind nginx but
        # at / on the dev server).
        # A WebRTC camera (camera-streamer) has no MJPEG stream: the media
        # travels browser-to-camera over ICE, and only the signalling goes
        # through us.
        if info["webrtc"]:
            info["signal_path"] = "/api/webcam/webrtc-signal"
        else:
            info["proxy_path"] = "/api/webcam/stream"
        info["snapshot_path"] = "/api/webcam/snapshot"
        info.pop("stream_url", None)
        info.pop("snapshot_url", None)
    return info

@app.get("/api/webcam/stream")
async def webcam_stream(request: Request, cam: str = ""):
    """Pipe the camera's MJPEG stream through this service."""
    from fastapi.responses import StreamingResponse

    if _mock_enabled(request):
        raise HTTPException(503, "webcam stream unavailable in mock mode")
    info = await _resolve_webcam(cam)
    if not info.get("available") or info.get("kind") != "mjpeg":
        raise HTTPException(503, info.get("reason") or "no MJPEG webcam")

    client = httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=None))
    try:
        upstream = await client.send(
            client.build_request("GET", info["stream_url"]), stream=True)
        upstream.raise_for_status()
    except httpx.HTTPError as e:
        await client.aclose()
        raise HTTPException(502, f"webcam: {e}")

    async def _pump():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        except httpx.HTTPError:
            return
        finally:
            await upstream.aclose()
            await client.aclose()

    ctype = upstream.headers.get(
        "content-type", "multipart/x-mixed-replace; boundary=boundarydonotcross")
    return StreamingResponse(_pump(), media_type=ctype,
                             headers={"Cache-Control": "no-store"})

@app.post("/api/webcam/webrtc-signal")
async def webcam_webrtc_signal(request: Request, cam: str = "") -> dict:
    """Relay one leg of the browser<->camera SDP handshake.

    camera-streamer sends no CORS headers and answers OPTIONS with 501, so
    a browser POST straight to it is blocked at the preflight. From the
    browser's side this is same-origin; httpx talks to the camera directly,
    where CORS does not apply."""
    if _mock_enabled(request):
        raise HTTPException(503, "webrtc signalling unavailable in mock mode")
    info = await _resolve_webcam(cam)
    if not info.get("available") or not info.get("webrtc"):
        raise HTTPException(503, info.get("reason") or "no WebRTC camera")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "invalid JSON")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(info["stream_url"], json=body)
            r.raise_for_status()
            return r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise HTTPException(502, f"webrtc signal: {e}")

@app.get("/api/webcam/snapshot")
async def webcam_snapshot(request: Request, cam: str = ""):
    if _mock_enabled(request):
        raise HTTPException(503, "webcam snapshot unavailable in mock mode")
    info = await _resolve_webcam(cam)
    url = info.get("snapshot_url") or ""
    if not info.get("available") or not url:
        raise HTTPException(503, info.get("reason") or "no webcam snapshot")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(url)
            r.raise_for_status()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"webcam: {e}")
    return Response(content=r.content,
                    media_type=r.headers.get("content-type", "image/jpeg"),
                    headers={"Cache-Control": "no-store"})

CONSOLE_BUFFER_MAX = int(os.environ.get("MULTIACE_CONSOLE_BUFFER", "300"))
_console_lines: deque = deque(maxlen=CONSOLE_BUFFER_MAX)
_next_console_id = 0

_HTML_TAG_RE = re.compile(r"<[^>]+>")

def _console_text(text: str) -> str:
    """Klipper messages from some modules carry colour markup (Fluidd
    renders it); the console shows plain text."""
    return html.unescape(_HTML_TAG_RE.sub("", text))

def _console_kind(text: str) -> str:
    s = (text or "").strip()
    body = s[3:].strip() if s.startswith("// ") else s
    if body.startswith("!!") or "Error:" in body:
        return "error"
    if s.startswith("//"):
        return "response"
    return "command"

def _record_console_line(text: str) -> dict | None:
    """Append one Klipper console line to the ring buffer.

    Fed by the Moonraker websocket that already powers the error
    notifications, so the console costs no extra printer polling."""
    global _next_console_id
    if not isinstance(text, str) or not text.strip():
        return None
    text = _console_text(text)
    if not text.strip():
        return None
    _next_console_id += 1
    line = {"id": _next_console_id, "ts": time.time(),
            "msg": text.rstrip(), "kind": _console_kind(text)}
    _console_lines.append(line)
    return line

_console_seeded = False
_console_seed_lock = asyncio.Lock()

async def _seed_console_from_gcode_store() -> None:
    """Backfill the buffer from Moonraker's own history, once, so a freshly
    started backend does not show an empty console.

    Live lines that arrived before the first view are part of that history
    too, so the history replaces them; only lines newer than the request
    are kept, because the history cannot contain those yet."""
    global _next_console_id, _console_seeded
    async with _console_seed_lock:
        if _console_seeded:
            return
        started = time.time()
        try:
            data = await _mr_get(f"/server/gcode_store?count={CONSOLE_BUFFER_MAX}")
        except Exception:
            return
        entries = (data.get("result") or {}).get("gcode_store") or []
        newer = [ln for ln in _console_lines if ln["ts"] >= started]
        _console_lines.clear()
        for e in entries:
            msg = e.get("message")
            if not msg:
                continue
            msg = _console_text(str(msg))
            if not msg.strip():
                continue
            _next_console_id += 1
            _console_lines.append({
                "id": _next_console_id,
                "ts": float(e.get("time") or time.time()),
                "msg": msg.rstrip(),
                "kind": ("command" if e.get("type") == "command"
                         else _console_kind(msg)),
            })
        for ln in newer:
            _next_console_id += 1
            ln["id"] = _next_console_id
            _console_lines.append(ln)
        _console_seeded = True

@app.get("/api/console-logs")
async def console_logs(request: Request, lines: int = 100,
                       since_id: int = 0) -> dict:
    """Recent console lines, read only. `since_id` returns only what is
    newer, so a poller stays incremental."""
    n = max(1, min(int(lines or 100), CONSOLE_BUFFER_MAX))
    if _mock_enabled(request):
        mock = _mock_load("mock_console.json") or {"lines": []}
        out = [ln for ln in mock.get("lines", []) if ln.get("id", 0) > since_id]
        return {"lines": out[-n:], "mock": True}
    if not _console_seeded:
        await _seed_console_from_gcode_store()
    out = [ln for ln in _console_lines if ln["id"] > since_id]
    return {"lines": out[-n:], "buffer_max": CONSOLE_BUFFER_MAX}

# ---------------------------------------------------------------------------
# Live print control: verbs, not G-code
# ---------------------------------------------------------------------------
#
# The Control tab does what tapping the printer's own screen does mid-print.
# Nothing here forwards a string from the browser: each request is a verb
# from a fixed list plus a number, and the number is clamped SERVER-side, so
# a stale page, a curl or a slider that fires an out-of-range value on touch
# all land on the same ceiling.

#: Verb -> (min, max). Speed, fan, pause/resume/cancel are not hardware
#: risks (worst case: a ruined print). Flow and the heaters are: M221 at a
#: high value is sustained over-extrusion, and a temperature above the
#: material's range carbonises filament in the melt zone.
PRINT_CONTROL_RANGES = {
    "speed": (25.0, 300.0),
    "flow":  (75.0, 125.0),
    "fan":   (0.0, 100.0),
    "light": (0.0, 100.0),
    "exhaust": (0.0, 100.0),
    "inner":   (0.0, 100.0),
}

#: The printer's own chamber light: a single white channel, driven with
#: SET_LED. Not every Klipper printer has one, so the verb checks for it.
CHAMBER_LED = "led cavity_led"

#: Snapmaker's enclosure: the `purifier` object drives the exhaust and inner
#: fans and has its own attach detection (power_detected). The cavity
#: temperature sensor is part of the printer itself and reads without an
#: enclosure too.
PURIFIER = "purifier"
CAVITY_SENSOR = "temperature_sensor cavity"

#: Stock's AI camera check. It needs the chamber light, which stock turns on
#: itself at DEFECT_DETECTION_START, so the light must not be switched off
#: while it is watching a print.
DEFECT_DETECTION = "defect_detection"

#: Z babystep is the damaging control: it moves the nozzle relative to the
#: bed while printing, and repeated negative steps drive it into the plate.
#: Discrete steps only (the UI has buttons, never a slider), and a
#: cumulative floor, because the situation where a user keeps pressing
#: "down" is the one where the next press does damage.
BABYSTEP_MAX_STEP_MM = 0.05
BABYSTEP_MAX_TOTAL_MM = 0.5

#: Fallback heater ceilings, used only when Moonraker's config cannot be
#: read. Klipper's own max_temp is the real limit and is read from the config.
DEFAULT_HEATER_LIMITS = {"nozzle": (0.0, 300.0), "bed": (0.0, 120.0)}

_EXTRUDERS = ["extruder"] + ["extruder%d" % i for i in range(1, 4)]

class PrintControl(BaseModel):
    verb: str
    value: float | None = None

#: Cumulative babystep for the current print. Reset when a print starts (see
#: _on_status_update), not on page reload: a reload must not hand back the
#: other half of the allowance, and printing the same file again is a new
#: print.
_babystep_state: dict = {"total": 0.0}

def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))

def _moonraker_error(resp: "httpx.Response") -> str:
    """Moonraker's own message for a failed request. Its JSON error carries a
    full Python traceback, which is no use in the panel; the message is."""
    try:
        err = resp.json().get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
    except (ValueError, AttributeError):
        pass
    return resp.text

_LAST_PRINT_STATUS: dict = {}
_LAST_PRINT_STATUS_TS: float = 0.0

async def _print_status() -> dict:
    """Raw Moonraker status for the Control tab. A query of its own, so the
    shared state poll does not grow for a tab most people have closed.

    Homing-gated like _query_state_gated: while ace.py's homing flag is
    fresh, the last result is served instead of polling Moonraker, because
    that I/O competes with the homing probe and bed mesh."""
    global _LAST_PRINT_STATUS, _LAST_PRINT_STATUS_TS
    now = time.time()
    if _homing_active():
        if _LAST_PRINT_STATUS and (now - _LAST_PRINT_STATUS_TS) <= _STATUS_CACHE_TTL:
            return _LAST_PRINT_STATUS
        # No usable cache: wait briefly for the homing window to close.
        deadline = now + _GATE_WAIT_MAX
        while _homing_active() and time.time() < deadline:
            await asyncio.sleep(0.05)
    objs = ["toolhead", "print_stats", "display_status", "virtual_sdcard",
            "gcode_move", "fan", "heater_bed", CHAMBER_LED, PURIFIER,
            CAVITY_SENSOR, DEFECT_DETECTION] + _EXTRUDERS
    data = await _mr_get("/printer/objects/query?"
                         + "&".join(o.replace(" ", "%20") for o in objs))
    status = data.get("result", {}).get("status", {}) or {}
    _LAST_PRINT_STATUS = status
    _LAST_PRINT_STATUS_TS = time.time()
    return status

def _active_extruder(status: dict) -> str:
    name = str((status.get("toolhead") or {}).get("extruder") or "extruder")
    return name if name in _EXTRUDERS else "extruder"

def _pct(v, default=100.0):
    try:
        return round(float(v) * 100.0, 1)
    except (TypeError, ValueError):
        return default

def _chamber_light_pct(status: dict):
    """Chamber light brightness in percent, or None when the printer has
    no such LED. color_data is [[r, g, b, w]]; the light is the white
    channel."""
    led = status.get(CHAMBER_LED)
    if not isinstance(led, dict):
        return None
    try:
        return round(float(led["color_data"][0][3]) * 100.0, 1)
    except (KeyError, IndexError, TypeError, ValueError):
        return None

def _defect_detection_on(status: dict):
    """Whether stock's defect detection is enabled: its master switch and at
    least one of its checks. None when the printer has no such object."""
    dd = status.get(DEFECT_DETECTION)
    if not isinstance(dd, dict):
        return None
    checks = [dd.get(k) for k in ("clean_bed", "noodle", "residue", "nozzle")]
    return bool(dd.get("main_enable")) and any(
        isinstance(c, dict) and c.get("enable") for c in checks)

def _enclosure_state(status: dict):
    """Chamber temperature and, with an enclosure attached, its fans.

    None when the printer has neither the cavity sensor nor the purifier
    object, so the UI shows nothing instead of a row of dashes."""
    sensor = status.get(CAVITY_SENSOR)
    purifier = status.get(PURIFIER)
    if not isinstance(sensor, dict) and not isinstance(purifier, dict):
        return None
    out = {"temp": sensor.get("temperature") if isinstance(sensor, dict) else None,
           "attached": None, "exhaust": None, "inner": None,
           "mode": None, "desired_temp": None}
    if isinstance(purifier, dict):
        out["attached"] = bool(purifier.get("power_detected"))
        mode = purifier.get("mode")
        out["mode"] = mode if isinstance(mode, int) and not isinstance(mode, bool) else None
        out["desired_temp"] = purifier.get("desired_chamber_temp")
        for key, fan in (("exhaust", "exhaust_fan"), ("inner", "inner_fan")):
            obj = purifier.get(fan)
            out[key] = _pct(obj.get("speed") if isinstance(obj, dict) else None, 0.0)
    return out

def _print_control_state(status: dict) -> dict:
    """Speed, flow, fan, temperatures and progress, READ BACK from
    Moonraker so a change made on the printer's display shows up here."""
    gm = status.get("gcode_move") or {}
    ext = status.get(_active_extruder(status)) or {}
    bed = status.get("heater_bed") or {}
    homing = gm.get("homing_origin") or [0, 0, 0, 0]
    try:
        z_offset = round(float(homing[2]), 3)
    except (TypeError, ValueError, IndexError):
        z_offset = 0.0
    return {
        "speed_factor":   _pct(gm.get("speed_factor")),
        "extrude_factor": _pct(gm.get("extrude_factor")),
        "fan":            _pct((status.get("fan") or {}).get("speed"), 0.0),
        "z_offset":       z_offset,
        "light":          _chamber_light_pct(status),
        "detection":      _defect_detection_on(status),
        "enclosure":      _enclosure_state(status),
        "nozzle": {"temp": ext.get("temperature"), "target": ext.get("target")},
        "bed":    {"temp": bed.get("temperature"), "target": bed.get("target")},
        "progress": round(float(
            (status.get("virtual_sdcard") or {}).get("progress") or 0.0) * 100.0, 1),
        "message":  (status.get("display_status") or {}).get("message") or "",
        "state":    (status.get("print_stats") or {}).get("state") or "",
        "filename": (status.get("print_stats") or {}).get("filename") or "",
    }

_KLIPPER_CFG_TTL = 300.0
_klipper_cfg_cache: dict = {"ts": 0.0, "settings": None}

async def _klipper_settings() -> dict:
    """Klipper's parsed config, cached: it only changes on a Klipper
    restart, and the query must not add Moonraker load during homing."""
    c = _klipper_cfg_cache
    if c["settings"] is not None and (
            time.time() - c["ts"] < _KLIPPER_CFG_TTL or _homing_active()):
        return c["settings"]
    if _homing_active():
        return {}
    cfg = await _mr_get("/printer/objects/query?configfile")
    settings = ((cfg.get("result") or {}).get("status") or {}) \
        .get("configfile", {}).get("settings", {}) or {}
    c["settings"], c["ts"] = settings, time.time()
    return settings

async def _heater_limits(which: str, extruder: str = "extruder") -> tuple[float, float]:
    """(min, max) for a heater, from Klipper's own config (min_temp and
    max_temp), never hardcoded: a different hotend has different limits.

    There is no per-material ceiling. Stock loads and unloads above a
    material's printing range (PLA loads at 250), so a tighter cap here would
    stop someone heating up to clear a clog. A target below the range is a
    standby temperature set on purpose and is not raised, and 0 is off."""
    lo, hi = DEFAULT_HEATER_LIMITS.get(which, (0.0, 250.0))
    section = extruder if which == "nozzle" else "heater_bed"
    try:
        settings = await _klipper_settings()
        block = settings.get(section) or {}
        if block.get("min_temp") is not None:
            lo = max(lo, float(block["min_temp"]))
        if block.get("max_temp") is not None:
            hi = min(hi, float(block["max_temp"]))
    except Exception:
        pass
    return lo, hi

async def _babystep_allowance(delta: float) -> tuple[float, str]:
    """Clamp one babystep against the per-press and per-job limits."""
    step = _clamp(delta, -BABYSTEP_MAX_STEP_MM, BABYSTEP_MAX_STEP_MM)
    total = _babystep_state["total"] + step
    if total < -BABYSTEP_MAX_TOTAL_MM:
        return 0.0, (f"-{BABYSTEP_MAX_TOTAL_MM:.2f} mm reached - "
                     "re-level instead of stepping further down")
    if total > BABYSTEP_MAX_TOTAL_MM:
        return 0.0, f"+{BABYSTEP_MAX_TOTAL_MM:.2f} mm reached"
    _babystep_state["total"] = total
    return step, ""

async def _require_object(name: str, what: str) -> dict:
    """409 unless the printer has this Klipper object: not every Klipper
    printer has a chamber light or an enclosure. Returns the status it read."""
    try:
        status = await _print_status()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"moonraker: {e}")
    if name not in status:
        raise HTTPException(409, f"this printer has no {what}")
    return status

async def _require_enclosure_drivable() -> None:
    """409 unless the enclosure fans may be driven directly: an enclosure is
    attached and, outside a print, stock is not running a mode. During a
    print the fans are allowed whatever the mode (stock itself accepts
    SET_PURIFIER at any time); a running mode may override the exhaust value
    again, which the UI says. Outside a print, modes 1 to 3 drive the fans
    themselves (dynamically in cool mode), so a direct speed would compete."""
    try:
        status = await _print_status()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"moonraker: {e}")
    purifier = status.get(PURIFIER)
    if not isinstance(purifier, dict):
        raise HTTPException(409, "this printer has no enclosure")
    if not purifier.get("power_detected"):
        raise HTTPException(409, "no enclosure is attached")
    if (status.get("print_stats") or {}).get("state") in ("printing", "paused"):
        return
    if purifier.get("mode") != 0:
        raise HTTPException(409, "the enclosure is running a mode and drives "
                                 "its fans itself; stop it first")

@app.get("/api/print-control")
async def print_control_state(request: Request) -> dict:
    if _mock_enabled(request):
        return {**(_mock_load("mock_print_control.json") or {}), "mock": True}
    try:
        return _print_control_state(await _print_status())
    except httpx.HTTPError as e:
        raise HTTPException(502, f"moonraker: {e}")

@app.post("/api/print-control")
async def print_control(request: Request, req: PrintControl) -> dict:
    """A whitelisted verb + value, never a raw string from the UI.

    Returns the APPLIED value so the UI can snap back to the truth: an
    out-of-range request is clamped, not silently rejected, because a
    slider that keeps showing 400 % after the printer refused it is a
    slider that lies about the machine."""
    verb = (req.verb or "").strip().lower()
    value = req.value
    mocked = _mock_enabled(request)

    if verb in PRINT_CONTROL_RANGES:
        if value is None:
            raise HTTPException(status_code=400, detail=f"{verb} needs a value")
        lo, hi = PRINT_CONTROL_RANGES[verb]
        applied = _clamp(value, lo, hi)
        if verb == "speed":
            script = f"M220 S{applied:.0f}"
        elif verb == "flow":
            script = f"M221 S{applied:.0f}"
        elif verb == "fan":
            # Percent in, 0-255 out: the UI thinks in percent and M106
            # does not.
            script = f"M106 S{round(applied * 255 / 100):d}"
        elif verb in ("exhaust", "inner"):
            # One enclosure fan directly (stock SET_PURIFIER). SPEED=0 starts
            # stock's delayed turn-off rather than stopping at once.
            if not mocked:
                await _require_enclosure_drivable()
            script = f"SET_PURIFIER FAN={verb} SPEED={applied / 100:.2f}"
        else:
            if not mocked:
                status = await _require_object(CHAMBER_LED, "chamber light")
                printing = (status.get("print_stats") or {}).get("state") in (
                    "printing", "paused")
                if applied < 100 and printing and _defect_detection_on(status):
                    raise HTTPException(
                        409, "the light stays on during a print while defect "
                             "detection is enabled: its camera check needs it")
            script = f"SET_LED LED=cavity_led WHITE={applied / 100:.2f} TRANSMIT=1"
    elif verb in ("nozzle", "bed"):
        if value is None:
            raise HTTPException(status_code=400, detail=f"{verb} needs a value")
        heater = "heater_bed"
        if verb == "nozzle":
            try:
                heater = _active_extruder(await _print_status())
            except Exception:
                heater = "extruder"
        lo, hi = await _heater_limits(verb, heater)
        # 0 is "off" and is always allowed: the material range is a floor
        # for printing, not for switching the heater off.
        applied = 0.0 if value <= 0 else _clamp(value, lo, hi)
        script = f"SET_HEATER_TEMPERATURE HEATER={heater} TARGET={applied:.0f}"
    elif verb == "babystep":
        if value is None:
            raise HTTPException(status_code=400, detail="babystep needs a value")
        applied, refused = await _babystep_allowance(value)
        if refused:
            return {"ok": False, "verb": verb, "applied": 0.0,
                    "total_mm": _babystep_state["total"], "detail": refused}
        script = f"SET_GCODE_OFFSET Z_ADJUST={applied:.3f} MOVE=1"
    elif verb == "enclosure_off":
        # Back to idle and both fans off NOW. Plain MODE=0 only starts stock's
        # delayed turn-off (180 s by default); the two DELAY_OFF=0 parameters
        # stop them at once. The other modes (cool, preheat, hot chamber) are
        # not driven from here: they take extra parameters, and during a print
        # stock sets them from the sliced file.
        applied = None
        if not mocked:
            await _require_object(PURIFIER, "enclosure")
        script = ("SET_PURIFIER_MODE MODE=0 EXHAUST_FAN_DELAY_OFF=0 "
                  "INNER_FAN_DELAY_OFF=0")
    elif verb in ("pause", "resume", "cancel"):
        applied = None
        script = {"pause": "PAUSE", "resume": "RESUME",
                  "cancel": "CANCEL_PRINT"}[verb]
    else:
        raise HTTPException(status_code=400, detail=f"unknown verb: {verb}")

    if mocked:
        # Mock mode never contacts Moonraker: it has to work with no
        # printer attached.
        return {"ok": True, "verb": verb, "applied": applied,
                "script": script, "mock": True}
    queued = False
    try:
        await _mr_post("/printer/gcode/script", {"script": script}, timeout=30.0)
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code,
                            detail=f"moonraker: {_moonraker_error(e.response)}")
    except httpx.ReadTimeout:
        # The request reached Moonraker but the command has not finished:
        # /printer/gcode/script only returns once it has run, and a
        # multiACE swap holds Klipper's queue for minutes. The command is
        # queued and WILL run, so report that instead of an error, or a
        # second press sends it twice.
        queued = True
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"moonraker: {e}")
    out = {"ok": True, "verb": verb, "applied": applied, "script": script}
    if queued:
        out["queued"] = True
    if verb == "babystep":
        out["total_mm"] = round(_babystep_state["total"], 3)
    return out

@app.get("/api/print-control/limits")
async def print_control_limits() -> dict:
    """The clamps the UI should render, so a slider cannot even offer a
    value the server will refuse. The server check stays regardless: this
    is convenience, not the guard."""
    try:
        extruder = _active_extruder(await _print_status())
    except Exception:
        extruder = "extruder"
    nozzle = await _heater_limits("nozzle", extruder)
    bed = await _heater_limits("bed")
    return {
        "ranges": {k: {"min": v[0], "max": v[1]}
                   for k, v in PRINT_CONTROL_RANGES.items()},
        "nozzle": {"min": nozzle[0], "max": nozzle[1]},
        "bed":    {"min": bed[0], "max": bed[1]},
        "babystep": {"step": BABYSTEP_MAX_STEP_MM,
                     "total": BABYSTEP_MAX_TOTAL_MM,
                     "used": round(_babystep_state["total"], 3)},
    }

#: Restarts the Control tab can ask for: a fixed list, each one a single
#: Moonraker call. Klipper's firmware restart reloads its config and
#: reconnects the MCUs; the printer restart reboots the onboard computer.
RESTART_ACTIONS = {"firmware": "/printer/firmware_restart",
                   "printer": "/machine/reboot"}

class RestartRequest(BaseModel):
    behavior: str

async def _is_printing() -> bool:
    """True while a print is running or paused. Fresh from Moonraker, never
    the homing cache: a stale "idle" is how a restart kills a print.

    503 means Klipper is down. That is exactly when a firmware restart is
    needed, and nothing is printing then, so it must not block it."""
    try:
        data = await _mr_get("/printer/objects/query?print_stats")
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 503:
            return False
        raise HTTPException(502, f"moonraker: {e}")
    except httpx.HTTPError as e:
        raise HTTPException(502, f"moonraker: {e}")
    state = (((data.get("result") or {}).get("status") or {})
             .get("print_stats") or {}).get("state")
    return state in ("printing", "paused")

def _moonraker_is_local() -> bool:
    from urllib.parse import urlparse
    host = (urlparse(MOONRAKER_URL).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")

def _local_reboot_command():
    """The reboot binary, when this process may and should reboot the machine
    itself: it runs as root on the same machine as Moonraker, so rebooting this
    machine is rebooting the printer. A backend on a dev box talking to a remote
    printer, or one that is not root, never qualifies."""
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0 or not _moonraker_is_local():
        return None
    # reboot lives in /usr/sbin, which the service's own PATH (set by the init
    # script: .local/bin:/usr/bin:/bin) does not include.
    return shutil.which("reboot") or shutil.which("reboot", path="/usr/sbin:/sbin")

async def _reboot_here(cmd: str) -> None:
    """Run reboot without waiting for the machine to go down."""
    try:
        proc = await asyncio.create_subprocess_exec(
            cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=10.0)
    except asyncio.TimeoutError:
        return   # still going down: that is what a reboot looks like from here
    except OSError as e:
        raise HTTPException(500, f"reboot: {e}")
    if proc.returncode:
        raise HTTPException(500, f"reboot failed (rc={proc.returncode}): "
                                 f"{(out or b'').decode('utf-8', 'replace').strip()}")

def _printer_reboot_possible() -> bool:
    """False where the printer cannot be rebooted from here: Moonraker runs
    its reboot through sudo, and a machine without sudo (the Snapmaker U1)
    only reboots when this process may run reboot itself (root, same
    machine). On an SSH install the web service runs as lava."""
    if _local_reboot_command() is not None:
        return True
    return not (_moonraker_is_local() and shutil.which("sudo") is None)


@app.get("/api/restart")
async def restart_capability() -> dict:
    """Which restarts the web can do on this printer."""
    return {"firmware": True, "printer": _printer_reboot_possible()}


@app.post("/api/restart")
async def restart(request: Request, req: RestartRequest) -> dict:
    """Restart the firmware or the printer: a fixed behaviour, refused while
    a print is running and when the platform manages the install."""
    behavior = (req.behavior or "").strip().lower()
    if behavior not in RESTART_ACTIONS:
        raise HTTPException(400, f"unknown restart behavior: {behavior}")
    if MULTIACE_MANAGED:
        raise HTTPException(409, "restarts are managed by the platform.")
    if _mock_enabled(request):
        return {"ok": True, "behavior": behavior, "mock": True}
    if await _is_printing():
        raise HTTPException(409, "blocked while a print is running")
    via = "moonraker"
    try:
        await _mr_post(RESTART_ACTIONS[behavior], {}, timeout=15.0)
    except httpx.HTTPStatusError as e:
        # Moonraker's reboot runs `sudo systemctl reboot`. The Snapmaker U1
        # has neither sudo nor systemd (busybox init), so it always fails
        # there. Where this process runs as root on the printer itself, reboot
        # directly; anywhere else the failure is reported as it is.
        cmd = _local_reboot_command() if behavior == "printer" else None
        if cmd is None and behavior == "printer" \
                and not _printer_reboot_possible():
            raise HTTPException(409, "the printer cannot be rebooted from "
                                     "the web on this install - please "
                                     "restart it")
        if cmd is None:
            raise HTTPException(e.response.status_code,
                                f"moonraker: {_moonraker_error(e.response)}")
        await _reboot_here(cmd)
        via = "local"
    except (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError):
        # The request reached Moonraker, and the machine going down under
        # it is what a restart looks like from here.
        pass
    except httpx.HTTPError as e:
        raise HTTPException(502, f"moonraker: {e}")
    return {"ok": True, "behavior": behavior, "via": via}

class _PrintPrefs(BaseModel):
    bed_mesh: bool = False
    camera:   bool = False
    flow_cal: bool = False


# The send window's own choices, remembered on the printer so the web
# preflight and the slicer plugin start from the same values: the print
# preferences (bed mesh, camera, flow calibration) and what happens after
# the print. Printer settings (air print, quad, ...) are not stored here,
# the printer itself holds them (/api/orca/options).
SEND_PREFS_FILE = os.environ.get(
    "MULTIACE_SEND_PREFS_FILE",
    os.path.join(_CFG_EXT_DIR, "multiace", "send_prefs.json"),
)
_AFTER_PRINT = ("none", "unload", "eject")
_ENCLOSURE_MODES = ("auto", "custom", "off")
_ENCLOSURE_DEFAULT = {"mode": "auto", "exhaust": 60, "inner": 0}
_SEND_PREFS_DEFAULT = {"bed_mesh": False, "camera": False,
                       "flow_cal": False, "after_print": "none",
                       "keep_locked": True,
                       "enclosure": dict(_ENCLOSURE_DEFAULT)}


def _enclosure_clean(d) -> dict:
    out = dict(_ENCLOSURE_DEFAULT)
    if isinstance(d, dict):
        if d.get("mode") in _ENCLOSURE_MODES:
            out["mode"] = d["mode"]
        for k in ("exhaust", "inner"):
            try:
                out[k] = max(0, min(100, int(round(float(d[k])))))
            except (KeyError, TypeError, ValueError):
                pass
    return out


def _send_prefs_clean(d) -> dict:
    out = dict(_SEND_PREFS_DEFAULT)
    if isinstance(d, dict):
        for k in ("bed_mesh", "camera", "flow_cal", "keep_locked"):
            if k in d:
                out[k] = bool(d[k])
        if d.get("after_print") in _AFTER_PRINT:
            out["after_print"] = d["after_print"]
        out["enclosure"] = _enclosure_clean(d.get("enclosure"))
    else:
        out["enclosure"] = _enclosure_clean(None)
    return out


def _send_prefs_load() -> dict:
    try:
        return _send_prefs_clean(json.loads(
            Path(SEND_PREFS_FILE).read_text(encoding="utf-8")))
    except Exception:
        return dict(_SEND_PREFS_DEFAULT)


class _SendPrefs(BaseModel):
    """None = leave as it is."""
    bed_mesh:    bool | None = None
    camera:      bool | None = None
    flow_cal:    bool | None = None
    after_print: str | None = None
    keep_locked: bool | None = None
    enclosure:   dict | None = None


@app.get("/api/send-prefs")
async def send_prefs_get() -> dict:
    """Remembered send-window choices (print preferences, after print)."""
    return _send_prefs_load()


@app.post("/api/send-prefs")
async def send_prefs_set(req: _SendPrefs) -> dict:
    """Store the send-window choices; returns the stored set."""
    if req.after_print is not None and req.after_print not in _AFTER_PRINT:
        raise HTTPException(422, "after_print must be none, unload or eject")
    cur = _send_prefs_load()
    for k, v in req.model_dump().items():
        if v is None:
            continue
        if k == "enclosure" and isinstance(v, dict):
            # Partial update: a body with only "mode" keeps the sliders.
            v = dict(cur.get("enclosure") or {}, **v)
        cur[k] = v
    cur = _send_prefs_clean(cur)
    p = Path(SEND_PREFS_FILE)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(cur, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(p))
    except OSError as e:
        raise HTTPException(500, f"send prefs not saved: {e}")
    return cur


@app.post("/api/preflight/prefs")
async def preflight_prefs(req: _PrintPrefs) -> dict:
    """Send the preflight's print preferences to Klipper. The browser
    preflight calls this right before it uploads and starts its file."""
    if not (req.bed_mesh or req.camera or req.flow_cal):
        return {"ok": True, "sent": False}
    try:
        await _send_print_prefs(
            _print_prefs_line(req.bed_mesh, req.camera, req.flow_cal))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"ok": True, "sent": True}


@app.post("/api/upload-and-print")
async def upload_and_print(file: UploadFile = File(...)) -> dict:

    raw_name = file.filename or ""
    safe_name = os.path.basename(raw_name)
    if not safe_name or safe_name in (".", "..") or "/" in safe_name or "\\" in safe_name:
        raise HTTPException(status_code=400, detail="invalid filename")
    if not safe_name.lower().endswith((".gcode", ".gco", ".g")):
        raise HTTPException(status_code=400, detail="not a g-code file")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="empty file")
    files = {"file": (safe_name, data, file.content_type or "application/octet-stream")}
    payload = {"root": "gcodes", "print": "true"}
    try:
        async with httpx.AsyncClient(timeout=300.0) as client:
            r = await client.post(f"{MOONRAKER_URL}/server/files/upload",
                                  data=payload, files=files)
            r.raise_for_status()
            return {"ok": True, "filename": safe_name, "moonraker": r.json()}
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code,
                            detail=f"moonraker: {e.response.text}")
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"moonraker: {e}")

@app.get("/api/state")
async def get_state(request: Request) -> dict:
    """Aggregated dashboard state (ACEs + toolheads + dryer + status)."""
    if _mock_enabled(request):
        mock = dict(_mock_load(MOCK_STATE_FILE) or {})
        mock["mock"] = True
        return mock
    try:
        status = await _query_state_gated()
    except httpx.HTTPStatusError as e:
        # 503 "Klippy Host not connected" = Klipper is down (firmware_restart
        # or a full reboot in progress, or a Klipper error). Moonraker itself
        # is still up. Surface a clean transient marker instead of the raw
        # httpx error so the UI shows a "reconnecting" banner and keeps the
        # last dashboard; it recovers on the next poll once Klipper is back.
        if e.response is not None and e.response.status_code == 503:
            return {"klippy": "disconnected"}
        return {"error": f"moonraker: {e}"}
    except httpx.HTTPError as e:
        return {"error": f"moonraker: {e}"}
    return _parse_state(status)

@app.get("/api/aces")
async def list_aces() -> dict:
    """Backwards-compatible subset of /api/state - only the per-ACE list."""
    try:
        status = await _query_state_gated()
    except httpx.HTTPError as e:
        return {"aces": [], "error": f"moonraker: {e}"}
    parsed = _parse_state(status)
    return {"aces": parsed["aces"], "active_device": parsed["active_device"]}

@app.get("/api/debug")
async def get_debug() -> dict:
    """Raw moonraker dump - useful for inspecting unknown fields."""
    try:
        return await _query_state_gated()
    except httpx.HTTPError as e:
        return {"error": f"moonraker: {e}"}

_MACRO_PREFIX = "gcode_macro "
_MACRO_BUCKETS = (
    ("switch", lambda m: m.startswith("ACEA__Switch")),
    ("load",   lambda m: m.startswith("ACEB__Load") or m.startswith("ACEC__Load")),
    ("unload", lambda m: m.startswith("ACEC__Unload")),
    ("dry",    lambda m: m.startswith("ACED__Dry")),
    ("mode",   lambda m: m.startswith("ACEF__Mode") or m == "SET_ACE_MODE"),
    ("status", lambda m: m.startswith("ACEG__")),
)

@app.get("/api/macros")
async def list_macros() -> dict:
    """
    Auto-discover ACE-related gcode_macro objects from Moonraker and
    bucket them into categories that the frontend can render as button
    groups. Source of truth = whatever ace.cfg / printer.cfg defines.
    """
    try:
        data = await _mr_get("/printer/objects/list")
    except httpx.HTTPError as e:
        return {"all": [], "categorized": {}, "error": f"moonraker: {e}"}
    objs = data.get("result", {}).get("objects", []) or []
    macros = sorted(
        o[len(_MACRO_PREFIX):]
        for o in objs
        if isinstance(o, str) and o.startswith(_MACRO_PREFIX)
        and ("ACE" in o or o.endswith(" SET_ACE_MODE"))
    )
    cats: dict[str, list[str]] = {name: [] for name, _ in _MACRO_BUCKETS}
    cats["other"] = []
    for m in macros:
        for name, pred in _MACRO_BUCKETS:
            if pred(m):
                cats[name].append(m)
                break
        else:
            cats["other"].append(m)
    return {"all": macros, "categorized": cats}

def _gcode_kv(key: str, value) -> str:
    """One KEY=VALUE token for a gcode command line. A value with spaces
    ('Matte Black') breaks Klipper's parser as bare KEY=Matte Black -> the
    Snapmaker fork's _get_extended_params supports KEY="value with spaces"
    on every firmware tree (1.4.1..1.5.2, verified), so quote when needed.
    First strip the chars that break BEFORE quoting can help: #*; abort the
    extended_r arg match entirely (they never reach the quote handler), and
    a "/' inside would close the quote early. None of these belong in a
    filament label/vendor; # never survives to the table anyway."""
    s = str(value)
    for bad in ('#', '*', ';', '"', "'"):
        s = s.replace(bad, '')
    if ' ' in s or '\t' in s:
        return f'{key}="{s}"'
    return f'{key}={s}'


@app.post("/api/macro-batch", status_code=202)
async def run_macro_batch(req: MacroBatchRequest) -> dict:

    if not req.commands:
        raise HTTPException(status_code=400, detail="no commands")
    lines = []
    for c in req.commands:
        parts = [c.name]
        if c.args:
            for k, v in c.args.items():
                parts.append(_gcode_kv(k, v))
        lines.append(" ".join(parts))
    script = "\n".join(lines)

    async def _dispatch():
        try:
            await _mr_post("/printer/gcode/script", {"script": script},
                           timeout=None)
        except Exception as e:
            _trace.warning("macro-batch dispatch failed: %s", e)

    asyncio.create_task(_dispatch())
    _trace.info("macro-batch: dispatched %d commands to Moonraker", len(lines))
    return {"ok": True, "count": len(lines), "script_lines": lines}

SPOOL_DB_PATH = os.environ.get(
    "MULTIACE_SPOOL_DB",
    os.path.join(_CFG_DIR, "persistent", "multiace_spools.json"))

@app.get("/api/spools/export")
async def export_spools() -> Response:
    """Download the spool table as JSON (the off-printer backup). Read-only
    - Klipper stays the only writer of this file."""
    p = Path(SPOOL_DB_PATH)
    if not p.exists():
        raise HTTPException(404, "no spool table yet")
    return Response(
        content=p.read_text(encoding="utf-8"),
        media_type="application/json",
        headers={"Content-Disposition":
                 'attachment; filename="multiace_spools.json"'})

class _SendOptions(BaseModel):
    """Printer settings a slicer plugin shows before sending. None = leave
    as it is."""
    airprint:  bool | None = None
    quad:      bool | None = None
    noodle:    bool | None = None
    clean_bed: bool | None = None
    led_off:   bool | None = None
    replenish: bool | None = None
    # detection sensitivity, "high" or "low"
    noodle_sens:    str | None = None
    clean_bed_sens: str | None = None
    # [ace_bg_swap] initial_load (background load at print start)
    bg_initial: bool | None = None


async def _send_options_now() -> dict:
    """Current value of every setting the send window offers. A key is
    missing when the printer does not report it (older firmware, module
    not loaded), so the window can leave that switch out."""
    status = await _query_state_gated()
    ace = status.get("ace") or {}
    ptc = status.get("print_task_config") or {}
    out: dict = {}
    if "airprint_detection" in ace:
        out["airprint"] = bool(ace.get("airprint_detection"))
    if "quad_replenish" in ace:
        out["quad"] = bool(ace.get("quad_replenish"))
    if "end_led_turn_off" in ptc:
        out["led_off"] = bool(ptc.get("end_led_turn_off"))
    if "auto_replenish_filament" in ptc:
        out["replenish"] = bool(ptc.get("auto_replenish_filament"))
    try:
        data = await _mr_get("/printer/objects/query?defect_detection")
        dd = (data.get("result", {}).get("status", {})
              .get("defect_detection") or {})
    except Exception:
        dd = {}
    main_on = bool(dd.get("main_enable", True))
    for key, name in (("noodle", "noodle"), ("clean_bed", "clean_bed")):
        part = dd.get(name)
        if isinstance(part, dict) and "enable" in part:
            out[key] = main_on and bool(part.get("enable"))
        if isinstance(part, dict) and part.get("sensitivity") in ("high", "low"):
            out[key + "_sens"] = part["sensitivity"]
    out["_defect_main"] = main_on
    bg = status.get("ace_bg_swap") or {}
    if "initial_load" in bg:
        out["bg_initial"] = bool(bg.get("initial_load"))
    return out


def _send_option_commands(now: dict, want: dict) -> list[str]:
    """The gcode lines that take the printer from `now` to `want`. Only
    changed settings produce a line: the multiACE setters rewrite the
    config file on every call."""
    cmds: list[str] = []

    def changed(key):
        return (want.get(key) is not None and key in now
                and bool(want[key]) != bool(now[key]))

    if changed("airprint"):
        cmds.append("ACE_SET_AIRPRINT_DETECTION ENABLE=%d"
                    % int(bool(want["airprint"])))
    if changed("quad"):
        cmds.append("ACE_SET_QUAD_REPLENISH ENABLE=%d"
                    % int(bool(want["quad"])))
    if changed("bg_initial"):
        cmds.append("ACE_BG_SET_INITIAL_LOAD ENABLE=%d"
                    % int(bool(want["bg_initial"])))
    parts = []
    for key, arg in (("noodle", "NOODLE_ENABLE"),
                     ("clean_bed", "CLEAN_BED_ENABLE")):
        if changed(key):
            parts.append("%s=%d" % (arg, int(bool(want[key]))))
    for key, arg in (("noodle_sens", "NOODLE_SENSITIVITY"),
                     ("clean_bed_sens", "CLEAN_BED_SENSITIVITY")):
        v = want.get(key)
        if v in ("high", "low") and key in now and v != now[key]:
            parts.append("%s=%s" % (arg, v))
    if parts:
        if (not now.get("_defect_main", True)
                and any(p.endswith("=1") for p in parts)):
            parts.insert(0, "MAIN_ENABLE=1")
        cmds.append("DEFECT_DETECTION_CONFIG " + " ".join(parts))
    prefs = []
    for key, arg in (("led_off", "END_LED_TURN_OFF"),
                     ("replenish", "AUTO_REPLENISH_FILAMENT")):
        if changed(key):
            prefs.append("%s=%d" % (arg, int(bool(want[key]))))
    if prefs:
        cmds.append("SET_PRINT_PREFERENCES " + " ".join(prefs))
    return cmds


def _spool_target_grams(state: dict) -> dict[str, float]:
    """{target id ("slot-A-S" / "feeder-N"): remaining grams} of the bound
    spools whose weight is known, from a parsed printer state."""
    spools = state.get("spools") or {}
    out: dict[str, float] = {}
    for key, sid in (state.get("spool_binding") or {}).items():
        sp = spools.get(str(sid)) or spools.get(sid)
        if not isinstance(sp, dict) or sp.get("weight_g") is None:
            continue
        try:
            grams = float(sp["weight_g"])
        except (TypeError, ValueError):
            continue
        k = str(key)
        if k.startswith("h") and k[1:].isdigit():
            tid = "feeder-" + k[1:]
        else:
            parts = k.split("_")
            if len(parts) != 2 or not all(p.isdigit() for p in parts):
                continue
            tid = "slot-%s-%s" % (parts[0], parts[1])
        out[tid] = grams
    return out


@app.get("/api/orca/spools")
async def orca_spools() -> dict:
    """Per target of the send window, keyed like the preflight targets
    ("slot-A-S", "feeder-N"): remaining weight and fill level of the bound
    spool (weight_g, pct) and the filament's sub-type (sub). A key is left
    out where it is not known; a target with neither is left out."""
    try:
        state = _parse_state(await _query_state_gated())
    except Exception as e:
        raise HTTPException(503, f"printer state unavailable: {e}")
    out: dict = {}
    for tid, grams in _spool_target_grams(state).items():
        # fill level as on the dashboard: a 1 kg spool is full
        out[tid] = {"weight_g": round(grams, 1),
                    "pct": max(4, min(100, int(round(grams / 10.0))))}
    # sub-type of what sits in each target ("Support", "Silk", "Matte")

    def _sub(value):
        s = str(value or "").strip()
        return "" if s.lower() == "none" else s
    for a in state.get("aces") or []:
        for sl in (a or {}).get("slots") or []:
            sub = _sub((sl or {}).get("subtype"))
            if sub:
                out.setdefault("slot-%s-%s" % (a.get("idx"), sl.get("idx")),
                               {})["sub"] = sub
    for th in state.get("toolheads") or []:
        sub = _sub((th or {}).get("subtype"))
        if sub and (th.get("feeder") or th.get("manual")):
            out.setdefault("feeder-%s" % th.get("idx"), {})["sub"] = sub
    return {"spools": out}


@app.get("/api/orca/options")
async def orca_options() -> dict:
    """Current printer settings for the send window of a slicer plugin."""
    try:
        now = await _send_options_now()
    except Exception as e:
        raise HTTPException(503, f"printer state unavailable: {e}")
    return {k: v for k, v in now.items() if not k.startswith("_")}


@app.post("/api/orca/options")
async def orca_options_set(req: _SendOptions) -> dict:
    """Apply the settings chosen in the send window. Only what differs
    from the printer's current value is sent."""
    try:
        now = await _send_options_now()
    except Exception as e:
        raise HTTPException(503, f"printer state unavailable: {e}")
    cmds = _send_option_commands(now, req.model_dump())
    for line in cmds:
        try:
            await _mr_post("/printer/gcode/script", {"script": line},
                           timeout=30.0)
        except httpx.HTTPStatusError as e:
            raise HTTPException(
                409, "%s: %s" % (line.split(" ")[0],
                                 (e.response.text or "").strip()[:300]))
        except httpx.HTTPError as e:
            raise HTTPException(502, f"moonraker: {e}")
        _trace.info("send option: %s", line)
    return {"ok": True, "sent": cmds}


@app.get("/api/orca/profile")
async def orca_profile_download(nozzle: str = "0.4") -> Response:
    """Snapmaker Orca printer profile with virtual multiACE tools (T4.. =
    ACE/slot, resolved on the printer by ACE_TOOL). Built from the live
    state: one tool per connected ACE slot, slot colours as extruder
    colours. Import in the slicer via File > Import > Import Configs."""
    import orca_profile
    try:
        state = _parse_state(await _query_state_gated())
    except Exception as e:
        raise HTTPException(503, f"printer state unavailable: {e}")
    try:
        body = orca_profile.profile_json(state, nozzle)
    except ValueError as e:
        raise HTTPException(400, str(e))
    fname = "%s %s.json" % (orca_profile.PROFILE_NAME, nozzle)
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition":
                 'attachment; filename="%s"' % fname})

@app.post("/api/spools/import")
async def import_spools(file: UploadFile = File(...),
                        mode: str = "merge") -> dict:
    """Restore/merge a table from an uploaded JSON. We do NOT write the
    table file: the upload lands in a temp file and Klipper imports it via
    ACE_SPOOL_IMPORT, so there is exactly one writer (the config
    lost-update lesson)."""
    if mode not in ("merge", "replace"):
        raise HTTPException(400, "mode must be merge or replace")
    data = await file.read()
    if len(data) > 4 * 1024 * 1024:
        raise HTTPException(413, "spool table too large")
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise HTTPException(400, f"not valid JSON: {e}")
    if not isinstance(parsed.get("spools"), dict):
        raise HTTPException(400, 'no "spools" object in the file')
    tmp = Path("/tmp/multiace_spools_import.json")
    tmp.write_text(json.dumps(parsed), encoding="utf-8")
    return await _mr_post(
        "/printer/gcode/script",
        {"script": f"ACE_SPOOL_IMPORT PATH={tmp} MODE={mode}"})

# ---------------------------------------------------------------- Spoolman
# The printer owns the setting (ace.spoolman_url / _auto), this side owns the
# HTTP: Klipper must never block on a network call. Only spools carrying a
# spoolman_id take part - anything added locally stays local, because creating
# a spool in Spoolman would mean guessing a filament (and vendor) record in a
# collection the user curates.
_spoolman_lock = asyncio.Lock()
_spoolman_last: dict = {"ts": 0.0, "ok": None, "msg": "", "pulled": 0, "pushed": 0}
# 2.405 mm2 (1.75mm filament) - only used to turn our mm into a gram estimate
# for the log line; the push itself sends LENGTH, so Spoolman applies its own
# density and diameter and our estimate never reaches the database.
_SPOOLMAN_TIMEOUT = 15.0
# Moonraker's /printer/gcode/script BLOCKS until the script has RUN, so our
# ACE_SPOOL_* writes queue behind whatever the printer is doing - a load is
# ~90 s, a full swap ~150 s. The 30 s _mr_post default therefore expires on a
# busy printer and the write never happens (a tag adopt stays unassigned; on
# the SYNCED_MM writeback the timeout would push a delta to Spoolman and then
# fail to record it, so the next push would send it a second time).
# These are queued writes, not interactive calls - waiting out a swap is the
# correct behaviour.
_MR_SPOOL_GCODE_TIMEOUT = 180.0

def _known_subtypes_for(material: str) -> list:
    """Sub-types the firmware DB knows for this material, longest first (so
    TPU's '95A HF' wins over a shorter overlap). Case-insensitive material
    lookup - Spoolman spells it however the user typed it."""
    db = _load_filament_db()
    if not db or not material:
        return []
    want = material.strip().lower()
    entry = None
    for k, v in db.items():
        if str(k).strip().lower() == want:
            entry = v
            break
    if not isinstance(entry, dict):
        return []
    subs = set()
    for vendor_subs in entry.values():
        if isinstance(vendor_subs, (list, tuple)):
            subs.update(str(s).strip() for s in vendor_subs if str(s).strip())
    return sorted(subs, key=len, reverse=True)

def _spoolman_material_split(material: str) -> tuple:
    """Spoolman's material is free text; 'PLA+' or 'PLA-HF' is a FAMILY of
    a base type, not a type the firmware DB, the picker list or the
    material-strict preflight matcher know. A known base glued to one of
    '+-_' is split: ('PLA', 'Plus') / ('PLA', 'HF'). A material that IS a
    DB type ('PLA-CF') or has no known base stays as it is, with the DB's
    spelling when it matches. Mirrors ace.py's _split_material_family.
    A spool adopted as 'PLA+' used to land on its slot verbatim, the picker
    showed an empty material field and the preflight found no slot for a
    'PLA' slicer colour."""
    m = (material or "").strip()
    db = _load_filament_db()
    known = {str(k).strip().upper(): str(k).strip() for k in (db or {})}
    if not m or not known:
        return (m, "")
    u = m.upper()
    if u in known:
        return (known[u], "")
    for k in sorted(known, key=len, reverse=True):
        if len(u) > len(k) and u.startswith(k) and u[len(k)] in "+-_":
            rest = m[len(k):].strip("+-_ ")
            if m[len(k)] == "+" and not rest:
                rest = "Plus"
            return (known[k], rest)
    return (m, "")


def _spoolman_subtype_guess(name: str, material: str) -> str:
    """Spoolman has no sub-type field, so it has to be read out of the
    filament NAME. A wrong guess is corrected in one click; an empty
    sub-type silently means 'Basic', which is the WRONG tip-form table and
    unload temperature for e.g. Matte - so guessing matters.

    Known sub-types are matched ANYWHERE in the name, as whole words. The
    original rule (take whatever follows the material token) assumed names
    like 'PLA Matte', but material is a SEPARATE FIELD in Spoolman, so the
    name usually does not repeat it: 'Matte Black' returned nothing at all,
    and
    'PLA Matte Schwarz' dragged the colour into the sub-type. The DB list
    is short and specific (PLA: Matte/Silk/SnapSpeed/Wood, PETG: HF,
    TPU: '95A HF'), which is what makes a free scan safe here.

    The old rule survives as the fallback so a sub-type the firmware does
    not know ('PLA Glow') is still picked up - known list first, because it
    returns the DB's canonical spelling and stops at the sub-type instead of
    swallowing the colour behind it."""
    n = (name or "").strip()
    m = (material or "").strip()
    if not n:
        return ""
    for sub in _known_subtypes_for(m):
        # Whole word/phrase only: a substring hit would read 'Silk' out of
        # a name like 'Silkyway' and 'HF' out of any word containing it.
        if re.search(r"(?<!\w)%s(?!\w)" % re.escape(sub), n, re.IGNORECASE):
            return sub
    if not m:
        return ""
    low, mlow = n.lower(), m.lower()
    if mlow not in low:
        return ""
    rest = n[low.index(mlow) + len(m):].strip(" -_/")
    return rest[:32]

def _spool_card_uids(sp: dict) -> list:
    """Entries of the spool's `card_uids` extra field, uppercased - the
    field SpoolLink maintains (comma-separated UID hex, JSON-string-
    encoded). Mirrors paxx's own _parse_card_uids so both sides read the
    field identically."""
    raw = str((sp.get("extra") or {}).get("card_uids") or "").strip()
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        raw = raw[1:-1]
    return [_card_canon(u) for u in raw.split(",") if u.strip()]


def _card_canon(s: str) -> str:
    """Canonical form for card_uids comparison: uppercase, ':' and spaces
    stripped. SpoolLink itself writes bare uppercase hex (no colons), but a
    hand-entered '04:A3:...' must still match the same chip."""
    return str(s or "").replace(":", "").replace(" ", "").upper()


def _spool_local_uids(row: dict) -> list:
    """Card UIDs a LOCAL row carries in its code list (sku = 'SM123,04BF..'
    since the hand assignment learns the slot's read UID): every comma-separated code that is plain hex of UID
    length (4- or 7-byte chips) and not the SM<id>/bare-id link. These
    are what Spoolman's card_uids must know as well."""
    out = []
    for code in str((row or {}).get("sku") or "").split(","):
        c = _card_canon(code.strip().lstrip("#"))
        if not c or c.startswith("SM") or c.isdigit():
            continue
        if len(c) not in (8, 14, 20):
            continue
        if any(ch not in "0123456789ABCDEF" for ch in c):
            continue
        if c not in out:
            out.append(c)
    return out


_SM_CARD_FIELD = "card_uids"
_sm_card_field_state = {"base": "", "ok": False}


async def _spoolman_ensure_card_field(client, base: str) -> bool:
    """card_uids is SpoolLink's field; on an instance without the mod the
    extra key does not exist and a PATCH is refused - create it once
    (text), like the PA field."""
    if _sm_card_field_state["ok"] and _sm_card_field_state["base"] == base:
        return True
    try:
        r = await client.get(f"{base}/api/v1/field/spool")
        r.raise_for_status()
        keys = {str(f.get("key")) for f in (r.json() or [])
                if isinstance(f, dict)}
        if _SM_CARD_FIELD not in keys:
            r2 = await client.post(
                f"{base}/api/v1/field/spool/{_SM_CARD_FIELD}",
                json={"name": "Card UIDs", "field_type": "text"})
            r2.raise_for_status()
            _trace.info("spoolman: created extra field %s", _SM_CARD_FIELD)
        _sm_card_field_state.update(base=base, ok=True)
        return True
    except httpx.HTTPError as e:
        _trace.info("spoolman: card_uids field ensure failed: %s",
                    str(e) or type(e).__name__)
        return False


async def _spoolman_card_uids_push_one(client, base: str, smid: str,
                                       sp: dict, uids: list) -> bool:
    """Add the given card UIDs to one SM spool's card_uids extra (merge,
    never drop what is there - SpoolLink's own entries stay). Sends the
    full extra dict, same reasoning as the PA push. The other direction
    (adopt by card_uids) is the tag sweep."""
    have = _spool_card_uids(sp)
    missing = [u for u in uids if u not in have]
    if not missing:
        return True
    if not await _spoolman_ensure_card_field(client, base):
        return False
    extra = dict(sp.get("extra") or {})
    extra[_SM_CARD_FIELD] = json.dumps(",".join(have + missing))
    try:
        r = await client.patch(f"{base}/api/v1/spool/{smid}",
                               json={"extra": extra})
        r.raise_for_status()
        sp["extra"] = extra
        _trace.info("spoolman: card_uids += %s on SM%s",
                    ",".join(missing), smid)
        return True
    except httpx.HTTPError as e:
        _trace.info("spoolman: card_uids push SM%s failed: %s", smid,
                    str(e) or type(e).__name__)
        return False


# --- Spoolman PA sync ------------------------------------------------------
# The spool's pressure-advance matrix travels in Spoolman's
# extra.pressure_advance_matrix text field - the SAME field and keys the
# pechex/SpoolLink mod uses, so a spool moving between the two worlds keeps
# its calibration (mod contract, see ace.py's pa_matrix block; do not rename
# either). Direction rules: LOCAL LEADS (this printer is the measuring
# instrument) - a differing local matrix is PATCHed to Spoolman on every
# sync moment (_spoolman_pa_maybe_push, piggybacked on the consumption
# push: periodic tick, pause, idle, print-end, manual); Spoolman only ever
# seeds a row that has NO local matrix yet (adopt / first refresh, in
# _spoolman_to_local). Local deletions propagate (an emptied matrix clears
# the field). In SpoolLink mode the push never runs - the SL branch returns
# before pushing, and the mod owns the field there.
_SM_PA_FIELD = "pressure_advance_matrix"
_sm_pa_field_state: dict = {"base": "", "ok": False}


def _pa_norm(m) -> dict:
    """{str key: round(float, 6)} with unparseable entries dropped - the
    comparable form of a PA matrix (matches ace.py's round(...,6) store)."""
    out = {}
    if isinstance(m, dict):
        for k, v in m.items():
            try:
                out[str(k)] = round(float(v), 6)
            except (TypeError, ValueError):
                continue
    return out


def _spoolman_pa_extra(sp: dict) -> dict | None:
    """The SM spool's PA matrix, tolerantly decoded. Spoolman text extra
    fields hold JSON-string-encoded values (see _spool_card_uids), so the
    raw value is usually '"{\\"0.4_standard\\": 0.222}"' - one loads yields
    the inner JSON string, a second the dict. Accepts a bare dict / bare
    JSON object too. None = no usable data."""
    raw = (sp.get("extra") or {}).get(_SM_PA_FIELD)
    if raw is None:
        return None
    if isinstance(raw, dict):
        return _pa_norm(raw) or None
    try:
        v = json.loads(str(raw))
        if isinstance(v, str):
            v = json.loads(v) if v.strip() else None
        return _pa_norm(v) or None
    except (ValueError, TypeError):
        return None


async def _spoolman_ensure_pa_field(client, base: str) -> bool:
    """Create the extra-field definition once if the instance lacks it
    (a PATCH with an undefined extra key is refused). Cached per base for
    the process lifetime; the mod may have created it already."""
    if _sm_pa_field_state["ok"] and _sm_pa_field_state["base"] == base:
        return True
    try:
        r = await client.get(f"{base}/api/v1/field/spool")
        r.raise_for_status()
        keys = {str(f.get("key")) for f in (r.json() or [])
                if isinstance(f, dict)}
        if _SM_PA_FIELD not in keys:
            r2 = await client.post(
                f"{base}/api/v1/field/spool/{_SM_PA_FIELD}",
                json={"name": "Pressure Advance Matrix",
                      "field_type": "text"})
            r2.raise_for_status()
            _trace.info("spoolman: created extra field %s", _SM_PA_FIELD)
        _sm_pa_field_state.update(base=base, ok=True)
        return True
    except httpx.HTTPError as e:
        _trace.info("spoolman: pa field ensure failed: %s",
                    str(e) or type(e).__name__)
        return False


async def _spoolman_pa_push_one(client, base: str, smid: str, sp: dict,
                                matrix: dict) -> bool:
    """PATCH one SM spool's PA field to the local matrix. Sends the FULL
    existing extra dict with only our key changed - whether Spoolman's
    PATCH replaces or merges the extra object, card_uids etc. survive.
    An empty matrix writes an empty text value (clears under either
    semantics)."""
    if not await _spoolman_ensure_pa_field(client, base):
        return False
    extra = dict(sp.get("extra") or {})
    norm = _pa_norm(matrix)
    extra[_SM_PA_FIELD] = json.dumps(
        json.dumps(norm, sort_keys=True) if norm else "")
    try:
        r = await client.patch(f"{base}/api/v1/spool/{smid}",
                               json={"extra": extra})
        r.raise_for_status()
        _trace.info("spoolman: pa pushed to SM%s (%d entr%s)", smid,
                    len(norm), "y" if len(norm) == 1 else "ies")
        return True
    except httpx.HTTPError as e:
        _trace.info("spoolman: pa push SM%s failed: %s", smid,
                    str(e) or type(e).__name__)
        return False


def _spoolman_to_local(sp: dict, existing: dict | None,
                       tag_sku: str | None = None) -> dict:
    """One Spoolman spool -> our record. Spoolman leads for everything it
    knows (the user chose it as the source of truth); we keep what only we
    have: sku, sub-type, and the local id/binding (handled by the merge
    import, which matches on spoolman_id)."""
    fil = sp.get("filament") or {}
    ven = fil.get("vendor") or {}
    color = (fil.get("color_hex") or "")
    if not color:
        multi = fil.get("multi_color_hexes") or ""
        color = str(multi).split(",")[0] if multi else ""
    _mat, _fam = _spoolman_material_split((fil.get("material") or "").strip())
    out = {
        "spoolman_id": str(sp.get("id", "")),
        "material": _mat,
        "vendor": (ven.get("name") or "").strip(),
        "color": color.lstrip("#").upper()[:6],
        "label": (fil.get("name") or "").strip(),
        # Spoolman leads: its remaining weight is usually a scale reading,
        # ours an estimate from extruded length. Taking it means the local
        # consumption counters must restart from here, or the next push
        # would report filament that is already deducted in that number.
        "used_mm": 0.0,
        "spoolman_synced_mm": 0.0,
    }
    rw = sp.get("remaining_weight")
    if rw is not None:
        try:
            out["weight_g"] = round(float(rw), 1)
        except (TypeError, ValueError):
            pass
    try:
        d = float(fil.get("density") or 0)
        if d > 0:
            out["density"] = d
    except (TypeError, ValueError):
        pass
    ex = existing or {}
    # Our own fields win when already set - they cannot come from Spoolman.
    # A card_uid adopt passes the TAG's verbatim value (e.g. 'U04A1B2C3')
    # as the row's sku when we would otherwise GENERATE one: the row sku
    # must equal what the tag physically reads, or the next boot's tag
    # read finds no match, the stale-release rule unbinds, and the sweep
    # has to re-adopt every single boot. A user-set sku stays untouched.
    _ex_sku = (ex.get("sku") or "").strip()
    _gen = "SM%s" % sp.get("id", "")
    if tag_sku and (not _ex_sku or _ex_sku == _gen):
        out["sku"] = tag_sku
    else:
        out["sku"] = _ex_sku or _gen
    out["subtype"] = ((ex.get("subtype") or "").strip()
                      or _spoolman_subtype_guess(out["label"], out["material"])
                      or _fam)
    # PA seed: only a row with NO local matrix takes Spoolman's (adopt /
    # first refresh - the between-printers calibration handover). A local
    # matrix - even a deliberately emptied {} - wins and is pushed the
    # other way by the refresh loop (local leads; key-absent check, so a
    # delete-all does not resurrect from SM).
    if ex.get("pa_matrix") is None:
        _pa = _spoolman_pa_extra(sp)
        if _pa:
            out["pa_matrix"] = _pa
    return out

async def _spoolman_refresh_known(base: str, spools: dict,
                                  force: bool = False) -> tuple[int, str]:
    """Refresh the spools THIS printer knows - one GET per linked spool,
    merged in a single import. Replaces the old bulk pull (GET the whole
    collection): with a 10k-spool Spoolman the collection landed in the
    local table, in every /api/state payload and in every picker list
    - the table must
    only ever hold what this printer touches; the collection stays in
    Spoolman and is reached via /api/spoolman/search. A spool Spoolman no
    longer answers for (deleted, archived, unreachable) is left alone
    locally: refresh updates, it never removes."""
    known = [(k, str(v.get("spoolman_id") or "").strip())
             for k, v in (spools or {}).items()
             if str(v.get("spoolman_id") or "").strip()]
    if not known:
        return 0, "no linked spools"

    def _row_changed(new_row, ex):
        # Import gate: only rows that actually moved reach the printer.
        # Without it every periodic pull fired a merge import + eMMC
        # write even when Spoolman had nothing new - at the 3-min
        # cadence that is the difference between "a write when weight
        # moved >=1g" and "a write every tick". Compare only the fields
        # the pull OWNS (sku/subtype are ours-win and equal by
        # construction; used_mm/synced_mm are reset commands, not data).
        if ex is None:
            return True
        for k in ("material", "vendor", "color", "label"):
            if str(new_row.get(k) or "") != str(ex.get(k) or ""):
                return True
        try:
            nw, xw = new_row.get("weight_g"), ex.get("weight_g")
            if (nw is None) != (xw is None):
                return True
            if nw is not None and abs(float(nw) - float(xw)) >= 1.0:
                return True
        except (TypeError, ValueError):
            return True
        try:
            if abs(float(new_row.get("density") or 0)
                   - float(ex.get("density") or 0)) > 1e-6:
                return True
        except (TypeError, ValueError):
            return True
        # A PA seed (SM matrix onto a row without one) must reach the
        # printer even when nothing else moved.
        if (new_row.get("pa_matrix") is not None
                and ex.get("pa_matrix") is None):
            return True
        return False

    out, n = {}, 0
    async with httpx.AsyncClient(timeout=_SPOOLMAN_TIMEOUT) as client:
        for key, smid in known:
            try:
                r = await client.get(f"{base}/api/v1/spool/{smid}")
                r.raise_for_status()
                sp = r.json()
            except httpx.HTTPError:
                continue
            if not isinstance(sp, dict) or sp.get("archived"):
                continue
            ex = (spools or {}).get(key)
            # Learned card UIDs (hand assignment, ace.py) go UP to
            # Spoolman's card_uids so SpoolLink recognises the roll at
            # its own readers too; merge, never drop.
            try:
                _luids = _spool_local_uids(ex or {})
                if _luids:
                    await _spoolman_card_uids_push_one(client, base, smid,
                                                       sp, _luids)
            except Exception as _e:
                _trace.info("spoolman: card_uids push SM%s skipped: %s",
                            smid, _e)
            # PA push lives in _spoolman_push (piggyback on every sync
            # moment incl. the periodic tick), NOT here - refresh only
            # SEEDS a matrix-less row via _spoolman_to_local.
            entry = _spoolman_to_local(sp, ex)
            # force = user-triggered / print-end moments: the >=1g weight
            # deadband below exists for the 3-min tick's eMMC budget, but
            # it also freezes a sub-gram residue FOREVER once bookings
            # stop. A sync the user asked for must land exactly.
            if not force and not _row_changed(entry, ex):
                continue
            out[str(n)] = entry
            n += 1
    if not n:
        return 0, "no changes"
    tmp = Path("/tmp/multiace_spoolman_pull.json")
    tmp.write_text(json.dumps({"spools": out}), encoding="utf-8")
    await _mr_post("/printer/gcode/script",
                   {"script": f"ACE_SPOOL_IMPORT PATH={tmp} MODE=merge"},
                   timeout=_MR_SPOOL_GCODE_TIMEOUT)
    return n, ""

# The search's working set: the full collection, briefly cached in RAM so
# typing refines against one fetch instead of hammering Spoolman per
# keystroke. Deliberately NOT persisted and NOT imported anywhere - the
# rows go to the browser as a filtered top-50 and are forgotten.
_spoolman_cache: dict = {"ts": 0.0, "base": "", "rows": []}

def _spoolman_norm_url(url) -> str:
    """The Spoolman address as the HTTP client needs it: an address typed
    without a scheme ('10.0.0.5:7912') gets http://, a trailing slash
    goes."""
    url = str(url or "").strip().rstrip("/")
    if url and not re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*://", url):
        url = "http://" + url
    return url


async def _spoolman_collection(base: str) -> list:
    now = time.time()
    if _spoolman_cache["base"] == base \
            and now - _spoolman_cache["ts"] < 10.0:
        return _spoolman_cache["rows"]
    try:
        async with httpx.AsyncClient(timeout=_SPOOLMAN_TIMEOUT) as client:
            r = await client.get(f"{base}/api/v1/spool")
            r.raise_for_status()
            rows = r.json()
    except httpx.HTTPStatusError as e:
        raise HTTPException(502, "Spoolman at %s answered %s"
                            % (base, e.response.status_code))
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        raise HTTPException(502, "Spoolman not reachable at %s (%s)"
                            % (base, str(e) or type(e).__name__))
    if not isinstance(rows, list):
        raise HTTPException(502, "Spoolman returned no spool list")
    _spoolman_cache.update({"ts": now, "base": base, "rows": rows})
    return rows

@app.get("/api/spoolman/search")
async def spoolman_search(q: str = "") -> dict:
    """Search over EVERYTHING Spoolman has -
    id, name, material, vendor, location, lot number; every whitespace-
    separated term must match somewhere. Filtered here in the backend, not
    via Spoolman query params: their matching semantics are not something
    to build on unverified, and the RAM cache makes the fetch per search
    session, not per keystroke."""
    state = _parse_state(await _query_state_gated())
    base = (state.get("spoolman_url") or "").strip().rstrip("/")
    if not base:
        raise HTTPException(400, "no Spoolman URL configured")
    terms = [t for t in (q or "").lower().split() if t]
    local_by_sm = {str(v.get("spoolman_id") or "").strip(): str(v.get("id") or k)
                   for k, v in (state.get("spools") or {}).items()
                   if str(v.get("spoolman_id") or "").strip()}
    out = []
    for sp in await _spoolman_collection(base):
        if not isinstance(sp, dict) or sp.get("archived"):
            continue
        fil = sp.get("filament") or {}
        ven = fil.get("vendor") or {}
        hay = " ".join([str(sp.get("id", "")),
                        fil.get("name") or "", fil.get("material") or "",
                        ven.get("name") or "", sp.get("location") or "",
                        sp.get("lot_nr") or ""]).lower()
        if any(t not in hay for t in terms):
            continue
        color = (fil.get("color_hex") or "")
        if not color:
            multi = fil.get("multi_color_hexes") or ""
            color = str(multi).split(",")[0] if multi else ""
        try:
            weight = round(float(sp.get("remaining_weight")), 1)
        except (TypeError, ValueError):
            weight = None
        smid = str(sp.get("id", ""))
        out.append({"spoolman_id": smid,
                    "name": (fil.get("name") or "").strip(),
                    "vendor": (ven.get("name") or "").strip(),
                    "material": (fil.get("material") or "").strip(),
                    "color": color.lstrip("#")[:6],
                    "weight_g": weight,
                    "local_id": local_by_sm.get(smid)})
        if len(out) >= 50:
            break
    return {"rows": out}

async def _spoolman_adopt_one(smid: str, tag_sku: str | None = None) -> str:
    """Fetch spool <smid> from Spoolman and merge-import it into the local
    table (a re-adopt updates in place and keeps local id/bindings/sku).
    Returns the local table id. Shared by the single-adopt endpoint and
    the tag sweep; `tag_sku` is the card_uid path's verbatim tag value
    (see _spoolman_to_local for why it becomes the row sku)."""
    state = _parse_state(await _query_state_gated())
    base = (state.get("spoolman_url") or "").strip().rstrip("/")
    if not base:
        raise HTTPException(400, "no Spoolman URL configured")
    async with httpx.AsyncClient(timeout=_SPOOLMAN_TIMEOUT) as client:
        r = await client.get(f"{base}/api/v1/spool/{smid}")
        if r.status_code == 404:
            raise HTTPException(404, f"Spoolman has no spool {smid}")
        r.raise_for_status()
        sp = r.json()
    existing = next((v for v in (state.get("spools") or {}).values()
                     if str(v.get("spoolman_id") or "").strip() == smid),
                    None)
    entry = _spoolman_to_local(sp, existing, tag_sku=tag_sku)
    tmp = Path("/tmp/multiace_spoolman_adopt.json")
    tmp.write_text(json.dumps({"spools": {"0": entry}}), encoding="utf-8")
    await _mr_post("/printer/gcode/script",
                   {"script": f"ACE_SPOOL_IMPORT PATH={tmp} MODE=merge"},
                   timeout=_MR_SPOOL_GCODE_TIMEOUT)
    state2 = _parse_state(await _query_state_gated())
    lid = next((str(v.get("id") or k)
                for k, v in (state2.get("spools") or {}).items()
                if str(v.get("spoolman_id") or "").strip() == smid), None)
    if lid is None:
        raise HTTPException(502, "import did not surface the spool")
    return lid

@app.post("/api/spoolman/adopt")
async def spoolman_adopt(payload: dict | None = None) -> dict:
    """Adopt ONE Spoolman spool into the local table (single-spool fetch +
    the existing merge import, so a re-adopt updates instead of
    duplicating and keeps local id/bindings/sku). This is the only road
    from Spoolman into the table now - with a URL configured, local
    creation is off, so the table
    stays a cache of what this printer actually touches."""
    smid = str((payload or {}).get("spoolman_id") or "").strip()
    if not smid.isdigit():
        raise HTTPException(400, "spoolman_id required")
    _st = _parse_state(await _query_state_gated())
    if _st.get("spool_mode") == "local":
        raise HTTPException(400, "spool mode is local - adopt disabled")
    return {"ok": True, "id": await _spoolman_adopt_one(smid)}

# Tags the unattended sweep tried and Spoolman ANSWERED FOR NEGATIVELY,
# {slot_key: sku}. Keyed by the TAG, so a different roll in the same slot is
# tried again while a spool Spoolman does not know is not re-fetched every
# minute. Only definitive refusals belong here (id branch: 404; card_uid
# branch: UID on multiple spools = a Spoolman data error the user must
# fix; a card_uid NO-match is never remembered - the user may add the UID
# any time and the compare is cache-local anyway) - an entry is dropped
# again both on success and on a transient failure:
#   success   - the local row is a CACHE and leaves the table when its
#               binding goes (gate-empty release + _spool_drop_if_unbound_sm),
#               so the very same roll in the very same slot legitimately
#               needs adopting again. Remembering the success made that slot
#               unassignable until the web service restarted.
#   transient - a timeout/connection error says nothing about whether
#               Spoolman knows the spool, and keeping it poisoned the slot
#               for good.
_sweep_tried: dict[str, str] = {}


@app.post("/api/spoolman/adopt_by_tags")
async def spoolman_adopt_by_tags() -> dict:
    """Endpoint form of the tag sweep (world switch INTO Spoolman)."""
    return await _spoolman_sweep_tags(strict=True)


async def _spoolman_sweep_tags(strict: bool = False) -> dict:
    """The world switch INTO Spoolman, other direction of the Klipper-side
    rebind: every
    occupied, still-unbound slot whose LAST tag read carries our own
    SM<id> scheme is adopted and bound in one sweep - the rolls stay in
    their slots, nothing needs re-inserting or hand-adopting.
    A slot's card UID (8/14/20 hex) is tried first, against `card_uids`
    only; its sku follows as the fallback.
    Accepted tag forms (each with or without a leading '#'):
      SM<digits> / bare digits - lookup by Spoolman id (the tag-writer
        community's convention; the residual risk that a purely numeric
        FACTORY code collides with a Spoolman id is accepted - a real
        vendor code like 'SM100-BLK' still never matches).
      any other code (3-19 chars) - compared directly against the
        spools' `card_uids` extra field, the SAME field SpoolLink
        maintains, so one entry serves both recognition paths (a tag
        written as U<code> needs the U in the field too). Compare is
        canonical on both sides (_card_canon: uppercase, ':'/spaces
        stripped - SpoolLink writes bare hex, a hand-entered colon form
        must still match). A FACTORY code only ever binds when the user
        deliberately entered exactly that string in a spool's card_uids
        - no hit is silent and cache-local, so this is a feature, not a
        risk.
    Entries that already exist were re-bound by Klipper itself
    during the switch; this creates the ones that do not."""
    state = _parse_state(await _query_state_gated())
    base = (state.get("spoolman_url") or "").strip().rstrip("/")
    if not base or state.get("spool_mode") == "local":
        # Local world: the table is the truth, nothing is adopted from
        # Spoolman - even with a URL still configured (the mode decides
        # the world, not the URL).
        if strict:
            raise HTTPException(400, "no Spoolman URL configured"
                                if not base else "spool mode is local")
        return {"ok": True, "adopted": 0, "errors": []}
    binding = state.get("spool_binding") or {}
    adopted, errs = 0, []
    coll = None   # collection, fetched lazily on the first non-SM code
    # Work items: (key, raw code, assign script template, bare_digits_are_id,
    # is_uid). Slots and heads resolve through ONE loop so the two paths
    # cannot drift; only the code SOURCE and the assign target differ.
    # A slot contributes its card UID FIRST (the per-chip key, card_uids
    # compare only - never a Spoolman id) and its sku as the fallback; the
    # first code that adopts wins the slot.
    items: list = []
    for ace in state.get("aces") or []:
        for sl in ace.get("slots") or []:
            if (sl.get("state") or "") in ("", "empty", "unknown"):
                continue
            key = f"{ace.get('idx')}_{sl.get('idx')}"
            tpl = (f"ACE_SPOOL_ASSIGN ACE={ace.get('idx')} "
                   f"SLOT={sl.get('idx')} ID={{lid}}")
            uid = _card_canon(str(sl.get("uid") or "").strip().lstrip("#"))
            sku = str(sl.get("sku") or "").strip()
            if uid:
                items.append((key, uid, tpl, False, True))
            if sku and _card_canon(sku.lstrip("#")) != uid:
                items.append((key, sku, tpl, True, False))
    # Head loop (feeder/manual): Klipper fills head_tag_seen only for
    # non-ACE heads, from the STOCK feeder reader's card UID (hex) or M1
    # SKU int. Bare digits are NOT treated as a Spoolman id here - feeder
    # card UIDs are hex and often digit-only, so 'sm<id>' must be explicit
    # (unlike ACE tags, where the tag-writer convention owns bare digits).
    for hk, code in (state.get("head_tag_seen") or {}).items():
        try:
            h = int(hk)
        except (TypeError, ValueError):
            continue
        code = str(code or "").strip()
        if code:
            items.append((f"h{h}", code,
                          f"ACE_SPOOL_ASSIGN HEAD={h} ID={{lid}}",
                          False, False))
    done: set = set()
    for key, sku_raw, script_tpl, bare_id_ok, is_uid in items:
        if key in binding or key in done:
            continue
        sku = sku_raw.lstrip("#").lower()
        if is_uid:
            # Card UID: plain hex of a 4-, 7- or 10-byte chip, nothing else.
            m = None
            if len(sku) not in (8, 14, 20) or any(
                    ch not in "0123456789abcdef" for ch in sku):
                continue
        else:
            m = re.fullmatch(r"(?:sm)?(\d+)" if bare_id_ok else r"sm(\d+)",
                             sku)
            # Everything else (3-19 chars, tag SKU hard cap) goes to the
            # card_uids compare; shorter reads are junk, not codes.
            if not m and not (3 <= len(sku) <= 19):
                continue
        # Remembered per slot AND code kind, so a definitive answer for
        # the UID does not block the sku (and the other way round).
        tkey = f"{key}|{'uid' if is_uid else 'code'}"
        if not strict and _sweep_tried.get(tkey) == sku:
            # Spoolman already answered definitively for THIS tag (id
            # branch: 404; card branch: UID on multiple spools).
            # Retrying every minute would hammer the instance / spam
            # the log for nothing; a different tag in the slot, a
            # restart or the manual sweep tries again.
            continue
        tag_sku = None
        if m:
            smid_s = m.group(1)
        else:
            uid = _card_canon(sku_raw.lstrip("#"))
            try:
                if coll is None:
                    coll = await _spoolman_collection(base)
            except Exception as e:
                # Transient - says nothing about the spool.
                errs.append(f"{key}: {str(e) or type(e).__name__}")
                continue
            hits = [sp for sp in coll
                    if isinstance(sp, dict) and not sp.get("archived")
                    and uid in _spool_card_uids(sp)]
            if not hits:
                # NOT definitive: the user may add the UID to a spool's
                # card_uids any time. The compare runs against the
                # 10s-cached collection, so retrying every tick costs
                # no per-slot HTTP - and no log line either (the
                # Klipper-side 'matches no table entry' already said
                # what there is to say).
                continue
            if len(hits) > 1:
                ids = ", ".join(f"#{sp.get('id')}" for sp in hits)
                _sweep_tried[tkey] = sku
                errs.append(f"{key}: card UID {uid} on multiple "
                            f"spools: {ids} - fix in Spoolman")
                continue
            smid_s = str(hits[0].get("id", ""))
            tag_sku = sku_raw
        _sweep_tried[tkey] = sku
        try:
            lid = await _spoolman_adopt_one(smid_s, tag_sku=tag_sku)
            await _mr_post("/printer/gcode/script", {
                "script": script_tpl.format(lid=lid)},
                timeout=_MR_SPOOL_GCODE_TIMEOUT)
            adopted += 1
            done.add(key)
            _sweep_tried.pop(tkey, None)
            _trace.info("spoolman tag adopt: %s -> SM%s (local #%s%s)",
                        key, smid_s, lid,
                        " via card_uid" if tag_sku else "")
        except HTTPException as e:
            # Spoolman answered definitively (404 = no such spool) - the
            # one case worth remembering.
            errs.append(f"{key}: {e.detail}")
        except Exception as e:
            # Timeout / connection / anything else: says nothing about
            # the spool, so let the next tick try again.
            _sweep_tried.pop(tkey, None)
            # str(httpx.ReadTimeout()) is EMPTY - the bare "0_1: " it
            # logged cost a round of guessing. Name the class instead.
            # str(e), not `e or ...`: an exception object is TRUTHY even
            # with no args, so the or-form would still format to "".
            errs.append(f"{key}: {str(e) or type(e).__name__}")
    return {"ok": not errs, "adopted": adopted, "errors": errs}

# Event-driven sweep trigger: on insert, not on the next poll tick. Klipper announces an unmatched tag read on the
# response pipe with a fixed-format line (ace.py _spool_bind_by_tag - the
# wording is load-bearing on BOTH sides); the gcode_response listener calls
# _sweep_kick on it. The 2 s debounce collapses the boot rescan's burst
# (one line per unmatched slot) into a single sweep. The 60 s poll stays as
# the fallback for lines missed while the WS reconnects, and for a tag that
# arrives while a kick-sweep is already running (deliberately not re-armed:
# rare, and the poll picks it up).
_SPOOL_UNMATCHED_RE = re.compile(
    r"\[spool\] tag .+ matches no table entry")
# ace.py's hand-assignment learn line (log_always) - push the UID up now.
_SPOOL_LEARNED_RE = re.compile(r"spool #\d+: learned card UID")
_sweep_kick_task: "asyncio.Task | None" = None
_card_kick_task: "asyncio.Task | None" = None


def _card_kick() -> None:
    global _card_kick_task
    if _card_kick_task is not None and not _card_kick_task.done():
        return
    _card_kick_task = asyncio.create_task(_card_kick_run())


async def _card_kick_run() -> None:
    await asyncio.sleep(2.0)
    try:
        state = _parse_state(await _query_state_gated())
        base = (state.get("spoolman_url") or "").strip().rstrip("/")
        if not base or state.get("spool_mode") == "local":
            return
        if _spoolman_lock.locked():
            return                       # the running sync covers it
        async with _spoolman_lock:
            pulled, perr = await _spoolman_refresh_known(
                base, state.get("spools") or {})
        _trace.info("spoolman card_uids kick: pulled=%d%s", pulled,
                    (" " + perr) if perr else "")
    except Exception as e:
        _trace.warning("spoolman card_uids kick failed: %s", e)


def _sweep_kick() -> None:
    global _sweep_kick_task
    if _sweep_kick_task is not None and not _sweep_kick_task.done():
        return
    _sweep_kick_task = asyncio.create_task(_sweep_kick_run())


async def _sweep_kick_run() -> None:
    await asyncio.sleep(2.0)
    if _spoolman_lock.locked():
        # A running sync covers the same ground; the fallback poll retries.
        return
    try:
        res = await _spoolman_sweep_tags()
        if res.get("adopted"):
            _trace.info("spoolman tag sweep (kick): %d spool(s) adopted",
                        res["adopted"])
        for e in res.get("errors") or []:
            _trace.warning("spoolman tag sweep (kick): %s", e)
    except Exception as e:
        _trace.warning("spoolman tag sweep (kick) failed: %s", e)

# --- ACE firmware update (Config tab) ----------------------------------
# Flash engines, one per generation: ace2_ota.py for the ACE 2 (based on
# hakimio's updater, see its header; DEV-ONLY until his license OK) and
# ace1_flash.py for the Gen 1 ACE Pro (IAP JSON-RPC, see its header).
# The PORT comes from Klipper in both cases: ACE_FW_RELEASE disconnects
# the unit and holds every reconnect path (Gen 1 and Gen 2 alike),
# ACE_FW_RESUME hands it back - so the flasher never fights the running
# heartbeat for the serial port, and the other three units keep working.

_ACEFW_DIR = Path("/tmp/multiace-acefw")
_acefw = {"state": "idle", "pct": None, "msg": "", "ace": None,
          "result": None, "error": "", "file": "", "size": 0,
          "calibration": ""}


def _acefw_running() -> bool:
    return _acefw["state"] in ("releasing", "flashing", "resuming")


@app.post("/api/acefw/upload")
async def acefw_upload(file: UploadFile = File(...)) -> dict:
    """Stage a firmware file (.bin or .swu) for inspection and flashing."""
    if _acefw_running():
        raise HTTPException(409, "a firmware update is running")
    data = await file.read()
    if not data:
        raise HTTPException(400, "empty file")
    return _acefw_stage(file.filename or "upload", data)


def _acefw_stage(filename: str, data: bytes) -> dict:
    """Put a firmware file into the one staging slot (upload or download)
    and answer what the card needs to show it."""
    if _acefw_running():
        raise HTTPException(409, "a firmware update is running")
    upload_id = hashlib.sha256(data).hexdigest()
    _ACEFW_DIR.mkdir(parents=True, exist_ok=True)
    dest = _ACEFW_DIR / "upload.bin"
    dest.write_bytes(data)
    _acefw.update({"file": filename, "upload_id": upload_id,
                   "size": len(data), "state": "idle", "calibration": "",
                   "msg": "", "error": "", "result": None, "pct": None})
    # Guess the version from the upload NAME (no password needed - the
    # inner name is only reachable once decrypted, that guess is refined
    # at flash time). The UI pre-fills its version field with this, so the
    # common case ('ACE2_V1.1.31.swu') needs no typing.
    guess = ""
    try:
        import ace2_ota
        guess = ace2_ota.guess_version(filename or "")
    except Exception:
        pass
    # An ace2k image (tobecwb) carries its version and its own checksum;
    # the flash route goes to the ace2k flasher for it.
    image = {}
    try:
        import ace2k_flasher
        image = ace2k_flasher.classify_image(str(dest))
    except Exception as e:
        image = {"kind": "", "error": str(e)}
    _acefw["image"] = image
    ace2k_image = None
    if image.get("kind") == "ace2k":
        try:
            entry = ace2k_flasher.KNOWN_ACE2K.get(image.get("version") or "")
        except Exception:
            entry = None
        ace2k_image = {"version": image.get("version") or "",
                       "known": entry is not None,
                       "tested": (entry or {}).get("tested", ""),
                       "error": image.get("error", "")}
    # md5 of the upload: a Gen-1 image is identified by its bytes, not by
    # its name (the tunnel build ships as ACE_V1.3.863_tunnel_ops.bin), so
    # the card preselects the Gen-1 entry by md5.
    return {"ok": True, "name": _acefw["file"], "size": len(data),
            "version_guess": guess,
            "md5": hashlib.md5(data).hexdigest(),
            "upload_id": upload_id, "ace2k_image": ace2k_image}


@app.post("/api/acefw/inspect")
async def acefw_inspect(payload: dict) -> dict:
    """Identify a staged Gen 2 image without releasing the MMU port."""
    upload_id = payload.get("upload_id")
    if not upload_id or upload_id != _acefw.get("upload_id"):
        raise HTTPException(409, "Choose the firmware file again")
    if _acefw_running():
        raise HTTPException(409, "a firmware update is running")

    import ace2_ota

    path = str(_ACEFW_DIR / "upload.bin")
    try:
        fw = await asyncio.to_thread(
            ace2_ota.load_image, path, "", payload.get("md5"),
            payload.get("password") or None)
    except ace2_ota.FlashError as e:
        detail = str(e)
        if detail.startswith("cannot decrypt .swu:"):
            return {"password_required": True, "error": detail}
        raise HTTPException(400, detail) from e
    if upload_id != _acefw.get("upload_id"):
        raise HTTPException(409, "Choose the firmware file again")

    for version, entry in ace2_ota.KNOWN_FIRMWARE.items():
        if version in ace2_ota.PATCH_SPECS:
            continue
        if (entry.get("md5"), entry["size"], entry["crc"]) == (
                fw.image_md5, len(fw.data), fw.image_crc):
            return {"version": version}
    return {"version": ""}


class _Ace2kDownload(BaseModel):
    version: str


# Published release assets pinned by size and SHA-256.
_ACEFW_OPEN_RELEASES = {
    "v1.1.61O-baseline": (
        "ACE2-Open-V1.1.61O-baseline.bin",
        79660,
        "5286e6fe40a26815a48287d90c5626c192db280501bea9ab0b862e6898eb6c93",
    ),
}


@app.post("/api/acefw/download_open")
async def acefw_download_open(req: _Ace2kDownload) -> dict:
    if _acefw_running():
        raise HTTPException(409, "a firmware update is running")
    release = _ACEFW_OPEN_RELEASES.get(req.version)
    if release is None:
        raise HTTPException(400, "This ACE2-Open release is not offered for download")
    filename, size, digest = release
    url = ("https://github.com/Simon-CR/ace2-pro-firmware-research/"
           f"releases/download/{req.version}/{filename}")
    data = bytearray()
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    data.extend(chunk)
                    if len(data) > size:
                        raise HTTPException(502, "Unexpected ACE2-Open release size")
    except httpx.HTTPError as exc:
        _trace.warning("acefw: ACE2-Open download failed: %s", exc)
        raise HTTPException(502, "ACE2-Open download from GitHub failed") from exc
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise HTTPException(502, "ACE2-Open release integrity check failed")
    return {**_acefw_stage(filename, bytes(data)), "open_release": req.version}


@app.post("/api/acefw/download_ace2k")
async def acefw_download_ace2k(req: _Ace2kDownload) -> dict:
    """Fetch a listed ace2k release image from tobecwb's GitHub releases
    into the staging slot, instead of an upload. Only versions on
    KNOWN_ACE2K with a sha256, and the bytes must match it."""
    if _acefw_running():
        raise HTTPException(409, "a firmware update is running")
    import ace2k_flasher
    ver = (req.version or "").strip()
    if not ace2k_flasher.downloadable(ver):
        raise HTTPException(400, f"ace2k {ver or '?'} is not offered for "
                                 "download")
    url = ace2k_flasher.release_url(ver)
    try:
        async with httpx.AsyncClient(
                timeout=ace2k_flasher.DOWNLOAD_TIMEOUT_S,
                follow_redirects=True) as client:
            r = await client.get(url)
            r.raise_for_status()
            data = r.content
    except Exception as e:
        _trace.warning("acefw: ace2k %s download failed: %s", ver, e)
        raise HTTPException(502, f"download of ace2k {ver} failed: "
                                 f"{str(e) or type(e).__name__}")
    if not data or len(data) > ace2k_flasher.DOWNLOAD_MAX_BYTES:
        raise HTTPException(502, f"download of ace2k {ver}: unexpected "
                                 f"size {len(data)} bytes")
    try:
        ace2k_flasher.check_download(ver, data)
    except ace2k_flasher.FlasherError as e:
        raise HTTPException(502, str(e))
    _trace.info("acefw: ace2k %s downloaded from %s (%d bytes, sha256 ok)",
                ver, url, len(data))
    out = _acefw_stage(f"ace2k-{ver}.bin", data)
    out["downloaded"] = True
    return out


def _ace2k_calibration_dir() -> str:
    import ace2k_flasher
    return ace2k_flasher.calibration_dir(MULTIACE_DATA_DIR)


@app.get("/api/acefw/calibrations")
async def acefw_calibrations() -> dict:
    """The factory calibrations the ace2k flasher saved, newest first."""
    import ace2k_flasher
    d = await asyncio.to_thread(_ace2k_calibration_dir)
    files = await asyncio.to_thread(ace2k_flasher.calibration_files, d)
    return {"dir": d, "files": files}


@app.get("/api/acefw/calibration/{name}")
async def acefw_calibration(name: str):
    """One saved calibration as a download. Only the tool's own file
    names out of the calibration folder."""
    import ace2k_flasher
    d = await asyncio.to_thread(_ace2k_calibration_dir)
    path = await asyncio.to_thread(ace2k_flasher.calibration_path, d, name)
    if not path:
        raise HTTPException(404, "no such calibration file")
    return FileResponse(path, media_type="text/plain", filename=name)


async def _acefw_run(ace: int, port: str, version: str,
                     password, md5, dry_run: bool, force: bool,
                     patch_to_open: bool = False,
                     patch_target: str = "",
                     gen1: bool = False) -> None:
    def _prog(pct, msg):
        _acefw["pct"] = pct
        _acefw["msg"] = str(msg)
    try:
        _acefw["state"] = "flashing"
        # Local imports: a missing/broken flasher module must
        # break THIS request, never the uvicorn start.
        upload = str(_ACEFW_DIR / "upload.bin")
        if gen1:
            # Gen 1 (ACE Pro) IAP flasher - its own transport, its own
            # tested-images gate (ace1_flash.check_known). `version` is
            # the Gen-1 entry id, not a version string: both entries
            # report 1.3.863, the md5 is what identifies the image.
            import ace1_flash
            fw, image_error = None, ""
            try:
                fw = await asyncio.to_thread(
                    ace1_flash.load_image, upload, version, md5)
            except Exception as e:
                image_error = str(e)
                # A real flash cannot proceed without the image; a dry
                # run can still test the port + version (the file half is
                # optional there, see flash()).
                if not dry_run:
                    raise
            _acefw["result"] = await asyncio.to_thread(
                ace1_flash.flash, port, fw, _prog, dry_run, image_error)
            return
        import ace2_ota
        fw, image_error = None, ""
        try:
            # patch_to_open: the user uploaded the STOCK V1.1.31 package;
            # extract it, then turn it into ACE2-Open in-process (Simon-CR
            # patch, deterministic + base-verified). The result carries the
            # patch target's version, so check_known gates the PATCHED image
            # byte-exact - a bad patch can never reach the wire. Load with a
            # neutral version label; apply_open_patch sets the real one.
            _load_ver = "" if patch_to_open else version
            fw = await asyncio.to_thread(
                ace2_ota.load_image, upload, _load_ver, md5, password)
            if patch_to_open:
                # The target is whatever the caller picked; the endpoint has
                # already validated it against PATCH_SPECS and fell back to
                # PATCH_TARGET when nothing was sent (an older frontend).
                _tgt = patch_target or ace2_ota.PATCH_TARGET
                _prog(None, "patching V1.1.31 -> ACE2-Open %s" % _tgt)
                fw = await asyncio.to_thread(ace2_ota.apply_open_patch,
                                             fw.data, _tgt)
        except Exception as e:
            image_error = str(e)
            # A real flash cannot proceed without the image; a dry run can
            # still test the port + version (the file half is optional
            # there, see flash()).
            if not dry_run:
                raise
        res = await asyncio.to_thread(
            ace2_ota.flash, port, fw, _prog, dry_run, force, image_error)
        _acefw["result"] = res
    except Exception as e:
        _acefw["error"] = str(e)
        _trace.warning("acefw: flash failed: %s", e)
    finally:
        _acefw["state"] = "resuming"
        try:
            await _mr_post("/printer/gcode/script",
                           {"script": f"ACE_FW_RESUME ACE={ace}"})
            _acefw["state"] = "error" if _acefw["error"] else "done"
        except Exception as e:
            # The port hand-back failed - that is now the loudest problem:
            # the unit stays disconnected until ACE_FW_RESUME succeeds.
            _acefw["error"] = ((_acefw["error"] + "; ") if _acefw["error"]
                               else "") + f"resume failed: {e}"
            _acefw["state"] = "error"
        _trace.info("acefw: finished state=%s result=%s error=%s",
                    _acefw["state"], _acefw["result"], _acefw["error"])


async def _acefw_release_confirmed(ace: int, upload_id=None) -> None:
    """ACE_FW_RELEASE, then flash only against a CONFIRMED hold: if the
    state does not show it, hand the port back and stop."""
    if _acefw_running():
        raise HTTPException(409, "a firmware update is already running")
    if upload_id and upload_id != _acefw.get("upload_id"):
        raise HTTPException(409, "Choose the firmware file again")
    _acefw.update({"state": "releasing", "ace": ace, "pct": None,
                   "msg": "releasing serial port", "error": "",
                   "result": None, "calibration": ""})
    try:
        await _mr_post("/printer/gcode/script",
                       {"script": f"ACE_FW_RELEASE ACE={ace}"})
    except Exception as e:
        _acefw.update({"state": "error", "error": f"release failed: {e}"})
        raise HTTPException(500, f"ACE_FW_RELEASE failed: {e}")
    state2 = _parse_state(await _query_state_gated())
    entry2 = next((a for a in (state2.get("aces") or [])
                   if int(a.get("idx", -1)) == ace), None)
    if not (entry2 and entry2.get("fw_hold")):
        try:
            await _mr_post("/printer/gcode/script",
                           {"script": f"ACE_FW_RESUME ACE={ace}"})
        except Exception:
            pass
        _acefw.update({"state": "error",
                       "error": "release not confirmed by the printer"})
        raise HTTPException(500, "release not confirmed by the printer")


def _acefw_ace2k_route(engine: str, image: dict, patch_to_open: bool):
    """Which flash goes to the ace2k flasher: an ace2k image on an ACE 2
    (stock, ACE2-Open or ace2k), and any image on a unit that runs ace2k
    (the way back to the factory firmware). Returns 'ace2k', 'factory' or
    None (the ACE 1 / ACE 2 engines)."""
    kind = (image or {}).get("kind") or ""
    if kind == "ace2k":
        if engine == "iap_v1":
            raise HTTPException(400, "an ace2k image is for an ACE 2 Pro, "
                                     "not for an ACE Pro")
        if engine in ("ota_v2", "ace2k"):
            return "ace2k"
        return None
    if engine == "ace2k":
        if patch_to_open:
            raise HTTPException(
                400, "the unit runs ace2k: flash the factory firmware "
                     "1.1.31 first, ACE2-Open afterwards")
        return "factory"
    return None


async def _acefw_run_ace2k(ace: int, port: str, target: str, version: str,
                           password, md5, dry_run: bool,
                           was_ace2k: bool) -> None:
    """Flash with tobecwb's ace2k flasher (vendor/ace2k_flash.pyz), then
    hand the port back: unchanged driver -> ACE_FW_RESUME; a unit that
    changes between stock and ace2k -> ACE_FW_SET_DRIVER + FIRMWARE_RESTART
    (its port is named in [ace] ace2k_ports, never guessed)."""
    def _prog(pct, msg):
        _acefw["pct"] = pct
        _acefw["msg"] = str(msg)
    after = "resume"
    try:
        import ace2k_flasher
        _acefw["state"] = "flashing"
        upload = str(_ACEFW_DIR / "upload.bin")
        image = dict(_acefw.get("image") or {})
        calib = await asyncio.to_thread(ace2k_flasher.calibration_dir,
                                        MULTIACE_DATA_DIR)
        if dry_run:
            cmd = ace2k_flasher.command(upload, port, calib, MOONRAKER_URL,
                                        identify=True)
            code, lines = await ace2k_flasher.run(
                cmd, calib, _prog, timeout=60.0,
                log=lambda l: _trace.info("ace2k flasher: %s", l))
            res = ace2k_flasher.verdict(code, lines, identify=True)
            res.update({"dry_run": True, "engine": "ace2k",
                        "image_ok": image.get("kind") in ("ace2k",
                                                          "factory"),
                        "size": image.get("size"),
                        "crc": image.get("crc32", "-"),
                        "md5": image.get("md5"),
                        "source": ("ace2k %s" % image.get("version", "?")
                                   if image.get("kind") == "ace2k"
                                   else "factory .bin"
                                   if image.get("kind") == "factory"
                                   else "-"),
                        "image_error": (image.get("error") or
                                        "not a raw image for the unit")})
            _acefw["result"] = res
            return
        image_path, flash_version = upload, None
        if target == "factory":
            # Stock 1.1.31 only, byte-exact (the ACE 2 gate), also out of
            # a .swu package.
            import ace2_ota
            fw = await asyncio.to_thread(ace2_ota.load_image, upload,
                                         version, md5, password)
            ace2_ota.check_known(fw)
            image_path = str(_ACEFW_DIR / "factory.bin")
            await asyncio.to_thread(Path(image_path).write_bytes, fw.data)
            flash_version = ace2k_flasher.FACTORY_VERSION
        cmd = ace2k_flasher.command(image_path, port, calib, MOONRAKER_URL,
                                    version=flash_version)
        _trace.info("acefw: ace2k flasher %s, MMU %s, %s -> %s",
                    ace2k_flasher.FLASHER_VERSION, ace, port,
                    "ace2k " + version if target == "ace2k"
                    else "factory " + version)
        code, lines = await ace2k_flasher.run(
            cmd, calib, _prog,
            log=lambda l: _trace.info("ace2k flasher: %s", l))
        # Saved before the first write, so also after a failed flash.
        _acefw["calibration"] = ace2k_flasher.saved_calibration(lines)
        # One file per unit: a copy of the factory backup goes again.
        _pruned = await asyncio.to_thread(
            ace2k_flasher.prune_calibrations, calib)
        if _pruned:
            _trace.info("acefw: %d duplicate calibration file(s) removed: %s",
                        len(_pruned), ", ".join(sorted(_pruned)))
            _acefw["calibration"] = _pruned.get(
                _acefw["calibration"], _acefw["calibration"])
        res = ace2k_flasher.verdict(code, lines)
        res.update({"engine": "ace2k", "target": target, "new": version,
                    "calibration_dir": calib})
        _acefw["result"] = res
        if target == "ace2k" and not was_ace2k:
            after = "ace2k"
        elif target == "factory" and was_ace2k:
            after = "stock"
    except Exception as e:
        _acefw["error"] = str(e)
        _trace.warning("acefw: ace2k flash failed: %s", e)
    finally:
        _acefw["state"] = "resuming"
        try:
            if after == "resume":
                await _mr_post("/printer/gcode/script",
                               {"script": f"ACE_FW_RESUME ACE={ace}"})
            else:
                await _mr_post("/printer/gcode/script",
                               {"script": f"ACE_FW_SET_DRIVER ACE={ace} "
                                          f"DRIVER={after}"})
                try:
                    await _mr_post("/printer/firmware_restart", {},
                                   timeout=15.0)
                except (httpx.ReadTimeout, httpx.ReadError,
                        httpx.RemoteProtocolError):
                    pass
                if isinstance(_acefw.get("result"), dict):
                    _acefw["result"]["restart"] = True
            _acefw["state"] = "error" if _acefw["error"] else "done"
        except Exception as e:
            _acefw["error"] = ((_acefw["error"] + "; ") if _acefw["error"]
                               else "") + f"hand-back failed: {e}"
            _acefw["state"] = "error"
            if after != "resume":
                try:
                    await _mr_post("/printer/gcode/script",
                                   {"script": f"ACE_FW_RESUME ACE={ace}"})
                except Exception:
                    pass
        _trace.info("acefw: finished state=%s result=%s error=%s",
                    _acefw["state"], _acefw["result"], _acefw["error"])


def _acefw_refuse_chained(state: dict, ace: int, port: str) -> None:
    """A unit on the ACE 2 daisy chain: '<cable>@<uid>' is no device node,
    and flashing on a shared cable is refused by the bus anyway (a unit in
    its bootloader is back at address 0). Every flash engine asks here
    before it releases the port."""
    if "@" not in port:
        return
    n = sum(1 for a in (state.get("aces") or [])
            if str(a.get("serial_path") or "").rpartition("@")[0]
            == port.rpartition("@")[0])
    if n > 1:
        raise HTTPException(409, (
            f"MMU {ace} is daisy-chained: flash this unit alone on "
            "its cable with v2_chain off (connect it alone, switch the "
            "ACE 2 daisy chain off under Devices, restart the firmware)"))
    raise HTTPException(409, (
        f"MMU {ace} runs on the ACE 2 daisy chain: switch v2_chain "
        "off (ACE 2 daisy chain under Devices) and restart the firmware "
        "to flash it"))


async def _acefw_flash_ace2k(ace: int, p: dict, dry_run: bool):
    """The ace2k half of /api/acefw/flash: returns the response, or None
    when this flash belongs to the ACE 1 / ACE 2 engines."""
    image = dict(_acefw.get("image") or {})
    if not (_ACEFW_DIR / "upload.bin").exists():
        return None
    state = _parse_state(await _query_state_gated())
    entry = next((a for a in (state.get("aces") or [])
                  if int(a.get("idx", -1)) == ace), None)
    if entry is None:
        return None
    engine = str(entry.get("flash_engine") or "")
    target = _acefw_ace2k_route(engine, image, bool(p.get("patch_to_open")))
    if target is None:
        return None
    port = str(entry.get("serial_path") or "").strip()
    if not port:
        raise HTTPException(400, "MMU reports no serial path")
    _acefw_refuse_chained(state, ace, port)
    try:
        import ace2k_flasher
        ace2k_flasher.check_tool()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, str(e))
    version = ""
    if target == "ace2k":
        version = image.get("version") or ""
        if not dry_run:
            if image.get("error"):
                raise HTTPException(400, image["error"])
            try:
                ace2k_flasher.check_known(image)
            except Exception as e:
                raise HTTPException(400, str(e))
    else:
        version = str(p.get("version") or "").strip()
        if not dry_run and version != ace2k_flasher.FACTORY_VERSION:
            raise HTTPException(
                400, "the unit runs ace2k: only the factory firmware %s "
                     "can be flashed back" % ace2k_flasher.FACTORY_VERSION)
    await _acefw_release_confirmed(ace, p.get("upload_id"))
    asyncio.create_task(_acefw_run_ace2k(
        ace, port, target, version, p.get("password") or None,
        p.get("md5") or None, dry_run, engine == "ace2k"))
    return {"ok": True, "engine": "ace2k", "target": target}


@app.post("/api/acefw/flash")
async def acefw_flash(payload: dict | None = None) -> dict:
    """Release the port via Klipper, then flash in the background with the
    engine of the unit's generation (Gen 1 IAP / Gen 2 OTA - routed by the
    protocol Klipper reports). dry_run runs the identical chain (release,
    open, version query, firmware parse) without writing anything - the
    'Testlauf'."""
    p = payload or {}
    if _acefw_running():
        raise HTTPException(409, "a firmware update is already running")
    try:
        ace = int(p.get("ace"))
    except (TypeError, ValueError):
        raise HTTPException(400, "ace index required")
    dry_run = bool(p.get("dry_run"))
    # tobecwb's ace2k flasher: an ace2k image, or a unit that runs ace2k.
    # Decided by the staged file and the engine Klipper reports.
    _ace2k = await _acefw_flash_ace2k(ace, p, dry_run)
    if _ace2k is not None:
        return _ace2k
    version = str(p.get("version") or "").strip()
    # The client's pick, before a patch target may overwrite it below. On
    # a Gen-1 target the patch stage does not exist, so the rewrite below
    # is undone from here (a stray patch flag must not change which image
    # the Gen-1 flasher is told to load).
    version_req = version
    # Patch-to-Open: the upload is stock V1.1.31 and the backend patches it
    # to ACE2-Open before flashing. The effective TARGET (gate key + announce
    # base) then becomes ace2_ota.PATCH_TARGET regardless of the selected
    # version; guarded to the 1.1.31 source so it cannot be ticked for
    # another base.
    patch_to_open = bool(p.get("patch_to_open"))
    # Which ACE2-Open build to patch to. The frontend offers every entry of
    # PATCH_SPECS and sends the picked one; no value means the preselection,
    # so an older frontend keeps working unchanged. Validated against the
    # registry here, before the port release cycle, so an unknown string
    # cannot reach the patcher.
    _target = str(p.get("patch_target") or "").strip()
    if patch_to_open:
        try:
            import ace2_ota
            _known = ace2_ota.KNOWN_FIRMWARE
            _specs = getattr(ace2_ota, "PATCH_SPECS", {})
            if _target and _target not in _specs:
                raise HTTPException(
                    400, f"{_target} is not an ACE2-Open patch target")
            if not _target:
                _target = getattr(ace2_ota, "PATCH_TARGET", "")
            if not (_target and _known.get(_target)
                    and hasattr(ace2_ota, "apply_open_patch")):
                _target = ""
        except HTTPException:
            raise
        except Exception:
            _target = ""
        if not _target:
            raise HTTPException(400, "the ACE2-Open patch target is not "
                                     "available in this build")
        version = _target
    # The version is the string ANNOUNCED to the ACE + the skip/verify key
    # - a real flash needs it, a dry run does not (it only reads the
    # current version). So it is required only for the actual flash.
    if not version and not dry_run:
        raise HTTPException(400, "target version required (a Gen-2 version "
                                 "or a Gen-1 image id)")
    # Fast reject for an unlisted target BEFORE the port release cycle -
    # the byte-exact gate (check_known) sits in the matching flash path
    # itself. A target may be a Gen-2 version string or a Gen-1 image id;
    # whichever list knows it lets the request through, and the flasher
    # picked below still has to accept the bytes.
    if version and not dry_run:
        try:
            import ace2_ota
            _known = ace2_ota.KNOWN_FIRMWARE.get(
                version.lstrip("Vv")) is not None
        except Exception:
            _known = True    # module trouble -> the in-flash gate decides
        if not _known:
            try:
                import ace1_flash
                _known = version in ace1_flash.KNOWN_FIRMWARE
            except Exception:
                _known = True
        if not _known:
            raise HTTPException(
                400, f"version {version} is not on the tested list")
    if not (_ACEFW_DIR / "upload.bin").exists():
        raise HTTPException(400, "no firmware file uploaded")
    state = _parse_state(await _query_state_gated())
    entry = next((a for a in (state.get("aces") or [])
                  if int(a.get("idx", -1)) == ace), None)
    if entry is None:
        raise HTTPException(404, f"no MMU {ace}")
    port = str(entry.get("serial_path") or "").strip()
    if not port:
        raise HTTPException(400, "MMU reports no serial path")
    _acefw_refuse_chained(state, ace, port)
    # Which generation owns this unit? The web sends the same payload for
    # both; the routing is by the protocol Klipper detected, never by a
    # client flag - a V1 image can never be fed to the ACE 2 engine.
    _engine = str(entry.get("flash_engine") or "")
    if _engine not in ("iap_v1", "ota_v2"):
        raise HTTPException(400, f"MMU {ace} has no flash engine ({_engine or 'none'})")
    gen1 = _engine == "iap_v1"
    if gen1 and patch_to_open:
        # The ACE2-Open patcher is a Gen-2 stage on a Gen-2 stock image;
        # ignore the flag on a Gen-1 target instead of feeding the
        # patcher a Gen-1 image (which it would only reject). The patch
        # rewrite above may also have replaced the picked version - put
        # the client's own pick back before the Gen-1 flasher sees it.
        patch_to_open, _target = False, ""
        version = version_req
        if not version and not dry_run:
            raise HTTPException(400, "a Gen-1 image id is required")
    # Paranoia gate inside: flash only against a CONFIRMED hold.
    await _acefw_release_confirmed(ace, p.get("upload_id"))
    asyncio.create_task(_acefw_run(
        ace, port, version, p.get("password") or None,
        p.get("md5") or None, dry_run, bool(p.get("force")),
        patch_to_open, _target, gen1))
    return {"ok": True}


@app.get("/api/acefw/status")
async def acefw_status() -> dict:
    return dict(_acefw)


@app.get("/api/acefw/versions")
async def acefw_versions() -> dict:
    """The tested-image allowlists, one per generation.
    'versions' is the Gen-2 list - the UI's version dropdown offers exactly
    these; the byte gate sits in ace2_ota.flash via check_known. The
    ACE2-Open build is NOT offered as a direct target: it is reached by
    uploading stock 1.1.31 and ticking 'patch to ACE2-Open'. Its
    KNOWN_FIRMWARE entry stays - it is the byte-exact gate for the
    patched image.
    'gen1_versions' is the Gen-1 (ACE Pro) list - images, not versions:
    the Gen-1 flasher announces 1.3.863 for every entry, so the entry id
    selects the image and the md5 is the gate (ace1_flash.check_known).
    'file' is the release asset name - the Gen-1 equivalent of the .swu
    hint next to the Gen-2 versions."""
    try:
        import ace2_ota
        out = {"versions": [
            {"version": v, "size": e.get("size"),
             "crc": "0x%04X" % e["crc"], "source": e.get("source", ""),
             # The googleable package name - shown in brackets behind the
             # version in the dropdown.
             "swu": e.get("swu", "")}
            for v, e in sorted(ace2_ota.KNOWN_FIRMWARE.items())
            if v not in getattr(ace2_ota, "PATCH_SPECS", {"1.1.3O": 1})],
            # The patch targets are offered as a checkbox plus a picker
            # on the 1.1.31 upload instead - the UI shows them when this is
            # set. They are whatever ace2_ota can build, so a newer
            # ACE2-Open arrives here by adding its spec, not by editing the
            # UI. patch_target is the PRESELECTION; patch_targets is the
            # whole ladder, newest first, each with the size that
            # distinguishes them. The preselection is listed first.
            "patch_target": (getattr(ace2_ota, "PATCH_TARGET", "1.1.3O")
                             if hasattr(ace2_ota, "apply_open_patch")
                             else ""),
            "patch_targets": ([
                {"version": v,
                 "size": (ace2_ota.KNOWN_FIRMWARE.get(v) or {}).get("size"),
                 "tested": (ace2_ota.KNOWN_FIRMWARE.get(v) or {}).get(
                     "tested", "")}
                for v in sorted(sorted(getattr(ace2_ota, "PATCH_SPECS", {}),
                                       reverse=True),
                                key=lambda v: v != getattr(
                                    ace2_ota, "PATCH_TARGET", ""))
                if ace2_ota.KNOWN_FIRMWARE.get(v)]
                if hasattr(ace2_ota, "apply_open_patch") else [])}
    except Exception as e:
        out = {"versions": [], "error": str(e)}
    try:
        import ace1_flash
        out["gen1_versions"] = [
            {"id": k, "version": e.get("version", ""),
             "label": e.get("label", ""), "file": e.get("file", ""),
             "size": e.get("size"), "crc": "0x%04X" % e["crc"],
             "md5": e.get("md5", ""), "source": e.get("source", ""),
             "tested": e.get("tested", "")}
            for k, e in ace1_flash.KNOWN_FIRMWARE.items()]
    except Exception as e:
        # A broken Gen-1 module must not take the Gen-2 list down with it.
        out["gen1_versions"] = []
        out["gen1_error"] = str(e)
    # ace2k (tobecwb): the released images and the vendored flasher. The
    # image is chosen by the uploaded file (it carries its version).
    try:
        import ace2k_flasher
        out["ace2k_versions"] = [
            {"version": v, "tag": f"v{v}", "tested": e.get("tested", ""),
             "md5": e.get("md5", ""),
             "download": ace2k_flasher.downloadable(v)}
            for v, e in sorted(ace2k_flasher.KNOWN_ACE2K.items(),
                               reverse=True)]
        out["ace2k_flasher"] = {
            "version": ace2k_flasher.FLASHER_VERSION,
            "available": ace2k_flasher.available(),
            "factory": ace2k_flasher.FACTORY_VERSION}
    except Exception as e:
        out["ace2k_versions"] = []
        out["ace2k_error"] = str(e)
    out["open_releases"] = [{"version": tag, "tag": tag} for tag in _ACEFW_OPEN_RELEASES]
    return out

# What this process last knew Spoolman's PA field to hold, per smid - the
# piggyback push's change gate. RAM only: after a backend restart the first
# differing check costs one GET per linked spool to re-learn, then it is
# quiet again. Keyed on the NORMALIZED matrix (_pa_norm).
_sm_pa_pushed: dict = {}


async def _spoolman_pa_maybe_push(client, base: str, smid: str,
                                  local_pa) -> bool:
    """Piggyback PA push for the consumption pusher: acts only when the
    local matrix differs from what this process last saw/wrote in Spoolman
    (RAM gate -> the periodic tick normally costs NOTHING). On a change:
    one GET (also yields the extra dict the PATCH must carry), skip if
    Spoolman already matches, else PATCH. Local leads."""
    if not isinstance(local_pa, dict):
        return False
    want = _pa_norm(local_pa)
    if _sm_pa_pushed.get(smid) == want:
        return False
    r = await client.get(f"{base}/api/v1/spool/{smid}")
    r.raise_for_status()
    sp = r.json()
    if not isinstance(sp, dict):
        return False
    if (_spoolman_pa_extra(sp) or {}) == want:
        _sm_pa_pushed[smid] = want
        return False
    ok = await _spoolman_pa_push_one(client, base, smid, sp, local_pa)
    if ok:
        _sm_pa_pushed[smid] = want
    return ok


async def _spoolman_push(base: str, spools: dict) -> tuple[int, list[str]]:
    """Report consumption per spool as LENGTH, so Spoolman applies its own
    density/diameter and our estimate never enters its database. The synced
    counter advances only after a 2xx, so a failure repeats the same amount
    next time instead of losing or double-counting it.
    Also the ONE home of the PA push, so every sync moment updates it: this
    runs on the periodic tick, pause, idle, print-end
    AND the manual button - and never in SpoolLink mode (that branch
    returns before pushing), which is exactly the mod-owns-the-field gate."""
    pushed, errs = 0, []
    async with httpx.AsyncClient(timeout=_SPOOLMAN_TIMEOUT) as client:
        for sp in (spools or {}).values():
            smid = str(sp.get("spoolman_id") or "").strip()
            if not smid:
                continue
            try:
                await _spoolman_pa_maybe_push(client, base, smid,
                                              sp.get("pa_matrix"))
            except (httpx.HTTPError, ValueError) as e:
                _trace.info("spoolman: pa push SM%s failed: %s", smid,
                            str(e) or type(e).__name__)
            try:
                used = float(sp.get("used_mm") or 0.0)
                done = float(sp.get("spoolman_synced_mm") or 0.0)
            except (TypeError, ValueError):
                continue
            delta = used - done
            if delta <= 0.5:      # sub-millimetre noise is not a report
                continue
            try:
                r = await client.put(f"{base}/api/v1/spool/{smid}/use",
                                     json={"use_length": round(delta, 2)})
                r.raise_for_status()
            except httpx.HTTPError as e:
                errs.append(f"#{sp.get('id')}: {e}")
                continue
            await _mr_post("/printer/gcode/script", {
                "script": f"ACE_SPOOL_SET ID={sp.get('id')} "
                          f"SYNCED_MM={round(used, 1)}"},
                timeout=_MR_SPOOL_GCODE_TIMEOUT)
            pushed += 1
    return pushed, errs

async def _spoolman_sync(pull: bool = True, push: bool = True) -> dict:
    state = _parse_state(await _query_state_gated())
    base = (state.get("spoolman_url") or "").strip().rstrip("/")
    if not base:
        raise HTTPException(400, "no Spoolman URL configured")
    if state.get("spool_mode") == "local":
        raise HTTPException(400, "spool mode is local - nothing to sync")
    if _spoolman_lock.locked():
        raise HTTPException(409, "a Spoolman sync is already running")
    async with _spoolman_lock:
        pushed, pulled, errs = 0, 0, []
        # Push FIRST: the pull adopts Spoolman's remaining weight and resets
        # the local counters, so pulling first would discard exactly the
        # consumption we still owe it.
        if push:
            pushed, errs = await _spoolman_push(base, state.get("spools") or {})
        if pull:
            state2 = _parse_state(await _query_state_gated()) if push else state
            # force: this is the manual button / the print-end sync - a
            # once-per-ask moment where the exact value must land (the
            # change deadband is periodic-tick economy only).
            pulled, _ = await _spoolman_refresh_known(
                base, state2.get("spools") or {}, force=True)
        _spoolman_last.update({"ts": time.time(), "ok": not errs,
                               "msg": "; ".join(errs)[:300],
                               "pulled": pulled, "pushed": pushed})
        return dict(_spoolman_last)

@app.get("/api/spoolman/status")
async def spoolman_status() -> dict:
    return dict(_spoolman_last)

@app.get("/api/spoolman/ping")
async def spoolman_ping() -> dict:
    """Is the configured instance actually answering? Drives the REAL
    connection checkmark in the config tab - the old always-visible one
    was the save button, which next to a URL field read as "connected".
    Probes Spoolman's own /api/v1/info; never raises,
    the caller only wants true/false plus a reason for the tooltip."""
    state = _parse_state(await _query_state_gated())
    base = (state.get("spoolman_url") or "").strip().rstrip("/")
    if not base:
        return {"ok": False, "reason": "no_url"}
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            r = await client.get(f"{base}/api/v1/info")
            r.raise_for_status()
            info = r.json() if r.content else {}
        return {"ok": True,
                "version": str((info or {}).get("version", ""))}
    except (httpx.HTTPError, ValueError) as e:
        return {"ok": False, "reason": str(e)[:200]}

@app.post("/api/spoolman/sync")
async def spoolman_sync(payload: dict | None = None) -> dict:
    p = payload or {}
    return await _spoolman_sync(pull=bool(p.get("pull", True)),
                                push=bool(p.get("push", True)))

@app.post("/api/macro")
async def run_macro(req: MacroRequest) -> dict:
    parts = [req.name]
    if req.args:
        for k, v in req.args.items():
            parts.append(_gcode_kv(k, v))
    script = " ".join(parts)
    try:
        # Moonraker's /printer/gcode/script blocks until Klipper finishes
        # the gcode. Returns immediately on completion regardless of
        # timeout value; the timeout only fires if Klipper truly hangs
        # (e.g. MCU disconnect, deadlock). ACE_SWITCH TARGET=N AUTOLOAD=1
        # = full unload + load cycle (~14 min observed); worst-case
        # retry storm on a stuck slot can push toward 25 min. 1800s
        # gives margin for the worst case while still catching real
        # hangs.
        result = await _mr_post("/printer/gcode/script",
                                {"script": script}, timeout=1800.0)
    except httpx.HTTPStatusError as e:
        print('[/api/macro] HTTPStatusError on %r: %d %s'
              % (script, e.response.status_code,
                 (e.response.text or '').strip()[:300]),
              file=sys.stderr, flush=True)
        raise HTTPException(
            status_code=e.response.status_code,
            detail=e.response.text,
        )
    except httpx.HTTPError as e:
        print('[/api/macro] HTTPError on %r: %s: %s'
              % (script, type(e).__name__, str(e) or '(no message)'),
              file=sys.stderr, flush=True)
        raise HTTPException(status_code=502,
            detail='moonraker: %s' % (str(e) or type(e).__name__))
    return {"script": script, "result": result}

def _raw_calibration(status: dict) -> dict:
    ace = status.get('ace', {}) or {}
    return ace.get('calibration') or {'state': 'idle', 'session_id': 0}

def _moonraker_error_text(detail: str) -> str:
    """Moonraker answers a failed G-code script with a JSON body that
    carries the message next to a full traceback; the page only needs the
    message. Anything that is not that JSON is returned unchanged."""
    try:
        body = json.loads(detail)
    except (TypeError, ValueError):
        return detail
    error = body.get('error') if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get('message'):
        return str(error['message'])
    if isinstance(error, str) and error:
        return error
    return detail

async def _dispatch_calibration(script: str) -> dict:
    try:
        return await _mr_post('/printer/gcode/script', {'script': script},
                              timeout=30.0)
    except httpx.HTTPStatusError as e:
        detail = _moonraker_error_text(
            e.response.text if e.response is not None else str(e))
        raise HTTPException(
            status_code=e.response.status_code if e.response is not None else 502,
            detail=detail)
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail='moonraker: %s' % e)

@app.get('/api/calibration')
async def get_calibration() -> dict:
    try:
        status = await _query_state_gated()
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail='moonraker: %s' % e)
    return _raw_calibration(status)

@app.post('/api/calibration/start')
async def start_calibration(payload: CalibrationStart) -> dict:
    if not (0 <= payload.ace <= 3 and 0 <= payload.slot <= 3
            and 0 <= payload.head <= 3):
        raise HTTPException(400, 'ace, slot and head must be 0-3')
    scope = (payload.scope or 'ace').strip().lower()
    if scope not in ('ace', 'slot'):
        raise HTTPException(400, 'scope must be ace or slot')
    script = ('ACE_CALIBRATION_START ACE=%d SLOT=%d HEAD=%d SCOPE=%s'
              % (payload.ace, payload.slot, payload.head, scope))
    result = await _dispatch_calibration(script)
    return {'ok': True, 'script': script, 'result': result}

@app.post('/api/calibration/action')
async def calibration_action(payload: CalibrationAction) -> dict:
    action = (payload.action or '').strip().lower()
    try:
        status = await _query_state_gated()
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail='moonraker: %s' % e)
    current = _raw_calibration(status)
    if (payload.session_id is not None
            and int(current.get('session_id', 0)) != payload.session_id):
        raise HTTPException(409, 'calibration session changed; reload state')
    if action == 'feed':
        script = 'ACE_CALIBRATION_FEED'
    elif action == 'retract':
        length = int(payload.length or 0)
        if length < 5 or length > 5000:
            raise HTTPException(400, 'retract length must be 5-5000 mm')
        script = 'ACE_CALIBRATION_RETRACT LENGTH=%d' % length
    elif action == 'feed_jog':
        length = int(payload.length or 0)
        if length < 5 or length > 5000:
            raise HTTPException(400, 'forward jog length must be 5-5000 mm')
        script = 'ACE_CALIBRATION_FEED_JOG LENGTH=%d' % length
    elif action == 'mark_swap':
        script = 'ACE_CALIBRATION_MARK MARK=swap'
    elif action == 'mark_undo':
        script = 'ACE_CALIBRATION_MARK MARK=undo'
    elif action == 'stop':
        script = 'ACE_CALIBRATION_STOP'
    elif action == 'resume':
        script = 'ACE_CALIBRATION_RESUME'
    elif action == 'home':
        script = 'ACE_CALIBRATION_HOME'
    elif action == 'verify_hub_jog':
        length = int(payload.length or 0)
        if length not in (5, 10, 25, 50):
            raise HTTPException(400, 'hub jog must be 5, 10, 25 or 50 mm')
        script = 'ACE_CALIBRATION_VERIFY ACTION=hub_jog LENGTH=%d' % length
    elif action == 'return_park':
        script = 'ACE_CALIBRATION_RETURN'
    elif action == 'verify_start':
        script = 'ACE_CALIBRATION_VERIFY ACTION=start'
        route = (payload.ace, payload.slot, payload.head)
        if any(value is not None for value in route):
            if not all(value is not None for value in route):
                raise HTTPException(400, 'verify route requires ace, slot and head')
            if not all(0 <= int(value) <= 3 for value in route):
                raise HTTPException(400, 'ace, slot and head must be 0-3')
            scope = (payload.scope or 'ace').strip().lower()
            if scope not in ('ace', 'slot'):
                raise HTTPException(400, 'scope must be ace or slot')
            script += ' ACE=%d SLOT=%d HEAD=%d SCOPE=%s' % (
                payload.ace, payload.slot, payload.head, scope)
        values = (payload.load_budget, payload.swap, payload.retract)
        if all(value is not None for value in values):
            script += ' LOAD=%d SWAP=%d RETRACT=%d' % tuple(
                int(value) for value in values)
    elif action == 'verify_continue':
        script = 'ACE_CALIBRATION_VERIFY ACTION=continue'
    elif action == 'verify_pause':
        script = 'ACE_CALIBRATION_VERIFY ACTION=pause'
    elif action == 'verify_resume':
        script = 'ACE_CALIBRATION_VERIFY ACTION=resume'
    elif action == 'verify_jog':
        length = int(payload.length or 0)
        if abs(length) not in (1, 2, 5, 10):
            raise HTTPException(
                400, 'verification jog must be +/-1, 2, 5, or 10 mm')
        script = 'ACE_CALIBRATION_VERIFY ACTION=jog LENGTH=%d' % length
    elif action == 'cancel':
        script = 'ACE_CALIBRATION_CANCEL'
    elif action == 'reset':
        script = 'ACE_CALIBRATION_RESET'
    else:
        raise HTTPException(400, 'unknown calibration action')
    result = await _dispatch_calibration(script)
    return {'ok': True, 'script': script, 'result': result}

@app.post('/api/calibration/unload-cancel')
async def cancel_calibration_unload() -> dict:
    """Cancel preparation out-of-band through a Klipper webhook.

    This deliberately does not dispatch G-code: a cancellation submitted to
    the G-code queue cannot run until the blocking unload has already ended.
    """
    try:
        result = await _mr_post(
            '/printer/multiace/calibration_unload_cancel', {}, timeout=5.0)
    except httpx.HTTPStatusError as e:
        detail = e.response.text if e.response is not None else str(e)
        raise HTTPException(
            status_code=e.response.status_code if e.response is not None else 502,
            detail=detail)
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail='moonraker: %s' % e)
    return {'ok': True, 'result': result}

def _extract_params(text: str) -> tuple[dict[str, str], dict[int, dict[str, str]]]:
    """Pull `key: value` pairs out of [ace] and per-ACE [ace N] sections.
    Returns (main_params, per_ace_params) where per_ace_params is a dict
    keyed by ACE index (int). Comments are skipped."""
    main: dict[str, str] = {}
    per_ace: dict[int, dict[str, str]] = {}
    section: object = None
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("[") and s.endswith("]"):
            head = s[1:-1].strip()
            if head == "ace":
                section = "ace"
            elif head.startswith("ace ") or head.startswith("ace\t"):
                try:
                    section = int(head.split(None, 1)[1])
                except (IndexError, ValueError):
                    section = None
            else:
                section = None
            continue
        if section is None or ":" not in s:
            continue
        k, v = s.split(":", 1)
        key, val = k.strip(), v.strip()
        if section == "ace":
            main[key] = val
        else:
            per_ace.setdefault(section, {})[key] = val
    return main, per_ace

def _swap_cost_path() -> Optional[Path]:
    """swap_cost.py, looked up like job_history.py: next to main.py first
    (where the installer puts it on the printer), then <config>/tools, then
    the checkout's multiace/tools."""
    here = Path(__file__).resolve().parent
    for cand in (here / "swap_cost.py",
                 Path(_CFG_DIR) / "tools" / "swap_cost.py",
                 here.parent.parent / "tools" / "swap_cost.py"):
        if cand.is_file():
            return cand
    return None

def _ensure_swap_cost() -> None:
    """Hand preflight_core the cost model when its own imports found none.
    Without it a preflight still works, it just has no estimate."""
    if preflight_core._swap_cost is None:
        path = _swap_cost_path()
        if path is not None:
            preflight_core.load_swap_cost(path)

#: ace.cfg scalars the swap cost model reads: the lengths and speeds it can
#: compute from, plus the purge policy values. The terms it cannot compute
#: stay named constants in swap_cost.UNMEASURED_S.
_SWAP_COST_KEYS = (
    "feed_speed", "retract_speed", "load_length", "retract_length",
    "swap_retract_length", "seat_overshoot_length", "swap_anti_ooze_retract",
    "swap_purge_length", "swap_purge_min", "swap_purge_max",
    "swap_purge_scale", "swap_purge_floor", "swap_purge_cap",
    "filament_diameter",
)
_BG_LOAD_ENABLED_RE = re.compile(
    r"^\s*load_enabled\s*:\s*(\S+)", re.IGNORECASE)

def _as_float(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None

def _read_bg_load_mode(text: str) -> str:
    """[ace_bg_swap] load_enabled as "true" (full background swap, the
    default), "transport" (the load stages at the toolhead sensor) or
    "false" (background unload only). In the last two the arrival loads
    inline with the full flush."""
    in_section = False
    for raw in text.splitlines():
        s = raw.strip()
        if s.startswith("[") and s.endswith("]"):
            in_section = s[1:-1].strip() == "ace_bg_swap"
            continue
        if in_section:
            m = _BG_LOAD_ENABLED_RE.match(raw)
            if m:
                v = m.group(1).strip().lower()
                if v in ("1", "true", "yes", "on"):
                    return "true"
                return "transport" if v == "transport" else "false"
    return "true"

def _read_bg_option(text: str, key: str):
    """An active `key:` line in [ace_bg_swap], or None."""
    rx = re.compile(r"^\s*%s\s*[:=]\s*(\S+)" % re.escape(key), re.IGNORECASE)
    in_section = False
    for raw in text.splitlines():
        s = raw.strip()
        if s.startswith("[") and s.endswith("]"):
            in_section = s[1:-1].strip() == "ace_bg_swap"
            continue
        if in_section:
            m = rx.match(raw)
            if m:
                return m.group(1)
    return None

def _swap_cost_params() -> dict:
    """The cost model's inputs, straight out of [ace] / [ace N].

    A user who lengthens their bowden gets a longer estimate without
    touching any code: the mechanical terms come from the config, not from
    hardcoded numbers.
    """
    try:
        text = Path(MULTIACE_CFG_PATH).read_text(encoding="utf-8")
        main, per_ace = _extract_params(text)
    except Exception:
        return {"main": {}, "per_ace": {}}
    out: dict = {}
    for key in _SWAP_COST_KEYS:
        v = _as_float(main.get(key))
        if v is not None:
            out[key] = v
    raw = str(main.get("purge_matrix", "")).strip().lower()
    if raw:
        out["purge_matrix"] = raw in ("1", "true", "yes", "on")
    out["bg_load"] = _read_bg_load_mode(text)
    pe = _as_float(_read_bg_option(text, "prime_extra"))
    if pe is not None:
        out["bg_prime_extra"] = pe
    ps = _as_float(_read_bg_option(text, "prime_scale"))
    if ps is not None:
        out["bg_prime_scale"] = ps
    tip_pull = _tipform_default_pull_s(text)
    if tip_pull is not None:
        out["tip_form_pull_s"] = tip_pull
    per: dict = {}
    for ace_idx, section in (per_ace or {}).items():
        vals = {}
        for key, raw in section.items():
            v = _as_float(raw)
            if v is not None and (key in _SWAP_COST_KEYS
                                  or key.rsplit("_", 1)[0] in _SWAP_COST_KEYS):
                vals[key] = v
        if vals:
            per[int(ace_idx)] = vals
    return {"main": out, "per_ace": per}

_TIPFORM_SECTION_RE = re.compile(r"^\[\s*ace_tipform\s*\]\s*$")
_TIPFORM_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_\-@]*)\s*:\s*(.*)$")
# Optional "@<driver>" suffix = a row for heads fed by that driver only.
_TIPFORM_NAME_RE = re.compile(r"^[a-z0-9_\-]{1,32}(@[a-z0-9_]{1,16})?$")
_tipform_mod_cache: dict = {"sig": None, "mod": None}

def _load_tipform_module():
    """Import the INSTALLED ace_tipform.py so the web validates tables with
    the exact parser Klipper will run them through (a bad table written
    unvalidated would HALT Klipper at the next restart). mtime-aware like
    the post-processor loader (updates replace the file, uvicorn lives
    on). None = module not on this build -> editor disabled."""
    import importlib.util
    candidates = [
        Path(p) for p in _user_paths("klipper/klippy/extras/ace_tipform.py")
    ] + [
        Path(__file__).resolve().parents[2] / "klipper" / "extras"
        / "ace_tipform.py",
    ]
    for cand in candidates:
        try:
            if not cand.is_file():
                continue
            st = cand.stat()
            sig = (str(cand), st.st_mtime, st.st_size)
            if _tipform_mod_cache["sig"] == sig \
                    and _tipform_mod_cache["mod"] is not None:
                return _tipform_mod_cache["mod"]
            spec = importlib.util.spec_from_file_location(
                "ace_tipform_webvalidate", str(cand))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _tipform_mod_cache["sig"] = sig
            _tipform_mod_cache["mod"] = mod
            return mod
        except Exception as e:
            print("[/api/tipform] validator load failed from %s: %s"
                  % (cand, e), file=sys.stderr, flush=True)
    return None

def _extract_tipform(text: str) -> tuple[str, dict[str, str]]:
    """(mode, {table_name: raw_table_string}) from the cfg's [ace_tipform]
    section. Missing section -> ('stock', {})."""
    mode, tables = "stock", {}
    in_section = False
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = bool(_TIPFORM_SECTION_RE.match(stripped))
            continue
        if not in_section or not stripped or stripped.startswith("#"):
            continue
        if raw[:1] in (" ", "\t"):
            continue
        m = _TIPFORM_KEY_RE.match(stripped)
        if not m:
            continue
        key, val = m.group(1).strip().lower(), m.group(2).strip()
        if key == "mode":
            mode = val.lower()
        else:
            tables[key] = val
    return mode, tables

def _tipform_default_pull_s(text: str):
    """Seconds the pull moves of the `default` [ace_tipform] table take, for
    the swap estimate; None for the stock sequence (mode stock, no default
    table, a table of parameters only, or anything that does not parse).
    The estimate has no material per swap, so one table stands for all."""
    try:
        mode, tables = _extract_tipform(text)
        raw = tables.get("default")
        if mode != "custom" or not raw:
            return None
        mod = _load_tipform_module()
        if mod is None:
            return None
        tokens = mod.parse_table(raw)[0]
        moves = [(t[1], t[2]) for t in tokens if t[0] == "move"]
        if not moves:
            return None
        _ensure_swap_cost()
        sc = preflight_core._swap_cost
        if sc is None or not hasattr(sc, "tip_pull_seconds"):
            return None
        pauses = sum(t[1] for t in tokens if t[0] == "pause")
        return float(sc.tip_pull_seconds(moves, pauses))
    except Exception:
        return None

def _rewrite_tipform_section(text: str, mode: str,
                             tables: dict[str, str]) -> str:
    """Replace (or append) the [ace_tipform] section body. Everything
    outside the section - including the shipped comment block ABOVE the
    header - is preserved byte-identically."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i, n = 0, len(lines)
    placed = False
    while i < n:
        raw = lines[i]
        if _TIPFORM_SECTION_RE.match(raw.strip()):
            out.append(raw if raw.endswith("\n") else raw + "\n")
            out.append("mode: %s\n" % mode)
            for key in sorted(tables.keys()):
                out.append("%s: %s\n" % (key, tables[key]))
            i += 1
            while i < n and not lines[i].lstrip().startswith("["):
                i += 1
            placed = True
            continue
        out.append(raw)
        i += 1
    if not placed:
        if out and out[-1].strip():
            out.append("\n")
        out.append("[ace_tipform]\n")
        out.append("mode: %s\n" % mode)
        for key in sorted(tables.keys()):
            out.append("%s: %s\n" % (key, tables[key]))
    return "".join(out)

@app.get("/api/tipform")
async def get_tipform() -> dict:
    """The tip-forming editor state: cfg truth (mode + raw table strings)
    plus whether this build supports the feature at all."""
    mod = _load_tipform_module()
    p = Path(_resolve_cfg_path())
    mode, tables = ("stock", {})
    if p.exists():
        mode, tables = _extract_tipform(p.read_text(encoding="utf-8"))
    return {
        "supported": mod is not None,
        "mode": mode,
        "tables": tables,
    }

@app.post("/api/tipform")
async def set_tipform(payload: TipformUpdate) -> dict:
    """Validate + write the [ace_tipform] section. Validation runs the
    installed module's parse_table - the same code Klipper runs at
    startup - so a table the web accepts can never halt the printer."""
    mod = _load_tipform_module()
    if mod is None:
        raise HTTPException(409, "this build has no ace_tipform module - "
                            "update multiACE first")
    mode = (payload.mode or "stock").strip().lower()
    if mode not in ("stock", "custom"):
        raise HTTPException(400, "mode must be 'stock' or 'custom'")
    tables: dict[str, str] = {}
    for name, raw in (payload.tables or {}).items():
        key = (name or "").strip().lower()
        raw = (raw or "").strip()
        if not raw:
            continue
        if key == "mode" or not _TIPFORM_NAME_RE.match(key):
            raise HTTPException(
                400, "invalid table name %r (a-z, 0-9, _ and -, max 32, "
                "optionally @<driver>)"
                % name)
        try:
            mod.parse_table(raw)
        except ValueError as e:
            raise HTTPException(400, "table %r: %s" % (key, e))
        tables[key] = raw
    p = Path(_resolve_cfg_path())
    if not p.exists():
        raise HTTPException(404, f"config file not found: {_resolve_cfg_path()}")
    text = p.read_text(encoding="utf-8")
    backup = p.with_suffix(p.suffix + ".bak")
    _write_cfg_atomic(backup, text)
    _write_cfg_atomic(p, _rewrite_tipform_section(text, mode, tables))
    restart: dict | None = None
    if payload.restart_klipper:
        try:
            # FIRMWARE_restart, not the bare host RESTART: on the U1's
            # multi-MCU setup a host-only restart reconnects into an
            # "abnormal mcu connection" error; firmware_restart resets the
            # MCUs and is the proven path (the mode switch and updater
            # restart the same way).
            restart = await _mr_post("/printer/firmware_restart", {})
        except httpx.HTTPError as e:
            restart = {"error": str(e)}
    # Live apply, like the write-through [ace] parameters. Best-effort: an older ace_tipform
    # without the command answers "Unknown command" -> reloaded stays
    # False and the frontend shows the old restart hint instead.
    reloaded = False
    if not payload.restart_klipper:
        try:
            await _mr_post("/printer/gcode/script",
                           {"script": "ACE_TIPFORM_RELOAD"})
            reloaded = True
        except Exception as e:
            _trace.info("tipform live reload not available "
                        "(restart applies): %s", str(e)[:200])
    return {"mode": mode, "tables": tables, "path": str(p),
            "backup": str(backup), "restart": restart, "reloaded": reloaded}

def _cfg_sha1(text: str) -> str:
    """Revision token of the config file, used for the lost-update guard
    (ConfigUpdate.base_sha1). Content-based, not mtime: a boot hook or an
    SSH install may rewrite the file byte-identically, which is not a
    conflict."""
    import hashlib
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _write_cfg_atomic(path, text: str) -> None:
    """Write `text` to `path` atomically: a sibling .tmp then os.replace.

    os.replace needs write permission on the DIRECTORY, not on the target
    file, so this succeeds even when ace.cfg is root-owned - the normal
    state right after an SSH-as-root install (install_multiace.sh runs as
    root). An in-place p.write_text() opens the existing file for
    truncation and needs write permission on the FILE, so it raises
    PermissionError [Errno 13] -> HTTP 500 there (tipform apply / config
    save). The replace also flips ownership to the writer (lava),
    self-healing the file the same way the Klipper-side write-through
    (_cfg_write_ace_option) already does - which is why the error was
    transient (any Klipper setter in between fixed it)."""
    p = Path(path)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    _klipper_readable(tmp)
    os.replace(str(tmp), str(p))


def _klipper_readable(path) -> None:
    """Make a file this service wrote readable by Klipper before it replaces
    the real one. The service runs as root: with a strict umask (e.g. 0077,
    inherited from an SSH shell that restarted it) the new file came out
    root-owned 0600 and Klipper, running as the printer user, failed with
    "Unable to open config file". Readable by all, owned like its directory
    when running as root. Best-effort."""
    p = Path(path)
    try:
        os.chmod(str(p), 0o644)
    except OSError:
        pass
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None and geteuid() == 0:
        try:
            owner = p.parent.stat()
            os.chown(str(p), owner.st_uid, owner.st_gid)
        except OSError:
            pass

@app.get("/api/config")
async def get_config() -> dict:
    p = Path(_resolve_cfg_path())
    if not p.exists():
        raise HTTPException(404, f"config file not found: {_resolve_cfg_path()}")
    text = p.read_text(encoding="utf-8")
    main, per_ace = _extract_params(text)
    return {"path": str(p), "content": text, "params": main,
            "per_ace_params": per_ace, "sha1": _cfg_sha1(text)}

@app.put("/api/config")
async def update_config(payload: ConfigUpdate) -> dict:
    p = Path(_resolve_cfg_path())
    if not p.exists():
        raise HTTPException(404, f"config file not found: {_resolve_cfg_path()}")
    if payload.base_sha1:
        # Lost-update guard (see ConfigUpdate.base_sha1): the file changed
        # since the browser loaded it, so the payload is built on a stale
        # base. Refuse with the CURRENT content so the client can re-apply
        # its form values on top and retry - never silently overwrite.
        cur = p.read_text(encoding="utf-8")
        cur_sha1 = _cfg_sha1(cur)
        if cur_sha1 != payload.base_sha1:
            raise HTTPException(409, json.dumps({
                "error": "config changed on disk since it was loaded",
                "sha1": cur_sha1,
                "content": cur,
            }))
    backup = p.with_suffix(p.suffix + ".bak")
    _write_cfg_atomic(backup, p.read_text(encoding="utf-8"))
    _write_cfg_atomic(p, payload.content)
    new_sha1 = _cfg_sha1(payload.content)
    restart: dict | None = None
    if payload.restart_klipper:
        try:
            # FIRMWARE_restart, not the bare host RESTART: on the U1's
            # multi-MCU setup a host-only restart reconnects into an
            # "abnormal mcu connection" error; firmware_restart resets the
            # MCUs and is the proven path (the mode switch and updater
            # restart the same way).
            restart = await _mr_post("/printer/firmware_restart", {})
        except httpx.HTTPError as e:
            restart = {"error": str(e)}
    return {"path": str(p), "backup": str(backup), "restart": restart,
            "sha1": new_sha1}

_LANG_NAME_RE = re.compile(r"^[A-Za-z]{2}(-[A-Za-z]{2})?$")

def _load_catalog(lang: str) -> dict:
    if not _LANG_NAME_RE.match(lang):
        raise HTTPException(400, "invalid language code")
    p = Path(I18N_DIR) / f"{lang}.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}

def _merge_dicts(base: dict, overlay: dict) -> dict:
    """Recursive overlay-merge: keys in `overlay` override `base`,
    nested dicts are merged the same way."""
    out = dict(base)
    for k, v in overlay.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_dicts(out[k], v)
        else:
            out[k] = v
    return out

@app.get("/api/i18n/{lang}")
async def get_i18n(lang: str) -> dict:
    """
    Return the catalog for `lang`, merged on top of the en.json fallback
    so missing keys still resolve to English.
    """
    en = _load_catalog("en")
    if lang == "en":
        return en
    catalog = _load_catalog(lang)
    if not catalog:
        raise HTTPException(404, f"language not found: {lang}")
    return _merge_dicts(en, catalog)

@app.get("/api/i18n")
async def list_i18n() -> dict:
    """List available catalog languages."""
    d = Path(I18N_DIR)
    if not d.is_dir():
        return {"languages": []}
    langs = []
    for p in sorted(d.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            meta = data.get("_meta", {}) or {}
            langs.append({
                "code": p.stem,
                "name": meta.get("name", p.stem),
                "fallback": meta.get("fallback"),
            })
        except Exception:
            continue
    return {"languages": langs}

@app.get("/api/screen-available")
async def screen_available() -> dict:
    """
    Probe paxx fb-http (port 8092). Returns {available: true} if reachable,
    {available: false, error: ...} otherwise. Frontend uses this to show
    or hide the Display tab.
    """
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            r = await client.head(SCREEN_PROBE_URL)
            return {"available": r.status_code < 500}
    except httpx.HTTPError as e:
        return {"available": False, "error": str(e)}

_SNAP_NAME_RE = re.compile(r"^[A-Za-z0-9_\- ]{1,64}$")

def _snap_dir(mode: str | None) -> Path:
    # Head-mode snapshots live in a separate subfolder so they never mix with
    # the multi/normal snapshots (a head loadout - feeder colours + ACE-head
    # slots - is a different shape from a multi loadout).
    base = Path(SNAPSHOT_DIR)
    return base / "head" if (mode or "") == "head" else base

def _snap_path(name: str, mode: str | None = None) -> Path:
    if not _SNAP_NAME_RE.match(name):
        raise HTTPException(400, "name must match [A-Za-z0-9_- ]{1,64}")
    return _snap_dir(mode) / f"{name}.json"

def _capture_snapshot(now_status: dict, mode: str | None = None) -> dict:
    """Build a snapshot from the current parsed state - what's loaded and
    where. Used for both saving (after parse_state) and as preview data.

    Multi/normal: only ACE-loaded toolheads (known head_source ace/slot) are
    captured; a head with filament but no source can't be reproduced, so it is
    dropped (apply would otherwise emit a 'slot is empty' error).

    Head mode: ACE heads are captured the same way (ace/slot), AND feeder heads
    are captured by their filament IDENTITY (material/colour/brand/subtype from
    print_task_config) with kind='feeder' and ace/slot=None - apply restores the
    identity via SET_PRINT_FILAMENT_CONFIG (the user reloads the feeder by hand).
    """
    parsed = _parse_state(now_status)
    head_mode = (mode or "") == "head"
    toolheads = []
    for t in parsed["toolheads"]:
        ace = t.get("ace")
        slot = t.get("slot")
        if ace is not None and slot is not None:
            slot_obj = None
            if 0 <= ace < len(parsed["aces"]):
                slots = parsed["aces"][ace]["slots"]
                if 0 <= slot < len(slots):
                    slot_obj = slots[slot]
            if not t.get("filament_detected"):
                continue
            toolheads.append({
                "idx":      t["idx"],
                "kind":     "ace",
                "ace":      ace,
                "slot":     slot,
                "material": (slot_obj or {}).get("material", ""),
                "brand":    (slot_obj or {}).get("brand", ""),
                "color":    (slot_obj or {}).get("color"),
                "color_rgb": (slot_obj or {}).get("color_rgb"),
                "sku":      (slot_obj or {}).get("sku", ""),
            })
        elif head_mode and t.get("feeder"):
            # Feeder head: capture the user-set filament identity (no ACE slot).
            mat = (t.get("material") or "").strip()
            col = (t.get("color") or "")
            if not mat and not col:
                continue                 # no identity set -> nothing to restore
            toolheads.append({
                "idx":      t["idx"],
                "kind":     "feeder",
                "ace":      None,
                "slot":     None,
                "material": mat,
                "brand":    (t.get("brand") or "").strip(),
                "color":    col,
                "sku":      (t.get("subtype") or "").strip(),
            })
    return {"toolheads": toolheads}

@app.get("/api/snapshots")
async def list_snapshots(mode: str | None = None) -> dict:
    d = _snap_dir(mode)
    d.mkdir(parents=True, exist_ok=True)
    items = []
    for p in sorted(d.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            items.append({
                "name":        p.stem,
                "saved":       data.get("saved"),
                "description": data.get("description"),
                "toolheads":   data.get("toolheads", []),
            })
        except Exception as e:
            items.append({"name": p.stem, "error": str(e)})
    return {"snapshots": items}

@app.post("/api/snapshots")
async def save_snapshot(req: SnapshotSave) -> dict:
    p = _snap_path(req.name, req.mode)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        status = await _query_state_gated()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"moonraker: {e}")
    snap = _capture_snapshot(status, req.mode)
    snap["name"] = req.name
    snap["description"] = req.description
    snap["saved"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    p.write_text(json.dumps(snap, indent=2), encoding="utf-8")
    return {"ok": True, "path": str(p), "snapshot": snap}

@app.get("/api/snapshots/{name}")
async def get_snapshot(name: str, mode: str | None = None) -> dict:
    p = _snap_path(name, mode)
    if not p.exists():
        raise HTTPException(404, "snapshot not found")
    return json.loads(p.read_text(encoding="utf-8"))

@app.delete("/api/snapshots/{name}")
async def delete_snapshot(name: str, mode: str | None = None) -> dict:
    p = _snap_path(name, mode)
    if not p.exists():
        raise HTTPException(404, "snapshot not found")
    p.unlink()
    return {"ok": True}

@app.post("/api/snapshots/{name}/apply")
async def apply_snapshot(name: str, mode: str | None = None) -> dict:
    """
    Plan a snapshot apply. Computes the ordered command list to bring
    the printer from the current state to the snapshot, but does NOT
    execute. The caller (web frontend) enqueues each step into its
    command queue, so the user sees the full plan as queue chips and
    long-running commands don't time out our HTTP call.
    """
    p = _snap_path(name, mode)
    if not p.exists():
        raise HTTPException(404, "snapshot not found")
    snap = json.loads(p.read_text(encoding="utf-8"))
    try:
        status = await _query_state_gated()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"moonraker: {e}")
    cur = _parse_state(status)
    cur_th = {t["idx"]: t for t in cur["toolheads"]}
    desired = {t["idx"]: t for t in snap.get("toolheads", [])}
    cur_aces = cur.get("aces", []) or []

    def _slot_view(ace_i, slot_i):
        if ace_i is None or slot_i is None:
            return None
        if not (0 <= ace_i < len(cur_aces)):
            return None
        slots = cur_aces[ace_i].get("slots") or []
        if not (0 <= slot_i < len(slots)):
            return None
        return slots[slot_i]

    errors: list[dict] = []
    warnings: list[dict] = []

    for idx, dt in desired.items():
        if dt.get("kind") == "feeder" or dt.get("ace") is None:
            continue                   # feeder head: identity-only, checked below
        ace_i  = dt.get("ace")
        slot_i = dt.get("slot")
        sv = _slot_view(ace_i, slot_i)
        if sv is None or sv.get("raw") == 0 or (sv.get("state") or "").startswith("empty"):
            errors.append({
                "head": idx, "ace": ace_i, "slot": slot_i,
                "kind": "empty",
                "message": (f"T{idx}: MMU {ace_i} / Slot {slot_i} ist leer "
                            f"({(dt.get('material') or '?')} erwartet)"),
            })
            continue

        want_mat = (dt.get("material") or "").strip()
        have_mat = (sv.get("material") or "").strip()
        want_col = (dt.get("color") or "")
        have_col = (sv.get("color") or "")
        want_brand = (dt.get("brand") or "").strip()
        have_brand = (sv.get("brand") or "").strip()
        if want_mat and have_mat and want_mat != have_mat:
            warnings.append({
                "head": idx, "ace": ace_i, "slot": slot_i, "kind": "material",
                "want": want_mat, "have": have_mat,
                "message": (f"T{idx}: Snapshot will {want_mat}, "
                            f"MMU {ace_i} / Slot {slot_i} hat {have_mat or '?'}"),
            })
        elif want_col and have_col and want_col.lower() != have_col.lower():
            warnings.append({
                "head": idx, "ace": ace_i, "slot": slot_i, "kind": "color",
                "want": want_col, "have": have_col,
                "message": (f"T{idx}: Farbabweichung - Snapshot {want_col}, "
                            f"Slot {have_col}"),
            })
        elif want_brand and have_brand and want_brand != have_brand:
            warnings.append({
                "head": idx, "ace": ace_i, "slot": slot_i, "kind": "brand",
                "want": want_brand, "have": have_brand,
                "message": (f"T{idx}: Hersteller-Abweichung - Snapshot {want_brand}, "
                            f"Slot {have_brand}"),
            })

    actions: list[dict] = []

    for idx, ct in cur_th.items():
        if not ct.get("head_source_known"):
            continue
        d = desired.get(idx)
        if (d is None
            or d.get("ace") != ct.get("ace")
            or d.get("slot") != ct.get("slot")):
            actions.append({"name": "ACE_UNLOAD_HEAD", "args": {"HEAD": idx}})

    by_ace: dict[int, list[int]] = {}
    for idx, dt in desired.items():
        ace_idx = dt.get("ace")
        if ace_idx is None:
            continue
        ct = cur_th.get(idx, {})
        # A head that has no ACE now (flagged manual/feeder after the
        # snapshot was taken) cannot take an ACE slot: ACE_LOAD_HEAD would
        # load it from its side feeder instead.
        if ct.get("manual") or ct.get("feeder"):
            continue
        if (ct.get("head_source_known")
            and ct.get("ace") == ace_idx
            and ct.get("slot") == dt.get("slot")):
            continue
        by_ace.setdefault(ace_idx, []).append(idx)

    for ace_idx in sorted(by_ace):
        for head in sorted(by_ace[ace_idx]):
            actions.append({"name": "ACE_LOAD_HEAD", "args": {"HEAD": head, "ACE": ace_idx}})

    # Feeder heads (head mode): restore the saved filament identity straight to
    # the head's print_task_config (no ACE load - the user reloads by hand).
    for idx, dt in sorted(desired.items()):
        if dt.get("kind") != "feeder":
            continue
        mat = (dt.get("material") or "").strip()
        col = (dt.get("color") or "").strip()
        if not mat and not col:
            continue
        hexc = col.lstrip("#") or "ffffff"
        dq = lambda s: '"%s"' % str(s or "").replace('"', "")
        actions.append({"name": "SET_PRINT_FILAMENT_CONFIG", "args": {
            "CONFIG_EXTRUDER":     idx,
            "FILAMENT_TYPE":       dq(mat or "PLA"),
            "FILAMENT_COLOR_RGBA": hexc.upper() + "FF",
            "VENDOR":              dq((dt.get("brand") or "Generic")),
            "FILAMENT_SUBTYPE":    dq((dt.get("sku") or "")),
        }})

    override_proposals: list[dict] = []
    for idx, dt in desired.items():
        ace_i = dt.get("ace")
        slot_i = dt.get("slot")
        if ace_i is None or slot_i is None:
            continue
        material = (dt.get("material") or "").strip()
        color = (dt.get("color") or "").strip()
        if not material and not color:

            continue
        override_proposals.append({
            "ace":      ace_i,
            "slot":     slot_i,
            "material": material,
            "brand":    (dt.get("brand") or "").strip(),
            "subtype":  (dt.get("sku") or "").strip(),
            "color":    color,
        })

    return {
        "snapshot": name,
        "actions": actions,
        "errors":   errors,
        "warnings": warnings,
        "override_proposals": override_proposals,
    }

_slot_overrides: dict[str, dict] = {}
_last_head_source: dict[int, tuple[int, int] | None] = {}

_overrides_mtime: float = 0.0

def _override_key(ace: int, slot: int) -> str:
    return f"{int(ace)}_{int(slot)}"

def _reload_overrides_if_changed() -> None:
    """Cheap mtime check; reloads only when the file has been touched
    since we last read it (e.g. by ace.py picking up a display edit)."""
    global _overrides_mtime
    p = Path(OVERRIDE_FILE)
    if not p.exists():
        if _slot_overrides:
            _slot_overrides.clear()
        _overrides_mtime = 0.0
        return
    try:
        m = p.stat().st_mtime
    except OSError:
        return
    if m == _overrides_mtime:
        return
    _load_overrides_from_disk()
    _overrides_mtime = m

def _load_overrides_from_disk() -> None:
    global _overrides_mtime
    p = Path(OVERRIDE_FILE)
    if not p.exists():
        return
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            _slot_overrides.clear()
            _slot_overrides.update(data)
        try:
            _overrides_mtime = p.stat().st_mtime
        except OSError:
            pass
    except Exception:
        pass

def _save_overrides_to_disk() -> None:
    """Atomic write: render to a sibling .tmp file then os.replace,
    so concurrent readers (= ace.py reverse-sync, mtime poller) never
    see a half-written file."""
    global _overrides_mtime
    p = Path(OVERRIDE_FILE)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(_slot_overrides, indent=2), encoding="utf-8")
        _klipper_readable(tmp)
        os.replace(str(tmp), str(p))
        try:
            _overrides_mtime = p.stat().st_mtime
        except OSError:
            pass
    except Exception:
        pass

def _drop_override_if_present(ace: int, slot: int) -> bool:
    """Remove any manual slot override for (ace, slot). Returns True
    when an entry was popped so the caller can batch the file write
    across multiple drops in the same poll. Used both on
    toolhead-unload bookkeeping and on physical eject from the ACE
    slot (gate_status == 0)."""
    key = _override_key(ace, slot)
    if key in _slot_overrides:
        old = _slot_overrides.pop(key, None)
        _trace.info("override DROP gate==0 MMU %d / slot %d (was %s)", ace, slot, old)
        return True
    return False

EJECT_DEBOUNCE_S = 0.5
_eject_pending_since: dict[tuple[int, int], float] = {}
# Last RFID read state per slot, and the slots seen empty since their label
# was set: only a read that becomes successful (2) on such a slot drops the
# kept hand-set label (see the remember-last-filament note in _parse_state).
_last_rfid_status: dict[tuple[int, int], int] = {}
_kept_slot_emptied: set[tuple[int, int]] = set()

def _override_for(ace: int, slot: int) -> dict | None:
    """Return the override dict for this (ace, slot) if any meaningful
    fields are set, else None."""
    o = _slot_overrides.get(_override_key(ace, slot))
    if not o:
        return None
    mat = (o.get("material") or "").strip()
    col = (o.get("color") or "").strip()
    if not mat and not col:
        return None
    return o

def _track_unload_clears(head_source: dict) -> None:
    """Compare current head_source against last seen state. When a
    toolhead transitions from "loaded from (a,s)" to None, clear that
    (a,s)'s override."""
    changed = False
    for t in range(4):
        cur = head_source.get(str(t)) or head_source.get(t)
        d, sl = _resolve_head_source(cur)
        prev = _last_head_source.get(t)
        if prev is not None and (d, sl) != prev and d is None and sl is None:

            key = _override_key(prev[0], prev[1])
            if key in _slot_overrides:
                old = _slot_overrides.pop(key, None)
                _trace.info("override DROP unload T%d (was loaded from MMU %d / slot %d): %s",
                            t, prev[0], prev[1], old)
                changed = True
        _last_head_source[t] = (d, sl) if (d is not None and sl is not None) else None
    if changed:
        _save_overrides_to_disk()

@app.get("/api/slot-override")
async def list_slot_overrides() -> dict:
    return {"overrides": _slot_overrides}

@app.post("/api/slot-override")
async def set_slot_override(req: SlotOverride) -> dict:
    key = _override_key(req.ace, req.slot)
    new = {
        "ace":      req.ace,
        "slot":     req.slot,
        "material": req.material or "",
        "brand":    req.brand or "",
        "subtype":  req.subtype or "",
        "color":    req.color or "",
    }
    old = _slot_overrides.get(key)
    _slot_overrides[key] = new
    _kept_slot_emptied.discard((req.ace, req.slot))     # a fresh label
    _trace.info("override SET via picker POST MMU %d / slot %d: %s -> %s",
                req.ace, req.slot, old, new)
    _save_overrides_to_disk()
    return {"ok": True, "key": key, "override": _slot_overrides[key]}

@app.delete("/api/slot-override/{ace}/{slot}")
async def delete_slot_override(ace: int, slot: int) -> dict:
    key = _override_key(ace, slot)
    if key in _slot_overrides:
        old = _slot_overrides.pop(key, None)
        _trace.info("override DROP via picker DELETE MMU %d / slot %d (was %s)",
                    ace, slot, old)
        _save_overrides_to_disk()
    return {"ok": True}

_load_overrides_from_disk()

_notifications: deque = deque(maxlen=50)
_next_notification_id = int(time.time() * 1000)
_notifications_lock = asyncio.Lock()

_NOTIF_ONLY_MULTIACE = os.environ.get(
    "MULTIACE_NOTIF_ONLY_MULTIACE", "1") in ("1", "true", "yes")

def _is_error_gcode_response(text: str) -> bool:
    """Filter for gcode_response strings that should surface as a
    notification. The ace.py module pumps a lot of plain status
    messages through respond_raw (= log_always); only log_error
    prepends '!!' so we can tell them apart by the prefix.

    Default mode (MULTIACE_NOTIF_ONLY_MULTIACE=1): require BOTH a
    '[multiACE]' tag AND an error marker (!!, Error:, aborting).
    Off (=0): catch any error-shaped Klipper response."""
    if not isinstance(text, str):
        return False
    s = text.strip()
    if not s:
        return False
    body = s[3:].strip() if s.startswith("// ") else s
    # '[warn]' marker = ace.log_warn: intermediate/recoverable events
    # (reconnect attempts, retry-ladder hiccups). Captured as a WARN-level
    # notification (amber), never red - only final failures use '!!'.
    if body.startswith("[warn]") and "[multiACE]" in s:
        return True
    # '[info]' marker = ace.log_notice: progress/success of a user-started
    # operation (tag write). Info-level (green) notification.
    if ((body.startswith("[info]") or body.startswith("[done]"))
            and "[multiACE]" in s):
        return True
    is_error = (
        body.startswith("!!")
        or "Error:" in body
        or body.lower().startswith("aborting")
    )
    if _NOTIF_ONLY_MULTIACE:
        return is_error and "[multiACE]" in s
    if is_error:
        return True
    if body.lower().startswith("unknown command"):
        return True
    return False

def _record_notification(text: str) -> dict | None:
    global _next_notification_id
    if not _is_error_gcode_response(text):
        return None
    _next_notification_id += 1
    msg = text.strip()

    for prefix in ("// !! ", "// Error:", "// ", "!! ", "!!", "Error:"):
        if msg.startswith(prefix):
            msg = msg[len(prefix):].strip()
            break

    # ace.log_warn marker -> warn-level (amber) notification; strip it
    # from the displayed text.
    level = "error"
    done = False
    if msg.startswith("[warn]"):
        level = "warn"
        msg = msg[len("[warn]"):].strip()
    elif msg.startswith("[info]") or msg.startswith("[done]"):
        level = "info"
        done = msg.startswith("[done]")
        msg = msg[len("[info]"):].strip()

    if msg.startswith("[multiACE] "):
        msg = msg[len("[multiACE] "):].strip()
    elif msg.startswith("[multiACE]"):
        msg = msg[len("[multiACE]"):].strip()
    note = {
        "id":    _next_notification_id,
        "ts":    time.time(),
        "msg":   msg,
        "raw":   text.strip(),
        "level": level,
    }
    if level == "info":
        # Progress of ONE running op: only the latest line stays (the
        # frontend mirrors this via replaces_info); a [done] line also
        # dismisses itself after ttl seconds.
        keep = [n for n in _notifications if n.get("level") != "info"]
        _notifications.clear()
        _notifications.extend(keep)
        note["replaces_info"] = True
        if done:
            note["ttl"] = 8
    _notifications.append(note)
    _trace.info("notification %d captured: %s", note["id"], note["msg"])
    _push_notification(note)
    return note

# ---------------------------------------------------------------------------
# Push notifications. The notifications above are captured here, in the
# backend's Moonraker websocket loop, whether or not a browser is open. An
# optional push URL forwards the errors (and, if chosen, the warnings) to a
# phone: ntfy-style, one POST per message with the text as the body and the
# title/priority/tags as headers. ntfy takes that as it is; any other
# webhook receives the text body. Nothing is sent while the URL is empty.
# Same directory and atomic-write pattern as OVERRIDE_FILE.
# ---------------------------------------------------------------------------
NOTIFY_FILE = os.environ.get(
    "MULTIACE_NOTIFY_FILE",
    os.path.join(_CFG_EXT_DIR, "multiace", "push_notify.json"),
)
_NOTIFY_LEVELS = ("error", "warn")      # error = errors only; warn = both
_NOTIFY_URL_MAX = 500
_NOTIFY_DEDUPE_S = 300.0                # the same text again within this
_NOTIFY_BURST = (10, 60.0)              # at most 10 pushes per 60 s
_notify_cfg: dict = {"url": "", "level": "error"}
_notify_recent: dict = {}
_notify_sent: deque = deque()

def _notify_check_url(url: str) -> str:
    """Normalised push URL or "" (off). http(s) only, no whitespace; anything
    else is a 422."""
    url = (url or "").strip()
    if not url:
        return ""
    if len(url) > _NOTIFY_URL_MAX or re.search(r"\s", url):
        raise HTTPException(status_code=422, detail="invalid push URL")
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https") or not u.netloc or not u.hostname:
        raise HTTPException(status_code=422,
                            detail="the push URL must start with http:// or https://")
    return url

def _notify_load() -> None:
    try:
        d = json.loads(Path(NOTIFY_FILE).read_text(encoding="utf-8"))
        url = _notify_check_url(str(d.get("url") or ""))
        level = d.get("level") if d.get("level") in _NOTIFY_LEVELS else "error"
        _notify_cfg.update({"url": url, "level": level})
    except Exception:
        _notify_cfg.update({"url": "", "level": "error"})

def _notify_save() -> None:
    p = Path(NOTIFY_FILE)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(_notify_cfg, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(p))

_notify_load()

async def _notify_post(url: str, msg: str, level: str) -> tuple[bool, str]:
    """One push. Never raises; (ok, short detail for the Test button)."""
    heads = {
        "Title": "multiACE warning" if level == "warn" else "multiACE error",
        "Priority": "default" if level == "warn" else "high",
        "Tags": "warning" if level == "warn" else "rotating_light",
    }
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as c:
            r = await c.post(url, content=msg.encode("utf-8"), headers=heads)
        if r.status_code >= 400:
            return False, "HTTP %d" % r.status_code
        return True, "HTTP %d" % r.status_code
    except httpx.TimeoutException:
        return False, "timeout"
    except Exception as e:
        _trace.info("push notification failed: %s", type(e).__name__)
        return False, "connection failed"

def _notify_wanted(note: dict, now: float) -> bool:
    """Level filter, repeat filter and burst cap for one captured note."""
    if not _notify_cfg["url"]:
        return False
    lvl = note.get("level")
    if lvl == "error":
        pass
    elif lvl == "warn" and _notify_cfg["level"] == "warn":
        pass
    else:
        return False
    msg = str(note.get("msg") or "")
    for k in [k for k, t in _notify_recent.items() if now - t > _NOTIFY_DEDUPE_S]:
        del _notify_recent[k]
    if msg in _notify_recent:
        return False
    while _notify_sent and now - _notify_sent[0] > _NOTIFY_BURST[1]:
        _notify_sent.popleft()
    if len(_notify_sent) >= _NOTIFY_BURST[0]:
        return False
    _notify_recent[msg] = now
    _notify_sent.append(now)
    return True

_notify_tasks: set = set()

async def _notify_deliver(url: str, msg: str, level: str) -> None:
    """One push for a note _notify_wanted accepted. A failed send gives the
    repeat reservation back, so the same error is retried the next time it
    comes in instead of being suppressed for five minutes. (The burst cap
    keeps counting the attempt, so a dead receiver stays bounded.)"""
    ok, _detail = await _notify_post(url, msg, level)
    if not ok:
        _notify_recent.pop(msg, None)

def _push_notification(note: dict) -> None:
    """Forward a captured notification when a push URL is set. Fire and
    forget on the running loop: a slow or dead receiver never holds up the
    websocket loop."""
    if not _notify_cfg["url"]:
        return
    if not _notify_wanted(note, time.time()):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # no loop to send on: undo the repeat reservation _notify_wanted made
        _notify_recent.pop(str(note.get("msg") or ""), None)
        return
    t = loop.create_task(_notify_deliver(
        _notify_cfg["url"], str(note.get("msg") or ""),
        str(note.get("level") or "error")))
    _notify_tasks.add(t)                  # asyncio keeps tasks only weakly
    t.add_done_callback(_notify_tasks.discard)

class _NotifySave(BaseModel):
    url: str = ""
    level: str = "error"

@app.get("/api/notify-settings")
async def get_notify_settings() -> dict:
    return dict(_notify_cfg)

@app.put("/api/notify-settings")
async def put_notify_settings(req: _NotifySave) -> dict:
    url = _notify_check_url(req.url)
    if req.level not in _NOTIFY_LEVELS:
        raise HTTPException(status_code=422, detail="level must be error or warn")
    _notify_cfg.update({"url": url, "level": req.level})
    _notify_save()
    return {"ok": True, **_notify_cfg}

@app.post("/api/notify-settings/test")
async def test_notify_settings() -> dict:
    """Send one test push to the SAVED url and report what the receiver
    answered (the Config tab's Test button)."""
    if not _notify_cfg["url"]:
        raise HTTPException(status_code=409, detail="no push URL is set")
    ok, detail = await _notify_post(
        _notify_cfg["url"], "Test push from the multiACE web UI", "error")
    return {"ok": ok, "detail": detail}

_print_state_last = ""

async def _on_status_update(params: list) -> None:
    """print_stats transitions -> the optional Spoolman auto-sync when a
    print ENDS, on 'complete' AND on 'cancelled'/'error'. The old complete-only
    choice reasoned "nothing is lost, only delayed" - that held while
    entries lived forever, and died with delete-on-unbind: a spool taken
    out after a CANCELLED print would take its unsynced consumption with
    it. The consumption of an aborted print is just as real; the push is
    a background POST to Spoolman and touches neither printer nor user
    intervention."""
    global _print_state_last
    if not params or not isinstance(params[0], dict):
        return
    st = ((params[0].get("print_stats") or {}).get("state") or "").strip()
    if not st or st == _print_state_last:
        return
    prev, _print_state_last = _print_state_last, st
    if st == "printing" and prev != "paused":
        # A print starts (resuming from a pause is the same print): the Z
        # babystep allowance starts over.
        _babystep_state["total"] = 0.0
    if st == "paused" and prev == "printing":
        # A spool is only ever swapped with the print paused, and pausing is
        # also when Klipper releases the binding of a slot whose gate ran
        # empty (ace.py gate transition, printing-gated).
        # A released Spoolman row with unsynced debt survives until the next
        # successful push, so without this it lingers up to a full periodic
        # interval - i.e. the user is at the machine before the table is
        # tidy. Push-only, no pull: this is a hands-on moment. Guarded like
        # the print-end sync below - this runs inside the websocket status
        # handler and must never take the listener down with it.
        try:
            await _spoolman_push_now("pause")
        except Exception as e:
            _trace.warning("spoolman pause sync failed: %s", e)
        return
    if st not in ("complete", "cancelled", "error") \
            or prev not in ("printing", "paused"):
        return
    try:
        state = _parse_state(await _query_state_gated())
    except Exception as e:
        _trace.warning("spoolman auto-sync: state query failed: %s", e)
        return
    if not (state.get("spoolman_auto") and (state.get("spoolman_url") or "")):
        return
    if state.get("spool_mode") == "local":
        return
    _trace.info("spoolman auto-sync after print end (%s)", st)
    try:
        res = await _spoolman_sync()
        _trace.info("spoolman auto-sync done: %s", res)
    except HTTPException as e:
        _trace.warning("spoolman auto-sync skipped: %s", e.detail)
    except Exception as e:
        _trace.warning("spoolman auto-sync failed: %s", e)

# 3 min: both directions are change-gated -
# the push skips spools whose delta is sub-millimetre, the spoollink pull
# skips the import when nothing moved (see _spoolman_refresh_known) - so
# a quiet tick costs one state query plus backend HTTP, nothing
# printer-side. eMMC writes stay in the minutes class.
_SPOOLMAN_PRINT_SYNC_S = 180.0


async def _spoolman_push_now(why: str, sl_pull: bool = True) -> None:
    """One push-only sync: consumption out, nothing pulled back in. Shared by
    the periodic timer, the pause transition and the idle triggers. Quiet by
    design - no URL, the auto switch off, or another sync already running is
    a no-op, never an error, because every caller fires unattended.

    `sl_pull=False` disables the spoollink-mode PULL branch below: that
    branch costs one GET per linked spool plus a merge import, which is
    right for a timed tick but not for a click-driven trigger (tab
    switch). Those callers pass False; the periodic tick keeps it."""
    if _spoolman_lock.locked():
        # A manual or print-end sync is running - that one covers this debt.
        return
    state = _parse_state(await _query_state_gated())
    base = (state.get("spoolman_url") or "").strip().rstrip("/")
    if not (state.get("spoolman_auto") and base):
        return
    if state.get("spool_mode") == "local":
        return
    if state.get("spool_mode") == "spoollink":
        if not sl_pull:
            return
        # SpoolLink counts, our used_mm is frozen - there is nothing to
        # push. What this moment needs is the OTHER direction: SpoolLink's
        # bookings land in Spoolman, and the local rows (= the webui's
        # weight display) only ever move on a PULL. Same cadence, same auto switch, pull instead
        # of push. Cost per firing: one GET per linked spool + ONE merge
        # import that queues behind whatever the printer runs (180s
        # timeout covers a swap).
        async with _spoolman_lock:
            pulled, perr = await _spoolman_refresh_known(
                base, state.get("spools") or {})
        if pulled or perr:
            _spoolman_last.update({
                "ts": time.time(), "ok": not perr,
                "msg": str(perr or "")[:300],
                "pulled": pulled, "pushed": 0})
            _trace.info("spoolman %s refresh (spoollink): pulled=%d%s",
                        why, pulled, (" " + perr) if perr else "")
        return
    async with _spoolman_lock:
        pushed, errs = await _spoolman_push(base, state.get("spools") or {})
    if pushed or errs:
        _spoolman_last.update({
            "ts": time.time(), "ok": not errs,
            "msg": "; ".join(errs)[:300],
            "pulled": 0, "pushed": pushed})
        _trace.info("spoolman %s sync: pushed=%d%s", why, pushed,
                    (" errs=" + "; ".join(errs)[:200]) if errs else "")


# Idle push triggers (e.g. the Spoolman host was off overnight):
# a failed print-end sync leaves the debt on disk (used_mm vs
# spoolman_synced_mm, atomically persisted; the unbound row is kept), but
# nothing retries it - the periodic tick runs ONLY while printing/paused
# and there was no boot push at all, so an idle printer sat on the debt
# until the next print. Two idle moments now pay it: the web service
# starting (printer rebooted, NAS reachable) and opening the spools tab
# (the user is looking at exactly these numbers). Deliberately NOT during
# a print - the 3 min tick owns that window. Idle means no booking runs, so the debt is
# static: the first trigger pays it, every later one finds delta <= 0.5mm
# and costs one state query, no HTTP and no gcode.
_SPOOLMAN_IDLE_PUSH_COOLDOWN_S = 60.0
_spoolman_idle_push_last = 0.0


async def _spoolman_push_if_idle(why: str) -> dict:
    """Push-only, idle-only, rate-limited. Never pulls (see sl_pull)."""
    global _spoolman_idle_push_last
    if _print_state_last in ("printing", "paused"):
        return {"ok": True, "pushed": False, "skipped": "printing"}
    now = time.monotonic()
    if now - _spoolman_idle_push_last < _SPOOLMAN_IDLE_PUSH_COOLDOWN_S:
        return {"ok": True, "pushed": False, "skipped": "cooldown"}
    _spoolman_idle_push_last = now
    try:
        await _spoolman_push_now(why, sl_pull=False)
    except Exception as e:
        # Unattended trigger: a push failure is the normal offline case
        # (that is what the debt survives for), never an error to the UI.
        _trace.info("spoolman %s push failed: %s", why, e)
        return {"ok": False, "pushed": False, "error": str(e)[:200]}
    return {"ok": True, "pushed": True}


@app.post("/api/spoolman/push")
async def spoolman_push() -> dict:
    """Push-only sync for the spools tab. Quiet no-op while a print runs,
    inside the cooldown, in local/spoollink mode or without a URL."""
    return await _spoolman_push_if_idle("tab")


async def _spoolman_startup_push() -> None:
    """One idle push shortly after the web service came up."""
    try:
        await asyncio.sleep(20.0)
        await _spoolman_push_if_idle("startup")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        _trace.info("spoolman startup push failed: %s", e)


async def _spoolman_periodic_push() -> None:
    """Spoolman sync every _SPOOLMAN_PRINT_SYNC_S (3 min) WHILE a print
    runs, with as little printer load as possible.
    Direction follows the world: spoolman mode pushes our deltas,
    spoollink mode PULLS the linked spools instead so the webui's
    weights track SpoolLink's bookings (see _spoolman_push_now). Bounds two lags at once: Spoolman's remaining-weight
    display on multi-day prints, and the deferred-drop wait of a
    mid-print runout (ace.py keeps the unbound row until the next
    successful push - this IS that push, at most one interval late).
    Printer cost per firing: one gated state query plus one quiet
    SYNCED_MM write per spool that actually moved; the HTTP runs
    entirely here. Push-only on purpose - the pull half does per-spool
    GETs plus a merge import and belongs to idle moments. Gates on the
    same auto switch as the print-end sync; the interval is a constant,
    nobody should have to tune it. Swap-triggered and heartbeat-coupled
    were considered and rejected: the swap is the densest response-pipe
    moment there is, and the heartbeat is Klipper-side, which never
    does HTTP."""
    last = 0.0
    while True:
        try:
            await asyncio.sleep(60.0)
            if _print_state_last not in ("printing", "paused"):
                continue
            now = time.monotonic()
            if now - last < _SPOOLMAN_PRINT_SYNC_S:
                continue
            await _spoolman_push_now("print")
            last = now
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _trace.info("spoolman print sync failed: %s", e)

async def _moonraker_log_listener() -> None:
    """Background task that follows Moonraker's gcode_response stream
    via websocket and records error-level lines as notifications.
    Reconnects with backoff on any failure."""
    global _print_state_last
    url = MOONRAKER_URL.replace("http://", "ws://").replace("https://", "wss://").rstrip("/") + "/websocket"
    backoff = 1.0
    debug_recv = os.environ.get("MULTIACE_WS_DEBUG", "0") in ("1", "true", "yes")
    while True:
        try:
            _trace.info("moonraker WS connecting to %s ...", url)

            async with websockets.connect(url, ping_interval=None, close_timeout=5) as ws:
                _trace.info("moonraker WS connected")

                try:
                    await ws.send(json.dumps({
                        "jsonrpc": "2.0",
                        "method": "server.connection.identify",
                        "params": {
                            "client_name": "multiace_web",
                            "version": VERSION,
                            "type": "agent",
                            "url": "https://github.com/decay71/multiACE",
                        },
                        "id": 1,
                    }))
                    _trace.info("moonraker WS identify sent")
                    # Print state, for the after-print Spoolman sync. A
                    # subscription costs one message per transition; polling
                    # would add periodic queries to a printer we deliberately
                    # keep idle (the 0003 code-page pressure lesson).
                    await ws.send(json.dumps({
                        "jsonrpc": "2.0",
                        "method": "printer.objects.subscribe",
                        "params": {"objects": {"print_stats": ["state"]}},
                        "id": 2,
                    }))
                except Exception as ie:
                    _trace.warning("moonraker WS identify failed: %s", ie)
                backoff = 1.0
                msg_count = 0
                async for raw in ws:
                    msg_count += 1

                    if debug_recv:
                        _trace.warning("moonraker WS recv #%d: %s", msg_count, str(raw)[:240])
                    # During a homing/probe window, drop the message without
                    # parsing - skip JSON decode, regex, and any handler work
                    # to keep the backend off the CPU and out of klippy's
                    # code-page pressure (0003). The frame is still consumed
                    # by `async for`, so the WS doesn't backpressure Moonraker.
                    # Errors raised in this brief window are accepted as lost;
                    # they would have surfaced on the next event anyway.
                    if _homing_active():
                        continue
                    try:
                        msg = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if (msg.get("id") == 2
                            and isinstance(msg.get("result"), dict)):
                        # The subscribe RESPONSE carries the CURRENT
                        # values - seed the print state so a backend
                        # (re)started MID-print knows a print is running
                        # without waiting for the next transition (the
                        # periodic Spoolman push gates on this). Seed
                        # only, no transition handling: an end-of-print
                        # sync must come from a real transition.
                        _st = (((msg["result"].get("status") or {})
                                .get("print_stats") or {})
                               .get("state") or "")
                        if _st:
                            _print_state_last = _st
                        continue
                    method = msg.get("method")
                    if method == "notify_status_update":
                        await _on_status_update(msg.get("params") or [])
                        continue
                    if method != "notify_gcode_response":
                        continue
                    params = msg.get("params") or []
                    if not params:
                        continue
                    text = params[0]
                    _record_console_line(text)
                    if (isinstance(text, str)
                            and _SPOOL_UNMATCHED_RE.search(text)):
                        # Klipper just read a tag with no table entry -
                        # adopt it NOW instead of on the next poll tick.
                        _sweep_kick()
                    if (isinstance(text, str)
                            and _SPOOL_LEARNED_RE.search(text)):
                        # A hand assignment just learned a card UID -
                        # write it into Spoolman's card_uids now.
                        _card_kick()
                    rec = _record_notification(text)
                    if rec is not None:
                        _trace.warning("Klipper error captured: %s", rec["msg"])
                _trace.info("moonraker WS loop ended after %d messages", msg_count)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _trace.warning("moonraker WS error: %s; reconnect in %.1fs", e, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2.0, 30.0)
        else:
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2.0, 30.0)

_SPOOLMAN_TAG_SWEEP_S = 60.0

async def _spoolman_tag_sweep_loop() -> None:
    """Adopt-by-tag, unattended: in Spoolman mode a spool whose tag carries a
    Spoolman id should just appear - on boot, and when one is inserted while
    the printer runs. Klipper cannot do this itself (no HTTP), and it must
    not invent entries either, so the tag sweep lives here and only ever
    creates what Spoolman actually answers for.

    Why a poll and not an event: the backend has no channel from the
    Klipper-side tag read; it reads the same state everyone else does. The
    sweep is cheap - it costs one gated state query, and it reaches the
    Spoolman instance only for a slot that is occupied, unbound, carries a
    numeric/SM tag AND was not tried with that same tag before."""
    await asyncio.sleep(15.0)   # let Klipper connect and read its tags first
    while True:
        try:
            await asyncio.sleep(_SPOOLMAN_TAG_SWEEP_S)
            if _spoolman_lock.locked():
                continue
            res = await _spoolman_sweep_tags()
            if res.get("adopted"):
                _trace.info("spoolman tag sweep: %d spool(s) adopted",
                            res["adopted"])
            for e in res.get("errors") or []:
                _trace.warning("spoolman tag sweep: %s", e)
        except Exception as e:
            _trace.warning("spoolman tag sweep failed: %s", e)

@app.on_event("startup")
async def _start_log_listener() -> None:
    # Who runs this process decides what an update can restart (S98 starts
    # it as root; a lava-owned instance cannot restart the init scripts).
    # os.getuid does not exist on Windows, where mock mode runs for UI work.
    _uid = os.getuid() if hasattr(os, "getuid") else -1
    try:
        import pwd
        _user = pwd.getpwuid(_uid).pw_name
    except Exception:
        _user = "?"
    _trace.info("multiace web starting: pid=%d uid=%d user=%s cwd=%s",
                os.getpid(), _uid, _user, os.getcwd())
    asyncio.create_task(_moonraker_log_listener())
    asyncio.create_task(_spoolman_periodic_push())
    asyncio.create_task(_spoolman_startup_push())
    asyncio.create_task(_spoolman_tag_sweep_loop())

@app.post("/api/debug/simulate")
async def debug_simulate(payload: dict) -> dict:
    """Inject a fake event so notification UI can be built and reviewed
    without a printer. Only reachable in mock mode."""
    if not MOCK_MODE:
        raise HTTPException(403, "simulation is only available in mock mode")
    event = str((payload or {}).get("event") or "").strip().lower()
    if event == "gcode_error":
        _record_notification("!! [multiACE] " + str(
            payload.get("msg") or "Simulated error"))
    elif event == "clear":
        async with _notifications_lock:
            _notifications.clear()
    else:
        raise HTTPException(400, f"unknown event: {event}")
    return {"ok": True, "event": event}

@app.get("/api/debug/sample-gcode")
async def debug_sample_gcode() -> FileResponse:
    """Stream tests/fixtures/sample_4color.gcode so work on anything that
    takes a g-code file starts from one click instead of finding a file.
    Gated on MOCK_MODE like /api/debug/simulate: a debug endpoint must not
    leak into production."""
    if not MOCK_MODE:
        raise HTTPException(403, "the sample file is only available in mock mode")
    p = Path(MOCK_DATA_DIR) / "sample_4color.gcode"
    if not p.is_file():
        raise HTTPException(404, f"sample fixture not found: {p}")
    return FileResponse(p, media_type="text/plain",
                        filename="sample_4color.gcode")

@app.get("/api/notifications")
async def list_notifications() -> dict:
    return {"notifications": list(_notifications)}

@app.post("/api/notifications/test")
async def test_notification(payload: dict | None = None) -> dict:
    """Inject a fake Klipper-error notification - useful for verifying
    the WS bridge from the printer command line:
        curl -X POST http://127.0.0.1:7126/api/notifications/test
    """
    msg = (payload or {}).get("msg") if payload else None
    text = "!! [multiACE] " + (msg or "Test notification from /api/notifications/test")
    rec = _record_notification(text)
    return {"ok": rec is not None, "notification": rec}

@app.delete("/api/notifications/{nid}")
async def dismiss_notification(nid: int) -> dict:
    async with _notifications_lock:
        before = len(_notifications)
        keep = [n for n in _notifications if n["id"] != nid]
        _notifications.clear()
        _notifications.extend(keep)
    return {"ok": True, "dismissed": before - len(_notifications)}

@app.delete("/api/notifications")
async def clear_notifications() -> dict:
    async with _notifications_lock:
        n = len(_notifications)
        _notifications.clear()
    return {"ok": True, "cleared": n}

def _parse_port_range(spec: str) -> list[int]:
    out: list[int] = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            a, b = chunk.split("-", 1)
            try:
                lo, hi = int(a), int(b)
            except ValueError:
                continue
            if lo <= hi:
                out.extend(range(lo, hi + 1))
        else:
            try:
                out.append(int(chunk))
            except ValueError:
                continue
    return out

_PLUGIN_PORTS = _parse_port_range(PLUGIN_PORT_RANGE)
_plugin_cache: dict = {"ts": 0.0, "items": []}
_plugin_lock = asyncio.Lock()

async def _probe_plugin(client: httpx.AsyncClient, port: int) -> dict | None:
    base = f"http://127.0.0.1:{port}"
    try:
        r = await client.get(f"{base}/integration-manifest", timeout=0.4)
        if r.status_code != 200:
            return None
        m = r.json()
    except Exception:
        return None
    name = str(m.get("name") or "").strip()
    if not name or not re.match(r"^[A-Za-z0-9_.-]+$", name):
        return None
    return {
        "name":     name,
        "label":    str(m.get("label") or name),
        "version":  str(m.get("version") or ""),
        "tabs":     list(m.get("tabs") or []),
        "ui_url":   str(m.get("ui_url") or "/"),
        "port":     port,
        "base_url": f"/plugin/{name}",
    }

async def _discover_plugins(force: bool = False) -> list[dict]:
    now = time.time()
    if not force and (now - _plugin_cache["ts"]) < PLUGIN_DISCOVERY_TTL:
        return _plugin_cache["items"]
    async with _plugin_lock:
        if not force and (time.time() - _plugin_cache["ts"]) < PLUGIN_DISCOVERY_TTL:
            return _plugin_cache["items"]
        items: list[dict] = []
        async with httpx.AsyncClient() as client:
            results = await asyncio.gather(
                *(_probe_plugin(client, p) for p in _PLUGIN_PORTS),
                return_exceptions=True,
            )
        seen: set[str] = set()
        for res in results:
            if isinstance(res, dict) and res["name"] not in seen:
                seen.add(res["name"])
                items.append(res)
        _plugin_cache["ts"] = time.time()
        _plugin_cache["items"] = items
        return items

@app.get("/api/integrations")
async def list_integrations(refresh: bool = False) -> dict:
    items = await _discover_plugins(force=refresh)
    return {"plugins": items, "ports": _PLUGIN_PORTS}

_HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
}

async def _plugin_proxy_target(name: str) -> str:
    for p in await _discover_plugins():
        if p["name"] == name:
            return f"http://127.0.0.1:{p['port']}"
    raise HTTPException(status_code=404, detail=f"plugin '{name}' not registered")

@app.api_route(
    "/plugin/{name}/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
async def plugin_proxy(name: str, path: str, request: Request) -> Response:
    target_base = await _plugin_proxy_target(name)
    url = f"{target_base}/{path}"
    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in _HOP_BY_HOP}
    body = await request.body()
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            r = await client.request(
                request.method, url,
                params=request.query_params,
                headers=headers,
                content=body,
            )
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"plugin proxy: {e}")
    out_headers = {k: v for k, v in r.headers.items()
                   if k.lower() not in _HOP_BY_HOP}
    return Response(content=r.content, status_code=r.status_code,
                    headers=out_headers, media_type=r.headers.get("content-type"))

class _PluginGcode(BaseModel):
    script: str

@app.get("/api/plugin-api/state")
async def plugin_api_state() -> dict:
    """Aggregated host state - same shape as /api/state."""
    return await get_state()

@app.get("/api/plugin-api/aces")
async def plugin_api_aces() -> dict:
    """ACE list - same shape as /api/aces."""
    return await list_aces()

@app.post("/api/plugin-api/gcode")
async def plugin_api_gcode(req: _PluginGcode) -> dict:
    """Run a gcode script on the printer. Pass-through to Moonraker
    /printer/gcode/script - Moonraker enforces the print-state rules
    (busy / paused / printing) on its end."""
    script = (req.script or "").strip()
    if not script:
        raise HTTPException(status_code=400, detail="empty script")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                f"{MOONRAKER_URL}/printer/gcode/script",
                json={"script": script},
            )
            r.raise_for_status()
            return {"ok": True, "moonraker": r.json()}
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code,
                            detail=f"moonraker: {e.response.text}")
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"moonraker: {e}")

@app.post("/api/head-manual")
async def head_manual_set(req: HeadManual) -> dict:
    """Toggle manual/TPU bypass for a head (no ACE feed/retract/FA/RFID;
    the head sensor stays active). Persisted by the Klipper module."""
    if req.head < 0 or req.head > 3:
        raise HTTPException(status_code=400, detail="head must be 0..3")
    script = "ACE_SET_HEAD_MANUAL HEAD=%d ENABLE=%d" % (
        req.head, 1 if req.enable else 0)
    try:
        await _mr_post("/printer/gcode/script", {"script": script})
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code,
                            detail=f"moonraker: {e.response.text}")
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"moonraker: {e}")
    return {"ok": True, "head": req.head, "manual": req.enable}

@app.post("/api/head-feeder")
async def head_feeder_set(req: HeadFeeder) -> dict:
    """Toggle stock-feeder mode for a head (head mode only): the head
    loads/unloads via its stock side feeder and the ACE never touches it.
    Persisted by the Klipper module."""
    if req.head < 0 or req.head > 3:
        raise HTTPException(status_code=400, detail="head must be 0..3")
    script = "ACE_SET_HEAD_FEEDER HEAD=%d ENABLE=%d" % (
        req.head, 1 if req.enable else 0)
    try:
        await _mr_post("/printer/gcode/script", {"script": script})
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code,
                            detail=f"moonraker: {e.response.text}")
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"moonraker: {e}")
    return {"ok": True, "head": req.head, "feeder": req.enable}

@app.post("/api/head-ace")
async def head_ace_set(req: HeadAce) -> dict:
    """Set which ACE feeds an ACE head (head mode): the head can only
    load/swap that ACE's slots. Persisted by the Klipper module."""
    if req.head < 0 or req.head > 3:
        raise HTTPException(status_code=400, detail="head must be 0..3")
    if req.ace < 0 or req.ace > 3:
        raise HTTPException(status_code=400, detail="ace must be 0..3")
    script = "ACE_SET_HEAD_ACE HEAD=%d ACE=%d" % (req.head, req.ace)
    try:
        await _mr_post("/printer/gcode/script", {"script": script})
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code,
                            detail=f"moonraker: {e.response.text}")
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"moonraker: {e}")
    return {"ok": True, "head": req.head, "ace": req.ace}

_FIL_DB_CACHE: dict = {}

# Filaments the touchscreen offers that the firmware DB has no row for.
# Merged into whatever the DB provides (type -> vendor -> subtypes), so the
# picker matches the display; a row the DB already carries is left alone.
# The firmware accepts any type string and loads an unknown one at 250 C.
FILAMENT_DB_EXTRA = {
    "PLA": {"Generic": ["Silk", "Support"],
            "Snapmaker": ["Starlight", "Support"]},
    "TPU": {"Snapmaker": ["95A"]},
    "PAHT-CF": {"Generic": [], "Snapmaker": []},
    "PVA": {"Snapmaker": []},
    "BVOH": {"Generic": []},
    "EVA": {"Generic": []},
    "HIPS": {"Generic": []},
    "PCTG": {"Generic": []},
    "PE": {"Generic": []},
    "PE-CF": {"Generic": []},
    "PHA": {"Generic": []},
}
_FIL_DB_MERGED: dict = {}


def _with_extra_filaments(db: dict) -> dict:
    """The DB hierarchy plus FILAMENT_DB_EXTRA. Types, vendors and
    sub-types are matched case-insensitively and only added when missing;
    DB order stays, new types go to the end."""
    out = {t: {v: list(subs or []) for v, subs in (vendors or {}).items()}
           for t, vendors in db.items()}
    types = {str(t).strip().upper(): t for t in out}
    for etype, evendors in FILAMENT_DB_EXTRA.items():
        t = types.get(etype.upper())
        if t is None:
            t = etype
            out[t] = {"Generic": []}
            types[etype.upper()] = t
        vendors = {str(v).strip().lower(): v for v in out[t]}
        for evendor, esubs in evendors.items():
            v = vendors.get(evendor.lower())
            if v is None:
                v = evendor
                out[t][v] = []
            have = {str(x).strip().lower() for x in out[t][v]}
            for sub in esubs:
                if sub.lower() not in have:
                    out[t][v].append(sub)
    return out


def _load_filament_db() -> dict:
    """The firmware filament DB plus the display-only filaments
    (FILAMENT_DB_EXTRA). {} when no DB file is readable."""
    raw = _read_filament_db()
    if not raw:
        return raw
    hit = _FIL_DB_MERGED.get("v")
    if hit and hit[0] is raw:
        return hit[1]
    merged = _with_extra_filaments(raw)
    _FIL_DB_MERGED["v"] = (raw, merged)
    return merged


def _read_filament_db() -> dict:
    """Parse the Snapmaker firmware filament DB and return the full
    {type: {vendor: [subtype, ...]}} hierarchy (subtypes exclude the implicit
    'generic'; the 'generic' vendor is normalised to 'Generic' to match the
    display/PTC vocabulary). Reads only dict KEYS from the
    FILAMENT_PARA_CFG_DEFAULT literal via ast, so module-constant values never
    need to resolve. Cached per file mtime. Returns {} if no readable file."""
    for raw in FILAMENT_PARAMS_PATHS:
        path = raw.strip()
        if not path:
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        cached = _FIL_DB_CACHE.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                tree = ast.parse(f.read())
        except (OSError, SyntaxError):
            continue
        cfg = None
        flat = None
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            for t in node.targets:
                if not isinstance(t, ast.Name):
                    continue
                if t.id == "FILAMENT_PARA_CFG_DEFAULT":
                    cfg = node.value
                elif t.id == "FILAMENT_PARA_CFG_STANDARD_04_DEFAULT":
                    flat = node.value
        if not isinstance(cfg, ast.Dict):
            # 1.6.0 flattened the DB into five per-nozzle literals with
            # '{vendor}_{material}_{sub}_{param}' keys. Rebuild the
            # type -> vendor -> subtypes hierarchy from the 04 literal
            # (the broadest one). Materials come from the 'generic_' rows
            # only, which also drops the meta keys ('hard filaments max',
            # 'process print slow'); vendor rows (Snapmaker, Polymaker)
            # carry print_temp/flow keys but no load_temp, so every key is
            # taken, not only '_load_temp'.
            if isinstance(flat, ast.Dict):
                keys = [k.value for k in flat.keys
                        if isinstance(k, ast.Constant)
                        and isinstance(k.value, str)]
                mats: list = []
                for kv in keys:
                    tok = kv.split("_")
                    if len(tok) >= 4 and tok[0] == "generic" and tok[1] \
                            and tok[1] not in mats:
                        mats.append(tok[1])
                db2: dict = {}
                for kv in keys:
                    tok = kv.split("_")
                    if len(tok) < 4 or tok[1] not in mats:
                        continue
                    vendor, mat, sub = tok[0], tok[1], tok[2]
                    if not vendor or not sub:
                        continue
                    vendor = "Generic" if vendor == "generic" else vendor
                    vendors = db2.setdefault(mat, {"Generic": []})
                    subs = vendors.setdefault(vendor, [])
                    if sub != "generic" and sub not in subs:
                        subs.append(sub)
                if db2:
                    _FIL_DB_CACHE[path] = (mtime, db2)
                    return db2
            continue
        db: dict = {}
        for k, v in zip(cfg.keys, cfg.values):
            if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
                continue
            name = k.value
            if name in _FIL_DB_META_KEYS or not isinstance(v, ast.Dict):
                continue
            vendors: dict = {}
            for vk, vv in zip(v.keys, v.values):
                if not (isinstance(vk, ast.Constant)
                        and isinstance(vk.value, str)
                        and vk.value.startswith("vendor_")
                        and isinstance(vv, ast.Dict)):
                    continue
                vendor = vk.value[7:]
                vendor = "Generic" if vendor == "generic" else vendor
                subs: list = []
                for sk in vv.keys:
                    if (isinstance(sk, ast.Constant)
                            and isinstance(sk.value, str)
                            and sk.value.startswith("sub_")):
                        s = sk.value[4:]
                        if s and s != "generic" and s not in subs:
                            subs.append(s)
                vendors[vendor] = subs
            db[name] = vendors or {"Generic": []}
        _FIL_DB_CACHE[path] = (mtime, db)
        return db
    return {}

@app.get("/api/materials")
async def get_materials() -> dict:
    """Return the selectable filament materials and the full
    type -> vendor -> subtypes hierarchy, sourced from the firmware filament
    DB (filament_parameters.py). Falls back to DEFAULT_MATERIALS if the
    firmware file can't be read."""
    db = _load_filament_db()
    if db:
        return {"materials": list(db.keys()), "db": db}
    db = _with_extra_filaments({m: {"Generic": []} for m in DEFAULT_MATERIALS})
    return {"materials": list(db.keys()), "db": db}

@app.websocket("/ws")
async def ws(websocket: WebSocket) -> None:
    """
    Push channel for live updates. v1: simple ping every 5s plus a
    periodic ACE snapshot every 1s. Clients can rely on this for
    dashboard liveness without polling REST themselves.
    """
    await websocket.accept()
    last_seen_notif_id = 0
    try:
        last_ts = 0.0
        while True:
            now = time.time()

            for n in list(_notifications):
                if n["id"] > last_seen_notif_id:
                    try:
                        await websocket.send_json({
                            "type":       "gcode_error",
                            "ts":         n["ts"],
                            "id":         n["id"],
                            "msg":        n["msg"],
                            "raw":        n["raw"],
                            "level":      n["level"],
                            # info-level progress/done flags (tag write)
                            "replaces_info": bool(n.get("replaces_info")),
                            "ttl":        n.get("ttl") or 0,
                        })
                    except Exception:
                        return
                    last_seen_notif_id = n["id"]
            if now - last_ts >= 1.0 and not _homing_active():
                # Skip the Moonraker query while a homing/probe move is in
                # progress (0003 gate). The dashboard just pauses updates
                # for the brief homing window; it resumes on the next tick.
                try:
                    status = await _query_state()
                    payload = _parse_state(status)
                    payload["type"] = "state"
                    payload["ts"] = now
                    await websocket.send_json(payload)
                except httpx.HTTPStatusError as e:
                    # 503 = Klippy down (restart/reboot in progress). Send a
                    # clean transient state so the UI shows the "please restart"
                    # hint and keeps the last dashboard, not a raw error every
                    # second. Other HTTP errors still surface as errors.
                    if e.response is not None and e.response.status_code == 503:
                        await websocket.send_json(
                            {"type": "state", "klippy": "disconnected", "ts": now})
                    else:
                        await websocket.send_json({"type": "error", "ts": now, "error": str(e)})
                except Exception as e:
                    await websocket.send_json({"type": "error", "ts": now, "error": str(e)})
                last_ts = now
            await asyncio.sleep(0.25)
    except WebSocketDisconnect:
        return
    except Exception:
        return

# ---------------------------------------------------------------------------
# Print history
# ---------------------------------------------------------------------------

_job_history_mod = None


def _require_history():
    """job_history.py, loaded by path. Next to main.py first (where the
    installer puts it on the printer, like the post-processor), then
    <config>/tools, then the checkout's multiace/tools. A missing module
    answers 503 rather than taking the backend down."""
    global _job_history_mod
    if _job_history_mod is None:
        import importlib.util
        here = Path(__file__).resolve().parent
        for cand in (here / "job_history.py",
                     Path(_CFG_DIR) / "tools" / "job_history.py",
                     here.parent.parent
                     / "tools" / "job_history.py"):
            if not cand.is_file():
                continue
            spec = importlib.util.spec_from_file_location(
                "multiace_job_history", cand)
            _job_history_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(_job_history_mod)
            break
    if _job_history_mod is None:
        raise HTTPException(
            status_code=503,
            detail="job_history.py is not installed - re-run "
                   "install_multiace.sh")
    return _job_history_mod


async def _moonraker_history(limit: int) -> list[dict]:
    try:
        data = await _mr_get(f"/server/history/list?limit={int(limit)}"
                             f"&order=desc")
    except Exception:
        return []
    jobs = (data.get("result") or {}).get("jobs") or []
    return jobs if isinstance(jobs, list) else []


@app.get("/api/history")
async def history_list(request: Request, limit: int = 50) -> dict:
    """Moonraker's job history joined with multiACE's own records.

    A join, not a copy: Moonraker stays authoritative for duration and
    result, multiACE's record for the plan, the assignment and the swaps,
    which Moonraker cannot know."""
    limit = max(1, min(int(limit or 50), 200))
    if _mock_enabled(request):
        mock = _mock_load("mock_history.json") or {}
        return {"jobs": (mock.get("jobs") or [])[:limit], "mock": True}
    hist = _require_history()
    records = hist.load_records(MULTIACE_DATA_DIR, limit=limit)
    jobs = hist.join_history(await _moonraker_history(limit), records)
    hist.attach_estimates(jobs, hist.load_estimates(MULTIACE_DATA_DIR))
    return {"jobs": jobs[:limit]}


class _EstimateNote(BaseModel):
    filename: str
    total_s: float
    base_s: float | None = None


@app.post("/api/history/estimate")
async def history_note_estimate(request: Request, req: _EstimateNote) -> dict:
    """Remember the estimate a file is being sent (or queued) with, so
    History can show it next to the real duration once the print ends.
    Best effort: the browser ignores a failure here."""
    if _mock_enabled(request):
        return {"ok": True, "mock": True}
    entry = _require_history().record_estimate(
        MULTIACE_DATA_DIR, req.filename, req.total_s, req.base_s)
    return {"ok": entry is not None}


class _ReprintRequest(BaseModel):
    filename: str


@app.post("/api/history/reprint")
async def history_reprint(request: Request, req: _ReprintRequest) -> dict:
    """Print a history job's file again, exactly as it already sits on the
    printer: no preflight, no rewrite. The swap macros baked in from its
    first run still apply; a loadout that has moved on since is on the
    user, the same as a reprint from Fluidd."""
    filename = (req.filename or "").strip()
    if not filename:
        raise HTTPException(status_code=400, detail="filename required")
    if _mock_enabled(request):
        return {"ok": True, "filename": filename, "mock": True}
    try:
        await _start_print_file(filename)
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code,
                            detail=f"moonraker: {e.response.text}")
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"moonraker: {e}")
    return {"ok": True, "filename": filename}


# Thumbnail of a gcode file as Moonraker's metadata scan found it. One
# endpoint for every list that shows a file (History, Favorites, Queue), so
# the browser never has to reach Moonraker itself.
THUMB_WANT_PX = 96
_THUMB_TYPES = {".png": "image/png", ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg"}


def _pick_thumbnail(thumbs: list) -> dict | None:
    """The smallest image that still fills THUMB_WANT_PX, else the largest."""
    usable = [t for t in thumbs or []
              if isinstance(t, dict) and t.get("relative_path")
              and os.path.splitext(str(t["relative_path"]))[1].lower()
              in _THUMB_TYPES]
    if not usable:
        return None
    big = [t for t in usable if (t.get("width") or 0) >= THUMB_WANT_PX]
    if big:
        return min(big, key=lambda t: t.get("width") or 0)
    return max(usable, key=lambda t: t.get("width") or 0)


@app.get("/api/thumbnail")
async def file_thumbnail(request: Request, path: str) -> Response:
    """The preview image of `path` (relative to the gcodes root)."""
    parts = [x for x in (path or "").replace("\\", "/").split("/") if x]
    if not parts or any(x in (".", "..") for x in parts):
        raise HTTPException(status_code=400, detail="bad path")
    if _mock_enabled(request):
        svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="96" '
               'height="96"><rect width="96" height="96" fill="#3a6ea5"/>'
               '<circle cx="48" cy="48" r="26" fill="#e8b44c"/></svg>')
        return Response(content=svg, media_type="image/svg+xml",
                        headers={"Cache-Control": "no-store"})
    rel = "/".join(parts)
    try:
        meta = await _mr_get("/server/files/metadata?filename="
                             + urllib.parse.quote(rel, safe="/"))
    except httpx.HTTPError:
        raise HTTPException(status_code=404, detail="no metadata")
    thumb = _pick_thumbnail(((meta.get("result") or {}).get("thumbnails")))
    if thumb is None:
        raise HTTPException(status_code=404, detail="no thumbnail")
    # relative_path is relative to the folder of the gcode file.
    img_rel = "/".join(parts[:-1] + [x for x in
                                    str(thumb["relative_path"]).split("/")
                                    if x and x != ".."])
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"{MOONRAKER_URL}/server/files/gcodes/"
                                 + urllib.parse.quote(img_rel, safe="/"))
            r.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(status_code=404, detail="no thumbnail")
    ext = os.path.splitext(img_rel)[1].lower()
    return Response(content=r.content, media_type=_THUMB_TYPES[ext],
                    headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/history/stats/swaps")
async def history_swap_stats(request: Request) -> dict:
    """Measured swap time per kind (median, min, max, sample count)."""
    hist = _require_history()
    if _mock_enabled(request):
        mock = _mock_load("mock_history.json") or {}
        records = [r["multiace"] for r in mock.get("jobs") or []
                   if r.get("multiace")]
    else:
        records = hist.load_records(MULTIACE_DATA_DIR)
    return {"stats": hist.aggregate_swap_stats(records),
            "min_samples": hist.MIN_CALIBRATION_SAMPLES}


_mock_favorites: list = []


class _FavoriteRequest(BaseModel):
    key: str
    on: bool
    filename: str | None = None
    start_time: float | None = None


@app.get("/api/history/favorites")
async def history_favorites(request: Request) -> dict:
    """The starred prints, newest star first. Kept on the printer, so a star
    set on one device shows on every other."""
    if _mock_enabled(request):
        return {"favorites": list(_mock_favorites), "mock": True}
    return {"favorites": _require_history().load_favorites(MULTIACE_DATA_DIR)}


@app.post("/api/history/favorites")
async def history_favorite_toggle(request: Request,
                                  req: _FavoriteRequest) -> dict:
    key = (req.key or "").strip()
    if not (key.startswith("mr:") or key.startswith("ma:")) or len(key) < 4:
        raise HTTPException(status_code=400, detail="invalid favorite key")
    if _mock_enabled(request):
        _mock_favorites[:] = [f for f in _mock_favorites if f["key"] != key]
        if req.on:
            _mock_favorites.insert(0, {"key": key,
                                       "filename": req.filename or "",
                                       "start_time": req.start_time,
                                       "ts": time.time()})
        return {"favorites": list(_mock_favorites), "mock": True}
    favs = _require_history().toggle_favorite(
        MULTIACE_DATA_DIR, key, req.on, req.filename, req.start_time)
    return {"favorites": favs}
# ---------------------------------------------------------------------------
# Print queue
#
# Files that preflight already rewrote for the loadout of the moment, parked
# on the printer and started later. Not a job queue: launching one starts
# that single file. Moonraker's own job queue is not used; it knows nothing
# about the loadout the file was prepared for. See job_history.py.
# ---------------------------------------------------------------------------

_QUEUE_DIR = "multiace_queue"
_mock_queue: list = []


class _QueueAdd(BaseModel):
    filename: str
    path: str
    mode: str
    # [ace, slot] pairs the rewritten file swaps in (the ACE= / SLOT= of its
    # swap lines). None snapshots every identified slot.
    used_slots: list[list[int]] | None = None
    # The preflight's estimate and swap count for this file, so the Queue tab
    # can show them without the file being opened (see _queue_snapshot).
    estimate: Any = None
    swaps: Any = None
    # Grams the file takes from each target, see _queue_need.
    need: Any = None
    # Id of the entry this one replaces (Reassign), see _queue_replace.
    replaces: str | None = None


# The slicer export each entry came from, gzip-compressed, so Reassign can
# reopen the preflight on it (the rewritten file cannot be turned back: the
# rewrite drops and remaps lines). One file per entry id under the data
# directory, removed with the entry. g-code packs to roughly 10-20 %.
_QUEUE_ORIG_DIR = "queue_originals"
_QUEUE_ORIG_MAX = 400 * 1024 * 1024      # compressed bytes accepted per entry
_QUEUE_ORIG_HEADROOM = 200 * 1024 * 1024  # free space kept on top of the write
_QUEUE_ID_RE = re.compile(r"[0-9a-f]{12}")


def _queue_orig_path(queue_id: str) -> str | None:
    if not _QUEUE_ID_RE.fullmatch(queue_id or ""):
        return None
    return os.path.join(MULTIACE_DATA_DIR, _QUEUE_ORIG_DIR,
                        queue_id + ".gcode.gz")


def _queue_orig_drop(queue_id: str) -> None:
    p = _queue_orig_path(queue_id)
    if p:
        try:
            os.remove(p)
        except OSError:
            pass


def _queue_orig_room(size: int) -> bool:
    d = os.path.join(MULTIACE_DATA_DIR, _QUEUE_ORIG_DIR)
    try:
        os.makedirs(d, exist_ok=True)
        return shutil.disk_usage(d).free >= size + _QUEUE_ORIG_HEADROOM
    except OSError:
        return False


def _queue_orig_store_file(queue_id: str, src) -> bool:
    """Compress a source file on disk into the entry's original (the
    printer-side preflight path). False when it does not fit or fails; the
    entry then just has no Reassign."""
    import gzip
    dst = _queue_orig_path(queue_id)
    if not dst:
        return False
    try:
        if not _queue_orig_room(os.path.getsize(src) // 4):
            return False
        tmp = dst + ".tmp"
        with open(src, "rb") as fi, gzip.open(tmp, "wb", compresslevel=6) as fo:
            shutil.copyfileobj(fi, fo, 1024 * 1024)
        os.replace(tmp, dst)
        return True
    except OSError:
        _queue_orig_drop(queue_id)
        return False


def _queue_snapshot(estimate, swaps) -> dict | None:
    """What the preflight said about a file when it was queued: the
    estimated total and base seconds and the swap count. Sanitised, since it
    comes from the browser; None when there is nothing usable (an older
    client, or a file the model could not estimate)."""
    out: dict = {}
    if isinstance(estimate, dict):
        for k in ("total_s", "base_s"):
            v = estimate.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool)                     and 0 < v < 10_000_000:
                out[k] = round(float(v), 1)
    if "total_s" not in out:
        out.pop("base_s", None)
    if isinstance(swaps, int) and not isinstance(swaps, bool)             and 0 <= swaps < 100_000:
        out["swaps"] = swaps
    return out or None


_QUEUE_NEED_KEY = re.compile(r"slot-\d+-\d+|feeder-\d+")


def _queue_need(need) -> dict | None:
    """The grams a queued file takes from each spool target, keyed like the
    preflight targets ("slot-A-S", "feeder-N"). Sanitised, since it comes
    from the browser or a slicer plugin; None when there is nothing usable
    (an older client). Entries without it are not checked at launch."""
    if not isinstance(need, dict):
        return None
    out: dict = {}
    for k, v in need.items():
        if len(out) >= 64:
            break
        if (isinstance(k, str) and _QUEUE_NEED_KEY.fullmatch(k)
                and isinstance(v, (int, float)) and not isinstance(v, bool)
                and 0 < v < 100_000):
            out[k] = round(float(v), 1)
    return out or None


def _queue_short(need, grams) -> list[dict]:
    """The targets whose bound spool holds less than the file needs.
    `grams` is {target: remaining grams} (_spool_target_grams); a target
    without a known weight is not checked, like the preflight's own check."""
    out: list[dict] = []
    if not isinstance(need, dict) or not grams:
        return out
    for tid, n in need.items():
        has = grams.get(tid)
        try:
            n = float(n)
        except (TypeError, ValueError):
            continue
        if has is not None and n > has:
            out.append({"target": tid, "need_g": round(n, 1),
                        "has_g": round(has, 1)})
    return out


async def _spool_grams_async() -> dict | None:
    """{target: remaining grams} of the bound spools now, or None when the
    printer cannot be read (the caller then does not block anything)."""
    try:
        return _spool_target_grams(_parse_state(await _query_state_gated()))
    except Exception:
        return None


def _queue_path_ok(path: str) -> bool:
    return (path.startswith(_QUEUE_DIR + "/") and ".." not in path
            and "\\" not in path and len(path) > len(_QUEUE_DIR) + 1)


def _queue_entry(filename: str, path: str, mode: str,
                 used_slots: list[list[int]] | None, live: list[dict],
                 snapshot: dict | None = None,
                 need: dict | None = None) -> dict:
    """A queue record with the identity of the slots the file uses."""
    if used_slots is None:
        used = list(live)
    else:
        want = {(int(p[0]), int(p[1])) for p in used_slots if len(p) == 2}
        used = [s for s in live if (s["ace"], s["slot"]) in want]
    entry = {"id": uuid.uuid4().hex[:12], "filename": filename, "path": path,
             "mode": mode, "ts": time.time(),
             "slots": [{k: s[k] for k in ("ace", "slot", "material", "color")}
                       for s in used]}
    if snapshot:
        entry["estimate"] = snapshot
    if need:
        entry["need"] = need
    return entry


async def _queue_enqueue(filename: str, path: str, mode: str,
                         used_slots: list[list[int]] | None,
                         snapshot: dict | None = None,
                         replaces: str | None = None,
                         original_src=None,
                         need: dict | None = None) -> dict:
    entry = _queue_entry(filename, path, mode, used_slots,
                         await _live_slots_async(), snapshot, need)
    if not _require_history().add_queue_entry(MULTIACE_DATA_DIR, entry):
        await _queue_delete_file(path)
        raise HTTPException(status_code=409,
                            detail="queue is full or could not be saved")
    if original_src is not None:
        await asyncio.to_thread(_queue_orig_store_file, entry["id"],
                                original_src)
    if replaces:
        await _queue_replace(replaces, entry["id"])
    return entry


async def _queue_replace(old_id: str, new_id: str) -> None:
    """Reassign: the new entry is in, so the one it replaces goes, with its
    staged file and stored original. Only after the add succeeded, so a
    failed re-queue never loses the old entry."""
    if not old_id or old_id == new_id:
        return
    gone = _require_history().remove_queue_entry(MULTIACE_DATA_DIR, old_id)
    if gone is not None:
        await _queue_delete_file(gone.get("path") or "")
    _queue_orig_drop(old_id)


async def _queue_delete_file(path: str) -> None:
    """Best effort: a file that is already gone is not an error."""
    if not _queue_path_ok(path):
        return
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.delete(f"{MOONRAKER_URL}/server/files/gcodes/{path}")
    except httpx.HTTPError:
        pass


async def _queue_with_changes(entries: list[dict]) -> list[dict]:
    """Each entry with the slots that no longer match (None when the
    printer cannot be read, so the UI shows 'unknown' rather than 'ok')."""
    hist = _require_history()
    try:
        live = await _live_slots_async()
    except Exception:
        live = None

    # Only read the spools when some entry carries a need; None (printer
    # unreadable) leaves "short" null so nothing is flagged on a guess.
    grams = (await _spool_grams_async()
             if any(e.get("need") for e in entries) else None)

    def has_original(e) -> bool:
        p = _queue_orig_path(str(e.get("id") or ""))
        return bool(p) and os.path.isfile(p)

    return [{**e, "has_original": has_original(e),
             "changes": (None if live is None
                         else hist.loadout_changes(e.get("slots"), live)),
             "short": (_queue_short(e.get("need"), grams)
                       if e.get("need") and grams is not None else None)}
            for e in entries]


@app.get("/api/queue")
async def queue_list(request: Request) -> dict:
    if _mock_enabled(request):
        return {"queue": await _queue_with_changes(list(_mock_queue)),
                "mock": True}
    entries = _require_history().load_queue(MULTIACE_DATA_DIR)
    _queue_orig_sweep({str(e.get("id")) for e in entries})
    return {"queue": await _queue_with_changes(entries)}


def _queue_orig_sweep(live_ids: set) -> None:
    """Originals whose entry is gone (a crash between the two removals, or
    an entry dropped by hand) would otherwise sit in the data folder
    forever."""
    d = os.path.join(MULTIACE_DATA_DIR, _QUEUE_ORIG_DIR)
    try:
        names = os.listdir(d)
    except OSError:
        return
    for n in names:
        qid = n.split(".", 1)[0]
        if qid not in live_ids and (n.endswith(".gcode.gz")
                                    or n.endswith(".tmp")):
            try:
                os.remove(os.path.join(d, n))
            except OSError:
                pass


@app.post("/api/queue")
async def queue_add(request: Request, req: _QueueAdd) -> dict:
    """Register a file the browser already uploaded to the queue folder
    (the in-browser rewrite path); the server path stages its own."""
    if req.mode not in ("slicer", "optimize", "layer", "head"):
        raise HTTPException(status_code=400, detail="invalid mode")
    if not _queue_path_ok(req.path):
        raise HTTPException(status_code=400, detail="invalid queue path")
    if _mock_enabled(request):
        entry = _queue_entry(req.filename, req.path, req.mode, req.used_slots,
                             await _live_slots_async(),
                             _queue_snapshot(req.estimate, req.swaps),
                             _queue_need(req.need))
        _mock_queue.append(entry)
        if req.replaces:
            _mock_queue[:] = [e for e in _mock_queue
                              if e["id"] != req.replaces]
        return {"ok": True, "entry": entry, "mock": True}
    entry = await _queue_enqueue(req.filename, req.path, req.mode,
                                 req.used_slots,
                                 _queue_snapshot(req.estimate, req.swaps),
                                 replaces=req.replaces,
                                 **({"need": need} if (need := _queue_need(req.need)) else {}))
    return {"ok": True, "entry": entry}


@app.put("/api/queue/{queue_id}/original")
async def queue_original_put(request: Request, queue_id: str) -> dict:
    """Keep the slicer export an entry was made from (gzip, sent by the
    browser) so Reassign can reopen it. Streamed to disk; refused when it is
    too big or the printer's storage is short. The entry stays usable
    without it."""
    dst = _queue_orig_path(queue_id)
    if not dst:
        raise HTTPException(status_code=400, detail="invalid queue id")
    if _mock_enabled(request):
        entries = list(_mock_queue)
    else:
        entries = _require_history().load_queue(MULTIACE_DATA_DIR)
    if not any(e.get("id") == queue_id for e in entries):
        raise HTTPException(status_code=404, detail="queue entry not found")
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > _QUEUE_ORIG_MAX:
        raise HTTPException(status_code=413, detail="original too large")
    if not _queue_orig_room(declared):
        raise HTTPException(status_code=507, detail="not enough free space")
    tmp = dst + ".tmp"
    size = 0
    head = b""
    try:
        with open(tmp, "wb") as fh:
            async for chunk in request.stream():
                if len(head) < 2:
                    head = (head + chunk)[:2]
                size += len(chunk)
                if size > _QUEUE_ORIG_MAX:
                    raise HTTPException(status_code=413,
                                        detail="original too large")
                # Off the event loop: a large original on a slow eMMC would
                # otherwise hold up every other request while it is written.
                await asyncio.to_thread(fh.write, chunk)
        if size == 0 or head != b"\x1f\x8b":
            raise HTTPException(status_code=400, detail="expected gzip data")
        os.replace(tmp, dst)
    except HTTPException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    except OSError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise HTTPException(status_code=507, detail=f"could not store: {e}")
    return {"ok": True, "size": size}


@app.get("/api/queue/{queue_id}/original")
async def queue_original_get(queue_id: str):
    p = _queue_orig_path(queue_id)
    if not p or not os.path.isfile(p):
        raise HTTPException(status_code=404, detail="no original kept")
    return FileResponse(p, media_type="application/gzip")


class _QueueLaunch(BaseModel):
    # Start although a spool holds less than the file needs (the user
    # confirmed the low-filament warning).
    force: bool = False


@app.post("/api/queue/{queue_id}/launch")
async def queue_launch(request: Request, queue_id: str,
                       req: _QueueLaunch | None = None) -> dict:
    """Start one staged file, after checking again that the spools in the
    slots it uses are still the ones it was prepared for. A mismatch is a
    409 listing the slots; the entry stays so the user can fix the slot or
    prepare the file again. A spool with less filament left than the file
    needs is a 409 with kind "short" and the list, unless force is set;
    entries queued without a need are not checked."""
    hist = _require_history()
    mock = _mock_enabled(request)
    entries = list(_mock_queue) if mock else hist.load_queue(MULTIACE_DATA_DIR)
    entry = next((e for e in entries if e.get("id") == queue_id), None)
    if entry is None:
        raise HTTPException(status_code=404, detail="queue entry not found")
    changes = hist.loadout_changes(entry.get("slots"),
                                   await _live_slots_async())
    if changes:
        raise HTTPException(status_code=409, detail={
            "message": "loadout changed since this file was prepared",
            "changes": changes})
    if entry.get("need") and not (req and req.force):
        short = _queue_short(entry["need"], await _spool_grams_async())
        if short:
            raise HTTPException(status_code=409, detail={
                "kind": "short",
                "message": "a spool holds less filament than this file needs",
                "short": short, "changes": []})
    if mock:
        _mock_queue[:] = [e for e in _mock_queue if e["id"] != queue_id]
        return {"ok": True, "filename": entry["filename"], "mock": True}
    try:
        ps = ((await _mr_get("/printer/objects/query?print_stats"))
              .get("result", {}).get("status", {}).get("print_stats", {}))
        if ps.get("state") in ("printing", "paused"):
            raise HTTPException(status_code=409, detail={
                "message": "a print is already running", "changes": []})
        await _start_print_file(entry["path"])
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code,
                            detail=f"moonraker: {e.response.text}")
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"moonraker: {e}")
    hist.remove_queue_entry(MULTIACE_DATA_DIR, queue_id)
    _queue_orig_drop(queue_id)
    return {"ok": True, "filename": entry["filename"]}


@app.delete("/api/queue/{queue_id}")
async def queue_remove(request: Request, queue_id: str) -> dict:
    if _mock_enabled(request):
        _mock_queue[:] = [e for e in _mock_queue if e["id"] != queue_id]
        return {"ok": True, "mock": True}
    gone = _require_history().remove_queue_entry(MULTIACE_DATA_DIR, queue_id)
    if gone is None:
        raise HTTPException(status_code=404, detail="queue entry not found")
    await _queue_delete_file(gone.get("path") or "")
    _queue_orig_drop(queue_id)
    return {"ok": True}


@app.get("/api/history/{job_id}")
async def history_detail(job_id: str, request: Request) -> dict:
    if _mock_enabled(request):
        mock = _mock_load("mock_history.json") or {}
        for row in mock.get("jobs") or []:
            if row.get("id") == job_id:
                return row
        raise HTTPException(status_code=404, detail="job not found")
    hist = _require_history()
    for rec in hist.load_records(MULTIACE_DATA_DIR):
        if rec.get("id") == job_id:
            return {"multiace": rec, "accuracy": hist.estimate_accuracy(rec)}
    raise HTTPException(status_code=404, detail="job not found")


@app.delete("/api/history/{job_id}")
async def history_delete(job_id: str) -> dict:
    if not _DEBUG_FLAG_PATH.exists():
        raise HTTPException(status_code=403,
                            detail="enable persistent updates (debug mode) "
                                   "to edit the history")
    if not _require_history().delete_record(MULTIACE_DATA_DIR, job_id):
        raise HTTPException(status_code=404, detail="job not found")
    return {"ok": True, "deleted": job_id}


@app.post("/api/history/clear")
async def history_clear() -> dict:
    if not _DEBUG_FLAG_PATH.exists():
        raise HTTPException(status_code=403,
                            detail="enable persistent updates (debug mode) "
                                   "to clear the history")
    return {"ok": _require_history().clear_records(MULTIACE_DATA_DIR)}


# The app shell carries no Cache-Control of its own - StaticFiles sends only
# ETag/Last-Modified - so browsers fall back to HEURISTIC freshness and may
# reuse a stored copy for hours without ever asking. That bit the Fluidd
# camera tile hardest, because the QUERY STRING is part of the cache key:
# /multiace/?panel=1 kept being served a weeks-old index.html from disk
# while /multiace/ was long since fresh. The tile then rendered the full UI
# squeezed into a camera card - with no error anywhere, and the obvious hard
# reload never touched that entry (only DevTools' "disable cache" helped,
# and only while it was open).
# no-cache is NOT no-store: the copy stays in the cache, the browser just
# asks before using it, and with the ETag StaticFiles already sends that is
# a 304 with no body - unnoticeable on a LAN. The shell and the assets
# index.html loads; icons and manifest keep StaticFiles' defaults.
_SHELL_PATHS = {"/", "/index.html", "/app.js", "/style.css", "/style-new.css",
                "/vendor/vue.global.prod.js", "/preflight_pyodide_worker.js",
                "/gcode_preview.js", "/gcode_preview_worker.js"}

# Assets index.html loads with a content-hash query (?v=<md5>). A cache
# entry stored before no-cache existed is heuristically fresh and never
# revalidated, and the managed package extracts every file with mtime 0
# (StaticFiles' ETag is then the size alone) - a new URL per content is
# the only key no old entry can hit.
_SHELL_ASSETS = ("app.js", "vendor/vue.global.prod.js", "style.css",
                 "style-new.css", "preflight_pyodide_worker.js",
                 "gcode_preview.js", "gcode_preview_worker.js")
_SHELL_REF_RE = re.compile(
    r'\b(src|href)="(app\.js|vendor/vue\.global\.prod\.js|style\.css|'
    r'style-new\.css|gcode_preview\.js)"')
_asset_hash_cache: dict = {}
_shell_html_cache: dict = {}


def _stat_key(path: str):
    """Change key of a file: ctime is set on every write or replace and
    cannot be forged by tar, so it holds even with mtime 0."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _asset_hash(rel: str) -> str:
    """Short md5 of a frontend file's content, '' when it is missing."""
    path = os.path.join(FRONTEND_DIR, rel)
    key = _stat_key(path)
    if key is None:
        return ""
    hit = _asset_hash_cache.get(rel)
    if hit and hit[0] == key:
        return hit[1]
    try:
        with open(path, "rb") as f:
            digest = hashlib.md5(f.read()).hexdigest()[:10]
    except OSError:
        return ""
    _asset_hash_cache[rel] = (key, digest)
    return digest


def _render_shell() -> str | None:
    """index.html with every asset reference carrying its content hash, and
    the worker's hash for app.js (window.MA_ASSET_V). None when missing."""
    path = os.path.join(FRONTEND_DIR, "index.html")
    key = _stat_key(path)
    if key is None:
        return None
    hashes = {rel: _asset_hash(rel) for rel in _SHELL_ASSETS}
    ckey = (key, tuple(sorted(hashes.items())))
    if _shell_html_cache.get("key") == ckey:
        return _shell_html_cache["html"]
    try:
        with open(path, encoding="utf-8") as f:
            html = f.read()
    except OSError:
        return None

    def _ref(m):
        h = hashes.get(m.group(2))
        return f'{m.group(1)}="{m.group(2)}?v={h}"' if h else m.group(0)

    html = _SHELL_REF_RE.sub(_ref, html)
    inject = ("<script>window.MA_ASSET_V = "
              + json.dumps({"worker": hashes.get(
                  "preflight_pyodide_worker.js", ""),
                  "gpreview": hashes.get("gcode_preview_worker.js", "")})
              + ";</script>\n")
    html = html.replace("</head>", inject + "</head>", 1)
    _shell_html_cache.update(key=ckey, html=html)
    return html


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/index.html", methods=["GET", "HEAD"], include_in_schema=False)
async def _app_shell(request: Request):
    html = _render_shell()
    if html is None:
        raise HTTPException(404, "index.html not found")
    etag = '"%s"' % hashlib.md5(html.encode("utf-8")).hexdigest()[:16]
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=html, media_type="text/html; charset=utf-8",
                    headers=headers)


@app.middleware("http")
async def _shell_revalidate(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path in _SHELL_PATHS:
        v = request.query_params.get("v")
        # A URL carrying the CURRENT content hash never changes meaning:
        # cache it for good, no 304 round trips. Anything else revalidates.
        rel = path.lstrip("/")
        if (v and rel in _SHELL_ASSETS
                and response.status_code in (200, 304)
                and v == _asset_hash(rel)):
            response.headers["Cache-Control"] = (
                "public, max-age=31536000, immutable")
        else:
            response.headers["Cache-Control"] = "no-cache"
    return response

if Path(FRONTEND_DIR).is_dir():
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
