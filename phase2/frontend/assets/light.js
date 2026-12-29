// Only the backend determines alert states. The existing readings socket supplies
// the ADC and sample timestamp between changes on the light socket.
const el = name => document.getElementById("light-" + name);
const set = (name, value) => { el(name).textContent = value; };
const labels = {
  normal:"Normal Lighting", dark_pending:"Darkness Pending", bright_pending:"Excessive Brightness Pending",
  too_dark:"Too Dark — Alert", too_bright:"Too Bright — Alert",
  sensor_unavailable:"Sensor Unavailable", monitoring_inactive:"Monitoring Inactive",
};
const events = {activated:"Alert activated", recovered:"Recovered", schedule_ended:"Schedule ended"};
const local = new Intl.DateTimeFormat(undefined, {dateStyle:"medium", timeStyle:"medium"});
const when = stamp => stamp ? local.format(Date.parse(stamp)) : "—";
let current, socket, request, retry, check, attempts = 0, revision = 0, stopped = false;
let history = [];

function renderHistory(incoming) {
  const unique = new Map(history.map(event => [event.id, event]));
  for (const event of incoming) unique.set(event.id, event);
  history = [...unique.values()].sort((a,b) => b.id - a.id).slice(0,50);
  const rows = document.createDocumentFragment();
  for (const event of history) {
    const tr = document.createElement("tr");
    tr.dataset.event = event.event_type;
    const condition = event.alert === "too_dark" ? "Darkness" : "Excessive brightness";
    for (const value of [when(event.occurred_at), events[event.event_type], condition, event.adc ?? "—", event.reason]) {
      const td = document.createElement("td");
      td.textContent = value;
      tr.append(td);
    }
    rows.append(tr);
  }
  el("rows").replaceChildren(rows);
  set("count", history.length + (history.length === 1 ? " event" : " events"));
  el("empty").hidden = history.length > 0;
  set("empty", "No lighting events recorded yet.");
}

function updateSample(adc, at) {
  const valid = Number.isInteger(adc);
  set("adc", valid ? adc + " ADC" : "— ADC");
  el("marker").hidden = !valid;
  if (valid) el("marker").style.left = (100 * adc / 1023) + "%";
  const since = current?.recovery_since || current?.pending_since;
  el("progress").hidden = !since || !valid;
  if (since && valid) {
    const recovering = !!current.recovery_since;
    const duration = recovering ? current.config.recovery_duration_seconds : current.config.alert_duration_seconds;
    const seconds = Math.max(0, Math.min(duration, (Date.parse(at) - Date.parse(since)) / 1000));
    const bar = el("progress").querySelector("progress");
    bar.max = duration;
    bar.value = seconds;
    el("progress").querySelector("span").textContent =
      (recovering ? "Recovery" : "Detection") + " · " + Math.floor(seconds) + " / " + duration + " s";
  }
  clearTimeout(check);
  // Resynchronize if /ws/readings stops while the light socket stays open.
  if (valid) check = setTimeout(() => sync(false), 6000);
}

function render(status) {
  current = status;
  el("verdict").dataset.state = status?.state || "";
  set("label", status ? labels[status.state] : "Light status unavailable");
  set("sensor", !status ? "LDR unknown" : status.sensor_available ? "LDR available" : "LDR unavailable");
  el("sensor").dataset.state = !status ? "" : status.sensor_available ? "ok" : "error";
  updateSample(status?.adc, status?.observed_at);
  if (!status) {
    set("mode", "Monitoring status unknown");
    set("reason", "Waiting for the light monitoring service.");
    set("detected", "");
    return;
  }
  const c = status.config;
  const schedule = c.hours === "24h" ? "24 hours" : c.hours + " Cairo";
  set("mode", (status.monitoring_active ? "Monitoring active" : "Monitoring inactive") + " · " + schedule);
  const reasons = {
    normal:"The light level is within the configured range.",
    dark_pending:"Checking for sustained darkness.",
    bright_pending:"Checking for sustained excessive brightness.",
    sensor_unavailable:"Waiting for a fresh LDR measurement. Timers have reset.",
    monitoring_inactive:"Outside the configured monitoring hours.",
  };
  set("reason", status.reason || reasons[status.state]);
  set("timing", "Detect after " + c.alert_duration_seconds + " s · Recover after " + c.recovery_duration_seconds + " s");
  const scale = document.querySelector(".light-scale");
  scale.style.setProperty("--dark-limit", (100*c.dark_threshold/1023) + "%");
  scale.style.setProperty("--bright-limit", (100*c.bright_threshold/1023) + "%");
  set("dark", "Dark ≤ " + c.dark_threshold + " ADC");
  set("bright", "Bright ≥ " + c.bright_threshold + " ADC");
  set("dark-clear", "Clear at ≥ " + c.dark_recovery + " ADC");
  set("bright-clear", "Clear at ≤ " + c.bright_recovery + " ADC");
  set("detected", status.detected_at ? "Detected " + when(status.detected_at) + " local" : "");
  set("recovered", "Last recovery " + (status.last_recovery_at ? when(status.last_recovery_at) + " local" : "—"));
}

window.addEventListener("room-reading", ({detail: row}) => {
  if (!current?.sensor_available || stopped) return;
  const ldr = row.sensors.ldr;
  const at = Date.parse(ldr.last_valid_at);
  const age = Date.parse(row.timestamp) - at;
  if (!ldr.available || ldr.status !== "ok" || !Number.isInteger(row.light) ||
      !(age >= 0 && age <= 2000) || at <= Date.parse(current.observed_at)) return;
  current.observed_at = ldr.last_valid_at;
  updateSample(row.light, ldr.last_valid_at);
});

function notice(message) {
  el("notice").hidden = !message;
  el("notice").querySelector("span").textContent = message;
}

async function sync(full = true) {
  if (stopped) return;
  request?.abort();
  const controller = request = new AbortController();
  const before = revision;
  const timeout = setTimeout(() => controller.abort(), 8000);
  async function get(path) {
    const res = await fetch("/api/light/" + path, {signal:controller.signal, cache:"no-store"});
    if (!res.ok) throw new Error("Light service unavailable");
    return res.json();
  }
  const [state, log] = await Promise.allSettled([get("status"), full ? get("history?limit=50") : null]);
  clearTimeout(timeout);
  if (stopped || controller !== request) return;
  if (before === revision) render(state.value);
  if (Array.isArray(log.value)) renderHistory(log.value);
  if (!state.value) notice("Unable to verify the current light status.");
  else if (full && !log.value) {
    notice("Unable to load light history.");
    set("empty", "History unavailable.");
  } else if (full) notice("");
}

function connect() {
  if (stopped) return;
  const url = new URL("/ws/light", location.href);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = socket = new WebSocket(url);
  const timeout = setTimeout(() => ws.close(), 10000);
  ws.onopen = () => {
    clearTimeout(timeout);
    if (ws !== socket || stopped) return;
    attempts = 0;
    set("feed", "Rules connected");
    el("feed").dataset.state = "ok";
    sync();
  };
  ws.onmessage = message => {
    if (ws !== socket || stopped) return;
    try {
      const data = JSON.parse(message.data);
      revision++;
      render(data);
      if (data.event) {
        const previousId = history[0]?.id ?? 0;
        renderHistory([data.event]);
        if (data.event.id > previousId) {
          window.dispatchEvent(new CustomEvent("room-light-event", {detail:data.event}));
        }
      }
    } catch {
      ws.close(4000, "Invalid light update");
    }
  };
  ws.onerror = () => ws.close();
  ws.onclose = () => {
    clearTimeout(timeout);
    if (ws !== socket || stopped) return;
    request?.abort();
    request = null;
    render(null);
    set("feed", "Reconnecting");
    el("feed").dataset.state = "stale";
    retry = setTimeout(connect, Math.min(30000, 1000 * 2 ** Math.min(attempts++,5)));
  };
}
el("notice").querySelector("button").onclick = () => sync();
window.addEventListener("pagehide", () => {
  stopped = true;
  clearTimeout(retry);
  clearTimeout(check);
  request?.abort();
  socket?.close();
});
window.addEventListener("pageshow", () => {
  if (stopped) { stopped = false; render(null); connect(); }
});
connect();
setTimeout(() => { if (!request && !current && !stopped) sync(); }, 1000);
