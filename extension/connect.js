/* Corvo Reader: on heycorvo.com/reader/connect, pass the reader token the page receives
 * (window.postMessage from the page's own script) to the extension. Only that page, on
 * the Corvo site (manifest content_scripts), and only messages from the page itself. */
window.addEventListener('message', (ev) => {
  if (ev.source !== window || ev.origin !== location.origin) return;
  const d = ev.data;
  if (!d || d.type !== 'corvo-reader-token' || typeof d.token !== 'string') return;
  chrome.runtime.sendMessage({
    type: 'connect',
    token: d.token,
    email: d.email,
    courses: d.courses,
    api: location.origin,
  });
});
