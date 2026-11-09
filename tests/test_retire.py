"""Retiring flashcards (feedback 20261109-161916-9ec643: "a way to retire some review
words ... because they're too easy, like mamá"): retire lines in the review log
(reviews.py), the page's view and stats, recall, and the API."""

import json
import time

import pytest

from corvo import reviews, srs
from corvo.cards import cards_doc, load_deck, notes_from_apkg
from corvo.recall import item_recall
from corvo.state import item_id
from tests.test_cards import make_deck
from tests.test_listened import aws, web  # noqa: F401  (fixtures)
from tests.test_reviews import T0, _cfg, _deck, _r, _undo


def _retire(i, card, at, retire=True, client="phone"):
    return {"id": f"{client}-x{i}", "card": card, "retire": retire, "at": at, "client": client}


@pytest.fixture
def store(tmp_path):
    from corvo.storage import LocalStorage

    return LocalStorage(tmp_path / "store")


def _by_id(view):
    return {c["id"]: c for c in view["cards"]}


def test_retiring_a_card_retires_its_whole_note_and_keeps_its_history(script, tmp_path, store):
    cfg = _cfg()
    notes = _deck(script, tmp_path, store, cfg)
    word = notes[0]
    rec, prod = word.card_ids()
    reviews.sync(cfg, store, [_r(1, rec, 3, T0 - 60_000)], T0)
    out = reviews.sync(cfg, store, [_retire(1, rec, T0)], T0)
    assert out.accepted == ["phone-x1"]
    assert out.retire == {word.guid: {"retired": True, "at": T0}}
    assert (out.states[rec] or {}).get("reps") == 1  # the FSRS state is untouched

    view = _by_id(reviews.review_view(cfg, store, [script.id], {script.id}))
    assert view[rec]["retired"] and view[prod]["retired"]  # both directions
    assert view[rec]["retired_at"] == T0 and view[rec]["state"]["reps"] == 1
    other = notes[1].card_ids()[0]
    assert view[other]["retired"] is False and view[other]["retired_at"] is None
    assert reviews.replay(reviews.read_log(cfg, store), srs.Scheduler()).retired == {word.guid}
    # The log stays append-only and the retire line isn't a review.
    assert len(reviews.read_log(cfg, store)) == 2
    assert len(reviews.graded(reviews.read_log(cfg, store))) == 1


def test_retired_cards_are_left_out_of_due_and_waiting_counts(script, tmp_path, store):
    cfg = _cfg()
    notes = _deck(script, tmp_path, store, cfg)
    a = notes[0].card_ids()[0]
    reviews.sync(cfg, store, [_r(1, a, 3, T0 - 20 * 60_000)], T0)  # its 10-minute step is due
    before = reviews.stats(cfg, store, [script.id], {script.id}, T0)
    assert before.due == 1 and before.new_waiting == 2 * len(notes) - 1
    reviews.sync(cfg, store, [_retire(1, a, T0 - 30_000)], T0)
    st = reviews.stats(cfg, store, [script.id], {script.id}, T0)
    assert st.due == 0 and st.new_waiting == 2 * len(notes) - 2 and st.retired_notes == 1
    assert st.reviews_today == 1 and st.reviewed_cards == 1  # history still counts


def test_bring_back_and_undo_and_latest_line_wins(script, tmp_path, store):
    cfg = _cfg()
    notes = _deck(script, tmp_path, store, cfg)
    card = notes[0].card_ids()[1]
    guid = notes[0].guid

    def retired():
        return reviews.read_retire(cfg, store).get(guid)

    reviews.sync(cfg, store, [_retire(1, card, T0)], T0)
    out = reviews.sync(cfg, store, [_retire(2, card, T0 + 1000, retire=False)], T0)
    assert out.retire[guid] == {"retired": False, "at": T0 + 1000} == retired()
    view = _by_id(reviews.review_view(cfg, store, [script.id], {script.id}))
    assert not view[card]["retired"]

    # Retired again on the phone; the laptop's older bring-back syncs late: it loses.
    reviews.sync(cfg, store, [_retire(3, card, T0 + 3000)], T0)
    reviews.sync(cfg, store, [_retire(4, card, T0 + 2000, retire=False, client="laptop")], T0)
    assert retired() == {"retired": True, "at": T0 + 3000}

    # Undo takes the latest retire back: the line before it decides again.
    out = reviews.sync(cfg, store, [_undo(1, "phone-x3", card, T0 + 4000)], T0)
    assert out.retire[guid] == {"retired": False, "at": T0 + 2000}
    # Undoing every line: never retired.
    reviews.sync(
        cfg,
        store,
        [
            _undo(i, x, card, T0 + 5000)
            for i, x in enumerate(["phone-x1", "phone-x2", "laptop-x4"], 2)
        ],
        T0,
    )
    assert retired() is None
    assert reviews.rebuild(cfg, store).retire == {}


def test_bad_retires_are_refused(store):
    cfg = _cfg()
    for bad in (
        {"id": "x", "card": "g/0", "retire": "yes", "at": T0},
        {"id": "x", "card": "g/0", "retire": 1, "at": T0},
        {"id": "", "card": "g/0", "retire": True, "at": T0},
        {"id": "x", "card": "g", "retire": True, "at": T0},
        {"id": "x", "card": "g/a", "retire": True, "at": T0},
        {"id": "x", "card": "g/0", "retire": True, "at": T0 + 3 * srs.DAY},
        {"id": "x", "card": "g/0", "retire": True},
    ):
        with pytest.raises(ValueError):
            reviews.sync(cfg, store, [bad], T0)
    assert reviews.read_log(cfg, store) == []
    reviews.sync(cfg, store, [{**_retire(1, "g/0", T0), "grade": 3, "extra": 1}], T0)
    assert set(reviews.read_log(cfg, store)[0]) == {"id", "card", "retire", "at", "client"}


def test_a_retired_item_counts_as_known_for_lesson_review(script, tmp_path, store):
    cfg = _cfg()
    notes = _deck(script, tmp_path, store, cfg)
    vocab = notes[0]
    word = item_id("es", "word", script.new_words[0].lemma)
    # Struggling with it, then retired anyway (the learner knows best), or never reviewed.
    entries = [
        _r(i, vocab.card_ids()[0], g, T0 - (10 - i) * srs.DAY)
        for i, g in enumerate((3, 3, 1, 3, 1, 3))
    ]
    reviews.sync(cfg, store, entries + [_retire(1, vocab.card_ids()[0], T0)], T0)
    sentence = next(n for n in notes if n.kind == "sentence")
    reviews.sync(cfg, store, [_retire(2, sentence.card_ids()[1], T0)], T0)
    result = reviews.replay(reviews.read_log(cfg, store), srs.Scheduler())
    recall = item_recall(load_deck(cfg, store, [script.id]).items(), result, T0)
    assert recall[word].known and not recall[word].struggling
    assert recall[item_id("es", "phrase", sentence.fields["text"])].known
    other = item_id("es", "word", script.new_words[1].lemma)
    assert other not in recall or not recall[other].known


def test_retire_api_round_trip(web, script, tmp_path):  # noqa: F811
    call, tokens, _, store = web
    from corvo import aws_lambda, listened

    cfg = aws_lambda.course_cfg("learner-es")
    apkg = make_deck(script.model_copy(update={"id": "es-0001"}), tmp_path)
    notes, _ = notes_from_apkg(apkg.read_bytes(), "es")
    store.put(
        cfg.storage_key("out", "es-0001", "cards.json"),
        json.dumps(cards_doc("es-0001", "es", notes, "https://x/media/")).encode(),
    )
    listened.set_heard(cfg, store, ["es-0001"], True)
    tok = tokens["learner-es"]
    card = call("GET", "/courses/learner-es/review", tok)[1]["cards"][0]
    assert card["retired"] is False and card["retired_at"] is None
    now = int(time.time() * 1000)
    line = {"id": "r1", "card": card["id"], "retire": True, "at": now, "client": "c"}
    status, out = call("POST", "/courses/learner-es/reviews", tok, {"reviews": [line]})
    assert status == 200 and out["accepted"] == ["r1"]
    assert out["retire"] == {card["note"]: {"retired": True, "at": now}}
    assert out["states"] == {card["id"]: None}
    cards = call("GET", "/courses/learner-es/review", tok)[1]["cards"]
    mine = [c for c in cards if c["note"] == card["note"]]
    assert len(mine) == 2 and all(c["retired"] and c["retired_at"] == now for c in mine)
    bad = {"reviews": [{**line, "id": "r2", "retire": "no"}]}
    assert call("POST", "/courses/learner-es/reviews", tok, bad)[0] == 400
