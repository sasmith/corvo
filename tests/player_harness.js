// The stub browser for tests/test_player_page.py: app.js + player.js in node, a fake
// <audio>, a clock the test moves, and fetch answered from canned replies.
const fs = require("fs");
const [web, href, repliesJSON, storageJSON, scenario] = process.argv.slice(1);
const replies = JSON.parse(repliesJSON);
const calls = [];
const out = { calls };
let now = 1794870000000;
const RealDate = Date;
global.Date = class extends RealDate {
  constructor(...a) { super(...(a.length ? a : [now])); }
  static now() { return now; }
};

function makeEl(id) {
  const attrs = {};
  const el = {
    id, hidden: true, textContent: "", innerHTML: "", value: "", checked: false, disabled: false,
    dataset: {}, style: {}, children: [], className: "",
    classList: { _s: new Set(), add(c) { this._s.add(c); }, remove(c) { this._s.delete(c); },
                 toggle(c, on) { (on === undefined ? !this._s.has(c) : on) ? this._s.add(c) : this._s.delete(c); },
                 contains(c) { return this._s.has(c); } },
    setAttribute(k, v) { attrs[k] = String(v); if (k.startsWith("data-")) el.dataset[k.slice(5)] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    append(...xs) { el.children.push(...xs); }, prepend() {}, replaceChildren(...xs) { el.children = xs; },
    remove() {}, focus() {}, select() {}, closest() { return null; }, contains() { return false; },
    querySelector() { return makeEl(); }, querySelectorAll() { return []; },
    addEventListener() {}, showModal() { el.open = true; }, close() { el.open = false; },
  };
  return el;
}
const els = new Proxy({}, { get: (t, k) => (t[k] ||= makeEl(k)) });

// The <audio>: currentTime set by the page is a seek (seeking, then seeked + timeupdate).
const listeners = {};
const audio = Object.assign(makeEl("lesson-audio"), {
  _t: 0, duration: NaN, paused: true, ended: false, readyState: 0, playbackRate: 1,
  defaultPlaybackRate: 1, seeking: false, loop: false, src: "", seeks: [], plays: 0,
  addEventListener(name, fn) { (listeners[name] ||= []).push(fn); },
  fire(name) { for (const fn of listeners[name] || []) fn({ type: name }); },
  play() { audio.plays++; audio.paused = false; audio.fire("play"); audio.fire("playing"); return Promise.resolve(); },
  pause() { if (audio.paused) return; audio.paused = true; audio.fire("pause"); },
  load() {},
  // the media's metadata arrives
  meta(duration) { audio.duration = duration; audio.readyState = 4; audio.fire("loadedmetadata"); },
  // play on for `seconds` of wall time at the current speed, a timeupdate a second
  tick(seconds) {
    for (let i = 0; i < seconds; i++) {
      now += 1000;
      audio._t = Math.min(audio._t + audio.playbackRate, audio.duration);
      audio.fire("timeupdate");
    }
  },
});
Object.defineProperty(audio, "currentTime", {
  get() { return audio._t; },
  set(v) {
    audio._t = v; audio.seeks.push(v); audio.seeking = true; audio.fire("seeking");
    audio.seeking = false; audio.fire("seeked"); audio.fire("timeupdate");
  },
});
els["lesson-audio"] = audio;

const url = new URL(href);
const mem = JSON.parse(storageJSON);
global.window = global;
global.AUTH = { signin: true, turnstile: null };
global.location = { get href() { return url.href; }, get pathname() { return url.pathname; },
  get search() { return url.search; }, get hash() { return url.hash; }, reload() { out.reloads = (out.reloads || 0) + 1; } };
global.history = { replaceState() {} };
global.localStorage = {
  getItem: (k) => (k in mem ? mem[k] : null), setItem: (k, v) => { mem[k] = String(v); },
  removeItem: (k) => { delete mem[k]; },
};
Object.defineProperty(global, "navigator", { value: { onLine: true }, configurable: true });
const ready = [];
global.document = {
  getElementById: (id) => els[id],
  querySelector: () => null,
  querySelectorAll: (sel) => (sel === "audio[data-lesson]" ? [audio] : []),
  createElement: () => makeEl(),
  addEventListener(name, fn) { if (name === "DOMContentLoaded") ready.push(fn); },
  hidden: false, title: "", body: makeEl("body"), activeElement: null,
};
global.addEventListener = () => {};
global.setInterval = () => 0;
global.clearInterval = () => {};
const timers = [];
global.setTimeout = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };
global.clearTimeout = () => {};
global.Audio = function () { return makeEl(); };
global.fetch = async (u, opts = {}) => {
  const path = new URL(u, url).pathname;
  const body = opts.body ? JSON.parse(opts.body) : null;
  calls.push({ path, method: opts.method || "GET", body });
  let [status, reply] = replies[path + " " + (opts.method || "GET")] || replies[path] || [404, { error: "not found" }];
  if (path.endsWith("/heard")) [status, reply] = [200, { lesson: body.lesson, heard: body.heard, queued: false }];
  if (path.endsWith("/positions") && opts.method === "POST") [status, reply] = [200, { positions: body.positions }];
  return { ok: status < 400, status, headers: { get: () => null }, json: async () => reply };
};
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r)); };

eval(fs.readFileSync(web + "/app.js", "utf8") + "\n" + fs.readFileSync(web + "/player.js", "utf8") +
  "\n(async () => { await settle(); for (const fn of ready) fn(); await settle();\n" + scenario +
  "\nout.storage = mem; out.toast = { hidden: els.toast.hidden, text: els['toast-text'].textContent };" +
  "\nprocess.stdout.write(JSON.stringify(out)); })().catch((e) => { console.error(e); process.exit(1); });");
