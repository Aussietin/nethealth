from __future__ import annotations

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import click
from rich import box
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.table import Table

from nethealth import checks
from nethealth import report as report_mod
from nethealth.checks.dns import dns_check
from nethealth.checks.http import http_check
from nethealth.checks.packet_sniffer import packet_sniffer_check
from nethealth.checks.ping import ping_check
from nethealth.checks.ping_monitor import monitor_ping
from nethealth.checks.port import port_check
from nethealth.checks.traceroute import traceroute_check
from nethealth.formatting import LABELS, detail, fmt_dns, fmt_duration, fmt_http, fmt_ping

console = Console()


def _fmt_status(status: str) -> str:
    return "[green]✅  OK[/green]" if status == "ok" else "[red]❌  FAIL[/red]"


def _save_history(target: str, results: dict, fmt: str):
    if fmt == "json":
        return report_mod.record_check(target, results)
    return report_mod.record_check_csv(target, results, report_mod.HISTORY_PATH.with_suffix(".csv"))


# ---------------------------------------------------------------------------
# CLI root
# ---------------------------------------------------------------------------

@click.group(invoke_without_command=True)
@click.option("--log", "log_file", default=None, metavar="FILE",
              help="Write a rotating log to FILE (e.g. ~/.nethealth/nethealth.log).")
@click.pass_context
def cli(ctx, log_file):
    """Network health diagnostics.

    Run `nethealth` on its own for a plain-language check of whether your
    internet is working. Use the subcommands below for detail.
    """
    ctx.ensure_object(dict)
    if log_file:
        from nethealth.logger import setup_file_log
        setup_file_log(log_file)
        ctx.obj["log_file"] = log_file

    if ctx.invoked_subcommand is None:
        ctx.invoke(status)


@cli.command("help", hidden=True)
@click.argument("command", required=False)
@click.pass_context
def help_command(ctx, command):
    """Show help for a command."""
    if command:
        cmd = cli.get_command(ctx, command)
        if cmd is None:
            click.echo(f"Error: no such command '{command}'.")
            ctx.exit(1)
        click.echo(cmd.get_help(ctx))
    else:
        click.echo(cli.get_help(ctx))


# ---------------------------------------------------------------------------
# check — parallel, multi-target
# ---------------------------------------------------------------------------

def _print_check_table(target: str, results: dict) -> int:
    """Render the results table for one target; return number of passed checks."""
    table = Table(box=box.SIMPLE_HEAD, show_header=True, header_style="bold cyan", pad_edge=False)
    table.add_column("Check",  style="bold", width=14)
    table.add_column("Status", width=12)
    table.add_column("Detail", style="dim")

    passed = 0
    for name, result in results.items():
        if result["status"] == "ok":
            passed += 1
        table.add_row(LABELS[name], _fmt_status(result["status"]), detail(name, result))

    total = len(results)
    color = "green" if passed == total else ("yellow" if passed > 0 else "red")
    icon  = "✅" if passed == total else ("⚠️ " if passed > 0 else "❌")

    console.print()
    console.print(Panel(f"[bold]🔎  {target}[/bold]", expand=False))
    console.print(table)
    console.print(f"  [{color}]{icon}  {passed}/{total} checks passed[/{color}]")

    from nethealth.diagnose import diagnose
    verdict = diagnose(
        dns=results["dns"], ping=results["ping"], http=results["http"], target=target,
    )
    vcolor = {"ok": "green", "warn": "yellow", "down": "red"}[verdict.severity]
    console.print(f"  [{vcolor}]{verdict.headline}[/{vcolor}]\n")
    return passed


@cli.command()
@click.argument("targets", nargs=-1, required=True)
@click.option("--skip-traceroute", is_flag=True, help="Skip the (potentially slow) traceroute check")
@click.option("--json", "output_json", is_flag=True, help="Output raw JSON (script-friendly)")
@click.option("--save", type=click.Choice(["json", "csv"]), default=None, help="Append results to ~/.nethealth/history.{json,csv}")
def check(targets, skip_traceroute, output_json, save):
    """Run full network health check suite against one or more TARGETs.

    All checks (DNS, ping, HTTP, port, traceroute) run in parallel per target.
    Multiple targets are also checked concurrently.

    \b
    Examples:
      nethealth check google.com
      nethealth check google.com 1.1.1.1 mysite.example.com
      nethealth check google.com --json
      nethealth check google.com --save json
    """
    from nethealth.logger import get_logger
    log = get_logger(__name__)

    names = [n for n in checks.CLI_CHECKS if not (skip_traceroute and n == "traceroute")]
    # run_target_checks isolates each check's exceptions, so a per-target
    # future can't raise -- no fallback result needed here.
    with ThreadPoolExecutor(max_workers=min(len(targets), 8)) as pool:
        futures = {t: pool.submit(checks.run_target_checks, t, names) for t in targets}
        all_results = {t: f.result() for t, f in futures.items()}

    if output_json:
        click.echo(json.dumps(
            {"timestamp": datetime.now().isoformat(), "targets": all_results},
            indent=2,
        ))
        return

    for tgt in targets:
        results = all_results[tgt]
        _print_check_table(tgt, results)
        log.info("check completed target=%s dns=%s ping=%s http=%s",
                 tgt, results["dns"]["status"], results["ping"]["status"], results["http"]["status"])
        if save:
            path = _save_history(tgt, results, save)
            console.print(f"  [dim]Saved → {path}[/dim]\n")


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("target", required=False)
@click.option("--json", "output_json", is_flag=True, help="Output raw JSON")
def status(target, output_json):
    """Plain-language answer to 'is my internet working?' (this is the default)."""
    from nethealth.checks.gateway import gateway_check
    from nethealth.diagnose import diagnose

    if not target:
        try:
            from nethealth import config as _cfg
            targets = _cfg.defaults().get("targets") or []
            target = targets[0] if targets else "google.com"
        except Exception:
            target = "google.com"

    if not output_json:
        console.print(f"\n  [dim]Checking your connection (via {target})…[/dim]")

    # Gateway and the per-target checks are independent -- run them together
    # so the default command costs one slowest-check, not the sum of four.
    with ThreadPoolExecutor(max_workers=1) as pool:
        gw_future = pool.submit(gateway_check)
        r = checks.run_target_checks(target, ("dns", "ping", "http"))
        gw = gw_future.result()

    result = diagnose(gateway=gw, dns=r["dns"], ping=r["ping"], http=r["http"], target=target)

    if output_json:
        click.echo(json.dumps({
            "severity": result.severity,
            "headline": result.headline,
            "details": result.details,
            "suggestions": result.suggestions,
            "target": target,
        }, indent=2))
        return

    icon, color = {
        "ok":   ("✅", "green"),
        "warn": ("⚠️ ", "yellow"),
        "down": ("❌", "red"),
    }[result.severity]

    body = f"[bold]{icon}  {result.headline}[/bold]"
    for line in result.details:
        body += f"\n[dim]{line}[/dim]"
    if result.suggestions:
        body += "\n"
        for s in result.suggestions:
            body += f"\n  • {s}"

    console.print()
    console.print(Panel(body, border_style=color, expand=False))
    console.print(f"  [dim]Full technical detail:  nethealth check {target}[/dim]\n")


# ---------------------------------------------------------------------------
# Individual check subcommands
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("target")
@click.option("--resolver", default=None, metavar="IP",
              help="DNS server IP to query instead of the system resolver (e.g. 8.8.8.8).")
def dns(target, resolver):
    """DNS resolution check.

    \b
    Examples:
      nethealth dns google.com
      nethealth dns google.com --resolver 8.8.8.8
      nethealth dns google.com --resolver 1.1.1.1
    """
    result = dns_check(target, resolver_addr=resolver)
    icon = "✅" if result["status"] == "ok" else "❌"
    resolver_tag = f"  [dim](via {resolver})[/dim]" if resolver else ""
    console.print(f"{icon} [bold]DNS[/bold]  {target}  —  {fmt_dns(result)}{resolver_tag}")


@cli.command()
@click.argument("target")
def ping(target):
    """ICMP ping check"""
    result = ping_check(target)
    icon = "✅" if result["status"] == "ok" else "❌"
    console.print(f"{icon} [bold]Ping[/bold]  {target}  —  {fmt_ping(result)}")


@cli.command()
@click.argument("target")
@click.option("--head", "use_head", is_flag=True,
              help="Use HEAD instead of GET (faster for large resources).")
@click.option("--header", "extra_headers", multiple=True, metavar="KEY:VALUE",
              help="Extra request header(s). Repeatable. Example: --header 'Authorization:Bearer TOKEN'")
def http(target, use_head, extra_headers):
    """HTTP/HTTPS connectivity check.

    \b
    Examples:
      nethealth http example.com
      nethealth http example.com --head
      nethealth http api.example.com --header 'Authorization:Bearer mytoken'
      nethealth http example.com --head --header 'X-Custom:value'
    """
    method = "HEAD" if use_head else "GET"
    headers: dict = {}
    for hdr in extra_headers:
        if ":" in hdr:
            k, _, v = hdr.partition(":")
            headers[k.strip()] = v.strip()
        else:
            console.print(f"  [yellow]Warning: ignoring malformed header {hdr!r} (expected KEY:VALUE)[/yellow]")

    result = http_check(target, method=method, headers=headers or None)
    icon = "✅" if result["status"] == "ok" else "❌"
    console.print(f"{icon} [bold]HTTP[/bold]  {target}  —  {fmt_http(result)}")


@cli.command()
@click.argument("target")
@click.option("--max-hops", default=30, help="Maximum number of hops")
def traceroute(target, max_hops):
    """Run a traceroute to a target"""
    console.print(f"\n🚀 Traceroute to [bold]{target}[/bold] ({max_hops} hops max)\n")
    result = traceroute_check(target, max_hops=max_hops)
    if result["status"] == "ok":
        table = Table(box=box.SIMPLE, show_header=True, header_style="dim", pad_edge=False)
        table.add_column("Hop",     width=4)
        table.add_column("Address", width=30)
        table.add_column("Latency", width=10)
        for hop in result["hops"]:
            latency = f"{hop['latency']} ms" if hop["latency"] is not None else "[dim]*[/dim]"
            table.add_row(str(hop["hop"]), hop["address"], latency)
        method = result.get("method", "system")
        console.print(f"[dim]method: {method}[/dim]\n")
        console.print(table)
    else:
        console.print(f"[red]❌ Fail:[/red] {result['error']}")


@cli.command()
@click.argument("target")
@click.option("--ports", default="22,80,443,8080", help="Comma-separated ports to check")
def port(target, ports):
    """Check TCP port reachability"""
    port_list = [int(p.strip()) for p in ports.split(",")]
    console.print(f"\n🔌 Checking ports [bold]{ports}[/bold] on [bold]{target}[/bold]\n")
    result = port_check(target, ports=port_list)
    for r in result["results"]:
        icon = "✅" if r["status"] == "open" else "❌"
        console.print(f"  {icon} Port [bold]{r['port']}[/bold]: {r['status'].upper()}")
    console.print()


@cli.command("security")
@click.argument("target")
@click.option("--ports", default=None, help="Comma-separated ports to audit (defaults to a defensive baseline).")
@click.option("--extended", is_flag=True, help="Include common mail, web, monitoring, and development-service ports.")
@click.option("--timeout", default=2, show_default=True, type=click.IntRange(1, 30), help="Per-port connection timeout in seconds.")
@click.option("--learn", is_flag=True, help="Explain what the audit checks and how to interpret it.")
@click.option("--json", "output_json", is_flag=True, help="Output raw JSON (script-friendly).")
def security(target, ports, extended, timeout, learn, output_json):
    """Read-only exposure audit for a host you are authorised to assess.

    Checks a small set of common remote-access and database ports, then
    inspects TLS expiry and HTTPS response headers when port 443 is open.
    It does not exploit services, authenticate, or change the target.
    """
    from nethealth.checks.security import DEFAULT_PORTS, EXTENDED_PORTS, LEARNING_GUIDE, security_audit

    try:
        port_list = [int(value.strip()) for value in ports.split(",")] if ports else (EXTENDED_PORTS if extended else DEFAULT_PORTS)
    except ValueError:
        raise click.BadParameter("ports must be comma-separated integers", param_hint="--ports")
    if any(port < 1 or port > 65535 for port in port_list):
        raise click.BadParameter("ports must be between 1 and 65535", param_hint="--ports")

    result = security_audit(target, ports=port_list, timeout=timeout)
    if learn:
        result["guide"] = LEARNING_GUIDE
    if output_json:
        click.echo(json.dumps(result, indent=2))
        return

    findings = result["findings"]
    color = "yellow" if result["status"] == "warn" else "green"
    icon = "⚠️" if result["status"] == "warn" else "✅"
    open_ports = [str(item["port"]) for item in result["ports"] if item["status"] == "open"]
    console.print()
    console.print(Panel(
        f"[bold]{icon}  Security exposure audit: {target}[/bold]\n"
        f"[dim]Reachable checked ports: {', '.join(open_ports) or 'none'} · "
        f"{result['summary']['warn']} review item(s), {result['summary']['info']} note(s)[/dim]",
        border_style=color, expand=False,
    ))
    if learn:
        guide = "\n\n".join(
            f"[bold]{item['topic']}[/bold]\n{item['meaning']}\n[cyan]Ask:[/cyan] {item['question']}"
            for item in LEARNING_GUIDE
        )
        console.print(Panel(guide, title="How to read this audit", border_style="cyan", expand=False))
    if findings:
        for finding in findings:
            style = "yellow" if finding["severity"] == "warn" else "dim"
            console.print(f"  [{style}]• {finding['title']}[/{style}]")
            console.print(f"    [dim]Why:[/dim] {finding['why']}")
            console.print(f"    [dim]Next step:[/dim] {finding['action']}")
    else:
        console.print("  [green]No issues found in this limited, read-only baseline.[/green]")
    console.print("  [dim]An open port is not proof of a vulnerability; review intended access and firewall rules.[/dim]\n")


@cli.command()
@click.option("--interface", default="any", show_default=True, help="Interface to sniff (Linux)")
@click.option("--count",     default=6,     show_default=True, type=int, help="Number of packets to capture")
@click.option("--timeout",   default=10,    show_default=True, type=int, help="Seconds to wait for packets")
def sniffer(interface, count, timeout):
    """Capture raw packets and parse Ethernet/IP/TCP/UDP/ICMP headers."""
    console.print(f"\n🕵️  Listening on [bold]{interface}[/bold] for up to [bold]{count}[/bold] packets ({timeout}s timeout)...\n")
    result = packet_sniffer_check(interface=interface, packet_count=count, timeout=timeout)
    if result["status"] != "ok":
        console.print(f"[red]❌ {result['name']} failed —[/red] {result.get('error', 'Unknown error')}")
        return

    console.print(f"[green]✅ Captured {result['packet_count']} packets from {result['interface']}[/green]\n")
    for index, packet in enumerate(result["packets"], start=1):
        eth = packet["eth"]
        console.print(f"[bold cyan]Packet {index}:[/bold cyan] {eth['src_mac']} → {eth['dest_mac']}  ether_type=0x{eth['ether_type']:04x}")
        if packet["ipv4"]:
            ip = packet["ipv4"]
            console.print(f"  [dim]IPv4[/dim]  {ip['src']} → {ip['dest']}  proto={ip['protocol']}  ttl={ip['ttl']}")
            if packet["transport"]:
                t = packet["transport"]
                if t.get("protocol") == "TCP":
                    console.print(f"  [dim]TCP[/dim]   {t['src_port']} → {t['dest_port']}  flags={t['flags']}")
                elif t.get("protocol") == "UDP":
                    console.print(f"  [dim]UDP[/dim]   {t['src_port']} → {t['dest_port']}")
                elif t.get("protocol") == "ICMP":
                    console.print(f"  [dim]ICMP[/dim]  type={t['type']}  code={t['code']}")
        else:
            console.print("  [dim]Non-IPv4 payload[/dim]")
        console.print()


# ---------------------------------------------------------------------------
# monitor group
# ---------------------------------------------------------------------------

@cli.group()
def monitor():
    """Long-running network monitors"""
    pass


@monitor.command("ping")
@click.option("--targets",  required=True,             help="Comma-separated hosts to monitor (e.g. 192.168.1.1,1.1.1.1,google.com)")
@click.option("--interval", default=1,   show_default=True, type=int, help="Seconds between pings")
@click.option("--duration", default=300, show_default=True, type=int, help="Total runtime in seconds")
@click.option("--log-dir",  default="nethealth-logs",  show_default=True, help="Directory to write ping logs")
def monitor_ping_cmd(targets, interval, duration, log_dir):
    """Run a long-running, multi-target ping monitor and log results."""
    target_list = [t.strip() for t in targets.split(",")]
    console.print("📡 [bold]Starting ping monitor[/bold]")
    console.print(f"  Targets : [cyan]{', '.join(target_list)}[/cyan]")
    console.print(f"  Interval: {interval}s")
    console.print(f"  Duration: {duration}s")
    console.print(f"  Logs    : [dim]{log_dir}/[/dim]\n")

    completed = monitor_ping(targets=target_list, interval=interval, duration=duration, log_dir=log_dir)

    if completed:
        console.print("\n[green]✅ Statistics collection complete.[/green]")
    else:
        console.print("\n[yellow]🛑 Session ended early by user.[/yellow]")


DEFAULT_DROPOUT_DIR = os.path.join(os.path.expanduser("~"), ".nethealth", "dropouts")


def _parse_clock(value: str | None) -> datetime | None:
    """Accept HH:MM (today) or a full ISO timestamp."""
    if not value:
        return None
    try:
        if len(value) <= 5 and ":" in value:
            hh, mm = value.split(":")
            return datetime.now().astimezone().replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.astimezone()
    except ValueError as exc:
        raise click.BadParameter(f"expected HH:MM or ISO time, got {value!r}") from exc


@monitor.command("dropouts")
@click.option("--hop", "hops", multiple=True, metavar="NAME=HOST",
              help="Extra hop after the gateway, e.g. --hop router=192.168.1.1 (repeatable)")
@click.option("--no-anchors", is_flag=True, help="Don't add 1.1.1.1 / 8.8.8.8")
@click.option("--interval", default=1.0, show_default=True, type=float, help="Seconds between ping rounds")
@click.option("--duration", default=None, type=int, help="Stop after N seconds (default: run until Ctrl-C)")
@click.option("--min-drop", default=2.0, show_default=True, type=float, help="Seconds of no reply that count as a DROP")
@click.option("--slow-ms", default=300.0, show_default=True, type=float, help="RTT that counts as SLOW")
@click.option("--out", "out_dir", default=DEFAULT_DROPOUT_DIR, show_default=True, help="Directory for pings.csv / events.jsonl")
def monitor_dropouts_cmd(hops, no_anchors, interval, duration, min_drop, slow_ms, out_dir):
    """Ping every hop each second and log DROP/SLOW events per hop.

    Run it through the bad patch, then `nethealth monitor dropouts-report`
    tells you whether drops start at the gateway (local Wi-Fi/LAN) or only
    further out (router/ISP)."""
    from nethealth.checks.dropouts import build_hops, monitor_dropouts

    hop_map = build_hops(list(hops), anchors=not no_anchors)
    if not hop_map:
        raise click.UsageError("No hops: no default gateway found and none given with --hop.")
    console.print("📡 [bold]Dropout monitor[/bold] — Ctrl-C to stop")
    for name, host in hop_map.items():
        console.print(f"  {name:12} [cyan]{host}[/cyan]")
    console.print(f"  Logging to [dim]{out_dir}/[/dim]\n")

    def show(e):
        if e["kind"] == "DROP":
            console.print(f"[red]DROP[/red] {e['time']}  {e['hop']} ({e['host']})  {e['duration_s']}s")
        else:
            console.print(f"[yellow]SLOW[/yellow] {e['time']}  {e['hop']}  {e['ms']} ms")

    n = monitor_dropouts(hop_map, out_dir, interval=interval, duration=duration,
                         min_drop_s=min_drop, slow_ms=slow_ms, on_event=show)
    console.print(f"\n{n} event(s) logged. Summary: [bold]nethealth monitor dropouts-report --out {out_dir}[/bold]")


@monitor.command("dropouts-report")
@click.option("--out", "out_dir", default=DEFAULT_DROPOUT_DIR, show_default=True, help="Directory written by `monitor dropouts`")
@click.option("--since", default=None, metavar="HH:MM|ISO", help="Window start (HH:MM = today)")
@click.option("--until", default=None, metavar="HH:MM|ISO", help="Window end")
@click.option("--json", "output_json", is_flag=True, help="Output raw JSON")
def dropouts_report_cmd(out_dir, since, until, output_json):
    """Per-hop loss/latency and dropout events, optionally for a time window."""
    from nethealth.checks.dropouts import summarise

    s = summarise(out_dir, _parse_clock(since), _parse_clock(until))
    if output_json:
        click.echo(json.dumps(s, indent=2))
        return
    if not s["hops"]:
        console.print(f"[yellow]No samples in {out_dir} for that window.[/yellow]")
        return
    table = Table(title=f"Dropouts {s['from']} → {s['to']}", box=box.SIMPLE)
    for col in ("Hop", "Host", "Sent", "Loss %", "Median ms", "p95 ms", "Max ms"):
        table.add_column(col)
    for hop, h in s["hops"].items():
        loss_style = "green" if h["loss_pct"] == 0 else ("yellow" if h["loss_pct"] < 1 else "red")
        table.add_row(hop, h["host"], str(h["sent"]), f"[{loss_style}]{h['loss_pct']}[/{loss_style}]",
                      *(str(h[k]) if h[k] is not None else "-" for k in ("median_ms", "p95_ms", "max_ms")))
    console.print(table)
    drops = [e for e in s["events"] if e["kind"] == "DROP"]
    slows = [e for e in s["events"] if e["kind"] == "SLOW"]
    console.print(f"[bold]Verdict:[/bold] {s['verdict']}  ({len(drops)} drop, {len(slows)} slow events)")
    for e in drops:
        tag = " (ongoing at stop)" if e.get("ongoing") else ""
        console.print(f"  [red]DROP[/red] {e['time']}  {e['hop']:12} {e['duration_s']}s{tag}")


# ---------------------------------------------------------------------------
# starlink
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--dish", default="192.168.100.1:9200", show_default=True, help="Dish gRPC address")
@click.option("--poll", default=None, type=int, metavar="SECONDS",
              help="Keep running and save a dump every N seconds (the dish only keeps ~15 min of per-second data)")
@click.option("--out", "out_dir", default=os.path.join(os.path.expanduser("~"), ".nethealth", "starlink"),
              show_default=True, help="Where --poll / --save write dish-*.json")
@click.option("--save", is_flag=True, help="Save this one dump to --out as well")
@click.option("--json", "output_json", is_flag=True, help="Output raw JSON summary")
def starlink(dish, poll, out_dir, save, output_json):
    """Starlink dish status, outage log and recent drop runs (needs nethealth[starlink])."""
    from nethealth.checks import starlink as sl

    host, _, port = dish.partition(":")
    try:
        import starlink_grpc  # noqa: F401
    except ImportError:
        raise click.ClickException("starlink-grpc-core not installed: pip install 'nethealth[starlink]'")

    if poll:
        console.print(f"🛰  Polling dish every {poll}s → [dim]{out_dir}/[/dim]  (Ctrl-C to stop)")
        try:
            while True:
                if sl.reachable(host, int(port or 9200)):
                    try:
                        path = sl.save_dump(sl.fetch(dish), out_dir)
                        console.print(f"  {datetime.now():%H:%M:%S} saved {path.name}")
                    except Exception as exc:  # dish hiccup: log and keep polling
                        console.print(f"  {datetime.now():%H:%M:%S} [red]error[/red] {exc}")
                else:
                    console.print(f"  {datetime.now():%H:%M:%S} [dim]dish not reachable[/dim]")
                time.sleep(poll)
        except KeyboardInterrupt:
            return

    if not sl.reachable(host, int(port or 9200)):
        raise click.ClickException(f"Dish not reachable at {dish} (are you on the Starlink network?)")
    dump = sl.fetch(dish)
    if save:
        sl.save_dump(dump, out_dir)
    h, cap = dump["history"], dump["captured_epoch"]
    summary = {
        "status": sl.summarise_status(dump["status"]),
        "events": sl.decode_events(h),
        "outages": sl.decode_outages(h),
        "drop_runs": sl.drop_runs(h, cap),
        "samples": dict(zip(("from", "to", "seconds"), sl.sample_window(h, cap))),
    }
    if output_json:
        click.echo(json.dumps(summary, indent=2))
        return
    st = summary["status"]
    console.print(f"\n🛰  [bold]Starlink dish[/bold] {st['hardware']} · fw {st['software']}")
    console.print(f"  Uptime {fmt_duration(st['uptime_s'])} · latency {st['pop_ping_latency_ms']} ms · "
                  f"obstructed {100 * st['fraction_obstructed']:.2f}% · alerts: {', '.join(st['alerts']) or 'none'}")
    console.print(f"  Plan {st['class_of_service']} · restriction {st['bandwidth_restricted']} · {st['disablement']}")
    if summary["events"]:
        table = Table(title="Dish event log", box=box.SIMPLE)
        for col in ("Start", "Seconds", "Reason"):
            table.add_column(col)
        for e in summary["events"]:
            table.add_row(e["time"], str(e["duration_s"]), e["reason"])
        console.print(table)
    smp = summary["samples"]
    console.print(f"  Per-second samples {smp['from']} → {smp['to']}: "
                  f"{len(summary['drop_runs'])} drop run(s) ≥2 s")
    for r in summary["drop_runs"]:
        console.print(f"    [red]{r['time']}[/red] {r['duration_s']}s")


@monitor.command("http")
@click.argument("targets", nargs=-1, required=True, metavar="TARGET...")
@click.option("--interval", default=30, show_default=True, type=int, help="Seconds between checks")
def monitor_http_cmd(targets, interval):
    """Long-running HTTP uptime monitor. Ctrl+C to stop and print a summary."""
    stats = {
        t: {"total": 0, "ok": 0, "last_status": None, "last_code": None,
            "last_ms": None, "last_checked": None, "down_since": None, "downtime_s": 0}
        for t in targets
    }

    def _make_table() -> Table:
        now = datetime.now()
        tbl = Table(box=box.SIMPLE_HEAD, show_header=True, header_style="bold cyan", pad_edge=False)
        tbl.add_column("Target",        width=26)
        tbl.add_column("Status",        width=8)
        tbl.add_column("Code",          width=6)
        tbl.add_column("Uptime%",       width=9)
        tbl.add_column("Downtime",      width=10)
        tbl.add_column("Last checked",  width=10)
        for t, s in stats.items():
            uptime = (s["ok"] / s["total"] * 100) if s["total"] else 100.0
            uc = "green" if uptime == 100 else ("yellow" if uptime >= 95 else "red")
            st = s["last_status"]
            status_str = ("[green]UP[/green]"   if st == "ok"
                          else "[red]DOWN[/red]" if st == "fail"
                          else "[dim]—[/dim]")
            total_down = s["downtime_s"]
            if s["down_since"] is not None:
                total_down += int((now - s["down_since"]).total_seconds())
            tbl.add_row(
                t, status_str,
                str(s["last_code"]) if s["last_code"] else "—",
                f"[{uc}]{uptime:.1f}%[/{uc}]",
                fmt_duration(total_down) if total_down else "—",
                s["last_checked"].strftime("%H:%M:%S") if s["last_checked"] else "—",
            )
        return tbl

    console.print(f"\n  [bold]HTTP monitor[/bold]  {len(targets)} target(s) · every {interval}s · Ctrl+C to stop\n")

    pool = ThreadPoolExecutor(max_workers=min(len(targets), 8))
    try:
        with Live(_make_table(), refresh_per_second=1, console=console) as live:
            while True:
                _monitor_http_cycle(pool, targets, stats)
                live.update(_make_table())
                time.sleep(interval)
    except KeyboardInterrupt:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    _print_monitor_summary(stats)


def _monitor_http_cycle(pool, targets, stats) -> None:
    """Check every target concurrently (one slow host no longer delays the
    rest of the cycle) and fold the results into ``stats``."""
    for t, r in zip(targets, pool.map(http_check, targets)):
        s = stats[t]
        now = datetime.now()
        s["total"] += 1
        s["last_checked"] = now
        s["last_status"] = r["status"]
        s["last_code"] = r.get("code")
        s["last_ms"] = r.get("latency")
        if r["status"] == "ok":
            s["ok"] += 1
            if s["down_since"] is not None:
                s["downtime_s"] += int((now - s["down_since"]).total_seconds())
                s["down_since"] = None
        elif s["down_since"] is None:
            s["down_since"] = now


def _print_monitor_summary(stats: dict) -> None:
    console.print("\n[bold]Session summary[/bold]\n")
    now = datetime.now()
    for t, s in stats.items():
        uptime = (s["ok"] / s["total"] * 100) if s["total"] else 100.0
        color = "green" if uptime == 100 else ("yellow" if uptime >= 95 else "red")
        # Include an outage still in progress at Ctrl+C -- the live table
        # counted it but the old summary dropped it.
        total_down = s["downtime_s"]
        if s["down_since"] is not None:
            total_down += int((now - s["down_since"]).total_seconds())
        down_str = f"  downtime {fmt_duration(total_down)}" if total_down else ""
        console.print(f"  [bold]{t}[/bold]  [{color}]{uptime:.1f}% uptime[/{color}]  "
                      f"({s['ok']}/{s['total']} checks){down_str}")
    console.print()


# ---------------------------------------------------------------------------
# tui / speed / wifi / gateway / ip / ssl
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("targets", nargs=-1, metavar="[TARGET]...")
@click.option("--interval", default=None, type=int, help="Override refresh interval (seconds)")
def tui(targets, interval):
    """Live network health monitor (Textual TUI). Defaults come from ~/.nethealth/config.toml."""
    from nethealth.tui import run_tui

    run_tui(targets=list(targets) or None, refresh_interval=interval)


@cli.command()
@click.option("--size", default=10, show_default=True, type=int, help="Download size in MB (10 or 25 recommended)")
@click.option("--json", "output_json", is_flag=True, help="Output raw JSON")
def speed(size, output_json):
    """Download speed test via Cloudflare."""
    from nethealth.checks.speed import speed_check

    if not output_json:
        console.print(f"\n⚡ [bold]Speed test[/bold] — downloading {size} MB from Cloudflare...\n")

    result = speed_check(size_mb=size)

    if output_json:
        click.echo(json.dumps(result, indent=2))
        return

    if result["status"] == "ok":
        mbps = result["mbps"]
        latency = result.get("latency_ms")
        elapsed = result["elapsed_s"]
        color = "green" if mbps >= 50 else ("yellow" if mbps >= 10 else "red")
        console.print(f"  [{color}]⬇  {mbps:.1f} Mbps[/{color}]")
        if latency is not None:
            console.print(f"  [dim]Latency to first byte: {latency:.0f} ms[/dim]")
        console.print(f"  [dim]Downloaded {result['bytes'] / 1_000_000:.1f} MB in {elapsed:.1f} s[/dim]\n")
    else:
        console.print(f"  [red]❌ Speed test failed:[/red] {result.get('error', 'unknown error')}\n")


@cli.command()
def wifi():
    """Show WiFi interface, SSID, signal strength, and band."""
    from nethealth.checks.wifi import wifi_check

    result = wifi_check()

    if result["status"] != "ok":
        console.print(f"\n[red]❌ WiFi:[/red] {result.get('error', 'unknown error')}\n")
        return

    console.print()
    if not result.get("connected"):
        note = result.get("note", "Not connected")
        ifaces = result.get("interfaces", [])
        console.print(f"  [yellow]⚠  WiFi:[/yellow] {note}")
        if ifaces:
            console.print(f"  [dim]Interfaces: {', '.join(ifaces)}[/dim]")
        console.print()
        return

    iface = result.get("interface", "?")
    ssid = result.get("ssid", "?")
    dbm = result.get("signal_dbm")
    quality = result.get("signal_quality", "?")
    band = result.get("band", "?")
    tx = result.get("tx_mbps")

    sig_color = {"excellent": "green", "good": "green", "fair": "yellow", "poor": "red"}.get(quality, "white")

    console.print(f"  📶 [bold]{ssid}[/bold]  [dim]({iface})[/dim]")
    if dbm is not None:
        console.print(f"  Signal : [{sig_color}]{dbm:.0f} dBm — {quality}[/{sig_color}]")
    console.print(f"  Band   : {band}")
    if tx:
        console.print(f"  TX rate: {tx:.0f} Mbps")
    console.print()


@cli.command()
def gateway():
    """Ping the default gateway -- first-hop reachability, before DNS/HTTP."""
    from nethealth.checks.gateway import gateway_check

    result = gateway_check()

    if result["status"] != "ok":
        console.print(f"\n[red]❌ Gateway:[/red] {result.get('error', 'unreachable')}\n")
        return

    gw = result["gateway"]
    avg = result.get("avg_ms")
    avg_s = f"{avg:.1f} ms" if avg is not None else "?"
    console.print(f"\n  🌐 Gateway: [bold]{gw}[/bold]  [green]{avg_s}[/green]\n")


@cli.command()
@click.option("--json", "output_json", is_flag=True, help="Output raw JSON")
def ip(output_json):
    """Show your current public/external IP address."""
    from nethealth.checks.public_ip import public_ip_check

    result = public_ip_check()

    if output_json:
        click.echo(json.dumps(result, indent=2))
        return

    if result["status"] != "ok":
        console.print(f"\n[red]❌ Public IP:[/red] {result.get('error', 'unknown error')}\n")
        return

    console.print(f"\n  🌍 Public IP: [bold]{result['ip']}[/bold]\n")


@cli.command()
@click.argument("host")
@click.option("--port", default=443, show_default=True, type=int, help="Port to check")
@click.option("--json", "output_json", is_flag=True, help="Output raw JSON")
def ssl(host, port, output_json):
    """Check TLS certificate validity and expiry for a host."""
    from nethealth.checks.ssl import ssl_check

    result = ssl_check(host, port=port)

    if output_json:
        click.echo(json.dumps(result, indent=2))
        return

    if result["status"] == "fail":
        console.print(f"\n  [red]❌ SSL FAIL[/red]  {host}:{port}  —  {result.get('error', 'unknown')}\n")
        return

    days = result["days_left"]
    if days > 30:
        color, icon = "green", "✅"
    elif days > 7:
        color, icon = "yellow", "⚠ "
    else:
        color, icon = "red", "❌"

    console.print()
    console.print(f"  {icon} [bold]{host}[/bold]:{port}")
    console.print(f"  Expires  : [{color}]{result['expires']}  ({days} days)[/{color}]")
    console.print(f"  Subject  : {result['subject_cn']}")
    console.print(f"  Issuer   : {result['issuer_o']}")
    if result.get("sans"):
        console.print(f"  SANs     : [dim]{', '.join(result['sans'][:3])}{'…' if len(result['sans']) > 3 else ''}[/dim]")
    console.print()


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--target", default=None, help="Filter by target hostname/IP")
@click.option("--last", default=None, type=int, help="Only use the last N check runs")
@click.option("--json", "output_json", is_flag=True, help="Output raw JSON")
def report(target, last, output_json):
    """Summary report from saved check history (~/.nethealth/history.json)."""
    from nethealth.report import generate_report

    data = generate_report(target=target, last=last)

    if output_json:
        click.echo(json.dumps(data, indent=2))
        return

    if data["status"] == "empty":
        console.print(f"\n[yellow]⚠  {data['message']}[/yellow]\n")
        return

    dr = data["date_range"]
    console.print(f"\n[bold cyan]📊  nethealth report[/bold cyan]  [dim]{dr[0]} → {dr[1]}[/dim]  ({data['entries_total']} runs)\n")

    for tgt, check_stats in data["per_target"].items():
        console.print(f"[bold]{tgt}[/bold]")
        table = Table(box=box.SIMPLE, show_header=True, header_style="dim", pad_edge=False)
        table.add_column("Check",     width=8)
        table.add_column("Pass%",     width=7)
        table.add_column("Trend",     width=22)   # sparkline column
        table.add_column("Avg ms",    width=9)
        table.add_column("Min ms",    width=9)
        table.add_column("Max ms",    width=9)

        for check_name, stats in check_stats.items():
            pct = stats["pass_pct"]
            pct_color = "green" if pct == 100 else ("yellow" if pct >= 80 else "red")
            avg = str(stats.get("avg_ms") or stats.get("avg_latency_ms") or "—")
            mn  = str(stats.get("min_ms") or stats.get("min_latency_ms") or "—")
            mx  = str(stats.get("max_ms") or stats.get("max_latency_ms") or "—")
            spark = stats.get("sparkline", "")
            # Colour the sparkline: green if all ok, yellow if mixed, red if heavy fails
            ok_count = spark.count("█")
            spark_color = "green" if ok_count == len(spark) else ("yellow" if ok_count > len(spark) // 2 else "red")
            table.add_row(
                check_name.upper(),
                f"[{pct_color}]{pct}%[/{pct_color}]",
                f"[{spark_color}]{spark}[/{spark_color}]",
                avg, mn, mx,
            )
        console.print(table)
        console.print()


# ---------------------------------------------------------------------------
# config subcommand group
# ---------------------------------------------------------------------------

@cli.group("config")
def config_cmd():
    """Manage nethealth configuration (~/.nethealth/config.toml)."""
    pass


@config_cmd.command("show")
def config_show():
    """Pretty-print the current configuration."""
    from nethealth import config as _cfg

    cfg, err = _cfg.load_with_status()
    if err:
        console.print(f"[yellow]⚠  Config file has errors (using defaults): {err}[/yellow]\n")

    path = _cfg.CONFIG_PATH
    console.print(f"\n[bold cyan]nethealth config[/bold cyan]  [dim]{path}[/dim]\n")

    # defaults section
    d = cfg.get("defaults", {})
    console.print("[bold]\\[defaults][/bold]")
    console.print(f"  targets          = {d.get('targets', [])}")
    console.print(f"  refresh_interval = {d.get('refresh_interval', 30)}s\n")

    # alerts section
    a = cfg.get("alerts", {})
    console.print("[bold]\\[alerts][/bold]")
    console.print(f"  enabled           = {a.get('enabled', True)}")
    console.print(f"  desktop           = {a.get('desktop', True)}")
    console.print(f"  webhook_url       = {a.get('webhook_url', '') or '(not set)'}")
    console.print(f"  slack_webhook_url = {a.get('slack_webhook_url', '') or '(not set)'}")
    console.print(f"  teams_webhook_url = {a.get('teams_webhook_url', '') or '(not set)'}\n")

    # speed section
    s = cfg.get("speed", {})
    console.print("[bold]\\[speed][/bold]")
    console.print(f"  size_mb = {s.get('size_mb', 10)}\n")


@config_cmd.command("edit")
def config_edit():
    """Open the config file in your default editor ($EDITOR / notepad)."""
    from nethealth import config as _cfg

    _cfg.CONFIG_DIR.mkdir(exist_ok=True)
    if not _cfg.CONFIG_PATH.exists():
        _cfg.load()  # creates the file with defaults

    editor = os.environ.get("EDITOR") or os.environ.get("VISUAL")
    if not editor:
        # Sensible cross-platform fallback
        editor = "notepad" if os.name == "nt" else "nano"

    console.print(f"  [dim]Opening {_cfg.CONFIG_PATH} with {editor}…[/dim]")
    try:
        subprocess.run([editor, str(_cfg.CONFIG_PATH)])
    except FileNotFoundError:
        console.print(
            f"  [red]Could not launch {editor!r}.[/red] "
            f"Set the EDITOR environment variable or edit the file directly:\n"
            f"  {_cfg.CONFIG_PATH}"
        )


@config_cmd.command("reset")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def config_reset(yes):
    """Reset config to factory defaults, overwriting the existing file."""
    from nethealth import config as _cfg

    if not yes:
        click.confirm(
            f"This will overwrite {_cfg.CONFIG_PATH} with default settings. Continue?",
            abort=True,
        )

    _cfg.CONFIG_DIR.mkdir(exist_ok=True)
    _cfg.CONFIG_PATH.write_text(_cfg._DEFAULT)
    console.print(f"  [green]✅ Config reset to defaults → {_cfg.CONFIG_PATH}[/green]\n")
