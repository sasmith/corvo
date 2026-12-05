"""Drafting a language pack and the automatic gates (FEEDBACK-AND-LANGUAGES.md, L2).

A Tier 1 request (langs/catalog.py) is built in stages, each of which langreq.py runs
and saves before the next, so a build can cross Lambda invocations:

1. `draft_pack`: the model writes the language's data (word lists, build-up words,
   function words, gender cues, short-clip carrier, English look-alikes, the generator's
   prompt snippets in the language, an ElevenLabs accent tag if the dialect needs one,
   and a test sentence). Code turns it into a pack (`assemble_pack`); voices come next.
2. `draft_syllabus`: about 60 grammar points in the shape and CEFR levels of es.yaml.
   The schema gate is here: the pack must parse (pack.parse_pack) and the syllabus must
   validate (syllabus.Syllabus); the model gets the errors back and tries again (twice).
3. `voices`: candidates from Azure's voices/list for the locale and the ElevenLabs
   account's voices verified for the language (Eleven v4 turbo, the accent tag in
   front); every one synthesizes the test sentence (gate: synthesizes).
4. `listen`: ElevenLabs speech-to-text on each clip: the language it hears must be the
   requested one, and the words close to the sentence (gate: language ID). Where the
   dialect has an acoustic accent check (ACCENT_CHECKS, e.g. seseo for Latin American
   Spanish: c/z said like s, measured on Eleven voices as in the es accent-tag work),
   that runs too. Voices that fail are dropped from the pack; the gate fails if fewer
   than one female and one male voice are left.
5. `lesson`: a first lesson planned from the new syllabus, generated with the drafted
   prompts (the generator's own checks and review), `validate`d, then rendered with the
   pack's voices to MP3 and PDF (gate: a full test lesson). Alex listens to it.

Every model call's usage and every clip's characters are added up (`Costs`) and count
against the requester's monthly cap (langreq.py).
"""

from __future__ import annotations

import io
import json
import logging
import math
import re
import statistics
import tempfile
import wave
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .langs.catalog import Classification

log = logging.getLogger("corvo")

EST_USD = 4.0  # what one build is assumed to cost when checking the cap beforehand
MAX_BUILD_USD = 6.0  # a build that has spent this much stops (and goes to Alex)
SYLLABUS_POINTS = 60
MAX_DRAFT_TRIES = 3
STT_MIN_PROBABILITY = 0.6  # Azure's recognition confidence (~0.97 for a native voice)
# Where Azure's confidence runs lower for every voice: Japanese scores 0.43-0.45 even for
# its own ja-JP neural voices with a near-perfect transcript (measured 2026-11-06).
STT_MIN_PROBABILITY_BY_LANG = {"ja": 0.3}
STT_MIN_WORDS = 0.6  # share of the sentence's words heard back
MAX_PER_GENDER = {"azure": 3, "elevenlabs": 2}
NARRATOR = "en-US-AndrewMultilingualNeural"


# -- 1. the pack's data -----------------------------------------------------------------

PACK_SYSTEM = """\
You are drafting a language pack for Corvo, an app that makes audio language lessons in the
style of Pimsleur and Language Transfer: an English narrator, short dialogs voiced by native
speakers, build-ups, substitution drills, and flashcards. A pack is the data Corvo needs
about one target language. You write the data; code assembles it. Write for the requested
dialect: its spelling, vocabulary and usage.

Fields:
- articles, bound, conjunctions, prepositions, tens: word lists. `bound` holds words that
  lean on the next word, so a build-up fragment must never start right after one: object and
  reflexive pronouns, articles and article contractions, possessive determiners, the negation
  particle. `tens` are the number words for 30, 40, ... 90 (or what the language uses).
  Lowercase, without punctuation. Use an empty list where the language has none.
- fixed_starts: up to a dozen common phrases that open with a preposition or conjunction and
  are fine to start a fragment with ("por favor", "de nada" in Spanish).
- number_words: cardinal number words from 1 to 29, then hundreds, thousand, million (plural
  forms too); number_joiner: the word joining tens and units if there is one ("y" in
  "treinta y dos"), else "".
- function_words: about 40-50 very common short words a learner is assumed to know from the
  first lesson (articles, pronouns, the commonest prepositions, "yes", "no", "very", "is").
- has_grammatical_gender: whether nouns have grammatical gender shown by an article.
- gender_cue_pool: if it has gender, about 30 common nouns, WITH their article, whose gender
  a learner is likely to get wrong; else [].
- english_homographs: up to 80 words of the language spelled like an English word once
  accents are removed ("doctor", "hotel", "menu"), which a voice may read as English when
  said alone. Lowercase, accents folded.
- short_clip_context: two short sentences in the language, said around a one- or two-word
  clip so a voice reads it in the language: [before, after]. The first ends by introducing
  the next word ("... The next word is:"), the second follows it ("Very good. Now the next
  word in <language>.").
- non_english_marks: characters of the language's alphabet that never occur in English text,
  including in common loanwords (so not é, which "café" uses). Inverted punctuation counts.
- prompts: the lesson generator's instructions that mention the language, rewritten for this
  language from the Spanish templates you are given. Keep every rule and the structure; change
  the examples to natural examples in this language and dialect, and adapt what doesn't
  apply (e.g. register "tú vs usted" becomes the language's own; a language without gender
  drops the gender-drill paragraph and says to write no gender drills). Keep each one a
  bullet list in the template's form, ending with a newline, except review_checks, which is
  one paragraph ending with a space.
- accent_tag: an ElevenLabs v4 audio tag such as "[Quebecois accent]" when the requested
  dialect isn't what a multilingual voice speaks by default for this language; "" when the
  default is right (for most languages the default is the standard variety of the main
  country). You are given a suggestion; keep it unless it's wrong.
- test_sentence: one natural sentence of 14-20 words in the dialect, using everyday
  vocabulary and sounds typical of the dialect, for checking that voices speak it.
- notes: two or three sentences for the person reviewing the pack: anything unusual about
  the language that a lesson generator needs to know, and any doubts about your lists.
"""

PACK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "articles": {"type": "array", "items": {"type": "string"}},
        "bound": {"type": "array", "items": {"type": "string"}},
        "conjunctions": {"type": "array", "items": {"type": "string"}},
        "prepositions": {"type": "array", "items": {"type": "string"}},
        "tens": {"type": "array", "items": {"type": "string"}},
        "fixed_starts": {"type": "array", "items": {"type": "string"}},
        "number_words": {"type": "array", "items": {"type": "string"}},
        "number_joiner": {"type": "string"},
        "function_words": {"type": "array", "items": {"type": "string"}},
        "has_grammatical_gender": {"type": "boolean"},
        "gender_cue_pool": {"type": "array", "items": {"type": "string"}},
        "english_homographs": {"type": "array", "items": {"type": "string"}},
        "short_clip_context": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 2,
            "maxItems": 2,
        },
        "non_english_marks": {"type": "string"},
        "prompts": {
            "type": "object",
            "properties": {
                "new_words": {"type": "string"},
                "drills": {"type": "string"},
                "english_only": {"type": "string"},
                "names": {"type": "string"},
                "review_checks": {"type": "string"},
            },
            "required": ["new_words", "drills", "english_only", "names", "review_checks"],
        },
        "accent_tag": {"type": "string"},
        "test_sentence": {"type": "string"},
        "notes": {"type": "string"},
    },
    "required": [
        "articles", "bound", "conjunctions", "prepositions", "tens", "fixed_starts",
        "number_words", "number_joiner", "function_words", "has_grammatical_gender",
        "gender_cue_pool", "english_homographs", "short_clip_context", "non_english_marks",
        "prompts", "accent_tag", "test_sentence", "notes",
    ],
}  # fmt: skip


def pack_request(c: Classification) -> str:
    """The user turn of the pack draft: the language and the Spanish templates."""
    from .langs.pack import _default_dict

    templates = _default_dict()["prompts"]
    return json.dumps(
        {
            "language": c.language,
            "code": c.code,
            "dialect": c.dialect,
            "locale": c.locale,
            "suggested_accent_tag": c.accent_tag,
            "spanish_templates": {k: templates[k] for k in PACK_SCHEMA["properties"]["prompts"]
                                  ["properties"]},
        },
        ensure_ascii=False,
        indent=1,
    )  # fmt: skip


def _words(v: Any) -> list[str]:
    out = []
    for w in v or []:
        w = " ".join(str(w).split())
        if w and w not in out:
            out.append(w)
    return out


def assemble_pack(
    c: Classification, draft: dict[str, Any], requester: str, multi_dialect: bool
) -> dict[str, Any]:
    """The pack JSON from the model's draft (voices are added after the voice gates)."""
    gender = bool(draft.get("has_grammatical_gender")) and bool(draft.get("articles"))
    lists = {k: _words(draft.get(k)) for k in ("articles", "bound", "conjunctions", "prepositions")}
    lists["tens"] = _words(draft.get("tens"))
    word_lists = {k: v for k, v in lists.items() if v}

    def refs(*names: str) -> list[str]:
        return [f"@{n}" for n in names if n in word_lists]

    prompts = {
        k: str(v) for k, v in (draft.get("prompts") or {}).items() if isinstance(v, str) and v
    }
    pack: dict[str, Any] = {
        "code": c.code,
        "name": c.language,
        "picker_name": c.label if multi_dialect else "",
        "status": "beta",
        "requester": requester,
        "dialect": c.locale,
        "syllabus": c.code,
        "hooks": {"tokenizer": "spaces", "script": "latin"},
        "word_lists": word_lists,
        "buildup": {
            "bound_words": refs("bound", "prepositions"),
            "no_start_words": refs("conjunctions", "prepositions"),
            "step_lead_words": refs("conjunctions", "articles"),
            "fixed_starts": _words(draft.get("fixed_starts")),
            "number_words": refs("tens") + _words(draft.get("number_words")),
            "tens_words": refs("tens"),
            "number_joiner": str(draft.get("number_joiner") or "").strip(),
        },
        "function_words": _words(draft.get("function_words")),
        "noun_cue": (
            {
                "leading": "word",
                "reject": ["@articles"],
                "issue": "gender_cue_has_article",
                "message": "gender drill cue {cue} must be a bare noun, without an article",
            }
            if gender
            else None
        ),
        "gender_cue_pool": _words(draft.get("gender_cue_pool")) if gender else [],
        "short_clips": {
            "english_homographs": sorted(
                {w.lower() for w in _words(draft.get("english_homographs"))}
            ),
            "context": list((draft.get("short_clip_context") or ["", ""])[:2]),
            "max_words": 2,
        },
        "non_english_marks": "".join(dict.fromkeys(str(draft.get("non_english_marks") or ""))),
        "voices": {"elevenlabs_accent_tag": str(draft.get("accent_tag") or "").strip()},
        "spec_defaults": {} if gender else {"gender_drills": 0},
        "prompts": prompts,
        "notes": {
            "generated": f"Drafted by Corvo's language request for {requester} "
            f"({c.label}, {c.locale}); passed the automatic gates (langgen.py).",
            "draft": str(draft.get("notes") or ""),
            "speech": "No syllable counter for this language, so no speed targets.",
        },
    }
    return pack


# -- 2. the syllabus --------------------------------------------------------------------

SYLLABUS_SYSTEM = """\
You are writing the grammar syllabus for Corvo, an app that makes audio language lessons.
The syllabus is the long-term backbone the lesson planner walks through: an ordered list of
grammar points, in teaching order, each taught by one or two lessons. You are given the
Spanish syllabus as the model of shape, granularity and wording: write the requested
language's own syllabus in the same style, for its dialect (its forms of address, its
vocabulary in examples), not a translation of the Spanish one.

Rules:
- About {n} points: roughly 55% A1, 35% A2, 10% B1. Levels never go down (all A1 first).
- id: "<code>.<level>.<snake_case_name>" with the level in lowercase (fr.a1.greetings);
  unique; never reused.
- title: short. description: what the learner should be able to do, for the lesson
  generator, one to three sentences, may mention the key forms.
- examples: two to five short sentences in the language showing the point.
- requires: ids of points that must come first; each must appear EARLIER in the list.
- perspective_sensitive: true for a point whose forms depend on who is speaking and where
  (this/that, here/there, my/your, come/go, bring/take, give/receive), so a question and
  its answer use different forms; else omit.
- forms: for a point that is a list of forms rather than one pattern (irregular verbs of
  one kind, stem-change verbs, demonstratives, possessives, measure words, counters), the
  forms as written in sentences; a form spelled several ways (by person, gender or
  number) lists those spellings (querer: quiero, quieres, quiere). The planner spreads
  them over the drill items. Omit for anything else, and for one verb's person paradigm.
- Start with greetings, pronouns, the commonest verbs, articles and gender (if any),
  plurals, numbers, questions, negation; build to past and future tenses by A2.
"""

SYLLABUS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "points": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "level": {"type": "string", "enum": ["A1", "A2", "B1", "B2"]},
                    "band": {
                        "type": "string",
                        "description": "The language's own level scale, where it has one "
                        "(JLPT: N5, N4, N3); else omit.",
                    },
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "examples": {"type": "array", "items": {"type": "string"}},
                    "requires": {"type": "array", "items": {"type": "string"}},
                    "perspective_sensitive": {
                        "type": "boolean",
                        "description": "The point's forms depend on who is speaking and "
                        "where (this/that, here/there, my/your, come/go); else omit.",
                    },
                    "forms": {
                        "type": "array",
                        "description": "The point's list of forms, when it is one (see the "
                        "rules); else omit.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "matches": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Its spellings, when not just the name.",
                                },
                            },
                            "required": ["name"],
                        },
                    },
                },
                "required": ["id", "level", "title", "description", "examples"],
            },
        },
        "header": {
            "type": "string",
            "description": "A few comment lines for the top of the YAML file: what the "
            "syllabus is and which variety it follows.",
        },
    },
    "required": ["points", "header"],
}


def syllabus_request(c: Classification) -> str:
    from .langs.pack import bundled_data

    guide = SYLLABUS_GUIDES.get(c.code)
    model = guide.model if guide else "es"
    name = {"es": "Spanish", "zh": "Chinese"}.get(model, model)
    text = (bundled_data(f"syllabus/{model}.yaml") or b"").decode("utf-8")
    return (
        f"Language: {c.language} ({c.code}), dialect {c.dialect} ({c.locale}).\n\n"
        f"The {name} syllabus, as the model of shape:\n\n{text}"
    )


@dataclass(frozen=True)
class SyllabusGuide:
    """A language whose syllabus follows its own level scale (bands) instead of the
    CEFR shares in SYLLABUS_SYSTEM: the rules that replace them, the band of each CEFR
    level, the point count, and which bundled syllabus the model sees as the example."""

    rules: str
    bands: dict[str, str]  # band -> the CEFR level its points get
    points: tuple[int, int]
    model: str = "zh"  # a syllabus with bands


SYLLABUS_GUIDES: dict[str, SyllabusGuide] = {
    "ja": SyllabusGuide(
        rules="""\
- About {n} points ({lo}-{hi}), from JLPT N5 to N3: roughly 45% N5, 35% N4, 20% N3.
  `band` is the JLPT level (N5, N4, N3); `level` is the rough CEFR equivalent (N5 A1,
  N4 A2, N3 B1). Bands and levels never go back (all N5 first, then N4, then N3).
- id: "ja.<level>.<snake_case_name>" with the CEFR level in lowercase (ja.a1.desu);
  unique; never reused.
- title: short. description: what the learner should be able to do, for the lesson
  generator, one to three sentences, in English; it may quote the key forms in Japanese.
- examples: two to five short sentences in Japanese, kanji and kana as an adult native
  writes them (私は学生です。).
- requires: ids of points that must come first; each must appear EARLIER in the list.
- perspective_sensitive: true for a point whose forms depend on who is speaking and where
  (こ/そ/あ words, 行く/来る, あげる/くれる), so a question and its answer use different
  forms; else omit.
- forms: for a point that is a list of forms rather than one pattern (counters, こ/そ/あ
  words), the forms as written in sentences (本, 枚, 匹); a form spelled several ways
  lists those spellings. The planner spreads them over the drill items. Else omit.
- Polite style first: です/ます forms (present, past, negative, past negative) and the
  polite te-form requests come before any plain form; the plain (dictionary, ない, た)
  forms and casual speech start at N4, after the polite system is in place.
- Cover, in a sensible teaching order: greetings and set phrases; X は Y です and
  questions with か; the particles は が を に で へ と も の から まで (each where it is
  first needed, は vs が more than once); こ/そ/あ/ど words; numbers, time, dates and
  prices; counters (つ, 人, 本, 枚, 匹, 冊, 台, 杯, with their sound changes);
  existence and location with いる/ある; verb groups (う-verbs, る-verbs, する and 来る)
  and the ます forms; い- and な-adjectives, present, past and negative; the te-form
  (sequences, requests てください, ている, permission てもいい, prohibition てはいけない);
  wanting (たい, ほしい); invitations (ましょう, ませんか); likes and abilities (好き,
  上手, できる); reasons (から, ので); comparisons (より, 一番); experience (たことが
  ある); the plain forms and casual speech; と思う and quoting; ～とき; the potential form;
  giving and receiving (あげる, くれる, もらう and てあげる, てくれる, てもらう);
  conditionals (たら, ば, と); the volitional and つもり; ～ようになる and ～ようにする;
  ～そう, ～らしい, ～ようだ; the passive and causative; basic keigo (honorific and humble).
""",
        bands={"N5": "A1", "N4": "A2", "N3": "B1"},
        points=(60, 80),
    ),
}


def syllabus_system(code: str) -> str:
    """SYLLABUS_SYSTEM, with a language's own level-scale rules where it has a guide."""
    guide = SYLLABUS_GUIDES.get(code)
    if guide is None:
        return SYLLABUS_SYSTEM.replace("{n}", str(SYLLABUS_POINTS))
    head = SYLLABUS_SYSTEM.split("\nRules:\n")[0]
    name = {"es": "Spanish", "zh": "Chinese"}.get(guide.model, guide.model)
    head = head.replace("the\nSpanish syllabus", f"the\n{name} syllabus").replace(
        "the Spanish one", f"the {name} one"
    )
    lo, hi = guide.points
    rules = guide.rules.replace("{n}", str((lo + hi) // 2)).replace("{lo}", str(lo))
    return head + "\nRules:\n" + rules.replace("{hi}", str(hi))


def syllabus_yaml(c: Classification, draft: dict[str, Any]) -> str:
    """The syllabus file (data/syllabus/<code>.yaml) from the model's draft."""
    import yaml

    header = "\n".join(
        "# " + line.lstrip("#").strip() if line.lstrip("#").strip() else "#"
        for line in str(draft.get("header") or "").strip().splitlines()
    )
    points = []
    for p in draft.get("points") or []:
        band = str(p.get("band") or "").strip()
        point = {
            "id": str(p.get("id", "")).strip(),
            "level": p.get("level"),
            **({"band": band} if band else {}),
            "title": " ".join(str(p.get("title", "")).split()),
            "description": " ".join(str(p.get("description", "")).split()),
            "examples": [str(e) for e in p.get("examples") or []],
        }
        if p.get("requires"):
            point["requires"] = [str(r) for r in p["requires"]]
        if p.get("perspective_sensitive") is True:
            point["perspective_sensitive"] = True
        forms = []
        for f in p.get("forms") or []:
            name = str((f or {}).get("name", "")).strip() if isinstance(f, dict) else ""
            if not name:
                continue
            spellings = [str(m).strip() for m in f.get("matches") or [] if str(m).strip()]
            forms.append({name: spellings} if spellings and spellings != [name] else name)
        if forms:
            point["forms"] = forms
        points.append(point)
    body = yaml.safe_dump(
        {"language": c.code, "dialect": c.locale, "points": points},
        allow_unicode=True,
        sort_keys=False,
        width=100,
    )
    note = f"# Drafted by Corvo's language request ({c.label}); reviewed by the gates only.\n"
    return (header + "\n" if header else "") + note + "\n" + body


def check_syllabus(text: str, code: str) -> list[str]:
    """Problems with a drafted syllabus ([] if none): the schema gate's half."""
    from pydantic import ValidationError

    from .syllabus import Syllabus
    from .yamlio import load_yaml

    try:
        syl = Syllabus.model_validate(load_yaml(text))
    except (ValidationError, ValueError) as e:
        return [str(e)[:1500]]
    problems = []
    if syl.language != code:
        problems.append(f"language is {syl.language!r}, not {code!r}")
    guide = SYLLABUS_GUIDES.get(code)
    lo, hi = guide.points if guide else (40, 80)
    if not lo <= len(syl.points) <= hi:
        n = (lo + hi) // 2 if guide else SYLLABUS_POINTS
        problems.append(f"{len(syl.points)} points; write about {n}")
    if syl.points and syl.points[0].level != "A1":
        problems.append("the first point must be A1")
    if guide:
        for p in syl.points:
            if p.band not in guide.bands:
                problems.append(f"{p.id}: band {p.band!r} is not one of {list(guide.bands)}")
            elif guide.bands[p.band] != p.level:
                problems.append(f"{p.id}: band {p.band} goes with level {guide.bands[p.band]}")
    return problems


# -- 3. voices --------------------------------------------------------------------------


@dataclass
class Candidate:
    provider: str
    voice: str
    gender: str
    accent: str = ""
    name: str = ""  # a person's label (ElevenLabs "Roger")
    settings: dict[str, float] = field(default_factory=dict)  # e.g. ElevenLabs stability

    @property
    def ref(self) -> str:
        return f"{self.provider}:{self.voice}"


def azure_voice_list(region: str, key: str) -> list[dict[str, Any]]:
    """Azure's REST voices/list (every voice of the region)."""
    import httpx

    r = httpx.get(
        f"https://{region}.tts.speech.microsoft.com/cognitiveservices/voices/list",
        headers={"Ocp-Apim-Subscription-Key": key, "User-Agent": "corvo"},
        timeout=60,
    )
    r.raise_for_status()
    return list(r.json())


def pick_azure(voices: list[dict[str, Any]], locale: str, per_gender: int) -> list[Candidate]:
    """The locale's neural voices, plain ones (not Multilingual or HD previews) first."""
    mine = [
        v
        for v in voices
        if v.get("Locale") == locale and ":" not in v.get("ShortName", "")
        and v.get("VoiceType", "Neural") == "Neural"
    ]  # fmt: skip
    mine.sort(key=lambda v: ("Multilingual" in v["ShortName"], v["ShortName"]))
    out: list[Candidate] = []
    for gender in ("female", "male"):
        same = [v for v in mine if str(v.get("Gender", "")).lower() == gender]
        out += [Candidate("azure", v["ShortName"], gender, locale) for v in same[:per_gender]]
    return out


def pick_elevenlabs(
    voices: list[Any],
    c: Classification,
    per_gender: int,
    preferred: dict[str, dict[str, float]] | None = None,
) -> list[Candidate]:
    """Account voices verified for the language (voices.elevenlabs_voices): the ones the
    deployment already casts (`preferred`: voice id -> its settings) first, then the
    dialect's locale first. A voice native to a third language (labels.language neither
    English nor this one, e.g. a Mandarin voice verified for French) is left out: it
    would carry that accent."""
    preferred = preferred or {}
    scored = []
    for v in voices:
        spoken = v.speaks(c.code)
        labels = v.labels or {}
        gender = str(labels.get("gender") or "").lower()
        native = str(labels.get("language") or "en").lower()
        if spoken is None or gender not in ("female", "male") or native not in ("en", c.code):
            continue
        same_locale = (spoken.locale or "").lower() == c.locale.lower()
        scored.append((v.voice_id not in preferred, not same_locale, v.name, gender, v.voice_id))
    scored.sort()
    out: list[Candidate] = []
    for gender in ("female", "male"):
        same = [s for s in scored if s[3] == gender][:per_gender]
        out += [
            Candidate("elevenlabs", s[4], gender, c.locale, s[2], dict(preferred.get(s[4], {})))
            for s in same
        ]
    return out


# -- 4. listening: speech-to-text and accent checks ----------------------------------------


def azure_stt(wav: bytes, locale: str, region: str, key: str) -> dict[str, Any]:
    """Azure fast transcription with language identification among `locale` and a few
    others (English and the big Latin-script languages): {language (the locale it
    heard), probability (its recognition confidence), text}."""
    import time as _time

    import httpx

    base = locale.split("-")[0]
    others = [loc for loc in STT_LOCALES if loc.split("-")[0] != base]
    definition = {"locales": [locale, *others], "profanityFilterMode": "None"}
    for attempt in range(1, 6):  # 429: the resource's rate limit clears in seconds
        r = httpx.post(
            f"https://{region}.api.cognitive.microsoft.com/speechtotext/transcriptions:transcribe",
            params={"api-version": "2024-11-15"},
            headers={"Ocp-Apim-Subscription-Key": key},
            files={"audio": ("clip.wav", wav, "audio/wav")},
            data={"definition": json.dumps(definition)},
            timeout=120,
        )
        if r.status_code != 429 or attempt == 5:
            break
        try:
            wait = float(r.headers.get("Retry-After", ""))
        except ValueError:
            wait = 2.0**attempt
        _time.sleep(min(max(wait, 1.0), 30.0))
    if r.status_code != 200:
        raise RuntimeError(f"Azure speech-to-text {r.status_code}: {r.text[:300]}")
    data = r.json()
    phrases = data.get("phrases") or []
    seconds: dict[str, float] = {}
    for p in phrases:
        loc = str(p.get("locale") or "")
        seconds[loc] = seconds.get(loc, 0.0) + float(p.get("durationMilliseconds") or 1)
    heard = max(seconds, key=lambda k: seconds[k]) if seconds else ""
    conf = [float(p.get("confidence") or 0) for p in phrases if p.get("locale") == heard]
    text = " ".join(str(p.get("text") or "") for p in data.get("combinedPhrases") or [])
    return {
        "language": heard,
        "probability": round(sum(conf) / len(conf), 3) if conf else 0.0,
        "text": text,
    }


# Languages Azure's language identification chooses among, besides the requested one.
STT_LOCALES = ("en-US", "es-ES", "fr-FR", "it-IT", "de-DE", "pt-BR")


def elevenlabs_stt(audio: bytes, filename: str = "clip.wav") -> dict[str, Any]:
    """ElevenLabs speech-to-text (scribe_v1): {language, probability, text}. Not used by
    default: the deployment's ElevenLabs key has no speech_to_text permission (checked
    2026-11-06), so the gate uses azure_stt."""
    import httpx

    from .tts import ELEVENLABS_API, _require_env

    r = httpx.post(
        f"{ELEVENLABS_API}/v1/speech-to-text",
        headers={"xi-api-key": _require_env("ELEVENLABS_API_KEY")},
        data={"model_id": "scribe_v1", "tag_audio_events": "false"},
        files={"file": (filename, audio, "audio/wav")},
        timeout=120,
    )
    if r.status_code != 200:
        raise RuntimeError(f"ElevenLabs speech-to-text {r.status_code}: {r.text[:300]}")
    data = r.json()
    return {
        "language": str(data.get("language_code") or ""),
        "probability": float(data.get("language_probability") or 0.0),
        "text": str(data.get("text") or ""),
    }


def _norm_words(text: str) -> list[str]:
    from .langs import fold_accents

    return re.findall(r"[a-z0-9]+", fold_accents(text.lower()))


def words_heard(sentence: str, heard: str) -> float:
    """Share of the sentence's words that are in the transcript; for a script without
    spaces (Japanese, Chinese), the share of its characters heard back in order."""
    want = _norm_words(sentence)
    if not want or _CJK.search(sentence):
        import difflib

        a = [ch for ch in sentence if _CJK.match(ch)]
        b = [ch for ch in heard if _CJK.match(ch)]
        if not a:
            return 0.0
        same = sum(
            m.size
            for m in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks()
        )
        return round(same / len(a), 2)
    got = set(_norm_words(heard))
    return round(sum(w in got for w in want) / len(want), 2)


# Kana and CJK ideographs (scripts written without spaces).
_CJK = re.compile(r"[\u3041-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff々]")


def language_matches(heard: str, c: Classification) -> bool:
    h = heard.lower().split("-")[0].split("_")[0]
    return h in {c.code, c.iso3}


def judge_listen(stt: dict[str, Any], sentence: str, c: Classification) -> tuple[bool, str]:
    share = words_heard(sentence, stt.get("text", ""))
    ok_lang = language_matches(stt.get("language", ""), c)
    prob = float(stt.get("probability") or 0)
    floor = STT_MIN_PROBABILITY_BY_LANG.get(c.code, STT_MIN_PROBABILITY)
    ok = ok_lang and prob >= floor and share >= STT_MIN_WORDS
    why = f"heard {stt.get('language') or '?'} (p={prob:.2f}), {share:.0%} of the words"
    return ok, why


def _samples(wav: bytes) -> tuple[list[int], int]:
    with wave.open(io.BytesIO(wav), "rb") as w:
        rate, n = w.getframerate(), w.getnframes()
        raw = w.readframes(n)
        width = w.getsampwidth()
    if width != 2:
        raise ValueError("16-bit audio expected")
    count = len(raw) // 2
    import struct

    return list(struct.unpack(f"<{count}h", raw[: count * 2])), rate


def hiss(samples: list[int], rate: int, start: float, end: float) -> float:
    """High-frequency energy of [start, end) s: mean squared first difference, which
    weights energy by frequency (an /s/ hisses loudly up high; a /θ/ is weak)."""
    a, b = max(0, int(start * rate)), min(len(samples), int(end * rate))
    if b - a < 3:
        return 0.0
    seg = samples[a:b]
    return sum((seg[i] - seg[i - 1]) ** 2 for i in range(1, len(seg))) / (len(seg) - 1)


# Seseo (Latin American Spanish): c before e/i and z sound like s. Measured as in the es
# accent-tag work (corvo.toml: "c/z vs s hiss energy on 17 words per voice"): the hiss of
# the c/z letters against the hiss of the s letters in the same clips.
SESEO_TEXT = (
    "Cecilia cierra la caja azul con cinco cerezas. "
    "El zapato de Susana está en la plaza, cerca del cine. "
    "Gracias, señora, la cerveza y la sopa son para Sergio."
)
SESEO_MIN_RATIO = 0.5  # c/z hiss over s hiss; 'th' is far weaker than 's'


def letter_windows(text: str, starts: list[float], end_s: float) -> dict[str, list[tuple]]:
    """(start, end) of each c-before-e/i or z ("cz") and each s ("s") letter, from
    per-character start times."""
    out: dict[str, list[tuple]] = {"cz": [], "s": []}
    low = text.lower()
    for i, ch in enumerate(low):
        nxt = low[i + 1] if i + 1 < len(low) else ""
        if ch == "z" or (ch == "c" and nxt in "eiéí"):
            kind = "cz"
        elif ch == "s":
            kind = "s"
        else:
            continue
        a = starts[i]
        b = starts[i + 1] if i + 1 < len(starts) else end_s
        if b > a:
            out[kind].append((a, b))
    return out


def seseo_ratio(wav: bytes, text: str, starts: list[float]) -> float:
    samples, rate = _samples(wav)
    windows = letter_windows(text, starts, len(samples) / rate)
    cz = [hiss(samples, rate, a, b) for a, b in windows["cz"]]
    s = [hiss(samples, rate, a, b) for a, b in windows["s"]]
    if not cz or not s or statistics.median(s) <= 0:
        return math.nan
    return round(statistics.median(cz) / statistics.median(s), 3)


@dataclass
class AccentCheck:
    """An acoustic check of one dialect feature on an aligned ElevenLabs clip."""

    text: str
    measure: Callable[[bytes, str, list[float]], float]
    passes: Callable[[float], bool]
    what: str


ACCENT_CHECKS: dict[str, AccentCheck] = {
    "seseo": AccentCheck(
        SESEO_TEXT,
        seseo_ratio,
        lambda r: not math.isnan(r) and r >= SESEO_MIN_RATIO,
        "c/z said like s (c/z hiss ÷ s hiss)",
    ),
}

# Languages whose loanwords a multilingual voice might say the English way when they're
# short (katakana コーヒー): every voice says these, and speech-to-text must hear the
# language. Spanish-style English look-alikes are `short_clips.english_homographs`.
LOANWORD_CHECKS: dict[str, str] = {
    "ja": "コーヒー、テレビ、ホテル、レストラン。",
}


# -- costs ----------------------------------------------------------------------------------


@dataclass
class Costs:
    usage: list[dict[str, Any]] = field(default_factory=list)  # LLM calls
    tts: dict[str, int] = field(default_factory=dict)  # provider -> characters billed
    stt_seconds: float = 0.0

    STT_USD_PER_HOUR = 1.0  # Azure speech-to-text, standard (errs high)

    def add_tts(self, chars: dict[str, int]) -> None:
        for p, n in chars.items():
            self.tts[p] = self.tts.get(p, 0) + int(n)

    @property
    def usd(self) -> float:
        from .spend import entry_usd

        llm = sum(entry_usd({"kind": "llm", **u}) for u in self.usage)
        voices = sum(
            entry_usd({"kind": "tts", "provider": p, "characters": n}) for p, n in self.tts.items()
        )
        return round(llm + voices + self.stt_seconds / 3600 * self.STT_USD_PER_HOUR, 4)

    def to_dict(self) -> dict[str, Any]:
        return {"usage": self.usage, "tts": self.tts, "stt_seconds": self.stt_seconds}

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> Costs:
        d = d or {}
        return cls(list(d.get("usage", [])), dict(d.get("tts", {})), float(d.get("stt_seconds", 0)))


def wav_seconds(wav: bytes) -> float:
    try:
        with wave.open(io.BytesIO(wav), "rb") as w:
            return w.getnframes() / w.getframerate()
    except Exception:
        return 0.0


def to_mp3(wav: bytes) -> bytes:
    import subprocess

    from .tts import ffmpeg_exe

    out = subprocess.run(
        [ffmpeg_exe(), "-loglevel", "error", "-i", "-", "-c:a", "libmp3lame", "-b:a", "64k",
         "-f", "mp3", "-"],
        input=wav,
        capture_output=True,
        check=True,
    )  # fmt: skip
    return out.stdout


# -- 5. the test lesson ---------------------------------------------------------------------


@dataclass
class LessonOutcome:
    lesson_id: str = ""
    title: str = ""
    accepted: bool = False
    issues: list[str] = field(default_factory=list)  # generator + validate errors
    validate_errors: list[str] = field(default_factory=list)
    duration_s: float = 0.0
    voices: dict[str, str] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)  # name -> data, for storage
    usage: list[dict[str, Any]] = field(default_factory=list)
    tts: dict[str, int] = field(default_factory=dict)
    error: str = ""


def lesson_config(shared: dict[str, Any], code: str, work: Path) -> Any:
    """A throwaway course's Config: the deployment's voices and model, everything local
    (no storage, no feed), in `work`."""
    from .config import Config

    data = {k: v for k, v in shared.items() if k not in ("storage", "feed", "courses_dir")}
    data.update(
        lang=code,
        out_dir=str(work / "out"),
        specs_dir=str(work / "specs"),
        lessons_dir=str(work / "lessons"),
        cost_log=str(work / "cost.jsonl"),
    )
    data["state"] = {**shared.get("state", {}), "path": str(work / "state.db")}
    data["llm"] = {**shared.get("llm", {}), "cache_dir": str(work / "llm-cache")}
    return Config.model_validate(data)


def generate_test_lesson(cfg: Any, backend: Any) -> tuple[Any, Any, LessonOutcome]:
    """Plan the first lesson of a new learner and generate it (with the generator's own
    checks and review), then `validate` it. Returns (script or None, spec, outcome)."""
    from .generate import GenerationError, Generator
    from .planner import plan_next
    from .state import LearnerState
    from .validate import validate_script

    out = LessonOutcome()
    cfg.state.path.parent.mkdir(parents=True, exist_ok=True)
    state = LearnerState(cfg.state.path)
    spec = plan_next(state, cfg.state, lang=cfg.lang)
    out.lesson_id = spec.id
    generator = Generator(cfg.llm, backend)
    try:
        script, report = generator.generate(spec, use_cache=False)
    except GenerationError as e:
        out.usage = list(getattr(generator.backend, "usage", []))
        out.error = str(e)[:1000]
        return None, spec, out
    out.usage = list(report.usage)
    out.accepted = report.accepted
    out.issues = list(report.issues)
    out.title = script.title
    out.validate_errors = [str(i) for i in validate_script(script, spec) if i.severity == "error"]
    return script, spec, out


def render_test_lesson(script: Any, cfg: Any, out: LessonOutcome, work: Path) -> LessonOutcome:
    """Render it with the pack's voices (the deployment's pool), MP3 and PDF."""
    from .render import render_lesson

    result = render_lesson(script, cfg, anki=False, out_dir=work / "out")
    out.duration_s = round(result.timeline.duration_s, 1)
    meta = json.loads((result.lesson_dir / "meta.json").read_text(encoding="utf-8"))
    out.voices = meta.get("voices", {})
    out.tts = dict(result.tts_characters)
    for name in ("lesson.mp3", "lesson.pdf", "transcript.txt", "script.json", "meta.json",
                 "timeline.json"):  # fmt: skip
        path = result.lesson_dir / name
        if path.exists():
            out.files[name] = path.read_bytes()
    return out


def scratch_dir() -> Path:
    return Path(tempfile.mkdtemp(prefix="langgen-"))
