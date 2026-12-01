/* Corvo Reader content script: finds the paragraphs on screen, asks the service worker to
 * translate them, weaves the spans in, shows the hover card, and logs reading events.
 * On a page in the course's language it only offers hover look-ups. Pure logic lives in
 * logic.js (CorvoLogic), tested under node. */
(async function () {
  'use strict';
  if (window.top !== window || window.__corvoReader) return;
  window.__corvoReader = true;
  const L = globalThis.CorvoLogic;

  const send = (msg) =>
    new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage(msg, (r) => {
          const err = chrome.runtime.lastError;
          resolve(r || { ok: false, error: err ? err.message : 'no reply' });
        });
      } catch (e) {
        resolve({ ok: false, error: String(e) });
      }
    });
  const status = (text, badge, color) => send({ type: 'status', text, badge: badge || '', color });

  const st = await send({ type: 'state' });
  if (!st.ok) return;
  const state = st.out;
  const skip = state.privacy;
  const sensitive = () => !!document.querySelector(L.fieldSelector(skip));
  const incognito = !!(chrome.extension && chrome.extension.inIncognitoContext);
  const reason = L.pageSkipReason(location.href, { incognito, fields: sensitive() }, skip);
  // This document's id: the service worker ties a "Translate this page" to it, so the
  // activation ends when the tab reloads or navigates (a new content script, a new id).
  const doc = Math.random().toString(36).slice(2, 10);
  let urlKey = L.pageUrlKey(location.href);
  const hi = await send({ type: 'hello', doc, url: location.href, skip: reason || '' });
  if (reason) return void status('Not reading this page (' + reason + ').', '–', '#888');
  const OFF_TEXT = 'Off. “Translate this page” here, Alt+Shift+R, or right-click → Corvo.';

  const host = location.hostname;
  const session = doc;
  let lexicon = null;
  let mode = null;
  let log = null;
  let run = null; // the current weave() / lookup(): {stop()}
  let explicit = false; // this run came from "Translate this page"
  const EXCLUDE =
    'nav, header, footer, aside, form, button, select, textarea, input, code, pre, kbd, ' +
    'samp, script, style, noscript, svg, math, [contenteditable=""], [contenteditable="true"], ' +
    '[aria-hidden="true"], .corvo-tip, ' +
    // reference lists, citations and navigation boxes (Wikipedia and the like): many
    // paragraphs, little to read, so they'd only cost
    'cite, .references, .reflist, .refbegin, .mw-references-wrap, .citation, .navbox, ' +
    '.metadata, .toc, .hatnote';

  // -- the hover card -----------------------------------------------------------------------

  const tip = document.createElement('div');
  tip.className = 'corvo-tip';
  tip.setAttribute('role', 'tooltip');
  tip.hidden = true;
  document.documentElement.appendChild(tip);
  let tipFor = null;
  let hideTimer = 0;

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  async function play(text, span) {
    const r = await send({ type: 'audio', text });
    if (r.ok) new Audio(r.out.url).play().catch(() => {});
    log.action('audio', span, Date.now());
  }

  function showTip(anchor, span, opts) {
    clearTimeout(hideTimer);
    tip.replaceChildren();
    const head = el('div', 'corvo-tip-head');
    head.appendChild(el('span', 'corvo-tip-tl', span.tl));
    const say = el('button', 'corvo-tip-say', '🔊');
    say.title = 'Listen';
    say.onclick = () => play(span.tl, span);
    head.appendChild(say);
    tip.appendChild(head);
    if (span.en) tip.appendChild(el('div', 'corvo-tip-en', '“' + span.en + '”'));
    if (opts && opts.inContext) tip.appendChild(el('div', 'corvo-tip-en', 'here: ' + opts.inContext));
    for (const item of span.items || []) {
      const row = el('div', 'corvo-tip-item');
      row.appendChild(el('span', 'corvo-tip-gloss', L.glossLine(item)));
      row.appendChild(el('span', 'corvo-badge corvo-badge-' + item.bucket, L.bucketLabel(item.bucket, item.due)));
      const acts = el('div', 'corvo-tip-acts');
      const add = el('button', '', '+ Flashcards');
      add.onclick = async () => {
        add.disabled = true;
        const r = await send({
          type: 'card',
          card: {
            lemma: item.lemma,
            gloss: item.gloss,
            pos: item.pos,
            gender: item.gender,
            form: item.form,
            sentence: span.sentence || span.tl,
          },
        });
        add.textContent = r.ok ? (r.out.added ? 'Added ✓' : 'Already a card') : 'Failed';
        log.action('added', Object.assign({}, span, { items: [item] }), Date.now());
      };
      const knows = item.bucket === 'known';
      const mark = el('button', '', knows ? 'Not sure' : 'I know this');
      mark.onclick = async () => {
        mark.disabled = true;
        const r = await send({ type: 'known', lemma: item.lemma, gloss: item.gloss, known: !knows });
        mark.textContent = r.ok ? (knows ? 'Marked ✓' : 'Known ✓') : 'Failed';
        log.action(knows ? 'unknown' : 'known', Object.assign({}, span, { items: [item] }), Date.now());
      };
      acts.append(add, mark);
      row.appendChild(acts);
      tip.appendChild(row);
    }
    tip.hidden = false;
    const r = anchor.getBoundingClientRect();
    const w = Math.min(340, window.innerWidth - 16);
    tip.style.width = w + 'px';
    const left = Math.max(8, Math.min(r.left + window.scrollX, window.scrollX + window.innerWidth - w - 8));
    tip.style.left = left + 'px';
    const below = r.bottom + window.scrollY + 6;
    tip.style.top = below + 'px';
    const tr = tip.getBoundingClientRect();
    if (tr.bottom > window.innerHeight && r.top > tr.height + 12) {
      tip.style.top = r.top + window.scrollY - tr.height - 6 + 'px';
    }
    tipFor = anchor;
  }

  function hideTipSoon() {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => {
      tip.hidden = true;
      tipFor = null;
    }, 300);
  }
  tip.addEventListener('mouseenter', () => clearTimeout(hideTimer));
  tip.addEventListener('mouseleave', hideTipSoon);

  // -- events ------------------------------------------------------------------------------

  const SHOWN_MIN_MS = 1500; // on screen at least this long to count as read
  const SHOWN_OPEN_MS = 60000; // a shown span reports after a minute even if the page stays open
  let accrue = () => {}; // weave(): adds the time spans currently on screen have been there
  async function flush(all) {
    if (!log) return;
    accrue();
    const events = log.take(all, SHOWN_MIN_MS, Date.now(), SHOWN_OPEN_MS);
    if (events.length) await send({ type: 'events', events });
  }
  setInterval(() => flush(false), 20000);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flush(true);
  });
  window.addEventListener('pagehide', () => flush(true));

  // -- on / off: the global switch, or "Translate this page" for this document ---------------

  const BLUE = '#2457a6'; // the badge colour while on for this page only

  async function start(isExplicit) {
    if (run) return;
    explicit = isExplicit;
    if (!state.connected) return void status('Not connected: use “Connect” in this popup.');
    if (!lexicon) {
      const lx = await send({ type: 'lexicon' });
      if (!lx.ok) return void status('Couldn’t load your words: ' + lx.error, '!', '#b00');
      if (run) return; // started meanwhile
      lexicon = lx.out;
      const sample = (document.body.innerText || '').slice(0, 4000);
      mode = L.pageMode(document.documentElement.lang, sample, lexicon.lang);
      if (mode) log = new L.EventLog({ host, mode, session, density: state.density });
    }
    if (!mode) return void status('Not an English or ' + lexicon.language + ' page.', '', '#888');
    run = mode === 'weave' ? weave(explicit) : lookup();
  }

  function stop(text, badge, color) {
    if (run) {
      flush(true);
      run.stop();
      run = null;
    }
    explicit = false;
    status(text, badge, color);
  }

  chrome.runtime.onMessage.addListener((msg) => {
    if (msg.type === 'settings') {
      if ('density' in msg.values) {
        state.density = msg.values.density;
        if (run) status('Density changed: reload the page to see it.');
      }
      if ('enabled' in msg.values) {
        // the global switch also ends any "this page" override (service worker)
        state.enabled = msg.values.enabled;
        if (state.enabled) start(false);
        else stop(OFF_TEXT);
      }
    } else if (msg.type === 'page' && msg.doc === doc) {
      if (msg.on) start(true);
      else stop(state.enabled ? 'Off for this page.' : OFF_TEXT, state.enabled ? 'off' : '', '#888');
    }
  });

  // An in-page route change (pushState) to another path is navigating away: it ends a
  // "Translate this page" (the service worker drops the override).
  setInterval(async () => {
    const k = L.pageUrlKey(location.href);
    if (k === urlKey) return;
    urlKey = k;
    const r = await send({ type: 'url', doc, url: location.href });
    if (r.ok && !r.out.active && run && explicit) stop(OFF_TEXT);
  }, 1000);

  if (hi.ok && hi.out.active) start(!state.enabled);
  else status(state.enabled ? 'Off for this page.' : OFF_TEXT);

  // -- English pages: weave spans in ---------------------------------------------------------

  function textNodes(root) {
    const out = [];
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode: (n) =>
        n.parentElement && n.parentElement.closest(EXCLUDE) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT,
    });
    while (walker.nextNode()) out.push(walker.currentNode);
    return out;
  }

  /** Weave spans into an English page. `explicit`: the reader asked for this page
   *  ("Translate this page"), so the paragraphs on screen right now go in as soon as their
   *  spans arrive; everything else follows v2's rule (never under the reader's eyes). */
  function weave(explicit) {
    let stopped = false;
    const spans = new Map(); // corvo-w element -> span
    const visibleSince = new Map();
    const queue = []; // paragraphs waiting for a request, in document order
    const held = new Map(); // paragraph -> [item, result]: on screen when its result came
    let busy = false;
    let timer = 0;
    let shown = 0;
    let woven = 0;
    let spent = 0;
    let calls = 0;
    let failed = '';
    // Counts for checking the "never under the reader's eyes" rule (tests read them from
    // the page's dataset): woven in off screen / held until off screen / on screen within
    // the load budget / on screen later (should stay 0) / on the first screen of an
    // explicit "Translate this page" (allowed: the reader asked for it).
    const swaps = { offscreen: 0, held: 0, atLoad: 0, onScreen: 0, asked: 0 };
    const LOAD_BUDGET_MS = 1000; // the first screen may still change this soon after load
    const BATCH = 16; // paragraphs per request (the server's [reader] max_paragraphs)
    // The first request is smaller, so the screens right below the first come back soon
    // (a 16-paragraph request takes 15-40 s with Sonnet's thinking).
    const FIRST_BATCH = 6;
    let sent = 0;
    const started = performance.now();

    const paras = [...document.querySelectorAll('p, li, blockquote, dd, figcaption')].filter((p) => {
      if (p.closest(EXCLUDE)) return false;
      if (p.matches('li, blockquote') && p.querySelector('p')) return false;
      const links = [...p.querySelectorAll('a')].reduce((n, a) => n + (a.textContent || '').length, 0);
      return L.worthReading(p.textContent || '', links);
    });
    const order = new Map(paras.map((p, i) => [p, i]));
    const onScreenNow = (p) => {
      const r = p.getBoundingClientRect();
      return r.height > 0 && r.bottom > 0 && r.top < window.innerHeight;
    };
    // the screen the reader was looking at when they asked: woven first, and visibly
    const firstScreen = new Set(explicit ? paras.filter(onScreenNow) : []);

    const report = () =>
      send({
        type: 'status',
        text: failed || `${woven} spans in ${shown} paragraphs` + (explicit ? ' (on for this page)' : ''),
        badge: explicit ? 'on' : woven ? String(woven) : '',
        color: explicit ? BLUE : '#2a6f4e',
        cost: spent,
        calls,
      });

    // Translate ahead: everything from a screen above to three screens below the
    // viewport, so what scrolls into view is usually woven in already.
    const ahead = new IntersectionObserver(
      (entries) => {
        for (const e of entries) {
          if (!e.isIntersecting) continue;
          ahead.unobserve(e.target);
          queue.push({ p: e.target, idx: order.get(e.target), text: '', first: firstScreen.has(e.target) });
        }
        queue.sort((a, b) => b.first - a.first || a.idx - b.idx);
        clearTimeout(timer);
        timer = setTimeout(pump, 150);
      },
      { rootMargin: '100% 0px 300% 0px' }
    );
    paras.forEach((p) => ahead.observe(p));
    report(); // this page starts at $0 in the popup

    // A held paragraph goes in when it has left the screen.
    const away = new IntersectionObserver((entries) => {
      for (const e of entries) {
        if (e.isIntersecting || !held.has(e.target)) continue;
        const [item, res] = held.get(e.target);
        held.delete(e.target);
        away.unobserve(e.target);
        apply(item, res);
        report();
      }
    });

    const watch = new IntersectionObserver(
      (entries) => {
        const now = Date.now();
        for (const e of entries) {
          const span = spans.get(e.target);
          if (!span) continue;
          if (e.intersectionRatio >= 0.9) {
            visibleSince.set(e.target, now);
            log.shown(span.key, span, now);
          } else if (visibleSince.has(e.target)) {
            log.visibleFor(span.key, now - visibleSince.get(e.target));
            visibleSince.delete(e.target);
          }
        }
      },
      { threshold: [0, 0.9] }
    );
    // Count time on screen up to now before every flush (and keep counting from here).
    accrue = () => {
      const now = Date.now();
      for (const [t, since] of visibleSince) {
        const span = spans.get(t);
        if (span) log.visibleFor(span.key, now - since);
        visibleSince.set(t, now);
      }
    };

    // One request at a time; paragraphs that come into range meanwhile wait and go
    // together in the next one (fewer, fuller calls).
    async function pump() {
      if (busy || stopped || !queue.length) return;
      busy = true;
      try {
        while (queue.length && !stopped) {
          if (sensitive()) {
            stopped = true;
            failed = 'Stopped: a sensitive form field appeared.';
            return void report();
          }
          for (const q of queue) {
            if (q.text) continue;
            q.nodes = textNodes(q.p);
            q.flat = L.flatten(q.nodes.map((n) => n.data));
            q.text = q.flat.text.slice(0, 1500);
          }
          const batch = L.takeBatch(queue, sent ? BATCH : FIRST_BATCH, 12000);
          sent += 1;
          const r = await send({ type: 'translate', host, paragraphs: batch.map((b) => b.text) });
          if (!r.ok) {
            failed = r.status === 402 || r.status === 429 ? r.error : 'Translate failed: ' + r.error;
            if (r.status === 402 || r.status === 429 || r.status === 403) stopped = true;
            return void report();
          }
          spent += r.out.cost_usd || 0;
          if (r.out.cost_usd) calls += 1;
          r.out.paragraphs.forEach((res, k) => place(batch[k], res));
          report();
        }
      } finally {
        busy = false;
      }
    }

    function place(item, res) {
      if (!res || !res.spans || !res.spans.length || stopped) return;
      const since = performance.now() - started;
      if (item.first) {
        swaps.asked += 1; // the screen the reader asked to translate: may change now
        return void apply(item, res);
      }
      if (L.mustHold(item.p.getBoundingClientRect(), window.innerHeight, since, LOAD_BUDGET_MS)) {
        held.set(item.p, [item, res]);
        swaps.held += 1;
        away.observe(item.p);
        return;
      }
      const r = item.p.getBoundingClientRect();
      const onScreen = r.height > 0 && r.bottom > 0 && r.top < window.innerHeight;
      if (onScreen) swaps[since <= LOAD_BUDGET_MS ? 'atLoad' : 'onScreen'] += 1;
      else swaps.offscreen += 1;
      apply(item, res);
    }

    function apply(item, res) {
      if (stopped) return;
      const now = textNodes(item.p);
      if (now.length !== item.nodes.length || now.some((n, i) => n !== item.nodes[i])) return;
      const planned = L.plan(item.flat, res.spans);
      shown += 1;
      // Back to front, so earlier offsets in the same text node stay valid.
      for (const s of planned.slice().reverse()) {
        const node = item.nodes[s.node];
        if (!node || !node.parentNode) continue;
        const tail = node.splitText(s.to);
        const mid = node.splitText(s.from);
        void tail;
        const w = document.createElement('corvo-w');
        w.className = 'corvo-w corvo-' + s.bucket;
        w.textContent = s.tl;
        w.setAttribute('lang', lexicon.lang);
        mid.parentNode.replaceChild(w, mid);
        const span = Object.assign({}, s, { para: res.hash, key: res.hash + ':' + s.start, orig: mid.data });
        spans.set(w, span);
        watch.observe(w);
        woven += 1;
      }
      document.documentElement.dataset.corvoSwaps = JSON.stringify(swaps);
    }

    let hoverAt = 0;
    let hoverEl = null;
    let showTimer = 0;
    document.addEventListener('mouseover', (ev) => {
      const w = ev.target.closest && ev.target.closest('corvo-w');
      if (!w || !spans.has(w) || w === hoverEl) return;
      hoverEl = w;
      hoverAt = Date.now();
      clearTimeout(showTimer);
      showTimer = setTimeout(() => showTip(w, spans.get(w)), 250);
    });
    document.addEventListener('mouseout', (ev) => {
      const w = ev.target.closest && ev.target.closest('corvo-w');
      if (!w || w !== hoverEl) return;
      if (ev.relatedTarget && (w.contains(ev.relatedTarget) || tip.contains(ev.relatedTarget))) return;
      clearTimeout(showTimer);
      const ms = Date.now() - hoverAt;
      if (ms >= 250) log.hovered(spans.get(w).key, spans.get(w), Date.now(), ms);
      hoverEl = null;
      hideTipSoon();
    });

    return {
      stop() {
        stopped = true;
        clearTimeout(timer);
        for (const o of [ahead, away, watch]) o.disconnect();
        accrue = () => {};
        for (const [w, s] of spans) if (w.parentNode) w.replaceWith(document.createTextNode(s.orig));
        spans.clear();
        held.clear();
        tip.hidden = true;
      },
    };
  }

  // -- pages in the course's language: hover look-up -----------------------------------------

  function lookup() {
    status(explicit ? 'Look-up mode: hover a word (on for this page).' : 'Look-up mode: hover a word.', explicit ? 'on' : 'ⓘ', explicit ? BLUE : '#2a6f4e');
    let stopped = false;
    const cache = new Map();
    let last = '';
    let timer = 0;
    document.addEventListener('mousemove', (ev) => {
      if (stopped || tip.contains(ev.target)) return;
      clearTimeout(timer);
      timer = setTimeout(() => at(ev.clientX, ev.clientY), 450);
    });

    async function at(x, y) {
      const shown = await find(x, y);
      if (!shown && !tip.matches(':hover')) {
        last = '';
        hideTipSoon();
      }
    }

    async function find(x, y) {
      const range = document.caretRangeFromPoint && document.caretRangeFromPoint(x, y);
      const node = range && range.startContainer;
      if (!node || node.nodeType !== 3 || (node.parentElement && node.parentElement.closest(EXCLUDE))) return false;
      const hit = L.wordAt(node.data, range.startOffset);
      if (!hit || hit.word.length < 2) return false;
      const key = hit.word.toLowerCase();
      if (key === last && !tip.hidden) return true;
      last = key;
      if (L.isFunctionWord(lexicon, key)) return false;
      const entry = L.lexiconEntry(lexicon, key);
      if (entry && entry.bucket === 'known') return false; // known words stay plain
      const r = document.createRange();
      r.setStart(node, hit.start);
      r.setEnd(node, hit.end);
      const anchor = { getBoundingClientRect: () => r.getBoundingClientRect() };
      let info = cache.get(key);
      const sentence = L.sentenceAround(node.data, hit.start);
      if (!info) {
        const res = await send({ type: 'lookup', host, word: hit.word, sentence });
        if (!res.ok) {
          status('Look-up failed: ' + res.error);
          return false;
        }
        info = res.out;
        cache.set(key, info);
      }
      if (info.bucket === 'known') return false;
      const span = {
        tl: hit.word,
        en: '',
        sentence,
        bucket: info.bucket,
        items: [
          {
            lemma: info.lemma,
            form: hit.word,
            pos: info.pos,
            gender: info.gender,
            gloss: info.gloss,
            bucket: info.bucket,
            id: info.id,
          },
        ],
      };
      log.action('lookup', span, Date.now());
      showTip(anchor, span, { inContext: info.in_context });
      tipFor = null;
      return true;
    }
    return {
      stop() {
        stopped = true;
        clearTimeout(timer);
        tip.hidden = true;
      },
    };
  }
})();
