"use strict";
// The lesson page (index.html; served by aws_lambda.api). Ways in:
// - Email sign-in (signin.py): the page asks for one email holding a link and a 6-digit
//   code. The link signs in whichever browser opens it (a session cookie, HttpOnly).
//   The code is for the home-screen app, whose storage is separate from Safari's: it
//   gets a bearer token, kept in localStorage. /join/<invite> is the same form, with
//   the invite, for someone who has no account yet.
// - A course's private link, /c/<course>#t=<token>. The fragment is never sent to the
//   server; it stays in the address so "Add to Home Screen" keeps it, and a copy is
//   kept in localStorage in case the page is opened without it.
//
// Speed: sw.js serves this shell from its cache, the last episode list and deck are
// drawn from localStorage at once and then revalidated (If-None-Match → 304), and
// flashcard audio is played from the Cache API (see "card audio" below).
// AUTH ({signin, turnstile} or null) is set by an inline script in index.html.
// This file runs before ts-fsrs.js and review.js (all deferred), so the list paints
// without waiting for them; flashcards wait for `scriptsReady`.

const perf = (window.comeniusPerf = { paint: null, grade: [], audio: [] });
const scriptsReady = new Promise((resolve) => {
  document.addEventListener("DOMContentLoaded", resolve, { once: true });
});
const parts = location.pathname.split("/").filter(Boolean);
const course = parts[0] === "c" ? (parts[1] || "") : "";
const invite = parts[0] === "join" ? (parts[1] || "") : "";
const linkSignIn = location.pathname === "/auth/link";
const intakePage = parts[0] === "new" && parts.length === 1;  // setting up a course (intake.js)
const settingsPage = !!course && parts[2] === "settings";  // a course's settings (intake.js)
const adminPage = parts[0] === "admin" && parts[1] === "feedback";  // Alex's inbox (admin.js)
let isAdmin = false;  // from GET /me: may open the feedback inbox
let canEdit = false;  // may change this course's settings (from GET .../lessons)
let recordingsOn = false;  // the speaking pilot (recordings.py) is on (GET .../lessons "recordings")
let extrasState = null;  // the "Make an extra" button's state (GET .../lessons "extras")
const welcome = new URLSearchParams(location.search).has("welcome");  // just made (intake.js)
const tokenKey = "comenius-token:" + course;
const bearerKey = "corvo-bearer";       // a session's bearer token (the home-screen app)
const signedInKey = "corvo-signed-in";  // the email last signed in with (cookie or bearer)
const viewKey = "comenius-view:" + (course || "/");

const $ = (id) => document.getElementById(id);
const note = (text) => { $("note").textContent = text || ""; };
const store = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) {} },
  del(k) { try { localStorage.removeItem(k); } catch (e) {} },
};
store.del("comenius-session");  // the old (Cognito) sign-in's tokens: unused now
const adminKey = "corvo-admin";  // "1": the signed-in account is the admin (from /me)
isAdmin = store.get(adminKey) === "1";
const readJSON = (k) => { try { return JSON.parse(store.get(k) || "null"); } catch (e) { return null; } };

const fromHash = new URLSearchParams(location.hash.slice(1)).get("t");
if (course && fromHash) store.set(tokenKey, fromHash);
const linkToken = course ? (fromHash || store.get(tokenKey)) : null;

// "Add to Home Screen" on a course page should open that page again, with the private
// link's token if it came with one: a home-screen app on iOS doesn't share Safari's
// storage, so the address is the only place the token survives. The static manifest
// starts at "/", so course pages link a copy whose start_url is this page.
async function linkManifest() {
  const link = document.querySelector('link[rel="manifest"]');
  if (!course || !link) return;
  try {
    const res = await fetch(link.href);
    const m = await res.json();
    const abs = (u) => new URL(u, res.url).href;
    m.start_url = location.href;
    m.id = "/c/" + course;
    m.scope = abs(m.scope || "/");
    m.icons = (m.icons || []).map((i) => ({ ...i, src: abs(i.src) }));
    const blob = new Blob([JSON.stringify(m)], { type: "application/manifest+json" });
    link.href = URL.createObjectURL(blob);
  } catch (e) { /* keep the static one */ }
}
linkManifest();

// -- email sign-in (signin.py) ----------------------------------------------------------

async function auth(action, body) {
  let res;
  try {
    res = await fetch("/auth/" + action, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
      credentials: "same-origin",
    });
  } catch (e) {
    throw failure("You're offline. Try again when you're back online.", 0);
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = failure(data.error || ("HTTP " + res.status), res.status);
    err.retryTurnstile = !!data.retry_turnstile;
    throw err;
  }
  return data;
}

// Cloudflare Turnstile on the email form, when the deployment has a site key.
let turnstileId = null;
let turnstileToken = null;
function loadTurnstile() {
  if (!AUTH || !AUTH.turnstile || turnstileId !== null || window.turnstileLoading) return;
  window.turnstileLoading = true;
  window.onTurnstileLoad = () => {
    turnstileId = window.turnstile.render("#turnstile", {
      sitekey: AUTH.turnstile,
      callback: (t) => { turnstileToken = t; },
      "expired-callback": () => { turnstileToken = null; },
      "error-callback": () => { turnstileToken = null; },
    });
  };
  const s = document.createElement("script");
  s.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?onload=onTurnstileLoad&render=explicit";
  s.async = true;
  document.head.append(s);
}
function resetTurnstile() {
  turnstileToken = null;
  if (turnstileId !== null && window.turnstile) window.turnstile.reset(turnstileId);
}

let pendingEmail = null;

$("email-form").onsubmit = async (ev) => {
  ev.preventDefault();
  const button = ev.target.querySelector("button");
  pendingEmail = $("email").value.trim().toLowerCase();
  if (AUTH && AUTH.turnstile && !turnstileToken) {
    note("Please complete the check above the button first.");
    return;
  }
  button.disabled = true;
  note("Sending…");
  try {
    const r = await auth("start", {
      email: pendingEmail,
      invite: invite || undefined,
      turnstile: turnstileToken || undefined,
      next: course ? "/c/" + course : intakePage ? "/new" : "/",
    });
    if (r.verify_email) {
      note(r.message);
      button.textContent = "Send again";
    } else {
      note("");
      $("sent-to").textContent = r.message + (r.hint ? " " + r.hint : "");
      show("code");
      $("code").value = "";
      $("code").focus();
    }
  } catch (e) {
    note(e.message);
  } finally {
    resetTurnstile();
    button.disabled = false;
  }
};

$("code-form").onsubmit = async (ev) => {
  ev.preventDefault();
  const button = ev.target.querySelector("button");
  const code = $("code").value.replace(/\D/g, "");
  button.disabled = true;
  note("Signing in…");
  try {
    const r = await auth("verify", { email: pendingEmail, code });
    signedIn(r.email, r.token);
    note("");
    // Signed in: an invite or link page becomes the home page (its list).
    if (invite || linkSignIn) history.replaceState(null, "", "/");
    if (intakePage) { scriptsReady.then(() => Intake.start()); return; }
    start();
  } catch (e) {
    note(e.message);
  } finally {
    button.disabled = false;
  }
};

function signedIn(email, bearer) {
  store.set(signedInKey, email);
  if (bearer) store.set(bearerKey, bearer);
}

// The emailed link opens /auth/link?t=…; the page posts the token (so a mail scanner
// that fetches links doesn't use it up), gets the session cookie, and moves on.
// A failed link says so plainly and offers the email form to send a new one.
let linking = false;  // while the token is in flight, a service-worker update waits
async function finishLink() {
  const t = new URLSearchParams(location.search).get("t");
  history.replaceState(null, "", "/");  // the token is single-use; keep it out of history
  $("title").textContent = "Signing in…";
  show("none");
  note("Signing in…");
  if (!t) {
    signInView(LINK_FAILED);
    return;
  }
  linking = true;
  try {
    const r = await auth("link", { t });
    signedIn(r.email);
    history.replaceState(null, "", r.next || "/");
    location.reload();  // the page for `next`, from the shell
  } catch (e) {
    linking = false;
    signInView(e.status && e.status < 500 && e.status !== 429 ? LINK_FAILED : e.message);
  }
}
const LINK_FAILED =
  "This sign-in link has expired or was already used. Send yourself a new one below.";

$("other-email").onclick = () => { note(""); show("email"); };

$("signout").onclick = async () => {
  const bearer = store.get(bearerKey);
  store.del(bearerKey);
  store.del(signedInKey);
  store.del(adminKey);
  for (const k of Object.keys(localStorage)) {
    if (k.startsWith("comenius-view:")) store.del(k);  // cached lists are per sign-in
  }
  try {
    await fetch("/auth/signout", {
      method: "POST",
      headers: { "content-type": "application/json",
                 ...(bearer ? { authorization: "Bearer " + bearer } : {}) },
      body: "{}",
      credentials: "same-origin",
    });
  } catch (e) { /* offline: the cookie lapses on its own */ }
  location.href = "/";
};

// -- views ----------------------------------------------------------------------

function show(view) {
  $("email-form").hidden = view !== "email";
  $("code-form").hidden = view !== "code";
  $("list").hidden = view !== "list";
  $("intake").hidden = view !== "intake";
  $("admin").hidden = view !== "admin";
  $("review-open").hidden = view !== "list" || !course || !deck;
  $("retired-open").hidden = $("review-open").hidden || !retiredNotes().length;
  $("subscribe").hidden = view !== "list" || !course || !$("feed-url").value;
  $("refresh").hidden = view !== "list" || !course;
  $("settings-link").hidden = view !== "list" || !course || !canEdit;
  $("extra-box").hidden = view !== "list" || !course || !extrasState;
  $("feedback-course").hidden = view !== "list" || !course;
  const known = !!(store.get(signedInKey) || store.get(bearerKey));
  $("signout").hidden = !known || view === "email" || view === "code";
  $("feedback-open").hidden = !known || view === "email" || view === "code";
  $("admin-link").hidden = !isAdmin || view === "admin";
  const who = store.get(signedInKey);
  $("menu-who").textContent = who ? "Signed in as " + who : "";
  $("menu-who").hidden = !who || $("signout").hidden;
  $("menu").hidden = $("refresh").hidden && $("signout").hidden && $("feedback-open").hidden;
  if ($("menu").hidden) $("menu").open = false;
  $("back").hidden = !((course || intakePage || adminPage) && known);
  if (view === "email") loadTurnstile();
}

// The header's back link: a chevron and a label (hidden on the narrowest screens).
function setBack(href, label) {
  $("back").href = href;
  $("back").querySelector(".label").textContent = label;
}

// The header's ⋯ menu (Refresh, Sign out) closes on a choice, a tap outside, or Escape.
document.addEventListener("click", (ev) => {
  const menu = $("menu");
  if (menu.open && (!menu.contains(ev.target) || ev.target.closest(".menu-pop button"))) {
    menu.open = false;
  }
});
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && $("menu").open) $("menu").open = false;
});

function signInView(message) {
  $("title").textContent = invite ? "Welcome to Corvo" : "Sign in";
  document.title = "Corvo";
  $("notice").hidden = true;
  if (!AUTH || !AUTH.signin) {
    show("none");
    note(course ? "This page needs its private link (…#t=…)." : "Sign-in isn't available.");
    return;
  }
  $("email-hint").textContent = invite
    ? "You've been invited. Enter your email, and we'll send you a link and a code to sign in."
    : "We'll email you a link and a 6-digit code from login@heycorvo.com.";
  const last = store.get(signedInKey);
  if (last && !$("email").value) $("email").value = last;
  show("email");
  note(message || "");
}

// The credentials to try for this request, best first: a link token in the address,
// the app's bearer token, the session cookie (no header), then a link token remembered
// from an earlier visit.
function credentials() {
  const out = [];
  if (course && fromHash) out.push(fromHash);
  const bearer = store.get(bearerKey);
  if (bearer) out.push(bearer);
  out.push(null);  // the cookie
  if (linkToken && linkToken !== fromHash) out.push(linkToken);
  return out;
}

function failure(message, status) {
  const e = new Error(message);
  e.status = status;
  return e;
}

// GET or POST the API. With `etag`, a 304 comes back as {notModified: true}; otherwise
// {body, etag}. A network failure has status 0.
async function request(path, options = {}) {
  const tries = credentials();
  let last;
  for (const cred of tries) {
    const headers = { "content-type": "application/json" };
    if (cred) headers.authorization = "Bearer " + cred;
    if (options.etag) headers["if-none-match"] = options.etag;
    let res;
    try {
      res = await fetch(path, {
        method: options.method || "GET", body: options.body, headers, cache: "no-store",
        credentials: "same-origin", keepalive: !!options.keepalive,
      });
    } catch (e) {
      throw failure("offline", 0);
    }
    if (res.status === 304) return { notModified: true };
    const body = await res.json().catch(() => ({}));
    if (res.ok) return { body, etag: res.headers.get("etag") };
    last = failure(body.error || ("HTTP " + res.status), res.status);
    last.body = body;
    if (res.status === 401 && cred && cred === store.get(bearerKey)) store.del(bearerKey);
    if (res.status !== 401 && res.status !== 403) break;
  }
  throw last;
}

async function call(path, options) { return (await request(path, options)).body; }

function minutes(s) { return s ? Math.round(s / 60) + " min" : ""; }

// "2026-10-24" → "Oct 24" (this year) or "Oct 24, 2025", in the reader's locale.
function friendlyDate(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso || "");
  if (!m) return iso || "";
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  const opts = { month: "short", day: "numeric" };
  if (d.getFullYear() !== new Date().getFullYear()) opts.year = "numeric";
  try { return d.toLocaleDateString(undefined, opts); } catch (e) { return iso; }
}

function renderCourses(data) {
  $("title").textContent = "Your courses";
  document.title = "Corvo";
  const list = $("list");
  list.replaceChildren();
  if (data.email) store.set(signedInKey, data.email);
  isAdmin = !!data.admin;
  store.set(adminKey, isAdmin ? "1" : "");
  $("fb-notes").hidden = true;
  // Setting up a course (intake.js): carry on with one, or start one if allowed.
  const setup = (first) => {
    const li = document.createElement("li");
    li.className = "course setup";
    const a = document.createElement("a");
    a.href = "/new";
    a.textContent = data.intake ? "Continue setting up your course ›"
      : first ? "Set up your course ›" : "+ Set up another course";
    li.append(a);
    if (first && !data.intake) {
      const p = document.createElement("p");
      p.className = "meta";
      p.textContent = "A short chat to find your level and what you'd like to learn " +
        "(about ten minutes). You'll see the plan before anything starts.";
      li.append(p);
    }
    list.append(li);
  };
  if (!data.courses.length) {
    if (data.intake || data.can_start) setup(true);
    else list.innerHTML = '<li class="empty">No courses for this email yet.</li>';
    note("Signed in as " + data.email + ".");
    return;
  }
  const shown = data.courses.filter((c) => !c.hidden);
  const hidden = data.courses.filter((c) => c.hidden);
  for (const c of shown) {
    const li = document.createElement("li");
    li.className = "course";
    const row = document.createElement("div");
    row.className = "course-row";
    const a = document.createElement("a");
    a.href = "/c/" + encodeURIComponent(c.course);
    a.textContent = c.title;
    row.append(a);
    if (c.settings) {
      const gear = document.createElement("a");
      gear.className = "gear icon";
      gear.href = "/c/" + encodeURIComponent(c.course) + "/settings";
      gear.innerHTML = $("settings-link").innerHTML;  // the header's ⚙︎ icon
      gear.setAttribute("aria-label", "Settings for " + c.title);
      gear.title = "Course settings";
      row.append(gear);
    }
    const hide = document.createElement("button");
    hide.type = "button";
    hide.className = "hide icon";
    hide.innerHTML = EYE_OFF;
    hide.setAttribute("aria-label", "Hide " + c.title);
    hide.title = "Hide this course";
    hide.onclick = () => setHidden(c, true, hide);
    row.append(hide);
    li.append(row);
    list.append(li);
  }
  if (!shown.length) {
    const li = document.createElement("li");
    li.className = "empty";
    li.textContent = "All your courses are hidden.";
    list.append(li);
  }
  if (data.intake || data.can_start) setup(false);
  if (hidden.length) {
    // Hidden courses: out of the way, one tap from coming back.
    const li = document.createElement("li");
    li.className = "course hidden-courses";
    const box = document.createElement("details");
    const sum = document.createElement("summary");
    sum.textContent = "Hidden courses (" + hidden.length + ")";
    box.append(sum);
    for (const c of hidden) {
      const row = document.createElement("div");
      row.className = "course-row";
      const a = document.createElement("a");
      a.href = "/c/" + encodeURIComponent(c.course);
      a.textContent = c.title;
      const back = document.createElement("button");
      back.type = "button";
      back.className = "unhide";
      back.textContent = "Show";
      back.setAttribute("aria-label", "Show " + c.title + " in your list");
      back.onclick = () => setHidden(c, false, back);
      row.append(a, back);
      box.append(row);
    }
    li.append(box);
    list.append(li);
  }
  note("Signed in as " + data.email + ".");
}

const EYE_OFF = '<svg class="i" viewBox="0 0 24 24" aria-hidden="true"><path d="M17.94 17.94A10.07 ' +
  '10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 ' +
  '11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><path d="M1 1l22 22"/></svg>';

// Hide a course from this account's list, or show it again (POST /courses/<c>/hide).
// When everyone who has a course hides it, no new lessons are made for it.
async function setHidden(c, hidden, button) {
  if (button) button.disabled = true;
  try {
    await call("/courses/" + encodeURIComponent(c.course) + "/hide",
      { method: "POST", body: JSON.stringify({ hidden }) });
    store.del(viewKey);  // the saved list is out of date
    await start();
    note(hidden ? "Hid " + c.title + ". It's under Hidden courses at the bottom of your list."
      : c.title + " is back in your list.");
  } catch (e) {
    if (button) button.disabled = false;
    note(e.status === 0 ? "You're offline; try again when you're back online." : e.message);
  }
}

// One-tap subscribe links for the course's (private) feed.
function renderSubscribe(feed) {
  $("feed-url").value = feed || "";
  if (!feed) return;
  const bare = feed.replace(/^https?:\/\//, "");
  $("sub-apple").href = "podcast://" + bare;
  $("sub-overcast").href = "overcast://x-callback-url/add?url=" + encodeURIComponent(feed);
  $("sub-pocketcasts").href = "pktc://subscribe/" + bare;
}

$("feed-copy").onclick = async () => {
  const input = $("feed-url"), button = $("feed-copy");
  try {
    await navigator.clipboard.writeText(input.value);
  } catch (e) {
    input.select();
    document.execCommand("copy");
  }
  button.textContent = "Copied";
  setTimeout(() => { button.textContent = "Copy"; }, 1500);
};

function renderLessons(data) {
  $("notice").textContent = data.notice || "";
  $("notice").hidden = !data.notice;
  document.title = data.title;
  $("title").textContent = data.title;
  canEdit = !!data.can_edit;
  recordingsOn = data.recordings !== undefined;  // the speaking pilot is on for this account
  $("settings-link").href = "/c/" + encodeURIComponent(course) + "/settings";
  $("settings-link").hidden = !canEdit;
  renderSubscribe(data.feed);
  renderNotes(data.feedback_notes || []);
  renderExtras(canEdit ? data.extras : null);
  if (welcome && data.feed) $("subscribe").open = true;  // a course just made: subscribe first
  const list = $("list");
  list.replaceChildren();
  if (!data.lessons.length) {
    list.innerHTML = welcome
      ? '<li class="empty">Your course is set up. The first lesson takes a few minutes to ' +
        "make; follow the show above in your podcast app and it'll arrive there, and " +
        "here.</li>"
      : '<li class="empty">No lessons yet.</li>';
    return;
  }
  // Next up: the earliest lesson not yet marked Listened (the list is newest first).
  // Extras (extras.py) are on the side: never "next up".
  const nextUp = () => {
    let next = null;
    for (const x of data.lessons) if (!x.heard && !x.extra) next = x;
    return next;
  };
  const marks = new Map();  // lesson id → its <li>
  shownLessons = data.lessons;
  heardViews.clear();
  thumbViews.clear();
  markNextUp = () => {
    const next = nextUp();
    for (const [id, li] of marks) {
      const on = !!next && id === next.id;
      li.classList.toggle("next", on);
      li.querySelector(".next-tag").hidden = !on;
    }
  };
  for (const l of data.lessons) {
    const li = document.createElement("li");
    li.className = "lesson" + (l.heard ? " heard" : "") + (l.extra ? " extra" : "");
    li.innerHTML =
      '<div class="top"><div class="info"><div class="next-tag" hidden>Next up</div>' +
      '<div class="title"></div><div class="meta"></div></div>' +
      '<div class="row-actions"></div>' +
      '<button class="toggle" type="button"></button></div>';
    marks.set(l.id, li);
    li.querySelector(".title").textContent = l.title;
    if (l.audio) {
      // ▶ in the app (player.js); the podcast feed is still there for podcast apps.
      const play = el("button", "icon play");
      play.type = "button";
      play.dataset.lesson = l.id;
      play.dataset.title = l.title;
      play.setAttribute("aria-label", "Play " + l.title);
      play.innerHTML = '<svg class="i" viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5v15l12-7.5z" ' +
        'fill="currentColor" stroke="none"/></svg>';
      play.onclick = () => { if (window.Player) Player.toggle(l.id); };
      li.querySelector(".row-actions").append(play);
    }
    // 👍 / 👎: one tap saves (reactions.py); hidden until GET .../reactions says this
    // account can react (signed in, not a private link).
    const thumbs = [];
    for (const [value, face, label] of THUMBS) {
      const b = el("button", "icon thumb", face);
      b.type = "button";
      b.dataset.value = value;
      b.hidden = !reactReady;
      b.setAttribute("aria-label", label + ": " + l.title);
      b.setAttribute("aria-pressed", "false");
      b.onclick = () => tapThumb(l, value);
      li.querySelector(".row-actions").append(b);
      thumbs.push(b);
    }
    thumbViews.set(l.id, thumbs);
    paintThumbs(l.id);
    const talk = el("button", "icon", "💬");
    talk.type = "button";
    talk.setAttribute("aria-label", "Feedback on " + l.title);
    talk.title = "Feedback on this lesson";
    talk.onclick = () => openFeedback({ lesson: l });
    li.querySelector(".row-actions").append(talk);
    if (recordingsOn && !l.extra) {
      // 🎙 the speaking pilot (recordings.py): upload a Voice Memo made during the lesson
      const mic = el("button", "icon rec-open", "🎙");
      mic.type = "button";
      mic.setAttribute("aria-label", "Upload my recording for " + l.title);
      mic.title = "Upload my recording for this lesson";
      mic.onclick = () => openRecording(l);
      li.querySelector(".row-actions").append(mic);
    }
    const meta = li.querySelector(".meta");
    for (const bit of [friendlyDate(l.date), minutes(l.duration_s)]) {
      if (bit) meta.append(el("span", null, bit));
    }
    if (l.pdf) {
      const a = document.createElement("a");
      a.href = l.pdf; a.textContent = "PDF"; a.target = "_blank"; a.rel = "noreferrer";
      a.setAttribute("aria-label", "PDF of " + l.title);
      meta.append(a);
    }
    const resume = el("span", "resume");  // "Stopped at 4:12" (player.js)
    resume.hidden = true;
    meta.append(resume);
    const rep = data.replace && data.replace.lesson === l.id ? data.replace : null;
    const repText = replaceStatus(rep);
    if (repText) meta.append(el("span", "replace-tag", repText));
    if (recordingsOn) {
      const tag = recordingTag((data.recordings || {})[l.id]);
      if (tag) {
        const t = el("button", "rec-tag link", tag);
        t.type = "button";
        t.onclick = () => openRecording(l);
        meta.append(t);
      }
    }
    const button = li.querySelector(".toggle");
    const showHeard = (heard) => {
      button.textContent = heard ? "✓ Listened" : "Listened?";
      button.classList.toggle("on", heard);
      button.setAttribute("aria-pressed", heard ? "true" : "false");
      li.classList.toggle("heard", heard);
    };
    heardViews.set(l.id, showHeard);
    showHeard(l.heard);
    button.onclick = async () => {
      const heard = !l.heard;
      button.disabled = true;
      const ok = await setHeard(l.id, heard);
      // Unmarked by hand: the player doesn't mark it again by itself.
      if (ok && !heard && window.Player) Player.noAuto(l.id);
      button.disabled = false;
    };
    list.append(li);
  }
  markNextUp();
  if (window.Player && playerReady) Player.setLessons(data.lessons);
  loadReactions();
  $("pl-rec").hidden = !recordingsOn;
  const wanted = new URLSearchParams(location.hash.slice(1)).get("recording");
  if (recordingsOn && wanted && !recShownFromHash) {  // the report email's link
    recShownFromHash = true;
    const l = data.lessons.find((x) => x.id === wanted);
    if (l) openRecording(l);
  }
  // A new version being made (replace.py): look again until it's done.
  clearTimeout(replacePoll);
  const r = data.replace;
  if (r && (r.status === "queued" || r.status === "working")) replacePoll = setTimeout(start, 20000);
}

// -- recordings: the speaking pilot (recordings.py; GET/POST /courses/<c>/recordings) -----
// The learner records themselves with Voice Memos while doing a lesson (headphones on),
// then uploads the memo on the lesson's row (🎙) or from the player bar. The file goes
// straight to storage with a signed PUT; the worker transcribes it, lines it up with the
// lesson's drill pauses and scores each item. The dialog shows the status, the report,
// and the course's "flashcards vs speaking" view. Log only: nothing else changes.

let recLesson = null;       // the lesson the dialog is about
let recPoll = null;
let recShownFromHash = false;
const REC_STATES = {
  produced: "Said right", produced_with_errors: "Said with errors",
  avoided_or_other: "Said something else", silent: "Silent", unclear_audio: "Unclear audio",
  not_scored: "Not scored (alignment uncertain)",
};

function recordingTag(rows) {
  const r = rows && rows[0];
  if (!r) return "";
  if (r.status === "done" && r.counts) {
    const c = r.counts;
    return "🎙 " + c.produced + "/" + (r.scored || 0) + " said right";
  }
  return { uploading: "🎙 uploading", queued: "🎙 waiting", working: "🎙 processing…",
    failed: "🎙 failed" }[r.status] || "";
}

function recStatus(text) { $("rec-status").textContent = text || ""; }

async function openRecording(l) {
  if (!l) return;
  recLesson = l;
  $("rec-title").textContent = "Your recording: " + l.title;
  $("rec-file").value = "";
  $("rec-upload").disabled = true;
  recStatus("");
  $("rec-list").replaceChildren();
  $("rec-view").replaceChildren();
  $("menu").open = false;
  const d = $("recording");
  if (d.showModal) d.showModal(); else d.setAttribute("open", "");
  await loadRecordings();
  loadProductionView();
}

function closeRecording() {
  clearTimeout(recPoll);
  recLesson = null;
  const d = $("recording");
  if (d.close) d.close(); else d.removeAttribute("open");
}

async function loadRecordings() {
  clearTimeout(recPoll);
  const l = recLesson;
  if (!l) return;
  let r;
  try {
    r = await call("/courses/" + course + "/recordings?lesson=" + encodeURIComponent(l.id));
  } catch (e) {
    recStatus(e.status === 0 ? "You're offline." : "Couldn't load recordings: " + e.message);
    return;
  }
  if (recLesson !== l) return;
  const list = $("rec-list");
  list.replaceChildren();
  for (const rec of r.recordings) list.append(renderRecording(rec));
  if (r.recordings.some((x) => ["uploading", "queued", "working"].includes(x.status))) {
    recPoll = setTimeout(loadRecordings, 10000);
  }
}

function renderRecording(rec) {
  const box = el("div", "rec-item");
  const when = rec.created_at ? new Date(rec.created_at).toLocaleString() : "";
  box.append(el("div", "rec-head", (rec.filename || "recording") + " · " + when));
  box.append(el("p", "rec-msg", rec.message || rec.status));
  if (rec.status !== "done" || !rec.items) return box;
  const s = rec.summary || {}, q = rec.quality || {};
  const rows = rec.items;
  const group = (status, fmt) => {
    const picked = rows.filter((x) => x.status === status);
    if (!picked.length) return;
    const det = document.createElement("details");
    if (status === "produced_with_errors" || status === "avoided_or_other") det.open = true;
    det.append(el("summary", null, REC_STATES[status] + " (" + picked.length + ")"));
    const ul = document.createElement("ul");
    for (const x of picked) ul.append(el("li", null, fmt(x)));
    det.append(ul);
    box.append(det);
  };
  const said = (x) => x.heard_as || x.said || "";
  group("produced_with_errors", (x) => x.item + ". " + x.expected + " — you: " + said(x) +
    ((x.errors || []).length ? "  (" + x.errors.map((e) => e.said + " → " + e.expected).join("; ") + ")" : ""));
  group("avoided_or_other", (x) => x.item + ". " + x.expected + " — you: " + said(x));
  group("silent", (x) => x.item + ". " + x.cue + " → " + x.expected);
  group("unclear_audio", (x) => x.item + ". " + x.expected);
  group("not_scored", (x) => x.item + ". " + x.expected);
  group("produced", (x) => x.item + ". " + x.expected +
    (x.latency_s != null ? "  (" + x.latency_s.toFixed(1) + " s)" : ""));
  const facts = [];
  const sec = Object.entries(s.by_section || {}).map(([k, v]) => k + " " + v.produced + "/" + v.items);
  if (sec.length) facts.push("By section: " + sec.join(", "));
  if (s.latency_median_s != null) {
    facts.push("Answer latency: median " + s.latency_median_s.toFixed(1) + " s" +
      (s.latency_first_half_s != null && s.latency_second_half_s != null
        ? " (first half " + s.latency_first_half_s.toFixed(1) + " s, second half " +
          s.latency_second_half_s.toFixed(1) + " s)" : ""));
  }
  const pauses = Math.max(0, (q.pieces || []).length - 1);
  facts.push("Audio: " + Math.round((q.audio_s || 0) / 60) + " min, " + (q.words || 0) +
    " words recognised" + (q.snr_db != null ? ", speech " + Math.round(q.snr_db) + " dB over the noise" : "") +
    ". Alignment: " + s.scored + " of " + s.items + " items scored" +
    (pauses ? ", " + pauses + " pause(s) found" : "") +
    (q.speed && Math.abs(q.speed - 1) > 0.05 ? ", played at " + q.speed + "×" : "") +
    (s.bleed ? "; the lesson's audio is in the recording (no headphones?)" : "") + ".");
  for (const f of facts) box.append(el("p", "rec-fact", f));
  return box;
}

async function loadProductionView() {
  const box = $("rec-view");
  try {
    const r = await call("/courses/" + course + "/recordings");
    const v = r.view;
    box.replaceChildren();
    if (!v) return;
    box.append(el("h3", null, "Flashcards vs speaking"));
    box.append(el("p", "rec-fact", v.recognised + " words you recognise on flashcards; " +
      v.produced + " of them said right in a recording so far, " +
      v.not_seen_in_recordings + " not yet asked for in one."));
    if ((v.tried_not_produced || []).length) {
      box.append(el("p", "rec-fact", "Tried, not yet right: " +
        v.tried_not_produced.map((x) => x.word).join(", ")));
    }
  } catch (e) { /* the lesson's part still works */ }
}

$("rec-file").onchange = () => {
  const f = $("rec-file").files[0];
  $("rec-upload").disabled = !f;
  recStatus(f ? f.name + " · " + (f.size / 1048576).toFixed(1) + " MB" : "");
};

function putFile(url, headers, file, progress) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open("PUT", url);
    for (const [k, v] of Object.entries(headers || {})) x.setRequestHeader(k, v);
    x.upload.onprogress = (e) => { if (e.lengthComputable) progress(e.loaded / e.total); };
    x.onload = () => (x.status >= 200 && x.status < 300 ? resolve() : reject(new Error("HTTP " + x.status)));
    x.onerror = () => reject(new Error("network error"));
    x.send(file);
  });
}

$("rec-upload").onclick = async () => {
  const f = $("rec-file").files[0], l = recLesson;
  if (!f || !l) return;
  $("rec-upload").disabled = true;
  const path = "/courses/" + course + "/recordings";
  try {
    recStatus("Starting…");
    const s = await call(path, { method: "POST", body: JSON.stringify(
      { action: "start", lesson: l.id, filename: f.name, size: f.size }) });
    await putFile(s.upload.url, s.upload.headers, f,
      (p) => recStatus("Uploading… " + Math.round(p * 100) + "%"));
    await call(path, { method: "POST", body: JSON.stringify({ action: "uploaded", lesson: l.id, id: s.id }) });
    recStatus("Uploaded. Processing takes a few minutes; you'll get an email too.");
    $("rec-file").value = "";
    await loadRecordings();
    start();  // the row's tag
  } catch (e) {
    $("rec-upload").disabled = false;
    recStatus(e.status === 0 ? "You're offline; try again when you're back online."
      : "Upload failed: " + e.message);
  }
};
$("rec-close").onclick = closeRecording;
$("pl-rec").onclick = () => {
  const id = $("lesson-audio").dataset.lesson;
  openRecording(lessonById(id));
};

// -- Listened (POST /courses/<c>/heard): the row's button, and the player at 80% -------

let shownLessons = [];          // the lessons on the page, newest first
const heardViews = new Map();   // lesson id → (heard) => draw its row's button
let markNextUp = () => {};      // move "Next up" after a change
let playerReady = false;        // player.js has been set up (after the deferred scripts)

// Mark a lesson Listened (or not). True when the server has it.
async function setHeard(id, heard) {
  const l = shownLessons.find((x) => x.id === id);
  if (!l) return false;
  const show = heardViews.get(id) || (() => {});
  show(heard);
  try {
    const r = await call("/courses/" + course + "/heard",
      { method: "POST", body: JSON.stringify({ lesson: id, heard }) });
    l.heard = heard;
    markNextUp();
    const cached = readJSON(viewKey);  // keep the saved list in step
    const saved = cached && cached.data && (cached.data.lessons || []).find((x) => x.id === id);
    if (saved) { saved.heard = heard; store.set(viewKey, JSON.stringify(cached)); }
    note(r.queued ? "Thanks! A new lesson will be ready in a few minutes." : "");
    if (heard) loadDeck();  // its cards may now be in the deck
    if (window.Player && playerReady) Player.setLessons(shownLessons);
    return true;
  } catch (e) {
    show(l.heard);
    note(e.status === 0 ? "You're offline; try again when you're back online."
      : "Couldn't save that: " + e.message);
    return false;
  }
}

// The in-app player (player.js), once the deferred scripts are in.
if (course && !settingsPage) {
  scriptsReady.then(() => {
    if (typeof Player === "undefined") return;
    Player.init({
      course, call, store, setHeard,
      title: () => $("title").textContent,
      closed: () => { if (updateWaiting && !reviewing()) location.reload(); },
      painted: paintPlayerThumbs,  // the bar's 👍/👎 follow the lesson in it
      ended: lessonEnded,          // the end, or auto-Listened: "How was this one?"
    });
    playerReady = true;
    if (shownLessons.length) Player.setLessons(shownLessons);
  });
}

// -- reactions: 👍 / 👎 on a lesson (reactions.py; GET/POST /courses/<c>/reactions) -------
// On each lesson row and in the player bar. One tap saves a reaction to the whole lesson
// (the player's position too, when it's playing); tapping the same thumb again takes it
// back. A tap also opens a small sheet: chips for what it was about (the dialog, the
// drills, a voice, the pace, the grammar note), each saved as its own reaction with the
// same thumb, and an optional line of text. Only a 👎 with text reaches Alex as feedback.
// With the account's lesson_prompt flag, the sheet opens by itself as "How was this
// one?" when the player reaches the end of a lesson or marks it Listened.

const THUMBS = [["up", "👍", "Liked it"], ["down", "👎", "Didn't like it"]];
const PART_CHIPS = [["dialog", "Dialog"], ["drills", "Drills"], ["pace", "Pace"],
  ["grammar", "Grammar note"]];
const thumbViews = new Map();  // lesson id → its row's [👍, 👎]
let reactions = {};            // lesson id → {target: {value, text?}} (this account's)
let reactReady = false;        // GET .../reactions worked: this account can react
let reactLoading = null;
let lessonPrompt = false;      // the account's end-of-lesson prompt flag
let rxLesson = null;           // the lesson the sheet is about
const lessonVoices = new Map();  // lesson id → [{ref, name, role}]
const prompted = new Set();    // lessons the end-of-lesson prompt has asked about

function lessonValue(id) { const r = (reactions[id] || {}).lesson; return r ? r.value : null; }

async function loadReactions(force) {
  if (!course || (reactLoading && !force)) return reactLoading;
  reactLoading = (async () => {
    try {
      const r = await call("/courses/" + course + "/reactions");
      reactions = r.reactions || {};
      lessonPrompt = !!r.prompt;
      reactReady = true;
    } catch (e) {
      if (e.status !== 0) { reactReady = false; reactLoading = null; }
    }
    for (const id of thumbViews.keys()) paintThumbs(id);
    paintPlayerThumbs();
  })();
  return reactLoading;
}

function paintThumbs(id) {
  const value = lessonValue(id);
  for (const b of thumbViews.get(id) || []) {
    b.hidden = !reactReady;
    const on = b.dataset.value === value;
    b.classList.toggle("on", on);
    b.setAttribute("aria-pressed", on ? "true" : "false");
  }
}

function paintPlayerThumbs() {
  const id = window.Player && playerReady ? Player.current() : null;
  for (const [value] of THUMBS) {
    const b = $("pl-" + value);
    b.hidden = !reactReady || !id;
    const on = !!id && lessonValue(id) === value;
    b.classList.toggle("on", on);
    b.setAttribute("aria-pressed", on ? "true" : "false");
  }
}

// Save one reaction; the page shows it at once and puts it back if the server says no.
async function react(l, target, value, extra) {
  const mine = (reactions[l.id] = reactions[l.id] || {});
  const before = mine[target];
  if (value) mine[target] = { ...(before && before.value === value ? before : {}), value };
  else delete mine[target];
  if (extra && extra.text) mine[target].text = extra.text;
  paintThumbs(l.id); paintPlayerThumbs(); paintSheet();
  const body = { lesson: l.id, target, value: value || null, version: l.version || 1 };
  const at = playerPosition(l.id);
  if (at != null && window.Player && Player.busy()) body.position = Math.round(at);
  if (extra && "text" in extra) body.text = extra.text;
  try {
    const r = await call("/courses/" + course + "/reactions",
      { method: "POST", body: JSON.stringify(body) });
    return r.reaction;
  } catch (e) {
    if (before) mine[target] = before; else delete mine[target];
    paintThumbs(l.id); paintPlayerThumbs(); paintSheet();
    rxStatus(e.status === 0 ? "You're offline; try again when you're back online."
      : "Couldn't save that: " + e.message);
    return null;
  }
}

// A thumb on a row, in the bar or in the sheet: the same one again takes it back (and
// the chips with it); the other one switches, chips and all.
async function tapThumb(l, value) {
  const old = lessonValue(l.id);
  const next = old === value ? null : value;
  const chips = Object.keys(reactions[l.id] || {}).filter((t) => t !== "lesson");
  const saved = react(l, "lesson", next);  // drawn at once; the sheet opens without waiting
  if (next && rxLesson !== l.id) openSheet(l, false); else if (rxLesson === l.id) paintSheet();
  if (!(await saved)) return;
  for (const t of chips) await react(l, t, next);
}

function lessonById(id) { return shownLessons.find((x) => x.id === id) || null; }

async function openSheet(l, asking) {
  rxLesson = l.id;
  $("rx-title").textContent = asking ? "How was this one?" : l.title;
  $("rx-sub").textContent = asking ? l.title : "";
  $("rx-sub").hidden = !asking;
  $("rx-text").value = ((reactions[l.id] || {}).lesson || {}).text || "";
  rxStatus("");
  $("react").hidden = false;
  document.body.classList.add("has-react");
  paintSheet();
  if (!lessonVoices.has(l.id)) {
    try {
      const r = await call("/courses/" + course + "/reactions?lesson=" + encodeURIComponent(l.id));
      lessonVoices.set(l.id, r.voices || []);
      if (rxLesson === l.id) paintSheet();
    } catch (e) { /* the part chips still work */ }
  }
}

function closeSheet() {
  rxLesson = null;
  $("react").hidden = true;
  document.body.classList.remove("has-react");
}

function paintSheet() {
  if (!rxLesson) return;
  const l = lessonById(rxLesson);
  if (!l) { closeSheet(); return; }
  const value = lessonValue(l.id);
  for (const [v] of THUMBS) {
    const b = $("rx-" + v);
    b.classList.toggle("on", value === v);
    b.setAttribute("aria-pressed", value === v ? "true" : "false");
  }
  $("rx-more").hidden = !value;
  $("rx-hint").textContent = value === "down" ? "What didn't work? (optional)"
    : "What was good? (optional)";
  const chips = $("rx-chips");
  chips.replaceChildren();
  const voices = (lessonVoices.get(l.id) || []).map((v) => ["voice:" + v.ref, "Voice: " + v.name]);
  for (const [target, label] of [...PART_CHIPS, ...voices]) {
    const mine = (reactions[l.id] || {})[target];
    const on = !!mine && mine.value === value;
    const b = el("button", null, label);
    b.type = "button";
    b.dataset.target = target;
    b.setAttribute("aria-pressed", on ? "true" : "false");
    b.onclick = () => react(l, target, on ? null : value);
    chips.append(b);
  }
}

function rxStatus(text) {
  $("rx-status").textContent = text || "";
}

for (const [v] of THUMBS) {
  $("rx-" + v).onclick = () => { const l = lessonById(rxLesson); if (l) tapThumb(l, v); };
  $("pl-" + v).onclick = () => {
    const l = window.Player && playerReady ? lessonById(Player.current()) : null;
    if (l) tapThumb(l, v);
  };
}
$("rx-close").onclick = closeSheet;
$("rx-send").onclick = async () => {
  const l = lessonById(rxLesson);
  const value = l && lessonValue(l.id);
  const text = $("rx-text").value.trim();
  // Send is the way out of the sheet: the thumb (and any chips) saved on tap, so with
  // no words there is nothing more to send. It closes on success, the thanks going to
  // the page's note; on a failure it stays open with the error and the words kept.
  if (!l || !value || !text) { closeSheet(); return; }
  if ($("rx-send").disabled) return;  // already sending: one press, one save
  $("rx-send").disabled = true;
  const r = await react(l, "lesson", value, { text });
  $("rx-send").disabled = false;
  if (!r) return;
  if (rxLesson === l.id) closeSheet();
  note(value === "down" ? "Thanks! Alex reads these." : "Thanks!");
};

// The player reached the end of a lesson, or marked it Listened: ask once, if the
// account has the prompt on and hasn't reacted to it yet.
function lessonEnded(id) {
  const l = lessonById(id);
  if (!l || !lessonPrompt || !reactReady || prompted.has(id) || lessonValue(id)) return;
  if (rxLesson && rxLesson !== id) return;  // busy with another one
  prompted.add(id);
  openSheet(l, true);
}

// -- a new version of a lesson (replace.py; POST /courses/<c>/replace) -------------------
// From a lesson's 💬 form, for whoever may change the course's settings. The lesson's
// row says how it's going.

let replacePoll = null, replaceArmed = false;
const REPLACE_HINT = "Not happy with this lesson? Corvo can make a new version of it: the same " +
  "grammar and review, a new scene, made with your current settings and the latest fixes. It " +
  "takes a few minutes and takes this one's place here and in your podcast app.";

function replaceStatus(rep) {
  if (rep && (rep.status === "queued" || rep.status === "working")) return "Making a new version…";
  if (rep && rep.status === "failed") return rep.message || "Couldn't make a new version";
  if (rep && rep.status === "done") return "New version";
  return "";
}

function resetReplace(lesson) {
  replaceArmed = false;
  // An extra (extras.py) isn't a lesson to make again.
  $("fb-replace").hidden = !(lesson && canEdit && !lesson.extra);
  $("fb-replace-hint").textContent = REPLACE_HINT;
  $("fb-replace-go").hidden = false;
  $("fb-replace-go").disabled = false;
  $("fb-replace-go").textContent = "Make a new version";
}

$("fb-replace-go").onclick = async () => {
  const l = fbTarget && fbTarget.lesson;
  if (!l) return;
  const go = $("fb-replace-go");
  if (!replaceArmed) {  // a second tap: it costs a lesson
    replaceArmed = true;
    go.textContent = "Yes, replace “" + l.title + "”";
    return;
  }
  go.disabled = true;
  try {
    await call("/courses/" + course + "/replace",
      { method: "POST", body: JSON.stringify({ lesson: l.id }) });
    go.hidden = true;
    $("fb-replace-hint").textContent = "Making a new version of this lesson. It'll be here in a " +
      "few minutes, in this one's place; your podcast app gets it as a new episode.";
    start();
  } catch (e) {
    resetReplace(l);
    $("fb-replace-hint").textContent = e.status === 0
      ? "You're offline; try again when you're back online." : "Couldn't do that: " + e.message;
  }
};

// -- extra listening (extras.py; POST /courses/<c>/extra) ----------------------------------
// A drill-free story or conversation from words the learner knows, on the side of the
// lessons (they never count toward pacing). The owner's button, a few a day.

let extraArmed = false, extraPoll = null;  // extrasState: at the top (show() reads it)

function usd(x) { return "$" + (Math.round((x || 0) * 100) / 100).toFixed(2); }

function renderExtras(x) {
  extrasState = x || null;
  $("extra-box").hidden = !x;
  clearTimeout(extraPoll);
  if (!x) return;
  extraArmed = false;
  const go = $("extra-go"), hint = $("extra-hint");
  const last = x.last || {};
  const busy = last.status === "queued" || last.status === "working";
  go.disabled = busy || x.left_today <= 0;
  go.textContent = "Make an extra (about " + usd(x.estimate_usd) + ")";
  hint.textContent = busy ? "Making an extra. It'll be in the list in a few minutes."
    : x.left_today <= 0 ? "That's " + x.daily + " extras today; more tomorrow."
    : last.status === "failed" ? "The last extra didn't come out right, so nothing was published. Try again?"
    : "A short story or conversation from words you know, no drills. It doesn't hold up " +
      "your lessons. " + x.left_today + " left today.";
  if (busy) extraPoll = setTimeout(start, 30000);
}

$("extra-go").onclick = async () => {
  const x = extrasState;
  if (!x) return;
  const go = $("extra-go");
  if (!extraArmed) {  // a second tap: it costs money
    extraArmed = true;
    go.textContent = "Yes, make one (about " + usd(x.estimate_usd) + ")";
    return;
  }
  go.disabled = true;
  try {
    const r = await call("/courses/" + course + "/extra", { method: "POST", body: "{}" });
    store.del(viewKey);  // the saved list is out of date
    renderExtras(r.extras);
  } catch (e) {
    if (e.body && e.body.extras) renderExtras(e.body.extras); else renderExtras(x);
    $("extra-hint").textContent = e.status === 0
      ? "You're offline; try again when you're back online." : "Couldn't do that: " + e.message;
  }
};

function paint(data) {
  show("list");
  if (course) renderLessons(data); else renderCourses(data);
  show("list");
  if (perf.paint == null) perf.paint = performance.now();
}

// -- feedback (feedback.py; POST /feedback) ---------------------------------------------
// 💬 on a lesson row (that lesson, with an optional position), the header's 💬 (this
// course) and ⋯ → Send feedback (general) open one form. The position is filled in from
// the in-app player when it has that lesson (its <audio data-lesson="<id>">, player.js);
// otherwise it's typed. After sending, the page asks
// a few times what became of it, so an automatic settings change shows at once.

const CHIPS = [["language", "Language"], ["voices", "Voices"], ["difficulty", "Too hard / too easy"],
  ["content", "Content"], ["feature", "Feature request"], ["bug", "Bug"], ["other", "Other"]];
const notesKey = "corvo-notes-seen:" + course;

function playerPosition(lessonId) {
  for (const a of document.querySelectorAll("audio[data-lesson]")) {
    if (a.dataset.lesson === lessonId && a.currentTime > 0) return a.currentTime;
  }
  return null;
}

function mmss(s) {
  s = Math.max(0, Math.floor(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(r).padStart(2, "0");
}

let fbTarget = null, fbChip = null, fbPoll = null;
function openFeedback(target) {
  // target: {lesson} (a lesson of this course), {course: true}, or {} (general)
  fbTarget = target;
  fbChip = null;
  clearTimeout(fbPoll);
  const l = target.lesson;
  $("fb-title").textContent = l ? "Feedback on " + l.title
    : target.course ? "Feedback on " + ($("title").textContent || "this course") : "Send feedback";
  const chips = $("fb-chips");
  chips.replaceChildren();
  for (const [value, label] of CHIPS) {
    const b = el("button", null, label);
    b.type = "button";
    b.setAttribute("role", "radio");
    b.setAttribute("aria-checked", "false");
    b.onclick = () => {
      fbChip = fbChip === value ? null : value;
      for (const x of chips.children) x.setAttribute("aria-checked", String(x === b && !!fbChip));
    };
    chips.append(b);
  }
  $("fb-text").value = "";
  $("fb-text").disabled = false;
  $("fb-pos-row").hidden = !l;
  const at = l ? playerPosition(l.id) : null;
  $("fb-pos").value = at != null ? mmss(at) : "";
  $("fb-result").hidden = true;
  $("fb-send").hidden = false;
  $("fb-send").disabled = false;
  $("fb-cancel").textContent = "Cancel";
  resetReplace(l);
  $("menu").open = false;
  const d = $("feedback");
  if (d.showModal) d.showModal(); else d.setAttribute("open", "");
  $("fb-text").focus();
}
function closeFeedback() {
  clearTimeout(fbPoll);
  const d = $("feedback");
  if (d.close) d.close(); else d.removeAttribute("open");
}
$("fb-cancel").onclick = closeFeedback;
$("feedback-open").onclick = () => openFeedback({});
$("feedback-course").onclick = () => openFeedback({ course: true });
$("admin-link").onclick = () => { location.href = "/admin/feedback"; };

function fbResult(text) {
  $("fb-result").textContent = text;
  $("fb-result").hidden = false;
}

$("feedback-form").onsubmit = async (ev) => {
  ev.preventDefault();
  const text = $("fb-text").value.trim();
  if (!text) return;
  const t = fbTarget || {};
  const body = { text, chip: fbChip || undefined, page: location.pathname };
  if (course && (t.lesson || t.course)) body.course = course;
  if (t.lesson) {
    body.lesson = t.lesson.id;
    if ($("fb-pos").value.trim()) body.position = $("fb-pos").value.trim();
  }
  $("fb-send").disabled = true;
  try {
    const r = await call("/feedback", { method: "POST", body: JSON.stringify(body) });
    $("fb-text").disabled = true;
    $("fb-send").hidden = true;
    $("fb-cancel").textContent = "Close";
    fbResult(r.message);
    pollFeedback(r.id, 0);
  } catch (e) {
    $("fb-send").disabled = false;
    fbResult(e.status === 0 ? "You're offline; try again when you're back online."
      : e.status === 401 ? "Sign in first (⋯ → Sign out, then sign in), or use your course link."
      : "Couldn't send that: " + e.message);
  }
};

// The model takes a few seconds; ask up to ~45 s whether anything was changed.
function pollFeedback(id, n) {
  if (n > 15) return;
  fbPoll = setTimeout(async () => {
    try {
      const r = await call("/feedback/" + id);
      if (r.done) {
        fbResult(r.message);
        if (r.applied && r.applied.length && course) start();  // shows the note
        if (r.applied && r.applied.length && !replaceArmed && !$("fb-replace").hidden) {
          $("fb-replace-hint").textContent = "That's changed from your next lesson. Want it in " +
            "this one too? Corvo can make a new version of it with the change: the same grammar " +
            "and review, a new scene. It takes a few minutes.";
        }
        return;
      }
    } catch (e) {
      if (e.status === 401 || e.status === 404) return;  // a private link: no follow-up
    }
    pollFeedback(id, n + 1);
  }, 3000);
}

// Notes on the course page: "From your feedback, changed from your next lesson: ...".
function renderNotes(notes) {
  const box = $("fb-notes");
  const seen = new Set(readJSON(notesKey) || []);
  box.replaceChildren();
  for (const n of notes) {
    if (seen.has(n.id)) continue;
    const p = el("p", null, n.text);
    const x = el("button", null, "×");
    x.type = "button";
    x.setAttribute("aria-label", "Dismiss");
    x.onclick = () => {
      seen.add(n.id);
      store.set(notesKey, JSON.stringify([...seen].slice(-20)));
      p.remove();
      box.hidden = !box.children.length;
    };
    p.append(x);
    box.append(p);
  }
  box.hidden = !box.children.length;
}


// -- flashcards (FSRS; see review.js and the server's reviews.py) -------------------
// The deck comes from GET /courses/<c>/review (kept in localStorage, revalidated with
// its ETag). Grades are scheduled here at once and queued in localStorage, then sent to
// POST /courses/<c>/reviews whenever the network allows; the server keeps the log and
// returns the authoritative card states. So a session works offline once the deck and
// its audio have been loaded. Reviews the server has confirmed are kept a while too
// ("sent"), because a deck fetched before they reached it doesn't have them: a deck
// that arrives mid-session is used when the session ends, and without them the cards
// just answered would come back as due (Review.catchUp).

const deckKey = "comenius-deck:" + course;
const deckTagKey = "comenius-deck-etag:" + course;
const pendingKey = "comenius-pending:" + course;
const sentKey = "comenius-sent:" + course;
const clientKey = "comenius-client";
let deck = null, sched = null, current = null, shownAt = 0, revealed = false, lastShown = null;
let freshDeck = null;  // a newer deck that arrived mid-session, used when it ends
// This session's grades and retires, newest last, for Undo: {entry, before: the card's
// state before} (a grade) or {entry, was: its note's {retired, retired_at} before,
// revealed} (a retire).
let undoStack = [];
const UNDO_DEPTH = 20;

function clientId() {
  let id = store.get(clientKey);
  if (!id) { id = uuid(); store.set(clientKey, id); }
  return id;
}

function uuid() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const b = new Uint8Array(16); crypto.getRandomValues(b);
  return Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
}

function pending() { return readJSON(pendingKey) || []; }

function savePending(list) { store.set(pendingKey, JSON.stringify(list)); }

function sent() { return readJSON(sentKey) || []; }

function saveSent(list) { store.set(sentKey, JSON.stringify(list)); }

// A deck from the server: forget the confirmed reviews it already has.
function fromServer(d) { saveSent(Review.unseen(d, sent(), Date.now())); return d; }

function saveDeck() { if (deck) store.set(deckKey, JSON.stringify(deck)); }

// Saving the deck (~200 kB of JSON) is kept off the tap: the pending reviews, saved at
// once, are enough to rebuild it.
let saveTimer = null;
function saveDeckSoon() {
  if (saveTimer) return;
  saveTimer = setTimeout(() => { saveTimer = null; saveDeck(); }, 1500);
}

// Re-apply this device's reviews the deck may not have yet on top of its states.
function applyPending(cardIds) {
  Review.catchUp(sched, deck, [...sent(), ...pending()], cardIds);
}

function useDeck(d) {
  deck = d;
  sched = Review.scheduler(deck.settings);
  applyPending();
}

async function loadDeck() {
  if (!course) return;
  await scriptsReady;
  if (typeof Review === "undefined") return;
  if (!deck) {
    const saved = readJSON(deckKey);
    if (saved) { useDeck(saved); showEntry(); }
  }
  try {
    const r = await request("/courses/" + course + "/review",
      { etag: deck ? store.get(deckTagKey) : null });
    if (!r.notModified) {
      const d = { settings: r.body.settings, cards: r.body.cards };
      if (reviewing()) freshDeck = { deck: d, etag: r.etag };
      else { useDeck(fromServer(d)); saveDeck(); store.set(deckTagKey, r.etag || ""); }
    }
  } catch (e) {
    if (e.status === 401 || e.status === 403) return;
  }
  if (!deck) return;
  showEntry();
  syncReviews();
  prefetchAudio();
}

function reviewing() { return !$("review").hidden; }

function showEntry() {
  const b = $("review-open"), r = $("retired-open");
  if (!deck || !course) { b.hidden = r.hidden = true; return; }
  const n = Review.counts(deck, Date.now()).total;
  b.hidden = $("list").hidden;
  const k = retiredNotes().length;
  r.hidden = b.hidden || !k;
  r.textContent = "Retired from review (" + k + ")";
  if (!deck.cards.length) {
    b.textContent = "Flashcards: mark a lesson Listened to get its cards";
    b.className = "review-open idle"; b.disabled = true;
    return;
  }
  b.disabled = false;
  b.textContent = n ? "Review (" + n + " due)" : "Review (nothing due)";
  b.className = "review-open" + (n ? "" : " idle");
}

let syncing = false;
async function syncReviews() {
  const list = pending();
  if (syncing || !list.length || !course) return showSync();
  syncing = true;
  showSync("Saving…");
  const batch = list.slice(0, 200);
  try {
    const r = await call("/courses/" + course + "/reviews",
      { method: "POST", body: JSON.stringify({ reviews: batch }) });
    const done = new Set([...r.accepted, ...r.duplicates]);
    saveSent(Review.unseen(null, [...sent(), ...batch.filter((x) => done.has(x.id))], Date.now()));
    savePending(pending().filter((x) => !done.has(x.id)));
    if (deck) {
      const touched = new Set(Object.keys(r.states));
      for (const c of deck.cards) if (touched.has(c.id)) c.state = r.states[c.id];
      const retire = r.retire || {};
      for (const c of deck.cards) {
        if (!(c.note in retire)) continue;
        c.retired = !!retire[c.note].retired; c.retired_at = retire[c.note].at;
        touched.add(c.id);
      }
      applyPending(touched);
      saveDeckSoon();
    }
    syncing = false;
    if (pending().length) return syncReviews();
  } catch (e) {
    syncing = false;
  }
  showSync();
}

function showSync(text) {
  const n = pending().length;
  $("rv-sync").textContent = text || (n ? n + " review" + (n > 1 ? "s" : "") +
    " not saved yet; they'll be sent when you're online." : "");
}

// -- card audio ---------------------------------------------------------------------
// Clips are kept in the Cache API ("comenius-audio-v1", shared with sw.js) and played
// from blob: URLs, which start at once and work offline on iOS too. The service worker
// prefetches the next ~30 cards' clips in the background; the page makes blob URLs for
// the next few, and the next card's clip is loaded into a second player while the
// current card is shown, so a grade moves straight on.

const AUDIO_CACHE = "comenius-audio-v1";
const PREFETCH = 30;
const blobs = new Map();  // clip URL → blob: URL (or a promise of one)
let player = new Audio(), nextPlayer = new Audio();
player.preload = nextPlayer.preload = "auto";

async function clipURL(url) {
  if (!url || !("caches" in window)) return url;
  const known = blobs.get(url);
  if (known) return known;
  const made = (async () => {
    try {
      const cache = await caches.open(AUDIO_CACHE);
      let res = await cache.match(url);
      if (!res) {
        res = await fetch(url, { mode: "cors", credentials: "omit", cache: "reload" });
        if (!res.ok) throw new Error("HTTP " + res.status);
        await cache.put(url, res.clone());
      }
      const obj = URL.createObjectURL(await res.blob());
      blobs.set(url, obj);
      return obj;
    } catch (e) {
      blobs.delete(url);
      return url;  // let the network (or the service worker) have a go when it plays
    }
  })();
  blobs.set(url, made);
  return made;
}

function readyURL(url) {
  const b = blobs.get(url);
  return typeof b === "string" ? b : url;
}

function upcoming(n) { return deck ? Review.upcoming(deck, Date.now(), n) : []; }

function prefetchAudio() {
  const urls = [...new Set(upcoming(PREFETCH).map((c) => c.audio).filter(Boolean))];
  if (!urls.length) return;
  const sw = navigator.serviceWorker && navigator.serviceWorker.controller;
  if (sw) sw.postMessage({ type: "prefetch", urls });
  // Blob URLs for the first few now; with no service worker, fetch them all here.
  for (const url of sw ? urls.slice(0, 5) : urls) clipURL(url);
}

// Load the clip of the card most likely to come next into the spare player.
function preloadNext() {
  if (!current) return;
  const next = Review.next(deck, Date.now(), current.id);
  if (!next || !next.audio) return;
  clipURL(next.audio).then((src) => {
    if (nextPlayer.dataset.clip === next.audio) return;
    nextPlayer.dataset.clip = next.audio;
    nextPlayer.src = src;
    nextPlayer.load();
  });
  // ...and keep blob URLs ready a few cards further on.
  for (const c of upcoming(6)) if (c.audio) clipURL(c.audio);
}

let tapAt = 0;
function play(url) {
  if (!url) return;
  if (nextPlayer.dataset.clip === url && player.dataset.clip !== url) {
    [player, nextPlayer] = [nextPlayer, player];  // already loaded
    nextPlayer.pause();
  }
  try {
    if (player.dataset.clip !== url || !player.src) {
      player.dataset.clip = url;
      player.src = readyURL(url);
    }
    player.currentTime = 0;
  } catch (e) {}
  const started = tapAt || performance.now();
  player.onplaying = () => {
    perf.audio.push(Math.round(performance.now() - started));
    if (perf.audio.length > 50) perf.audio.shift();
    player.onplaying = null;
  };
  player.play().catch(() => {});
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

function renderCard() {
  const box = $("rv-card");
  box.replaceChildren();
  const c = current, f = c.fields, t = c.template;
  const target = c.kind === "vocab" ? f.word : f.text;
  const meaning = c.kind === "vocab" ? f.meaning : f.translation;
  const audioButton = () => {
    const b = el("button", "play", "🔊");
    b.type = "button"; b.setAttribute("aria-label", "Play again");
    b.onclick = () => { tapAt = performance.now(); play(c.audio); };
    return c.audio ? b : el("span");
  };
  const meta = () => el("div", "meta", [f.form, f.pos].filter(Boolean).join(" · "));
  // Fronts, as in the Anki templates (anki.py).
  if (t === "recognition") box.append(el("div", "target", target), audioButton());
  else if (t === "listening") box.append(audioButton(), el("div", "ask", "Listen. What does it mean?"));
  else box.append(el("div", "meaning", meaning),
    el("div", "ask", t === "speaking" ? "Say it out loud." : "What's the word?"));
  if (!revealed) return;
  box.append(el("hr"));
  if (t === "recognition") {
    if (f.pinyin) box.append(el("div", "pinyin", f.pinyin));
    box.append(el("div", "meaning", meaning), meta());
  } else if (t === "listening") {
    box.append(el("div", "target", target));
    if (f.pinyin) box.append(el("div", "pinyin", f.pinyin));
    box.append(el("div", "meaning", meaning));
  } else {
    box.append(el("div", "target", target));
    if (f.pinyin) box.append(el("div", "pinyin", f.pinyin));
    box.append(audioButton());
    if (c.kind === "vocab") box.append(meta());
  }
  // Routine acts (formulas.py): the act's other accepted forms and the one-line note.
  if (f.also) {
    const speak = t === "speaking" || t === "production";
    box.append(el("div", "meta also", (speak ? "Also accepted: " : "Also: ") + f.also));
    if (speak) box.append(el("div", "meta", "Saying an accepted form counts as correct."));
  }
  if (f.formula_note) box.append(el("div", "meta", f.formula_note));
}

function renderControls() {
  const bar = $("rv-controls");
  bar.replaceChildren();
  if (!current) return;
  if (!revealed) {
    const b = el("button", "show");
    b.type = "button";
    b.append("Show answer", el("small", "kbd", "space"));
    b.onclick = reveal;
    bar.append(b);
    return;
  }
  const next = Review.preview(Review.forCard(sched, current), current.state, Date.now());
  ["Again", "Hard", "Good", "Easy"].forEach((name, i) => {
    const g = i + 1;
    const b = el("button", "g" + g);
    b.type = "button";
    b.append(name, el("small", null, Review.label(next[g])), el("small", "kbd", String(g)));
    b.onclick = () => grade(g);
    bar.append(b);
  });
}

function renderCounts() {
  const k = Review.counts(deck, Date.now());
  const box = $("rv-counts");
  box.replaceChildren(el("span", "n", k.fresh + " new"), " · ",
    el("span", "l", k.learning + " learning"), " · ", el("span", "d", k.due + " due"));
}

function showNext() {
  const now = Date.now();
  current = Review.next(deck, now, lastShown) || Review.next(deck, now, null);
  revealed = false;
  renderCounts();
  renderUndo();
  renderRetire();
  $("rv-note").textContent = "";
  if (!current) {
    $("rv-card").replaceChildren(el("div", "target", "All done for now"),
      el("div", "meta", "Come back later for more."));
    renderControls();
    return;
  }
  lastShown = current.id;
  shownAt = now;
  renderCard();
  renderControls();
  if (current.template === "recognition" || current.template === "listening") play(current.audio);
  preloadNext();
}

function reveal() {
  if (!current || revealed) return;
  tapAt = performance.now();
  revealed = true;
  renderCard();
  renderControls();
  renderRetire();
  if (current.template === "production" || current.template === "speaking") play(current.audio);
}

function grade(g) {
  if (!current || !revealed) return;
  tapAt = performance.now();
  const now = Date.now();
  const entry = { id: uuid(), card: current.id, grade: g, at: now,
                  elapsed_ms: Math.min(now - shownAt, 60000), client: clientId() };
  undoStack.push({ entry, before: current.state ? JSON.parse(JSON.stringify(current.state)) : null });
  if (undoStack.length > UNDO_DEPTH) undoStack.shift();
  current.state = Review.review(Review.forCard(sched, current), current.state, g, now);
  savePending([...pending(), entry]);
  showNext();  // synchronously, so the next card's audio may play (iOS needs a tap)
  perf.grade.push(Math.round((performance.now() - tapAt) * 10) / 10);
  if (perf.grade.length > 50) perf.grade.shift();
  saveDeckSoon();
  setTimeout(syncReviews, 0);
}

// Retire the card's word or sentence (feedback 20261109-161916-9ec643: "too easy, like
// mamá"): a retire line for its note (reviews.py), so none of its cards come up again
// until it's brought back from "Retired from review" on the course page. Undo takes it
// back like a grade.
function retire() {
  if (!current || !deck) return;
  tapAt = performance.now();
  const now = Date.now();
  const card = current;
  const entry = { id: uuid(), card: card.id, retire: true, at: now, client: clientId() };
  undoStack.push({ entry, was: { retired: !!card.retired, retired_at: card.retired_at == null ? null : card.retired_at },
                   revealed });
  if (undoStack.length > UNDO_DEPTH) undoStack.shift();
  setRetired(card.note, true, now);
  savePending([...pending(), entry]);
  showNext();
  $("rv-note").textContent = "Retired “" + cardText(card).target + "”. Undo brings it back.";
  saveDeckSoon();
  setTimeout(syncReviews, 0);
}

function setRetired(note, retired, at) {
  for (const c of deck.cards) if (c.note === note) { c.retired = retired; c.retired_at = at; }
}

function cardText(c) {
  const f = c.fields;
  return c.kind === "vocab" ? { target: f.word, meaning: f.meaning }
    : { target: f.text, meaning: f.translation };
}

// The retire button under every card; on a card the learner clearly knows (Easy the last
// few times in a row, or a very long stability: Review.suggestRetire) it's offered
// outright, "Retire this? You know it", once the answer is up. Never done for them.
function renderRetire() {
  const b = $("rv-retire");
  b.hidden = !current;
  if (!current) return;
  const suggest = revealed && Review.suggestRetire(deck.settings, current.state);
  b.classList.toggle("suggest", suggest);
  b.textContent = suggest ? "Retire this? You know it"
    : current.kind === "vocab" ? "Retire this word" : "Retire this sentence";
}

// Take the last grade (a mis-tap) or retire back: a graded card goes back to its state
// before it and is shown again, answer up, to grade afresh; a retired one comes back as
// it was shown. One not sent yet is just dropped from the queue; one the server may have
// is taken back with an undo entry (reviews.py), which also lets catchUp put the card
// back if a deck from the server still has it.
function undo() {
  const last = undoStack.pop();
  if (!last || !deck) return renderUndo();
  tapAt = performance.now();
  const { entry, before, was } = last;
  const queued = pending();
  const unsent = !syncing && queued.some((x) => x.id === entry.id);
  const rest = queued.filter((x) => x.id !== entry.id);
  if (!unsent) {
    const line = { id: uuid(), undo: entry.id, card: entry.card, at: Date.now(), client: clientId(),
                   undone_at: entry.at };
    if (was) line.was = was; else line.before = before;
    rest.push(line);
  }
  savePending(rest);
  const card = deck.cards.find((c) => c.id === entry.card);
  if (!card) { showNext(); return; }
  if (was) setRetired(card.note, was.retired, was.retired_at);
  else card.state = before ? JSON.parse(JSON.stringify(before)) : null;
  current = card;
  revealed = was ? last.revealed : true;
  lastShown = card.id;
  shownAt = Date.now();
  $("rv-note").textContent = "";
  renderCounts();
  renderCard();
  renderControls();
  renderUndo();
  renderRetire();
  if (was && !revealed && (card.template === "recognition" || card.template === "listening")) play(card.audio);
  preloadNext();
  saveDeckSoon();
  setTimeout(syncReviews, 0);
}

function renderUndo() { $("rv-undo").hidden = !undoStack.length; }

// "Retired from review": the retired words and sentences, newest first, each with Bring
// back (a retire: false line). The list stays put while open, so a mis-tap can be
// retired again from it.
function retiredNotes() {
  if (!deck) return [];
  const notes = new Map();
  for (const c of deck.cards) {
    if (!c.retired) continue;
    if (!notes.has(c.note) || c.ord < notes.get(c.note).ord) notes.set(c.note, c);
  }
  return [...notes.values()].sort((a, b) => (b.retired_at || 0) - (a.retired_at || 0));
}

function openRetired() {
  const list = $("retired-list");
  list.replaceChildren();
  for (const c of retiredNotes()) {
    const t = cardText(c), li = el("li"), what = el("div", "what", t.target);
    what.append(el("small", null, t.meaning));
    const b = el("button", null, "Bring back");
    b.type = "button";
    b.onclick = () => {
      const back = b.textContent === "Bring back";
      setRetiredFromList(c, !back);
      b.textContent = back ? "Retire again" : "Bring back";
    };
    li.append(what, b);
    list.append(li);
  }
  const d = $("retired");
  if (d.showModal) d.showModal(); else d.setAttribute("open", "");
}

function setRetiredFromList(card, retired) {
  if (!deck) return;
  const now = Date.now();
  setRetired(card.note, retired, now);
  savePending([...pending(), { id: uuid(), card: card.id, retire: retired, at: now, client: clientId() }]);
  saveDeckSoon();
  setTimeout(syncReviews, 0);
}

function closeRetired() {
  const d = $("retired");
  if (d.close) d.close(); else d.removeAttribute("open");
  showEntry();
  prefetchAudio();
}

function openReview() {
  if (!deck) return;
  if (window.Player && playerReady) Player.pause();  // one thing at a time in your ears
  document.body.classList.add("reviewing");
  $("review").hidden = false;
  lastShown = null;
  undoStack = [];
  showSync();
  tapAt = performance.now();
  showNext();
}

function closeReview() {
  player.pause();
  document.body.classList.remove("reviewing");
  $("review").hidden = true;
  current = null;
  saveDeck();
  if (freshDeck) {
    useDeck(fromServer(freshDeck.deck));  // plus the session's reviews (catchUp)
    saveDeck();
    store.set(deckTagKey, freshDeck.etag || "");
    freshDeck = null;
  }
  if (updateWaiting) { location.reload(); return; }
  showEntry();
  loadDeck();  // revalidate against the server's copy (and prefetch audio)
}

$("review-open").onclick = openReview;
$("rv-done").onclick = closeReview;
$("rv-undo").onclick = undo;
$("rv-retire").onclick = retire;
$("retired-open").onclick = openRetired;
$("retired-close").onclick = closeRetired;
$("retired").addEventListener("close", showEntry);
document.addEventListener("keydown", (ev) => {
  if ($("review").hidden) return;
  if ((ev.metaKey || ev.ctrlKey) && !ev.shiftKey && ev.key.toLowerCase() === "z") {
    ev.preventDefault(); undo(); return;
  }
  if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
  if (ev.key === " " || ev.key === "Enter") { ev.preventDefault(); revealed ? grade(3) : reveal(); }
  else if (/^[1-4]$/.test(ev.key)) { ev.preventDefault(); revealed ? grade(Number(ev.key)) : reveal(); }
  else if (ev.key === "u" || ev.key === "z" || ev.key === "Backspace") { ev.preventDefault(); undo(); }
  else if (ev.key === "x") { ev.preventDefault(); retire(); }
  else if (ev.key === "r" || ev.key === "p") {
    ev.preventDefault();
    if (current) { tapAt = performance.now(); play(current.audio); }
  }
  else if (ev.key === "Escape") closeReview();
});
window.addEventListener("online", syncReviews);
window.addEventListener("pagehide", saveDeck);
setInterval(() => { if (pending().length) syncReviews(); }, 30000);

// -- loading: the saved copy first, then the server's (stale-while-revalidate) ---------

let painted = false;
async function start() {
  const path = course ? "/courses/" + course + "/lessons" : "/me";
  const saved = readJSON(viewKey);
  if (saved && !painted) { paint(saved.data); painted = true; }
  if (course) loadDeck();
  try {
    const r = await request(path, { etag: saved && painted ? saved.etag : null });
    if (!r.notModified) {
      store.set(viewKey, JSON.stringify({ etag: r.etag, data: r.body, at: Date.now() }));
      paint(r.body);
      painted = true;
    }
    if (/^(Offline|Couldn't refresh)/.test($("note").textContent)) note("");
  } catch (e) {
    if (e.status === 401 || e.status === 403) {
      store.del(viewKey);
      painted = false;
      $("list").replaceChildren();
      if (e.status === 401) signInView();
      else signInView(e.message + ". Sign in with another email?");
    } else if (painted) {
      note(e.status === 0 ? "Offline: showing the list from your last visit." : "Couldn't refresh: " + e.message);
    } else {
      show("list");
      note(e.status === 0 ? "You're offline, and this page hasn't been loaded here before."
        : "Couldn't load: " + e.message);
    }
  }
}

$("refresh").onclick = () => { note(""); start(); };
function playerBusy() { return !!(window.Player && playerReady && Player.busy()); }
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    saveDeck();
    if (updateWaiting && !reviewing() && !playerBusy() && !linking) location.reload();
    return;
  }
  if (!$("review").hidden) { syncReviews(); return; }
  if (!$("list").hidden) start();
});

// -- the service worker (sw.js): offline shell and audio --------------------------------

let updateWaiting = false;
if ("serviceWorker" in navigator) {
  const hadController = !!navigator.serviceWorker.controller;
  navigator.serviceWorker.addEventListener("controllerchange", () => {
    if (!hadController) { prefetchAudio(); return; }  // first install: nothing stale
    // A deploy: move onto the new shell now, or when the review session ends (or the
    // lesson playing is paused and the app put away, or the player closed).
    if (reviewing() || linking || playerBusy()) updateWaiting = true; else location.reload();
  });
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

// The emailed link (/auth/link?t=…) signs in first; /new sets up a course (intake.js);
// every other page loads its list.
if (linkSignIn) finishLink();
else if (intakePage) scriptsReady.then(() => Intake.start());
else if (settingsPage) scriptsReady.then(() => Intake.settings(course));
else if (adminPage) scriptsReady.then(() => Admin.start(parts[2] || null));
else start();
