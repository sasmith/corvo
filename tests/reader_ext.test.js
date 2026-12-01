// Corvo Reader extension logic (extension/logic.js) under node: `node --test tests/`.
// tests/test_reader.py runs this file and checks the privacy list against the server's.
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');

const L = require(path.join(__dirname, '..', 'extension', 'logic.js'));
const skip = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'extension', 'privacy.json'), 'utf8'));

test('pages never read', () => {
  const r = (url, opts) => L.pageSkipReason(url, opts || {}, skip);
  assert.equal(r('https://en.wikipedia.org/wiki/Axolotl'), null);
  assert.equal(r('https://text.npr.org/nx-s1-1'), null);
  assert.match(r('chrome://settings'), /scheme/);
  assert.match(r('chrome-extension://abc/popup.html'), /scheme/);
  assert.match(r('file:///Users/x/a.html'), /scheme/);
  assert.match(r('about:blank'), /scheme/);
  assert.match(r('https://en.wikipedia.org/', { incognito: true }), /incognito/);
  assert.match(r('https://shop.example.com/checkout', { fields: true }), /sensitive/);
  assert.match(r('https://mail.google.com/mail/u/0'), /mail.google.com/);
  assert.match(r('https://www.chase.com/'), /chase.com/);
  assert.match(r('https://secure.chase.com/web/auth'), /chase.com/);
  assert.match(r('https://www.paypal.com/myaccount'), /paypal.com/);
  assert.match(r('https://online.mybank.co.uk/'), /bank/);
  assert.match(r('https://webmail.example.org/'), /webmail/);
  assert.match(r('https://accounts.example.com/login'), /accounts/);
  assert.match(r('https://heycorvo.com/c/alex-es'), /heycorvo/);
});

test('field selector covers password and card fields', () => {
  const sel = L.fieldSelector(skip);
  assert.ok(sel.includes('input[type=password]'));
  assert.ok(sel.includes('input[autocomplete^=cc-]'));
});

test('page mode: English weaves, the course language looks up, others are left alone', () => {
  const en = 'The city is the capital of the country and it has a long history with many ' +
    'people who live there and work in the old town that was built for the king.';
  const es = 'La ciudad es la capital del país y tiene una historia larga con muchas personas ' +
    'que viven allí y trabajan en el centro de la ciudad para la gente.';
  const fr = 'La ville est la capitale du pays et elle a une longue histoire avec des gens ' +
    'qui vivent dans le centre et pour les touristes une belle cathédrale est dans la ville.';
  assert.equal(L.pageMode('en', en, 'es'), 'weave');
  assert.equal(L.pageMode('', en, 'es'), 'weave');
  assert.equal(L.pageMode('en', es, 'es'), 'lookup'); // the text wins over a wrong lang attr
  assert.equal(L.pageMode('es-MX', 'short', 'es'), 'lookup');
  assert.equal(L.pageMode('fr', fr, 'es'), null);
  assert.equal(L.pageMode('', 'short', 'es'), null);
});

test('flatten collapses whitespace and maps back to text nodes', () => {
  const f = L.flatten(['  The old ', 'house\n  is ', 'big.  ']);
  assert.equal(f.text, 'The old house is big.');
  const i = f.text.indexOf('house');
  assert.deepEqual(L.locate(f, i, i + 5), { node: 1, from: 0, to: 5 });
  const j = f.text.indexOf('old');
  assert.deepEqual(L.locate(f, j, j + 3), { node: 0, from: 6, to: 9 });
  // across two nodes: not applied
  const k = f.text.indexOf('old house');
  assert.equal(L.locate(f, k, k + 9), null);
});

test('plan keeps located, ordered, matching spans', () => {
  const f = L.flatten(['I live in the house with my brother.']);
  const t = f.text;
  const span = (en, tl) => ({ en, tl, start: t.indexOf(en), end: t.indexOf(en) + en.length });
  const out = L.plan(f, [
    span('the house', 'la casa'),
    span('the house', 'la casa'), // overlaps the first
    { en: 'brother', tl: 'hermano', start: 3, end: 10 }, // offsets don't match the text
    span('my brother', 'mi hermano'),
  ]);
  assert.deepEqual(out.map((s) => s.tl), ['la casa', 'mi hermano']);
  assert.equal(out[0].from, t.indexOf('the house'));
});

test('gloss lines', () => {
  assert.equal(L.glossLine({ lemma: 'casa', form: 'casas', pos: 'NOUN', gender: 'f', gloss: 'house' }), 'casas → casa, f., house');
  assert.equal(L.glossLine({ lemma: 'vivir', form: 'vivir', pos: 'VERB', gloss: 'to live' }), 'vivir, to live');
  assert.equal(L.bucketLabel('learning', true), 'learning · due');
});

test('event log: shown carries hovered and time on screen; short looks are dropped', () => {
  const log = new L.EventLog({ host: 'en.wikipedia.org', session: 's1' });
  const a = { tl: 'la casa', bucket: 'known', para: 'p1', items: [{ id: 'es:word:casa', lemma: 'casa', form: 'casa' }] };
  const b = { tl: 'el tren', bucket: 'learning', para: 'p1', items: [{ id: 'es:word:tren', lemma: 'tren', form: 'tren' }] };
  assert.equal(log.shown('k1', a, 1000), true);
  assert.equal(log.shown('k1', a, 1100), false);
  log.shown('k2', b, 1000);
  log.visibleFor('k1', 4000);
  log.visibleFor('k2', 500);
  log.hovered('k2', b, 2000, 900);
  log.action('added', b, 2100);
  const first = log.take(false, 1500);
  assert.deepEqual(first.map((e) => e.type), ['hovered', 'added']);
  assert.equal(first[0].ms, 900);
  assert.equal(first[0].host, 'en.wikipedia.org');
  const rest = log.take(true, 1500);
  assert.equal(rest.length, 1); // k2 was on screen 500 ms: not counted as read
  assert.deepEqual([rest[0].type, rest[0].lemma, rest[0].hovered, rest[0].ms], ['shown', 'casa', false, 4000]);
  assert.deepEqual(log.take(true, 1500), []);
  // a page left open: a shown span reports after maxOpenMs; one shown later waits
  log.shown('k3', a, 10000);
  log.visibleFor('k3', 2000);
  log.shown('k4', b, 69000);
  log.visibleFor('k4', 2000);
  const later = log.take(false, 1500, 70000, 60000);
  assert.deepEqual(later.map((e) => e.lemma), ['casa']);
  assert.equal(log.shown('k3', a, 71000), true); // seen again: a new sighting
});

test('word under the pointer, its sentence, and the lexicon by form', () => {
  const text = 'Vivimos en una casa. Las casas son bonitas.';
  assert.equal(L.wordAt(text, 12).word, 'una');
  assert.equal(L.wordAt(text, 14), null);
  assert.equal(L.wordAt(text, 26).word, 'casas');
  assert.equal(L.sentenceAround(text, 26), 'Las casas son bonitas.');
  const lex = { items: [{ lemma: 'casa', bucket: 'known' }, { lemma: 'bonito', bucket: 'learning' }], function_words: ['las', 'son'] };
  assert.equal(L.lexiconEntry(lex, 'casas').lemma, 'casa');
  assert.equal(L.lexiconEntry(lex, 'bonitas').lemma, 'bonito');
  assert.equal(L.lexiconEntry(lex, 'perro'), null);
  assert.equal(L.isFunctionWord(lex, 'Las'), true);
});

test('batches and which paragraphs are worth reading', () => {
  const items = [1, 2, 3, 4, 5, 6, 7].map((n) => ({ text: 'x'.repeat(n * 100) }));
  const b = L.batches(items, 3, 1000);
  assert.deepEqual(b.map((x) => x.length), [3, 2, 1, 1]);
  assert.equal(L.worthReading('Too short to bother.', 0), false);
  const long = 'word '.repeat(30);
  assert.equal(L.worthReading(long, 0), true);
  assert.equal(L.worthReading(long, long.length), false); // all links: a menu
});

test('a result for a paragraph on screen waits until it has left the screen', () => {
  const vh = 800;
  const on = { top: 100, bottom: 300, height: 200 };
  const partly = { top: 700, bottom: 900, height: 200 };
  const below = { top: 900, bottom: 1100, height: 200 };
  const above = { top: -400, bottom: -10, height: 390 };
  const hidden = { top: 0, bottom: 0, height: 0 };
  assert.equal(L.mustHold(on, vh, 5000, 1000), true);
  assert.equal(L.mustHold(partly, vh, 5000, 1000), true); // any part on screen counts
  assert.equal(L.mustHold(below, vh, 5000, 1000), false);
  assert.equal(L.mustHold(above, vh, 5000, 1000), false);
  assert.equal(L.mustHold(hidden, vh, 5000, 1000), false);
  assert.equal(L.mustHold(on, vh, 600, 1000), false); // within the load budget
});

test('requests take the queue in order, up to a size', () => {
  const q = [3, 3, 3, 9, 1].map((n, i) => ({ idx: i, text: 'x'.repeat(n * 100) }));
  assert.deepEqual(L.takeBatch(q, 16, 1000).map((x) => x.idx), [0, 1, 2]);
  assert.deepEqual(L.takeBatch(q, 16, 1000).map((x) => x.idx), [3, 4]);
  assert.equal(q.length, 0);
  const big = [{ text: 'x'.repeat(5000) }];
  assert.equal(L.takeBatch(big, 16, 1000).length, 1); // one too-long paragraph still goes
  const many = Array.from({ length: 20 }, () => ({ text: 'x' }));
  assert.equal(L.takeBatch(many, 16, 1000).length, 16);
  assert.equal(L.costText(0), '$0');
  assert.equal(L.costText(0.0123), '$0.012');
  assert.equal(L.costText(0.153), '$0.15');
});

test('"Translate this page": on for one document until reload or navigation', () => {
  const T = (entry, extra) =>
    L.pageNext(entry, Object.assign({ type: 'toggle', enabled: false, doc: 'd1', url: 'https://x.org/a#top', skip: '' }, extra));
  // global off: the toggle turns this page on, and again off (no entry left)
  const on = T(null);
  assert.deepEqual(on, { on: true, doc: 'd1', url: 'https://x.org/a#top' });
  assert.equal(L.pageActive(false, on), true);
  assert.equal(L.pageActive(false, null), false);
  assert.equal(T(on), null);
  // the same document saying hello again keeps it; a reload (new document) ends it
  assert.equal(L.pageNext(on, { type: 'hello', doc: 'd1' }), on);
  assert.equal(L.pageNext(on, { type: 'hello', doc: 'd2' }), null);
  // a #hash change keeps it; another path (pushState) ends it
  assert.equal(L.pageNext(on, { type: 'url', url: 'https://x.org/a#history' }), on);
  assert.equal(L.pageNext(on, { type: 'url', url: 'https://x.org/a' }), on);
  assert.equal(L.pageNext(on, { type: 'url', url: 'https://x.org/b' }), null);
  // the global switch or closing the tab ends it
  assert.equal(L.pageNext(on, { type: 'global' }), null);
  assert.equal(L.pageNext(on, { type: 'removed' }), null);
  // nothing to end: nothing happens
  assert.equal(L.pageNext(null, { type: 'hello', doc: 'd2' }), null);
  assert.equal(L.pageNext(null, { type: 'url', url: 'https://x.org/b' }), null);
  // global on: the toggle turns this page off, and back
  const off = T(null, { enabled: true });
  assert.deepEqual(off, { on: false, doc: 'd1', url: 'https://x.org/a#top' });
  assert.equal(L.pageActive(true, off), false);
  assert.equal(L.pageActive(true, null), true);
  assert.equal(T(off, { enabled: true }), null);
  // refused on a skipped page or without a content script
  assert.equal(T(null, { skip: 'skip list: chase.com' }), null);
  assert.equal(T(on, { skip: 'sensitive form field on the page' }), on);
  assert.equal(T(null, { doc: '' }), null);
});

test('the popup button: shown when the switch is off, disabled with a reason', () => {
  const B = (o) => L.pageButton(Object.assign({ enabled: false, connected: true, page: { skip: '' }, override: null, active: false }, o));
  assert.deepEqual(B({}), { show: true, label: 'Translate this page', disabled: false, note: '' });
  assert.equal(B({ active: true, override: { on: true } }).label, 'Stop translating this page');
  const skipped = B({ page: { skip: 'skip list: paypal.com' } });
  assert.equal(skipped.disabled, true);
  assert.match(skipped.note, /paypal\.com/);
  assert.equal(B({ page: null }).disabled, true); // chrome:// pages, the Corvo site
  assert.match(B({ page: null }).note, /can’t read/);
  assert.equal(B({ connected: false }).disabled, true);
  // global on: hidden, unless this page was turned off (then it turns it back on)
  assert.equal(B({ enabled: true, active: true }).show, false);
  const back = B({ enabled: true, override: { on: false } });
  assert.equal(back.show, true);
  assert.equal(back.label, 'Turn back on for this page');
});

test('hostBlocked for the parity check', () => {
  // tests/test_reader.py compares these with reader.host_blocked
  const hosts = (process.env.CORVO_HOSTS || '').split(',').filter(Boolean);
  if (!hosts.length) return;
  const out = {};
  for (const h of hosts) out[h] = L.hostBlocked(h, skip);
  fs.writeFileSync(process.env.CORVO_HOSTS_OUT, JSON.stringify(out));
});
