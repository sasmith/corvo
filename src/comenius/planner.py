"""Plan the next lesson from learner state and the syllabus.

The output is an ordinary LessonSpec, the same thing you'd write by hand, so
generation, validation, and rendering don't change.
"""

from __future__ import annotations

import re
from typing import Any

from .config import StateConfig
from .langs import get_language
from .schema import LessonSpec
from .state import LearnerState
from .syllabus import load_syllabus
from .topics import load_topics


def next_lesson_id(state: LearnerState, lang: str) -> str:
    numbers = [
        int(m.group(1))
        for lesson in state.lessons(lang)
        if (m := re.fullmatch(rf"{re.escape(lang)}-(\d+)", lesson.id))
    ]
    return f"{lang}-{max(numbers, default=0) + 1:04d}"


class NothingToPlan(RuntimeError):
    pass


def plan_next(
    state: LearnerState,
    cfg: StateConfig,
    *,
    lang: str,
    topic: str | None = None,
    situation: str = "",
    lesson_id: str | None = None,
    recall: dict[str, Any] | None = None,
) -> LessonSpec:
    """Next lesson spec.

    The topic is `topic` if given, else the first unfinished situation in the queue,
    else the next default topic (data/topics.yaml) not yet used, at or below the level.
    `recall` (recall.load_recall) lets flashcard results move items in or out of review.
    """
    syllabus = load_syllabus(lang)
    known = state.known_grammar(lang)
    grammar = [p.id for p in syllabus.next_points(known, n=cfg.new_grammar_points)]
    point = syllabus.get(grammar[0]) if grammar else syllabus.points[-1]
    level = point.level
    queue = [e for e in state.queue(lang) if not e.complete]

    if topic is None:
        entry = next((e for e in queue if e.kind == "situation"), None)
        if entry is None:
            used = {lsn.topic for lsn in state.lessons(lang)}
            default = load_topics().next_topic(used, level)
            if default is None:
                raise NothingToPlan(
                    'Every default topic has been used; pass --topic or `comenius queue add "..."`.'
                )
            topic = default.situation
        else:
            topic = entry.text
            if entry.total > 1:
                earlier = [lsn.title for lsn in state.lessons(lang) if lsn.topic == topic]
                series = f"Lesson {entry.done + 1} of {entry.total} on this topic."
                if earlier:
                    series += f" Earlier lessons: {'; '.join(earlier)}. Use a different scene."
                situation = f"{situation} {series}".strip()

    known_words = {w.lower() for w in state.known_words(lang)}
    wanted = [
        w for e in queue if e.kind == "words" for w in e.words() if w.lower() not in known_words
    ]
    return LessonSpec(
        id=lesson_id or next_lesson_id(state, lang),
        lang=lang,
        dialect=syllabus.dialect,
        level=f"{level} ({point.band})" if point.band else level,
        vocabulary_note=get_language(lang).vocabulary_note(point.band),
        topic=topic,
        situation=situation,
        grammar_points=grammar,
        required_words=list(dict.fromkeys(wanted))[: cfg.queue_words_per_lesson],
        known_words=state.known_words(lang),
        review=state.due_review_items(lang, cfg.review_items, recall),
    )
