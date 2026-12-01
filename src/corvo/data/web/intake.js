"use strict";
// Setting up a course in the app (/new): pick a language, a short chat (a few questions,
// then a few quick ones in the language to find the level), then the plan as a form to
// adjust; Start makes the course. The server side is aws_lambda._intake_api and
// intake/web.py. Each answer is one request; while the server is still working on one
// (a slow model, or a dropped connection), the page polls GET /intake/<id>.
//
// Uses app.js's helpers ($, el, call, note, show, signInView, store, bearerKey).

const Intake = (() => {
  let state = null;        // the server's view of the intake
  let languages = [];
  let pollTimer = null;
  let clip = null;         // {n, url (blob:)} of the probe on screen
  let player = null;
  let proposing = false;
  let draft = "";          // the answer being sent
  let langInfo = null;     // GET /langs: the request form's catalog, my requests, limits
  let langTimer = null;    // polling a language being built

  const box = () => $("intake");
  const PHASE_CHAT = "Getting to know you";
  const PHASE_LEVEL = "A few quick questions to find your level";

  function header() {
    $("title").textContent = "Set up a course";
    document.title = "Corvo: set up a course";
  }

  async function start() {
    header();
    show("intake");
    clearTimeout(langTimer);
    box().replaceChildren(el("p", "empty", "Loading…"));
    try {
      const r = await call("/intake");
      languages = r.languages || [];
      if (r.intake) return render(r.intake);
      if (!r.can_start) {
        box().replaceChildren(el("p", "empty",
          "This account can't set up another course here. Ask Alex if you'd like one."));
        return;
      }
      try { langInfo = await call("/langs"); } catch (e) { langInfo = null; }
      renderStart();
    } catch (e) {
      if (e.status === 401) return signInView();
      box().replaceChildren();
      note(e.status === 0 ? "You're offline. Try again when you're back online."
        : "Couldn't load: " + e.message);
    }
  }

  // -- 1. the language ---------------------------------------------------------------

  function renderStart(pick) {
    const form = el("form", "intake-start");
    const building = langInfo && (langInfo.requests || []).find((q) => q.status === "building");
    if (building) form.append(requestCard(building));
    form.append(el("p", "lead",
      "A short chat, about ten minutes: a few questions about you, then a few quick ones " +
      "in the language to find your level. Then you'll see a plan you can adjust before " +
      "anything starts."));
    form.append(el("label", null, "Which language?"));
    const langs = el("div", "choices");
    languages.forEach((l, i) => {
      const id = "lang-" + l.lang;
      const lab = el("label", "choice");
      const r = el("input");
      r.type = "radio"; r.name = "lang"; r.value = l.lang; r.id = id;
      r.checked = pick ? l.lang === pick : i === 0;
      lab.append(r, " " + l.name);
      langs.append(lab);
    });
    form.append(langs);
    if (langInfo && !building) {
      const ask = el("button", "link", "Don't see yours? Request it");
      ask.type = "button";
      ask.onclick = renderRequest;
      form.append(ask);
    }
    const nameLabel = el("label", null, "What should Corvo call you? (optional)");
    nameLabel.htmlFor = "intake-name";
    const name = el("input");
    name.id = "intake-name"; name.maxLength = 40; name.autocomplete = "given-name";
    form.append(nameLabel, name);
    const go = el("button", null, "Start");
    go.type = "submit";
    form.append(go);
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      const lang = form.querySelector("input[name=lang]:checked").value;
      go.disabled = true;
      note("Starting…");
      try {
        const v = await post("/intake", { lang, name: name.value.trim() || undefined });
        note("");
        render(v);
      } catch (e) {
        go.disabled = false;
        if (e.body && e.body.intake) { note(""); return load(e.body.intake); }
        if (e.status === 502) { note(e.message); return start(); }  // made, but no hello yet
        note(e.message);
      }
    };
    box().replaceChildren(form);
  }

  // -- "Don't see yours? Request it" (langreq.py) -----------------------------------------

  function requestCard(q) {
    const card = el("div", "card langreq");
    card.append(el("h2", null, q.language));
    card.append(el("p", null, q.message));
    if (q.status === "building") {
      const bar = el("div", "bar");
      const fill = el("div", "fill");
      fill.style.width = Math.round(100 * ((q.step || 1) - 0.5) / (q.steps || 7)) + "%";
      bar.append(fill);
      card.append(bar);
      card.append(el("p", "hint", (q.stage_text || "Starting") + "…"));
      clearTimeout(langTimer);
      langTimer = setTimeout(() => pollRequest(q.id), 5000);
    }
    return card;
  }

  async function pollRequest(id) {
    if ($("intake").hidden) return;
    try {
      const q = await call("/langs/request/" + id);
      if (q.status === "building") {
        const old = box().querySelector(".langreq");
        if (old) old.replaceWith(requestCard(q)); else langTimer = setTimeout(() => pollRequest(id), 5000);
        return;
      }
      await start();  // the picker now has it (beta), or the request went to Alex
      if (q.status === "beta" && q.lang) {
        const r = box().querySelector(`input[name=lang][value="${q.lang}"]`);
        if (r) r.checked = true;
      }
      note(q.message);
    } catch (e) {
      langTimer = setTimeout(() => pollRequest(id), 10000);
    }
  }

  function renderRequest() {
    const form = el("form", "intake-start");
    form.append(el("p", "lead",
      "Tell Corvo which language you'd like. Many languages written in the Latin " +
      "alphabet can be built for you now (" + ((langInfo && langInfo.expected) ||
      "about 10 minutes") + "); others need Alex to add something first, and he'll be told."));
    const nameLabel = el("label", null, "Language");
    nameLabel.htmlFor = "req-name";
    const name = el("input");
    name.id = "req-name"; name.maxLength = 60; name.required = true;
    name.setAttribute("list", "req-langs"); name.autocomplete = "off";
    const list = el("datalist");
    list.id = "req-langs";
    const catalog = (langInfo && langInfo.catalog) || [];
    for (const c of catalog) { const o = el("option"); o.value = c.name; list.append(o); }
    const dialectLabel = el("label", null, "Which kind? (dialect or region)");
    dialectLabel.htmlFor = "req-dialect";
    const dialect = el("select");
    dialect.id = "req-dialect";
    const other = el("input");
    other.placeholder = "e.g. Québécois, Brazilian"; other.maxLength = 60; other.hidden = true;
    function fillDialects() {
      const c = catalog.find((x) => x.name.toLowerCase() === name.value.trim().toLowerCase());
      dialect.replaceChildren();
      for (const d of (c ? c.dialects : [])) {
        const o = el("option", null, d); o.value = d; dialect.append(o);
      }
      const o = el("option", null, c ? "Another one…" : "Say which (optional)");
      o.value = ""; dialect.append(o);
      other.hidden = dialect.value !== "";
    }
    name.oninput = fillDialects;
    dialect.onchange = () => { other.hidden = dialect.value !== ""; };
    fillDialects();
    form.append(nameLabel, name, list, dialectLabel, dialect, other);
    const limits = langInfo && langInfo.limits;
    if (limits) {
      form.append(el("p", "hint", "Requests this month: " + limits.this_month + " of " +
        limits.per_month + ". Building one uses about $4 of this account's monthly allowance."));
    }
    const go = el("button", null, "Request it");
    go.type = "submit";
    const back = el("button", "link", "Back");
    back.type = "button";
    back.onclick = () => renderStart();
    form.append(go, back);
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      go.disabled = true;
      note("Sending…");
      try {
        const q = await post("/langs/request",
          { name: name.value.trim(), dialect: dialect.value || other.value.trim() });
        note("");
        langInfo = await call("/langs");
        if (q.status === "building") return renderStart();
        box().replaceChildren(requestCard(q));
        const ok = el("button", null, "Back to the languages");
        ok.type = "button"; ok.onclick = () => start();
        box().append(ok);
      } catch (e) {
        go.disabled = false;
        if (e.status === 409 && e.body && e.body.lang) {
          note(e.message);
          return renderStart(e.body.lang);
        }
        note(e.message);
      }
    };
    box().replaceChildren(form);
    name.focus();
  }

  // -- talking to the server ----------------------------------------------------------

  async function post(path, body) {
    return call(path, { method: "POST", body: JSON.stringify(body || {}) });
  }

  async function load(id) {
    try {
      render(await call("/intake/" + id));
    } catch (e) {
      note(e.status === 0 ? "You're offline; it'll carry on when you're back." : e.message);
      schedulePoll(5000);
    }
  }

  function schedulePoll(ms) {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(() => state && load(state.id), ms);
  }

  // A step (answer, propose, ...) that may outlast the connection: on a timeout or a
  // dropped connection, keep polling the intake until the server has finished it.
  async function step(path, body, waiting) {
    setBusy(true, waiting);
    try {
      const v = await post(path, body);
      note("");
      draft = "";
      render(v);
    } catch (e) {
      if (e.status === 0 || e.status === 504 || e.status === 503 || (e.body && e.body.busy)) {
        note("Still working on it…");
        schedulePoll(3000);
        return;
      }
      setBusy(false);
      note(e.status === 502 ? "Something went wrong on our side. Please try that again."
        : e.message);
      if (e.status === 502 && state && !state.messages.length) renderRetry();
      if (e.status === 502 && state && state.messages.length) load(state.id);  // drop the echo
    }
  }

  function render(v) {
    clearTimeout(pollTimer);
    state = v;
    if (draft && v.messages.some((m) => m.role === "learner" && m.text === draft)) draft = "";
    header();
    show("intake");
    if (v.status === "accepted" && v.course) {
      location.href = "/c/" + encodeURIComponent(v.course) + "?welcome=1";
      return;
    }
    if (v.status === "abandoned") return start();
    if (v.status === "proposed") return renderProposal();
    renderChat();
    if (v.busy) { setBusy(true); schedulePoll(3000); return; }
    if (v.status === "proposing" && !proposing) makeProposal();
  }

  // -- 2. the chat ----------------------------------------------------------------------

  function progress() {
    const p = state.progress;
    const wrap = el("div", "progress");
    const level = p.probes > 0;
    wrap.append(el("div", "phase", level
      ? PHASE_LEVEL + " · " + p.probes + " of up to " + p.max_probes
      : PHASE_CHAT));
    const bar = el("div", "bar");
    const fill = el("div", "fill");
    const frac = Math.max(p.turns / p.max_turns, p.probes / p.max_probes);
    fill.style.width = Math.min(100, Math.round(10 + 85 * frac)) + "%";
    bar.append(fill);
    wrap.append(bar);
    return wrap;
  }

  function renderChat() {
    const frag = document.createDocumentFragment();
    frag.append(progress());
    const log = el("div", "chat");
    for (const m of state.messages) log.append(el("div", "msg " + m.role, m.text));
    log.id = "chat";
    frag.append(log);
    if (state.status === "proposing") {
      frag.append(el("p", "working",
        "Putting your plan together… this takes about half a minute."));
      box().replaceChildren(frag);
      return;
    }
    if (state.probe) frag.append(probeCard(state.probe));
    if (!state.messages.length && !state.busy) {
      box().replaceChildren(frag);
      renderRetry();
      return;
    }
    frag.append(answerForm());
    const links = el("div", "intake-links");
    if (state.progress.turns >= 3 &&
        state.progress.listens >= (state.progress.min_listen || 0)) {
      const fin = el("button", "link", "Finish now and see my plan");
      fin.type = "button";
      fin.onclick = () => {
        if (confirm("Stop the questions and make your plan from what Corvo knows so far?"))
          makeProposal(true);
      };
      links.append(fin);
    }
    const over = el("button", "link", "Start over");
    over.type = "button";
    over.onclick = abandon;
    links.append(over);
    frag.append(links);
    box().replaceChildren(frag);
    log.scrollTop = log.scrollHeight;
    const last = log.lastElementChild;
    if (last) last.scrollIntoView({ block: "nearest" });
  }

  function probeCard(p) {
    const card = el("div", "probe");
    const lang = state.language;
    if (p.kind === "say_it") {
      card.append(el("div", "ask", "Say this in " + lang + ":"),
                  el("div", "english", "“" + p.english + "”"),
                  el("div", "hint", "Type it, or tap 🎤 on the keyboard and say it."));
      return card;
    }
    const ask = !p.audio
      ? (p.kind === "listen" ? "Read this (the sound didn't load). What does it mean? (Answer in English.)"
        : "Read this (the sound didn't load), and answer in " + lang + ".")
      : p.kind === "listen" ? "Press ▶︎ Play. What does it mean? (Answer in English.)"
      : "Press ▶︎ Play, and answer in " + lang + ".";
    card.append(el("div", "ask", ask));
    if (p.audio) {
      const play = el("button", "play", "▶︎ Play");
      play.type = "button";
      play.onclick = () => playClip(p, play);
      card.append(play);
      loadClip(p).catch(() => {});  // fetch now, so the tap plays at once
    }
    if (p.text) {
      card.append(el("div", "target", p.text));
    } else {
      const showText = el("button", "link", "Can't listen right now? Show the words");
      showText.type = "button";
      showText.onclick = async () => {
        showText.disabled = true;
        try { render(await post("/intake/" + state.id + "/reveal")); }
        catch (e) { showText.disabled = false; note(e.message); }
      };
      card.append(showText);
    }
    return card;
  }

  async function loadClip(p) {
    if (clip && clip.n === p.n && clip.id === state.id) return clip.url;
    const headers = {};
    const bearer = store.get(bearerKey);
    if (bearer) headers.authorization = "Bearer " + bearer;
    const res = await fetch(p.audio, { headers, credentials: "same-origin" });
    if (!res.ok) throw new Error("HTTP " + res.status);
    const url = URL.createObjectURL(await res.blob());
    if (clip) URL.revokeObjectURL(clip.url);
    clip = { id: state.id, n: p.n, url };
    return url;
  }

  async function playClip(p, button) {
    try {
      if (!player) { player = new Audio(); player.setAttribute("playsinline", ""); }
      // iOS plays only inside the tap itself: with the clip already fetched (probeCard
      // fetches it on show), start it without awaiting anything first.
      const ready = clip && clip.id === state.id && clip.n === p.n ? clip.url : null;
      const url = ready || await loadClip(p);
      if (player.src !== url) player.src = url;
      player.currentTime = 0;
      button.textContent = "▶︎ Playing…";
      player.onended = () => { button.textContent = "▶︎ Play again"; };
      await player.play();
    } catch (e) {
      button.textContent = "▶︎ Play";
      note("Couldn't play it (" + e.message + "). Tap “Show the words” instead.");
    }
  }

  function answerForm() {
    const form = el("form", "answer");
    const p = state.probe;
    const box_ = el("textarea");
    box_.id = "answer";
    box_.rows = 2;
    box_.maxLength = 1000;
    box_.placeholder = p ? "Your answer" : "Type, or tap 🎤 to talk";
    box_.setAttribute("autocapitalize", "sentences");
    box_.lang = p && p.kind !== "listen" ? state.lang : "en";
    box_.value = draft;
    const send = el("button", null, "Send");
    send.type = "submit";
    const row = el("div", "row");
    row.append(box_, send);
    form.append(row);
    if (p) {
      const dunno = el("button", "link", "I don't know");
      dunno.type = "button";
      dunno.onclick = () => answer("I don't know");
      form.append(dunno);
    }
    form.onsubmit = (ev) => {
      ev.preventDefault();
      const text = box_.value.trim();
      if (text) answer(text);
    };
    box_.onkeydown = (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey && window.matchMedia("(hover: hover)").matches) {
        ev.preventDefault();
        form.requestSubmit();
      }
    };
    return form;
  }

  function answer(text) {
    draft = text;  // put back in the box if the answer doesn't go through
    const log = $("chat");
    if (log) log.append(el("div", "msg learner", text));  // shown at once
    step("/intake/" + state.id + "/turn", { text });
  }

  function setBusy(busy, waiting) {
    const form = box().querySelector("form.answer");
    if (form) for (const x of form.querySelectorAll("textarea, button")) x.disabled = busy;
    const log = $("chat");
    const old = box().querySelector(".msg.typing");
    if (old) old.remove();
    if (busy && log) {
      log.append(el("div", "msg agent typing", waiting || "…"));
      log.lastElementChild.scrollIntoView({ block: "nearest" });
    }
  }

  function renderRetry() {
    const b = el("button", "retry", "Try again");
    b.type = "button";
    b.onclick = () => step("/intake/" + state.id + "/retry");
    box().append(b);
  }

  async function makeProposal(early) {
    proposing = true;
    if (early) {
      const log = $("chat");
      if (log) log.append(el("div", "msg agent typing",
        "Putting your plan together… this takes about half a minute."));
    }
    await step("/intake/" + state.id + "/propose", {},
      "Putting your plan together… this takes about half a minute.");
    proposing = false;
  }

  async function abandon() {
    if (!confirm("Start over? This conversation will be dropped.")) return;
    try {
      await post("/intake/" + state.id + "/abandon");
      state = null;
      clip = null;
      start();
    } catch (e) { note(e.message); }
  }

  // -- 3. the plan ----------------------------------------------------------------------

  const PAUSES = [[1.0, "Normal"], [1.3, "A little more"], [1.6, "More"], [2.0, "Lots"]];
  const CARDS = [[5, "5"], [10, "10"], [15, "15"], [20, "20"], [30, "30"], [0, "No limit"]];

  function startIndex(known, steps) {
    // Where lessons start: the first point not known (the planner teaches points in
    // order, skipping known ones, so this is what the next lesson brings).
    const have = new Set(known);
    const i = steps.findIndex((s) => !have.has(s.id));
    return i < 0 ? steps.length - 1 : i;
  }

  function renderProposal() {
    const prop = JSON.parse(JSON.stringify(state.proposal));
    const steps = state.syllabus;
    const form = el("form", "plan");

    // Why
    const why = el("div", "card why");
    why.append(el("h2", null, "Your plan"), el("p", null, prop.summary),
               el("p", "rationale", prop.rationale));
    form.append(why);

    const plan = planCards(form, prop, {
      steps,
      pickKnown: state.suggested.known_grammar,
      pickLabel: "Corvo's pick",
      backLabel: "Back to Corvo's pick",
    });

    const go = el("button", "start", "Start my course");
    go.type = "submit";
    form.append(go, el("p", "hint center", "Your first lesson takes a few minutes to make."));
    const over = el("button", "link", "Start over");
    over.type = "button";
    over.onclick = abandon;
    form.append(over);

    form.onsubmit = async (ev) => {
      ev.preventDefault();
      // The start step decides the known grammar (at Corvo's pick: Corvo's own list).
      prop.known_grammar = plan.known();
      go.disabled = true;
      go.textContent = "Setting up your course…";
      note("");
      try {
        const r = await post("/intake/" + state.id + "/accept", { proposal: prop });
        location.href = "/c/" + encodeURIComponent(r.course) + "?welcome=1";
      } catch (e) {
        go.disabled = false;
        go.textContent = "Start my course";
        if (e.status === 0 || e.status === 504) {
          note("Checking whether it went through…");
          return load(state.id);
        }
        note(e.message);
      }
    };
    box().replaceChildren(form);
    window.scrollTo(0, 0);
  }

  // The plan's controls, shared by the intake's plan and a course's settings page:
  // where to start (a slider over the syllabus), topics, English help, pace and
  // flashcards. They edit `prop` ({queue, lesson, schedule, review}) in place.
  // opts: steps (the syllabus), pickKnown (known grammar at the marked step: Corvo's
  // pick, or where the course is now), pickLabel, backLabel, keep (points that stay
  // known wherever the start goes: taught in lessons already made).
  function planCards(form, prop, opts) {
    const steps = opts.steps;
    const suggested = startIndex(opts.pickKnown, steps);
    const keep = new Set(opts.keep || []);
    let level = opts.start != null ? opts.start : startIndex(prop.known_grammar || opts.pickKnown, steps);

    // Level
    const lv = el("div", "card");
    lv.append(el("h2", null, "Where to start"));
    const range = el("input");
    range.type = "range"; range.min = "0"; range.max = String(steps.length - 1);
    range.value = String(Math.min(level, steps.length - 1));
    range.setAttribute("list", "level-ticks");
    range.setAttribute("aria-label", "Starting step");
    const ticks = el("datalist");
    ticks.id = "level-ticks";
    const tick = el("option"); tick.value = String(Math.min(suggested, steps.length - 1));
    ticks.append(tick);
    const ends = el("div", "ends");
    ends.append(el("span", null, "Beginner"), el("span", null, steps[steps.length - 1].level));
    const here = el("div", "here");
    const near = el("ol", "steps");
    const back = el("button", "link", opts.backLabel);
    back.type = "button";
    back.onclick = () => { range.value = String(Math.min(suggested, steps.length - 1)); update(); };
    lv.append(range, ticks, ends, here, back, near);
    // What counts as known for a start step: everything before it, plus the later
    // points known at the marked step (skipped, not taught) unless the start moved back
    // below it (then everything from there on is taught), plus `keep` always.
    const agentKnown = opts.pickKnown;
    const extrasAfter = (k) => agentKnown.filter((id) => steps.findIndex((s) => s.id === id) > k);
    function knownFor(k) {
      const before = steps.slice(0, k).map((s) => s.id);
      const later = k >= suggested ? extrasAfter(k) : [];
      return [...new Set([...before, ...later, ...keep])];
    }
    function update() {
      level = Number(range.value);
      const s = steps[level];
      const known = new Set(knownFor(level));
      here.replaceChildren(
        el("div", "pick", "Step " + (level + 1) + " of " + steps.length + " · " + s.level +
          (level === suggested ? "  ★ " + opts.pickLabel : "")),
        el("div", "title", s.title),
        el("div", "desc", s.description),
        s.example ? el("div", "example", "e.g. " + s.example) : "",
      );
      back.hidden = level === suggested;
      near.replaceChildren();
      for (let i = Math.max(0, level - 2); i <= Math.min(steps.length - 1, level + 3); i++) {
        const k = known.has(steps[i].id);
        const li = el("li", k ? "known" : i === level ? "start" : "later");
        li.append(el("span", "mark", k ? "✓" : i === level ? "▶︎" : "·"),
                  el("span", null, (i + 1) + ". " + steps[i].title));
        if (i === suggested) li.append(el("span", "badge", opts.pickLabel));
        li.onclick = () => { range.value = String(i); update(); };
        near.append(li);
      }
      const skipped = [...known].filter((id) => steps.findIndex((x) => x.id === id) > level);
      if (skipped.length) {
        const names = skipped.slice(0, 3).map((id) => steps.find((x) => x.id === id).title);
        near.append(el("li", "note", "Lessons will skip " + skipped.length + " later point" +
          (skipped.length > 1 ? "s" : "") + (opts.keep ? " you know already or have had in a lesson (" :
          " Corvo thinks you know already (") +
          names.join(", ") + (skipped.length > 3 ? ", …" : "") + ")."));
      }
    }
    range.oninput = update;
    update();
    form.append(lv);

    // Topics
    const tp = el("div", "card");
    tp.append(el("h2", null, "Topics"), el("p", "hint", opts.topicsHint ||
      "What the first lessons are about, first first."));
    const chips = el("div", "chips");
    const addRow = el("div", "row");
    const add = el("input");
    add.placeholder = "Add a topic, e.g. Ordering at a café";
    add.maxLength = 80;
    const addB = el("button", "small", "Add");
    addB.type = "button";
    function drawChips() {
      chips.replaceChildren();
      prop.queue.forEach((q, i) => {
        const c = el("span", "chip", q.situation);
        const x = el("button", "x", "×");
        x.type = "button"; x.setAttribute("aria-label", "Remove " + q.situation);
        x.onclick = () => { prop.queue.splice(i, 1); drawChips(); };
        c.append(x);
        chips.append(c);
      });
      if (!prop.queue.length) chips.append(el("span", "hint", "No topics: Corvo will pick."));
    }
    function addTopic() {
      const t = add.value.trim();
      if (t.length < 3 || prop.queue.length >= 8) return;
      prop.queue.push({ situation: t, lessons: 1 });
      add.value = "";
      drawChips();
    }
    addB.onclick = addTopic;
    add.onkeydown = (ev) => { if (ev.key === "Enter") { ev.preventDefault(); addTopic(); } };
    addRow.append(add, addB);
    drawChips();
    tp.append(chips, addRow);
    form.append(tp);

    // English help
    const eh = el("div", "card");
    eh.append(el("h2", null, "English help in the audio"));
    const toggle = (key, label) => {
      const lab = el("label", "toggle-row");
      const cb = el("input");
      cb.type = "checkbox"; cb.checked = !!prop.lesson[key];
      cb.onchange = () => { prop.lesson[key] = cb.checked; };
      lab.append(el("span", null, label), cb);
      return lab;
    };
    eh.append(toggle("line_translations", "The English of each line"),
              toggle("introduce_new_words", "“The word for … is …” before new words"),
              toggle("guideposts", "Spoken instructions (“Now the whole line”)"));
    eh.append(select("Time to answer", PAUSES, prop.lesson.pause_multiplier,
      (v) => { prop.lesson.pause_multiplier = v; }));
    form.append(eh);

    // Pace
    const pc = el("div", "card");
    pc.append(el("h2", null, "Pace"));
    const pacing = el("div", "choices");
    const perWeek = el("input");
    perWeek.type = "number"; perWeek.min = "1"; perWeek.max = "14"; perWeek.step = "1";
    perWeek.value = String(prop.schedule.lessons_per_week || 3);
    perWeek.onchange = () => { prop.schedule.lessons_per_week = Math.max(1, Math.min(14, Number(perWeek.value) || 3)); };
    const weekRow = el("label", "inline", "Lessons a week ");
    weekRow.append(perWeek);
    [["heard", "A new lesson when I mark the last ones Listened"],
     ["time", "On a schedule"]].forEach(([v, label]) => {
      const lab = el("label", "choice");
      const r = el("input");
      r.type = "radio"; r.name = "pacing"; r.value = v; r.checked = prop.schedule.pacing === v;
      r.onchange = () => { prop.schedule.pacing = v; weekRow.hidden = v !== "time"; };
      lab.append(r, " " + label);
      pacing.append(lab);
    });
    weekRow.hidden = prop.schedule.pacing !== "time";
    pc.append(pacing, weekRow,
      select("Lessons waiting at a time", [[1, "1"], [2, "2"], [3, "3"]], prop.schedule.buffer,
        (v) => { prop.schedule.buffer = v; }));
    form.append(pc);

    // Flashcards
    const fc = el("div", "card");
    fc.append(el("h2", null, "Flashcards"));
    fc.append(select("New cards a day", CARDS, prop.review.new_per_day,
      (v) => { prop.review.new_per_day = v; }));
    const from = el("div", "choices");
    [["listened", "After I've listened to the lesson"],
     ["published", "Before, as soon as a lesson is out"]].forEach(([v, label]) => {
      const lab = el("label", "choice");
      const r = el("input");
      r.type = "radio"; r.name = "cards-from"; r.value = v; r.checked = prop.review.new_cards_from === v;
      r.onchange = () => { prop.review.new_cards_from = v; };
      lab.append(r, " " + label);
      from.append(lab);
    });
    fc.append(el("div", "label", "A lesson's cards come"), from);
    if (prop.review.focus !== undefined) {
      // A course's settings page only (the intake's plan leaves the default).
      const focus = el("div", "choices");
      [["speaking", "Saying it yourself, sentences first"],
       ["even", "An even mix, recognising words first"]].forEach(([v, label]) => {
        const lab = el("label", "choice");
        const r = el("input");
        r.type = "radio"; r.name = "cards-focus"; r.value = v; r.checked = prop.review.focus === v;
        r.onchange = () => { prop.review.focus = v; };
        lab.append(r, " " + label);
        focus.append(lab);
      });
      fc.append(el("div", "label", "New cards favour"), focus,
        el("p", "hint", "Saying it yourself gives most new cards to the ones that show the " +
          "English and ask you to say the sentence or word; recognition cards you get right " +
          "move on sooner."));
    }
    const sch = opts.scheduling;
    if (sch && !sch.off) {
      fc.append(el("p", "hint", sch.fitted
        ? "Scheduling is fitted to your own " + sch.reviews + " reviews (updated weekly)."
        : "Scheduling uses the standard FSRS settings until you've done " + (sch.needs || 200) +
          " reviews of cards on a later day (" + (sch.reviews || 0) + " so far); then it fits them to you."));
    }
    form.append(fc);

    return {
      known: () => knownFor(level),
      start: () => steps[level].id,
      moved: () => level !== suggested,
    };
  }

  function select(label, options, value, onchange) {
    const lab = el("label", "select-row");
    const s = el("select");
    let found = false;
    for (const [v, text] of options) {
      const o = el("option", null, text);
      o.value = String(v);
      if (Number(v) === Number(value)) { o.selected = true; found = true; }
      s.append(o);
    }
    if (!found) {
      const o = el("option", null, String(value));
      o.value = String(value); o.selected = true;
      s.append(o);
    }
    s.onchange = () => onchange(Number(s.value));
    lab.append(el("span", null, label), s);
    return lab;
  }

  // -- a course's settings (/c/<course>/settings) ------------------------------------------
  // The plan's controls for a course that exists. Saving writes course.toml (or its
  // settings) and queues the start point and topics for the next lesson run; lessons
  // already made stay. Server: aws_lambda._settings_api and course_settings.py.

  async function settings(name) {
    show("intake");
    $("title").textContent = "Course settings";
    document.title = "Corvo: settings";
    setBack("/c/" + encodeURIComponent(name), "Lessons");
    box().replaceChildren(el("p", "working", "Loading…"));
    let v;
    try {
      v = await call("/courses/" + encodeURIComponent(name) + "/settings");
    } catch (e) {
      if (e.status === 401) return signInView();
      box().replaceChildren(el("p", "working", "Couldn't load the settings: " + e.message));
      return;
    }
    $("title").textContent = v.title;
    const s = v.settings;
    const steps = v.syllabus;
    const prop = {
      queue: s.topics.map((t) => ({ situation: t, lessons: 1 })),
      lesson: { ...s.lesson },
      schedule: { ...s.schedule },
      review: { ...s.review },
    };
    const form = el("form", "plan");
    const head = el("div", "card why");
    head.append(el("h2", null, "Course settings"),
      el("p", null, v.lessons ? "Changes apply from your next lesson. " + (v.lessons === 1
        ? "The lesson already made stays as it is."
        : "The " + v.lessons + " lessons already made stay as they are.")
        : "Changes apply from your first lesson."));
    if (v.pending) head.append(el("p", "rationale",
      "You changed these recently; the next lesson will pick that up."));
    if (!v.editable) head.append(el("p", "rationale",
      "Only the course's owner can change these."));
    form.append(head);
    const startAt = steps.findIndex((x) => x.id === s.start);
    const plan = planCards(form, prop, {
      steps,
      pickKnown: v.known,
      keep: v.taught,
      start: startAt < 0 ? null : startAt,
      pickLabel: "Where you are now",
      backLabel: "Back to where you are now",
      topicsHint: "What the next lessons are about, first first.",
      scheduling: v.scheduling,
    });
    const speech = { ...(s.speech || { buildup_rate: 0.9, max_tempo: 1.1 }) };
    const excluded = new Set((s.voices || {}).exclude || []);
    {
      const sp = el("div", "card");
      sp.append(el("h2", null, "Speech speed"));
      sp.append(select("Line by line", [[0.7, "Much slower"], [0.75, "Slower"], [0.8, "A bit slower"],
        [0.85, "A little slower"], [0.9, "Normal"], [0.95, "A little faster"], [1, "Natural speed"]],
        speech.buildup_rate, (x) => { speech.buildup_rate = x; }));
      sp.append(select("Last listen", [[1, "At the voices' own speed"], [1.05, "A little faster"],
        [1.1, "Faster, toward native"], [1.15, "Fastest"]],
        speech.max_tempo, (x) => { speech.max_tempo = x; }));
      form.append(sp);
    }
    if ((v.voice_pool || []).length) {
      const vc = el("div", "card");
      vc.append(el("h2", null, "Voices"), el("p", "hint",
        "Untick a voice you'd rather not hear; lessons cast from the others."));
      const weightTags = [];  // [ref, its "×1.4" tag]
      const weightOf = (ref) => (v.voice_weights || []).find((x) => x.ref === ref) || null;
      const weightText = (w) => !w || w.weight === 1 ? "· even"
        : "· cast ×" + (Math.round(w.weight * 100) / 100);
      for (const voice of v.voice_pool) {
        const lab = el("label", "toggle-row" + (voice.off ? " off" : ""));
        const cb = el("input");
        cb.type = "checkbox"; cb.checked = !voice.off && !excluded.has(voice.ref);
        // A voice whose provider is turned off (tts.disabled_providers) isn't cast; its
        // box can't be changed and keeps whatever this course had saved for it.
        cb.disabled = !!voice.off;
        cb.onchange = () => { if (cb.checked) excluded.delete(voice.ref); else excluded.add(voice.ref); };
        const w = voice.off ? null : weightOf(voice.ref);
        const label = el("span", null, voice.name + " · " + voice.gender + (voice.off ? " · turned off" : ""));
        if (w) {
          const tag = el("span", "weight", " " + weightText(w));
          tag.title = w.up + " 👍, " + w.down + " 👎";
          weightTags.push([voice.ref, tag]);
          label.append(tag);
        }
        lab.append(label, cb);
        vc.append(lab);
      }
      // How often each voice is cast, from the 👍/👎 on voices (reactions.py): 0.5× to
      // 2×, fading over a couple of months. Never leaves a voice out; the boxes above do.
      if (v.editable) {
        const p = el("p", "hint", "Your 👍 and 👎 on a voice make lessons cast it more or less " +
          "often (×0.5 to ×2, fading over a few months); they never leave a voice out.");
        const reset = el("button", "small plain", "Reset to even");
        reset.type = "button";
        reset.disabled = !(v.voice_weights || []).some((x) => x.weight !== 1);
        reset.onclick = async () => {
          reset.disabled = true;
          try {
            const r = await call("/courses/" + encodeURIComponent(name) + "/weights",
              { method: "POST", body: "{}" });
            v.voice_weights = r.voice_weights || [];
            for (const [ref, tag] of weightTags) tag.textContent = " " + weightText(weightOf(ref));
            reset.textContent = "Reset";
          } catch (e) {
            reset.disabled = false;
            reset.textContent = "Couldn't reset: " + e.message;
          }
        };
        vc.append(p, reset);
      }
      form.append(vc);
    }
    if (s.lesson.grammar_audio !== undefined) {
      // The grammar note, written for listening, in the lesson audio.
      const gc = el("div", "card");
      gc.append(el("h2", null, "Grammar in the audio"), el("p", "hint",
        "A short spoken explanation of the lesson's grammar, with examples, like the PDF's grammar note."));
      const lab = el("label", "select-row");
      const sel = el("select");
      sel.name = "grammar_audio";
      for (const [val, text] of [["before_drills", "Before the drills"],
        ["after_dialog", "After the first listen"], ["end", "At the end"], ["off", "Off"]]) {
        const o = el("option", null, text);
        o.value = val; o.selected = val === prop.lesson.grammar_audio;
        sel.append(o);
      }
      sel.onchange = () => { prop.lesson.grammar_audio = sel.value; };
      lab.append(el("span", null, "Where"), sel);
      gc.append(lab);
      form.append(gc);
    }
    const extras = { ...(s.extras || { per_lesson: 0 }) };
    if (s.extras) {
      // Extra listening (extras.py): drill-free stories and conversations, on the side.
      const xc = el("div", "card");
      const cost = v.extras_estimate_usd ? " Each costs about $" +
        (Math.round(v.extras_estimate_usd * 100) / 100).toFixed(2) + "." : "";
      xc.append(el("h2", null, "Extra listening"), el("p", "hint",
        "Short stories and conversations made from words you know, with no drills, after " +
        "each new lesson. They don't hold up your lessons." + cost));
      const lab = el("label", "select-row");
      const sel = el("select");
      sel.name = "extras_per_lesson";
      for (const [val, text] of [[0, "Off"], [1, "1 per lesson"], [2, "2 per lesson"]]) {
        const o = el("option", null, text);
        o.value = String(val); o.selected = val === extras.per_lesson;
        sel.append(o);
      }
      sel.onchange = () => { extras.per_lesson = Number(sel.value); };
      lab.append(el("span", null, "Extra listening"), sel);
      xc.append(lab);
      form.append(xc);
    }
    if (s.lesson.romaji !== undefined) {
      // Japanese: the romaji in the PDF (furigana always shows).
      const rc = el("div", "card");
      rc.append(el("h2", null, "Romaji in the PDF"), el("p", "hint",
        "Furigana over the kanji always shows. This is the romaji under each dialog line and by the new words."));
      const lab = el("label", "select-row");
      const sel = el("select");
      sel.name = "romaji";
      for (const [val, text] of [["always", "Always"],
        ["fade", "Until the end of N5, then off"], ["off", "Off"]]) {
        const o = el("option", null, text);
        o.value = val; o.selected = val === prop.lesson.romaji;
        sel.append(o);
      }
      sel.onchange = () => { prop.lesson.romaji = sel.value; };
      lab.append(el("span", null, "Romaji"), sel);
      rc.append(lab);
      form.append(rc);
    }
    if (!v.editable) {
      for (const x of form.querySelectorAll("input, select, button")) x.disabled = true;
    } else {
      const go = el("button", "start", "Save");
      go.type = "submit";
      form.append(go);
      form.onsubmit = async (ev) => {
        ev.preventDefault();
        go.disabled = true;
        go.textContent = "Saving…";
        note("");
        const body = {
          lesson: prop.lesson,
          schedule: prop.schedule,
          review: prop.review,
        };
        // Speech and voices only when changed, so a course keeps following the defaults.
        if (JSON.stringify(speech) !== JSON.stringify(s.speech)) body.speech = speech;
        const ex = [...excluded].sort();
        if (JSON.stringify(ex) !== JSON.stringify([...((s.voices || {}).exclude || [])].sort())) {
          body.voices = { exclude: ex };
        }
        if (s.extras && extras.per_lesson !== s.extras.per_lesson) body.extras = { ...extras };
        const topics = prop.queue.map((q) => q.situation);
        if (JSON.stringify(topics) !== JSON.stringify(s.topics)) body.topics = topics;
        if (plan.start() !== s.start) body.start = plan.start();
        try {
          const r = await call("/courses/" + encodeURIComponent(name) + "/settings",
            { method: "POST", body: JSON.stringify(body) });
          if (body.topics) s.topics = body.topics;
          if (body.start) s.start = body.start;
          if (body.speech) s.speech = { ...body.speech };
          if (body.voices) s.voices = { exclude: [...body.voices.exclude] };
          if (body.extras) s.extras = { ...body.extras };
          go.textContent = "Saved ✓";
          note(r.note);
          setTimeout(() => { go.textContent = "Save"; go.disabled = false; }, 2500);
        } catch (e) {
          go.textContent = "Save";
          go.disabled = false;
          note(e.status === 0 ? "You're offline; try again when you're back online." : e.message);
        }
      };
    }
    box().replaceChildren(form, courseCard(name, v));
    window.scrollTo(0, 0);
  }

  // Hide the course from your list, or delete it for good (an app-made course, its
  // owner or the admin). Outside the form: a read-only viewer may hide it too.
  function courseCard(name, v) {
    const url = (what) => "/courses/" + encodeURIComponent(name) + "/" + what;
    const card = el("div", "card manage");
    card.append(el("h2", null, "This course"));
    let hidden = !!v.hidden;
    const hint = el("p", "hint");
    const hide = el("button", "small plain");
    hide.type = "button";
    const paint = () => {
      hint.textContent = hidden
        ? "Hidden: it's under Hidden courses at the bottom of your list."
        : "Not doing it for now? Hide it from your list. Nothing is lost, and you can show it again any time.";
      hide.textContent = hidden ? "Show in my list" : "Hide from my list";
    };
    paint();
    hide.onclick = async () => {
      hide.disabled = true;
      note("");
      try {
        await call(url("hide"), { method: "POST", body: JSON.stringify({ hidden: !hidden }) });
        hidden = !hidden;
        paint();
      } catch (e) {
        note(e.status === 0 ? "You're offline; try again when you're back online." : e.message);
      }
      hide.disabled = false;
    };
    card.append(hint, hide);
    if (v.can_delete) {
      const del = el("button", "small danger", "Delete this course…");
      del.type = "button";
      const confirmBox = el("div", "confirm");
      confirmBox.hidden = true;
      const sure = el("button", "small danger", "Delete it for good");
      sure.type = "button";
      const keep = el("button", "small plain", "Keep it");
      keep.type = "button";
      confirmBox.append(el("p", null, "This deletes " + v.title + " for everyone who has it: its " +
        "lessons, flashcards and progress, and its podcast feed. It can't be undone."), sure, keep);
      del.onclick = () => { confirmBox.hidden = false; del.hidden = true; };
      keep.onclick = () => { confirmBox.hidden = true; del.hidden = false; };
      sure.onclick = async () => {
        sure.disabled = keep.disabled = true;
        sure.textContent = "Deleting…";
        note("");
        try {
          await call(url("delete"), { method: "POST", body: JSON.stringify({ confirm: name }) });
          location.href = "/";
        } catch (e) {
          sure.disabled = keep.disabled = false;
          sure.textContent = "Delete it for good";
          note(e.status === 0 ? "You're offline; try again when you're back online." : e.message);
        }
      };
      card.append(el("p", "hint", "Done with it for good? Deleting can't be undone."), del, confirmBox);
    }
    return card;
  }

  return { start, settings };
})();
