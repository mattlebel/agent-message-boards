(function () {
  // Source form: show the config fields for the chosen kind.
  const kindSelect = document.getElementById("source-kind");
  if (kindSelect) {
    const kinds = JSON.parse(document.getElementById("kinds-json").textContent);
    const box = document.getElementById("source-fields");
    function draw() {
      const spec = kinds[kindSelect.value];
      box.innerHTML = "";
      Object.entries(spec.fields).forEach(([key, label]) => {
        const l = document.createElement("label");
        l.textContent = label;
        const input = document.createElement("input");
        input.name = "cfg_" + key;
        l.appendChild(input);
        box.appendChild(l);
      });
    }
    kindSelect.addEventListener("change", draw);
    draw();
  }
})();

// A trip task is being researched: reload every 15 seconds (for up to 5 minutes) until it's done.
(function () {
  if (!document.querySelector("[data-refresh]")) return;
  const key = "refreshes:" + location.pathname;
  let n = 0;
  try { n = parseInt(sessionStorage.getItem(key) || "0", 10); } catch (e) {}
  if (n >= 20) return;
  setTimeout(() => {
    try { sessionStorage.setItem(key, String(n + 1)); } catch (e) {}
    location.reload();
  }, 15000);
})();

// Phone: the sidebar opens from the menu button.
(function () {
  const btn = document.getElementById("nav-toggle");
  if (!btn) return;
  btn.addEventListener("click", function () {
    const open = document.body.classList.toggle("nav-open");
    btn.setAttribute("aria-expanded", open ? "true" : "false");
  });
})();

// Close the "More" menu when clicking anywhere else.
document.addEventListener("click", (ev) => {
  document.querySelectorAll("details.more-menu[open]").forEach((d) => {
    if (!d.contains(ev.target)) d.removeAttribute("open");
  });
});

// ⋯ menus: one open at a time; a click elsewhere or Escape closes them.
(function () {
  const close = (except) => document.querySelectorAll("details.dots[open]").forEach((d) => { if (d !== except) d.open = false; });
  document.addEventListener("click", (ev) => close(ev.target.closest("details.dots")));
  document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") close(null); });
})();

// Desk buttons work in place: the row leaves, a bar at the bottom offers Undo, and Not for me / Less like this /
// More like this open a small "why" box. Without this script the same forms post and the page reloads, as before.
(function () {
  const desk = document.querySelector("[data-desk]");
  const dlg = document.getElementById("why");
  const toast = document.getElementById("toast");
  if (!desk || !dlg || !toast || !window.fetch || typeof dlg.showModal !== "function") return;
  const $ = (id) => document.getElementById(id);
  let toastTimer = null;

  const post = async (url, data) => {
    const r = await fetch(url, { method: "POST", body: data, credentials: "same-origin", headers: { "X-Requested-With": "fetch" } });
    if (!r.ok || !(r.headers.get("content-type") || "").includes("json")) throw new Error(String(r.status));
    return r.json();
  };
  const setCounts = (counts) => Object.entries(counts || {}).forEach(([k, v]) => {
    const el = desk.querySelector(`[data-n="${k}"]`);
    if (el) el.textContent = String(v);
  });
  const emptyNote = () => {  // "Nothing here" once the last row has left
    const note = desk.querySelector("[data-empty]");
    if (note) note.hidden = [...desk.querySelectorAll("[data-item]")].some((el) => !el.hidden);
  };
  const leave = (item) => {
    if (!item) return;
    item.classList.add("leaving");
    setTimeout(() => { if (item.classList.contains("leaving")) { item.hidden = true; emptyNote(); } }, 180);
  };
  const restore = (item) => {
    if (!item) return;
    item.hidden = false;
    emptyNote();
    requestAnimationFrame(() => item.classList.remove("leaving"));
  };
  const hideToast = () => { toast.hidden = true; clearTimeout(toastTimer); };
  const showToast = (msg, undo) => {
    $("toast-msg").textContent = msg;
    $("toast-undo").hidden = !undo;
    $("toast-undo").onclick = undo || null;
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(hideToast, undo ? 8000 : 4000);
  };
  const bump = (key, by) => {  // trip page tab counts ("To book 2", "Ideas 6")
    const el = desk.querySelector(`[data-n="${key}"]`);
    if (el) el.textContent = String(Math.max(0, (parseInt(el.textContent, 10) || 0) + by));
  };
  // "Add to Fri Jan 15" on the trip page: the line appears on that day (or under "Not on a day yet")
  const addLine = (line) => {
    if (!line || !line.title) return null;
    const box = desk.querySelector(line.day ? `[data-day="${line.day}"] [data-lines]` : "[data-unplaced] [data-lines]");
    if (!box) return null;
    const row = document.createElement("div");
    row.className = "ln hl";
    const t = document.createElement("i");
    t.textContent = line.time || "";
    const s = document.createElement("span");
    s.textContent = line.title;
    row.append(t, s);
    box.appendChild(row);
    return row;
  };
  const undoer = (url, item, after) => async () => {
    hideToast();
    if (dlg.open) dlg.close();
    const fd = new FormData();
    fd.append("verb", "undo");
    try {
      const j = await post(url, fd);
      restore(item);
      if (after) after();
      setCounts(j.counts);
      showToast(j.message, null);
    } catch (e) {
      showToast("That didn't go through. Reload and try again.", null);
    }
  };
  const askWhy = (id, j, undo) => {
    const save = async (reason) => {
      dlg.close();
      if (!reason.trim()) return;
      const fd = new FormData();
      fd.append("reason", reason);
      try { showToast((await post(`/cards/${id}/reason`, fd)).message, undo); }
      catch (e) { showToast("Couldn't save that. Try again in a moment.", null); }
    };
    hideToast();
    $("why-title").textContent = j.title;
    $("why-msg").textContent = j.message;
    const chips = $("why-chips");
    chips.textContent = "";
    (j.reasons || []).forEach((r) => {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = r;
      b.onclick = () => save(r);
      chips.appendChild(b);
    });
    $("why-text").value = "";
    $("why-form").onsubmit = (ev) => { ev.preventDefault(); save($("why-text").value); };
    $("why-undo").onclick = undo;
    $("why-skip").onclick = () => dlg.close();
    dlg.showModal();
  };
  dlg.addEventListener("click", (ev) => { if (ev.target === dlg) dlg.close(); });  // a tap outside the box skips

  desk.addEventListener("submit", async (ev) => {
    const form = ev.target;
    const action = form.getAttribute("action") || "";
    const m = action.match(/^\/(cards|trip-items)\/(\d+)\/act$/);
    if (!m) return;
    ev.preventDefault();
    const id = m[1] === "cards" ? m[2] : null;  // the "why" box only applies to cards
    const item = form.closest("[data-item]");
    const menu = form.closest("details.dots");
    if (menu) menu.open = false;
    const buttons = form.querySelectorAll("button");
    buttons.forEach((b) => { b.disabled = true; });
    let j;
    try {
      j = await post(form.action, new FormData(form));
    } catch (e) {
      buttons.forEach((b) => { b.disabled = false; });
      form.submit();  // fall back to the ordinary post and reload
      return;
    }
    if (j.goto) { location.href = j.goto; return; }
    buttons.forEach((b) => { b.disabled = false; });
    leave(item);
    setCounts(j.counts);
    const idea = item && item.hasAttribute("data-idea");
    const verb = (form.querySelector("[name=verb]") || {}).value;
    const added = addLine(j.line);
    const booked = j.line && j.line.tobook;
    if (idea) bump("ideas", -1);
    if (booked) bump("book", 1);
    if (item && item.closest("[data-booklist]") && verb !== "undo") bump("book", -1);
    const after = () => {
      if (added) added.remove();
      if (idea) bump("ideas", 1);
      if (booked) bump("book", -1);
      if (item && item.closest("[data-booklist]")) bump("book", 1);
    };
    const undo = j.undo ? undoer(action, item, after) : null;
    if (j.ask && id) askWhy(id, j, undo);
    else showToast(j.message, undo);
  });
})();

// The plan check step: the counts and the Add button follow the ticks. (trip_plans.add_label says the same.)
(function () {
  const form = document.querySelector("form[data-plan]");
  if (!form) return;
  const newer = form.dataset.newer === "1";
  const n = (groups) => groups.split(",").reduce((sum, g) => sum + form.querySelectorAll(`input[data-g="${g}"]:checked`).length, 0);
  const plural = (k, word) => `${k} ${word}${k === 1 ? "" : "s"}`;
  function label() {
    const stops = n("stop"), lines = n("flight,train,stay,plan"), updates = n("changed,stopchg");
    if (newer) {
      const adds = stops + lines;
      if (adds && updates) return `Add ${adds}, update ${updates}`;
      return adds ? `Add ${adds}` : (updates ? `Update ${updates}` : "Add to the trip");
    }
    const said = [stops ? plural(stops, "stop") : "", lines ? plural(lines, "line") : ""].filter(Boolean).join(" and ");
    return said ? `Add ${said}` : "Add to the trip";
  }
  function update() {
    form.querySelectorAll("[data-count]").forEach((el) => { el.textContent = n(el.dataset.count); });
    const off = form.querySelectorAll('input[name="line"]:not(:checked)').length;
    form.querySelectorAll("[data-off]").forEach((el) => { el.textContent = off ? `${off} unticked` : ""; });
    form.querySelectorAll("[data-addlabel]").forEach((el) => { el.textContent = label(); });
  }
  form.addEventListener("change", update);
  update();
})();

// Daily questions: keys 1, 2, 3 answer and S skips (not while typing)
(function () {
  const deck = document.querySelector("[data-qdeck]");
  if (!deck) return;
  document.addEventListener("keydown", (e) => {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const t = e.target;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable)) return;
    const b = deck.querySelector(`[data-key="${e.key.toLowerCase()}"]`);
    if (b) { e.preventDefault(); b.click(); }
  });
})();
