"""
nethealth/checks/starlink.py — read a Starlink dish's own diagnostics.

The dish serves gRPC on 192.168.100.1:9200 to anything on its LAN
(including behind the Starlink router). It knows *why* an outage
happened (obstruction, no satellites scheduled, packet loss, reboot),
which pinging from a laptop can't tell you.

Needs the optional ``starlink-grpc-core`` package
(``pip install 'nethealth[starlink]'``). Parsing is kept separate from
fetching so it can be tested without a dish.

Timestamp gotcha (checked against a live dish, Dec 2026 firmware):
``history.eventLog.events[].startTimestampNs`` is Unix-epoch ns, but
``history.outages[].startTimestampNs`` is GPS-epoch ns.
"""
from __future__ import annotations

import json
import socket
import time
from datetime import datetime
from pathlib import Path

DISH_HOST = "192.168.100.1"
DISH_PORT = 9200
GPS_UNIX_OFFSET_S = 315_964_800 - 18  # GPS epoch 1980-01-06, minus leap seconds


def reachable(host: str = DISH_HOST, port: int = DISH_PORT, timeout: float = 2.0) -> bool:
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except OSError:
        return False


def fetch(target: str = f"{DISH_HOST}:{DISH_PORT}") -> dict:
    """Pull status + history from the dish as plain dicts.
    Raises ImportError if starlink-grpc-core isn't installed."""
    import starlink_grpc
    from google.protobuf.json_format import MessageToDict

    ctx = starlink_grpc.ChannelContext(target=target)
    try:
        status = MessageToDict(starlink_grpc.get_status(ctx))
        history = MessageToDict(starlink_grpc.get_history(ctx))
    finally:
        ctx.close()
    return {"captured_epoch": time.time(), "status": status, "history": history}


def _local(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def summarise_status(status: dict) -> dict:
    info = status.get("deviceInfo", {})
    obs = status.get("obstructionStats", {})
    up = int(status.get("deviceState", {}).get("uptimeS", 0))
    return {
        "hardware": info.get("hardwareVersion"),
        "software": info.get("softwareVersion"),
        "uptime_s": up,
        "alerts": sorted(k for k, v in status.get("alerts", {}).items() if v),
        "fraction_obstructed": obs.get("fractionObstructed", 0.0),
        "prolonged_obstruction_interval_s": obs.get("avgProlongedObstructionIntervalS"),
        "pop_ping_latency_ms": round(status.get("popPingLatencyMs", 0), 1),
        "downlink_mbps": round(status.get("downlinkThroughputBps", 0) / 1e6, 2),
        "uplink_mbps": round(status.get("uplinkThroughputBps", 0) / 1e6, 2),
        "elevation_deg": status.get("boresightElevationDeg"),
        "class_of_service": status.get("classOfService"),
        "bandwidth_restricted": status.get("dlBandwidthRestrictedReason"),
        "disablement": status.get("disablementCode"),
    }


def decode_events(history: dict) -> list[dict]:
    """Dish event log (outages, packet-loss bursts, reboots) with local times."""
    out = []
    for e in history.get("eventLog", {}).get("events", []):
        start = int(e.get("startTimestampNs", 0)) / 1e9
        out.append({
            "time": _local(start),
            "duration_s": round(int(e.get("durationNs", 0)) / 1e9, 1),
            "reason": e.get("reason", "").removeprefix("EVENT_REASON_"),
            "severity": e.get("severity", "").removeprefix("EVENT_SEVERITY_"),
        })
    return sorted(out, key=lambda x: x["time"])


def decode_outages(history: dict) -> list[dict]:
    out = []
    for o in history.get("outages", []):
        start = int(o.get("startTimestampNs", 0)) / 1e9 + GPS_UNIX_OFFSET_S
        out.append({"time": _local(start), "duration_s": round(int(o.get("durationNs", 0)) / 1e9, 1),
                    "cause": o.get("cause"), "switched_satellite": bool(o.get("didSwitch"))})
    return out


def drop_runs(history: dict, captured_epoch: float, min_s: int = 2, threshold: float = 0.9) -> list[dict]:
    """Runs of >= ``min_s`` seconds where ping drop rate >= ``threshold``,
    from the per-second ring buffer (about the last 15 min on current firmware)."""
    drop = history.get("popPingDropRate", [])
    n = len(drop)
    if not n:
        return []
    cur = int(history.get("current", n))
    have = min(cur, n)
    order = [(cur - have + i) % n for i in range(have)]
    t0 = captured_epoch - have
    runs, start = [], None
    for k, i in enumerate(order + [None]):
        bad = i is not None and drop[i] >= threshold
        if bad and start is None:
            start = k
        elif not bad and start is not None:
            if k - start >= min_s:
                runs.append({"time": _local(t0 + start), "duration_s": k - start})
            start = None
    return runs


def sample_window(history: dict, captured_epoch: float) -> tuple[str, str, int]:
    n = len(history.get("popPingDropRate", []))
    have = min(int(history.get("current", n)), n)
    return _local(captured_epoch - have), _local(captured_epoch), have


def save_dump(dump: dict, out_dir: str | Path) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"dish-{datetime.fromtimestamp(dump['captured_epoch']):%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(dump), encoding="utf-8")
    return path
