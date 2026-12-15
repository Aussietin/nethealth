# nethealth

A personal network health diagnostic tool for the terminal. Run one-shot checks, get a live monitoring TUI, test your download speed, and generate reports — no browser, no server, no setup friction.

```
nethealth tui 1.1.1.1 google.com cloudflare.com
```

---

## Install

### Linux Mint (or any Linux with pipx)

```bash
pipx install git+https://github.com/Aussietin/nethealth
```

Done. `nethealth` is now on your PATH globally.

**Shell completion:**

```bash
# bash — add to ~/.bashrc
eval "$(_NETHEALTH_COMPLETE=bash_source nethealth)"

# zsh — add to ~/.zshrc
eval "$(env _NETHEALTH_COMPLETE=zsh_source nethealth)"
```

### WSL2 / Ubuntu (dev machine)

```bash
git clone https://github.com/Aussietin/nethealth
cd nethealth
python3 -m venv .venv && .venv/bin/pip install -e .
```

Then add to `~/.zshrc`:

```bash
# nethealth CLI
export PATH="$HOME/path/to/nethealth/.venv/bin:$PATH"   # wherever you cloned it

# shell completion
eval "$(env _NETHEALTH_COMPLETE=zsh_source nethealth)"
```

**Windows Terminal desktop shortcut** — right-click the desktop → New Shortcut, target:

```
wt.exe wsl -e bash -c "source ~/.zshrc; nethealth tui; exec zsh"
```

### Requirements

- Python 3.9+
- `ping` utility on PATH (standard on all Linux/WSL)
- `iw` for WiFi info: `sudo apt install iw` (optional)

---

## Commands

### TUI — live monitor

```bash
nethealth tui                              # defaults: google.com + 1.1.1.1
nethealth tui 8.8.8.8 cloudflare.com      # custom targets
```

Keybindings: `r` refresh · `t` add target · `d` remove · `p` pause · `s` speed test · `/` filter targets · `c` settings · `?` help · `enter` target details · `ctrl+p` command palette · `q` quit

Live status table (DNS / Ping / HTTP / Port / SSL), ping sparklines with latency history and packet loss %, scrolling log panel. The info bar under the header shows WiFi status and default-gateway reachability (both system-level, refreshed every 60s) alongside a live X/Y-healthy summary. An HTTP check reachable but returning a 4xx/5xx response shows red, not green — "reachable" and "healthy" aren't the same thing at a glance.

### Full check suite

```bash
nethealth check google.com
nethealth check google.com 1.1.1.1 cloudflare.com   # multiple targets, checked concurrently
nethealth check google.com --json          # raw JSON: {"timestamp":..., "targets": {name: {check: result}}}
nethealth check google.com --save json     # append to ~/.nethealth/history.json
nethealth check google.com --save csv      # append to ~/.nethealth/history.csv
nethealth check google.com --skip-traceroute
```

All checks for a target run in parallel, and multiple targets run concurrently too (up to 8
at once) -- `nethealth check` against a handful of targets doesn't take N times as long.

### Individual checks

```bash
nethealth dns 1.1.1.1
nethealth dns google.com --resolver 8.8.8.8    # query a specific DNS server instead of the system resolver
nethealth ping 1.1.1.1
nethealth http google.com          # tries HTTPS first, falls back to plain HTTP if the connection itself fails (e.g. a LAN device with no TLS)
nethealth http google.com --head   # HEAD instead of GET -- faster for large resources
nethealth http api.example.com --header 'Authorization:Bearer TOKEN'   # repeatable
nethealth port google.com --ports 80,443,8080
nethealth traceroute google.com --max-hops 20
nethealth gateway                  # ping the default gateway -- first-hop reachability before DNS/HTTP even matter
nethealth ip                       # current public/external IP (useful for noticing an ISP IP change)
```

### Security exposure audit

```bash
nethealth security server.example              # defensive baseline of common access/database ports
nethealth security server.example --ports 22,443,3389
nethealth security server.example --extended --learn  # wider read-only audit plus an explanation of every layer
nethealth security server.example --json       # structured output for scripts
```

Use this only for hosts you own or are authorised to assess. It is deliberately
read-only: it checks a small set of common exposed services, then inspects TLS
certificate expiry and standard HTTPS response headers when port 443 is open.
It does not authenticate, attempt exploitation, or change the target. An open
port is a prompt to confirm its intended access and firewall policy, not proof
of a vulnerability.

`--learn` turns the command into a compact field lesson: it explains the difference
between exposed services, TLS trust, and browser-security headers, and every finding
now includes both **why it matters** and a practical **next step**. `--extended`
adds a small set of common mail, monitoring, development, and alternate web ports;
it remains a TCP reachability check, not a vulnerability scan.

### Speed test

```bash
nethealth speed                # 10 MB download from Cloudflare
nethealth speed --size 25      # larger sample for more accurate result
nethealth speed --json
```

### WiFi info

```bash
nethealth wifi                 # SSID, signal dBm, band, TX rate
```

Requires `iw` (`sudo apt install iw`). Reports gracefully in WSL2 where the host WiFi adapter is not exposed.

### Long-running ping monitor

```bash
nethealth monitor ping --targets 1.1.1.1,google.com --interval 1 --duration 300
```

Logs per-target to `nethealth-logs/`. Ctrl-C for a clean summary.

### Dropout monitor (which hop failed?)

```bash
nethealth monitor dropouts --hop router=192.168.1.1          # gateway + router + 1.1.1.1 + 8.8.8.8, every 1 s
nethealth monitor dropouts-report --since 11:30 --until 12:30  # loss/latency per hop + every DROP/SLOW
```

Pings each hop once a second and logs a `DROP` (2 s+ with no reply) or `SLOW` (>300 ms) event per hop to
`~/.nethealth/dropouts/` (`pings.csv`, `events.jsonl`). The report's verdict names the layer: drops that hit the
gateway are local Wi-Fi/LAN; drops only further out are the router, WAN or ISP.

### Starlink dish

```bash
pip install "nethealth[starlink]"
nethealth starlink                 # status, the dish's own outage log, drop runs in the last ~15 min
nethealth starlink --poll 600      # save a dump every 10 min to ~/.nethealth/starlink/
```

Reads the dish's local gRPC API (`192.168.100.1:9200`, reachable from anything on the Starlink LAN). The event log
says *why* each outage happened (`HIGH_DOWNLINK_PACKET_LOSS`, `OUTAGE_NO_PINGS`, obstruction, reboot). Current firmware
keeps only ~15 min of per-second samples, so use `--poll` to cover a longer window.

### Report

```bash
nethealth report               # summary of all saved history
nethealth report --target google.com
nethealth report --last 50     # most recent 50 runs only
nethealth report --json
```

Reads from `~/.nethealth/history.json`, which fills itself two ways:

- **Automatically** — the monitor TUI records one snapshot per target every 5 minutes
  while it's open, so the Report tab populates just by leaving `nethealth` running.
- **Manually** — `nethealth check <target> --save json` appends a snapshot on demand.

The Report tab in the TUI (key `3`) shows the same aggregation live and refreshes itself
while it's the active tab. Each check row includes a colour-coded sparkline (last 20 samples,
oldest → newest) so a recent run of failures is visible at a glance, not just the pass %.

### Packet sniffer

```bash
sudo nethealth sniffer --interface any --count 8
```

Captures raw Ethernet frames, parses IPv4/TCP/UDP/ICMP headers. Requires root.

### Config

```bash
nethealth config show     # pretty-print the current ~/.nethealth/config.toml
nethealth config edit     # open it in $EDITOR / $VISUAL (falls back to notepad/nano)
nethealth config reset    # overwrite with factory defaults (--yes to skip the confirmation)
```

`~/.nethealth/config.toml` fields:

```toml
[defaults]
targets = ["google.com", "1.1.1.1"]   # TUI default targets
refresh_interval = 30                  # seconds between TUI refresh cycles

[alerts]
enabled = true             # set false to silence all alerts
desktop = true              # notify-send (Linux) / osascript (macOS)
webhook_url = ""            # generic POST: {target, check, status, error, timestamp}
slack_webhook_url = ""      # Slack Incoming Webhook
teams_webhook_url = ""      # Microsoft Teams Incoming Webhook

[speed]
size_mb = 10                # default download size for `nethealth speed`
```

### Logging

```bash
nethealth --log ~/.nethealth/nethealth.log check google.com
```

Off by default -- with no `--log`, nothing is written. Rotating file handler, 5 MB per file,
3 backups kept.

---

## Testing

```bash
pip install -e '.[dev]'   # pytest + pytest-asyncio, dev-only extras
pytest                     # 170+ tests: config/report/wifi-parsing unit tests,
                            # mocked check-function tests, headless Textual
                            # pilot tests (app.run_test() + Pilot) for the TUI
                            # (these dominate the run time, ~2-3 min total)
```

Nothing in the suite touches your real `~/.nethealth/` — TUI and config tests
run against an isolated tmp directory via the `isolated_config` fixture in
`tests/conftest.py`.

---

## Project structure

```
nethealth/
├── nethealth/
│   ├── checks/         # dns, ping, http, port, ssl, security, traceroute, speed, wifi, gateway, public_ip, ping_monitor, dropouts, starlink, packet_sniffer
│   ├── cli.py          # Click entry point
│   ├── tui.py          # Textual TUI
│   ├── config.py       # ~/.nethealth/config.toml load/save
│   ├── alerts.py       # desktop notification + webhook on check failure
│   └── report.py       # history aggregation
└── pyproject.toml
```

---

## Extending

Adding a new check:

1. Create `nethealth/checks/mycheck.py` — return a dict with at least `{"name": "…", "status": "ok"|"fail"}`
2. Import and call it in `cli.py`
3. Optionally wire it into the TUI status table in `tui.py`

---

## License

MIT
