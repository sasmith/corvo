"""Fitting FSRS to a learner's own reviews (fsrs_fit.py), the "speaking" focus (new-card
order, the daily split, receptive cards graduating sooner) and the retire suggestion
(reviews.suggest_retire, review.js suggestRetire)."""

from __future__ import annotations

import json
import random
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from corvo import fsrs_fit, reviews, srs
from corvo.storage import LocalStorage, ReadOnlyStorage
from tests.test_cloud import lambda_env  # noqa: F401  (fixture)
from tests.test_listened import aws  # noqa: F401  (fixture)
from tests.test_reviews import T0, _cfg, _deck, _r

WEB = Path(__file__).resolve().parent.parent / "src" / "corvo" / "data" / "web"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
# An "easy" learner: what they rate Easy on first sight they keep ~45 days (the FSRS-6
# default says 8), and they forget more slowly than the defaults expect.
TRUE_W = list(fsrs_fit.DEFAULTS)
TRUE_W[3] = 45.0
TRUE_W[20] = 0.25


def learner_log(cards: int = 300, days: int = 45, seed: int = 3) -> list[dict]:
    """A review log as the page would write it: an easy learner (TRUE_W) reviewing
    every card on the day it falls due under the default scheduler, 20 new cards a day."""
    rng = random.Random(seed)
    sched, truth = srs.Scheduler(), srs.Scheduler(srs.Settings(parameters=tuple(TRUE_W)))
    state: dict[str, dict] = {}
    mem: dict[str, dict] = {}
    log: list[dict] = []
    for day in range(days):
        at = T0 + day * srs.DAY + 3_600_000
        due = [c for c in state if state[c]["due"] < T0 + (day + 1) * srs.DAY]
        fresh = [f"n{i}/{i % 2}" for i in range(day * 20, min(cards, day * 20 + 20))]
        for cid in due + fresh:
            for _ in range(6):  # learning steps the same day
                m = mem.get(cid)
                if m is None:
                    g = rng.choices([1, 3, 4], weights=[1, 5, 4])[0]
                else:
                    t = at // srs.DAY - m["last_review"] // srs.DAY
                    remembered = rng.random() < truth.forgetting_curve(t, m["stability"])
                    g = rng.choices([3, 4], weights=[1, 1])[0] if remembered else 1
                state[cid] = sched.review(state.get(cid), g, at)
                mem[cid] = truth.review(m, g, at)
                log.append(_r(len(log), cid, g, at))
                at += 60_000
                if state[cid]["state"] == srs.REVIEW:
                    break
                at = max(at, state[cid]["due"])
    return log


@pytest.fixture(scope="module")
def fixture_log() -> list[dict]:
    return learner_log()


@pytest.fixture
def store(tmp_path):
    return LocalStorage(tmp_path / "store")


def _put_log(cfg, store, log):
    body = "".join(json.dumps(e) + "\n" for e in log)
    store.put(cfg.storage_key(*reviews.LOG), body.encode())


# -- the optimizer ---------------------------------------------------------------------


def test_the_optimizer_fits_an_easy_learner_better_than_the_defaults(fixture_log):
    doc = fsrs_fit.fit(fixture_log)
    assert doc["reviews"] >= fsrs_fit.MIN_REVIEWS
    assert doc["status"] == "fitted" and doc["library"].startswith("fsrs-rs-python 0.9")
    w = doc["parameters"]
    assert len(w) == 21 and tuple(w) == fsrs_fit.clean(w)  # rounded and inside the bounds
    assert doc["log_loss"]["fitted"] < doc["log_loss"]["defaults"]
    # It learnt what's true of this learner: Easy cards last far longer than 8 days.
    assert w[3] > 2 * fsrs_fit.DEFAULTS[3]
    # Both schedulers accept them as they are (py-fsrs checks the bounds).
    srs.Scheduler(srs.Settings(parameters=tuple(w)))


def test_parameters_in_use_are_kept_unless_the_new_ones_predict_better(fixture_log):
    first = tuple(fsrs_fit.fit(fixture_log)["parameters"])
    again = fsrs_fit.fit(fixture_log, previous=first)
    assert again["status"] == "fitted" and "previous" in again["log_loss"]
    best = min(again["log_loss"].values())
    assert again["log_loss"]["fitted" if again["parameters"] != list(first) else "previous"] == best


def test_too_few_reviews_keep_the_defaults(fixture_log, store):
    cfg = _cfg()
    few = [e for e in fixture_log if e["at"] < T0 + 6 * srs.DAY]
    doc = fsrs_fit.fit(few)
    assert doc["status"] == "too_few" and doc["parameters"] is None
    assert doc["reviews"] < fsrs_fit.MIN_REVIEWS
    _put_log(cfg, store, few)
    fsrs_fit.run(cfg, store)
    assert fsrs_fit.fitted_parameters(cfg, store) is None
    assert reviews.settings_for(cfg, store).parameters == fsrs_fit.DEFAULTS


def test_clean_keeps_parameters_both_schedulers_accept():
    w = list(fsrs_fit.DEFAULTS)
    w[3], w[19], w[7] = 250.0, 0.0, 0.123456
    out = fsrs_fit.clean(w)
    assert out is not None
    assert out[3] == 100.0  # py-fsrs's ceiling for an initial stability
    assert out[19] == 0.01  # ts-fsrs's floor with short-term steps on
    assert out[7] == 0.1235
    assert fsrs_fit.clean(w[:20]) is None and fsrs_fit.clean(["x"] * 21) is None
    assert fsrs_fit.clean([float("nan")] * 21) is None


# -- storage, the weekly refit and the fallback -----------------------------------------


def test_a_fit_is_stored_used_and_redone_weekly(fixture_log, store, script, tmp_path):
    cfg = _cfg()
    _put_log(cfg, store, fixture_log)
    before = reviews.rebuild(cfg, store).cards
    old_print = json.loads(store.get(cfg.storage_key(*reviews.STATE)))["scheduler"]
    now = datetime.fromtimestamp((T0 + 46 * srs.DAY) / 1000, UTC)

    doc = fsrs_fit.run(cfg, store, now=now)
    assert doc is not None and doc["status"] == "fitted"
    assert doc["checked_at"] == doc["fitted_at"] == now.isoformat(timespec="seconds")
    w = fsrs_fit.fitted_parameters(cfg, store)
    assert w == tuple(doc["parameters"])
    # The card state is rebuilt with them, and says so.
    state = json.loads(store.get(cfg.storage_key(*reviews.STATE)))
    assert state["scheduler"] != old_print
    assert state["scheduler"] == reviews.scheduler_for(cfg, store).fingerprint()
    after = state["cards"]
    assert after.keys() == before.keys()
    assert sum(a["scheduled_days"] for a in after.values()) > sum(
        b["scheduled_days"] for b in before.values()
    )  # an easy learner: longer intervals
    # The page gets the same parameters.
    _deck(script, tmp_path, store, cfg)
    view = reviews.review_view(cfg, store, [script.id], {script.id})
    assert view["settings"]["fsrs"]["w"] == list(w)

    # Not again for a week; then refitted (same data: same parameters, fitted_at kept).
    assert fsrs_fit.run(cfg, store, now=now + timedelta(days=3)) is None
    later = fsrs_fit.run(cfg, store, now=now + timedelta(days=7))
    assert later is not None and later["parameters"] == doc["parameters"]
    assert later["fitted_at"] == doc["fitted_at"] and later["checked_at"] > doc["checked_at"]

    # Fitting turned off: the defaults, and the state follows.
    cfg.review.fit_parameters = False
    assert reviews.settings_for(cfg, store).parameters == fsrs_fit.DEFAULTS
    assert reviews.read_state(cfg, store) == {
        k: v for k, v in reviews.replay(fixture_log, reviews.scheduler_for(cfg)).cards.items()
    }
    off = fsrs_fit.run(cfg, store, now=now, force=True)
    assert off is not None and off["status"] == "off"


def test_intervals_are_capped_at_max_interval_days(fixture_log, store):
    cfg = _cfg("speaking")
    assert cfg.review.max_interval_days == 180  # the default while fits are young
    _put_log(cfg, store, fixture_log)
    fsrs_fit.run(cfg, store, force=True)
    sched = reviews.scheduler_for(cfg, store)
    assert sched.main.settings.parameters != tuple(fsrs_fit.DEFAULTS)  # fitted
    for cid in ("e/0", "e/1"):
        s, card, at = sched.for_card(cid), None, T0
        assert s.settings.maximum_interval == 180
        longest = 0
        for _ in range(6):  # Easy every time: uncapped, these run to years
            card = s.review(card, srs.EASY, at)
            longest = max(longest, card["scheduled_days"])
            at = card["due"]
        # The cap, plus at most 2 days where Hard < Good < Easy must stay apart (as in
        # ts-fsrs and Anki).
        assert 180 <= longest <= 182
    assert reviews.review_view(cfg, store, [], set())["settings"]["fsrs"]["maximum_interval"] == 180
    cfg.review.max_interval_days = 400
    assert reviews.settings_for(cfg, store).maximum_interval == 400


def test_focus_defaults_to_even():
    from corvo.config import ReviewConfig

    assert ReviewConfig().focus == "even"
    assert reviews.scheduler_for(_cfg()).receptive is None


def test_a_broken_fit_file_falls_back_to_the_defaults(store):
    cfg = _cfg()
    store.put(cfg.storage_key(*fsrs_fit.FIT), b"{not json")
    assert fsrs_fit.fitted_parameters(cfg, store) is None
    store.put(cfg.storage_key(*fsrs_fit.FIT), json.dumps({"parameters": [1, 2, 3]}).encode())
    assert fsrs_fit.fitted_parameters(cfg, store) is None
    assert reviews.settings_for(cfg, store).parameters == fsrs_fit.DEFAULTS
    assert fsrs_fit.is_due(None, datetime.now(UTC))


def test_read_only_storage_never_writes(fixture_log, store):
    cfg = _cfg()
    _put_log(cfg, store, fixture_log)
    ro = ReadOnlyStorage(store)
    reviews.read_state(cfg, ro)
    assert not store.exists(cfg.storage_key(*reviews.STATE))  # the rebuild stayed in memory
    assert ro.exists(cfg.storage_key(*reviews.STATE))


def test_the_dispatcher_refits_courses_weekly(lambda_env, fixture_log):  # noqa: F811
    from corvo import cloud

    aws_lambda, _, _ = lambda_env
    cfg = aws_lambda.course_cfg("alex-es")
    store = cloud._store(cfg)
    _put_log(cfg, store, fixture_log)
    sent = aws_lambda.dispatch({})
    assert sent["_fsrs"]["alex-es"] == "fitted", sent
    assert sent["_fsrs"]["learner-es"] == "too_few"  # no reviews yet
    assert fsrs_fit.fitted_parameters(cfg, store) is not None
    assert aws_lambda.dispatch({})["_fsrs"] == {"alex-es": "not due", "learner-es": "not due"}


# -- the "speaking" focus ---------------------------------------------------------------


def test_speaking_orders_each_lessons_production_cards_first(script, tmp_path, store):
    cfg = _cfg("speaking")
    notes = _deck(script, tmp_path, store, cfg)
    view = reviews.review_view(cfg, store, [script.id], {script.id})
    ids = [c["id"] for c in view["cards"]]
    say = [n.card_ids()[1] for n in notes if n.kind == "sentence" and n.produce]
    give = [n.card_ids()[1] for n in notes if n.kind == "vocab" and n.produce]
    hear = [n.card_ids()[0] for n in notes if n.kind == "sentence"]
    know = [n.card_ids()[0] for n in notes if n.kind == "vocab"]
    assert say and give and hear and know
    assert ids == say + give + hear + know
    s = view["settings"]
    assert s["focus"] == "speaking" and s["receptive_share"] == reviews.RECEPTIVE_SHARE
    assert s["fsrs_receptive"]["learning_steps"] == ["10m"]
    assert s["fsrs_receptive"]["request_retention"] == 0.85
    assert s["fsrs"]["learning_steps"] == ["1m", "10m"]
    assert s["retire_suggest"] == {"easy_run": 3, "stability": 365.0}
    even = reviews.review_view(_cfg("even"), store, [script.id], {script.id})["settings"]
    assert "fsrs_receptive" not in even and even["focus"] == "even"


def test_receptive_cards_graduate_faster_when_speaking():
    cfg = _cfg("speaking")
    sched = reviews.scheduler_for(cfg)
    word_seen = sched.for_card("g/0").review(None, srs.GOOD, T0)
    word_said = sched.for_card("g/1").review(None, srs.GOOD, T0)
    assert word_seen["state"] == srs.REVIEW and word_seen["scheduled_days"] >= 1  # one Good
    assert word_said["state"] == srs.LEARNING  # production keeps its 1m/10m steps
    # Later intervals are longer too (retention 0.85 instead of 0.9).
    later = [
        sched.for_card(c).review(word_seen, srs.GOOD, word_seen["due"]) for c in ("g/0", "g/1")
    ]
    assert later[0]["scheduled_days"] > later[1]["scheduled_days"]
    # A replay schedules each card with its own scheduler.
    log = [_r(1, "g/0", 3, T0), _r(2, "g/1", 3, T0 + 1000)]
    cards = reviews.replay(log, sched).cards
    assert cards["g/0"]["state"] == srs.REVIEW and cards["g/1"]["state"] == srs.LEARNING
    assert reviews.scheduler_for(_cfg("even")).receptive is None


def _js(code: str, *args: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", code, str(WEB), *args], capture_output=True, text=True, check=True
    )
    return json.loads(proc.stdout)


@needs_node
def test_speaking_gives_production_cards_most_new_cards_a_day():
    sched = reviews.scheduler_for(_cfg("speaking"))
    settings = {
        "fsrs": sched.main.settings.to_json(),
        "fsrs_receptive": sched.receptive.settings.to_json(),
        "new_per_day": 8,
        "day_starts_at": 4,
        "focus": "speaking",
        "receptive_share": 0.25,
    }
    # The server's order: production cards of each lesson, then its receptive ones.
    cards = [{"id": f"p{i}/1", "note": f"p{i}", "ord": 1, "state": None} for i in range(10)]
    cards += [{"id": f"r{i}/0", "note": f"r{i}", "ord": 0, "state": None} for i in range(10)]
    js = """
    const R = require(process.argv[1] + "/review.js");
    const deck = JSON.parse(process.argv[2]);
    const only = (pre) => ({ ...deck, cards: deck.cards.filter((c) => c.id.startsWith(pre)) });
    const f = R.scheduler(deck.settings);
    const run = (d) => {
      let now = Number(process.argv[3]);
      const before = R.counts(d, now).fresh, up = R.upcoming(d, now, 50).map((c) => c.id);
      const shown = [];
      for (let i = 0; i < 40; i++) {
        const c = R.next(d, now, null);
        if (!c) break;
        shown.push(c.id);
        c.state = R.review(R.forCard(f, c), c.state, 4, now);
        now += 5000;
      }
      return { before, up, shown, after: R.counts(d, now).fresh };
    };
    const even = JSON.parse(process.argv[2]); even.settings.focus = "even";
    process.stdout.write(JSON.stringify({
      mixed: run(JSON.parse(process.argv[2])), noRec: run(only("p")), noProd: run(only("r")),
      even: run(even),
    }));
    """
    out = _js(js, json.dumps({"settings": settings, "cards": cards}), str(T0))
    p = [f"p{i}/1" for i in range(10)]
    r = [f"r{i}/0" for i in range(10)]
    # 8 a day: 6 production cards first, then 2 (25%) recognition/listening cards.
    assert out["mixed"]["shown"] == p[:6] + r[:2] and out["mixed"]["up"] == p[:6] + r[:2]
    assert out["mixed"]["before"] == 8 and out["mixed"]["after"] == 0
    # With only one kind waiting, it gets the whole day.
    assert out["noRec"]["shown"] == p[:8] and out["noProd"]["shown"] == r[:8]
    # "even": the deck's order, whatever the kind.
    assert out["even"]["shown"] == p[:8]


# -- the retire suggestion ----------------------------------------------------------------


def test_easy_runs_and_the_suggestion_threshold():
    sched = srs.Scheduler()
    log = [_r(i, "g/0", g, T0 + i * 3 * srs.DAY) for i, g in enumerate([4, 4, 3, 4, 4])]
    runs = []
    for n in range(1, len(log) + 1):
        card = reviews.replay(log[:n], sched).cards["g/0"]
        runs.append((card["easy_run"], reviews.suggest_retire(card)))
    assert runs == [(1, False), (2, False), (0, False), (1, False), (2, False)]
    three = reviews.replay(log + [_r(9, "g/0", 4, T0 + 16 * srs.DAY)], sched).cards["g/0"]
    assert three["easy_run"] == 3 and reviews.suggest_retire(three)
    # A very long stability on its own is enough; a card in learning never is.
    assert reviews.suggest_retire(dict(three, easy_run=0, stability=400.0))
    assert not reviews.suggest_retire(dict(three, easy_run=0, stability=200.0))
    assert not reviews.suggest_retire(dict(three, state=srs.RELEARNING))
    assert not reviews.suggest_retire(None)
    # An undone Easy doesn't count.
    undone = log[:2] + [{"id": "u", "undo": log[1]["id"], "card": "g/0", "at": T0 + 4 * srs.DAY}]
    assert reviews.replay(undone, sched).cards["g/0"]["easy_run"] == 1


@needs_node
def test_page_and_server_agree_on_easy_runs_and_the_suggestion():
    settings = {
        "fsrs": srs.Settings().to_json(),
        "retire_suggest": {"easy_run": reviews.EASY_RUN_TO_RETIRE, "stability": 365.0},
    }
    grades = [4, 4, 3, 4, 4, 4, 1, 4]
    js = """
    const R = require(process.argv[1] + "/review.js");
    const s = JSON.parse(process.argv[2]), grades = JSON.parse(process.argv[3]);
    const f = R.scheduler(s);
    let card = null, at = Number(process.argv[4]);
    const out = [];
    for (const g of grades) {
      card = R.review(f, card, g, at);
      out.push([card.easy_run, R.suggestRetire(s, card)]);
      at = Math.max(at + 60000, card.due);
    }
    process.stdout.write(JSON.stringify(out));
    """
    js_out = _js(js, json.dumps(settings), json.dumps(grades), str(T0))
    sched, card, at, py_out = srs.Scheduler(), None, T0, []
    log = []
    for i, g in enumerate(grades):
        log.append(_r(i, "g/0", g, at))
        card = reviews.replay(log, sched).cards["g/0"]
        py_out.append([card["easy_run"], reviews.suggest_retire(card)])
        at = max(at + 60_000, card["due"])
    assert js_out == py_out
    assert [x[1] for x in py_out].count(True) >= 1


# -- page ⇄ server parity with fitted and receptive settings -------------------------


@needs_node
def test_ts_fsrs_matches_the_server_with_fitted_and_receptive_settings(fixture_log):
    from tests.test_srs import sequences

    w = tuple(fsrs_fit.fit(fixture_log)["parameters"])
    variants = [
        srs.Settings(parameters=w),
        srs.Settings(parameters=w, desired_retention=0.85, learning_steps=(10,)),
        srs.Settings(desired_retention=0.85, learning_steps=(10,)),
        srs.Settings(parameters=w, maximum_interval=30),  # the cap binds often
    ]
    seqs = sequences(60, seed=11)
    js = """
    const R = require(process.argv[1] + "/review.js");
    const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
    const out = input.map((s) => {
      const f = R.scheduler({ fsrs: s.settings });
      let card = null;
      return s.reviews.map((r) => (card = R.review(f, card, r.grade, r.at)));
    });
    process.stdout.write(JSON.stringify(out));
    """
    payload = [{"settings": v.to_json(), "reviews": s["reviews"]} for v in variants for s in seqs]
    proc = subprocess.run(
        ["node", "-e", js, str(WEB)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    compared = 0
    for item, js_states in zip(payload, json.loads(proc.stdout), strict=True):
        v = next(x for x in variants if x.to_json() == item["settings"])
        sched, card = srs.Scheduler(v), None
        for r, j in zip(item["reviews"], js_states, strict=True):
            card = sched.review(card, r["grade"], r["at"])
            for k in ("due", "state", "step", "reps", "lapses", "scheduled_days"):
                assert card[k] == j[k], (k, card, j)
            assert card["stability"] == pytest.approx(j["stability"], abs=1e-8)
            compared += 1
    assert compared > 1000
