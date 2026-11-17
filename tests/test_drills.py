"""FSI-style drills (drills.py): the planner picks drills from the grammar point's hints,
the new drill types are validated and rendered (audio, PDF, flashcards), noun-category
items (genders, measure words, counters) come back in a spaced rotation instead of a
fixed drill, and the mix shifts after a level."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from corvo.config import LessonConfig, LLMConfig, StateConfig
from corvo.drills import (
    drilled_noun_items,
    is_advanced,
    pick_noun_items,
    plan_drills,
    point_hints,
    translation_mix,
)
from corvo.langs import get_language
from corvo.planner import plan_next
from corvo.schema import (
    LessonScript,
    LessonSpec,
    NounItem,
    PlannedDrill,
    ResponseDrill,
    ResponseItem,
    SubstitutionDrill,
    SubstitutionItem,
    TransformationDrill,
    TransformationItem,
    TranslationDrill,
    TranslationItem,
)
from corvo.sequence import build_timeline
from corvo.state import LearnerState, item_id
from corvo.syllabus import DrillHint, GrammarPoint, load_syllabus
from corvo.validate import validate_script

ROOT = Path(__file__).resolve().parent.parent


def point(pid="es.a1.x", level="A1", band="", category=None, drills=()):
    return GrammarPoint(
        id=pid, level=level, band=band, title="t", description="d", category=category,
        drills=[DrillHint.model_validate(d) for d in drills],
    )  # fmt: skip


# -- hints and the plan ------------------------------------------------------------------


def test_hints_parse_short_and_long_forms():
    p = point(drills=[
        "response",
        {"transformation": {"from": "present", "to": "preterite"}},
        {"type": "response", "kinds": ["choice", "answer_no"]},
        {"replacement": {"note": "este/ese/aquel"}},
    ])  # fmt: skip
    kinds = [(h.type, h.from_form, h.to_form, tuple(h.kinds), h.note) for h in p.drills]
    assert kinds == [
        ("response", "", "", (), ""),
        ("transformation", "present", "preterite", (), ""),
        ("response", "", "", ("choice", "answer_no"), ""),
        ("replacement", "", "", (), "este/ese/aquel"),
    ]


def test_the_plan_follows_the_points_hints():
    p = point(drills=["person_number", {"transformation": {"from": "present", "to": "preterite"}}])
    plan = plan_drills([p], advanced=False)
    assert [(d.type, d.from_form, d.to_form) for d in plan] == [
        ("person_number", "", ""),
        ("transformation", "present", "preterite"),
        ("replacement", "", ""),  # a basic sentence drill before the shift
        ("response", "", ""),  # every lesson answers questions
    ]
    assert all(d.point == "es.a1.x" for d in plan)
    assert plan[-1].kinds == ["information", "yes_no"]


def test_without_hints_the_category_decides_and_politeness_is_a_transformation():
    assert [h.type for h in point_hints(point(category="question"))] == ["response", "variation"]
    assert [h.type for h in point_hints(point())] == ["replacement", "response"]
    plan = plan_drills([point(category="politeness")], advanced=False)
    t = next(d for d in plan if d.type == "transformation")
    assert (t.from_form, t.to_form) == ("polite", "plain")
    neg = plan_drills([point(category="negation")], advanced=False)
    assert ("transformation", "affirmative", "negative") in [
        (d.type, d.from_form, d.to_form) for d in neg
    ]
    assert next(d for d in neg if d.type == "response").kinds == ["answer_no"]


def test_the_plan_has_two_to_four_drills():
    many = point(drills=[
        "person_number", "substitution", "variation", "transformation", "response", "replacement",
    ])  # fmt: skip
    plan = plan_drills([many], advanced=False)
    assert len(plan) == 4 and any(d.type == "response" for d in plan)
    one = point(drills=["response"])
    plan = plan_drills([one], advanced=True)  # no basic drill to add after the shift
    assert 2 <= len(plan) <= 4, plan


# -- perspective-sensitive points (este/ese, mi/tu, ir/venir) -------------------------------


def _sensitive(pid="es.a1.demo", drills=()):
    p = point(pid=pid, category="agreement", drills=drills)
    return p.model_copy(update={"perspective_sensitive": True})


def test_a_perspective_sensitive_point_gets_transformations_not_response_drills():
    """es-0026: "¿Se lleva esta chamarra o esa?" -> "Me llevo esta": the answerer stands on
    the other side, so the reviewer held the lesson three times. The point's own response
    hint, the every-lesson response drill and the fallback padding all skip it."""
    demo = _sensitive(drills=[
        "replacement",
        {"transformation": {"from": "este (near the speaker)", "to": "ese (near the listener)"}},
        {"response": {"kinds": ["choice"]}},
    ])  # fmt: skip
    plan = plan_drills([demo], advanced=False)
    assert [d.type for d in plan] == ["replacement", "transformation"]
    assert plan_drills([demo], advanced=True, per_lesson=(3, 4))  # padded without response
    assert not any(
        d.type == "response" for d in plan_drills([demo], advanced=True, per_lesson=(3, 4))
    )
    # Without a transformation hint of its own (or with only category defaults), the point
    # gets one said by a single speaker.
    bare = _sensitive(drills=["replacement", "response"])
    t = [d for d in plan_drills([bare], advanced=False) if d.type == "transformation"]
    assert len(t) == 1 and "One speaker says both sentences" in t[0].note
    assert [h.type for h in point_hints(_sensitive())] == ["replacement", "transformation"]
    # A lesson with another point still answers questions, on that point.
    other = point(pid="es.a1.other", drills=["substitution"])
    resp = [d for d in plan_drills([demo, other], advanced=False) if d.type == "response"]
    assert [d.point for d in resp] == ["es.a1.other"]
    # Recycled later, it's reviewed by its transformation.
    from corvo.drills import recycle_drill

    assert recycle_drill(demo).type == "transformation"


def test_bundled_perspective_points_are_flagged_and_have_a_transformation():
    flagged = {
        lang: {p.id for p in load_syllabus(lang).points if p.perspective_sensitive}
        for lang in ("es", "ja", "zh")
    }
    assert {"es.a1.demonstratives", "es.a1.possessives"} <= flagged["es"]
    assert {"ja.a1.kosoado_things", "ja.a1.places_location_words"} <= flagged["ja"]
    assert {"zh.a1.qu_lai", "zh.a2.direction_simple"} <= flagged["zh"]
    for lang in flagged:
        for p in load_syllabus(lang).points:
            if p.perspective_sensitive:
                assert not any(h.type == "response" for h in p.drills), p.id
                assert any(h.type == "transformation" for h in p.drills), p.id


def test_es_0026_demonstratives_is_planned_without_a_response_drill(tmp_path):
    syl = load_syllabus("es")
    state = LearnerState(tmp_path / "s.db")
    order = [p.id for p in syl.points]
    state.assume_grammar("es", order[: order.index("es.a1.demonstratives")])
    spec = plan_next(state, StateConfig(), lang="es", topic="Choosing a jacket at a market")
    assert spec.grammar_points == ["es.a1.demonstratives"]
    own = [d for d in spec.drill_plan if not d.recycle]
    assert "response" not in {d.type for d in own}
    assert ("transformation", "este (near the speaker)", "ese (near the listener)") in {
        (d.type, d.from_form, d.to_form) for d in own
    }


# -- level shift ------------------------------------------------------------------------


def test_level_shift_by_cefr_level_or_band():
    assert not is_advanced(point(level="A2"), "A2")
    assert is_advanced(point(level="B1"), "A2")
    assert not is_advanced(point(level="B1"), "")
    assert not is_advanced(point(pid="ja.a2.x", level="A2", band="N4"), "N4")
    assert is_advanced(point(pid="ja.b1.x", level="B1", band="N3"), "N4")
    assert is_advanced(point(pid="zh.b1.x", level="B1", band="HSK4"), "HSK3")


def test_after_the_shift_basic_drills_give_way_to_response_and_review():
    p = point(drills=["replacement", "variation", "person_number", "response"])
    before = [d.type for d in plan_drills([p], advanced=False)]
    after = [d.type for d in plan_drills([p], advanced=True)]
    assert "replacement" in before and "variation" in before
    assert "replacement" not in after and "variation" not in after
    assert "response" in after and "person_number" in after
    assert translation_mix(False, 10, 6, True) == (3, 1)
    assert translation_mix(True, 10, 6, True) == (4, 2)
    assert translation_mix(False, 3, 6, True) == (3, 0)  # FSI: review drills from unit 6


def test_planner_shifts_spanish_after_a2(tmp_path):
    syl = load_syllabus("es")
    state = LearnerState(tmp_path / "s.db")
    state.assume_grammar("es", [p.id for p in syl.points if p.level in ("A1", "A2")])
    spec = plan_next(state, StateConfig(), lang="es", topic="t")
    assert spec.level.startswith("B1")
    assert not {d.type for d in spec.drill_plan} & {"replacement", "variation"}
    assert spec.translation_patterns == 4 and spec.noun_items == []  # no new nouns either
    # Configurable per course: never shift.
    spec = plan_next(state, StateConfig(drill_shift_after=""), lang="es", topic="t")
    assert {d.type for d in spec.drill_plan} & {"replacement", "variation"}
    assert spec.translation_patterns == 3


def test_planner_uses_the_syllabus_hints_and_drops_the_fixed_noun_drill(tmp_path):
    state = LearnerState(tmp_path / "s.db")
    spec = plan_next(state, StateConfig(), lang="es", topic="t")
    p = load_syllabus("es").get(spec.grammar_points[0])
    assert spec.planned and spec.gender_drills == 0 and spec.progressive_drills == 0
    wanted = {(d.type, d.from_form, d.to_form) for d in (plan_drills([p], advanced=False))}
    assert {(d.type, d.from_form, d.to_form) for d in spec.drill_plan} == wanted
    # The legacy plan is still there for courses that turn FSI drills off.
    legacy = plan_next(state, StateConfig(fsi_drills=False), lang="es", topic="t")
    assert not legacy.planned and legacy.gender_drills == 1 and legacy.progressive_drills == 2


# -- noun-category review items ----------------------------------------------------------


def _replacement_with(nouns: list[str]) -> SubstitutionDrill:
    items = [SubstitutionItem(cue=n, answer=f"Quiero {n} nuevo.") for n in nouns]
    items += [SubstitutionItem(cue="ella", answer="Ella quiere eso."), SubstitutionItem(
        cue="nosotros", answer="Queremos eso.")]  # fmt: skip
    return SubstitutionDrill(mode="replacement", model="Quiero eso.", items=items)


def _record(state: LearnerState, script: LessonScript, n: int, nouns: list[NounItem]) -> None:
    drills = [_replacement_with([i.noun for i in nouns])] if nouns else []
    state.record_lesson(
        script.model_copy(update={"id": f"es-{n:04d}", "drills": drills, "noun_items": nouns})
    )


def test_noun_items_rotate_when_due_taper_and_new_only_when_caught_up(tmp_path, script):
    """30 lessons: an item is drilled again only when due (after 2, 4, 8 lessons), it's
    retired after its last interval, and new items come only when none is due (and
    few are in rotation), so some lessons have none."""
    lng = get_language("es")
    state = LearnerState(tmp_path / "s.db")
    intervals = [2, 4, 8]
    drilled: dict[str, list[int]] = {}
    for n in range(1, 31):
        history = state.cue_exposures("es")
        picked = pick_noun_items(
            lng, history, n, unlocked_points={"es.a1.gender_articles"}, intervals=intervals,
            max_items=4, new_items=2, max_active=4,
        )  # fmt: skip
        fresh = [i for i in picked if not history.get(i.noun)]
        due = [i for i in picked if history.get(i.noun)]
        assert not (fresh and due), (n, picked)  # new ones only when caught up
        for i in due:
            seqs = history[i.noun]
            assert n >= seqs[-1] + intervals[len(seqs) - 1], (n, i.noun, seqs)  # only when due
            assert len(seqs) <= len(intervals)  # retired after the last interval
        for i in picked:
            drilled.setdefault(i.noun, []).append(n)
        _record(state, script, n, picked)
    # The first items went through the whole schedule (never sooner than due) and retired.
    first = next(iter(drilled))
    gaps = [b - a for a, b in zip(drilled[first], drilled[first][1:], strict=False)]
    assert len(gaps) == len(intervals), (first, drilled[first])
    assert all(g >= w for g, w in zip(gaps, intervals, strict=True)), gaps
    assert len(drilled) >= 6  # new items kept coming in when caught up
    per_lesson = [sum(n in v for v in drilled.values()) for n in range(1, 31)]
    assert max(per_lesson) <= 4 and 0 in per_lesson  # not a fixed slot: some lessons have none


def test_recall_speeds_up_forgotten_items_and_retires_known_ones(tmp_path, script):
    from corvo.recall import ItemRecall

    lng = get_language("es")
    state = LearnerState(tmp_path / "s.db")
    mapa, mano = (NounItem(**i) for i in lng.noun_pool if i["noun"] in ("mapa", "mano"))
    _record(state, script, 1, [mapa, mano])
    _record(state, script, 2, [])
    _record(state, script, 3, [mapa, mano])  # both drilled twice
    common = dict(unlocked_points={"es.a1.gender_articles"}, intervals=[2, 4, 8, 16],
                  max_items=4, new_items=0, item_id=lambda n: item_id("es", "cue", n))  # fmt: skip
    history = state.cue_exposures("es")
    assert pick_noun_items(lng, history, 4, **common) == []  # next due at lesson 7
    recall = {
        item_id("es", "cue", "mapa"): ItemRecall("x", struggling=True),
        item_id("es", "cue", "mano"): ItemRecall("y", known=True),
    }
    assert [i.noun for i in pick_noun_items(lng, history, 4, recall=recall, **common)] == ["mapa"]
    # At lesson 7 "mano" would be due, but flashcards say it's known: retired.
    assert [i.noun for i in pick_noun_items(lng, history, 7, recall=recall, **common)] == ["mapa"]
    assert [i.noun for i in pick_noun_items(lng, history, 7, **common)] == ["mano", "mapa"]


def test_noun_items_wait_for_their_point(tmp_path):
    lng = get_language("ja")
    base = dict(intervals=[2, 4], max_items=10, new_items=10)
    assert pick_noun_items(lng, {}, 1, unlocked_points=set(), **base) == []
    tsu = pick_noun_items(lng, {}, 1, unlocked_points={"ja.a1.counters_tsu_nin"}, **base)
    assert tsu and {i.marker for i in tsu} <= {"つ", "人"}
    more = pick_noun_items(
        lng, {}, 1, unlocked_points={"ja.a1.counters_tsu_nin", "ja.a1.counters_objects"}, **base
    )
    assert {"本", "枚", "匹"} & {i.marker for i in more}
    pool = [NounItem(**d) for d in lng.noun_pool]
    readings = {i.form: i.reading for i in pool}
    assert readings["鉛筆を一本"] == "enpitsu o ippon" and readings["猫が三匹"] == "neko ga sanbiki"
    assert {"本", "枚", "匹", "冊", "台", "個"} <= {i.marker for i in pool}


def test_due_noun_items_fold_into_a_replacement_drill_or_get_their_own():
    p = point(drills=["person_number", "response"])
    folded = plan_drills([p], advanced=False, noun_items=2, standalone_min=4)
    carrier = [d for d in folded if d.noun_items]
    assert len(carrier) == 1 and carrier[0].type == "replacement"
    alone = plan_drills([p], advanced=False, noun_items=5, standalone_min=4)
    assert [d.type for d in alone if d.noun_items] == ["noun"]
    # After the shift the replacement drill comes back only to carry them.
    adv = plan_drills([p], advanced=True, noun_items=1)
    assert [d.type for d in adv if d.noun_items] == ["replacement"]
    assert "replacement" not in [d.type for d in plan_drills([p], advanced=True)]


def test_planner_brings_back_the_learners_due_genders(tmp_path, script):
    """Legacy lessons' gender-drill cues count as exposures, so a learner coming from
    the fixed gender drill gets those nouns back when they're due."""
    state = LearnerState(tmp_path / "s.db")
    state.assume_grammar("es", ["es.a1.greetings", "es.a1.subject_pronouns", "es.a1.ser_identity",
                                "es.a1.gender_articles"])  # fmt: skip
    gender = SubstitutionDrill(
        mode="gender", model="Necesito el mapa.",
        items=[SubstitutionItem(cue=n, answer=f"Necesito {a} {n}.") for a, n in (
            ("el", "mapa"), ("la", "mano"), ("el", "día"))],
    )  # fmt: skip
    state.record_lesson(script.model_copy(update={"id": "es-0001", "drills": [gender]}))
    for n in (2, 3):
        state.record_lesson(script.model_copy(update={"id": f"es-{n:04d}", "drills": []}))
    spec = plan_next(state, StateConfig(), lang="es", topic="t")
    assert {i.noun for i in spec.noun_items} == {"mapa", "mano", "día"}
    p = load_syllabus("es").get(spec.grammar_points[0])
    carriers = [d.type for d in spec.drill_plan if d.noun_items]
    # 3 due (< noun_standalone_min): folded into a replacement drill, unless the point
    # itself has a noun drill.
    assert carriers == (["noun"] if any(h.type == "noun" for h in p.drills) else ["replacement"])
    from corvo.generate import spec_prompt

    assert "mapa (el mapa)" in spec_prompt(spec)


# -- generator prompt and schema ---------------------------------------------------------


def _spec(**kw) -> LessonSpec:
    plan = [
        PlannedDrill(type="replacement", point="es.a1.gender_articles", noun_items=True),
        PlannedDrill(type="person_number", point="es.a1.gender_articles"),
        PlannedDrill(type="transformation", from_form="present", to_form="preterite"),
        PlannedDrill(type="response", kinds=["information", "answer_no"]),
    ]
    return LessonSpec(
        id="es-0009", lang="es", topic="t", grammar_points=["es.a1.gender_articles"],
        drill_plan=plan, gender_drills=0, progressive_drills=0, review_groups=1,
        review_points=["es.a1.ser_identity"],
        noun_items=[NounItem(noun="mapa", form="el mapa", gloss="map", marker="el")], **kw,
    )  # fmt: skip


def test_the_prompt_asks_for_the_planned_drills_and_the_schema_has_their_types():
    from corvo import generate

    spec = _spec()
    prompt = generate.spec_prompt(spec)
    assert 'replacement drill (substitution mode "replacement") on es.a1.gender_articles' in prompt
    assert "mapa (el mapa)" in prompt and "from present to preterite" in prompt
    assert "one group per kind (information, answer_no)" in prompt
    assert 'of kind "review", one on each of these earlier points: es.a1.ser_identity' in prompt
    assert "Gender cues" not in prompt and "gender drill(s)" not in prompt
    system = generate.system_prompt("es", planned=True)
    assert "answer_no" in system and "Spanish: in replacement drills" in system
    assert generate.system_prompt("es") == generate.SYSTEM_PROMPT  # legacy unchanged
    schema = generate.lesson_tool_schema("es", planned=True)
    assert {"ResponseDrill", "TransformationDrill"} <= set(schema["$defs"])
    modes = schema["$defs"]["SubstitutionDrill"]["properties"]["mode"]["enum"]
    assert set(modes) == {"simple", "gender", "replacement", "person_number"}
    legacy = generate.lesson_tool_schema("es")
    assert "ResponseDrill" not in legacy["$defs"] and "noun_items" not in legacy["properties"]
    legacy_modes = legacy["$defs"]["SubstitutionDrill"]["properties"]["mode"]["enum"]
    assert legacy_modes == ["simple", "gender", "progressive"]


def test_the_generator_and_reviewer_are_told_about_perspective_flips():
    """The generator keeps perspective-sensitive forms out of response drills (or gives
    the answerer's form, cue included); the reviewer still flags a real flip."""
    from corvo import generate

    system = generate.system_prompt("es", planned=True)
    assert "a cue is always the word the answer uses" in system
    # Transformations in place of response drills mustn't turn into the translation
    # groups' sentences (es-0026's other recurring hold).
    assert "no answer repeats a sentence from a drill above" in system
    review = generate.review_system("es", planned=True)
    assert "speaker-relative words" in review and 'instead of "esa"' in review
    plain = generate.spec_prompt(_spec())
    assert "Perspective-sensitive points" not in plain
    spec = _spec().model_copy(
        update={
            "grammar_points": ["es.a1.demonstratives"],
            "review_points": ["es.a1.possessives"],
        }
    )
    prompt = generate.spec_prompt(spec)
    assert (
        "Perspective-sensitive points: es.a1.demonstratives (Demonstratives); "
        "es.a1.possessives (Possessive adjectives)."
    ) in prompt
    assert "keep these forms out of the questions and answers" in prompt


def test_response_drills_stay_within_the_taught_points():
    """ja-0002's response drills invented prices (三百円) before the prices point: the
    generator and the reviewer are told what was taught, and to use nothing later."""
    from corvo import generate
    from corvo.generate import Generator

    system = generate.system_prompt("es", planned=True)
    assert "nothing from later points" in system
    assert "no numbers, prices, times or dates before the points that teach them" in system
    assert "prices or times before their points" in generate.review_system("es", planned=True)
    spec = _spec(taught_points=["es.a1.ser_identity"])
    prompt = generate.spec_prompt(spec)
    assert "Grammar points already taught" in prompt and "es.a1.ser_identity (" in prompt
    seen = []

    class Backend:
        def call(self, **kw):
            seen.append(kw["turns"][0][1])
            return {"issues": []}

    script = LessonScript.model_validate_json(
        (ROOT / "fixtures/lessons/es-0001.json").read_text("utf-8")
    )
    Generator(LLMConfig(), backend=Backend()).review(script, spec)
    assert "Grammar points already taught" in seen[0]
    Generator(LLMConfig(), backend=Backend()).review(script, _spec())
    assert "No grammar points were taught before" in seen[1]


def test_the_reviewer_is_told_what_is_deliberate_review():
    """The native-speaker review saw noun review items as untaught material and made the
    generator drop them; it's told they're deliberate, and doesn't see the plan fields."""
    from corvo.generate import Generator

    seen = []

    class Backend:
        def call(self, **kw):
            seen.append(kw["turns"][0][1])
            return {"issues": []}

    spec = _spec()
    script = LessonScript.model_validate_json(
        (ROOT / "fixtures/lessons/es-0001.json").read_text("utf-8")
    ).model_copy(update={"noun_items": spec.noun_items, "review_points": spec.review_points})
    Generator(LLMConfig(), backend=Backend()).review(script, spec)
    assert "deliberate gender review cues" in seen[0] and "mapa (el mapa)" in seen[0]
    assert "es.a1.ser_identity" in seen[0]
    assert '"noun_items"' not in seen[0] and '"review_points"' not in seen[0]


def test_legacy_specs_keep_their_cache_key():
    from corvo.config import LLMConfig
    from corvo.generate import _spec_hash

    spec = LessonSpec(id="es-0001", lang="es", topic="t", grammar_points=["es.a1.greetings"])
    # The key a spec had before FSI plans existed (fields at their defaults are dropped).
    assert _spec_hash(spec, LLMConfig()) == _spec_hash(
        LessonSpec.model_validate(spec.model_dump(exclude={"drill_plan", "noun_items"})),
        LLMConfig(),
    )
    assert _spec_hash(_spec(), LLMConfig()) != _spec_hash(spec, LLMConfig())


# -- the new drill types: validation -----------------------------------------------------


def _fsi_script(script: LessonScript) -> LessonScript:
    drills = [
        SubstitutionDrill(
            mode="replacement", model="Este carro es nuevo.", model_translation="This car is new.",
            items=[
                SubstitutionItem(cue="casas", answer="Estas casas son nuevas."),
                SubstitutionItem(cue="aquellas", answer="Aquellas casas son nuevas."),
                SubstitutionItem(cue="mapa", answer="Aquel mapa es nuevo."),
                SubstitutionItem(cue="viejo", answer="Aquel mapa es viejo."),
                SubstitutionItem(cue="bicicletas", answer="Aquellas bicicletas son viejas."),
                SubstitutionItem(cue="esta", answer="Esta bicicleta es vieja."),
                SubstitutionItem(cue="llanta", answer="Esta llanta es vieja."),
                SubstitutionItem(cue="problema", answer="Este problema es viejo."),
            ],
        ),
        SubstitutionDrill(
            mode="person_number", model="Necesito arreglar la bicicleta.",
            items=[SubstitutionItem(cue=c, answer=a) for c, a in (
                ("nosotros", "Necesitamos arreglar la bicicleta."),
                ("ella", "Necesita arreglar la bicicleta."),
                ("ustedes", "Necesitan arreglar la bicicleta."),
                ("tú", "Necesitas arreglar la bicicleta."),
            )],  # one cue per distinct form (feedback 20261109-182656-78f87d)
        ),
        TransformationDrill(
            from_form="present", to_form="preterite",
            instruction_en="Change each sentence to the past.",
            items=[TransformationItem(given=g, answer=a) for g, a in (
                ("Arreglo la bicicleta.", "Arreglé la bicicleta."),
                ("Necesito una llanta.", "Necesité una llanta."),
                ("Pago cien pesos.", "Pagué cien pesos."),
                ("Llego mañana.", "Llegué ayer."),
                ("Compro un casco.", "Compré un casco."),
                ("Hablo con Don Luis.", "Hablé con Don Luis."),
            )],
        ),
        ResponseDrill(kind="information", items=[ResponseItem(question=q, answer=a) for q, a in (
            ("¿Qué necesita Ana?", "Necesita arreglar su bicicleta."),
            ("¿Cuánto cuesta?", "Cuesta cien pesos."),
            ("¿Para cuándo la necesita?", "La necesita para mañana."),
            ("¿Qué le pasa a la bicicleta?", "Tiene una llanta ponchada."),
        )]),
        ResponseDrill(kind="answer_no", items=[ResponseItem(question=q, answer=a) for q, a in (
            ("¿Cuesta doscientos pesos?", "No, no cuesta doscientos pesos."),
            ("¿La necesita para hoy?", "No, no la necesito para hoy."),
            ("¿Tiene dos llantas ponchadas?", "No, no tiene dos llantas ponchadas."),
            ("¿Es usted Don Luis?", "No, no soy Don Luis."),
        )]),
        TranslationDrill(kind="variation", pattern="", model="Necesito arreglar mi bicicleta.",
                         items=[TranslationItem(prompt_en=p, answers=[a]) for p, a in (
            ("I need to fix my car.", "Necesito arreglar mi carro."),
            ("We need to fix our bicycle.", "Necesitamos arreglar nuestra bicicleta."),
            ("She needs to fix her bicycle.", "Necesita arreglar su bicicleta."),
            ("I need to sell my bicycle.", "Necesito vender mi bicicleta."),
        )]),
        *[d for d in script.drills if isinstance(d, TranslationDrill)],
        TranslationDrill(kind="review", pattern="ser for identity", items=[
            TranslationItem(prompt_en=p, answers=[a]) for p, a in (
                ("I'm Ana.", "Soy Ana."), ("He's a mechanic.", "Es mecánico."),
                ("We're from Monterrey.", "Somos de Monterrey."),
                ("Are you Don Luis?", "¿Usted es Don Luis?"),
            )]),
    ]  # fmt: skip
    nouns = [
        NounItem(noun="mapa", form="el mapa", gloss="map", marker="el"),
        NounItem(noun="problema", form="el problema", gloss="problem", marker="el"),
    ]
    return script.model_copy(update={"id": "es-0009", "drills": drills, "noun_items": nouns})


@pytest.fixture
def fsi(script) -> LessonScript:
    return _fsi_script(script)


def _fsi_spec(script: LessonScript) -> LessonSpec:
    return LessonSpec(
        id="es-0009", lang="es", topic="t", grammar_points=list(script.grammar_points),
        gender_drills=0, progressive_drills=0, review_groups=1,
        review_points=["es.a1.ser_identity"], noun_items=list(script.noun_items),
        drill_plan=[
            PlannedDrill(type="replacement", noun_items=True),
            PlannedDrill(type="person_number"),
            PlannedDrill(type="transformation", from_form="present", to_form="preterite"),
            PlannedDrill(type="response", kinds=["information", "answer_no"]),
            PlannedDrill(type="variation"),
        ],
    )  # fmt: skip


def errors(script, spec=None) -> list[str]:
    return [i.code for i in validate_script(script, spec) if i.severity == "error"]


def test_a_good_fsi_lesson_passes(fsi):
    issues = validate_script(fsi, _fsi_spec(fsi))
    assert not [i for i in issues if i.severity == "error"], issues
    assert "replacement_no_agreement" not in {i.code for i in issues}


def test_response_answers_are_full_sentences(fsi):
    def with_answer(kind, answer):
        d = ResponseDrill(kind=kind, items=[ResponseItem(question="¿Es usted Ana?", answer=answer)])
        return fsi.model_copy(update={"drills": [d]})

    assert "response_bare_yes_no" in errors(with_answer("yes_no", "Sí."))
    assert "response_bare_yes_no" in errors(with_answer("yes_no", "Sí, claro."))
    assert "response_bare_yes_no" in errors(with_answer("answer_no", "No, no es."))
    assert errors(with_answer("yes_no", "Sí, soy Ana.")) == []
    assert "response_not_negative" in errors(with_answer("answer_no", "Soy Marta."))
    assert errors(with_answer("answer_no", "No, soy Marta.")) == []


def test_response_answers_in_chinese_and_japanese():
    zh, ja = get_language("zh"), get_language("ja")
    assert zh.bare_yes_no("是的。") and zh.bare_yes_no("不是。") and zh.bare_yes_no("对。")
    assert not zh.bare_yes_no("喝，我喝咖啡。") and zh.has_negation("不，我不喝咖啡。")
    assert ja.bare_yes_no("はい、そうです。") and ja.bare_yes_no("いいえ。")
    assert not ja.bare_yes_no("はい、飲みます。") and not ja.bare_yes_no("はい、猫です。")
    assert ja.has_negation("いいえ、飲みません。") and not ja.has_negation("はい、飲みます。")


def test_transformation_and_variation_checks(fsi):
    same = TransformationDrill(
        from_form="polite", to_form="plain", instruction_en="Say it casually.",
        items=[TransformationItem(given="Voy.", answer="Voy.")],
    )  # fmt: skip
    assert "transformation_unchanged" in errors(fsi.model_copy(update={"drills": [same]}))
    spanish_instruction = same.model_copy(update={
        "instruction_en": "¡Cámbialo al pasado!",
        "items": [TransformationItem(given="Voy.", answer="Fui.")],
    })  # fmt: skip
    assert "non_english_text" in errors(fsi.model_copy(update={"drills": [spanish_instruction]}))
    bare = TranslationDrill(kind="variation", items=[TranslationItem(prompt_en="x", answers=["y"])])
    assert "variation_without_model" in errors(fsi.model_copy(update={"drills": [bare]}))


def test_a_replacement_drill_that_forces_nothing_is_flagged(fsi):
    flat = SubstitutionDrill(mode="replacement", model="Quiero un café.", items=[
        SubstitutionItem(cue="té", answer="Quiero un té."),
        SubstitutionItem(cue="jugo", answer="Quiero un jugo."),
    ])  # fmt: skip
    issues = validate_script(fsi.model_copy(update={"drills": [flat]}))
    assert "replacement_no_agreement" in {i.code for i in issues}
    # Replacement cues chain like progressive ones: each applies to the previous answer.
    assert flat.bases() == ["Quiero un café.", "Quiero un té."]
    assert flat.in_lesson_order("x") == flat


def test_the_plan_is_checked(fsi):
    spec = _fsi_spec(fsi)
    no_response = fsi.model_copy(update={"drills": [
        d for d in fsi.drills if not isinstance(d, ResponseDrill)]})  # fmt: skip
    assert "missing_response_group" in errors(no_response, spec)

    def is_review(d) -> bool:
        return isinstance(d, TranslationDrill) and d.kind == "review"

    no_review = fsi.model_copy(update={"drills": [d for d in fsi.drills if not is_review(d)]})
    assert "too_few_review_groups" in errors(no_review, spec)
    no_person = fsi.model_copy(update={"drills": [
        d for d in fsi.drills
        if not (isinstance(d, SubstitutionDrill) and d.mode == "person_number")]})  # fmt: skip
    assert "too_few_person_number_drills" in errors(no_person, spec)
    unused = spec.model_copy(update={"noun_items": [NounItem(noun="sofá", form="el sofá")]})
    codes = {i.code for i in validate_script(fsi, unused)}
    assert "noun_item_unused" in codes


# -- rendering ---------------------------------------------------------------------------


def test_audio_order_and_voices_of_the_new_drills(fsi):
    t = build_timeline(fsi, LessonConfig())
    titles = [c.title for c in t.chapters]
    order = ["Swap a word", "Change the person", "Change it", "Answer the question"]
    assert [titles.index(c) for c in [*order, "Say it in Spanish"]] == sorted(
        titles.index(c) for c in [*order, "Say it in Spanish"]
    )
    segs = t.segments
    # Transformation: the instruction, then each given sentence, a pause, the answer.
    i = next(k for k, s in enumerate(segs) if s.text == "Change each sentence to the past.")
    assert segs[i].voice == "narrator"
    given, answer = segs[i + 1], segs[i + 2]
    assert (given.text, answer.text) == ("Arreglo la bicicleta.", "Arreglé la bicicleta.")
    assert given.kind == "drill_cue" and answer.kind == "drill_answer" and given.pause_after_s > 1
    # Response: a question in one voice, a pause, the answer in the other.
    q = next(s for s in segs if s.text == "¿Qué necesita Ana?")
    a = segs[segs.index(q) + 1]
    assert a.text == "Necesita arreglar su bicicleta." and a.voice != q.voice
    assert q.pause_after_s > 1
    assert any(s.text == "This time, answer no." for s in segs)
    # Variation: the model sentence is practised, then its English variants.
    m = [s for s in segs if s.text == "Necesito arreglar mi bicicleta." and s.kind == "buildup"]
    assert m and m[-1].start_s < next(s for s in segs if s.text == "I need to fix my car.").start_s
    say_it = [s for s in segs if s.chapter == "Say it in Spanish" and s.voice == "narrator"]
    texts = [s.text for s in say_it]
    assert texts.index("I need to fix my car.") < texts.index("I'm Ana.")  # review last


def test_legacy_lessons_sound_the_same(script):
    """No FSI drill: the timeline is what it always was (the golden pins it exactly)."""
    titles = [c.title for c in build_timeline(script, LessonConfig()).chapters]
    assert "Change it" not in titles and "Answer the question" not in titles
    assert "Noun genders" in titles


def test_pdf_lists_the_new_drills_with_answers(fsi, tmp_path):
    from corvo import pdf

    data = json.loads(pdf._data(fsi))
    assert [s["mode"] for s in data["substitution"]] == ["replacement", "person_number"]
    assert data["transformation"][0]["instruction_en"] == "Change each sentence to the past."
    assert [r["label"] for r in data["response"]] == [
        "Questions: answer with a whole sentence", "Answer no, with a whole sentence"]  # fmt: skip
    assert (
        data["translation"][0]["kind"] == "variation"
        and data["translation"][-1]["kind"] == "review"
    )
    out = pdf.render_pdf(fsi, tmp_path / "lesson.pdf")
    assert out.read_bytes().startswith(b"%PDF")


def test_noun_items_become_flashcards_whose_recall_tapers_the_rotation(fsi, tmp_path):
    """The deck gets a card per noun review item drilled (el mapa: map), whose state item
    is the noun's cue, so recall.py's struggling/known reach pick_noun_items."""
    from corvo.anki import render_anki
    from corvo.cards import notes_from_apkg

    assert [i.noun for i in drilled_noun_items(fsi)] == ["mapa", "problema"]

    class Cache:
        def clip(self, role, lang, text, rate, context=None):
            p = tmp_path / f"{abs(hash(text))}.wav"
            p.write_bytes(b"RIFF")
            return p

    import corvo.anki as anki

    orig = anki.clip_to_mp3
    anki.clip_to_mp3 = lambda clip, target: target.write_bytes(b"ID3")
    try:
        apkg = render_anki(fsi, Cache(), tmp_path / "lesson.apkg", tmp_path)
    finally:
        anki.clip_to_mp3 = orig
    notes, _ = notes_from_apkg(apkg.read_bytes(), "es")
    nouns = [n for n in notes if n.item.startswith("es:cue:")]
    assert [(n.item, n.fields["word"], n.fields["meaning"]) for n in nouns] == [
        ("es:cue:mapa", "el mapa", "map"),
        ("es:cue:problema", "el problema", "problem"),
    ]
    assert all(n.kind == "vocab" for n in nouns)  # the lesson page shows them like words


def test_recording_an_fsi_lesson_counts_its_noun_items_and_review_points(tmp_path, fsi):
    state = LearnerState(tmp_path / "s.db")
    state.record_lesson(fsi.model_copy(update={"review_points": ["es.a1.ser_identity"]}))
    history = state.cue_exposures("es")
    assert history["mapa"] == [1] and history["problema"] == [1]
    assert "casas" not in history  # an ordinary replacement cue isn't a noun review item
