// This module listens only to the dashboard's live event handoffs. It never
// opens a connection, queries history or derives a classification from sensors.
const tray = document.getElementById("notifications");
const template = document.getElementById("toast-template");
const toggle = document.getElementById("alert-sound");
const Audio = window.AudioContext || window.webkitAudioContext;
const local = new Intl.DateTimeFormat(undefined, {dateStyle:"medium", timeStyle:"medium"});
let audio = null;
let nextChime = 0;

function show(kind, icon, title, description, timestamp) {
  const toast = template.content.firstElementChild.cloneNode(true);
  toast.dataset.kind = kind;
  toast.querySelector("use").setAttribute("href", "#" + icon);
  toast.querySelector("h3").textContent = title;
  toast.querySelector("p").textContent = description;
  const time = toast.querySelector("time");
  time.dateTime = timestamp;
  time.textContent = local.format(Date.parse(timestamp)) + " local";
  const close = toast.querySelector("button");
  close.setAttribute("aria-label", "Dismiss " + title);
  let timer;
  function dismiss() {
    clearTimeout(timer);
    toast.remove();
  }
  close.onclick = dismiss;
  close.onfocus = () => clearTimeout(timer);
  close.onblur = () => { timer = setTimeout(dismiss, 8000); };
  tray.prepend(toast);
  if (tray.childElementCount > 4) tray.lastElementChild.remove();
  timer = setTimeout(dismiss, 8000);
}

// One monotonic identifier per stream, retained across reconnects and reloads
// in this tab. Fall back to memory when browser storage is restricted.
const last = new Map();
function firstDelivery(stream, id) {
  if (!Number.isSafeInteger(id)) return false;
  const key = "smartroom:notification:" + stream;
  if (!last.has(key)) {
    try { last.set(key, Number(sessionStorage.getItem(key)) || 0); } catch {}
  }
  if (id <= (last.get(key) ?? 0)) return false;
  last.set(key, id);
  try { sessionStorage.setItem(key, String(id)); } catch {}
  return true;
}

function button(enabled, title = "") {
  const label = !Audio ? "Sound unavailable" : enabled ? "Mute Alert Sound" : "Enable Alert Sound";
  toggle.disabled = !Audio;
  toggle.title = title || label;
  toggle.setAttribute("aria-label", label);
  toggle.setAttribute("aria-pressed", String(enabled));
  toggle.querySelector("span").textContent = label;
  toggle.querySelector("use").setAttribute("href", enabled ? "#sound-on" : "#sound-off");
}

function mute() {
  const previous = audio;
  audio = null;
  nextChime = 0;
  if (previous) {
    // All beeps use this context's clock. Closing it stops the current
    // sound and cancels every scheduled beep, even across a quick unmute.
    previous.onstatechange = null;
    previous.close().catch(() => {});
  }
  button(false);
}

function blocked() {
  mute();
  show("sound", "sound-off", "Alert sound is off",
    "Check this site’s audio permissions, then enable sound again.", new Date().toISOString());
}

button(false, !Audio ? "This browser does not support Web Audio. Visual alerts remain on." : "");
try {
  if (Audio && localStorage.getItem("room-alert-sound") === "on") {
    button(false, "Click to enable your saved sound preference for this page.");
    toggle.querySelector("span").textContent = "Re-enable Alert Sound";
  }
} catch {}

toggle.onclick = async event => {
  if (!event.isTrusted || !Audio) return;
  if (audio) {
    mute();
    try { localStorage.setItem("room-alert-sound", "off"); } catch {}
    return;
  }
  let context;
  let timeout;
  try {
    // Create and resume synchronously from a real click, never from a socket.
    context = audio = new Audio();
    toggle.querySelector("span").textContent = "Enabling sound…";
    timeout = setTimeout(() => { if (audio === context) blocked(); }, 4000);
    await context.resume();
    if (audio !== context) return;
    if (context.state !== "running") return blocked();
    context.onstatechange = () => {
      if (audio === context && context.state !== "running") mute();
    };
    button(true);
    try { localStorage.setItem("room-alert-sound", "on"); } catch {}
  } catch {
    if (!context || context === audio) blocked();
  } finally {
    clearTimeout(timeout);
  }
};

function chime() {
  if (audio?.state !== "running" || toggle.getAttribute("aria-pressed") !== "true") return;
  try {
    const duration = 0.6, pause = 0.3;
    // Give closely spaced incidents separate patterns without overlapping tones.
    const first = Math.max(audio.currentTime + 0.01, nextChime);
    for (let i = 0; i < 3; i++) {
      const start = first + i * (duration + pause);
      const end = start + duration;
      const note = audio.createOscillator();
      const volume = audio.createGain();
      note.type = "sine";
      note.frequency.value = 660;
      volume.gain.setValueAtTime(0, start);
      volume.gain.linearRampToValueAtTime(0.085, start + 0.03);
      volume.gain.setValueAtTime(0.085, end - 0.09);
      volume.gain.linearRampToValueAtTime(0, end);
      note.connect(volume);
      volume.connect(audio.destination);
      note.onended = () => { note.disconnect(); volume.disconnect(); };
      note.start(start);
      note.stop(end);
      nextChime = end + pause;
    }
  } catch {
    blocked();
  }
}

window.addEventListener("room-ai-result", ({detail: row}) => {
  if (row.status !== "completed" || row.classification !== "anomaly" ||
      !firstDelivery("ai", Date.parse(row.window_start))) return;
  show("ai", "pulse", "AI Anomaly Detected",
    "Isolation Forest detected unusual room conditions in the latest five-minute window.", row.created_at);
  chime();
});

window.addEventListener("room-light-event", ({detail: event}) => {
  if (!["too_dark", "too_bright"].includes(event.alert) ||
      !["activated", "recovered"].includes(event.event_type) ||
      !Number.isFinite(Date.parse(event.occurred_at)) || !firstDelivery("light", event.id)) return;
  const dark = event.alert === "too_dark";
  if (event.event_type === "recovered") {
    show("recovery", "check", "Lighting Alert Cleared",
      (dark ? "Darkness" : "Brightness") + " cleared. " + event.reason + ".", event.occurred_at);
    return;
  }
  show(dark ? "dark" : "bright", dark ? "moon" : "sun",
    dark ? "Unexpected Darkness" : "Excessive Brightness",
    event.reason + ". Measured " + event.adc + " ADC.", event.occurred_at);
  chime();
});

window.addEventListener("pagehide", () => {
  mute();
  tray.replaceChildren();
});
