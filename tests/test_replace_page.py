"""The lesson page's "Make a new version" (app.js; replace.py), run in node with a stub DOM.

From a lesson's 💬 form, for someone who may change the course's settings: a first tap
arms it, a second posts POST /courses/<c>/replace; the lesson's row says how it's going
and the page looks again while a new version is being made.
"""

from __future__ import annotations

import json
import subprocess

from tests.test_signin_page import HARNESS, WEB, needs_node

# The sign-in page's harness, with what this needs: texts given to new elements, timers
# that can be run by hand, and a scenario after the page has loaded.
SCENARIO = r"""
const texts = [];
const timers = [];
document.createElement = () => new Proxy(stub(), {
  set(t, k, v) { if (k === "textContent") texts.push(v); t[k] = v; return true; },
});
global.setTimeout = (fn, ms) => { timers.push(ms); return timers.length; };
global.clearTimeout = () => {};
"""

RUN = r"""
(async () => {
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  out.texts = texts.slice();
  out.timers = timers.slice();
  openFeedback({ lesson: { id: "es-0001", title: "At the bike shop" } });
  out.shown = els["fb-replace"].hidden === false;
  out.hint = els["fb-replace-hint"].textContent;
  await els["fb-replace-go"].onclick();
  out.armed = els["fb-replace-go"].textContent;
  out.postsAfterOne = calls.filter((c) => c.method === "POST").length;
  await els["fb-replace-go"].onclick();
  out.after = els["fb-replace-hint"].textContent;
  out.goHidden = els["fb-replace-go"].hidden;
  process.stdout.write(JSON.stringify(out));
})();
"""


def run(replies: dict) -> dict:
    harness = HARNESS.replace(
        'eval(fs.readFileSync(web + "/app.js", "utf8"));', SCENARIO + "\n" + "__APP__"
    )
    head, _, _ = harness.partition("setTimeout(() => {\n  out.url")
    script = head.replace("__APP__", 'eval(fs.readFileSync(web + "/app.js", "utf8") + RUN_SRC);')
    script = script.replace(
        "const fs = require", f"const RUN_SRC = {json.dumps(RUN)};\nconst fs = require"
    )
    proc = subprocess.run(
        ["node", "-e", script, str(WEB), "https://heycorvo.com/c/learner-es", json.dumps(replies)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


LESSONS = {
    "course": "learner-es",
    "title": "Spanish",
    "feed": None,
    "can_edit": True,
    "lessons": [{"id": "es-0001", "title": "At the bike shop", "date": "2026-11-09",
                 "duration_s": 600, "audio": None, "pdf": None, "heard": False}],
}  # fmt: skip


@needs_node
def test_two_taps_ask_for_a_new_version_and_the_row_follows_it():
    lessons = {**LESSONS, "replace": {"lesson": "es-0001", "status": "working", "at": "x"}}
    out = run(
        {
            "/courses/learner-es/lessons": [200, lessons],
            "/courses/learner-es/review": [200, {"cards": [], "settings": {}}],
            "/courses/learner-es/replace": [202, {"replace": {"status": "queued"}}],
        }
    )
    assert "Making a new version…" in out["texts"]  # on the lesson's row
    assert 20000 in out["timers"]  # and it looks again
    assert out["shown"] and out["hint"].startswith("Not happy with this lesson?")
    assert out["armed"] == "Yes, replace “At the bike shop”" and out["postsAfterOne"] == 0
    posts = [c for c in out["calls"] if c["method"] == "POST"]
    assert posts == [{"path": "/courses/learner-es/replace", "method": "POST",
                      "body": {"lesson": "es-0001"}}]  # fmt: skip
    assert out["after"].startswith("Making a new version of this lesson") and out["goHidden"]


@needs_node
def test_only_someone_who_may_change_the_course_sees_it():
    out = run(
        {
            "/courses/learner-es/lessons": [200, {**LESSONS, "can_edit": False}],
            "/courses/learner-es/review": [200, {"cards": [], "settings": {}}],
        }
    )
    assert not out["shown"]
    assert 20000 not in out["timers"]
