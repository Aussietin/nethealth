"""Tests for nethealth/checks/dropouts.py -- event detection, hop building,
summary/verdict, and the CLI wiring. Ping is mocked; nothing hits the network."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta

from click.testing import CliRunner

from nethealth.checks import dropouts as dm
from nethealth.cli import cli

T0 = datetime(2026, 12, 7, 12, 0, 0).astimezone()


def _t(s: float) -> datetime:
    return T0 + timedelta(seconds=s)


def test_short_gap_is_not_a_drop():
    tr = dm.DropoutTracker(min_drop_s=2)
    assert tr.feed("gw", "10.0.0.1", _t(0), None) == []
    assert tr.feed("gw", "10.0.0.1", _t(1), 3.0) == []


def test_drop_reported_on_recovery_with_start_and_duration():
    tr = dm.DropoutTracker(min_drop_s=2)
    for s in range(5):
        tr.feed("cf", "1.1.1.1", _t(s), None)
    ev = tr.feed("cf", "1.1.1.1", _t(5), 30.0)
    assert ev == [{"time": _t(0).isoformat(timespec="seconds"), "kind": "DROP",
                   "hop": "cf", "host": "1.1.1.1", "duration_s": 5.0}]


def test_slow_reply_event():
    tr = dm.DropoutTracker(slow_ms=300)
    ev = tr.feed("cf", "1.1.1.1", _t(0), 512.4)
    assert ev[0]["kind"] == "SLOW" and ev[0]["ms"] == 512


def test_hops_are_tracked_independently():
    tr = dm.DropoutTracker(min_drop_s=2)
    tr.feed("gw", "g", _t(0), None)
    tr.feed("cf", "c", _t(0), 20.0)
    tr.feed("gw", "g", _t(3), None)
    assert tr.feed("cf", "c", _t(3), 20.0) == []
    assert tr.feed("gw", "g", _t(4), 2.0)[0]["duration_s"] == 4.0


def test_flush_marks_ongoing_drop():
    tr = dm.DropoutTracker(min_drop_s=2)
    tr.feed("gw", "g", _t(0), None)
    ev = tr.flush({"gw": "g"}, _t(10))
    assert ev[0]["ongoing"] is True and ev[0]["duration_s"] == 10.0


def test_ping_once_parses_rtt(monkeypatch):
    out = "64 bytes from 1.1.1.1: icmp_seq=1 ttl=57 time=27.4 ms\n"
    monkeypatch.setattr(dm.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=out, stderr=""))
    assert dm.ping_once("1.1.1.1") == 27.4


def test_ping_once_no_reply(monkeypatch):
    monkeypatch.setattr(dm.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 1, stdout="", stderr=""))
    assert dm.ping_once("1.1.1.1") is None


def test_build_hops_orders_gateway_extras_anchors(monkeypatch):
    monkeypatch.setattr(dm, "_default_gateway_linux", lambda: "192.168.68.1")
    hops = dm.build_hops(["router=192.168.1.1"])
    assert list(hops.items()) == [("gateway", "192.168.68.1"), ("router", "192.168.1.1"),
                                  ("cloudflare", "1.1.1.1"), ("google", "8.8.8.8")]


def test_build_hops_without_anchors_or_gateway(monkeypatch):
    monkeypatch.setattr(dm, "_default_gateway_linux", lambda: None)
    assert dm.build_hops(["10.0.0.9"], anchors=False) == {"10.0.0.9": "10.0.0.9"}


def _write_run(tmp_path, rows, events):
    (tmp_path / "pings.csv").write_text(
        "".join(f"{_t(s).isoformat(timespec='seconds')},{hop},{host},{ms}\n" for s, hop, host, ms in rows))
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))


def _drop(s, hop, dur):
    return {"time": _t(s).isoformat(timespec="seconds"), "kind": "DROP", "hop": hop, "host": "x", "duration_s": dur}


def test_summarise_loss_and_window(tmp_path):
    rows = [(0, "gateway", "g", 2.0), (1, "gateway", "g", ""), (2, "gateway", "g", 4.0), (3, "gateway", "g", 3.0),
            (100, "gateway", "g", 50.0)]
    _write_run(tmp_path, rows, [])
    s = dm.summarise(tmp_path, until=_t(10))
    assert s["hops"]["gateway"]["sent"] == 4
    assert s["hops"]["gateway"]["loss_pct"] == 25.0
    assert s["hops"]["gateway"]["max_ms"] == 4.0


def test_verdict_upstream_only():
    assert "upstream of gateway" in dm.verdict(["gateway", "cloudflare"], [_drop(0, "cloudflare", 6)])


def test_verdict_local_drop_absorbs_simultaneous_upstream_drops():
    events = [_drop(0, "gateway", 10), _drop(1, "cloudflare", 9), _drop(1, "google", 9)]
    assert dm.verdict(["gateway", "cloudflare", "google"], events) == \
        "1 drop(s), all at gateway: local network/Wi-Fi"


def test_verdict_long_upstream_drop_not_hidden_by_short_gateway_drop():
    events = [_drop(0, "gateway", 2), _drop(0, "cloudflare", 120)]
    assert "1 upstream" in dm.verdict(["gateway", "cloudflare"], events)


def test_verdict_without_gateway_does_not_blame_local():
    v = dm.verdict(["cloudflare", "google"], [_drop(0, "cloudflare", 5), _drop(0, "google", 5)])
    assert "can't be told apart" in v and "local network" not in v


def test_summarise_keeps_drop_that_started_before_window(tmp_path):
    _write_run(tmp_path, [(60, "gateway", "g", 2.0)], [_drop(0, "cloudflare", 300)])
    s = dm.summarise(tmp_path, since=_t(60), until=_t(120))
    assert len(s["events"]) == 1


def test_summarise_median_and_p95_small_even_sets(tmp_path):
    _write_run(tmp_path, [(0, "gateway", "g", 2.0), (1, "gateway", "g", 4.0)], [])
    h = dm.summarise(tmp_path)["hops"]["gateway"]
    assert h["median_ms"] == 3.0 and h["p95_ms"] == 4.0


def test_verdict_none():
    assert dm.verdict(["gateway"], []) == "no dropouts"


def test_cli_dropouts_report(tmp_path):
    _write_run(tmp_path, [(0, "gateway", "g", 2.0), (0, "cloudflare", "1.1.1.1", "")],
               [_drop(0, "cloudflare", 5)])
    res = CliRunner().invoke(cli, ["monitor", "dropouts-report", "--out", str(tmp_path), "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["hops"]["cloudflare"]["loss_pct"] == 100.0
    assert "upstream" in data["verdict"]


def test_cli_monitor_dropouts_runs_with_mocked_ping(tmp_path, monkeypatch):
    monkeypatch.setattr(dm, "_default_gateway_linux", lambda: "10.0.0.1")
    monkeypatch.setattr(dm, "ping_once", lambda host, timeout_s=1: 1.0)
    res = CliRunner().invoke(cli, ["monitor", "dropouts", "--no-anchors", "--duration", "1",
                                   "--interval", "0.2", "--out", str(tmp_path)])
    assert res.exit_code == 0, res.output
    assert (tmp_path / "pings.csv").read_text().count("10.0.0.1") >= 1
