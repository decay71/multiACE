"""Upload progress and time left in the Preflight bar (app.js), run in node."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "multiace" / "web" / "frontend" / "app.js"
HTML = ROOT / "multiace" / "web" / "frontend" / "index.html"

FUNCS = ("uploadMeter", "uploadWithProgress", "pfUploadProgress",
         "fmtBytesPerSec", "fmtDuration", "pfProgressLabel")

# A scripted XMLHttpRequest: the test drives progress events and the reply.
FAKE = r"""
const preflight = {progress: null};
const stageLabel = s => ({upload: "Uploading to printer"}[s] || s);
const t = (k, p) => "~" + p.time + " left";
let xhrs = [];
class FakeXHR {
  constructor() { this.upload = {}; this.headers = {}; xhrs.push(this); }
  open(m, u) { this.method = m; this.url = u; }
  setRequestHeader(k, v) { this.headers[k] = v; }
  send(b) { this.body = b; }
}
const XMLHttpRequest = FakeXHR;
"""


def _run(body):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    src = APP.read_text(encoding="utf-8")
    parts = []
    for name in FUNCS:
        start = src.index("    function %s(" % name)
        end = src.index("\n    }\n", start) + len("\n    }\n")
        parts.append(src[start:end])
    js = FAKE + "\n".join(parts) + "\n(async () => {\n" + body + "\n})();"
    out = subprocess.run([node, "-e", js], capture_output=True, text=True,
                         check=True)
    return json.loads(out.stdout)


def test_meter_gives_speed_and_time_left():
    got = _run("""
      const m = uploadMeter();
      m(0, 1000, 0);
      const r = m(250, 1000, 1000);
      process.stdout.write(JSON.stringify(r));""")
    assert got["speed"] == 250 and got["left"] == 3
    assert got["frac"] == 0.25


def test_meter_has_no_estimate_before_enough_samples():
    got = _run("""
      const m = uploadMeter();
      process.stdout.write(JSON.stringify(m(100, 1000, 0)));""")
    assert got["left"] is None and got["speed"] == 0


def test_meter_speed_follows_the_recent_window():
    got = _run("""
      const m = uploadMeter();
      m(0, 100000, 0);
      m(50000, 100000, 1000);          // fast start: 50 kB/s
      const r = m(51000, 100000, 9000); // then 1 kB in 8 s
      process.stdout.write(JSON.stringify(r));""")
    assert got["speed"] < 5000


def test_upload_maps_into_the_band_and_resolves_a_response():
    got = _run("""
      const seen = [];
      const p = uploadWithProgress("/server/files/upload", "body", {
        method: "PUT", headers: {"X-A": "1"},
        onProgress: u => { pfUploadProgress(90, 100)(u); seen.push(
          [preflight.progress.percent, preflight.progress.upload.pct]); }});
      const x = xhrs[0];
      x.upload.onprogress({lengthComputable: true, loaded: 50, total: 100});
      x.upload.onprogress({lengthComputable: false, loaded: 1, total: 0});
      x.status = 201; x.statusText = "Created"; x.responseText = '{"ok":1}';
      x.onload();
      const r = await p;
      process.stdout.write(JSON.stringify({
        seen, ok: r.ok, status: r.status, json: await r.json(),
        method: x.method, url: x.url, hdr: x.headers, body: x.body}));""")
    assert got["seen"] == [[95, 50]]
    assert got["ok"] and got["status"] == 201 and got["json"] == {"ok": 1}
    assert got["method"] == "PUT" and got["hdr"] == {"X-A": "1"}


def test_error_status_still_resolves_and_network_error_rejects():
    got = _run("""
      let p = uploadWithProgress("/u", "b");
      xhrs[0].status = 413; xhrs[0].statusText = "Too Large";
      xhrs[0].responseText = '{"detail":"too big"}'; xhrs[0].onload();
      const r = await p;
      const j = await r.json();
      p = uploadWithProgress("/u", "b");
      xhrs[1].onerror();
      let err = "";
      try { await p; } catch (e) { err = e.message; }
      p = uploadWithProgress("/u", "b");
      xhrs[2].status = 204; xhrs[2].statusText = "No Content";
      xhrs[2].responseText = ""; xhrs[2].onload();
      const r3 = await p;
      process.stdout.write(JSON.stringify(
        {ok: r.ok, status: r.status, detail: j.detail, err, s3: r3.status}));""")
    assert got == {"ok": False, "status": 413, "detail": "too big",
                   "err": "Network error", "s3": 204}


def test_label_shows_percent_speed_and_time_left():
    got = _run("""
      const a = pfProgressLabel({stage: "upload", percent: 94.2,
        upload: {pct: 42, speed: 1.5 * 1048576, left: 75}});
      const b = pfProgressLabel({stage: "upload", percent: 91,
        upload: {pct: 10, speed: 0, left: null}});
      const c = pfProgressLabel({stage: "upload", percent: 91,
        upload: {pct: 99, speed: 2048, left: 0.2}});
      const d = pfProgressLabel({stage: "upload", percent: 96});
      process.stdout.write(JSON.stringify([a, b, c, d]));""")
    assert got == [
        "Uploading to printer - 42% - 1.5 MB/s - ~75 s left",
        "Uploading to printer - 10%",
        "Uploading to printer - 99% - 2 kB/s - ~1 s left",
        "Uploading to printer - 96%",
    ]


def test_template_and_exports_use_the_label_helper():
    js = APP.read_text(encoding="utf-8")
    html = HTML.read_text(encoding="utf-8")
    assert "pfProgressLabel(preflight.progress)" in html
    assert "stageLabel, pfProgressLabel," in js
    # the three uploads the Preflight waits on go through the helper
    assert js.count("uploadWithProgress(") == 4   # definition + 3 callers
