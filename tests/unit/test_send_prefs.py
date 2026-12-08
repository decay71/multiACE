"""The send-window choices (print preferences, after print) are
remembered on the printer for the web preflight and the plugin."""
from .test_mock_mode import _load_main


def test_send_prefs_round_trip(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("MULTIACE_SEND_PREFS_FILE", str(tmp_path / "sp.json"))
    main = _load_main(monkeypatch, tmp_path, mock=False)
    c = TestClient(main.app)
    assert c.get("/api/send-prefs").json() == {
        "bed_mesh": False, "camera": False, "flow_cal": False,
        "after_print": "none", "keep_locked": True,
        "enclosure": {"mode": "auto", "exhaust": 60, "inner": 0}}
    r = c.post("/api/send-prefs", json={"bed_mesh": True,
                                        "after_print": "eject"})
    assert r.status_code == 200
    r = c.post("/api/send-prefs", json={"camera": True})
    assert r.json() == {"bed_mesh": True, "camera": True, "flow_cal": False,
                        "after_print": "eject", "keep_locked": True,
                        "enclosure": {"mode": "auto", "exhaust": 60, "inner": 0}}
    assert c.get("/api/send-prefs").json()["after_print"] == "eject"
    assert c.post("/api/send-prefs",
                  json={"after_print": "melt"}).status_code == 422
