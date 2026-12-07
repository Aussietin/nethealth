"""
nethealth/checks/dropouts.py — per-hop dropout monitor.

Pings every hop on the path (gateway, upstream router, internet anchors)
once a second and turns the raw samples into DROP / SLOW events, so a
dropout can be pinned to a layer: if only the internet anchors drop it's
the ISP/WAN, if the gateway drops too it's the local Wi-Fi/LAN.

Writes two files into ``out_dir``:
  pings.csv    — ``iso_time,hop,host,ms`` (ms empty = no reply)
  events.jsonl — one JSON object per event:
                 {"time", "kind": DROP|SLOW, "hop", "host", "duration_s"|"ms"}

Linux/WSL only, like the rest of nethealth's ping-based checks.
"""
from __future__ import annotations

import csv
import json
import math
import re
import statistics
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from nethealth.checks.gateway import _default_gateway_linux

DEFAULT_ANCHORS = {"cloudflare": "1.1.1.1", "google": "8.8.8.8"}
_TIME_RE = re.compile(r"time[=<]([\d.]+)\s*ms")


def _now() -> datetime:
    return datetime.now().astimezone()


def ping_once(host: str, timeout_s: int = 1) -> float | None:
    """One ICMP echo. Returns RTT in ms, or None for no reply."""
    try:
        proc = subprocess.run(
            ["ping", "-c", "1", "-W", str(timeout_s), host],
            capture_output=True, text=True, timeout=timeout_s + 2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    m = _TIME_RE.search(proc.stdout)
    return float(m.group(1)) if m else None


def build_hops(extra: list[str] | None = None, anchors: bool = True) -> dict[str, str]:
    """Gateway (auto-detected) + ``name=host`` extras + internet anchors, in path order."""
    hops: dict[str, str] = {}
    gw = _default_gateway_linux()
    if gw:
        hops["gateway"] = gw
    for item in extra or []:
        name, sep, host = item.partition("=")
        if not sep:
            name, host = item, item
        hops[name.strip()] = host.strip()
    if anchors:
        for name, host in DEFAULT_ANCHORS.items():
            hops.setdefault(name, host)
    return hops


@dataclass
class DropoutTracker:
    """Turns per-hop samples into events. Pure logic, no I/O: feed it
    ``(hop, time, ms)`` and it returns any events that sample closes."""

    min_drop_s: float = 2.0
    slow_ms: float = 300.0
    _down_since: dict[str, datetime] = field(default_factory=dict)

    def feed(self, hop: str, host: str, at: datetime, ms: float | None) -> list[dict]:
        events: list[dict] = []
        if ms is None:
            self._down_since.setdefault(hop, at)
            return events
        start = self._down_since.pop(hop, None)
        if start is not None:
            dur = (at - start).total_seconds()
            if dur >= self.min_drop_s:
                events.append({"time": start.isoformat(timespec="seconds"), "kind": "DROP",
                               "hop": hop, "host": host, "duration_s": round(dur, 1)})
        if ms > self.slow_ms:
            events.append({"time": at.isoformat(timespec="seconds"), "kind": "SLOW",
                           "hop": hop, "host": host, "ms": round(ms)})
        return events

    def flush(self, hosts: dict[str, str], at: datetime) -> list[dict]:
        """Close any drop still open at shutdown, flagged ``ongoing``."""
        out = []
        for hop, start in self._down_since.items():
            dur = (at - start).total_seconds()
            if dur >= self.min_drop_s:
                out.append({"time": start.isoformat(timespec="seconds"), "kind": "DROP", "hop": hop,
                            "host": hosts.get(hop, ""), "duration_s": round(dur, 1), "ongoing": True})
        self._down_since.clear()
        return out


def monitor_dropouts(hops: dict[str, str], out_dir: str | Path, interval: float = 1.0,
                     duration: float | None = None, min_drop_s: float = 2.0, slow_ms: float = 300.0,
                     on_event=None) -> int:
    """Run until ``duration`` seconds pass (None = forever) or Ctrl-C.
    Returns the number of events written."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    tracker = DropoutTracker(min_drop_s=min_drop_s, slow_ms=slow_ms)
    end = None if duration is None else time.monotonic() + duration
    n_events = 0
    with open(out / "pings.csv", "a", newline="", buffering=1, encoding="utf-8") as pf, \
         open(out / "events.jsonl", "a", buffering=1, encoding="utf-8") as ef, \
         ThreadPoolExecutor(max_workers=len(hops)) as pool:
        writer = csv.writer(pf)

        def emit(evs):
            nonlocal n_events
            for e in evs:
                ef.write(json.dumps(e) + "\n")
                n_events += 1
                if on_event:
                    on_event(e)

        try:
            while end is None or time.monotonic() < end:
                cycle = time.monotonic()
                at = _now()
                results = list(pool.map(ping_once, hops.values()))
                for (hop, host), ms in zip(hops.items(), results):
                    writer.writerow([at.isoformat(timespec="seconds"), hop, host, "" if ms is None else ms])
                    emit(tracker.feed(hop, host, at, ms))
                time.sleep(max(0.0, interval - (time.monotonic() - cycle)))
        except KeyboardInterrupt:
            pass
        finally:
            emit(tracker.flush(hops, _now()))
    return n_events


def _parse_time(s: str) -> datetime:
    return datetime.fromisoformat(s)


def summarise(out_dir: str | Path, since: datetime | None = None, until: datetime | None = None) -> dict:
    """Per-hop loss/latency plus the events inside an optional time window."""
    out = Path(out_dir)
    stats: dict[str, dict] = {}
    first = last = None
    pings = out / "pings.csv"
    if pings.exists():
        with open(pings, newline="", encoding="utf-8") as f:
            for row in csv.reader(f):
                if len(row) != 4:
                    continue
                t = _parse_time(row[0])
                if (since and t < since) or (until and t > until):
                    continue
                first = first or t
                last = t
                s = stats.setdefault(row[1], {"host": row[2], "sent": 0, "lat": []})
                s["sent"] += 1
                if row[3]:
                    s["lat"].append(float(row[3]))
    hops = {}
    for hop, s in stats.items():
        lat = sorted(s["lat"])
        hops[hop] = {
            "host": s["host"], "sent": s["sent"],
            "loss_pct": round(100 * (s["sent"] - len(lat)) / s["sent"], 2) if s["sent"] else 0.0,
            "median_ms": statistics.median(lat) if lat else None,
            # nearest-rank percentile
            "p95_ms": lat[math.ceil(0.95 * len(lat)) - 1] if lat else None,
            "max_ms": lat[-1] if lat else None,
        }
    events = []
    ev_path = out / "events.jsonl"
    if ev_path.exists():
        for line in ev_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            e = json.loads(line)
            start = _parse_time(e["time"])
            end = start + timedelta(seconds=e.get("duration_s", 0))
            # keep anything that overlaps the window, not just what starts in it
            if (since and end < since) or (until and start > until):
                continue
            events.append(e)
    return {"from": first.isoformat(timespec="seconds") if first else None,
            "to": last.isoformat(timespec="seconds") if last else None,
            "hops": hops, "events": events, "verdict": verdict(list(hops), events)}


def verdict(hop_order: list[str], events: list[dict]) -> str:
    """Name the layer: a drop that hits the first hop is local; one that
    only hits later hops is upstream of it."""
    drops = [e for e in events if e["kind"] == "DROP"]
    if not drops:
        return "no dropouts"
    if "gateway" not in hop_order:
        return f"{len(drops)} drop(s); no gateway hop monitored, so local vs upstream can't be told apart"
    first_hop = "gateway"

    def span(e):
        s = _parse_time(e["time"]).timestamp()
        return s, s + e["duration_s"]

    local_drops = [e for e in drops if e["hop"] == first_hop]
    windows = [(s - 2, t + 2) for s, t in map(span, local_drops)]
    # An upstream hop always drops along with the gateway, so an upstream drop
    # only counts if it isn't wholly inside a gateway drop.
    upstream = sum(1 for e in drops if e["hop"] != first_hop
                   and not any(a <= span(e)[0] and span(e)[1] <= b for a, b in windows))
    local = len(local_drops)
    if local and not upstream:
        return f"{local} drop(s), all at {first_hop}: local network/Wi-Fi"
    if upstream and not local:
        return f"{upstream} drop(s), none at {first_hop}: upstream of {first_hop} (router/WAN/ISP)"
    return f"{local} drop(s) at {first_hop} and {upstream} upstream: check local network first"
