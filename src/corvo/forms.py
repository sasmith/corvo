"""Form coverage: spreading a grammar point's list of forms over the drill items.

Some points are a list of forms rather than one pattern: the irregular yo forms (hago,
pongo, salgo, traigo, conozco, sé, digo, vengo), stem-change verbs, demonstratives,
possessives, measure words, counters. Left to itself the generator practises the easy
ones twice and some never (alex-es es-0030, held twice: two response items on traigo,
a translation group listing salgo with no salgo item, sé / conozco / digo / vengo never
practised). So:

- `plan_forms` (planner): the point's forms are dealt to the drill items on it up front,
  round-robin over the drills so each drill gets distinct forms and the lesson covers
  the list, the forms least practised in earlier lessons first. The generator is told
  which form each item uses (generate._plan_prompt), and so are the pattern translation
  groups on today's point (`LessonSpec.translation_forms`).
- `check_forms` (before review): a form repeated within a drill whose point has enough
  forms for every item, or a form a translation group's pattern lists that none of its
  prompts uses, is fixed locally where it can be (a repeated item is dropped while the
  drill keeps its minimum size), else reported as a targeted error. Those errors get
  their own fix attempts (generate.LOCAL_FIX_CODES) rather than a review round.
- `item_forms` lets validate.dedupe_translations keep the only item practising a form.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .langs import Language, get_language
from .schema import (
    LessonScript,
    LessonSpec,
    PlannedDrill,
    ResponseDrill,
    SubstitutionDrill,
    TransformationDrill,
    TranslationDrill,
)
from .syllabus import GrammarPoint, PointForm, Syllabus, load_syllabus
from .validate import Issue

__all__ = [
    "FORM_ERRORS",
    "assign",
    "check_forms",
    "item_forms",
    "lesson_forms",
    "plan_forms",
    "practised",
]

# Drill types whose items each practise one form of the point (a person-number drill
# runs one verb through the persons; a noun drill's cues are the review nouns).
FORM_DRILLS = ("response", "transformation", "substitution", "replacement")
# The local check's errors (fixed by a targeted fix attempt, not a review round).
FORM_ERRORS = ("form_repeated", "form_missing")


# -- matching ------------------------------------------------------------------------------


def _position(lng: Language, matches: Iterable[str], text: str) -> int | None:
    """Where in `text` the first of `matches` is used (word index for spaced languages,
    character index otherwise), or None. Case-insensitive; accents kept, so sé is not
    the pronoun se."""
    best: int | None = None
    if lng.pack.hooks.tokenizer == "spaces":
        toks = lng.tokens(text)
        for m in matches:
            want = lng.tokens(m)
            n = len(want)
            if not n:
                continue
            for i in range(len(toks) - n + 1):
                if toks[i : i + n] == want:
                    best = i if best is None else min(best, i)
                    break
        return best
    bare = "".join(text.split())
    for m in matches:
        i = bare.find("".join(m.split()))
        if i >= 0:
            best = i if best is None else min(best, i)
    return best


def item_forms(lng: Language, forms: Sequence[PointForm], text: str) -> list[str]:
    """The names of the forms `text` uses, in the order they appear."""
    found = [(p, f.name) for f in forms if (p := _position(lng, f.matches, text)) is not None]
    return [name for _, name in sorted(found)]


def _first_form(lng: Language, forms: Sequence[PointForm], *texts: str) -> str | None:
    for text in texts:
        if names := item_forms(lng, forms, text):
            return names[0]
    return None


def practised(lng: Language, forms: Sequence[PointForm], texts: Iterable[str]) -> Counter[str]:
    """How many of `texts` (earlier lessons' sentences) use each form."""
    counts: Counter[str] = Counter({f.name: 0 for f in forms})
    for text in texts:
        for name in set(item_forms(lng, forms, text)):
            counts[name] += 1
    return counts


def lesson_forms(spec: LessonSpec, syllabus: Syllabus | None = None) -> list[PointForm]:
    """Every listed form of the lesson's points (today's, then the earlier ones it
    reviews), for the dedupe's coverage rule."""
    syllabus = syllabus or load_syllabus(spec.lang)
    ids = list(spec.grammar_points) + list(spec.review_points)
    ids += [d.point for d in spec.drill_plan if d.recycle]
    out: list[PointForm] = []
    seen: set[str] = set()
    for g in dict.fromkeys(ids):
        if g in syllabus:
            for f in syllabus.get(g).forms:
                if f.name not in seen:
                    seen.add(f.name)
                    out.append(f)
    return out


# -- the plan ------------------------------------------------------------------------------


def assign(
    names: Sequence[str], groups: Sequence[tuple[int, int]], earlier: dict[str, int] | None = None
) -> list[list[str]]:
    """Forms for each group's items (`groups`: (min, max) items each), in item order.

    The groups' first `min` items are dealt first, round-robin over the groups (item 1
    of each, then item 2 of each...), then the rest up to `max`, so the forms spread
    over the drills and the items a drill is sure to have cover the list. Each slot
    takes the form not yet in its group, least used in this lesson so far, least
    practised `earlier`, first in the list; a group repeats a form only once it has
    them all.
    """
    if not names or not groups:
        return [[] for _ in groups]
    earlier = earlier or {}
    rank = {n: (earlier.get(n, 0), i) for i, n in enumerate(names)}
    used: Counter[str] = Counter()
    out: list[list[str]] = [[] for _ in groups]
    slots: list[int] = []
    for i in range(max(lo for lo, _ in groups)):
        slots += [g for g, (lo, _) in enumerate(groups) if i < lo]
    for i in range(max(hi for _, hi in groups)):
        slots += [g for g, (lo, hi) in enumerate(groups) if lo <= i < hi]
    for g in slots:
        mine = Counter(out[g])
        pick = min(names, key=lambda n: (mine[n], used[n], rank[n]))
        out[g].append(pick)
        used[pick] += 1
    return out


def _groups(d: PlannedDrill, spec: LessonSpec) -> list[tuple[int, int]]:
    if d.type == "response":
        return [tuple(spec.response_items)] * len(d.kinds or ["information", "yes_no"])  # type: ignore[list-item]
    if d.recycle:
        return [tuple(spec.recycle_items)]  # type: ignore[list-item]
    if d.type == "transformation":
        return [tuple(spec.transformation_items)]  # type: ignore[list-item]
    return [tuple(spec.substitution_items)]  # type: ignore[list-item]


def _has_forms(syllabus: Syllabus, point: str) -> GrammarPoint | None:
    if point in syllabus and syllabus.get(point).forms:
        return syllabus.get(point)
    return None


def plan_forms(spec: LessonSpec, earlier_texts: Iterable[str] = ()) -> LessonSpec:
    """The spec with forms dealt to the drills on each point that has a list of forms,
    and to the pattern translation groups on today's first such point; the least
    practised in `earlier_texts` (the earlier lessons' sentences) first."""
    if not spec.drill_plan:
        return spec
    syllabus = load_syllabus(spec.lang)
    lng = get_language(spec.lang)
    texts = list(earlier_texts)
    plan = [d.model_copy(deep=True) for d in spec.drill_plan]
    owners: dict[str, list[tuple[PlannedDrill | None, int]]] = {}
    sizes: dict[str, list[tuple[int, int]]] = {}
    for d in plan:
        d.forms = []
        if d.type not in FORM_DRILLS or d.noun_items or not _has_forms(syllabus, d.point):
            continue
        for k, size in enumerate(_groups(d, spec)):
            owners.setdefault(d.point, []).append((d, k))
            sizes.setdefault(d.point, []).append(size)
    today = next((g for g in spec.grammar_points if _has_forms(syllabus, g)), None)
    n_pattern = spec.translation_patterns - spec.review_groups
    n_groups = 0
    # The pattern groups get forms only when the drills can't cover the list: when they
    # can, groups dealt the same forms practise them a third and fourth time, which the
    # reviewer holds as drills practising the same thing (es-0030 dry runs; the
    # published version's groups took the other persons' forms instead).
    covered = today is not None and sum(lo for lo, _ in sizes.get(today, [])) >= len(
        syllabus.get(today).forms
    )
    if today is not None and n_pattern > 0 and not covered:
        # With several new points the groups are shared; this one gets its part.
        n_groups = max(1, -(-n_pattern // max(1, len(spec.grammar_points))))
        for _ in range(n_groups):
            owners.setdefault(today, []).append((None, 0))
            sizes.setdefault(today, []).append(tuple(spec.translation_items_per_pattern))  # type: ignore[arg-type]
    translation: list[list[str]] = []
    for point, who in owners.items():
        forms = syllabus.get(point).forms
        counts = practised(lng, forms, texts)
        dealt = assign([f.name for f in forms], sizes[point], dict(counts))
        for (d, _), names in zip(who, dealt, strict=True):
            if d is None:
                translation.append(names)
            else:
                d.forms.append(names)
    return spec.model_copy(update={"drill_plan": plan, "translation_forms": translation})


# -- the local check -----------------------------------------------------------------------


@dataclass
class _Unit:
    """A drill (or one translation group) whose items each practise a form."""

    where: str  # drills[i] response information, for messages
    index: int  # position in script.drills
    point: GrammarPoint
    forms: list[PointForm]  # the forms it should spread (a group: the ones its pattern lists)
    listed: list[str]  # translation groups: forms the pattern names
    lo: int  # fewest items it may have
    texts: list[tuple[str, ...]]  # per item, where to look for its form, in order


def _plan_point(spec: LessonSpec, kind: str, recycle: str = "") -> str:
    if recycle:
        return recycle
    for d in spec.drill_plan:
        if d.type == kind and not d.recycle:
            return d.point
    return ""


def _units(
    script: LessonScript, spec: LessonSpec, syllabus: Syllabus, lng: Language
) -> list[_Unit]:
    today = next((g for g in spec.grammar_points if _has_forms(syllabus, g)), None)
    units: list[_Unit] = []
    for i, d in enumerate(script.drills):
        point_id, lo, texts, where = "", 0, [], f"drills[{i}]"
        listed: list[str] = []
        if isinstance(d, ResponseDrill):
            point_id = _plan_point(spec, "response")
            lo = spec.response_items[0]
            texts = [(it.answer,) for it in d.items]
            where += f" ({d.kind} response)"
        elif isinstance(d, TransformationDrill):
            point_id = _plan_point(spec, "transformation", d.review_of)
            lo = (spec.recycle_items if d.review_of else spec.transformation_items)[0]
            # The form produced is the one practised (dice -> digo, esta -> esa).
            texts = [(it.answer, it.given) for it in d.items]
            where += f" ({d.from_form} -> {d.to_form} transformation)"
        elif isinstance(d, SubstitutionDrill):
            if d.mode in ("person_number", lng.noun_drill.mode) and not d.review_of:
                continue
            kind = "substitution" if d.mode == "simple" else d.mode
            point_id = _plan_point(spec, kind, d.review_of)
            lo = (spec.recycle_items if d.review_of else spec.substitution_items)[0]
            texts = [(it.answer,) for it in d.items]
            where += f" ({d.mode} drill {d.model!r})"
        elif isinstance(d, TranslationDrill) and d.kind == "pattern" and today:
            point_id = today
            lo = spec.translation_items_per_pattern[0]
            texts = [(it.answers[0],) for it in d.items]
            where += f" (translation group {d.pattern!r})"
        point = _has_forms(syllabus, point_id) if point_id else None
        if point is None:
            continue
        forms = list(point.forms)
        if isinstance(d, TranslationDrill):
            listed = [f.name for f in forms if _position(lng, f.matches, d.pattern) is not None]
            if listed:
                forms = [f for f in forms if f.name in listed]
        units.append(_Unit(where, i, point, forms, listed, lo, texts))
    return units


def check_forms(script: LessonScript, spec: LessonSpec | None) -> tuple[LessonScript, list[Issue]]:
    """The local form check (module doc). Returns the script (a copy if an item was
    dropped) and its issues: a warning per fix made, an error per problem left."""
    if spec is None or not spec.planned:
        return script, []
    syllabus = load_syllabus(spec.lang)
    lng = get_language(script.lang)
    issues: list[Issue] = []
    drills = list(script.drills)
    changed = False
    for u in _units(script, spec, syllabus, lng):
        drill = drills[u.index]
        items = list(drill.items)
        texts = list(u.texts)
        got = [_first_form(lng, u.forms, *t) for t in texts]
        names = [f.name for f in u.forms]
        avoidable = len(names) >= len(items)
        # Local fix: drop a later item repeating a form while the drill keeps its minimum.
        if avoidable:
            seen: set[str] = set()
            keep = []
            for k, (item, form) in enumerate(zip(items, got, strict=True)):
                left = len(keep) + len(items) - k - 1  # items left if this one goes
                if form is not None and form in seen and left >= u.lo:
                    issues.append(
                        Issue(
                            "warning",
                            "form_repeat_dropped",
                            f"{u.where}: dropped item {k + 1} ({form} again)",
                        )
                    )
                    continue
                keep.append((item, form, texts[k]))
                if form is not None:
                    seen.add(form)
            if len(keep) != len(items):
                items = [x[0] for x in keep]
                got = [x[1] for x in keep]
                drill = drill.model_copy(update={"items": items})
                drills[u.index] = drill
                changed = True
        used = Counter(f for f in got if f is not None)
        unused = [n for n in names if n not in used]
        if avoidable and unused:
            for form, n in used.items():
                if n < 2:
                    continue
                at = [k + 1 for k, f in enumerate(got) if f == form]
                issues.append(
                    Issue(
                        "error",
                        "form_repeated",
                        f"{u.where}: items {', '.join(map(str, at))} all practise {form}; "
                        f"keep one and change item {at[-1]} (its cue and answer) to a form "
                        f"of {u.point.id} no item here uses: {', '.join(unused)}",
                    )
                )
        for form in [n for n in u.listed if n not in used]:
            twice = [k + 1 for k, f in enumerate(got) if f is not None and used[f] > 1]
            fix = (
                f"change item {twice[-1]} ({got[twice[-1] - 1]}, which another item has) "
                f"to a {form} sentence"
                if twice
                else f"change one item to a {form} sentence, or leave {form} out of the pattern"
            )
            issues.append(
                Issue(
                    "error",
                    "form_missing",
                    f"{u.where}: the pattern lists {form}, but no prompt uses it; {fix}",
                )
            )
    # Across the lesson: today's forms no drill practised (a warning; the plan spreads
    # them and the checks above catch a drill's own repeats).
    current = script.model_copy(update={"drills": drills})
    for g in spec.grammar_points:
        point = _has_forms(syllabus, g)
        if point is None:
            continue
        units = [u for u in _units(current, spec, syllabus, lng) if u.point.id == g]
        n_items = sum(len(u.texts) for u in units)
        hit = {
            f
            for u in units
            for t in u.texts
            for text in t
            for f in item_forms(lng, point.forms, text)
        }
        missing = [f.name for f in point.forms if f.name not in hit]
        if units and missing and n_items >= len(point.forms):
            issues.append(
                Issue(
                    "warning",
                    "forms_not_practised",
                    f"no drill item practises {', '.join(missing)} ({g})",
                )
            )
    if not changed:
        return script, issues
    return script.model_copy(update={"drills": drills}), issues
