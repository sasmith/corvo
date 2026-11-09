"""Language packs (docs/FEEDBACK-AND-LANGUAGES.md, L1): what each language gives the
rest of Corvo is pinned here, so moving es and zh from code into data packs changes
nothing. Each snapshot covers the language object (word lists, prompt snippets,
defaults), its behavior on every string of the fixture lesson, the generator's
prompts and tool schema, a planned spec, the timeline built with a fake TTS that
records every clip request (text, voice, rate, context), the build-up fragments, the
PDF's data and the voice settings.

Regenerate with UPDATE_GOLDEN=1 only for an intended change.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from pathlib import Path

import pytest

GOLDEN = Path(__file__).parent / "golden" / "langs"
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "lessons"

PROVIDERS = ["espeak", "azure", "openai", "kokoro", "polly", "elevenlabs"]
BANDS = ["", "A1", "HSK1", "HSK2", "HSK3", "HSK4", "HSK6"]
SKIP_KEYS = {
    "id", "lang", "dialect", "speaker", "voice_role", "pos", "grammar_tags", "mode",
    "scene_plan",  # hidden notes for the reviewer, never spoken or shown
}  # fmt: skip
EXTRA = {
    "es": [
        "Son treinta y dos pesos.",
        "Ciento veinte, por favor.",
        "Y puedes hablarme de tú.",
        "doctor",
        "el hotel",
        "«Hola», dijo. ¿Qué tal?",
        "el mapa",
        "Me llamo Laura y no tengo hermanos.",
    ],
    "zh": [
        "我有一部 iPhone 手机。",
        "“你好，”他说。",
        "三十二块。",
        "我不喜欢喝咖啡，还是喝茶吧。",
        "一杯咖啡",
        "Wang Li",
    ],
    "ja": [
        "鉛筆を一本ください。",
        "猫が三匹います。",
        "「こんにちは」と言いました。",
        "はい、そうです。",
        "コーヒー",
        "Tanaka",
    ],
}


def _sorted(v):
    if isinstance(v, (set, frozenset)):
        return sorted(v)
    if isinstance(v, tuple):
        return list(v)
    return v


def _strings(node, out: list[str]) -> list[str]:
    if isinstance(node, dict):
        for k, v in node.items():
            if k not in SKIP_KEYS:
                _strings(v, out)
    elif isinstance(node, list):
        for v in node:
            _strings(v, out)
    elif isinstance(node, str) and node.strip() and node not in out:
        out.append(node)
    return out


def _language(lang: str) -> dict:
    from corvo.langs import get_language

    lng = get_language(lang)
    attrs = [
        "code", "name", "default_dialect", "native_syllables_per_s",
        "final_listen_syllables_per_s", "has_pinyin", "bound_words", "no_start_words",
        "fixed_starts", "step_lead_words", "number_words", "tens_words", "number_joiner",
        "function_words", "gender_cue_pool", "english_homographs", "short_clip_context",
        "short_clip_words", "short_homograph_voice", "non_english_marks", "default_voices",
        "spec_defaults", "prompt_new_words", "prompt_text_extra", "prompt_drills",
        "prompt_english_only", "prompt_names", "review_checks",
    ]  # fmt: skip
    out = {a: _sorted(getattr(lng, a)) for a in attrs}
    out["noun_drill"] = dataclasses.asdict(lng.noun_drill)
    out["course_toml_lesson"] = lng.course_toml_lesson()
    out["vocabulary_note"] = {b: lng.vocabulary_note(b) for b in BANDS}
    return out


def _probe(lang: str, texts: list[str]) -> list[dict]:
    from corvo.langs import get_language

    lng = get_language(lang)
    known = set(lng.function_words)
    rows = []
    for text in texts:
        words = lng.words(text)
        rows.append(
            {
                "text": text,
                "words": words,
                "join": lng.join(words),
                "offsets": lng.word_offsets(text),
                "tokens": lng.tokens(text),
                "strip": lng.strip_punct(text),
                "sentences": lng.split_sentences(text),
                "syllables": lng.syllables(text),
                "short": lng.is_short_clip(text),
                "homograph": lng.is_short_homograph(text),
                "folded": sorted(lng.folded_tokens(text)),
                "non_english": lng.non_english(text),
                "native_term": lng.native_term(text),
                "noun_cue_error": lng.noun_cue_error(text),
                "can_start": [lng.can_start(words, i) for i in range(len(words))],
                "inside_number": [lng.inside_number(words, i) for i in range(len(words))],
                "ends": [
                    [lng.ends_sentence(w), lng.ends_phrase(w), lng.opens_sentence(w)] for w in words
                ],  # fmt: skip
                "contains": [lng.contains(text, w) for w in words[:3]] + [lng.contains(text, "x")],
                "has_word": lng.has_word(words[:1] + [None], text),
                "mentions": lng.mentions(words[-1:], text),
                "unknown": lng.unknown_words(set(lng.tokens(text)), known),
            }
        )
        if lng.has_pinyin and lang == "zh":
            from corvo.langs.zh import pinyin_of, ruby

            rows[-1]["ruby"] = ruby(text)
            rows[-1]["pinyin_of"] = pinyin_of(text)
    return rows


class _FakeTTS:
    """Deterministic durations from everything a clip request carries, recorded."""

    def __init__(self) -> None:
        self.calls: list[list] = []

    def __call__(self, voice, lang, text, rate, terms=(), term_lang="", tempo=1.0, context=None):
        ctx = context.model_dump() if context is not None else None
        call = [voice, lang, text, rate, list(terms), term_lang, tempo, ctx]
        self.calls.append(call)
        h = int(hashlib.sha256(json.dumps(call, ensure_ascii=False).encode()).hexdigest()[:4], 16)
        return round(max(0.4, len(text) / 13.0) / max(rate, 0.1) / tempo + h / 65536, 3)


def snapshot(lang: str, tmp_path: Path) -> dict:
    from corvo import generate, pdf
    from corvo.config import Config, LessonConfig, StateConfig
    from corvo.intake import web
    from corvo.langs import get_language
    from corvo.planner import pick_gender_cues, plan_next
    from corvo.schema import LessonScript, LessonSpec
    from corvo.sequence import build_timeline, buildup_fragments
    from corvo.state import LearnerState
    from corvo.syllabus import load_syllabus
    from corvo.validate import validate_script

    script = LessonScript.model_validate_json((FIXTURES / f"{lang}-0001.json").read_text("utf-8"))
    texts = _strings(script.model_dump(mode="json"), []) + EXTRA[lang]
    out: dict = {"language": _language(lang), "probe": _probe(lang, texts)}

    out["prompts"] = {
        "system": generate.system_prompt(lang),
        "review": generate.review_system(lang),
        "tool_schema": generate.lesson_tool_schema(lang),
    }
    syllabus = load_syllabus(lang)
    out["syllabus"] = syllabus.model_dump(mode="json")
    spec = LessonSpec(
        id=f"{lang}-0001", lang=lang, topic="At a café",
        grammar_points=[p.id for p in syllabus.points[:3]],
    )  # fmt: skip
    out["spec"] = spec.model_dump(mode="json")
    out["spec_prompt"] = generate.spec_prompt(spec)
    state = LearnerState(tmp_path / f"{lang}.db")
    planned = plan_next(state, StateConfig(), lang=lang, topic="At a café")
    out["planned_spec"] = planned.model_dump(mode="json")
    out["planned_prompt"] = generate.spec_prompt(planned)
    out["gender_cues"] = pick_gender_cues(state, StateConfig(), lang)
    # Later in a course: lessons recorded (the fixture's drills, renumbered), so noun
    # review items come due and review groups on earlier points start (FSI plan).
    later = LearnerState(tmp_path / f"{lang}-later.db")
    for n in range(1, 7):
        later.record_lesson(script.model_copy(update={"id": f"{lang}-{n:04d}"}))
    planned_later = plan_next(later, StateConfig(), lang=lang, topic="At a café")
    out["planned_later_spec"] = planned_later.model_dump(mode="json")
    out["planned_later_prompt"] = generate.spec_prompt(planned_later)
    out["planned_system"] = generate.system_prompt(lang, planned=True)
    out["planned_review"] = generate.review_system(lang, planned=True)
    out["planned_tool_schema"] = generate.lesson_tool_schema(lang, planned=True)

    timelines = {}
    for name, cfg in {
        "default": LessonConfig(),
        "carrier": LessonConfig(short_clip_carrier=True),
        "all_english": LessonConfig(
            line_translations=True, introduce_new_words=True, guideposts=True,
            in_lesson_recall=True,
        ),
    }.items():  # fmt: skip
        fake = _FakeTTS()
        t = build_timeline(script, cfg, fake)
        timelines[name] = {"timeline": t.model_dump(mode="json"), "clips": fake.calls}
    out["timelines"] = timelines
    out["buildup"] = [buildup_fragments(line.text, lang=lang) for line in script.dialog]
    out["validation"] = [str(i) for i in validate_script(script, spec)]
    out["pdf"] = json.loads(pdf._data(script))

    cfg = Config()
    out["voices"] = {p: cfg.tts.voice_map(p, lang) for p in PROVIDERS}
    out["homograph_voices"] = cfg.tts.homograph_voices(lang)
    out["accent_tags"] = cfg.tts.elevenlabs_accent_tags
    # The pool of every pack's voices; packs added since (ja) are left out, so this pins
    # es's and zh's own.
    out["pool"] = [v.model_dump(mode="json") for v in cfg.tts.pool if v.lang in ("es", "zh")]
    out["intake_languages"] = web.languages()
    out["deck"] = get_language(lang).name
    return out


def _fallback() -> dict:
    """A code with no pack: the space-separated default with the Spanish-style prompts."""
    from corvo import generate

    return {
        "language": _language("fr"),
        "probe": _probe("fr", EXTRA["es"]),
        "system": generate.system_prompt("fr"),
        "review": generate.review_system("fr"),
    }


def _check(name: str, data: dict) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    path = GOLDEN / f"{name}.json"
    if os.environ.get("UPDATE_GOLDEN") or not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    assert text == path.read_text(encoding="utf-8")


@pytest.mark.parametrize("lang", ["es", "zh", "ja"])
def test_language_is_unchanged(lang, tmp_path):
    _check(lang, snapshot(lang, tmp_path))


def test_language_without_a_pack_is_unchanged():
    _check("fallback", _fallback())
