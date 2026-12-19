"""Configuration, loaded from corvo.toml (optional) with built-in defaults."""

from __future__ import annotations

import hashlib
import os
import re
import sys
import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

# A provider's voices for a language whose pack names none for it (data/langs/; es.json
# has these same Spanish ones, the voices every language had before packs).
DEFAULT_VOICES: dict[str, dict[str, str]] = {
    # Offline, robotic, free. For pipeline testing and pacing experiments.
    "espeak": {
        "narrator": "en-us",
        "female_1": "es-419+f3",
        "male_1": "es-419+m3",
        "female_2": "es-419+f4",
        "male_2": "es-419+m4",
    },
    "azure": {
        "narrator": "en-US-AndrewMultilingualNeural",  # can switch language mid-sentence
        "female_1": "es-MX-DaliaNeural",
        "male_1": "es-MX-JorgeNeural",
        "female_2": "es-MX-RenataNeural",
        "male_2": "es-MX-LibertoNeural",
    },
    "openai": {
        "narrator": "alloy",
        "female_1": "nova",
        "male_1": "onyx",
        "female_2": "shimmer",
        "male_2": "echo",
    },
    # Local neural voices; Spanish has one female (ef_dora) and two male voices.
    "kokoro": {
        "narrator": "af_heart",
        "female_1": "ef_dora",
        "male_1": "em_alex",
        "female_2": "ef_dora",
        "male_2": "em_santa",
    },
    # Amazon Polly ids are ASCII (Andres, not Andrés).
    "polly": {
        "narrator": "Ruth",
        "female_1": "Mia",
        "male_1": "Andres",
        "female_2": "Lupe",
        "male_2": "Pedro",
    },
    # ElevenLabs voice ids are account-specific; fill these in corvo.toml.
    "elevenlabs": {},
}


class PoolVoice(BaseModel):
    """A native voice the pool may cast as a dialog speaker."""

    provider: str
    voice: str
    lang: str
    gender: Literal["female", "male"]
    accent: str = ""  # informational, e.g. es-MX
    settings: dict[str, float] = Field(
        default_factory=dict,
        description="Provider voice settings for this voice, e.g. ElevenLabs {stability = 0.7}.",
    )


def default_pool() -> list[PoolVoice]:
    """Every pack's native voices (data/langs/<code>.json voices.pool), packs in code
    order; disabled packs left out. Kokoro and OpenAI aren't in them: they can carry a
    non-native accent."""
    from .langs.pack import all_packs

    return [
        PoolVoice(lang=p.code, **v.model_dump())
        for p in all_packs()
        if p.status != "disabled"
        for v in p.voices.pool
    ]


def default_accent_tags() -> dict[str, str]:
    """Language -> the ElevenLabs accent tag its pack names (voices.elevenlabs_accent_tag)."""
    from .langs.pack import all_packs

    return {p.code: tag for p in all_packs() if (tag := p.voices.elevenlabs_accent_tag)}


# English narrator, first available wins. Kept stable across lessons on purpose.
DEFAULT_NARRATORS = [
    "polly:Ruth",
    "azure:en-US-AndrewMultilingualNeural",
    "kokoro:af_heart",
    "espeak:en-us",
]


# Where the spoken grammar note goes in a lesson ([lesson] grammar_audio).
GrammarAudio = Literal["before_drills", "after_dialog", "end", "off"]


class ConfigError(ValueError):
    pass


class LessonConfig(BaseModel):
    pause_multiplier: float = Field(1.0, description="Global scale on learner pauses.")
    pause_answer_factor: float = 1.5
    pause_base_s: float = 1.0
    buildup_rate: float = 0.9
    max_buildup_steps: int = 4
    in_lesson_recall: bool = Field(
        False,
        description="Weave English-cued recall of earlier lines into the lesson (Pimsleur-style).",
    )
    recall_intervals_s: list[float] = Field(default_factory=lambda: [5.0, 25.0, 120.0, 600.0])
    final_listen_syllables_per_s: float | None = Field(
        None,
        description="Speed the final 'Listen again' up to this rate per voice. Unset: the "
        "language's default (Spanish 7.0, native ~7.8; Chinese 4.7, native ~5.2). 0 plays it "
        "at the voices' own speed.",
    )
    max_tempo: float = Field(1.1, description="Cap on the final-listen speed-up.")
    tempo_method: Literal["stretch", "provider"] = Field(
        "provider",
        description="How the final listen is sped up: 'stretch' speeds the normal clip up "
        "afterward (uniform, free, every provider); 'provider' asks the TTS service to speak "
        "faster (new synthesis, may sound more like natural fast speech).",
    )
    gap_s: float = 0.5
    step_gap_s: float = Field(1.5, description="Silence after a drill answer, before the next cue.")
    line_gap_s: float = 0.7
    section_gap_s: float = 1.5
    # English narration. Off by default: the target language carries the lesson,
    # and meaning comes from context, the intro, and the PDF.
    line_translations: bool = Field(False, description="Narrate each line's English in build-up.")
    introduce_new_words: bool = Field(False, description="'The word for X is ...' before lines.")
    guideposts: bool = Field(False, description="Instructions like 'Now the whole line.'")
    signposts: bool = Field(True, description="Announce each section ('Substitution drills.').")
    grammar_audio: GrammarAudio = Field(
        "before_drills",
        description="Where the lesson audio explains the grammar (the note written for "
        "listening, `grammar_spoken`): before_drills (right before drilling it, as FSI "
        "notes precede the drills), after_dialog (after the first listen), end (after the "
        "last listen), or off. Lessons generated before it existed have none to play.",
    )
    # Sonic identity (sting.py): a short rising sting opens each episode and a falling
    # one closes it, so you can hear where one lesson ends and the next begins.
    intro_sting: bool = Field(True, description="Play the intro sting at the start.")
    outro_sting: bool = Field(True, description="Play the outro sting at the end.")
    section_sting: bool = Field(False, description="A soft tick at each section change.")
    sting: str = Field(
        "bell", description="Which sting: bell (default), kraa (two notes a minor third), wings."
    )
    sting_gap_s: float = Field(0.6, description="Silence between a sting and speech.")
    romaji: Literal["always", "fade", "off"] = Field(
        "fade",
        description="Japanese: the romaji in the PDF (the line under each dialog line, and "
        "the new words'). fade: on for the N5 part of the syllabus (the pack's "
        "reading.romaji_fade_after), then off. Furigana always shows. No effect elsewhere.",
    )
    short_clip_carrier: bool = Field(
        False,
        description="Give one- or two-word target-language clips a carrier sentence as TTS "
        "context so a cognate ('doctor') isn't read as English. Off: it sounded odd.",
    )

    @field_validator("sting")
    @classmethod
    def _known_sting(cls, v: str) -> str:
        from .sting import CANDIDATES

        if v not in CANDIDATES:
            raise ValueError(f"unknown sting {v!r}; one of {', '.join(CANDIDATES)}")
        return v

    def learner_pause(self, answer_duration_s: float) -> float:
        raw = self.pause_answer_factor * answer_duration_s + self.pause_base_s
        return round(self.pause_multiplier * raw, 3)


class TTSConfig(BaseModel):
    provider: str = Field(
        "espeak",
        description="espeak, kokoro, polly, azure, openai, elevenlabs, or 'pool' to cast each "
        "lesson's speakers from `pool` across providers.",
    )
    pool: list[PoolVoice] = Field(
        default_factory=default_pool,
        description="Voices pool mode casts from. Setting it replaces the default list.",
    )
    extra_voices: list[PoolVoice] = Field(
        default_factory=list, description="Voices added to `pool` (keeps the defaults)."
    )

    exclude_voices: list[str] = Field(
        default_factory=list,
        description="'provider:voice' entries pool mode never casts for this course (the "
        "settings page, or a learner's feedback). Ignored for a role it would leave without "
        "any voice.",
    )
    voice_weights: dict[str, float] = Field(
        default_factory=dict,
        description="'provider:voice' -> casting weight (1.0 neutral, held to 0.5-2.0), set "
        "before each lesson from the learner's 👍/👎 on voices (reactions.py); not a file key.",
    )

    def pool_voices(self) -> list[PoolVoice]:
        return self.pool + self.extra_voices

    def voice_settings(self, provider: str) -> dict[str, dict[str, float]]:
        """Voice id -> settings, for one provider's pool voices that set any."""
        return {
            v.voice: v.settings for v in self.pool_voices() if v.provider == provider and v.settings
        }

    narrators: list[str] = Field(
        default_factory=lambda: list(DEFAULT_NARRATORS),
        description="'provider:voice' narrator preferences for pool mode; first available wins.",
    )
    disabled_providers: list[str] = Field(
        default_factory=list,
        description="Providers turned off on purpose, e.g. ['azure']: pool casting, narrators, "
        "the English-homograph clips and the intake leave their voices out from the start, "
        "the start-of-run key check skips them (no calls, no alerts), `cloud status` says "
        "'disabled (config)' and the settings page shows their voices as turned off. "
        "Removing the entry (and deploying) turns the provider back on.",
    )

    @field_validator("disabled_providers")
    @classmethod
    def _lower_providers(cls, v: list[str]) -> list[str]:
        return [p.strip().lower() for p in v if p.strip()]

    def disabled(self, provider: str) -> bool:
        """Whether `provider` is turned off by `disabled_providers`."""
        return provider in self.disabled_providers

    polly_engine: str = "generative"
    polly_region: str = "us-east-1"
    cache_dir: Path = Path(".cache/tts")
    voices: dict[str, dict[str, str]] = Field(default_factory=dict)
    openai_model: str = "gpt-4o-mini-tts"
    azure_region: str = "westus2"
    short_homograph_voice: dict[str, str] | None = Field(
        default=None,
        description="Azure voices {male = ..., female = ...} that say a target-language clip "
        "of one or two words spelled like English ('doctor', 'hotel') so it isn't read as "
        "English; the speaker's gender picks the voice, and SSML xml:lang is the voice's "
        "locale. Default: the language's own (es: es-MX Jorge/Dalia; zh: none). {} turns "
        "it off. Only languages with an English-homograph list use it. If Azure fails, "
        "the speaker's own voice says the clip and a warning is logged.",
    )
    elevenlabs_model: str = Field(
        default="eleven_v4_turbo",
        description="ElevenLabs model. eleven_v4_turbo: half the credits of multilingual_v2 and "
        "faster; it has no speed setting, so Corvo time-stretches its clips instead.",
    )
    elevenlabs_accent_tags: dict[str, str] = Field(
        default_factory=default_accent_tags,
        description="Language -> audio tag put before the text for ElevenLabs models that take "
        "tags (Eleven v4). Without it v4 often says c/z the Spain way ('th'); the courses are "
        "Latin American Spanish. Default: each language pack's tag. {} turns it off.",
    )
    elevenlabs_native_pace: float | None = Field(
        default=None,
        description="For ElevenLabs models without a speed setting: their pace at 1.0 relative "
        "to the pace Corvo's rates assume. Unset: the model's measured value (v4: 0.9).",
    )
    elevenlabs_low_credits: float = Field(
        default=0.2,
        description="The daily cloud check alerts once when less than this fraction of the "
        "ElevenLabs character quota is left (0 turns it off).",
    )
    kokoro_dir: Path = Path("~/.cache/comenius/kokoro")  # old name kept: already downloaded

    def homograph_voices(self, lang: str) -> dict[str, str]:
        """Gender -> Azure voice for short English-homograph clips in `lang` ({}: off)."""
        from .langs import get_language

        lng = get_language(lang)
        if not lng.english_homographs or self.disabled("azure"):
            return {}  # Azure turned off: the speaker's own voice says the clip
        own = self.short_homograph_voice
        return dict(lng.short_homograph_voice if own is None else own)

    def voice_map(self, provider: str | None = None, lang: str = "") -> dict[str, str]:
        """Role -> voice for one provider: the language's defaults (else DEFAULT_VOICES),
        overridden by [tts.voices.<provider>]."""
        from .langs import get_language

        name = provider or self.provider
        own = get_language(lang).default_voices.get(name) if lang else None
        merged = dict(DEFAULT_VOICES.get(name, {}) if own is None else own)
        merged.update(self.voices.get(name, {}))
        return merged


class LLMConfig(BaseModel):
    backend: Literal["api", "claude-code"] = Field(
        "api",
        description="'api' calls the Anthropic API (ANTHROPIC_API_KEY). 'claude-code' runs the "
        "`claude` CLI, using however Claude Code is signed in (e.g. a Claude subscription).",
    )
    claude_binary: str = "claude"
    model: str = "claude-sonnet-5-5"
    review_model: str | None = None
    max_attempts: int = 3
    max_tokens: int = 16000
    cache_dir: Path = Path(".cache/llm")


class StateConfig(BaseModel):
    # The old name is kept so existing learner state is found.
    path: Path = Path("~/.local/share/comenius/state.db")
    review_items: int = Field(5, description="Due items to put in each lesson's Review section.")
    new_grammar_points: int = Field(1, description="New syllabus points per planned lesson.")
    queue_words_per_lesson: int = Field(3, description="Queued words required per lesson.")
    gender_cues_per_lesson: int = Field(
        2,
        description="New noun-category review items (el mapa, 一张桌子, 鉛筆を一本) a lesson may "
        "bring in once every due one is drilled (noun_new_per_lesson overrides it). Legacy "
        "plans (fsi_drills = false): surprising-gender nouns given to each gender drill.",
    )
    gender_cue_gap: int = Field(
        6,
        description="Legacy plans only: lessons before a gender cue that was drilled can be "
        "picked again. FSI plans space items by noun_review_intervals instead.",
    )
    # FSI-style drills (drills.py)
    fsi_drills: bool = Field(
        True,
        description="Choose drills from the lesson's grammar point (FSI); false: the fixed "
        "noun drill plus progressive and translation drills in every lesson.",
    )
    drills_per_lesson: tuple[int, int] = Field(
        (2, 4), description="Drills (besides translation) per lesson, from the point's hints."
    )
    drill_shift_after: str | None = Field(
        None,
        description="Level or band after which the drill mix shifts to response and "
        "translation/review drills (default: the language pack's, e.g. A2 or N4).",
    )
    review_drills_from_lesson: int = Field(
        6, description="From this lesson on, translation groups include review of earlier points."
    )
    grammar_recycle_max: int = Field(
        2,
        description="Earlier grammar points recycled per lesson, due first (recycle.py): a "
        "short review drill each, with today's words, plus the review translation groups. "
        "0: off (review groups take the least recently practised points).",
    )
    noun_review_max: int = Field(
        4, description="Noun-category review items (genders, measure words, counters) per lesson."
    )
    noun_new_per_lesson: int | None = Field(
        None,
        description="New noun items per lesson when caught up (default gender_cues_per_lesson).",
    )
    noun_review_intervals: list[int] = Field(
        [2, 4, 8, 16],
        description="Lessons until a noun item is due again, by how often it's been drilled; "
        "past the last it's retired unless flashcards show it's being forgotten.",
    )
    noun_standalone_min: int = Field(
        4,
        description="With this many due, noun items get a drill of their own instead of being "
        "folded into a replacement drill.",
    )
    noun_active_max: int = Field(
        6, description="New noun items come in only while fewer than this are in rotation."
    )


class AnkiConfig(BaseModel):
    url: str = Field("http://127.0.0.1:8765", description="AnkiConnect address (Anki desktop).")


class RemarkableConfig(BaseModel):
    # Corvo's old name, kept: lessons already pushed live in /Comenius.
    folder: str = Field("Comenius", description="Top-level folder on the reMarkable.")
    rmapi: str = Field("rmapi", description="rmapi binary (github.com/ddvk/rmapi).")


class FeedMirror(BaseModel):
    """A second place the same feed is published, e.g. the old URL a feed moved from.

    Each copy lists the same episodes (same GUIDs) with its own files. With `moved`,
    the copy's feed.xml carries <itunes:new-feed-url> pointing at the main feed, so
    podcast apps switch their subscription over.
    """

    bucket: str
    prefix: str = ""
    region: str | None = None
    endpoint_url: str | None = None
    base_url: str | None = None
    moved: bool = Field(
        False,
        description="Announce the main feed's URL in this copy (itunes:new-feed-url). Turn on "
        "only once the main feed serves the same episodes.",
    )


class FeedConfig(BaseModel):
    title: str = "Corvo"
    description: str = "Generated audio language lessons."
    author: str = ""
    base_url: str | None = Field(
        None,
        description="Public URL of the uploaded site; the feed is base_url/feed.xml. Leave unset "
        "for AWS S3 (derived from bucket, region, prefix); set it for R2, CloudFront, or a "
        "custom domain.",
    )
    site_dir: Path = Path("site")
    # GUIDs keep Corvo's old name: new ones would re-list every episode in podcast apps.
    guid_prefix: str = Field(
        "comenius",
        description="Episode GUIDs are '<guid_prefix>-<lesson id>'. A course defaults to "
        "'comenius-<course>' so two courses' es-0001 never collide; changing it makes podcast "
        "apps see every episode as new.",
    )
    # Upload target (S3, or S3-compatible such as Cloudflare R2). Credentials come from
    # the usual AWS environment variables or profile.
    bucket: str = ""
    prefix: str = Field("", description="Key prefix; use a long random string for privacy.")
    endpoint_url: str | None = Field(None, description="For R2/MinIO; omit for AWS S3.")
    region: str | None = Field(None, description="Bucket region; `publish` looks it up if unset.")
    mirrors: list[FeedMirror] = Field(
        default_factory=list,
        description="Other places the same feed is published (e.g. the URL it moved from).",
    )

    def mirror_configs(self) -> list[tuple[FeedConfig, FeedMirror]]:
        """Each mirror as a FeedConfig of its own (same title, GUIDs, episodes)."""
        out = []
        for m in self.mirrors:
            fields = dict(
                bucket=m.bucket,
                prefix=m.prefix,
                region=m.region,
                endpoint_url=m.endpoint_url,
                base_url=m.base_url,
                mirrors=[],
            )
            out.append((self.model_copy(update=fields), m))
        return out

    def public_url(self, region: str | None = None) -> str:
        """base_url, else the AWS S3 virtual-hosted URL of bucket/prefix."""
        if self.base_url:
            return self.base_url.rstrip("/")
        if self.endpoint_url:
            raise ConfigError("Set [feed] base_url (the public URL) when using endpoint_url.")
        region = region or self.region
        if not (self.bucket and region):
            raise ConfigError("Set [feed] bucket and region, or base_url, in corvo.toml.")
        prefix = self.prefix.strip("/")
        return f"https://{self.bucket}.s3.{region}.amazonaws.com" + (f"/{prefix}" if prefix else "")


class StorageConfig(BaseModel):
    """Durable copy of state, rendered lessons, and the TTS cache (see storage.py)."""

    url: str | None = Field(
        None,
        description="'s3://bucket/prefix' or a directory. Unset: everything stays local, as is.",
    )
    endpoint_url: str | None = Field(None, description="For R2/MinIO; omit for AWS S3.")
    region: str | None = None


class ScheduleConfig(BaseModel):
    """Scheduled generation on AWS (see cloud.py). Off unless a course turns it on."""

    enabled: bool = Field(False, description="Generate this course's lessons on a schedule.")
    pacing: Literal["time", "heard"] = Field(
        "time",
        description="How unheard lessons are counted: 'time' assumes lessons_per_week; 'heard' "
        "counts lessons not marked Listened on the course's page (and a Listened mark queues "
        "a run).",
    )
    lessons_per_week: float = Field(
        3.0, description="Assumed listening pace: one lesson heard every 7/N days."
    )
    buffer: int = Field(2, description="Generate only when fewer unheard lessons are waiting.")


class ExtrasConfig(BaseModel):
    """Extra listening (extras.py): drill-free stories and dialogs from words the learner
    knows, alongside the lessons. They never count toward pacing (`schedule.buffer`)."""

    per_lesson: Literal[0, 1, 2] = Field(
        0, description="Extras made after each new lesson: 0 (off), 1 or 2."
    )
    daily_on_demand: int = Field(
        3, ge=0, description="'Make an extra' presses a course may use a UTC day."
    )
    new_words: int = Field(3, ge=0, le=5, description="New words an extra may gloss, at most.")
    estimate_usd: float = Field(
        0.35,
        description="What the button says an extra costs until the course has made some "
        "(then their average). Measured 2026-12-01 on alex-es: text ~$0.33, ElevenLabs "
        "within the prepaid quota $0 (docs/EXTRAS.md; ~$0.70 past the quota).",
    )
    providers: list[str] = Field(
        default_factory=list,
        description="Voice services extras may cast from (e.g. ['polly'] to keep them "
        "cheap); empty: the course's whole pool, with its casting weights.",
    )
    model: str | None = Field(
        None, description="Model for the extras' text and review; unset: [llm] model."
    )
    max_attempts: int = Field(
        4,
        ge=1,
        description="Tries for one extra: the text, then fixes of only what the checks and "
        "the reviewer flag (cheap: just the changed lines).",
    )


class ReviewConfig(BaseModel):
    """Flashcard review on the lesson page (cards.py, srs.py, reviews.py)."""

    new_per_day: int = Field(
        20, description="New cards introduced per day, in lesson order. 0 means no limit."
    )
    new_cards_from: Literal["listened", "published"] = Field(
        "listened",
        description="Which lessons new cards come from: 'listened' (marked Listened on the page) "
        "or 'published' (any generated lesson, so cards can be studied before listening).",
    )
    desired_retention: float = Field(0.9, description="FSRS target probability of recall.")
    fit_parameters: bool = Field(
        True,
        description="Fit the FSRS parameters to this learner's review log (weekly, once there "
        "are enough reviews: fsrs_fit.py); off, or until then, the FSRS-6 defaults.",
    )
    max_interval_days: int = Field(
        180,
        ge=1,
        description="Longest gap between reviews, in days. Caps fitted parameters learned "
        "from only a few weeks of reviews; raise it once the log is longer.",
    )
    focus: Literal["speaking", "even"] = Field(
        "even",
        description="'speaking': new cards favour saying sentences and words (meaning → "
        "target language), most of the day's new cards are production cards, and "
        "recognition/listening cards graduate faster and aim for 5 points lower recall; "
        "'even' (default): lesson order, each lesson's recognition cards first.",
    )
    day_starts_at: int = Field(4, description="Hour a new review day begins (as in Anki).")
    timezone: str = Field(
        "America/Los_Angeles", description="The learner's timezone, for 'today' in cloud status."
    )
    lapses_to_review: int = Field(
        2,
        description="Lapses (Again on a learned card) in the last 30 days that bring an "
        "item back into the next lesson's review.",
    )
    known_after_days: float = Field(
        21,
        description="FSRS stability (days) past which an item counts as well known, and "
        "comes up in lesson review half as often.",
    )


class SpendConfig(BaseModel):
    """Monthly spending caps (spend.py). An account's own cap_usd (accounts.py) overrides
    account_monthly_usd for that account."""

    account_monthly_usd: float = Field(10.0, description="Cap per account per month (USD).")
    total_monthly_usd: float = Field(50.0, description="Cap for all courses per month (USD).")


class ReaderConfig(BaseModel):
    """Corvo Reader, the Chrome extension's API (reader.py, docs/READER.md). Its model
    spend goes in the course's spend under kind "reader" and counts against the same caps."""

    enabled: bool = Field(True, description="Serve /reader/* (off: every call is a 404).")
    model: str = Field("claude-sonnet-5-5", description="Model for translate and look-up.")
    thinking: str = Field(
        "",
        description="API `thinking.type` for reader calls (adaptive, between_tools); empty: "
        "the model's default. Sonnet 5.5 needs its default thinking: between_tools or a lower "
        "effort made 28-41% of spans wrong (docs/READER.md).",
    )
    effort: str = Field(
        "", description="API `output_config.effort` (low/medium/high); empty: default."
    )
    json_output: bool = Field(
        True,
        description="Answer as schema-constrained JSON text (output_config.format) instead of "
        "a tool call: nothing is written before the answer.",
    )
    daily_calls: int = Field(
        40, description="Model calls a course may make a day (translate + look-up)."
    )
    daily_audio: int = Field(300, description="Hover audio clips synthesized a day (cache misses).")
    max_paragraphs: int = Field(16, description="Paragraphs in one translate request.")
    max_chars: int = Field(1500, description="Longest paragraph sent to the model.")
    max_new_per_call: int = Field(1, description="Spans with a word not in the lexicon, per call.")
    token_days: int = Field(30, description="How long a reader token lasts.")


LOCAL_TARGETS = Path("infra/targets.local.json")  # gitignored (infra/targets.py)


def default_admin_email() -> str | None:
    """[accounts] admin_email when no settings file sets it. Kept out of the public repo:
    CORVO_ADMIN_EMAIL (the Lambda image sets it from the deploy target), else, run from a
    checkout, the default target's admin_email in infra/targets.local.json."""
    if value := env("ADMIN_EMAIL"):
        return value
    try:
        import json

        data = json.loads(LOCAL_TARGETS.read_text())
        return data["targets"][data["default"]].get("admin_email") or None
    except (OSError, ValueError, KeyError, TypeError):
        return None


class AccountsConfig(BaseModel):
    """Sign-in limits and the admin account (signin.py)."""

    per_email_per_hour: int = Field(5, description="Sign-in emails to one address an hour.")
    per_ip_per_hour: int = Field(20, description="Sign-in emails asked for by one IP an hour.")
    sends_per_day: int = Field(
        100, description="All sign-in emails a day: an abuse cap, far under SES's quota."
    )
    verifies_per_ip_per_hour: int = Field(30, description="Code tries from one IP an hour.")
    pending_per_invite_use: int = Field(
        3,
        description="Different addresses that may wait on AWS verification per invite use, "
        "so a link can't send AWS mail to many people. An abuse cap, used only if SES is "
        "in the sandbox.",
    )
    admin_email: str | None = Field(
        default_factory=lambda: default_admin_email(),
        description="Owns courses with no recorded owner, and gets spending-cap alerts. "
        "Default: CORVO_ADMIN_EMAIL, else infra/targets.local.json's (not in the repo).",
    )
    max_courses: int = Field(
        2,
        description="Courses an account may own (the in-app intake checks it). An "
        "account's own max_courses overrides it; the admin has no limit.",
    )
    intake_idle_hours: float = Field(
        24, description="An in-app intake untouched this long no longer blocks a new one."
    )


COURSE_FILE = "course.toml"
COURSE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")

# Settings that belong to one course and are never inherited from the shared
# corvo.toml: where its files live and where its feed is published.
PER_COURSE: dict[str | None, tuple[str, ...]] = {
    None: ("out_dir", "specs_dir", "lessons_dir", "cost_log", "lang"),
    "state": ("path",),
    "feed": ("site_dir", "prefix", "base_url", "guid_prefix", "mirrors"),
    "schedule": ("enabled", "pacing"),
}


class Config(BaseModel):
    course: str | None = Field(None, description="Set by --course; not a config-file key.")
    courses_dir: Path = Field(Path("courses"), description="Where course directories live.")
    lang: str = Field("es", description="Target language; a course fixes it.")
    out_dir: Path = Path("out")
    specs_dir: Path = Field(Path("specs"), description="Where plan and next write specs.")
    lessons_dir: Path = Field(Path("lessons"), description="Where generated scripts go.")
    cost_log: Path | None = Field(
        None, description="JSON-lines log of LLM tokens and TTS characters (courses: cost.jsonl)."
    )
    lesson: LessonConfig = Field(default_factory=LessonConfig)
    tts: TTSConfig = Field(default_factory=TTSConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    state: StateConfig = Field(default_factory=StateConfig)
    feed: FeedConfig = Field(default_factory=FeedConfig)
    anki: AnkiConfig = Field(default_factory=AnkiConfig)
    remarkable: RemarkableConfig = Field(default_factory=RemarkableConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    review: ReviewConfig = Field(default_factory=ReviewConfig)
    extras: ExtrasConfig = Field(default_factory=ExtrasConfig)
    spend: SpendConfig = Field(default_factory=SpendConfig)
    reader: ReaderConfig = Field(default_factory=ReaderConfig)
    accounts: AccountsConfig = Field(default_factory=AccountsConfig)

    def storage_key(self, *parts: str) -> str:
        """Key of a course file in durable storage: courses/<course>/<parts...>."""
        return "/".join(["courses", self.course or "default", *parts])


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _read_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as f:
        return tomllib.load(f)


def course_root(courses_dir: Path, name: str) -> Path:
    if not COURSE_NAME.fullmatch(name):
        raise ConfigError(f"Course names are lowercase letters, digits, and '-': {name!r}")
    return courses_dir / name


# A course made in the app (intake/web.py) keeps its course.toml in storage only. A
# local corvo fetches it into courses/<name>/ (sync_app_course), marked like this so a
# later run can tell a fetched copy from a hand-made course and re-fetch it.
_FETCHED = re.compile(r"# corvo: fetched from (\S+) \(sha256 ([0-9a-f]{64})\)\n")
_FETCHED_NOTE = (
    "# The copy in storage is the source of truth: the app's settings page edits it, and\n"
    "# corvo re-fetches it whenever it changes. Don't edit this file: corvo refuses to\n"
    "# run while it differs from what was fetched (delete it to fetch it again).\n"
)
_ADDED = "\n# corvo: added locally (not in storage): the storage this course lives in.\n"


def _toml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _app_storage(shared: dict[str, Any]) -> tuple[dict[str, Any], bool] | None:
    """Where app-made courses live: corvo.toml's [storage], else CORVO_STORAGE_URL (and
    CORVO_REGION), else the one [storage] url the local courses' course.toml files
    share. The flag says whether the fetched copy must carry it (not in corvo.toml)."""
    storage = shared.get("storage") or {}
    if storage.get("url"):
        return storage, False
    if url := env("STORAGE_URL"):
        return {"url": url, "region": env("REGION")}, True
    courses_dir = Path(shared.get("courses_dir", "courses"))
    found: dict[str, dict[str, Any]] = {}
    fetched: dict[str, dict[str, Any]] = {}
    for path in sorted(courses_dir.glob(f"*/{COURSE_FILE}")):
        try:
            text = path.read_text(encoding="utf-8")
            own = tomllib.loads(text).get("storage") or {}
        except (OSError, tomllib.TOMLDecodeError):
            continue
        if m := _FETCHED.match(text):
            # Fetched from that storage: where the other app-made courses are too.
            url = m.group(1)
            same = own.get("url", "").rstrip("/") == url.rstrip("/")
            fetched.setdefault(url.rstrip("/"), {**(own if same else {}), "url": url})
        elif own.get("url"):
            found.setdefault(own["url"].rstrip("/"), own)
    # Hand-made courses' storage first; else (no course is bundled any more) the one
    # storage the fetched copies came from.
    for candidates in (found, fetched):
        if len(candidates) == 1:
            return next(iter(candidates.values())), True
        if candidates:
            return None
    return None


def _fetched_body(text: str) -> tuple[str, str, str] | None:
    """(storage url, sha256, body as fetched) of a fetched course.toml, else None."""
    m = _FETCHED.match(text)
    if not m or not text[m.end() :].startswith(_FETCHED_NOTE):
        return None
    body = text[m.end() + len(_FETCHED_NOTE) :]
    if (cut := body.rfind(_ADDED)) >= 0:
        body = body[:cut]
    return m.group(1), m.group(2), body


def _fetched_text(url: str, data: bytes, storage: dict[str, Any] | None) -> str:
    body = data.decode("utf-8")
    text = (
        f"# corvo: fetched from {url} (sha256 {hashlib.sha256(data).hexdigest()})\n"
        + _FETCHED_NOTE
        + body
    )
    if storage and "storage" not in tomllib.loads(body):
        text += (
            _ADDED
            + "[storage]\n"
            + "".join(
                f"{key} = {_toml_str(str(storage[key]))}\n"
                for key in ("url", "region", "endpoint_url")
                if storage.get(key)
            )
        )
    return text


def sync_app_course(shared: dict[str, Any], name: str, path: Path) -> None:
    """Fetch an app-made course's course.toml from storage when there's no local one,
    and keep a fetched copy in step with storage (the source of truth). A fetched copy
    that was edited locally is refused rather than silently diverging. Unreachable
    storage keeps the local copy, with a warning. Not on Lambda (aws_lambda copies
    course.toml itself)."""
    if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        return
    from .storage import make_storage

    key = f"courses/{name}/{COURSE_FILE}"
    if path.exists():
        text = path.read_bytes().decode("utf-8")  # as written: no newline translation
        fetched = _fetched_body(text)
        if fetched is None:
            return  # a course made locally (corvo course add) or copied by hand
        url, digest, body = fetched
        source = f"{url.rstrip('/')}/{key}"
        if hashlib.sha256(body.encode("utf-8")).hexdigest() != digest:
            raise ConfigError(
                f"{path} was edited locally, but it's a copy of {source}, which is the "
                "source of truth (the app's settings page edits it). Make the change "
                "there (or `aws s3 cp` your edited file over it), then delete "
                f"{path} to fetch it again."
            )
        try:
            own = tomllib.loads(text).get("storage") or {}
        except tomllib.TOMLDecodeError:
            own = {}
        storage = {**(shared.get("storage") or {}), **own, "url": url}
        try:
            store = make_storage(StorageConfig.model_validate(storage))
            data = store.get(key) if store else None
        except Exception as e:  # offline, expired credentials, ...
            print(f"warning: couldn't check {source} ({e}); using {path}", file=sys.stderr)
            return
        if data is None:
            raise ConfigError(
                f"Course {name!r} is gone from storage ({source}; deleted with "
                f"`corvo cloud delete-course`?). Delete {path} if so."
            )
        if hashlib.sha256(data).hexdigest() != digest:
            added = None if (shared.get("storage") or {}).get("url") else storage
            path.write_bytes(_fetched_text(url, data, added).encode("utf-8"))
            print(f"note: updated {path} from {source}", file=sys.stderr)
        return

    found = _app_storage(shared)
    if found is None:
        return
    storage, carry = found
    try:
        store = make_storage(StorageConfig.model_validate(storage))
        data = store.get(key) if store else None
    except Exception as e:
        print(f"warning: couldn't look for {name!r} in {storage['url']} ({e})", file=sys.stderr)
        return
    if data is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_fetched_text(storage["url"], data, storage if carry else None).encode())
    print(
        f"note: fetched {path} from {storage['url'].rstrip('/')}/{key} "
        "(an app-made course; storage keeps the original)",
        file=sys.stderr,
    )


def course_config(shared: dict[str, Any], name: str) -> Config:
    """Shared settings, minus per-course ones, overlaid with <courses_dir>/<name>/course.toml.

    A course's files default to its own directory: state.db, specs/, lessons/, out/,
    site/, cost.jsonl. Relative paths in course.toml are relative to that directory.
    """
    courses_dir = Path(shared.get("courses_dir", "courses"))
    root = course_root(courses_dir, name)
    path = root / COURSE_FILE
    sync_app_course(shared, name, path)
    if not path.exists():
        raise ConfigError(f"No course {name!r} ({path} is missing). Run: corvo course add")
    own = _read_toml(path)

    base = {k: v for k, v in shared.items() if k not in PER_COURSE[None]}
    for section, keys in PER_COURSE.items():
        if section and isinstance(base.get(section), dict):
            base[section] = {k: v for k, v in base[section].items() if k not in keys}
    defaults: dict[str, Any] = {
        "out_dir": "out",
        "specs_dir": "specs",
        "lessons_dir": "lessons",
        "cost_log": "cost.jsonl",
        "state": {"path": "state.db"},
        "feed": {"site_dir": "site", "guid_prefix": f"comenius-{name}"},
    }
    data = _merge(_merge(base, defaults), own)

    def rooted(value: Any) -> Any:
        p = Path(value).expanduser()
        return p if p.is_absolute() else root / p

    for key in ("out_dir", "specs_dir", "lessons_dir", "cost_log"):
        if data.get(key) is not None:
            data[key] = rooted(data[key])
    data["state"]["path"] = rooted(data["state"]["path"])
    data["feed"]["site_dir"] = rooted(data["feed"]["site_dir"])
    data["course"] = name
    return Config.model_validate(data)


CONFIG_FILE = "corvo.toml"
LOCAL_CONFIG_FILE = "corvo.local.toml"
# Corvo was called Comenius; files with the old names are still read, with a notice.
LEGACY_NAMES = {CONFIG_FILE: "comenius.toml", LOCAL_CONFIG_FILE: "comenius.local.toml"}
_noticed: set[Path] = set()


def find_config(name: str = CONFIG_FILE, directory: Path = Path(".")) -> Path | None:
    """`directory`/corvo.toml (or corvo.local.toml), else the file's old comenius.* name
    with a one-line notice on stderr, else None."""
    path = directory / name
    if path.exists():
        return path
    legacy = directory / LEGACY_NAMES.get(name, name)
    if legacy != path and legacy.exists():
        if legacy.resolve() not in _noticed:
            _noticed.add(legacy.resolve())
            print(
                f"note: reading {legacy} (Corvo's old name); rename it: mv {legacy} {path}",
                file=sys.stderr,
            )
        return legacy
    return None


def env(name: str, default: str | None = None) -> str | None:
    """Environment variable CORVO_<name>, else the older COMENIUS_<name> (the deployed
    stack still sets those), else `default`."""
    return os.environ.get(f"CORVO_{name}") or os.environ.get(f"COMENIUS_{name}") or default


def shared_settings(path: Path | None = None) -> dict[str, Any]:
    """The raw corvo.toml (`path`, else ./corvo.toml or ./corvo.toml if present, else
    empty)."""
    candidate = path or find_config()
    if candidate is not None and candidate.exists():
        return _read_toml(candidate)
    if path is not None:
        raise FileNotFoundError(path)
    return {}


def load_config(path: Path | None = None, course: str | None = None) -> Config:
    """Load config from `path`, else ./corvo.toml if present, else defaults.

    With `course` (else corvo.toml's `default_course`), that course's settings (see
    course_config). Without one, the single-course layout: paths straight from
    corvo.toml, as before courses existed.
    """
    shared = shared_settings(path)
    course = course or shared.get("default_course")
    if course:
        return course_config(shared, course)
    if "course" in shared:
        raise ConfigError("'course' isn't a corvo.toml key; use --course or CORVO_COURSE")
    return Config.model_validate(shared)
