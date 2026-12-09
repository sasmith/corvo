"""Form coverage (forms.py, t_64135104): alex-es es-0030 (irregular yo forms) was held twice.
Its response drill practised traigo twice in both attempts, one translation group listed
salgo with no salgo prompt (the dedupe had dropped the only one), and sé / conozco /
digo / vengo were never practised. The planner now deals the point's forms out to the
items, a local check catches what's left before review, the dedupe keeps a form's only
item, and the known-words warning lemmatizes."""

from __future__ import annotations

import pytest

from corvo.config import LLMConfig
from corvo.drills import plan_drills
from corvo.forms import assign, check_forms, item_forms, plan_forms
from corvo.generate import LOCAL_FIXES, Generator, spec_prompt
from corvo.langs import get_language
from corvo.schema import (
    LessonSpec,
    PlannedDrill,
    ResponseDrill,
    ResponseItem,
    TranslationDrill,
    TranslationItem,
)
from corvo.syllabus import load_syllabus
from corvo.validate import dedupe_translations, validate_script

ES = load_syllabus("es")
YO = "es.a1.irregular_yo"
FORMS = ["hago", "pongo", "salgo", "traigo", "conozco", "sé", "digo", "vengo"]


def _es0030_spec(**update) -> LessonSpec:
    """es-0030's plan: a plurals and a gustar review drill, an information response
    drill and an él -> yo transformation on irregular_yo, the noun drill, and two pattern
    groups plus one review group."""
    plan = plan_drills(
        [ES.get(YO)],
        advanced=False,
        noun_items=4,
        recycle=[ES.get("es.a1.plurals"), ES.get("es.a1.gustar")],
        noun_point="es.a1.gender_articles",
    )
    spec = LessonSpec(
        id="es-0030", lang="es", topic="Shopping for ingredients", grammar_points=[YO],
        gender_drills=0, progressive_drills=0, drill_plan=plan, translation_patterns=3,
        review_groups=1, review_points=["es.a1.plurals", "es.a1.gustar", "es.a1.ir_a_inf"],
    )  # fmt: skip
    return spec.model_copy(update=update)


# -- the plan --------------------------------------------------------------------------------


def test_assign_deals_distinct_forms_round_robin_and_covers_the_list():
    groups = [(4, 6), (6, 10), (4, 6), (4, 6)]  # response, transformation, 2 groups
    dealt = assign(FORMS, groups)
    for (lo, _), names in zip(groups, dealt, strict=True):
        assert len(set(names[:lo])) == lo  # no repeat within a drill's sure items
    sure = [n for (lo, _), names in zip(groups, dealt, strict=True) for n in names[:lo]]
    assert set(sure) == set(FORMS)  # every form in the items each drill is sure to have
    # Round-robin: the first item of each drill takes the first forms, in turn.
    assert [names[0] for names in dealt] == FORMS[:4]
    # A drill with more items than forms repeats only once it has them all.
    (big,) = assign(FORMS[:3], [(5, 5)])
    assert big[:3] == FORMS[:3] and big[3:] == FORMS[:2]


def test_assign_puts_the_least_practised_forms_first():
    earlier = {"hago": 5, "pongo": 3, "traigo": 2}
    (first,) = assign(FORMS, [(4, 4)], earlier)
    assert first == ["salgo", "conozco", "sé", "digo"]


def test_plan_forms_spreads_es0030s_list_over_its_drills_and_groups():
    spec = plan_forms(_es0030_spec())
    on_point = [d for d in spec.drill_plan if d.forms]
    assert [(d.type, d.point) for d in on_point] == [("response", YO), ("transformation", YO)]
    response, transformation = on_point
    assert len(response.forms) == len(response.kinds) == 1  # information only
    r_lo, x_lo = spec.response_items[0], spec.transformation_items[0]
    assert len(set(response.forms[0][:r_lo])) == r_lo  # no traigo twice
    assert len(set(transformation.forms[0][:x_lo])) == x_lo
    # The drills' sure items cover the list, so the pattern groups get no forms (dealt
    # the same forms again, the reviewer held them as practising the same thing).
    assert spec.translation_forms == []
    # Every form is in the items the lesson is sure to have, sé, conozco, digo and vengo
    # too, and none comes a third time before each has come twice.
    sure = response.forms[0][:r_lo] + transformation.forms[0][:x_lo]
    assert set(sure) == set(FORMS)
    counts = sorted(sure.count(f) for f in FORMS)
    assert counts[-1] - counts[0] <= 1
    # The review drills and the noun drill get none.
    assert not any(d.forms for d in spec.drill_plan if d.point != YO)


def test_plan_forms_deals_to_the_groups_when_the_drills_cannot_cover_the_list():
    t_lo = 4
    spec = _es0030_spec()
    only_response = [
        d for d in spec.drill_plan if not (d.type == "transformation" and d.point == YO)
    ]
    spec = plan_forms(spec.model_copy(update={"drill_plan": only_response}))
    response = next(d for d in spec.drill_plan if d.forms)
    assert len(spec.translation_forms) == 2
    assert all(len(set(g[:t_lo])) == t_lo for g in spec.translation_forms)
    sure = response.forms[0][: spec.response_items[0]]
    sure += [n for g in spec.translation_forms for n in g[:t_lo]]
    assert set(sure) == set(FORMS)


def test_plan_forms_prefers_what_earlier_lessons_did_not_practise():
    earlier = ["Hago la tarea.", "Hago pan.", "Traigo el pan.", "Pongo la mesa."]
    spec = plan_forms(_es0030_spec(), earlier)
    response = next(d for d in spec.drill_plan if d.type == "response")
    assert response.forms[0][0] == "salgo"
    assert "hago" not in response.forms[0][:4]


def test_a_point_without_forms_and_an_unplanned_spec_are_left_alone():
    plain = LessonSpec(id="es-0001", topic="t")
    assert plan_forms(plain) is plain
    gustar = _es0030_spec(grammar_points=["es.a1.gustar"])
    gustar = gustar.model_copy(
        update={"drill_plan": [PlannedDrill(type="response", point="es.a1.gustar")]}
    )
    out = plan_forms(gustar)
    assert out.translation_forms == [] and not out.drill_plan[0].forms


def test_the_generator_is_told_each_items_form(monkeypatch):
    spec = plan_forms(_es0030_spec())
    text = spec_prompt(spec)
    response = next(d for d in spec.drill_plan if d.type == "response")
    assert f"Forms of {YO}, one per item in this order" in text
    assert "1. " + response.forms[0][0] in text
    # The groups take another angle, rather than the drilled forms a third time.
    assert "pattern groups take a different angle" in text
    assert "The pattern groups on today's point use these forms" not in text
    drills = [d for d in spec.drill_plan if not (d.type == "transformation" and d.point == YO)]
    few = plan_forms(_es0030_spec().model_copy(update={"drill_plan": drills}))
    assert "group 2: " + ", ".join(few.translation_forms[1]) in spec_prompt(few)
    # The dialog isn't asked to carry the list (es-0030's "Pongo solo un chile").
    assert "never build a line to show one" in text
    # A spec without forms gets none of it.
    assert "Form plan" not in spec_prompt(_es0030_spec(grammar_points=["es.a1.gustar"]))


def test_the_spanish_points_with_lists_parse():
    for pid, n in ((YO, 8), ("es.a1.stem_e_ie", 4), ("es.a1.demonstratives", 4)):
        assert len(ES.get(pid).forms) == n
    demo = ES.get("es.a1.demonstratives").forms[0]
    assert demo.name == "este / ese" and demo.matches == ["este", "ese"]
    lng = get_language("es")
    assert item_forms(lng, ES.get(YO).forms, "No sé si conozco a tu hermano.") == ["sé", "conozco"]
    assert item_forms(lng, ES.get(YO).forms, "Se llama Ana.") == []  # se is not sé
    assert item_forms(lng, ES.get("es.a1.stem_e_ie").forms, "¿Quieres café?") == ["querer"]


# -- the local check -------------------------------------------------------------------------


def _response(pairs) -> ResponseDrill:
    return ResponseDrill(
        kind="information", items=[ResponseItem(question=q, answer=a) for q, a in pairs]
    )


def _group(pattern: str, pairs) -> TranslationDrill:
    return TranslationDrill(
        pattern=pattern, items=[TranslationItem(prompt_en=p, answers=[a]) for p, a in pairs]
    )


TRAIGO_TWICE = [
    ("¿Qué haces hoy?", "Hago una salsa."),
    ("¿Qué traes para la salsa?", "Traigo la receta de mi amiga."),
    ("¿A qué hora sales?", "Salgo a las nueve."),
    ("¿Dónde pones los chiles?", "Pongo los chiles en la bolsa."),
    ("¿Qué traes del mercado?", "Traigo tomates del mercado."),
]


@pytest.fixture
def spec():
    return plan_forms(_es0030_spec())


def _with(script, *drills):
    return script.model_copy(update={"grammar_points": [YO], "drills": list(drills), "lang": "es"})


def test_a_repeated_form_is_dropped_locally_while_the_drill_keeps_its_minimum(script, spec):
    out, issues = check_forms(_with(script, _response(TRAIGO_TWICE)), spec)
    answers = [it.answer for it in out.drills[0].items]
    assert answers == [a for _, a in TRAIGO_TWICE[:4]]  # item 5, traigo again, dropped
    assert [i.code for i in issues if i.severity == "error"] == []
    assert "form_repeat_dropped" in {i.code for i in issues}


def test_a_repeat_the_drill_cant_lose_is_a_targeted_error(script, spec):
    four = TRAIGO_TWICE[:2] + TRAIGO_TWICE[4:] + TRAIGO_TWICE[2:3]  # 4 items, traigo twice
    out, issues = check_forms(_with(script, _response(four)), spec)
    assert len(out.drills[0].items) == 4
    (err,) = [i for i in issues if i.severity == "error"]
    assert err.code == "form_repeated"
    assert "items 2, 3 all practise traigo" in err.message
    for unused in ("pongo", "conozco", "sé", "digo", "vengo"):
        assert unused in err.message.split("uses:")[1]


def test_a_form_the_pattern_lists_but_no_prompt_uses_is_an_error(script, spec):
    """es-0030 attempt 2: the group listed salgo and had pongo twice."""
    group = _group(
        "I + make, put, leave, bring (hago, pongo, salgo, traigo)",
        [
            ("I make the salsa.", "Hago la salsa."),
            ("I put the chiles in the bag.", "Pongo los chiles en la bolsa."),
            ("I bring the recipe.", "Traigo la receta."),
            ("I put a little salt.", "Pongo un poco de sal."),
        ],
    )
    _, issues = check_forms(_with(script, group), spec)
    missing = [i for i in issues if i.code == "form_missing"]
    assert len(missing) == 1 and "lists salgo" in missing[0].message
    assert "change item 4 (pongo, which another item has) to a salgo sentence" in (
        missing[0].message
    )
    # A drill with more items than forms may repeat: nothing to report.
    few = _with(script, _response(TRAIGO_TWICE[:4]))
    assert check_forms(few, spec)[1] == []


def test_the_local_check_runs_only_on_planned_specs_with_forms(script):
    s = _with(script, _response(TRAIGO_TWICE))
    assert check_forms(s, None) == (s, [])
    assert check_forms(s, LessonSpec(id="es-0030", topic="t")) == (s, [])


# -- the dedupe keeps a form's only item ------------------------------------------------------


def test_the_dedupe_keeps_the_only_item_practising_a_form(script, spec):
    """es-0030 attempt 2: "Salgo para el mercado a las nueve." was dropped as a one-word
    repeat of a response answer, and with it the group's only salgo."""
    response = _response(
        [
            ("¿A qué hora sales?", "Salgo para el mercado a las diez."),
            ("¿Qué haces?", "Hago una salsa."),
            ("¿Qué traes?", "Traigo la receta."),
            ("¿Dónde pones los chiles?", "Pongo los chiles en la bolsa."),
        ]
    )
    group = _group(
        "I + make, put, leave, bring (hago, pongo, salgo, traigo)",
        [
            ("I make a cake.", "Hago un pastel."),
            ("I'm leaving for the market at nine.", "Salgo para el mercado a las nueve."),
            ("I put the salsa on the table.", "Pongo la salsa en la mesa."),
            ("I bring two kilos.", "Traigo dos kilos."),
            ("I put the tomatoes in the bag.", "Pongo los tomates en la bolsa."),
        ],
    )
    out, issues = dedupe_translations(_with(script, response, group), spec)
    kept = [it.answers[0] for it in out.drills[1].items]
    assert "Salgo para el mercado a las nueve." in kept
    (err,) = [i for i in issues if i.severity == "error"]
    assert err.code == "translation_repeat_sole_form"
    assert "only prompt on salgo" in err.message
    # With a second salgo prompt in the group, the repeat goes as before.
    second = group.model_copy(
        update={
            "items": [
                *group.items,
                TranslationItem(prompt_en="I leave early.", answers=["Salgo temprano."]),
            ]
        }
    )
    out, issues = dedupe_translations(_with(script, response, second), spec)
    kept = [it.answers[0] for it in out.drills[1].items]
    assert "Salgo para el mercado a las nueve." not in kept and "Salgo temprano." in kept
    assert "translation_repeat_dropped" in {i.code for i in issues}
    assert not [i for i in issues if i.severity == "error"]


# -- the generator: local fixes don't use up review rounds ------------------------------------


class _Backend:
    """Lessons in turn (the last one repeats), and an empty review."""

    def __init__(self, lessons):
        self.lessons = list(lessons)
        self.usage: list = []
        self.asked: list[str] = []
        self.reviews = 0

    def call(self, *, name, turns, **kw):
        if name == "submit_lesson":
            self.asked.append(turns[-1][1] if isinstance(turns[-1][1], str) else "")
            return self.lessons.pop(0) if len(self.lessons) > 1 else self.lessons[0]
        self.reviews += 1
        return {"issues": []}


def _raw(script):
    return script.model_dump(
        mode="json",
        exclude={"id", "review", "topic", "noun_items", "review_points", "lapsed_points"},
    )


def test_a_local_fix_attempt_does_not_use_up_a_review_round(script, monkeypatch, tmp_path):
    import corvo.generate as generate

    spec = _es0030_spec()
    good = _with(script, _response(TRAIGO_TWICE[:4]))
    bad = _with(script, _response(TRAIGO_TWICE[:2] + TRAIGO_TWICE[4:] + TRAIGO_TWICE[2:3]))
    # Only the form check decides here: other validation passes.
    monkeypatch.setattr(generate, "validate_script", lambda s, sp: [])
    backend = _Backend([_raw(bad), _raw(good)])
    gen = Generator(LLMConfig(cache_dir=tmp_path, max_attempts=1), backend)
    out, report = gen.generate(spec)
    assert report.accepted and report.attempts == 2, report.history
    assert backend.reviews == 1
    assert "form_repeated" in report.history[0][0]
    assert backend.asked[1].startswith("Please fix these items, keeping the rest")
    # Once the local fixes are spent, a form error uses up rounds like any other.
    backend = _Backend([_raw(bad)])
    gen = Generator(LLMConfig(cache_dir=tmp_path / "b", max_attempts=1), backend)
    _, report = gen.generate(spec)
    assert not report.accepted and report.attempts == 1 + LOCAL_FIXES


# -- the known-words warning lemmatizes ---------------------------------------------------------


def test_known_word_warning_counts_inflected_and_accented_forms(script):
    lines = ["Buenos días, ¿tiene tomates?", "Voy al mercado y traigo dos aguacates.",
             "Las cebollas están en esta bolsa."]  # fmt: skip
    dialog = [d.model_copy(update={"text": t}) for d, t in zip(script.dialog, lines, strict=False)]
    s = script.model_copy(update={"dialog": dialog, "new_words": []})
    known = ["buenos días", "tener", "tomate", "ir", "traer", "aguacate", "dos", "mercado",
             "este", "bolsa", "estar"]  # fmt: skip
    spec = LessonSpec(id="es-0030", topic="t", known_words=known, new_word_budget=(0, 10))
    warned = [i for i in validate_script(s, spec) if i.code == "possibly_unknown_tokens"]
    assert warned, "cebollas is new"
    flagged = warned[0].message.split(": ", 1)[1]
    for w in ("buenos", "dias", "tiene", "tomates", "voy", "traigo", "aguacates", "esta"):
        assert f"'{w}'" not in flagged, (w, flagged)
    assert "'cebollas'" in flagged


# -- a held spec from before form plans ---------------------------------------------------------


def test_a_held_spec_without_forms_gets_them_on_retry(tmp_path):
    """es-0030's held spec was written before form plans: the retry deals them."""
    import yaml

    from corvo import cloud
    from corvo.config import Config, StateConfig
    from corvo.state import LearnerState
    from corvo.storage import LocalStorage

    cfg = Config(course="alex-es", state=StateConfig(path=tmp_path / "state.db"))
    store = LocalStorage(tmp_path / "store")
    old = _es0030_spec(id="es-0001")
    assert not any(d.forms for d in old.drill_plan) and not old.translation_forms
    key = "courses/alex-es/review/es-0001/attempt-1/es-0001.yaml"
    store.put(key, yaml.safe_dump(old.model_dump(mode="json"), allow_unicode=True).encode())
    prior = {"status": cloud.HELD, "lesson": "es-0001", "spec_key": key}
    spec = cloud._held_spec(cfg, store, LearnerState(cfg.state.path), prior)
    assert spec.topic == old.topic  # the same plan
    response = next(d for d in spec.drill_plan if d.type == "response" and d.point == YO)
    assert response.forms and len(set(response.forms[0])) == len(response.forms[0])
