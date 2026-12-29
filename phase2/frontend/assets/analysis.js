// AI has its own five-minute clock, connection and history. Sensor cards never
// provide fallback inputs. Only the server's classification determines the label.
const byId = id => document.getElementById("ai-" + id);
const text = (id, value) => { byId(id).textContent = value; };
const labels = {normal:"Normal", anomaly:"Anomaly", skipped:"Insufficient data", error:"AI error"};
const explanations = {
  normal:"The combined readings fall within the model’s usual patterns.",
  anomaly:"The model found an unusual combination of readings. This alone does not establish danger.",
};
const interval = 5 * 60 * 1000;
let rows = [], limit = 50, health = null, pending = true, error = "";
let socket, retryTimer, expiry, request, stopped = false, retries = 0, synced = false;
let utc = false, date, time, stamp;

function setFormats() {
  const zone = utc ? {timeZone:"UTC"} : {};
  date = new Intl.DateTimeFormat(undefined, {...zone, dateStyle:"medium"});
  time = new Intl.DateTimeFormat(undefined, {...zone, hour:"2-digit", minute:"2-digit", hourCycle:"h23"});
  stamp = new Intl.DateTimeFormat(undefined, {...zone, dateStyle:"medium", timeStyle:"medium"});
}
function windowText(row) {
  const a = Date.parse(row.window_start), b = Date.parse(row.window_end);
  const endDate = date.format(a) === date.format(b) ? "" : date.format(b) + " ";
  return date.format(a) + " · " + time.format(a) + "–" + endDate + time.format(b);
}
function score(value) {
  if (!Number.isFinite(value)) return "—";
  const digits = value !== 0 && Math.abs(value) < 0.000001 ? value.toExponential(3) : value.toFixed(6);
  return (value > 0 ? "+" : "") + digits;
}
const measurement = (value, unit) => Number.isFinite(value) ? value + unit : "—";
const motion = value => value === 1 ? "1 · Detected" : value === 0 ? "0 · None" : "—";
const kind = row => row.status === "completed" ? row.classification : row.status;
function valid(row) {
  if (!row || Date.parse(row.window_end) - Date.parse(row.window_start) !== interval ||
      !Number.isFinite(Date.parse(row.created_at))) return false;
  return row.status === "skipped" || row.status === "error" ||
    (row.status === "completed" && ["normal","anomaly"].includes(row.classification) &&
      Number.isFinite(row.anomaly_score));
}

function merge(incoming) {
  if (!incoming.every(valid)) throw new Error("Invalid AI window");
  const windows = new Map(rows.map(row => [Date.parse(row.window_start), row]));
  for (const row of incoming) windows.set(Date.parse(row.window_start), row);
  rows = [...windows.values()].sort((a,b) => Date.parse(b.window_start) - Date.parse(a.window_start)).slice(0,limit);
  renderHistory();
}

function renderHistory() {
  const anomalies = rows.filter(row => kind(row) === "anomaly");
  const selected = byId("filter").checked ? anomalies : rows;
  const zone = utc ? "UTC" : "local time";
  const count = anomalies.length;
  text("count", rows.length ? count + " historical " + (count === 1 ? "anomaly" : "anomalies") : "");
  byId("count").classList.toggle("highlight", count > 0);
  text("history-label", selected.length + " of " + rows.length + " windows · " + zone);
  byId("more").hidden = limit === 500 || rows.length < 50;
  byId("empty").hidden = selected.length > 0;
  text("empty", pending ? "Loading history…" : !rows.length ?
    (error ? "History unavailable." : "No recorded windows yet.") : "No anomalies in these windows.");
  const body = document.createDocumentFragment();
  for (const row of selected) {
    const tr = document.createElement("tr");
    const state = kind(row);
    tr.dataset.state = state;
    const values = [windowText(row), labels[state], row.status === "completed" ? score(row.anomaly_score) : "—",
      measurement(row.temperature," °C"), measurement(row.humidity,"%"), motion(row.motion), row.reason || "—"];
    for (const value of values) {
      const td = document.createElement("td");
      td.textContent = value;
      tr.append(td);
    }
    tr.firstChild.title = row.window_start + " – " + row.window_end;
    tr.children[2].title = row.status === "completed" ? String(row.anomaly_score) : "";
    body.append(tr);
  }
  byId("rows").replaceChildren(body);
}

function quality(q) {
  if (!q) return "";
  const parts = [];
  if (Number.isFinite(q.snapshots)) parts.push(q.snapshots + " snapshots");
  if (Number.isFinite(q.pir_coverage)) parts.push("PIR coverage " + +(100*q.pir_coverage).toFixed(1) + "%");
  if (Number.isFinite(q.max_pir_gap_seconds)) parts.push("Max gap " + +q.max_pir_gap_seconds.toFixed(2) + " s");
  if (Number.isFinite(q.dht11_age_seconds)) parts.push("DHT11 age " + +q.dht11_age_seconds.toFixed(2) + " s");
  return parts.join(" · ");
}

function currentWindow(row, now) {
  const end = Date.parse(row?.window_end);
  const due = end + interval + (health?.grace_seconds ?? 15) * 1000;
  return {fresh:end <= now && now < due, due};
}

function render() {
  clearTimeout(expiry);
  const open = socket?.readyState === WebSocket.OPEN;
  const online = open && synced;
  const latest = rows[0];
  const model = health?.model_status;
  const worker = health?.worker_retrying ? "retrying" : health?.worker_running ? "running" : "stopped";
  text("worker", "Worker " + (health ? worker : pending ? "pending" : "unknown"));
  text("model", "Model " + (model || (pending ? "pending" : "unknown")));
  byId("worker").dataset.state = !health ? "" : worker === "running" ? "ok" : "error";
  byId("model").dataset.state = model === "available" ? "ok" : model === "unavailable" ? "error" : "";
  text("connection", open ? "AI connected" : retries ? "AI reconnecting" : "Connecting AI");
  byId("connection").dataset.state = open ? "ok" : retries ? "stale" : "";
  byId("notice").hidden = !error;
  byId("notice").querySelector("span").textContent = error;

  const now = Date.now();
  // Recovery writes have a new creation timestamp but may describe old data.
  // Expire a classification when the next window is due, even on a quiet socket.
  const {fresh, due} = currentWindow(latest, now);
  let label = "Collecting data", state = "waiting", row = null;
  let message = "A new result is expected after each five-minute window closes.";
  if (pending || (online && ["pending","loading"].includes(model))) {
    message = "Checking the model and stored windows…";
  } else if (!online || worker !== "running" || !health?.model_available) {
    label = "AI unavailable";
    state = "offline";
    message = !open ? "Reconnecting to the AI feed. Saved results are in history." :
      !online ? "Waiting for AI status to be verified." :
      worker !== "running" ? "The AI worker is " + worker + "." : "The model is unavailable.";
    if (latest && latest.status !== "completed") {
      row = latest;
      if (row.reason) message += " " + row.reason;
    }
  } else if (latest && (fresh || latest.status !== "completed")) {
    row = latest;
    state = kind(row);
    label = labels[state];
    message = row.reason || explanations[state] || "Check the recorded window details.";
    if (row.status === "completed") expiry = setTimeout(render, due - now + 1);
  } else if (latest) {
    message = "Waiting for the latest window. Earlier results are in history.";
  }

  byId("verdict").dataset.state = state;
  byId("verdict").querySelector("use").setAttribute("href",
    state === "normal" ? "#check" : state === "anomaly" ? "#pulse" : "#clock");
  text("label", label);
  text("explanation", message);
  const value = row?.status === "completed" ? row.anomaly_score : null;
  text("score", score(value));
  byId("score").title = value == null ? "" : String(value);
  text("window", row ? windowText(row) : "No current result");
  text("temp", measurement(row?.temperature, " °C"));
  text("rh", measurement(row?.humidity, "%"));
  text("motion", motion(row?.motion));
  text("quality", quality(row?.quality));
  text("created", row ? "Recorded " + stamp.format(Date.parse(row.created_at)) + (utc ? " UTC" : " local") :
    "Temperature, humidity and any motion observed over five minutes");
}

async function sync(full = true) {
  // A status check must never cancel a full reconnect/backfill request.
  if (stopped || (request && !full)) return;
  request?.abort();
  const controller = request = new AbortController();
  const timer = setTimeout(() => controller.abort(), 10000);
  async function get(path) {
    const result = await fetch("/api/ai/" + path, {signal:controller.signal, cache:"no-store"});
    if (path === "latest" && result.status === 404) return null;
    if (!result.ok) throw new Error("HTTP " + result.status);
    return result.json();
  }
  const calls = [get("status")];
  if (full) calls.push(get("latest"), get("history?limit=" + limit));
  const [status, latest, history] = await Promise.allSettled(calls);
  clearTimeout(timer);
  if (request !== controller || stopped) return;
  request = null;
  pending = false;
  health = status.value ?? null;
  synced = !!health && socket?.readyState === WebSocket.OPEN;
  if (full) error = latest.status === "rejected" || !Array.isArray(history.value) ?
    "Some stored AI results could not be loaded." : "";
  if (!health) error = "Could not verify AI status.";
  try {
    const incoming = Array.isArray(history?.value) ? [...history.value] : [];
    if (latest?.value) incoming.push(latest.value);
    if (health?.latest && (full || health.latest.window_start !== rows[0]?.window_start)) incoming.push(health.latest);
    if (full || incoming.length) merge(incoming);
  } catch {
    synced = false;
    error = "The server returned an invalid AI window.";
  }
  render();
}

function connect() {
  if (stopped) return;
  const url = new URL("/ws/ai", location.href);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = socket = new WebSocket(url);
  const timeout = setTimeout(() => ws.close(), 10000);
  ws.onopen = () => {
    clearTimeout(timeout);
    if (ws !== socket || stopped) return;
    retries = 0;
    render();
    sync();
  };
  ws.onmessage = event => {
    if (ws !== socket || stopped) return;
    try {
      const row = JSON.parse(event.data);
      const previous = rows[0];
      merge([row]);
      render();
      sync(false);
      // Only new, current socket results can notify. Backfilled windows stay in history.
      if ((!previous || Date.parse(row.window_start) > Date.parse(previous.window_start)) &&
          currentWindow(row, Date.now()).fresh) {
        window.dispatchEvent(new CustomEvent("room-ai-result", {detail:row}));
      }
    } catch {
      ws.close(4000, "Invalid AI window");
    }
  };
  ws.onerror = () => ws.close();
  ws.onclose = () => {
    clearTimeout(timeout);
    if (ws !== socket || stopped) return;
    synced = false;
    health = null;
    const delay = Math.min(30000, 1000 * 2 ** Math.min(retries++,5));
    render();
    retryTimer = setTimeout(connect, delay);
  };
}

byId("zone").onclick = () => {
  utc = !utc;
  setFormats();
  text("zone", utc ? "UTC" : "Local time");
  byId("zone").title = utc ? "Switch AI times to local time" : "Switch AI times to UTC";
  byId("zone").setAttribute("aria-pressed", String(utc));
  render();
  renderHistory();
};
byId("filter").onchange = renderHistory;
byId("more").onclick = () => { limit = 500; sync(); };
byId("notice").querySelector("button").onclick = () => sync();
window.addEventListener("pagehide", () => {
  stopped = true;
  synced = false;
  clearTimeout(retryTimer);
  clearTimeout(expiry);
  request?.abort();
  request = null;
  socket?.close();
});
window.addEventListener("pageshow", () => {
  if (stopped) { stopped = false; connect(); render(); }
});
setFormats();
connect();
render();
// Still load stored history if a proxy blocks the WebSocket upgrade.
setTimeout(() => { if (pending && !request) sync(); }, 1000);
// The AI socket only announces results. Check worker/model changes during quiet periods.
setInterval(() => sync(!!error), 30000);
