"""Self-contained dashboard for the Inference Ring Bus.

Served at `/` by the control server. Embedded as a string so the runtime stays
a single installable package with no static-asset directory to deploy, and no
external network requests at render time.
"""

from __future__ import annotations

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Inference Ring Bus</title>
<style>
  :root {
    --bg: #f6f7f9;
    --panel: #ffffff;
    --border: #e2e5ea;
    --text: #16181d;
    --muted: #666e7a;
    --accent: #3b6fe0;
    --pass: #1f9254;
    --fail: #c8442b;
    --review: #b3801a;
    --idle: #98a0ac;
    --shadow: 0 1px 2px rgba(16,20,30,.06), 0 4px 12px rgba(16,20,30,.04);
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0f1116;
      --panel: #161922;
      --border: #262b36;
      --text: #e6e9ef;
      --muted: #8b94a3;
      --accent: #6f97f5;
      --pass: #3ecf8e;
      --fail: #f2705a;
      --review: #e5b23c;
      --idle: #5b6472;
      --shadow: none;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font: 14px/1.5 ui-sans-serif, -apple-system, "Segoe UI", Roboto, sans-serif;
  }
  code, .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  .wrap { max-width: 1180px; margin: 0 auto; padding: 24px 20px 64px; }

  header { display: flex; align-items: center; gap: 14px; margin-bottom: 22px; flex-wrap: wrap; }
  h1 { font-size: 19px; margin: 0; letter-spacing: -.01em; }
  h1 span { color: var(--muted); font-weight: 400; }
  .pill {
    font-size: 12px; padding: 3px 10px; border-radius: 999px;
    border: 1px solid var(--border); color: var(--muted); background: var(--panel);
  }
  .pill.live { color: var(--pass); border-color: color-mix(in srgb, var(--pass) 40%, var(--border)); }
  .pill.down { color: var(--fail); border-color: color-mix(in srgb, var(--fail) 40%, var(--border)); }
  .spacer { flex: 1; }

  .grid { display: grid; gap: 16px; }
  .stats { grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); margin-bottom: 16px; }
  .card {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 10px; padding: 14px 16px; box-shadow: var(--shadow);
  }
  .stat .label { font-size: 11px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); }
  .stat .value { font-size: 26px; font-weight: 600; margin-top: 4px; font-variant-numeric: tabular-nums; }

  .cols { grid-template-columns: minmax(0, 1fr) minmax(0, 1.25fr); align-items: start; }
  @media (max-width: 860px) { .cols { grid-template-columns: minmax(0, 1fr); } }

  h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); margin: 0 0 12px; }

  svg { display: block; width: 100%; height: auto; }
  .node-label { font-size: 9px; fill: var(--text); font-family: ui-monospace, Menlo, monospace; }
  .node-count { font-size: 9px; font-weight: 700; fill: #fff; font-family: ui-monospace, Menlo, monospace; }

  form { display: flex; flex-direction: column; gap: 10px; }
  textarea, select, input {
    width: 100%; padding: 9px 11px; border-radius: 8px; font: inherit;
    border: 1px solid var(--border); background: var(--bg); color: var(--text); resize: vertical;
  }
  textarea { min-height: 74px; font-family: ui-monospace, Menlo, monospace; font-size: 13px; }
  input { font-family: ui-monospace, Menlo, monospace; font-size: 12px; }
  input.bad { border-color: var(--fail); }
  .row { display: flex; gap: 10px; align-items: center; }
  button {
    padding: 9px 16px; border-radius: 8px; border: 1px solid transparent;
    background: var(--accent); color: #fff; font: inherit; font-weight: 600; cursor: pointer;
  }
  button:hover { filter: brightness(1.08); }
  button:disabled { opacity: .5; cursor: not-allowed; }
  button.ghost {
    background: transparent; color: var(--text);
    border-color: var(--border); font-weight: 500; padding: 7px 12px;
  }
  button.ghost:hover { border-color: var(--accent); color: var(--accent); filter: none; }
  button.linklike {
    background: none; border: 0; padding: 0; color: var(--accent);
    font: inherit; font-weight: 500; text-decoration: underline; cursor: pointer;
  }
  button.linklike:hover { filter: none; opacity: .8; }
  .note { font-size: 12px; color: var(--muted); min-height: 16px; }
  #drop { border-radius: 8px; transition: box-shadow .12s; }
  #drop.over { box-shadow: 0 0 0 2px var(--accent); }
  #drop.over textarea { border-color: var(--accent); }

  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th {
    text-align: left; font-size: 11px; text-transform: uppercase; letter-spacing: .05em;
    color: var(--muted); font-weight: 600; padding: 0 10px 8px; border-bottom: 1px solid var(--border);
  }
  td { padding: 9px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }
  tbody tr { cursor: pointer; }
  tbody tr:hover { background: color-mix(in srgb, var(--accent) 7%, transparent); }
  .scroll { overflow-x: auto; }
  .trunc { max-width: 300px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

  .tag { font-size: 11px; padding: 2px 8px; border-radius: 999px; font-weight: 600; white-space: nowrap; }
  .tag.circulating { color: var(--accent); background: color-mix(in srgb, var(--accent) 14%, transparent); }
  .tag.off_ramped  { color: var(--pass);   background: color-mix(in srgb, var(--pass) 14%, transparent); }
  .tag.human_review{ color: var(--review); background: color-mix(in srgb, var(--review) 16%, transparent); }
  .tag.failed      { color: var(--fail);   background: color-mix(in srgb, var(--fail) 14%, transparent); }
  .tag.pass { color: var(--pass); } .tag.fail { color: var(--fail); }

  dialog {
    border: 1px solid var(--border); border-radius: 12px; background: var(--panel);
    color: var(--text); max-width: 680px; width: calc(100% - 40px); padding: 20px;
  }
  dialog::backdrop { background: rgba(0,0,0,.45); }
  .hist { list-style: none; margin: 12px 0 0; padding: 0; }
  .hist li {
    display: grid; grid-template-columns: 108px 62px 1fr; gap: 10px;
    padding: 7px 0; border-bottom: 1px solid var(--border); font-size: 12px;
  }
  .empty { color: var(--muted); padding: 22px 10px; text-align: center; font-size: 13px; }

  .legend { list-style: none; counter-reset: st; margin: 14px 0 0; padding: 12px 0 0;
            border-top: 1px solid var(--border); }
  .legend li { counter-increment: st; padding: 9px 0; border-bottom: 1px solid var(--border); }
  .legend li:last-child { border-bottom: 0; }
  .legend .head { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
  .legend .num {
    flex: none; width: 18px; height: 18px; border-radius: 50%; font-size: 10px;
    display: inline-flex; align-items: center; justify-content: center; font-weight: 700;
    background: var(--border); color: var(--muted);
  }
  .legend li.busy .num { background: var(--accent); color: #fff; }
  .legend .name { font-family: ui-monospace, Menlo, monospace; font-size: 12px; font-weight: 600; }
  .legend .kind { font-size: 11px; color: var(--muted); }
  .legend .role { font-size: 12px; color: var(--muted); margin: 3px 0 0 26px; }
  .legend .meta { font-size: 11px; color: var(--muted); margin: 4px 0 0 26px;
                  font-family: ui-monospace, Menlo, monospace; }
  .legend .meta b { color: var(--text); font-weight: 600; }
  .legend li.tunable { cursor: pointer; border-radius: 6px; padding-left: 6px; padding-right: 6px;
                       margin-left: -6px; margin-right: -6px; }
  .legend li.tunable:hover, .legend li.tunable:focus-visible {
    background: color-mix(in srgb, var(--accent) 8%, transparent); outline: none;
  }
  .legend li.tunable:hover .model-chip { border-color: var(--accent); color: var(--accent); }
  .model-chip {
    margin-left: auto; font-family: ui-monospace, Menlo, monospace; font-size: 11px;
    padding: 2px 8px; border-radius: 999px; border: 1px solid var(--border); color: var(--muted);
  }
  a { color: var(--accent); }

  .rings-head { display: flex; align-items: center; gap: 12px; margin: 0 0 12px; }
  .rings-head h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); }
  .rings { grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); margin-bottom: 22px; }
  .ring-card { cursor: pointer; position: relative; }
  .ring-card.active { border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }
  .ring-card .rc-head { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; }
  .ring-card .rc-name { font-weight: 600; font-size: 14px; }
  .ring-card .rc-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--idle); flex: none; }
  .ring-card.live .rc-dot { background: var(--pass); }
  .ring-card .rc-meta { font-size: 12px; color: var(--muted); }
  .ring-card .rc-flow {
    margin-top: 8px; font-family: ui-monospace, Menlo, monospace; font-size: 10px;
    color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .ring-card .rc-kill {
    position: absolute; top: 10px; right: 10px; background: none; border: 0; padding: 2px 6px;
    color: var(--muted); font-size: 15px; line-height: 1; cursor: pointer; border-radius: 6px;
  }
  .ring-card .rc-kill:hover { color: var(--fail); background: color-mix(in srgb, var(--fail) 12%, transparent); }

  .head-row { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }
  button.icon {
    width: 28px; height: 28px; padding: 0; border-radius: 8px; font-size: 17px; line-height: 1;
    background: transparent; color: var(--muted); border: 1px solid var(--border); font-weight: 400;
  }
  button.icon:hover { border-color: var(--accent); color: var(--accent); filter: none; }

  /* A terminal stays dark in both themes — that is what makes it read as a
     console rather than another panel. */
  .term {
    margin: 0; padding: 12px 14px; border-radius: 8px; height: 300px; overflow-y: auto;
    background: #0c0e13; color: #cfd6e4; border: 1px solid #222735;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px; line-height: 1.55; white-space: pre-wrap; word-break: break-word;
  }
  /* Hanging indent: wrapped text lines up past the timestamp column. */
  .term .ln { padding-left: 13ch; text-indent: -13ch; }
  .term .t { color: #5b6472; }
  .term .st { color: #6f97f5; }
  .term .dim { color: #6b7484; }
  .term .ok { color: #3ecf8e; }
  .term .warn { color: #e5b23c; }
  .term .err { color: #f2705a; }
  .term .ms { color: #8b94a3; }
  .term .arrow { color: #6b7484; }
  tbody tr.sel { background: color-mix(in srgb, var(--accent) 12%, transparent); }
  tbody tr.sel td:first-child { box-shadow: inset 2px 0 0 var(--accent); }

  .field { margin-bottom: 10px; }
  .field label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
  .field .hint { font-size: 11px; color: var(--muted); margin-top: 3px; }
  .req { color: var(--fail); }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Inference Ring Bus <span id="uptime"></span></h1>
    <span class="pill" id="state">connecting…</span>
    <div class="spacer"></div>
    <span class="pill" id="stamp"></span>
  </header>

  <div class="rings-head">
    <h2 style="margin:0">Rings</h2>
    <button class="ghost" id="new-ring">+ New ring</button>
  </div>
  <div class="grid rings" id="rings"></div>

  <div class="grid stats" id="stats"></div>

  <div class="grid cols">
    <div>
      <div class="card" style="margin-bottom:16px">
        <div class="head-row">
          <h2 style="margin:0">Ring topology <span class="note" id="ring-name"></span></h2>
          <button class="icon" id="add-station" title="Add a process to this ring">+</button>
        </div>
        <svg id="ring" viewBox="0 0 320 260" role="img" aria-label="Ring topology"></svg>
        <ol class="legend" id="legend"></ol>
        <p class="note" style="margin:12px 0 0">
          Agent contract: <a href="/llms.txt">/llms.txt</a> · <a href="/api/spec">/api/spec</a>
        </p>
      </div>
      <div class="card">
        <h2>Inject task</h2>
        <form id="inject">
          <div id="drop">
            <textarea id="content" placeholder="Task content to circulate, or drop a file here…" required></textarea>
          </div>
          <div class="row">
            <button type="button" class="ghost" id="pick">Choose file…</button>
            <span class="note" id="file-note">or drop a .md spec onto the box</span>
            <input type="file" id="file" hidden
                   accept=".md,.markdown,.txt,.json,.yaml,.yml,.py,.js,.ts,.rst,.csv,text/*">
          </div>
          <input id="metadata" placeholder='metadata (optional JSON, e.g. {"source":"cli"})'>
          <div class="row">
            <select id="station"><option value="">first station</option></select>
            <button type="submit" id="go">Inject</button>
          </div>
          <div class="note" id="note"></div>
        </form>
      </div>
    </div>

    <div>
      <div class="card">
      <h2>Tasks</h2>
      <div class="scroll">
        <table>
          <thead><tr><th>Task</th><th>Status</th><th>Turns</th><th>Next</th><th>Content</th></tr></thead>
          <tbody id="tasks"></tbody>
        </table>
      </div>
      <div class="empty" id="none" hidden>No tasks yet — inject one to start circulation.</div>
      </div>

      <div class="card" style="margin-top:16px">
      <div class="head-row">
        <h2 style="margin:0">Trace <span class="note" id="trace-task"></span></h2>
        <div class="row" style="gap:12px">
          <button class="ghost" id="trace-detail" disabled>Details</button>
          <label class="note" style="display:flex;align-items:center;gap:6px;cursor:pointer">
            <input type="checkbox" id="trace-follow" checked style="width:auto;margin:0">
            follow
          </label>
        </div>
      </div>
      <pre class="term" id="trace"><span class="dim">Select a task to watch it move through the ring.</span></pre>
      </div>
    </div>
  </div>
</div>

<dialog id="detail"><div id="detail-body"></div>
  <div class="row" style="margin-top:16px"><button id="close">Close</button></div>
</dialog>

<dialog id="station-dialog"><div id="station-body"></div>
  <div class="row" style="margin-top:16px"><button class="ghost" id="station-close">Close</button></div>
</dialog>

<dialog id="add-dialog">
  <h2>Add a process</h2>
  <div class="field">
    <label for="new-name">Station name <span class="req">*</span></label>
    <input id="new-name" placeholder="e.g. lint_step">
  </div>
  <div class="field">
    <label for="new-type">Process type</label>
    <select id="new-type"></select>
    <div class="hint" id="type-help"></div>
  </div>
  <div id="type-fields"></div>
  <div class="field">
    <label for="new-position">Position in ring</label>
    <select id="new-position"></select>
  </div>
  <div class="row" style="margin-top:14px">
    <button id="add-confirm">Add to ring</button>
    <button class="ghost" id="add-cancel">Cancel</button>
  </div>
  <div class="note" id="add-note"></div>
</dialog>

<dialog id="ring-dialog">
  <h2>New ring</h2>
  <p class="note" style="margin:0 0 12px">
    Starts from a minimal ring you can extend with + afterwards.
  </p>
  <div class="field">
    <label for="ring-name">Name <span class="req">*</span></label>
    <input id="ring-name-input" placeholder="e.g. spec-refiner">
  </div>
  <div class="field">
    <label for="ring-endpoint">Model endpoint</label>
    <input id="ring-endpoint" placeholder="http://192.168.1.214:4000/v1">
  </div>
  <div class="field">
    <label for="ring-model">Model</label>
    <input id="ring-model" placeholder="muse">
  </div>
  <div class="row" style="margin-top:14px">
    <button id="ring-confirm">Create ring</button>
    <button class="ghost" id="ring-cancel">Cancel</button>
  </div>
  <div class="note" id="ring-note"></div>
</dialog>

<script>
const $ = (id) => document.getElementById(id);
let ringOrder = [];
// Every ring-scoped request goes through here, so switching rings switches
// what the whole dashboard is looking at.
let currentRing = "default";
let stationTypes = {};
const api = (p) => `/api/rings/${encodeURIComponent(currentRing)}${p}`;

// The control plane requires a bearer token when it is bound beyond loopback.
// Keep the token in localStorage and ask for it once, on the first 401.
let apiToken = localStorage.getItem("irb_token") || "";
const apiFetch = async (url, opts = {}) => {
  const headers = new Headers(opts.headers || {});
  if (apiToken) headers.set("Authorization", `Bearer ${apiToken}`);
  const res = await fetch(url, { ...opts, headers });
  if (res.status === 401) {
    const entered = prompt("IRB API token required:");
    if (entered) {
      apiToken = entered.trim();
      localStorage.setItem("irb_token", apiToken);
      return apiFetch(url, opts);
    }
  }
  return res;
};

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c =>
  ({ "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;" }[c]));

const outputName = (p) => {
  const parts = String(p || "").split(/[/\\\\]/);
  return parts[parts.length - 1] || "output.txt";
};

// The document endpoint is protected like the rest of /api, so fetch it the
// same way apiFetch does and hand the browser a local blob. Keeping the token
// in the request header means it never lands in a URL, tab history or log.
async function openTaskOutput(taskId, name) {
  const status = $("output-status");
  if (status) status.textContent = "";
  const res = await apiFetch(api("/api/tasks/" + encodeURIComponent(taskId) + "/output"));
  if (!res.ok) {
    let message = `Could not open the document (HTTP ${res.status}).`;
    try { message = (await res.json()).error || message; } catch (_) {}
    if (status) status.textContent = message;
    return;
  }
  const href = URL.createObjectURL(await res.blob());
  const link = document.createElement("a");
  link.href = href;
  link.download = name || "output.txt";
  document.body.appendChild(link);
  link.click();
  link.remove();
  // Give the browser time to start the download before releasing the blob.
  setTimeout(() => URL.revokeObjectURL(href), 60000);
}

function duration(sec) {
  sec = Math.floor(sec || 0);
  if (sec < 60) return sec + "s";
  if (sec < 3600) return Math.floor(sec / 60) + "m " + (sec % 60) + "s";
  return Math.floor(sec / 3600) + "h " + Math.floor((sec % 3600) / 60) + "m";
}

function drawRing(order, occupancy) {
  const svg = $("ring");
  if (!order.length) { svg.innerHTML = ""; return; }
  const cx = 160, cy = 122, r = 86;
  const pts = order.map((name, i) => {
    const a = (i / order.length) * 2 * Math.PI - Math.PI / 2;
    return { name, x: cx + r * Math.cos(a), y: cy + r * Math.sin(a) };
  });

  let out = `<circle cx="${cx}" cy="${cy}" r="${r}" fill="none"
    stroke="var(--border)" stroke-width="1.5"/>`;

  // direction arrows sitting on the ring between stations
  pts.forEach((p, i) => {
    const n = pts[(i + 1) % pts.length];
    const a = Math.atan2(n.y - cy, n.x - cx), b = Math.atan2(p.y - cy, p.x - cx);
    let mid = (a + b) / 2;
    if (Math.abs(a - b) > Math.PI) mid += Math.PI;
    const mx = cx + r * Math.cos(mid), my = cy + r * Math.sin(mid);
    const t = mid + Math.PI / 2;
    out += `<polygon points="0,-4 7,0 0,4" fill="var(--idle)"
      transform="translate(${mx.toFixed(1)},${my.toFixed(1)}) rotate(${(t * 180 / Math.PI).toFixed(1)})"/>`;
  });

  pts.forEach(p => {
    const n = occupancy[p.name] || 0;
    const fill = n ? "var(--accent)" : "var(--panel)";
    const stroke = n ? "var(--accent)" : "var(--border)";
    out += `<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="15"
      fill="${fill}" stroke="${stroke}" stroke-width="2"/>`;
    if (n) {
      out += `<text class="node-count" x="${p.x.toFixed(1)}" y="${(p.y + 3).toFixed(1)}"
        text-anchor="middle">${n}</text>`;
    }
    const below = p.y > cy;
    out += `<text class="node-label" x="${p.x.toFixed(1)}"
      y="${(p.y + (below ? 30 : -22)).toFixed(1)}" text-anchor="middle">${esc(p.name)}</text>`;
  });
  svg.innerHTML = out;
}

function renderLegend(stations, occupancy) {
  $("legend").innerHTML = stations.map((st, i) => {
    const n = occupancy[st.name] || 0;
    const tunable = Boolean(st.model);
    const bits = [];
    if (st.allowed_models) bits.push(`limited to ${esc(st.allowed_models.join(", "))}`);
    if (st.overridable) bits.push(`per-task: ${esc(st.overridable.join(", "))}`);
    return `<li class="${n ? "busy" : ""} ${tunable ? "tunable" : ""}"
                ${tunable ? `data-station="${esc(st.name)}" tabindex="0" role="button"
                             title="Click to change this station's model"` : ""}>
      <div class="head">
        <span class="num">${i + 1}</span>
        <span class="name">${esc(st.name)}</span>
        <span class="kind">${esc(st.type)}</span>
        ${n ? `<span class="tag circulating">${n} here</span>` : ""}
        ${tunable ? `<span class="model-chip">${esc(st.model)}</span>` : ""}
      </div>
      <div class="role">${esc(st.role)}</div>
      ${bits.length ? `<div class="meta">${bits.join(" · ")}</div>` : ""}
    </li>`;
  }).join("");
}

// --- Station model picker ------------------------------------------------
// Click a model-backed station to see what its endpoint serves and retarget
// it. The change is runtime-only; irb.yaml is restored on restart.
async function openStationPicker(name) {
  $("station-body").innerHTML = `<h2>${esc(name)}</h2><p class="note">Loading models…</p>`;
  $("station-dialog").showModal();
  try {
    const res = await apiFetch(api(`/api/stations/${encodeURIComponent(name)}/models`));
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "could not load models");

    const options = (data.models || []).map(m =>
      `<option value="${esc(m)}"${m === data.current ? " selected" : ""}>${esc(m)}</option>`
    ).join("");

    $("station-body").innerHTML = `
      <h2>${esc(name)}</h2>
      <p class="note" style="margin:0 0 12px">
        Currently running <b class="mono">${esc(data.current || "—")}</b>.
        ${data.allowed_models
          ? `Restricted to ${esc(data.allowed_models.join(", "))}.`
          : `${(data.models || []).length} models available at this endpoint.`}
      </p>
      ${data.error ? `<p class="note" style="color:var(--fail)">${esc(data.error)}</p>` : ""}
      ${options
        ? `<select id="model-choice">${options}</select>
           <div class="row" style="margin-top:12px">
             <button id="apply-model">Use this model</button>
             <span class="note" id="apply-note">Applies to every following task until restart.</span>
           </div>`
        : `<p class="note">No models to choose from.</p>`}`;

    const apply = $("apply-model");
    if (apply) {
      apply.addEventListener("click", async () => {
        const model = $("model-choice").value;
        apply.disabled = true;
        $("apply-note").textContent = "applying…";
        try {
          const r = await apiFetch(api(`/api/stations/${encodeURIComponent(name)}`), {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ model }),
          });
          const out = await r.json();
          if (!r.ok) throw new Error(out.error || "could not apply");
          $("apply-note").textContent = `now running ${out.model}`;
          refresh();
        } catch (e) {
          $("apply-note").textContent = "error: " + e.message;
        } finally {
          apply.disabled = false;
        }
      });
    }
  } catch (e) {
    $("station-body").innerHTML =
      `<h2>${esc(name)}</h2><p class="note" style="color:var(--fail)">${esc(e.message)}</p>`;
  }
}

$("legend").addEventListener("click", (ev) => {
  const li = ev.target.closest("li.tunable");
  if (li) openStationPicker(li.dataset.station);
});
$("legend").addEventListener("keydown", (ev) => {
  if (ev.key !== "Enter" && ev.key !== " ") return;
  const li = ev.target.closest("li.tunable");
  if (li) { ev.preventDefault(); openStationPicker(li.dataset.station); }
});
$("station-close").addEventListener("click", () => $("station-dialog").close());

function renderStats(s) {
  const cells = [
    ["Queue depth", s.queue_depth],
    ["In flight", s.in_flight],
    ["Tasks total", s.total_tasks_ever],
    ["Circulating", (s.tasks_by_status || {}).circulating || 0],
    ["Off-ramped", (s.tasks_by_status || {}).off_ramped || 0],
    ["Max turns", s.max_turns],
  ];
  $("stats").innerHTML = cells.map(([l, v]) =>
    `<div class="card stat"><div class="label">${l}</div><div class="value">${v ?? 0}</div></div>`
  ).join("");
}

function renderTasks(tasks) {
  $("none").hidden = tasks.length > 0;
  $("tasks").innerHTML = tasks.map(t => `
    <tr data-id="${esc(t.task_id)}">
      <td class="mono">${esc(t.task_id.slice(0, 8))}</td>
      <td><span class="tag ${esc(t.status)}">${esc(t.status)}</span></td>
      <td>${t.turn_count}</td>
      <td class="mono">${esc(t.next_station || "—")}</td>
      <td><div class="trunc">${esc(t.content)}</div></td>
    </tr>`).join("");
  // innerHTML replaced the rows, so re-apply the selection marker.
  document.querySelectorAll("#tasks tr").forEach(tr =>
    tr.classList.toggle("sel", tr.dataset.id === selectedTask));
}

let stationIndex = [];

// --- Trace terminal ------------------------------------------------------
// Replays the runtime's own narration of a task: entering a station, what it
// decided, how long it took, and why it left the ring.
let selectedTask = null;
let traceSeq = 0;

function clockOf(ts) {
  const d = new Date(ts * 1000);
  return d.toTimeString().slice(0, 8) + "." +
    String(d.getMilliseconds()).padStart(3, "0");
}

const VERDICT_CLASS = { PASS: "ok", FAIL: "warn", HUMAN_REVIEW: "warn" };

function traceLine(ev) {
  const time = `<span class="t">${clockOf(ev.ts)}</span>`;
  const station = `<span class="st">${esc((ev.station || "").padEnd(18))}</span>`;
  const turn = `<span class="dim">t${ev.turn}</span>`;
  const ms = ev.elapsed_ms == null ? "" :
    ` <span class="ms">${ev.elapsed_ms}ms</span>`;
  const score = ev.score == null ? "" :
    ` <span class="dim">score=</span><span class="ms">${ev.score.toFixed(2)}</span>`;
  const detail = ev.detail ? ` <span class="dim">${esc(String(ev.detail).slice(0, 110))}</span>` : "";

  const line = (inner) => `<div class="ln">${inner}</div>`;

  switch (ev.event) {
    case "injected":
      return line(`${time} ${turn} <span class="ok">▸ injected</span> <span class="st">${esc(ev.station)}</span>${detail}`);
    case "station_enter":
      return line(`${time} ${turn} ${station}<span class="arrow">→ enter</span>${detail}`);
    case "station_exit": {
      const cls = VERDICT_CLASS[ev.verdict] || "dim";
      return line(`${time} ${turn} ${station}<span class="${cls}">${esc(ev.verdict)}</span>${ms}${score}${detail}`);
    }
    case "retry":
      return line(`${time} ${turn} ${station}<span class="warn">↻ retry</span>${detail}`);
    case "off_ramp":
      return line(`${time} ${turn} <span class="ok">■ off-ramp</span>${detail}`);
    default:
      return line(`${time} ${turn} <span class="dim">${esc(ev.event)}</span>${detail}`);
  }
}

function selectTask(taskId) {
  selectedTask = taskId;
  $("trace-detail").disabled = !taskId;
  traceSeq = 0;
  $("trace").innerHTML = '<span class="dim">waiting for events…</span>';
  $("trace-task").textContent = taskId ? `· ${taskId.slice(0, 8)}` : "";
  document.querySelectorAll("#tasks tr").forEach(tr =>
    tr.classList.toggle("sel", tr.dataset.id === taskId));
  refreshTrace();
}

async function refreshTrace() {
  if (!selectedTask) return;
  try {
    const res = await apiFetch(api(`/api/tasks/${encodeURIComponent(selectedTask)}/trace?since=${traceSeq}`));
    if (!res.ok) return;
    const data = await res.json();
    if (!data.events.length && traceSeq === 0) {
      $("trace").innerHTML = '<span class="dim">no events recorded for this task</span>';
      return;
    }
    if (!data.events.length) return;

    if (traceSeq === 0) {
      $("trace").innerHTML = data.dropped
        ? `<div class="ln dim">… ${data.dropped} earlier events dropped from the window</div>`
        : "";
    }
    $("trace").insertAdjacentHTML("beforeend",
      data.events.map(traceLine).join(""));
    traceSeq = data.latest_seq;
    if ($("trace-follow").checked) $("trace").scrollTop = $("trace").scrollHeight;
  } catch (e) {
    // A dropped poll is not worth clearing the terminal for.
  }
}

// --- Rings ---------------------------------------------------------------
function renderRings(rings) {
  $("rings").innerHTML = rings.map(r => `
    <div class="card ring-card ${r.running ? "live" : ""} ${r.ring_id === currentRing ? "active" : ""}"
         data-ring="${esc(r.ring_id)}" tabindex="0" role="button">
      ${r.is_default ? "" : `<button class="rc-kill" data-kill="${esc(r.ring_id)}"
                                     title="Decommission this ring">&times;</button>`}
      <div class="rc-head">
        <span class="rc-dot"></span>
        <span class="rc-name">${esc(r.name)}</span>
      </div>
      <div class="rc-meta">
        ${r.station_count} stations · ${r.total_tasks_ever} tasks ·
        ${r.in_flight} in flight${r.is_default ? " · from irb.yaml" : ""}
      </div>
      <div class="rc-flow">${esc(r.ring_order.join(" → "))}</div>
    </div>`).join("");
}

$("rings").addEventListener("click", async (ev) => {
  const kill = ev.target.closest("[data-kill]");
  if (kill) {
    ev.stopPropagation();
    const id = kill.dataset.kill;
    if (!confirm(`Decommission ring "${id}"? Its in-flight tasks are discarded.`)) return;
    const res = await apiFetch(`/api/rings/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (res.ok && currentRing === id) currentRing = "default";
    refresh();
    return;
  }
  const card = ev.target.closest("[data-ring]");
  if (card) { currentRing = card.dataset.ring; refresh(); }
});

// --- Add a process to the ring -------------------------------------------
function renderTypeFields(type) {
  const spec = stationTypes[type];
  $("type-help").textContent = spec ? spec.description : "";
  $("type-fields").innerHTML = (spec ? spec.fields : []).map(f => {
    const val = f.default === undefined ? "" :
      (Array.isArray(f.default) ? f.default.join(", ") : f.default);
    const control = f.type === "text"
      ? `<textarea data-field="${esc(f.name)}" style="min-height:56px"></textarea>`
      : `<input data-field="${esc(f.name)}" value="${esc(val)}">`;
    return `<div class="field">
      <label>${esc(f.name)}${f.required ? ' <span class="req">*</span>' : ""}</label>
      ${control}
      ${f.help ? `<div class="hint">${esc(f.help)}</div>` : ""}
    </div>`;
  }).join("");
}

function collectSpec(type) {
  const spec = { type };
  (stationTypes[type] ? stationTypes[type].fields : []).forEach(f => {
    const el = document.querySelector(`[data-field="${f.name}"]`);
    if (!el) return;
    const raw = el.value.trim();
    if (!raw) return;
    if (f.type === "number") spec[f.name] = Number(raw);
    else if (f.type === "list") spec[f.name] = raw.split(",").map(s => s.trim()).filter(Boolean);
    else spec[f.name] = raw;
  });
  return spec;
}

async function openAddStation() {
  if (!Object.keys(stationTypes).length) {
    stationTypes = (await apiFetch("/api/station-types").then(r => r.json())).types || {};
  }
  $("new-type").innerHTML = Object.entries(stationTypes)
    .map(([k, v]) => `<option value="${esc(k)}">${esc(v.label)} (${esc(k)})</option>`).join("");
  $("new-position").innerHTML = ringOrder
    .map((n, i) => `<option value="${i}">before ${esc(n)}</option>`).join("") +
    `<option value="${ringOrder.length}" selected>at the end</option>`;
  $("new-name").value = "";
  $("add-note").textContent = "";
  renderTypeFields($("new-type").value);
  $("add-dialog").showModal();
}

$("add-station").addEventListener("click", openAddStation);
$("new-type").addEventListener("change", (ev) => renderTypeFields(ev.target.value));
$("add-cancel").addEventListener("click", () => $("add-dialog").close());

$("add-confirm").addEventListener("click", async () => {
  const name = $("new-name").value.trim();
  if (!name) { $("add-note").textContent = "a station name is required"; return; }
  const body = {
    name,
    spec: collectSpec($("new-type").value),
    position: Number($("new-position").value),
  };
  $("add-confirm").disabled = true;
  $("add-note").textContent = "adding…";
  try {
    const res = await apiFetch(api("/api/stations"), {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    const out = await res.json();
    if (!res.ok) throw new Error((out.problems || [out.error]).join("; "));
    $("add-dialog").close();
    refresh();
  } catch (e) {
    $("add-note").textContent = "error: " + e.message;
  } finally {
    $("add-confirm").disabled = false;
  }
});

// --- Create a ring -------------------------------------------------------
$("new-ring").addEventListener("click", () => {
  $("ring-name-input").value = "";
  $("ring-note").textContent = "";
  $("ring-dialog").showModal();
});
$("ring-cancel").addEventListener("click", () => $("ring-dialog").close());

$("ring-confirm").addEventListener("click", async () => {
  const name = $("ring-name-input").value.trim();
  const endpoint = $("ring-endpoint").value.trim();
  const model = $("ring-model").value.trim();
  if (!name) { $("ring-note").textContent = "a name is required"; return; }
  if (!endpoint || !model) {
    $("ring-note").textContent = "an endpoint and model are required"; return;
  }
  const body = {
    name,
    ring_order: ["input_guard", "model_a", "convergence_guard", "output_guard"],
    stations: {
      input_guard: { type: "input_validation" },
      model_a: { type: "llm", endpoint, model },
      convergence_guard: { type: "convergence" },
      output_guard: { type: "output_validation" },
    },
  };
  $("ring-confirm").disabled = true;
  $("ring-note").textContent = "creating…";
  try {
    const res = await apiFetch("/api/rings", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    const out = await res.json();
    if (!res.ok) throw new Error((out.problems || [out.error]).join("; "));
    currentRing = out.ring_id;
    $("ring-dialog").close();
    refresh();
  } catch (e) {
    $("ring-note").textContent = "error: " + e.message;
  } finally {
    $("ring-confirm").disabled = false;
  }
});

async function refresh() {
  try {
    const rings = (await apiFetch("/api/rings").then(r => r.json())).rings || [];
    // A ring can vanish underneath us if another client decommissions it.
    if (rings.length && !rings.some(r => r.ring_id === currentRing)) {
      currentRing = rings[0].ring_id;
    }
    renderRings(rings);
    const active = rings.find(r => r.ring_id === currentRing);
    $("ring-name").textContent = active ? `· ${active.name}` : "";

    const [s, t, st] = await Promise.all([
      apiFetch(api("/api/status")).then(r => r.json()),
      apiFetch(api("/api/tasks")).then(r => r.json()),
      apiFetch(api("/api/stations")).then(r => r.json()),
    ]);
    stationIndex = st.stations || [];
    $("state").textContent = s.running ? "running" : "stopped";
    $("state").className = "pill " + (s.running ? "live" : "down");
    $("uptime").textContent = s.running ? "· up " + duration(s.uptime_seconds) : "";
    $("stamp").textContent = new Date().toLocaleTimeString();

    if (JSON.stringify(s.ring_order) !== JSON.stringify(ringOrder)) {
      ringOrder = s.ring_order || [];
      $("station").innerHTML = '<option value="">first station</option>' +
        ringOrder.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
    }
    renderStats(s);

    const tasks = t.tasks || [];
    const occupancy = {};
    tasks.filter(x => x.status === "circulating")
         .forEach(x => { occupancy[x.next_station] = (occupancy[x.next_station] || 0) + 1; });
    drawRing(ringOrder, occupancy);
    renderLegend(stationIndex, occupancy);
    renderTasks(tasks);
  } catch (e) {
    $("state").textContent = "unreachable";
    $("state").className = "pill down";
  }
}

// --- File injection ------------------------------------------------------
// The file is read in the browser and its text becomes the task payload, so
// the API stays JSON-only and you can review or edit a spec before injecting.
const MAX_FILE_BYTES = 1024 * 1024;
let loadedFile = null;

async function loadFile(file) {
  if (!file) return;
  if (file.size > MAX_FILE_BYTES) {
    $("file-note").textContent =
      `${file.name} is ${(file.size / 1024).toFixed(0)}KB — limit is 1MB`;
    return;
  }
  try {
    const text = await file.text();
    if (!text.trim()) {
      $("file-note").textContent = `${file.name} is empty`;
      return;
    }
    $("content").value = text;
    loadedFile = { filename: file.name, bytes: file.size };
    $("file-note").textContent =
      `loaded ${file.name} (${(file.size / 1024).toFixed(1)}KB, ${text.split(/\\r?\\n/).length} lines)`;
  } catch (e) {
    $("file-note").textContent = "could not read file: " + e.message;
  }
}

$("pick").addEventListener("click", () => $("file").click());
$("file").addEventListener("change", (ev) => loadFile(ev.target.files[0]));

const drop = $("drop");
["dragenter", "dragover"].forEach(evt =>
  drop.addEventListener(evt, (e) => { e.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach(evt =>
  drop.addEventListener(evt, (e) => { e.preventDefault(); drop.classList.remove("over"); }));
drop.addEventListener("drop", (e) => loadFile(e.dataTransfer.files[0]));

// Typing over a loaded file means it is no longer that file's contents.
$("content").addEventListener("input", () => {
  if (loadedFile) {
    loadedFile = null;
    $("file-note").textContent = "or drop a .md spec onto the box";
  }
});

$("inject").addEventListener("submit", async (ev) => {
  ev.preventDefault();

  // Validate metadata locally so a typo is caught here, not as a 400.
  const rawMeta = $("metadata").value.trim();
  let metadata = null;
  if (rawMeta) {
    try {
      metadata = JSON.parse(rawMeta);
      if (typeof metadata !== "object" || metadata === null || Array.isArray(metadata)) {
        throw new Error("must be a JSON object");
      }
    } catch (e) {
      $("metadata").classList.add("bad");
      $("note").textContent = "metadata: " + e.message;
      return;
    }
  }
  $("metadata").classList.remove("bad");

  // Record provenance when the payload came from a file, without clobbering
  // any key the user set by hand.
  if (loadedFile) metadata = Object.assign({ source: "file" }, loadedFile, metadata || {});

  const body = {
    content: $("content").value,
    station: $("station").value || null,
    metadata: metadata,
  };
  $("go").disabled = true;
  $("note").textContent = "injecting…";
  try {
    const res = await apiFetch(api("/api/inject"), {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "inject failed");
    $("note").textContent = "injected " + data.task_id.slice(0, 8) + " → " + data.next_station;
    $("content").value = "";
    $("metadata").value = "";
    $("file").value = "";
    loadedFile = null;
    $("file-note").textContent = "or drop a .md spec onto the box";
    refresh();
  } catch (e) {
    $("note").textContent = "error: " + e.message;
  } finally {
    $("go").disabled = false;
  }
});

$("tasks").addEventListener("click", (ev) => {
  const row = ev.target.closest("tr");
  if (row) selectTask(row.dataset.id);
});

async function openTaskDetail(taskId) {
  const res = await apiFetch(api("/api/tasks/" + taskId));
  if (!res.ok) return;
  const t = await res.json();
  const hist = (t.history || []).map(h => `
    <li><span class="mono">${esc(h.station)}</span>
        <span class="tag ${esc((h.verdict || "").toLowerCase())}">${esc(h.verdict)}</span>
        <span>${esc(h.reason || "")}</span></li>`).join("");
  $("detail-body").innerHTML = `
    <h2>Task ${esc(t.task_id.slice(0, 8))}</h2>
    <div class="row" style="gap:8px;margin-bottom:10px">
      <span class="tag ${esc(t.status)}">${esc(t.status)}</span>
      <span class="note">${t.turn_count} turns · ${t.checkpoints} checkpoints · next ${esc(t.next_station || "—")}</span>
    </div>
    <div class="card mono" style="font-size:12px;white-space:pre-wrap">${esc(t.content)}</div>
    ${t.output_path ? `<h2 style="margin-top:16px">Output</h2>
      <div class="note" style="margin-bottom:6px">
        <button class="linklike" data-output-task="${esc(t.task_id)}"
                data-output-name="${esc(outputName(t.output_path))}">open document</button>
        · <span class="mono">${esc(t.output_path)}</span>
        <span class="note" id="output-status"></span>
      </div>` : ""}
    ${Object.keys(t.overrides || {}).length ? `<h2 style="margin-top:16px">Inference overrides</h2>
      <div class="card mono" style="font-size:12px;white-space:pre-wrap">${esc(JSON.stringify(t.overrides, null, 2))}</div>` : ""}
    ${Object.keys(t.metadata || {}).length ? `<h2 style="margin-top:16px">Metadata</h2>
      <div class="card mono" style="font-size:12px;white-space:pre-wrap">${esc(JSON.stringify(t.metadata, null, 2))}</div>` : ""}
    <h2 style="margin-top:16px">Checkpoint history</h2>
    <ul class="hist">${hist || '<li><span class="note">none yet</span></li>'}</ul>`;
  $("detail").showModal();
}

$("close").addEventListener("click", () => $("detail").close());
$("detail-body").addEventListener("click", (ev) => {
  const trigger = ev.target.closest("[data-output-task]");
  if (trigger) openTaskOutput(trigger.dataset.outputTask, trigger.dataset.outputName);
});
$("trace-detail").addEventListener("click", () => {
  if (selectedTask) openTaskDetail(selectedTask);
});

refresh();
setInterval(refresh, 2000);
setInterval(refreshTrace, 1000);
</script>
</body>
</html>
"""
