"use strict";
// Alex's feedback inbox: /admin/feedback (and /admin/feedback/<id> from an email's link,
// which marks that item). Every item learners sent, its status, the resolved segment,
// the model's proposals and what was auto-applied, with Approve (for proposals that become
// Kanban cards: Approve & start / Approve, hold, plus a note for the worker) / Edit /
// Reject / Undo.
// Server: aws_lambda._admin_api (admin only) and feedback.py. Uses app.js's helpers.

const Admin = (() => {
  const box = () => $("admin");
  let data = null, filter = "all", focus = null;
  const FILTERS = [["all", "All"], ["for_alex", "For you"], ["auto_applied", "Auto-applied"],
    ["new", "New"], ["closed", "Closed"], ["reactions", "👍👎 Reactions"]];

  async function start(id) {
    focus = id;
    show("admin");
    $("title").textContent = "Feedback";
    document.title = "Corvo: feedback";
    setBack("/", "Courses");
    box().replaceChildren(el("p", "working", "Loading…"));
    await load();
    if (focus) {
      const card = document.getElementById("fb-" + focus);
      if (card) card.scrollIntoView({ block: "start" });
    }
  }

  async function load() {
    try {
      data = await call("/admin/api/feedback");
    } catch (e) {
      if (e.status === 401) return signInView();
      box().replaceChildren(el("p", "working", e.status === 403
        ? "Only the admin can see feedback." : "Couldn't load feedback: " + e.message));
      return;
    }
    render();
  }

  function when(ts) {
    try { return new Date(ts * 1000).toLocaleString(); } catch (e) { return String(ts); }
  }
  function mm(s) {
    if (s == null) return "";
    s = Math.floor(s);
    return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
  }
  function show_(v) {
    if (typeof v === "boolean") return v ? "on" : "off";
    if (Array.isArray(v)) return v.join(", ") || "none";
    return v == null ? "—" : String(v);
  }

  function render() {
    const root = box();
    root.replaceChildren();
    const counts = {};
    for (const i of data.items) counts[i.status] = (counts[i.status] || 0) + 1;
    const bar = el("div", "filters");
    for (const [value, label] of FILTERS) {
      const n = value === "all" ? data.items.length
        : value === "reactions" ? ((data.reactions || {}).reactions || []).length
        : counts[value] || 0;
      const b = el("button", value === filter ? "on" : null, label + " (" + n + ")");
      b.type = "button";
      b.onclick = () => { filter = value; render(); };
      bar.append(b);
    }
    root.append(bar);
    if (data.reactions) root.append(weekCard());
    if (filter === "reactions") {
      root.append(reactionsCard());
      return;
    }
    const items = data.items.filter((i) => filter === "all" || i.status === filter);
    if (!items.length) root.append(el("p", "empty", "Nothing here."));
    for (const i of items) root.append(card(i));
    root.append(statsCard(), outboxCard());
  }

  function card(i) {
    const c = el("div", "fb" + (i.id === focus ? " focus" : ""));
    c.id = "fb-" + i.id;
    const head = el("div", "head");
    const where = (i.course || "general") + (i.lesson ? " / " + i.lesson : "") +
      (i.position_s != null ? " at " + mm(i.position_s) : "");
    head.append(el("span", "status", i.status.replace("_", " ")), el("span", null, when(i.created)),
      el("span", null, i.email || "private link"), el("span", null, where));
    if (i.chip) head.append(el("span", null, "#" + i.chip));
    c.append(head, el("div", "text", i.text));
    const s = i.segment;
    if (s) {
      c.append(el("div", "seg", "Segment " + s.index + " (" + s.chapter + ", " + s.kind + ", " +
        mm(s.start_s) + "): “" + s.text + "” — " + s.role + " = " + (s.voice || "?") +
        ", rate " + s.rate + (s.tempo !== 1 ? ", tempo " + s.tempo : "")));
    }
    if (i.summary) c.append(el("div", "sum", "Summary: " + i.summary));
    if (i.triage_error) c.append(el("div", "sum", "Triage failed: " + i.triage_error));
    (i.proposals || []).forEach((p) => c.append(proposal(i, p)));
    if (!(i.proposals || []).length && i.status !== "new") c.append(el("div", "sum", "No proposals."));
    const hist = el("details");
    hist.append(el("summary", "sum", "History"));
    const ul = el("ul");
    for (const h of i.history || []) {
      ul.append(el("li", "sum", when(h.at) + " · " + h.by + ": " + h.action +
        (h.proposal != null ? " [" + h.proposal + "]" : "") + (h.detail ? " — " + h.detail : "")));
    }
    hist.append(ul);
    c.append(hist);
    return c;
  }

  function proposal(i, p) {
    const d = el("div", "prop");
    const top = el("div");
    top.append(el("span", "k", "[" + p.n + "] " + p.kind + (p.voice_scope === "pool" ? " (pool)" : "") +
      " · " + p.status.replace("_", " ") + ": "), p.summary || "");
    d.append(top);
    if (p.details) d.append(el("div", "sum", p.details));
    if (p.rationale) d.append(el("div", "sum", "Why: " + p.rationale));
    const ul = el("ul");
    for (const a of p.applied || []) {
      ul.append(el("li", null, "applied: " + (a.label || a.key) + ": " + show_(a.before) + " → " +
        show_(a.after) + (p.undone ? " (undone)" : "")));
    }
    for (const ch of p.status === "for_alex" && !p.refused ? p.changes || [] : []) {
      ul.append(el("li", null, "proposed: " + ch.key + " = " + JSON.stringify(ch.value)));
    }
    for (const r of p.refused || []) {
      ul.append(el("li", null, "not applied: " + r.key + " = " + JSON.stringify(r.value) +
        " (" + r.reason + ")"));
    }
    if (p.reason && !p.refused) ul.append(el("li", "sum", p.reason));
    if (p.outbox) ul.append(el("li", "sum", "outbox: " + p.outbox + (p.mode ? " (" + p.mode + ")" : "")));
    if (p.note) ul.append(el("li", "sum", "your note: " + p.note));
    if (p.done) ul.append(el("li", null, "shipped " + when(p.done.at) + ": " + p.done.note));
    if (ul.children.length) d.append(ul);
    const btns = el("div", "btns");
    const button = (label, fn, cls) => {
      const b = el("button", cls || null, label);
      b.type = "button";
      b.onclick = fn;
      btns.append(b);
    };
    // Content, bug, feature and pool-voice proposals become Kanban cards: "Approve & start"
    // files a ready card (a worker picks it up), "Approve, hold" a blocked one. Settings
    // and course-voice proposals apply at once.
    const carded = !["settings", "voice"].includes(p.kind) || p.voice_scope === "pool";
    if (p.status === "for_alex" || p.status === "rejected") {
      if (carded) {
        const ctx = el("textarea", "note");
        ctx.rows = 2;
        ctx.placeholder = "Context for the worker (optional)";
        d.append(ctx);
        const approve = (mode) => act(i, "approve", { proposal: p.n, mode, note: ctx.value });
        button("Approve & start", () => approve("start"), "primary");
        button("Approve, hold", () => approve("hold"));
      } else {
        button("Approve", () => act(i, "approve", { proposal: p.n }));
      }
    }
    if (["for_alex", "rejected", "acknowledged"].includes(p.status)) button("Edit", () => edit(d, i, p));
    if (p.status === "for_alex" || p.status === "acknowledged") button("Reject", () => {
      const why = prompt("Reject: a note for the record (optional)") ;
      if (why !== null) act(i, "reject", { proposal: p.n, note: why });
    });
    if ((p.status === "auto_applied" || p.status === "approved") && (p.applied || []).length) {
      button("Undo", () => act(i, "undo", { proposal: p.n }));
    }
    if (btns.children.length) d.append(btns);
    return d;
  }

  function edit(d, i, p) {
    const ta = el("textarea");
    ta.value = JSON.stringify({ kind: p.kind, summary: p.summary, details: p.details || "",
      changes: p.changes || [], voice_scope: p.voice_scope || "course" }, null, 1);
    const save = el("button", null, "Save");
    save.type = "button";
    save.onclick = () => {
      let fields;
      try { fields = JSON.parse(ta.value); } catch (e) { note("Not JSON: " + e.message); return; }
      act(i, "edit", { proposal: p.n, fields });
    };
    const row = el("div", "btns");
    row.append(save);
    d.append(ta, row);
    ta.focus();
  }

  async function act(i, action, body) {
    note("");
    try {
      const r = await call("/admin/api/feedback/" + i.id + "/" + action,
        { method: "POST", body: JSON.stringify(body) });
      data.items = data.items.map((x) => (x.id === i.id ? r.item : x));
      focus = i.id;
      note(action + ": done");
      await load();
    } catch (e) {
      if (action === "undo" && e.status === 409 && /changed since/.test(e.message)) {
        if (confirm(e.message + "\n\nUndo anyway?")) return act(i, "undo", { ...body, force: true });
        return;
      }
      note(action + " failed: " + e.message);
    }
  }

  // 👍/👎 (reactions.py): a line a course for the last 7 days, and the latest taps. They
  // make no cards and no mail; a 👎 with text is also a feedback item above.
  function weekCard() {
    const c = el("div", "fb");
    c.append(el("div", "k", "Reactions, last 7 days"));
    const week = data.reactions.week || [];
    if (!week.length) { c.append(el("div", "sum", "None yet.")); return c; }
    for (const w of week) c.append(el("div", "sum", w.course + ": " + w.line));
    return c;
  }

  function reactionsCard() {
    const c = el("div", "fb");
    c.append(el("div", "k", "Latest reactions"));
    const rows = data.reactions.reactions || [];
    if (!rows.length) { c.append(el("div", "sum", "None yet.")); return c; }
    const t = el("table");
    for (const r of rows) {
      const tr = el("tr");
      const face = r.value === "up" ? "👍" : r.value === "down" ? "👎" : "(taken back)";
      const extra = (r.text ? "“" + r.text + "”" : "") +
        (r.position_s != null ? " at " + mm(r.position_s) : "") +
        (r.feedback ? " → feedback " + r.feedback : "");
      tr.append(el("td", null, when(r.at)), el("td", null, r.email),
        el("td", null, r.course + " / " + r.lesson), el("td", null, face + " " + r.label),
        el("td", null, extra));
      t.append(tr);
    }
    c.append(t);
    return c;
  }

  function statsCard() {
    const c = el("div", "fb");
    c.append(el("div", "k", "Auto-applied settings"));
    if (!data.stats.length) { c.append(el("div", "sum", "None yet.")); return c; }
    const t = el("table");
    for (const s of data.stats) {
      const tr = el("tr");
      const dirs = Object.entries(s.directions).map(([k, v]) => k + " " + v).join(", ");
      tr.append(el("td", null, s.label + " (" + s.key + ")"), el("td", null, s.applied + "×"),
        el("td", null, s.learners + " learner(s), " + s.courses + " course(s)"),
        el("td", null, dirs + (s.undone ? "; " + s.undone + " undone" : "")));
      t.append(tr);
    }
    c.append(t);
    return c;
  }

  function outboxCard() {
    const c = el("div", "fb");
    c.append(el("div", "k", "Outbox (for Kanban cards)"));
    const queued = data.outbox.filter((e) => e.status === "queued");
    if (!data.outbox.length) { c.append(el("div", "sum", "Empty.")); return c; }
    const t = el("table");
    for (const e of data.outbox) {
      const tr = el("tr");
      tr.append(el("td", null, e.status + (e.mode ? " · " + e.mode : "")), el("td", null, e.kind),
        el("td", null, e.title), el("td", null, e.card || ""),
        el("td", null, e.done ? "shipped: " + e.done.note : ""));
      t.append(tr);
    }
    c.append(el("div", "sum", queued.length + " waiting"), t);
    return c;
  }

  return { start };
})();
