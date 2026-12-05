"""Lesson acceptance (t_17419f41): alex-es es-0027..0030 dry runs were mostly held after 3
attempts. The causes fixed here, in the generator and planner rather than the reviewer:

- the reviewer judged response-drill words against the dialog and new words only, so
  known words (tarjeta, llevar, caja) were "untaught": it now gets the known-words list;
- the noun-review drill took today's frame ("¿Prefiere la noche?", "Mi hermano va a
  arreglar el agua."): it is on the gender point, its frame chosen for the nouns, and it
  doubles as that point's review drill instead of a second drill on the same articles;
- translation groups repeating other drills' sentences are dropped deterministically;
- a ser_identity review drill whose hint note kept one verb form (pattern_drill_one_form);
- stylistic reviewer judgments are minor (generate.STYLE_MINOR).
"""

from __future__ import annotations

import pytest

from corvo.config import LLMConfig
from corvo.drills import plan_drills, recycle_drill
from corvo.generate import (
    NOUN_FRAME,
    STYLE_MINOR,
    Generator,
    review_system,
    spec_prompt,
    system_prompt,
)
from corvo.llm import Turn
from corvo.schema import (
    LessonSpec,
    NounItem,
    PlannedDrill,
    SubstitutionDrill,
    SubstitutionItem,
    TranslationDrill,
    TranslationItem,
)
from corvo.syllabus import load_syllabus
from corvo.validate import dedupe_translations, validate_script
from tests.test_drills import _fsi_script, _fsi_spec

ES = load_syllabus("es")


@pytest.fixture
def fsi(script):
    return _fsi_script(script)


NOUNS = [
    NounItem(noun=n, form=f"{m} {n}", gloss=n, marker=m)
    for n, m in (("moto", "la"), ("ciudad", "la"), ("programa", "el"), ("noche", "la"))
]


# -- the planner: the noun drill ---------------------------------------------------------


def test_the_noun_drill_is_on_the_gender_point_and_doubles_as_its_review():
    """es-0027: direct object pronouns, with gender_articles and ser_identity due. Before,
    a def->indef article review drill AND a gender drill framed on today's point; now
    the gender drill is the gender point's review drill, and ser_identity keeps its own."""
    dop = ES.get("es.a1.direct_object_pronouns")
    due = [ES.get("es.a1.gender_articles"), ES.get("es.a1.ser_identity")]
    plan = plan_drills(
        [dop], advanced=False, noun_items=4, recycle=due, noun_point="es.a1.gender_articles"
    )
    assert [(d.type, d.point, d.recycle) for d in plan] == [
        ("noun", "es.a1.gender_articles", True),
        ("substitution", "es.a1.ser_identity", True),
        ("transformation", "es.a1.direct_object_pronouns", False),
        ("response", "es.a1.direct_object_pronouns", False),
    ]
    assert plan[0].noun_items
    # Without noun_point (other callers), as before.
    old = plan_drills([dop], advanced=False, noun_items=4, recycle=due)
    assert [d.type for d in old if d.recycle] == ["transformation", "substitution"]
    assert next(d for d in old if d.type == "noun").point == "es.a1.direct_object_pronouns"


def test_a_noun_drill_moves_to_the_gender_point_when_that_point_isnt_due():
    ir_a = ES.get("es.a1.ir_a_inf")
    plan = plan_drills(
        [ir_a], advanced=False, noun_items=4, recycle=[ES.get("es.a1.plurals")],
        noun_point="es.a1.gender_articles",
    )  # fmt: skip
    noun = next(d for d in plan if d.type == "noun")
    assert noun.point == "es.a1.gender_articles" and not noun.recycle
    assert [d.point for d in plan if d.recycle] == ["es.a1.plurals"]
    # A lesson on the gender point itself keeps it there.
    own = plan_drills(
        [ES.get("es.a1.gender_articles")], advanced=False, noun_items=4,
        noun_point="es.a1.gender_articles",
    )  # fmt: skip
    assert next(d for d in own if d.type == "noun").point == "es.a1.gender_articles"
    # Folded into a replacement drill (fewer than standalone_min): unchanged.
    few = plan_drills([ir_a], advanced=False, noun_items=2, noun_point="es.a1.gender_articles")
    assert [d.point for d in few if d.noun_items] == ["es.a1.ir_a_inf"]


def _spec(plan, **kw) -> LessonSpec:
    return LessonSpec(
        id="es-0027", lang="es", topic="t", grammar_points=["es.a1.direct_object_pronouns"],
        drill_plan=plan, gender_drills=0, progressive_drills=0, noun_items=NOUNS,
        review_points=[d.point for d in plan if d.recycle] + ["es.a1.days_dates"],
        review_groups=1, known_words=["tarjeta", "llevar", "caja", "preferir"], **kw,
    )  # fmt: skip


def _es_0027_spec() -> LessonSpec:
    plan = plan_drills(
        [ES.get("es.a1.direct_object_pronouns")], advanced=False, noun_items=4,
        recycle=[ES.get("es.a1.gender_articles"), ES.get("es.a1.ser_identity")],
        noun_point="es.a1.gender_articles",
    )  # fmt: skip
    return _spec(plan)


def test_the_prompt_frames_the_noun_review_drill_for_its_nouns():
    prompt = spec_prompt(_es_0027_spec())
    first = prompt[prompt.index("1. ") : prompt.index("2. ")]
    assert 'a gender drill (substitution mode "gender"), 4-5 cues' in first
    assert 'review_of "es.a1.gender_articles"' in first
    assert "moto (la moto), ciudad (la ciudad), programa (el programa), noche" in first
    assert NOUN_FRAME.strip() in first and "a verb like prefer" in first
    # A noun drill that isn't a review gets the frame rule too; a replacement carrier
    # (the nouns are one slot of its chain) doesn't.
    plan = [PlannedDrill(type="noun", point="es.a1.gender_articles", noun_items=True),
            PlannedDrill(type="replacement", point="es.a1.gender_articles")]  # fmt: skip
    assert NOUN_FRAME.strip() in spec_prompt(_spec(plan))
    plan = [PlannedDrill(type="replacement", point="es.a1.gender_articles", noun_items=True)]
    assert NOUN_FRAME.strip() not in spec_prompt(_spec(plan))


def test_a_noun_review_drill_validates_as_a_short_review_drill():
    spec = _es_0027_spec()
    drill = SubstitutionDrill(
        mode="gender", model="Me gusta el parque.", review_of="es.a1.gender_articles",
        items=[SubstitutionItem(cue=n.noun, answer=f"Me gusta {n.form}.") for n in NOUNS],
    )  # fmt: skip
    script = _fsi_script_for(spec, [drill])
    issues = validate_script(script, spec)
    # (The spoken note's own review is checked elsewhere; this fixture has none.)
    drill_issues = [i for i in issues if i.code != "spoken_note_no_review"]
    assert not [i for i in drill_issues if "gender_articles" in i.message], issues
    codes = {i.code for i in issues}
    assert "too_few_noun_drills" not in codes
    assert not [
        i for i in issues if i.code == "substitution_item_count" and "Me gusta" in i.message
    ]


def _fsi_script_for(spec, drills):
    from corvo.schema import LessonScript
    from tests.conftest import FIXTURE

    base = LessonScript.model_validate_json(FIXTURE.read_text("utf-8"))
    return base.model_copy(update={"id": spec.id, "drills": drills, "noun_items": NOUNS})


def test_a_verb_form_review_with_its_own_note_changes_the_subject_too():
    """ser_identity's hint ("swap names, places of origin and professions") kept "es"
    in every answer, which validate's pattern_drill_one_form sends back."""
    d = recycle_drill(ES.get("es.a1.ser_identity"))
    assert d.type == "substitution" and d.note.startswith("Swap names")
    assert "Each cue changes the subject too" in d.note
    assert recycle_drill(ES.get("es.a1.ser_identity"), [d]).note.count("subject too") == 1


# -- the generator and the reviewer: words actually taught --------------------------------


def test_response_drills_and_the_reviewer_get_the_known_words():
    spec = _es_0027_spec()
    prompt = spec_prompt(spec)
    assert "The learner already knows these words" in prompt and "tarjeta" in prompt
    response = next(line for line in prompt.splitlines() if "Response drills" in line)
    assert "only this lesson's dialog and new words and the known words listed above" in (response)
    no_known = spec_prompt(spec.model_copy(update={"known_words": []}))
    response = next(line for line in no_known.splitlines() if "Response drills" in line)
    assert "known words" not in response
    review = review_system("es", planned=True)
    assert "the learner's known words" in review
    assert "a known word, in any regular form, is never beyond the lesson" in review

    seen: list[str] = []

    class Backend:
        def call(self, **kw):
            seen.append(kw["turns"][0][1])
            return {"issues": []}

    script = _fsi_script_for(spec, [])
    Generator(LLMConfig(), backend=Backend()).review(script, spec)
    assert "Words the learner was taught in earlier lessons" in seen[0]
    assert "tarjeta, llevar, caja, preferir." in seen[0]


def test_the_generator_is_told_to_share_out_drill_material_and_keep_response_facts():
    system = system_prompt("es", planned=True)
    assert "drills on the same point share out the material" in system
    assert "an answer never adds or changes a fact of the scene" in system
    assert "One register (formal or familiar address" in system
    assert "Nor does a group practise the very form a drill already does" in system


def test_stylistic_judgments_are_minor_and_wrong_text_stays_an_error():
    for planned in (False, True):
        review = review_system("es", planned=planned)
        assert STYLE_MINOR in review
        assert 'Use severity "error" for anything wrong or clearly unnatural' in review
    assert "stays an error" in STYLE_MINOR


# -- translation groups that repeat other drills ------------------------------------------


def _group(pattern, pairs, kind="pattern"):
    return TranslationDrill(
        kind=kind, pattern=pattern,
        items=[TranslationItem(prompt_en=p, answers=[a]) for p, a in pairs],
    )  # fmt: skip


def test_translation_prompts_that_repeat_a_drill_are_dropped(fsi):
    spec = _fsi_spec(fsi)  # translation_items_per_pattern (4, 6)
    group = _group(
        "needing things",
        [
            ("I fix the bike.", "Arreglo la bicicleta."),  # a transformation's given
            ("I need a tire.", "Necesito una llanta."),  # likewise
            ("She needs to fix the bicycle.", "Necesita arreglar la bicicleta."),  # p-n answer
            ("We need to sell the car.", "Necesitamos vender el carro."),
            ("They need to pay.", "Necesitan pagar."),
            ("Do you need to go?", "¿Necesitas ir?"),
        ],
    )
    script = fsi.model_copy(update={"drills": [*fsi.drills, group]})
    out, issues = dedupe_translations(script, spec)
    kept = [it.answers[0] for it in out.drills[-1].items]
    # Dropped first to last while the group keeps 4.
    assert kept == [
        "Necesita arreglar la bicicleta.",
        "Necesitamos vender el carro.",
        "Necesitan pagar.",
        "¿Necesitas ir?",
    ]
    dropped = [
        i for i in issues if i.code == "translation_repeat_dropped" and "needing" in i.message
    ]
    assert len(dropped) == 2 and all(i.severity == "warning" for i in dropped)
    # The one left is reported as an error for the generator to replace.
    left = [i for i in issues if i.code == "translation_repeats_drill"]
    assert len(left) == 1 and "Necesita arreglar la bicicleta." in left[0].message
    assert script.drills[-1].items[0].answers[0] == "Arreglo la bicicleta."  # not mutated


def test_near_repeats_are_dropped_and_variation_groups_are_left_alone(fsi):
    spec = _fsi_spec(fsi)
    group = _group(
        "pay + amount",
        [
            ("Do I pay a hundred pesos?", "¿Pago cien pesos?"),  # one word from "Pago cien pesos."
            ("The tire? I need it for tomorrow.", "¿La llanta? La necesita para mañana."),  # inside
            ("We pay two hundred.", "Pagamos doscientos."),
            ("They pay tomorrow.", "Pagan mañana."),
            ("You pay at the register.", "Paga en la caja."),
            ("I don't pay today.", "No pago hoy."),
        ],
    )
    script = fsi.model_copy(update={"drills": [*fsi.drills, group]})
    out, issues = dedupe_translations(script, spec)
    kept = [it.answers[0] for it in out.drills[-1].items]
    assert "¿La llanta? La necesita para mañana." not in kept
    assert len(kept) == 4 and "Pagamos doscientos." in kept
    variation = next(
        d for d in out.drills if isinstance(d, TranslationDrill) and d.kind == "variation"
    )
    assert variation == next(
        d for d in fsi.drills if isinstance(d, TranslationDrill) and d.kind == "variation"
    )


def test_a_second_group_on_the_same_pattern_goes_when_there_are_enough(fsi):
    spec = _fsi_spec(fsi).model_copy(update={"translation_patterns": 1})
    a = _group("it = lo", [(f"p{i}", f"Lo veo {i}.") for i in range(4)])
    b = _group("It = lo", [(f"q{i}", f"Lo tengo {i}.") for i in range(4)])
    script = fsi.model_copy(update={"drills": [*fsi.drills, a, b]})
    out, issues = dedupe_translations(script, spec)
    assert a in out.drills and b not in out.drills
    assert "translation_group_dropped" in {i.code for i in issues}
    keep = _fsi_spec(fsi).model_copy(update={"translation_patterns": 99})
    out, _ = dedupe_translations(script, keep)
    assert b in out.drills


def test_a_clean_lesson_is_returned_as_is(fsi):
    # The fixture's "need to + verb" group has "Necesito arreglar mi bicicleta.", one
    # word from the person-number drill's model.
    out, issues = dedupe_translations(fsi, _fsi_spec(fsi))
    assert [i.code for i in issues] == ["translation_repeat_dropped"]
    clean, issues = dedupe_translations(out, _fsi_spec(fsi))
    assert clean is out and issues == []


class _Backend:
    """Returns the given lesson, then an empty review."""

    def __init__(self, lesson):
        self.lesson = lesson
        self.usage: list = []
        self.reviewed: list[str] = []

    def call(self, *, name, turns: list[Turn], **kw):
        if name == "submit_lesson":
            return self.lesson
        self.reviewed.append(turns[0][1])
        return {"issues": []}


def test_the_generator_dedupes_before_validation_and_review(fsi, tmp_path):
    """A planned lesson whose group repeats a drill sentence is accepted on attempt 1,
    with the repeat gone before the reviewer sees it."""
    spec = _fsi_spec(fsi)
    group = _group(
        "needing things",
        [
            ("I need a tire.", "Necesito una llanta."),
            ("We need to sell the car.", "Necesitamos vender el carro."),
            ("They need to pay.", "Necesitan pagar."),
            ("Do you need to go?", "¿Necesitas ir?"),
            ("She needs to call.", "Necesita llamar."),
        ],
    )
    script = fsi.model_copy(update={"drills": [*fsi.drills, group]})
    raw = script.model_dump(mode="json", exclude={"id", "review", "topic", "noun_items",
                                                    "review_points", "lapsed_points"})  # fmt: skip
    backend = _Backend(raw)
    out, report = Generator(LLMConfig(cache_dir=tmp_path), backend).generate(spec)
    assert report.accepted and report.attempts == 1, report.issues
    answers = [
        it.answers[0] for d in out.drills if isinstance(d, TranslationDrill) for it in d.items
    ]
    assert "Necesito una llanta." not in answers
    assert (
        "Necesito una llanta"
        not in backend.reviewed[0].split("transformation")[-1].split("translation")[-1]
    )
    assert any("translation_repeat_dropped" in i for i in report.issues)


# -- second measurement (rebased on the spoken grammar note) ------------------------------


def test_a_lesson_word_in_english_text_is_voiced_natively_not_an_error(fsi):
    """es-0028, both chains, attempt 1: "piñata" (a new word) in its gloss and the
    translations failed non_english_text because foreign_terms didn't list it."""
    from corvo.schema import NewWord
    from corvo.validate import adopt_foreign_terms

    word = NewWord(lemma="piñata", pos="NOUN", gloss="piñata")
    group = _group(
        "piñatas",
        [("That piñata is big.", "Esa piñata es grande."), ("I buy it.", "La compro.")],
    )
    script = fsi.model_copy(
        update={"new_words": [*fsi.new_words, word], "drills": [*fsi.drills, group]}
    )
    assert "non_english_text" in {i.code for i in validate_script(script)}
    out, issues = adopt_foreign_terms(script)
    assert out.foreign_terms == [*fsi.foreign_terms, "piñata"]
    assert [i.code for i in issues] == ["foreign_term_added"]
    assert "non_english_text" not in {i.code for i in validate_script(out)}
    again, issues = adopt_foreign_terms(out)
    assert again is out and issues == []
    # A non-English word the lesson doesn't teach is still an error.
    stray = fsi.model_copy(update={"title": "A jalapeño at the shop"})
    out, _ = adopt_foreign_terms(stray)
    assert "jalapeño" not in out.foreign_terms
    assert "non_english_text" in {i.code for i in validate_script(out)}


def test_translation_answers_keep_to_the_known_words_too():
    """es-0029: "¿Tienes que trabajar mañana?" sent back, trabajar never taught."""
    spec = _es_0027_spec()
    prompt = spec_prompt(spec)
    groups = next(line for line in prompt.splitlines() if "translation groups of" in line)
    assert "Their answers, like the response drills', use only this lesson's dialog" in groups
    no_known = spec_prompt(spec.model_copy(update={"known_words": []}))
    groups = next(line for line in no_known.splitlines() if "translation groups of" in line)
    assert "known words" not in groups


def test_irregular_yo_drills_split_the_verbs_and_the_note_is_right():
    """es-0030, both chains: the response, transformation and translation drills all drilled
    hago/pongo/traigo/vengo in yo, and the note called decir and venir regular outside
    yo. The syllabus now lists the verbs as the point's forms, which the planner deals
    out to the drills (forms.py, replacing a fixed split in the hints that still left a
    response drill of five items on four verbs), and says which stem-change."""
    point = ES.get("es.a1.irregular_yo")
    assert "dices, dice; vienes, viene" in point.description
    assert [f.name for f in point.forms] == [
        "hago", "pongo", "salgo", "traigo", "conozco", "sé", "digo", "vengo"
    ]  # fmt: skip
    text = str(point.drills)
    assert "only" not in text  # no fixed split left to contradict the form plan
    assert "dice -> digo" in text
