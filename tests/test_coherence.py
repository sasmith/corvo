"""Dialog coherence and realism (feedback 20261109-165216-c05b6b, 20261109-184529-210bd1):
the hidden scene plan written before the dialog, the rubric reaching the reviewer, and
the stored es-0022 and es-0023 cases the reviewer must flag (the live check is
`python -m corvo.review_cases`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from corvo.config import LLMConfig
from corvo.generate import COHERENCE_REVIEW, Generator, lesson_tool_schema
from corvo.review_cases import flagged, load_cases
from corvo.schema import LessonScript, LessonSpec, ScenePlan
from corvo.validate import validate_script

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "lessons"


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


# -- the prompts -----------------------------------------------------------------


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
