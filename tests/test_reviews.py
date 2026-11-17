"""The review log (reviews.py): idempotent sync, replay, the page's view, and stats;
recall feeding lesson planning (recall.py, state.due); and the API routes."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from corvo import reviews, srs
from corvo.cards import cards_doc, notes_from_apkg
from corvo.config import Config, FeedConfig
from corvo.recall import item_recall
from corvo.state import LearnerState, item_id
from corvo.storage import LocalStorage
from tests.test_cards import make_deck
from tests.test_listened import aws, web  # noqa: F401  (fixtures)

T0 = 1_792_800_000_000  # Friday 2026-10-23, ~22:20 in Los Angeles
H = 3_600_000
WEB = Path(__file__).resolve().parent.parent / "src" / "corvo" / "data" / "web"


def _cfg(focus: str = "even") -> Config:
    """A course whose cards all use one scheduler and come in plain lesson order (the
    log machinery); focus "speaking" has its own tests below."""
    cfg = Config(course="learner-es", feed=FeedConfig(bucket="b", region="us-east-2", prefix="f"))
    cfg.review.focus = focus
    return cfg


def _r(i, card, grade, at, client="phone"):
    return {"id": f"{client}-{i}", "card": card, "grade": grade, "at": at, "client": client}


@pytest.fixture
def store(tmp_path):
    return LocalStorage(tmp_path / "store")


def test_a_batch_synced_twice_counts_once(store):
    cfg = _cfg()
    batch = [_r(1, "g1/0", 3, T0), _r(2, "g1/0", 3, T0 + 10 * 60_000), _r(3, "g2/0", 1, T0)]
    first = reviews.sync(cfg, store, batch, T0)
    assert first.accepted == ["phone-1", "phone-2", "phone-3"] and first.duplicates == []
    again = reviews.sync(cfg, store, batch, T0)  # e.g. the reply was lost, the page retried
    assert again.accepted == [] and len(again.duplicates) == 3
    assert again.states == first.states
    assert len(reviews.read_log(cfg, store)) == 3
    assert reviews.read_state(cfg, store)["g1/0"]["reps"] == 2

    # The same review twice in one batch is one review too.
    dup = reviews.sync(cfg, store, [_r(4, "g2/0", 3, T0 + H), _r(4, "g2/0", 3, T0 + H)], T0)
    assert dup.accepted == ["phone-4"] and len(reviews.read_log(cfg, store)) == 4


def test_replaying_the_log_rebuilds_the_state_whatever_the_sync_order(store, tmp_path):
    cfg = _cfg()
    phone = [_r(i, "g1/0", g, T0 + i * 2 * srs.DAY, "phone") for i, g in enumerate([3, 3, 1, 3])]
    laptop = [_r(i, "g1/0", 4, T0 + i * 2 * srs.DAY + H, "laptop") for i in range(4)]
    # The laptop syncs first, the phone (offline all week) later.
    reviews.sync(cfg, store, laptop, T0 + 9 * srs.DAY)
    reviews.sync(cfg, store, phone, T0 + 9 * srs.DAY)
    after_sync = reviews.read_state(cfg, store)

    sched = srs.Scheduler()
    card = None
    for e in sorted(phone + laptop, key=lambda e: e["at"]):
        card = sched.review(card, e["grade"], e["at"])
    assert {k: v for k, v in after_sync["g1/0"].items() if k not in reviews.EXTRA} == card

    store.delete(cfg.storage_key(*reviews.STATE))
    assert reviews.rebuild(cfg, store).cards == after_sync
    other = LocalStorage(tmp_path / "other")
    reviews.sync(cfg, other, phone + laptop, T0 + 9 * srs.DAY)
    assert reviews.read_state(cfg, other) == after_sync


def test_bad_reviews_are_refused(store):
    cfg = _cfg()
    for bad in (
        {"id": "x", "card": "g/0", "grade": 5, "at": T0},
        {"id": "x", "card": "g", "grade": 3, "at": T0},
        {"id": "", "card": "g/0", "grade": 3, "at": T0},
        {"id": "x", "card": "g/0", "grade": 3, "at": T0 + 3 * srs.DAY},  # in the future
        {"card": "g/0", "grade": 3, "at": T0},
        "nope",
    ):
        with pytest.raises(ValueError):
            reviews.sync(cfg, store, [bad], T0)
    assert reviews.read_log(cfg, store) == []


def _undo(i, review_id, card, at, client="phone"):
    return {"id": f"{client}-u{i}", "undo": review_id, "card": card, "at": at, "client": client}


def test_an_undone_grade_no_longer_counts(store):
    """The page's Undo (feedback 20261107-164849-a2abe4): a mis-tapped grade is taken
    back with an undo line; the log stays append-only and replay leaves both out."""
    cfg = _cfg()
    good = reviews.sync(cfg, store, [_r(1, "g1/0", 3, T0)], T0).states["g1/0"]
    reviews.sync(cfg, store, [_r(2, "g1/0", 1, T0 + 60_000)], T0)  # mis-tap: Again
    out = reviews.sync(cfg, store, [_undo(1, "phone-2", "g1/0", T0 + 70_000)], T0)
    assert out.accepted == ["phone-u1"] and out.states["g1/0"] == good
    assert reviews.read_state(cfg, store)["g1/0"] == good
    assert len(reviews.read_log(cfg, store)) == 3  # nothing rewritten
    # Graded afresh: as if the mis-tap never happened.
    after = reviews.sync(cfg, store, [_r(3, "g1/0", 4, T0 + 80_000)], T0).states["g1/0"]
    assert good is not None and after is not None
    direct = srs.Scheduler().review(
        {k: v for k, v in good.items() if k not in reviews.EXTRA}, 4, T0 + 80_000
    )
    assert {k: v for k, v in after.items() if k not in reviews.EXTRA} == direct
    assert reviews.rebuild(cfg, store).cards["g1/0"] == after
    # Sent twice, an undo counts once.
    again = reviews.sync(cfg, store, [_undo(1, "phone-2", "g1/0", T0 + 70_000)], T0)
    assert again.duplicates == ["phone-u1"]


def test_undoing_a_cards_only_grade_makes_it_new_again(store):
    cfg = _cfg()
    # The undo can reach the server first (or with no review at all): harmless.
    out = reviews.sync(cfg, store, [_undo(1, "phone-1", "g1/0", T0 + 1000)], T0)
    assert out.states == {"g1/0": None}
    out = reviews.sync(cfg, store, [_r(1, "g1/0", 3, T0)], T0)
    assert out.states == {"g1/0": None} and reviews.read_state(cfg, store) == {}


def test_undone_grades_are_left_out_of_stats(script, tmp_path, store):
    cfg = _cfg()
    notes = _deck(script, tmp_path, store, cfg)
    a = notes[0].card_ids()[0]
    reviews.sync(cfg, store, [_r(1, a, 1, T0 - 60_000), _undo(1, "phone-1", a, T0 - 50_000)], T0)
    st = reviews.stats(cfg, store, [script.id], {script.id}, T0)
    assert st.reviewed_cards == 0 and st.reviews_today == 0 and st.new_today == 0


def test_bad_undos_are_refused(store):
    cfg = _cfg()
    for bad in (
        {"id": "x", "undo": "", "card": "g/0", "at": T0},
        {"id": "x", "undo": "x", "card": "g/0", "at": T0},
        {"id": "x", "undo": "y", "card": "g", "at": T0},
        {"id": "x", "undo": "y", "card": "g/0", "at": T0 + 3 * srs.DAY},
        {"id": "x", "undo": "y", "card": "g/0"},
    ):
        with pytest.raises(ValueError):
            reviews.sync(cfg, store, [bad], T0)
    assert reviews.read_log(cfg, store) == []
    # Extra fields the page keeps for itself (undone_at, before) aren't stored.
    reviews.sync(cfg, store, [{**_undo(1, "y", "g/0", T0), "undone_at": T0, "before": {}}], T0)
    assert set(reviews.read_log(cfg, store)[0]) == {"id", "undo", "card", "at", "client"}


def test_day_bounds_start_at_4am_local():
    start, end = reviews.day_bounds(T0, "America/Los_Angeles", 4)
    assert end - start == srs.DAY
    from datetime import datetime
    from zoneinfo import ZoneInfo

    local = datetime.fromtimestamp(start / 1000, ZoneInfo("America/Los_Angeles"))
    assert (local.day, local.hour) == (23, 4)


def _deck(script, tmp_path, store, cfg):
    apkg = make_deck(script, tmp_path)
    notes, _ = notes_from_apkg(apkg.read_bytes(), "es")
    doc = cards_doc(script.id, "es", notes, "https://b/f/media/")
    store.put(cfg.storage_key("out", script.id, "cards.json"), json.dumps(doc).encode())
    return notes


def test_view_can_introduce_cards_before_listening(script, tmp_path, store):
    cfg = _cfg()
    cfg.review.new_cards_from = "published"
    notes = _deck(script, tmp_path, store, cfg)
    view = reviews.review_view(cfg, store, [script.id], set())
    ids = [c["id"] for c in view["cards"]]
    assert ids == [n.card_ids()[0] for n in notes] + [n.card_ids()[1] for n in notes]


def test_view_introduces_cards_from_listened_lessons_in_order(script, tmp_path, store):
    cfg = _cfg()
    notes = _deck(script, tmp_path, store, cfg)
    view = reviews.review_view(cfg, store, [script.id], set())
    assert view["cards"] == []  # not marked Listened: nothing to learn yet
    assert view["settings"]["new_per_day"] == 20
    assert view["settings"]["fsrs"]["request_retention"] == 0.9

    view = reviews.review_view(cfg, store, [script.id], {script.id})
    ids = [c["id"] for c in view["cards"]]
    assert ids == [n.card_ids()[0] for n in notes] + [n.card_ids()[1] for n in notes]
    first = view["cards"][0]
    assert first["template"] == "recognition" and first["state"] is None
    # Clips are served from wherever the feed is now (cards.load_deck), not where the
    # lesson's cards.json says they were published.
    base = "https://b.s3.us-east-2.amazonaws.com/f/media/"
    assert first["audio"] == base + notes[0].audio

    # A card reviewed (say, imported from Anki) shows even when its lesson isn't Listened.
    reviews.sync(cfg, store, [_r(1, notes[2].card_ids()[1], 3, T0)], T0)
    view = reviews.review_view(cfg, store, [script.id], set())
    assert [c["id"] for c in view["cards"]] == [notes[2].card_ids()[1]]
    assert view["cards"][0]["state"]["reps"] == 1


def test_stats(script, tmp_path, store):
    cfg = _cfg()
    notes = _deck(script, tmp_path, store, cfg)
    a, b = notes[0].card_ids()[0], notes[1].card_ids()[0]
    day = srs.DAY
    entries = [
        _r(1, a, 3, T0 - 9 * day),
        _r(2, a, 3, T0 - 9 * day + 600_000),  # graduates
        _r(3, a, 1, T0 - 2 * day),  # lapse
        _r(4, a, 3, T0 - 2 * day + 600_000),
        _r(5, b, 3, T0 - 60_000),  # new today
    ]
    reviews.sync(cfg, store, entries, T0)
    st = reviews.stats(cfg, store, [script.id], {script.id}, T0)
    assert st.reviewed_cards == 2 and st.reviews_today == 1 and st.new_today == 1
    assert st.retention == 0.0 and st.retention_reviews == 1  # the one review-state review
    assert st.new_waiting == 2 * len(notes) - 2
    assert st.due == 1  # b's 10-minute learning step


def test_recall_moves_items_in_and_out_of_lesson_review(script, tmp_path, store):
    cfg = _cfg()
    notes = _deck(script, tmp_path, store, cfg)
    state = LearnerState(tmp_path / "state.db")
    state.record_lesson(script)
    word = item_id("es", "word", script.new_words[0].lemma)
    phrase = item_id("es", "phrase", script.dialog[0].text)
    due = {i.id for i in state.due("es", 100)}
    assert word in due and phrase in due  # stage 0: due the very next lesson

    vocab, sentence = notes[0], next(n for n in notes if n.kind == "sentence")
    sched_entries = []
    at = T0 - 60 * srs.DAY
    n = 0

    def review(card, grade):
        nonlocal at, n
        n += 1
        sched_entries.append(_r(n, card, grade, at))

    # The sentence's cards: learned, then known well for months.
    for card in sentence.card_ids():
        at = T0 - 60 * srs.DAY
        for g in (3, 3, 4, 4, 4, 4):
            review(card, g)
            at += 10 * srs.DAY
    # The word: learned, then forgotten twice this month.
    at = T0 - 20 * srs.DAY
    for g in (3, 3, 1, 3, 1, 3):
        review(vocab.card_ids()[0], g)
        at += 3 * srs.DAY
    reviews.sync(cfg, store, sched_entries, T0)
    result = reviews.replay(reviews.read_log(cfg, store), srs.Scheduler())
    from corvo.cards import load_deck

    recall = item_recall(load_deck(cfg, store, [script.id]).items(), result, T0)
    assert recall[word].struggling and recall[word].recent_lapses == 2
    assert recall[phrase].known and not recall[phrase].struggling

    due = [i.id for i in state.due("es", 100, recall)]
    assert due[0] == word  # struggling items come first
    assert phrase not in due  # well known: one interval later
    unreviewed = item_id("es", "phrase", script.dialog[1].text)
    assert unreviewed in due  # no reviews: the exposure schedule as before

    # Even an item past the last stage comes back when it's being forgotten.
    with state._db() as db:
        db.execute("UPDATE items SET stage = 5, due_seq = NULL WHERE id = ?", (word,))
    assert word not in [i.id for i in state.due("es", 100)]
    assert [i.id for i in state.due("es", 100, recall)][0] == word


def test_planner_review_section_uses_recall(script, tmp_path, store):
    from corvo.config import StateConfig
    from corvo.planner import plan_next
    from corvo.recall import ItemRecall

    state = LearnerState(tmp_path / "state.db")
    state.record_lesson(script)
    for _ in range(4):  # move everything along so nothing is due by exposure
        with state._db() as db:
            db.execute("UPDATE items SET due_seq = 99")
    word = item_id("es", "word", script.new_words[1].lemma)
    recall = {word: ItemRecall(word, reviews=6, recent_lapses=3, struggling=True)}
    spec = plan_next(state, StateConfig(review_items=5), lang="es", recall=recall)
    assert [r.answer for r in spec.review] == [script.new_words[1].lemma]
    assert plan_next(state, StateConfig(), lang="es").review == []


# -- the page's queue rules (review.js) ---------------------------------------------


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_page_queue_limits_new_cards_and_buries_siblings():
    deck = {
        "settings": {"fsrs": srs.Settings().to_json(), "new_per_day": 3, "day_starts_at": 4},
        "cards": [
            {"id": f"n{i}/{o}", "note": f"n{i}", "ord": o, "state": None}
            for o in (0, 1)
            for i in range(3)
        ],
    }
    js = """
    const R = require(process.argv[1] + "/review.js");
    const deck = JSON.parse(require("fs").readFileSync(0, "utf8"));
    const f = R.scheduler(deck.settings);
    let now = Number(process.argv[2]);
    const shown = [];
    const before = R.counts(deck, now);
    for (let i = 0; i < 20; i++) {
      const c = R.next(deck, now, null);
      if (!c) break;
      shown.push(c.id);
      c.state = R.review(f, c.state, 4, now);  // Easy: graduates at once
      now += 5000;
    }
    process.stdout.write(JSON.stringify({before, shown, after: R.counts(deck, now)}));
    """
    proc = subprocess.run(
        ["node", "-e", js, str(WEB), str(T0)],
        input=json.dumps(deck),
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["before"] == {"due": 0, "learning": 0, "fresh": 3, "total": 3}
    # Three new cards a day, recognition cards first; a production card waits for tomorrow
    # because its sibling was introduced today.
    assert out["shown"] == ["n0/0", "n1/0", "n2/0"]
    assert out["after"]["total"] == 0


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_page_queue_without_a_daily_new_card_limit():
    deck = {
        "settings": {"fsrs": srs.Settings().to_json(), "new_per_day": 0, "day_starts_at": 4},
        "cards": [{"id": f"n{i}/0", "note": f"n{i}", "ord": 0, "state": None} for i in range(30)],
    }
    js = """
    const R = require(process.argv[1] + "/review.js");
    const deck = JSON.parse(require("fs").readFileSync(0, "utf8"));
    process.stdout.write(JSON.stringify(R.counts(deck, Number(process.argv[2]))));
    """
    proc = subprocess.run(
        ["node", "-e", js, str(WEB), str(T0)],
        input=json.dumps(deck),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc.stdout)["fresh"] == 30


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_audio_prefetch_order_is_due_cards_then_new_ones():
    sch = srs.Scheduler(srs.Settings())
    learning = sch.review(None, srs.GOOD, T0 - 2 * H)  # a learning step, due by now
    learning["first_review"] = T0 - 2 * H  # today: one of today's three new cards
    later = dict(learning, due=T0 + 3 * H, first_review=T0 - 30 * H)  # due later: left out
    day = 24 * H
    review = sch.review(None, srs.EASY, T0 - 40 * day)
    review = sch.review(sch.review(review, srs.GOOD, T0 - 20 * day), srs.GOOD, T0 - day)
    review_due = dict(review, due=T0 - 5 * H, first_review=T0 - 40 * day)
    deck = {
        "settings": {"fsrs": srs.Settings().to_json(), "new_per_day": 3, "day_starts_at": 4},
        "cards": [
            {"id": "a/0", "note": "a", "ord": 0, "state": later},
            {"id": "b/0", "note": "b", "ord": 0, "state": None},
            {"id": "c/0", "note": "c", "ord": 0, "state": review_due},
            {"id": "d/0", "note": "d", "ord": 0, "state": learning},
            {"id": "e/0", "note": "e", "ord": 0, "state": None},
            {"id": "f/0", "note": "f", "ord": 0, "state": None},
        ],
    }
    js = """
    const R = require(process.argv[1] + "/review.js");
    const deck = JSON.parse(require("fs").readFileSync(0, "utf8"));
    const now = Number(process.argv[2]);
    const ids = (n) => R.upcoming(deck, now, n).map((c) => c.id);
    process.stdout.write(JSON.stringify({all: ids(30), two: ids(2)}));
    """
    proc = subprocess.run(
        ["node", "-e", js, str(WEB), str(T0)],
        input=json.dumps(deck),
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    # Due cards soonest first, then new cards in deck order; one new card was already
    # started today (d), so two more fit under the limit of three.
    assert out["all"] == ["c/0", "d/0", "b/0", "e/0"]
    assert out["two"] == ["c/0", "d/0"]


# -- the API ----------------------------------------------------------------------


def test_review_api_round_trip(web, script, tmp_path):  # noqa: F811
    call, tokens, _, store = web
    from corvo import aws_lambda, listened

    cfg = aws_lambda.course_cfg("learner-es")
    apkg = make_deck(script.model_copy(update={"id": "es-0001"}), tmp_path)
    notes, _ = notes_from_apkg(apkg.read_bytes(), "es")
    store.put(
        cfg.storage_key("out", "es-0001", "cards.json"),
        json.dumps(cards_doc("es-0001", "es", notes, "https://x/media/")).encode(),
    )
    tok = tokens["learner-es"]
    assert call("GET", "/courses/learner-es/review")[0] == 401
    status, body = call("GET", "/courses/learner-es/review", tok)
    assert status == 200 and body["cards"] == []
    listened.set_heard(cfg, store, ["es-0001"], True)
    body = call("GET", "/courses/learner-es/review", tok)[1]
    assert len(body["cards"]) == 2 * len(notes)
    card = body["cards"][0]["id"]

    import time

    now = int(time.time() * 1000)
    batch = {"reviews": [{"id": "u1", "card": card, "grade": 3, "at": now, "client": "c"}]}
    status, out = call("POST", "/courses/learner-es/reviews", tok, batch)
    assert status == 200 and out["accepted"] == ["u1"]
    assert out["states"][card]["state"] == srs.LEARNING
    status, out = call("POST", "/courses/learner-es/reviews", tok, batch)
    assert out["accepted"] == [] and out["duplicates"] == ["u1"]
    assert call("POST", "/courses/learner-es/reviews", tok, {"reviews": [{"id": 1}]})[0] == 400
    assert call("POST", "/courses/learner-es/reviews", tokens["alex-es"], batch)[0] == 401
    body = call("GET", "/courses/learner-es/review", tok)[1]
    assert body["cards"][0]["state"]["reps"] == 1

    status, js = call("GET", "/review.js")
    assert status == 200 and "Review" in js
    assert call("GET", "/ts-fsrs.js")[0] == 200
