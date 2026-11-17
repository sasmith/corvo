// The lesson page's service worker: the app shell offline, and flashcard audio.
//
// - The shell (the page, its scripts, manifest and icons) is cached on install under a
//   cache named for VERSION, which the server fills in from a hash of those files
//   (aws_lambda.shell_version). A deploy that changes any of them changes this file, so
//   the browser installs the new worker, which caches the new shell, takes over at once
//   and deletes the old caches; the page reloads itself onto it (app.js).
// - The page is the same at / and /c/<course>, so every navigation gets the cached "/".
// - Card audio (the feed's media/ clips) lives in its own cache, which deploys keep.
//   The page posts {type: "prefetch", urls} with the next ~30 cards' clips; they're
//   fetched here (with CORS, so the page can read them) unless already cached.
// - Lesson audio (the feed's <lesson>.mp3, played by player.js) lives in a third cache
//   that deploys keep too, one per course. The page posts {type: "lessons", course,
//   keep: [urls]}: the lesson
//   playing and the next two not yet Listened. Those are downloaded (while storage
//   allows) and everything else is dropped, so heard lessons go. A cached lesson is
//   served from here, Range requests and all; one that isn't goes to the network.
// - API calls (/me, /courses/...) aren't touched: the page keeps its own copies.
"use strict";

const VERSION = /*VERSION*/"dev";
const SHELL = "comenius-shell-" + VERSION;
const AUDIO = "comenius-audio-v1";
const AUDIO_KEEP = 800;  // clips; the oldest go first (a clip is ~20-60 kB)
const LESSONS = "corvo-lessons-v1";  // + ":" + course
const LESSON_KEEP = 3;  // the one playing and the next two (~8 MB each)
const LESSON_SIZE = 20e6;  // room to leave for one more, when checking storage
const ASSETS = [
  "/", "/app.js", "/player.js", "/intake.js", "/admin.js", "/review.js", "/ts-fsrs.js", "/manifest.webmanifest",
  "/apple-touch-icon.png", "/icons/icon-192.png", "/icons/icon-512.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(SHELL);
    await cache.addAll(ASSETS.map((url) => new Request(url, { cache: "reload" })));
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    for (const name of await caches.keys()) {
      if (name.startsWith("comenius-shell-") && name !== SHELL) await caches.delete(name);
    }
    await self.clients.claim();
  })());
});

// Card clips: <feed>/media/<clip>. The feeds are on this site (heycorvo.com/feeds/...),
// or on another origin for a deployment without a site.
function isFeed(url) {
  return url.origin !== self.location.origin || url.pathname.startsWith("/feeds/");
}
function isAudio(url) {
  return isFeed(url) && /\/media\/[^/]+$/.test(url.pathname);
}
// A lesson's audio: <feed>/<lesson>.mp3 (not a card clip under media/).
function isLesson(url) {
  return isFeed(url) && /\/[^/]+\.mp3$/.test(url.pathname) && !/\/media\//.test(url.pathname);
}

// The lessons downloaded here (URLs), known without a cache lookup, so a fetch for any
// other can be left alone synchronously. Filled when the worker starts.
const cachedLessons = new Set();
const lessonsKnown = (async () => {
  for (const name of await caches.keys()) {
    if (!name.startsWith(LESSONS + ":")) continue;
    for (const req of await (await caches.open(name)).keys()) cachedLessons.add(req.url);
  }
})().catch(() => {});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (isAudio(url)) { event.respondWith(audio(req)); return; }
  // A lesson not downloaded here is left to the browser (streamed as if there were no
  // service worker); offline, the caches are worth a look whatever this worker knows.
  if (isLesson(url)) {
    if (cachedLessons.has(url.href) || !self.navigator.onLine) event.respondWith(lesson(req));
    return;
  }
  if (url.origin === self.location.origin) {
    const page = url.pathname === "/" || url.pathname === "/new" || url.pathname.startsWith("/c/") ||
      url.pathname.startsWith("/admin/feedback");
    if (req.mode === "navigate" && page) {
      event.respondWith(shell("/", req));
    } else if (ASSETS.includes(url.pathname)) {
      event.respondWith(shell(url.pathname, req));
    }
  }
});

async function shell(path, req) {
  const cache = await caches.open(SHELL);
  const hit = await cache.match(path);
  if (hit) return hit;
  const res = await fetch(req);
  if (res.ok && path !== "/") cache.put(path, res.clone());
  return res;
}

// A cached clip, answering Range requests (Safari's audio asks for bytes=0-1 first).
async function audio(req) {
  const cache = await caches.open(AUDIO);
  const hit = await cache.match(req.url);
  return hit ? ranged(req, hit) : fetch(req);
}

// A downloaded lesson, or the network's answer as it is.
async function lesson(req) {
  const hit = await caches.match(req.url);  // in its course's LESSONS cache
  return hit ? ranged(req, hit) : fetch(req);
}

async function ranged(req, hit) {
  const range = /^bytes=(\d*)-(\d*)$/.exec(req.headers.get("range") || "");
  if (!range) return hit;
  const body = await hit.blob();  // sliced below without copying the whole file
  const size = body.size;
  const start = range[1] ? Number(range[1]) : Math.max(0, size - Number(range[2]));
  const end = range[1] && range[2] ? Math.min(Number(range[2]), size - 1) : size - 1;
  if (start >= size || start > end) {
    return new Response(null, { status: 416, headers: { "content-range": "bytes */" + size } });
  }
  return new Response(body.slice(start, end + 1), {
    status: 206,
    headers: {
      "content-type": hit.headers.get("content-type") || "audio/mpeg",
      "content-range": "bytes " + start + "-" + end + "/" + size,
      "content-length": String(end - start + 1),
      "accept-ranges": "bytes",
    },
  });
}

async function prefetch(urls) {
  const cache = await caches.open(AUDIO);
  const todo = [];
  for (const url of new Set(urls)) {
    if (typeof url === "string" && isAudio(new URL(url)) && !(await cache.match(url))) todo.push(url);
  }
  let fetched = 0;
  const worker = async () => {
    while (todo.length) {
      const url = todo.shift();
      try {
        const res = await fetch(url, { mode: "cors", credentials: "omit", cache: "reload" });
        if (res.ok) { await cache.put(url, res); fetched++; }
      } catch (e) { /* offline: try again next time */ }
    }
  };
  await Promise.all([worker(), worker(), worker(), worker()]);
  const keys = await cache.keys();
  for (const old of keys.slice(0, Math.max(0, keys.length - AUDIO_KEEP))) await cache.delete(old);
  return fetched;
}

// Keep these lessons' audio (most needed first) and drop every other one. Stops when
// storage is nearly full, or offline: those lessons stream as usual.
async function keepLessons(course, urls) {
  await lessonsKnown;
  const cache = await caches.open(LESSONS + ":" + course);
  const keep = [...new Set(urls)]
    .filter((u) => typeof u === "string" && isLesson(new URL(u, self.location.href)))
    .slice(0, LESSON_KEEP);
  for (const old of await cache.keys()) {
    if (!keep.includes(old.url)) { cachedLessons.delete(old.url); await cache.delete(old); }
  }
  const cached = [];
  for (const url of keep) {
    if (await cache.match(url)) { cachedLessons.add(url); cached.push(url); continue; }
    try {
      const storage = self.navigator && self.navigator.storage;
      const est = storage && storage.estimate ? await storage.estimate() : null;
      if (est && est.quota && est.usage + LESSON_SIZE > est.quota * 0.8) break;
      const res = await fetch(url, { credentials: "omit", cache: "reload" });
      if (res.status !== 200) break;
      await cache.put(url, res);
      cachedLessons.add(url);
      cached.push(url);
    } catch (e) { break; }
  }
  return cached;
}

self.addEventListener("message", (event) => {
  const msg = event.data || {};
  if (msg.type === "lessons" && Array.isArray(msg.keep)) {
    event.waitUntil(keepLessons(String(msg.course || ""), msg.keep).then((cached) => {
      if (event.source) event.source.postMessage({ type: "lessons-cached", cached });
    }));
  }
  if (msg.type === "prefetch" && Array.isArray(msg.urls)) {
    event.waitUntil(prefetch(msg.urls.slice(0, 200)).then((fetched) => {
      if (event.source) event.source.postMessage({ type: "prefetched", fetched, version: VERSION });
    }));
  }
});
