#!/usr/bin/env python3
"""Dockmaster: container update agent. Runs on the TrueNAS host as root.

  dockmaster.py check [--dry-run]   nightly: find updates, judge them, apply the safe ones
  dockmaster.py apply               every 5 min: apply updates Joe approved on the dashboard

Safety model
- Fixed rules decide first. Claude reads the release notes and may only move an
  update INTO the approval queue, never out of it.
- Needs approval: major version bump, unknown version, any database image, apps on
  ALWAYS_ASK, or anything Claude rates breaking / not low risk.
- Every pulled-but-not-applied image is re-tagged back to the running image, so an
  unapproved version can't start by accident (e.g. after a reboot).
- Before applying: one ZFS snapshot of fast/appdata. After: containers must be
  healthy and no Kuma monitor may newly go down; otherwise roll back to the old
  image and alert.
- Approvals come from the web container as files; each must name a pending
  proposal and its exact new image ids, or it is ignored.
"""
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE = Path("/mnt/fast/appdata/command-center")
DATA = BASE / "data"
STATE = DATA / "dockmaster"
APPROVALS = BASE / "approvals"
REPORTS = DATA / "reports" / "dockmaster"
ROOT = Path(__file__).resolve().parent
KUMA = "http://192.168.0.100:3001"
CLAUDE = os.environ.get("CC_CLAUDE", "/root/.local/bin/claude")
MODEL = os.environ.get("CC_MODEL", "sonnet")
SNAP_DATASET = "fast/appdata"
HEALTH_WAIT_S = 300

ALWAYS_ASK = {"immich", "vaultwarden", "pocket-id"}
DB_IMAGE = re.compile(r"(^|/)(postgres|mariadb|mysql|mongo|valkey|redis|immich-app/postgres)(:|$)", re.I)
SKIP_REF = re.compile(r"@sha256:|^local/")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def sh(cmd, timeout=900, check=False):
    r = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"{cmd if isinstance(cmd, str) else ' '.join(cmd)} -> {r.returncode}: {(r.stderr or r.stdout)[-600:]}")
    return r


def jload(p, default):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return default


def jsave(p, obj):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=1, default=str))
    os.chmod(tmp, 0o644)
    tmp.replace(p)


# ------------------------------------------------------------------ discovery

def containers():
    """Running containers grouped by app. TrueNAS apps are compose projects ix-<app>."""
    ids = sh("docker ps -q").stdout.split()
    info = json.loads(sh(["docker", "inspect", *ids]).stdout) if ids else []
    apps = {}
    for c in info:
        lab = c["Config"].get("Labels") or {}
        proj = lab.get("com.docker.compose.project", "")
        app = proj[3:] if proj.startswith("ix-") else proj or c["Name"].lstrip("/")
        a = apps.setdefault(app, {"app": app, "truenas": proj.startswith("ix-"),
                                  "workdir": lab.get("com.docker.compose.project.working_dir"),
                                  "files": lab.get("com.docker.compose.project.config_files"),
                                  "containers": []})
        a["containers"].append({"name": c["Name"].lstrip("/"), "ref": c["Config"]["Image"], "image": c["Image"]})
    return apps


def labels(image):
    r = sh(["docker", "image", "inspect", image])
    if r.returncode:
        return {}
    i = json.loads(r.stdout)[0]
    l = (i.get("Config") or {}).get("Labels") or {}
    return {"version": l.get("org.opencontainers.image.version") or None,
            "source": l.get("org.opencontainers.image.source") or None,
            "created": i.get("Created")}


def image_id(ref):
    r = sh(["docker", "image", "inspect", "-f", "{{.Id}}", ref])
    return r.stdout.strip() if r.returncode == 0 else None


def vtuple(v):
    """'v4.0.1' / '5.2.0-ls289' / '2.39.0' -> (4,0,1); None if no leading number."""
    m = re.match(r"^[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?", str(v or "").strip())
    return tuple(int(x or 0) for x in m.groups()) if m else None


def gh_repo(src):
    m = re.search(r"github\.com/([^/]+/[^/#?]+)", src or "")
    return m.group(1).removesuffix(".git") if m else None


def release_notes(src, old_v, new_v, limit=7000):
    repo = gh_repo(src)
    ot, nt = vtuple(old_v), vtuple(new_v)
    if not repo or not nt:
        return None, None
    url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "command-center-dockmaster", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            rels = json.load(r)
    except Exception as e:
        return None, f"https://github.com/{repo}/releases"
    picked = []
    for rel in rels:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        t = vtuple(rel.get("tag_name"))
        if t and (ot is None or t > ot) and t <= nt:
            picked.append(f"## {rel.get('tag_name')}\n{(rel.get('body') or '').strip()}")
    text = "\n\n".join(reversed(picked))[:limit] if picked else None
    return text, f"https://github.com/{repo}/releases"


def kuma_down():
    try:
        with urllib.request.urlopen(f"{KUMA}/api/status-page/heartbeat/homelab", timeout=10) as r:
            beats = json.load(r)["heartbeatList"]
        return {k for k, v in beats.items() if v and v[-1].get("status") == 0}
    except Exception:
        return set()


# ------------------------------------------------------------------ deciding

def rule_reasons(app, imgs):
    reasons = []
    if app in ALWAYS_ASK:
        reasons.append(f"{app} is on your always-ask list")
    for i in imgs:
        if DB_IMAGE.search(i["ref"]):
            reasons.append(f"{i['ref']} is a database image")
        ot, nt = vtuple(i["old_version"]), vtuple(i["new_version"])
        if ot is None or nt is None:  # missing or non-numeric (e.g. "latest"): can't tell what changed
            reasons.append(f"{i['ref']}: no version number ({i['old_version'] or '?'} → {i['new_version'] or '?'}), so the change can't be judged")
        elif nt[0] != ot[0] and ot[0] < 2000:
            reasons.append(f"{i['ref']}: major version {ot[0]} → {nt[0]}")
    return reasons


JUDGE_PROMPT = """You review container image updates for a home server and judge each one from its release notes.
You cannot run anything. For each update decide whether it is safe to apply unattended at night.
breaking=true if the notes mention: breaking changes, required manual steps, config/env var renames or removals,
database migrations that can't be undone, dropped features the user may rely on, or a required minimum version of
something else. risk: "low" (bug fixes, small features, dependency bumps), "medium" (large changes, migrations that
run automatically, behaviour changes), "high" (breaking). If there are no notes, judge from the version change only:
a patch or minor bump with no notes is "low" unless the app is critical.
Return ONLY JSON: {"<id>": {"breaking": bool, "risk": "low"|"medium"|"high", "summary": "<one or two plain sentences on what changes>", "watch": "<what to check after updating, or empty>"}}"""


def judge(cands):
    if not cands:
        return {}
    payload = json.dumps([{"id": c["id"], "app": c["app"], "images": [
        {"ref": i["ref"], "old": i["old_version"], "new": i["new_version"], "notes": i.get("notes") or "no release notes found"}
        for i in c["images"]]} for c in cands], indent=1)
    cmd = [CLAUDE, "-p", "--system-prompt", JUDGE_PROMPT, "--tools", "", "--strict-mcp-config",
           "--disable-slash-commands", "--setting-sources", "", "--model", MODEL, "--output-format", "json"]
    r = subprocess.run(cmd, input=payload, capture_output=True, text=True, timeout=900, cwd="/tmp")
    if r.returncode:
        raise RuntimeError(f"claude exited {r.returncode}: {(r.stderr or r.stdout)[-400:]}")
    meta = json.loads(r.stdout)
    t = meta.get("result", "")
    out = json.loads(t[t.find("{"): t.rfind("}") + 1])
    out["_cost"] = meta.get("total_cost_usd")
    return out


# ------------------------------------------------------------------ applying

def project_containers(a):
    proj = f"ix-{a['app']}" if a["truenas"] else a["app"]
    r = sh(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={proj}", "--format", "{{.Names}}\t{{.Status}}"])
    return [l.split("\t") for l in r.stdout.strip().splitlines() if l]


def redeploy(a):
    if a["truenas"]:
        sh(["midclt", "call", "-j", "app.redeploy", a["app"]], timeout=900, check=True)
    else:
        files = [x for f in (a.get("files") or "").split(",") if f for x in ("-f", f)]
        sh(["docker", "compose", "-p", a["app"], *files, "up", "-d"], timeout=900, check=True)


def wait_healthy(a, before_down):
    time.sleep(20)
    deadline = time.time() + HEALTH_WAIT_S
    st = []
    while time.time() < deadline:
        st = project_containers(a)
        if st and all(s.startswith("Up") and "starting" not in s and "unhealthy" not in s for _, s in st):
            break
        time.sleep(10)
    else:
        return False, f"containers not healthy after {HEALTH_WAIT_S}s: {st}"
    time.sleep(90)  # let Kuma run a check or two
    new_down = kuma_down() - before_down
    if new_down:
        return False, f"Kuma monitors went down: {sorted(new_down)}"
    return True, "; ".join(f"{n} {s}" for n, s in st)


def snapshot(tag):
    name = f"{SNAP_DATASET}@pre-dockmaster-{tag}"
    sh(["zfs", "snapshot", name], check=True)
    return name


def apply_update(p, apps, snap_tag):
    """Retag to the evaluated new images, redeploy, verify; roll back on failure."""
    a = apps.get(p["app"])
    if not a:
        return "failed", "app is no longer running"
    for i in p["images"]:
        if image_id(i["new_image"]) is None:
            return "failed", f"new image {i['new_image'][:19]} for {i['ref']} is gone (pruned?); it will be re-proposed"
    before = kuma_down()
    snap = p.get("snapshot") or snapshot(snap_tag)
    p["snapshot"] = snap
    for i in p["images"]:
        sh(["docker", "tag", i["new_image"], i["ref"]], check=True)
    try:
        redeploy(a)
        ok, detail = wait_healthy(a, before)
    except Exception as e:
        ok, detail = False, str(e)
    if ok:
        return "done", detail
    log("update failed, rolling back:", p["app"], detail)
    for i in p["images"]:
        sh(["docker", "tag", i["old_image"], i["ref"]])
    try:
        redeploy(a)
        ok2, d2 = wait_healthy(a, before)
    except Exception as e:
        ok2, d2 = False, str(e)
    return "rolled_back" if ok2 else "rollback_failed", f"{detail} | rollback: {d2}"


def ntfy(title, body, prio=3, tags="package"):
    tok = None
    for line in (BASE / "secrets.env").read_text().splitlines() if (BASE / "secrets.env").exists() else []:
        if line.startswith("NTFY_TOKEN="):
            tok = line.split("=", 1)[1].strip().strip("'\"")
    if not tok:
        return
    req = urllib.request.Request("http://192.168.0.100:2586/homelab", data=body.encode(), method="POST", headers={
        "Authorization": f"Bearer {tok}", "Title": title, "Priority": str(prio), "Tags": tags,
        "Click": os.environ.get("CC_PUBLIC_URL", "https://dashboard.joe-local.com/")})
    try:
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        log("ntfy failed:", e)


# ------------------------------------------------------------------ report

def write_report(props, run, started):
    pending = [p for p in props.values() if p["state"] == "pending"]
    bad = [p for p in run.get("results", []) if p["state"] in ("rolled_back", "rollback_failed", "failed")]
    done = [p for p in run.get("results", []) if p["state"] == "done"]
    status = "crit" if any(p["state"] == "rollback_failed" for p in bad) else "warn" if (pending or bad) else "ok"
    parts = []
    if done:
        parts.append(f"updated {', '.join(p['app'] for p in done)}")
    if pending:
        parts.append(f"{len(pending)} waiting for your approval")
    if bad:
        parts.append(f"{len(bad)} failed")
    headline = ("Everything is up to date." if not (done or pending or bad or run.get("errors")) else
                ("; ".join(parts) or "Nothing to update.").capitalize())
    findings = []
    for p in bad:
        findings.append({"severity": "crit" if p["state"] == "rollback_failed" else "warn",
                         "title": f"{p['app']}: update {p['state'].replace('_', ' ')}", "detail": p.get("result", ""),
                         "suggestion": "Check the app in Dozzle. A ZFS snapshot from before the update exists: " + str(p.get("snapshot"))})
    for p in pending:
        findings.append({"severity": "warn", "title": f"{p['app']}: {versions(p)} needs your approval",
                         "detail": "; ".join(p["reasons"]), "suggestion": p.get("summary") or "", "proposal": p["id"]})
    for p in done:
        findings.append({"severity": "info", "title": f"{p['app']} updated: {versions(p)}",
                         "detail": p.get("summary") or "", "suggestion": p.get("watch") or "Nothing to do."})
    for e in run.get("errors", []):
        findings.append({"severity": "warn", "title": "Check problem", "detail": e, "suggestion": "See logs/dockmaster.log."})
    summary = (f"Checked {run.get('checked', 0)} images in {run.get('apps', 0)} apps. "
               f"{len(run.get('candidates', []))} had updates; {len(done)} applied automatically, "
               f"{len(pending)} waiting for approval. Pinned images skipped: {', '.join(run.get('pinned', [])) or 'none'}.")
    report = {"agent": "dockmaster", "title": "Dockmaster", "role": "Container updates", "status": status,
              "headline": headline[:160], "summary": summary, "findings": findings,
              "started": started, "finished": time.time(),
              "_usage": {"cost_usd": run.get("cost"), "duration_ms": int((time.time() - started) * 1000), "model": MODEL}}
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(started))
    REPORTS.mkdir(parents=True, exist_ok=True)
    jsave(REPORTS / f"{stamp}.json", report)
    jsave(REPORTS / "latest.json", report)
    for old in sorted(REPORTS.glob("20*.json"))[:-60]:
        old.unlink()
    return report


def versions(p):
    return ", ".join(f"{i['old_version'] or '?'} → {i['new_version'] or '?'}" for i in p["images"]
                     if i["old_version"] != i["new_version"]) or "image rebuild, same version"


# ------------------------------------------------------------------ commands

def cmd_check(dry):
    started = time.time()
    props = jload(STATE / "proposals.json", {})
    apps = containers()
    run = {"checked": 0, "apps": len(apps), "pinned": [], "candidates": [], "errors": [], "results": []}
    cands = []
    pulled = {}
    for a in apps.values():
        imgs = []
        for c in a["containers"]:
            ref = c["ref"]
            if SKIP_REF.search(ref):
                run["pinned"].append(ref.split("@")[0])
                continue
            run["checked"] += 1
            if ref not in pulled:
                r = sh(["docker", "pull", "-q", ref], timeout=900)
                pulled[ref] = image_id(ref) if r.returncode == 0 else None
                if r.returncode:
                    run["errors"].append(f"pull {ref}: {(r.stderr or r.stdout).strip()[-200:]}")
            new = pulled[ref]
            if not new or new == c["image"]:
                continue
            ol, nl = labels(c["image"]), labels(new)
            imgs.append({"ref": ref, "container": c["name"], "old_image": c["image"], "new_image": new,
                         "old_version": ol.get("version"), "new_version": nl.get("version"),
                         "source": nl.get("source") or ol.get("source")})
        if imgs:
            key = a["app"] + "|" + "|".join(sorted(i["new_image"] for i in imgs))
            pid = hashlib.sha1(key.encode()).hexdigest()[:12]
            cands.append({"id": pid, "app": a["app"], "images": imgs})
    log(f"checked {run['checked']} images, {len(cands)} apps with updates")

    for c in cands:
        for i in c["images"]:
            i["notes"], i["notes_url"] = release_notes(i["source"], i["old_version"], i["new_version"])
    try:
        verdicts = judge(cands)
        run["cost"] = verdicts.pop("_cost", None)
    except Exception as e:
        verdicts = {}
        run["errors"].append(f"Claude review failed, so every update needs approval: {e}")

    snap_tag = time.strftime("%Y%m%d-%H%M%S")
    for c in cands:
        v = verdicts.get(c["id"], {})
        reasons = rule_reasons(c["app"], c["images"])
        if not v:
            reasons.append("no review of the release notes")
        elif v.get("breaking"):
            reasons.append("release notes mention breaking changes")
        elif v.get("risk") != "low":
            reasons.append(f"release notes rated {v.get('risk')} risk")
        old = props.get(c["id"], {})
        p = {**old, "id": c["id"], "app": c["app"],
             "images": [{k: i[k] for k in ("ref", "container", "old_image", "new_image", "old_version", "new_version", "notes_url")} for i in c["images"]],
             "reasons": reasons, "summary": v.get("summary"), "watch": v.get("watch"), "risk": v.get("risk"),
             "found": old.get("found") or time.time()}
        p["state"] = old.get("state") if old.get("state") in ("approved", "rejected", "done") else ("pending" if reasons else "auto")
        # supersede older pending proposals for the same app
        for k, o in props.items():
            if o["app"] == c["app"] and k != c["id"] and o["state"] in ("pending", "approved"):
                o["state"] = "superseded"
        props[c["id"]] = p
        run["candidates"].append(c["id"])

    # restore every image we did not decide to apply, so nothing unapproved can start
    for c in cands:
        if props[c["id"]]["state"] != "auto" or dry:
            for i in c["images"]:
                sh(["docker", "tag", i["old_image"], i["ref"]])

    if not dry:
        for c in cands:
            p = props[c["id"]]
            if p["state"] != "auto":
                continue
            log("auto-updating", p["app"])
            p["state"], p["result"] = apply_update(p, apps, snap_tag)
            p["applied"] = time.time()
            run["results"].append(p)
            if p["state"] != "done":
                ntfy(f"Dockmaster: {p['app']} update {p['state'].replace('_', ' ')}", p["result"][:900], 5 if p["state"] == "rollback_failed" else 4, "rotating_light")
        new_pending = [p for k, p in props.items() if p["state"] == "pending" and not p.get("notified")]
        if new_pending:
            ntfy(f"Dockmaster: {len(new_pending)} update(s) need your approval",
                 "\n".join(f"- {p['app']}: {versions(p)} ({'; '.join(p['reasons'])[:140]})" for p in new_pending))
            for p in new_pending:
                p["notified"] = time.time()
        # keep 30 days of decided proposals
        props = {k: p for k, p in props.items() if p["state"] in ("pending", "approved") or time.time() - p.get("found", 0) < 30 * 86400}
        jsave(STATE / "proposals.json", props)
        rep = write_report(props, run, started)
        log(f"dockmaster: {rep['status']} - {rep['headline']}")
    else:
        print(json.dumps({"candidates": [props[c["id"]] for c in cands], "errors": run["errors"],
                          "pinned": run["pinned"], "cost": run.get("cost")}, indent=1, default=str))


def cmd_apply():
    files = sorted(APPROVALS.glob("*.json"))
    if not files:
        return
    props = jload(STATE / "proposals.json", {})
    apps = None
    for f in files:
        a = jload(f, {})
        f.rename(f.with_suffix(".done"))
        p = props.get(str(a.get("id")))
        if not p or p["state"] != "pending" or a.get("action") not in ("approve", "reject"):
            log("ignored approval", f.name, a)
            continue
        if sorted(a.get("new_images") or []) != sorted(i["new_image"] for i in p["images"]):
            log("ignored approval with mismatched images", f.name)
            continue
        p["decided_by"], p["decided_at"] = a.get("email"), a.get("at")
        if a["action"] == "reject":
            p["state"] = "rejected"
            log("rejected", p["app"])
            continue
        apps = apps or containers()
        log("applying approved update", p["app"])
        p["state"] = "applying"
        jsave(STATE / "proposals.json", props)
        p["state"], p["result"] = apply_update(p, apps, time.strftime("%Y%m%d-%H%M%S"))
        p["applied"] = time.time()
        ok = p["state"] == "done"
        ntfy(f"Dockmaster: {p['app']} {'updated' if ok else p['state'].replace('_', ' ')}",
             f"{versions(p)}\n{p['result'][:700]}", 3 if ok else 5, "white_check_mark" if ok else "rotating_light")
    jsave(STATE / "proposals.json", props)
    for old in APPROVALS.glob("*.done"):
        if time.time() - old.stat().st_mtime > 30 * 86400:
            old.unlink()


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("check", "apply"):
        sys.exit("usage: dockmaster.py check [--dry-run] | apply")
    STATE.mkdir(parents=True, exist_ok=True)
    lock = open(STATE / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another dockmaster run is active; exiting")
        return
    if sys.argv[1] == "check":
        cmd_check("--dry-run" in sys.argv)
    else:
        cmd_apply()


if __name__ == "__main__":
    main()
