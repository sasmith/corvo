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

from . import formulas, scenes
from .config import LLMConfig
from .forms import FORM_ERRORS, check_forms
from .langs import get_language
from .llm import Backend, Turn, make_backend
from .reactions import EXEMPLAR_INTRO, REVIEW_INTRO
from .schema import LessonScript, LessonSpec
from .syllabus import load_syllabus
from .validate import Issue, adopt_foreign_terms, dedupe_translations, validate_script

# Errors the local checks find and the generator fixes with a targeted fix attempt,
# which doesn't use up a review round (forms.py; a repeat kept as a group's only
# prompt on a form, validate.dedupe_translations), and how many such attempts a
# lesson gets on top of `max_attempts`.
LOCAL_FIX_CODES = frozenset(FORM_ERRORS) | {"translation_repeat_sole_form"}
LOCAL_FIXES = 2

LESSON_TOOL = "submit_lesson"
REVIEW_TOOL = "submit_review"
# A review's output budget. Thinking counts toward it, and Opus reviews of a lesson run
# 3.7-4k tokens: at 4000 one was cut off with an empty answer (es-0030-x1). Only what is
# used is billed.
REVIEW_MAX_TOKENS = 16000

_INTRO = (
    "You write short audio language lessons in the tradition of the FSI courses and "
    "Pimsleur, for an adult learner who studies while running or driving. You produce "
    "content only; separate code decides pacing, build-up, repetition, and recall.\n"
    "\n"
    "Write:\n"
    "- First, a brief `scene_plan` (hidden from the learner; short English phrases): each "
    "speaker's reason for being there, their goal and what they already know or have said "
    "before the dialog starts (why they came, what they saw or asked for); the `flow`, the "
    "steps such a scene really goes through in order (a doctor's visit: greeting, reason "
    "for the visit, follow-up questions that arise from it, advice or instructions, close); "
    "then the facts the dialog establishes, one per line that adds one. Then write the "
    "dialog against it, fitting the lesson's grammar and words into that flow rather than "
    "bending the scene to fit them.\n"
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
    "- A brief grammar note in English (3-5 sentences) on the lesson's grammar points. If "
    "a realistic detail of the scene might surprise an English-speaking learner (e.g. a Mexican "
    "rental listing names the kitchen and bathrooms, since a fitted kitchen isn't a given), "
    "end with one sentence on it. Write its target-language examples as full, correct "
    "text, with the language's own punctuation and accents.\n"
)
# The note again, written for the ear (feedback: the PDF's grammar is good, but the
# learner listens and rarely opens the PDF). Written in the same call, so it has the
# whole lesson to draw examples from, and reviewed with the rest.
GRAMMAR_SPOKEN = (
    "- `grammar_spoken`: the same grammar note rewritten to be heard. The lesson audio "
    "plays it: an English narrator says each `say` and `example_en`, a native voice says "
    "each `example`, with a short pause before its English. About 30-60 seconds spoken: "
    "roughly 60-120 English words in all, and 2-4 examples. Write for the ear: short "
    "sentences, one idea each; the pattern first, then the examples that show it; nothing "
    "that only works on paper (no tables or lists of forms, no slashes, parentheses, "
    'abbreviations, symbols or spelling; say "for example" and "or"). Keep '
    "target-language words out of `say` and `example_en` where you can: name a form by "
    'what it does ("the word for I need") and let an `example` say it. When the listener '
    "can't tell which word you mean without hearing it (one of two verbs for to be), name "
    "it once, written as the rules below say for target-language words in English text "
    "(where they allow `foreign_terms`, list it there, so the narrator says it natively). "
    "An example is one short sentence or phrase, a dialog line where one fits, and shows "
    "the point clearly by ear (not two words that sound alike with different jobs). "
    "`review`: only when the request names earlier grammar points to review today: one "
    "part per point, a one-sentence reminder of the pattern and one example from today's "
    'words; the narrator introduces them with "Quick review", so don\'t say that. '
    "The review counts toward the 60 seconds: with review parts, give today's point "
    "fewer words and examples, so the whole note stays under a minute. "
    "Otherwise leave `review` empty.\n"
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
# Coherence and realism (feedback 20261109-165216-c05b6b, 20261109-184529-210bd1): the
# generator's rule, and the reviewer's rubric, for every language.
#
# From the dialog calibration (docs/DIALOG-CALIBRATION.md: 30 dialogs Alex rated, card
# t_1ea5dfa2), what he objected to that the rules above didn't name. Each clause is a
# kind of complaint he made more than once; the doc lists the dialogs.
DIALOG_CALIBRATION_RULE = (
    # Lines in today's structure where a native picks another form (s02.A "tiene que
    # abrir la boca", s04.C/D "¿hay que comprar el boleto?", s10 "¿vamos a comer
    # tacos?"), and dialogs where most lines carry it: with today's point on 60% or
    # more of the lines, his scene mean was 3.4 (n=10), against 4.3 below that (n=20).
    "Today's grammar serves the scene. Use it only where a speaker would choose it "
    "(usually on no more than about half of the lines); never phrase a request, "
    "instruction, question or "
    'suggestion in it when people say it another way (a doctor says "open your mouth", '
    'not "you have to open your mouth"; a visitor asks whether they can buy a ticket '
    "there, not whether one has to). "
    # Volunteered facts that lead nowhere (s03.B, s04.D, s07.D) and answers to
    # questions nobody asked (s04.D "you don't have to take a bus").
    "Every line has a purpose: it answers what was just said or moves its speaker "
    "toward their goal; no volunteered fact that leads nowhere (a schedule, a chore, a "
    "meeting nobody asked about), no answer to a question nobody asked. "
    # Announcing what the other person decides (s06.B/C, s07.A/C/D, s07.B's cake).
    "What the other person decides is asked, not announced: an appointment slot, an "
    "invitation (said out loud, with what, when and where), an offer of help, what a "
    "guest brings. "
    # Unclear references and knowledge (s04.B "that corner", s08 "I'll print them",
    # s09.B a clerk vouching for a shower he hasn't seen, s03.A the bike).
    "Every reference points to something already said or in plain view, and a speaker "
    "says only what they could know. "
    # Split routes and numbers that disagree (s04.A, s04.D).
    "A turn says what belongs together (a route's two or three steps in one turn), and "
    "numbers agree with each other (two blocks is a short walk, not ten minutes). "
    # Procedures that don't happen that way (s02.A/C/D, s09.C).
    "Procedures are what really happens: a doctor names the diagnosis, and prescribes "
    "only for a condition that gets a prescription, naming the medicine with its dose "
    "and days; a hotel guest keeps the old key until their things are moved.\n"
)
DIALOG_CALIBRATION_REVIEW = (
    "Also check, as errors at the line: grammar fit (a line phrased in today's structure "
    "where a native would use another form, such as a command, a can-I question or a "
    "suggestion; or a dialog where most lines carry the structure and it reads like a "
    "drill), purpose (a volunteered fact that leads nowhere; an answer to a question "
    "nobody asked), asking and announcing (a speaker announcing what the other person "
    "decides: a time slot, an invitation, what a guest will bring; an invitation only "
    "implied), references and knowledge (this, that, it or them with nothing said or in "
    "view to point to; a speaker stating what they couldn't know), turn shape (a route "
    "or list split so the other has to prompt for the rest; numbers that disagree), and "
    "procedures (a diagnosis left unnamed; a prescription for a condition that doesn't "
    "get one, or without the medicine, dose and days; who keeps what: keys, X-rays, "
    "receipts). "
)
COHERENCE_RULE = (
    "- The dialog is one coherent, realistic scene. Track who knows what and who has what: "
    "no line tells the listener as news something they already know, said or asked for; "
    "nothing contradicts an earlier line or the setting; every answer fits its question; "
    "each speaker has a plausible reason for each line, and no line is there only to use a "
    "lesson word or structure; lines follow the scene's real order, "
    "and a new topic follows from what came before or is led into; advice and instructions "
    "are what a real professional would give, with a believable scope and duration; when a "
    "speaker objects or hesitates, the other answers as a real person would (an "
    "alternative, an explanation or a compromise), not by repeating the instruction; and "
    "the details (what is offered, asked, listed, priced) are what people really say in "
    "the dialect's region.\n" + "- " + DIALOG_CALIBRATION_RULE
)
COHERENCE_REVIEW = (
    "Then check the dialog as one real scene, against its scene_plan (the generator's "
    "hidden notes, not shown to learners; don't review its wording) and on its own. Read "
    "the dialog alone, line by line, and for each line ask: would this person, really in "
    "this situation, say this now, given the setting and every earlier line? Judge it as "
    "a native speaker watching the scene would, not by whether it drills the lesson's "
    "grammar; a line that is there only to use a lesson word or structure is an error. "
    "Check: consistency (no line presents as news something the listener already knows, "
    "said or asked for, e.g. a renter who asked for the second-floor flat being told later "
    "\"but it's on the "
    'second floor" as if that settled something new; no contradiction of an earlier line '
    "or the setting; who knows and has what, a key, a bill, is tracked), responsiveness "
    "(each answer fits its question), believable order (the scene goes the way such a "
    "scene really goes; a question or topic that doesn't follow from what was just said "
    "needs a lead-in that says why it's asked), plausible motives "
    "(each speaker has a reason to say each line), sensible advice and instructions (what "
    "a real professional would say in that situation, with a believable scope and "
    "duration: how long, how much, what instead), objections handled (when a speaker "
    "objects, the other offers an alternative, an explanation or a compromise, not the "
    "same instruction again), and real-world realism for the dialect's region (what "
    "listings, menus and clerks actually say). Flag each violation as an error at the line, "
    "saying what to change. A realistic detail likely to surprise an English-speaking "
    "learner that the grammar note doesn't explain is minor. " + DIALOG_CALIBRATION_REVIEW
)
GRAMMAR_SPOKEN_REVIEW = (
    "Check grammar_spoken, which learners hear instead of reading: it explains the same "
    "grammar as grammar_note, correctly; each example is correct and natural and shows the "
    "point; each example_en matches its example; and it works by ear (short sentences, no "
    "list of forms, nothing that needs to be seen). Flag a wrong explanation or example as "
    "an error. "
)
_RULES = (
    "- Stay inside the vocabulary and grammar described in the request. Use the learner's "
    "known words freely; introduce new words only within the budget.\n"
    "- Give speakers voice_role values from: female_1, male_1, female_2, male_2. Never narrator.\n"
)
# Planned (FSI) lessons: the request lists the drills to write, chosen from the grammar
# point; these replace the language's fixed noun drill + progressive drills.
_FSI_DRILLS = (
    "- Drills, as the request lists them (FSI style): write exactly the drills it lists "
    "and no others (the substitution modes above only when listed). Each drills the "
    "lesson's grammar point on the lesson's own sentences and vocabulary. Every answer is "
    "a natural, complete sentence a native speaker would say. Use a different model "
    "sentence for each substitution drill. Vary what the drills practise: no two drills "
    "in the lesson practise the same thing (the same verb in the same form, the same "
    "sentence with one slot swapped); across them, swap different slots (verbs, objects, "
    "nouns, places, time expressions). At most one drill only changes the person or "
    "ending of a single verb (the person-number drill, when the request lists one). "
    "Within a drill, no two cues give the same answer. The types:\n"
    '  - substitution mode "replacement": each cue replaces ONE slot of the PREVIOUS '
    "answer (the first cue changes the model), and the swap forces changes elsewhere "
    "(agreement of articles, demonstratives, adjectives, verb forms; a measure word or "
    "counter). Choose cues that force those changes; a cue is a word or short phrase in "
    "the target language. If the request gives noun review items for it, use each of "
    "them as a cue (the bare noun), so the learner has to supply what agrees with it.\n"
    '  - substitution mode "simple" (pattern drill): each cue is put into the MODEL '
    "sentence, exercising the new structure with different words. On a verb-form point "
    "each cue changes the verb or its subject too (another verb the point covers, as its "
    "infinitive, or a subject with a new object), so the learner forms the point anew in "
    "every answer: never one unchanging verb form with only the object swapped.\n"
    '  - substitution mode "person_number": each cue is a subject (a person and number); '
    "the answer is the MODEL sentence for that subject, with the verb and whatever "
    "agrees changed. Cover every person and number the point uses, once each: when "
    "several subjects share a form, use one of them, unless something else in the "
    "sentence changes with it; never the model's own subject (its answer wouldn't "
    "change). The drill may be shorter than the other drills.\n"
    '  - substitution mode "{noun_mode}" (noun drill): as described above for that mode.\n'
    "  - transformation: `given` sentences in `from_form` and their `answer` in `to_form` "
    "(present -> past, affirmative -> negative, polite -> plain...), changing nothing "
    "else; `instruction_en` is one short English sentence the narrator says first "
    '("Change each sentence to the past.").\n'
    '  - response: one drill per question group (`kind`): "choice" (either-or '
    'questions), "information" (question-word questions), "yes_no" (answered yes), '
    '"answer_no" (answered no). Each item is a `question` and a natural full-sentence '
    '`answer` that uses the lesson\'s structure: never a bare yes or no ("Sí.", '
    '"No."), always the sentence ("Sí, vivo en Monterrey.", "No, no vivo en '
    'Monterrey."). `cue` (optional) is a short target-language hint for an information '
    "answer (a place, a time). Questions, answers and cues use only words and structures "
    "from this lesson's dialog, the known words, and the grammar points already taught "
    "(listed in the request) plus today's: nothing from later points. In particular no "
    "numbers, prices, times or dates before the points that teach them; when an answer "
    "needs content, take it from the dialog, and state it as the dialog does: an answer "
    "never adds or changes a fact of the scene (who wants, has, must or will do what). "
    "One register (formal or familiar address, as in the dialog) for a whole drill. "
    "Each item practises something different "
    "(another question word, verb, object, or a yes/no contrast), with its content from "
    "a different part of the dialog: no two answers built around the same phrase or "
    'chunk (not three answers ending "... un mes de depósito.").\n'
    "    The answer is said by the other person, so words that depend on where the "
    "speaker stands (this/that, here/there, my/your, come/go, bring/take) are the "
    "answerer's, not the asker's: \"¿Te gusta esta chamarra?\" (near the asker) is "
    'answered "Sí, me gusta esa chamarra". Where that flip would trip the learner, '
    "ask a question that doesn't need it; a cue is always the word the answer uses.\n"
    '  - translation kind "variation": English variants of one target-language `model` '
    "sentence (put it in `model`), each changing a word or two of it; answers are the "
    "varied target sentences.\n"
    '  - translation kind "review": a group on an earlier grammar point the request '
    "names, mixed with today's vocabulary; its `pattern` names the point.\n"
    "  - review drills: a substitution or transformation drill the request lists as a "
    "review of an earlier point drills that point, not today's; set its `review_of` to the "
    "point's id. Build its sentences from today's scene, new words and known words, not "
    "the earlier lesson's sentences, so the learner forms new sentences with the old "
    "pattern. It is shorter than the others and follows the same variety rules.\n"
    "  - translation groups on today's point: no answer repeats a sentence from a drill "
    "above, even with one word changed or added (a transformation drill on este -> ese "
    'and a "this / these" group easily drill the same sentences): use other nouns, verbs '
    "and frames from the dialog and the known words. Nor does a group practise the very "
    'form a drill already does (a tener que -> hay que transformation and a "hay que + '
    "verb\" group): give the groups the point's other uses (other persons, questions, "
    "negatives).\n"
    "  - drills on the same point share out the material: when two drills (say a "
    "transformation and a response drill) practise one point, no verb with the same "
    "object, and no answer sentence, is in both.\n"
)


def _fsi_drills(lang: str) -> str:
    lng = get_language(lang)
    return _FSI_DRILLS.replace("{noun_mode}", lng.noun_drill.mode) + lng.prompt_fsi_drills


def system_prompt(lang: str, planned: bool = False) -> str:
    """The generator's instructions: shared structure, language-specific fragments.
    `planned`: the spec has an FSI drill plan, whose drill types are explained after
    the language's own drill notes."""
    lng = get_language(lang)
    return (
        _INTRO
        + lng.prompt_text_extra
        + lng.prompt_new_words
        + _GRAMMAR_NOTE
        + GRAMMAR_SPOKEN
        + lng.prompt_drills
        + (_fsi_drills(lang) if planned else "")
        + _TRANSLATION_GROUPS
        + lng.prompt_english_only
        + _RULES
        + COHERENCE_RULE
        + (formulas.RULE if lng.formulas else "")
        + lng.prompt_names
    )


_FSI_REVIEW = (
    'In "replacement" drills each cue changes the PREVIOUS answer; check every step\'s '
    "agreement. In response drills check that each answer is a natural full sentence that "
    "really answers its question (yes for yes_no, no for answer_no). In transformation "
    "drills check that each answer is its given sentence in the target form with nothing "
    "else changed. Flag (as an error) any response-drill question, answer or cue that "
    "uses words or structures beyond the lesson's dialog, its new words, the learner's "
    "known words and the grammar points already taught plus today's (listed before the "
    "lesson), such as numbers, prices or times before their points; a known word, in any "
    "regular form, is never beyond the lesson. Flag as an error two drills that practise the "
    "same thing (the same verb in the same form, the same sentence with one slot "
    "swapped), more than one drill that only changes the person or ending of a single "
    "verb, two cues in one drill with the same answer, and a pattern drill on a "
    "verb-form point whose answers all repeat one verb form. Flag as an error a response "
    "drill whose answers are built around the same phrase or chunk (the same object or "
    "detail from the dialog in several answers) rather than each practising something "
    "different. Flag as an error a response-drill answer whose speaker-relative words "
    "(this/that, here/there, my/your, come/go, bring/take) are wrong for the person "
    'answering (the asker\'s "esta chamarra", near the asker, answered "esta chamarra" '
    'instead of "esa"), and a cue that isn\'t the word its answer uses. '
)


# Stylistic judgments the reviewer had been calling errors (alex-es es-0027..0030 dry
# runs, t_17419f41): each is "minor", so it's reported but doesn't send the lesson back.
# Wrong or unnatural target-language text stays an error.
STYLE_MINOR = (
    "These are minor, not errors: "
    # The learner memorizes nothing wrong; only another region's form ("menos cuarto"
    # in es-MX) teaches something wrong.
    "a form that is correct and normal in the dialect where another is more frequent "
    "(cada día / todos los días); "
    # The generator is told to take response content from the dialog; only the SAME
    # chunk in several answers (the repeated-phrase rule) makes a drill repetitive.
    "response answers that each reuse a different phrase of the dialog; "
    # Drill sentences stand alone by design; the test is whether a native would say the
    # sentence as it stands, which stays an error when it fails.
    "a drill sentence a native speaker would say as it stands that is only plain or "
    "would be livelier with more context (one no native would say, such as fixing the "
    "water, stays an error); "
    # A teaching preference, not a fault in the text.
    "a suggestion to swap a correct, taught word for one you would rather teach. "
)


def review_system(lang: str, planned: bool = False) -> str:
    checks = get_language(lang).review_checks
    if planned:
        checks = checks.rstrip() + " " + _FSI_REVIEW
    lng = get_language(lang)
    if lng.formulas:
        checks = checks.rstrip() + " " + formulas.REVIEW
    return (
        "You are a native-speaker editor and language teacher reviewing a short lesson "
        "for learners. Check the target-language text for: naturalness in the stated "
        "dialect (would a native speaker actually say this?), grammatical correctness, "
        + checks
        + COHERENCE_REVIEW
        + GRAMMAR_SPOKEN_REVIEW
        + "Report only real problems. "
        'Use severity "error" for anything wrong or clearly unnatural that should be '
        'fixed before a learner memorizes it; "minor" for stylistic nitpicks. ' + STYLE_MINOR + "\n"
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


def review_issues(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The reviewer's answer. One without `issues` was cut off (thinking counts toward
    max_tokens, and a truncated tool call arrives as `{}`): a failed generation, not a
    KeyError that skips the cost log."""
    if not isinstance(data.get("issues"), list):
        raise GenerationError(f"the review came back without issues: {json.dumps(data)[:200]}")
    return list(data["issues"])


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


def lesson_tool_schema(lang: str = "es", planned: bool = False) -> dict[str, Any]:
    """LessonScript's JSON schema, for one language: only its drill modes, and pinyin
    (required) only for Chinese. Legacy (unplanned) lessons get the drill types they
    always had: substitution (simple, the noun mode, progressive) and translation;
    planned ones add replacement, person_number, response and transformation drills."""
    lng = get_language(lang)
    schema = _strip_discriminators(LessonScript.model_json_schema())
    # The pipeline fills these in from the spec.
    for key in (
        "id", "review", "topic", "noun_items", "review_points", "lapsed_points", "formulas",
        "extra",
    ):  # fmt: skip
        schema["properties"].pop(key, None)
        if key in schema.get("required", []):
            schema["required"].remove(key)
    schema["$defs"].pop("ExtraInfo", None)  # only used by `extra`
    schema["$defs"].pop("ReviewItem", None)  # only used by `review`
    schema["$defs"].pop("NounItem", None)  # only used by `noun_items`
    schema["$defs"].pop("FormulaUse", None)  # only used by `formulas`
    defs = schema["$defs"]
    new_types = ("ResponseDrill", "ResponseItem", "TransformationDrill", "TransformationItem")
    if not planned:
        drills = schema["properties"]["drills"]["items"]
        union = "oneOf" if "oneOf" in drills else "anyOf"
        drills[union] = [r for r in drills[union] if r["$ref"].rsplit("/", 1)[-1] not in new_types]
        for name in new_types:
            defs.pop(name, None)
        for key in ("kind", "model"):
            defs["TranslationDrill"]["properties"].pop(key, None)
        defs["SubstitutionDrill"]["properties"].pop("review_of", None)
    for name in ("DialogLine", "NewWord"):
        props = defs[name]["properties"]
        if lng.has_pinyin:
            description = lng.reading_field.get(name) or props["pinyin"]["description"]
            props["pinyin"] = {"type": "string", "description": description}
            defs[name]["required"] = [*defs[name].get("required", []), "pinyin"]
        else:
            props.pop("pinyin")
    props = schema["properties"]
    # The scene plan: required (not nullable) for new lessons, written before the dialog.
    props["scene_plan"] = {
        "$ref": "#/$defs/ScenePlan",
        "description": props["scene_plan"]["description"],
    }
    schema["required"] = [*schema.get("required", []), "scene_plan"]
    # The spoken grammar note: required for new lessons (older ones have none).
    props["grammar_spoken"] = {
        "$ref": "#/$defs/SpokenGrammar",
        "description": props["grammar_spoken"]["description"],
    }
    schema["required"].append("grammar_spoken")
    line = defs["DialogLine"]
    line["properties"]["chunks"] = {
        "type": "array",
        "items": {"type": "string"},
        "description": line["properties"]["chunks"]["description"],
    }
    line["required"] = [*line.get("required", []), "chunks"]
    mode = defs["SubstitutionDrill"]["properties"]["mode"]
    modes = ("simple", lng.noun_drill.mode, "progressive")
    if planned:
        modes = ("simple", lng.noun_drill.mode, "replacement", "person_number")
    mode["enum"] = [m for m in mode["enum"] if m in modes]
    return schema


def spec_prompt(spec: LessonSpec) -> str:
    lo, hi = spec.new_word_budget
    parts = [
        f"Target language: {spec.lang} (dialect: {spec.dialect}). Learner level: {spec.level}.",
        f"Topic: {spec.topic}.",
    ]
    if spec.situation:
        parts.append(f"Situation: {spec.situation}")
    guide = scenes.generator_text(scenes.scene_for(spec.topic, spec.situation), spec.lang)
    if guide:
        parts.append(guide)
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
    if spec.formulas:
        parts.append(formulas.spec_prompt(spec.formulas))
    if spec.planned:
        parts.append(_plan_prompt(spec))
        parts.append("Submit the complete lesson in the required format.")
        return "\n\n".join(parts)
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


def _noun_list(spec: LessonSpec) -> str:
    out = []
    for i in spec.noun_items:
        shown = f"{i.form} {i.reading}".strip() if i.reading else i.form
        out.append(f"{i.noun} ({shown})" if shown != i.noun else i.noun)
    return ", ".join(out)


def _taught_line(spec: LessonSpec) -> str:
    """The grammar points taught before this lesson, which bound what drills may use."""
    if not spec.taught_points:
        return ""
    syllabus = load_syllabus(spec.lang)
    named = [f"{g} ({syllabus.get(g).title})" if g in syllabus else g for g in spec.taught_points]
    return (
        "Grammar points already taught (drills, response answers above all, may use these "
        "and today's points, nothing later): " + "; ".join(named) + "."
    )


def _recycle_line(d, spec: LessonSpec, syllabus) -> str:
    """A planned review drill on an earlier point (recycle.py), for the request."""
    p = syllabus.get(d.point) if d.point in syllabus else None
    name = f"{d.point} ({p.title})" if p else d.point
    c_lo, c_hi = spec.recycle_items
    if d.type == "transformation":
        src = d.from_form or "a form the learner already knows"
        dst = d.to_form or "the form that point teaches"
        body = f"a transformation drill from {src} to {dst}, {c_lo}-{c_hi} sentences"
    elif d.type == "replacement":
        body = f'a replacement drill (substitution mode "replacement"), {c_lo}-{c_hi} cues'
    elif d.type == "noun":  # the noun review items' drill doubles as the point's review
        noun = get_language(spec.lang).noun_drill
        body = f'a {noun.prompt_label} drill (substitution mode "{noun.mode}"), {c_lo}-{c_hi} cues'
    else:
        body = f'a pattern drill (substitution mode "simple"), {c_lo}-{c_hi} cues'
    line = (
        f'Review of an earlier point, {name}: {body}, review_of "{d.point}", in '
        "sentences built from today's scene and words."
    )
    if p is not None:
        line += f" The point: {p.prompt or p.description}".rstrip()
    if d.note:
        line += f" Focus: {d.note}"
    return line


def _perspective_line(spec: LessonSpec, syllabus) -> str:
    """Today's and reviewed points whose forms depend on who speaks (syllabus
    `perspective_sensitive`): why they get no response drill, and how to keep any
    response drill in the lesson from flipping them."""
    ids = list(spec.grammar_points) + [d.point for d in spec.drill_plan if d.recycle]
    ids += list(spec.review_points)
    named = []
    for g in dict.fromkeys(ids):
        if g in syllabus and syllabus.get(g).perspective_sensitive:
            named.append(f"{g} ({syllabus.get(g).title})")
    if not named:
        return ""
    return (
        "Perspective-sensitive points: " + "; ".join(named) + ". Their forms depend on "
        "who is speaking and where (this/that, here/there, my/your, come/go, bring/take), "
        'so they flip between a question and its answer (the asker\'s "this jacket" is the '
        'answerer\'s "that jacket"). Drill them only in sentences one speaker says '
        "(transformation, substitution, translation), built from this lesson's dialog "
        "and words. In any response drill, keep these forms out of the questions and "
        "answers, or give each answer the form that is right for the person answering, "
        "with its cue the same word."
    )


# The noun drill's frame (alex-es es-0027/28: "¿Prefiere la noche?", "Mi hermano va a
# arreglar el agua."): the review nouns are fixed and varied, so the frame is chosen for
# them, with a verb the learner knows, and not bent to today's structure.
NOUN_FRAME = (
    " Choose its model sentence for these nouns, not for today's structure: a short "
    "frame from the known words (its verb one the learner knows) in which every cue "
    "makes a sentence a native speaker would say on its own. Try each listed noun in it "
    "first: a verb like prefer needs something to compare, and look for the problem or "
    "fix the water make no sense."
)


def _noun_items_text(spec: LessonSpec, d) -> str:
    text = (
        " Use each of these noun review items as a cue in it, bare (the learner "
        f"supplies what agrees with it): {_noun_list(spec)}. They are review, not "
        "new words: leave them out of new_words."
    )
    if d.type == "noun":
        text += NOUN_FRAME
    return text


def _forms_text(d) -> str:
    """A drill's planned forms (forms.py): which form each item uses."""
    if not d.forms:
        return ""

    def seq(names: list[str]) -> str:
        return ", ".join(f"{k}. {n}" for k, n in enumerate(names, 1))

    if d.type == "response" and len(d.forms) > 1:
        kinds = d.kinds or ["information", "yes_no"]
        per = "; ".join(f"{k} group: {seq(f)}" for k, f in zip(kinds, d.forms, strict=False))
    else:
        per = seq(d.forms[0])
    return (
        f" Forms of {d.point}, one per item in this order, each practised by the item's "
        f"answer (with fewer items, stop early): {per}."
    )


def _translation_forms_text(spec: LessonSpec) -> str:
    if not spec.translation_forms:
        today = set(spec.grammar_points)
        if not any(d.forms and d.point in today for d in spec.drill_plan):
            return ""
        return (
            ". The drills above already practise each of today's forms in turn, so the "
            "pattern groups take a different angle on the point than those drills and "
            "than each other (for example the point's other forms beside the drilled ones, "
            "or a contrast between them), rather than the drilled forms again"
        )
    parts = [f"group {k}: {', '.join(f)}" for k, f in enumerate(spec.translation_forms, 1) if f]
    return (
        ". The pattern groups on today's point use these forms, one per prompt in this "
        "order (with fewer prompts, stop early), and a group's pattern names only forms "
        "its prompts use: " + "; ".join(parts)
    )


def _forms_rule(spec: LessonSpec) -> str:
    """With forms planned: the drills carry the list, so the dialog doesn't have to
    (alex-es es-0030: "Pongo solo un chile en la salsa." built to use pongo, where a
    shopper asks for one chile)."""
    if not (spec.translation_forms or any(d.forms for d in spec.drill_plan)):
        return ""
    return (
        "Form plan: each drill below gives the forms its items practise, so every form "
        "of the point gets practised once before any comes back. Write each item around "
        "its form, as something people would really say. The dialog "
        "doesn't need the forms: use one only where the speaker would say it anyway, "
        "and never build a line to show one (a shopper asks for what she wants, rather "
        "than describing what she does with it)."
    )


def _plan_prompt(spec: LessonSpec) -> str:
    """The drills of an FSI plan, one numbered line each, then the translation groups."""
    lng = get_language(spec.lang)
    s_lo, s_hi = spec.substitution_items
    r_lo, r_hi = spec.response_items
    x_lo, x_hi = spec.transformation_items
    t_lo, t_hi = spec.translation_items_per_pattern
    lines = []
    syllabus = load_syllabus(spec.lang)
    for d in spec.drill_plan:
        if d.recycle:
            line = _recycle_line(d, spec, syllabus)
            if d.noun_items and spec.noun_items:
                line += _noun_items_text(spec, d)
            lines.append(line)
            continue
        on = f" on {d.point}" if d.point else ""
        if d.type in ("replacement", "substitution", "person_number", "progressive"):
            mode = "simple" if d.type == "substitution" else d.type
            name = {
                "replacement": "A replacement drill",
                "substitution": "A pattern (substitution) drill",
                "person_number": "A person-number drill",
                "progressive": "A progressive drill",
            }[d.type]
            if d.type == "person_number":  # one cue per distinct form; can't reach s_lo
                line = (
                    f'{name} (substitution mode "{mode}"){on}, one cue per distinct '
                    f"answer, at most {s_hi} cues."
                )
            else:
                line = f'{name} (substitution mode "{mode}"){on}, {s_lo}-{s_hi} cues.'
        elif d.type == "noun":
            line = (
                f"A {lng.noun_drill.prompt_label} drill (substitution mode "
                f'"{lng.noun_drill.mode}"){on}, {s_lo}-{s_hi} cues.'
            )
        elif d.type == "response":
            kinds = ", ".join(d.kinds or ["information", "yes_no"])
            words = "and the known words listed above (any regular form of them)"
            line = (
                f"Response drills{on}: one group per kind ({kinds}), {r_lo}-{r_hi} "
                "questions each, every answer a full sentence. Their words: only this "
                f"lesson's dialog and new words{' ' + words if spec.known_words else ''}; "
                "nothing else."
            )
        elif d.type == "transformation":
            src = d.from_form or "a form the learner already knows"
            dst = d.to_form or "the form this point teaches"
            line = f"A transformation drill{on} from {src} to {dst}, {x_lo}-{x_hi} sentences."
        else:  # variation
            line = (
                f'A variation drill (translation kind "variation"){on}: one model sentence '
                f"from the dialog and {t_lo}-{t_hi} English variants of it."
            )
        if d.note:
            line += f" Focus: {d.note}"
        if forms := _forms_text(d):
            if not line.rstrip().endswith((".", "!", "?")):
                line = line.rstrip() + "."
            line += forms
        if d.noun_items and spec.noun_items:
            line += _noun_items_text(spec, d)
        lines.append(line)
    groups = f"Then {spec.translation_patterns} translation groups of {t_lo}-{t_hi} prompts each"
    if spec.review_groups and spec.review_points:
        drilled = {d.point for d in spec.drill_plan if d.recycle}
        grouped = [g for g in spec.review_points if g not in drilled] or spec.review_points
        named = [f"{g} ({syllabus.get(g).title})" if g in syllabus else g for g in grouped]
        n_review = min(spec.review_groups, len(named))
        groups += (
            f': {spec.translation_patterns - n_review} of kind "pattern" on today\'s '
            f'structures and {n_review} of kind "review", one on each of these earlier '
            f"points: {'; '.join(named[:n_review])}"
        )
    if spec.known_words:
        # alex-es es-0029: "¿Tienes que trabajar mañana?" sent back, trabajar never taught.
        groups += (
            ". Their answers, like the response drills', use only this lesson's dialog and "
            "new words and the known words listed above"
        )
    groups += _translation_forms_text(spec)
    taught = _taught_line(spec)
    perspective = _perspective_line(spec, syllabus)
    quick = ""
    if spec.review_points:
        named = [
            f"{g} ({syllabus.get(g).title})" if g in syllabus else g for g in spec.review_points
        ]
        quick = (
            "\n\ngrammar_spoken.review: a quick review of the earlier points reviewed today, "
            "one part each, in this order: " + "; ".join(named) + "."
        )
    return (
        (taught + "\n\n" if taught else "")
        + (perspective + "\n\n" if perspective else "")
        + (_forms_rule(spec) + "\n\n" if _forms_rule(spec) else "")
        + "Drills: write exactly these, in this order:\n"
        + "\n".join(f"{n}. {line}" for n, line in enumerate(lines, 1))
        + f"\n{groups}."
        + quick
    )


# Spec fields added after lessons were cached; left out of the key while at their
# default so those cached generations still hit.
_LATER_SPEC_FIELDS: dict[str, Any] = {
    "measure_word_drills": 0,
    "vocabulary_note": "",
    "gender_cues": [],
    # FSI drill plans (drills.py)
    "drill_plan": [],
    "noun_items": [],
    "review_points": [],
    "review_groups": 0,
    "response_items": [4, 6],
    "transformation_items": [6, 10],
    "taught_points": [],
    "formulas": [],
    # grammar recycling (recycle.py)
    "lapsed_points": [],
    "recycle_items": [4, 5],
    # form coverage (forms.py)
    "translation_forms": [],
}


def _spec_hash(spec: LessonSpec, cfg: LLMConfig, exemplars: str = "") -> str:
    # The prompts are part of the key, so changing the instructions regenerates lessons.
    # The backend isn't: the same model gives an equally good lesson.
    dumped = spec.model_dump(mode="json")
    for key, default in _LATER_SPEC_FIELDS.items():
        if dumped.get(key) == default:
            dumped.pop(key)
    hashed: dict[str, Any] = {
        "spec": dumped,
        "model": cfg.model,
        "prompts": [
            system_prompt(spec.lang, spec.planned),
            review_system(spec.lang, spec.planned),
        ],
    }
    if exemplars:  # only when there are some, so earlier keys stay as they were
        hashed["exemplars"] = exemplars
    scene = scenes.scene_for(spec.topic, spec.situation)
    if scene is not None:  # the request's scene notes, which the prompts above don't hold
        hashed["scene"] = scenes.generator_text(scene, spec.lang)
    payload = json.dumps(hashed, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:20]


# Script fields the pipeline copies from the spec; the reviewer doesn't see them.
_SET_FROM_SPEC = {"review", "noun_items", "review_points", "lapsed_points"}


def _review_context(spec: LessonSpec) -> str:
    """For the reviewer of a planned lesson: what's deliberately review of earlier
    lessons, so it isn't flagged as untaught material."""
    if not spec.planned:
        return ""
    lines = []
    if spec.noun_items:
        label = get_language(spec.lang).noun_drill.prompt_label
        lines.append(
            f"These nouns are deliberate {label} review cues, rotated across lessons by the "
            f"planner; they needn't be in the dialog or the new words: {_noun_list(spec)}."
        )
    taught = _taught_line(spec)
    lines.append(taught or "No grammar points were taught before this lesson's.")
    if spec.known_words:
        lines.append(
            "Words the learner was taught in earlier lessons (known words: drills, response "
            "drills included, may use them in any regular form, with today's dialog and new "
            "words): " + ", ".join(spec.known_words) + "."
        )
    if spec.review_points and spec.review_groups:
        drilled = {d.point for d in spec.drill_plan if d.recycle}
        grouped = [g for g in spec.review_points if g not in drilled] or spec.review_points
        lines.append(
            "The review translation groups drill earlier lessons' points on purpose: "
            + ", ".join(grouped)
            + "."
        )
    if any(d.recycle for d in spec.drill_plan):
        lines.append(
            "The drills with a review_of are short reviews of earlier points on purpose, "
            "in sentences built from today's words; check them against the point they "
            "review, not today's: " + ", ".join(d.point for d in spec.drill_plan if d.recycle) + "."
        )
    if spec.review_points:
        lines.append(
            "grammar_spoken.review recalls these earlier points on purpose: "
            + ", ".join(spec.review_points)
            + "."
        )
    return ("\n".join(lines) + "\n\n") if lines else ""


class Generator:
    """`exemplars`: lessons this learner liked (reactions.Exemplars), given to the
    generator and the reviewer after the request. The system prompts stay as they are,
    so their cache holds."""

    def __init__(
        self, cfg: LLMConfig, backend: Backend | None = None, exemplars: Any = None
    ) -> None:
        self.cfg = cfg
        self.backend = backend or make_backend(cfg)
        self.exemplars = exemplars

    def _exemplar_text(self, intro: str) -> str:
        if self.exemplars is None or not self.exemplars.text:
            return ""
        return self.exemplars.prompt(intro) + "\n\n"

    # -- calls -----------------------------------------------------------------

    def review(self, script: LessonScript, spec: LessonSpec) -> list[dict[str, Any]]:
        prompt = (
            f"Dialect: {spec.dialect}. Level: {spec.level}.\n\n"
            + _review_context(spec)
            + self._exemplar_text(REVIEW_INTRO)
            + f"Lesson JSON:\n"
            f"{script.model_dump_json(indent=1, exclude=_SET_FROM_SPEC)}"
        )
        data = self.backend.call(
            model=self.cfg.review_model or self.cfg.model,
            system=review_system(spec.lang, spec.planned),
            name=REVIEW_TOOL,
            schema=REVIEW_SCHEMA,
            turns=[("user", prompt)],
            max_tokens=REVIEW_MAX_TOKENS,
        )
        return review_issues(data)

    # -- main loop ---------------------------------------------------------------

    def generate(
        self, spec: LessonSpec, *, use_cache: bool = True, review: bool = True
    ) -> tuple[LessonScript, GenerationReport]:
        exemplars = self._exemplar_text(EXEMPLAR_INTRO).strip()
        cache_path = Path(self.cfg.cache_dir) / f"{_spec_hash(spec, self.cfg, exemplars)}.json"
        if use_cache and cache_path.exists():
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            report = GenerationReport(**{k: cached["report"][k] for k in ("attempts", "accepted")})
            return LessonScript.model_validate(cached["script"]), report

        report = GenerationReport()
        calls_before = len(getattr(self.backend, "usage", []))
        request = spec_prompt(spec) + (f"\n\n{exemplars}" if exemplars else "")
        turns: list[Turn] = [("user", request)]
        best: LessonScript | None = None
        # Attempts failing only the local form checks are fixed without using up a
        # review round (LOCAL_FIX_CODES), up to LOCAL_FIXES of them.
        local_fixes = 0
        rounds = 0
        attempt = 0

        while rounds < self.cfg.max_attempts:
            attempt += 1
            rounds += 1
            report.attempts = attempt
            raw = self.backend.call(
                model=self.cfg.model,
                system=system_prompt(spec.lang, spec.planned),
                name=LESSON_TOOL,
                schema=lesson_tool_schema(spec.lang, spec.planned),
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
            if spec.noun_items:
                data["noun_items"] = [i.model_dump() for i in spec.noun_items]
            if spec.review_points:
                data["review_points"] = list(spec.review_points)
            if spec.lapsed_points:
                data["lapsed_points"] = list(spec.lapsed_points)
            if spec.formulas:
                data["formulas"] = [u.model_dump() for u in spec.formulas]

            problems: list[str] = []
            warnings: list[str] = []
            local = False
            script: LessonScript | None = None
            try:
                script = LessonScript.model_validate(data)
                # Variants the dialog uses get their group's note (formulas.py).
                script = formulas.add_notes(script)
            except ValidationError as e:
                problems = [f"schema: {err['loc']}: {err['msg']}" for err in e.errors()]

            if script is not None and script.scene_plan is None:
                problems.append("schema: scene_plan: write the scene plan before the dialog")
            if script is not None and script.grammar_spoken is None:
                problems.append("schema: grammar_spoken: write the grammar note for listening")
            if script is not None:
                # Repeats of other drills are dropped before anything is checked (FSI
                # plans, whose rules forbid them).
                deduped: list[Issue] = []
                formed: list[Issue] = []
                if spec.planned:
                    script, deduped = dedupe_translations(script, spec)
                    # A form repeated in a drill, or missing from its group (forms.py).
                    script, formed = check_forms(script, spec)
                # Lesson words inside English text are voiced natively, not errors.
                script, adopted = adopt_foreign_terms(script)
                best = script
                checks = deduped + formed + adopted + validate_script(script, spec)
                problems += [str(i) for i in checks if i.severity == "error"]
                warnings = [str(i) for i in checks if i.severity == "warning"]
                errors = [i for i in checks if i.severity == "error"]
                local = bool(errors) and len(errors) == len(problems)
                local = local and all(i.code in LOCAL_FIX_CODES for i in errors)
                if local and local_fixes < LOCAL_FIXES:
                    local_fixes += 1
                    rounds -= 1  # a targeted fix, not a review round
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

            ask = "Please fix these problems and submit the full corrected lesson again:\n- "
            if local:
                ask = (
                    "Please fix these items, keeping the rest of the lesson as it is, and "
                    "submit the full corrected lesson again:\n- "
                )
            turns += [("assistant", raw), ("user", ask + "\n- ".join(problems))]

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
