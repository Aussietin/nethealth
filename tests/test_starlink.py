"""Tests for nethealth/checks/starlink.py parsing -- fixtures shaped like a
real Dec 2026 dish dump; no dish or grpc needed."""
from __future__ import annotations

from datetime import datetime

from nethealth.checks import starlink as sl

# 2026-12-04 02:32:31 AEST as Unix ns (eventLog) and as GPS ns (outages).
UNIX_NS = 1796315551941928472
GPS_NS = 1796315551941928472 - (315_964_800 - 18) * 10**9


def _epoch(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def test_event_log_uses_unix_epoch():
    h = {"eventLog": {"events": [{"reason": "EVENT_REASON_OUTAGE_BOOTING", "severity": "EVENT_SEVERITY_ADVISORY",
                                  "startTimestampNs": str(UNIX_NS), "durationNs": "41558246110"}]}}
    ev = sl.decode_events(h)
    assert ev[0]["reason"] == "OUTAGE_BOOTING"
    assert ev[0]["duration_s"] == 41.6
    assert abs(_epoch(ev[0]["time"]) - UNIX_NS / 1e9) < 1


def test_outages_use_gps_epoch():
    h = {"outages": [{"cause": "NO_DOWNLINK", "startTimestampNs": str(GPS_NS), "durationNs": "600000000",
                      "didSwitch": True}]}
    o = sl.decode_outages(h)[0]
    assert o["cause"] == "NO_DOWNLINK" and o["switched_satellite"] is True
    assert abs(_epoch(o["time"]) - UNIX_NS / 1e9) < 1


def test_events_sorted():
    h = {"eventLog": {"events": [
        {"reason": "B", "startTimestampNs": str(UNIX_NS + 10**10), "durationNs": "0"},
        {"reason": "A", "startTimestampNs": str(UNIX_NS), "durationNs": "0"}]}}
    assert [e["reason"] for e in sl.decode_events(h)] == ["A", "B"]


def test_drop_runs_handles_ring_buffer_wrap():
    # 10-slot ring, 25 samples written: oldest live sample is slot 5.
    drop = [0.0] * 10
    for slot in (8, 9, 0, 1):  # samples 18..21 in time order -> one 4 s run
        drop[slot] = 1.0
    drop[3] = 1.0  # single bad second, below min_s
    h = {"popPingDropRate": drop, "current": "25"}
    runs = sl.drop_runs(h, captured_epoch=1000.0, min_s=2)
    assert len(runs) == 1 and runs[0]["duration_s"] == 4
    assert abs(_epoch(runs[0]["time"]) - (1000.0 - 10 + 3)) < 1


def test_drop_runs_run_at_end_of_buffer():
    h = {"popPingDropRate": [0.0, 0.0, 1.0, 1.0, 1.0], "current": "5"}
    assert sl.drop_runs(h, 100.0)[0]["duration_s"] == 3


def test_drop_runs_empty():
    assert sl.drop_runs({}, 0.0) == []


def test_summarise_status():
    st = {"deviceInfo": {"hardwareVersion": "rev4", "softwareVersion": "2026.11"},
          "deviceState": {"uptimeS": "287571"},
          "alerts": {"thermalThrottle": True, "motorsStuck": False},
          "obstructionStats": {"fractionObstructed": 0.01},
          "downlinkThroughputBps": 5_100_000, "classOfService": "CONSUMER"}
    s = sl.summarise_status(st)
    assert s["uptime_s"] == 287571 and s["alerts"] == ["thermalThrottle"]
    assert s["downlink_mbps"] == 5.1 and s["fraction_obstructed"] == 0.01


def test_save_dump_roundtrip(tmp_path):
    p = sl.save_dump({"captured_epoch": 1796315551.0, "status": {}, "history": {}}, tmp_path)
    assert p.name.startswith("dish-") and p.read_text().startswith("{")


def test_reachable_false_on_closed_port():
    assert sl.reachable("127.0.0.1", 9, timeout=0.2) is False
