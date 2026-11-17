"use strict";
// The in-app lesson player (index.html #player; app.js wires it to the lesson list).
//
// - A Play button on each lesson row and a mini player at the bottom: play/pause, ±15 s,
//   a position slider, speed (0.8×, 1×, 1.2×) and "Auto-play next" (the earliest lesson
//   not yet Listened). One <audio data-lesson="<id>">, so the feedback form can fill in
//   the position (app.js, playerPosition).
// - Lock screen, Control Center and AirPods: Media Session metadata and handlers
//   (play/pause, seek ±15 s, seek to). navigator.audioSession.type = "playback" where
//   Safari has it (iOS 17+). Playback goes on when the screen locks or another app comes
//   up, within iOS's limits for home-screen apps: see docs/PLAYER.md.
// - Where you are in each lesson (positions.py): kept in localStorage and sent to
//   POST /courses/<c>/positions, read back from GET, so a lesson resumes on any device.
// - Auto-Listened: once 80% of the lesson has been *played* (the merged ranges of what
//   was actually heard; seeking adds nothing), it's marked Listened the same way as the
//   button, with a toast offering Undo. An undone (or manually unmarked) lesson isn't
//   marked again automatically.
// - Offline: the service worker keeps the playing lesson and the next two not yet
//   Listened (sw.js, keepLessons); heard ones are dropped.
//
// The rules are plain functions (Player.logic) so tests can run them in node.

(function () {
  const AUTO_FRACTION = 0.8;
  const SKIP = 15;
  const SPEEDS = [0.8, 1, 1.2];
  const SYNC_MS = 30000;  // while playing, send positions this often
  const SAVE_MS = 5000;   // ...and keep them in localStorage this often
  const TOAST_MS = 8000;
  const DONE_SLACK = 5;   // within this many seconds of the end counts as finished

  // -- the rules ----------------------------------------------------------------------

  // Sorted, non-overlapping [start, end] ranges, touching ones joined (as positions.py).
  function mergeRanges(ranges) {
    const out = [];
    const sorted = ranges.filter((r) => r[1] > r[0]).map((r) => [r[0], r[1]])
      .sort((a, b) => a[0] - b[0] || a[1] - b[1]);
    for (const [a, b] of sorted) {
      if (out.length && a <= out[out.length - 1][1] + 0.5) {
        out[out.length - 1][1] = Math.max(out[out.length - 1][1], b);
      } else out.push([a, b]);
    }
    return out;
  }
  function addRange(ranges, a, b) { return mergeRanges([...(ranges || []), [a, b]]); }
  function playedSeconds(ranges) { return (ranges || []).reduce((s, r) => s + r[1] - r[0], 0); }
  function reached(ranges, duration, fraction = AUTO_FRACTION) {
    return duration > 0 && playedSeconds(ranges) >= fraction * duration;
  }

  // What was played between two samples of currentTime. Only forward motion that the
  // wall clock (times the speed) allows counts: a seek, a skip or a jump on resume
  // doesn't. JS may be paused while the screen is locked and the audio plays on, so a
  // long gap is fine as long as the clock covers it.
  function Tracker() { this.last = null; this.wall = 0; }
  Tracker.prototype.reset = function () { this.last = null; };
  Tracker.prototype.sample = function (t, wallMs, rate) {
    const last = this.last, wall = this.wall;
    this.last = t; this.wall = wallMs;
    if (last == null || !(t > last)) return null;
    const allowed = ((wallMs - wall) / 1000) * (rate || 1) * 1.25 + 1;
    return t - last <= allowed ? [last, t] : null;
  };

  // Two copies of a lesson's entry as one: what was played on either, the newer position.
  function combine(a, b) {
    if (!a) return b; if (!b) return a;
    const latest = (b.at || 0) >= (a.at || 0) ? b : a;
    const out = { pos: latest.pos || 0, played: mergeRanges([...(a.played || []), ...(b.played || [])]),
                  at: latest.at || 0 };
    const dur = b.dur || a.dur;
    if (dur) out.dur = dur;
    if (latest.no_auto) out.no_auto = true;
    return out;
  }

  function finished(e, dur) { return !!e && dur > 0 && e.pos >= dur - DONE_SLACK; }
  function resumeAt(e, dur) { return !e || finished(e, dur) ? 0 : (e.pos || 0); }

  // The lesson to play after `currentId`: the earliest not Listened (the list is newest
  // first), other than the one just played.
  function nextUnheard(lessons, currentId) {
    let next = null;
    for (const l of lessons || []) if (!l.heard && l.id !== currentId && l.audio) next = l;
    return next;
  }

  // What the service worker should keep: the lesson playing (unless heard and done) and
  // the next two not Listened, most needed first.
  function keepList(lessons, currentId) {
    const keep = [];
    const cur = (lessons || []).find((l) => l.id === currentId);
    if (cur && cur.audio) keep.push(cur.audio);
    const unheard = (lessons || []).filter((l) => !l.heard && l.audio && l.id !== currentId).reverse();
    for (const l of unheard.slice(0, 2)) keep.push(l.audio);
    return keep;
  }

  function clock(s) {
    s = Math.max(0, Math.floor(s || 0));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(r).padStart(2, "0");
  }

  const logic = { mergeRanges, addRange, playedSeconds, reached, Tracker, combine, finished,
                  resumeAt, nextUnheard, keepList, clock, AUTO_FRACTION };

  // -- the player -----------------------------------------------------------------------

  let env = null;       // from app.js: {course, call, store, setHeard, title}
  let lessons = [];     // the course's lessons, newest first (GET .../lessons)
  let current = null;   // the lesson id loaded in the player
  let audio = null;
  let pendingSeek = null;  // where to go once the audio's metadata is in
  let ownSeek = false;     // a seek made here (not a loop wrapping round)
  let lastTime = 0;
  let autoBusy = false, autoRetryAt = 0;
  let toastTimer = null, syncTimer = null, savedAt = 0, keptJSON = "";
  const tracker = new Tracker();

  const $ = (id) => document.getElementById(id);
  const posKey = () => "corvo-positions:" + env.course;
  const dirtyKey = () => "corvo-positions-dirty:" + env.course;
  const lastKey = () => "corvo-player:" + env.course;
  const speedKey = "corvo-speed";
  const nextKey = "corvo-autonext";
  const read = (k, d) => { try { return JSON.parse(env.store.get(k) || "null") || d; } catch (e) { return d; } };

  // This session's changed entries (lesson id -> entry), written to localStorage every
  // few seconds (flush) rather than on every timeupdate.
  let memo = null;
  function positions() {
    const p = read(posKey(), {});
    if (memo) Object.assign(p, memo);
    return p;
  }
  function setEntry(id, e) { (memo = memo || {})[id] = e; }
  function getEntry(id) { return positions()[id] || null; }
  function flush() {
    if (!memo) return;
    env.store.set(posKey(), JSON.stringify(positions()));
    memo = null;
    savedAt = Date.now();
  }
  function markDirty(id) {
    const d = new Set(read(dirtyKey(), []));
    d.add(id);
    env.store.set(dirtyKey(), JSON.stringify([...d]));
  }

  function lessonById(id) { return lessons.find((l) => l.id === id) || null; }
  function duration(l) {
    const d = audio && audio.duration;
    return isFinite(d) && d > 0 ? d : (l && l.duration_s) || 0;
  }
  function rate() { const r = Number(env.store.get(speedKey)); return SPEEDS.includes(r) ? r : 1; }
  function autoNext() { return env.store.get(nextKey) === "1"; }
  function playing() { return !!audio && !!current && !audio.paused && !audio.ended; }

  function init(options) {
    env = options;
    audio = $("lesson-audio");
    audio.setAttribute("playsinline", "");
    audio.setAttribute("webkit-playsinline", "");
    audio.preload = "metadata";
    try { if (navigator.audioSession) navigator.audioSession.type = "playback"; } catch (e) {}
    audio.addEventListener("loadedmetadata", onMetadata);
    audio.addEventListener("timeupdate", onTime);
    audio.addEventListener("seeking", onSeeking);
    audio.addEventListener("playing", onPlaying);
    audio.addEventListener("pause", onPause);
    audio.addEventListener("ended", () => finish());
    audio.addEventListener("ratechange", positionState);
    audio.addEventListener("error", onError);
    $("pl-play").onclick = () => (playing() ? pause() : play());
    $("pl-back").onclick = () => skip(-SKIP);
    $("pl-fwd").onclick = () => skip(SKIP);
    $("pl-speed").onclick = () => {
      const r = SPEEDS[(SPEEDS.indexOf(rate()) + 1) % SPEEDS.length];
      env.store.set(speedKey, String(r));
      applyRate();
      paint();
    };
    $("pl-autonext").checked = autoNext();
    $("pl-autonext").onchange = () => {
      env.store.set(nextKey, $("pl-autonext").checked ? "1" : "");
      audio.loop = loopWanted();
    };
    $("pl-seek").oninput = () => {
      const l = lessonById(current);
      $("pl-time").textContent = clock(($("pl-seek").value / 1000) * duration(l)) + " / " + clock(duration(l));
    };
    $("pl-seek").onchange = () => seekTo(($("pl-seek").value / 1000) * duration(lessonById(current)));
    $("pl-close").onclick = close;
    $("toast-undo").onclick = () => { const f = $("toast-undo").undo; hideToast(); if (f) f(); };
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) { save(); sync(true); } else fetchPositions();
    });
    window.addEventListener("pagehide", () => { save(); sync(true); });
    window.addEventListener("online", () => sync());
    if (navigator.serviceWorker) {
      navigator.serviceWorker.addEventListener("controllerchange", () => { keptJSON = ""; keep(); });
    }
    fetchPositions();
  }

  // The course's lessons (on every render of the list).
  function setLessons(list) {
    lessons = list || [];
    if (!current) {
      const last = env.store.get(lastKey());
      if (last && lessonById(last)) load(last, false);
    } else if (!lessonById(current)) {
      close();
    }
    keep();
    decorate();
    paint();
  }

  function keep() {
    const urls = keepList(lessons, current);
    const sw = navigator.serviceWorker && navigator.serviceWorker.controller;
    const json = JSON.stringify(urls);
    if (!sw || json === keptJSON) return;
    keptJSON = json;
    sw.postMessage({ type: "lessons", course: env.course, keep: urls });
  }

  function load(id, autoplay, ended) {
    const l = lessonById(id);
    if (!l || !l.audio) return;
    if (current !== id) {
      if (ended) flush(); else save();  // after the end, currentTime may have wrapped to 0
      current = id;
      env.store.set(lastKey(), id);
      audio.setAttribute("data-lesson", id);
      tracker.reset();
      triedBlob = false;
      pendingSeek = resumeAt(getEntry(id), duration(l));
      lastTime = pendingSeek;
      audio.src = l.audio;
      audio.loop = loopWanted();
      session(l);
      keep();
    }
    document.body.classList.add("has-player");
    $("player").hidden = false;
    if (autoplay) play();
    paint();
    decorate();
  }

  function play() {
    if (!current) return;
    applyRate();
    const p = audio.play();
    if (p && p.catch) p.catch(() => { paint(); });
    paint();
  }
  function pause() { if (audio && !audio.paused) audio.pause(); }

  function toggle(id) {
    if (current === id && playing()) { pause(); return; }
    if (current === id) { play(); return; }
    load(id, true);
  }

  function close() {
    pause();
    save();
    sync();
    current = null;
    env.store.del(lastKey());
    audio.removeAttribute("src");
    audio.setAttribute("data-lesson", "");
    try { audio.load(); } catch (e) {}
    $("player").hidden = true;
    document.body.classList.remove("has-player");
    if ("mediaSession" in navigator) navigator.mediaSession.metadata = null;
    keep();
    decorate();
    if (env.closed) env.closed();
  }

  function applyRate() {
    const r = rate();
    audio.defaultPlaybackRate = r;
    audio.playbackRate = r;
  }

  function seekTo(t) {
    const l = lessonById(current);
    if (!l) return;
    const d = duration(l);
    t = Math.max(0, d ? Math.min(t, d - 0.25) : t);
    count();  // what was played up to here
    tracker.reset();
    ownSeek = true;
    if (audio.readyState >= 1) audio.currentTime = t; else pendingSeek = t;
    lastTime = t;
    record(t);
    positionState();
    paint();
  }
  function skip(by) { seekTo((audio.readyState >= 1 ? audio.currentTime : lastTime) + by); }

  // Whether to loop: with Auto-play next and a lesson to go to. iOS closes a home-screen
  // app's audio session when a track ends naturally and won't reopen it in the
  // background, so the next lesson would sit paused on the lock screen. Looping means
  // the audio never "ends": the wrap back to 0:00 is the end (onTime/onSeeking).
  function loopWanted() { return autoNext() && !!nextUnheard(lessons, current); }

  function onMetadata() {
    applyRate();
    if (pendingSeek != null) {
      const t = pendingSeek;
      pendingSeek = null;
      if (t > 0) { ownSeek = true; tracker.reset(); audio.currentTime = t; }
    }
    positionState();
    paint();
  }

  function wrapped(t) {
    const d = duration(lessonById(current));
    return audio.loop && !ownSeek && d > 0 && lastTime >= d - 2.5 && t < 2;
  }

  function onSeeking() {
    if (wrapped(audio.currentTime)) { finish(); return; }
    if (!ownSeek) count();
    tracker.reset();
  }

  function onTime() {
    const t = audio.currentTime;
    if (wrapped(t)) { finish(); return; }
    if (!audio.seeking) ownSeek = false;
    count();
    lastTime = t;
    record(t);
    if (Date.now() - savedAt > SAVE_MS) save();
    paintTime();
  }

  // Add what was played since the last sample to the lesson's played ranges.
  function count() {
    if (!current || audio.seeking) return;
    const range = tracker.sample(audio.currentTime, Date.now(), audio.playbackRate || 1);
    if (!range) return;
    const r2 = (x) => Math.round(x * 100) / 100;
    const e = getEntry(current) || { pos: 0, played: [], at: 0 };
    const d = duration(lessonById(current));
    setEntry(current, { ...e, played: addRange(e.played, r2(range[0]), r2(range[1])),
                        dur: r2(d || e.dur || 0), at: Date.now(), pos: r2(audio.currentTime) });
    markDirty(current);
    checkAuto();
  }

  function record(t) {
    if (!current || (endedAt === current && t < 2)) return;
    const e = getEntry(current) || { pos: 0, played: [], at: 0 };
    if (Math.abs((e.pos || 0) - t) < 0.5) return;
    const d = duration(lessonById(current));
    t = Math.round(t * 100) / 100;
    setEntry(current, { ...e, pos: t, at: Date.now(), dur: Math.round((d || e.dur || 0) * 100) / 100 });
    markDirty(current);
  }

  // Mark the lesson Listened once 80% of it has been played (not skipped).
  async function checkAuto() {
    const l = lessonById(current);
    const e = getEntry(current);
    if (!l || l.heard || !e || e.no_auto || autoBusy || Date.now() < autoRetryAt) return;
    if (!reached(e.played, duration(l))) return;
    autoBusy = true;
    const ok = await env.setHeard(l.id, true);
    autoBusy = false;
    if (!ok) { autoRetryAt = Date.now() + 60000; return; }
    audio.loop = loopWanted();
    keep();
    toast("Marked “" + l.title + "” Listened", () => undoAuto(l.id));
    if (env.ended) env.ended(l.id);  // app.js: "How was this one?" (when the account has it)
  }

  async function undoAuto(id) {
    noAuto(id);
    await env.setHeard(id, false);
    audio.loop = loopWanted();
    keep();
  }

  // Don't mark this lesson Listened automatically again (Undo, or unmarked by hand).
  function noAuto(id) {
    const e = getEntry(id) || { pos: 0, played: [], at: 0 };
    setEntry(id, { ...e, no_auto: true, at: Date.now() });
    markDirty(id);
    save();
    sync();
  }

  // The end of the lesson: save it as done, then the next one or stop.
  function finish() {
    const l = lessonById(current);
    if (!l) return;
    count();
    const d = duration(l);
    record(d);
    endedAt = current;  // its currentTime may read 0 now (a wrap): keep "finished"
    flush();
    sync();
    if (env.ended) env.ended(l.id);
    const next = autoNext() ? nextUnheard(lessons, current) : null;
    if (next) {
      // Straight on, in the same event as the end (background timers are late): pause
      // first, which keeps iOS's audio session open, then switch the source and play.
      audio.pause();
      load(next.id, true, true);
      return;
    }
    audio.loop = false;
    pause();
    paint();
  }
  let endedAt = null;

  function onPlaying() {
    if (endedAt === current && audio.currentTime >= 2) endedAt = null;
    tracker.reset();
    tracker.sample(audio.currentTime, Date.now(), audio.playbackRate || 1);
    session(lessonById(current));  // iOS ignores handlers set before it's Now Playing
    if ("mediaSession" in navigator) navigator.mediaSession.playbackState = "playing";
    clearInterval(syncTimer);
    syncTimer = setInterval(() => sync(), SYNC_MS);
    keep();
    paint();
    decorate();
  }

  function onPause() {
    count();
    tracker.reset();
    if ("mediaSession" in navigator) navigator.mediaSession.playbackState = "paused";
    clearInterval(syncTimer);
    save();
    sync();
    paint();
    decorate();
  }

  // Offline, or the network failed: play the downloaded copy from the cache directly.
  let triedBlob = false;
  async function onError() {
    const l = lessonById(current);
    if (!l || triedBlob || !("caches" in window)) { paint("Couldn't load this lesson."); return; }
    triedBlob = true;
    try {
      const hit = await caches.match(l.audio);
      if (!hit) throw new Error("not downloaded");
      pendingSeek = lastTime;
      audio.src = URL.createObjectURL(await hit.blob());
      play();
    } catch (e) {
      paint("Can't play this lesson offline: it isn't downloaded yet.");
    }
  }

  function save() { if (current && audio && audio.readyState >= 1) record(audio.currentTime); flush(); }

  // Send the lessons whose position changed. `leaving`: the page is going away.
  let syncing = false;
  async function sync(leaving) {
    flush();
    const dirty = read(dirtyKey(), []);
    if (!dirty.length || (syncing && !leaving) || !env) return;
    const all = positions();
    const body = {};
    for (const id of dirty) if (all[id]) body[id] = all[id];
    syncing = true;
    try {
      const r = await env.call("/courses/" + env.course + "/positions",
        { method: "POST", body: JSON.stringify({ positions: body }), keepalive: !!leaving });
      const now = positions();
      const left = new Set(read(dirtyKey(), []));
      for (const [id, e] of Object.entries(r.positions || {})) {
        now[id] = combine(now[id], e);
        if (JSON.stringify(now[id].played) === JSON.stringify(e.played) && now[id].at === e.at) left.delete(id);
      }
      for (const id of dirty) if (!(id in (r.positions || {}))) left.delete(id);
      env.store.set(posKey(), JSON.stringify(now));
      memo = null;  // `now` has them
      env.store.set(dirtyKey(), JSON.stringify([...left]));
    } catch (e) { /* offline: sent next time */ }
    syncing = false;
  }

  // Positions from other devices: merged into this one's.
  async function fetchPositions() {
    if (!env || !env.course) return;
    let r;
    try { r = await env.call("/courses/" + env.course + "/positions"); } catch (e) { return; }
    flush();
    const mine = positions();
    const before = current && mine[current] ? mine[current].pos : null;
    for (const [id, e] of Object.entries(r.positions || {})) mine[id] = combine(mine[id], e);
    env.store.set(posKey(), JSON.stringify(mine));
    // A lesson loaded but not started here: start where the other device left off.
    if (current && !playing() && mine[current] && mine[current].pos !== before &&
        Math.abs(lastTime - (before || 0)) < 1) {
      const t = resumeAt(mine[current], duration(lessonById(current)));
      if (audio.readyState >= 1) { ownSeek = true; tracker.reset(); audio.currentTime = t; }
      else pendingSeek = t;
      lastTime = t;
    }
    decorate();
    paint();
    checkAuto();
  }

  // -- the lock screen (Media Session) ---------------------------------------------------

  function session(l) {
    if (!l || !("mediaSession" in navigator)) return;
    const ms = navigator.mediaSession;
    try {
      ms.metadata = new MediaMetadata({
        title: l.title, artist: env.title ? env.title() : "Corvo", album: "Corvo",
        artwork: [
          { src: "/icons/icon-512.png", sizes: "512x512", type: "image/png" },
          { src: "/icons/icon-192.png", sizes: "192x192", type: "image/png" },
        ],
      });
    } catch (e) {}
    const on = (action, fn) => { try { ms.setActionHandler(action, fn); } catch (e) {} };
    on("play", () => play());
    on("pause", () => pause());
    on("stop", () => pause());
    // Always 15 s, whatever offset the OS suggests (its lock-screen glyph may say 10).
    on("seekbackward", () => skip(-SKIP));
    on("seekforward", () => skip(SKIP));
    on("seekto", (d) => { if (d && d.seekTime != null) seekTo(d.seekTime); });
    // No previous/next track: iOS shows the ±15 s skip buttons instead.
    on("previoustrack", null);
    on("nexttrack", null);
    positionState();
  }

  function positionState() {
    const ms = navigator.mediaSession;
    const l = lessonById(current);
    if (!ms || !ms.setPositionState || !l) return;
    const d = duration(l);
    if (!(d > 0)) return;
    try {
      ms.setPositionState({ duration: d, playbackRate: audio.playbackRate || 1,
                            position: Math.min(audio.currentTime || lastTime || 0, d) });
    } catch (e) {}
  }

  // -- drawing -------------------------------------------------------------------------

  function paint(message) {
    if (!audio) return;
    const l = lessonById(current);
    if (!l) return;
    $("pl-title").textContent = message || l.title;
    const on = playing();
    $("pl-play").innerHTML = on ? PAUSE : PLAY;
    $("pl-play").setAttribute("aria-label", on ? "Pause" : "Play");
    const r = rate();
    $("pl-speed").textContent = (r === 1 ? "1" : String(r)) + "×";
    $("pl-autonext").checked = autoNext();
    paintTime();
    if (env.painted) env.painted(current);
  }

  function paintTime() {
    const l = lessonById(current);
    if (!l) return;
    const d = duration(l);
    const t = audio.readyState >= 1 ? audio.currentTime : lastTime;
    $("pl-time").textContent = clock(t) + " / " + clock(d);
    if (d > 0 && document.activeElement !== $("pl-seek")) $("pl-seek").value = String(Math.round((t / d) * 1000));
    positionState();
  }

  // The lesson rows: ▶/❚❚ on each Play button, and where a lesson was left off.
  function decorate() {
    if (!env) return;
    const all = positions();
    for (const b of document.querySelectorAll("#list button.play[data-lesson]")) {
      const id = b.dataset.lesson;
      const on = id === current && playing();
      b.innerHTML = on ? PAUSE : PLAY;
      b.setAttribute("aria-label", (on ? "Pause " : "Play ") + (b.dataset.title || ""));
      b.classList.toggle("on", id === current);
      const li = b.closest("li");
      const tag = li && li.querySelector(".resume");
      if (!tag) continue;
      const l = lessonById(id), e = all[id];
      const d = (l && l.duration_s) || (e && e.dur) || 0;
      const at = e && !l.heard && !finished(e, d) && e.pos > 5 ? "Stopped at " + clock(e.pos) : "";
      tag.textContent = at;
      tag.hidden = !at;
    }
  }

  function toast(text, undo) {
    $("toast-text").textContent = text;
    $("toast-undo").undo = undo;
    $("toast-undo").hidden = !undo;
    $("toast").hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(hideToast, TOAST_MS);
  }
  function hideToast() { $("toast").hidden = true; $("toast-undo").undo = null; clearTimeout(toastTimer); }

  const PLAY = '<svg class="i" viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5v15l12-7.5z" fill="currentColor" stroke="none"/></svg>';
  const PAUSE = '<svg class="i" viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5h3.5v15H7zM13.5 4.5H17v15h-3.5z" fill="currentColor" stroke="none"/></svg>';

  window.Player = {
    logic, init, setLessons, toggle, pause, close, noAuto,
    busy: playing,
    current: () => current,
    // for tests
    _state: () => ({ current, lastTime, entry: current ? getEntry(current) : null, loop: audio && audio.loop }),
  };
})();
