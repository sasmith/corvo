"""Deterministic checks on a LessonScript.

Errors are fed back to the generator for regeneration; warnings are reported.
Lexical checks here are token-level (no lemmatizer yet); M3 adds spaCy-based
lemma checks against the learner's known vocabulary.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .langs import fold_accents, get_language
from .langs.es import ARTICLES as ARTICLES_ES
from .langs.es import FUNCTION_WORDS as FUNCTION_WORDS_ES
from .schema import LessonScript, LessonSpec, SubstitutionDrill, TranslationDrill
from .syllabus import load_syllabus

Severity = Literal["error", "warning"]

__all__ = ["ARTICLES_ES", "FUNCTION_WORDS_ES", "Issue", "validate_script"]


@dataclass
class Issue:
    severity: Severity
    code: str
    message: str

    def __str__(self) -> str:
        return f"[{self.severity}] {self.code}: {self.message}"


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
    # Pronounced natively, so they may use ñ etc.
    native = [t for t in script.native_terms() if lng.native_term(t)]
    for where, text in english_fields:
        for term in native:
            text = text.replace(term, "")
        if lng.non_english(text):
            err("non_english_text", f"{where} must be English only (read by narrator): {text!r}")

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
                # Progressive cues are often lemmas (querer -> quiero), so don't require them.
                if drill.mode != "progressive" and not lng.contains(item.answer, item.cue):
                    warn(
                        "cue_not_in_answer",
                        f"cue {item.cue!r} not found in answer {item.answer!r}",
                    )
        elif isinstance(drill, TranslationDrill):
            for item in drill.items:
                if not item.answers[0].strip():
                    err("empty_answer", f"translation {item.prompt_en!r} has an empty answer")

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
        ("gender", spec.gender_drills),
        ("measure_word", spec.measure_word_drills),
        ("progressive", spec.progressive_drills),
    )
    for mode, need in counts:
        have = sum(d.mode == mode for d in subs)
        if have < need:
            err(f"too_few_{mode}_drills", f"{have} {mode} substitution drills; need {need}")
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
        if not lo <= len(d.items) <= hi:
            err(
                "substitution_item_count",
                f"{d.mode} drill {d.model!r} has {len(d.items)} cues; need {lo}-{hi}",
            )
    trans = [d for d in script.drills if isinstance(d, TranslationDrill)]
    if len(trans) < spec.translation_patterns:
        err(
            "too_few_translation_patterns",
            f"{len(trans)} translation groups; need {spec.translation_patterns}",
        )
    lo, hi = spec.translation_items_per_pattern
    for d in trans:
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
