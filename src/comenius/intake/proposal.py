"""The course setup an intake proposes, and its validation against the syllabus."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from ..syllabus import load_syllabus


class LessonSettings(BaseModel):
    """The [lesson] keys an intake sets (see config.LessonConfig)."""

    model_config = ConfigDict(extra="forbid")

    line_translations: bool = Field(description="Narrate each line's English in the build-up.")
    introduce_new_words: bool = Field(description="'The word for X is ...' before lines.")
    guideposts: bool = Field(description="Spoken instructions like 'Now the whole line.'")
    pause_multiplier: float = Field(
        ge=0.5,
        le=3.0,
        description="Scale on answer pauses: 1.0 default, 1.3 running, 1.6+ beginner.",
    )


class ScheduleSettings(BaseModel):
    """The [schedule] keys an intake sets (see config.ScheduleConfig)."""

    model_config = ConfigDict(extra="forbid")

    pacing: Literal["time", "heard"] = Field(
        description="'heard': a new lesson once earlier ones are marked Listened; "
        "'time': assume lessons_per_week."
    )
    buffer: int = Field(ge=1, le=10, description="Unheard lessons to keep waiting.")
    lessons_per_week: float = Field(3.0, gt=0, le=14, description="Used when pacing is 'time'.")


class ReviewSettings(BaseModel):
    """The [review] keys an intake sets (see config.ReviewConfig)."""

    model_config = ConfigDict(extra="forbid")

    new_per_day: int = Field(ge=0, le=200, description="New flashcards a day; 0 = no limit.")
    new_cards_from: Literal["listened", "published"] = Field(
        description="'listened': cards only from lessons marked Listened; 'published': any."
    )


class QueueTopic(BaseModel):
    model_config = ConfigDict(extra="forbid")

    situation: str = Field(min_length=3, description="A situation, e.g. 'Ordering at a taqueria'.")
    lessons: int = Field(1, ge=1, le=10)


class Proposal(BaseModel):
    """Validate with `Proposal.model_validate(data, context={"lang": "es"})` so grammar ids
    are checked against that syllabus."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(description="Two or three sentences on the learner, in English.")
    known_grammar: list[str] = Field(
        description="Syllabus ids the learner already knows. Any set: gaps are allowed."
    )
    known_words: list[str] = Field(
        description="Target-language words (lemmas) the learner very likely knows already."
    )
    queue: list[QueueTopic] = Field(description="Situations to make lessons about, first first.")
    dialect: str = Field(description="Variety to aim for, e.g. es-MX, es-ES, zh-CN.")
    voice_notes: str = Field(description="Voice and accent preferences, or ''.")
    lesson: LessonSettings
    schedule: ScheduleSettings
    review: ReviewSettings
    rationale: str = Field(description="Why, citing probes by number (e.g. 'P3 and P5 ...').")

    @field_validator("known_grammar")
    @classmethod
    def _known_ids(cls, ids: list[str], info: ValidationInfo) -> list[str]:
        lang = (info.context or {}).get("lang")
        if lang:
            syl = load_syllabus(lang)
            unknown = [i for i in ids if i not in syl]
            if unknown:
                raise ValueError(f"not {lang} syllabus ids: {unknown}")
            order = {p.id: n for n, p in enumerate(syl.points)}
            ids = sorted(dict.fromkeys(ids), key=order.__getitem__)
        return ids

    @field_validator("known_words")
    @classmethod
    def _words(cls, words: list[str]) -> list[str]:
        out = [w.strip() for w in words if w.strip()]
        bad = [w for w in out if "," in w]
        if bad:
            raise ValueError(f"one word per entry (no commas): {bad}")
        return list(dict.fromkeys(out))

    @classmethod
    def validate_for(cls, data: Any, lang: str) -> Proposal:
        return cls.model_validate(data, context={"lang": lang})


def proposal_schema() -> dict[str, Any]:
    """JSON schema for the model's proposal call."""
    return Proposal.model_json_schema()
