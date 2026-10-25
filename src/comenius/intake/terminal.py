"""The intake in a terminal: chat, review the proposal, then accept, edit, re-probe or quit.

Everything the learner sees goes through `say`, and everything typed comes from
`ask`, so tests (and other front ends) can drive it. Nothing is written until the
proposal is accepted.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from ..langs import get_language
from ..syllabus import load_syllabus
from .engine import AgentTurn, IntakeSession, Probe
from .proposal import Proposal
from .setup import Applied, SetupPlan, apply_setup, plan_setup

HELP = (
    "Type answers and press Enter (dictation works too). Commands: /replay (hear it again), "
    "/show (see the text), /propose (stop and propose now), /quit."
)


def open_in_editor(path: Path) -> None:
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    subprocess.run([*shlex.split(editor), str(path)], check=False)


class TerminalIntake:
    def __init__(
        self,
        session: IntakeSession,
        *,
        shared: dict[str, Any],
        course: str,
        audio: Any | None = None,  # ProbeAudio, or None to show text instead
        ask: Callable[[str], str] = input,
        say: Callable[[str], None] = print,
        editor: Callable[[Path], None] = open_in_editor,
    ) -> None:
        self.session = session
        self.shared = shared
        self.course = course
        self.audio = audio
        self.ask = ask
        self.say = say
        self.editor = editor
        self.lng = get_language(session.lang)
        self.applied: Applied | None = None

    # -- conversation --------------------------------------------------------------

    def _read(self, prompt: str) -> str | None:
        try:
            return self.ask(prompt)
        except EOFError:
            return None

    def _present(self, turn: AgentTurn) -> None:
        self.say(f"\n{turn.message}")
        p = turn.probe
        if p is None:
            return
        if p.kind == "say_it":
            self.say(f'  [P{p.n}] Say in {self.lng.name}: "{p.english}"')
            return
        what = "Listen" if p.kind == "listen" else f"Answer in {self.lng.name}"
        if self.audio is None:
            self.say(f"  [P{p.n}] {what}: {p.text}")
            return
        self.say(f"  [P{p.n}] {what} (playing; /replay, /show)")
        self._play(p)

    def _play(self, p: Probe) -> None:
        try:
            self.audio.play(p.text)  # type: ignore[union-attr]
        except Exception as e:  # a TTS failure shouldn't end the intake
            self.say(f"  (audio failed: {e}; the text is: {p.text})")
            p.revealed = True

    def converse(self, turn: AgentTurn) -> bool:
        """Run the chat until a proposal exists. False if Alex quit."""
        self._present(turn)
        while not turn.done:
            text = self._read("> ")
            if text is None or text.strip() == "/quit":
                return False
            cmd = text.strip()
            if cmd == "/replay":
                p = self.session.pending
                if p and p.kind != "say_it" and self.audio is not None:
                    self._play(p)
                continue
            if cmd == "/show":
                shown = self.session.reveal()
                self.say(f"  {shown}" if shown else "  (nothing to show)")
                continue
            if cmd == "/propose":
                self.say("\nMaking the proposal ...")
                self.session.finish()
                return True
            if cmd.startswith("/"):
                self.say(HELP)
                continue
            turn = self.session.reply(text)
            self._present(turn)
        return True

    # -- review --------------------------------------------------------------------

    def summary(self, proposal: Proposal, plan: SetupPlan) -> str:
        syl = load_syllabus(self.session.lang)
        order = [p.id for p in syl.points]
        known = proposal.known_grammar
        lines = ["", "=" * 72, f"Proposal for {self.session.learner} ({self.course})", "=" * 72]
        lines.append(proposal.summary)
        lines += ["", "Probes:"]
        for p in self.session.probes:
            lines.append(
                f"  P{p.n} {p.kind:<7} {p.point_id:<34} {p.verdict or '-':<8} "
                f"{p.answer!r} [{p.graded_by}]"
            )
        if not self.session.probes:
            lines.append("  (none)")
        if known:
            gaps = [i for i in order[: order.index(known[-1]) + 1] if i not in known]
            lines.append(
                f"\nKnown grammar: {len(known)}/{len(order)} points, through {known[-1]}"
                + (f"; gaps: {', '.join(gaps)}" if gaps else "")
            )
        else:
            lines.append("\nKnown grammar: none (start at the beginning)")
        nxt = syl.next_points(set(known), n=1)
        if nxt:
            lines.append(f"  first new point: {nxt[0].id} ({nxt[0].title})")
        words = proposal.known_words
        lines.append(f"Known words ({len(words)}): {', '.join(words) or 'none'}")
        lines.append("Queue:")
        lines += [f"  - {q.situation} ({q.lessons} lesson(s))" for q in proposal.queue] or [
            "  (none)"
        ]
        lines.append(f"Dialect: {proposal.dialect}. Voices: {proposal.voice_notes or '-'}")
        les, sch, rev = proposal.lesson, proposal.schedule, proposal.review
        lines.append(
            f"[lesson] translations={les.line_translations} new-word intros="
            f"{les.introduce_new_words} guideposts={les.guideposts} pauses x{les.pause_multiplier}"
        )
        lines.append(
            f"[schedule] pacing={sch.pacing} buffer={sch.buffer}"
            + (f" lessons/week={sch.lessons_per_week}" if sch.pacing == "time" else "")
        )
        lines.append(f"[review] new_per_day={rev.new_per_day} new_cards_from={rev.new_cards_from}")
        lines += ["", f"Why: {proposal.rationale}"]
        lines += ["", "--- course.toml diff ---", plan.diff().rstrip() or "(no change)"]
        lines += ["", "--- will run ---", *plan.commands(), *(f"note: {n}" for n in plan.notes)]
        lines.append("--- and save intake/" + f"{plan.stamp}.json in the course directory ---")
        return "\n".join(lines)

    def _edit(self) -> bool:
        """Open the proposal in $EDITOR until it validates or Alex gives up."""
        assert self.session.proposal is not None
        text = yaml.safe_dump(
            self.session.proposal.model_dump(), allow_unicode=True, sort_keys=False, width=88
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "proposal.yaml"
            path.write_text(text, encoding="utf-8")
            while True:
                self.editor(path)
                try:
                    data = yaml.safe_load(path.read_text(encoding="utf-8"))
                    self.session.edit(data)
                    return True
                except (yaml.YAMLError, ValidationError) as e:
                    self.say(f"\nThe edited proposal isn't valid:\n{e}")
                    again = self._read("[e]dit again or [d]iscard the edit? ")
                    if again is None or not again.strip().lower().startswith("e"):
                        return False

    def review(self) -> bool:
        """Show the proposal and act on Alex's choice. True when accepted and applied."""
        while True:
            proposal = self.session.proposal
            assert proposal is not None
            plan = plan_setup(self.shared, self.course, self.session.lang, proposal)
            self.say(self.summary(proposal, plan))
            choice = (self._read("\n[a]ccept, [e]dit, [r]e-probe, or [q]uit? ") or "q").strip()
            c = choice.lower()[:1]
            if c == "a":
                self.applied = apply_setup(
                    self.shared,
                    plan,
                    self.session.to_dict(),
                    self.audio.characters if self.audio is not None else None,
                )
                a = self.applied
                self.say(
                    f"\nWrote {a.course_file}. Marked {a.grammar_added} point(s) and "
                    f"{a.words_added} word(s) as known; queued {len(a.queued)} situation(s)."
                )
                self.say(
                    f"Saved {a.log_file}" + (f" (and {a.log_key} in storage)" if a.log_key else "")
                )
                return True
            if c == "e":
                if self._edit():
                    self.say("Edited proposal is valid.")
                continue
            if c == "r":
                note = self._read("What should it check? (Enter for nothing in particular) ") or ""
                if not self.converse(self.session.resume(note.strip())):
                    self.say("\nQuit. Nothing was written.")
                    return False
                continue
            if c == "q":
                self.say("\nQuit. Nothing was written.")
                return False

    def run(self) -> bool:
        self.say(HELP)
        if not self.converse(self.session.start()):
            self.say("\nQuit. Nothing was written.")
            return False
        return self.review()
