"""FSI-style drill planning: which drills a lesson gets, from its grammar point.

The FSI courses drill each unit's grammar point with a few kinds of drill
(replacement, variation, pattern/substitution, response; from unit 6, review), and
practise noun genders through agreement rather than in a drill of their own. Here:

- Each syllabus point may list the drill types that fit it (`drills:` hints in the
  syllabus YAML); a point without hints gets its category's defaults.
- `plan_drills` turns the lesson's points into 2-4 PlannedDrills (LessonSpec.drill_plan):
  every lesson has a response drill (unless all its points are perspective-sensitive:
  este/ese, mi/tu, ir/venir flip between asker and answerer, so those points get
  transformation drills on one speaker's sentences instead), and before the level
  shift a basic sentence drill
  (replacement or variation); after it (`shift_after`, per language: A2, N4), the
  basic drills give way to response, transformation and more translation/review.
- Noun-category items (genders, measure words, counters: the pack's `noun_pool`) are
  review items in a spaced rotation (`pick_noun_items`): the ones due come first, new
  ones only when none is due, and flashcard recall speeds them up or retires them.
  A few due items are folded into a replacement drill (a noun swap forces the
  article, measure word or counter); several get a noun drill of their own.
- Taught grammar points come back the same way (recycle.py): each lesson leads with
  a short review drill on each of the 1-2 most overdue earlier points
  (`recycle_drill`), and today's points give up the drill closest to repetition.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any

from .langs import Language
from .schema import NounItem, PlannedDrill
from .syllabus import DrillHint, GrammarPoint, band_rank

LEVELS = ["A1", "A2", "B1", "B2", "C1", "C2"]
# Drills on the unit's basic sentences, which FSI drops for advanced students.
# (Pattern/substitution drills on a new structure stay.)
BASIC = ("replacement", "variation", "progressive")

# A point without `drills:` hints gets its category's.
CATEGORY_DEFAULTS: dict[str, list[Any]] = {
    "phrases": ["response", "variation"],
    "verb_form": ["person_number", "transformation", "response"],
    "agreement": ["replacement", "response"],
    "noun_class": ["noun", "replacement", "response"],
    "question": [{"response": {"kinds": ["information", "choice"]}}, "variation"],
    "particle": ["substitution", "response"],
    "politeness": ["politeness_level", "response"],
    "structure": ["substitution", "response", "variation"],
    "negation": [
        {"transformation": {"from": "affirmative", "to": "negative"}},
        {"response": {"kinds": ["answer_no"]}},
    ],
    "comparison": [{"response": {"kinds": ["choice", "information"]}}, "replacement"],
}
FALLBACK: list[Any] = ["replacement", "response"]
DEFAULT_RESPONSE_KINDS = ["information", "yes_no"]
# A perspective-sensitive point without a transformation hint of its own gets this one:
# both sentences said by one speaker, so nothing flips between a question and its answer.
PERSPECTIVE_NOTE = (
    "One speaker says both sentences: change only the speaker-relative form the point "
    "teaches (this -> that, here -> there, mine -> ours), nothing else."
)


def point_hints(point: GrammarPoint) -> list[DrillHint]:
    """The point's own hints, else its category's defaults, else the fallback. A
    perspective-sensitive point gets no response drill: the answerer stands on the other
    side, so its forms flip between question and answer (esta chamarra -> esa)."""
    if point.drills:
        hints = list(point.drills)
    else:
        raw = CATEGORY_DEFAULTS.get(point.category or "", FALLBACK)
        hints = [DrillHint.model_validate(h) for h in raw]
    if point.perspective_sensitive:
        hints = [h for h in hints if h.type != "response"]
        if not any(h.type in ("transformation", "politeness_level") for h in hints):
            hints.append(
                DrillHint.model_validate({"type": "transformation", "note": PERSPECTIVE_NOTE})
            )
    return hints


def to_planned(hint: DrillHint, point: str = "") -> PlannedDrill:
    kind = hint.type
    from_form, to_form = hint.from_form, hint.to_form
    if kind == "politeness_level":
        kind = "transformation"
        from_form, to_form = from_form or "polite", to_form or "plain"
    kinds = [k for k in hint.kinds if k in ("choice", "information", "yes_no", "answer_no")]
    if kind == "response" and not kinds:
        kinds = list(DEFAULT_RESPONSE_KINDS)
    return PlannedDrill(
        type=kind,  # type: ignore[arg-type]
        point=point,
        from_form=from_form,
        to_form=to_form,
        kinds=kinds,  # type: ignore[arg-type]
        note=hint.note,
    )


def is_advanced(point: GrammarPoint, shift_after: str) -> bool:
    """Whether the point is past the level shift: a CEFR level (A2) or a band of the
    language's own scale (HSK2, N4); empty: never."""
    if not shift_after:
        return False
    if re.fullmatch(r"N[1-5]|HSK\d", shift_after, re.IGNORECASE):
        if not point.band:
            return False
        return band_rank(point.band.upper()) > band_rank(shift_after.upper())
    if shift_after.upper() not in LEVELS:
        return False
    return LEVELS.index(point.level) > LEVELS.index(shift_after.upper())


def _key(d: PlannedDrill) -> tuple[str, str, str]:
    return (d.type, d.from_form, d.to_form)


# When a lesson's drills are trimmed, the first of these go first: the drills closest
# to repetition (a variation drill mostly says the model sentence again; a progressive
# or person-number drill re-forms one sentence) before the ones that form new
# sentences (replacement, substitution, transformation): forming sentences is what
# learners find hardest, and the "change the sentence" drills train it.
TRIM_ORDER = ("variation", "progressive", "person_number", "replacement", "substitution")
# Review drills on earlier points: production drills only (a person-number drill is
# already today's, and at most one per lesson; drill-variety rules).
RECYCLE_TYPES = ("transformation", "substitution", "replacement")


def recycle_drill(point: GrammarPoint, taken: Iterable[PlannedDrill] = ()) -> PlannedDrill:
    """A short review drill on an earlier point, with today's vocabulary: the point's
    own transformation hint if it has one (Change it: affirmative -> negative, singular
    -> plural, tú -> usted), else its substitution (pattern) or replacement hint, else a
    pattern drill. Not a transformation another drill in the lesson already does."""
    keys = {_key(d) for d in taken if d.type == "transformation"}
    hints = [to_planned(h, point.id) for h in point_hints(point)]
    for kind in RECYCLE_TYPES:
        for d in hints:
            if d.type == kind and _key(d) not in keys:
                d.recycle = True
                return _recycle_note(d, point)
    if point.category in ("agreement", "noun_class"):
        return PlannedDrill(type="replacement", point=point.id, recycle=True)
    return _recycle_note(PlannedDrill(type="substitution", point=point.id, recycle=True), point)


VERB_FORM_REVIEW_NOTE = (
    "Each cue brings a different verb the point covers, or a new object from "
    "today's scene, not only another person."
)
# With a hint's own note (ser_identity: "swap names, places of origin and professions")
# the drill kept one verb form and validate's pattern_drill_one_form sent it back
# (alex-es es-0027): each cue also changes the subject.
VERB_FORM_REVIEW_WITH_NOTE = (
    "Each cue changes the subject too (another person, singular or plural), so the "
    "verb form changes in every answer."
)


def _recycle_note(d: PlannedDrill, point: GrammarPoint) -> PlannedDrill:
    """A pattern drill reviewing a verb form is easily only a person-number drill (the
    lesson's one), or one verb form with only the object swapped: its cues bring other
    verbs and today's objects, or with the hint's own note, other subjects too."""
    if d.type == "substitution" and point.category == "verb_form":
        if not d.note:
            d.note = VERB_FORM_REVIEW_NOTE
        elif VERB_FORM_REVIEW_WITH_NOTE not in d.note:
            d.note = f"{d.note.rstrip('. ')}. {VERB_FORM_REVIEW_WITH_NOTE}"
    return d


def plan_drills(
    points: list[GrammarPoint],
    *,
    advanced: bool,
    noun_items: int = 0,
    standalone_min: int = 4,
    per_lesson: tuple[int, int] = (2, 4),
    recycle: Sequence[GrammarPoint] = (),
    noun_point: str = "",
) -> list[PlannedDrill]:
    """2-4 drills for a lesson teaching `points`, in the order they're asked for, led by
    a short review drill on each of the `recycle` points (earlier points due again).

    From the points' hints (or defaults), deduplicated; then
    - every lesson gets a response drill (FSI: every unit has them), on its first point
      that isn't perspective-sensitive; a lesson on such points only gets none (their
      transformation drills stand in);
    - before the level shift at least one basic drill (replacement or variation) on
      the lesson's sentences; after it, at most one, and only to carry noun items;
    - `noun_items` due: with `standalone_min` or more a noun drill of their own,
      else folded into the replacement drill (one is added if there's none). A noun
      drill of their own is on the pack's `noun_point` (es: gender and articles), its
      frame chosen for the nouns rather than today's structure (a DOP frame gave
      "¿Prefiere la noche?"); when that point is due for recycling too, the noun drill
      is its review drill, rather than a second drill on the same articles;
    - trimmed to the maximum, one less with review drills (the noun carrier, the
      response drill and before the shift one basic drill are kept), the drills
      closest to repetition first (TRIM_ORDER); padded to the minimum from the
      fallback.
    """
    lo, hi = per_lesson
    plan: list[PlannedDrill] = []
    for p in points:
        for h in point_hints(p):
            d = to_planned(h, p.id)
            if _key(d) not in {_key(x) for x in plan}:
                plan.append(d)
    main = points[0].id if points else ""
    # The response drill goes on the first point whose forms don't flip between asker
    # and answerer; with none (every point perspective-sensitive), there is none.
    answerable = next((p.id for p in points if not p.perspective_sensitive), None)
    if not points:
        answerable = main

    if advanced:
        plan = [d for d in plan if d.type not in BASIC]
    elif not any(d.type in BASIC for d in plan):
        plan.append(PlannedDrill(type="replacement", point=main))
    if answerable is not None and not any(d.type == "response" for d in plan):
        plan.append(
            PlannedDrill(type="response", point=answerable, kinds=list(DEFAULT_RESPONSE_KINDS))
        )

    carrier: PlannedDrill | None = None
    if noun_items:
        if noun_items >= standalone_min or any(d.type == "noun" for d in plan):
            carrier = next((d for d in plan if d.type == "noun"), None)
            if carrier is None:
                carrier = PlannedDrill(type="noun", point=main)
                plan.append(carrier)
        else:
            carrier = next((d for d in plan if d.type == "replacement"), None)
            if carrier is None:
                carrier = PlannedDrill(type="replacement", point=main)
                plan.insert(0, carrier)
        carrier.noun_items = True

    recycle = list(recycle)
    had_recycle = bool(recycle)
    if carrier is not None and carrier.type == "noun" and noun_point:
        if not any(p.id == noun_point for p in points):
            carrier.point = noun_point
        due = next((p for p in recycle if p.id == noun_point), None)
        if due is not None:
            recycle.remove(due)
            carrier.recycle = True

    if recycle and (resp := next((d for d in plan if d.type == "response"), None)):
        # Answering yes mostly repeats the question (¿Vive aquí? Sí, vive aquí.):
        # with review drills to fit in, that group goes when there's another.
        if "yes_no" in resp.kinds and len(resp.kinds) > 1:
            resp.kinds = [k for k in resp.kinds if k != "yes_no"]

    # The review drills are short (spec.recycle_items), so with any of them today's
    # points give up one drill and the lesson stays about as long.
    cap = max(lo, hi - 1) if had_recycle else hi
    keep = {id(carrier)} | {id(d) for d in [d for d in plan if d.type == "response"][:1]}
    while len(plan) > cap:
        # Before the shift one drill stays on the lesson's own sentences: a basic drill,
        # or the noun drill (a swap on the lesson's model sentence too).
        basic = [d for d in plan if d.type in BASIC]
        hold = not advanced and len(basic) == 1 and not any(d.type == "noun" for d in plan)
        candidates = [d for d in plan if id(d) not in keep and not (hold and d is basic[0])]
        if not candidates:
            break

        def rank(d: PlannedDrill) -> tuple[int, int]:
            first = TRIM_ORDER.index(d.type) if d.type in TRIM_ORDER else len(TRIM_ORDER)
            return (first, -plan.index(d))

        plan.remove(min(candidates, key=rank))
    for h in FALLBACK + ["variation", "substitution"]:
        if len(plan) >= lo:
            break
        d = to_planned(DrillHint.model_validate(h), main)
        if advanced and d.type in BASIC:
            continue
        if d.type == "response":
            if answerable is None:
                continue
            d.point = answerable
        if _key(d) not in {_key(x) for x in plan}:
            plan.append(d)
    # Review first, like the noun items: due earlier points lead the drills.
    reviews: list[PlannedDrill] = [d for d in plan if d.recycle]  # the noun drill
    plan = [d for d in plan if not d.recycle]
    for p in recycle:
        reviews.append(recycle_drill(p, plan + reviews))
    return reviews + plan


def translation_mix(advanced: bool, lesson_number: int, from_lesson: int, has_points: bool):
    """(translation groups, of which review groups): FSI adds review drills from unit 6
    on; after the level shift there's more translation and review."""
    review = 0
    if has_points and lesson_number >= from_lesson:
        review = 2 if advanced else 1
    return (4 if advanced else 3), review


# -- noun-category review items ---------------------------------------------------------


def _noun_key(noun: str) -> str:
    return noun.strip().lower()


def drilled_noun_items(script) -> list[NounItem]:
    """The script's noun review items that really are drill cues (bare, or inside a
    cue: "las llaves", "三张桌子")."""
    from .langs import get_language
    from .schema import SubstitutionDrill

    lng = get_language(script.lang)
    spaced = lng.pack.hooks.tokenizer == "spaces"
    cues = [
        lng.strip_punct(it.cue)
        for d in script.drills
        if isinstance(d, SubstitutionDrill)
        for it in d.items
    ]
    out = []
    for item in script.noun_items:
        noun = lng.strip_punct(item.noun)
        if any((lng.contains(c, noun) if spaced else noun in c) for c in cues):
            out.append(item)
    return out


def pick_noun_items(
    lng: Language,
    history: dict[str, list[int]],
    upcoming: int,
    *,
    unlocked_points: Iterable[str],
    intervals: list[int],
    max_items: int,
    new_items: int,
    max_active: int = 6,
    recall: dict[str, Any] | None = None,
    item_id=None,
) -> list[NounItem]:
    """The noun items for lesson `upcoming`: due ones first (most overdue first), and new
    ones only when none is due and fewer than `max_active` are still in rotation.

    `history`: noun (lowercase) -> the lesson numbers it was drilled in. After n drills an
    item is due `intervals[n-1]` lessons after the last; past the last interval it's
    retired. Flashcard recall (`recall`, keyed by `item_id(noun)`): an item being
    forgotten is due now even if retired; one known well waits twice as long, and is
    retired once drilled twice. Only items whose point (or the pack's `noun_point`) is
    known or taught in this lesson are used.
    """
    unlocked = set(unlocked_points)
    recall = recall or {}
    pool = [
        NounItem(**i)
        for i in lng.noun_pool
        if not (i.get("point") or lng.noun_point) or (i.get("point") or lng.noun_point) in unlocked
    ]
    due: list[tuple[int, int, int, NounItem]] = []
    fresh: list[tuple[int, NounItem]] = []
    active = 0
    for pos, item in enumerate(pool):
        seqs = sorted(history.get(_noun_key(item.noun), []))
        r = recall.get(item_id(item.noun)) if item_id else None
        if not seqs:
            fresh.append((pos, item))
            continue
        n, last = len(seqs), seqs[-1]
        if last >= upcoming:
            continue
        if r is not None and getattr(r, "struggling", False):
            due.append((0, last, pos, item))
            active += 1
            continue
        known = r is not None and getattr(r, "known", False)
        if n > len(intervals) or (known and n >= 2):
            continue  # retired
        active += 1
        wait = intervals[n - 1] * (2 if known else 1)
        if last + wait <= upcoming:
            due.append((1, last + wait, pos, item))
    due.sort(key=lambda d: (d[0], d[1], d[2]))
    if due:
        return [d[3] for d in due[:max_items]]
    room = min(new_items, max_items, max_active - active)
    if not fresh or room <= 0:
        return []
    # Rotate the pool with the lesson number, and alternate the marker (el / la) so
    # two new items don't share an article when they can help it.
    fresh.sort(key=lambda f: (f[0] - upcoming) % len(lng.noun_pool or [0]))
    picked: list[NounItem] = []
    rest = [f[1] for f in fresh]
    while rest and len(picked) < room:
        prev = picked[-1].marker if picked else None
        nxt = next((i for i in rest if i.marker != prev), rest[0])
        picked.append(nxt)
        rest.remove(nxt)
    return picked
