/* Corvo Reader service worker: settings, the reader token, and every call to the Corvo
 * API (content scripts never see the token). */
importScripts('logic.js');

const DEFAULTS = {
  enabled: true,
  density: 2,
  api: 'https://heycorvo.com',
  token: '',
  email: '',
  courses: [],
  course: '',
};
const CONNECT_ORIGINS = ['https://heycorvo.com', 'http://localhost', 'http://127.0.0.1'];
const LEXICON_MS = 10 * 60 * 1000;

let skipList = null;
let lexicon = null; // {course, at, data}
const pageStatus = new Map(); // tab id -> {text, cost, calls} for the popup

async function settings() {
  const s = await chrome.storage.local.get(Object.keys(DEFAULTS));
  return Object.assign({}, DEFAULTS, s);
}

async function privacy() {
  if (!skipList) skipList = await (await fetch(chrome.runtime.getURL('privacy.json'))).json();
  return skipList;
}

class ApiError extends Error {
  constructor(status, body) {
    super((body && body.error) || 'HTTP ' + status);
    this.status = status;
    this.body = body;
  }
}

async function api(method, path, body, raw) {
  const s = await settings();
  if (!s.token) throw new ApiError(401, { error: 'not connected' });
  const r = await fetch(s.api.replace(/\/$/, '') + path, {
    method,
    headers: Object.assign(
      { authorization: 'Bearer ' + s.token },
      body ? { 'content-type': 'application/json' } : {}
    ),
    body: body ? JSON.stringify(body) : undefined,
    credentials: 'omit',
  });
  if (raw && r.ok) return r;
  const out = await r.json().catch(() => ({}));
  if (!r.ok) {
    if (r.status === 401) await chrome.storage.local.set({ token: '' });
    throw new ApiError(r.status, out);
  }
  return out;
}

async function course() {
  const s = await settings();
  return s.course || (s.courses && s.courses[0]) || '';
}

async function getLexicon(fresh) {
  const c = await course();
  if (!fresh && lexicon && lexicon.course === c && Date.now() - lexicon.at < LEXICON_MS) {
    return lexicon.data;
  }
  const data = await api('GET', '/reader/lexicon?course=' + encodeURIComponent(c));
  lexicon = { course: c, at: Date.now(), data };
  return data;
}

function b64(buf) {
  let s = '';
  const bytes = new Uint8Array(buf);
  for (let i = 0; i < bytes.length; i += 0x8000) {
    s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  }
  return btoa(s);
}

function setBadge(tabId, text, color) {
  if (tabId == null) return;
  chrome.action.setBadgeText({ tabId, text }).catch(() => {});
  if (color) chrome.action.setBadgeBackgroundColor({ tabId, color }).catch(() => {});
}

async function handle(msg, sender) {
  const tabId = sender.tab && sender.tab.id;
  switch (msg.type) {
    case 'connect': {
      const origin = sender.url ? new URL(sender.url).origin : '';
      const host = origin.replace(/:\d+$/, '');
      if (!CONNECT_ORIGINS.includes(host) || !String(sender.url).includes('/reader/connect')) {
        throw new ApiError(403, { error: 'connect only from the Corvo site' });
      }
      const courses = Array.isArray(msg.courses) ? msg.courses : [];
      await chrome.storage.local.set({
        token: msg.token,
        email: msg.email || '',
        courses,
        course: courses[0] || '',
        api: msg.api || DEFAULTS.api,
      });
      lexicon = null;
      return { ok: true };
    }
    case 'state': {
      const s = await settings();
      return {
        enabled: s.enabled,
        density: s.density,
        connected: !!s.token,
        email: s.email,
        course: await course(),
        courses: s.courses,
        api: s.api,
        privacy: await privacy(),
        status: tabId != null ? (pageStatus.get(tabId) || {}).text || '' : '',
      };
    }
    case 'set': {
      const allowed = ['enabled', 'density', 'course', 'api'];
      const patch = {};
      for (const k of allowed) if (k in msg.values) patch[k] = msg.values[k];
      if ('api' in patch) Object.assign(patch, { token: '', email: '', courses: [], course: '' });
      await chrome.storage.local.set(patch);
      lexicon = null;
      const tabs = await chrome.tabs.query({});
      for (const t of tabs) chrome.tabs.sendMessage(t.id, { type: 'settings', values: patch }).catch(() => {});
      return { ok: true };
    }
    case 'disconnect':
      await chrome.storage.local.set({ token: '', email: '', courses: [], course: '' });
      return { ok: true };
    case 'status': {
      const st = { text: msg.text, cost: msg.cost, calls: msg.calls };
      pageStatus.set(tabId, st);
      // The worker may be stopped between messages; the popup reads it back from here.
      if (tabId != null) chrome.storage.session.set({ ['tab' + tabId]: st }).catch(() => {});
      setBadge(tabId, msg.badge || '', msg.color);
      return { ok: true };
    }
    case 'popupStatus': {
      const key = 'tab' + msg.tabId;
      const kept = await chrome.storage.session.get(key).catch(() => ({}));
      return pageStatus.get(msg.tabId) || kept[key] || { text: '' };
    }
    case 'lexicon':
      return await getLexicon(!!msg.fresh);
    case 'translate':
      return await api('POST', '/reader/translate', {
        course: await course(),
        host: msg.host,
        density: (await settings()).density,
        paragraphs: msg.paragraphs,
      });
    case 'lookup':
      return await api('POST', '/reader/lookup', {
        course: await course(),
        host: msg.host,
        word: msg.word,
        sentence: msg.sentence,
      });
    case 'events':
      return await api('POST', '/reader/events', { course: await course(), events: msg.events });
    case 'card': {
      const out = await api('POST', '/reader/card', Object.assign({ course: await course() }, msg.card));
      lexicon = null;
      return out;
    }
    case 'known': {
      const out = await api('POST', '/reader/known', {
        course: await course(),
        lemma: msg.lemma,
        gloss: msg.gloss,
        known: msg.known,
      });
      lexicon = null;
      return out;
    }
    case 'audio': {
      const q = '?course=' + encodeURIComponent(await course()) + '&text=' + encodeURIComponent(msg.text);
      const r = await api('GET', '/reader/audio' + q, null, true);
      return { url: 'data:audio/mpeg;base64,' + b64(await r.arrayBuffer()) };
    }
    default:
      throw new ApiError(400, { error: 'unknown message ' + msg.type });
  }
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  handle(msg, sender).then(
    (out) => reply({ ok: true, out }),
    (e) => reply({ ok: false, status: e.status || 0, error: e.message, body: e.body || null })
  );
  return true; // async reply
});

chrome.tabs.onRemoved.addListener((tabId) => {
  pageStatus.delete(tabId);
  chrome.storage.session.remove('tab' + tabId).catch(() => {});
});
