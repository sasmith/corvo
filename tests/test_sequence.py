import os
from pathlib import Path

from corvo.config import LessonConfig
from corvo.sequence import (
    build_timeline,
    buildup_fragments,
    estimate_duration,
    split_sentences,
    strip_punct,
)
from corvo.tts import language_runs

GOLDEN = Path(__file__).parent / "golden" / "es-0001.timeline.txt"


def test_buildup_grows_from_the_end():
    frags = buildup_fragments("Perdón, ¿dónde está la estación?", 3)
    assert frags == [
        "la estación",
        # "está la estación" would add one word, then one more for the question
        "¿dónde está la estación?",  # the question on its own, as a sentence
        "Perdón, ¿dónde está la estación?",
    ]
    # Every fragment is a suffix of the line
    for f in frags[:-1]:
        assert "Perdón dónde está la estación".endswith(strip_punct(f))


def test_short_sentences_are_not_split():
    assert buildup_fragments("¿Qué le pasa?") == ["¿Qué le pasa?"]


def test_fragments_inside_the_last_sentence_have_no_punctuation():
    frags = buildup_fragments("Muy bien, ¿para cuándo la necesita usted?", 4)
    # "¿para cuándo...?" opens a question: a sentence of its own, kept whole.
    assert frags == [
        "la necesita usted",
        "¿para cuándo la necesita usted?",
        "Muy bien, ¿para cuándo la necesita usted?",
    ]
    assert not set(frags[0]) & set("¿?¡!.,")


def test_buildup_spans_the_whole_line():
    frags = buildup_fragments("Buenas tardes. ¿En qué le puedo ayudar?")
    # never "puedo ayudar" ("le" stays on its verb) or "qué..." (cut from its "en")
    assert frags[0] == "le puedo ayudar"
    assert "¿En qué le puedo ayudar?" in frags
    assert frags[-1] == "Buenas tardes. ¿En qué le puedo ayudar?"


def test_buildup_never_cuts_a_word_from_the_word_it_leans_on():
    # A pronoun, article, possessive, or "no" stays with what follows it.
    # "llamo Laura" would cut off "me"; "me llamo Laura" leaves only "Hola," to add, so
    # this four-word line isn't split at all. Same for "una llanta ponchada".
    assert buildup_fragments("Hola, me llamo Laura.") == ["Hola, me llamo Laura."]
    assert buildup_fragments("Tiene una llanta ponchada.") == ["Tiene una llanta ponchada."]
    assert "me llamo Laura Gómez" in buildup_fragments("Bueno, hola, me llamo Laura Gómez.")
    for line in ["No sé dónde está mi casa nueva.", "Perdón, ¿dónde está la estación?"]:
        for frag in buildup_fragments(line)[:-1]:
            words = line.replace(",", "").replace("¿", "").replace("?", "").rstrip(".").split()
            before = words[len(words) - len(frag.split()) - 1]
            assert before.lower() not in {"no", "mi", "la"}, (line, frag)


def _step_sizes(frags: list[str]) -> list[int]:
    sizes = [len(f.split()) for f in frags]
    return [b - a for a, b in zip([0, *sizes[:-1]], sizes, strict=True)]


def test_every_buildup_step_adds_at_least_two_words():
    lines = [
        "Tu café es muy bueno.",
        "Buenas tardes. ¿En qué le puedo ayudar?",
        "Muy bien, ¿para cuándo la necesita usted?",
        "Necesito arreglar la llanta de mi bicicleta mañana por la tarde.",
        "Sí, hace treinta y dos grados.",
        "Mañana llueve y hace veinte grados.",
        "El autobús cuarenta y cinco llega en diez minutos.",
        "No sé dónde está mi casa nueva.",
    ]
    for line in lines:
        assert all(s >= 2 for s in _step_sizes(buildup_fragments(line))), line
    assert buildup_fragments("Tu café es muy bueno.") == ["muy bueno", "Tu café es muy bueno."]
    # Long lines keep their intermediate steps. (#31 gave this line four fragments; with
    # the later start rules no fragment starts at "por" or "la tarde" (after a
    # preposition) and "arreglar" is one word from the line's start, so three remain.)
    long = buildup_fragments("Necesito arreglar la llanta de mi bicicleta mañana por la tarde.")
    assert long == [
        "mañana por la tarde",
        "la llanta de mi bicicleta mañana por la tarde",
        "Necesito arreglar la llanta de mi bicicleta mañana por la tarde.",
    ]
    # The one exception: the final sentence is still taught on its own, even when the
    # sentence before it is one word.
    assert _step_sizes(buildup_fragments("Perdón, ¿dónde está la estación?")) == [2, 2, 1]
    assert _step_sizes(buildup_fragments("Gracias. ¿Me trae la cuenta, por favor?")) == [
        2,
        2,
        2,
        1,
    ]


def test_buildup_step_size_is_per_language():
    from corvo.langs import get_language

    assert get_language("es").buildup_min_step == 2
    assert get_language("zh").buildup_min_step == 2
    # Japanese words are bunsetsu (a word is a phrase), so a step may add one.
    assert get_language("ja").buildup_min_step == 1


def test_buildup_crosses_sentences_only_at_sentence_starts():
    frags = buildup_fragments("Para mañana, por favor. ¿Cuánto cuesta?")
    assert frags == ["¿Cuánto cuesta?", frags[-1]]  # never "por favor. ¿Cuánto cuesta?"


# Real lines (es-0010, es-0012, es-0013, es-0015) whose old fragments split a number,
# started on a conjunction or bare preposition, or ran across a sentence end.
REGRESSIONS = {
    "Sí, hace treinta y dos grados.": ["y dos grados", "dos grados"],
    "Mañana llueve y hace veinte grados.": ["y hace veinte grados"],
    "El autobús cuarenta y cinco llega en diez minutos.": ["y cinco llega en diez minutos"],
    "Buenos días, señor Ramírez. Pase, por favor. Bienvenido a mi casa.": [
        "por favor. Bienvenido a mi casa.",
        "a mi casa",
    ],
    "Un café, por favor. Y puedes hablarme de tú.": [
        "por favor. Y puedes hablarme de tú.",
        "de tú",
        "tú",
    ],
    "Sí, siempre. ¿Quiere un café o un té?": ["o un té"],
    "Perfecto. Quiero pollo, sopa y agua, por favor.": ["y agua por favor", "y agua, por favor."],
    "Son cien pesos. Recibo efectivo o tarjeta.": ["o tarjeta"],
    "Aquí tiene, en efectivo. Muchas gracias.": ["en efectivo. Muchas gracias."],
    "Buenos días, Martín. Hace mucho calor hoy, ¿no?": [
        "hoy no",
        "Martín. Hace mucho calor hoy, ¿no?",
    ],
}


def test_buildup_regressions_from_real_lessons():
    for line, bad in REGRESSIONS.items():
        frags = buildup_fragments(line)
        assert frags[-1] == line
        for b in bad:
            assert b not in frags, (line, b, frags)


def test_buildup_keeps_numbers_whole_and_skips_conjunctions():
    # ("hace treinta y dos grados" and "llueve y hace veinte grados" would leave one word
    # to add, and "hace veinte grados" only one more than "veinte grados".)
    assert buildup_fragments("Sí, hace treinta y dos grados.")[:-1] == ["treinta y dos grados"]
    assert buildup_fragments("Mañana llueve y hace veinte grados.")[:-1] == ["veinte grados"]
    assert buildup_fragments("El autobús cuarenta y cinco llega en diez minutos.")[:-1] == [
        "llega en diez minutos",
        "cuarenta y cinco llega en diez minutos",
    ]
    # A tag question keeps its punctuation instead of turning into "hoy no".
    assert "hoy, ¿no?" in buildup_fragments("Buenos días, Martín. Hace mucho calor hoy, ¿no?")
    # A set phrase may start a fragment although it opens with a preposition.
    assert buildup_fragments("Perfecto. Quiero pollo, sopa y agua, por favor.")[0] == "por favor"
    # An opening ¿ cut off takes its closing ? with it.
    assert "la cuenta, por favor" in buildup_fragments("Gracias. ¿Me trae la cuenta, por favor?")


def test_buildup_skips_a_step_that_only_lacks_a_leading_function_word():
    # Alex: "hablarme de tú · puedes hablarme de tú · Y puedes hablarme de tú." drops
    # the middle step.
    line = "Un café, por favor. Y puedes hablarme de tú."
    frags = buildup_fragments(line)
    assert "puedes hablarme de tú" not in frags
    assert frags[:2] == ["hablarme de tú", "Y puedes hablarme de tú."]
    assert buildup_fragments("Y puedes hablarme de tú.") == [
        "hablarme de tú",
        "Y puedes hablarme de tú.",
    ]
    # General rule: no step N+1 is just one function word + step N.
    from corvo.langs import get_language

    lead = get_language("es").step_lead_words
    for text in [*REGRESSIONS, "Mañana llueve y hace veinte grados.", "La casa es grande."]:
        frags = buildup_fragments(text)
        for short, longer in zip(frags, frags[1:], strict=False):
            head, _, rest = longer.partition(" ")
            assert not (head.lower() in lead and rest.rstrip(".?!") == short), (short, longer)


def test_buildup_uses_generator_chunks():
    line = "El autobús cuarenta y cinco llega en diez minutos."
    chunks = ["El autobús cuarenta y cinco", "llega en diez minutos."]
    assert buildup_fragments(line, chunks=chunks) == ["llega en diez minutos", line]
    # A chunk opening with a conjunction starts after it.
    line = "Mañana llueve y hace veinte grados."
    assert buildup_fragments(line, chunks=["Mañana llueve", "y hace veinte grados."]) == [
        "hace veinte grados",
        line,
    ]
    # Chunks that don't rejoin to the line are ignored (the rules decide).
    bad = ["Mañana llueve", "y hace 20 grados."]
    assert buildup_fragments(line, chunks=bad) == buildup_fragments(line)


def test_chunks_must_rejoin_to_the_line():
    from corvo.langs import get_language

    es = get_language("es")
    assert es.chunk_starts(
        "Sí, hace treinta y dos grados.", ["Sí,", "hace treinta y dos grados."]
    ) == [0, 1]
    assert es.chunk_starts("Sí, hace calor.", ["Sí", "hace calor."]) is None  # comma lost
    assert es.chunk_starts("Sí, hace calor.", ["Sí, ha", "ce calor."]) is None  # mid-word
    zh = get_language("zh")
    assert zh.chunk_starts("我要一杯咖啡，不要糖。", ["我要一杯咖啡，", "不要糖。"]) == [
        0,
        zh.words("我要一杯咖啡，不要糖。").index("不要"),
    ]


def test_sections_are_signposted(script):
    narr = [s.text for s in build_timeline(script).segments if s.voice == "narrator"]
    for start in (
        "Now let's build it up",
        "Now the whole conversation again",
        "Now swap in a new noun",
        "Now swap in a new word",
        "Now say these in Spanish",
    ):
        assert any(t.startswith(start) for t in narr), start
    # The first dialog follows the English intro directly, with no signpost
    segs = build_timeline(script).segments
    first_dialog = next(i for i, s in enumerate(segs) if s.kind == "dialog")
    assert segs[first_dialog - 1].text == script.setting
    quiet = LessonConfig(signposts=False)
    assert not any(s.text.startswith("Now swap") for s in build_timeline(script, quiet).segments)


def test_both_repetitions_get_the_same_pause(script):
    segs = [s for s in build_timeline(script).segments if s.kind == "buildup"]
    for first, second in zip(segs[::2], segs[1::2], strict=True):
        assert first.text == second.text
        assert first.pause_after_s == second.pause_after_s >= 1.0


def test_full_line_said_once_before_buildup(script):
    segs = build_timeline(script).segments
    for i, s in enumerate(segs):
        if s.kind == "preview":
            nxt = segs[i + 1]
            assert nxt.kind == "buildup" and nxt.text != s.text
            assert s.pause_after_s >= 1.0
    previews = [s.text for s in segs if s.kind == "preview"]
    assert previews[0] == script.dialog[0].text
    # Lines too short to build up are not previewed (they'd just be said three times)
    assert "¿Qué le pasa?" not in previews


def test_split_sentences():
    assert split_sentences("Buenas tardes. ¿En qué le puedo ayudar?") == [
        "Buenas tardes.",
        "¿En qué le puedo ayudar?",
    ]


def test_timeline_structure(script):
    t = build_timeline(script)
    titles = [c.title for c in t.chapters]
    assert titles == [
        "Introduction",
        "Listen",
        "Line by line",
        "Your turn",
        "Grammar",  # the spoken grammar note, before the drills (grammar_audio's default)
        "Noun genders",
        "Swap a word",
        "Say it in Spanish",
        "Review",
        "Listen again",
    ]
    # Segments are in time order and don't overlap
    for a, b in zip(t.segments, t.segments[1:], strict=False):
        assert b.start_s >= a.start_s + a.duration_s + a.pause_after_s - 1e-6
    # Narrator speaks English only
    assert all(s.lang == "en" for s in t.segments if s.voice == "narrator")


def test_no_in_lesson_recall_by_default(script):
    assert not [s for s in build_timeline(script).segments if s.kind == "recall"]


def test_every_line_is_recalled_and_never_twice_in_a_row(script):
    t = build_timeline(script, LessonConfig(in_lesson_recall=True))
    recalls = [s for s in t.segments if s.kind == "recall"]
    recalled_answers = []
    for i, s in enumerate(t.segments):
        if s.kind == "recall":
            recalled_answers.append(t.segments[i + 1].text)
    for line in script.dialog:
        assert line.text in recalled_answers
    assert len(recalls) >= len(script.dialog)
    assert all(a != b for a, b in zip(recalled_answers, recalled_answers[1:], strict=False))


def test_pause_multiplier_scales_learner_pauses(script):
    base = build_timeline(script, LessonConfig())
    slow = build_timeline(script, LessonConfig(pause_multiplier=1.5))
    assert slow.learner_pause_s() > 1.4 * base.learner_pause_s()


def test_pause_fits_answer_duration():
    cfg = LessonConfig()
    assert cfg.learner_pause(2.0) == 4.0  # 1.5 * 2 + 1


def _golden_text(script) -> str:
    t = build_timeline(script, LessonConfig(), estimate_duration)
    rows = [
        (s.start_s, f"{s.start_s:8.2f} {s.kind:<12} {s.voice:<9} {s.pause_after_s:5.2f} {s.text}")
        for s in t.segments
    ]
    rows += [
        (s.start_s, f"{s.start_s:8.2f} {'sting':<12} {'':<9} {0:5.2f} {s.name}") for s in t.stings
    ]
    return "\n".join(r for _, r in sorted(rows, key=lambda r: r[0])) + "\n"


def test_golden_timeline(script):
    """Sequencer changes show up as a diff. Regenerate with UPDATE_GOLDEN=1."""
    text = _golden_text(script)
    if os.environ.get("UPDATE_GOLDEN") or not GOLDEN.exists():
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(text, encoding="utf-8")
    assert text == GOLDEN.read_text(encoding="utf-8")


def test_default_narration_is_minimal(script):
    cfg = LessonConfig(signposts=False)
    narr = [s.text for s in build_timeline(script, cfg).segments if s.voice == "narrator"]
    # Only the intro and English recall/translation cues remain
    assert not any(t.startswith(("Now", "Listen", "The word for", "Here's")) for t in narr)
    assert not any(" says: " in t for t in narr)
    assert narr[:2] == [f"{script.title}.", script.setting]


def test_narration_flags_restore_english(script):
    cfg = LessonConfig(
        line_translations=True, introduce_new_words=True, guideposts=True, in_lesson_recall=True
    )
    narr = [s.text for s in build_timeline(script, cfg).segments if s.voice == "narrator"]
    assert any(" says: " in t for t in narr)
    assert any(t.startswith("The word for") for t in narr)
    assert "Practice this sentence." in narr
    assert any(t.startswith("How do you say") for t in narr)


def test_progressive_drill_cues_chain_from_previous_answer(script):
    t = build_timeline(script)
    segs = t.segments
    cues = [(s.text, segs[i + 1].text) for i, s in enumerate(segs) if s.kind == "drill_cue"]
    assert ("querer", "Quiero una bicicleta.") in cues
    i = cues.index(("querer", "Quiero una bicicleta."))
    assert cues[i + 1] == ("gato", "Quiero un gato.")
    assert cues[i + 2] == ("algunos", "Quiero algunos gatos.")


def test_names_in_english_narration_are_marked_for_native_pronunciation(script):
    intro = next(s for s in build_timeline(script).segments if s.text == script.setting)
    assert {"Ana", "Don Luis"} <= set(intro.terms) and intro.term_lang == "es-MX"
    runs = language_runs(script.setting, "en", intro.terms, intro.term_lang)
    assert ("Don Luis", "es-MX") in runs and ("Ana", "es-MX") in runs
    assert language_runs("Banana bread.", "en", ["Ana"], "es-MX") == [("Banana bread.", "en")]


def test_gender_cues_are_shuffled_but_progressive_cues_keep_order(script):
    # The fixture's gender cues alternate feminine/masculine as written.
    gender = next(d for d in script.drills if getattr(d, "mode", "") == "gender")
    progressive = [d for d in script.drills if getattr(d, "mode", "") == "progressive"]
    t = build_timeline(script)
    cues = [s.text for s in t.segments if s.kind == "drill_cue" and s.chapter == "Noun genders"]
    written = [it.cue for it in gender.items]
    assert sorted(cues) == sorted(written) and cues != written
    again = [s.text for s in build_timeline(script).segments if s.kind == "drill_cue"]
    assert again[: len(cues)] == cues  # seeded: the same lesson always gets the same order
    swap = [s.text for s in t.segments if s.kind == "drill_cue" and s.chapter == "Swap a word"]
    assert swap == [it.cue for d in progressive for it in d.items]


def test_pdf_lists_gender_cues_in_the_audio_order(script):
    import json as _json

    from corvo.pdf import _data

    gender = next(d for d in script.drills if getattr(d, "mode", "") == "gender")
    pdf_cues = [it["cue"] for it in _json.loads(_data(script))["substitution"][0]["items"]]
    t = build_timeline(script)
    audio = [s.text for s in t.segments if s.kind == "drill_cue" and s.chapter == "Noun genders"]
    assert pdf_cues == audio and sorted(pdf_cues) == sorted(it.cue for it in gender.items)


def test_review_skips_items_the_lesson_already_practices(script):
    # The sample lesson's review list includes "Muchas gracias.", and its dialog already
    # ends "Perfecto. Muchas gracias."
    import json as _json

    from corvo.pdf import _data

    assert [r.answer for r in script.review][-1] == "Muchas gracias."
    t = build_timeline(script)
    review = [s.text for s in t.segments if s.chapter == "Review" and s.kind == "drill_answer"]
    assert review == ["Buenos días.", "¿Dónde está la estación?"]
    assert [r["answer"] for r in _json.loads(_data(script))["review"]] == review


def test_review_skip_matches_whole_words_in_order(script):
    from corvo.schema import ReviewItem

    def kept(*answers: str) -> list[str]:
        items = [ReviewItem(prompt_en="x", answer=a) for a in answers]
        return [r.answer for r in script.model_copy(update={"review": items}).review_to_prompt()]

    # "gracias" alone is in "Muchas gracias."; "tardes buenas" is out of order; "pesos"
    # is a whole word of "Son cien pesos." but "peso" isn't.
    assert kept("Gracias.", "Tardes buenas.", "peso", "pesos") == ["Tardes buenas.", "peso"]


def test_review_skip_in_chinese_and_japanese_matches_whole_clauses():
    # No spaces: an item is practiced only when it's a whole clause of a line (between
    # punctuation), never a piece of one.
    import json as _json

    from corvo.schema import LessonScript, ReviewItem

    root = Path(__file__).resolve().parent.parent / "fixtures" / "lessons"
    zh = LessonScript.model_validate(_json.loads((root / "zh-0001.json").read_text()))
    ja = LessonScript.model_validate(_json.loads((root / "ja-0001.json").read_text()))
    assert [r.answer for r in zh.review] == ["你好。", "谢谢。"]  # "你好！请问…", "好，谢谢！"
    assert zh.review_to_prompt() == []
    # ありがとうございます。 closes the last dialog line
    assert [r.answer for r in ja.review_to_prompt()] == ["すみません。"]
    piece = [ReviewItem(prompt_en="x", answer="一杯咖啡")]  # inside "我要一杯咖啡，不要糖。"
    assert zh.model_copy(update={"review": piece}).review_to_prompt() == piece


# -- sonic identity ------------------------------------------------------------------


def test_intro_and_outro_stings_frame_the_episode(script):
    from corvo import sting

    cfg = LessonConfig()
    assert cfg.intro_sting and cfg.outro_sting and not cfg.section_sting
    t = build_timeline(script, cfg)
    intro, outro = t.stings
    assert intro.name == "bell-intro" and intro.start_s == 0.0
    assert 1.5 <= intro.duration_s <= 2.5 and 1.5 <= outro.duration_s <= 2.5
    assert intro.duration_s == sting.duration("bell-intro")
    # Speech starts after the sting and its gap; the outro ends the episode.
    assert t.segments[0].start_s == round(intro.duration_s + cfg.sting_gap_s, 3)
    last = t.segments[-1]
    assert outro.start_s >= last.start_s + last.duration_s + last.pause_after_s
    assert t.duration_s == round(outro.start_s + outro.duration_s, 3)


def test_stings_shift_chapters_and_segments_by_the_intro(script):
    plain = build_timeline(script, LessonConfig(intro_sting=False, outro_sting=False))
    framed = build_timeline(script, LessonConfig())
    shift = framed.segments[0].start_s
    assert plain.stings == [] and shift > 1.5
    assert [c.title for c in framed.chapters] == [c.title for c in plain.chapters]
    assert framed.chapters[0].start_s == 0.0  # the intro chapter opens with the sting
    for a, b in zip(plain.chapters[1:], framed.chapters[1:], strict=True):
        assert round(b.start_s - a.start_s, 3) == round(shift, 3)
    for a, b in zip(plain.segments, framed.segments, strict=True):
        assert round(b.start_s - a.start_s, 3) == round(shift, 3)


def test_section_ticks_are_off_by_default_and_mark_each_section(script):
    t = build_timeline(script, LessonConfig(section_sting=True, sting="bell"))
    ticks = [s for s in t.stings if s.name == "tick"]
    assert [s.name for s in t.stings if s.name != "tick"] == ["bell-intro", "bell-outro"]
    # One per announced section, right at the chapter start.
    sections = [c for c in t.chapters if c.title not in ("Introduction", "Listen")]
    assert [round(s.start_s, 3) for s in ticks] == [c.start_s for c in sections]


def test_unknown_sting_is_rejected():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="unknown sting"):
        LessonConfig(sting="trumpet")


def test_sting_assets_are_short_clips_in_the_clip_format():
    import wave

    from corvo import sting
    from corvo.tts import SAMPLE_RATE

    for name in [*(f"{c}-{end}" for c in sting.CANDIDATES for end in ("intro", "outro")), "tick"]:
        with wave.open(str(sting.asset(name)), "rb") as w:
            assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (SAMPLE_RATE, 1, 2)
        assert sting.duration(name) <= 2.5
