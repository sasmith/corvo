"""The spoken grammar note (`grammar_spoken`) in the lesson audio: its schema, where
`[lesson] grammar_audio` puts it, its checks, the generator's instructions, and the
setting's round trip through the settings page."""

import tomllib

import pytest

from corvo.config import Config, LessonConfig
from corvo.generate import (
    GRAMMAR_SPOKEN,
    LESSON_TOOL,
    Generator,
    lesson_tool_schema,
    review_system,
    spec_prompt,
    system_prompt,
)
from corvo.schema import LessonScript, LessonSpec, PlannedDrill, SpokenGrammar, SpokenPart
from corvo.sequence import NARRATOR, build_timeline
from corvo.validate import validate_script
from tests.conftest import ROOT

POSITIONS = ("before_drills", "after_dialog", "end", "off")


def _lesson(lang: str) -> LessonScript:
    path = ROOT / "fixtures" / "lessons" / f"{lang}-0001.json"
    return LessonScript.model_validate_json(path.read_text(encoding="utf-8"))


def _with_review(script: LessonScript) -> LessonScript:
    spoken = script.grammar_spoken
    assert spoken is not None
    review = [
        SpokenPart(
            say="Remember: to say what someone is, use the verb for to be, for who you are.",
            example="Don Luis es mecánico.",
            example_en="Don Luis is a mechanic.",
        )
    ]
    return script.model_copy(
        update={"grammar_spoken": spoken.model_copy(update={"review": review})}
    )


# -- schema ---------------------------------------------------------------------------


def test_the_spoken_note_is_optional_on_a_script_and_round_trips(script):
    assert script.grammar_spoken is not None and len(script.grammar_spoken.parts) == 3
    again = LessonScript.model_validate_json(script.model_dump_json())
    assert again.grammar_spoken == script.grammar_spoken
    # Older lessons have none, and dump without the key.
    old = script.model_copy(update={"grammar_spoken": None})
    assert "grammar_spoken" not in old.model_dump(mode="json")
    assert LessonScript.model_validate(old.model_dump(mode="json")).grammar_spoken is None
    # An example's English is left out of the dump when there's no example.
    bare = SpokenPart(say="Just this.")
    assert bare.model_dump(mode="json") == {"say": "Just this."}
    with pytest.raises(ValueError):
        SpokenGrammar(parts=[])


@pytest.mark.parametrize("lang", ["es", "zh", "ja"])
@pytest.mark.parametrize("planned", [False, True])
def test_the_generator_must_write_it(lang, planned):
    schema = lesson_tool_schema(lang, planned)
    assert "grammar_spoken" in schema["required"]
    assert schema["properties"]["grammar_spoken"]["$ref"] == "#/$defs/SpokenGrammar"
    part = schema["$defs"]["SpokenPart"]
    assert part["required"] == ["say"]
    assert set(part["properties"]) == {"say", "example", "example_en"}
    assert GRAMMAR_SPOKEN in system_prompt(lang, planned)
    assert "grammar_spoken" in review_system(lang, planned)


def test_chars_are_what_tts_synthesizes(script):
    spoken = _with_review(script).grammar_spoken
    chars = spoken.chars()
    parts = spoken.parts_in_order()
    assert chars["narration"] == sum(len(p.say) + len(p.example_en) for p in parts)
    assert chars["examples"] == sum(len(p.example) for p in parts)


# -- sequencing -----------------------------------------------------------------------


def _chapters(timeline):
    return [c.title for c in timeline.chapters]


@pytest.mark.parametrize("where", POSITIONS)
def test_the_grammar_section_goes_where_the_setting_says(script, where):
    t = build_timeline(script, LessonConfig(grammar_audio=where))
    titles = _chapters(t)
    if where == "off":
        assert "Grammar" not in titles
        assert not [s for s in t.segments if s.kind.startswith("grammar")]
        return
    assert titles.count("Grammar") == 1
    after = {
        "after_dialog": ("Listen", "Line by line"),
        "before_drills": ("Your turn", titles[titles.index("Your turn") + 2]),
        "end": ("Listen again", None),
    }[where]
    i = titles.index("Grammar")
    assert titles[i - 1] == after[0]
    if after[1] is not None:
        assert titles[i + 1] == after[1]
    else:
        assert i == len(titles) - 1
    if where == "before_drills":  # the first drill section, as without the note
        off = _chapters(build_timeline(script, LessonConfig(grammar_audio="off")))
        assert titles[i + 1] == off[off.index("Your turn") + 1]
    # Every grammar segment is in the Grammar chapter, and they run back to back.
    grammar = [s for s in t.segments if s.chapter == "Grammar"]
    assert grammar and all(s.kind in ("grammar", "grammar_example", "narration") for s in grammar)
    starts = [s.start_s for s in t.segments]
    assert starts == sorted(starts)


def test_off_and_a_lesson_without_one_are_the_old_timeline(script):
    old = script.model_copy(update={"grammar_spoken": None})
    for where in POSITIONS:
        assert build_timeline(old, LessonConfig(grammar_audio=where)) == build_timeline(
            old, LessonConfig(grammar_audio="off")
        )
    with_note_off = build_timeline(script, LessonConfig(grammar_audio="off"))
    assert with_note_off.segments == build_timeline(old, LessonConfig()).segments


def test_the_note_is_heard_narrator_then_example_then_english(script):
    t = build_timeline(_with_review(script), LessonConfig())
    seg = [s for s in t.segments if s.chapter == "Grammar"]
    assert seg[0].kind == "narration" and seg[0].text == "A word on the grammar."
    body = [(s.kind, s.voice, s.lang, s.text) for s in seg[1:]]
    spoken = script.grammar_spoken
    p0 = spoken.parts[0]
    assert body[:3] == [
        ("grammar", NARRATOR, "en", p0.say),
        ("grammar_example", body[1][1], "es", p0.example),
        ("grammar", NARRATOR, "en", p0.example_en),
    ]
    assert body[1][1] != NARRATOR
    # A short pause after an example, before its English.
    example = seg[2]
    assert example.kind == "grammar_example" and example.pause_after_s == 1.0
    # An example that is a dialog line is said by that line's speaker, in context.
    ponchada = next(s for s in seg if s.text == "Tiene una llanta ponchada.")
    line = next(d for d in script.dialog if d.text == ponchada.text)
    assert ponchada.voice == script.speaker(line.speaker).voice_role
    assert ponchada.context.previous  # the line before it in the dialog
    # Part of a line is said by its speaker too (without the line's context).
    cuando = next(s for s in seg if s.text == "¿Para cuándo la necesita?")
    luis = next(d for d in script.dialog if "cuándo" in d.text)
    assert cuando.voice == script.speaker(luis.speaker).voice_role
    assert not cuando.context.previous
    # The quick review comes last, introduced by the narrator.
    texts = [s.text for s in seg]
    q = texts.index("Quick review.")
    assert texts[q + 1].startswith("Remember") and texts[q + 2] == "Don Luis es mecánico."


def test_without_signposts_the_note_starts_straight_away(script):
    t = build_timeline(script, LessonConfig(signposts=False))
    seg = [s for s in t.segments if s.chapter == "Grammar"]
    assert seg[0].kind == "grammar" and seg[0].text == script.grammar_spoken.parts[0].say


def test_examples_alternate_the_dialog_voices(script):
    spoken = SpokenGrammar(
        parts=[
            SpokenPart(say="One.", example="Necesito un mapa.", example_en="I need a map."),
            SpokenPart(say="Two.", example="Necesito una llanta.", example_en="I need a tire."),
        ]
    )
    t = build_timeline(script.model_copy(update={"grammar_spoken": spoken}), LessonConfig())
    voices = [s.voice for s in t.segments if s.kind == "grammar_example"]
    assert len(voices) == 2 and voices[0] != voices[1] and NARRATOR not in voices


@pytest.mark.parametrize("lang", ["zh", "ja"])
def test_other_languages_voice_their_examples_natively(lang):
    s = _lesson(lang)
    t = build_timeline(s, LessonConfig())
    ex = [x for x in t.segments if x.kind == "grammar_example"]
    assert len(ex) == 3 and all(x.lang == lang and x.voice != NARRATOR for x in ex)
    assert all(x.lang == "en" for x in t.segments if x.kind == "grammar")


def test_feedback_positions_resolve_to_the_grammar_segment(script):
    from corvo.feedback import resolve_segment

    t = build_timeline(script, LessonConfig()).model_dump(mode="json")
    seg = next(s for s in t["segments"] if s["kind"] == "grammar_example")
    hit = resolve_segment(t, {"female_1": "polly:Mia"}, seg["start_s"] + 0.2)
    assert hit["chapter"] == "Grammar" and hit["kind"] == "grammar_example"
    assert hit["text"] == seg["text"]


# -- checks ---------------------------------------------------------------------------


def _codes(script, spec=None):
    return {i.code: i.severity for i in validate_script(script, spec)}


def _spoken(script, *parts, review=()):
    return script.model_copy(
        update={"grammar_spoken": SpokenGrammar(parts=list(parts), review=list(review))}
    )


def test_the_fixture_note_passes(script):
    codes = _codes(script)
    assert not {c for c in codes if c.startswith("spoken_note")}
    for lang in ("zh", "ja"):
        assert not {c for c in _codes(_lesson(lang)) if c.startswith("spoken_note")}


@pytest.mark.parametrize(
    "say",
    [
        "Use necesitar (to need) plus a verb.",
        "Say it with el/la.",
        "Need + infinitive.",
        "Many verbs, e.g. this one.",
    ],
)
def test_what_only_works_on_paper_is_an_error(script, say):
    s = _spoken(script, SpokenPart(say=say, example="Necesito ir.", example_en="I need to go."))
    assert _codes(s)["spoken_note_written"] == "error"


def test_an_example_needs_its_english(script):
    s = _spoken(script, SpokenPart(say="Like this.", example="Necesito ir."))
    assert _codes(s)["spoken_note_example"] == "error"
    s = _spoken(script, SpokenPart(say="Like this.", example_en="I need to go."))
    assert _codes(s)["spoken_note_example"] == "error"


def test_length_warns_outside_30_to_60_s_and_fails_far_over(script):
    short = _spoken(script, SpokenPart(say="Need plus a verb."))
    assert _codes(short)["spoken_note_length"] == "warning"
    sentence = "This is a short sentence about the pattern of today's lesson. "
    long = _spoken(script, *[SpokenPart(say=sentence * 3) for _ in range(8)])
    assert _codes(long)["spoken_note_long"] == "error"


def test_target_language_in_the_narrators_text_is_an_error():
    zh = _lesson("zh")
    part = SpokenPart(
        say="Use 还是 between them.", example="大杯还是小杯？", example_en="Large or small?"
    )
    bad = zh.model_copy(update={"grammar_spoken": SpokenGrammar(parts=[part])})
    assert _codes(bad)["non_english_text"] == "error"


def test_a_missing_quick_review_warns_when_points_are_recycled(script):
    spec = LessonSpec(id="es-0009", topic="bike shop", review_points=["ser_identity"])
    assert _codes(script, spec).get("spoken_note_no_review") == "warning"
    assert "spoken_note_no_review" not in _codes(_with_review(script), spec)


# -- the generator ----------------------------------------------------------------------


def test_the_request_names_the_points_for_the_quick_review():
    spec = LessonSpec(
        id="es-0027",
        topic="bike shop",
        grammar_points=["necesitar_inf"],
        grammar_descriptions={"necesitar_inf": "necesitar + infinitive"},
        drill_plan=[PlannedDrill(type="substitution", point="necesitar_inf")],
        review_points=["days_dates", "gender_articles"],
        review_groups=1,
    )
    prompt = spec_prompt(spec)
    assert "grammar_spoken.review: a quick review" in prompt
    assert prompt.index("days_dates") < prompt.rindex("gender_articles")
    plain = spec.model_copy(update={"review_points": [], "review_groups": 0})
    assert "grammar_spoken.review" not in spec_prompt(plain)


def test_a_lesson_without_the_spoken_note_is_sent_back(script, tmp_path):
    from corvo.config import LLMConfig
    from corvo.llm import APIBackend
    from tests.test_generate import FakeClient, lesson_data, make_spec

    missing = lesson_data(script)
    missing.pop("grammar_spoken")
    client = FakeClient([missing, lesson_data(script)], [[]])
    gen = Generator(LLMConfig(cache_dir=tmp_path), backend=APIBackend(client))
    out, report = gen.generate(make_spec())
    assert report.accepted and report.attempts == 2 and out.grammar_spoken is not None
    calls = [c for c in client.messages.calls if c["tools"][0]["name"] == LESSON_TOOL]
    assert "grammar_spoken" in calls[1]["messages"][-1]["content"][0]["content"]


# -- the setting --------------------------------------------------------------------------


def test_the_default_is_before_the_drills():
    assert LessonConfig().grammar_audio == "before_drills"
    with pytest.raises(ValueError):
        LessonConfig(grammar_audio="middle")


def test_the_setting_round_trips_through_the_settings_page():
    from corvo import course_settings as cs

    text = 'lang = "es"\n\n[lesson]\npause_multiplier = 1.3   # for running\n'
    cfg = Config.model_validate(tomllib.loads(text))
    lesson = {
        "line_translations": False,
        "introduce_new_words": False,
        "guideposts": False,
        "pause_multiplier": 1.3,
    }
    body = {
        "lesson": {**lesson, "grammar_audio": "end"},
        "schedule": {"pacing": "heard", "buffer": 2},
        "review": {"new_per_day": 30, "new_cards_from": "published"},
    }
    values = cs.toml_values(cs.parse(body, "es"))
    assert values["lesson"]["grammar_audio"] == "end"
    out = cs.with_values(text, values)
    assert "# for running" in out  # comments kept
    assert Config.model_validate(tomllib.loads(out)).lesson.grammar_audio == "end"
    # An older page that doesn't send it leaves the course as it is.
    older = cs.toml_values(cs.parse({**body, "lesson": lesson}, "es"))
    assert "grammar_audio" not in older["lesson"]
    with pytest.raises(ValueError, match="grammar_audio"):
        cs.parse({**body, "lesson": {**lesson, "grammar_audio": "loud"}}, "es")
    # The page shows the course's value.
    view = cs.view(cfg, state_store=None, shared=None, editable=True)
    assert view["settings"]["lesson"]["grammar_audio"] == "before_drills"


def test_feedback_may_move_or_turn_it_off():
    from corvo.feedback import WHITELIST, check_change

    cfg = Config.model_validate({"lang": "es"})
    assert WHITELIST["lesson.grammar_audio"].type == "choice"
    assert check_change("lesson.grammar_audio", "off", cfg, set()) == ("off", None)
    value, why = check_change("lesson.grammar_audio", "loud", cfg, set())
    assert value is None and "before_drills" in why
