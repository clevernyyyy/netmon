#!/usr/bin/env python3
"""netmon: home internet monitor for a Meraki MX.

  netmon.py run                       monitoring daemon (run under systemd)
  netmon.py report [--days N]         outages, uptime, and speed summary
  netmon.py export TABLE [--days N]   CSV to stdout (outages, speedtests, loss_latency, usage, events)
  netmon.py test-alert                send a test ntfy notification (and email, if configured)
  netmon.py serve [--port N]          local web dashboard (read-only)
  netmon.py import OTHER.db           merge Meraki history (loss_latency, usage) from another netmon database

Collects:
  - local ping checks every few seconds -> outage start/end, alerts
  - Meraki API: WAN loss/latency/jitter, bytes used, uplink status / public IP
  - periodic speed test (Ookla `speedtest`, `speedtest-cli`, or macOS `networkQuality`)
Stores everything in SQLite. Needs only the Python 3.8+ standard library.
"""
import argparse
import configparser
import csv
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.meraki.com/api/v1"

# Supported: macOS (launchd, runs as your user) and Linux / Raspberry Pi OS (systemd, runs as `netmon`).
IS_MAC = sys.platform == "darwin"
if IS_MAC:
    DEFAULT_CONFIG = os.path.expanduser("~/.config/netmon/netmon.ini")
    DEFAULT_DB = os.path.expanduser("~/Library/Application Support/netmon/netmon.db")
elif sys.platform.startswith("linux"):
    DEFAULT_CONFIG = "/etc/netmon/netmon.ini"
    DEFAULT_DB = "/var/lib/netmon/netmon.db"
else:
    sys.exit(f"netmon supports macOS and Linux, not {sys.platform}")

DEFAULTS = {
    "meraki": {"serial": "", "network_id": "", "org_id": "", "probe_ip": "8.8.8.8", "interval_minutes": "10"},
    "ping": {"targets": "1.1.1.1, 8.8.8.8, 9.9.9.9", "interval_seconds": "10", "fail_threshold": "3"},
    "speedtest": {"interval_minutes": "60", "expected_down_mbps": "", "expected_up_mbps": "",
                  "slow_alert_percent": "50", "degraded_interval_minutes": "15",
                  "severe_percent": "10", "severe_interval_minutes": "5", "wifi_interface": ""},
    "alerts": {"ntfy_url": "", "ntfy_token": "", "email": "", "daily_summary_hour": "8"},
    "storage": {"db": "", "retention_days": "90"},
    "web": {"bind": "0.0.0.0", "port": "8080", "tls_cert": "", "tls_key": "", "tls_ca": "",
            "public_url": "", "redirect_ports": ""},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS outages(id INTEGER PRIMARY KEY, start TEXT NOT NULL, end TEXT, kind TEXT);
CREATE TABLE IF NOT EXISTS loss_latency(ts TEXT PRIMARY KEY, loss_pct REAL, latency_ms REAL, jitter_ms REAL);
CREATE TABLE IF NOT EXISTS usage(ts TEXT PRIMARY KEY, sent_bytes INTEGER, received_bytes INTEGER, seconds INTEGER);
CREATE TABLE IF NOT EXISTS speedtests(ts TEXT PRIMARY KEY, down_mbps REAL, up_mbps REAL, ping_ms REAL, server TEXT);
CREATE TABLE IF NOT EXISTS events(ts TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT);
CREATE TABLE IF NOT EXISTS pending_alerts(id INTEGER PRIMARY KEY, title TEXT, body TEXT, priority TEXT, tags TEXT, email INTEGER);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
"""


# ---------- helpers ----------

def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def local(s, fmt="%Y-%m-%d %H:%M"):
    return parse(s).astimezone().strftime(fmt)


def fmt_dur(seconds):
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m}m" if h else f"{m}m {s}s"


def log(msg):
    print(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def load_config(path):
    cfg = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    cfg.read_dict(DEFAULTS)
    if path:
        if not cfg.read(path):
            sys.exit(f"config file not found: {path}")
    return cfg


def open_db(cfg):
    path = db_path(cfg)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")  # lets the web dashboard read while the monitor writes
    db.executescript(SCHEMA)
    for table, column in (("speedtests", "source"), ("outages", "source"), ("speedtests", "path")):
        add_column(db, table, column)
    # Tests recorded before paths existed: macOS networkQuality ran over Wi-Fi here, everything else was wired.
    db.execute("UPDATE speedtests SET path = CASE WHEN server LIKE 'Apple networkQuality%' THEN 'wifi' "
               "ELSE 'wired' END WHERE path IS NULL")
    db.commit()
    return db


def add_column(db, table, column):
    if column in [r[1] for r in db.execute(f"PRAGMA table_info({table})")]:
        return
    try:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
    except sqlite3.OperationalError as e:  # another netmon process added it first
        if "duplicate column" not in str(e):
            raise


def db_path(cfg):
    return os.path.expanduser(cfg["storage"]["db"] or DEFAULT_DB)


def prune(db, days):
    """Delete data older than the retention window. Open outages are kept."""
    cutoff = iso(utcnow() - timedelta(days=days))
    n = 0
    for table in ("loss_latency", "usage", "speedtests", "events"):
        n += db.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,)).rowcount
    n += db.execute("DELETE FROM outages WHERE end IS NOT NULL AND end < ?", (cutoff,)).rowcount
    db.commit()
    if n:
        log(f"pruned {n} rows older than {days} days")


def maybe_prune(db, cfg):
    days = cfg["storage"]["retention_days"]
    today = datetime.now().strftime("%Y-%m-%d")
    if days and kv_get(db, "last_prune") != today:
        prune(db, int(days))
        kv_set(db, "last_prune", today)


def kv_get(db, k, default=None):
    row = db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return row["v"] if row else default


def kv_set(db, k, v):
    db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?, ?)", (k, v))
    db.commit()


def event(db, kind, detail):
    db.execute("INSERT INTO events(ts, kind, detail) VALUES(?, ?, ?)", (iso(utcnow()), kind, detail))
    db.commit()
    log(f"{kind}: {detail}")


# ---------- connectivity ----------

def ping(host):
    timeout = ["-t", "2"] if IS_MAC else ["-W", "2"]
    try:
        return subprocess.run(["ping", "-c", "1", *timeout, host], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=5).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def mac_physical_route():
    """(gateway, interface) of the first non-VPN default route on macOS, e.g. ("192.168.0.1", "en0")."""
    out = subprocess.run(["netstat", "-rn", "-f", "inet"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        f = line.split()
        if len(f) >= 4 and f[0] == "default" and f[1].count(".") == 3:
            return f[1], f[3]
    return None, None


def default_gateway():
    """The LAN router's IP. Skips VPN tunnel routes, which have no gateway address."""
    try:
        if IS_MAC:
            return mac_physical_route()[0]
        else:
            out = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True).stdout.split()
            if "via" in out:
                return out[out.index("via") + 1]
    except FileNotFoundError:
        pass
    return None


# ---------- alerts ----------

def send_ntfy(cfg, title, body, priority="default", tags="", email=False):
    a = cfg["alerts"]
    if not a["ntfy_url"] or "CHANGE-ME" in a["ntfy_url"]:
        log(f"(ntfy_url not set) {title}: {body}")
        return True
    if email and a["email"] and not a["ntfy_token"]:
        log("email is set but ntfy_token is not; ntfy.sh only sends email for accounts, so no email will go out")
    headers = {"Title": title, "Priority": priority}
    if tags:
        headers["Tags"] = tags
    if email and a["email"]:
        headers["Email"] = a["email"]
    if a["ntfy_token"]:
        headers["Authorization"] = f"Bearer {a['ntfy_token']}"
    req = urllib.request.Request(a["ntfy_url"], data=body.encode(), headers=headers, method="POST")
    try:
        urllib.request.urlopen(req, timeout=10).close()
        return True
    except urllib.error.HTTPError as e:
        if e.code == 429 and "Email" in headers:
            # Free ntfy.sh accounts get 5 emails a day; deliver the push instead of blocking the queue.
            log("ntfy rejected the email (429, likely the daily email limit); sending as push only")
            return send_ntfy(cfg, title, body, priority, tags, email=False)
        log(f"ntfy send failed: {e}")
        return False
    except (urllib.error.URLError, OSError) as e:
        log(f"ntfy send failed: {e}")
        return False


def queue_alert(db, title, body, priority="default", tags="", email=False):
    db.execute("INSERT INTO pending_alerts(title, body, priority, tags, email) VALUES(?, ?, ?, ?, ?)",
               (title, body, priority, tags, int(email)))
    db.commit()


def flush_alerts(db, cfg):
    """Send queued alerts in order. Returns False if one failed (the rest wait for the next try)."""
    for row in db.execute("SELECT * FROM pending_alerts ORDER BY id").fetchall():
        if not send_ntfy(cfg, row["title"], row["body"], row["priority"], row["tags"], bool(row["email"])):
            return False
        db.execute("DELETE FROM pending_alerts WHERE id=?", (row["id"],))
        db.commit()
    return True


# ---------- Meraki ----------

def meraki_get(path, params):
    key = os.environ.get("MERAKI_DASHBOARD_API_KEY")
    if not key:
        keyfile = os.path.expanduser("~/.meraki_key")
        if os.path.exists(keyfile):
            key = open(keyfile).read().strip()
    if not key:
        raise RuntimeError("MERAKI_DASHBOARD_API_KEY not set")
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def resolve_meraki_ids(cfg):
    """Fill in network_id and org_id from the serial when the config leaves them blank."""
    m = cfg["meraki"]
    if not m["network_id"]:
        m["network_id"] = meraki_get(f"/devices/{m['serial']}", {})["networkId"]
    if not m["org_id"]:
        m["org_id"] = meraki_get(f"/networks/{m['network_id']}", {})["organizationId"]


def meraki_sync(db, cfg):
    resolve_meraki_ids(cfg)
    m = cfg["meraki"]
    now = utcnow()

    # Loss/latency: resume an hour before the last stored bucket (to refresh partial buckets);
    # the first run backfills the 30 days the API keeps.
    last = db.execute("SELECT max(ts) AS ts FROM loss_latency").fetchone()["ts"]
    t0 = max(parse(last) - timedelta(hours=1), now - timedelta(days=30)) if last else now - timedelta(days=30)
    rows = meraki_get(f"/devices/{m['serial']}/lossAndLatencyHistory",
                      {"t0": iso(t0), "t1": iso(now), "uplink": "wan1", "ip": m["probe_ip"], "resolution": 600})
    db.executemany("INSERT OR REPLACE INTO loss_latency VALUES(?, ?, ?, ?)",
                   [(r["startTs"], r["lossPercent"], r["latencyMs"], r.get("jitter")) for r in rows])

    last = db.execute("SELECT max(ts) AS ts FROM usage").fetchone()["ts"]
    t0 = max(parse(last) - timedelta(hours=1), now - timedelta(days=7)) if last else now - timedelta(days=7)
    rows = meraki_get(f"/networks/{m['network_id']}/appliance/uplinks/usageHistory",
                      {"t0": iso(t0), "t1": iso(now), "resolution": 600})
    for r in rows:
        wan1 = next((i for i in r["byInterface"] if i["interface"] == "wan1"), None)
        if wan1:
            secs = int((parse(r["endTime"]) - parse(r["startTime"])).total_seconds())
            db.execute("INSERT OR REPLACE INTO usage VALUES(?, ?, ?, ?)",
                       (r["startTime"], wan1["sent"], wan1["received"], secs))
    db.commit()

    statuses = meraki_get(f"/organizations/{m['org_id']}/appliance/uplink/statuses",
                          {"serials[]": m["serial"]})
    for dev in statuses:
        for up in dev["uplinks"]:
            if up["interface"] != "wan1":
                continue
            prev_status = kv_get(db, "wan1_status")
            if up["status"] != prev_status:
                if prev_status is not None:
                    event(db, "wan1_status", f"{prev_status} -> {up['status']}")
                kv_set(db, "wan1_status", up["status"])
            ip, prev_ip = up.get("publicIp"), kv_get(db, "public_ip")
            if ip and ip != prev_ip:
                if prev_ip:
                    event(db, "public_ip_change", f"{prev_ip} -> {ip}")
                    queue_alert(db, "Public IP changed", f"{prev_ip} -> {ip} (often means the ISP reset the line)",
                                tags="globe_with_meridians")
                kv_set(db, "public_ip", ip)


# ---------- speed test ----------

def run_json(cmd, timeout=180):
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed: {out.stderr.strip()[:200]}")
    return json.loads(out.stdout)


def default_interface():
    if IS_MAC:
        return mac_physical_route()[1]
    out = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True).stdout.split()
    return out[out.index("dev") + 1] if "dev" in out else None


def interface_ip(iface):
    out = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", iface], capture_output=True, text=True).stdout.split()
    return out[out.index("inet") + 1].split("/")[0] if "inet" in out else None


def interface_kind(iface):
    """'wifi' or 'wired' for a network interface, None if unknown."""
    if not iface:
        return None
    if not IS_MAC:
        return "wifi" if os.path.exists(f"/sys/class/net/{iface}/wireless") else "wired"
    out = subprocess.run(["networksetup", "-listallhardwareports"], capture_output=True, text=True).stdout
    for block in out.split("\n\n"):
        if f"Device: {iface}" in block:
            return "wifi" if "Wi-Fi" in block or "AirPort" in block else "wired"
    return None


def speedtest(iface=None):
    """(down_mbps, up_mbps, ping_ms, server, interface) over `iface` (default route if None), or None if
    no tool is installed."""
    iface = iface or default_interface()
    st = shutil.which("speedtest")
    if st and "Ookla" in subprocess.run([st, "--version"], capture_output=True, text=True).stdout:
        d = run_json([st, "--format=json", "--accept-license", "--accept-gdpr"] + (["-I", iface] if iface else []))
        return (d["download"]["bandwidth"] * 8 / 1e6, d["upload"]["bandwidth"] * 8 / 1e6,
                d["ping"]["latency"], d["server"]["name"], iface)
    st = shutil.which("speedtest-cli") or st
    if st:
        ip = interface_ip(iface) if iface and not IS_MAC else None
        d = run_json([st, "--json", "--secure"] + (["--source", ip] if ip else []))
        return d["download"] / 1e6, d["upload"] / 1e6, d["ping"], d["server"]["sponsor"], iface
    if shutil.which("networkQuality"):
        # Bind to the physical interface so a connected VPN doesn't cap the result.
        d = run_json(["networkQuality", "-c", "-s"] + (["-I", iface] if iface else []))
        server = f"Apple networkQuality ({iface})" if iface else "Apple networkQuality"
        return d["dl_throughput"] / 1e6, d["ul_throughput"] / 1e6, d.get("base_rtt"), server, iface
    return None


SPEED_LEVELS = ("normal", "degraded", "severe")
PATH_NAMES = {"wired": "Wired", "wifi": "Wi-Fi"}


def speed_baseline(db, cfg, path="wired"):
    """Speeds a healthy path should reach. Wired: the plan from the config, else its 7-day median.
    Wi-Fi: always its own 7-day median, from this monitor's radio only (another device's Wi-Fi differs)."""
    s = cfg["speedtest"]
    if path == "wired" and (s["expected_down_mbps"] or s["expected_up_mbps"]):
        return {"down": float(s["expected_down_mbps"] or 0) or None,
                "up": float(s["expected_up_mbps"] or 0) or None, "source": "plan"}
    rows = db.execute("SELECT down_mbps, up_mbps FROM speedtests WHERE ts >= ? AND source IS NULL AND path = ?",
                      (iso(utcnow() - timedelta(days=7)), path)).fetchall()
    if len(rows) < 5:
        return {"down": None, "up": None, "source": None}
    med = lambda xs: sorted(xs)[len(xs) // 2]
    return {"down": med([r[0] for r in rows]), "up": med([r[1] for r in rows]), "source": "7-day median"}


def speed_level(down, up, base, cfg):
    """(level, worst fraction of baseline) for one test."""
    ratios = [v / b for v, b in ((down, base["down"]), (up, base["up"])) if b]
    if not ratios:
        return "normal", None
    worst = min(ratios)
    s = cfg["speedtest"]
    if worst < float(s["severe_percent"]) / 100:
        return "severe", worst
    if worst < float(s["slow_alert_percent"]) / 100:
        return "degraded", worst
    return "normal", worst


def speed_interval(cfg, level):
    s = cfg["speedtest"]
    key = {"normal": "interval_minutes", "degraded": "degraded_interval_minutes",
           "severe": "severe_interval_minutes"}[level]
    return int(s[key]) * 60


def record_speedtest(db, cfg, path, down, up, ping_ms, server):
    """Store one test and alert when this path's state changes. Returns the path's new level."""
    name = PATH_NAMES[path]
    level_before = kv_get(db, f"speed_state_{path}", "normal")
    base = speed_baseline(db, cfg, path)  # before inserting, so a bad test doesn't drag the median down
    db.execute("INSERT OR REPLACE INTO speedtests(ts, down_mbps, up_mbps, ping_ms, server, path) "
               "VALUES(?, ?, ?, ?, ?, ?)", (iso(utcnow()), down, up, ping_ms, server, path))
    db.commit()
    level, worst = speed_level(down, up, base, cfg)
    pct = f" ({worst:.1%} of {base['source']})" if worst is not None and worst < 0.1 else \
          f" ({worst:.0%} of {base['source']})" if worst is not None else ""
    log(f"speedtest {path}: {down:.1f} down / {up:.1f} up Mbps, {ping_ms} ms ({server}){pct}")
    if level == level_before:
        return level

    kv_set(db, f"speed_state_{path}", level)
    subject = "Internet" if path == "wired" else "Wi-Fi"
    if level == "normal":
        since = kv_get(db, f"speed_state_since_{path}")
        took = f" after {fmt_dur((utcnow() - parse(since)).total_seconds())}" if since else ""
        event(db, "speed_recovered", f"{name}: {down:.0f} / {up:.0f} Mbps{took}")
        queue_alert(db, f"{subject} speeds back to normal", f"{name} {down:.0f} down / {up:.0f} up Mbps{took}.",
                    tags="white_check_mark")
        return level
    if level_before == "normal":
        kv_set(db, f"speed_state_since_{path}", iso(utcnow()))
    event(db, "slow_speed", f"{name} {level}: {down:.0f} / {up:.0f} Mbps{pct}")
    if SPEED_LEVELS.index(level) > SPEED_LEVELS.index(level_before):  # alert only when it gets worse
        hint = ""
        if path == "wifi" and kv_get(db, "speed_state_wired", "normal") == "normal":
            hint = " Wired is fine, so this is a Wi-Fi problem, not your ISP."
        queue_alert(db, f"{subject} is {'slow' if level == 'degraded' else 'very slow'}",
                    f"{name} speed test: {down:.0f} down / {up:.0f} up Mbps{pct}. Testing more often until it "
                    f"recovers.{hint}", priority="high", tags="turtle")
    return level


def do_speedtest(db, cfg):
    """Test the default path, then Wi-Fi if configured. Returns seconds until the next round, shortened
    while either path is slow."""
    wifi_iface = cfg["speedtest"]["wifi_interface"]
    levels, tested = [], set()
    for iface in [None] + ([wifi_iface] if wifi_iface else []):
        try:
            result = speedtest(iface)
        except Exception as e:  # e.g. Wi-Fi not connected; keep testing the other path
            log(f"speedtest {iface or 'default'} failed: {e}")
            continue
        if result is None:
            log("no speed test tool installed (install Ookla `speedtest` or `speedtest-cli`)")
            break
        down, up, ping_ms, server, used = result
        if used in tested:
            continue
        tested.add(used)
        path = interface_kind(used) or ("wifi" if iface else "wired")
        levels.append(record_speedtest(db, cfg, path, down, up, ping_ms, server))
    overall = max(levels, key=SPEED_LEVELS.index) if levels else kv_get(db, "speed_state", "normal")
    kv_set(db, "speed_state", overall)
    interval = speed_interval(cfg, overall)
    log(f"next speed test in {interval // 60} min")
    return interval


# ---------- reporting ----------

def outage_runs_from_meraki(db, since):
    """Consecutive 10-min buckets where the MX had no data or >=50% loss."""
    runs, cur = [], None
    for r in db.execute("SELECT ts, loss_pct FROM loss_latency WHERE ts >= ? ORDER BY ts", (iso(since),)):
        bad = r["loss_pct"] is None or r["loss_pct"] >= 50
        end = iso(parse(r["ts"]) + timedelta(minutes=10))
        if bad and cur and cur[1] == r["ts"]:
            cur[1] = end
        elif bad:
            cur = [r["ts"], end]
            runs.append(cur)
    return runs


def summary_text(db, days):
    since = utcnow() - timedelta(days=days)
    lines = []

    outs = db.execute("SELECT * FROM outages WHERE (start >= ? OR end IS NULL) AND source IS NULL ORDER BY start",
                      (iso(since),)).fetchall()
    total = sum(((parse(o["end"]) if o["end"] else utcnow()) - parse(o["start"])).total_seconds() for o in outs)
    lines.append(f"Outages seen by this monitor: {len(outs)}, total {fmt_dur(total)}")
    for o in outs:
        end = local(o["end"], "%m-%d %H:%M") if o["end"] else "ongoing"
        dur = ((parse(o["end"]) if o["end"] else utcnow()) - parse(o["start"])).total_seconds()
        lines.append(f"  {local(o['start'], '%m-%d %H:%M')} -> {end}  {fmt_dur(dur):>8}  {o['kind']}")

    n = db.execute("SELECT count(*) AS n FROM loss_latency WHERE ts >= ?", (iso(since),)).fetchone()["n"]
    if n:
        runs = outage_runs_from_meraki(db, since)
        bad = sum((parse(e) - parse(s)).total_seconds() for s, e in runs) / 600
        lines.append(f"Meraki MX view: {100 * (n - bad) / n:.2f}% uptime ({len(runs)} outage(s), 10-min buckets)")
        for s, e in runs:
            lines.append(f"  {local(s, '%m-%d %H:%M')} -> {local(e, '%m-%d %H:%M')}  "
                         f"{fmt_dur((parse(e) - parse(s)).total_seconds()):>8}")
        q = db.execute("SELECT avg(loss_pct) AS loss, avg(latency_ms) AS lat, max(latency_ms) AS maxlat "
                       "FROM loss_latency WHERE ts >= ? AND loss_pct < 50", (iso(since),)).fetchone()
        if q["lat"] is not None:
            lines.append(f"While up: avg loss {q['loss']:.2f}%, latency avg {q['lat']:.1f} ms / max {q['maxlat']:.1f} ms")

    u = db.execute("SELECT sum(sent_bytes) AS s, sum(received_bytes) AS r FROM usage WHERE ts >= ?",
                   (iso(since),)).fetchone()
    if u["r"]:
        lines.append(f"Data used: {u['r'] / 1e9:.1f} GB down, {u['s'] / 1e9:.1f} GB up")

    sp = db.execute("SELECT count(*) AS n, avg(down_mbps) AS ad, min(down_mbps) AS mind, max(down_mbps) AS maxd, "
                    "avg(up_mbps) AS au, min(up_mbps) AS minu FROM speedtests WHERE ts >= ? AND source IS NULL",
                    (iso(since),)).fetchone()
    if sp["n"]:
        lines.append(f"Speed tests ({sp['n']}): down avg {sp['ad']:.0f} Mbps (min {sp['mind']:.0f}, max {sp['maxd']:.0f}), "
                     f"up avg {sp['au']:.0f} Mbps (min {sp['minu']:.0f})")

    for e in db.execute("SELECT * FROM events WHERE ts >= ? AND kind != 'outage' ORDER BY ts", (iso(since),)):
        lines.append(f"Event {local(e['ts'], '%m-%d %H:%M')}: {e['kind']} {e['detail']}")
    return "\n".join(lines)


def maybe_daily_summary(db, cfg):
    hour = cfg["alerts"]["daily_summary_hour"]
    if not hour:
        return
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    if now.hour >= int(hour) and kv_get(db, "last_summary") != today:
        queue_alert(db, f"Internet report {today}", summary_text(db, 1), priority="low",
                    tags="bar_chart", email=True)
        kv_set(db, "last_summary", today)


# ---------- daemon ----------

# ---------- web dashboard ----------

def meraki_uptime(db, since):
    """(uptime %, bad runs) over 10-min Meraki buckets since `since`; uptime is None without data."""
    n = db.execute("SELECT count(*) AS n FROM loss_latency WHERE ts >= ?", (iso(since),)).fetchone()["n"]
    runs = outage_runs_from_meraki(db, since)
    if not n:
        return None, runs
    bad = sum((parse(e) - parse(s)).total_seconds() for s, e in runs) / 600
    return round(100 * (n - bad) / n, 2), runs


def dashboard_data(db, cfg, days):
    now = utcnow()
    since = now - timedelta(days=days)
    bucket = 600 if days <= 2 else 3600 if days <= 7 else 3 * 3600 if days <= 30 else 6 * 3600

    latency = [list(r) for r in db.execute(
        "SELECT min(ts), round(avg(latency_ms), 2), "
        "max(CASE WHEN loss_pct IS NULL THEN 100 ELSE loss_pct END), round(avg(jitter_ms), 2) "
        "FROM loss_latency WHERE ts >= ? GROUP BY CAST(strftime('%s', ts) AS INTEGER) / ? ORDER BY 1",
        (iso(since), bucket))]
    speed = [list(r) for r in db.execute(
        "SELECT ts, round(down_mbps, 1), round(up_mbps, 1), round(ping_ms, 1), server "
        ", source, path FROM speedtests WHERE ts >= ? ORDER BY ts", (iso(since),))]
    usage = [list(r) for r in db.execute(
        "SELECT date(ts, 'localtime') AS d, sum(received_bytes), sum(sent_bytes) "
        "FROM usage WHERE ts >= ? GROUP BY d ORDER BY d", (iso(since),))]
    outages = [dict(r) for r in db.execute(
        "SELECT start, end, kind, source FROM outages WHERE start >= ? OR end IS NULL ORDER BY start DESC",
        (iso(since),))]
    events = [dict(r) for r in db.execute(
        "SELECT ts, kind, detail FROM events WHERE ts >= ? AND kind != 'outage' ORDER BY ts DESC LIMIT 100",
        (iso(since),))]

    uptime = {d: meraki_uptime(db, now - timedelta(days=d))[0] for d in (1, 7, 30, 90)}
    _, runs = meraki_uptime(db, since)
    first = db.execute("SELECT min(ts) AS ts FROM loss_latency").fetchone()["ts"]
    s = cfg["speedtest"]
    return {
        "generated": iso(now), "days": days, "bucket_seconds": bucket,
        "status": {"online": kv_get(db, "online"), "last_check": kv_get(db, "last_check"),
                   "wan1": kv_get(db, "wan1_status"),
                   "open_outage": next((o["start"] for o in outages if not o["end"] and not o["source"]), None)},
        "uptime": uptime, "history_since": first,
        "speed_state": kv_get(db, "speed_state", "normal"),
        "speed_interval_min": speed_interval(cfg, kv_get(db, "speed_state", "normal")) // 60
        if int(cfg["speedtest"]["interval_minutes"]) else None,
        "baseline": {p: speed_baseline(db, cfg, p) for p in PATH_NAMES},
        "speed_states": {p: kv_get(db, f"speed_state_{p}", "normal") for p in PATH_NAMES},
        "speed_thresholds": {"degraded": float(cfg["speedtest"]["slow_alert_percent"]) / 100,
                             "severe": float(cfg["speedtest"]["severe_percent"]) / 100},
        "expected": {"down": float(s["expected_down_mbps"]) if s["expected_down_mbps"] else None,
                     "up": float(s["expected_up_mbps"]) if s["expected_up_mbps"] else None},
        "latency": latency, "speed": speed, "usage": usage,
        "meraki_outages": [{"start": a, "end": b} for a, b in runs][::-1],
        "outages": outages, "events": events,
    }


def serve(cfg, bind, port):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    page = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "web.html"), "rb").read()
    uri = f"file:{urllib.parse.quote(db_path(cfg))}?mode=ro"

    class Handler(BaseHTTPRequestHandler):
        timeout = 30  # drop clients that stall (including mid-TLS-handshake)

        def send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            if url.path == "/":
                return self.send(200, page, "text/html; charset=utf-8")
            if url.path == "/ca.crt" and ca_cert:  # public CA certificate, for installing on devices
                return self.send(200, ca_cert, "application/x-x509-ca-cert")
            if url.path == "/api/data":
                try:
                    days = int(urllib.parse.parse_qs(url.query).get("days", ["7"])[0])
                except ValueError:
                    days = 7
                days = min(max(days, 1), 90)
                db = sqlite3.connect(uri, uri=True, timeout=10)
                db.row_factory = sqlite3.Row
                try:
                    body = json.dumps(dashboard_data(db, cfg, days)).encode()
                finally:
                    db.close()
                return self.send(200, body, "application/json")
            self.send(404, b"not found", "text/plain")

        def log_message(self, format, *args):  # noqa: A002 (matches the base class signature)
            pass  # keep the journal for monitoring events

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            # e.g. a browser trying plain http on the TLS port; one line instead of a traceback
            log(f"dashboard: request from {client_address[0]} failed: {sys.exc_info()[1]}")

    w = cfg["web"]
    ca_cert = open(w["tls_ca"], "rb").read() if w["tls_ca"] else None
    server = Server((bind, port), Handler)
    scheme = "http"
    if w["tls_cert"] and w["tls_key"]:
        import ssl
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(w["tls_cert"], w["tls_key"])
        # Handshake in the request thread, so a slow or plain-http client can't stall accept()
        server.socket = ctx.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        scheme = "https"
    log(f"dashboard on {scheme}://{bind}:{port}/")
    for rport in w["redirect_ports"].replace(",", " ").split():
        start_redirect(bind, int(rport), w["public_url"], port if scheme == "https" else None)
    server.serve_forever()


def start_redirect(bind, port, public_url, https_port):
    """Answer plain http on `port` with a redirect: to public_url if set, else https on the same host."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Redirect(BaseHTTPRequestHandler):
        timeout = 10

        def do_GET(self):
            if public_url:
                base = public_url.rstrip("/")
            else:
                host = (self.headers.get("Host") or "").rsplit(":", 1)[0] or "localhost"
                base = f"https://{host}" + ("" if https_port in (None, 443) else f":{https_port}")
            self.send_response(301)
            self.send_header("Location", base + self.path)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_HEAD = do_GET

        def log_message(self, format, *args):  # noqa: A002
            pass

    srv = ThreadingHTTPServer((bind, port), Redirect)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"redirecting http://{bind}:{port}/ to {public_url or 'https'}")


def import_history(db, other_path, label=None):
    """Merge history from another netmon database; existing rows win.

    Meraki-sourced tables (loss_latency, usage) describe the line itself and merge as-is. With a label,
    the other monitor's own speed tests and outages are imported too, tagged with that label as their
    source so the dashboard shows them apart and leaves them out of this monitor's averages.
    """
    db.execute("ATTACH DATABASE ? AS other", (other_path,))
    for table in ("loss_latency", "usage"):
        n = db.execute(f"INSERT OR IGNORE INTO {table} SELECT * FROM other.{table}").rowcount
        print(f"{table}: imported {n} rows")
    if label:
        n = db.execute("INSERT OR IGNORE INTO speedtests(ts, down_mbps, up_mbps, ping_ms, server, source) "
                       "SELECT ts, down_mbps, up_mbps, ping_ms, server, ? FROM other.speedtests", (label,)).rowcount
        print(f"speedtests: imported {n} rows as '{label}'")
        n = db.execute("INSERT INTO outages(start, end, kind, source) SELECT o.start, o.end, o.kind, ? "
                       "FROM other.outages o WHERE o.end IS NOT NULL AND NOT EXISTS "
                       "(SELECT 1 FROM outages x WHERE x.start = o.start AND x.source IS ?)", (label, label)).rowcount
        print(f"outages: imported {n} rows as '{label}'")
    db.commit()
    db.execute("DETACH DATABASE other")


# time.monotonic() stops while the machine sleeps (macOS and Linux) and wall-clock time doesn't,
# so the difference between them across one loop is time spent asleep.
SLEEP_GAP_SECONDS = 30
# After a wake, Wi-Fi takes 10-20s to reassociate; failures in this window aren't outages.
WAKE_GRACE_SECONDS = 60


def run(cfg):
    db = open_db(cfg)
    targets = [t.strip() for t in cfg["ping"]["targets"].split(",") if t.strip()]
    interval = int(cfg["ping"]["interval_seconds"])
    threshold = int(cfg["ping"]["fail_threshold"])
    meraki_every = int(cfg["meraki"]["interval_minutes"]) * 60
    speed_every = int(cfg["speedtest"]["interval_minutes"]) * 60
    use_meraki = bool(cfg["meraki"]["serial"])

    open_outage = db.execute("SELECT id, start FROM outages WHERE end IS NULL").fetchone()
    fails, first_fail = 0, None
    next_meraki = time.monotonic()
    next_speed = time.monotonic() + 120
    speed_every = speed_every and speed_interval(cfg, kv_get(db, "speed_state", "normal"))
    next_flush, flush_backoff = 0.0, 0
    last_wall, last_mono = time.time(), time.monotonic()
    grace_until = 0.0  # wall-clock
    last_state, next_heartbeat = None, 0.0
    log(f"netmon started; pinging {', '.join(targets)} every {interval}s"
        + (f"; resuming open outage since {local(open_outage['start'])}" if open_outage else ""))

    while True:
        started = time.monotonic()
        now_wall = time.time()
        slept = (now_wall - last_wall) - (started - last_mono)
        if slept > SLEEP_GAP_SECONDS:
            log(f"system was asleep for {fmt_dur(slept)}; ignoring ping failures for {WAKE_GRACE_SECONDS}s")
            fails = 0
            grace_until = now_wall + WAKE_GRACE_SECONDS
            if open_outage:
                # Nothing was observed while asleep, so end the outage at the last check before sleep.
                end = datetime.fromtimestamp(last_wall, timezone.utc)
                db.execute("UPDATE outages SET end=? WHERE id=?", (iso(end), open_outage["id"]))
                db.commit()
                dur = fmt_dur((end - parse(open_outage["start"])).total_seconds())
                event(db, "outage", f"monitor slept during outage; recorded {dur} up to sleep")
                queue_alert(db, "Outage tracking paused",
                            f"Down from {local(open_outage['start'])} until at least {local(iso(end), '%H:%M')} "
                            f"({dur}); this computer then slept, so the real end time is unknown",
                            tags="zzz")
                open_outage = None
        last_wall, last_mono = now_wall, started

        online = any(ping(t) for t in targets)
        if online != last_state or time.monotonic() >= next_heartbeat:
            kv_set(db, "last_check", iso(utcnow()))
            kv_set(db, "online", "1" if online else "0")
            last_state, next_heartbeat = online, time.monotonic() + 60

        if online:
            if open_outage:
                end = utcnow()
                db.execute("UPDATE outages SET end=? WHERE id=?", (iso(end), open_outage["id"]))
                db.commit()
                dur = fmt_dur((end - parse(open_outage["start"])).total_seconds())
                event(db, "outage", f"recovered after {dur}")
                queue_alert(db, "Internet is back",
                            f"Down from {local(open_outage['start'])} to {local(iso(end), '%H:%M')} ({dur})",
                            priority="high", tags="white_check_mark", email=True)
                open_outage = None
            fails = 0
        elif now_wall < grace_until:
            pass  # just woke; the network is still reconnecting
        else:
            if fails == 0:
                first_fail = utcnow()
            fails += 1
            if fails == threshold and not open_outage:
                gw = default_gateway()
                kind = "UNKNOWN" if not gw else ("WAN" if ping(gw) else "LAN")
                cur = db.execute("INSERT INTO outages(start, kind) VALUES(?, ?)", (iso(first_fail), kind))
                db.commit()
                open_outage = {"id": cur.lastrowid, "start": iso(first_fail)}
                event(db, "outage", f"{kind} down since {local(iso(first_fail), '%H:%M:%S')} (gateway {gw})")
                # Usually can't be delivered right now; sent only if the internet is partially up.
                send_ntfy(cfg, "Internet is DOWN", f"{kind} outage since {local(iso(first_fail), '%H:%M')}",
                          priority="urgent", tags="rotating_light")

        if online:
            if time.monotonic() >= next_flush:
                if flush_alerts(db, cfg):
                    flush_backoff = 0
                else:  # back off instead of hammering ntfy every loop (it rate-limits with 429)
                    flush_backoff = min(max(flush_backoff * 2, 60), 1800)
                    next_flush = time.monotonic() + flush_backoff
            if use_meraki and time.monotonic() >= next_meraki:
                try:
                    meraki_sync(db, cfg)
                except Exception as e:  # keep monitoring if the API hiccups
                    log(f"meraki sync failed: {e}")
                next_meraki = time.monotonic() + meraki_every
            if speed_every and time.monotonic() >= next_speed:
                try:
                    speed_every = do_speedtest(db, cfg)
                except Exception as e:
                    log(f"speedtest failed: {e}")
                next_speed = time.monotonic() + speed_every
            maybe_daily_summary(db, cfg)
            maybe_prune(db, cfg)

        time.sleep(max(0, interval - (time.monotonic() - started)))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=os.environ.get("NETMON_CONFIG", DEFAULT_CONFIG))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    r = sub.add_parser("report")
    r.add_argument("--days", type=int, default=7)
    r.add_argument("--sync", action="store_true", help="pull fresh Meraki data first")
    e = sub.add_parser("export")
    e.add_argument("table", choices=["outages", "speedtests", "loss_latency", "usage", "events"])
    e.add_argument("--days", type=int, default=30)
    sub.add_parser("test-alert")
    sv = sub.add_parser("serve")
    sv.add_argument("--bind")
    sv.add_argument("--port", type=int)
    im = sub.add_parser("import")
    im.add_argument("other_db")
    im.add_argument("--label", help="also import that monitor's speed tests and outages, tagged with this name")
    args = p.parse_args()

    cfg = load_config(args.config)
    if args.cmd == "run":
        run(cfg)
    elif args.cmd == "report":
        db = open_db(cfg)
        if args.sync:
            meraki_sync(db, cfg)
        print(f"Last {args.days} day(s), times in local time\n" + summary_text(db, args.days))
    elif args.cmd == "export":
        db = open_db(cfg)
        col = "start" if args.table == "outages" else "ts"
        rows = db.execute(f"SELECT * FROM {args.table} WHERE {col} >= ? ORDER BY {col}",
                          (iso(utcnow() - timedelta(days=args.days)),)).fetchall()
        w = csv.writer(sys.stdout)
        if rows:
            w.writerow(rows[0].keys())
            w.writerows([tuple(r) for r in rows])
    elif args.cmd == "serve":
        open_db(cfg).close()  # create the database and WAL files if the monitor hasn't yet
        serve(cfg, args.bind or cfg["web"]["bind"], args.port or int(cfg["web"]["port"]))
    elif args.cmd == "import":
        import_history(open_db(cfg), args.other_db, args.label)
    elif args.cmd == "test-alert":
        ok = send_ntfy(cfg, "netmon test", "If you can read this, alerts work.", tags="tada", email=True)
        print("sent" if ok else "failed")


if __name__ == "__main__":
    main()
