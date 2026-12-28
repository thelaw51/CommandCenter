{
"use strict";
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const GB = 1024 ** 3;
const size = (b) => b == null ? "–" : b >= 1024 ** 4 ? `${(b / 1024 ** 4).toFixed(1)} TB` : b >= GB ? `${(b / GB).toFixed(1)} GB` : `${Math.round(b / 1024 ** 2)} MB`;
const mbs = (b) => b == null ? "–" : (b / 1e6).toFixed(b >= 1e7 ? 0 : 1);
const secs = (t) => typeof t === "string" ? Date.parse(t.replace(" ", "T")) / 1000 : t;
const ago = (t) => {
  if (!t) return "never";
  const s = Date.now() / 1000 - secs(t);
  if (s < 90) return "just now";
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 129600) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
};
const hm = (t) => new Date(secs(t) * 1000).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
const dayName = (t) => {
  const d = new Date(secs(t) * 1000), today = new Date();
  const diff = Math.round((new Date(today.toDateString()) - new Date(d.toDateString())) / 864e5);
  return diff === 0 ? "Today" : diff === 1 ? "Yesterday" : d.toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "short" });
};
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
const words = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"];
const nw = (n) => words[n] || String(n);
const clip = (s, n) => { s = String(s ?? ""); return s.length <= n ? s : s.slice(0, s.lastIndexOf(" ", n)).replace(/[,;:.]$/, "") + "…"; };
const arr = (v) => (Array.isArray(v) ? v : []);
const RUNNING = new Set(["running", "healthy"]);

let D = null;
const L = () => ((D && D.state && D.state.links) || {});
const appHref = (name) => (arr(L().apps).find((a) => a.name.toLowerCase() === name.toLowerCase()) || {}).href;
const monLink = (id) => (L().monitors || {})[String(id)] || {};
const safeHref = (u) => (/^https?:\/\//.test(u || "") ? u : null);
const ext = (u, text, cls = "") => safeHref(u) ? `<a class="${cls}" href="${esc(u)}" target="_blank" rel="noopener">${text}</a>` : text;
const openAgents = new Set();
let sort = { k: "cpu", dir: -1 };

/* ---------- what needs attention, from every source ---------- */
function issues(d) {
  const out = [], st = d.state || {};
  const mons = arr(d.kuma).flatMap((g) => g.monitors.map((m) => ({ ...m, group: g.name })));
  for (const m of mons) {
    if (m.status === 0) out.push({ rank: 0, src: "Uptime Kuma", what: `<b>${esc(m.name)}</b> is down`, more: m.msg, sev: "Down", href: monLink(m.id).href, go: monLink(m.id).app });
    else if (m.status === 2) out.push({ rank: 2, src: "Uptime Kuma", what: `<b>${esc(m.name)}</b> is retrying`, more: m.msg, sev: "Pending", minor: true, href: monLink(m.id).href, go: monLink(m.id).app });
  }
  for (const a of arr(st.alerts)) {
    if (a.level === "INFO") continue;
    out.push({ rank: a.level === "CRITICAL" ? 0 : 1, src: "TrueNAS", what: `<b>${esc(a.text)}</b>`, sev: a.level === "CRITICAL" ? "Critical" : "Warning", href: appHref("TrueNAS"), go: "TrueNAS" });
  }
  for (const p of arr(st.pools)) {
    if (!p.healthy) out.push({ rank: 0, src: "Storage", what: `<b>${esc(p.name)}</b> pool is ${esc(p.status)}`, sev: "Critical", href: appHref("TrueNAS") && appHref("TrueNAS") + "/ui/storage", go: "TrueNAS" });
    else if (p.used_pct >= 80) out.push({ rank: 1, src: "Storage", what: `<b>${esc(p.name)}</b> is ${p.used_pct}% full`, sev: "Warning", href: appHref("TrueNAS") && appHref("TrueNAS") + "/ui/storage", go: "TrueNAS" });
  }
  for (const r of arr(st.replication)) if (r.state === "ERROR") out.push({ rank: 0, src: "Backups", what: `<b>${esc(r.name)}</b> replication failed`, more: r.error, sev: "Failed", href: appHref("TrueNAS") && appHref("TrueNAS") + "/ui/data-protection", go: "TrueNAS" });
  const het = (st.backup_logs || {}).hetzner;
  if (het && Date.now() / 1000 - het.modified > 26 * 3600) out.push({ rank: 1, src: "Backups", what: `<b>Hetzner off-site backup</b> last ran ${ago(het.modified)}`, sev: "Late", href: monLink(53).href, go: "Uptime Kuma" });
  for (const c of arr(d.containers)) if (!RUNNING.has(c.status)) out.push({ rank: 1, src: "Docker", what: `<b>${esc(c.name)}</b> is ${esc(c.status)}`, sev: "Stopped", href: appHref("Dozzle"), go: "Dozzle" });
  for (const r of Object.values(d.reports || {})) {
    for (const f of arr(r.findings)) {
      if (f.severity === "info" || f.proposal) continue;
      out.push({ rank: f.severity === "crit" ? 0 : 1, src: `${esc(r.title)} report`, what: `<b>${esc(f.title)}</b>`, more: f.suggestion, sev: f.severity === "crit" ? "Critical" : "Review", minor: f.severity !== "crit", report: r.agent });
    }
  }
  for (const p of arr(d.proposals)) {
    if (p.state === "pending") out.push({ rank: 1, src: "Dockmaster", what: `<b>${esc(p.app)}</b> update ${esc(verText(p))} needs your approval`, more: arr(p.reasons).join("; "), sev: "Approve?", href: "#updates", go: "Review" });
  }
  if (st.generated_at && Date.now() / 1000 - st.generated_at > 900) out.push({ rank: 1, src: "Collector", what: `<b>Host data is stale</b> (last collected ${ago(st.generated_at)})`, sev: "Stale" });
  if (d.glances && d.glances.error) out.push({ rank: 1, src: "Glances", what: "<b>Live system figures unavailable</b>", more: d.glances.error, sev: "No data" });
  return out.sort((a, b) => a.rank - b.rank);
}

const GO = ["Homarr", "Uptime Kuma", "Dozzle", "TrueNAS", "Glances", "ntfy"];
function renderGo() {
  const items = GO.map((n) => [n, appHref(n)]).filter(([, h]) => safeHref(h));
  $("#go").innerHTML = items.length ? `<span>Go to</span>` + items.map(([n, h]) => `<a href="${esc(h)}" target="_blank" rel="noopener">${esc(n)}</a>`).join("") : "";
}

function renderHead(d, list) {
  const st = d.state || {}, sys = st.system || {};
  const mons = arr(d.kuma).flatMap((g) => g.monitors);
  const down = mons.filter((m) => m.status === 0).length;
  const up = sys.uptime_seconds ? `up ${Math.floor(sys.uptime_seconds / 86400)} d ${Math.floor((sys.uptime_seconds % 86400) / 3600)} h` : "";
  $("#meta").textContent = ["edna", sys.version ? `TrueNAS ${sys.version}` : "", up, `updated ${hm(Date.now() / 1000)}`].filter(Boolean).join(" · ");
  let v;
  if (down) v = `${down === 1 ? "One service is" : `${nw(down)[0].toUpperCase() + nw(down).slice(1)} services are`} down`;
  else if (!list.length) v = "Everything's running. Nothing needs you.";
  else v = `Everything's running. ${nw(list.length)[0].toUpperCase() + nw(list.length).slice(1)} ${list.length === 1 ? "thing" : "things"} to look at.`;
  $("#verdict").textContent = v;
  document.title = down ? `${down} down · Edna status` : "Edna status";
  const ol = $("#attention");
  ol.classList.toggle("clear", !list.length);
  ol.innerHTML = list.length
    ? list.slice(0, 8).map((i) => `<li><span class="src">${i.src}</span><span class="what">${i.what}${i.more ? ` <span>— ${esc(clip(i.more, 200))}</span>` : ""}</span><span class="sev ${i.minor ? "minor" : ""}">${esc(i.sev)}</span>${i.report ? `<a class="go" href="#report-${esc(i.report)}" data-report="${esc(i.report)}">Report</a>` : i.href === "#updates" ? `<a class="go" href="#updates">${esc(i.go)}</a>` : i.href && safeHref(i.href) ? `<a class="go" href="${esc(i.href)}" target="_blank" rel="noopener">${esc(i.go || "Open")} ↗</a>` : `<span></span>`}</li>`).join("") +
      (list.length > 8 ? `<li><span class="src"></span><span class="what"><span>and ${list.length - 8} more</span></span><span></span><span></span></li>` : "")
    : `<li>${plural(mons.length, "monitor", "monitors")} up, backups current, no open findings.</li>`;
}

/* ---------- key figures ---------- */
function spark(vals, max) {
  if (vals.length < 2) return "";
  const m = max || Math.max(...vals, 1), n = vals.length;
  const pts = vals.map((v, i) => [(i / (n - 1)) * 100, 29 - (Math.min(v, m) / m) * 27]);
  const line = pts.map((p, i) => `${i ? "L" : "M"}${p[0].toFixed(1)},${p[1].toFixed(1)}`).join("");
  return `<svg viewBox="0 0 100 30" preserveAspectRatio="none" aria-hidden="true"><path class="area" d="${line}L100,30L0,30Z"/><path d="${line}"/></svg>`;
}

function renderFigs(d) {
  const g = d.glances && !d.glances.error ? d.glances : {}, h = arr(d.history);
  const mons = arr(d.kuma).flatMap((x) => x.monitors), upN = mons.filter((m) => m.status === 1).length;
  const cts = arr(d.containers), runN = cts.filter((c) => RUNNING.has(c.status)).length;
  const span = h.length > 1 ? Math.round((h[h.length - 1].t - h[0].t) / 60) : 0;
  const spanTxt = span ? (span >= 90 ? `last ${Math.round(span / 60)} h` : `last ${span} min`) : "collecting…";
  const link = g.link_bps || 125e6;
  const figs = [
    { l: "Processor", v: g.cpu != null ? `${Math.round(g.cpu)}<small>%</small>` : "–", s: g.load ? `load ${g.load[0].toFixed(1)} on ${g.cores} threads` : "", sp: spark(h.map((p) => p.cpu), 100), alert: g.cpu >= 90 },
    { l: "Memory", v: g.mem != null ? `${Math.round(g.mem)}<small>%</small>` : "–", s: g.mem_used ? `${size(g.mem_used)} of ${size(g.mem_total)}` : "", sp: spark(h.map((p) => p.mem), 100), alert: g.mem >= 95 },
    { l: "Download", v: g.net_rx != null ? `${mbs(g.net_rx)}<small>MB/s</small>` : "–", s: spanTxt, sp: spark(h.map((p) => p.rx), link) },
    { l: "Upload", v: g.net_tx != null ? `${mbs(g.net_tx)}<small>MB/s</small>` : "–", s: `of ${Math.round(link / 1e6)} MB/s link`, sp: spark(h.map((p) => p.tx), link) },
    { l: "CPU temperature", v: g.cpu_temp != null ? `${Math.round(g.cpu_temp)}<small>°C</small>` : "–", s: "hottest core", alert: g.cpu_temp >= 90 },
    { l: "Services", v: mons.length ? `${upN}<small>/ ${mons.length}</small>` : "–", s: `${runN} containers running`, alert: mons.length && upN < mons.length },
  ];
  $("#figs").innerHTML = figs.map((f) => `<div class="fig ${f.alert ? "alert" : ""}"><div class="l">${f.l}</div><div class="v">${f.v}</div><div class="s">${esc(f.s)}</div>${f.sp || ""}</div>`).join("");
}

/* ---------- services table ---------- */
function svcName(m) {
  const k = monLink(m.id), icon = k.icon && safeHref(k.icon) ? `<img src="${esc(k.icon)}" alt="" loading="lazy" width="18" height="18">` : `<span class="noicon"></span>`;
  return ext(k.href, `${icon}<span>${esc(m.name)}</span>`, "svcl");
}
function renderServices(d) {
  const tb = $("#svc tbody");
  if (!Array.isArray(d.kuma)) { tb.innerHTML = `<tr><td colspan="4" class="red">Uptime Kuma is unreachable: ${esc(d.kuma && d.kuma.error)}</td></tr>`; return; }
  let all = 0, up = 0;
  tb.innerHTML = d.kuma.map((g) => {
    const ms = g.monitors.slice().sort((a, b) => (a.status === 0 ? -1 : 0) - (b.status === 0 ? -1 : 0));
    const gu = ms.filter((m) => m.status === 1).length; all += ms.length; up += gu;
    return `<tr class="grp"><td colspan="4">${esc(g.name)}<span class="note">${gu === ms.length ? `all ${ms.length} up` : `${gu} of ${ms.length} up`}</span></td></tr>` +
      ms.map((m) => {
        const cls = m.status === 0 ? "down" : m.status === 1 ? "" : "pending";
        const label = m.status === 0 ? "Down" : m.status === 1 ? `Up${m.ping != null ? ` · ${m.ping} ms` : ""}` : m.status === 2 ? "Retrying" : "No data";
        const beats = arr(m.recent).map((s) => `<i class="${s === 0 ? "d" : s === 1 ? "" : s === 2 ? "p" : "n"}" title="${s === 0 ? "failed" : s === 1 ? "passed" : s === 2 ? "retrying" : "maintenance"}"></i>`).join("");
        const u = m.uptime24 != null ? `${(m.uptime24 * 100).toFixed(m.uptime24 >= 0.9995 ? 0 : 1)}%` : "–";
        return `<tr class="${m.status === 0 ? "isdown" : m.status === 1 ? "upr" : ""}" title="${esc(m.msg)}"><td>${svcName(m)}</td><td><span class="state ${cls}">${esc(label)}</span></td><td class="hide-s"><div class="beats">${beats}</div></td><td class="num">${u}</td></tr>`;
      }).join("");
  }).join("");
  $("#svcNote").textContent = `${up} of ${all} up · Uptime Kuma`;
}

/* ---------- backups, agents, storage ---------- */
function row(t, r, dtext, bad, extra = "") {
  return `<div class="row ${bad ? "bad" : ""}"><span class="t">${esc(t)}</span><span class="r">${esc(r)}</span>${dtext ? `<span class="d">${esc(dtext)}</span>` : ""}${extra}</div>`;
}

function renderBackups(d) {
  const st = d.state || {}, logs = st.backup_logs || {}, b = st.bertha || {};
  const het = logs.hetzner, ber = logs.bertha;
  const lastLine = (l) => arr(l && l.tail).filter((x) => !/^==|^\[/.test(x)).slice(-1)[0] || "";
  const rows = [];
  if (het) rows.push(row("Hetzner off-site", `${ago(het.modified)}`, `restic, nightly at 03:00 · ${lastLine(het)}`, Date.now() / 1000 - het.modified > 26 * 3600));
  rows.push(row("Bertha", b.power_on ? "powered on" : "powered off", `ZFS replication, daily at 12:30${ber ? ` · last log ${ago(ber.modified)}` : ""}${b.power_on ? "" : " · off between runs is normal"}`));
  for (const r of arr(st.replication)) {
    const s = r.state === "FINISHED" ? `done ${ago(r.time)}` : r.state === "RUNNING" ? `running, started ${ago(r.time)}` : (r.state || "never run").toLowerCase();
    rows.push(row(`  ${r.name.replace(/-to-bertha$/, "")} → Bertha`, s, r.error || "", r.state === "ERROR"));
  }
  const snaps = arr(st.snapshot_tasks), badSnaps = snaps.filter((t) => t.state === "ERROR");
  if (snaps.length) rows.push(row("Snapshots", badSnaps.length ? `${badSnaps.length} failing` : `${snaps.length} tasks ok`, snaps.map((t) => `${t.dataset} (keep ${t.lifetime})`).join(", "), badSnaps.length));
  $("#backups").innerHTML = rows.join("");
}

const verText = (p) => arr(p.images).filter((i) => i.old_version !== i.new_version).map((i) => `${i.old_version || "?"} → ${i.new_version || "?"}`).join(", ") || "rebuild, same version";
const STATE_TXT = { pending: "Waiting for you", approved: "Approved, applying soon", applying: "Updating now", done: "Updated", auto: "Updating tonight", rejected: "Rejected", rolled_back: "Failed, rolled back", rollback_failed: "Failed, rollback failed", failed: "Failed", superseded: "Replaced by a newer version" };
let canApprove = null;

function renderUpdates(d) {
  const ps = arr(d.proposals);
  const pend = ps.filter((p) => p.state === "pending"), rest = ps.filter((p) => p.state !== "pending");
  const note = canApprove === false ? `<p class="planned">To approve, open <a href="https://dashboard.joe-local.com/#updates">dashboard.joe-local.com</a> (signed in through Cloudflare Access).</p>` : "";
  const card = (p) => {
    const bad = /failed|rolled/.test(p.state);
    const btns = p.state === "pending" && !p.queued
      ? `<div class="btns"><button class="approve" data-id="${esc(p.id)}" data-act="approve" ${canApprove ? "" : "disabled"}>Approve update</button><button data-id="${esc(p.id)}" data-act="reject" ${canApprove ? "" : "disabled"}>Reject</button></div>`
      : p.queued ? `<p class="planned">Decision sent; the host applies it within 5 minutes.</p>` : "";
    const notes = arr(p.images).map((i) => i.notes_url).find((u) => safeHref(u));
    return `<div class="upd ${p.state === "pending" ? "pending" : ""} ${bad ? "bad" : ""}">
      <div class="row1"><span class="t">${esc(p.app)}</span><span class="r ${bad ? "red" : ""}">${esc(STATE_TXT[p.state] || p.state)}</span></div>
      <div class="v">${esc(verText(p))}${p.risk ? ` · ${esc(p.risk)} risk` : ""}</div>
      ${p.state === "pending" ? `<ul class="why">${arr(p.reasons).map((r) => `<li>${esc(r)}</li>`).join("")}</ul>` : ""}
      ${p.summary ? `<p class="sum">${esc(p.summary)}</p>` : ""}
      ${p.watch && p.state === "pending" ? `<p class="sum"><b>After updating, check:</b> ${esc(p.watch)}</p>` : ""}
      ${p.result && p.state !== "pending" ? `<p class="sum">${esc(clip(p.result, 220))}</p>` : ""}
      ${notes ? `<a class="notes" href="${esc(notes)}" target="_blank" rel="noopener">Release notes ↗</a>` : ""}
      ${btns}</div>`;
  };
  const rep = (d.reports || {}).dockmaster;
  const head = rep ? `<p class="planned">Last check ${ago(rep.finished)}: ${esc(rep.headline)}</p>` : `<p class="planned">First check runs tonight at 04:40.</p>`;
  $("#updatesBody").innerHTML = head + (pend.length ? note + pend.map(card).join("") : "") + (rest.length ? `<h3 class="sub3">Recent</h3>` + rest.slice(0, 8).map(card).join("") : "");
  $("#updNote").textContent = pend.length ? `${pend.length} waiting for approval` : "nothing waiting";
}

async function decide(btn) {
  const all = btn.parentElement.querySelectorAll("button");
  all.forEach((b) => (b.disabled = true));
  try {
    const r = await fetch("/api/proposal", { method: "POST", headers: { "Content-Type": "application/json", "X-CC-Action": "1" }, body: JSON.stringify({ id: btn.dataset.id, action: btn.dataset.act }) });
    const j = await r.json();
    btn.parentElement.outerHTML = `<p class="planned ${r.ok ? "" : "red"}">${esc(j.message || j.error || "Something went wrong")}</p>`;
    if (r.ok) setTimeout(load, 1500);
  } catch (e) {
    all.forEach((b) => (b.disabled = false));
  }
}

function renderAgents(d) {
  const reps = Object.values(d.reports || {});
  const html = reps.map((r) => {
    const fs = arr(r.findings).slice().sort((a, b) => ({ crit: 0, warn: 1, info: 2 }[a.severity] - { crit: 0, warn: 1, info: 2 }[b.severity]));
    const vlabel = { ok: "All clear", warn: "Review", crit: "Act now" }[r.status] || r.status;
    const runs = arr(r.history).map((x) => `<i class="${esc(x.status)}" title="${esc(x.file.slice(0, 15))}: ${esc(x.status)}"></i>`).join("");
    const cost = r._usage && r._usage.cost_usd != null ? `Took ${Math.round((r._usage.duration_ms || 0) / 1000)} s · about $${r._usage.cost_usd.toFixed(2)} at API rates, covered by the subscription` : "";
    return `<details class="agent" id="report-${esc(r.agent)}" data-a="${esc(r.agent)}" ${openAgents.has(r.agent) ? "open" : ""}>
      <summary><span class="t">${esc(r.title)}<span>${esc(r.role)}</span></span><span class="r">${ago(r.finished)}</span>
      <span class="h"><span class="verdict ${esc(r.status)}">${esc(vlabel)}</span>${esc(r.headline)}</span></summary>
      <div class="findings"><p>${esc(r.summary)}</p>
      ${fs.map((f) => `<div class="finding ${esc(f.severity)}"><div class="ft"><em>${esc({ crit: "Act now", warn: "Review", info: "Note" }[f.severity] || f.severity)}</em>${esc(f.title)}</div><div class="fd">${esc(f.detail)}</div><div class="fs">${esc(f.suggestion)}</div></div>`).join("")}
      <div class="runs">Last ${arr(r.history).length} runs ${runs}</div><div class="cost">${esc(cost)}</div></div></details>`;
  }).join("");
  $("#agents").innerHTML = (html || `<p class="planned">No reports yet.</p>`) + `<p class="planned">Planned: maintenance, network health, runbooks.</p>`;
  document.querySelectorAll("details.agent").forEach((el) => el.addEventListener("toggle", () => { el.open ? openAgents.add(el.dataset.a) : openAgents.delete(el.dataset.a); }));
}

function renderStorage(d) {
  const st = d.state || {};
  const rows = arr(st.pools).map((p) => row(p.name, `${size(p.allocated)} of ${size(p.size)}`, `${p.used_pct}% used · ${p.healthy ? "healthy" : esc(p.status)}${p.scrub_errors ? ` · ${p.scrub_errors} scrub errors` : ""}`, !p.healthy || p.used_pct >= 80,
    `<div class="bar ${p.used_pct >= 80 ? "hot" : ""}"><i style="width:${Number(p.used_pct) || 0}%"></i></div>`));
  const t = st.disk_temps && !st.disk_temps.error ? Object.entries(st.disk_temps) : [];
  if (t.length) {
    const hot = t.filter(([k, v]) => v >= (k.startsWith("nvme") ? 70 : 55));
    rows.push(row("Disk temperatures", hot.length ? `${hot.length} running hot` : `${Math.round(Math.min(...t.map((x) => x[1])))}–${Math.round(Math.max(...t.map((x) => x[1])))} °C`, t.map(([k, v]) => `${k} ${Math.round(v)}°`).join(" · "), hot.length));
  }
  $("#storage").innerHTML = rows.join("");
}

/* ---------- containers and activity ---------- */
function renderContainers(d) {
  const all = arr(d.containers), q = $("#ctFilter").value.trim().toLowerCase();
  const list = all.filter((c) => !q || c.name.toLowerCase().includes(q) || (c.image || "").toLowerCase().includes(q))
    .sort((a, b) => (a[sort.k] > b[sort.k] ? 1 : a[sort.k] < b[sort.k] ? -1 : 0) * sort.dir);
  $("#ct tbody").innerHTML = list.map((c) => `<tr title="${esc(c.image)}"><td>${esc(c.name)}</td><td class="${RUNNING.has(c.status) ? "" : "stopped"}">${esc(c.status)}</td><td class="num">${c.cpu.toFixed(1)}%</td><td class="num">${size(c.mem)}</td></tr>`).join("");
  $("#ctNote").textContent = `${all.filter((c) => RUNNING.has(c.status)).length} of ${all.length} running · busiest first`;
  document.querySelectorAll("#ct th").forEach((th) => th.dataset.k === sort.k ? th.setAttribute("aria-sort", sort.dir > 0 ? "ascending" : "descending") : th.removeAttribute("aria-sort"));
}

function renderActivity(d) {
  const st = d.state || {}, ev = [];
  const clean = (s) => String(s || "").replace(/\*\*/g, "").replace(/\[([^\]]*)\]\([^)]*\)/g, "$1");
  for (const n of arr(st.ntfy)) ev.push({ t: n.time, a: clean(n.title) || clean(n.message).split("\n")[0], m: n.title ? clean(n.message) : "", hi: n.priority >= 4 });
  for (const a of arr(st.alerts)) ev.push({ t: a.time, a: a.text, m: `TrueNAS ${a.level.toLowerCase()}`, hi: a.level !== "INFO" });
  ev.sort((x, y) => (y.t || 0) - (x.t || 0));
  let last = "";
  $("#activity").innerHTML = ev.slice(0, 80).map((e) => {
    const day = e.t ? dayName(e.t) : "";
    const head = day !== last ? `<li class="day">${esc(day)}</li>` : "";
    last = day;
    return `${head}<li><time>${e.t ? hm(e.t) : ""}</time><div><div class="a ${e.hi ? "hi" : ""}">${esc(e.a)}</div>${e.m && e.m !== e.a ? `<div class="m">${esc(e.m.slice(0, 260))}</div>` : ""}</div></li>`;
  }).join("") || `<li><time></time><div class="m">Nothing in the last 48 hours.</div></li>`;
}

function render() {
  if (!D) return;
  const list = issues(D);
  for (const [fn, ...a] of [[renderGo], [renderHead, D, list], [renderUpdates, D], [renderFigs, D], [renderServices, D], [renderBackups, D], [renderAgents, D], [renderStorage, D], [renderContainers, D], [renderActivity, D]]) {
    try { fn(...a); } catch (e) { console.error(fn.name, e); }
  }
}

async function load() {
  try {
    const r = await fetch("/api/overview", { cache: "no-store" });
    if (!r.ok) throw new Error(r.status);
    D = await r.json();
    render();
  } catch (e) {
    $("#meta").textContent = `edna · can't reach the Command Center server, retrying (${e.message})`;
  }
}

document.querySelectorAll("#ct th").forEach((th) => th.querySelector("button").addEventListener("click", () => {
  const k = th.dataset.k;
  sort = { k, dir: sort.k === k ? -sort.dir : (k === "name" || k === "status" ? 1 : -1) };
  if (D) renderContainers(D);
}));
$("#showall").addEventListener("click", (e) => { const on = document.body.classList.toggle("all"); e.target.textContent = on ? "Show only problems" : "Show every service"; });
document.addEventListener("click", (e) => {
  const b = e.target.closest("button[data-act]");
  if (b) {
    if (b.dataset.act === "approve" && !b.dataset.sure) { b.dataset.sure = "1"; b.textContent = "Confirm: update now"; return; }
    return decide(b);
  }
  const a = e.target.closest("a[data-report]");
  if (!a) return;
  const det = document.getElementById("report-" + a.dataset.report);
  if (det) { det.open = true; openAgents.add(a.dataset.report); }
});
$("#ctFilter").addEventListener("input", () => D && renderContainers(D));
fetch("/api/whoami", { cache: "no-store" }).then((r) => r.json()).then((j) => { canApprove = !!j.can_approve; D && renderUpdates(D); }).catch(() => { canApprove = false; });
load();
setInterval(load, 15000);
}
