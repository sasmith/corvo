"""Grammar recycling (recycle.py): taught grammar points as spaced-repetition items,
due points re-drilled with short review drills, the drill mix shifted toward forming
sentences, and existing courses seeded from what they've been taught."""

from __future__ import annotations

import json
import sqlite3

import pytest

from corvo import recycle
from corvo.config import StateConfig
from corvo.drills import plan_drills, recycle_drill
from corvo.generate import _plan_prompt, _review_context, lesson_tool_schema
from corvo.planner import plan_next
from corvo.recall import ItemRecall
from corvo.recycle import GrammarCard
from corvo.schema import (
    LessonScript,
    PlannedDrill,
    SubstitutionDrill,
    SubstitutionItem,
    TransformationDrill,
    TransformationItem,
)
from corvo.state import LearnerState, item_id
from corvo.syllabus import load_syllabus
from corvo.validate import validate_script
from tests.test_drills import _fsi_script, _fsi_spec

SYL = load_syllabus("es")
NEG, PLURALS, SER = "es.a1.negation", "es.a1.plurals", "es.a1.ser_identity"


def card(point, due, last, s=2.0, reps=0) -> GrammarCard:
    return GrammarCard(point, s, due, last, reps)


# -- scheduling ---------------------------------------------------------------------------


def test_a_taught_point_comes_back_on_an_expanding_schedule():
    c = recycle.new_card(NEG, 11)
    assert (c.stability, c.due_seq, c.last_seq, c.reps) == (2.0, 13, 11, 0)
    dues = []
    for _ in range(4):
        c = recycle.recycled(c, c.due_seq)  # recycled when due
        dues.append(c.due_seq)
    # stability 2 -> 5 -> 12.5 -> 31.25 -> 78 lessons, each due a whole stability later
    assert dues == [18, 31, 63, 142] and c.reps == 4 and c.lapses == 0
    assert c.stability == pytest.approx(78.125)


def test_an_early_recycle_grows_less_and_a_lapse_halves_stability():
    c = card(NEG, due=20, last=10, s=10.0)
    early = recycle.recycled(c, 15)  # half the interval passed
    assert early.stability == pytest.approx(10 * (1 + 1.5 * 0.5))
    late = recycle.recycled(c, 30)  # late: no extra credit without a grade
    assert late.stability == pytest.approx(25.0) and late.due_seq == 55
    lapsed = recycle.recycled(c, 30, lapsed=True)
    assert (lapsed.stability, lapsed.due_seq, lapsed.lapses) == (5.0, 35, 1)
    floor = recycle.recycled(card(NEG, 5, 3, s=2.0), 5, lapsed=True)
    assert floor.stability == recycle.MIN_STABILITY


# -- picking ------------------------------------------------------------------------------


def test_due_points_first_most_overdue_for_their_interval():
    cards = [
        card("a", due=20, last=15, s=5.0),  # 2 lessons late on a 5-lesson interval
        card("b", due=12, last=0, s=12.0),  # 10 late on 12
        card("c", due=21, last=19, s=2.0),  # 1 late on 2
        card("d", due=30, last=20, s=10.0),  # not due
    ]
    assert recycle.pick(cards, 22, max_points=2) == ["b", "c"]
    assert recycle.pick(cards, 22, max_points=1, exclude=["b"]) == ["c"]
    assert recycle.pick(cards, 22, max_points=3) == ["b", "c", "a"]
    assert recycle.pick(cards, 22, max_points=0) == []


def test_lapsed_points_jump_the_queue_and_nothing_due_pulls_one_ahead():
    cards = [card("a", due=20, last=15, s=5.0), card("d", due=30, last=20, s=10.0)]
    assert recycle.pick(cards, 22, max_points=2, lapsed={"d"}) == ["d", "a"]
    later = [card("d", due=30, last=20, s=10.0), card("e", due=26, last=24, s=2.0)]
    assert recycle.pick(later, 25, max_points=2) == ["e"]  # the soonest due, alone
    # Never one taught in the lesson being planned or later.
    assert recycle.pick([card("f", due=27, last=25)], 25, max_points=2) == []


def test_struggling_flashcards_of_a_points_lines_are_its_lapse_signal():
    lines = {NEG: ["es:phrase:no necesito nada"], SER: ["es:phrase:soy ana"]}
    cards = [card(NEG, 30, 10, s=10.0), card(SER, 30, 20, s=10.0)]
    recall = {
        "es:phrase:no necesito nada": ItemRecall("x", struggling=True),
        "es:phrase:soy ana": ItemRecall("y", struggling=True),
    }
    # SER was practised in lesson 20, too recently to lapse again at 21.
    assert recycle.struggling_points(lines, recall, cards, 21) == {NEG}
    assert recycle.struggling_points(lines, None, cards, 21) == set()


# -- migration -----------------------------------------------------------------------------


def test_seeding_staggers_a_backlog_one_a_lesson_most_recent_first():
    taught = [(f"p{i}", i) for i in range(1, 22)]  # alex-es: 21 points, one a lesson
    cards = {c.point: c for c in recycle.seed(taught, 22)}
    assert len(cards) == 21
    # Practised within the first interval: the normal schedule.
    assert (cards["p21"].due_seq, cards["p20"].due_seq) == (23, 22)
    backlog = sorted((c for c in cards.values() if c.point not in ("p20", "p21")),
                     key=lambda c: c.due_seq)  # fmt: skip
    assert [c.point for c in backlog[:3]] == ["p19", "p18", "p17"]
    assert [c.due_seq for c in backlog] == list(range(22, 41))  # one a lesson
    assert cards["p1"].stability == 10.5 and cards["p19"].stability == 2.0
    assert all(c.reps == 0 for c in cards.values())
    per_lesson = {}
    for c in cards.values():
        per_lesson[c.due_seq] = per_lesson.get(c.due_seq, 0) + 1
    assert max(per_lesson.values()) <= 2


def _record(state: LearnerState, script: LessonScript, n: int, points, **extra) -> None:
    state.record_lesson(
        script.model_copy(update={"id": f"es-{n:04d}", "grammar_points": points, **extra})
    )


def test_an_existing_course_is_seeded_from_its_taught_points(tmp_path, script):
    path = tmp_path / "s.db"
    state = LearnerState(path)
    points = [p.id for p in SYL.points[:8]]
    for n, g in enumerate(points, 1):
        _record(state, script, n, [g])
    state.assume_grammar("es", [SYL.points[20].id])  # placement: never recycled
    # A database from before grammar recycling: no schedule table.
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE grammar_srs")
    state = LearnerState(path)
    cards = {c.point: c for c in state.grammar_schedule("es")}
    assert set(cards) == set(points)
    assert cards[points[-1]].due_seq == 10  # taught in lesson 8: due at 10 as usual
    backlog = sorted(cards[g].due_seq for g in points[:-2])
    assert backlog == list(range(9, 15))
    LearnerState(path)  # seeding again changes nothing
    assert {c.point: c for c in LearnerState(path).grammar_schedule("es")} == cards


def test_recording_schedules_new_points_and_moves_recycled_ones_on(tmp_path, script):
    state = LearnerState(tmp_path / "s.db")
    _record(state, script, 1, [SER])
    _record(state, script, 2, [NEG])
    _record(state, script, 3, [PLURALS], review_points=[SER])
    _record(state, script, 4, ["es.a1.hay"], review_points=[NEG], lapsed_points=[NEG])
    cards = {c.point: c for c in state.grammar_schedule("es")}
    assert (cards[PLURALS].due_seq, cards[PLURALS].reps) == (5, 0)
    assert (cards[SER].stability, cards[SER].due_seq, cards[SER].reps) == (5.0, 8, 1)
    assert (cards[NEG].stability, cards[NEG].lapses, cards[NEG].due_seq) == (2.0, 1, 6)


# -- planning ------------------------------------------------------------------------------


def test_the_planner_recycles_due_points_review_first(tmp_path, script):
    state = LearnerState(tmp_path / "s.db")
    taught = [p.id for p in SYL.points[:12]]
    for n, g in enumerate(taught, 1):
        _record(state, script, n, [g])
    spec = plan_next(state, StateConfig(), lang="es", topic="t")
    order = {p.id: i for i, p in enumerate(SYL.points)}
    due = recycle.pick(state.grammar_schedule("es"), 13, max_points=3, order=order)
    # The two most overdue get review drills, the next the review translation group.
    assert spec.review_points == due and len(due) == 3
    reviews = [d for d in spec.drill_plan if d.recycle]
    assert [d.point for d in reviews] == due[:2]
    assert spec.drill_plan[: len(reviews)] == reviews  # review first
    assert all(d.type in ("transformation", "substitution", "replacement") for d in reviews)
    today = [d for d in spec.drill_plan if not d.recycle]
    assert len(today) <= 3 and any(d.type == "response" for d in today)
    assert spec.review_groups == 1 and spec.lapsed_points == []
    # The prompt asks for them, and the reviewer is told they're deliberate.
    prompt = _plan_prompt(spec)
    assert prompt.index("Review of an earlier point") < prompt.index("Response drills")
    assert f'review_of "{due[0]}"' in prompt and "4-5" in prompt
    assert f'1 of kind "review", one on each of these earlier points: {due[2]} (' in prompt
    assert "review_of are short reviews of earlier points" in _review_context(spec)


def test_a_point_lapsing_on_flashcards_is_recycled_first(tmp_path, script):
    state = LearnerState(tmp_path / "s.db")
    taught = [p.id for p in SYL.points[:6]]
    for n, g in enumerate(taught, 1):
        line = script.dialog[0].model_copy(update={"text": f"Frase {n}.", "grammar_tags": [g]})
        _record(state, script, n, [g], dialog=[line])
    # SYL.points[1] isn't due for a while; its sentence is being forgotten.
    recall = {item_id("es", "phrase", "Frase 2."): ItemRecall("x", struggling=True)}
    spec = plan_next(state, StateConfig(), lang="es", topic="t", recall=recall)
    assert spec.review_points[0] == taught[1] and spec.lapsed_points == [taught[1]]


def test_recycling_off_keeps_the_old_review_groups(tmp_path, script):
    state = LearnerState(tmp_path / "s.db")
    for n, g in enumerate([p.id for p in SYL.points[:8]], 1):
        _record(state, script, n, [g])
    spec = plan_next(state, StateConfig(grammar_recycle_max=0), lang="es", topic="t")
    assert not any(d.recycle for d in spec.drill_plan)
    assert spec.review_points == [SYL.points[0].id] and spec.review_groups == 1


# -- the drill mix -------------------------------------------------------------------------


def test_review_drills_cost_today_one_drill_and_the_least_productive_goes():
    e_i = SYL.get("es.a1.stem_e_i")  # person_number, substitution, response
    # Four noun items: a noun drill of their own, and the person-number drill (the one
    # closest to repetition) goes to keep four.
    before = plan_drills([e_i], advanced=False, noun_items=4)
    assert [d.type for d in before] == ["substitution", "response", "replacement", "noun"]
    after = plan_drills([e_i], advanced=False, noun_items=4, recycle=[SYL.get(NEG)])
    assert [(d.type, d.recycle) for d in after] == [
        ("transformation", True), ("substitution", False), ("response", False),
        ("noun", False),
    ]  # fmt: skip
    # Answering yes mostly repeats the question: dropped when there's another group.
    tener = SYL.get("es.a1.tener")
    resp = next(d for d in plan_drills([tener], advanced=False, recycle=[SYL.get(SER)])
                if d.type == "response")  # fmt: skip
    assert resp.kinds == ["information", "answer_no"]


def test_a_review_drill_forms_sentences_from_the_points_own_hints():
    neg = recycle_drill(SYL.get(NEG))
    assert (neg.type, neg.from_form, neg.to_form, neg.recycle) == (
        "transformation", "affirmative", "negative", True)  # fmt: skip
    assert recycle_drill(SYL.get("es.a1.present_ar")).type == "substitution"
    assert recycle_drill(SYL.get("es.a1.subject_pronouns")).type == "replacement"
    # A perspective-sensitive point is reviewed by its transformation (mi -> nuestro).
    assert recycle_drill(SYL.get("es.a1.possessives")).type == "transformation"
    assert recycle_drill(SYL.get("es.a1.greetings")).type == "substitution"  # no hint fits
    # Not the same transformation as another drill in the lesson.
    taken = [PlannedDrill(type="transformation", from_form="affirmative", to_form="negative")]
    assert recycle_drill(SYL.get(NEG), taken).type == "substitution"


# -- the lesson ----------------------------------------------------------------------------


def _with_review_drills(fsi: LessonScript) -> LessonScript:
    neg = TransformationDrill(
        from_form="affirmative", to_form="negative", review_of=NEG,
        instruction_en="Make each sentence negative.",
        items=[TransformationItem(given=g, answer=a) for g, a in (
            ("Necesito una llanta.", "No necesito una llanta."),
            ("La bicicleta es nueva.", "La bicicleta no es nueva."),
            ("Don Luis tiene el casco.", "Don Luis no tiene el casco."),
            ("Pagamos cien pesos.", "No pagamos cien pesos."),
        )],
    )  # fmt: skip
    plur = SubstitutionDrill(
        mode="simple", model="Necesito una llanta.", review_of=PLURALS,
        items=[SubstitutionItem(cue=c, answer=a) for c, a in (
            ("dos", "Necesito dos llantas."), ("casco", "Necesito dos cascos."),
            ("tres", "Necesito tres cascos."), ("motor", "Necesito tres motores."),
        )],
    )  # fmt: skip
    return fsi.model_copy(update={"drills": [neg, plur, *fsi.drills],
                                  "review_points": [NEG, PLURALS]})  # fmt: skip


def _spec_with_reviews(fsi):
    spec = _fsi_spec(fsi)
    plan = [
        PlannedDrill(type="transformation", point=NEG, from_form="affirmative",
                     to_form="negative", recycle=True),
        PlannedDrill(type="substitution", point=PLURALS, recycle=True),
        *spec.drill_plan,
    ]  # fmt: skip
    return spec.model_copy(update={"drill_plan": plan, "review_points": [NEG, PLURALS]})


@pytest.fixture
def fsi(script) -> LessonScript:
    return _fsi_script(script)


def test_a_lesson_needs_its_short_review_drills(fsi):
    spec = _spec_with_reviews(fsi)
    good = _with_review_drills(fsi)
    issues = validate_script(good, spec)
    assert not [i for i in issues if i.severity == "error"], issues
    missing = good.model_copy(update={"drills": good.drills[1:]})
    assert "missing_review_drill" in {i.code for i in validate_script(missing, spec)}
    long = good.drills[1].model_copy(update={"items": good.drills[1].items * 2})
    too_long = good.model_copy(update={"drills": [good.drills[0], long, *good.drills[2:]]})
    assert "substitution_item_count" in {
        i.code for i in validate_script(too_long, spec) if i.severity == "error"
    }


def test_review_of_is_in_the_planned_schema_only():
    planned = lesson_tool_schema("es", planned=True)["$defs"]
    assert "review_of" in planned["SubstitutionDrill"]["properties"]
    assert "review_of" in planned["TransformationDrill"]["properties"]
    legacy = lesson_tool_schema("es", planned=False)["$defs"]
    assert "review_of" not in legacy["SubstitutionDrill"]["properties"]
    props = lesson_tool_schema("es", planned=True)["properties"]
    assert "lapsed_points" not in props and "review_points" not in props


def test_the_pdf_shows_what_is_reviewed(fsi, tmp_path):
    from corvo import pdf

    lesson = _with_review_drills(fsi)
    data = json.loads(pdf._data(lesson))
    assert data["recycled"] == ["Negation with no", "Plurals"]
    assert data["transformation"][0]["review"] == "Review: Negation with no"
    assert [s.get("review") for s in data["substitution"]].count("Review: Plurals") == 1
    assert pdf.render_pdf(lesson, tmp_path / "l.pdf").read_bytes().startswith(b"%PDF")
    plain = json.loads(pdf._data(fsi.model_copy(update={"review_points": []})))
    assert "recycled" not in plain
