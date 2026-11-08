"""Routine acts: produce one, recognize many, variants introduced in stages.

Real speakers have several formulas for one routine act: a clerk hands over bread
with "Aquí tiene" or "Aquí está"; you meet someone with "Mucho gusto" or "Encantado".
Both are fine to hear, but a review deck that mixes lines from many lessons makes them
look interchangeable, and an English -> Spanish card can't say which one it wants
(feedback 20261107-171453-0e9af3). So, per act (the language pack's
`prompts.formulas`):

- **main**: the form the learner produces. Every drill answer, translation answer and
  audio review item uses it, and English -> target cards ask for it.
- **variants**: forms to recognize. None appear until the main form has been in
  `introduce_after` lessons' dialogs (or a main-form line is known on the flashcards);
  then a variant may appear in a dialog, its group's one-line `note` goes into that
  lesson's grammar note (the PDF), and cards say it's accepted ("also: aquí está").
  A dialog line using a variant gets a listening card only, no production card, so it
  doesn't compete with the main form; except a variant with its own other meaning
  (`also_means`: "aquí está" is also "here it is"), which code can't tell apart from
  the act, and whose lines keep both cards and get the note.

The planner works out what's unlocked (`plan`), the generator is told (`spec_prompt`),
code checks the drills and the dialog (`check`) and adds the notes (`add_notes`), the
review checks the rest (`REVIEW`), and cards.json gets the annotations (`annotate`).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Any

from .langs import get_language
from .langs.pack import FormulaGroup
from .schema import (
    FormulaUse,
    LessonScript,
    ResponseDrill,
    SubstitutionDrill,
    TransformationDrill,
    TranslationDrill,
)

# The generator's rule, for languages whose pack lists formulas (generate.system_prompt).
RULE = (
    "- Routine acts (produce one, recognize many): the request lists acts like handing "
    "something over or thanking, each with its main form, the one the learner learns to "
    "say. Use the main form for the act, translated the same way each time; every drill "
    "answer and translation answer uses only main forms. A variant the request marks as "
    "introduced may also appear in the dialog (real speakers use both), never in drills or "
    "translation answers. A variant not introduced yet isn't used at all, except for its "
    "own other meaning where the request gives one.\n"
)
# The review's check (generate.review_system), same languages.
REVIEW = (
    "Routine acts: the lesson's `formulas` give each act's main form and its variants. "
    "Flag (as an error) a drill or translation answer that uses a variant where the main "
    "form belongs, a variant in `locked` used for the act, a formula used for an act it "
    "doesn't fit, and a translation that doesn't say what the formula does. "
)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def _pattern(form: str) -> re.Pattern[str]:
    words = [re.escape(w) for w in _norm(form).split()]
    return re.compile(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)")


def _spans(forms: Iterable[str], text: str) -> list[tuple[int, int, str]]:
    t = _norm(text)
    return [(m.start(), m.end(), f) for f in forms for m in _pattern(f).finditer(t)]


def find(main: list[str], variants: list[str], text: str) -> tuple[bool, list[str]]:
    """Whether `text` uses a main form, and which variant forms it uses. A main form
    inside a variant ("gracias" in "muchas gracias") doesn't count."""
    var = _spans(variants, text)
    hits = []
    for _s, _e, f in var:
        if f not in hits:
            hits.append(f)
    main_hit = any(
        not any(vs <= s and e <= ve for vs, ve, _ in var) for s, e, _ in _spans(main, text)
    )
    return main_hit, hits


def _forms(group: FormulaGroup) -> list[str]:
    return [f for v in group.variants for f in v.forms]


def _use(group: FormulaGroup, unlocked: bool) -> FormulaUse:
    forms = _forms(group)
    return FormulaUse(
        act=group.act,
        main=list(group.main),
        meaning=group.meaning,
        unlocked=forms if unlocked else [],
        locked=[] if unlocked else forms,
        usage={f: v.usage for v in group.variants for f in v.forms if v.usage},
        also_means={f: v.also_means for v in group.variants for f in v.forms if v.also_means},
        note=group.note,
    )


def main_exposures(group: FormulaGroup, lessons: list[list[str]]) -> int:
    """How many lessons (each a list of dialog lines) use the main form."""
    forms = _forms(group)
    return sum(1 for lines in lessons if any(find(group.main, forms, t)[0] for t in lines))


def plan(lang: str, lessons: list[list[str]], known_lines: Iterable[str] = ()) -> list[FormulaUse]:
    """The language's routine acts for the next lesson: a group's variants are unlocked
    once its main form has been in `introduce_after` lessons' dialogs, or a dialog line
    with the main form is known on the flashcards (recall.py)."""
    known = list(known_lines)
    out = []
    for g in get_language(lang).formulas:
        unlocked = main_exposures(g, lessons) >= g.introduce_after or any(
            find(g.main, _forms(g), t)[0] for t in known
        )
        out.append(_use(g, unlocked))
    return out


def all_unlocked(lang: str) -> list[FormulaUse]:
    """Every group with its variants unlocked: for cards of lessons made before staging,
    whose variants the learner has already met."""
    return [_use(g, True) for g in get_language(lang).formulas]


def has_variant(uses: list[FormulaUse], text: str) -> bool:
    return any(find(u.main, u.unlocked + u.locked, text)[1] for u in uses)


def _quote(forms: list[str]) -> str:
    return " / ".join(f'"{f}"' for f in forms)


def spec_prompt(uses: list[FormulaUse]) -> str:
    """The request's paragraph on routine acts (generate.spec_prompt)."""
    if not uses:
        return ""
    lines = []
    for u in uses:
        line = f"- {u.act}: main form {_quote(u.main)}"
        if u.meaning:
            line += f' ("{u.meaning}")'
        line += "."
        if u.unlocked:
            line += f" Introduced variant(s), dialog only: {_quote(u.unlocked)}"
            usage = "; ".join(dict.fromkeys(u.usage[f] for f in u.unlocked if u.usage.get(f)))
            line += f" ({usage})." if usage else "."
        if u.locked:
            line += f" Not introduced yet, don't use: {_quote(u.locked)}."
        for f, other in u.also_means.items():
            line += f' "{f}" may always be used for its own meaning: {other}.'
        lines.append(line)
    return (
        "Routine acts: use each main form for its act (dialog, drills, translation "
        "answers); variants only as stated.\n" + "\n".join(lines)
    )


def review_context(uses: list[FormulaUse]) -> str:
    """For the reviewer: the lesson's acts, so it can check them (generate._review_context)."""
    return spec_prompt(uses)


def production_texts(script: LessonScript) -> list[tuple[str, str]]:
    """(where, text) for everything the learner is asked to say: drill answers,
    translation answers, and the audio review's answers."""
    out: list[tuple[str, str]] = []
    for i, d in enumerate(script.drills):
        if isinstance(d, SubstitutionDrill):
            out += [(f"drills[{i}].items[{j}].answer", it.answer) for j, it in enumerate(d.items)]
        elif isinstance(d, TranslationDrill):
            for j, it in enumerate(d.items):
                out += [(f"drills[{i}].items[{j}].answers", a) for a in it.answers]
        elif isinstance(d, ResponseDrill | TransformationDrill):
            out += [(f"drills[{i}].items[{j}].answer", it.answer) for j, it in enumerate(d.items)]
    out += [(f"review[{j}].answer", r.answer) for j, r in enumerate(script.review)]
    return out


def check(script: LessonScript) -> list[tuple[str, str]]:
    """(code, message) errors: a variant in something the learner says (drills,
    translations), or a variant not introduced yet in the dialog. Variants with an own
    other meaning are left to the review."""
    errors: list[tuple[str, str]] = []
    for u in script.formulas:
        plain = [f for f in u.unlocked + u.locked if f not in u.also_means]
        locked = [f for f in u.locked if f not in u.also_means]
        for where, text in production_texts(script):
            if where.startswith("review["):
                continue  # chosen by the planner, which leaves variants out
            for f in find(u.main, plain, text)[1]:
                errors.append(
                    (
                        "formula_variant_in_drill",
                        f"{where} uses {f!r}; answers use the main form for "
                        f"{u.act}: {_quote(u.main)}",
                    )
                )
        for i, line in enumerate(script.dialog):
            for f in find(u.main, locked, line.text)[1]:
                errors.append(
                    (
                        "formula_variant_too_early",
                        f"dialog[{i}] uses {f!r}, not introduced yet; use the main form for "
                        f"{u.act}: {_quote(u.main)}",
                    )
                )
    return errors


def notes_for(uses: list[FormulaUse], texts: Iterable[str]) -> list[str]:
    """The notes of the groups whose variants these texts use, in group order."""
    texts = list(texts)
    out = []
    for u in uses:
        variants = u.unlocked + u.locked
        if u.note and any(find(u.main, variants, t)[1] for t in texts):
            out.append(u.note)
    return out


def add_notes(script: LessonScript) -> LessonScript:
    """The script with an "Also:" line in its grammar note for each group whose variant
    the dialog uses (once; the PDF prints the grammar note)."""
    notes = [
        n
        for n in notes_for(script.formulas, (line.text for line in script.dialog))
        if n not in script.grammar_note
    ]
    if not notes:
        return script
    extra = "\n".join(f"Also: {n}" for n in notes)
    note = f"{script.grammar_note.rstrip()}\n\n{extra}" if script.grammar_note else extra
    return script.model_copy(update={"grammar_note": note})


def annotate(uses: list[FormulaUse], text: str) -> dict[str, Any]:
    """What a sentence card with this text gets: {"also": the group's other accepted
    forms, "formula_note": the note, "produce": False for a variant line (listening card
    only)}; {} when it uses no formula with variants."""
    also: list[str] = []
    notes: list[str] = []
    produce = True
    for u in uses:
        variants = u.unlocked + u.locked
        if not variants:
            continue
        main_hit, hits = find(u.main, variants, text)
        if hits:
            also.append(" / ".join(u.main))
            if not any(f in u.also_means for f in hits):
                produce = False
        elif main_hit and u.unlocked:
            also.append(" / ".join(u.unlocked))
        else:
            continue
        if u.note:
            notes.append(u.note)
    if not also:
        return {}
    out: dict[str, Any] = {"also": "; ".join(also), "formula_note": " ".join(notes)}
    if not produce:
        out["produce"] = False
    return out
