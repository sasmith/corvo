# ruff: noqa: F811 (pytest fixtures imported from other test modules)
"""Extra listening (extras.py): drill-free stories and dialogs on the side of the lessons.

Generation and checks of both formats, planning (formats alternate, numbering, what's
brought back), the timeline, a run end to end against moto (feed, GUID, page, cost,
exposures, a failure that touches nothing), pacing independence, the spending cap, the
"Make an extra" API and its daily limit, the worker (per-lesson extras), the settings
round-trip, and the page's button (node).
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime

import pytest

from corvo import cloud, extras, generate, manifest
from corvo.config import ExtrasConfig, LLMConfig
from corvo.generate import REVIEW_TOOL
from corvo.listened import published_ids, read_index, set_heard
from corvo.schema import LessonScript
from corvo.sequence import build_timeline
from corvo.spend import course_spend, entry_usd
from corvo.state import LearnerState
from tests.test_accounts import KEY, site, table  # noqa: F401 (fixtures)
from tests.test_cloud import _cfg, _store, aws, fake_generate, lambda_env  # noqa: F401
from tests.test_course_settings import _body, _course
from tests.test_intake_web import PAT, _listen_twice, app  # noqa: F401 (fixtures)
from tests.test_listened import _publish, web  # noqa: F401 (fixtures)
from tests.test_signin_page import HARNESS, WEB, needs_node

NOW = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)


# -- a fake model ---------------------------------------------------------------------


def _story(script: LessonScript, n: int = 30, new=("rueda",)) -> dict:
    """A story built from the fixture lesson's own lines (all known words), told by the
    narrator "N" and Ana in turn."""
    texts = [d.text for d in script.dialog]
    lines = [
        {
            "speaker": "N" if i % 2 == 0 else "A",
            "text": texts[i % len(texts)],
            "translation": "A line of the story.",
            "grammar_tags": ["es.a1.usted"] if i % 5 == 0 else [],
        }
        for i in range(n)
    ]
    if new:
        lines[3]["text"] = "La rueda está bien."
    return {
        "title": "Ana and her bike again",
        "setting": "A week later, Ana takes her bike back to the shop.",
        "speakers": [
            {"id": "N", "name": "Narradora", "voice_role": "female_2"},
            {"id": "A", "name": "Ana", "voice_role": "female_1"},
        ],
        "scene_plan": {
            "speakers": [
                {"speaker": "N", "reason": "tells the story", "goal": "tell it"},
                {"speaker": "A", "reason": "her bike", "goal": "get it fixed"},
            ],
            "flow": ["the shop", "the problem", "the end"],
            "facts": [],
        },
        "new_words": [{"lemma": w, "gloss": "wheel"} for w in new],
        "dialog": lines,
    }


def _dialog(script: LessonScript, n: int = 42) -> dict:
    data = _story(script, n, new=())
    data["speakers"] = [
        {"id": "L", "name": "Don Luis", "voice_role": "male_1"},
        {"id": "A", "name": "Ana", "voice_role": "female_1"},
    ]
    data["scene_plan"]["speakers"][0]["speaker"] = "L"
    for i, line in enumerate(data["dialog"]):
        line["speaker"] = "L" if i % 2 == 0 else "A"
    return data


class FakeLLM:
    """Returns `texts` in turn for the extra (the last one again when they run out) and
    `reviews` in turn for the reviewer (no issues after they run out)."""

    def __init__(self, texts, reviews=()):
        self.texts = list(texts)
        self.reviews = list(reviews)
        self.by_format: dict | None = None
        self.edits: list[dict] = []
        self.usage: list[dict] = []
        self.calls: list[tuple[str, str, list]] = []

    def call(self, *, model, system, name, schema, turns, max_tokens):
        self.calls.append((name, system, list(turns)))
        self.usage.append({"model": "claude-opus-5-5", "input_tokens": 4000, "output_tokens": 3000})
        if name == REVIEW_TOOL:
            return {"issues": self.reviews.pop(0) if self.reviews else []}
        if name == extras.EDIT_TOOL:
            return self.edits.pop(0) if self.edits else {"changes": [], "title": "Same"}
        if self.by_format is not None:
            return self.by_format["dialog" if "Format: a DIALOG" in system else "story"]
        return self.texts.pop(0) if len(self.texts) > 1 else self.texts[0]


def _either(script) -> FakeLLM:
    """A model that writes whichever format it's asked for."""
    llm = FakeLLM([None])
    llm.by_format = {"story": _story(script), "dialog": _dialog(script)}
    return llm


def _edit(bad: dict, good: dict) -> dict:
    """The changes (EDIT_TOOL) that turn `bad` into `good`."""
    n, m = len(bad["dialog"]), len(good["dialog"])
    changes = [{"op": "replace", "line": i, **good["dialog"][i]} for i in range(min(n, m))]
    changes += [{"op": "delete", "line": i} for i in range(m, n)]
    changes += [{"op": "insert_after", "line": n - 1, **good["dialog"][i]} for i in range(n, m)]
    return {"changes": changes, "speakers": good["speakers"], "new_words": good["new_words"]}


def _state(tmp_path, script, lessons=1) -> LearnerState:
    st = LearnerState(tmp_path / "state.db")
    for k in range(1, lessons + 1):
        st.record_lesson(script.model_copy(update={"id": f"es-{k:04d}"}))
    return st


def _local_cfg(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.state.path = tmp_path / "state.db"
    return cfg


# -- generation and checks ------------------------------------------------------------


def test_a_story_is_planned_generated_checked_and_reviewed(tmp_path, script):
    st = _state(tmp_path, script)
    spec = extras.plan_extra(st, _local_cfg(tmp_path), fmt="story")
    assert spec.id == "es-0001-x1" and spec.of == "es-0001" and spec.format == "story"
    llm = FakeLLM([_story(script)])
    out, report = extras.ExtraGenerator(LLMConfig(), llm).generate(spec)
    assert report.accepted and report.attempts == 1, report.issues
    assert out.extra.format == "story" and out.extra.of == "es-0001" and out.drills == []
    assert [c[0] for c in llm.calls] == [extras.EXTRA_TOOL, REVIEW_TOOL]
    system = llm.calls[0][1]
    assert "Format: a STORY" in system and 'narrator with id "N"' in system
    assert "Every line has a purpose" in system  # the dialog calibration rules
    assert "about 95%" in system
    # The tool asks for no drills, grammar notes or build-up chunks.
    schema = extras.tool_schema("es")
    assert not {"drills", "grammar_note", "grammar_spoken", "extra"} & set(schema["properties"])
    assert "chunks" not in schema["$defs"]["DialogLine"]["properties"]
    assert "SubstitutionDrill" not in schema["$defs"]
    # The reviewer is told what the learner knows and checks a story as a story.
    review = llm.calls[1]
    assert "narrator only frames" in review[1] and "Glossed new words: rueda" in review[2][0][1]


def test_a_dialog_is_generated_and_checked(tmp_path, script):
    st = _state(tmp_path, script)
    spec = extras.plan_extra(st, _local_cfg(tmp_path), fmt="dialog")
    assert spec.lines == extras.LINES["dialog"]
    llm = FakeLLM([_dialog(script)])
    out, report = extras.ExtraGenerator(LLMConfig(), llm).generate(spec)
    assert report.accepted, report.issues
    assert out.extra.format == "dialog" and {s.id for s in out.speakers} == {"L", "A"}
    assert "Format: a DIALOG" in llm.calls[0][1]


@pytest.mark.parametrize(
    "change, code",
    [
        (lambda d: d.update(dialog=d["dialog"][:10]), "extra_length"),
        (lambda d: d["speakers"][1].update(voice_role="female_2"), "voice_roles"),
        (lambda d: d.update(new_words=[{"lemma": w, "gloss": "x"} for w in "abcde"]),
         "new_word_budget"),
        (lambda d: [ln.update(speaker="A") for ln in d["dialog"][:28]], "story_narration"),
        (lambda d: [ln.update(text="El ornitorrinco zigzaguea perezosamente sobre "
                                  "murciélagos.") for ln in d["dialog"]], "coverage"),
        (lambda d: d["dialog"][0].update(text=" ".join(["bueno"] * 30)), "line_too_long"),
    ],
)  # fmt: skip
def test_the_checks_send_a_bad_text_back(tmp_path, script, change, code):
    st = _state(tmp_path, script)
    spec = extras.plan_extra(st, _local_cfg(tmp_path), fmt="story")
    bad = _story(script)
    change(bad)
    llm = FakeLLM([bad])
    llm.edits = [_edit(bad, _story(script))]
    _, report = extras.ExtraGenerator(LLMConfig(), llm).generate(spec)
    assert any(code in p for p in report.history[0]), report.history[0]
    assert report.accepted and report.attempts == 2  # fixed on the second try
    # Only the changes were asked for, with the problems and the numbered text.
    name, _, turns = llm.calls[1]
    assert name == extras.EDIT_TOOL and code in turns[-1][1] and '"line": 0' in turns[-1][1]


def test_a_reviewer_error_is_fixed_or_the_extra_fails(tmp_path, script):
    st = _state(tmp_path, script)
    spec = extras.plan_extra(st, _local_cfg(tmp_path), fmt="story")
    issue = {"location": "line 3", "problem": "unnatural", "severity": "error"}
    llm = FakeLLM([_story(script)], reviews=[[issue], []])
    llm.edits = [{"changes": [{"op": "replace", "line": 3, "text": "La rueda está muy bien."}]}]
    out, report = extras.ExtraGenerator(LLMConfig(), llm).generate(spec)
    assert report.accepted and report.attempts == 2
    assert out.dialog[3].text == "La rueda está muy bien."
    assert out.dialog[3].translation == "A line of the story."  # the rest of the line kept
    # The second review checks the fix: the last errors and the changed line.
    second = [c for c in llm.calls if c[0] == REVIEW_TOOL][1][2][0][1]
    assert (
        "line 3: unnatural" in second
        and "changed since (numbers in the text above, from 0): 3." in second
    )
    llm = FakeLLM([_story(script)], reviews=[[issue]] * 4)
    _, report = extras.ExtraGenerator(LLMConfig(), llm, attempts=4).generate(spec)
    assert not report.accepted and report.attempts == 4
    assert report.issues == ["[review] line 3: unnatural"]
    assert [c[0] for c in llm.calls].count(extras.EXTRA_TOOL) == 1  # written once


def test_changes_are_applied_by_the_current_line_numbers():
    text = {
        "title": "T",
        "dialog": [{"speaker": "A", "text": f"l{i}", "translation": f"e{i}"} for i in range(5)],
        "scene_plan": {"facts": [{"line": 4, "fact": "x"}, {"line": 1, "fact": "y"}]},
    }
    out = extras.apply_changes(
        text,
        {"changes": [
            {"op": "insert_after", "line": -1, "speaker": "A", "text": "first", "translation": "f"},
            {"op": "replace", "line": 1, "text": "L1"},
            {"op": "insert_after", "line": 1, "speaker": "N", "text": "new", "translation": "n"},
            {"op": "delete", "line": 3},
            {"op": "delete", "line": 4},
        ]},
    )  # fmt: skip
    assert [x["text"] for x in out["dialog"]] == ["first", "l0", "L1", "new", "l2"]
    assert out["dialog"][2]["translation"] == "e1"
    assert out["scene_plan"]["facts"] == [{"line": 4, "fact": "x"}, {"line": 1, "fact": "y"}]
    with pytest.raises(ValueError, match="isn't a line"):
        extras.apply_changes(text, {"changes": [{"op": "replace", "line": 5, "text": "x"}]})
    with pytest.raises(ValueError, match="twice"):
        extras.apply_changes(text, {"changes": [{"op": "delete", "line": 2},
                                                {"op": "replace", "line": 2}]})  # fmt: skip
    short = extras.apply_changes(
        text, {"changes": [{"op": "delete", "line": i} for i in (2, 3, 4)]}
    )
    assert short["scene_plan"]["facts"] == [{"line": 1, "fact": "y"}]


def test_coverage_counts_known_words_heard_forms_glosses_and_names(tmp_path, script):
    st = _state(tmp_path, script)
    spec = extras.plan_extra(st, _local_cfg(tmp_path), fmt="story")
    s = LessonScript.model_validate(
        {**_story(script), "id": spec.id, "extra": {"format": "story", "of": "es-0001"}}
    )
    share, unknown = extras.coverage(s, spec)
    assert share == 1.0 and unknown == []
    s.dialog[0].text = "Ana ve un ornitorrinco."
    share, unknown = extras.coverage(s, spec)
    assert unknown == ["ornitorrinco", "ve"] and share < 1.0


# -- planning ----------------------------------------------------------------------------


def test_planning_brings_back_due_items_and_grammar_and_continues_recent_lessons(tmp_path, script):
    st = _state(tmp_path, script, lessons=2)
    spec = extras.plan_extra(st, _local_cfg(tmp_path))
    assert spec.of == "es-0002" and spec.format == "story"  # a story first
    prompt = extras.spec_prompt(spec)
    assert "Recent lessons" in prompt and "At the bike shop" in prompt
    assert "Don Luis: Buenas tardes." in prompt  # its lines, for continuity
    assert spec.due_items and spec.due_items[0] in prompt  # due words and lines
    assert set(script.grammar_points) <= set(spec.due_grammar)  # the latest lesson's points
    assert "Grammar points to bring back" in prompt
    assert "es.a1.usted" in prompt and "At most 3" in prompt or "at most 3" in prompt
    assert set(script.new_words[0].lemma.split()) <= set(spec.known_words)


def test_formats_alternate_and_numbers_follow_what_exists(tmp_path, script):
    st = _state(tmp_path, script)
    cfg = _local_cfg(tmp_path)
    first = extras.plan_extra(st, cfg)
    assert (first.id, first.format) == ("es-0001-x1", "story")
    made = LessonScript.model_validate(
        {**_story(script), "id": first.id, "extra": {"format": "story", "of": "es-0001"}}
    )
    st.record_extra(made)
    second = extras.plan_extra(st, cfg)
    assert (second.id, second.format) == ("es-0001-x2", "dialog")
    # Published elsewhere (the manifest) counts too.
    third = extras.plan_extra(st, cfg, taken=["es-0001-x2", "es-0001-x3"])
    assert third.id == "es-0001-x4" and "es-0001-x1 (story)" in extras.spec_prompt(third)
    with pytest.raises(extras.NothingToExtend):
        extras.plan_extra(LearnerState(tmp_path / "empty.db"), cfg)


def test_exposures_are_logged_and_change_no_schedule(tmp_path, script):
    st = _state(tmp_path, script)
    before = {(i.id, i.stage, i.due_seq) for k in ("word", "phrase") for i in st.items("es", k)}
    grammar = st.grammar_schedule("es")
    made = LessonScript.model_validate(
        {**_story(script), "id": "es-0001-x1", "extra": {"format": "story", "of": "es-0001"}}
    )
    used = st.record_extra(made)
    assert used["used"] > 5 and used["new"] == 1
    roles = dict(st.extra_exposures("es-0001-x1"))
    assert roles["es:word:rueda"] == "new" and roles["es:grammar:es.a1.usted"] == "used"
    assert roles["es:word:bicicleta"] == "used"
    after = {(i.id, i.stage, i.due_seq) for k in ("word", "phrase") for i in st.items("es", k)}
    assert after == before  # the glossed word isn't a known word; nothing moved
    assert st.grammar_schedule("es") == grammar
    assert st.next_seq("es") == 2  # an extra isn't a lesson
    with pytest.raises(ValueError):
        st.record_extra(made)


# -- the timeline -----------------------------------------------------------------------------


def test_an_extra_is_an_intro_the_new_words_once_then_the_text_straight_through(script):
    made = LessonScript.model_validate(
        {**_story(script), "id": "es-0001-x1", "extra": {"format": "story", "of": "es-0001"}}
    )
    tl = build_timeline(made)
    assert [c.title for c in tl.chapters] == ["Introduction", "New words", "Listen"]
    assert tl.segments[0].text == "Extra listening. Ana and her bike again."
    kinds = {s.kind for s in tl.segments}
    assert kinds <= {"narration", "dialog", "grammar_example"}
    assert tl.learner_pause_s() == 0
    words = [s for s in tl.segments if s.chapter == "New words"]
    assert [s.text for s in words][1:] == ["The word for 'wheel' is", "rueda"]
    listen = [s for s in tl.segments if s.chapter == "Listen"]
    assert [s.text for s in listen] == [d.text for d in made.dialog]
    assert listen[0].voice == "female_2" and listen[1].voice == "female_1"


# -- one run, end to end (moto) -----------------------------------------------------------


def _lesson_then_extra(aws, tmp_path, script, llm, **kw):  # noqa: F811
    cfg = _cfg(tmp_path, pacing="heard")
    first = cloud.run_course(cfg, s3_client=aws, now=NOW)
    assert first.status == cloud.OK and first.lesson == "es-0001"
    return extras.run_extra(_cfg(tmp_path, "x1", pacing="heard"), s3_client=aws, backend=llm, **kw)


def test_an_extra_is_published_as_a_bonus_episode_and_never_paces_lessons(
    aws,
    tmp_path,
    script,
    fake_generate,  # noqa: F811
):
    store = _store(aws)
    cfg = _cfg(tmp_path, "check", pacing="heard")
    status_before = None
    llm = FakeLLM([_story(script)])
    cfg1 = _cfg(tmp_path, pacing="heard")
    assert cloud.run_course(cfg1, s3_client=aws, now=NOW).lesson == "es-0001"
    status_before = cloud.read_status(cfg, store)
    due_before = cloud.due(cfg, store, NOW)
    result = extras.run_extra(_cfg(tmp_path, "x1", pacing="heard"), s3_client=aws, backend=llm)
    assert result.status == "ok" and result.extra == "es-0001-x1", result
    assert result.cost_usd > 0

    # The feed: a bonus episode with its own stable GUID, marked as an extra.
    feed = aws.get_object(Bucket="comenius-data-test", Key="feeds/secret/feed.xml")["Body"]
    feed = feed.read().decode()
    assert '<guid isPermaLink="false">comenius-es-0001-x1</guid>' in feed
    assert "<title>Extra: Ana and her bike again</title>" in feed
    assert "<itunes:episodeType>bonus</itunes:episodeType>" in feed
    assert "<itunes:episode>1</itunes:episode>" in feed and "<itunes:episode>2<" not in feed
    keys = {o["Key"] for o in aws.list_objects_v2(Bucket="comenius-data-test",
                                                   Prefix="feeds/")["Contents"]}  # fmt: skip
    assert "feeds/secret/es-0001-x1.mp3" in keys and "feeds/secret/es-0001-x1.apkg" not in keys

    # The page and the player: marked as an extra, with its own Listened mark.
    rows = {r["id"]: r for r in read_index(cfg, store)["lessons"]}
    assert rows["es-0001-x1"]["title"] == "Extra: Ana and her bike again"
    assert rows["es-0001-x1"]["extra"] is True and "extra" not in rows["es-0001"]
    entries = cloud.remote_entries(cfg, store)
    assert published_ids(entries) == ["es-0001"]
    assert published_ids(entries, extras=True) == ["es-0001", "es-0001-x1"]

    # Pacing: the extra changes nothing, heard or not.
    assert cloud.due(cfg, store, NOW) == due_before
    set_heard(cfg, store, ["es-0001-x1"], True)
    assert cloud.due(cfg, store, NOW) == due_before
    set_heard(cfg, store, ["es-0001"], True)
    assert cloud.due(cfg, store, NOW).unheard == 0
    # ... and the course's status is the lesson's, untouched.
    assert cloud.read_status(cfg, store) == status_before

    # Spend: kind "extra", in the caps with the rest.
    costs = [json.loads(x) for x in store.get("courses/learner-es/cost.jsonl").splitlines()]
    mine = [c for c in costs if c.get("lesson") == "es-0001-x1"]
    assert mine and {c["kind"] for c in mine} == {"extra"}
    assert any(c.get("model") for c in mine) and any(c.get("provider") for c in mine)
    month = datetime.now(UTC).strftime("%Y-%m")
    spent = course_spend(costs, month)
    assert spent["extra"] == pytest.approx(sum(entry_usd(c) for c in mine))
    assert extras.estimate_usd(cfg, store) == pytest.approx(round(spent["extra"], 2))

    # The state: recorded with what it used (the next extra is x2, and a dialog).
    st = LearnerState(tmp_path / "x1" / "state.db")
    assert [e["id"] for e in st.extras("es")] == ["es-0001-x1"]
    assert extras.read_last(cfg, store)["status"] == "ok"
    second = extras.run_extra(
        _cfg(tmp_path, "x2", pacing="heard"), s3_client=aws, backend=FakeLLM([_dialog(script)])
    )
    assert second.extra == "es-0001-x2" and "dialog" in second.message


def test_a_failed_extra_publishes_nothing_and_holds_nothing(
    aws,
    tmp_path,
    script,
    fake_generate,  # noqa: F811
):
    store = _store(aws)
    issue = {"location": "line 1", "problem": "wrong", "severity": "error"}
    llm = FakeLLM([_story(script)], reviews=[[issue]] * 5)
    result = _lesson_then_extra(aws, tmp_path, script, llm)
    assert result.status == "failed" and result.extra == "es-0001-x1"
    cfg = _cfg(tmp_path, "check", pacing="heard")
    assert [e["id"] for e in cloud.remote_entries(cfg, store)] == ["es-0001"]
    status = cloud.read_status(cfg, store)
    assert status["status"] == cloud.OK and status["lesson"] == "es-0001"
    assert store.exists("courses/learner-es/review/es-0001-x1/attempt-1/es-0001-x1.report.json")
    assert extras.read_last(cfg, store)["status"] == "failed"
    # Its model calls still count in the spend.
    costs = [json.loads(x) for x in store.get("courses/learner-es/cost.jsonl").splitlines()]
    assert sum(c["kind"] == "extra" for c in costs) == len(llm.usage)
    assert cloud.due(cfg, store, NOW).lessons == 1  # the lessons go on as before


def test_a_cut_off_review_fails_the_extra_cleanly_and_its_cost_counts(
    aws,
    tmp_path,
    script,
    fake_generate,  # noqa: F811
):
    """es-0030-x1: a review cut off at max_tokens arrives as `{}`; that was a KeyError
    (no cost logged, a bare 'issues' as the message). Now: a failed extra that says why,
    its calls in the spend, and reviews get room to think (REVIEW_MAX_TOKENS)."""

    class CutOff(FakeLLM):
        budgets: list[int] = []

        def call(self, *, name, max_tokens, **kw):
            out = super().call(name=name, max_tokens=max_tokens, **kw)
            if name == REVIEW_TOOL:
                self.budgets.append(max_tokens)
                return {}
            return out

    store = _store(aws)
    llm = CutOff([_story(script)])
    result = _lesson_then_extra(aws, tmp_path, script, llm)
    assert result.status == "failed" and "review came back without issues" in result.message
    assert llm.budgets == [generate.REVIEW_MAX_TOKENS] and generate.REVIEW_MAX_TOKENS >= 16000
    cfg = _cfg(tmp_path, "check", pacing="heard")
    assert "without issues" in extras.read_last(cfg, store)["message"]
    costs = [json.loads(x) for x in store.get("courses/learner-es/cost.jsonl").splitlines()]
    assert sum(c["kind"] == "extra" for c in costs) == len(llm.usage) == 2


def test_over_the_cap_no_extra_is_made(aws, tmp_path, script, fake_generate):  # noqa: F811
    from corvo.spend import Verdict

    llm = FakeLLM([_story(script)])
    result = _lesson_then_extra(
        aws, tmp_path, script, llm, guard=lambda: Verdict(False, "account", 25.0, 25.0, "a@b")
    )
    assert result.status == "capped" and llm.calls == []


def test_a_repeated_per_lesson_message_makes_nothing_twice(
    aws,
    tmp_path,
    script,
    fake_generate,  # noqa: F811
):
    llm = FakeLLM([_story(script)])
    first = _lesson_then_extra(
        aws, tmp_path, script, llm, trigger="per_lesson", of="es-0001", slot=1
    )
    assert first.status == "ok"
    again = extras.run_extra(
        _cfg(tmp_path, "x2"), s3_client=aws, backend=llm, trigger="per_lesson", of="es-0001", slot=1
    )
    assert again.status == "skipped" and len(llm.calls) == 2


# -- the "Make an extra" API and its daily limit --------------------------------------------


def test_the_owner_asks_for_extras_up_to_the_daily_limit(web, monkeypatch):  # noqa: F811
    from corvo import aws_lambda

    call, tokens, queued, store = web
    tok = tokens["learner-es"]
    url = "/courses/learner-es/extra"
    status, out = call("POST", url, tok, {})
    assert status == 403 and "owner" in out["error"] and queued() == []
    assert "extras" not in call("GET", "/courses/learner-es/lessons", tok)[1]

    monkeypatch.setattr(aws_lambda, "_can_edit", lambda user, name: True)
    button = extras.button_view(aws_lambda.course_cfg("learner-es"), store)
    assert button["left_today"] == 3 and button["daily"] == 3 and button["per_lesson"] == 0
    assert button["estimate_usd"] == ExtrasConfig().estimate_usd
    for left in (2, 1, 0):
        status, out = call("POST", url, tok, {})
        assert status == 202 and out["extras"]["left_today"] == left
        assert out["extras"]["last"]["status"] == "queued"
    status, out = call("POST", url, tok, {})
    assert status == 429 and "3 extras today" in out["error"]
    assert out["extras"]["left_today"] == 0
    # FIFO: one message of the course's group is handed out at a time.
    assert queued()[0] == {"course": "learner-es", "extra": "on_demand"}

    # Over the spending cap: refused before anything is queued.
    cfg = aws_lambda.course_cfg("learner-es")
    cloud.write_status(cfg, store, cloud.CAPPED, reason="cap")
    store.delete(cfg.storage_key(*extras.REQUESTS))
    assert call("POST", url, tok, {})[0] == 402


def test_the_daily_limit_resets_with_the_utc_day(tmp_path, aws):  # noqa: F811
    cfg = _cfg(tmp_path)
    store = _store(aws)
    day1 = datetime(2026, 12, 1, 23, 0, tzinfo=UTC)
    for _ in range(3):
        extras.request(cfg, store, "a@b", now=day1)
    with pytest.raises(extras.ExtraRefused) as e:
        extras.request(cfg, store, "a@b", now=day1)
    assert e.value.status == 429
    day2 = datetime(2026, 12, 2, 0, 30, tzinfo=UTC)
    assert extras.left_today(cfg, store, day2) == 3
    extras.request(cfg, store, "a@b", now=day2)
    assert extras.left_today(cfg, store, day2) == 2


def test_marking_an_extra_listened_queues_no_run(web):  # noqa: F811
    call, tokens, queued, store = web
    entries = json.loads(store.get(f"courses/learner-es/out/{manifest.MANIFEST}"))["lessons"]
    entries.append(
        {"id": "es-0002-x1", "title": "A story", "rendered_at": "2026-10-20T06:00:00+00:00",
         "duration_s": 240, "files": {"lesson.mp3": 1}, "extra": {"format": "story",
                                                               "of": "es-0002"}}
    )  # fmt: skip
    store.put(
        f"courses/learner-es/out/{manifest.MANIFEST}", json.dumps({"lessons": entries}).encode()
    )
    store.delete("courses/learner-es/web/index.json")
    tok = tokens["learner-es"]
    status, out = call("POST", "/courses/learner-es/heard", tok, {"lesson": "es-0002-x1"})
    assert status == 200 and out == {"lesson": "es-0002-x1", "heard": True, "queued": False}
    assert queued() == []
    status, out = call("POST", "/courses/learner-es/heard", tok, {"lesson": "es-0001"})
    assert out["queued"] is True
    # Flashcards and replacing are about lessons only.
    rows = call("GET", "/courses/learner-es/lessons", tok)[1]["lessons"]
    assert rows[0]["id"] == "es-0002-x1" and rows[0]["title"] == "Extra: A story"
    review = call("GET", "/courses/learner-es/review", tok)
    assert review[0] == 200


# -- the worker ----------------------------------------------------------------------------


def test_the_worker_makes_per_lesson_extras_after_each_lesson(
    lambda_env,
    monkeypatch,
    script,
    fake_generate,  # noqa: F811
):
    aws_lambda, sqs, queue = lambda_env
    sent = []
    monkeypatch.setattr(aws_lambda, "alert", lambda subject, msg: sent.append(subject))
    bundled = aws_lambda.BUNDLE / "courses" / "learner-es" / "course.toml"
    bundled.write_text(bundled.read_text() + "[extras]\nper_lesson = 2\n")
    llm = _either(script)
    monkeypatch.setattr(extras, "make_backend", lambda cfg: llm)

    out = aws_lambda.work(
        {"Records": [{"body": json.dumps({"course": "learner-es", "force": True})}]}
    )
    assert out["learner-es"]["status"] == "ok" and out["learner-es"]["extras_queued"] == 2
    got = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10)["Messages"]
    bodies = [json.loads(m["Body"]) for m in got]
    assert bodies == [
        {"course": "learner-es", "extra": "per_lesson", "of": "es-0001", "slot": 1},
        {"course": "learner-es", "extra": "per_lesson", "of": "es-0001", "slot": 2},
    ]
    for body in bodies + bodies[:1]:  # the first one twice: a repeated delivery
        out = aws_lambda.work({"Records": [{"body": json.dumps(body)}]})
    cfg = aws_lambda.course_cfg("learner-es")
    ids = [e["id"] for e in cloud.remote_entries(cfg, cloud._store(cfg))]
    assert ids == ["es-0001", "es-0001-x1", "es-0001-x2"]
    assert out["learner-es"]["status"] == "skipped" and sent == []

    # A failing extra: Alex hears, nothing is re-raised, the course's status is untouched.
    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(extras, "plan_extra", boom)
    out = aws_lambda.work({"Records": [{"body": json.dumps({"course": "learner-es",
                                                            "extra": "on_demand"})}]})  # fmt: skip
    assert out["learner-es"]["status"] == "failed" and sent == ["Corvo: learner-es extra failed"]
    assert cloud.read_status(cfg, cloud._store(cfg))["lesson"] == "es-0001"


def test_extras_that_cant_be_queued_alert_once_and_show_failed(
    lambda_env,
    monkeypatch,
    fake_generate,  # noqa: F811
):
    """es-0030: the worker had no CORVO_QUEUE_URL, so queueing failed with only a log
    line. Now the lesson still publishes, Alex hears once per lesson, and extras/status.json
    says failed (the page's button and `cloud status` read it)."""
    aws_lambda, sqs, queue = lambda_env
    sent = []
    monkeypatch.setattr(aws_lambda, "alert", lambda subject, msg: sent.append((subject, msg)))
    for prefix in ("COMENIUS_", "CORVO_"):
        monkeypatch.delenv(prefix + "QUEUE_URL", raising=False)
    bundled = aws_lambda.BUNDLE / "courses" / "learner-es" / "course.toml"
    bundled.write_text(bundled.read_text() + "[extras]\nper_lesson = 2\n")

    out = aws_lambda.work(
        {"Records": [{"body": json.dumps({"course": "learner-es", "force": True})}]}
    )
    assert out["learner-es"]["status"] == "ok" and out["learner-es"]["extras_queued"] == 0
    assert [s for s, _ in sent] == ["Corvo: learner-es extras after es-0001 not queued"]
    assert "2 of 2" in sent[0][1] and "QUEUE_URL" in sent[0][1]
    cfg = aws_lambda.course_cfg("learner-es")
    last = extras.read_last(cfg, cloud._store(cfg))
    assert last["status"] == "failed" and last["of"] == "es-0001"
    assert "QUEUE_URL" in last["message"]
    assert cloud.read_status(cfg, cloud._store(cfg))["status"] == "ok"  # the lesson is fine
    assert "Messages" not in sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10)


# -- the settings round-trip ------------------------------------------------------------------


def test_extra_listening_is_a_course_setting_off_by_default(app, fake_generate):  # noqa: F811
    from corvo import aws_lambda

    req, acc, store, pat, login, models = app
    name = _course(req, pat)
    url = f"/courses/{name}/settings"
    view = req("GET", url, bearer=pat)[1]
    assert view["settings"]["extras"] == {"per_lesson": 0}
    assert view["extras_estimate_usd"] == ExtrasConfig().estimate_usd
    status, out, _ = req("POST", url, _body(view, extras={"per_lesson": 1}), bearer=pat)
    assert status == 200, out
    import tomllib

    toml = tomllib.loads(store.get(f"courses/{name}/course.toml").decode())
    assert toml["extras"] == {"per_lesson": 1}
    aws_lambda._memo.clear()
    assert aws_lambda.course_cfg(name).extras.per_lesson == 1
    assert req("GET", url, bearer=pat)[1]["settings"]["extras"] == {"per_lesson": 1}
    # Left out, it stays; a bad value is refused.
    assert req("POST", url, _body(view), bearer=pat)[0] == 200
    aws_lambda._memo.clear()
    assert aws_lambda.course_cfg(name).extras.per_lesson == 1
    assert req("POST", url, _body(view, extras={"per_lesson": 3}), bearer=pat)[0] == 400


def test_a_deployed_course_gets_extras_through_its_overlay(site):  # noqa: F811
    from corvo import aws_lambda
    from corvo import signin as signin_mod

    req, mail, acc, store = site
    acc.put_user("admin@example.com", ["alex-es"])
    admin = signin_mod.bearer(KEY, acc.create_session("admin@example.com", "code"))
    view = req("GET", "/courses/alex-es/settings", bearer=admin)[1]
    out = req("POST", "/courses/alex-es/settings", _body(view, extras={"per_lesson": 2}),
              bearer=admin)  # fmt: skip
    assert out[0] == 200, out
    assert json.loads(store.get("courses/alex-es/settings.json"))["extras"] == {"per_lesson": 2}
    aws_lambda._memo.clear()
    assert aws_lambda.course_cfg("alex-es").extras.per_lesson == 2


# -- spend ---------------------------------------------------------------------------------------


def test_cost_levers_turn_other_voice_services_off_and_set_the_model(tmp_path):
    from corvo.config import Config

    cfg = Config.model_validate({"tts": {"provider": "pool"}})
    assert extras.for_extras(cfg) is cfg  # nothing set: the course's own pool and model
    cfg = Config.model_validate(
        {"tts": {"provider": "pool"},
         "extras": {"providers": ["polly"], "model": "claude-haiku-4-5"}}
    )  # fmt: skip
    out = extras.for_extras(cfg)
    assert "polly" not in out.tts.disabled_providers
    assert {"elevenlabs", "azure"} <= set(out.tts.disabled_providers)
    assert out.llm.model == "claude-haiku-4-5" and out.llm.review_model is None
    assert cfg.tts.disabled_providers == [] and cfg.llm.model != "claude-haiku-4-5"


def test_extras_are_priced_and_shown_on_their_own():
    from corvo.cost import totals

    llm = {"kind": "extra", "at": "2026-12-01T00:00:00+00:00", "lesson": "es-0001-x1",
           "model": "claude-opus-5-5", "input_tokens": 1_000_000}  # fmt: skip
    tts = {"kind": "extra", "at": "2026-12-01T00:00:00+00:00", "lesson": "es-0001-x1",
           "provider": "polly", "characters": 1_000_000}  # fmt: skip
    assert entry_usd(llm) == pytest.approx(4.0) and entry_usd(tts) == pytest.approx(30.0)
    spent = course_spend([llm, tts], "2026-12")
    assert spent == {"llm": 0.0, "tts": 0.0, "reader": 0.0, "extra": pytest.approx(34.0),
                     "recording": 0.0}  # fmt: skip
    t = totals([llm, tts])
    assert t["llm"]["claude-opus-5-5"]["input_tokens"] == 1_000_000
    assert t["tts"]["polly"]["characters"] == 1_000_000
    assert extras.cost_per_extra([llm, tts]) == {"es-0001-x1": pytest.approx(34.0)}


# -- the page's button (node) ----------------------------------------------------------------

SCENARIO = r"""
const texts = [];
const timers = [];
document.createElement = () => new Proxy(stub(), {
  set(t, k, v) { if (k === "textContent") texts.push(v); t[k] = v; return true; },
});
global.setTimeout = (fn, ms) => { timers.push(ms); return timers.length; };
global.clearTimeout = () => {};
"""

RUN = r"""
(async () => {
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  out.texts = texts.slice();
  out.timers = timers.slice();
  out.shown = document.getElementById("extra-box").hidden === false;
  out.label = document.getElementById("extra-go").textContent;
  out.hint = document.getElementById("extra-hint").textContent;
  await document.getElementById("extra-go").onclick();
  out.armed = document.getElementById("extra-go").textContent;
  out.postsAfterOne = calls.filter((c) => c.method === "POST").length;
  await document.getElementById("extra-go").onclick();
  out.after = document.getElementById("extra-hint").textContent;
  out.disabled = document.getElementById("extra-go").disabled;
  process.stdout.write(JSON.stringify(out));
})();
"""


def _run_page(replies: dict) -> dict:
    harness = HARNESS.replace(
        'eval(fs.readFileSync(web + "/app.js", "utf8"));', SCENARIO + "\n" + "__APP__"
    )
    head, _, _ = harness.partition("setTimeout(() => {\n  out.url")
    script = head.replace("__APP__", 'eval(fs.readFileSync(web + "/app.js", "utf8") + RUN_SRC);')
    script = script.replace(
        "const fs = require", f"const RUN_SRC = {json.dumps(RUN)};\nconst fs = require"
    )
    proc = subprocess.run(
        ["node", "-e", script, str(WEB), "https://heycorvo.com/c/learner-es", json.dumps(replies)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


BUTTON = {"per_lesson": 0, "left_today": 3, "daily": 3, "estimate_usd": 0.42}
LESSONS = {
    "course": "learner-es", "title": "Spanish", "feed": None, "can_edit": True,
    "extras": BUTTON,
    "lessons": [
        {"id": "es-0001-x1", "title": "Extra: The star", "date": "2026-12-01",
         "duration_s": 240, "audio": None, "pdf": None, "heard": False, "extra": True},
        {"id": "es-0001", "title": "At the bike shop", "date": "2026-11-09",
         "duration_s": 600, "audio": None, "pdf": None, "heard": False},
    ],
}  # fmt: skip


@needs_node
def test_the_button_shows_the_cost_asks_twice_and_counts_down():
    queued = {**BUTTON, "left_today": 2, "last": {"status": "queued"}}
    out = _run_page(
        {
            "/courses/learner-es/lessons": [200, LESSONS],
            "/courses/learner-es/review": [200, {"cards": [], "settings": {}}],
            "/courses/learner-es/extra": [202, {"queued": True, "extras": queued}],
        }
    )
    assert out["shown"] and out["label"] == "Make an extra (about $0.42)"
    assert "3 left today" in out["hint"]
    assert out["armed"] == "Yes, make one (about $0.42)" and out["postsAfterOne"] == 0
    posts = [c for c in out["calls"] if c["method"] == "POST"]
    assert posts == [{"path": "/courses/learner-es/extra", "method": "POST", "body": {}}]
    assert out["after"].startswith("Making an extra") and out["disabled"]


@needs_node
def test_the_button_says_when_the_day_is_used_up_and_hides_for_others():
    used = {**BUTTON, "left_today": 0}
    out = _run_page(
        {
            "/courses/learner-es/lessons": [200, {**LESSONS, "extras": used}],
            "/courses/learner-es/review": [200, {"cards": [], "settings": {}}],
        }
    )
    assert out["shown"] and "3 extras today" in out["hint"]
    out = _run_page(
        {
            "/courses/learner-es/lessons": [200, {**LESSONS, "can_edit": False}],
            "/courses/learner-es/review": [200, {"cards": [], "settings": {}}],
        }
    )
    assert not out["shown"]
