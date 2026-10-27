"""Intake: grading, the placement search, the proposal, and a full scripted intake."""

import json
import math
import re
import tomllib
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from corvo.cli import app
from corvo.config import Config, course_config
from corvo.courses import add_course
from corvo.intake import IntakeSession, Limits, Proposal
from corvo.intake.grading import grade_open, grade_target
from corvo.intake.placement import Placement
from corvo.intake.setup import plan_setup, set_keys
from corvo.intake.terminal import TerminalIntake
from corvo.state import LearnerState
from corvo.syllabus import load_syllabus

ES = load_syllabus("es")
ORDER = [p.id for p in ES.points]


# -- grading -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    ["¿Usted es Don Luis?", "usted es don luis", "Usted es Don Luiz", "¿USTED ES DON LUIS"],
)
def test_say_it_matches_up_to_accents_case_punctuation_and_a_typo(answer):
    g = grade_target("es", answer, ["¿Usted es Don Luis?"])
    assert g is not None and g.verdict == "correct"


def test_say_it_accents_fold():
    assert grade_target("es", "Esta en la estacion", ["Está en la estación."]).how == "exact"


def test_say_it_mismatch_goes_to_the_model_and_dont_know_is_wrong():
    assert grade_target("es", "Ella es de Monterrey", ["Ellos son de Monterrey."]) is None
    assert grade_target("es", "no sé", ["Hola."]).verdict == "wrong"
    assert grade_open("I don't know").verdict == "wrong"
    assert grade_open("He is a teacher") is None  # meanings are the model's call


def test_chinese_characters_and_pinyin():
    assert grade_target("zh", "我是老师", ["我是老师。"]).how == "exact"
    assert grade_target("zh", "wǒ shì lǎoshī", ["我是老师。"]).how == "pinyin"
    assert grade_target("zh", "wo shi laoshi", ["我是老师。"]).verdict == "correct"
    assert grade_target("zh", "我是学生", ["我是老师。"]) is None  # one word off: model decides
    assert grade_target("zh", "不知道", ["我是老师。"]).verdict == "wrong"


# -- placement ---------------------------------------------------------------------


def _search(frontier: int, budget: int = 10, slip: int | None = None) -> Placement:
    p = Placement(list(ORDER))
    for _ in range(budget):
        if p.converged():
            break
        pid = p.suggestions()[0]
        i = ORDER.index(pid)
        knows = i < frontier
        if i == slip:
            knows = not knows
        p.record(pid, "correct" if knows else "wrong")
    return p


@pytest.mark.parametrize("frontier", [0, 1, 7, 23, 30, 45, 58, 59])
def test_binary_search_converges_in_log_probes(frontier):
    p = _search(frontier)
    assert p.converged()
    assert p.frontier() == frontier
    assert len(p.results) <= math.ceil(math.log2(len(ORDER) + 1))
    assert p.likely_known() == ORDER[:frontier]


def test_after_converging_it_looks_for_gaps_below_and_checks_above():
    p = _search(30)
    picks = [ORDER.index(i) for i in p.suggestions()]
    assert picks and all(i not in p.tested() for i in picks)
    assert any(i < 30 for i in picks) and any(i >= 30 for i in picks)


def test_one_slip_does_not_derail_the_estimate():
    p = _search(30, budget=10, slip=None)
    p.record(ORDER[10], "wrong")  # a gap well below the frontier
    assert p.frontier() == 30
    assert ORDER[10] not in p.likely_known()


# -- proposal ----------------------------------------------------------------------


def _proposal(**over) -> dict:
    data = {
        "summary": "A returning learner.",
        "known_grammar": ORDER[:5],
        "known_words": ["hola", "gracias"],
        "queue": [{"situation": "Talking with the grandkids", "lessons": 2}],
        "dialect": "es-MX",
        "voice_notes": "",
        "lesson": {
            "line_translations": True,
            "introduce_new_words": True,
            "guideposts": True,
            "pause_multiplier": 1.6,
        },
        "schedule": {"pacing": "heard", "buffer": 2},
        "review": {"new_per_day": 8, "new_cards_from": "listened"},
        "rationale": "P1-P3 correct, P4 wrong.",
    }
    data.update(over)
    return data


def test_proposal_validates_against_the_syllabus():
    p = Proposal.validate_for(_proposal(known_grammar=[ORDER[3], ORDER[0], ORDER[3]]), "es")
    assert p.known_grammar == [ORDER[0], ORDER[3]]  # deduped, in teaching order, gaps fine
    with pytest.raises(ValueError, match="not es syllabus ids"):
        Proposal.validate_for(_proposal(known_grammar=["es.a1.nope"]), "es")
    with pytest.raises(ValueError):
        Proposal.validate_for(_proposal(lesson={"pause_multiplier": 9}), "es")
    with pytest.raises(ValueError, match="one word per entry"):
        Proposal.validate_for(_proposal(known_words=["hola, adiós"]), "es")


def test_set_keys_keeps_comments_and_uncomments_in_place():
    text = (
        'lang = "es"\n\n[lesson]\npause_multiplier = 1.3   # for running\n'
        '# guideposts = true\n\n[feed]\ntitle = "x"\n'
    )
    out = set_keys(text, "lesson", {"pause_multiplier": 1.3, "guideposts": False, "x": 1})
    assert "pause_multiplier = 1.3   # for running" in out  # unchanged value keeps its comment
    assert "guideposts = false\n" in out and "# guideposts" not in out
    assert out.index("x = 1") < out.index("[feed]")
    out = set_keys(out, "review", {"new_per_day": 5})
    assert tomllib.loads(out)["review"] == {"new_per_day": 5}
    assert tomllib.loads(out)["feed"] == {"title": "x"}


def test_set_keys_leaves_the_next_sections_heading_comment_in_place():
    text = "[schedule]\nbuffer = 2   # keep\n\n# Beginner settings.\n[lesson]\nguideposts = true\n"
    out = set_keys(text, "schedule", {"pacing": "heard", "buffer": 2})
    assert out == (
        '[schedule]\nbuffer = 2   # keep\npacing = "heard"\n\n# Beginner settings.\n'
        "[lesson]\nguideposts = true\n"
    )


# -- a scripted intake -------------------------------------------------------------


class ScriptedModel:
    """Stands in for the LLM: two English questions, then probes on the engine's first
    suggestion (as say_it, or listen when `listen` is set), then a proposal built from
    the engine's placement."""

    def __init__(self, listen: bool = False, bad_first_proposal: bool = False):
        self.listen = listen
        self.bad_first_proposal = bad_first_proposal
        self.usage: list[dict] = []
        self.calls: list[tuple[str, str]] = []

    def call(self, *, model, system, name, schema, turns, max_tokens):
        prompt = turns[0][1]
        self.calls.append((name, prompt))
        self.usage.append({"model": model, "input_tokens": len(prompt) // 4, "output_tokens": 50})
        if name == "course_proposal":
            if self.bad_first_proposal and len(turns) == 1:
                return _proposal(known_grammar=["es.a1.made_up"])
            m = re.search(r"likely known \(\d+ points\): (.*)", prompt)
            known = [] if not m or m.group(1) == "none" else m.group(1).split(", ")
            return _proposal(known_grammar=known)
        grade = None
        g = re.search(r"Grade P(\d+) \(listen, (\S+)\)", prompt)
        if g:
            correct = ORDER.index(g.group(2)) < FRONTIER
            grade = {"verdict": "correct" if correct else "wrong", "note": "scripted"}
        asked = prompt.count("\nYou")
        if asked < 2:
            return {"grade": grade, "message": f"Question {asked + 1}?", "action": "ask"}
        if "Probes left: 0" in prompt or "pinned" in prompt:
            return {"grade": grade, "message": "Thanks, that's all.", "action": "propose"}
        pid = re.search(r"Suggested next probes \(first is best\):\n- (\S+)", prompt).group(1)
        point = ES.get(pid)
        kind = "listen" if self.listen else "say_it"
        probe = {"point_id": pid, "kind": kind, "text": point.examples[0], "english": f"<{pid}>"}
        return {"grade": grade, "message": "Try this one.", "action": "probe", "probe": probe}


FRONTIER = 23  # the simulated learner knows the first 23 points


class Learner:
    """Answers probes: right below FRONTIER, 'no sé' above; plus scripted review choices."""

    def __init__(self, session: IntakeSession, after: list[str], on_review=None):
        self.session = session
        self.after = list(after)
        self.on_review = on_review
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if prompt == "> ":
            p = self.session.pending
            if p is None:
                return "I'd like to talk with my grandkids."
            if p.kind == "listen":
                return "my best guess"  # an English meaning: only the model can judge it
            if ORDER.index(p.point_id) >= FRONTIER:
                return "no sé"
            return p.text
        if "[a]ccept" in prompt and self.on_review:
            self.on_review()
        return self.after.pop(0)


@pytest.fixture
def courses(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    shared = {"courses_dir": "courses"}
    add_course(Path("courses"), "intake-test", "es")
    return tmp_path, shared


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _run(shared, after, *, listen=False, editor=None, on_review=None, bad_first=False):
    model = ScriptedModel(listen=listen, bad_first_proposal=bad_first)
    session = IntakeSession(lang="es", backend=model, model="fake", learner="Sam")
    learner = Learner(session, after, on_review)
    out: list[str] = []
    ui = TerminalIntake(
        session,
        shared=shared,
        course="intake-test",
        ask=learner,
        say=out.append,
        editor=editor or (lambda path: None),
    )
    accepted = ui.run()
    return accepted, session, model, "\n".join(out)


def test_full_intake_converges_and_writes_only_on_accept(courses):
    root, shared = courses
    before = _snapshot(root / "courses")
    checked = []

    def nothing_written_yet():
        assert _snapshot(root / "courses") == before
        checked.append(True)

    accepted, session, model, out = _run(shared, ["a"], on_review=nothing_written_yet)
    assert accepted and checked

    # The search converged on the frontier within budget, every probe logged.
    assert session.placement.converged() and session.placement.frontier() == FRONTIER
    assert len(session.probes) <= 7
    assert all(p.verdict and p.answer is not None for p in session.probes)
    assert {p.graded_by for p in session.probes} <= {"exact", "don't know"}  # no model grading
    assert session.turns_used <= 20

    # Review output: summary, diff, and the commands.
    assert "--- course.toml diff ---" in out and "+pause_multiplier = 1.6" in out
    assert f"state assume --through {ORDER[FRONTIER - 1]}" in out
    assert 'queue add "Talking with the grandkids" --lessons 2' in out

    cfg = course_config(shared, "intake-test")
    assert cfg.lesson.pause_multiplier == 1.6 and cfg.lesson.guideposts
    assert cfg.review.new_per_day == 8 and cfg.schedule.pacing == "heard"
    st = LearnerState(cfg.state.path)
    assert st.known_grammar("es") == set(ORDER[:FRONTIER])
    assert set(st.known_words("es")) == {"hola", "gracias"}
    assert [e.text for e in st.queue("es")] == ["Talking with the grandkids"]
    assert st.due("es", limit=10) == []  # assumed items are never scheduled

    logs = list((root / "courses" / "intake-test" / "intake").glob("*.json"))
    assert len(logs) == 1
    record = json.loads(logs[0].read_text())
    assert record["probes"] and record["messages"] and record["proposal"]
    assert record["applied"]["commands"] and record["usage"]
    costs = (root / "courses" / "intake-test" / "cost.jsonl").read_text().splitlines()
    assert len(costs) == len(model.usage) and all('"lesson": "intake"' in c for c in costs)


class ScriptedClient:
    """A fake `anthropic.Anthropic` that answers with ScriptedModel and keeps the
    requests, so a test can check what APIBackend sends."""

    def __init__(self, model: ScriptedModel):
        self.model = model
        self.requests: list[dict] = []
        self.messages = self

    def create(self, **kw):
        from types import SimpleNamespace

        self.requests.append(kw)
        name = kw["tools"][0]["name"]
        turns = [("user", m["content"]) for m in kw["messages"] if isinstance(m["content"], str)]
        out = self.model.call(
            model=kw["model"], system=kw["system"], name=name, schema=None,
            turns=turns, max_tokens=kw["max_tokens"],
        )  # fmt: skip
        block = SimpleNamespace(type="tool_use", name=name, id="toolu_x", input=out)
        return SimpleNamespace(content=[block], usage={"input_tokens": 10})


def test_api_intake_marks_the_system_prompt_cacheable(courses):
    """Every intake request sends the system prompt as one block with a cache breakpoint
    (it caches tools + system), and that prefix is byte-identical from reply to reply,
    so replies after the first read it from the cache."""
    from corvo.llm import APIBackend

    root, shared = courses
    client = ScriptedClient(ScriptedModel())
    session = IntakeSession(lang="es", backend=APIBackend(client), model="fake", learner="Sam")
    ui = TerminalIntake(
        session, shared=shared, course="intake-test", ask=Learner(session, ["a"]),
        say=lambda s: None, editor=lambda path: None,
    )  # fmt: skip
    assert ui.run()
    reqs = client.requests
    assert len(reqs) > 5
    for r in reqs:
        [block] = r["system"]
        assert block["type"] == "text" and block["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" not in json.dumps(r["messages"])  # the transcript changes
    turns = [r for r in reqs if r["tools"][0]["name"] != "course_proposal"]
    assert len({json.dumps([r["system"], r["tools"]], sort_keys=True) for r in turns}) == 1


def test_quit_writes_nothing(courses):
    root, shared = courses
    before = _snapshot(root / "courses")
    accepted, session, _, out = _run(shared, ["q"])
    assert not accepted and session.proposal is not None
    assert "Nothing was written" in out
    assert _snapshot(root / "courses") == before


def test_edit_revalidates_until_valid(courses):
    root, shared = courses
    edits = iter(["es.a1.not_a_point", "fine"])

    def editor(path: Path):
        data = yaml.safe_load(path.read_text())
        if next(edits) == "es.a1.not_a_point":
            data["known_grammar"].append("es.a1.not_a_point")
        else:
            data["known_grammar"] = ORDER[:3]
            data["lesson"]["pause_multiplier"] = 2.0
        path.write_text(yaml.safe_dump(data, allow_unicode=True))

    accepted, session, _, out = _run(shared, ["e", "e", "a"], editor=editor)
    assert accepted
    assert "isn't valid" in out and "Edited proposal is valid." in out
    assert len(session.edits) == 1 and session.edits[0]["after"]["lesson"]["pause_multiplier"] == 2
    cfg = course_config(shared, "intake-test")
    assert cfg.lesson.pause_multiplier == 2.0
    assert LearnerState(cfg.state.path).known_grammar("es") == set(ORDER[:3])
    log = json.loads(next((root / "courses" / "intake-test" / "intake").glob("*.json")).read_text())
    assert log["edits"] and log["proposal"]["known_grammar"] == ORDER[:3]


def test_listen_probes_are_graded_by_the_model_and_logged(courses):
    _, shared = courses
    accepted, session, model, _ = _run(shared, ["q"], listen=True)
    assert session.probes and all(p.graded_by == "model" for p in session.probes)
    assert all(p.note == "scripted" for p in session.probes)
    assert session.placement.frontier() == FRONTIER
    graded = [prompt for name, prompt in model.calls if "Grade P" in prompt]
    assert len(graded) == len(session.probes)


def test_reprobe_resumes_with_more_budget(courses):
    _, shared = courses
    accepted, session, model, out = _run(shared, ["r", "check ser vs estar", "q"])
    assert session.limits.max_probes == 13
    assert any(m.role == "operator" and "ser vs estar" in m.text for m in session.messages)
    assert len(session.proposals) == 2


def test_invalid_proposal_is_sent_back_for_a_fix(courses):
    _, shared = courses
    accepted, session, model, _ = _run(shared, ["q"], bad_first=True)
    assert session.proposal is not None
    assert [n for n, _ in model.calls].count("course_proposal") == 2


def test_budget_forces_a_proposal(courses):
    model = ScriptedModel()
    session = IntakeSession(
        lang="es", backend=model, model="fake", limits=Limits(max_turns=4, max_probes=2)
    )
    turn = session.start()
    while not turn.done:
        turn = session.reply("no sé" if session.pending else "hello")
    assert len(session.probes) <= 2 and session.turns_used <= 4
    assert session.proposal is not None


def test_session_round_trips_through_a_dict(courses):
    model = ScriptedModel()
    session = IntakeSession(lang="es", backend=model, model="fake")
    session.start()
    session.reply("hi")
    session.reply("hi")
    session.reply("no sé")
    again = IntakeSession.from_dict(json.loads(json.dumps(session.to_dict())), model)
    assert again.placement.results == session.placement.results
    assert again.pending is not None and again.pending.n == session.pending.n


def test_new_spanish_course_uses_the_templates_lesson_section(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    plan = plan_setup({}, "new-es", "es", Proposal.validate_for(_proposal(), "es"))
    text = plan.new_text
    assert "# [lesson]" not in text and text.count("\n[lesson]\n") == 1
    assert "pause_multiplier = 1.6\n" in text and "# pause_multiplier" not in text
    assert "lessons_per_week" not in text  # pacing "heard" doesn't use it


def test_new_course_diff_and_storage(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = tmp_path / "store"
    shared = {"courses_dir": "courses", "storage": {"url": str(store)}}
    plan = plan_setup(
        shared,
        "brand-new",
        "zh",
        Proposal.validate_for(
            _proposal(known_grammar=["zh.a1.greetings"], known_words=["你好"], dialect="zh-CN"),
            "zh",
        ),
    )
    assert plan.old_text is None and plan.diff().startswith("--- /dev/null")
    assert plan.commands()[0] == "corvo course add brand-new --lang zh"
    assert not (tmp_path / "courses").exists() and not store.exists()
    Config.model_validate(tomllib.loads(plan.new_text))

    from corvo.intake.setup import apply_setup

    applied = apply_setup(shared, plan, {"usage": []})
    assert applied.log_key == f"courses/brand-new/intake/{plan.stamp}.json"
    assert (store / applied.log_key).exists()
    assert (store / "courses/brand-new/state.db").exists()  # state went through storage


def test_cli_intake_runs_with_no_audio(courses, monkeypatch):
    root, _ = courses
    (root / "corvo.toml").write_text('courses_dir = "courses"\n')
    monkeypatch.setattr("corvo.llm.make_backend", lambda cfg: ScriptedModel())
    answers = ["hi", "hi"] + ["no sé"] * 12 + ["q"]
    result = CliRunner().invoke(
        app, ["intake", "--course", "intake-test", "--no-audio"], input="\n".join(answers) + "\n"
    )
    assert result.exit_code == 0, result.output
    assert "Say in Spanish" in result.output and "Nothing was written" in result.output
    assert "LLM:" in result.output and "call(s)" in result.output


def test_the_app_intake_sends_an_early_proposal_back_for_listen_probes():
    """In the app, proposing before two listen probes is a fix-this; a model that
    listens is used as is (nothing injected)."""

    class Eager(ScriptedModel):
        def __init__(self):
            super().__init__(listen=False)
            self.fixes: list[str] = []

        def call(self, **kw):
            turns = kw["turns"]
            if kw["name"] == "course_proposal":
                return super().call(**kw)
            if len(turns) > 1:  # sent back: give the listen probe it asks for
                self.fixes.append(turns[-1][1])
                out = super().call(**{**kw, "turns": turns[:1]})
                if out["action"] != "probe":
                    pid = re.search(r"Suggested next probes.*?\n- (\S+)", turns[0][1], re.S).group(
                        1
                    )
                    out = {
                        **out,
                        "action": "probe",
                        "probe": {"point_id": pid, "kind": "say_it", "text": "x", "english": "x"},
                    }
                out["probe"] = {**out["probe"], "kind": "listen"}
                return out
            out = super().call(**kw)
            return (
                {**out, "action": "propose", "probe": None}
                if "Probes:" in turns[0][1] or out["action"] == "probe"
                else out
            )

    model = Eager()
    s = IntakeSession(lang="es", backend=model, model="fake", app=True)
    turn = s.start()
    while not turn.done:
        turn = s.reply("my best guess" if turn.probe else "travel")
    listens = [p for p in s.probes if p.kind == "listen"]
    assert len(listens) == 2 and not any(p.injected for p in listens)
    assert model.fixes and all("Listen probes:" in f for f in model.fixes)
    # The terminal intake (Alex sits with the learner) doesn't require them.
    t = IntakeSession(lang="es", backend=ScriptedModel(), model="fake")
    assert t.min_listen == 0 and t.listens_needed == 0
