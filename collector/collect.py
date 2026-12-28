#!/usr/bin/env python3
"""Command Center collector: runs on the TrueNAS host (cron, every 5 min).

Gathers read-only facts the web container can't reach by itself (midclt,
backup logs, ntfy cache, Bertha power) and writes them to data/state.json.
Nothing here changes the system.
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

DATA = Path(os.environ.get("CC_DATA", "/mnt/fast/appdata/command-center/data"))
BACKUP_LOGS = Path("/mnt/fast/backup/logs")
NTFY_DB = Path("/mnt/fast/appdata/ntfy/cache/cache.db")
SMART_STATE = Path("/mnt/fast/appdata/truenas-alerts/smart-state.json")
T420 = "/mnt/fast/backup/bin/t420"
BERTHA_CACHE_S = 15 * 60
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def midclt(method, *args, timeout=60):
    out = subprocess.run(["midclt", "call", method, *[json.dumps(a) for a in args]],
                         capture_output=True, text=True, timeout=timeout, check=True)
    return json.loads(out.stdout)


def safe(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception as e:  # one failing source must not stop the rest
        return {"error": f"{type(e).__name__}: {e}"[:300]}


def mdate(v):
    """midclt dates come as {'$date': ms}."""
    if isinstance(v, dict) and "$date" in v:
        return v["$date"] / 1000
    return v


def system():
    i = midclt("system.info")
    return {k: i.get(k) for k in ("hostname", "version", "uptime_seconds", "physmem",
                                  "cores", "model", "loadavg")}


def pools():
    out = []
    for p in midclt("pool.query"):
        scan = p.get("scan") or {}
        out.append({
            "name": p["name"], "status": p["status"], "healthy": p["healthy"],
            "size": p.get("size"), "allocated": p.get("allocated"), "free": p.get("free"),
            "used_pct": round(100 * p["allocated"] / p["size"], 1) if p.get("size") else None,
            "last_scrub_end": mdate(scan.get("end_time")),
            "scrub_errors": scan.get("errors"),
        })
    return out


def alerts():
    return [{"level": a["level"], "text": a["formatted"], "time": mdate(a.get("datetime")),
             "klass": a.get("klass")}
            for a in midclt("alert.list") if not a.get("dismissed")]


def apps():
    return [{"name": a["name"], "state": a["state"],
             "upgrade_available": a.get("upgrade_available")} for a in midclt("app.query")]


def replication():
    return [{"id": r["id"], "name": r["name"],
             "state": (r.get("state") or {}).get("state"),
             "time": mdate((r.get("state") or {}).get("datetime")),
             "error": (r.get("state") or {}).get("error")}
            for r in midclt("replication.query")]


def snapshot_tasks():
    return [{"id": t["id"], "dataset": t["dataset"], "enabled": t["enabled"],
             "lifetime": f'{t["lifetime_value"]} {t["lifetime_unit"]}'.lower(),
             "state": (t.get("state") or {}).get("state")}
            for t in midclt("pool.snapshottask.query")]


def cronjobs():
    return [{"id": c["id"], "description": c.get("description"), "enabled": c["enabled"],
             "command": c["command"][:160], "schedule": c.get("schedule")}
            for c in midclt("cronjob.query")]


def disk_temps():
    return midclt("disk.temperatures")


def smart():
    if not SMART_STATE.exists():
        return None
    return json.loads(SMART_STATE.read_text())


def clean_log_tail(path, n=12):
    raw = path.read_bytes()[-20000:].decode("utf-8", "replace")
    lines = []
    for line in raw.splitlines():
        line = ANSI.sub("", line.split("\r")[-1]).strip()
        if not line or "Total Progress" in line:
            continue
        lines.append(line[:240])
    # collapse runs of progress lines that only differ in numbers
    out = []
    for line in lines:
        if out and re.sub(r"[\d.]+", "#", out[-1]) == re.sub(r"[\d.]+", "#", line):
            out[-1] = line
        else:
            out.append(line)
    return out[-n:]


def backup_logs():
    res = {}
    for prefix in ("hetzner", "bertha"):
        logs = sorted(BACKUP_LOGS.glob(f"{prefix}-20*.log"))
        if not logs:
            res[prefix] = None
            continue
        p = logs[-1]
        res[prefix] = {"file": p.name, "modified": p.stat().st_mtime, "tail": clean_log_tail(p)}
    return res


def bertha(prev):
    old = (prev or {}).get("bertha") or {}
    if old.get("checked") and time.time() - old["checked"] < BERTHA_CACHE_S and "error" not in old:
        return old
    out = subprocess.run([T420, "status"], capture_output=True, text=True, timeout=60)
    text = (out.stdout + out.stderr).strip()
    return {"checked": time.time(), "power_on": "Power is on" in text,
            "reachable": "answering" in text, "detail": text[:300]}


def ntfy_feed(limit=60, hours=48):
    uri = f"file:{NTFY_DB}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        rows = con.execute(
            "SELECT time, title, message, priority, tags FROM messages "
            "WHERE topic='homelab' AND time > ? ORDER BY time DESC LIMIT ?",
            (int(time.time()) - hours * 3600, limit)).fetchall()
    finally:
        con.close()
    return [{"time": t, "title": ti, "message": (m or "")[:400], "priority": p, "tags": tg}
            for t, ti, m, p, tg in rows]


HOMARR_DB = Path("/mnt/fast/appdata/homarr/data/db/db.sqlite")
KUMA_DB = Path("/mnt/fast/appdata/uptime-kuma/kuma.db")
KUMA_PUBLIC = "https://uptime.joe-local.com/dashboard"


def _ro_copy_query(db, sql):
    """Query a copy of a live sqlite DB (with its -wal/-shm) so the app is never locked."""
    import shutil
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        for f in db.parent.glob(db.name + "*"):
            shutil.copy2(f, td)
        con = sqlite3.connect(f"{td}/{db.name}")
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()


def links():
    """Homarr's app list (name, link, icon) and a link for every Kuma monitor.

    Monitors are matched to Homarr apps by the address they check (host:port),
    then by public hostname, then by name; anything left links to its Kuma page.
    """
    from urllib.parse import urlparse
    apps = [{"name": n, "desc": d, "icon": i, "href": h, "ping": p}
            for n, d, i, h, p in _ro_copy_query(HOMARR_DB, "SELECT name, description, icon_url, href, ping_url FROM app")]

    def hp(u):
        try:
            x = urlparse(u or "")
            return f"{x.hostname}:{x.port or (443 if x.scheme == 'https' else 80)}" if x.hostname else None
        except ValueError:
            return None
    by_ping = {hp(a["ping"]): a for a in apps if hp(a["ping"])}
    by_host = {h: a for a in apps if (h := urlparse(a["href"] or "").hostname)
               and not re.fullmatch(r"[\d.]+", h)}  # public hostnames only, never LAN IPs
    by_name = {a["name"].lower(): a for a in apps}
    mons = {}
    for mid, name, url in _ro_copy_query(KUMA_DB, "SELECT id, name, url FROM monitor WHERE type != 'group'"):
        a = by_ping.get(hp(url)) if url else None
        if not a and url:
            a = by_host.get(urlparse(url).hostname)
        if not a:
            a = by_name.get(re.sub(r"\s*\(.*\)$", "", name).lower())
        if a and "8310/api" in (url or ""):  # container checks via Glances: not the Glances app
            a = None
        mons[str(mid)] = ({"href": a["href"], "icon": a["icon"], "app": a["name"]} if a
                          else {"href": f"{KUMA_PUBLIC}/{mid}", "icon": None, "app": "Uptime Kuma"})
    return {"apps": [{k: a[k] for k in ("name", "desc", "icon", "href")} for a in apps], "monitors": mons}


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    state_file = DATA / "state.json"
    prev = None
    if state_file.exists():
        try:
            prev = json.loads(state_file.read_text())
        except Exception:
            prev = None
    state = {
        "generated_at": time.time(),
        "system": safe(system),
        "pools": safe(pools),
        "alerts": safe(alerts),
        "apps": safe(apps),
        "replication": safe(replication),
        "snapshot_tasks": safe(snapshot_tasks),
        "cronjobs": safe(cronjobs),
        "disk_temps": safe(disk_temps),
        "smart": safe(smart),
        "backup_logs": safe(backup_logs),
        "bertha": safe(bertha, prev),
        "ntfy": safe(ntfy_feed),
        "links": safe(links),
    }
    tmp = state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, default=str))
    os.chmod(tmp, 0o644)
    tmp.replace(state_file)
    errors = [k for k, v in state.items() if isinstance(v, dict) and "error" in v]
    if errors:
        print("collector: sources failed:", ", ".join(errors), file=sys.stderr)


if __name__ == "__main__":
    main()
