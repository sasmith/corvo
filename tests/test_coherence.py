"""Dialog coherence and realism (feedback 20261109-165216-c05b6b, 20261109-184529-210bd1):
the hidden scene plan written before the dialog, the rubric in every language's
reviewer, and the stored es-0022 and es-0023 cases the reviewer must flag."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from corvo import generate
from corvo.config import LLMConfig
from corvo.generate import COHERENCE_REVIEW, COHERENCE_RULE, Generator, lesson_tool_schema
from corvo.review_cases import flagged, load_cases
from corvo.schema import LessonScript, LessonSpec, ScenePlan
from corvo.validate import validate_script

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "lessons"
LANGS = ["es", "zh", "ja", "fr"]  # fr: the fallback pack


def fixture(name: str = "es-0001") -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


# -- the scene plan's schema ---------------------------------------------------


@pytest.mark.parametrize("planned", [False, True])
@pytest.mark.parametrize("lang", ["es", "zh", "ja"])
def test_tool_schema_requires_the_plan_before_the_dialog(lang, planned):
    schema = lesson_tool_schema(lang, planned)
    props = list(schema["properties"])
    assert "scene_plan" in schema["required"]
    assert props.index("scene_plan") < props.index("dialog")
    assert schema["properties"]["scene_plan"]["$ref"] == "#/$defs/ScenePlan"  # not nullable
    plan = schema["$defs"]["ScenePlan"]
    assert set(plan["properties"]) == {"speakers", "flow", "facts"}
    assert list(plan["properties"]).index("flow") < list(plan["properties"]).index("facts")
    assert set(plan["required"]) >= {"speakers", "flow"}
    speaker = schema["$defs"]["SpeakerPlan"]
    assert set(speaker["properties"]) == {"speaker", "reason", "goal", "knows"}
    assert set(speaker["required"]) >= {"speaker", "reason", "goal"}
    assert set(schema["$defs"]["PlanFact"]["properties"]) == {"line", "fact"}


def test_plan_round_trips_and_older_lessons_have_none():
    data = fixture()
    script = LessonScript.model_validate(data)
    assert isinstance(script.scene_plan, ScenePlan)
    assert script.scene_plan.speakers[1].goal == "get her bike fixed by tomorrow"
    assert script.scene_plan.speakers[1].reason == "her bike has a flat tire"
    assert script.scene_plan.flow[0] == "greeting"
    assert script.model_dump(mode="json")["scene_plan"] == data["scene_plan"]
    data.pop("scene_plan")
    old = LessonScript.model_validate(data)
    assert old.scene_plan is None
    assert "scene_plan" not in old.model_dump(mode="json")  # old JSON stays byte-identical


def test_validate_checks_the_plan_names_real_speakers_and_lines():
    data = fixture()
    issues = validate_script(LessonScript.model_validate(data))
    assert not [i for i in issues if "scene_plan" in i.code]
    data["scene_plan"]["speakers"][0]["speaker"] = "X"
    data["scene_plan"]["facts"].append({"line": 42, "fact": "nothing"})
    codes = [
        (i.severity, i.code) for i in validate_script(LessonScript.model_validate(data))
        if i.code.startswith("scene_plan")
    ]  # fmt: skip
    # X is unknown, L has no goal, line 42 isn't there
    assert codes == [("error", "scene_plan_speaker")] * 2 + [("error", "scene_plan_line")]


def test_plan_is_not_rendered():
    """The plan is notes for the reviewer: no renderer (audio, PDF, cards, page) reads it."""
    import corvo

    src = Path(corvo.__file__).parent
    for name in ("pdf.py", "render.py", "sequence.py", "cards.py", "anki.py", "manifest.py"):
        assert "scene_plan" not in (src / name).read_text(encoding="utf-8"), name


# -- the prompts -----------------------------------------------------------------


@pytest.mark.parametrize("planned", [False, True])
@pytest.mark.parametrize("lang", LANGS)
def test_every_language_plans_and_reviews_the_scene(lang, planned):
    system = generate.system_prompt(lang, planned)
    review = generate.review_system(lang, planned)
    assert "`scene_plan`" in system and system.index("`scene_plan`") < system.index("dialog")
    assert COHERENCE_RULE in system
    assert COHERENCE_REVIEW in review
    for check in (
        "consistency",
        "responsiveness",
        "believable order",
        "plausible motives",
        "sensible advice and instructions",
        "objections handled",
        "realism",
    ):
        assert check in review
    for rule in ("real order", "believable scope and duration", "an alternative, an explanation"):
        assert rule in COHERENCE_RULE
    assert "only to use a" in COHERENCE_RULE and "only to use a lesson word" in COHERENCE_REVIEW
    assert "reason for being there" in system and "`flow`" in system
    assert "surprise an English-speaking learner" in system  # the culture line in the note


def test_a_plan_needs_a_flow_and_reasons():
    from pydantic import ValidationError

    data = fixture()
    data["scene_plan"]["flow"] = []
    with pytest.raises(ValidationError):
        LessonScript.model_validate(data)
    data = fixture()
    del data["scene_plan"]["speakers"][0]["reason"]
    with pytest.raises(ValidationError):
        LessonScript.model_validate(data)


def _generator(client, tmp_path):
    from corvo.llm import APIBackend

    return Generator(LLMConfig(cache_dir=tmp_path), backend=APIBackend(client))


def _spec():
    return LessonSpec(id="es-0009", topic="bike shop", new_word_budget=(6, 10))


def test_generation_sends_a_lesson_without_a_plan_back(script, tmp_path):
    """A lesson with no plan is fixed and retried, like any other error."""
    from tests.test_generate import FakeClient, lesson_data

    with_plan = lesson_data(script)
    without = {k: v for k, v in with_plan.items() if k != "scene_plan"}
    client = FakeClient([without, with_plan], [[]])
    out, report = _generator(client, tmp_path).generate(_spec())
    assert report.accepted and report.attempts == 2
    assert any("scene_plan" in p for p in report.history[0])
    assert out.scene_plan is not None


def test_coherence_errors_are_retried_like_naturalness(script, tmp_path):
    from tests.test_generate import FakeClient, lesson_data

    issue = {
        "location": "dialog[6]",
        "problem": "presents as news something the listener already said",
        "severity": "error",
    }
    client = FakeClient([lesson_data(script)] * 2, [[issue], []])
    _, report = _generator(client, tmp_path).generate(_spec())
    assert report.attempts == 2 and report.accepted
    assert report.history[0] == [f"[review] dialog[6]: {issue['problem']}"]


# -- the stored es-0022 case -----------------------------------------------------------


def test_the_es_0022_case_is_stored():
    cases = {c.id: c for c in load_cases()}
    case = cases["es-0022-second-floor"]
    lines = case.script.dialog
    assert "segundo piso" in lines[1].text  # he came for the second-floor flat
    assert "segundo piso" in lines[case.must_flag[0]].text  # ... and is told it as news
    assert case.spec.id == "es-0022" and case.script.scene_plan is None  # as published


def test_the_es_0023_case_is_stored():
    case = {c.id: c for c in load_cases()}["es-0023-doctor"]
    lines = case.script.dialog
    assert case.must_flag == [4, 6, 8]
    assert "estómago" in lines[1].text  # he came about his stomach
    assert "picante" in lines[4].text  # ... and is asked out of nowhere about spicy food
    assert lines[6].text.startswith("Hoy no debe")  # "not today": no believable scope
    assert "no me gusta la sopa" in lines[7].text and "sopa" in lines[8].text  # ignored
    assert case.spec.id == "es-0023" and case.script.scene_plan is None


def test_flagged_needs_every_line_of_a_multi_line_case():
    case = {c.id: c for c in load_cases()}["es-0023-doctor"]
    err = lambda where: {"location": where, "problem": "x", "severity": "error"}  # noqa: E731
    assert flagged(case, [err("dialog[4]"), err("dialog[6]")]) == [8]
    assert flagged(case, [err("dialog[4]"), err("dialog[6]"), err("dialog line 8")]) == []


def test_flagged_reads_review_issues():
    case = next(c for c in load_cases() if c.id == "es-0022-second-floor")
    line = case.script.dialog[8].text
    assert flagged(case, []) == [8]
    assert flagged(case, [{"location": "dialog[8]", "problem": "x", "severity": "minor"}]) == [8]
    for where in ("dialog[8]", "dialog line 8", f"dialog[8] '{line}'", f"'{line}'"):
        assert flagged(case, [{"location": where, "problem": "x", "severity": "error"}]) == []
    assert flagged(case, [{"location": "dialog[2]", "problem": "x", "severity": "error"}]) == [8]


def test_the_case_reaches_the_reviewer_with_the_rubric(tmp_path):
    """Offline: what the reviewer is sent for the case (the live run is
    `python -m corvo.review_cases`)."""
    case = next(c for c in load_cases() if c.id == "es-0022-second-floor")
    sent = {}

    class Backend:
        def call(self, *, model, system, name, schema, turns, max_tokens):
            sent.update(system=system, prompt=turns[0][1])
            return {"issues": [{"location": "dialog[8]", "problem": "news", "severity": "error"}]}

    gen = Generator(LLMConfig(cache_dir=tmp_path), backend=Backend())
    assert flagged(case, gen.review(case.script, case.spec)) == []
    assert COHERENCE_REVIEW in sent["system"]
    assert "Pero el departamento est\u00e1 en el segundo piso." in sent["prompt"]
