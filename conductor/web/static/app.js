// Kitty Conductor: tiny client. Partials refresh on SSE ticks; forms post via fetch.

let refreshing = false, again = false;

async function refresh() {
  if (refreshing) { again = true; return; }  // coalesce ticks that arrive mid-refresh
  refreshing = true;
  try {
    for (const el of document.querySelectorAll("[data-src]")) {
      // Don't yank a field out from under the user: skip this partial while they pick in a dropdown or have
      // unsent text in a focused field. An empty focused field (e.g. just sent with Ctrl+Enter) doesn't block.
      const act = document.activeElement;
      const isText = (x) => x.matches("textarea") || x.matches("input") && !/^(button|submit|checkbox|radio|hidden)$/.test(x.type);
      const focused = el.contains(act) && act !== el ? act : null;
      if (focused && (focused.matches("select") || isText(focused) && focused.value.trim())) continue;
      // Keep text typed but not sent (focus moved elsewhere) across the swap.
      const fieldKey = (x) => `${x.form?.getAttribute("action") || ""}|${x.form?.querySelector("[name=context]")?.value || ""}|${x.name}`;
      const refocus = focused && isText(focused) ? fieldKey(focused) : null;
      const typed = new Map();
      el.querySelectorAll("textarea, input[type=text], input:not([type])").forEach((x) => { if (x.name && x.value) typed.set(fieldKey(x), x.value); });
      // remember which <details> the user opened or closed, keyed by data-key or the card's WP id
      const keyOf = (d) => d.dataset.key || d.closest(".card")?.querySelector("b")?.textContent || null;
      const open = new Set(), closed = new Set();
      el.querySelectorAll("details").forEach((d) => { const k = keyOf(d); if (k) (d.open ? open : closed).add(k); });
      try {
        const r = await fetch(el.dataset.src, { cache: "no-store" });
        if (!r.ok) continue;
        const html = await r.text();
        if (html === el._last) continue;  // unchanged: skip the DOM swap
        el._last = html;
        el.innerHTML = html;
        el.querySelectorAll("textarea, input[type=text], input:not([type])").forEach((x) => {
          const v = typed.get(fieldKey(x)); if (v && !x.value) x.value = v;
          if (refocus && fieldKey(x) === refocus) x.focus();
        });
        for (const d of el.querySelectorAll("details")) {
          const k = keyOf(d);
          if (open.has(k)) d.open = true; else if (closed.has(k)) d.open = false;
        }
        el.dispatchEvent(new CustomEvent("refreshed", { bubbles: true }));
      } catch (_) { /* server restarting */ }
    }
    lastRefresh = Date.now();
  } finally {
    refreshing = false;
    if (again) { again = false; refresh(); }
  }
}

// ---- live indicator + SSE with polling fallback ----------------------------------
let lastTick = 0, lastRefresh = 0, connected = false, nextTickAt = 0;
const live = document.getElementById("live");

// Counts down to the conductor's next scheduler tick, which pushes the next update.
function paintLive() {
  if (!live) return;
  live.className = "live " + (connected ? "on" : "off");
  if (!connected) { live.textContent = "reconnecting…"; return; }
  const left = nextTickAt ? Math.ceil(nextTickAt - Date.now() / 1000) : null;
  live.textContent = left === null ? "live" : left > 0 ? `live · next update in ${left}s` : "live · updating…";
}

function connect() {
  const es = new EventSource("/sse/ticks");
  es.onopen = () => { connected = true; paintLive(); refresh(); };
  es.onmessage = (m) => {
    lastTick = Date.now(); connected = true;
    try { const d = JSON.parse(m.data); if (d.next) nextTickAt = d.next; } catch (_) { /* older server */ }
    paintLive(); refresh();
  };
  es.onerror = () => { connected = false; paintLive(); };  // EventSource retries on its own
}

if (document.querySelector("[data-src]")) {
  connect();
  setInterval(() => {
    paintLive();
    // Fallback: if no tick for 20s (stream stuck, proxy, sleep/resume), poll anyway.
    if (Date.now() - lastTick > 20000 && Date.now() - lastRefresh > 10000) refresh();
  }, 1000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
}

function toast(msg, bad = true) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.className = bad ? "bad" : "";
  t.hidden = false;
  clearTimeout(t._h);
  t._h = setTimeout(() => (t.hidden = true), 8000);
}

document.addEventListener("submit", async (e) => {
  const f = e.target;
  if (!f.matches("form[data-api]")) return;
  e.preventDefault();
  if (f.dataset.confirm && !confirm(f.dataset.confirm)) return;
  const buttons = [...f.querySelectorAll("button")];
  buttons.forEach((b) => (b.disabled = true));  // no double submit while the request is in flight
  try {
    const r = await fetch(f.action, { method: "POST", body: new FormData(f) });
    const j = await r.json().catch(() => ({ ok: false, error: r.statusText }));
    if (!j.ok) toast(j.error || "failed");
    else if (j.url) { location.href = j.url; return; }
    else if (f.hasAttribute("data-reset")) f.reset();
  } catch (err) {
    toast(String(err));
  } finally {
    // Forms inside live partials are redrawn anyway; static ones (the chat composer) must come back.
    buttons.forEach((b) => (b.disabled = false));
  }
  refresh();
});

// ---- run transcript (run page and WP detail page) -----------------------------
let transcriptES = null;

function startTranscript(runId) {
  const tr = document.getElementById("transcript");
  if (!tr || !runId) return;
  if (transcriptES) transcriptES.close();
  tr.innerHTML = "";
  tr.dataset.run = runId;
  const scroller = tr.closest(".wp-pane") || null;  // detail page scrolls the pane, run page the window
  const add = (item) => {
    if (item.kind === "multi") return item.items.forEach(add);
    const div = document.createElement("div");
    div.className = "ev " + item.kind;
    if (item.html !== undefined) {  // agent prose, rendered server-side from Markdown (raw HTML escaped)
      div.classList.add("md");
      if (item.head) { const h = document.createElement("div"); h.className = "ev-head"; h.textContent = item.head; div.appendChild(h); }
      const body = document.createElement("div");
      body.innerHTML = item.html;
      div.appendChild(body);
    } else div.textContent = item.text;
    const stick = scroller
      ? scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 40
      : window.innerHeight + window.scrollY >= document.body.scrollHeight - 40;
    tr.appendChild(div);
    if (stick) scroller ? (scroller.scrollTop = scroller.scrollHeight) : window.scrollTo(0, document.body.scrollHeight);
  };
  const es = new EventSource(`/sse/runs/${runId}`);
  transcriptES = es;
  es.onmessage = (m) => add(JSON.parse(m.data));
  es.addEventListener("end", () => {
    document.getElementById("stop-run")?.remove();
    es.close();
    refresh();
  });
}

const tr0 = document.getElementById("transcript");
if (tr0?.dataset.run) startTranscript(tr0.dataset.run);

// WP detail page: follow the newest run as the conductor starts new ones (nudges, rework, review).
document.addEventListener("refreshed", (e) => {
  const tabs = e.target.querySelector?.(".run-tabs");
  const follow = document.getElementById("follow");
  if (!tabs || !follow?.checked) return;
  const newest = tabs.dataset.newest;
  const tr = document.getElementById("transcript");
  if (newest && tr && tr.dataset.run !== newest) {
    document.querySelector(".wp-left .empty")?.remove();
    const holder = document.getElementById("wp-runs");
    holder.dataset.src = holder.dataset.src.replace(/selected=[^&]*/, `selected=${newest}`);
    startTranscript(newest);
    refresh();
  }
});

document.getElementById("follow")?.addEventListener("change", (e) => {
  if (e.target.checked) history.replaceState(null, "", location.pathname);
});

// Clicking anywhere on a board card (outside its controls) opens the WP detail page.
document.addEventListener("click", (e) => {
  const card = e.target.closest?.(".card[data-href]");
  if (!card || e.target.closest("a, form, button, select, input, details, summary")) return;
  if (getSelection().toString()) return;  // let people select text on cards
  location.href = card.dataset.href;
});

// Countdowns (e.g. the next Claude usage check): count down every second between server refreshes.
function paintCountdowns() {
  const now = Date.now() / 1000;
  for (const el of document.querySelectorAll(".countdown[data-until]")) {
    const left = Math.round(Number(el.dataset.until) - now);
    el.textContent = !Number(el.dataset.until) || left <= 0 ? "checking…"
      : "next check in " + (left >= 60 ? `${Math.floor(left / 60)}m ${String(left % 60).padStart(2, "0")}s` : `${left}s`);
  }
}
paintCountdowns();
setInterval(paintCountdowns, 1000);
document.addEventListener("refreshed", paintCountdowns);

// Composer: Ctrl/Cmd+Enter sends.
document.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && e.target.matches?.(".composer textarea")) {
    e.preventDefault();
    e.target.form.requestSubmit();
  }
});
if (location.hash === "#chat") document.querySelector(".composer textarea")?.focus();
