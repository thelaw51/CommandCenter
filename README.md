# Command Center

A homelab operations dashboard for **edna** (TrueNAS SCALE), with a small fleet of AI agents that review the lab and write reports. It's modelled on the "Homelab Operations Assistant" idea, and built on the monitoring that already runs here (Uptime Kuma, Glances, ntfy, TrueNAS).

**Vault and Guardian are report-only by design. Dockmaster is the one agent that acts (container updates, with rules, approval and rollback; see below).** Each one is a headless Claude run with **no tools, no MCP servers, no settings and no memory**. It sees only a bundle of facts gathered by read-only commands, and it returns JSON. Nothing in this repo changes the system.

```
        cron (host)                                   TrueNAS app "command-center"
 ┌──────────────────────────┐                     ┌───────────────────────────────┐
 │ collector/collect.py */5 │──► data/state.json ─►│ app/server.py  :8098          │
 │  midclt, backup logs,    │                     │  + live Glances & Kuma APIs   │──► browser
 │  ntfy cache, Bertha IPMI │                     │  dashboard (app/static)       │
 └──────────────────────────┘                     └───────────────────────────────┘
 ┌──────────────────────────┐      data/reports/<agent>/latest.json ▲
 │ agents/run_agent.py X    │──────────────────────────────────────┘
 │  facts → claude -p       │──► ntfy "homelab" (only when status ≠ ok and changed)
 └──────────────────────────┘
```

## Agents

| Agent | Role | Schedule | Facts it sees |
|---|---|---|---|
| Sentinel | Health | live | Uptime Kuma status page (no AI) |
| **Vault** | Storage & backups | daily 09:47 | pools, snapshot and replication tasks, Hetzner and Bertha log tails, Kuma backup monitors, SMART, disk temperatures, storage box usage |
| **Guardian** | Security review | Mondays 10:13 | SSH config, local users and sudo, listening ports, risky container settings, tunnel hostnames + an unauthenticated probe of each one (Access gated / app login / open / dead), Kuma tunnel and Access-gate monitors, pending updates |
| **Dockmaster** | Container updates (**acts**) | nightly 04:40 check; approvals applied every 5 min | pulls every app's image tag, compares with the running image, version labels, GitHub release notes between versions |
| Caretaker, Netwatch, Archivist | planned | | |

Runs use the Claude subscription login on edna (no API key), so they count toward plan usage limits and are not billed per run. Claude Code reports an API-price equivalent of about $0.04–0.10 per run (Sonnet). A run takes 15–30 s. Reports are kept in `data/reports/<agent>/` (the last 60). The dashboard shows the latest one and the earlier runs.

### Adding an agent
1. Write `agents/prompts/<name>.md`: who it is, the setup, what to judge, and what is normal.
2. Add a `facts_<name>()` function and an entry in `AGENTS` in `agents/run_agent.py`. Use read-only commands only.
3. Run `python3 agents/run_agent.py <name> --dry-run` to see the facts, then run it for real.
4. Add a TrueNAS cron job.

## Dockmaster: how updates are decided and applied

`agents/dockmaster.py check` (cron 11, 04:40) and `apply` (cron 12, every 5 min).

1. **Fixed rules first.** An update needs approval when there's a major version bump, the version isn't a number (e.g. Gluetun's `latest`), it's a database image (postgres, mariadb, mysql, mongo, valkey, redis), or the app is on `ALWAYS_ASK` (immich, vaultwarden, pocket-id).
2. **Then Claude** reads the release notes between the two versions. It can only add an update to the approval queue (breaking, or not low risk), never take one out.
3. **Nothing unapproved can start:** every image pulled but not applied is re-tagged to the running image.
4. **Applying:** ZFS snapshot `fast/appdata@pre-dockmaster-<ts>`, retag, `app.redeploy`, then all containers must be healthy within 5 min and no Kuma monitor may newly go down. Otherwise it **rolls back** to the old image and sends an ntfy alert.
5. **Approvals:** dashboard buttons → `POST /api/proposal`. Only accepted with a valid Cloudflare Access JWT (RS256 verified in `server.py` against the team keys, issuer, expiry, approver email from `web.env`) and the `X-CC-Action` header. The web container writes a request file to `approvals/`; the host checks it names a pending proposal and its exact new image ids before applying.

Pinned images (digests, `local/`) are skipped and listed. Dry run: `python3 agents/dockmaster.py check --dry-run` (prints proposals, applies nothing, restores tags).

## Layout on edna

| Path | What |
|---|---|
| `/mnt/fast/appdata/command-center/repo` | this repo (git remote `github-command-center:thelaw51/CommandCenter`) |
| `/mnt/fast/appdata/command-center/data` | `state.json`, `reports/` (not in git) |
| `/mnt/fast/appdata/command-center/secrets.env` | `NTFY_TOKEN` for ntfy user `commandcenter` (write-only, topic homelab), root 600 |
| `/mnt/fast/appdata/_newcompose/command-center.yaml` | the deployed copy of `deploy/command-center.yaml` |

The dashboard font is Schibsted Grotesk (SIL Open Font License), self-hosted in `app/static/fonts/` so the page makes no outside requests.

TrueNAS cron jobs (root): id 8 collector every 5 min, id 9 Vault daily 09:47, id 10 Guardian Mondays 10:13, id 11 Dockmaster check 04:40, id 12 Dockmaster apply every 5 min. Logs in `/mnt/fast/appdata/command-center/logs/`.

## Run by hand

```sh
python3 collector/collect.py                       # refresh state.json
python3 agents/run_agent.py vault --dry-run        # show the facts only
python3 agents/run_agent.py guardian               # real run, saves a report
CC_DATA=/mnt/fast/appdata/command-center/data CC_PORT=18098 python3 -I app/server.py   # dev server
```

## Security notes
- The web app is read-only (GET only, no POST), runs as uid 1000 with a read-only root filesystem and no capabilities, and mounts its code and data `:ro`. It's Public at https://dashboard.joe-local.com behind Cloudflare Access ("Homelab admin" app, Pocket ID passkey). Kuma monitor 58 goes DOWN if Access ever stops gating it, and Guardian treats it as an admin app (crit if not gated).
- The agents run as root on the host, because they need `midclt` and `docker inspect`. Claude itself gets no tools; only the Python fact builders touch the system, and they only read.
- The app has no Python dependencies (standard library only).
