"""FSRS scheduling: srs.py (server) and ts-fsrs via data/web/review.js (page) agree."""

import json
import random
import shutil
import subprocess
from pathlib import Path

import fsrs
import pytest

from comenius import srs

WEB = Path(__file__).resolve().parent.parent / "src" / "comenius" / "data" / "web"
T0 = 1_792_800_000_000  # 2026-10-24, mid-morning UTC
NODE = shutil.which("node")


def sequences(n: int, seed: int = 7) -> list[dict]:
    """Random but realistic review histories: on time, early, late, across midnight."""
    rng = random.Random(seed)
    out = []
    for _ in range(n):
        at = T0 + rng.randrange(0, srs.DAY)
        steps, card = [], None
        sched = srs.Scheduler()
        for _ in range(rng.randrange(3, 25)):
            grade = rng.choices([1, 2, 3, 4], weights=[2, 2, 6, 1])[0]
            steps.append({"grade": grade, "at": at})
            card = sched.review(card, grade, at)
            how = rng.random()
            if how < 0.6:  # some time after it's due
                at = max(at + 1000, card["due"]) + rng.randrange(0, 3 * srs.DAY)
            elif how < 0.8:  # early
                at = at + rng.randrange(1000, max(2000, card["due"] - at + 1))
            else:  # minutes later
                at = at + rng.randrange(1, 40) * srs.MINUTE
        out.append({"retention": rng.choice([0.9, 0.9, 0.85, 0.95]), "reviews": steps})
    return out


def py_run(seq: dict) -> list[dict]:
    sched = srs.Scheduler(srs.Settings(desired_retention=seq["retention"]))
    card, states = None, []
    for r in seq["reviews"]:
        card = sched.review(card, r["grade"], r["at"])
        states.append(card)
    return states


JS = """
const R = require(process.argv[1] + "/review.js");
const seqs = JSON.parse(require("fs").readFileSync(0, "utf8"));
const out = seqs.map((s) => {
  const f = R.scheduler({ fsrs: s.settings });
  let card = null;
  return s.reviews.map((r) => (card = R.review(f, card, r.grade, r.at)));
});
process.stdout.write(JSON.stringify(out));
"""


def js_run(seqs: list[dict]) -> list[list[dict]]:
    payload = [
        {
            "settings": srs.Settings(desired_retention=s["retention"]).to_json(),
            "reviews": s["reviews"],
        }
        for s in seqs
    ]
    proc = subprocess.run(
        [NODE, "-e", JS, str(WEB)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_defaults_match_py_fsrs_and_ts_fsrs():
    assert srs.Settings().parameters == tuple(fsrs.scheduler.DEFAULT_PARAMETERS)
    assert srs.Settings().desired_retention == 0.9
    js = (WEB / "ts-fsrs.js").read_text()
    assert f'const version="{srs.TS_FSRS_VERSION}"' in js


def test_learning_steps_and_graduation():
    s = srs.Scheduler()
    c = s.review(None, srs.GOOD, T0)
    assert (c["state"], c["step"], c["due"] - T0) == (srs.LEARNING, 1, 10 * srs.MINUTE)
    hard = s.review(None, srs.HARD, T0)
    assert hard["due"] - T0 == 6 * srs.MINUTE  # (1 + 10) / 2, rounded as ts-fsrs does
    c = s.review(c, srs.GOOD, T0 + 10 * srs.MINUTE)
    assert c["state"] == srs.REVIEW and c["scheduled_days"] >= 1
    lapse = s.review(c, srs.AGAIN, c["due"])
    assert lapse["state"] == srs.RELEARNING and lapse["lapses"] == 1
    assert lapse["due"] - c["due"] == 10 * srs.MINUTE


def test_review_intervals_keep_hard_good_easy_order():
    s = srs.Scheduler()
    c = s.review(s.review(None, srs.GOOD, T0), srs.GOOD, T0 + 10 * srs.MINUTE)
    at = c["due"]
    days = [s.review(c, g, at)["scheduled_days"] for g in (srs.HARD, srs.GOOD, srs.EASY)]
    assert days[0] < days[1] < days[2]


@pytest.mark.skipif(NODE is None, reason="needs node for ts-fsrs")
def test_python_and_ts_fsrs_give_the_same_due_dates():
    seqs = sequences(300)
    js = js_run(seqs)
    compared = 0
    for seq, js_states in zip(seqs, js, strict=True):
        for py, j in zip(py_run(seq), js_states, strict=True):
            for k in ("due", "state", "step", "reps", "lapses", "last_review", "scheduled_days"):
                assert py[k] == j[k], (k, py, j)
            assert py["stability"] == pytest.approx(j["stability"], abs=1e-8)
            assert py["difficulty"] == pytest.approx(j["difficulty"], abs=1e-8)
            compared += 1
    assert compared > 2000
