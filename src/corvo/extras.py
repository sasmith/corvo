"""Extra listening: drill-free stories and dialogs made from words the learner knows.

The lessons teach and drill, and pacing caps how many arrive. Extras add listening on
the side (comprehensible input, about 3-5 minutes each), in two formats that alternate:

- story: a short story or monologue told in the target language by a narrator speaker,
  with one character's own words; the narrator frames, the character talks;
- dialog: a longer conversation than a lesson's, with no build-up and no drills.

What goes in (plan_extra): about 95% known words; the due words and lesson lines and the
due grammar points brought back in context; at most `extras.new_words` new words, which
the English narrator glosses once before the listening; and, for continuity, the recent
lessons' scenes and characters. The text goes through the same pipeline as a lesson's
dialog (generator, deterministic checks, the native-speaker reviewer, with the dialog
calibration rules), without drills, so it costs less.

How they're made: an "Make an extra" press on the course page (POST
/courses/<c>/extra, at most `extras.daily_on_demand` a UTC day per course) or, with
`[extras] per_lesson = 1 | 2`, after each new lesson. Either queues a worker run
(aws_lambda.work, `{"course", "extra": "on_demand" | "per_lesson", "of"}`) that calls
run_extra.

What they are: an episode "es-0028-x1" (the n-th extra after lesson es-0028), in the
feed as a bonus episode "Extra: <title>" (GUID <guid_prefix>-es-0028-x1) and on the
page and in the player marked "Extra: ...". They never count toward pacing
(cloud.due), have their own Listened marks, no flashcards, and a failed one never holds
the course (its files go to review/<id>/attempt-n/ and status.json is untouched). Their
spend is logged as kind "extra" and counts in the caps (spend.py). What they use is
logged in the state (state.record_extra) and changes no schedule.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from . import manifest
from .config import Config, LLMConfig
from .generate import (
    COHERENCE_REVIEW,
    COHERENCE_RULE,
    REVIEW_MAX_TOKENS,
    REVIEW_SCHEMA,
    REVIEW_TOOL,
    STYLE_MINOR,
    GenerationError,
    GenerationReport,
    lesson_tool_schema,
    review_issues,
)
from .langs import fold_accents, get_language
from .llm import Backend, Turn, make_backend
from .schema import ExtraFormat, LessonScript
from .state import LearnerState
from .storage import Storage
from .validate import Issue, adopt_foreign_terms, validate_script

log = logging.getLogger("corvo")

EXTRA_TOOL = "submit_extra"
FORMATS: tuple[ExtraFormat, ...] = ("story", "dialog")
# Lines and words per line for about 3-5 minutes at the voices' own speed (measured on
# the alex-es samples, docs/EXTRAS.md).
LINES: dict[str, tuple[int, int]] = {"story": (28, 40), "dialog": (40, 56)}
MAX_WORDS: dict[str, int] = {"story": 26, "dialog": 18}
NARRATOR_ID = "N"
NARRATOR_SHARE = (0.2, 0.65)  # of a story's lines
# Share of the running words that must be known (or glossed, or a name). Token-level:
# an inflected form counts as known when the learner has heard it in a lesson line.
COVERAGE_ERROR = 0.85
COVERAGE_WARN = 0.92
GRAMMAR_SHARE_WARN = 0.6  # as validate.GRAMMAR_DENSITY_WARN
REQUESTS = ("extras", "requests.json")
LAST = ("extras", "status.json")


class ExtraRefused(RuntimeError):
    def __init__(self, message: str, status: int = 429) -> None:
        super().__init__(message)
        self.status = status


class NothingToExtend(RuntimeError):
    """No lesson yet to follow."""


class ExtraSpec(BaseModel):
    """What plan_extra asks the generator for."""

    id: str
    of: str
    lang: str
    dialect: str
    level: str
    format: ExtraFormat
    lines: tuple[int, int]
    max_words_per_line: int
    new_words_max: int = 3
    known_words: list[str] = Field(default_factory=list)
    known_forms: list[str] = Field(
        default_factory=list,
        description="Word forms heard in the lessons' lines (for the coverage check).",
    )
    vocabulary_note: str = ""
    known_grammar: list[str] = Field(default_factory=list, description="'id: title' lines.")
    due_grammar: list[str] = Field(default_factory=list, description="Point ids to bring back.")
    grammar_descriptions: dict[str, str] = Field(default_factory=dict)
    due_items: list[str] = Field(default_factory=list, description="'target = English' lines.")
    recent: list[str] = Field(default_factory=list, description="Recent lessons, as text.")
    earlier_extras: list[str] = Field(default_factory=list, description="Their titles.")


# -- planning --------------------------------------------------------------------------


def next_number(of: str, taken: list[str]) -> int:
    """The next free n for "<of>-x<n>" among `taken` ids."""
    used = [p[1] for t in taken if (p := manifest.extra_parts(t)) and p[0] == of]
    return max(used, default=0) + 1


def pick_format(state: LearnerState, lang: str) -> ExtraFormat:
    """Alternate: a story first, then whichever the last extra wasn't."""
    done = state.extras(lang)
    if not done:
        return "story"
    return "dialog" if done[-1]["format"] == "story" else "story"


def _lesson_text(script: LessonScript) -> str:
    names = ", ".join(f"{s.name} ({s.voice_role.split('_')[0]})" for s in script.speakers)
    lines = "\n".join(f"  {script.speaker(d.speaker).name}: {d.text}" for d in script.dialog)
    return f'{script.id} "{script.title}": {script.setting} Speakers: {names}.\n{lines}'


def plan_extra(
    state: LearnerState,
    cfg: Config,
    *,
    taken: list[str] | None = None,
    of: str | None = None,
    fmt: ExtraFormat | None = None,
    recall: dict[str, Any] | None = None,
) -> ExtraSpec:
    """The next extra after lesson `of` (default: the latest lesson). `taken`: ids
    already published (the manifest), so the number is new."""
    from .syllabus import load_syllabus

    lang = cfg.lang
    lessons = state.lessons(lang)
    if not lessons:
        raise NothingToExtend("no lesson yet: extras follow the lessons")
    ids = [lsn.id for lsn in lessons]
    of = of or ids[-1]
    if of not in ids:
        raise NothingToExtend(f"no lesson {of}")
    taken = list(taken or []) + [e["id"] for e in state.extras(lang)]
    n = next_number(of, taken)
    fmt = fmt or pick_format(state, lang)
    syllabus = load_syllabus(lang)
    known = state.known_grammar(lang)
    order = {p.id: i for i, p in enumerate(syllabus.points)}
    known_lines = [f"{p.id}: {p.title}" for p in syllabus.points if p.id in known]
    # Grammar to bring back: what the recycling schedule has due, then the latest
    # lesson's own points (the freshest, most worth hearing again).
    upcoming = state.next_seq(lang)
    due_points = [
        c.point for c in state.grammar_schedule(lang) if c.due_seq <= upcoming and c.point in order
    ][:2]
    scripts = {r[0]: r[1] for r in _scripts(state, lang, ids[-3:])}
    latest = scripts.get(of) or scripts.get(ids[-1])
    for g in latest.grammar_points if latest else []:
        if g not in due_points and g in order:
            due_points.append(g)
    descriptions = {}
    for g in due_points:
        p = syllabus.get(g)
        descriptions[g] = f"{p.title}. {p.prompt or p.description} e.g. {' / '.join(p.examples)}"
    due = state.due(lang, 12, recall)
    phrases = {i.id: i for i in state.items(lang, "phrase")}
    known_forms: set[str] = set()
    lng = get_language(lang)
    for i in phrases.values():
        known_forms |= lng.folded_tokens(i.answer)
    for lsn in scripts.values():
        known_forms |= lng.folded_tokens(" ".join(d.text for d in lsn.dialog))
    nxt = syllabus.next_points(known, n=1)
    point = nxt[0] if nxt else syllabus.points[-1]
    level = f"{point.level} ({point.band})" if point.band else point.level
    recent = [_lesson_text(scripts[i]) for i in ids[-2:] if i in scripts]
    return ExtraSpec(
        id=manifest.extra_id(of, n),
        of=of,
        lang=lang,
        dialect=syllabus.dialect,
        level=level,
        format=fmt,
        lines=LINES[fmt],
        max_words_per_line=MAX_WORDS[fmt],
        new_words_max=cfg.extras.new_words,
        known_words=state.known_words(lang),
        known_forms=sorted(known_forms),
        vocabulary_note=lng.vocabulary_note(point.band),
        known_grammar=known_lines,
        due_grammar=due_points,
        grammar_descriptions=descriptions,
        due_items=[f"{i.answer} = {i.prompt_en}" for i in due],
        recent=recent,
        earlier_extras=[f"{e['id']} ({e['format']}): {e['title']}" for e in state.extras(lang)][
            -6:
        ],
    )


def _scripts(state: LearnerState, lang: str, ids: list[str]) -> list[tuple[str, LessonScript]]:
    with state._db() as db:  # noqa: SLF001  (read-only, one query)
        marks = ",".join("?" * len(ids))
        rows = db.execute(
            f"SELECT id, script_json FROM lessons WHERE lang = ? AND id IN ({marks})",
            (lang, *ids),
        ).fetchall()
    out = []
    for lid, raw in rows:
        try:
            out.append((lid, LessonScript.model_validate_json(raw)))
        except ValueError:
            continue
    return out


# -- prompts -----------------------------------------------------------------------------

_INTRO = (
    "You write extra listening for an adult learning a language by ear, who studies while "
    "running or driving. It is comprehensible input, not a lesson: no drills, no "
    "explanations, no repetition for practice. Separate code reads the title and setting "
    "in English first, glosses the new words in English once, and then plays your text "
    "straight through at natural speed.\n"
    "\n"
    "Write:\n"
    "- First, a brief `scene_plan` (hidden from the learner; short English phrases): each "
    "speaker's reason for being there, their goal and what they know at the start; the "
    "`flow`, the steps the story or scene really goes through in order; the facts it "
    "establishes, one per line that adds one. Then write the text against it.\n"
    "- Every line in natural, spoken target-language text in the dialect, with a natural "
    "English translation and the `grammar_tags` of the grammar points it uses (from the "
    "request's lists).\n"
)
_STORY = (
    '- Format: a STORY. Two speakers: a narrator with id "N" (named "{narrator}"; a '
    "voice role like any speaker's) who tells it in the target language, and one "
    "character who speaks in their own words (a monologue: telling someone about their "
    "day, leaving a voice message, thinking aloud while doing something). The narrator "
    "frames and moves the story on (where we are, what happens, what the character does); "
    "the character's lines are what they say. Between a fifth and two thirds of the lines "
    "are the narrator's. Simple, vivid, concrete events in order, with a small turn and an "
    "ending; past or present tense consistently for the narration. The narrator never "
    "answers the character; when the character talks to someone, the narrator says who, "
    'and reports the other person\'s words in a framed line ("Carmen dice: ..."). Whatever '
    "the ending needs (who has what, where it is, why someone is tired) is set up earlier "
    "in the story.\n"
)
_DIALOG = (
    "- Format: a DIALOG between two speakers, longer than a lesson's: a whole scene with a "
    "beginning, a turn or problem, and an end. Spoken register; mostly short lines.\n"
)
_RULES = (
    "- Level: the listener should understand about 95% of the words. Use the learner's "
    "known words freely, in any regular form, and the grammar they know (the request lists "
    "it); stay away from structures they haven't met. At most {new} new words, each one "
    "listed in `new_words` with its lemma, the `form` used and a short English gloss; "
    "every other word must be known or obviously guessable (a name, an international "
    "word). Repeat the new words a couple of times so they stick.\n"
    "- Bring back the due words, lines and grammar points the request lists, where they "
    "fit the story naturally; never force one in. A grammar point on no more than about "
    "half of the lines.\n"
    "- Continuity: prefer continuing the recent lessons' scenes and characters (what "
    "happened next, the same people another day, someone in the scene telling about "
    "it), with a plot of its own; never retell the lesson. Don't repeat an earlier extra.\n"
    "- Give speakers voice_role values from: female_1, male_1, female_2, male_2, each a "
    "different one. Never narrator.\n"
)


def system_prompt(lang: str, fmt: ExtraFormat) -> str:
    lng = get_language(lang)
    narrator = "Narradora" if lang == "es" else "Narrator"
    form = _STORY.replace("{narrator}", narrator) if fmt == "story" else _DIALOG
    return (
        _INTRO
        + form
        + lng.prompt_text_extra
        + lng.prompt_new_words
        + _RULES
        + lng.prompt_english_only
        + COHERENCE_RULE
        + lng.prompt_names
    )


_STORY_REVIEW = (
    "For a story, also check: the narrator only frames and moves it on, in one tense "
    "throughout; the character's lines are what that person would say; the events follow "
    "on from each other and end somewhere. "
)


def review_system(lang: str) -> str:
    return (
        "You are a native-speaker editor and language teacher reviewing extra listening "
        "(a story or a dialog, no drills) for a learner. Check the target-language text for: "
        "naturalness in the stated dialect (would a native speaker actually say this?), "
        "grammatical correctness, translation accuracy, register consistency (tú vs usted "
        "and the like), and level: words or structures well beyond what the request says "
        "the learner knows, other than the listed new words, are errors. "
        + _STORY_REVIEW
        + COHERENCE_REVIEW
        + "Report only real problems. "
        'Use severity "error" for anything wrong or clearly unnatural that should be '
        'fixed before a learner hears it; "minor" for stylistic nitpicks. '
        + STYLE_MINOR
        # Heard once on the side, never memorized or drilled (unlike a lesson's lines).
        + "Also minor here: a detail that is only less typical than another (a price, a "
        "way of paying, a time), a line that is plain or a little redundant, and a small "
        "gap a listener fills in without noticing. Errors stay errors: wrong or clearly "
        "unnatural target-language text, another region's form, a translation that says "
        "something else, words or structures beyond the learner, and contradictions or "
        "confusions a listener would notice.\n"
    )


def tool_schema(lang: str) -> dict[str, Any]:
    """A lesson's tool schema without the lesson parts: drills, grammar notes, review,
    build-up chunks."""
    schema = lesson_tool_schema(lang, planned=False)
    props = schema["properties"]
    for key in ("drills", "grammar_note", "grammar_spoken", "grammar_points"):
        props.pop(key, None)
        if key in schema.get("required", []):
            schema["required"].remove(key)
    for name in (
        "SubstitutionDrill", "SubstitutionItem", "TranslationDrill", "TranslationItem",
        "ResponseDrill", "ResponseItem", "TransformationDrill", "TransformationItem",
        "SpokenGrammar", "SpokenPart",
    ):  # fmt: skip
        schema["$defs"].pop(name, None)
    line = schema["$defs"]["DialogLine"]
    line["properties"].pop("chunks", None)
    line["required"] = [r for r in line.get("required", []) if r != "chunks"]
    return schema


def spec_prompt(spec: ExtraSpec) -> str:
    lo, hi = spec.lines
    parts = [
        f"Target language: {spec.lang} (dialect: {spec.dialect}). Learner level: {spec.level}.",
        f"Format: {spec.format}. {lo}-{hi} lines, at most {spec.max_words_per_line} words "
        "per line (about 3-5 minutes spoken).",
        f"New words: at most {spec.new_words_max}.",
    ]
    if spec.recent:
        parts.append(
            "Recent lessons (continue their scenes or characters where it works):\n"
            + "\n\n".join(spec.recent)
        )
    if spec.earlier_extras:
        parts.append("Earlier extras (don't repeat them): " + "; ".join(spec.earlier_extras))
    if spec.due_grammar:
        parts.append(
            "Grammar points to bring back (tag the lines that use them):\n"
            + "\n".join(f"- {g}: {spec.grammar_descriptions.get(g, '')}" for g in spec.due_grammar)
        )
    if spec.known_grammar:
        parts.append(
            "Grammar the learner knows (stay inside it; tag lines with these ids where they "
            "use one):\n" + "\n".join(f"- {g}" for g in spec.known_grammar)
        )
    if spec.due_items:
        parts.append(
            "Due words and lines to bring back where they fit:\n"
            + "\n".join(f"- {i}" for i in spec.due_items)
        )
    if spec.vocabulary_note:
        parts.append(spec.vocabulary_note)
    parts.append(
        "The learner already knows these words (use them; do not list them as new):\n"
        + ", ".join(spec.known_words)
    )
    parts.append("Submit the complete text in the required format.")
    return "\n\n".join(parts)


# -- checks -------------------------------------------------------------------------------


def _inflected(token: str, known: set[str]) -> bool:
    """A regular form of a known word (spaced languages, by spelling): a plural, the
    other gender, or a regular verb form ("caminan" from "caminar"). Irregular forms
    still count as unknown, so coverage errs low."""
    for cut, add in (("s", ""), ("es", ""), ("a", "o"), ("as", "o"), ("os", "o")):
        if token.endswith(cut) and token[: -len(cut)] + add in known:
            return True
    for lemma in known:
        if len(lemma) >= 6 and lemma[-2:] in ("ar", "er", "ir"):
            stem = lemma[:-2]
            if token.startswith(stem) and len(token) - len(stem) <= 4:
                return True
    return False


def coverage(script: LessonScript, spec: ExtraSpec) -> tuple[float, list[str]]:
    """Share of the running words that are known (a known word or a regular form of
    one, a form heard in a lesson line, a function word), glossed, or a name; and the
    others."""
    lng = get_language(script.lang)
    known = {fold_accents(w.lower()) for w in spec.known_words}
    known |= {fold_accents(w) for w in spec.known_forms}
    known |= {fold_accents(w) for w in lng.function_words}
    for w in script.new_words:
        known |= {fold_accents(w.lemma.lower()), fold_accents((w.form or "").lower())}
        known |= lng.folded_tokens(w.form or w.lemma)
    for s in script.speakers:
        known |= lng.folded_tokens(s.name)
    tokens = [fold_accents(t) for d in script.dialog for t in lng.tokens(d.text)]
    tokens = [t for t in tokens if not t.isdigit()]
    if not tokens:
        return 1.0, []
    spaced = lng.pack.hooks.tokenizer == "spaces"
    lemmas = {fold_accents(w.lower()) for w in spec.known_words} | {
        fold_accents(w.lemma.lower()) for w in script.new_words
    }
    unknown = [t for t in tokens if t not in known and not (spaced and _inflected(t, lemmas))]
    return 1 - len(unknown) / len(tokens), sorted(set(unknown))


def validate_extra(script: LessonScript, spec: ExtraSpec) -> list[Issue]:
    """validate_script's checks that apply without drills, then the extra's own: length,
    speakers, new words, known-word coverage, grammar density."""
    issues = validate_script(script, None)
    lng = get_language(script.lang)

    def err(code: str, msg: str) -> None:
        issues.append(Issue("error", code, msg))

    def warn(code: str, msg: str) -> None:
        issues.append(Issue("warning", code, msg))

    lo, hi = spec.lines
    n = len(script.dialog)
    if not lo <= n <= hi:
        err("extra_length", f"{n} lines; need {lo}-{hi}")
    for i, line in enumerate(script.dialog):
        words = len(lng.words(line.text))
        if words > spec.max_words_per_line:
            err("line_too_long", f"line {i} has {words} words (max {spec.max_words_per_line})")
    if len(script.new_words) > spec.new_words_max:
        err(
            "new_word_budget",
            f"{len(script.new_words)} new words; at most {spec.new_words_max}",
        )
    roles = [s.voice_role for s in script.speakers]
    if len(set(roles)) != len(roles):
        err("voice_roles", f"each speaker needs a different voice_role: {roles}")
    if "narrator" in roles:
        err("voice_roles", "no speaker may have voice_role narrator")
    ids = [s.id for s in script.speakers]
    if spec.format == "story":
        if len(ids) != 2 or NARRATOR_ID not in ids:
            err("story_speakers", f'a story has the narrator "N" and one character: {ids}')
        elif n:
            share = sum(1 for d in script.dialog if d.speaker == NARRATOR_ID) / n
            if not NARRATOR_SHARE[0] <= share <= NARRATOR_SHARE[1]:
                err(
                    "story_narration",
                    f"the narrator has {share:.0%} of the lines; keep it between "
                    f"{NARRATOR_SHARE[0]:.0%} and {NARRATOR_SHARE[1]:.0%}",
                )
    elif len(ids) < 2:
        err("dialog_speakers", f"a dialog needs two speakers: {ids}")
    share, unknown = coverage(script, spec)
    if share < COVERAGE_ERROR:
        err(
            "coverage",
            f"only {share:.0%} of the words are known or glossed (need about 95%); "
            f"replace these with known words or gloss them: {unknown[:30]}",
        )
    elif share < COVERAGE_WARN:
        warn("coverage", f"{share:.0%} of the words known or glossed; others: {unknown[:30]}")
    if n:
        for g in sorted({t for d in script.dialog for t in d.grammar_tags}):
            on = sum(1 for d in script.dialog if g in d.grammar_tags) / n
            if on >= GRAMMAR_SHARE_WARN:
                warn("grammar_point_density", f"{g} is on {on:.0%} of the lines")
    return issues


# -- generation -----------------------------------------------------------------------


class ExtraGenerator:
    def __init__(
        self, cfg: LLMConfig, backend: Backend | None = None, attempts: int | None = None
    ) -> None:
        self.cfg = cfg
        self.backend = backend or make_backend(cfg)
        self.attempts = attempts or cfg.max_attempts

    def review(
        self,
        script: LessonScript,
        spec: ExtraSpec,
        followup: tuple[list[str], list[int]] | None = None,
    ) -> list[dict[str, Any]]:
        """The native reviewer. On a follow-up (`followup` = the last review's errors
        and the lines changed since), it checks those fixes and the changed lines only:
        a full re-read finds new nitpicks every time and never converges."""
        prompt = (
            f"Dialect: {spec.dialect}. Level: {spec.level}. Format: {spec.format}.\n\n"
            "Grammar the learner knows: " + "; ".join(spec.known_grammar) + "\n\n"
            "Glossed new words: "
            + (", ".join(f"{w.lemma} ({w.gloss})" for w in script.new_words) or "none")
            + "\n\nText JSON:\n"
            + script.model_dump_json(indent=1, exclude={"extra", "review"})
        )
        if followup is not None:
            errors, changed = followup
            prompt += (
                "\n\nThis is a revision. Your last review found these errors:\n- "
                + "\n- ".join(errors)
                + "\n\nThe lines changed since (numbers in the text above, from 0): "
                + (", ".join(map(str, changed)) or "none")
                + ".\n\nReport as errors only: a listed error that is still there, and a "
                "problem the changes brought in (in a changed line, or between a changed "
                "line and the rest of the text). Lines that didn't change were already "
                "reviewed; don't report them again unless a change broke them."
            )
        data = self.backend.call(
            model=self.cfg.review_model or self.cfg.model,
            system=review_system(spec.lang),
            name=REVIEW_TOOL,
            schema=REVIEW_SCHEMA,
            turns=[("user", prompt)],
            max_tokens=REVIEW_MAX_TOKENS,
        )
        return review_issues(data)

    def generate(
        self, spec: ExtraSpec, *, review: bool = True
    ) -> tuple[LessonScript, GenerationReport]:
        """Write the text, then check and review it; after the first schema-valid text,
        each retry asks only for the changes the problems need (EDIT_TOOL), which costs
        a fraction of rewriting a 4-minute text and doesn't bring new problems into the
        lines that were fine."""
        report = GenerationReport()
        before = len(getattr(self.backend, "usage", []))
        turns: list[Turn] = [("user", spec_prompt(spec))]
        best: LessonScript | None = None
        current: dict[str, Any] | None = None  # the last schema-valid text
        # The last review's errors and the lines it saw: later reviews check the fixes.
        reviewed: tuple[list[str], list[dict[str, Any]]] | None = None
        problems: list[str] = []
        for attempt in range(1, self.attempts + 1):
            report.attempts = attempt
            system = system_prompt(spec.lang, spec.format)
            if current is None:
                raw = self.backend.call(
                    model=self.cfg.model,
                    system=system,
                    name=EXTRA_TOOL,
                    schema=tool_schema(spec.lang),
                    turns=list(turns),
                    max_tokens=self.cfg.max_tokens,
                )
            else:
                edit = self.backend.call(
                    model=self.cfg.model,
                    system=system,
                    name=EDIT_TOOL,
                    schema=edit_schema(spec.lang),
                    turns=[("user", edit_prompt(spec, current, problems))],
                    max_tokens=self.cfg.max_tokens,
                )
                try:
                    raw = apply_changes(current, edit)
                except ValueError as e:
                    problems = [f"changes: {e}"] + [p for p in problems if p.startswith("[")]
                    report.history.append(problems)
                    report.issues = problems
                    continue
            data = {
                **raw,
                "id": spec.id,
                "lang": spec.lang,
                "dialect": spec.dialect,
                "topic": "extra",
                "extra": {"format": spec.format, "of": spec.of},
                "drills": [],
            }
            problems = []
            warnings: list[str] = []
            script: LessonScript | None = None
            try:
                script = LessonScript.model_validate(data)
            except ValidationError as e:
                problems = [f"schema: {x['loc']}: {x['msg']}" for x in e.errors()]
            if script is not None and script.scene_plan is None:
                problems.append("schema: scene_plan: write the scene plan before the text")
            if script is not None:
                current = raw
                script, adopted = adopt_foreign_terms(script)
                best = script
                checks = adopted + validate_extra(script, spec)
                problems += [str(i) for i in checks if i.severity == "error"]
                warnings = [str(i) for i in checks if i.severity == "warning"]
                if not problems and review:
                    report.review_minor = []
                    followup = None
                    if reviewed is not None:
                        seen = {(d.get("speaker"), d.get("text")) for d in reviewed[1]}
                        changed = [
                            i
                            for i, d in enumerate(raw.get("dialog", []))
                            if (d.get("speaker"), d.get("text")) not in seen
                        ]
                        followup = (reviewed[0], changed)
                    found = self.review(script, spec, followup)
                    errors = []
                    for f in found:
                        line = f"{f.get('location')}: {f.get('problem')}"
                        if f.get("suggestion"):
                            line += f" (suggest: {f['suggestion']})"
                        if f.get("severity") == "error":
                            problems.append(f"[review] {line}")
                            errors.append(line)
                        else:
                            report.review_minor.append(line)
                    reviewed = (errors, list(raw.get("dialog", [])))
            report.history.append(problems)
            report.issues = problems + warnings
            if not problems and script is not None:
                report.accepted = True
                break
            if current is None:  # not even schema-valid: write it again
                turns += [
                    ("assistant", raw),
                    (
                        "user",
                        "Please fix these problems and submit the full text again:\n- "
                        + "\n- ".join(problems),
                    ),
                ]
        report.usage = list(getattr(self.backend, "usage", [])[before:])
        if best is None:
            raise GenerationError(
                f"No schema-valid extra after {report.attempts} attempts: {report.history[-1]}"
            )
        return best, report


EDIT_TOOL = "submit_changes"


def edit_schema(lang: str) -> dict[str, Any]:
    """The changes to the current text: line edits, and optionally a new title, setting
    or new-word list."""
    full = tool_schema(lang)
    line_props = dict(full["$defs"]["DialogLine"]["properties"])
    return {
        "type": "object",
        "properties": {
            "changes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "op": {"type": "string", "enum": ["replace", "insert_after", "delete"]},
                        "line": {
                            "type": "integer",
                            "description": "The line's number in the current text (for "
                            "insert_after, -1 puts the new line first).",
                        },
                        **{k: v for k, v in line_props.items()},
                    },
                    "required": ["op", "line"],
                },
            },
            "title": {"type": "string", "description": "Only if it changes."},
            "setting": {"type": "string", "description": "Only if it changes."},
            "speakers": {
                **full["properties"]["speakers"],
                "description": "All the speakers, only if they change.",
            },
            "new_words": {
                **full["properties"]["new_words"],
                "description": "The whole new-word list, only if it changes.",
            },
        },
        "required": ["changes"],
        "$defs": {k: v for k, v in full["$defs"].items() if k in ("NewWord", "Speaker")},
    }


def edit_prompt(spec: ExtraSpec, current: dict[str, Any], problems: list[str]) -> str:
    shown = {
        "title": current.get("title"),
        "setting": current.get("setting"),
        "speakers": current.get("speakers"),
        "new_words": current.get("new_words", []),
        "lines": [{"line": i, **line} for i, line in enumerate(current.get("dialog", []))],
    }
    return (
        spec_prompt(spec).removesuffix("Submit the complete text in the required format.")
        + "\n\nThis is the current text, each line numbered:\n"
        + json.dumps(shown, ensure_ascii=False, indent=0)
        + "\n\nFix these problems by submitting only the changes: replace a line (its "
        "number and the whole new line), insert a line after one (-1: at the start), or "
        "delete one. Line numbers are the ones above. Change only what the problems need, "
        "and whatever has to change with it (a translation, a later line that refers "
        "back, the new-word list when a new word comes or goes); every other line stays "
        "as it is.\n- " + "\n- ".join(problems)
    )


def apply_changes(current: dict[str, Any], edit: dict[str, Any]) -> dict[str, Any]:
    """The text with `edit`'s changes made. Line numbers refer to `current`; raises
    ValueError on a number that isn't a line or a line given twice."""
    lines = list(current.get("dialog", []))
    n = len(lines)
    changes = list(edit.get("changes") or [])
    if not changes and not any(k in edit for k in ("title", "setting", "new_words", "speakers")):
        raise ValueError("no changes given")
    seen: set[int] = set()
    for c in changes:
        i = c.get("line")
        lo = -1 if c.get("op") == "insert_after" else 0
        if not isinstance(i, int) or not lo <= i < n:
            raise ValueError(f"line {i!r} isn't a line of the text (0-{n - 1})")
        if c.get("op") in ("replace", "delete"):
            if i in seen:
                raise ValueError(f"line {i} is changed twice")
            seen.add(i)
    fields = ("speaker", "text", "translation", "pinyin", "grammar_tags")
    # From the last line back, so every number still means the current text's line;
    # at one number, an insertion (after it) goes before its replacement or deletion.
    order = {"insert_after": 0, "replace": 1, "delete": 1}
    inserts: dict[int, list[dict[str, Any]]] = {}
    for c in changes:
        if c.get("op") == "insert_after":
            inserts.setdefault(c["line"], []).append(c)
    for c in sorted(changes, key=lambda c: (-c["line"], order.get(c.get("op"), 1))):
        i, op = c["line"], c.get("op")
        new = {k: c[k] for k in fields if k in c}
        if op == "insert_after":
            continue
        if op == "delete":
            lines[i] = None
        elif op == "replace":
            lines[i] = {**lines[i], **new}
        else:
            raise ValueError(f"unknown op {op!r}")
    out: list[dict[str, Any]] = []
    for c in inserts.get(-1, []):
        out.append({k: c[k] for k in fields if k in c})
    for i, line in enumerate(lines):
        if line is not None:
            out.append(line)
        for c in inserts.get(i, []):
            out.append({k: c[k] for k in fields if k in c})
    text = {**current, "dialog": out}
    for key in ("title", "setting", "new_words", "speakers"):
        if edit.get(key) or (key == "new_words" and isinstance(edit.get(key), list)):
            text[key] = edit[key]
    plan = text.get("scene_plan")
    if isinstance(plan, dict) and plan.get("facts"):
        # The plan's line numbers were the old text's: keep the ones still in range.
        plan = {**plan, "facts": [f for f in plan["facts"] if f.get("line", 0) < len(out)]}
        text["scene_plan"] = plan
    return text


# -- on-demand requests: the daily limit --------------------------------------------------


def _day(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%d")


def read_requests(cfg: Config, store: Storage) -> list[dict[str, Any]]:
    raw = store.get(cfg.storage_key(*REQUESTS))
    try:
        return list(json.loads(raw)["requests"]) if raw else []
    except (ValueError, KeyError, TypeError):
        return []


def left_today(cfg: Config, store: Storage, now: datetime | None = None) -> int:
    now = now or datetime.now(UTC)
    today = sum(1 for r in read_requests(cfg, store) if str(r.get("at", "")).startswith(_day(now)))
    return max(0, cfg.extras.daily_on_demand - today)


def request(cfg: Config, store: Storage, by: str, now: datetime | None = None) -> dict[str, Any]:
    """Count an on-demand press against today's limit (raises ExtraRefused when it's
    used up). Returns the request {at, by}. Requests older than a week are dropped."""
    now = now or datetime.now(UTC)
    if left_today(cfg, store, now) <= 0:
        raise ExtraRefused(
            f"That's {cfg.extras.daily_on_demand} extras today, the most a day; "
            "try again tomorrow.",
            429,
        )
    at = now.isoformat(timespec="seconds")
    week = now.timestamp() - 7 * 86400
    keep = [
        r for r in read_requests(cfg, store)
        if _ts(r.get("at")) >= week
    ]  # fmt: skip
    new = {"at": at, "by": by}
    store.put(
        cfg.storage_key(*REQUESTS),
        json.dumps({"requests": [*keep, new]}, indent=1).encode(),
    )
    return new


def _ts(at: Any) -> float:
    try:
        return datetime.fromisoformat(str(at)).timestamp()
    except ValueError:
        return 0.0


def cost_per_extra(entries: list[dict[str, Any]], last: int = 10) -> dict[str, float]:
    """Extra id -> its spend in USD (kind "extra" cost-log entries), the `last` ones."""
    from .spend import entry_usd

    out: dict[str, float] = {}
    for e in entries:
        if e.get("kind") == "extra" and e.get("lesson"):
            out[e["lesson"]] = out.get(e["lesson"], 0.0) + entry_usd(e)
    ids = sorted(out, key=lambda i: i)[-last:]
    return {i: out[i] for i in ids}


def estimate_usd(cfg: Config, store: Storage | None) -> float:
    """What the button says an extra costs: this course's recent average, else the
    configured estimate."""
    from .spend import cost_log_key, parse_log

    if store is not None and cfg.course:
        try:
            costs = cost_per_extra(parse_log(store.get(cost_log_key(cfg.course))))
            if costs:
                return round(sum(costs.values()) / len(costs), 2)
        except Exception:
            log.exception("%s: reading extras' cost failed", cfg.course)
    return cfg.extras.estimate_usd


def read_last(cfg: Config, store: Storage) -> dict[str, Any] | None:
    raw = store.get(cfg.storage_key(*LAST))
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def write_last(cfg: Config, store: Storage, status: str, **fields: Any) -> dict[str, Any]:
    body = {"status": status, "at": datetime.now(UTC).isoformat(timespec="seconds"), **fields}
    store.put(cfg.storage_key(*LAST), json.dumps(body, indent=1, ensure_ascii=False).encode())
    return body


def button_view(cfg: Config, store: Storage, now: datetime | None = None) -> dict[str, Any]:
    """The course page's "Make an extra" button: presses left today, the cost estimate,
    and how the last one went (queued / working / ok / failed)."""
    last = read_last(cfg, store)
    return {
        "per_lesson": cfg.extras.per_lesson,
        "left_today": left_today(cfg, store, now),
        "daily": cfg.extras.daily_on_demand,
        "estimate_usd": estimate_usd(cfg, store),
        **({"last": last} if last else {}),
    }


# -- one run --------------------------------------------------------------------------------


@dataclass
class ExtraResult:
    course: str
    status: str  # ok, failed, skipped, capped
    extra: str | None = None
    message: str = ""
    issues: list[str] = field(default_factory=list)
    cost_usd: float = 0.0


def run_extra(
    cfg: Config,
    *,
    trigger: str = "on_demand",
    of: str | None = None,
    slot: int | None = None,
    store: Storage | None = None,
    s3_client: Any | None = None,
    backend: Any | None = None,
    guard: Any | None = None,
    notify: Any | None = None,
    settings_store: Storage | None = None,
    fmt: ExtraFormat | None = None,
) -> ExtraResult:
    """Make one extra: plan -> generate -> check -> render -> publish -> record.

    `trigger` "per_lesson" with `of` and `slot` k: the k-th extra after lesson `of`,
    skipped when `of` already has k (a repeated queue message). A failed text is kept
    under review/<id>/attempt-n/ and nothing else happens: the course's status.json
    and its lessons are never touched. `guard()` as in cloud.run_course."""
    from .cloud import (
        CAPPED,
        OK,
        _attempt_dir,
        _probe_voices,
        _put_file,
        _store,
        remote_entries,
        write_status,
    )
    from .cost import log_llm
    from .courses import course_state
    from .health import note_run
    from .listened import write_index
    from .publish import publish_lessons
    from .recall import load_recall
    from .render import render_lesson
    from .voices import POOL, pool_providers

    assert cfg.course, "extras are per course"
    store = store or _store(cfg)
    course = cfg.course
    cfg = for_extras(cfg)

    def capped() -> ExtraResult | None:
        if guard is None:
            return None
        v = guard()
        if v.ok:
            return None
        write_status(cfg, store, CAPPED, reason=v.reason, month=getattr(v, "month", None))
        write_last(cfg, store, "capped", message=v.reason)
        return ExtraResult(course, "capped", message=v.reason)

    if (stop := capped()) is not None:
        return stop
    entries = remote_entries(cfg, store)
    taken = [e["id"] for e in entries]
    if trigger == "per_lesson" and of and slot:
        have = [t for t in taken if (p := manifest.extra_parts(t)) and p[0] == of]
        if len(have) >= slot:
            return ExtraResult(course, "skipped", message=f"{of} has {len(have)} extra(s) already")

    def emit(alerts: list[Any]) -> None:
        for a in alerts:
            if notify is not None:
                notify(a.subject, a.message)

    down = _probe_voices(cfg, store, emit) if cfg.tts.provider == POOL else {}
    if settings_store is not None:
        import time

        from .reactions import read_snapshot, voice_weights

        try:  # the course's casting weights, as for its lessons
            snap = read_snapshot(settings_store, course)
            cfg.tts.voice_weights = voice_weights(
                snap["reactions"], time.time(), snap["voice_reset_at"]
            )
        except Exception:
            log.exception("%s: reading the casting weights failed", course)
    try:
        recall = load_recall(cfg, store, int(datetime.now(UTC).timestamp() * 1000))
    except Exception:
        log.exception("reading review results failed")
        recall = {}
    with course_state(cfg) as state:
        try:
            spec = plan_extra(state, cfg, taken=taken, of=of, fmt=fmt, recall=recall)
        except NothingToExtend as e:
            write_last(cfg, store, "skipped", message=str(e))
            return ExtraResult(course, "skipped", message=str(e))
        write_last(cfg, store, "working", extra=spec.id, format=spec.format)
        cfg.lessons_dir.mkdir(parents=True, exist_ok=True)
        spec_path = cfg.lessons_dir / f"{spec.id}.spec.json"
        spec_path.write_text(spec.model_dump_json(indent=1), encoding="utf-8")
        generator = ExtraGenerator(cfg.llm, backend, attempts=cfg.extras.max_attempts)
        try:
            script, report = generator.generate(spec)
        except GenerationError as e:
            log_llm(cfg, spec.id, list(getattr(generator.backend, "usage", [])), kind="extra")
            attempt = _attempt_dir(cfg, store, spec.id)
            _put_file(store, spec_path, cfg.storage_key("review", spec.id, attempt, spec_path.name))
            write_last(cfg, store, "failed", extra=spec.id, message=str(e)[:500])
            return ExtraResult(course, "failed", spec.id, str(e), [str(e)])
        except Exception:  # still log what was spent: the caps must count it
            log_llm(cfg, spec.id, list(getattr(generator.backend, "usage", [])), kind="extra")
            raise
        log_llm(cfg, spec.id, report.usage, kind="extra")
        script_path = cfg.lessons_dir / f"{spec.id}.json"
        report_path = cfg.lessons_dir / f"{spec.id}.report.json"
        script_path.write_text(script.model_dump_json(indent=2), encoding="utf-8")
        report_path.write_text(
            json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
        )
        if not report.accepted:
            attempt = _attempt_dir(cfg, store, spec.id)
            for path in (spec_path, script_path, report_path):
                _put_file(store, path, cfg.storage_key("review", spec.id, attempt, path.name))
            msg = f"{spec.id} failed its checks after {report.attempts} attempt(s)"
            write_last(cfg, store, "failed", extra=spec.id, message=msg, issues=report.issues[:10])
            return ExtraResult(course, "failed", spec.id, msg, report.issues)
        for path in (spec_path, script_path, report_path):
            _put_file(store, path, cfg.storage_key("lessons", path.name))
        if (stop := capped()) is not None:
            return stop
        result = render_lesson(script, cfg, down=down, anki=False)
        publish_lessons([result.lesson_dir], manifest.load(cfg.out_dir), cfg.feed, client=s3_client)
        used = state.record_extra(script)
    try:
        write_index(cfg, store)
    except Exception:
        log.exception("updating the course index failed")
    try:
        emit(
            note_run(
                store, course=course, lesson=script.id, unavailable=result.unavailable,
                working=result.synthesized_by, down=result.down,
                remaining=pool_providers(cfg.tts)[0] - set(result.unavailable),
            )
        )  # fmt: skip
    except Exception:
        log.exception("recording provider health failed")
    usd = _run_cost(cfg, script.id)
    msg = (
        f"published {script.id} ({spec.format}, {result.timeline.duration_s / 60:.1f} min): "
        f"{script.title}; used {used.get('used', 0)} known item(s), {used.get('new', 0)} new"
    )
    write_last(cfg, store, OK, extra=script.id, format=spec.format, message=msg, cost_usd=usd)
    return ExtraResult(course, OK, script.id, msg, report.issues, usd)


def for_extras(cfg: Config) -> Config:
    """The config an extra runs with: `[extras] providers` turns the pool's other voice
    services off for the run (cost); `[extras] model` writes and reviews the text."""
    from .voices import POOL

    if not cfg.extras.providers and not cfg.extras.model:
        return cfg
    cfg = cfg.model_copy(deep=True)
    if cfg.extras.providers and cfg.tts.provider == POOL:
        named = {v.provider for v in cfg.tts.pool_voices()} | {
            n.split(":")[0] for n in cfg.tts.narrators
        }
        off = named - set(cfg.extras.providers)
        cfg.tts.disabled_providers = sorted(set(cfg.tts.disabled_providers) | off)
    cfg.llm = _llm(cfg)
    return cfg


def _llm(cfg: Config) -> LLMConfig:
    """The [llm] settings, with `[extras] model` for both the text and its review."""
    if not cfg.extras.model:
        return cfg.llm
    return cfg.llm.model_copy(update={"model": cfg.extras.model, "review_model": None})


def _run_cost(cfg: Config, extra: str) -> float:
    """What this extra has cost so far, from the run's cost log."""
    from .cost import read

    if cfg.cost_log is None:
        return 0.0
    costs = cost_per_extra(read(Path(cfg.cost_log)), last=10_000)
    return round(costs.get(extra, 0.0), 4)
