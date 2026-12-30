"""Flashcard sessions in the lesson page (app.js + review.js), run in node with a stub DOM.

Regression (learner feedback 20261107-011131-d720dd, iPhone home-screen app): cards
answered in a session came back as due after stopping partway. The review log showed it:
8 cards graded at 14:07 were shown and graded again, in the same order, at 17:42.

How: the page draws the deck it saved last time and fetches the server's copy at the
same time. If that copy arrives while a session is open, the page keeps it aside and
switches to it when the session ends. But it was fetched before the session's reviews
reached the server, and those reviews were no longer queued (the server had confirmed
them), so nothing put them back: the cards just answered were due again. The same
happens if a GET reads the state just before a POST lands. Now the page keeps the
reviews the server has confirmed for a while and re-applies them (Review.catchUp) to
any deck that doesn't have them yet.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from corvo import srs

WEB = Path(__file__).resolve().parents[1] / "src" / "corvo" / "data" / "web"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")

# A minimal browser (as in test_signin_page.py) plus a fake server: GET .../review can be
# held and answered with the state from before the session; POST .../reviews applies
# the reviews and returns the cards' new state.
HARNESS = r"""
const fs = require("fs");
const [web, settingsJSON, scenario] = process.argv.slice(1);
const settings = JSON.parse(settingsJSON);
const out = { calls: [], button: [] };

function stub(id) {
  const fn = function () { return stub(); };
  const el = new Proxy(fn, {
    get(t, k) {
      if (k in t.props) return t.props[k];
      if (k === Symbol.toPrimitive) return () => "";
      if (k === "style" || k === "dataset" || k === "classList") return stub();
      if (k === "then") return undefined;
      return stub();
    },
    set(t, k, v) {
      t.props[k] = v;
      if (id === "review-open" && k === "textContent") out.button.push(v);
      return true;
    },
    apply() { return stub(); },
  });
  fn.props = { value: "", textContent: "", hidden: true };
  return el;
}
const els = {};
const url = new URL("https://heycorvo.com/c/x");
global.window = global;
global.AUTH = { signin: true, turnstile: null };
global.location = { href: url.href, pathname: url.pathname, search: "", hash: "",
                    origin: url.origin, reload() {} };
global.history = { replaceState() {} };
const mem = {};
global.localStorage = {
  getItem: (k) => (k in mem ? mem[k] : null), setItem: (k, v) => { mem[k] = String(v); },
  removeItem: (k) => { delete mem[k]; },
};
Object.defineProperty(global, "navigator", { value: { onLine: true }, configurable: true });
const listeners = {};
global.document = {
  getElementById: (id) => (els[id] ||= stub(id)),
  querySelector: () => null, querySelectorAll: () => [], createElement: () => stub(),
  addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
  hidden: false, title: "", body: stub("body"),
};
global.addEventListener = () => {};
global.setInterval = () => 0;
global.Audio = function () { return stub(); };

// -- the deck: three review cards, all due today --------------------------------------
global.Review = require(web + "/review.js");
const R = global.Review;
const f = R.scheduler(settings);
const NOW = Date.now();
const cards = ["a", "b", "c"].map((n) => {
  const state = R.review(f, null, 4, NOW - 60 * 86400000);
  state.due = NOW - 86400000;
  return { id: n + "/0", note: n, ord: 0, kind: "vocab", template: "recognition",
           lesson: "es-0001", fields: { word: n, meaning: n }, audio: null, state };
});
const before = () => ({ settings, cards: JSON.parse(JSON.stringify(cards)) });
if (scenario.startsWith("retire")) {
  // Word a's production card too, due as well: retiring a/0 retires the whole note.
  const state = R.review(f, null, 4, NOW - 60 * 86400000);
  state.due = NOW - 86400000;
  cards.push({ id: "a/1", note: "a", ord: 1, kind: "vocab", template: "production",
               lesson: "es-0001", fields: { word: "a", meaning: "a" }, audio: null, state });
}
for (const c of cards) { c.retired = false; c.retired_at = null; }
if (scenario === "suggest") {
  // a: Easy three times running; b: remembered for over a year; c: Easy twice only.
  cards[0].state.easy_run = 3;
  cards[1].state.easy_run = 0; cards[1].state.stability = 400;
  cards[2].state.easy_run = 2;
}
const server = before();  // the server's current state
const initial = Object.fromEntries(before().cards.map((c) => [c.id, c.state]));
const serverLog = [];  // what POST .../reviews has stored
let offline = false;  // POST .../reviews fails, as with no network
mem["comenius-deck:x"] = JSON.stringify(before());
mem["comenius-deck-etag:x"] = '"old"';

let held = [];  // GET .../review replies waiting to be released
let stale = before();  // what a held GET read
let tag = 0;
global.fetch = async (u, opts = {}) => {
  const path = new URL(u, url).pathname;
  const method = opts.method || "GET";
  const body = opts.body ? JSON.parse(opts.body) : null;
  out.calls.push(method + " " + path);
  const reply = (status, data, etag) => ({
    ok: status < 400, status, headers: { get: (h) => (h === "etag" ? etag || null : null) },
    json: async () => data,
  });
  if (path === "/courses/x/review") {
    const copy = JSON.parse(JSON.stringify(stale));  // read now, before later POSTs
    return new Promise((resolve) => held.push(() => resolve(reply(200, copy, '"v' + ++tag + '"'))));
  }
  if (path === "/courses/x/reviews") {
    if (offline) throw new TypeError("Load failed");
    // As reviews.sync: each id once, then the touched cards replayed from the log,
    // leaving out undo lines and the reviews they undo.
    const seen = new Set(serverLog.map((x) => x.id));
    const accepted = [], duplicates = [];
    for (const r of body.reviews) {
      if (seen.has(r.id)) { duplicates.push(r.id); continue; }
      const { before: _b, undone_at: _u, was: _w, ...line } = r;  // the server keeps its fields
      serverLog.push(line); seen.add(r.id); accepted.push(r.id);
    }
    const undone = new Set(serverLog.filter((x) => x.undo).map((x) => x.undo));
    const states = {}, retire = {};
    for (const id of new Set(body.reviews.map((r) => r.card))) {
      let s = JSON.parse(JSON.stringify(initial[id]));
      const log = serverLog.filter((x) => x.card === id && !x.undo && x.retire == null &&
                                   !undone.has(x.id));
      for (const r of log.sort((a, b) => a.at - b.at)) s = R.review(f, s, r.grade, r.at);
      server.cards.find((x) => x.id === id).state = s;
      states[id] = s;
      // As reviews.retirements: the note's latest retire line not undone.
      const note = id.split("/")[0];
      const lines = serverLog.filter((x) => x.retire != null && !undone.has(x.id) &&
                                     x.card.split("/")[0] === note).sort((a, b) => a.at - b.at);
      const last = lines[lines.length - 1];
      retire[note] = last ? { retired: last.retire, at: last.at } : { retired: false, at: null };
      for (const c of server.cards) {
        if (c.note === note) { c.retired = retire[note].retired; c.retired_at = retire[note].at; }
      }
    }
    return reply(200, { accepted, duplicates, states, retire });
  }
  return reply(304, {});  // the lesson list: unchanged
};
const tick = () => new Promise((r) => setTimeout(r, 5));
const release = async () => {
  await tick(); const h = held; held = []; h.forEach((go) => go()); await tick();
};
const key = (k) => listeners.keydown.forEach((fn) => fn({ key: k, preventDefault() {} }));

eval(fs.readFileSync(web + "/app.js", "utf8") +
     "\nglobal.page = { get deck() { return deck; }, get current() { return current; },\n" +
     "  get revealed() { return revealed; }, sync: () => syncReviews(),\n" +
     "  bringBack: (id) =>\n" +
     "    setRetiredFromList(deck.cards.find((c) => c.id === id), false) };");

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const stateOf = (d, id) => d.cards.find((c) => c.id === id).state;
const queued = () => JSON.parse(mem["comenius-pending:x"] || "[]");

// Undo (learner feedback 20261107-164849-a2abe4): a mis-tapped grade is taken back.
async function undoFlow() {
  listeners.DOMContentLoaded.forEach((fn) => fn());
  await tick();
  await release();  // the server's copy, before the session
  els["review-open"].onclick();
  out.undoBefore = els["rv-undo"].hidden;  // nothing to undo yet
  const first = page.current.id;
  if (scenario === "undo-unsent") offline = true;
  key(" "); key("1"); await tick();  // a mis-tap: Again
  out.moved = page.current.id !== first;
  out.undoShown = !els["rv-undo"].hidden;
  if (scenario === "undo-stale") { offline = true; stale = JSON.parse(JSON.stringify(server)); }
  key("u");
  out.queued = queued().map((r) => (r.undo ? "undo" : "grade"));
  await tick();
  out.back = page.current.id === first && page.revealed;
  out.restored = same(stateOf(page.deck, first), initial[first]);
  out.undoAfter = els["rv-undo"].hidden;  // the one grade there was is taken back
  if (scenario === "undo-stale") {
    // A deck from the server that has the grade but not the undo: stop, and it arrives.
    els["rv-done"].onclick();
    await release();
    out.staleFixed = same(stateOf(page.deck, first), initial[first]);
    out.serverHasGrade = !same(stateOf(server, first), initial[first]);
    offline = false;
    await page.sync(); await tick();
    out.serverFixed = same(stateOf(server, first), initial[first]);
    process.stdout.write(JSON.stringify(out));
    return;
  }
  const t0 = Date.now();
  key("3"); await tick();  // graded afresh: Good
  offline = false;
  await page.sync(); await tick();
  out.pending = queued().length;
  out.log = serverLog.map((r) => (r.undo ? "undo" : "g" + r.grade));
  const g = serverLog.filter((r) => !r.undo && r.grade === 3)[0];
  const fresh = g && R.review(f, initial[first], 3, g.at);
  out.serverGood = !!g && g.at >= t0 && same(stateOf(server, first), fresh);
  out.local = same(stateOf(page.deck, first), stateOf(server, first));
  process.stdout.write(JSON.stringify(out));
}

// Retire (learner feedback 20261109-161916-9ec643): a too-easy word stops coming up.
async function retireFlow() {
  const retiredOf = (d) => d.cards.filter((c) => c.retired).map((c) => c.id).sort();
  listeners.DOMContentLoaded.forEach((fn) => fn());
  await tick();
  await release();  // the server's copy, before the session
  els["review-open"].onclick();
  out.first = page.current.id;
  out.retireLabel = els["rv-retire"].textContent;
  out.dueBefore = R.counts(page.deck, Date.now()).due;
  if (scenario === "retire-offline") offline = true;
  key("x"); await tick();  // before even showing the answer
  out.afterRetire = page.current.note;
  out.note = els["rv-note"].textContent;
  out.retired = retiredOf(page.deck);
  out.dueAfter = R.counts(page.deck, Date.now()).due;
  out.undoShown = !els["rv-undo"].hidden;
  const kind = (r) => (r.undo ? "undo" : r.retire != null ? "retire:" + r.retire : "g" + r.grade);
  key("u");
  out.queuedAfterUndo = queued().map(kind);
  await tick();
  out.back = page.current.id === out.first && !page.revealed;
  out.retiredAfterUndo = retiredOf(page.deck);
  key("x"); await tick();  // retired for good
  key(" "); key("3"); await tick();  // the next card, graded
  // The deck from the server arrives without the retire (read before it landed).
  stale = before();
  els["rv-done"].onclick();
  await release();
  out.retiredAfterStale = retiredOf(page.deck);
  out.button = els["review-open"].textContent;
  out.retiredButton = els["retired-open"].textContent;
  out.retiredButtonShown = !els["retired-open"].hidden;
  offline = false;
  await page.sync(); await tick();
  out.serverRetired = retiredOf(server);
  out.log = serverLog.map(kind);
  // Brought back from "Retired from review".
  page.bringBack("a/1");
  await tick(); await page.sync(); await tick();
  out.retiredAfterBack = retiredOf(page.deck);
  out.serverAfterBack = retiredOf(server);
  out.dueAfterBack = R.counts(page.deck, Date.now()).due;
  out.pending = queued().length;
  process.stdout.write(JSON.stringify(out));
}

// "Retire this? You know it": offered on a card the learner clearly knows, once its
// answer is up; one tap retires it (Undo takes it back); nothing is retired unasked.
async function suggestFlow() {
  const label = () => els["rv-retire"].textContent;
  const kind = (r) => (r.undo ? "undo" : r.retire != null ? "retire:" + r.retire : "g" + r.grade);
  listeners.DOMContentLoaded.forEach((fn) => fn());
  await tick();
  await release();
  els["review-open"].onclick();
  out.seen = [];
  out.seen.push([page.current.id, label()]);
  key(" "); out.seen.push([page.current.id, label()]);
  key("4"); await tick();  // a: Easy again; not retired for it
  out.seen.push([page.current.id, label()]);
  key(" "); out.seen.push([page.current.id, label()]);
  key("x"); await tick();  // b: the learner takes the offer
  out.retired = page.deck.cards.filter((c) => c.retired).map((c) => c.id);
  key("u"); await tick();  // and changes their mind
  out.afterUndo = page.deck.cards.filter((c) => c.retired).map((c) => c.id);
  out.back = [page.current.id, page.revealed, label()];
  key("3"); await tick();
  key(" "); out.seen.push([page.current.id, label()]);  // c: Easy only twice
  key("3"); await tick();
  await page.sync(); await tick();
  out.log = serverLog.map(kind);
  process.stdout.write(JSON.stringify(out));
}

(async () => {
  if (scenario === "suggest") return suggestFlow();
  if (scenario.startsWith("undo")) return undoFlow();
  if (scenario.startsWith("retire")) return retireFlow();
  listeners.DOMContentLoaded.forEach((fn) => fn());
  await tick();  // the saved deck is drawn; the GET is in flight
  els["review-open"].onclick();  // the learner opens a session before it's back
  await release();  // the server's copy arrives mid-session: kept for the session's end
  key(" "); key("3"); await tick();  // two cards answered (and confirmed by the server)
  key(" "); key("4"); await tick();
  if (scenario === "race") stale = before();  // a GET that read the state before the POSTs
  else stale = JSON.parse(JSON.stringify(server));
  els["rv-done"].onclick();  // stop partway
  out.afterStop = R.counts(page.deck, Date.now());
  await release();  // the GET the end of the session makes
  out.settled = R.counts(page.deck, Date.now());
  out.saved = R.counts(JSON.parse(mem["comenius-deck:x"]), Date.now());
  out.sent = JSON.parse(mem["comenius-sent:x"] || "[]").length;
  out.pending = JSON.parse(mem["comenius-pending:x"] || "[]").length;
  // Reopening shows the card not yet answered, not the two that were.
  els["review-open"].onclick();
  out.next = page.current && page.current.id;
  process.stdout.write(JSON.stringify(out));
})().catch((e) => { console.error(e); process.exit(1); });
"""


def run(scenario: str) -> dict:
    settings = {
        "fsrs": srs.Settings().to_json(),
        "new_per_day": 10,
        "day_starts_at": 4,
        "retire_suggest": {"easy_run": 3, "stability": 365.0},
    }
    proc = subprocess.run(
        ["node", "-e", HARNESS, str(WEB), json.dumps(settings), scenario],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@needs_node
def test_a_known_card_offers_retiring_but_never_retires_itself():
    out = run("suggest")
    offer, word = "Retire this? You know it", "Retire this word"
    # Offered once the answer is up, on a (Easy x3) and b (stability > a year); not on c.
    assert out["seen"] == [
        ["a/0", word],
        ["a/0", offer],
        ["b/0", word],
        ["b/0", offer],
        ["c/0", word],
    ], out
    # One tap retires b, with Undo; a, graded Easy once more, stays.
    assert out["retired"] == ["b/0"] and out["afterUndo"] == [], out
    assert out["back"] == ["b/0", True, offer], out
    assert out["log"] == ["g4", "retire:true", "undo", "g3", "g3"], out


@needs_node
@pytest.mark.parametrize("scenario", ["fresh", "race"])
def test_answered_cards_stay_answered_after_stopping_partway(scenario):
    out = run(scenario)
    assert out["calls"].count("POST /courses/x/reviews") == 2
    assert out["pending"] == 0  # both reviews were confirmed
    # The deck fetched mid-session lacks the two reviews; they're put back.
    assert out["afterStop"]["due"] == 1, out
    assert out["settled"]["due"] == 1 and out["saved"]["due"] == 1
    assert out["button"][-1] == "Review (1 due)"
    assert out["next"] == "c/0"
    # Confirmed reviews are forgotten once a deck from the server has them.
    assert out["sent"] == (2 if scenario == "race" else 0)


@needs_node
@pytest.mark.parametrize("scenario", ["undo-sent", "undo-unsent"])
def test_undo_takes_the_last_grade_back(scenario):
    out = run(scenario)
    assert out["undoBefore"] is True and out["moved"] and out["undoShown"], out
    # Back on the card just graded, answer up, in its state from before the grade.
    assert out["back"] and out["restored"] and out["undoAfter"] is True, out
    # A grade the server has is taken back with an undo line; one not sent is dropped.
    assert out["queued"] == (["undo"] if scenario == "undo-sent" else []), out
    assert out["log"] == (["g1", "undo", "g3"] if scenario == "undo-sent" else ["g3"]), out
    # The fresh grade counts, from the card's state before the mis-tap.
    assert out["pending"] == 0 and out["serverGood"] and out["local"], out


@needs_node
def test_undo_survives_a_deck_that_still_has_the_grade():
    out = run("undo-stale")
    assert out["queued"] == ["undo"] and out["restored"], out
    assert out["serverHasGrade"] and out["staleFixed"], out  # catchUp put the card back
    assert out["serverFixed"], out  # and once online, the server drops the grade too


@needs_node
@pytest.mark.parametrize("scenario", ["retire", "retire-offline"])
def test_retire_stops_a_word_coming_up_until_brought_back(scenario):
    out = run(scenario)
    assert out["first"] == "a/0" and out["retireLabel"] == "Retire this word", out
    # Both of a's cards go, before the answer was even shown; the session moves on.
    assert out["retired"] == ["a/0", "a/1"] and out["afterRetire"] != "a", out
    assert out["dueBefore"] == 4 and out["dueAfter"] == 2, out
    assert out["note"].startswith("Retired “a”") and out["undoShown"], out
    # Undo brings it back as it was shown; a sent retire is taken back with an undo line.
    assert out["back"] and out["retiredAfterUndo"] == [], out
    assert out["queuedAfterUndo"] == (["undo"] if scenario == "retire" else []), out
    # A deck from the server without the retire (yet) doesn't bring the word back.
    assert out["retiredAfterStale"] == ["a/0", "a/1"], out
    assert out["button"] == "Review (1 due)", out
    assert out["retiredButton"] == "Retired from review (1)", out
    assert out["serverRetired"] == ["a/0", "a/1"], out
    assert out["log"] == (
        ["retire:true", "undo", "retire:true", "g3"]
        if scenario == "retire"
        else ["retire:true", "g3"]
    ), out
    # Bring back: due again (with its old schedule), here and on the server.
    assert out["retiredAfterBack"] == [] and out["serverAfterBack"] == [], out
    assert out["dueAfterBack"] == 3 and out["pending"] == 0, out


@needs_node
def test_catch_up_applies_retire_lines_and_their_undos():
    js = r"""
    const R = require(process.argv[1] + "/review.js");
    const f = R.scheduler(JSON.parse(process.argv[2]));
    const t = Date.now() - 3600000;
    const mk = () => ({ cards: ["a/0", "a/1", "b/0"].map((id) => (
      { id, note: id[0], state: null, retired: false, retired_at: null })) });
    const ret = { id: "x1", card: "a/1", retire: true, at: t };
    const back = { id: "x2", card: "a/0", retire: false, at: t + 1000 };
    const one = R.catchUp(f, mk(), [ret]);
    const both = R.catchUp(f, mk(), [back, ret]);  // time order, not list order
    // A deck that has the retire, and an undo of it the server hasn't had yet.
    const had = mk();
    for (const c of had.cards) if (c.note === "a") { c.retired = true; c.retired_at = t; }
    const undo = { id: "u1", undo: "x1", card: "a/1", at: t + 2000, undone_at: t,
                   was: { retired: false, retired_at: null } };
    const undone = R.catchUp(f, JSON.parse(JSON.stringify(had)), [ret, undo]);
    // A newer line from another device wins over this device's older one.
    const newer = mk();
    for (const c of newer.cards) if (c.note === "a") c.retired_at = t + 5000;
    const kept = R.catchUp(f, newer, [ret]);
    const ids = (d) => d.cards.filter((c) => c.retired).map((c) => c.id);
    const day = { settings: { day_starts_at: 4, new_per_day: 10 }, cards: one.cards };
    process.stdout.write(JSON.stringify({
      one: ids(one), both: ids(both), undone: ids(undone), kept: ids(kept),
      next: R.next(day, Date.now(), null).id,
      unseen: [R.unseen(had, [ret], Date.now()).length, R.unseen(mk(), [ret], Date.now()).length],
    }));
    """
    proc = subprocess.run(
        ["node", "-e", js, str(WEB), json.dumps({})], capture_output=True, text=True, check=True
    )
    assert json.loads(proc.stdout) == {
        "one": ["a/0", "a/1"],
        "both": [],
        "undone": [],
        "kept": [],
        "next": "b/0",
        "unseen": [0, 1],
    }


@needs_node
def test_catch_up_skips_reviews_the_deck_already_has():
    js = r"""
    const R = require(process.argv[1] + "/review.js");
    const f = R.scheduler(JSON.parse(process.argv[2]));
    const t = Date.now() - 3600000;
    const r1 = { card: "a/0", grade: 3, at: t }, r2 = { card: "a/0", grade: 1, at: t + 60000 };
    const once = { cards: [{ id: "a/0", state: R.review(f, null, 3, t) }] };
    const twice = R.catchUp(f, JSON.parse(JSON.stringify(once)), [r2, r1]);
    const direct = R.review(f, R.review(f, null, 3, t), 1, t + 60000);
    const empty = R.catchUp(f, { cards: [{ id: "a/0", state: null }] }, [r1, r2]);
    process.stdout.write(JSON.stringify({
      same: JSON.stringify(twice.cards[0].state) === JSON.stringify(direct),
      fromEmpty: JSON.stringify(empty.cards[0].state) === JSON.stringify(direct),
      unseen: R.unseen(once, [r1, r2], Date.now()).length,
      old: R.unseen(null, [{ card: "a/0", grade: 3, at: Date.now() - 3 * 86400000 }],
                    Date.now()).length,
    }));
    """
    proc = subprocess.run(
        ["node", "-e", js, str(WEB), json.dumps({})],
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out == {"same": True, "fromEmpty": True, "unseen": 1, "old": 0}
