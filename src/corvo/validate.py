"""Deterministic checks on a LessonScript.

Errors are fed back to the generator for regeneration; warnings are reported.
Lexical checks here are token-level (no lemmatizer yet); M3 adds spaCy-based
lemma checks against the learner's known vocabulary.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .langs import Language, fold_accents, get_language
from .schema import (
    CHAINED_MODES,
    LessonScript,
    LessonSpec,
    ResponseDrill,
    SubstitutionDrill,
    SubstitutionItem,
    TransformationDrill,
    TranslationDrill,
)
from .syllabus import load_syllabus

Severity = Literal["error", "warning"]

__all__ = ["Issue", "adopt_foreign_terms", "dedupe_translations", "validate_script"]


@dataclass
class Issue:
    severity: Severity
    code: str
    message: str

    def __str__(self) -> str:
        return f"[{self.severity}] {self.code}: {self.message}"


# Share of dialog lines tagged with one grammar point from which validate_script warns.
GRAMMAR_DENSITY_WARN = 0.6


def _forces_change(lng: Language, base: str, item: SubstitutionItem) -> bool:
    """Whether a replacement cue changed more of the sentence than the cue itself
    (agreement: an article, an adjective ending, a verb form, a counter)."""
    old, new = lng.tokens(base), lng.tokens(item.answer)
    added = [t for t in new if t not in old]
    cue = set(lng.tokens(item.cue))
    if lng.pack.hooks.tokenizer != "spaces":
        return len("".join(added)) > len("".join(cue))
    return len([t for t in added if t not in cue]) >= 1


def _check_response(lng: Language, drill: ResponseDrill, err, warn) -> None:
    """Every answer a full sentence, not a bare yes or no; "answer no" answers negative."""
    for item in drill.items:
        if not item.answer.strip():
            err("empty_answer", f"response {item.question!r} has an empty answer")
            continue
        if lng.bare_yes_no(item.answer):
            err(
                "response_bare_yes_no",
                f"{drill.kind} response {item.question!r} -> {item.answer!r}: answer with a "
                "full sentence, not just yes or no",
            )
        if drill.kind == "answer_no" and lng.negation_words and not lng.has_negation(item.answer):
            err(
                "response_not_negative",
                f"answer_no response {item.question!r} -> {item.answer!r} doesn't answer no",
            )
        if lng.strip_punct(item.answer).lower() == lng.strip_punct(item.question).lower():
            err("response_repeats_question", f"answer {item.answer!r} repeats the question")
        if not item.question.rstrip().rstrip('"”»」）)').endswith(("?", "？", "か", "か。")):
            warn("response_not_question", f"response prompt {item.question!r} isn't a question")
    _check_response_phrases(lng, drill, err, warn)


def _content_phrases(lng: Language, answer: str) -> set[tuple[str, ...]]:
    """The answer's content phrases: every run of 3 words with at least 2 content words
    (not function, yes/no or negation words), or with a segmented script (whose tokens
    are already words with their particles) every run of 2 content words. "Sí, me gusta
    la sopa" has "gusta la sopa"; "No, no me gusta" has none."""
    plain = lng.function_words | lng.yes_no_words | lng.negation_words
    plain = {fold_accents(w.lower()) for w in plain}
    toks = [fold_accents(t.lower()) for t in lng.tokens(answer)]
    size, need = (3, 2) if lng.pack.hooks.tokenizer == "spaces" else (2, 2)
    return {
        tuple(toks[i : i + size])
        for i in range(len(toks) - size + 1)
        if sum(t not in plain for t in toks[i : i + size]) >= need
    }


def _check_response_phrases(lng: Language, drill: ResponseDrill, err, warn) -> None:
    """Each answer of a response drill says something of its own: a content phrase shared
    by two answers is a warning, by three or more (or two phrases each shared) an error
    (es-0022's information drill answered "... un mes de depósito." three times; feedback
    20261109-182656-78f87d)."""
    where: dict[tuple[str, ...], set[int]] = {}
    for i, item in enumerate(drill.items):
        for p in _content_phrases(lng, item.answer):
            where.setdefault(p, set()).add(i)
    shared: dict[frozenset[int], tuple[str, ...]] = {}
    for p, answers in where.items():
        if len(answers) > 1:
            shared.setdefault(frozenset(answers), p)  # overlapping windows of one chunk
    if not shared:
        return
    extra = sum(len(a) - 1 for a in shared)
    sep = "" if lng.pack.hooks.tokenizer != "spaces" else " "
    said = "; ".join(
        f"{sep.join(p)!r} in {len(a)} answers"
        for a, p in sorted(shared.items(), key=lambda x: -len(x[0]))
    )
    msg = (
        f"{drill.kind} response drill repeats a phrase across its answers ({said}); "
        "build each answer around something different (another question word, verb, "
        "object or part of the dialog)"
    )
    (err if extra > 1 else warn)("response_repeated_phrase", msg)


_SUB_TYPES = {"replacement", "substitution", "person_number", "progressive", "noun"}
# Fewest cues a person-number drill may have: one per distinct form, which in Spanish
# (es-MX, model's own subject excluded) is 4.
PERSON_NUMBER_MIN_CUES = 3


def _norm(lng: Language, text: str) -> str:
    return fold_accents(lng.strip_punct(text).lower()).strip()


def _check_repeats(lng: Language, drill: SubstitutionDrill, err) -> None:
    """No two cues of a drill give the same answer (a person-number drill through
    usted, él and ella says "Pide un mes de depósito." three times; feedback
    20261109-182656-78f87d)."""
    seen: dict[str, str] = {}
    for item in drill.items:
        key = _norm(lng, item.answer)
        if key in seen:
            err(
                "substitution_repeated_answer",
                f"{drill.mode} drill {drill.model!r}: cues {seen[key]!r} and {item.cue!r} "
                f"both give {item.answer!r}; keep one cue per distinct answer",
            )
        else:
            seen[key] = item.cue


def _one_form(lng: Language, drill: SubstitutionDrill) -> bool:
    """Whether every answer of a pattern drill is the same frame with only its cue
    swapped in ("Yo siempre pido pollo." -> sopa, té, café...: pido every time)."""
    if len(drill.items) < 3:
        return False
    frames = set()
    for item in drill.items:
        cue = {fold_accents(t.lower()) for t in lng.tokens(item.cue)}
        frames.add(
            tuple(t for t in (fold_accents(t.lower()) for t in lng.tokens(item.answer))
                  if t not in cue)
        )  # fmt: skip
    return len(frames) == 1


def _check_variety(script: LessonScript, spec: LessonSpec, lng: Language, err) -> None:
    """On a verb-form point, a pattern drill forms the point anew in each answer rather
    than repeating one verb form with only the object swapped."""
    syllabus = load_syllabus(spec.lang)
    verb_points = [
        d
        for d in spec.drill_plan
        if d.type == "substitution"
        and d.point in syllabus
        and syllabus.get(d.point).category == "verb_form"
    ]
    if not verb_points:
        return
    for d in script.drills:
        if isinstance(d, SubstitutionDrill) and d.mode == "simple" and _one_form(lng, d):
            err(
                "pattern_drill_one_form",
                f"pattern drill {d.model!r}: every answer keeps the same verb form and only "
                "swaps the cue; on a verb-form point each cue should change the verb or its "
                "subject too (another verb the point covers, or a subject with a new object)",
            )


def _check_plan(script: LessonScript, spec: LessonSpec, lng: Language, err, warn) -> None:
    """The script has every drill the plan asked for, with the right item counts."""
    subs = [d for d in script.drills if isinstance(d, SubstitutionDrill)]
    responses = [d for d in script.drills if isinstance(d, ResponseDrill)]
    transforms = [d for d in script.drills if isinstance(d, TransformationDrill)]
    trans = [d for d in script.drills if isinstance(d, TranslationDrill)]

    def mode_of(t: str) -> str:
        return {"substitution": "simple", "noun": lng.noun_drill.mode}.get(t, t)

    for t in _SUB_TYPES:
        need = sum(d.type == t for d in spec.drill_plan)
        have = sum(d.mode == mode_of(t) for d in subs)
        if have < need:
            err(f"too_few_{t}_drills", f"{have} {mode_of(t)} substitution drills; need {need}")
    for d in spec.drill_plan:
        if d.type == "response":
            for kind in d.kinds or ["information", "yes_no"]:
                if not any(r.kind == kind for r in responses):
                    err("missing_response_group", f"no {kind} response drill")
        elif d.type == "transformation":
            if not transforms:
                err("missing_transformation_drill", "no transformation drill")
            elif (
                d.from_form
                and d.to_form
                and not any(
                    fold_accents(x.to_form.lower()) == fold_accents(d.to_form.lower())
                    for x in transforms
                )
            ):
                warn(
                    "transformation_forms",
                    f"planned {d.from_form} -> {d.to_form}; got "
                    + ", ".join(f"{x.from_form} -> {x.to_form}" for x in transforms),
                )
        elif d.type == "variation" and not any(t.kind == "variation" for t in trans):
            err("missing_variation_drill", "no variation drill (translation kind variation)")
    lo, hi = spec.response_items
    for r in responses:
        if not lo <= len(r.items) <= hi:
            err(
                "response_item_count", f"{r.kind} response drill has {len(r.items)}; need {lo}-{hi}"
            )
    lo, hi = spec.transformation_items
    for x in transforms:
        x_lo, x_hi = spec.recycle_items if x.review_of else (lo, hi)
        if not x_lo <= len(x.items) <= x_hi:
            err(
                "transformation_item_count",
                f"{x.from_form} -> {x.to_form} drill has {len(x.items)}; need {x_lo}-{x_hi}",
            )
    # Each earlier point due for recycling has its review drill (recycle.py).
    reviewed = {d.review_of for d in subs + transforms if d.review_of}
    for d in spec.drill_plan:
        if d.recycle and d.point not in reviewed:
            err(
                "missing_review_drill",
                f"no review drill on {d.point} (a drill with review_of {d.point!r})",
            )
    planned = {d.point for d in spec.drill_plan if d.recycle}
    for g in sorted(reviewed - planned):
        warn("unplanned_review_drill", f"a drill reviews {g!r}, which the plan doesn't recycle")
    review = sum(t.kind == "review" for t in trans)
    need = min(spec.review_groups, len(spec.review_points))
    if review < need:
        err("too_few_review_groups", f"{review} review translation groups; need {need}")
    # Noun review items are cues somewhere (else they're not drilled this lesson).
    cues = [lng.strip_punct(it.cue) for d in subs for it in d.items]
    for item in spec.noun_items:
        noun = lng.strip_punct(item.noun)
        spaced = lng.pack.hooks.tokenizer == "spaces"
        if not any((lng.contains(c, noun) if spaced else noun in c) for c in cues):
            warn("noun_item_unused", f"noun review item {item.noun!r} is not a drill cue")


def _check_spoken(script: LessonScript, spec: LessonSpec | None, err, warn) -> None:
    """The spoken grammar note (`grammar_spoken`) is heard, not read: nothing that only
    works on paper, every example with its English, about 30-60 seconds."""
    spoken = script.grammar_spoken
    if spoken is None:
        return
    for k, part in enumerate(spoken.parts_in_order()):
        for name, text in (("say", part.say), ("example_en", part.example_en)):
            marks = sorted({c for c in text if c in WRITTEN_ONLY})
            abbrevs = [a for a in WRITTEN_ABBREVIATIONS if a in text.lower()]
            if marks or abbrevs:
                err(
                    "spoken_note_written",
                    f"grammar_spoken[{k}].{name} is read aloud: say it in words, without "
                    f"{' '.join(marks + abbrevs)}: {text!r}",
                )
        if bool(part.example.strip()) != bool(part.example_en.strip()):
            err(
                "spoken_note_example",
                f"grammar_spoken[{k}]: an example and its English go together "
                f"(example {part.example!r}, example_en {part.example_en!r})",
            )
    chars = spoken.chars()
    examples = sum(1 for p in spoken.parts_in_order() if p.example)
    seconds = (chars["narration"] + chars["examples"]) / 14.0 + 1.7 * examples
    if seconds > SPOKEN_NOTE_MAX_S:
        err(
            "spoken_note_long",
            f"grammar_spoken is about {seconds:.0f} s spoken; keep it to 30-60 s "
            "(shorter sentences, fewer examples)",
        )
    elif not SPOKEN_NOTE_S[0] <= seconds <= SPOKEN_NOTE_S[1]:
        warn("spoken_note_length", f"grammar_spoken is about {seconds:.0f} s spoken (30-60 s)")
    if spec is not None and spec.review_points and not spoken.review:
        warn(
            "spoken_note_no_review",
            f"grammar_spoken has no quick review of {', '.join(spec.review_points)}",
        )


# Marks and abbreviations that only work on paper, in text the narrator reads.
WRITTEN_ONLY = set("()[]{}/|=+*<>→←⇒&%#_~^")
WRITTEN_ABBREVIATIONS = ("e.g.", "i.e.", "etc.", "vs.")
SPOKEN_NOTE_S = (25.0, 70.0)  # warn outside (estimated seconds)
SPOKEN_NOTE_MAX_S = 90.0  # error above


# -- target-language words inside English text -----------------------------------------
#
# A lesson word English also uses (piñata, jalapeño) in a translation or gloss failed
# non_english_text whenever the generator forgot to list it in foreign_terms (alex-es
# es-0028, both dry-run chains, attempt 1). The fix is mechanical: a word in English text
# that the lesson itself teaches or says is a target-language term, so it is listed for
# the narrator to voice natively. Anything else non-English still fails the check.


def adopt_foreign_terms(script: LessonScript) -> tuple[LessonScript, list[Issue]]:
    """Add to `foreign_terms` each word with non-English letters in an English field that
    is also a word of the lesson's dialog or a new word's lemma or form."""
    lng = get_language(script.lang)
    if not lng.non_english_marks:
        return script, []
    lesson = {fold_accents(t.lower()) for line in script.dialog for t in lng.tokens(line.text)}
    for w in script.new_words:
        for text in (w.lemma, w.form or ""):
            lesson |= {fold_accents(t.lower()) for t in lng.tokens(text)}
    english = [script.title, script.setting]
    english += [d.translation for d in script.dialog] + [w.gloss for w in script.new_words]
    for drill in script.drills:
        if isinstance(drill, TranslationDrill):
            english += [it.prompt_en for it in drill.items] + [drill.pattern]
    if script.grammar_spoken is not None:
        for part in script.grammar_spoken.parts_in_order():
            english += [part.say, part.example_en]
    have = set(script.foreign_terms) | {s.name for s in script.speakers}
    added: list[str] = []
    for text in english:
        for word in re.findall(r"[^\W\d_]+", text):
            if word not in have and lng.non_english(word) and fold_accents(word.lower()) in lesson:
                have.add(word)
                added.append(word)
    if not added:
        return script, []
    issues = [
        Issue("warning", "foreign_term_added", f"{w!r} in English text is voiced natively")
        for w in added
    ]
    return script.model_copy(update={"foreign_terms": script.foreign_terms + added}), issues


# -- translation groups that repeat other drills ------------------------------------------
#
# The reviewer sends a lesson back when a translation group drills sentences another drill
# already has (alex-es es-0026/0027: "This repeats drills already in the lesson"). That is
# mechanical to find, so it is fixed before review: repeated prompts are dropped while the
# group keeps its minimum size, and what's left is reported for the generator to replace.


def _key(lng: Language, text: str) -> tuple[str, ...]:
    return tuple(fold_accents(t.lower()) for t in lng.tokens(text))


def _repeats(a: tuple[str, ...], b: tuple[str, ...]) -> str:
    """How sentence `a` repeats `b`: "same", "inside" (one is the other with words
    around it, 3+ words), "one word" (4+ words, one word changed, added or dropped), or
    ""."""
    if not a or not b:
        return ""
    if a == b:
        return "same"
    short, long_ = sorted((a, b), key=len)
    n = len(short)
    if n >= 3 and any(long_[i : i + n] == short for i in range(len(long_) - n + 1)):
        return "inside"
    if n >= 4:
        if len(a) == len(b) and sum(x != y for x, y in zip(a, b, strict=True)) == 1:
            return "one word"
        if len(long_) == n + 1 and any(long_[:i] + long_[i + 1 :] == short for i in range(n + 1)):
            return "one word"
    return ""


def _drill_sentences(script: LessonScript) -> list[str]:
    out: list[str] = []
    for d in script.drills:
        if isinstance(d, SubstitutionDrill):
            out += [d.model] + [it.answer for it in d.items]
        elif isinstance(d, ResponseDrill):
            out += [it.answer for it in d.items]
        elif isinstance(d, TransformationDrill):
            out += [s for it in d.items for s in (it.given, it.answer)]
    return [s for s in out if s.strip()]


def dedupe_translations(
    script: LessonScript, spec: LessonSpec | None = None
) -> tuple[LessonScript, list[Issue]]:
    """Translation prompts whose answer repeats another drill's sentence (the same, inside
    it, or one word apart), or another translation prompt's answer exactly, are dropped,
    first to last, while their group keeps `translation_items_per_pattern`'s minimum;
    a later group with the same pattern as an earlier one is dropped while enough groups
    remain. Deterministic, so the reviewer sees no repeats it would send back. Returns
    the script (a copy if anything changed) and what was done or is left: a warning per
    dropped prompt or group, an error per exact repeat that couldn't be dropped."""
    lng = get_language(script.lang)
    lo = spec.translation_items_per_pattern[0] if spec is not None else 1
    need = spec.translation_patterns if spec is not None else 0
    # The point's listed forms (forms.py): an item that is its group's only one on a
    # form stays (alex-es es-0030: the only salgo prompt was dropped as a one-word
    # repeat, and the reviewer sent the lesson back for never practising salgo).
    from .forms import item_forms, lesson_forms

    listed = lesson_forms(spec) if spec is not None and spec.planned else []
    drill_keys = [(_key(lng, s), s) for s in _drill_sentences(script)]
    issues: list[Issue] = []
    seen: set[tuple[str, ...]] = set()
    patterns: set[tuple[str, str]] = set()
    groups = [d for d in script.drills if isinstance(d, TranslationDrill)]
    n_pattern = sum(g.kind != "variation" for g in groups)
    new_drills = []
    changed = False
    for d in script.drills:
        if not isinstance(d, TranslationDrill) or d.kind == "variation":
            # A variation drill varies one model sentence by design.
            new_drills.append(d)
            continue
        pkey = (d.kind, " ".join(_key(lng, d.pattern)))
        if pkey[1] and pkey in patterns and d.kind == "pattern" and n_pattern > need:
            msg = f"dropped a second {d.pattern!r} group"
            issues.append(Issue("warning", "translation_group_dropped", msg))
            n_pattern -= 1
            changed = True
            continue
        patterns.add(pkey)
        items = list(d.items)
        keep = []
        for k, item in enumerate(items):
            key = _key(lng, item.answers[0])
            how, other = "", ""
            if key in seen:
                how, other = "same", "another translation prompt"
            else:
                # The strongest repeat: the same sentence, then inside it, then one word.
                rank = {"same": 0, "inside": 1, "one word": 2}
                found = [(r, s) for dk, s in drill_keys if (r := _repeats(key, dk))]
                if found:
                    how, sentence = min(found, key=lambda f: rank[f[0]])
                    other = repr(sentence)
            left = len(keep) + len(items) - k - 1  # if this one goes
            others = [it.answers[0] for it in keep + items[k + 1 :]]
            sole = [
                f
                for f in item_forms(lng, listed, item.answers[0])
                if not any(f in item_forms(lng, listed, o) for o in others)
            ]
            if how and left >= lo and not sole:
                issues.append(
                    Issue(
                        "warning",
                        "translation_repeat_dropped",
                        f"group {d.pattern!r}: dropped {item.prompt_en!r} "
                        f"({item.answers[0]!r} repeats {other}, {how})",
                    )
                )
                changed = True
                continue
            if how and sole:
                issues.append(
                    Issue(
                        "error",
                        "translation_repeat_sole_form",
                        f"translation group {d.pattern!r}: {item.prompt_en!r} -> "
                        f"{item.answers[0]!r} repeats {other} ({how}), but it is the group's "
                        f"only prompt on {', '.join(sole)}; rewrite it as a new {sole[0]} "
                        "sentence no other drill has",
                    )
                )
            elif how == "same":
                issues.append(
                    Issue(
                        "error",
                        "translation_repeats_drill",
                        f"translation group {d.pattern!r}: {item.answers[0]!r} is already "
                        f"{other}; give this prompt a sentence no other drill has",
                    )
                )
            keep.append(item)
            seen.add(key)
        if len(keep) != len(items):
            d = d.model_copy(update={"items": keep})
        new_drills.append(d)
    if not changed:
        return script, issues
    return script.model_copy(update={"drills": new_drills}), issues


def validate_script(script: LessonScript, spec: LessonSpec | None = None) -> list[Issue]:
    issues: list[Issue] = []
    lng = get_language(script.lang)

    def err(code: str, msg: str) -> None:
        issues.append(Issue("error", code, msg))

    def warn(code: str, msg: str) -> None:
        issues.append(Issue("warning", code, msg))

    # English-only fields
    english_fields: list[tuple[str, str]] = [("title", script.title), ("setting", script.setting)]
    english_fields += [
        (f"dialog[{i}].translation", d.translation) for i, d in enumerate(script.dialog)
    ]
    english_fields += [(f"new_words[{w.lemma}].gloss", w.gloss) for w in script.new_words]
    for drill in script.drills:
        if isinstance(drill, TranslationDrill):
            english_fields += [("translation.prompt_en", it.prompt_en) for it in drill.items]
            english_fields += [("translation.pattern", drill.pattern)]
        elif isinstance(drill, TransformationDrill):
            english_fields += [("transformation.instruction_en", drill.instruction_en)]
    spoken = script.grammar_spoken
    if spoken is not None:
        for k, part in enumerate(spoken.parts_in_order()):
            english_fields += [(f"grammar_spoken[{k}].say", part.say)]
            english_fields += [(f"grammar_spoken[{k}].example_en", part.example_en)]
    # Pronounced natively, so they may use ñ etc.
    native = [t for t in script.native_terms() if lng.native_term(t)]
    for where, text in english_fields:
        for term in native:
            text = text.replace(term, "")
        if lng.non_english(text):
            err("non_english_text", f"{where} must be English only (read by narrator): {text!r}")

    # The scene plan (hidden; the reviewer checks the dialog against it) names real
    # speakers and real lines.
    if script.scene_plan is not None:
        ids = {s.id for s in script.speakers}
        planned = [p.speaker for p in script.scene_plan.speakers]
        for sid in planned:
            if sid not in ids:
                err("scene_plan_speaker", f"scene_plan speaker {sid!r} not in speakers {ids}")
        for sid in sorted(ids - set(planned)):
            err("scene_plan_speaker", f"scene_plan has no goal for speaker {sid!r}")
        for f in script.scene_plan.facts:
            if not 0 <= f.line < len(script.dialog):
                err(
                    "scene_plan_line",
                    f"scene_plan fact {f.fact!r}: line {f.line} is not a dialog line "
                    f"(0-{len(script.dialog) - 1})",
                )

    # New words appear in the dialog
    dialog_text = " ".join(d.text for d in script.dialog)
    dialog_tokens = lng.folded_tokens(dialog_text)
    for w in script.new_words:
        if not lng.has_word([w.form, w.lemma], dialog_text):
            warn(
                "new_word_not_in_dialog",
                f"{w.lemma!r} (form {w.form!r}) not found in dialog; set 'form' to the dialog form",
            )

    # Drills
    for d_i, drill in enumerate(script.drills):
        if isinstance(drill, SubstitutionDrill):
            if len(drill.items) < 2:
                warn("short_drill", f"substitution drill {d_i} has fewer than 2 items")
            for item, base in zip(drill.items, drill.bases(), strict=True):
                if fold_accents(item.answer.lower()) == fold_accents(base.lower()):
                    err(
                        "substitution_unchanged",
                        f"{drill.mode} drill: answer {item.answer!r} doesn't change {base!r}",
                    )
                if drill.mode == lng.noun_drill.mode and (bad := lng.noun_cue_error(item.cue)):
                    err(*bad)
                # Progressive and replacement cues are often lemmas (querer -> quiero),
                # and person cues often drop out (ustedes -> Son maestros.).
                if drill.mode not in (*CHAINED_MODES, "person_number") and not lng.contains(
                    item.answer, item.cue
                ):
                    warn(
                        "cue_not_in_answer",
                        f"cue {item.cue!r} not found in answer {item.answer!r}",
                    )
            if drill.mode == "replacement" and not any(
                _forces_change(lng, base, item) for item, base in zip(
                    drill.items, drill.bases(), strict=True
                )
            ):  # fmt: skip
                warn(
                    "replacement_no_agreement",
                    f"replacement drill {drill.model!r}: no cue changes more than its own "
                    "slot; pick cues that force agreement",
                )
            _check_repeats(lng, drill, err)
        elif isinstance(drill, TranslationDrill):
            for item in drill.items:
                if not item.answers[0].strip():
                    err("empty_answer", f"translation {item.prompt_en!r} has an empty answer")
            if drill.kind == "variation" and not drill.model.strip():
                err("variation_without_model", "a variation drill needs its model sentence")
        elif isinstance(drill, ResponseDrill):
            _check_response(lng, drill, err, warn)
        elif isinstance(drill, TransformationDrill):
            for item in drill.items:
                if fold_accents(lng.strip_punct(item.answer).lower()) == fold_accents(
                    lng.strip_punct(item.given).lower()
                ):
                    err(
                        "transformation_unchanged",
                        f"{drill.from_form} -> {drill.to_form}: {item.answer!r} doesn't "
                        f"change {item.given!r}",
                    )

    for severity, code, message in lng.script_issues(script):
        issues.append(Issue(severity, code, message))  # type: ignore[arg-type]

    # Build-up chunks rejoin to their line
    for i, line in enumerate(script.dialog):
        if line.chunks is not None and lng.chunk_starts(line.text, line.chunks) is None:
            err(
                "chunks_mismatch",
                f"dialog[{i}].chunks {line.chunks!r} don't join back into the line "
                f"{line.text!r} (each chunk whole words, in order, nothing added or left out)",
            )

    # Routine acts: main forms in what the learner says, variants only once introduced.
    from .formulas import check as check_formulas

    for code, msg in check_formulas(script):
        err(code, msg)

    _check_spoken(script, spec, err, warn)

    if spec is None:
        return issues

    # Spec constraints
    lo, hi = spec.dialog_lines
    if not lo <= len(script.dialog) <= hi:
        err("dialog_length", f"dialog has {len(script.dialog)} lines; need {lo}-{hi}")
    for i, line in enumerate(script.dialog):
        n = len(lng.words(line.text))
        if n > spec.max_words_per_line:
            err("line_too_long", f"dialog[{i}] has {n} words (max {spec.max_words_per_line})")
    lo, hi = spec.new_word_budget
    if not lo <= len(script.new_words) <= hi:
        err("new_word_budget", f"{len(script.new_words)} new words; budget is {lo}-{hi}")
    lemmas = {fold_accents(w.lemma.lower()) for w in script.new_words}
    for req in spec.required_words:
        if fold_accents(req.lower()) not in lemmas and not lng.contains(dialog_text, req):
            err("missing_required_word", f"required word {req!r} is not used")
    subs = [d for d in script.drills if isinstance(d, SubstitutionDrill)]
    counts = (
        ()
        if spec.planned
        else (
            ("gender", spec.gender_drills),
            ("measure_word", spec.measure_word_drills),
            ("progressive", spec.progressive_drills),
        )
    )
    for mode, need in counts:
        have = sum(d.mode == mode for d in subs)
        if have < need:
            err(f"too_few_{mode}_drills", f"{have} {mode} substitution drills; need {need}")
    if spec.planned:
        _check_plan(script, spec, lng, err, warn)
        _check_variety(script, spec, lng, err)
    lo, hi = spec.substitution_items
    if spec.gender_cues:
        used = {
            fold_accents(lng.strip_punct(it.cue).lower())
            for d in subs
            if d.mode == "gender"
            for it in d.items
        }
        for cue in spec.gender_cues:
            noun = fold_accents(cue.split(maxsplit=1)[-1].lower())
            if noun not in used:
                warn("gender_cue_unused", f"gender cue {cue!r} is not a cue in the gender drill")
    for d in subs:
        # A person-number drill has one cue per distinct form (Spanish: 4-5), so it
        # may be shorter than the others (feedback 20261109-182656-78f87d).
        d_lo = min(lo, PERSON_NUMBER_MIN_CUES) if d.mode == "person_number" else lo
        d_hi = hi
        if d.review_of:  # a short review drill on an earlier point
            d_lo, d_hi = spec.recycle_items
        if not d_lo <= len(d.items) <= d_hi:
            err(
                "substitution_item_count",
                f"{d.mode} drill {d.model!r} has {len(d.items)} cues; need {d_lo}-{d_hi}",
            )
    trans = [d for d in script.drills if isinstance(d, TranslationDrill) and d.kind != "variation"]
    if len(trans) < spec.translation_patterns:
        err(
            "too_few_translation_patterns",
            f"{len(trans)} translation groups; need {spec.translation_patterns}",
        )
    lo, hi = spec.translation_items_per_pattern
    for d in [d for d in script.drills if isinstance(d, TranslationDrill)]:
        if not lo <= len(d.items) <= hi:
            err(
                "translation_item_count",
                f"translation group {d.pattern!r} has {len(d.items)} prompts; need {lo}-{hi}",
            )
        if not d.pattern:
            warn("translation_pattern_missing", "translation group has no pattern description")
    syllabus = load_syllabus(spec.lang)
    for g in spec.grammar_points:
        if g not in syllabus and g not in spec.grammar_descriptions:
            err("unknown_grammar_point", f"{g!r} is not in the {spec.lang} syllabus")
    allowed = set(spec.grammar_points)
    for i, line in enumerate(script.dialog):
        extra = set(line.grammar_tags) - allowed
        if allowed and extra:
            warn("unplanned_grammar_tag", f"dialog[{i}] tags {sorted(extra)} not in spec")
    # Dialog calibration (docs/DIALOG-CALIBRATION.md): dialogs with today's point on 60%
    # or more of their lines rated 3.4 on average for realism, against 4.3 below that.
    # A warning, not an error: a scene about plans may well need a future form throughout.
    if script.dialog:
        for g in spec.grammar_points:
            share = sum(1 for ln in script.dialog if g in ln.grammar_tags) / len(script.dialog)
            if share >= GRAMMAR_DENSITY_WARN:
                warn(
                    "grammar_point_density",
                    f"{g} is on {share:.0%} of the dialog lines; check each is how a "
                    "speaker would really say it",
                )

    # Known-vocabulary check (token-level until lemmatization lands; warnings only)
    if spec.known_words:
        known = {fold_accents(w.lower()) for w in spec.known_words}
        known |= {fold_accents(w) for w in lng.function_words}
        known |= lemmas | {fold_accents((w.form or "").lower()) for w in script.new_words}
        names = {fold_accents(s.name.lower()) for s in script.speakers}
        names |= {fold_accents(p.lower()) for s in script.speakers for p in s.name.split()}
        unknown = [t for t in lng.unknown_words(dialog_tokens - names, known) if not t.isdigit()]
        if unknown:
            warn("possibly_unknown_tokens", f"tokens not in known/new words: {unknown}")

    return issues
