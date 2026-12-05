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


def pick_gender_cues(state: LearnerState, cfg: StateConfig, lang: str) -> list[str]:
    """Up to `gender_cues_per_lesson` nouns from the language's gender-cue pool for the
    next lesson's gender drill: never-drilled ones first, then the longest ago, skipping
    any drilled in the last `gender_cue_gap` lessons; the pool order (alternating
    el/la) rotates with the lesson number so the picks vary. A second pick takes the
    other article when it can."""
    pool = get_language(lang).gender_cue_pool
    if not pool or cfg.gender_cues_per_lesson <= 0:
        return []
    history = state.cue_history(lang)
    upcoming = state.next_seq(lang)

    def noun(cue: str) -> str:
        return cue.split(maxsplit=1)[-1].lower()

    fresh = [
        (history.get(noun(c), 0), (i - upcoming) % len(pool), c)
        for i, c in enumerate(pool)
        if upcoming - history.get(noun(c), -cfg.gender_cue_gap) > cfg.gender_cue_gap
    ]
    ranked = [c for *_, c in sorted(fresh)]
    picked: list[str] = []
    for c in ranked:
        if len(picked) >= cfg.gender_cues_per_lesson:
            break
        if picked and c.split()[0] == picked[-1].split()[0]:
            other = [o for o in ranked if o not in picked and o.split()[0] != c.split()[0]]
            if other:
                c = other[0]
        if c not in picked:
            picked.append(c)
    return picked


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
                    'Every default topic has been used; pass --topic or `corvo queue add "..."`.'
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
    lng = get_language(lang)
    uses = []
    review = state.due_review_items(lang, cfg.review_items, recall)
    if lng.formulas:
        from .formulas import has_variant, plan

        known_lines = [
            i.answer
            for i in state.items(lang, "phrase")
            if recall and (r := recall.get(i.id)) is not None and r.known
        ]
        uses = plan(lang, state.dialogs(lang), known_lines)
        # Audio review asks English -> target, so it only asks for main forms: lines
        # with a variant (aquí está, encantada...) stay on their listening cards. They
        # stay due without advancing, so ask for every due item before trimming.
        review = [
            r
            for r in state.due_review_items(lang, 10_000, recall)
            if not has_variant(uses, r.answer)
        ][: cfg.review_items]
    spec = LessonSpec(
        id=lesson_id or next_lesson_id(state, lang),
        lang=lang,
        dialect=syllabus.dialect,
        level=f"{level} ({point.band})" if point.band else level,
        vocabulary_note=lng.vocabulary_note(point.band),
        topic=topic,
        situation=situation,
        grammar_points=grammar,
        required_words=list(dict.fromkeys(wanted))[: cfg.queue_words_per_lesson],
        known_words=state.known_words(lang),
        review=review,
        formulas=uses,
    )
    if cfg.fsi_drills:
        return _plan_fsi_drills(spec, state, cfg, syllabus, known, recall)
    if spec.gender_drills:
        spec.gender_cues = pick_gender_cues(state, cfg, lang)
    return spec


def _plan_fsi_drills(spec, state, cfg, syllabus, known, recall) -> LessonSpec:
    """The drills chosen from the lesson's grammar point (drills.py), the noun review
    items due, the level shift, and review groups on earlier points."""
    from .drills import is_advanced, pick_noun_items, plan_drills, translation_mix
    from .state import item_id

    lang = spec.lang
    lng = get_language(lang)
    points = [syllabus.get(g) for g in spec.grammar_points] or [syllabus.points[-1]]
    shift = cfg.drill_shift_after if cfg.drill_shift_after is not None else lng.drill_shift_after
    advanced = is_advanced(points[0], shift)
    upcoming = state.next_seq(lang)
    new = cfg.noun_new_per_lesson
    new = cfg.gender_cues_per_lesson if new is None else new
    nouns = pick_noun_items(
        lng,
        state.cue_exposures(lang),
        upcoming,
        unlocked_points=set(known) | set(spec.grammar_points),
        intervals=cfg.noun_review_intervals,
        max_items=cfg.noun_review_max,
        # Tapering: past the shift only due (or forgotten) items come back, no new ones.
        new_items=0 if advanced else new,
        max_active=cfg.noun_active_max,
        recall=recall,
        item_id=lambda noun: item_id(lang, "cue", noun),
    )
    practiced = {
        g: seq for g, seq in state.grammar_practiced(lang).items() if g not in spec.grammar_points
    }
    order = {p.id: i for i, p in enumerate(syllabus.points)}
    groups, review_groups = translation_mix(
        advanced, upcoming, cfg.review_drills_from_lesson, bool(practiced)
    )
    # Least recently practiced first; ties in syllabus order.
    least_recent = sorted(practiced, key=lambda g: (practiced[g], order.get(g, 0)))
    drilled: list[str] = []
    lapsed: set[str] = set()
    if cfg.grammar_recycle_max > 0:
        # Due first: the most overdue points get the review drills, the next ones the
        # review translation groups (a point isn't drilled twice in one lesson); when
        # too few are due, the groups take the least recently practised others.
        picked, lapsed = pick_recycle_points(
            state, cfg, spec, recall, order, cfg.grammar_recycle_max + review_groups
        )
        drilled = picked[: cfg.grammar_recycle_max]
        grouped = picked[cfg.grammar_recycle_max :]
        grouped += [g for g in least_recent if g not in picked][: review_groups - len(grouped)]
    else:
        grouped = least_recent[:review_groups]
    plan = plan_drills(
        points,
        advanced=advanced,
        noun_items=len(nouns),
        standalone_min=cfg.noun_standalone_min,
        per_lesson=cfg.drills_per_lesson,
        recycle=[syllabus.get(g) for g in drilled],
        noun_point=lng.noun_point if lng.noun_point in syllabus else "",
    )
    earlier = drilled + grouped
    planned = spec.model_copy(
        update={
            "drill_plan": plan,
            "noun_items": nouns,
            "gender_drills": 0,
            "measure_word_drills": 0,
            "progressive_drills": 0,
            "gender_cues": [],
            "translation_patterns": groups,
            "review_groups": len(grouped),
            "review_points": earlier,
            "lapsed_points": [g for g in earlier if g in lapsed],
            "taught_points": [
                p.id for p in syllabus.points if p.id in known and p.id not in spec.grammar_points
            ],
        }
    )
    # Points with a list of forms get them dealt to their drill items (forms.py).
    from .forms import plan_forms

    return plan_forms(planned, state.sentences(lang))


def pick_recycle_points(
    state: LearnerState,
    cfg: StateConfig,
    spec: LessonSpec,
    recall: dict[str, Any] | None,
    order: dict[str, int],
    max_points: int,
) -> tuple[list[str], set[str]]:
    """The earlier grammar points the next lesson recycles (recycle.py), due first, and
    which of them are due because their flashcards are being forgotten."""
    from . import recycle

    if max_points <= 0:
        return [], set()
    lang = spec.lang
    upcoming = state.next_seq(lang)
    cards = [c for c in state.grammar_schedule(lang) if c.point in order]  # syllabus points
    lapsed = recycle.struggling_points(state.grammar_lines(lang), recall, cards, upcoming)
    picked = recycle.pick(
        cards,
        upcoming,
        max_points=max_points,
        exclude=spec.grammar_points,
        lapsed=lapsed,
        order=order,
    )
    return picked, lapsed & set(picked)
