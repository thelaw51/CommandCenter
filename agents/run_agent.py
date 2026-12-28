#!/usr/bin/env python3
"""Run one Command Center agent: gather facts, ask Claude, save a report.

Usage: run_agent.py <agent> [--dry-run]   (agents: see AGENTS below)

The agent is report-only by construction: Claude is started with no tools,
no MCP servers, no settings and no memory. It only sees the facts bundle
built here and returns JSON. Facts are gathered with read-only commands.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("CC_DATA", "/mnt/fast/appdata/command-center/data"))
SECRETS = Path(os.environ.get("CC_SECRETS", "/mnt/fast/appdata/command-center/secrets.env"))
KUMA = "http://192.168.0.100:3001"
NTFY = "http://192.168.0.100:2586/homelab"
CLAUDE = os.environ.get("CC_CLAUDE", "/root/.local/bin/claude")
MODEL = os.environ.get("CC_MODEL", "sonnet")
KEEP_REPORTS = 60


def sh(cmd, timeout=60):
    try:
        out = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True,
                             text=True, timeout=timeout)
        return (out.stdout + (("\n[stderr] " + out.stderr) if out.stderr.strip() else "")).strip()
    except Exception as e:
        return f"[failed: {e}]"


def midclt(method, *args):
    try:
        return json.loads(sh(["midclt", "call", method, *[json.dumps(a) for a in args]]))
    except Exception as e:
        return {"error": str(e)}


def state():
    return json.loads((DATA / "state.json").read_text())


def kuma_status():
    """Monitor name, group and latest heartbeat from the public status page."""
    def get(path):
        with urllib.request.urlopen(KUMA + path, timeout=10) as r:
            return json.load(r)
    page = get("/api/status-page/homelab")
    beats = get("/api/status-page/heartbeat/homelab")["heartbeatList"]
    out = []
    for g in page.get("publicGroupList", []):
        for m in g.get("monitorList", []):
            hb = (beats.get(str(m["id"])) or [{}])[-1]
            out.append({"group": g["name"], "id": m["id"], "name": m["name"],
                        "status": {0: "DOWN", 1: "UP", 2: "PENDING", 3: "MAINTENANCE"}.get(hb.get("status"), "NO DATA"),
                        "last": hb.get("time"), "msg": (hb.get("msg") or "")[:160]})
    return out


# ---------------------------------------------------------------- fact builders

def facts_vault():
    s = state()
    kuma = []
    try:
        kuma = [m for m in kuma_status() if m["group"] == "Backups"]
    except Exception as e:
        kuma = [{"error": str(e)}]
    rclone = sh("RCLONE_CONFIG=/mnt/fast/backup/rclone.conf rclone about hetzner: --json", 60)
    bertha_smart = Path("/mnt/fast/backup/logs/.bertha-smart-problems")
    last_scrub = Path("/mnt/fast/backup/logs/.bertha-last-scrub")
    return {
        "now": time.strftime("%Y-%m-%d %H:%M %Z"),
        "pools": s.get("pools"),
        "replication_tasks": s.get("replication"),
        "snapshot_tasks": s.get("snapshot_tasks"),
        "backup_cron_jobs": [c for c in s.get("cronjobs", []) if isinstance(c, dict)],
        "latest_backup_logs": s.get("backup_logs"),
        "kuma_backup_and_storage_monitors": kuma,
        "edna_smart_problems": s.get("smart"),
        "disk_temperatures_c": s.get("disk_temps"),
        "bertha": s.get("bertha"),
        "bertha_smart_problems": bertha_smart.read_text()[:2000] if bertha_smart.exists() else "none recorded",
        "bertha_last_scrub": last_scrub.read_text().strip() if last_scrub.exists() else "unknown",
        "hetzner_storage_box_usage": rclone[:600],
        "truenas_alerts": s.get("alerts"),
    }


def tunnel_hostnames():
    logs = sh("docker logs cloudflared 2>&1 | grep 'Updated to new configuration' | tail -1", 30)
    m = re.search(r'config="(.*)"', logs)
    if not m:
        return {"error": "no tunnel config line found"}
    try:
        cfg = json.loads(m.group(1).replace('\\"', '"'))
    except Exception as e:
        return {"error": f"parse: {e}"}
    return [{"hostname": i.get("hostname"), "service": i.get("service")}
            for i in cfg.get("ingress", []) if i.get("hostname")]


def container_risks():
    ids = sh("docker ps -q").split()
    if not ids:
        return []
    data = json.loads(sh(["docker", "inspect", *ids], 60))
    out = []
    for c in data:
        hc = c["HostConfig"]
        mounts = [f'{m.get("Source")}:{m.get("Destination")}:{"rw" if m.get("RW") else "ro"}'
                  for m in c.get("Mounts", [])
                  if "docker.sock" in (m.get("Source") or "") or m.get("Source") in ("/", "/etc", "/root")]
        out.append({
            "name": c["Name"].lstrip("/"),
            "image": c["Config"]["Image"],
            "privileged": hc.get("Privileged"),
            "network_mode": hc.get("NetworkMode"),
            "cap_add": hc.get("CapAdd"),
            "restart": (hc.get("RestartPolicy") or {}).get("Name"),
            "user": c["Config"].get("User") or "root(default)",
            "sensitive_mounts": mounts,
            "published_ports": sorted({f'{b[0]["HostIp"] or "0.0.0.0"}:{b[0]["HostPort"]}->{p}'
                                       for p, b in (hc.get("PortBindings") or {}).items() if b}),
        })
    return out


GUARDIAN_CONTEXT = """Decisions Joe already made (don't report these as problems):
- public_probe classes: access_gated = Cloudflare Access login (Pocket ID passkey or Google). app_login = the app
  redirects to its own login page. auth_required = 401 without credentials. served_200 = the page loads without a
  redirect; many SPAs (Jellyfin, Immich, Seerr, Tracearr, Fladder, Grimmory, Gitea, Shelfmark, Nextcloud, Pocket ID,
  Vaultwarden, ntfy) render their login client-side, so 200 alone is NOT an exposure. Judge served_200 hosts by what
  the app is. dead = 5xx/530/timeout: the route points at nothing and should be removed.
- Media and family apps are public on purpose so family can use them from TV and phone apps: jellyfin, jellykids,
  immich, seer, wizarr, fladder, audiobookshelf, readmeabook, grim (Grimmory), shelfmark, cinema, earmarked,
  tracearr, next, paperless, gitea, homarr (Pocket ID only), logs (Dozzle, own OIDC; must stay public for its MCP
  connector), id (Pocket ID), ntfy, vault (Vaultwarden; only /admin is Access-gated).
- home.joe-local.com (Home Assistant) public without Access: known and accepted for now.
- Admin apps (sonarr, rad, prowlarr, bazarr, qbit, sabnzbd, uptime, stat, glances, truenas, shelfarr, dashboard) MUST be
  access_gated; on the LAN they run without their own login, so if one of them is not access_gated, that's crit.
- paperless-mcp is protected by an Access app with managed OAuth (401 at the edge is correct).
- Gitea open registration is already disabled. Homarr needs the Docker socket for its container widgets (known;
  a socket proxy is on the wish list). The Gitea runner needs the socket for CI jobs; only Joe's repos use it.
- Container and app image updates belong to the Dockmaster agent, which checks and applies them nightly:
  never report them. TrueNAS system (OS) updates are still yours to report.
- Glances uses host networking on purpose. Kuma 'Cloudflare Access gate' monitors must be UP; they go DOWN if
  Access stops gating."""


def probe_hostnames(hosts):
    """One unauthenticated GET per public hostname, no redirects followed."""
    from concurrent.futures import ThreadPoolExecutor

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None
    opener = urllib.request.build_opener(NoRedirect)

    def one(h):
        name = h["hostname"]
        try:
            r = opener.open(urllib.request.Request(f"https://{name}/", headers={"User-Agent": "command-center"}), timeout=15)
            code, loc = r.status, r.headers.get("Location", "")
        except urllib.error.HTTPError as e:
            code, loc = e.code, e.headers.get("Location", "") or ""
        except Exception as e:
            return {"hostname": name, "class": "dead", "detail": str(e)[:120]}
        if code in (301, 302, 303, 307, 308):
            cls = "access_gated" if "cloudflareaccess.com" in loc else "app_login" if name in loc or "://" not in loc else "redirect_elsewhere"
        elif code in (401, 403):
            cls = "auth_required"
        elif code < 400:
            cls = "served_200"
        else:
            cls = "dead"
        return {"hostname": name, "origin": h.get("service"), "class": cls, "code": code, "location": loc[:100]}
    listening = set(re.findall(r":(\d+)\s*$", sh("ss -tlnH | awk '{print $4}'", 20), re.M))
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(one, hosts))
    for r in res:
        m = re.match(r"https?://192\.168\.0\.100:(\d+)", r.get("origin") or "")
        if m:
            r["origin_port_listening"] = m.group(1) in listening
    return res


def kuma_db_monitors(pattern):
    """Latest heartbeat for matching Kuma monitors, read from a copy of kuma.db."""
    import shutil
    import sqlite3
    import tempfile
    src = Path("/mnt/fast/appdata/uptime-kuma")
    with tempfile.TemporaryDirectory() as td:
        for f in src.glob("kuma.db*"):
            shutil.copy2(f, td)
        con = sqlite3.connect(f"{td}/kuma.db")
        try:
            rows = con.execute(
                "SELECT m.id, m.name, m.active, h.status, h.time, h.msg FROM monitor m "
                "LEFT JOIN heartbeat h ON h.id = (SELECT id FROM heartbeat WHERE monitor_id = m.id "
                "ORDER BY time DESC LIMIT 1)").fetchall()
        finally:
            con.close()
    rx = re.compile(pattern, re.I)
    st = {0: "DOWN", 1: "UP", 2: "PENDING", 3: "MAINTENANCE"}
    return [{"id": i, "name": n, "active": bool(a), "status": st.get(s, "NO DATA"), "last": t, "msg": (m or "")[:160]}
            for i, n, a, s, t, m in rows if rx.search(n or "")]


def facts_guardian():
    s = state()
    ssh = midclt("ssh.config")
    if isinstance(ssh, dict):
        ssh = {k: ssh.get(k) for k in ("tcpport", "passwordauth", "kerberosauth", "tcpfwd",
                                       "weak_ciphers", "options", "password_login_groups")}
    users = midclt("user.query", [["local", "=", True]])
    if isinstance(users, list):
        users = [{"username": u["username"], "uid": u["uid"], "builtin": u["builtin"],
                  "locked": u["locked"], "password_disabled": u["password_disabled"],
                  "ssh_password_enabled": u.get("ssh_password_enabled"),
                  "has_ssh_key": bool(u.get("sshpubkey")), "sudo": u.get("sudo_commands") or u.get("sudo_commands_nopasswd"),
                  "groups": u.get("groups")}
                 for u in users if not u["builtin"] or u["username"] in ("root",) ]
    hosts = tunnel_hostnames()
    return {
        "now": time.strftime("%Y-%m-%d %H:%M %Z"),
        "truenas_version": (s.get("system") or {}).get("version"),
        "truenas_alerts": s.get("alerts"),
        "ssh_service_config": ssh,
        "local_users": users,
        "listening_tcp_ports_on_host": sh("ss -tlnH | awk '{print $4}' | sort -u", 20),
        "containers": container_risks(),
        "cloudflare_tunnel_hostnames": hosts,
        "public_probe": probe_hostnames(hosts) if isinstance(hosts, list) else hosts,
        "kuma_tunnel_and_access_monitors": kuma_db_monitors(r"tunnel|Access|Pocket ID|Vaultwarden"),
        "apps": [{"name": a.get("name"), "state": a.get("state")} for a in s.get("apps") or [] if isinstance(a, dict)],
        "context": GUARDIAN_CONTEXT,
    }


AGENTS = {
    "vault": {"title": "Vault", "role": "Storage & backups", "facts": facts_vault},
    "guardian": {"title": "Guardian", "role": "Security review", "facts": facts_guardian},
}

SCHEMA = """Return ONLY a JSON object, no prose, no code fence:
{"status": "ok" | "warn" | "crit",
 "headline": "<one sentence, max 120 chars>",
 "summary": "<2-4 plain-English sentences>",
 "findings": [{"severity": "info" | "warn" | "crit", "title": "<short>",
               "detail": "<what you saw, citing the fact>",
               "suggestion": "<what Joe could do; never claim you did it>"}]}
Order findings most severe first. Use at most 8. If everything is fine, say so and keep findings short."""


def ask_claude(agent, facts):
    prompt_file = ROOT / "prompts" / f"{agent}.md"
    system = prompt_file.read_text() + "\n\n" + SCHEMA
    payload = "FACTS (JSON, gathered just now by read-only commands):\n" + json.dumps(facts, default=str, indent=1)
    cmd = [CLAUDE, "-p", "--system-prompt", system, "--tools", "", "--strict-mcp-config",
           "--disable-slash-commands", "--setting-sources", "", "--model", MODEL,
           "--output-format", "json"]
    out = subprocess.run(cmd, input=payload, capture_output=True, text=True, timeout=600,
                         cwd="/tmp")
    if out.returncode != 0:
        raise RuntimeError(f"claude exited {out.returncode}: {out.stderr[-500:] or out.stdout[-500:]}")
    meta = json.loads(out.stdout)
    text = meta.get("result", "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    report = json.loads(text[text.find("{"): text.rfind("}") + 1])
    report["_usage"] = {"cost_usd": meta.get("total_cost_usd"), "duration_ms": meta.get("duration_ms"),
                        "model": MODEL}
    return report


def ntfy_token():
    if not SECRETS.exists():
        return None
    for line in SECRETS.read_text().splitlines():
        if line.startswith("NTFY_TOKEN="):
            return line.split("=", 1)[1].strip().strip("'\"")
    return None


def notify(agent, report):
    tok = ntfy_token()
    if not tok:
        return "no token"
    meta = AGENTS[agent]
    body = report["headline"] + "\n" + "\n".join(
        f'- [{f["severity"]}] {f["title"]}' for f in report.get("findings", []) if f["severity"] != "info")
    req = urllib.request.Request(NTFY, data=body.encode(), method="POST", headers={
        "Authorization": f"Bearer {tok}",
        "Title": f'{meta["title"]} ({meta["role"]}): {report["status"].upper()}',
        "Priority": "4" if report["status"] == "crit" else "3",
        "Tags": "rotating_light" if report["status"] == "crit" else "warning",
        "Click": os.environ.get("CC_PUBLIC_URL", "https://dashboard.joe-local.com/"),
    })
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def fingerprint(report):
    return report["status"] + "|" + "|".join(sorted(
        f["title"] for f in report.get("findings", []) if f["severity"] != "info"))


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in AGENTS:
        sys.exit(f"usage: run_agent.py <{'|'.join(AGENTS)}> [--dry-run]")
    agent = sys.argv[1]
    dry = "--dry-run" in sys.argv
    started = time.time()
    facts = AGENTS[agent]["facts"]()
    if dry:
        print(json.dumps(facts, default=str, indent=1))
        return
    outdir = DATA / "reports" / agent
    outdir.mkdir(parents=True, exist_ok=True)
    latest = outdir / "latest.json"
    prev = json.loads(latest.read_text()) if latest.exists() else None
    try:
        report = ask_claude(agent, facts)
    except Exception as e:
        report = {"status": "warn", "headline": "Agent run failed", "summary": str(e)[:500],
                  "findings": [{"severity": "warn", "title": "Agent run failed",
                                "detail": str(e)[:500], "suggestion": "Check the agent log."}]}
    report.update({"agent": agent, "title": AGENTS[agent]["title"], "role": AGENTS[agent]["role"],
                   "started": started, "finished": time.time()})
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(started))
    for p in (outdir / f"{stamp}.json", latest):
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(report, indent=1))
        os.chmod(tmp, 0o644)
        tmp.replace(p)
    for old in sorted(outdir.glob("20*.json"))[:-KEEP_REPORTS]:
        old.unlink()
    if report["status"] != "ok" and (prev is None or fingerprint(prev) != fingerprint(report)):
        try:
            print("ntfy:", notify(agent, report))
        except Exception as e:
            print("ntfy failed:", e, file=sys.stderr)
    print(f'{agent}: {report["status"]} - {report["headline"]}')


if __name__ == "__main__":
    main()
