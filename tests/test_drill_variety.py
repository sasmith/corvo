"""Drill variety (feedback 20261109-182656-78f87d, es-0022): the published lesson's
pattern drill said "Yo siempre pido ..." eight times and its person-number drill
conjugated "Pido un mes de depósito." through nine subjects with four distinct answers.
The generator is told to vary what the drills practise and keep one cue per distinct
answer; validate rejects repeated answers and a one-form pattern drill on a verb-form
point; the reviewer flags drills that practise the same thing."""

from __future__ import annotations

from corvo.generate import _plan_prompt, review_system, system_prompt
from corvo.review_cases import load_cases
from corvo.schema import LessonScript, LessonSpec, SubstitutionDrill
from corvo.validate import validate_script


def _es0022() -> tuple[LessonSpec, LessonScript]:
    case = next(c for c in load_cases() if c.spec.id == "es-0022")
    return case.spec, case.script


def _codes(script: LessonScript, spec: LessonSpec) -> list[str]:
    return [i.code for i in validate_script(script, spec) if i.severity == "error"]


def _drill(script: LessonScript, mode: str) -> SubstitutionDrill:
    return next(d for d in script.drills if isinstance(d, SubstitutionDrill) and d.mode == mode)


# -- the published es-0022 is rejected -----------------------------------------


def test_published_es0022_drills_are_errors():
    spec, script = _es0022()
    issues = [i for i in validate_script(script, spec) if i.severity == "error"]
    repeated = [i for i in issues if i.code == "substitution_repeated_answer"]
    # nosotras = nosotros; él, ella = usted; ellos, ellas = ustedes
    assert len(repeated) == 5
    assert all("person_number" in i.message for i in repeated)
    one_form = [i for i in issues if i.code == "pattern_drill_one_form"]
    assert len(one_form) == 1 and "Yo siempre pido pollo." in one_form[0].message
    # the gender drill (each noun changes the article) is fine
    assert not any("no me sirve" in i.message for i in issues)


def test_fixed_es0022_drills_pass():
    spec, script = _es0022()
    data = script.model_dump()
    for d in data["drills"]:
        if d.get("type") != "substitution":
            continue
        if d["mode"] == "person_number":
            keep = {"nosotros", "tú", "usted", "ustedes"}
            d["items"] = [it for it in d["items"] if it["cue"] in keep]
        elif d["mode"] == "simple":
            d["model"] = "Yo pido pollo."
            d["items"] = [
                {"cue": "servir", "answer": "Yo sirvo pollo."},
                {"cue": "ellos / sopa", "answer": "Ellos piden sopa."},
                {"cue": "repetir", "answer": "Yo repito la pregunta."},
                {"cue": "nosotros / café", "answer": "Nosotros pedimos café."},
                {"cue": "ella / té", "answer": "Ella pide té."},
                {"cue": "tú / agua", "answer": "Tú pides agua."},
                {"cue": "usted / pan dulce", "answer": "Usted sirve pan dulce."},
                {"cue": "ustedes / bolillos", "answer": "Ustedes piden bolillos."},
            ]
    fixed = LessonScript.model_validate(data)
    codes = _codes(fixed, spec)
    assert "substitution_repeated_answer" not in codes
    assert "pattern_drill_one_form" not in codes
    # four person-number cues are enough (the others need 8-12)
    assert "substitution_item_count" not in codes


def test_one_form_check_only_on_verb_form_points():
    spec, script = _es0022()
    # es.a1.gender_articles is a noun point: swapping only the noun is the drill
    other = spec.model_copy(
        update={
            "drill_plan": [
                d.model_copy(update={"point": "es.a1.gender_articles"}) for d in spec.drill_plan
            ]
        }
    )
    assert "pattern_drill_one_form" not in _codes(script, other)


def test_repeated_answers_are_errors_in_any_mode():
    spec, script = _es0022()
    data = script.model_dump()
    g = next(d for d in data["drills"] if d.get("mode") == "gender")
    g["items"].append(dict(g["items"][0]))
    codes = _codes(LessonScript.model_validate(data), spec)
    assert "substitution_repeated_answer" in codes


def test_short_drills_only_for_person_number():
    spec, script = _es0022()
    data = script.model_dump()
    s = next(d for d in data["drills"] if d.get("mode") == "simple")
    s["items"] = s["items"][:4]
    issues = validate_script(LessonScript.model_validate(data), spec)
    assert any(i.code == "substitution_item_count" and "simple" in i.message for i in issues)
    p = _drill(script, "person_number")
    assert len(p.items) == 9  # 9 <= 12: the count check doesn't flag it, repeats do


# -- prompts ---------------------------------------------------------------------


def test_generator_is_told_to_vary_drills():
    prompt = system_prompt("es", planned=True)
    assert "no two drills in the lesson practise the same thing" in prompt
    assert "At most one drill only changes the person or ending of a single verb" in prompt
    assert "no two cues give the same answer" in prompt
    assert "never one unchanging verb form with only the object swapped" in prompt
    # Spanish: one subject from each group that shares a form
    assert "usted, él and ella share a verb form" in prompt
    assert "Person-number drills use yo, tú, usted, él, ella" not in prompt


def test_plan_asks_for_one_person_number_cue_per_form():
    spec, _ = _es0022()
    text = _plan_prompt(spec)
    assert "one cue per distinct answer, at most 12 cues" in text
    pattern = 'A pattern (substitution) drill (substitution mode "simple") on es.a1.stem_e_i'
    assert f"{pattern}, 8-12 cues." in text


def test_reviewer_flags_drills_that_practise_the_same_thing():
    for lang in ("es", "zh", "ja"):
        text = review_system(lang, planned=True)
        assert "two drills that practise the same thing" in text
        assert "two cues in one drill with the same answer" in text
