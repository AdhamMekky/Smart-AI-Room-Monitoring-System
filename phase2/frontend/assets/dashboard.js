import {draw} from "./charts.js";

const $ = selector => document.querySelector(selector);
const specs = [
  {key:"temperature", title:"Temperature", icon:"thermometer", device:"dht11", unit:"°C"},
  {key:"humidity", title:"Humidity", icon:"drop", device:"dht11", unit:"%"},
  {key:"motion", title:"Motion", icon:"motion", device:"pir", unit:""},
  {key:"light", title:"Light intensity", icon:"sun", device:"ldr", unit:"ADC"},
];
const devices = {
  dht11: ["DHT11", "Temperature & humidity"],
  pir: ["PIR", "Motion"],
  ldr: ["LDR / MCP3008", "Light intensity & voltage"],
};
const states = {ok:"OK", warming_up:"Warming up", initializing:"Initializing", error:"Error", stale:"Stale"};
const limits = {history:500, age:20000};
let rows = [], count = 120, pending = true, loadError = "";
let socket, reconnect, controller, stopped = false, retries = 0, received = 0;

function icon(name) {
  return `<svg class="icon" aria-hidden="true"><use href="#${name}"/></svg>`;
}
for (const s of specs) {
  $("#cards").insertAdjacentHTML("beforeend", `
    <article class="panel card ${s.key}">
      <div class="sensor-head"><div class="tile">${icon(s.icon)}</div><span class="badge"></span></div>
      <h3>${s.title}</h3><div class="value"></div><div class="detail"></div>
    </article>`);
}
for (const s of [specs[0], specs[1], specs[3], specs[2]]) {
  $("#charts").insertAdjacentHTML("beforeend", `
    <article class="panel chart ${s.key}">
      <h3 class="chart-title">${icon(s.icon)}${s.title} <span>${s.unit || "PIR"}</span></h3>
      <div class="plot"></div>
    </article>`);
}
for (const [name,[device,measures]] of Object.entries(devices)) {
  $("#devices").insertAdjacentHTML("beforeend", `<tr id="${name}">
    <td>${device}</td><td>${measures}</td><td><span class="badge"></span></td><td></td></tr>`);
}

const local = new Intl.DateTimeFormat(undefined, {dateStyle:"medium",timeStyle:"medium"});
const formatTime = timestamp => timestamp ? local.format(new Date(timestamp)) : "N/A";
$("#zone").textContent = "Local time · " + local.resolvedOptions().timeZone.replaceAll("_", " ");
function badge(element, state, label) {
  element.dataset.state = state;
  element.textContent = label;
}

function renderConnection() {
  const current = rows.at(-1);
  const status = $("#connection");
  const liveSocket = socket?.readyState === WebSocket.OPEN;
  if (!liveSocket) {
    badge(status, retries ? "error" : "", retries ? "Reconnecting" : "Connecting");
  } else if (!current) {
    badge(status, "", "Waiting for data");
  } else if (Date.now() - Date.parse(current.timestamp) > limits.age ||
             (received && Date.now() - received > limits.age)) {
    badge(status, "stale", "No recent data");
  } else if (received) {
    badge(status, "ok", "Live");
  } else {
    badge(status, "", "Awaiting feed");
  }
  const offline = !liveSocket && retries > 0;
  const message = offline ? "Live connection lost. Reconnecting automatically." : loadError;
  $("#notice").hidden = !message;
  $("#notice span").textContent = message;
  $("#notice button").hidden = offline;
}

function renderCharts() {
  const selected = rows.slice(-count);
  for (const spec of specs) draw($(".chart." + spec.key + " .plot"), spec, selected, pending);
  $("#sample-count").textContent = pending && !selected.length ? "Loading history…" :
    "Showing " + selected.length + (selected.length === 1 ? " reading" : " readings");
}

function render() {
  const current = rows.at(-1);
  const missing = pending ? "Loading…" : "No data";
  $("#last-label").hidden = !current;
  $("#last").textContent = current ? formatTime(current.timestamp) + " local" :
    pending ? "Loading readings…" : loadError ? "Readings unavailable" : "Waiting for the first reading";
  if (current) $("#last").dateTime = current.timestamp;
  for (const [name] of Object.entries(devices)) {
    const sensor = current?.sensors[name];
    const status = sensor?.status ?? "";
    const label = states[status] || missing;
    const tr = $("#" + name);
    badge(tr.querySelector(".badge"), status, label);
    tr.lastElementChild.textContent = formatTime(sensor?.last_valid_at);
    for (const s of specs.filter(s => s.device === name)) {
      const card = $(".card." + s.key);
      badge(card.querySelector(".badge"), status, label);
      const value = card.querySelector(".value");
      const v = current?.[s.key];
      const valid = sensor?.available && Number.isFinite(v);
      if (s.key === "motion") {
        value.textContent = !valid ? "Unavailable" : v === 1 ? "Motion Detected" : "No Motion";
      } else {
        value.textContent = valid ? String(v) : "N/A";
        const suffix = document.createElement("small");
        suffix.textContent = s.unit;
        value.append(suffix);
      }
      const voltage = valid && Number.isFinite(current?.voltage) ? current.voltage.toFixed(2) + " V" : "N/A";
      card.querySelector(".detail").textContent = s.key === "light" ? "LDR · 0–1023 · " + voltage :
        name === "pir" ? "PIR sensor" : "DHT11";
    }
  }
  renderConnection();
  renderCharts();
}

// REST and WebSocket share the same ordered JSON fields and UTC timestamp format.
// Merge overlapping responses, preserving distinct snapshots at the same time.
function merge(incoming) {
  const unique = new Map(rows.map(r => [JSON.stringify(r), r]));
  for (const row of incoming) {
    if (!row?.sensors || !Number.isFinite(Date.parse(row.timestamp))) throw new Error("Invalid reading");
    unique.set(JSON.stringify(row), row);
  }
  rows = Array.from(unique.values()).sort((a,b) =>
    a.timestamp < b.timestamp ? -1 : a.timestamp > b.timestamp ? 1 : 0).slice(-limits.history);
  render();
}

async function refresh() {
  controller?.abort();
  controller = new AbortController();
  const {signal} = controller;
  const timeout = setTimeout(() => { if (controller.signal === signal) controller.abort(); }, 10000);
  async function get(path) {
    const res = await fetch("/api/readings/" + path, {signal, cache:"no-store"});
    if (path === "latest" && res.status === 404) return null;
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }
  const [history, latest] = await Promise.allSettled([get("history?limit=" + limits.history), get("latest")]);
  clearTimeout(timeout);
  if (controller.signal !== signal || stopped) return;
  pending = false;
  loadError = history.status === "rejected" ? "Could not load reading history." :
    latest.status === "rejected" ? "Could not retrieve the latest reading." : "";
  try {
    const incoming = history.value?.reverse() ?? [];
    if (latest.value) incoming.push(latest.value);
    merge(incoming);
  } catch {
    loadError = "The server returned an invalid reading.";
    render();
  }
}
$("#notice button").onclick = refresh;

function connect() {
  clearTimeout(reconnect);
  if (stopped) return;
  const url = new URL("/ws/readings", location.href);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = socket = new WebSocket(url);
  const timeout = setTimeout(() => ws.close(), 10000);
  ws.onopen = () => {
    clearTimeout(timeout);
    retries = 0;
    renderConnection();
    // Opening the socket before REST synchronization closes the bootstrap race.
    refresh();
  };
  ws.onmessage = event => {
    try {
      const row = JSON.parse(event.data);
      received = Date.now();
      merge([row]);
      window.dispatchEvent(new CustomEvent("room-reading", {detail:row}));
    } catch {
      ws.close(4000, "Invalid reading");
    }
  };
  ws.onerror = () => ws.close();
  ws.onclose = () => {
    clearTimeout(timeout);
    if (stopped || socket !== ws) return;
    received = 0;
    const delay = Math.min(30000, 1000 * 2 ** Math.min(retries++, 5));
    renderConnection();
    reconnect = setTimeout(connect, delay);
  };
}
window.addEventListener("pagehide", () => {
  stopped = true;
  clearTimeout(reconnect);
  controller?.abort();
  socket?.close();
});
window.addEventListener("pageshow", () => {
  if (stopped) { stopped = false; received = 0; connect(); }
});

document.querySelectorAll(".range button").forEach(button => {
  button.onclick = () => {
    count = Number(button.dataset.count);
    document.querySelectorAll(".range button").forEach(b => b.setAttribute("aria-pressed", String(b === button)));
    renderCharts();
  };
});
function theme(mode) {
  document.documentElement.dataset.theme = mode;
  const dark = mode === "dark";
  $("#theme").innerHTML = icon(dark ? "sun" : "moon");
  $("#theme").title = "Switch to " + (dark ? "light" : "dark") + " theme";
  $("#theme").setAttribute("aria-label", $("#theme").title);
}
try { theme(localStorage.getItem("room-theme") === "dark" ? "dark" : "light"); } catch { theme("light"); }
$("#theme").onclick = () => {
  theme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
  try { localStorage.setItem("room-theme", document.documentElement.dataset.theme); } catch {}
};
function markSection() {
  const atBottom = window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 2;
  const section = atBottom && window.scrollY > 0 ? "#sensors" :
    $("#history").getBoundingClientRect().top <= 125 ? "#history" :
    $("#lighting").getBoundingClientRect().top <= 125 ? "#lighting" :
    $("#analysis").getBoundingClientRect().top <= 125 ? "#analysis" : "#overview";
  document.querySelectorAll("nav a").forEach(a => {
    if (a.hash === section) a.setAttribute("aria-current", "location");
    else a.removeAttribute("aria-current");
  });
}
window.addEventListener("scroll", markSection, {passive:true});
new ResizeObserver(renderCharts).observe($("#charts"));
render();
connect();
// Still show stored data when a proxy or network blocks WebSocket upgrades.
setTimeout(() => { if (!controller && !stopped) refresh(); }, 1000);
setInterval(renderConnection, 3000);
