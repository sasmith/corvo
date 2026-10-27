"""The sign-in page's emailed-link path (app.js), run in node with a stub DOM.

Regression: the page at /auth/link?t=… never posted the token. It loaded /me like
any other page, got a 401 and showed the email form, so the link didn't sign anyone in
(Alex, desktop Safari). The server half was fine; only the page was wrong.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / "src" / "corvo" / "data" / "web"

# A minimal browser: every element is a stub that accepts any property or method call;
# fetch answers from `replies` (path -> [status, body]) and records each request.
HARNESS = r"""
const fs = require("fs");
const [web, href, repliesJSON] = process.argv.slice(1);
const replies = JSON.parse(repliesJSON);
const calls = [];
const out = { calls, reloads: 0, title: null, note: null, emailFormShown: false };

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
      if (id === "title" && k === "textContent") out.title = v;
      if (id === "note" && k === "textContent") out.note = v;
      if (id === "email-form" && k === "hidden" && v === false) out.emailFormShown = true;
      return true;
    },
    apply() { return stub(); },
  });
  fn.props = { value: "", textContent: "", hidden: true };
  return el;
}
const els = {};
const url = new URL(href);
const loc = {
  get href() { return url.href; }, get pathname() { return url.pathname; },
  get search() { return url.search; }, get hash() { return url.hash; },
  get origin() { return url.origin; },
  reload() { out.reloads++; },
};
const mem = {};
global.window = global;
global.AUTH = { signin: true, turnstile: null };
global.location = loc;
global.history = { replaceState(_s, _t, u) { const n = new URL(u, url); url.href = n.href; } };
global.localStorage = {
  getItem: (k) => (k in mem ? mem[k] : null), setItem: (k, v) => { mem[k] = String(v); },
  removeItem: (k) => { delete mem[k]; },
};
Object.defineProperty(global, "navigator", { value: { onLine: true }, configurable: true });
global.document = {
  getElementById: (id) => (els[id] ||= stub(id)),
  querySelector: () => null, querySelectorAll: () => [], createElement: () => stub(),
  addEventListener() {}, hidden: false, title: "",
};
global.addEventListener = () => {};
global.setInterval = () => 0;
global.Audio = function () { return stub(); };
global.fetch = async (u, opts = {}) => {
  const path = new URL(u, url).pathname;
  const body = opts.body ? JSON.parse(opts.body) : null;
  calls.push({ path, method: opts.method || "GET", body });
  const [status, reply] = replies[path] || [404, { error: "not found" }];
  return { ok: status < 400, status, headers: { get: () => null },
           json: async () => reply };
};
eval(fs.readFileSync(web + "/app.js", "utf8"));
setTimeout(() => {
  out.url = url.pathname + url.search;
  out.signedIn = mem["corvo-signed-in"] || null;
  process.stdout.write(JSON.stringify(out));
}, 50);
"""


def run_page(href: str, replies: dict[str, list]) -> dict:
    proc = subprocess.run(
        ["node", "-e", HARNESS, str(WEB), href, json.dumps(replies)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")


@needs_node
def test_link_page_posts_the_token_and_signs_in():
    out = run_page(
        "https://heycorvo.com/auth/link?t=tok123",
        {
            "/auth/link": [200, {"email": "a@example.com", "next": "/c/alex-es"}],
            "/me": [401, {"error": "sign in"}],
        },
    )
    first = out["calls"][0]
    assert first == {"path": "/auth/link", "method": "POST", "body": {"t": "tok123"}}
    assert "/me" not in [c["path"] for c in out["calls"]]  # no 401 → email form detour
    assert out["signedIn"] == "a@example.com"
    assert out["url"] == "/c/alex-es" and out["reloads"] == 1
    assert not out["emailFormShown"]


@needs_node
def test_used_or_expired_link_says_so_and_offers_a_new_one():
    out = run_page(
        "https://heycorvo.com/auth/link?t=used",
        {"/auth/link": [400, {"error": "That code or link didn't work, or has expired."}]},
    )
    assert out["calls"][0]["path"] == "/auth/link"
    assert out["note"].startswith("This sign-in link has expired or was already used")
    assert out["emailFormShown"] and out["reloads"] == 0
    assert out["url"] == "/"  # the spent token is out of the address


@needs_node
def test_link_page_without_a_token_does_not_fall_back_silently():
    out = run_page("https://heycorvo.com/auth/link", {"/me": [401, {}]})
    assert out["calls"] == []
    assert out["note"].startswith("This sign-in link has expired or was already used")


@needs_node
def test_home_page_still_loads_the_list():
    me = {"email": "a@example.com", "courses": []}
    out = run_page("https://heycorvo.com/", {"/me": [200, me]})
    assert [c["path"] for c in out["calls"]][:1] == ["/me"]
    assert "/auth/link" not in [c["path"] for c in out["calls"]]
