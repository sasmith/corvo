"""The intake conversation: a turn loop that knows nothing about terminals.

`IntakeSession` holds the transcript, the probes and the placement search, and asks
the model for one `AgentReply` per learner reply. A front end (the terminal UI in
terminal.py; later a Lambda behind a page chat) shows each `AgentTurn` and passes
the learner's answer back with `reply()`. Everything is plain data, so a session
can be saved with `to_dict()` and restored with `from_dict()` between requests.

Budget: at most `max_turns` learner replies and `max_probes` probes; then the model
must propose. The proposal is a separate call with the `Proposal` schema.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from ..langs import get_language
from ..llm import Backend, Turn
from ..syllabus import load_syllabus
from .grading import Grade, Verdict, grade_open, grade_target
from .placement import Placement
from .proposal import Proposal, proposal_schema

ProbeKind = Literal["listen", "say_it", "respond"]

TURN_TOOL = "intake_turn"
PROPOSAL_TOOL = "course_proposal"


# -- what the model returns --------------------------------------------------------


class ProbeSpec(BaseModel):
    point_id: str = Field(description="The syllabus id this probe tests.")
    kind: ProbeKind
    text: str = Field(
        description="Target language. listen: the sentence played to the learner. say_it: the "
        "expected translation. respond: the question asked."
    )
    english: str = Field(
        description="listen: what the sentence means. say_it: the English sentence the learner "
        "translates. respond: what the question means."
    )
    accept: list[str] = Field(
        default_factory=list,
        description="say_it only: other correct target-language translations.",
    )


class GradeSpec(BaseModel):
    verdict: Verdict
    note: str = Field(description="A few words on why, for the log.")


class AgentReply(BaseModel):
    grade: GradeSpec | None = Field(
        None, description="Required when the prompt asks you to grade an answer; else null."
    )
    message: str = Field(
        description="What to say to the learner, in English. For a probe, only the framing "
        "('Listen and tell me what it means.'): never the target-language text or the answer."
    )
    action: Literal["ask", "probe", "propose"]
    probe: ProbeSpec | None = Field(None, description="Required when action is 'probe'.")


# -- what the session records --------------------------------------------------------


class Probe(BaseModel):
    n: int
    point_id: str
    level: str
    kind: ProbeKind
    text: str
    english: str
    accept: list[str] = Field(default_factory=list)
    answer: str | None = None
    verdict: Verdict | None = None
    graded_by: str = ""  # "exact", "1 typo", "pinyin", "don't know", "model"
    note: str = ""
    revealed: bool = False  # the learner asked to see a listen/respond text

    def expected(self) -> list[str]:
        return [self.text, *self.accept]


class Message(BaseModel):
    role: Literal["agent", "learner", "operator"]
    text: str
    probe: int | None = None  # the probe this message asks, or answers
    at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))


class AgentTurn(BaseModel):
    """One thing to show the learner: a message, maybe a probe, or the end of the talk."""

    message: str
    probe: Probe | None = None
    done: bool = False  # the conversation is over; `session.proposal` is set


class Limits(BaseModel):
    max_turns: int = 20
    max_probes: int = 10


class IntakeError(RuntimeError):
    pass


# -- prompts -------------------------------------------------------------------------


APP_NOTE = (
    "The learner is on their own, in the app on their phone, typing or using the\n"
    "keyboard's dictation (which may garble a word or two: don't hold that against\n"
    "them). Keep every message to a sentence or two."
)
WITH_ALEX = "Alex, who runs the course, may be sitting with\nthe learner and reading along."


def system_prompt(lang: str, learner: str, app: bool = False) -> str:
    lng = get_language(lang)
    syl = load_syllabus(lang)
    points = "\n".join(
        f"{n:>3}. {p.id} [{p.band or p.level}] {p.title}" for n, p in enumerate(syl.points)
    )
    pinyin_note = (
        " (in characters; typed pinyin is matched automatically)" if lng.has_pinyin else ""
    )
    who = APP_NOTE if app else WITH_ALEX
    return f"""\
You run a short intake for {learner}, who is about to start audio {lng.name} lessons.
The lessons are generated podcasts for listening while driving, walking or running: a
dialog built up line by line for the learner to repeat out loud, then substitution
and translation drills, then review. {who} Be warm, plain and brief: one or two questions per
message, no lists, no lecturing.

Part 1, in English (about 3-5 messages): find out their goals; past study (how much,
how long ago, how: classes, apps, family, living abroad); situations they care about
(travel, family, work, hobbies); how they'll listen (driving, walking, running, at
home); and how much English help they want in the audio (translations of each line,
"the word for X is ..." introductions, spoken instructions), and whether they'd like
more time to answer.

Part 2, in {lng.name}: probes to place them in the syllabus below (teaching order;
each point assumes the earlier ones). The engine runs a binary search over this
order and suggests which point to probe next, the first suggestion being the search
midpoint. Use it unless you have a reason (an answer that suggests a gap nearby, or
a clear beginner who should start at the first suggestion that's lowest). Build each
probe from that point's examples (you may vary the words, keep the grammar), short:
at most 8 words at A1, 12 at A2-B1. Kinds:
- listen: they hear `text` and say in English what it means; `english` = the meaning.
- say_it: they say `english` in {lng.name}; `text` = the expected translation, and
  `accept` = other correct translations{pinyin_note}.
- respond: they hear the question `text` and answer it in {lng.name}.
Start with listen for anyone unsure; mix kinds once they're doing well. Never show
or hint at the answer. After an answer say a word ("Got it", "No problem, that one's
later") and move on; don't correct or teach. If they've never studied at all, one or
two probes at the very start are enough. Don't apologize for difficulty repeatedly.

When the prompt asks you to grade an answer, set `grade`: correct (understood or
produced the point; small slips in other words are fine), partial (gist right but
the point itself wrong or missing), wrong. Grade only the answer you're asked about.

Choose `action`: ask (an English question), probe (with `probe` set), or propose
(you have enough: end with a short closing message; a course proposal follows).

Syllabus ({lng.name}, {len(syl.points)} points, index. id [level] title):
{points}
"""


def proposal_system(lang: str, learner: str, app: bool = False) -> str:
    lng = get_language(lang)
    who = (
        "The learner sees it as a form and can adjust it before starting; write the\n"
        'summary and rationale to them ("you"), plainly.'
        if app
        else "Alex reviews it before anything is saved."
    )
    why = (
        "2-4 short sentences to the learner: what they know, where lessons start\n"
        "  and why, quoting a phrase or two they got or missed; no probe numbers."
        if app
        else "a few sentences citing probes by number (P1, P2, ...) and what they said."
    )
    return f"""\
You turn an intake conversation into a course setup for {learner}'s audio {lng.name}
lessons. {who}

- known_grammar: syllabus ids they already know. Start from the engine's placement
  (points before the frontier, minus points probed wrong) and adjust with what they
  said; gaps are fine. Beginners: [] or only greetings-level points they showed.
  Be a little conservative: re-teaching a known point costs one lesson, skipping an
  unknown one confuses every lesson after it.
- known_words: up to about 60 common {lng.name} words (dictionary forms) they very
  likely know, from the probes and their background ([] for a true beginner).
- queue: 2-5 situations from what they care about, most wanted first, 1-3 lessons each.
- dialect: the variety to aim for (the syllabus default is {load_syllabus(lang).dialect}),
  and voice_notes: anything about voices or accents they mentioned.
- lesson: line_translations / introduce_new_words / guideposts on for beginners and
  anyone who wants English help, off for confident learners; pause_multiplier 1.0
  normally, 1.3 when running or driving, 1.5-1.8 for beginners or anyone wanting time.
- schedule: pacing "heard" (a new lesson once they mark earlier ones Listened) unless
  they want a fixed rhythm ("time", with lessons_per_week); buffer 1-3.
- review: new_per_day (flashcards; 5-10 for a casual beginner, 20 typical) and
  new_cards_from "listened" (cards after listening) or "published" (study first).
- rationale: {why}
"""


def _probe_line(p: Probe) -> str:
    kind = {"listen": "listen", "say_it": "say it", "respond": "respond"}[p.kind]
    shown = f"{p.text!r} ({p.english})"
    answer = "(waiting)" if p.answer is None else repr(p.answer)
    verdict = (
        f" -> {p.verdict} [{p.graded_by}{': ' + p.note if p.note else ''}]" if p.verdict else ""
    )
    seen = " (asked to see the text)" if p.revealed else ""
    return f"P{p.n} {p.point_id} {kind}: {shown}; answer {answer}{seen}{verdict}"


class IntakeSession:
    def __init__(
        self,
        *,
        lang: str,
        backend: Backend,
        model: str,
        learner: str = "the learner",
        limits: Limits | None = None,
        background: str = "",
        max_tokens: int = 4000,
        app: bool = False,
    ) -> None:
        self.lang = lang
        self.app = app  # the learner is alone in the web app (intake/web.py), not with Alex
        # Make the proposal as soon as the talk ends. The web app turns this off so the
        # proposal is a request of its own (each request is one Lambda call).
        self.auto_propose = True
        self.backend = backend
        self.model = model
        self.learner = learner
        self.limits = limits or Limits()
        self.background = background  # e.g. what the course already has
        self.max_tokens = max_tokens
        self.syllabus = load_syllabus(lang)
        self.placement = Placement.for_syllabus(self.syllabus)
        self.messages: list[Message] = []
        self.probes: list[Probe] = []
        self.proposal: Proposal | None = None
        self.proposals: list[dict[str, Any]] = []  # every proposal made, in order
        self.edits: list[dict[str, Any]] = []
        self.started_at = datetime.now(UTC).isoformat(timespec="seconds")
        self.done = False

    # -- counters ------------------------------------------------------------------

    @property
    def turns_used(self) -> int:
        return sum(m.role == "learner" for m in self.messages)

    @property
    def pending(self) -> Probe | None:
        """The probe waiting for an answer, if any."""
        return self.probes[-1] if self.probes and self.probes[-1].answer is None else None

    # -- the loop ------------------------------------------------------------------

    def start(self) -> AgentTurn:
        if self.messages:
            raise IntakeError("already started")
        return self._next(None)

    def reply(self, text: str) -> AgentTurn:
        """The learner's answer to the last turn; returns the next one."""
        if self.done:
            raise IntakeError("the conversation is over; resume() to ask more")
        text = text.strip()
        probe = self.pending
        self.messages.append(Message(role="learner", text=text, probe=probe.n if probe else None))
        to_grade = None
        if probe:
            probe.answer = text
            g = self._grade(probe)
            if g:
                self._settle(probe, g)
            else:
                to_grade = probe
        return self._next(to_grade)

    def reveal(self) -> str | None:
        """The learner asked to see the pending probe's text (logged)."""
        probe = self.pending
        if probe and probe.kind != "say_it":
            probe.revealed = True
            return probe.text
        return None

    def finish(self) -> Proposal:
        """End the conversation now (e.g. Alex typed /propose) and make the proposal."""
        probe = self.pending
        if probe:  # an unanswered probe tells us nothing
            self.probes.pop()
        self.done = True
        return self.propose()

    def resume(self, note: str = "") -> AgentTurn:
        """Back to the conversation after a proposal (re-probe), with a little more budget."""
        self.done = False
        self.limits = Limits(
            max_turns=max(self.limits.max_turns, self.turns_used) + 6,
            max_probes=max(self.limits.max_probes, len(self.probes)) + 3,
        )
        text = "Alex wants to keep going before deciding" + (f": {note}" if note else ".")
        self.messages.append(Message(role="operator", text=text))
        return self._next(None)

    def edit(self, data: Any) -> Proposal:
        """Replace the proposal with an edited one (validated; raises ValidationError)."""
        before = self.proposal.model_dump() if self.proposal else None
        proposal = Proposal.validate_for(data, self.lang)
        self.edits.append(
            {
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "before": before,
                "after": proposal.model_dump(),
            }
        )
        self.proposal = proposal
        return proposal

    # -- internals -------------------------------------------------------------------

    def _grade(self, probe: Probe) -> Grade | None:
        if probe.kind == "say_it":
            return grade_target(self.lang, probe.answer or "", probe.expected())
        return grade_open(probe.answer or "")

    def _settle(self, probe: Probe, g: Grade, note: str = "") -> None:
        probe.verdict, probe.graded_by, probe.note = g.verdict, g.how, note
        self.placement.record(probe.point_id, g.verdict)

    def _state_prompt(self, to_grade: Probe | None, final: bool, suggest: bool = True) -> str:
        lng = get_language(self.lang)
        turns_left = self.limits.max_turns - self.turns_used
        probes_left = self.limits.max_probes - len(self.probes)
        lines = [f"Learner: {self.learner}. Language: {lng.name}."]
        if self.background:
            lines.append(f"Course so far: {self.background}")
        lines.append(f"Learner replies left: {turns_left}. Probes left: {max(probes_left, 0)}.")
        lines += ["", "Conversation so far:"]
        if not self.messages:
            lines.append("(nothing yet: open with a short hello and your first question)")
        for m in self.messages:
            who = {"agent": "You", "learner": "Learner", "operator": "Alex"}[m.role]
            tag = f" [P{m.probe}]" if m.probe else ""
            lines.append(f"{who}{tag}: {m.text}")
        if self.probes:
            lines += ["", "Probes:"] + [_probe_line(p) for p in self.probes]
        lines += ["", self._placement_text(suggest)]
        if to_grade:
            expected = (
                f"expected {to_grade.expected()}"
                if to_grade.kind == "say_it"
                else f"meaning {to_grade.english!r}"
            )
            lines += [
                "",
                f"Grade P{to_grade.n} ({to_grade.kind}, {to_grade.point_id}): {expected}; "
                f"the learner answered {to_grade.answer!r}. Set `grade`.",
            ]
        if not suggest:
            pass
        elif final:
            lines += ["", "No budget left: give a short closing message and set action to propose."]
        elif probes_left <= 0:
            lines += ["", "No probes left: ask a last question or propose."]
        return "\n".join(lines)

    def _placement_text(self, suggest: bool = True) -> str:
        p = self.placement
        if not p.results:
            head = "Placement: no probes yet."
        else:
            b = p.frontier()
            edge = self.syllabus.points[b].id if b < p.n else "(end of syllabus)"
            state = "pinned" if p.converged() else "still searching"
            head = f"Placement: frontier at index {b}, {edge} ({state})."
        if not suggest:
            return head
        out = [head, "Suggested next probes (first is best):"]
        for pid in p.suggestions():
            pt = self.syllabus.get(pid)
            out.append(
                f"- {pid} [{pt.band or pt.level}] {pt.title}: {pt.description.strip()} "
                f"Examples: {json.dumps(pt.examples, ensure_ascii=False)}"
            )
        return "\n".join(out)

    def _call(self, system: str, name: str, schema: dict[str, Any], turns: list[Turn]) -> dict:
        return self.backend.call(
            model=self.model,
            system=system,
            name=name,
            schema=schema,
            turns=turns,
            max_tokens=self.max_tokens,
        )

    def _ask_model(self, to_grade: Probe | None, final: bool) -> AgentReply:
        turns: list[Turn] = [("user", self._state_prompt(to_grade, final))]
        system = system_prompt(self.lang, self.learner, self.app)
        schema = AgentReply.model_json_schema()
        problem = ""
        for _ in range(3):
            raw = self._call(system, TURN_TOOL, schema, turns)
            try:
                reply = AgentReply.model_validate(raw)
            except ValidationError as e:
                problem = str(e)
            else:
                problem = self._check(reply, to_grade)
                if not problem:
                    return reply
            turns += [("assistant", raw), ("user", f"Fix this and answer again: {problem}")]
        raise IntakeError(f"the model's turn was invalid three times: {problem}")

    def _check(self, reply: AgentReply, to_grade: Probe | None) -> str:
        if to_grade and reply.grade is None:
            return f"`grade` is required: grade P{to_grade.n}."
        if reply.action == "probe":
            if reply.probe is None:
                return "action is probe but `probe` is null."
            if reply.probe.point_id not in self.syllabus:
                return f"{reply.probe.point_id!r} is not a syllabus id."
            if not reply.probe.text.strip() or not reply.probe.english.strip():
                return "a probe needs both `text` and `english`."
        return ""

    def _next(self, to_grade: Probe | None) -> AgentTurn:
        final = self.turns_used >= self.limits.max_turns
        reply = self._ask_model(to_grade, final)
        if to_grade:
            assert reply.grade is not None
            self._settle(to_grade, Grade(reply.grade.verdict, "model"), reply.grade.note)
        out_of_probes = len(self.probes) >= self.limits.max_probes
        if final or reply.action == "propose" or (reply.action == "probe" and out_of_probes):
            self.messages.append(Message(role="agent", text=reply.message))
            self.done = True
            if self.auto_propose:
                self.propose()
            return AgentTurn(message=reply.message, done=True)
        probe = None
        if reply.action == "probe":
            assert reply.probe is not None
            spec = reply.probe
            point = self.syllabus.get(spec.point_id)
            probe = Probe(
                n=len(self.probes) + 1,
                point_id=spec.point_id,
                level=point.band or point.level,
                kind=spec.kind,
                text=spec.text.strip(),
                english=spec.english.strip(),
                accept=spec.accept if spec.kind == "say_it" else [],
            )
            self.probes.append(probe)
        self.messages.append(
            Message(role="agent", text=reply.message, probe=probe.n if probe else None)
        )
        return AgentTurn(message=reply.message, probe=probe)

    def propose(self) -> Proposal:
        """Ask the model for the course proposal (validated, with two retries)."""
        p = self.placement
        known = p.likely_known() if p.results else []
        prompt = (
            self._state_prompt(None, final=False, suggest=False)
            + "\n\nEngine placement: "
            + (
                f"likely known ({len(known)} points): {', '.join(known) or 'none'}"
                if p.results
                else "no probes were run."
            )
            + "\n\nWrite the course proposal."
        )
        turns: list[Turn] = [("user", prompt)]
        system = proposal_system(self.lang, self.learner, self.app)
        schema = proposal_schema()
        problem = ""
        for _ in range(3):
            raw = self._call(system, PROPOSAL_TOOL, schema, turns)
            try:
                self.proposal = Proposal.validate_for(raw, self.lang)
            except ValidationError as e:
                problem = str(e)
                turns += [("assistant", raw), ("user", f"Fix this and answer again: {problem}")]
                continue
            self.proposals.append(self.proposal.model_dump())
            return self.proposal
        raise IntakeError(f"the proposal was invalid three times: {problem}")

    # -- saving ----------------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "lang": self.lang,
            "learner": self.learner,
            "model": self.model,
            "started_at": self.started_at,
            "limits": self.limits.model_dump(),
            "background": self.background,
            "app": self.app,
            "messages": [m.model_dump() for m in self.messages],
            "probes": [p.model_dump() for p in self.probes],
            "placement": {
                "frontier": self.placement.frontier() if self.placement.results else None,
                "likely_known": self.placement.likely_known() if self.placement.results else [],
            },
            "proposals": self.proposals,
            "proposal": self.proposal.model_dump() if self.proposal else None,
            "edits": self.edits,
            "done": self.done,
            "usage": list(getattr(self.backend, "usage", [])),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], backend: Backend) -> IntakeSession:
        s = cls(
            lang=data["lang"],
            backend=backend,
            model=data["model"],
            learner=data["learner"],
            limits=Limits(**data["limits"]),
            background=data.get("background", ""),
            app=bool(data.get("app")),
        )
        s.started_at = data["started_at"]
        s.messages = [Message(**m) for m in data["messages"]]
        s.probes = [Probe(**p) for p in data["probes"]]
        for p in s.probes:
            if p.verdict:
                s.placement.record(p.point_id, p.verdict)
        s.proposals = list(data.get("proposals", []))
        if data.get("proposal"):
            s.proposal = Proposal.validate_for(data["proposal"], s.lang)
        s.edits = list(data.get("edits", []))
        s.done = bool(data.get("done"))
        return s
