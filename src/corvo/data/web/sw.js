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
// - API calls (/me, /courses/...) aren't touched: the page keeps its own copies.
"use strict";

const VERSION = /*VERSION*/"dev";
const SHELL = "comenius-shell-" + VERSION;
const AUDIO = "comenius-audio-v1";
const AUDIO_KEEP = 800;  // clips; the oldest go first (a clip is ~20-60 kB)
const ASSETS = [
  "/", "/app.js", "/intake.js", "/admin.js", "/review.js", "/ts-fsrs.js", "/manifest.webmanifest",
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

function isAudio(url) {
  return url.origin !== self.location.origin && /\/media\/[^/]+$/.test(url.pathname);
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin === self.location.origin) {
    const page = url.pathname === "/" || url.pathname === "/new" || url.pathname.startsWith("/c/") ||
      url.pathname.startsWith("/admin/feedback");
    if (req.mode === "navigate" && page) {
      event.respondWith(shell("/", req));
    } else if (ASSETS.includes(url.pathname)) {
      event.respondWith(shell(url.pathname, req));
    }
    return;
  }
  if (isAudio(url)) event.respondWith(audio(req));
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
  if (!hit) return fetch(req);
  const range = /^bytes=(\d*)-(\d*)$/.exec(req.headers.get("range") || "");
  if (!range) return hit;
  const body = await hit.arrayBuffer();
  const size = body.byteLength;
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

self.addEventListener("message", (event) => {
  const msg = event.data || {};
  if (msg.type === "prefetch" && Array.isArray(msg.urls)) {
    event.waitUntil(prefetch(msg.urls.slice(0, 200)).then((fetched) => {
      if (event.source) event.source.postMessage({ type: "prefetched", fetched, version: VERSION });
    }));
  }
});
