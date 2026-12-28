#!/usr/bin/env python3
"""Command Center web server. It serves the dashboard and a JSON overview built
from the host collector's state.json, the agents' reports, and live calls to
Glances and Uptime Kuma. Standard library only.

The one write action: approving or rejecting a Dockmaster update proposal.
It is accepted only with a valid Cloudflare Access token (RS256, verified here
against the team's published keys) for the configured approver email, and only
writes a small request file to /approvals; the host applies it.
"""
import base64
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.request
from collections import deque
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DATA = Path(os.environ.get("CC_DATA", "/data"))
STATIC = Path(__file__).resolve().parent / "static"
GLANCES = os.environ.get("CC_GLANCES", "http://192.168.0.100:8310/api/5")
KUMA = os.environ.get("CC_KUMA", "http://192.168.0.100:3001")
KUMA_SLUG = os.environ.get("CC_KUMA_SLUG", "homelab")
PORT = int(os.environ.get("CC_PORT", "8080"))
APPROVALS = Path(os.environ.get("CC_APPROVALS", "/approvals"))
ACCESS_TEAM = os.environ.get("CC_ACCESS_TEAM", "").rstrip("/")      # https://<team>.cloudflareaccess.com
APPROVER = os.environ.get("CC_APPROVER_EMAIL", "").strip().lower()
SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")
SAMPLE_EVERY = 15          # seconds between telemetry samples
HISTORY = deque(maxlen=4 * 60 * 6)   # 6 hours at 15 s
_cache = {}
_lock = threading.Lock()


def fetch(url, timeout=8):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def cached(key, ttl, fn):
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    try:
        val = fn()
    except Exception as e:
        val = {"error": f"{type(e).__name__}: {e}"[:200]}
    with _lock:
        _cache[key] = (now, val)
    return val


def unwrap(d):
    return d.get("data", d) if isinstance(d, dict) else d


def glances_live():
    ql = fetch(f"{GLANCES}/quicklook")
    mem = fetch(f"{GLANCES}/mem")
    load = fetch(f"{GLANCES}/load")
    net = unwrap(fetch(f"{GLANCES}/network"))
    sensors = unwrap(fetch(f"{GLANCES}/sensors"))
    cores = [s["value"] for s in sensors if s.get("label", "").startswith(("Core", "Package"))]
    return {
        "cpu": ql.get("cpu"), "cpu_name": ql.get("cpu_name"), "cores": ql.get("cpu_log_core"),
        "mem": mem.get("percent"), "mem_total": mem.get("total"), "mem_used": mem.get("used"),
        "load": [load.get("min1"), load.get("min5"), load.get("min15")],
        "cpu_temp": max(cores) if cores else None,
        "net_rx": sum(i.get("bytes_recv", 0) for i in net),
        "net_tx": sum(i.get("bytes_sent", 0) for i in net),
        "link_bps": max((i.get("bytes_speed_rate_per_sec") or 0) for i in net) if net else None,
    }


def containers():
    out = []
    for c in unwrap(fetch(f"{GLANCES}/containers")):
        out.append({"name": c["name"], "status": c.get("status"),
                    "cpu": round(float(c.get("cpu_percent") or 0), 1),
                    "mem": int(float(c.get("memory_usage_no_cache") or c.get("memory_usage") or 0)),
                    "started": c.get("started_at"),
                    "image": str(c.get("image", "")).strip("[]'\"")})
    return sorted(out, key=lambda c: c["name"])


def kuma():
    page = fetch(f"{KUMA}/api/status-page/{KUMA_SLUG}")
    hb = fetch(f"{KUMA}/api/status-page/heartbeat/{KUMA_SLUG}")
    beats, uptime = hb.get("heartbeatList", {}), hb.get("uptimeList", {})
    groups = []
    for g in page.get("publicGroupList", []):
        mons = []
        for m in g.get("monitorList", []):
            b = beats.get(str(m["id"])) or []
            last = b[-1] if b else {}
            mons.append({"id": m["id"], "name": m["name"], "status": last.get("status"),
                         "ping": last.get("ping"), "msg": (last.get("msg") or "")[:140],
                         "time": last.get("time"),
                         "recent": [x.get("status") for x in b[-30:]],
                         "uptime24": uptime.get(f'{m["id"]}_24')})
        if mons:
            groups.append({"name": g["name"], "monitors": mons})
    return groups


def b64u(x):
    return base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))


def access_keys():
    return cached("access_keys", 3600, lambda: {k["kid"]: k for k in fetch(f"{ACCESS_TEAM}/cdn-cgi/access/certs")["keys"]})


def access_email(token):
    """Verify a Cloudflare Access JWT; return the approver email or None."""
    if not (token and ACCESS_TEAM and APPROVER):
        return None
    try:
        h64, p64, s64 = token.split(".")
        head, claims, sig = json.loads(b64u(h64)), json.loads(b64u(p64)), b64u(s64)
        if head.get("alg") != "RS256":
            return None
        keys = access_keys()
        if isinstance(keys, dict) and "error" in keys:
            return None
        key = keys.get(head.get("kid"))
        if not key:
            return None
        n, e = int.from_bytes(b64u(key["n"]), "big"), int.from_bytes(b64u(key["e"]), "big")
        k = (n.bit_length() + 7) // 8
        em = pow(int.from_bytes(sig, "big"), e, n).to_bytes(k, "big")
        t = SHA256_PREFIX + hashlib.sha256(f"{h64}.{p64}".encode()).digest()
        want = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
        if not hmac.compare_digest(em, want):
            return None
        now = time.time()
        if claims.get("iss") != ACCESS_TEAM or claims.get("exp", 0) < now or claims.get("nbf", 0) > now + 60:
            return None
        email = str(claims.get("email", "")).lower()
        return email if email == APPROVER else None
    except Exception:
        return None


def proposals():
    p = read_json(DATA / "dockmaster" / "proposals.json") or {}
    keep = [x for x in p.values() if x.get("state") in ("pending", "approved", "applying")
            or time.time() - float(x.get("applied") or x.get("found") or 0) < 3 * 86400]
    for x in keep:
        x["queued"] = any(APPROVALS.glob(f"{x['id']}-*.json"))
    return sorted(keep, key=lambda x: (x.get("state") != "pending", -float(x.get("found") or 0)))


def read_json(p):
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


def reports():
    out = {}
    base = DATA / "reports"
    if base.exists():
        for d in sorted(base.iterdir()):
            latest = read_json(d / "latest.json")
            if latest:
                hist = sorted(d.glob("20*.json"))[-14:]
                latest["history"] = [{"file": h.name, "status": (read_json(h) or {}).get("status")} for h in hist]
                out[d.name] = latest
    return out


def sampler():
    while True:
        try:
            g = glances_live()
            with _lock:
                _cache["glances"] = (time.time(), g)
            HISTORY.append({"t": int(time.time()), "cpu": g["cpu"], "mem": g["mem"],
                            "rx": g["net_rx"], "tx": g["net_tx"]})
        except Exception:
            pass
        time.sleep(SAMPLE_EVERY)


def overview():
    return {
        "now": time.time(),
        "state": read_json(DATA / "state.json"),
        "reports": reports(),
        "glances": cached("glances", 10, glances_live),
        "containers": cached("containers", 20, containers),
        "kuma": cached("kuma", 20, kuma),
        "history": list(HISTORY),
        "proposals": proposals(),
    }


class Handler(SimpleHTTPRequestHandler):
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".woff2": "font/woff2", ".js": "text/javascript", ".svg": "image/svg+xml"}

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(STATIC), **kw)

    def log_message(self, fmt, *args):
        pass  # quiet; Dozzle shows errors only

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def send_json(self, obj, code=200):
        body = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            st = read_json(DATA / "state.json") or {}
            age = time.time() - float(st.get("generated_at") or 0)
            return self.send_json({"ok": age < 900, "state_age_s": int(age)}, 200 if age < 900 else 503)
        if path == "/api/overview":
            return self.send_json(overview())
        if path == "/api/whoami":
            email = access_email(self.headers.get("Cf-Access-Jwt-Assertion"))
            return self.send_json({"can_approve": bool(email)})
        if path.startswith("/api/report/"):
            parts = path.split("/")
            if len(parts) == 5 and parts[3].isalnum() and parts[4].replace("-", "").replace(".json", "").isdigit():
                p = DATA / "reports" / parts[3] / parts[4]
                if p.exists():
                    return self.send_json(read_json(p))
            return self.send_json({"error": "not found"}, 404)
        return super().do_GET()

    def do_POST(self):
        if self.path != "/api/proposal" or self.headers.get("X-CC-Action") != "1" \
                or not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self.send_json({"error": "not allowed"}, 403)
        email = access_email(self.headers.get("Cf-Access-Jwt-Assertion"))
        if not email:
            return self.send_json({"error": "Approvals only work at the dashboard's public address, signed in through Cloudflare Access."}, 403)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n, 2048)))
            pid, action = str(body.get("id", "")), body.get("action")
        except Exception:
            return self.send_json({"error": "bad request"}, 400)
        if action not in ("approve", "reject") or not pid.isalnum():
            return self.send_json({"error": "bad request"}, 400)
        p = (read_json(DATA / "dockmaster" / "proposals.json") or {}).get(pid)
        if not p or p.get("state") != "pending":
            return self.send_json({"error": "That proposal is no longer waiting for a decision."}, 409)
        req = {"id": pid, "action": action, "email": email, "at": time.time(),
               "new_images": [i["new_image"] for i in p["images"]]}
        f = APPROVALS / f"{pid}-{int(time.time())}.json"
        f.write_text(json.dumps(req))
        word = "Approved" if action == "approve" else "Rejected"
        return self.send_json({"ok": True, "message": f"{word}. The host picks this up within 5 minutes."})


if __name__ == "__main__":
    threading.Thread(target=sampler, daemon=True).start()
    print(f"command-center listening on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
