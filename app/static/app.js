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

// The trip sheet: each cell is a <details> whose form is the editor. Here it floats over the sheet and saves in
// place: Enter saves and moves down, Tab from the last field saves and moves right (Shift+Tab from the first moves
// left), Esc or a click outside closes, arrow keys move between cells. Without this script the editor opens in the
// cell and posts the page.
(function () {
  if (!document.querySelector("[data-sheet]") || !window.fetch) return;
  const COLS = ["where", "travel", "stay", "cost", "plan", "notes"];
  const FIELDS = "input:not([type=hidden]):not([type=radio]), select, textarea, input[type=radio]:checked";
  let snap = "";      // the open form's values when it opened: nothing changed means nothing to save
  let busy = false;
  const sheet = () => document.querySelector("[data-sheet]");
  const mark = () => { const s = sheet(); if (s) s.classList.add("js"); };
  mark();
  const openCell = () => document.querySelector("[data-sheet] details.cell[open]");
  const values = (form) => new URLSearchParams(new FormData(form)).toString();
  const fields = (pop) => [...pop.querySelectorAll(FIELDS)].filter((el) => !el.disabled && el.offsetParent !== null);
  const toast = (msg) => {
    const t = document.getElementById("toast");
    if (!t) return;
    document.getElementById("toast-msg").textContent = msg;
    const u = document.getElementById("toast-undo");
    if (u) u.hidden = true;
    t.hidden = false;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { t.hidden = true; }, 3000);
  };
  const place = (d) => {  // float the editor under its cell, inside the window
    const pop = d.querySelector(".pop");
    if (!pop) return;
    const r = d.closest("td").getBoundingClientRect();
    const w = pop.offsetWidth, h = pop.offsetHeight;
    let left = pop.classList.contains("pop-r") ? r.right - w : r.left;
    left = Math.max(8, Math.min(left, window.innerWidth - w - 8));
    let top = r.top + Math.min(r.height, 44) + 2;
    if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - h - 2);
    pop.style.left = left + "px";
    pop.style.top = top + "px";
  };
  const cellAt = (iso, col) => document.getElementById(`c-${iso}-${col}`);
  const focusCell = (td) => {
    const s = td && td.querySelector("details.cell > summary");
    if (s) s.focus();
  };
  const neighbor = (td, move) => {  // the cell right, left or below
    if (!td) return null;
    const tr = td.closest("tr");
    const iso = tr.dataset.iso;
    let i = COLS.indexOf(td.dataset.col);
    let row = tr;
    if (move === "down" || move === "up") {
      row = move === "down" ? tr.nextElementSibling : tr.previousElementSibling;
      return row ? cellAt(row.dataset.iso, td.dataset.col) : null;
    }
    i += move === "right" ? 1 : -1;
    if (i >= COLS.length) { row = tr.nextElementSibling; i = 0; }
    if (i < 0) { row = tr.previousElementSibling; i = COLS.length - 1; }
    return row ? cellAt(row === tr ? iso : row.dataset.iso, COLS[i]) : null;
  };
  const close = (d, refocus) => {
    if (!d) return;
    const form = d.querySelector("form");
    if (form) { form.reset(); const e = form.querySelector(".perr"); if (e) e.textContent = ""; }
    d.open = false;
    if (refocus) d.querySelector("summary").focus();
  };

  // opening a cell closes any other, floats the editor and puts the cursor in its first field
  document.addEventListener("toggle", (ev) => {
    const d = ev.target;
    if (!(d instanceof HTMLDetailsElement) || !d.classList.contains("cell")) return;
    if (!d.open) {  // closed without saving: drop what was typed
      const f = d.querySelector("form");
      if (f) { f.reset(); const e = f.querySelector(".perr"); if (e) e.textContent = ""; }
      return;
    }
    document.querySelectorAll("[data-sheet] details.cell[open]").forEach((o) => { if (o !== d) close(o, false); });
    place(d);
    const form = d.querySelector("form");
    snap = form ? values(form) : "";
    const first = d.querySelector("[data-first]") || fields(d.querySelector(".pop"))[0];
    if (first) {
      first.focus();
      if (first.tagName === "TEXTAREA" || first.type === "text") {
        try { const n = first.value.length; first.setSelectionRange(n, n); } catch (e) {}
      }
    }
  }, true);
  window.addEventListener("resize", () => { const d = openCell(); if (d) place(d); });
  document.addEventListener("scroll", () => { const d = openCell(); if (d) place(d); }, true);

  document.addEventListener("click", (ev) => {
    const d = openCell();
    if (d && !d.contains(ev.target)) close(d, false);
    const cancel = ev.target.closest("[data-sheet] [data-cancel]");
    if (cancel) close(cancel.closest("details.cell"), true);
    const gap = ev.target.closest("[data-sheet] a[data-open]");
    if (gap) {  // "2 things to sort": open that cell
      ev.preventDefault();
      const td = document.getElementById(gap.getAttribute("href").slice(1));
      const cells = td ? td.querySelectorAll("details.cell") : [];
      const target = cells[cells.length - 1];
      if (target) {
        td.scrollIntoView({ block: "center", behavior: "smooth" });
        setTimeout(() => { target.open = true; }, 250);
      }
    }
  });

  const save = async (form, move, extra) => {
    const d = form.closest("details.cell");
    const td = form.closest("td");
    const err = form.querySelector(".perr");
    const fd = new FormData(form);
    if (extra) fd.append(extra.name, extra.value);
    if (!extra && move && values(form) === snap) {  // nothing changed: just move
      close(d, false);
      focusCell(neighbor(td, move) || td);
      return;
    }
    if (busy) return;
    busy = true;
    const target = move ? neighbor(td, move) : td;
    const targetId = target ? target.id : td.id;
    form.querySelectorAll("button").forEach((b) => { b.disabled = true; });
    try {
      const r = await fetch(form.action, { method: "POST", body: fd, credentials: "same-origin", headers: { "X-Requested-With": "fetch" } });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "That didn't save. Try again.");
      const wrap = document.createElement("div");
      wrap.innerHTML = j.html;
      const fresh = wrap.querySelector("[data-sheet]");
      if (!fresh) throw new Error("That didn't save. Reload the page and try again.");
      sheet().replaceWith(fresh);
      mark();
      focusCell(document.getElementById(targetId));
      toast(j.message || "Saved.");
      if (fd.has("s_city") || fd.has("s_name") || fd.has("s_clear") || fd.has("s_cost") || fd.has("s_url")) refreshStops();
    } catch (e) {
      form.querySelectorAll("button").forEach((b) => { b.disabled = false; });
      if (err) err.textContent = e.message;
    } finally {
      busy = false;
    }
  };
  // a city or hotel saved from the sheet: redraw the route and "Cities and stays" so they don't go stale
  const refreshStops = async () => {
    try {
      const r = await fetch(location.pathname, { credentials: "same-origin" });
      const doc = new DOMParser().parseFromString(await r.text(), "text/html");
      [".route", ".stops-wrap"].forEach((sel) => {
        const now = document.querySelector(sel), next = doc.querySelector(sel);
        if (now && next) now.replaceWith(next);
        else if (!now && next && sel === ".route") document.querySelector(".sub").after(next);
      });
    } catch (e) {}
  };

  let pending = null;  // the move a key asked for, read by the submit that follows
  document.addEventListener("submit", (ev) => {
    const form = ev.target;
    if (!form.closest("[data-sheet] details.cell")) return;
    ev.preventDefault();
    const by = ev.submitter;
    const extra = by && by.name ? { name: by.name, value: by.value } : null;
    const move = by ? null : (pending || "down");  // a button click saves in place; Enter and Tab move on
    pending = null;
    save(form, move, extra);
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
    const t = ev.target;
    const d = t.closest && t.closest("[data-sheet] details.cell");
    if (!d) return;
    if (t.tagName === "SUMMARY") {  // a closed cell: arrows move, Enter and Space open (the browser does that)
      const dir = { ArrowRight: "right", ArrowLeft: "left", ArrowDown: "down", ArrowUp: "up" }[ev.key];
      if (dir && !d.open) {
        const next = neighbor(t.closest("td"), dir);
        if (next) { ev.preventDefault(); focusCell(next); }
      }
      if (ev.key === "Escape" && d.open) { ev.preventDefault(); close(d, true); }
      return;
    }
    const form = t.form;
    if (!form) return;
    if (ev.key === "Escape") { ev.preventDefault(); close(d, true); return; }
    if (ev.key === "Enter" && t.tagName === "TEXTAREA" && !ev.shiftKey) {
      ev.preventDefault();
      pending = "down";
      form.requestSubmit();
      return;
    }
    if (ev.key === "Enter" && t.tagName === "INPUT" && !ev.shiftKey) {
      ev.preventDefault();  // Enter in any field saves (radios and checkboxes included) and moves down
      pending = "down";
      form.requestSubmit();
      return;
    }
    if (ev.key === "Tab") {
      const list = fields(d.querySelector(".pop"));
      const last = list[list.length - 1], first = list[0];
      if ((!ev.shiftKey && t === last) || (ev.shiftKey && t === first)) {
        ev.preventDefault();
        pending = ev.shiftKey ? "left" : "right";
        if (values(form) === snap) { save(form, pending); pending = null; }
        else form.requestSubmit();
      }
    }
  });
})();

// Copy buttons ([data-copy]): the forwarding address on a trip page.
document.addEventListener("click", (e) => {
  const btn = e.target.closest("[data-copy]");
  if (!btn) return;
  const label = btn.dataset.label || (btn.dataset.label = btn.textContent);
  const done = (word) => { btn.textContent = word; clearTimeout(btn._t); btn._t = setTimeout(() => { btn.textContent = label; }, 1500); };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(btn.dataset.copy).then(() => done("Copied"), () => done("Select it"));
  } else {
    done("Select it");
  }
});
