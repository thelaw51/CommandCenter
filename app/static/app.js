"use strict";
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pct = (v) => (v == null || isNaN(v) ? "–" : `${Math.round(v)}%`);
const GB = 1024 ** 3;
const bytes = (b) => b == null ? "–" : b >= 1024 ** 4 ? `${(b / 1024 ** 4).toFixed(1)} TB` : b >= GB ? `${(b / GB).toFixed(1)} GB` : `${Math.round(b / 1024 ** 2)} MB`;
const rate = (b) => b == null ? "–" : b >= 1e6 ? `${(b / 1e6).toFixed(1)} MB/s` : `${Math.round(b / 1e3)} kB/s`;
const ago = (t) => {
  if (!t) return "never";
  const s = Date.now() / 1000 - (typeof t === "string" ? Date.parse(t.replace(" ", "T")) / 1000 : t);
  if (s < 90) return "just now";
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 172800) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
};
const clock = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const lvl = (v, w, c) => (v >= c ? "crit" : v >= w ? "warn" : "");

let DATA = null;
let ctSort = { k: "cpu", dir: -1 };

function metric(label, value, barPct, cls = "") {
  return `<div class="metric"><div class="l">${esc(label)}</div><div class="v">${esc(value)}</div>` +
    (barPct == null ? "" : `<div class="bar ${cls}"><i style="width:${Math.min(100, Math.max(0, barPct))}%"></i></div>`) + `</div>`;
}

function renderMachines(d) {
  const g = d.glances || {}, st = d.state || {}, sys = st.system || {};
  const b = st.bertha || {}, logs = st.backup_logs || {};
  const kumaAll = (d.kuma || []).flatMap?.((x) => x.monitors) || [];
  const tunnel = kumaAll.filter((m) => /tunnel|Access/.test(m.name));
  const tunnelUp = tunnel.filter((m) => m.status === 1).length;
  const het = logs.hetzner || {}, ber = logs.bertha || {};
  const hetAge = het.modified ? (Date.now() / 1000 - het.modified) / 3600 : 999;
  const cards = [
    `<div class="machine"><span class="live ${g.error ? "crit" : "ok"}">● ${g.error ? "NO DATA" : "LIVE"}</span>
      <h3>edna</h3><div class="host">TrueNAS ${esc(sys.version || "")} · ${esc(g.cpu_name || "")}</div>
      <div class="metrics">${metric("CPU", pct(g.cpu), g.cpu, lvl(g.cpu, 70, 90))}${metric("RAM", pct(g.mem), g.mem, lvl(g.mem, 85, 95))}
      ${metric("TEMP", g.cpu_temp ? `${Math.round(g.cpu_temp)}°C` : "–", g.cpu_temp, lvl(g.cpu_temp, 80, 95))}${metric("LOAD", g.load ? g.load[0].toFixed(1) : "–", g.load && g.cores ? (100 * g.load[0]) / g.cores : null)}</div>
      <div class="foot">up ${sys.uptime_seconds ? Math.floor(sys.uptime_seconds / 86400) + "d " + Math.floor((sys.uptime_seconds % 86400) / 3600) + "h" : "–"} · net ↓ ${rate(g.net_rx)} ↑ ${rate(g.net_tx)}</div></div>`,
    `<div class="machine"><span class="live ${b.power_on ? "ok" : "idle"}">● ${b.power_on ? "ON" : "OFF"}</span>
      <h3>Bertha</h3><div class="host">Dell T420 · backup server</div>
      <div class="metrics">${metric("POWER", b.power_on ? "on" : "off")}${metric("NETWORK", b.reachable ? "up" : "–")}${metric("LAST RUN", ber.modified ? ago(ber.modified) : "–")}${metric("CHECKED", b.checked ? ago(b.checked) : "–")}</div>
      <div class="foot">${b.power_on ? "on (backup window or manual)" : "off between daily 12:30 backups: normal"}</div></div>`,
    `<div class="machine"><span class="live ${hetAge < 26 ? "ok" : hetAge < 50 ? "warn" : "crit"}">● ${hetAge < 26 ? "FRESH" : "STALE"}</span>
      <h3>Hetzner off-site</h3><div class="host">restic · storage box</div>
      <div class="metrics">${metric("LAST LOG", het.modified ? ago(het.modified) : "–")}${metric("SCHEDULE", "03:00")}</div>
      <div class="foot">${esc((het.tail || []).slice(-1)[0] || "")}</div></div>`,
    `<div class="machine"><span class="live ${tunnel.length && tunnelUp === tunnel.length ? "ok" : "warn"}">● ${tunnelUp}/${tunnel.length}</span>
      <h3>Cloudflare tunnel</h3><div class="host">*.joe-local.com · Access</div>
      <div class="metrics">${metric("ROUTES UP", `${tunnelUp}/${tunnel.length}`, tunnel.length ? (100 * tunnelUp) / tunnel.length : null)}</div>
      <div class="foot">${esc(tunnel.filter((m) => m.status !== 1).map((m) => m.name).join(", ") || "all monitored routes answering")}</div></div>`,
  ];
  $("#machines").innerHTML = cards.join("");
}

function renderChart(d) {
  const cv = $("#chart"), h = d.history || [];
  const dpr = window.devicePixelRatio || 1, W = cv.clientWidth, H = 220;
  cv.width = W * dpr; cv.height = H * dpr;
  const ctx = cv.getContext("2d"); ctx.scale(dpr, dpr); ctx.clearRect(0, 0, W, H);
  ctx.strokeStyle = "rgba(31,74,117,.45)"; ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) { const y = 8 + ((H - 28) * i) / 4; ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(W, y); ctx.stroke(); }
  if (h.length < 2) { $("#chartFoot").textContent = "collecting samples… (every 15 s, 6 h kept)"; return; }
  const t0 = h[0].t, t1 = h[h.length - 1].t, span = Math.max(1, t1 - t0);
  const link = (d.glances && d.glances.link_bps) || Math.max(...h.map((p) => Math.max(p.rx, p.tx)), 1);
  const x = (t) => ((t - t0) / span) * (W - 2) + 1, y = (v) => 8 + (H - 28) * (1 - Math.min(1, v));
  const line = (key, color, scale, glow) => {
    ctx.beginPath(); h.forEach((p, i) => { const px = x(p.t), py = y((p[key] || 0) / scale); i ? ctx.lineTo(px, py) : ctx.moveTo(px, py); });
    ctx.strokeStyle = color; ctx.lineWidth = 1.6; ctx.shadowColor = color; ctx.shadowBlur = glow ? 8 : 0; ctx.stroke(); ctx.shadowBlur = 0;
  };
  const css = getComputedStyle(document.documentElement);
  line("rx", css.getPropertyValue("--ok"), link, false);
  line("tx", css.getPropertyValue("--warn"), link, false);
  line("mem", "#a78bfa", 100, false);
  line("cpu", css.getPropertyValue("--accent"), 100, true);
  ctx.fillStyle = "#7f9bb8"; ctx.font = "11px ui-monospace, monospace";
  ctx.fillText(clock(t0), 2, H - 6); const r = clock(t1); ctx.fillText(r, W - ctx.measureText(r).width - 2, H - 6);
  const last = h[h.length - 1];
  $("#chartFoot").textContent = `CPU and RAM in % · network as share of the ${rate(link)} link · now: CPU ${pct(last.cpu)}, RAM ${pct(last.mem)}, ↓ ${rate(last.rx)} ↑ ${rate(last.tx)}`;
}

const PLANNED = [
  ["Dockmaster", "Containers & updates"], ["Caretaker", "Maintenance"], ["Netwatch", "Network health"], ["Archivist", "Inventory & runbooks"],
];

function renderAgents(d) {
  const reps = d.reports || {};
  const kumaAll = (d.kuma || []).flatMap?.((x) => x.monitors) || [];
  const down = kumaAll.filter((m) => m.status === 0);
  let html = `<div class="agent planned" style="opacity:1;cursor:default"><div class="row1"><span class="dot ${down.length ? "crit" : "ok"}"></span><span class="name">Sentinel</span><span class="role">Health · Uptime Kuma</span><span class="when">live</span></div>
    <div class="head">${down.length ? `${down.length} monitor(s) down: ${esc(down.map((m) => m.name).join(", "))}` : `All ${kumaAll.length} monitors up`}</div></div>`;
  for (const [key, r] of Object.entries(reps)) {
    html += `<div class="agent" data-agent="${esc(key)}"><div class="row1"><span class="dot ${esc(r.status)}"></span><span class="name">${esc(r.title || key)}</span>
      <span class="role">${esc(r.role || "")}</span><span class="when">${ago(r.finished)}</span></div>
      <div class="head">${esc(r.headline)}</div>
      <div class="hist">${(r.history || []).map((x) => `<i class="${esc(x.status)}" title="${esc(x.file)}"></i>`).join("")}</div></div>`;
  }
  html += PLANNED.map(([n, r]) => `<div class="agent planned"><div class="row1"><span class="dot"></span><span class="name">${n}</span><span class="role">${r}</span><span class="when">planned</span></div></div>`).join("");
  $("#agents").innerHTML = html;
  document.querySelectorAll(".agent[data-agent]").forEach((el) => el.addEventListener("click", () => openReport(reps[el.dataset.agent])));
}

function reportHtml(r) {
  const f = (r.findings || []).map((x) => `<div class="finding ${esc(x.severity)}"><b class="${esc(x.severity)}">${esc(x.severity.toUpperCase())}</b> ${esc(x.title)}
    <div class="d">${esc(x.detail)}</div><div class="s">→ ${esc(x.suggestion)}</div></div>`).join("");
  const cost = r._usage && r._usage.cost_usd != null ? ` · ≈ $${r._usage.cost_usd.toFixed(2)} at API rates (covered by the subscription)` : "";
  return `<h3><span class="dot ${esc(r.status)}"></span>${esc(r.title)} <span class="sub">${esc(r.role)}</span></h3>
    <div class="sub">${new Date(r.finished * 1000).toLocaleString()}${cost}</div>
    <p>${esc(r.summary)}</p>${f}`;
}

function openReport(r) {
  const runs = (r.history || []).slice().reverse().map((x) => `<a data-f="${esc(x.file)}" class="${esc(x.status)}">${esc(x.file.slice(0, 13).replace(/(\d{4})(\d\d)(\d\d)-(\d\d)(\d\d)/, "$3/$2 $4:$5"))}</a>`).join("");
  $("#reportBody").innerHTML = reportHtml(r) + (runs ? `<div class="runs">Earlier runs: ${runs}</div>` : "");
  $("#reportBody").querySelectorAll(".runs a").forEach((a) => a.addEventListener("click", async () => {
    const old = await (await fetch(`/api/report/${encodeURIComponent(r.agent)}/${encodeURIComponent(a.dataset.f)}`)).json();
    $("#reportBody").innerHTML = reportHtml(old) + `<div class="runs"><a id="backLatest">← latest</a></div>`;
    $("#backLatest").addEventListener("click", () => openReport(r));
  }));
  $("#reportDlg").showModal();
}

function renderServices(d) {
  if (!Array.isArray(d.kuma)) { $("#services").innerHTML = `<div class="sub crit">Kuma unavailable: ${esc(d.kuma && d.kuma.error)}</div>`; return; }
  let up = 0, total = 0;
  $("#services").innerHTML = d.kuma.filter((g) => g.monitors.length).map((g) => `<div class="sgroup"><h4>${esc(g.name)}</h4>` + g.monitors.map((m) => {
    total++; if (m.status === 1) up++;
    const cls = m.status === 1 ? "ok" : m.status === 0 ? "crit" : "warn";
    return `<div class="mon" title="${esc(m.msg)}"><span class="dot ${cls}"></span><span class="n">${esc(m.name.replace(/^Cloudflare /, "CF "))}</span>
      <span class="beats">${(m.recent || []).map((s) => `<i class="s${s}"></i>`).join("")}</span></div>`;
  }).join("") + `</div>`).join("");
  $("#kumaSum").textContent = `${up}/${total} up`;
}

function renderActivity(d) {
  const st = d.state || {};
  const ev = [];
  for (const n of st.ntfy || []) ev.push({ t: n.time, src: "ntfy", title: n.title || "", msg: (n.message || "").replace(/\*\*|\[|\]\([^)]*\)/g, ""), p: n.priority });
  for (const a of Array.isArray(st.alerts) ? st.alerts : []) ev.push({ t: a.time, src: `truenas ${a.level.toLowerCase()}`, title: a.text, msg: "", p: a.level === "CRITICAL" ? 5 : a.level === "WARNING" ? 4 : 2 });
  ev.sort((a, b) => (b.t || 0) - (a.t || 0));
  $("#activity").innerHTML = ev.slice(0, 80).map((e) => `<div class="ev p${e.p}"><span class="t">${e.t ? new Date(e.t * 1000).toLocaleString([], { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : ""}</span>
    <span class="src">[${esc(e.src)}]</span> <span class="ti">${esc(e.title)}</span>${e.msg && e.msg !== e.title ? `<div class="msg">${esc(e.msg.slice(0, 300))}</div>` : ""}</div>`).join("") || `<div class="sub">No events in the last 48 h.</div>`;
}

function renderStorage(d) {
  const st = d.state || {};
  const rows = [`<div class="h">Pools</div>`];
  for (const p of Array.isArray(st.pools) ? st.pools : []) {
    const c = lvl(p.used_pct, 80, 90);
    rows.push(`<span><span class="dot ${p.healthy ? (c || "ok") : "crit"}"></span>${esc(p.name)}</span><div class="bar ${c}" style="height:6px"><i style="width:${p.used_pct}%"></i></div><span class="r">${bytes(p.allocated)} / ${bytes(p.size)} · ${p.used_pct}%</span>`);
  }
  rows.push(`<div class="h">Replication to Bertha</div>`);
  for (const r of Array.isArray(st.replication) ? st.replication : []) {
    const c = r.state === "FINISHED" ? "ok" : r.state === "RUNNING" ? "warn" : r.state === "ERROR" ? "crit" : "";
    rows.push(`<span><span class="dot ${c}"></span>${esc(r.name)}</span><span class="sub">${esc(r.state || "–")}${r.error ? " · " + esc(r.error).slice(0, 80) : ""}</span><span class="r">${ago(r.time)}</span>`);
  }
  rows.push(`<div class="h">Snapshot tasks</div>`);
  for (const t of Array.isArray(st.snapshot_tasks) ? st.snapshot_tasks : []) {
    rows.push(`<span><span class="dot ${t.state === "FINISHED" ? "ok" : t.state === "ERROR" ? "crit" : ""}"></span>${esc(t.dataset)}</span><span class="sub">keep ${esc(t.lifetime)}</span><span class="r">${esc(t.state || "")}</span>`);
  }
  const temps = st.disk_temps && !st.disk_temps.error ? Object.entries(st.disk_temps) : [];
  if (temps.length) {
    rows.push(`<div class="h">Disk temperatures</div>`);
    rows.push(`<span class="sub" style="grid-column:1/-1">${temps.map(([k, v]) => `${esc(k)} <b class="${v >= 55 ? "warn" : ""}">${Math.round(v)}°C</b>`).join(" · ")}</span>`);
  }
  $("#storage").innerHTML = `<div class="kv">${rows.join("")}</div>`;
}

function renderContainers(d) {
  const all = Array.isArray(d.containers) ? d.containers : [];
  const q = $("#ctFilter").value.trim().toLowerCase();
  const list = all.filter((c) => !q || c.name.toLowerCase().includes(q) || (c.image || "").toLowerCase().includes(q))
    .sort((a, b) => (a[ctSort.k] > b[ctSort.k] ? 1 : a[ctSort.k] < b[ctSort.k] ? -1 : 0) * ctSort.dir);
  $("#containers tbody").innerHTML = list.map((c) => `<tr title="${esc(c.image)}"><td>${esc(c.name)}</td><td class="${c.status === "running" || c.status === "healthy" ? "ok" : "crit"}">${esc(c.status)}</td>
    <td class="num">${c.cpu.toFixed(1)}%</td><td class="num">${bytes(c.mem)}</td></tr>`).join("");
  const running = all.filter((c) => c.status === "running" || c.status === "healthy").length;
  $("#ctSum").textContent = `${running}/${all.length} running`;
}

function render() {
  const d = DATA; if (!d) return;
  for (const fn of [renderMachines, renderChart, renderAgents, renderServices, renderActivity, renderStorage, renderContainers]) {
    try { fn(d); } catch (e) { console.error(fn.name, e); }
  }
  const age = d.state ? Date.now() / 1000 - d.state.generated_at : 1e9;
  const f = $("#fresh");
  f.textContent = `Observed feed · collector ${ago(d.state && d.state.generated_at)} · ${new Date().toLocaleTimeString()}`;
  f.classList.toggle("stale", age > 900);
}

async function load() {
  try {
    const r = await fetch("/api/overview", { cache: "no-store" });
    DATA = await r.json(); render();
  } catch (e) { $("#fresh").textContent = "offline: retrying"; $("#fresh").classList.add("stale"); }
}

document.querySelectorAll("#containers th").forEach((th) => th.addEventListener("click", () => {
  const k = th.dataset.k; ctSort = { k, dir: ctSort.k === k ? -ctSort.dir : k === "name" || k === "status" ? 1 : -1 }; render();
}));
$("#ctFilter").addEventListener("input", () => DATA && renderContainers(DATA));
window.addEventListener("resize", () => DATA && renderChart(DATA));
load(); setInterval(load, 15000);
