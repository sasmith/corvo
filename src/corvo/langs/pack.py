"""Language packs: everything declarative about a language, as data.

A pack is one JSON file, `<code>.json`: word lists, voices per provider and the
ElevenLabs accent tag, the short-clip carrier and English homographs, the gender-cue
pool, the generator's prompt snippets and review checks, the dialect and spec
defaults, which syllabus to use, and the names of the code hooks it needs (hooks.py:
tokenizer, script, syllable counter, romanizer, level scale). `default.json` holds
what a pack leaves out (and is what a code without a pack gets).

Packs ship in the package (src/corvo/data/langs/) and can also live in storage at
`langs/<code>.json` (deployed: s3://<bucket>/data/langs/<code>.json, the storage root
being .../data), which overrides the bundled copy, so a new or edited pack
needs no redeploy. Storage is used once a store is registered (`use_store`; the
Lambdas do it); reads are cached for `STORAGE_TTL_S`. A storage pack that doesn't
validate is skipped with a warning (the bundled copy, if any, is used).

`status` (enabled / beta / disabled) and `requester` (who asked for a beta pack)
are for the language picker (FEEDBACK-AND-LANGUAGES.md, L2).

This module imports nothing else from corvo.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import cache
from importlib import resources
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from . import hooks

log = logging.getLogger(__name__)

STORE_PREFIX = "langs/"  # in storage, like the package's data/langs/
STORAGE_TTL_S = 60.0
DEFAULT = "default"
# Sections merged key by key over default.json's; every other key replaces it whole.
MERGED_SECTIONS = ("hooks", "speech", "short_clips", "prompts", "reading", "drills")

Status = Literal["enabled", "beta", "disabled"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Hooks(_Model):
    """Names of the code a language needs (registries in hooks.py)."""

    tokenizer: str = Field("spaces", description="How a line splits into words.")
    script: str = Field(
        "latin",
        description="Punctuation, sentence ends, matching, English-field checks, PDF fonts.",
    )
    syllables: str | None = Field(None, description="Syllable counter; none: no speed targets.")
    romanizer: str | None = Field(None, description="e.g. pinyin: written with every line.")
    level_scale: str | None = Field(
        None, description="The language's own level scale (hsk), for the vocabulary note."
    )


class Speech(_Model):
    native_syllables_per_s: float | None = Field(
        None, description="Native read speech; None: no syllable counter, so no speed-up."
    )
    final_listen_syllables_per_s: float = Field(
        7.0, description="Default target for the final 'Listen again'."
    )


class BuildUp(_Model):
    """Where a build-up fragment may start. Entries are words or '@list' (word_lists)."""

    bound_words: list[str] = Field(
        default_factory=list,
        description="Words that lean on the next: a fragment never starts right after one.",
    )
    no_start_words: list[str] = Field(
        default_factory=list,
        description="A fragment never starts with one, unless it opens a fixed_starts phrase.",
    )
    fixed_starts: list[str] = Field(default_factory=list, description='e.g. "por favor".')
    step_lead_words: list[str] = Field(
        default_factory=list,
        description="A step is skipped when the next only adds one of these in front.",
    )
    number_words: list[str] = Field(default_factory=list)
    tens_words: list[str] = Field(default_factory=list)
    number_joiner: str = Field("", description='The word joining tens and units ("treinta y dos").')
    numeral_chars: str = Field(
        "", description="Scripts without spaces: words made only of these are numbers."
    )
    short_line_words: int = Field(
        3, description="A line of this many words or fewer has no build-up."
    )
    min_fragment_words: int = Field(
        2,
        description="Words in the shortest fragment (unless it's a whole sentence); 1 where "
        "a word is a phrase (Japanese bunsetsu).",
    )
    min_step_words: int | None = Field(
        None,
        description="Fewest words a build-up step adds, the jump to the full line included, "
        "so a short line isn't built up one tiny word at a time. None: min_fragment_words "
        "(2; 1 where a word is a phrase, as in Japanese, whose lines are two to four "
        "bunsetsu).",
    )


class NounDrill(_Model):
    """The substitution drill whose cues are bare nouns (genders, measure words)."""

    mode: str
    spec_field: str
    prompt_label: str
    chapter: str
    signpost: str
    pdf_label: str


class NounCue(_Model):
    """What makes a noun-drill cue not bare: a leading word or character from `reject`."""

    leading: Literal["word", "char"]
    reject: list[str]
    issue: str
    message: str = Field(description="{cue} is replaced by the cue, quoted.")


class PackNounItem(_Model):
    """A noun-category review item (schema.NounItem): a noun whose gender, measure word
    or counter is drilled in spaced review."""

    noun: str = Field(description="The bare noun, as a drill cue.")
    form: str = Field(description="With its article / measure word / counter.")
    gloss: str = ""
    reading: str = ""
    marker: str = ""
    point: str = Field("", description="Syllabus point taught before it's drilled.")


class DrillSettings(_Model):
    """FSI-style drill selection (drills.py) for this language."""

    shift_after: str = Field(
        "",
        description="Level (A2) or band (HSK2, N4) after which lessons drop most "
        "replacement and variation drills for response and translation/review ones. "
        "Empty: never.",
    )
    yes_no_words: list[str] = Field(
        default_factory=list,
        description="Words a bare yes/no answer is made of (sí, no; はい, いいえ): a "
        "response-drill answer must say more than these.",
    )
    negation_words: list[str] = Field(
        default_factory=list,
        description="An 'answer no' response must contain one (no; 不, 没; ません, ない).",
    )
    noun_pool: list[PackNounItem] = Field(
        default_factory=list,
        description="Noun-category review items (empty: from gender_cue_pool).",
    )
    noun_point: str = Field(
        "", description="Syllabus point that teaches the noun category (gates new items)."
    )


class ShortClips(_Model):
    english_homographs: list[str] = Field(
        default_factory=list,
        description="Words spelled like English ones (accents folded), which a multilingual "
        "voice may read as English when said alone.",
    )
    context: tuple[str, str] = Field(
        ("", ""), description="(previous, next) text heard around a short target-language clip."
    )
    max_words: int = 2


class PackVoice(_Model):
    provider: str
    voice: str
    gender: Literal["female", "male"]
    accent: str = ""
    settings: dict[str, float] = Field(default_factory=dict)


class Voices(_Model):
    defaults: dict[str, dict[str, str]] = Field(
        default_factory=dict,
        description="Single-provider mode: provider -> role -> voice. A provider missing "
        "here falls back to config.DEFAULT_VOICES.",
    )
    pool: list[PackVoice] = Field(
        default_factory=list, description="Native voices pool mode casts."
    )
    short_homograph: dict[str, str] = Field(
        default_factory=dict,
        description="Azure voices {male, female} for a short clip spelled like English.",
    )
    elevenlabs_accent_tag: str = Field("", description='e.g. "[Mexican accent]" (Eleven v4).')


class FormulaVariant(_Model):
    """Another way to say a routine act: taught for recognition, after the main form."""

    forms: list[str] = Field(
        min_length=1, description='Its spellings, e.g. ["encantado", "encantada"].'
    )
    usage: str = Field(
        "",
        description="When it's used, if not just the same as the main form, e.g. 'agrees "
        "with the speaker'.",
    )
    also_means: str = Field(
        "",
        description="Its own other meaning, which it may always be used for, e.g. 'here it "
        "is (finding or pointing out something)'. Code can't tell the two uses apart, so "
        "such a variant is left to the review, and its lines keep their production card.",
    )


class FormulaGroup(_Model):
    """A routine act (handing something over, thanking, meeting someone...) with one
    main form the learner produces and variants they learn to recognize (formulas.py:
    produce one, recognize many, variants introduced in stages)."""

    act: str = Field(description="What it does, in English, e.g. 'handing something over'.")
    main: list[str] = Field(
        min_length=1,
        description='The production form and its inflections, e.g. ["aquí tiene", '
        '"aquí tienes"] (usted, tú).',
    )
    meaning: str = Field("", description="How to translate the main form, e.g. 'Here you go'.")
    variants: list[FormulaVariant] = Field(default_factory=list)
    note: str = Field(
        "",
        description="One English line on the difference, for the PDF's grammar note and the "
        "card backs once a variant has come up.",
    )
    introduce_after: int = Field(
        3,
        ge=0,
        description="Lessons whose dialog uses the main form before variants may appear "
        "(or sooner, once flashcard recall says a main-form line is known).",
    )


class Prompts(_Model):
    """The generator's language-specific prompt pieces (generate.system_prompt)."""

    new_words: str = ""
    text_extra: str = ""
    drills: str = ""
    fsi_drills: str = Field(
        "", description="Language-specific notes on the FSI drill types (planned lessons)."
    )
    english_only: str = ""
    formulas: list[FormulaGroup] = Field(
        default_factory=list,
        description="Routine acts with a main form and recognition variants (formulas.py).",
    )
    names: str = ""
    review_checks: str = Field("", description="What the native-speaker review checks.")


class Reading(_Model):
    """How a romanizer's readings show in the PDF (languages with a romanizer)."""

    ruby: bool = Field(
        True,
        description="Readings over the characters (pinyin for Chinese, furigana for Japanese).",
    )
    line: bool = Field(False, description="The romanized line (romaji) under each dialog line.")
    romaji_fade_after: str = Field(
        "",
        description='With a line: where a course\'s romaji = "fade" turns it off, a syllabus '
        "point id or band (lessons on points up to it keep it). Empty: the first band.",
    )


class LanguagePack(_Model):
    schema_version: Literal[1] = 1
    code: str = Field(description="Base language code, e.g. es, zh.")
    name: str = Field(description="English name, as narrated and in deck names.")
    picker_name: str = Field("", description="Name in the language picker (default: name).")
    status: Status = Field(
        description="enabled: offered to everyone; beta: to its requester; disabled: not offered."
    )
    requester: str = Field("", description="Beta packs: who asked for it (their email).")
    dialect: str = Field("", description="Default dialect, e.g. es-MX.")
    syllabus: str = Field("", description="data/syllabus/<syllabus>.yaml (default: code).")
    hooks: Hooks = Field(default_factory=Hooks)
    speech: Speech = Field(default_factory=Speech)
    word_lists: dict[str, list[str]] = Field(
        default_factory=dict, description="Named lists other fields refer to as '@name'."
    )
    buildup: BuildUp = Field(default_factory=BuildUp)
    function_words: list[str] = Field(
        default_factory=list, description="Assumed known from lesson one."
    )
    irregular_forms: dict[str, list[str]] = Field(
        default_factory=dict,
        description="Dictionary form -> forms not made by the regular endings (ir: voy, "
        "vas, va), so the known-vocabulary check counts them as the known word.",
    )
    noun_drill: NounDrill
    noun_cue: NounCue | None = None
    gender_cue_pool: list[str] = Field(
        default_factory=list, description="Nouns with a surprising gender, rotated through drills."
    )
    drills: DrillSettings = Field(default_factory=DrillSettings)
    short_clips: ShortClips = Field(default_factory=ShortClips)
    non_english_marks: str = Field(
        "", description="Characters that must not appear in English fields (latin script)."
    )
    voices: Voices = Field(default_factory=Voices)
    spec_defaults: dict[str, Any] = Field(
        default_factory=dict, description="LessonSpec fields whose default differs."
    )
    prompts: Prompts = Field(default_factory=Prompts)
    reading: Reading = Field(default_factory=Reading)
    course_toml_lesson: str = Field("", description="[lesson] lines a new course starts with.")
    notes: dict[str, str] = Field(default_factory=dict, description="For people; not read.")

    @model_validator(mode="after")
    def _check(self) -> LanguagePack:
        for kind, name in self.hooks.model_dump().items():
            if name is not None and name not in hooks.REGISTRIES[kind]:
                known = ", ".join(sorted(hooks.REGISTRIES[kind]))
                raise ValueError(f"unknown {kind} hook {name!r} (known: {known})")
        refs = [
            *(w for f in BuildUp.model_fields for w in _list(getattr(self.buildup, f))),
            *(self.noun_cue.reject if self.noun_cue else []),
        ]
        for ref in refs:
            if ref.startswith("@") and ref[1:] not in self.word_lists:
                raise ValueError(f"{ref!r} names no list in word_lists")
        if self.status == "beta" and not self.requester:
            raise ValueError("a beta pack needs its requester")
        return self

    def words(self, entries: list[str]) -> frozenset[str]:
        """The words of a list, with '@name' entries expanded from word_lists."""
        out: set[str] = set()
        for e in entries:
            out |= set(self.word_lists[e[1:]]) if e.startswith("@") else {e}
        return frozenset(out)

    @property
    def label(self) -> str:
        return self.picker_name or self.name


def _list(v: Any) -> list[str]:
    return v if isinstance(v, list) else []


# -- loading ---------------------------------------------------------------------------


class _Store(Protocol):
    def get(self, key: str) -> bytes | None: ...

    def keys(self, prefix: str = "") -> list[str]: ...


_store_source: Callable[[], _Store | None] | None = None
_store: _Store | None = None
_timed: dict[str, tuple[float, Any]] = {}  # storage reads: key -> (expires, value)
_parsed: dict[tuple[str, bytes], LanguagePack | None] = {}
_warned: set[str] = set()


def use_store(store: _Store | Callable[[], _Store | None] | None) -> None:
    """Read packs (and syllabi) from this store too: a Storage, or a function making
    one on first use. None: bundled packs only."""
    global _store_source, _store
    _store = None
    if store is None or callable(getattr(store, "get", None)):
        _store_source = (lambda: store) if store is not None else None  # type: ignore[assignment]
    else:
        _store_source = store  # type: ignore[assignment]
    clear_cache()


def clear_cache() -> None:
    _timed.clear()
    _parsed.clear()
    _warned.clear()


def _the_store() -> _Store | None:
    global _store
    if _store is None and _store_source is not None:
        _store = _store_source()
    return _store


def _warn_once(msg: str) -> None:
    if msg not in _warned:
        _warned.add(msg)
        log.warning(msg)


def _timed_read(key: str, read: Callable[[_Store], Any]) -> Any:
    """`read(store)`, cached for STORAGE_TTL_S; None without a store. A failed read
    keeps the last value (or None) and is retried after the TTL."""
    store = _the_store()
    if store is None:
        return None
    now = time.monotonic()
    hit = _timed.get(key)
    if hit and hit[0] > now:
        return hit[1]
    try:
        value = read(store)
    except Exception as e:  # offline, no permission, ...
        _warn_once(f"language packs: couldn't read {key} from storage ({e})")
        value = hit[1] if hit else None
    _timed[key] = (now + STORAGE_TTL_S, value)
    return value


_overlay: dict[str, bytes] = {}  # rel -> data, in this process only (overlaid())


@contextmanager
def overlaid(files: dict[str, bytes]) -> Iterator[None]:
    """Read these files (`langs/<code>.json`, `syllabus/<name>.yaml`) as if they were in
    storage, in this process only, while the block runs: how a drafted pack is tried
    (langgen.py) before anyone else can see it."""
    saved = dict(_overlay)
    _overlay.update(files)
    try:
        yield
    finally:
        _overlay.clear()
        _overlay.update(saved)


def storage_data(rel: str) -> bytes | None:
    """`<rel>` from storage (cached), or None."""
    if rel in _overlay:
        return _overlay[rel]
    return _timed_read(rel, lambda s: s.get(rel))


@cache
def bundled_data(rel: str) -> bytes | None:
    try:
        return resources.files("corvo.data").joinpath(rel).read_bytes()
    except (FileNotFoundError, IsADirectoryError):
        return None


def data_file(rel: str) -> bytes | None:
    """`<rel>` (langs/es.json, syllabus/es.yaml): storage's copy if there is one, else
    the package's data/<rel>."""
    return storage_data(rel) or bundled_data(rel)


def bundled_codes() -> list[str]:
    folder = resources.files("corvo.data").joinpath("langs")
    names = (p.name for p in folder.iterdir() if p.name.endswith(".json"))
    return sorted(n.removesuffix(".json") for n in names if n != f"{DEFAULT}.json")


def storage_codes() -> list[str]:
    def read(store: _Store) -> list[str]:
        keys = store.keys(STORE_PREFIX)
        return sorted(
            k[len(STORE_PREFIX) : -len(".json")]
            for k in keys
            if k.endswith(".json") and "/" not in k[len(STORE_PREFIX) :]
        )

    stored = set(_timed_read(STORE_PREFIX, read) or [])
    stored |= {
        k[len(STORE_PREFIX) : -len(".json")]
        for k in _overlay
        if k.startswith(STORE_PREFIX) and k.endswith(".json")
    }
    return sorted(c for c in stored if c != DEFAULT)


def _merge(base: dict[str, Any], own: dict[str, Any]) -> dict[str, Any]:
    # A pack names itself and its status; default.json's notes are about default.json.
    base = {k: v for k, v in base.items() if k not in ("code", "name", "status", "notes")}
    out = {**base, **own}
    for section in MERGED_SECTIONS:
        if isinstance(base.get(section), dict) and isinstance(own.get(section), dict):
            out[section] = {**base[section], **own[section]}
    return out


def _default_dict() -> dict[str, Any]:
    raw = bundled_data(f"langs/{DEFAULT}.json")
    assert raw is not None, "data/langs/default.json is missing"
    return json.loads(raw)


def parse_pack(raw: bytes | str | dict[str, Any], code: str | None = None) -> LanguagePack:
    """A pack from its JSON, over default.json; raises ValueError if it doesn't
    validate (or isn't the pack for `code`)."""
    data = raw if isinstance(raw, dict) else json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("a language pack is a JSON object")
    try:
        pack = LanguagePack.model_validate(_merge(_default_dict(), data))
    except ValidationError as e:
        raise ValueError(str(e)) from None
    if code is not None and pack.code != code:
        raise ValueError(f"pack {pack.code!r} stored as {code!r}")
    return pack


def _parsed_pack(source: str, code: str, raw: bytes) -> LanguagePack | None:
    key = (code, raw)
    if key not in _parsed:
        try:
            _parsed[key] = parse_pack(raw, None if code == DEFAULT else code)
        except ValueError as e:
            _warn_once(f"language pack {code!r} from {source} is invalid, skipped: {e}")
            _parsed[key] = None
    return _parsed[key]


def load_pack(code: str) -> LanguagePack | None:
    """The pack for a base code: storage's if valid, else the bundled one, else None."""
    if not code or code == DEFAULT:
        return None
    raw = storage_data(f"langs/{code}.json")
    if raw is not None and (pack := _parsed_pack("storage", code, raw)) is not None:
        return pack
    raw = bundled_data(f"langs/{code}.json")
    return _parsed_pack("the package", code, raw) if raw is not None else None


def pack_source(code: str) -> str | None:
    """Where load_pack(code) comes from: "storage", "package", or None."""
    raw = storage_data(f"langs/{code}.json")
    if raw is not None and _parsed_pack("storage", code, raw) is not None:
        return "storage"
    raw = bundled_data(f"langs/{code}.json")
    if raw is not None and _parsed_pack("the package", code, raw) is not None:
        return "package"
    return None


def default_pack(code: str = "", name: str = "") -> LanguagePack:
    """default.json as the pack of a code that has none."""
    raw = bundled_data(f"langs/{DEFAULT}.json")
    assert raw is not None
    base = _parsed_pack("the package", DEFAULT, raw)
    assert base is not None
    return base.model_copy(update={"code": code, "name": name})


def all_packs() -> list[LanguagePack]:
    """Every pack, bundled or in storage, by code (any status)."""
    codes = sorted(set(bundled_codes()) | set(storage_codes()))
    return [p for c in codes if (p := load_pack(c)) is not None]
