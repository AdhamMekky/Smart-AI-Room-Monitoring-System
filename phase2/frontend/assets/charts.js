// SVG paths are built from actual observation times. Gaps break the trace.
const clock = new Intl.DateTimeFormat(undefined, {
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const gap = 15000;

export function draw(plot, spec, readings, pending) {
  const {key, unit, title} = spec;
  const binary = key === "motion";
  const points = readings.map(row => ({t: Date.parse(row.timestamp), v: row[key]}));
  const values = points.map(p => p.v).filter(Number.isFinite);
  const width = plot.clientWidth;
  const height = plot.clientHeight;
  plot.onpointermove = plot.onpointerdown = plot.onpointerleave = plot.onkeydown = plot.onblur = null;
  if (!values.length || !width) {
    const label = pending ? "Loading history…" : points.length ? "No valid readings in this range" : "No readings stored yet";
    plot.innerHTML = '<div class="blank"><span>' + label + '</span></div>';
    plot.removeAttribute("tabindex");
    plot.removeAttribute("aria-label");
    return;
  }
  const left = binary ? 48 : 37;
  const right = width - 9;
  const top = 12, bottom = height - 29;
  const first = points[0].t, last = points.at(-1).t;
  const x = t => first === last ? (left + right) / 2 : left + (right - left) * (t - first) / (last - first);
  let min = 0, max = 1, ticks = 1;
  if (!binary) {
    ticks = 4;
    const lo = Math.min(...values), hi = Math.max(...values);
    const step = Math.max(key === "temperature" ? 0.5 : 1, Math.ceil((hi - lo) / 3));
    min = Math.floor((hi + lo) / 2) - 2 * step;
    if (key !== "temperature") min = Math.max(0, min);
    max = min + step * ticks;
    if (key === "light") { min = 0; max = 1023; ticks = 3; }
    if (key === "humidity" && max > 100) { min = Math.max(0, 100 - step * ticks); max = 100; }
  }
  const y = v => bottom - (v - min) / (max - min) * (bottom - top);
  const id = "area-" + key;
  let svg = `<defs><linearGradient id="${id}" x1="0" y1="0" x2="0" y2="1">
    <stop stop-color="var(--accent)" stop-opacity=".22"/><stop offset="1" stop-color="var(--accent)" stop-opacity=".015"/>
    </linearGradient></defs>`;
  for (let i = 0; i <= ticks; i++) {
    const v = min + i * (max - min) / ticks;
    const label = binary ? (i ? "Motion" : "None") : +v.toFixed(1);
    svg += `<text x="${left - 9}" y="${y(v) + 4}" text-anchor="end">${label}</text>
      <path d="M${left} ${y(v)}H${right}" stroke="var(--line)" stroke-dasharray="4 4"/>`;
  }
  const divisions = Math.max(2, Math.min(5, Math.floor((right-left)/82)));
  if (first === last) {
    svg += `<text x="${x(first)}" y="${height-5}" text-anchor="middle">${clock.format(first)}</text>`;
  } else {
    for (let i=0; i<=divisions; i++) {
      const t = first + (last-first)*i/divisions;
      const anchor = !i ? "start" : i === divisions ? "end" : "middle";
      svg += `<text x="${x(t)}" y="${height-5}" text-anchor="${anchor}">${clock.format(t)}</text>`;
    }
  }
  let run = [];
  function finish() {
    if (!run.length) return;
    const start = run[0], end = run.at(-1);
    let path = `M${x(start.t)} ${y(start.v)}`;
    for (const p of run.slice(1)) {
      path += binary ? `H${x(p.t)}V${y(p.v)}` : `L${x(p.t)} ${y(p.v)}`;
    }
    svg += `<path d="${path} V${bottom} H${x(start.t)}Z" fill="url(#${id})"/>
      <path d="${path}" fill="none" stroke="var(--accent)" stroke-width="2.3" stroke-linejoin="round" stroke-linecap="round"/>
      <circle cx="${x(end.t)}" cy="${y(end.v)}" r="3.5" fill="var(--accent)"/>`;
    run = [];
  }
  for (const p of points) {
    if (p.v === null || (run.length && p.t - run.at(-1).t > gap)) finish();
    if (p.v !== null) run.push(p);
  }
  finish();
  plot.innerHTML = `<svg aria-hidden="true">${svg}<path class="cursor" stroke="currentColor" stroke-dasharray="3 3"/></svg><div class="tip" hidden></div>`;
  plot.tabIndex = 0;
  const hint = title + ". Use arrow keys to inspect individual readings.";
  plot.setAttribute("aria-label", hint);
  const tip = plot.querySelector(".tip"), cursor = plot.querySelector(".cursor");
  let index = points.length - 1;
  function show(i) {
    index = i;
    const {t, v} = points[i];
    const value = v === null ? "Unavailable" : binary ? (v ? "Motion Detected" : "No Motion") : v + " " + unit;
    tip.textContent = new Date(t).toLocaleString() + "\n" + value;
    plot.setAttribute("aria-label", title + " " + tip.textContent);
    tip.hidden = false;
    tip.style.left = Math.max(0, Math.min(width-tip.offsetWidth, x(t)-tip.offsetWidth/2)) + "px";
    cursor.setAttribute("d", `M${x(t)} ${top}V${bottom}`);
  }
  plot.onpointermove = plot.onpointerdown = event => {
    const pos = event.clientX - plot.getBoundingClientRect().left;
    const closest = points.reduce((j, p, i) => Math.abs(x(p.t)-pos) < Math.abs(x(points[j].t)-pos) ? i : j, 0);
    show(closest);
  };
  plot.onblur = plot.onpointerleave = () => {
    tip.hidden = true;
    cursor.removeAttribute("d");
    plot.setAttribute("aria-label", hint);
  };
  plot.onkeydown = event => {
    if (event.key === "Escape") plot.onblur();
    if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
      event.preventDefault();
      show(Math.min(points.length-1, Math.max(0, index + (event.key === "ArrowRight" ? 1 : -1))));
    }
  };
}
