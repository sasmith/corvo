"""Generate a LessonScript from a LessonSpec with Claude, then review and regenerate.

Flow per attempt:
  1. Generate (a structured call returning LessonScript JSON; see llm.py).
  2. Schema validation + deterministic checks (validate.py).
  3. LLM review as a native-speaker editor for the pinned dialect.
Any errors are sent back with the previous answer so the model revises in context.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .config import LLMConfig
from .langs import get_language
from .llm import Backend, Turn, make_backend
from .schema import LessonScript, LessonSpec
from .syllabus import load_syllabus
from .validate import Issue, validate_script

LESSON_TOOL = "submit_lesson"
REVIEW_TOOL = "submit_review"

_INTRO = (
    "You write short audio language lessons in the tradition of the FSI courses and "
    "Pimsleur, for an adult learner who studies while running or driving. You produce "
    "content only; separate code decides pacing, build-up, repetition, and recall.\n"
    "\n"
    "Write:\n"
    "- A short, natural, everyday dialog between two speakers in the target dialect. "
    "Spoken register; the kind of exchange a person really has. Prefer short lines.\n"
    "- An English translation of each line (natural English, not word-for-word).\n"
    "- Each line's `chunks`: the line cut into the short phrases a speaker says in one "
    "breath (2-5 words each, or a lone interjection), in order, punctuation attached, so "
    "that the chunks joined with single spaces (no spaces in Chinese) give the line back "
    "exactly. Learners build the line up from "
    'these, so cut where a speaker would pause: "Sí, | hace treinta y dos grados." or '
    '"Mañana llueve | y hace veinte grados." Never cut inside a number, a name, or a '
    "set phrase.\n"
)
_GRAMMAR_NOTE = (
    "- A brief grammar note in English (3-5 sentences) on the lesson's grammar points.\n"
)
_TRANSLATION_GROUPS = (
    "- Translation groups. Each group drills one structure (`pattern`, in English, e.g. "
    '"need to + verb") with several English prompts that vary the subject, verb, '
    "object, and polarity (affirmative, negative, question) while keeping the "
    "structure. Start from dialog lines, then recombine. The first answer is the most "
    "natural one; add alternates only if common.\n"
    "\n"
    "Rules:\n"
)
_RULES = (
    "- Stay inside the vocabulary and grammar described in the request. Use the learner's "
    "known words freely; introduce new words only within the budget.\n"
    "- Give speakers voice_role values from: female_1, male_1, female_2, male_2. Never narrator.\n"
)


def system_prompt(lang: str) -> str:
    """The generator's instructions: shared structure, language-specific fragments."""
    lng = get_language(lang)
    return (
        _INTRO
        + lng.prompt_text_extra
        + lng.prompt_new_words
        + _GRAMMAR_NOTE
        + lng.prompt_drills
        + _TRANSLATION_GROUPS
        + lng.prompt_english_only
        + _RULES
        + lng.prompt_names
    )


def review_system(lang: str) -> str:
    return (
        "You are a native-speaker editor and language teacher reviewing a short lesson "
        "for learners. Check the target-language text for: naturalness in the stated "
        "dialect (would a native speaker actually say this?), grammatical correctness, "
        + get_language(lang).review_checks
        + "Report only real problems. "
        'Use severity "error" for anything wrong or clearly unnatural that should be '
        'fixed before a learner memorizes it; "minor" for stylistic nitpicks.\n'
    )


# The Spanish prompts (the default before other languages existed).
SYSTEM_PROMPT = system_prompt("es")
REVIEW_SYSTEM = review_system("es")

REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "location": {"type": "string"},
                    "problem": {"type": "string"},
                    "suggestion": {"type": "string"},
                    "severity": {"type": "string", "enum": ["error", "minor"]},
                },
                "required": ["location", "problem", "severity"],
            },
        }
    },
    "required": ["issues"],
}


class GenerationError(RuntimeError):
    pass


@dataclass
class GenerationReport:
    attempts: int = 0
    accepted: bool = False
    issues: list[str] = field(default_factory=list)
    review_minor: list[str] = field(default_factory=list)
    history: list[list[str]] = field(default_factory=list)
    usage: list[dict[str, Any]] = field(default_factory=list)  # per model call; empty if cached

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempts": self.attempts,
            "accepted": self.accepted,
            "needs_review": not self.accepted,
            "remaining_issues": self.issues,
            "review_minor": self.review_minor,
            "history": self.history,
            "usage": self.usage,
        }


def _strip_discriminators(node: Any) -> Any:
    """Drop pydantic's OpenAPI `discriminator` keyword, which strict JSON Schema validators
    (Claude Code's --json-schema) reject. The `oneOf` branches already differ by their
    `type` const, so nothing is lost."""
    if isinstance(node, dict):
        return {k: _strip_discriminators(v) for k, v in node.items() if k != "discriminator"}
    if isinstance(node, list):
        return [_strip_discriminators(v) for v in node]
    return node


def lesson_tool_schema(lang: str = "es") -> dict[str, Any]:
    """LessonScript's JSON schema, for one language: only its drill modes, and pinyin
    (required) only for Chinese."""
    lng = get_language(lang)
    schema = _strip_discriminators(LessonScript.model_json_schema())
    # The pipeline fills these in from the spec.
    for key in ("id", "review", "topic"):
        schema["properties"].pop(key, None)
        if key in schema.get("required", []):
            schema["required"].remove(key)
    schema["$defs"].pop("ReviewItem", None)  # only used by `review`
    defs = schema["$defs"]
    for name in ("DialogLine", "NewWord"):
        props = defs[name]["properties"]
        if lng.has_pinyin:
            description = lng.reading_field.get(name) or props["pinyin"]["description"]
            props["pinyin"] = {"type": "string", "description": description}
            defs[name]["required"] = [*defs[name].get("required", []), "pinyin"]
        else:
            props.pop("pinyin")
    line = defs["DialogLine"]
    line["properties"]["chunks"] = {
        "type": "array",
        "items": {"type": "string"},
        "description": line["properties"]["chunks"]["description"],
    }
    line["required"] = [*line.get("required", []), "chunks"]
    mode = defs["SubstitutionDrill"]["properties"]["mode"]
    mode["enum"] = [m for m in mode["enum"] if m in ("simple", lng.noun_drill.mode, "progressive")]
    return schema


def spec_prompt(spec: LessonSpec) -> str:
    lo, hi = spec.new_word_budget
    parts = [
        f"Target language: {spec.lang} (dialect: {spec.dialect}). Learner level: {spec.level}.",
        f"Topic: {spec.topic}.",
    ]
    if spec.situation:
        parts.append(f"Situation: {spec.situation}")
    if spec.grammar_points:
        syllabus = load_syllabus(spec.lang)
        lines = []
        for g in spec.grammar_points:
            if g in spec.grammar_descriptions:
                lines.append(f"- {g}: {spec.grammar_descriptions[g]}")
            else:
                p = syllabus.get(g)
                lines.append(
                    f"- {g}: {p.title}. {p.prompt or p.description} e.g. {' / '.join(p.examples)}"
                )
        parts.append(
            "Grammar points to feature (tag dialog lines with these ids in grammar_tags):\n"
            + "\n".join(lines)
        )
    parts.append(f"New words: between {lo} and {hi}.")
    if spec.required_words:
        parts.append(f"Must use these words: {', '.join(spec.required_words)}.")
    if spec.vocabulary_note:
        parts.append(spec.vocabulary_note)
    if spec.known_words:
        parts.append(
            "The learner already knows these words (use them; do not list them as new):\n"
            + ", ".join(spec.known_words)
        )
    elif not spec.vocabulary_note:
        parts.append(
            "Assume a beginner who knows only greetings and the most common function words."
        )
    parts.append(
        f"Dialog: {spec.dialog_lines[0]}-{spec.dialog_lines[1]} lines, "
        f"at most {spec.max_words_per_line} words per line."
    )
    s_lo, s_hi = spec.substitution_items
    t_lo, t_hi = spec.translation_items_per_pattern
    noun = get_language(spec.lang).noun_drill
    parts.append(
        f"Drills: {getattr(spec, noun.spec_field)} {noun.prompt_label} drill(s) and "
        f"{spec.progressive_drills} "
        f"progressive drill(s), each with {s_lo}-{s_hi} cues; then "
        f"{spec.translation_patterns} translation groups of {t_lo}-{t_hi} prompts each."
    )
    if spec.gender_cues and spec.gender_drills:
        parts.append(
            "Gender cues: use each of these in the gender drill, as a bare cue without its "
            f"article: {', '.join(spec.gender_cues)}."
        )
    parts.append("Submit the complete lesson in the required format.")
    return "\n\n".join(parts)


# Spec fields added after lessons were cached; left out of the key while at their
# default so those cached generations still hit.
_LATER_SPEC_FIELDS = {"measure_word_drills": 0, "vocabulary_note": "", "gender_cues": []}


def _spec_hash(spec: LessonSpec, cfg: LLMConfig) -> str:
    # The prompts are part of the key, so changing the instructions regenerates lessons.
    # The backend isn't: the same model gives an equally good lesson.
    dumped = spec.model_dump(mode="json")
    for key, default in _LATER_SPEC_FIELDS.items():
        if dumped.get(key) == default:
            dumped.pop(key)
    payload = json.dumps(
        {
            "spec": dumped,
            "model": cfg.model,
            "prompts": [system_prompt(spec.lang), review_system(spec.lang)],
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:20]


class Generator:
    def __init__(self, cfg: LLMConfig, backend: Backend | None = None) -> None:
        self.cfg = cfg
        self.backend = backend or make_backend(cfg)

    # -- calls -----------------------------------------------------------------

    def review(self, script: LessonScript, spec: LessonSpec) -> list[dict[str, Any]]:
        prompt = (
            f"Dialect: {spec.dialect}. Level: {spec.level}.\n\n"
            f"Lesson JSON:\n{script.model_dump_json(indent=1, exclude={'review'})}"
        )
        data = self.backend.call(
            model=self.cfg.review_model or self.cfg.model,
            system=review_system(spec.lang),
            name=REVIEW_TOOL,
            schema=REVIEW_SCHEMA,
            turns=[("user", prompt)],
            max_tokens=4000,
        )
        return list(data["issues"])

    # -- main loop ---------------------------------------------------------------

    def generate(
        self, spec: LessonSpec, *, use_cache: bool = True, review: bool = True
    ) -> tuple[LessonScript, GenerationReport]:
        cache_path = Path(self.cfg.cache_dir) / f"{_spec_hash(spec, self.cfg)}.json"
        if use_cache and cache_path.exists():
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            report = GenerationReport(**{k: cached["report"][k] for k in ("attempts", "accepted")})
            return LessonScript.model_validate(cached["script"]), report

        report = GenerationReport()
        calls_before = len(getattr(self.backend, "usage", []))
        turns: list[Turn] = [("user", spec_prompt(spec))]
        best: LessonScript | None = None

        for attempt in range(1, self.cfg.max_attempts + 1):
            report.attempts = attempt
            raw = self.backend.call(
                model=self.cfg.model,
                system=system_prompt(spec.lang),
                name=LESSON_TOOL,
                schema=lesson_tool_schema(spec.lang),
                turns=list(turns),
                max_tokens=self.cfg.max_tokens,
            )
            data = {
                **raw,
                "id": spec.id,
                "lang": spec.lang,
                "dialect": spec.dialect,
                "topic": spec.topic,
            }
            if spec.grammar_points:  # the plan decides what the lesson teaches
                data["grammar_points"] = list(spec.grammar_points)
            data["review"] = [r.model_dump() for r in spec.review]

            problems: list[str] = []
            warnings: list[str] = []
            script: LessonScript | None = None
            try:
                script = LessonScript.model_validate(data)
            except ValidationError as e:
                problems = [f"schema: {err['loc']}: {err['msg']}" for err in e.errors()]

            if script is not None:
                best = script
                checks = validate_script(script, spec)
                problems += [str(i) for i in checks if i.severity == "error"]
                warnings = [str(i) for i in checks if i.severity == "warning"]
                if not problems and review:
                    report.review_minor = []
                    for f in self.review(script, spec):
                        line = f"{f.get('location')}: {f.get('problem')}"
                        if f.get("suggestion"):
                            line += f" (suggest: {f['suggestion']})"
                        if f.get("severity") == "error":
                            problems.append(f"[review] {line}")
                        else:
                            report.review_minor.append(line)

            report.history.append(problems)
            report.issues = problems + warnings
            if not problems and script is not None:
                report.accepted = True
                break

            turns += [
                ("assistant", raw),
                (
                    "user",
                    "Please fix these problems and submit the full corrected lesson again:\n- "
                    + "\n- ".join(problems),
                ),
            ]

        report.usage = list(getattr(self.backend, "usage", [])[calls_before:])
        if best is None:
            raise GenerationError(
                f"No schema-valid lesson after {report.attempts} attempts: {report.history[-1]}"
            )
        if report.accepted:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps(
                    {"script": best.model_dump(mode="json"), "report": report.to_dict()},
                    ensure_ascii=False,
                    indent=1,
                ),
                encoding="utf-8",
            )
        return best, report


def issues_text(issues: list[Issue]) -> str:
    return "\n".join(str(i) for i in issues) or "No issues."
