import pytest

from corvo.config import StateConfig
from corvo.planner import plan_next
from corvo.state import REVIEW_INTERVALS, LearnerState, item_id
from corvo.syllabus import load_syllabus


@pytest.fixture
def state(tmp_path):
    return LearnerState(tmp_path / "state.db")


def test_recording_a_lesson_tracks_grammar_words_and_lines(state, script):
    assert state.record_lesson(script) == 1
    assert set(script.grammar_points) <= state.known_grammar("es")
    assert "llanta" in state.known_words("es")
    due = state.due("es", limit=100)
    assert len(due) == len(script.dialog) + len(script.new_words)
    assert due[0].kind == "phrase" and due[0].due_seq == 1 + REVIEW_INTERVALS[0]
    with pytest.raises(ValueError, match="already recorded"):
        state.record_lesson(script)


def test_reviewing_advances_the_schedule(state, script):
    state.record_lesson(script)
    reviewed = state.due_review_items("es", limit=3)
    nxt = script.model_copy(update={"id": "es-0002", "review": reviewed})
    assert state.record_lesson(nxt) == 2
    by_id = {i.id: i for i in state.items("es", "phrase")}
    first = by_id[item_id("es", "phrase", reviewed[0].answer)]
    assert first.stage == 1 and first.due_seq == 2 + REVIEW_INTERVALS[1]
    # Lines seen again without being reviewed keep their schedule
    unreviewed = by_id[item_id("es", "phrase", script.dialog[-1].text)]
    assert unreviewed.stage == 0


def test_an_item_reviewed_when_due_comes_back_after_1_2_4_8_16_lessons_then_is_known(state, script):
    """The whole exposure schedule as literal gaps (state.REVIEW_INTERVALS), down to the
    last one: reviewed each time it's due, a dialog line comes back 1, 2, 4, 8 and 16
    lessons later, then is known and never scheduled again."""
    state.record_lesson(script)  # lesson 1 introduces it
    line = script.dialog[-1].text
    key = item_id("es", "phrase", line)
    gaps, last, n = [], 1, 1
    while (item := {i.id: i for i in state.items("es", "phrase")}[key]).due_seq is not None:
        n += 1
        assert n < 50, gaps
        review = []
        if n == item.due_seq:
            review = [r for r in state.due_review_items("es", limit=500) if r.answer == line]
            assert review, n
            gaps.append(n - last)
            last = n
        state.record_lesson(script.model_copy(update={"id": f"es-{n:04d}", "review": review}))
    assert gaps == [1, 2, 4, 8, 16]
    assert item.stage == 5 and key not in {i.id for i in state.due("es", limit=500)}


def test_planner_uses_syllabus_state_and_reviews(state, script):
    syl = load_syllabus("es")
    state.assume_grammar("es", [p.id for p in syl.points[:5]])
    state.record_lesson(script)
    spec = plan_next(state, StateConfig(review_items=4), lang="es", topic="school drop-off")
    assert spec.id == "es-0002"
    known = state.known_grammar("es")
    assert spec.grammar_points == [syl.next_points(known, n=1)[0].id]
    assert spec.grammar_points[0] not in known
    assert len(spec.review) == 4 and spec.review[0].source_lesson == "es-0001"
    assert "llanta" in spec.known_words


def test_placement_points_are_never_reviewed(state):
    assert state.assume_grammar("es", ["es.a1.greetings", "es.a1.numbers"]) == 2
    assert state.assume_grammar("es", ["es.a1.greetings"]) == 0
    assert state.due("es", limit=10) == []
    assert {"es.a1.greetings", "es.a1.numbers"} <= state.known_grammar("es")


def test_queue_jumps_ahead_of_default_topics(state, script):
    from corvo.topics import load_topics

    cfg = StateConfig()
    defaults = [t.situation for t in load_topics().topics]
    assert plan_next(state, cfg, lang="es").topic == defaults[0]  # empty queue: built-in list

    state.queue_add("es", "situation", "At the bike shop", lessons=2)
    first = plan_next(state, cfg, lang="es")
    assert first.topic == "At the bike shop" and "Lesson 1 of 2" in first.situation

    state.record_lesson(script.model_copy(update={"topic": "At the bike shop"}))
    second = plan_next(state, cfg, lang="es")
    assert "Lesson 2 of 2" in second.situation and script.title in second.situation

    state.record_lesson(script.model_copy(update={"id": "es-0002", "topic": "At the bike shop"}))
    assert state.queue("es")[0].complete
    assert plan_next(state, cfg, lang="es").topic == defaults[0]  # queue done: defaults resume

    state.record_lesson(script.model_copy(update={"id": "es-0003", "topic": defaults[0]}))
    assert plan_next(state, cfg, lang="es").topic == defaults[1]  # used defaults are skipped


def test_queued_words_become_required_until_known(state, script):
    state.queue_add("es", "words", "llanta, pasaporte, equipaje, maleta, boleto")
    state.record_lesson(script)  # teaches llanta
    spec = plan_next(state, StateConfig(queue_words_per_lesson=3), lang="es", topic="travel")
    assert spec.required_words == ["pasaporte", "equipaje", "maleta"]
    entry = state.queue("es")[0]
    assert (entry.done, entry.total) == (1, 5)


# -- gender cues ---------------------------------------------------------------------


def _with_gender_cues(script, lesson_id: str, nouns: list[str]):
    from corvo.schema import SubstitutionDrill

    drills = []
    for d in script.drills:
        if isinstance(d, SubstitutionDrill) and d.mode == "gender":
            items = [
                it.model_copy(update={"cue": n}) for it, n in zip(d.items, nouns, strict=False)
            ]
            d = d.model_copy(update={"items": items})
        drills.append(d)
    return script.model_copy(update={"id": lesson_id, "drills": drills})


def test_gender_drill_cues_are_recorded_as_cue_exposures_not_words(state, script):
    state.record_lesson(script)
    history = state.cue_history("es")
    assert history["problema"] == 1 and history["bicicleta"] == 1
    assert "problema" not in [w.lower() for w in state.known_words("es")]  # not a taught word
    assert all(i.kind != "cue" for i in state.due("es", limit=100))


def test_planner_rotates_gender_cues(state, script):
    from corvo.langs import get_language

    cfg = StateConfig(gender_cues_per_lesson=2, gender_cue_gap=6, fsi_drills=False)  # legacy
    spec = plan_next(state, cfg, lang="es", topic="t")
    assert len(spec.gender_cues) == 2 and set(spec.gender_cues) <= set(
        get_language("es").gender_cue_pool
    )
    assert {c.split()[0] for c in spec.gender_cues} == {"el", "la"}  # one of each article
    seen: list[list[str]] = []
    for n in range(1, 9):
        spec = plan_next(state, cfg, lang="es", topic="t")
        assert not {c for cs in seen[-6:] for c in cs} & set(spec.gender_cues), (
            n,
            spec.gender_cues,
        )
        seen.append(spec.gender_cues)
        state.record_lesson(
            _with_gender_cues(script, f"es-{n:04d}", [c.split()[1] for c in spec.gender_cues])
        )
    # The model copying "el mapa" into its own drills still counts: it isn't picked again soon.
    state.record_lesson(_with_gender_cues(script, "es-0100", ["mapa", "foto"]))
    spec = plan_next(state, cfg, lang="es", topic="t")
    assert "el mapa" not in spec.gender_cues and "la foto" not in spec.gender_cues


def test_cue_history_is_backfilled_from_recorded_lessons(tmp_path, script):
    import sqlite3

    path = tmp_path / "state.db"
    LearnerState(path).record_lesson(script)
    with sqlite3.connect(path) as db:  # a database from before cues were tracked
        db.execute("DELETE FROM exposures WHERE role = 'cue'")
    assert LearnerState(path).cue_history("es")["problema"] == 1


def test_gender_cues_go_to_the_prompt_not_fixed_examples():
    from corvo import generate
    from corvo.schema import LessonSpec

    prompt = generate.system_prompt("es")
    assert "el mapa" not in prompt and "la foto" not in prompt
    spec = LessonSpec(
        id="es-0099", topic="t", grammar_points=["es.a1.gender_articles"],
        gender_cues=["el sofá", "la radio"],
    )  # fmt: skip
    text = generate.spec_prompt(spec)
    assert "el sofá, la radio" in text
    assert "mapa" not in text and "la foto" not in text
