const send = (msg) => new Promise((res) => chrome.runtime.sendMessage(msg, (r) => res(r || {})));
const $ = (id) => document.getElementById(id);
const LEVELS = { 1: 'very light', 2: 'light', 3: 'medium', 4: 'heavy', 5: 'very heavy' };
let shortcut = 'Alt+Shift+R';
chrome.commands.getAll((cmds) => {
  const c = (cmds || []).find((x) => x.name === 'toggle-page');
  shortcut = c && c.shortcut ? c.shortcut : 'none set (chrome://extensions/shortcuts)';
});

async function load() {
  const r = await send({ type: 'state' });
  if (!r.ok) return;
  const s = r.out;
  $('enabled').checked = s.enabled;
  $('density').value = s.density;
  $('dval').textContent = s.density + ' (' + LEVELS[s.density] + ')';
  $('api').value = s.api;
  $('account').textContent = s.connected
    ? 'Signed in as ' + s.email + (s.course ? ' · ' + s.course : '')
    : 'Not connected.';
  $('disconnect').hidden = !s.connected;
  const forced = Number(new URLSearchParams(location.search).get('tab')); // tests: popup.html?tab=<id>
  const [tab] = forced ? [{ id: forced }] : await chrome.tabs.query({ active: true, currentWindow: true });
  const ps = tab ? await send({ type: 'pageState', tabId: tab.id }) : {};
  const p = (ps.ok && ps.out) || { page: null, override: null, active: s.enabled };
  const b = CorvoLogic.pageButton({
    enabled: s.enabled,
    connected: s.connected,
    page: p.page,
    override: p.override,
    active: p.active,
  });
  $('pagebox').hidden = !b.show;
  $('page').textContent = b.label;
  $('page').disabled = b.disabled;
  $('pagenote').textContent = b.note || (b.show && !b.disabled ? 'Shortcut: ' + shortcut + ' · or right-click → Corvo' : '');
  $('page').onclick = async () => {
    $('page').disabled = true;
    const r = await send({ type: 'togglePage', tabId: tab.id });
    if (r.ok && r.out.done) return void setTimeout(load, 300);
    $('pagenote').textContent = (r.ok ? r.out.error : r.error) || 'Failed.';
  };
  if (tab) {
    const st = await send({ type: 'popupStatus', tabId: tab.id });
    const out = (st.ok && st.out) || {};
    $('status').textContent = out.text || 'Nothing on this page yet.';
    $('cost').textContent =
      out.cost != null
        ? 'This page: ' + CorvoLogic.costText(out.cost) +
          (out.calls ? ' (' + out.calls + (out.calls === 1 ? ' call)' : ' calls)') : '')
        : '';
  }
}

$('enabled').onchange = (e) => send({ type: 'set', values: { enabled: e.target.checked } }).then(load);
$('density').oninput = (e) => ($('dval').textContent = e.target.value + ' (' + LEVELS[e.target.value] + ')');
$('density').onchange = (e) => send({ type: 'set', values: { density: Number(e.target.value) } }).then(load);
$('connect').onclick = async () => {
  const r = await send({ type: 'state' });
  chrome.tabs.create({ url: r.out.api.replace(/\/$/, '') + '/reader/connect' });
};
$('disconnect').onclick = () => send({ type: 'disconnect' }).then(load);
$('saveApi').onclick = () => send({ type: 'set', values: { api: $('api').value.trim() } }).then(load);
load();
