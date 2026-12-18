"""Core data model: what the generator produces and what the renderers consume.

LessonSpec   -> input to the generator (what to teach)
LessonScript -> generator output; the single source of truth for every rendering
Timeline     -> the sequencer's expansion of a script into timed audio segments
"""

from __future__ import annotations

import json
import random
import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from .langs import get_language
from .yamlio import load_yaml

# Voice roles are abstract; config maps them to concrete provider voices.
VoiceRole = Literal["narrator", "female_1", "male_1", "female_2", "male_2"]


class Speaker(BaseModel):
    id: str = Field(description="Short id used by dialog lines, e.g. 'A'.")
    name: str
    voice_role: VoiceRole


class SpeakerPlan(BaseModel):
    speaker: str = Field(description="The speaker's id, e.g. 'A'.")
    reason: str = Field(
        description="Why this speaker is in the scene (works there, came about a symptom), "
        "in English."
    )
    goal: str = Field(description="What this speaker wants from the conversation, in English.")
    knows: list[str] = Field(
        default_factory=list,
        description="What this speaker already knows or has said before line 0 (why they "
        "came, what they saw in an ad), short English phrases.",
    )


class PlanFact(BaseModel):
    line: int = Field(description="Index (0-based) of the dialog line that establishes it.")
    fact: str = Field(description="The fact, short English phrase; both speakers know it after.")


class ScenePlan(BaseModel):
    """The generator's hidden plan of the scene, written before the dialog so the dialog
    stays coherent: why each speaker is there, what they want and know at the start, the
    order such a scene really goes in, and what each line establishes. Kept in the script
    for the reviewer; never rendered."""

    speakers: list[SpeakerPlan] = Field(min_length=1)
    flow: list[str] = Field(
        min_length=1,
        description="The steps such a scene really goes through, in order, short English "
        "phrases (a doctor's visit: greeting, reason for the visit, follow-up questions that "
        "arise from it, advice or instructions, close).",
    )
    facts: list[PlanFact] = Field(
        default_factory=list,
        description="The facts the dialog establishes, in order, one per new piece of information.",
    )


class NewWord(BaseModel):
    lemma: str = Field(description="Dictionary form, e.g. 'costar' for 'cuesta'.")
    form: str | None = Field(
        default=None, description="Form as it appears in the dialog, if different."
    )
    pos: str = Field(default="", description="Part of speech, e.g. NOUN, VERB.")
    gloss: str = Field(description="Short English meaning.")
    pinyin: str | None = Field(
        default=None,
        exclude_if=lambda v: v is None,
        description="Chinese only: pinyin with tone marks, e.g. 'kāfēi'.",
    )


class DialogLine(BaseModel):
    speaker: str
    text: str = Field(description="Target-language text of the line.")
    translation: str = Field(description="Natural English translation.")
    pinyin: str | None = Field(
        default=None,
        exclude_if=lambda v: v is None,
        description="Chinese only: the line in pinyin with tone marks.",
    )
    chunks: list[str] | None = Field(
        default=None,
        exclude_if=lambda v: v is None,
        description="The line split into its natural spoken phrases (prosodic chunks), in "
        "order, so that joining them gives `text` back exactly. Never split a number, a "
        "name, or a set phrase.",
    )
    grammar_tags: list[str] = Field(default_factory=list)


class SubstitutionItem(BaseModel):
    cue: str = Field(description="Target-language word or phrase to substitute in.")
    answer: str = Field(description="The full new sentence.")


SubstitutionMode = Literal[
    "simple", "gender", "measure_word", "progressive", "replacement", "person_number"
]
# Modes whose cues build on the previous answer, so their order is kept.
CHAINED_MODES = ("progressive", "replacement")
REVIEW_OF = (
    "Review drills only: the id of the earlier grammar point the request asks this drill "
    "to review. Empty for drills on today's points."
)


class SubstitutionDrill(BaseModel):
    """A model sentence and cues to substitute into it.

    simple:      each cue is swapped into the model sentence (a pattern drill on the
                 lesson's structure).
    gender:      each cue is a bare noun (no article) swapped into the model sentence;
                 the learner supplies the article and agreement (noun-gender practice).
    measure_word: (Chinese) each cue is a bare noun swapped into the model sentence;
                 the learner supplies its measure word (Japanese: its counter).
    progressive: each cue changes one element of the previous answer (verb as an
                 infinitive, noun, determiner, subject, adjective, ...); the first cue
                 changes the model.
    replacement: FSI replacement drill: like progressive, each cue replaces one slot of
                 the previous answer, and the swap forces agreement elsewhere (Este
                 edificio es moderno. -> aquellos -> Aquellos edificios son modernos.
                 -> casas -> Aquellas casas son modernas.).
    person_number: each cue is a subject (yo, ustedes, ella, ...) put into the model
                 sentence; the verb (and whatever agrees) changes for it.
    """

    type: Literal["substitution"] = "substitution"
    mode: SubstitutionMode = "simple"
    model: str = Field(description="The model sentence in the target language.")
    model_translation: str = ""
    items: list[SubstitutionItem] = Field(min_length=1)
    review_of: str = Field(
        "",
        exclude_if=lambda v: v == "",
        description=REVIEW_OF,
    )

    def in_lesson_order(self, lesson_id: str) -> SubstitutionDrill:
        """This drill with its cues in the order the lesson presents them.

        Gender, measure-word and simple cues are independent of each other, so they're shuffled
        (seeded by lesson and model sentence, so every output agrees): the writer
        tends to alternate masculine and feminine, which gives the answer away.
        Progressive and replacement cues build on each other and keep their order.
        """
        if self.mode in CHAINED_MODES:
            return self
        items = list(self.items)
        random.Random(f"{lesson_id}:{self.model}").shuffle(items)
        return self.model_copy(update={"items": items})

    def bases(self) -> list[str]:
        """The sentence each item's cue is applied to."""
        if self.mode in CHAINED_MODES:
            return [self.model] + [it.answer for it in self.items[:-1]]
        return [self.model] * len(self.items)


class TranslationItem(BaseModel):
    prompt_en: str
    answers: list[str] = Field(min_length=1, description="First answer is the one voiced.")


TranslationKind = Literal["pattern", "variation", "review"]


class TranslationDrill(BaseModel):
    """English prompts that all exercise one structure, with varied words.

    pattern:   a structure from this lesson (the default).
    variation: FSI variation drill: English variants of one model sentence (`model`),
               each changing a word or two of it.
    review:    a structure from an earlier lesson (FSI review drills).
    """

    type: Literal["translation"] = "translation"
    kind: TranslationKind = Field("pattern", exclude_if=lambda v: v == "pattern")
    pattern: str = Field(
        default="", description="The shared structure in English, e.g. 'need to + verb'."
    )
    model: str = Field(
        default="",
        exclude_if=lambda v: v == "",
        description="Variation drills only: the target-language model sentence the prompts vary.",
    )
    items: list[TranslationItem] = Field(min_length=1)


ResponseKind = Literal["choice", "information", "yes_no", "answer_no"]


class ResponseItem(BaseModel):
    question: str = Field(description="A question in the target language.")
    answer: str = Field(description="A natural, full-sentence answer in the target language.")
    cue: str = Field(
        default="",
        exclude_if=lambda v: v == "",
        description="Optional short target-language hint for what to answer (a place, a "
        "time), said after the question.",
    )


class ResponseDrill(BaseModel):
    """FSI response drill: questions answered with full natural sentences.

    choice:      either-or questions (¿Es de México o de Perú?).
    information: question-word questions (¿Dónde vive?).
    yes_no:      yes/no questions, answered yes with a full sentence (Sí, vive aquí.).
    answer_no:   yes/no questions, answered no with a full sentence (No, no vive aquí.).
    """

    type: Literal["response"] = "response"
    kind: ResponseKind = "information"
    items: list[ResponseItem] = Field(min_length=1)


class TransformationItem(BaseModel):
    given: str = Field(description="The sentence in the `from_form`.")
    answer: str = Field(description="The same sentence in the `to_form`.")


class TransformationDrill(BaseModel):
    """FSI transformation drill: each sentence is changed from one form to another
    (present -> preterite, polite -> plain, affirmative -> negative)."""

    type: Literal["transformation"] = "transformation"
    from_form: str = Field(description="e.g. 'present', 'polite', 'affirmative'.")
    to_form: str = Field(description="e.g. 'preterite', 'plain', 'negative'.")
    instruction_en: str = Field(
        description="What the narrator tells the learner to do, in English, e.g. 'Change "
        "each sentence to the past.'"
    )
    items: list[TransformationItem] = Field(min_length=1)
    review_of: str = Field("", exclude_if=lambda v: v == "", description=REVIEW_OF)


Drill = Annotated[
    SubstitutionDrill | TranslationDrill | ResponseDrill | TransformationDrill,
    Field(discriminator="type"),
]


class NounItem(BaseModel):
    """A noun-category review item: a noun whose gender (es/fr/it), measure word (zh)
    or counter (ja, with its sound-changed reading) the learner has to get right."""

    noun: str = Field(description="The bare noun, as a drill cue: 'mapa', '桌子', '鉛筆'.")
    form: str = Field(description="With what it needs: 'el mapa', '一张桌子', '鉛筆を三本'.")
    gloss: str = Field(default="", description="English: 'map', 'a table', 'three pencils'.")
    reading: str = Field(default="", description="Romanized: 'yì zhāng zhuōzi', 'sanbon'.")
    marker: str = Field(
        default="", description="The article, measure word or counter: 'el', '张', '本'."
    )
    point: str = Field(
        default="", description="Syllabus point that has to be taught before it's drilled."
    )


class FormulaUse(BaseModel):
    """A routine act for this lesson (formulas.py): the main form to produce, the
    variants unlocked for recognition in the dialog, and those not introduced yet."""

    act: str
    main: list[str]
    meaning: str = ""
    unlocked: list[str] = Field(
        default_factory=list, description="Variant forms the dialog may use (with the note)."
    )
    locked: list[str] = Field(
        default_factory=list, description="Variant forms not introduced yet: not used at all."
    )
    usage: dict[str, str] = Field(default_factory=dict, description="Variant form -> usage.")
    also_means: dict[str, str] = Field(
        default_factory=dict,
        description="Variant form -> its own other meaning, which it may always be used for.",
    )
    note: str = ""


class SpokenPart(BaseModel):
    """One step of the spoken grammar note: the narrator's English, then optionally a
    target-language example said by a dialog voice, a short pause, and its English."""

    say: str = Field(
        description="What the English narrator says: one to three short spoken sentences, "
        "plain English, nothing that only works on paper (no lists of forms, slashes, "
        "parentheses, abbreviations or symbols)."
    )
    example: str = Field(
        "",
        exclude_if=lambda v: v == "",
        description="Optional: one short target-language example sentence or phrase "
        "(ideally from the dialog), said by a native voice after `say`.",
    )
    example_en: str = Field(
        "",
        exclude_if=lambda v: v == "",
        description="The example's English, said by the narrator after a short pause. "
        "Required with an example.",
    )


class SpokenGrammar(BaseModel):
    """The grammar note written for the ear, for the lesson audio (sequence.py places it
    where `[lesson] grammar_audio` says). The PDF keeps `grammar_note`."""

    parts: list[SpokenPart] = Field(
        min_length=1,
        description="Today's grammar points, in order: the pattern in a sentence or two, "
        "then 2-4 examples, one per part.",
    )
    review: list[SpokenPart] = Field(
        default_factory=list,
        exclude_if=lambda v: not v,
        description="Quick review: one part per earlier grammar point the request says is "
        "reviewed today (a one-sentence reminder and one example), in the request's order. "
        "Empty when the request names none.",
    )

    def parts_in_order(self) -> list[SpokenPart]:
        return [*self.parts, *self.review]

    def chars(self) -> dict[str, int]:
        """Characters synthesized: the narrator's English and the examples (TTS cost)."""
        parts = self.parts_in_order()
        return {
            "narration": sum(len(p.say) + len(p.example_en) for p in parts),
            "examples": sum(len(p.example) for p in parts),
        }


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W\d_]+", text.lower())


class ReviewItem(BaseModel):
    """An item from an earlier lesson, prompted English -> target."""

    prompt_en: str
    answer: str
    source_lesson: str | None = None


PlannedDrillType = Literal[
    "replacement", "substitution", "person_number", "progressive", "variation",
    "response", "transformation", "noun",
]  # fmt: skip


class PlannedDrill(BaseModel):
    """One drill the planner asks for (drills.py), from the grammar point's hints.

    type: replacement, substitution (simple pattern drill), person_number, progressive
    (legacy), variation, response, transformation (`from_form` -> `to_form`), or noun
    (a standalone gender / measure-word / counter drill).
    """

    type: PlannedDrillType
    point: str = Field("", description="The grammar point it drills.")
    from_form: str = ""
    to_form: str = ""
    kinds: list[ResponseKind] = Field(
        default_factory=list, description="Response drills: which question groups."
    )
    note: str = Field("", description="What to focus on, for the generator.")
    noun_items: bool = Field(
        False, description="Fold the spec's noun review items into this drill as cues."
    )
    recycle: bool = Field(
        False,
        exclude_if=lambda v: not v,
        description="A short review drill on an earlier point (`point`), with today's words "
        "(recycle.py).",
    )
    forms: list[list[str]] = Field(
        default_factory=list,
        exclude_if=lambda v: not v,
        description="The point's forms for this drill's items, in order (forms.py): one list "
        "per group (a response drill's kinds, in order), else one list.",
    )


ExtraFormat = Literal["story", "dialog"]


class ExtraInfo(BaseModel):
    """What makes a script an extra (extras.py): drill-free listening after lesson `of`.
    A story is told in the target language by a narrator speaker, with one character's
    words; a dialog is a longer conversation, both with no build-up and no drills."""

    format: ExtraFormat
    of: str = Field(description="The regular lesson it follows, e.g. 'es-0028'.")


def _language_defaults(data: object, keys: tuple[str, ...]) -> object:
    """Fill in the language's defaults (e.g. zh-CN for zh) for fields not given."""
    if isinstance(data, dict) and isinstance(data.get("lang"), str):
        defaults = get_language(data["lang"]).spec_defaults
        missing = {k: defaults[k] for k in keys if k in defaults and k not in data}
        if missing:
            return {**data, **missing}
    return data


class LessonScript(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def _defaults(cls, data: object) -> object:
        return _language_defaults(data, ("dialect",))

    id: str
    lang: str = "es"
    dialect: str = "es-MX"
    title: str
    topic: str = Field(default="", description="Set from the spec; leave empty.")
    setting: str = Field(description="One or two English sentences setting the scene.")
    speakers: list[Speaker] = Field(min_length=1)
    # Written before the dialog (field order is the tool schema's order); older lessons
    # have none.
    scene_plan: ScenePlan | None = Field(
        default=None,
        exclude_if=lambda v: v is None,
        description="Plan the scene before writing the dialog (hidden from the learner): "
        "each speaker's goal and what they know at the start, then the facts the dialog "
        "establishes line by line.",
    )
    grammar_points: list[str] = Field(default_factory=list)
    new_words: list[NewWord] = Field(default_factory=list)
    dialog: list[DialogLine] = Field(min_length=1)
    grammar_note: str = ""
    # Older lessons have none; the generator's tool schema requires it.
    grammar_spoken: SpokenGrammar | None = Field(
        default=None,
        exclude_if=lambda v: v is None,
        description="The grammar note rewritten to be heard, not read: the lesson audio "
        "plays it (an English narrator, the examples in native voices). Same content as "
        "grammar_note, about 30-60 seconds spoken.",
    )
    drills: list[Drill] = Field(default_factory=list)
    review: list[ReviewItem] = Field(default_factory=list)
    noun_items: list[NounItem] = Field(
        default_factory=list,
        exclude_if=lambda v: not v,
        description="Set from the spec: the noun-category review items drilled.",
    )
    review_points: list[str] = Field(
        default_factory=list,
        exclude_if=lambda v: not v,
        description="Set from the spec: earlier grammar points recycled (review drills and "
        "review groups).",
    )
    lapsed_points: list[str] = Field(
        default_factory=list,
        exclude_if=lambda v: not v,
        description="Set from the spec: the review points recycled because their flashcards "
        "were being forgotten.",
    )
    formulas: list[FormulaUse] = Field(
        default_factory=list,
        exclude_if=lambda v: not v,
        description="Set from the spec: routine acts, main forms and unlocked variants.",
    )
    foreign_terms: list[str] = Field(
        default_factory=list,
        description="Target-language words that appear inside English fields (places, dishes) "
        "and should be pronounced natively. Speaker names are included automatically.",
    )
    extra: ExtraInfo | None = Field(
        default=None,
        exclude_if=lambda v: v is None,
        description="Set by the pipeline for extra listening (extras.py); never generated.",
    )

    @model_validator(mode="after")
    def _speakers_exist(self) -> LessonScript:
        ids = {s.id for s in self.speakers}
        for i, line in enumerate(self.dialog):
            if line.speaker not in ids:
                raise ValueError(f"dialog[{i}] speaker {line.speaker!r} not in speakers {ids}")
        return self

    def speaker(self, speaker_id: str) -> Speaker:
        return next(s for s in self.speakers if s.id == speaker_id)

    def review_to_prompt(self) -> list[ReviewItem]:
        """Review items the lesson doesn't already practice.

        An item whose words appear, in order, in a dialog line or a sentence the learner
        says in a drill is practiced there, so the Review section (audio and PDF) skips
        it. It still counts as reviewed when the lesson is recorded. Matching is on
        surface forms: a lemma like "costar" isn't matched by "cuesta". Words are runs of
        letters, so in Chinese and Japanese (no spaces) an item matches only as a whole
        clause between punctuation ("谢谢。" in "好，谢谢！"), never inside one.
        """
        texts = [line.text for line in self.dialog]
        for d in self.drills:
            if isinstance(d, SubstitutionDrill):
                texts += [d.model, *(it.answer for it in d.items)]
            elif isinstance(d, TranslationDrill):
                texts += [a for it in d.items for a in it.answers]
            elif isinstance(d, ResponseDrill):
                texts += [it.answer for it in d.items]
            else:
                texts += [s for it in d.items for s in (it.given, it.answer)]
        practiced = [f" {' '.join(_words(t))} " for t in texts]
        return [
            r
            for r in self.review
            if not any(f" {' '.join(_words(r.answer))} " in t for t in practiced)
        ]

    def native_terms(self) -> list[str]:
        """Words in English narration to pronounce in the target language."""
        return [s.name for s in self.speakers] + self.foreign_terms


class LessonSpec(BaseModel):
    """What the planner asks the generator to write."""

    @model_validator(mode="before")
    @classmethod
    def _defaults(cls, data: object) -> object:
        return _language_defaults(data, ("dialect", "gender_drills", "measure_word_drills"))

    @classmethod
    def from_file(cls, path: Path) -> LessonSpec:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text) if path.suffix == ".json" else load_yaml(text)
        return cls.model_validate(data)

    id: str
    lang: str = "es"
    dialect: str = "es-MX"
    level: str = "A1"
    topic: str
    situation: str = ""
    grammar_points: list[str] = Field(default_factory=list)
    grammar_descriptions: dict[str, str] = Field(default_factory=dict)
    new_word_budget: tuple[int, int] = (6, 10)
    required_words: list[str] = Field(default_factory=list)
    known_words: list[str] = Field(default_factory=list)
    vocabulary_note: str = Field(
        "", description="What else the learner knows, e.g. 'the HSK 1-2 vocabulary'."
    )
    review: list[ReviewItem] = Field(default_factory=list)
    dialog_lines: tuple[int, int] = (6, 10)
    max_words_per_line: int = 14
    gender_drills: int = 1
    gender_cues: list[str] = Field(
        default_factory=list,
        description='Nouns with a surprising gender ("el mapa") for the gender drill to use as '
        "cues; the planner rotates them through the language's pool.",
    )
    measure_word_drills: int = Field(0, description="Chinese; replaces gender drills.")
    progressive_drills: int = 2
    substitution_items: tuple[int, int] = (8, 12)
    translation_patterns: int = 3
    translation_items_per_pattern: tuple[int, int] = (4, 6)
    # FSI-style drills chosen by the planner from the grammar point (drills.py). When
    # `drill_plan` is set it replaces the fixed counts above (gender_drills,
    # measure_word_drills, progressive_drills); a spec without one is a legacy spec.
    drill_plan: list[PlannedDrill] = Field(default_factory=list)
    noun_items: list[NounItem] = Field(
        default_factory=list,
        description="Noun-category review items due this lesson (genders, measure words, "
        "counters), to fold into the drill marked `noun_items` (drills.py).",
    )
    review_points: list[str] = Field(
        default_factory=list,
        description="Earlier syllabus points recycled: a review drill each (the drill_plan's "
        "`recycle` drills) and the review translation groups.",
    )
    lapsed_points: list[str] = Field(
        default_factory=list,
        description="Review points due because their flashcards are being forgotten.",
    )
    review_groups: int = Field(0, description="Translation groups of kind review.")
    translation_forms: list[list[str]] = Field(
        default_factory=list,
        description="Forms of today's point for the pattern translation groups' prompts, one "
        "list per group, in order (forms.py).",
    )
    taught_points: list[str] = Field(
        default_factory=list,
        description="Syllabus points taught before this lesson (planned specs): drills, "
        "response answers above all, may use these and today's points, nothing later.",
    )
    response_items: tuple[int, int] = Field(
        (4, 6), description="Questions per response group (one group per kind)."
    )
    transformation_items: tuple[int, int] = (6, 10)
    recycle_items: tuple[int, int] = Field(
        (4, 5), description="Cues or sentences per review drill on an earlier point."
    )
    formulas: list[FormulaUse] = Field(
        default_factory=list,
        description="Routine acts (formulas.py): produce the main form everywhere; unlocked "
        "variants may appear in the dialog, locked ones nowhere.",
    )

    @property
    def planned(self) -> bool:
        """Whether this spec has an FSI drill plan (else the legacy fixed drills)."""
        return bool(self.drill_plan)


# ---------------------------------------------------------------------------
# Timeline


SegmentKind = Literal[
    "narration",
    "dialog",
    "preview",
    "buildup",
    "shadow",
    "drill_cue",
    "drill_answer",
    "recall",
    "review",
    "grammar",  # the spoken grammar note: the narrator's English
    "grammar_example",  # ... and its target-language examples
]


class SpeechContext(BaseModel):
    """What surrounds a segment, for providers that can use it (ElevenLabs).

    `previous`/`next` are neighboring text the voice hears but doesn't say, so a reply
    sounds like a reply and a single word sounds like Spanish. A build-up fragment is
    instead cut from the full line (`slice_of`), starting at word `slice_from`.
    Other providers ignore all of this.
    """

    previous: str = ""
    next: str = ""
    slice_of: str = ""
    slice_from: int = 0


NO_CONTEXT = SpeechContext()


class Segment(BaseModel):
    chapter: str
    kind: SegmentKind
    voice: VoiceRole
    lang: str
    text: str
    rate: float = 1.0
    tempo: float = Field(1.0, description="Speed-up applied after synthesis (pitch kept).")
    terms: list[str] = Field(
        default_factory=list, description="Words in `text` to pronounce in `term_lang`."
    )
    term_lang: str = ""
    context: SpeechContext = Field(default_factory=SpeechContext)
    pause_after_s: float = 0.0
    start_s: float = 0.0
    duration_s: float = 0.0


class Chapter(BaseModel):
    title: str
    start_s: float


class Sting(BaseModel):
    """A piece of the sonic identity (sting.py) placed in the episode: not speech."""

    name: str = Field(description="Asset name, e.g. 'kraa-intro' or 'tick'.")
    start_s: float
    duration_s: float


class Timeline(BaseModel):
    lesson_id: str
    segments: list[Segment]
    chapters: list[Chapter]
    duration_s: float
    stings: list[Sting] = Field(default_factory=list)

    def learner_pause_s(self) -> float:
        """Total silence where the learner is expected to speak."""
        return sum(
            s.pause_after_s
            for s in self.segments
            if s.kind in {"preview", "buildup", "shadow", "drill_cue", "recall", "review"}
        )
