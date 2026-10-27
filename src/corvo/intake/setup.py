"""Turning an accepted proposal into a course: course.toml edits, state steps, the log.

`plan_setup` works out everything without writing: the new course.toml text (and
its diff against the current file), the state changes, and the equivalent
commands. `apply_setup` performs them. Only `apply_setup` writes anything.
"""

from __future__ import annotations

import difflib
import json
import re
import secrets
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config import COURSE_FILE, Config, course_config, course_root
from ..courses import course_state, course_toml
from ..langs import get_language
from ..state import LearnerState
from ..storage import download, make_storage
from ..syllabus import load_syllabus
from .proposal import Proposal

NOTE_MARK = "# Intake "


def _toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int | float):
        return repr(v)
    return json.dumps(v, ensure_ascii=False)


def _section_span(lines: list[str], section: str) -> tuple[int, int] | None:
    """(header index, end index) of [section], end exclusive; None if absent."""
    header = re.compile(rf"^\s*\[{re.escape(section)}\]\s*(#.*)?$")
    start = next((i for i, line in enumerate(lines) if header.match(line)), None)
    if start is None:
        return None
    end = next(
        (i for i in range(start + 1, len(lines)) if re.match(r"^\s*\[", lines[i])), len(lines)
    )
    return start, end


def set_keys(text: str, section: str, values: dict[str, Any]) -> str:
    """Set `key = value` lines in [section], keeping comments and everything else.

    An existing `key = ...` line is replaced (its trailing comment kept only if the
    value didn't change); a commented-out `# key = ...` is uncommented in place;
    otherwise the key goes at the end of the section, which is created if missing.
    """
    lines = text.splitlines()
    span = _section_span(lines, section)
    if span is None:
        # A commented-out header (new courses have "# [lesson]") becomes the section.
        commented = re.compile(rf"^\s*#\s*\[{re.escape(section)}\]\s*$")
        at = next((i for i, line in enumerate(lines) if commented.match(line)), None)
        if at is not None:
            lines[at] = f"[{section}]"
            span = _section_span(lines, section)
    if span is None:
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ["", f"[{section}]"]
        span = (len(lines) - 1, len(lines))
    start, end = span
    for key, value in values.items():
        new = f"{key} = {_toml_value(value)}"
        active = re.compile(rf"^\s*{re.escape(key)}\s*=")
        commented = re.compile(rf"^\s*#\s*{re.escape(key)}\s*=")
        hit = next((i for i in range(start + 1, end) if active.match(lines[i])), None)
        if hit is not None:
            try:
                old = tomllib.loads(lines[hit]).get(key)
            except tomllib.TOMLDecodeError:
                old = None
            numbers = all(
                isinstance(v, int | float) and not isinstance(v, bool) for v in (old, value)
            )
            if (old == value and type(old) is type(value)) or (numbers and old == value):
                continue
            lines[hit] = new
            continue
        hit = next((i for i in range(start + 1, end) if commented.match(lines[i])), None)
        if hit is not None:
            lines[hit] = new
            continue
        # After the section's last key line, so comments heading the next section stay put.
        last = end - 1
        while last > start and (not lines[last].strip() or lines[last].lstrip().startswith("#")):
            last -= 1
        lines.insert(last + 1, new)
        end += 1
    return "\n".join(lines) + "\n"


def set_note(text: str, note_lines: list[str]) -> str:
    """Replace the intake note (comment lines starting '# Intake ' and their
    continuation lines '#   ') with `note_lines`, placed before the first key."""
    lines = text.splitlines()
    out: list[str] = []
    skipping = False
    for line in lines:
        if line.startswith(NOTE_MARK):
            skipping = True
            continue
        if skipping and line.startswith("#   "):
            continue
        skipping = False
        out.append(line)
    first_key = next(
        (i for i, line in enumerate(out) if line.strip() and not line.startswith("#")), len(out)
    )
    out[first_key:first_key] = note_lines
    return "\n".join(out) + "\n"


def _note(proposal: Proposal, stamp: str) -> list[str]:
    def wrap(label: str, text: str) -> list[str]:
        words, rows, row = text.split(), [], label
        for w in words:
            if len(row) + len(w) + 1 > 88:
                rows.append(row)
                row = "#  "
            row += " " + w
        return [*rows, row]

    head = f"{NOTE_MARK}{stamp} (intake/{stamp}.json): dialect {proposal.dialect}."
    out = [head]
    if proposal.voice_notes.strip():
        out += wrap("#   Voices:", proposal.voice_notes.strip())
    return out


@dataclass
class SetupPlan:
    course: str
    lang: str
    course_file: Path
    old_text: str | None  # None: the course is new
    new_text: str
    grammar: list[str]  # ids not already known
    words: list[str]  # words not already known
    queue: list[tuple[str, int]]  # (situation, lessons) not already queued
    stamp: str
    notes: list[str] = field(default_factory=list)

    def diff(self) -> str:
        old = (self.old_text or "").splitlines(keepends=True)
        new = self.new_text.splitlines(keepends=True)
        name = str(self.course_file)
        return "".join(
            difflib.unified_diff(old, new, "/dev/null" if self.old_text is None else name, name)
        )

    def commands(self) -> list[str]:
        c = f"corvo --course {self.course}"
        out = []
        if self.old_text is None:
            out.append(f"corvo course add {self.course} --lang {self.lang}")
        if self.grammar:
            order = [p.id for p in load_syllabus(self.lang).points]
            if self.grammar == order[: len(self.grammar)]:
                out.append(f"{c} state assume --through {self.grammar[-1]}")
            else:
                out.append(f"{c} state assume --ids {','.join(self.grammar)}")
        if self.words:
            out.append(f"{c} state assume --words '{','.join(self.words)}'")
        for situation, lessons in self.queue:
            out.append(
                f"{c} queue add {json.dumps(situation, ensure_ascii=False)} --lessons {lessons}"
            )
        return out


def existing_state(cfg: Config) -> tuple[set[str], set[str], set[str], int]:
    """Known grammar, known words (lowercase), queued situations and the number of
    lessons already in the course. Read-only: with storage, the durable state.db is
    read from a temporary copy (course_state would upload it back afterward)."""
    import tempfile

    def read(path: Path) -> tuple[set[str], set[str], set[str], int]:
        st = LearnerState(path)
        return (
            st.known_grammar(cfg.lang),
            {w.lower() for w in st.known_words(cfg.lang)},
            {e.text for e in st.queue(cfg.lang) if e.kind == "situation"},
            len(st.lessons(cfg.lang)),
        )

    empty: tuple[set[str], set[str], set[str], int] = (set(), set(), set(), 0)
    store = make_storage(cfg.storage)
    if store:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "state.db"
            if download(store, cfg.storage_key("state.db"), copy):
                return read(copy)
            return empty
    local = cfg.state.path.expanduser()
    return read(local) if local.exists() else empty


def plan_setup(
    shared: dict[str, Any],
    course: str,
    lang: str,
    proposal: Proposal,
    stamp: str | None = None,
    template: str | None = None,
) -> SetupPlan:
    """Everything accepting `proposal` would do. Reads the course (and its state, via
    storage if configured) but writes nothing. A new course starts from `template`
    (a course.toml; default: courses.course_toml with a random feed prefix)."""
    courses_dir = Path(shared.get("courses_dir", "courses"))
    path = course_root(courses_dir, course) / COURSE_FILE
    stamp = stamp or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    notes = []
    if path.exists():
        old: str | None = path.read_text(encoding="utf-8")
        cfg = course_config(shared, course)
        if cfg.lang != lang:
            raise ValueError(f"course {course} is {cfg.lang!r}, not {lang!r}")
        known_grammar, known_words, queued, _ = existing_state(cfg)
        text = old
    else:
        old = None
        known_grammar, known_words, queued = set(), set(), set()
        title = f"Corvo: {get_language(lang).name} ({course})"
        text = template or course_toml(lang, title, secrets.token_urlsafe(16))
        notes.append(f"New course: {path} will be created.")

    assert text is not None
    text = set_note(text, _note(proposal, stamp))
    text = set_keys(text, "lesson", proposal.lesson.model_dump())
    schedule = proposal.schedule.model_dump()
    if proposal.schedule.pacing == "heard":
        schedule.pop("lessons_per_week")  # only used by time pacing
    text = set_keys(text, "schedule", schedule)
    text = set_keys(text, "review", proposal.review.model_dump())
    Config.model_validate(tomllib.loads(text))  # the result must still be a valid config

    if not tomllib.loads(text).get("schedule", {}).get("enabled"):
        notes.append(
            "The schedule stays off: set [schedule] enabled = true (and deploy) to start "
            "scheduled lessons."
        )
    return SetupPlan(
        course=course,
        lang=lang,
        course_file=path,
        old_text=old,
        new_text=text,
        grammar=[g for g in proposal.known_grammar if g not in known_grammar],
        words=[w for w in proposal.known_words if w.lower() not in known_words],
        queue=[(q.situation, q.lessons) for q in proposal.queue if q.situation not in queued],
        stamp=stamp,
        notes=notes,
    )


@dataclass
class Applied:
    course_file: Path
    log_file: Path
    log_key: str | None  # where the log went in durable storage, if configured
    grammar_added: int
    words_added: int
    queued: list[int]


def apply_setup(
    shared: dict[str, Any],
    plan: SetupPlan,
    record: dict[str, Any],
    tts_characters: dict[str, int] | None = None,
) -> Applied:
    """Write course.toml, update the course state (through storage when configured),
    save intake/<stamp>.json, and log the intake's LLM and TTS use."""
    from .. import cost

    if plan.old_text is not None and plan.course_file.read_text(encoding="utf-8") != plan.old_text:
        raise RuntimeError(f"{plan.course_file} changed since the proposal was made; run again")
    plan.course_file.parent.mkdir(parents=True, exist_ok=True)
    plan.course_file.write_text(plan.new_text, encoding="utf-8")
    cfg = course_config(shared, plan.course)

    queued: list[int] = []
    with course_state(cfg) as st:  # downloads state.db and cost.jsonl, uploads afterward
        g = st.assume_grammar(plan.lang, plan.grammar) if plan.grammar else 0
        w = st.assume_words(plan.lang, plan.words) if plan.words else 0
        for situation, lessons in plan.queue:
            queued.append(st.queue_add(plan.lang, "situation", situation, lessons))
        cost.log_llm(cfg, "intake", record.get("usage", []))
        if tts_characters:
            cost.log_tts(cfg, "intake", tts_characters)

    record = {
        **record,
        "course": plan.course,
        "accepted_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "applied": {
            "course_toml_diff": plan.diff(),
            "commands": plan.commands(),
            "grammar_added": g,
            "words_added": w,
            "queue_entries": queued,
        },
    }
    log_file = plan.course_file.parent / "intake" / f"{plan.stamp}.json"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(record, ensure_ascii=False, indent=1)
    log_file.write_text(data + "\n", encoding="utf-8")
    store = make_storage(cfg.storage)
    key = None
    if store:
        key = cfg.storage_key("intake", f"{plan.stamp}.json")
        store.put(key, (data + "\n").encode("utf-8"))
    return Applied(plan.course_file, log_file, key, g, w, queued)
