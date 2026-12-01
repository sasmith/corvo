/* Corvo Reader: the extension's pure logic (no DOM, no chrome.*), shared by the content
 * script, the service worker and the node tests (tests/reader_ext.test.js).
 *
 * Loaded as a classic script it defines globalThis.CorvoLogic; under node, module.exports.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.CorvoLogic = api;
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  // -- privacy (mirrors src/corvo/reader.py host_blocked; the list is privacy.json) -------

  function hostBlocked(host, skip) {
    host = String(host || '').trim().toLowerCase().replace(/\.$/, '');
    if (!host) return 'no host';
    const bare = host.startsWith('www.') ? host.slice(4) : host;
    for (const d of skip.domains) {
      if (bare === d || bare.endsWith('.' + d) || host === d) return 'skip list: ' + d;
    }
    for (const p of skip.host_prefixes) {
      if (bare.startsWith(p)) return 'skip list: ' + p + '*';
    }
    const labels = bare.split(/[.-]/);
    for (const w of skip.host_words) {
      if (labels.some((l) => l === w || l.startsWith(w) || l.endsWith(w))) {
        return 'skip list: *' + w + '*';
      }
    }
    return null;
  }

  /** Why this page must not be read, or null. `fields`: whether the page has a password,
   *  card or one-time-code field (the content script runs skip.field_selectors). */
  function pageSkipReason(url, opts, skip) {
    opts = opts || {};
    if (opts.incognito) return 'incognito';
    let u;
    try {
      u = new URL(url);
    } catch (e) {
      return 'bad url';
    }
    if (skip.schemes.includes(u.protocol)) return 'scheme ' + u.protocol;
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return 'scheme ' + u.protocol;
    const host = hostBlocked(u.hostname, skip);
    if (host) return host;
    if (opts.fields) return 'sensitive form field on the page';
    return null;
  }

  function fieldSelector(skip) {
    return skip.field_selectors.join(', ');
  }

  // -- which mode a page gets ---------------------------------------------------------------

  const STOP = {
    en: ['the', 'and', 'of', 'to', 'is', 'that', 'with', 'for', 'was', 'this', 'are', 'have'],
    es: ['el', 'la', 'de', 'que', 'y', 'los', 'las', 'por', 'con', 'una', 'es', 'para', 'del'],
    fr: ['le', 'la', 'les', 'de', 'des', 'et', 'est', 'une', 'pour', 'dans', 'que', 'avec'],
    it: ['il', 'la', 'di', 'che', 'e', 'per', 'una', 'sono', 'con', 'del', 'della', 'non'],
  };

  function guessLang(text) {
    const words = String(text || '').toLowerCase().match(/[\p{L}']+/gu) || [];
    if (words.length < 20) return null;
    let best = null;
    let bestScore = 0;
    for (const [lang, stop] of Object.entries(STOP)) {
      const set = new Set(stop);
      const score = words.filter((w) => set.has(w)).length / words.length;
      if (score > bestScore) {
        best = lang;
        bestScore = score;
      }
    }
    return bestScore >= 0.08 ? best : null;
  }

  /** "weave" (English page: rewrite spans), "lookup" (a page in the course's language:
   *  hover glosses only) or null (another language: leave it alone). */
  function pageMode(htmlLang, sample, target) {
    const declared = String(htmlLang || '').toLowerCase().split('-')[0];
    const guessed = guessLang(sample);
    const lang = guessed || declared;
    if (!lang) return null;
    if (lang === 'en') return 'weave';
    if (target && lang === target) return 'lookup';
    return null;
  }

  // -- text nodes <-> one flat paragraph string ---------------------------------------------

  /** Join text-node strings into the paragraph text the server sees: whitespace runs
   *  collapse to one space, leading/trailing space trimmed. `map[i]` is [node, offset] of
   *  flat character i (map[text.length] marks the end). */
  function flatten(parts) {
    let text = '';
    const map = [];
    let pendingSpace = null;
    parts.forEach((s, node) => {
      for (let off = 0; off < s.length; off++) {
        const ch = s[off];
        if (/\s/.test(ch)) {
          if (text.length && !pendingSpace) pendingSpace = [node, off];
          continue;
        }
        if (pendingSpace) {
          text += ' ';
          map.push(pendingSpace);
          pendingSpace = null;
        }
        text += ch;
        map.push([node, off]);
      }
    });
    const last = parts.length ? [parts.length - 1, parts[parts.length - 1].length] : [0, 0];
    map.push(pendingSpace || last);
    return { text, map };
  }

  /** The node range of flat [start, end) if it lies in one text node: {node, from, to};
   *  else null (a span across a link or <b> stays English). */
  function locate(flat, start, end) {
    if (start < 0 || end > flat.text.length || start >= end) return null;
    const a = flat.map[start];
    const b = flat.map[end - 1];
    if (!a || !b || a[0] !== b[0]) return null;
    return { node: a[0], from: a[1], to: b[1] + 1 };
  }

  /** The spans that can be applied: located, non-overlapping, in order. */
  function plan(flat, spans) {
    const out = [];
    let cursor = 0;
    for (const s of spans || []) {
      if (typeof s.start !== 'number' || s.start < cursor) continue;
      if (flat.text.slice(s.start, s.end) !== s.en) continue;
      const where = locate(flat, s.start, s.end);
      if (!where) continue;
      out.push(Object.assign({}, s, where));
      cursor = s.end;
    }
    return out;
  }

  // -- what hover shows ------------------------------------------------------------------

  const GENDER = { m: 'm.', f: 'f.' };

  /** "casas → casa, f., house" */
  function glossLine(item) {
    const head =
      item.form && item.form.toLowerCase() !== String(item.lemma).toLowerCase()
        ? item.form + ' → ' + item.lemma
        : item.lemma;
    const parts = [head];
    if (item.pos === 'NOUN' && GENDER[item.gender]) parts.push(GENDER[item.gender]);
    if (item.gloss) parts.push(item.gloss);
    return parts.join(', ');
  }

  const BUCKET_LABEL = {
    known: 'known',
    learning: 'learning',
    new: 'new word',
    cognate: 'cognate',
  };

  function bucketLabel(b, due) {
    return (BUCKET_LABEL[b] || b) + (due ? ' · due' : '');
  }

  // -- reading events ----------------------------------------------------------------------

  /** Collects events; each span's "shown" is kept open until flushed, so it can say whether
   *  the span was hovered and how long it was on screen. */
  class EventLog {
    constructor(base) {
      this.base = base || {};
      this.queue = [];
      this.open = new Map(); // span key -> shown event
    }

    shown(key, span, now) {
      if (this.open.has(key)) return false;
      this.open.set(key, this._event('shown', span, now, { hovered: false, ms: 0 }));
      return true;
    }

    visibleFor(key, ms) {
      const e = this.open.get(key);
      if (e) e.ms += ms;
    }

    hovered(key, span, now, ms) {
      const e = this.open.get(key);
      if (e) e.hovered = true;
      this.queue.push(this._event('hovered', span, now, { ms: Math.round(ms) }));
    }

    action(type, span, now, extra) {
      this.queue.push(this._event(type, span, now, extra));
    }

    _event(type, span, now, extra) {
      const item = (span.items && span.items[0]) || {};
      return Object.assign(
        {
          type,
          at: now,
          id: item.id || '',
          lemma: item.lemma || '',
          form: item.form || '',
          tl: span.tl || '',
          bucket: span.bucket || item.bucket || '',
          para: span.para || '',
        },
        this.base,
        extra || {}
      );
    }

    /** Everything ready to send: queued events, plus the open "shown" ones that are done —
     *  all of them when `all` (page hidden or closed), else those first shown at least
     *  `maxOpenMs` before `now` (a page left open still reports what was read). A shown
     *  event only counts with >= minMs on screen. A span hovered after its shown event
     *  went out still gets its own "hovered" event. */
    take(all, minMs, now, maxOpenMs) {
      const out = this.queue;
      this.queue = [];
      for (const [key, e] of this.open) {
        const done = all || (now != null && maxOpenMs != null && now - e.at >= maxOpenMs);
        if (!done) continue;
        if (e.ms >= (minMs || 0)) out.push(e);
        this.open.delete(key);
      }
      return out;
    }
  }

  // -- the word under the pointer (look-up mode) ---------------------------------------------

  function wordAt(text, offset) {
    const re = /[\p{L}\p{M}'’-]+/gu;
    let m;
    while ((m = re.exec(text))) {
      if (m.index <= offset && offset < m.index + m[0].length) {
        return { word: m[0].replace(/^['’-]+|['’-]+$/g, ''), start: m.index, end: m.index + m[0].length };
      }
    }
    return null;
  }

  function sentenceAround(text, offset) {
    const before = text.slice(0, offset);
    const start = Math.max(before.lastIndexOf('. '), before.lastIndexOf('? '), before.lastIndexOf('! '));
    const rest = text.slice(offset);
    const m = rest.search(/[.?!](\s|$)/);
    return text.slice(start < 0 ? 0 : start + 2, m < 0 ? text.length : offset + m + 1).trim().slice(0, 400);
  }

  /** A lexicon lookup by surface form: the lemma itself, or a plural/feminine of it. */
  function lexiconEntry(lexicon, word) {
    const w = String(word || '').toLowerCase();
    if (!lexicon || !w) return null;
    if (!lexicon._byLemma) {
      lexicon._byLemma = new Map(lexicon.items.map((e) => [e.lemma.toLowerCase(), e]));
    }
    const by = lexicon._byLemma;
    const tries = [w, w.replace(/s$/, ''), w.replace(/es$/, ''), w.replace(/a$/, 'o'), w.replace(/as$/, 'o')];
    for (const t of tries) if (by.has(t)) return by.get(t);
    return null;
  }

  function isFunctionWord(lexicon, word) {
    return !!lexicon && (lexicon.function_words || []).includes(String(word).toLowerCase());
  }

  // -- batching ------------------------------------------------------------------------------

  /** Split paragraphs into requests of at most `max` paragraphs / `chars` characters. */
  function batches(items, max, chars) {
    const out = [];
    let cur = [];
    let size = 0;
    for (const it of items) {
      if (cur.length && (cur.length >= max || size + it.text.length > chars)) {
        out.push(cur);
        cur = [];
        size = 0;
      }
      cur.push(it);
      size += it.text.length;
    }
    if (cur.length) out.push(cur);
    return out;
  }

  /** Paragraph text worth sending: enough words, mostly not link text. */
  function worthReading(text, linkChars) {
    const words = (text.match(/[\p{L}']+/gu) || []).length;
    if (words < 12) return false;
    return !(linkChars && linkChars / Math.max(1, text.length) > 0.5);
  }

  // -- when a translation may replace text ---------------------------------------------------

  /** Whether a paragraph's spans must wait before going in: some of it is on screen
   *  (`rect` against a viewport `viewportH` tall) and the page has been open longer than
   *  `budgetMs`. Text never changes under the reader's eyes; a held paragraph is woven in
   *  once it has left the screen (content.js). */
  function mustHold(rect, viewportH, sinceLoadMs, budgetMs) {
    const onScreen = rect.height > 0 && rect.bottom > 0 && rect.top < viewportH;
    return onScreen && sinceLoadMs > budgetMs;
  }

  /** The next request: the first queued paragraphs (the queue is in document order, the
   *  nearest to the reader first), at most `max` of them and `chars` characters. Removes
   *  them from `queue`. */
  function takeBatch(queue, max, chars) {
    const out = [];
    let size = 0;
    while (queue.length && out.length < max) {
      const len = queue[0].text.length;
      if (out.length && size + len > chars) break;
      out.push(queue.shift());
      size += len;
    }
    return out;
  }

  // -- "Translate this page": a per-tab override of the global switch ----------------------
  // The service worker keeps one entry per tab, {on, doc, url}, or none. `doc` names the
  // content-script instance (a new one runs on every load), so an override lasts until the
  // tab reloads or navigates away; an in-page route change to another path ends it too.

  function pageUrlKey(url) {
    return String(url || '').split('#')[0];
  }

  /** Whether a page weaves: the tab's override if there is one, else the global switch. */
  function pageActive(enabled, entry) {
    return entry ? !!entry.on : !!enabled;
  }

  /** The tab's next override entry after `ev`:
   *  - {type: 'toggle', enabled, doc, url, skip}: the button, shortcut or menu item. Flips
   *    what the page does now; refused (entry unchanged) on a skipped page or with no
   *    content script (`doc` empty). An override that equals the global switch is dropped.
   *  - {type: 'hello', doc}: a content script started; a different document ends the entry.
   *  - {type: 'url', url}: the tab's URL changed; another page (not just #hash) ends it.
   *  - {type: 'global'} / {type: 'removed'}: the global switch moved / the tab closed. */
  function pageNext(entry, ev) {
    entry = entry || null;
    switch (ev.type) {
      case 'toggle': {
        if (ev.skip || !ev.doc) return entry;
        const on = !pageActive(ev.enabled, entry);
        return on === !!ev.enabled ? null : { on, doc: ev.doc, url: ev.url || '' };
      }
      case 'hello':
        return entry && entry.doc !== ev.doc ? null : entry;
      case 'url':
        return entry && pageUrlKey(ev.url) !== pageUrlKey(entry.url) ? null : entry;
      case 'global':
      case 'removed':
        return null;
      default:
        return entry;
    }
  }

  /** What the popup's "Translate this page" button shows. `page`: the tab's content-script
   *  report ({skip}) or null when none runs there (browser pages, the Corvo site, pages
   *  opened before the extension loaded). */
  function pageButton(o) {
    const out = { show: true, label: '', disabled: false, note: '' };
    if (o.enabled) {
      // The global switch is on: the button only shows to undo "off for this page"
      // (the shortcut or menu item turned it off).
      out.label = 'Turn back on for this page';
      out.show = !!o.override && !o.override.on;
      return out;
    }
    out.label = o.active ? 'Stop translating this page' : 'Translate this page';
    if (!o.connected) {
      out.disabled = true;
      out.note = 'Connect first.';
    } else if (!o.page) {
      out.disabled = true;
      out.note = 'Corvo can’t read this page (a browser or Corvo page, or opened before the extension loaded: reload it).';
    } else if (o.page.skip) {
      out.disabled = true;
      out.note = 'Not reading this page: ' + o.page.skip + '.';
    }
    return out;
  }

  /** "$0.012" under ten cents, "$0.15" above, "$0" for nothing. */
  function costText(usd) {
    if (!usd) return '$0';
    return '$' + (usd < 0.1 ? usd.toFixed(3) : usd.toFixed(2));
  }

  return {
    hostBlocked,
    pageSkipReason,
    fieldSelector,
    guessLang,
    pageMode,
    flatten,
    locate,
    plan,
    glossLine,
    bucketLabel,
    EventLog,
    wordAt,
    sentenceAround,
    lexiconEntry,
    isFunctionWord,
    batches,
    worthReading,
    mustHold,
    takeBatch,
    pageUrlKey,
    pageActive,
    pageNext,
    pageButton,
    costText,
  };
});
