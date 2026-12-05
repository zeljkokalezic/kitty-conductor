// Kitty Conductor: tiny client. Partials refresh on SSE ticks; forms post via fetch.

async function refresh() {
  for (const el of document.querySelectorAll("[data-src]")) {
    // Don't yank a dropdown or details element out from under the user.
    if (el.contains(document.activeElement) && document.activeElement.tagName === "SELECT") continue;
    const open = [...el.querySelectorAll("details[open]")].map((d) => d.closest(".card")?.querySelector("b")?.textContent);
    try {
      const r = await fetch(el.dataset.src);
      if (!r.ok) continue;
      el.innerHTML = await r.text();
      for (const d of el.querySelectorAll("details")) {
        if (open.includes(d.closest(".card")?.querySelector("b")?.textContent)) d.open = true;
      }
    } catch (_) { /* server restarting */ }
  }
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
  f.querySelectorAll("button").forEach((b) => (b.disabled = true));
  try {
    const r = await fetch(f.action, { method: "POST", body: new FormData(f) });
    const j = await r.json().catch(() => ({ ok: false, error: r.statusText }));
    if (!j.ok) toast(j.error || "failed");
  } catch (err) {
    toast(String(err));
  }
  refresh();
});

if (document.querySelector("[data-src]")) {
  refresh();
  const es = new EventSource("/sse/ticks");
  es.onmessage = () => refresh();
}

// ---- run transcript ----------------------------------------------------------
const tr = document.getElementById("transcript");
if (tr) {
  const add = (item) => {
    if (item.kind === "multi") return item.items.forEach(add);
    const div = document.createElement("div");
    div.className = "ev " + item.kind;
    div.textContent = item.text;
    const stick = window.innerHeight + window.scrollY >= document.body.scrollHeight - 40;
    tr.appendChild(div);
    if (stick) window.scrollTo(0, document.body.scrollHeight);
  };
  const es = new EventSource(`/sse/runs/${tr.dataset.run}`);
  es.onmessage = (m) => add(JSON.parse(m.data));
  es.addEventListener("end", (m) => {
    const d = JSON.parse(m.data);
    const s = document.getElementById("run-status");
    if (s) { s.textContent = d.status; s.className = "status " + d.status; }
    es.close();
  });
}
