"""Japanese (ja): the fugashi bunsetsu tokenizer and build-up boundaries, furigana and
romaji, the mora counter, JLPT notes, validation, the PDF, the timeline, grading typed
answers, and the pack through the language-request gates with a scripted model, fake
voice services and an offline espeak render."""

from __future__ import annotations

import io
import json
import shutil
import struct
import wave
from pathlib import Path

import pytest
from typer.testing import CliRunner

from corvo import generate, langgen
from corvo.config import StateConfig
from corvo.langs import get_language, ja
from corvo.planner import plan_next
from corvo.schema import LessonScript, LessonSpec
from corvo.sequence import build_timeline, buildup_fragments, buildup_starts
from corvo.state import LearnerState
from corvo.syllabus import load_syllabus
from corvo.validate import validate_script

ROOT = Path(__file__).resolve().parent.parent
JA_FIXTURE = ROOT / "fixtures" / "lessons" / "ja-0001.json"
lng = get_language("ja")


@pytest.fixture
def ja_script() -> LessonScript:
    return LessonScript.model_validate_json(JA_FIXTURE.read_text(encoding="utf-8"))


def ja_spec(**kw) -> LessonSpec:
    return LessonSpec(
        id="ja-0001",
        lang="ja",
        topic="Ordering at a café",
        grammar_points=["ja.a1.greetings", "ja.a1.desu", "ja.a1.counters_tsu_nin"],
        **kw,
    )


# -- words: bunsetsu ---------------------------------------------------------------------

PHRASES = {
    "私は東京に住んでいます。": ["私は", "東京に", "住んでいます。"],
    "コーヒーを飲みたいです。": ["コーヒーを", "飲みたいです。"],
    "日本語を勉強するのが好きです。": ["日本語を", "勉強するのが", "好きです。"],
    "雨が降っているので、家にいます。": ["雨が", "降っているので、", "家に", "います。"],
    "この本は田中さんのです。": ["この", "本は", "田中さんのです。"],
    "お茶を一杯ください。": ["お茶を", "一杯", "ください。"],
    "三時半に会いましょう。": ["三時半に", "会いましょう。"],
    "泳ぐことができます。": ["泳ぐことが", "できます。"],
    "行かなければなりません。": ["行かなければなりません。"],
    "「はい」と言いました。": ["「はい」と", "言いました。"],
    "ちょっと待ってください。": ["ちょっと", "待ってください。"],
    "食べたくないです。": ["食べたくないです。"],
}


@pytest.mark.parametrize("text", list(PHRASES))
def test_words_are_bunsetsu_and_join_back(text):
    words = lng.words(text)
    assert words == PHRASES[text]
    assert lng.join(words) == text
    assert lng.word_offsets(text) == [text.index(w) for w in words]


PARTICLES = set("はがをにでともへのかねよ")


def test_buildup_fragments_cut_at_phrases_only(ja_script):
    lines = [ln.text for ln in ja_script.dialog] + list(PHRASES)
    for line in lines:
        words = lng.words(line)
        starts = {sum(len(w) for w in words[:i]) for i in range(len(words))}
        for frag in buildup_fragments(line, lang="ja")[:-1]:
            at = line.rfind(lng.strip_punct(frag)[:2])
            assert at in starts, (line, frag)  # starts on a phrase, never inside a word
            first = ja.morphs(frag)[0]
            assert first.pos1 not in ("助詞", "助動詞", "接尾辞"), frag  # not on a particle
            assert frag[0] not in PARTICLES or first.pos1 != "助詞"


GOLDEN_BUILDUP = {
    "私は東京に住んでいます。": ["住んでいます", "東京に住んでいます", "私は東京に住んでいます。"],
    "雨が降っているので、家にいます。": [
        "います", "家にいます", "降っているので、家にいます。", "雨が降っているので、家にいます。",
    ],
    # この leans on 本: no fragment starts at 本は.
    "この本は田中さんのです。": ["田中さんのです", "この本は田中さんのです。"],
    # ございます alone teaches nothing; ください alone neither.
    "じゃあ、紅茶も一つお願いします。ありがとうございます。": [
        "ありがとうございます。", "じゃあ、紅茶も一つお願いします。ありがとうございます。",
    ],
    "コーヒーを一つください。": ["一つください", "コーヒーを一つください。"],
}  # fmt: skip


@pytest.mark.parametrize("line", list(GOLDEN_BUILDUP))
def test_buildup_golden(line):
    assert buildup_fragments(line, lang="ja") == GOLDEN_BUILDUP[line]


def test_a_verb_is_never_cut_from_its_endings():
    for line in ["住んでいます。", "行かなければなりません。", "食べさせられました。"]:
        assert buildup_starts(line, lang="ja") == []  # one phrase: nothing to cut


# -- furigana and romaji -------------------------------------------------------------------


def test_furigana_from_the_tokenizer_with_okurigana():
    assert ja.ruby("飲みます") == [("飲", "の"), ("みます", "")]
    assert ja.ruby("東京に住んでいます。") == [
        ("東京", "とうきょう"), ("に", ""), ("住", "す"), ("んでいます。", ""),
    ]  # fmt: skip
    assert ja.ruby("コーヒーをください") == [("コーヒーをください", "")]  # no kanji, no ruby


def test_furigana_follow_the_romaji_where_the_dictionary_reads_otherwise():
    # UniDic reads 私 watakushi, 日本 nippon and 三本 sanpon; the line's romaji says how
    # it's said here.
    assert ja.ruby("私は学生です。", "Watashi wa gakusei desu.")[0] == ("私", "わたし")
    assert ja.ruby("私は学生です。")[0] == ("私", "わたくし")
    assert ja.ruby("日本語です。", "Nihongo desu.")[:2] == [("日本", "にほん"), ("語", "ご")]
    pieces = ja.ruby("ペンを三本ください。", "Pen o sanbon kudasai.")
    assert ("本", "ぼん") in pieces and ("三", "さん") in pieces
    # Long vowels with macrons or written out, and っ across words, line up.
    assert ja.align_romaji("東京に行きました。", "Tōkyō ni ikimashita.") is not None
    assert ja.align_romaji("東京に行きました。", "Toukyou ni ikimashita.") is not None
    assert ja.align_romaji("雨が降っています。", "Ame ga futte imasu.") is not None
    # Romaji that doesn't spell the line: None (a word missing).
    assert ja.align_romaji("私は学生です。", "Watashi wa desu.") is None
    # A long vowel at a word's end stays with that word: 月曜|日 is げつよう|び, not
    # げつよ|うび (both spell getsuyōbi with one reading the dictionary doesn't give).
    assert ja.ruby("月曜日です。", "Getsuyōbi desu.")[:2] == [("月曜", "げつよう"), ("日", "び")]


# A new word introduced before a line is said as the line reads it: a bare kanji goes
# to the voice in kana where the line reads it unlike the word alone (feedback
# 20261107-161103-b7e168: 人 was introduced as ひと before アメリカ人).
SPOKEN = [
    ("人", "マークさんはアメリカ人ですか。", "Māku-san wa Amerika-jin desu ka.", ["じん"]),
    ("人", "あの人は誰ですか。", "Ano hito wa dare desu ka.", ["人"]),
    ("人", "あの人はアメリカ人ですか。", "Ano hito wa Amerika-jin desu ka.", ["人", "じん"]),
    ("人", "三人です。", "San-nin desu.", ["にん"]),
    ("人", "一人です。", "Hitori desu.", ["人"]),  # inside the word 一人: as written
    ("月", "三月です。", "Sangatsu desu.", ["がつ"]),
    ("本", "ペンを三本ください。", "Pen o sanbon kudasai.", ["本"]),  # rendaku of ほん
    ("分", "三分です。", "Sanpun desu.", ["ふん"]),  # minutes; 分 alone is ぶん
    ("一", "一分です。", "Ippun desu.", ["一"]),  # いっ is いち before p
    ("日", "月曜日です。", "Getsuyōbi desu.", ["日"]),
    ("円", "百円です。", "Hyaku-en desu.", ["円"]),
    ("語", "日本語です。", "Nihongo desu.", ["語"]),
    ("食べる", "パンを食べました。", "Pan o tabemashita.", ["食べる"]),  # conjugated
    ("コーヒー", "コーヒーをください。", "Kōhī o kudasai.", ["コーヒー"]),  # kana
    # No romaji (or romaji that doesn't spell the line): the dictionary reads アメリカ人
    # as アメリカにん, so the word as written.
    ("人", "アメリカ人です。", "", ["人"]),
    ("人", "アメリカ人です。", "Amerika desu.", ["人"]),
]


@pytest.mark.parametrize(("word", "line", "rom", "spoken"), SPOKEN)
def test_a_new_word_is_said_as_the_line_reads_it(word, line, rom, spoken):
    assert lng.spoken_word(word, line, rom) == spoken
    assert get_language("es").spoken_word(word, line, rom) == [word]  # no romanizer


def test_a_word_read_two_ways_is_introduced_once_per_reading(ja_script):
    from corvo.config import LessonConfig

    base = ja_script.dialog[0]
    lines = [
        ("マークさんはアメリカ人ですか。", "Māku-san wa Amerika-jin desu ka.", "Is Mark American?"),
        ("はい、アメリカ人です。", "Hai, Amerika-jin desu.", "Yes, he's American."),
        ("あの人は誰ですか。", "Ano hito wa dare desu ka.", "Who is that person?"),
    ]
    dialog = [
        base.model_copy(
            update={"text": t, "pinyin": p, "translation": e, "chunks": None,
                    "speaker": ja_script.dialog[i % 2].speaker}
        )
        for i, (t, p, e) in enumerate(lines)
    ]  # fmt: skip
    word = ja_script.new_words[0].model_copy(
        update={"lemma": "人", "form": None, "gloss": "person", "pinyin": "hito"}
    )
    script = ja_script.model_copy(update={"dialog": dialog, "new_words": [word]})
    cfg = LessonConfig(introduce_new_words=True)
    segs = [s for s in build_timeline(script, cfg).segments if s.chapter == "Line by line"]
    said = [(s.kind, s.text) for s in segs if "person" in s.text or s.text in ("人", "じん")]
    assert said == [
        ("narration", "The word for 'person' is"),
        ("buildup", "じん"),
        ("buildup", "じん"),
        ("narration", "Here, 'person' is said"),
        ("buildup", "人"),
        ("buildup", "人"),
    ]
    first = next(i for i, s in enumerate(segs) if s.text == "じん")
    assert segs[first + 2].text == lines[0][0]  # before the line it's in, not after


def test_romaji_from_the_tokenizer():
    assert ja.romaji("コーヒーを飲みたいです。") == "Kōhī o nomitai desu."
    assert ja.romaji("先生、おはようございます。") == "Sensei, ohayō gozaimasu."
    assert ja.romaji("雨が降っているので、家にいます。") == "Ame ga futte iru node, ie ni imasu."
    assert ja.romaji("ちょっと待ってください。") == "Chotto matte kudasai."
    assert ja.romaji("お茶を一杯ください。") == "Ocha o ippai kudasai."
    assert ja.romaji("こんにちは。") == "Konnichiwa."  # said wa, spelled は
    assert ja.align_romaji("こんにちは。隣の佐藤です。", "Konnichiwa. Tonari no Satō desu.")
    assert ja.kana_romaji("きんえん") == "kin'en"
    assert ja.kana_romaji("ケーキ") == "kēki" and ja.kana_romaji("じゃあ") == "jaa"


def test_canonical_romaji_matches_spellings():
    same = [("shinbun", "shimbun"), ("Tōkyō", "toukyou"), ("tokyo", "Tôkyô"), ("chiisai", "tiisai"),
            ("tsukue", "tukue"), ("kin'en", "kinen"), ("o", "wo")]  # fmt: skip
    for a, b in same:
        assert ja.collapse(ja.canon(a))[0] == ja.collapse(ja.canon(b))[0], (a, b)
    assert ja.canon_kana(ja.canon("watashi")) == "わたし"
    assert ja.canon_kana(ja.canon("gakkou")) == "がっこう"


def test_pdf_word_reading_and_line():
    assert lng.word_reading("学校", "gakkō") == "がっこう · gakkō"
    assert lng.word_reading("コーヒー", "kōhī") == "kōhī"  # kana: the romaji only
    assert lng.romanized("私は学生です。", "Watashi wa gakusei desu.") == "Watashi wa gakusei desu."
    assert lng.romanized("私は学生です。") == "Watakushi wa gakusei desu."  # no romaji given


def test_breakable_pieces_keep_kinsoku():
    pieces = ja.breakable(ja.ruby("「はい、そうです。」"))
    assert all(not p[0].startswith(("。", "」", "、")) for p in pieces)
    assert pieces[0][0].startswith("「は")  # the opening bracket stays with the next character
    assert ("っ", "") not in ja.breakable(ja.ruby("ちょっと"))


# -- mora --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,n",
    [
        ("きょう", 2),  # small ょ joins
        ("がっこう", 4),  # っ counts
        ("コーヒー", 4),  # ー counts
        ("東京", 4),  # to-u-kyo-u
        ("ちょっと待ってください。", 10),
        ("しんぶん", 4),  # ん counts
        ("", 0),
    ],
)
def test_mora_counter(text, n):
    assert lng.syllables(text) == n
    assert ja.mora_count(text) == n


def test_speech_rate_settings():
    assert lng.native_syllables_per_s == 7.8 and lng.final_listen_syllables_per_s == 7.0
    assert "mora" in lng.course_toml_lesson()


# -- JLPT ------------------------------------------------------------------------------------


def test_jlpt_levels_and_vocabulary_note():
    words = ja.jlpt_words()
    assert len(words["N5"]) == 684 and sum(len(v) for v in words.values()) == 8289
    assert ja.jlpt_level("食べる") == "N5" and ja.jlpt_level("たべる") == "N5"
    assert ja.jlpt_level("経済") == "N4" and ja.jlpt_level("xyz") is None
    assert lng.vocabulary_note("N5") == ""
    assert "JLPT N5 vocabulary" in lng.vocabulary_note("N4")
    assert "JLPT N5-N4 vocabulary" in lng.vocabulary_note("N3")
    assert "Waller" in lng.vocabulary_note("N3") and lng.vocabulary_note("HSK2") == ""


def test_syllabus_runs_n5_to_n3_polite_first():
    syl = load_syllabus("ja")
    bands = [p.band for p in syl.points]
    assert 60 <= len(syl.points) <= 80
    assert bands[0] == "N5" and bands[-1] == "N3"
    assert bands == sorted(bands, reverse=True)  # N5, then N4, then N3
    ids = [p.id for p in syl.points]
    assert ids.index("ja.a1.masu_present") < ids.index("ja.a2.dictionary_form")
    for need in (
        "ja.a1.aru_iru",
        "ja.a1.te_form",
        "ja.a2.potential",
        "ja.a2.ageru_kureru_morau",
        "ja.a1.counters_objects",
        "ja.a2.casual_speech",
    ):
        assert need in syl  # fmt: skip
    assert (
        langgen.check_syllabus((ROOT / "src/corvo/data/syllabus/ja.yaml").read_text(), "ja") == []
    )
    for g in json.loads(JA_FIXTURE.read_text(encoding="utf-8"))["grammar_points"]:
        assert g in syl


def test_placement_through_n5_plans_n4_with_the_vocabulary_note(tmp_path):
    state = LearnerState(tmp_path / "state.db")
    state.assume_grammar("ja", load_syllabus("ja").through("N5"))
    spec = plan_next(state, StateConfig(), lang="ja", topic="Ordering at a café")
    point = load_syllabus("ja").get(spec.grammar_points[0])
    assert point.band == "N4" and spec.level == "A2 (N4)"
    assert spec.dialect == "ja-JP" and spec.gender_drills == 0
    # FSI plan: drills from the point, no fixed counter drill (it comes back as review).
    assert spec.drill_plan and spec.measure_word_drills == 0
    assert any(d.type == "response" for d in spec.drill_plan)
    assert "JLPT N5 vocabulary" in spec.vocabulary_note


# -- validation, prompts, timeline, PDF ------------------------------------------------------


def test_fixture_passes_validation(ja_script):
    errors = [i for i in validate_script(ja_script, ja_spec()) if i.severity == "error"]
    assert errors == []
    warnings = {i.code for i in validate_script(ja_script, ja_spec())}
    assert "romaji_mismatch" not in warnings and "new_word_not_in_dialog" not in warnings


def test_validation_catches_japanese_mistakes(ja_script):
    bad = ja_script.model_copy(deep=True)
    bad.dialog[0].pinyin = None  # no romaji
    bad.dialog[1].pinyin = "Kōhī o kudasai."  # a word missing
    bad.dialog[2].translation = "Sure. ホット or iced?"  # Japanese in an English field
    bad.drills[0].items[0].cue = "二つのケーキ"  # a counted cue in a counter drill
    codes = {i.code for i in validate_script(bad, ja_spec())}
    assert {
        "missing_romaji",
        "romaji_mismatch",
        "non_english_text",
        "counter_cue_not_bare",
    } <= codes


def test_prompt_and_tool_schema():
    system = generate.system_prompt("ja")
    assert "Hepburn romaji" in system and "counter" in system and "です/ます" in system
    schema = generate.lesson_tool_schema("ja")
    line = schema["$defs"]["DialogLine"]
    assert "pinyin" in line["required"] and "Hepburn" in line["properties"]["pinyin"]["description"]
    modes = schema["$defs"]["SubstitutionDrill"]["properties"]["mode"]["enum"]
    assert "measure_word" in modes and "gender" not in modes
    assert (
        "Chinese"
        in generate.lesson_tool_schema("zh")["$defs"]["NewWord"]["properties"]["pinyin"][
            "description"
        ]
    )  # zh's untouched


def test_timeline_has_a_counter_section_and_japanese_cues(ja_script):
    t = build_timeline(ja_script)
    titles = [c.title for c in t.chapters]
    assert "Counters" in titles and "Measure words" not in titles
    assert "Say it in Japanese" in titles
    cues = [s.text for s in t.segments if s.kind == "drill_cue" and s.chapter == "Counters"]
    assert sorted(cues) == sorted(it.cue for it in ja_script.drills[0].items)
    # Romaji names in English narration are read by the English voice.
    assert all(not s.terms for s in t.segments if s.voice == "narrator")


def test_pdf_has_furigana_romaji_counters_and_the_japanese_font(ja_script, tmp_path):
    from corvo.pdf import FONTS, _data, render_pdf

    data = json.loads(_data(ja_script))
    first = data["dialog"][0]
    assert ["注文", "ちゅうもん"] in first["ruby"] and ["何", "なん"] in first["ruby"]
    assert first["romaji"] == "Irasshaimase. Go-chūmon wa nan desu ka."
    assert data["new_words"][1]["form"] == "こうちゃ · kōcha" and data["word_note"] == "Reading"
    assert data["drill_labels"] == {"measure_word": "Counters: give the counter"}
    assert data["target_fonts"] == ["Noto Sans JP"] and (FONTS / "NotoSansJP-Regular.otf").is_file()
    pdf = render_pdf(ja_script, tmp_path / "lesson.pdf").read_bytes()
    assert pdf.startswith(b"%PDF") and b"NotoSansJP" in pdf


def test_pdf_reading_toggles(ja_script, monkeypatch):
    from corvo.pdf import _data

    lang = get_language("ja")
    monkeypatch.setattr(lang, "reading_line", False)
    monkeypatch.setattr(lang, "reading_ruby", False)
    entry = json.loads(_data(ja_script))["dialog"][0]
    assert "ruby" not in entry and "romaji" not in entry


# -- grading typed answers (the intake) -------------------------------------------------------


def test_the_picker_offers_japanese_in_beta_to_alex_only():
    from corvo.intake import engine, web

    assert web.languages("admin@example.com")["ja"] == "Japanese (beta)"
    assert "ja" not in web.languages("someone@example.com") and "ja" not in web.languages()
    system = engine.system_prompt("ja", "Alex", app=True)
    assert "typed romaji or kana is matched automatically" in system
    assert "[N5] Greetings and set phrases" in system  # placement over the JLPT bands


def test_typed_romaji_and_kana_answers_match():
    from corvo.intake.grading import grade_target

    want = ["コーヒーを一つください。"]
    assert grade_target("ja", "kōhī o hitotsu kudasai", want).how == "reading"
    assert grade_target("ja", "kohi wo hitotsu kudasai", want).verdict == "correct"
    assert grade_target("ja", "こーひーをひとつください", want).verdict == "correct"
    assert grade_target("ja", "コーヒーを一つください", want).how == "exact"
    assert grade_target("ja", "ocha o kudasai", want) is None  # the model decides
    assert grade_target("zh", "ni hao", ["你好"]).how == "pinyin"  # zh as before


# -- the pack through the request gates --------------------------------------------------------


def _wav(seconds: float = 1.0, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(
            struct.pack(f"<{int(seconds * rate)}h", *([500, -500] * int(seconds * rate / 2)))
        )
    return buf.getvalue()


AZURE_JA = [
    {"ShortName": f"ja-JP-{n}Neural", "Gender": g, "Locale": "ja-JP", "VoiceType": "Neural"}
    for n, g in [("Nanami", "Female"), ("Keita", "Male"), ("Aoi", "Female"), ("Daichi", "Male"),
                 ("Mayu", "Female"), ("Naoki", "Male"), ("Shiori", "Female")]
] + [{"ShortName": "zh-CN-XiaoxiaoNeural", "Gender": "Female", "Locale": "zh-CN"}]  # fmt: skip


class FakeJaVoices:
    """Azure ja-JP voices and one Eleven voice; speech-to-text hears what was said, as
    Japanese, except for the voices in `english`, which say loanwords the English way."""

    def __init__(self, english: set[str] = frozenset()):
        from corvo.voices import ElevenLabsVoice

        self.english = english
        self.last: dict[str, str] = {}
        self.eleven = [
            ElevenLabsVoice(voice_id="hana", name="Hana", labels={"gender": "female",
                            "language": "ja"}, verified_languages=[{"language": "ja",
                            "locale": "ja-JP"}]),
        ]  # fmt: skip

    def voices(self):
        from corvo import langreq

        said: list[tuple[str, str]] = []

        def synth(provider, voice, lang, text, tag):
            assert lang == "ja"
            said.append((f"{provider}:{voice}", text))
            return _wav(), len(text)

        def stt(wav, locale):
            assert locale == "ja-JP"
            ref, text = said[-1]
            if ref in self.english and text == langgen.LOANWORD_CHECKS["ja"]:
                return {"language": "en-US", "probability": 0.8, "text": "coffee, TV, hotel"}
            return {"language": "ja-JP", "probability": 0.44, "text": text}  # as Azure says

        return langreq.Voices(
            azure_list=lambda locale: AZURE_JA,
            eleven_list=lambda code: self.eleven,
            synth=synth,
            synth_aligned=lambda *a: (_wav(), [], 0),
            stt=stt,
        )


needs_espeak = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("espeak-ng")), reason="needs ffmpeg, espeak-ng"
)


def _espeak_shared(tmp_path: Path) -> dict:
    return {
        "llm": {"backend": "api", "model": "claude-opus-5-5"},
        "tts": {"provider": "pool", "narrators": ["espeak:en-us"], "cache_dir": str(tmp_path / "c"),
                "pool": [{"provider": "espeak", "voice": "ja+f3", "lang": "ja", "gender": "female"},
                         {"provider": "espeak", "voice": "ja+m3", "lang": "ja", "gender": "male"}]},
    }  # fmt: skip


@needs_espeak
@pytest.mark.real_audio
def test_the_japanese_pack_passes_the_gates_with_a_scripted_model(tmp_path, monkeypatch):
    """`corvo langs build`: the hand-written pack, the bundled syllabus, every voice
    synthesizing and heard as ja-JP (loanwords too), and a test lesson planned, generated
    (the model call scripted with the fixture), validated and rendered by espeak."""
    from corvo import langreq, llm
    from corvo.cli import app
    from corvo.generate import GenerationReport, Generator

    fixture = LessonScript.model_validate_json(JA_FIXTURE.read_text(encoding="utf-8"))
    specs = []

    def generate_(self, spec, *, use_cache=True, review=True):
        specs.append(spec)
        usage = [{"model": "claude-opus-5-5", "input_tokens": 9000, "output_tokens": 4000}]
        return fixture.model_copy(update={"id": spec.id}), GenerationReport(
            attempts=1, accepted=True, usage=usage
        )

    fake = FakeJaVoices(english={"elevenlabs:hana"})
    monkeypatch.setattr(Generator, "__init__", lambda self, cfg, backend=None, exemplars=None: None)
    monkeypatch.setattr(Generator, "generate", generate_)
    monkeypatch.setattr(llm, "make_backend", lambda cfg: object())
    monkeypatch.setattr(langreq, "real_voices", lambda data: fake.voices())
    monkeypatch.setattr(langgen, "to_mp3", lambda wav: b"ID3" + wav[:10])
    shared = tmp_path / "shared.toml"
    s = _espeak_shared(tmp_path)
    shared.write_text(
        # The scripted lesson is the legacy fixture (fixed counter drill), not an FSI plan.
        f"[state]\nfsi_drills = false\n"
        f'[llm]\nbackend = "api"\nmodel = "claude-opus-5-5"\n[tts]\nprovider = "pool"\n'
        f'narrators = ["espeak:en-us"]\ncache_dir = "{s["tts"]["cache_dir"]}"\n'
        + "".join(
            f'[[tts.pool]]\nprovider = "espeak"\nvoice = "{v["voice"]}"\nlang = "ja"\n'
            f'gender = "{v["gender"]}"\n'
            for v in s["tts"]["pool"]
        )  # fmt: skip
    )
    out = tmp_path / "build"
    r = CliRunner().invoke(app, [
        "langs", "build", str(ROOT / "src/corvo/data/langs/ja.json"),
        "--requester", "admin@example.com",
        "--syllabus", str(ROOT / "src/corvo/data/syllabus/ja.yaml"),
        "--test-sentence", "すみません、駅の近くにおいしいラーメン屋さんがありますか。",
        "--shared", str(shared), "--out", str(out), "--azure-per-gender", "4",
    ])  # fmt: skip
    assert r.exit_code == 0, r.output
    assert "all gates passed" in r.output
    pack = json.loads((out / "langs" / "ja.json").read_text())
    assert (pack["status"], pack["requester"]) == ("beta", "admin@example.com")
    pool = {v["voice"] for v in pack["voices"]["pool"]}
    assert len([v for v in pool if v.startswith("ja-JP-")]) == 7  # 4 women, 3 men
    assert "hana" not in pool  # said コーヒー the English way: dropped
    assert pack["voices"]["defaults"]["azure"]["female_1"] == "ja-JP-NanamiNeural"  # kept
    assert (out / "syllabus" / "ja.yaml").read_text() == (
        ROOT / "src/corvo/data/syllabus/ja.yaml"
    ).read_text()
    assert specs and specs[0].id == "ja-0001" and specs[0].dialect == "ja-JP"
    rid = next((out / "langreqs").iterdir()).name
    lesson = out / "langreqs" / rid / "lesson"
    assert (lesson / "lesson.pdf").read_bytes().startswith(b"%PDF")
    assert (lesson / "lesson.mp3").stat().st_size > 10_000
    report = json.loads((out / "langreqs" / rid / "report.json").read_text())
    assert {g["gate"] for g in report["gates"]} >= {"schema", "synthesizes", "language", "lesson"}


def test_a_seeded_build_fails_when_no_voice_is_heard_as_japanese(tmp_path, monkeypatch):
    from corvo import langreq
    from corvo.cli_langs import _LocalRequests
    from corvo.storage import LocalStorage

    fake = FakeJaVoices()
    voices = fake.voices()
    voices.stt = lambda wav, locale: {"language": "zh-CN", "probability": 0.9, "text": ""}
    reqs = langreq.LanguageRequests(
        accounts=_LocalRequests(), store=LocalStorage(tmp_path), shared={}, voices=voices,
        put_feedback=lambda item: None,
    )  # fmt: skip
    pack = json.loads((ROOT / "src/corvo/data/langs/ja.json").read_text())
    syllabus = (ROOT / "src/corvo/data/syllabus/ja.yaml").read_text()
    rid = reqs.seeded("admin@example.com", pack, "こんにちは。", syllabus=syllabus)
    assert reqs.run(rid) == "failed"
    report = json.loads((tmp_path / "langreqs" / rid / "report.json").read_text())
    language = next(g for g in report["gates"] if g["gate"] == "language")
    assert not language["ok"] and "zh-CN" in language["detail"]
    assert not (tmp_path / "langs" / "ja.json").exists()  # nothing offered


def test_words_heard_for_a_script_without_spaces():
    s = "すみません、駅の近くにおいしいラーメン屋さんがありますか。"
    assert langgen.words_heard(s, s) == 1.0
    assert langgen.words_heard(s, "すみません駅の近くに美味しいラーメン屋さんがありますか") >= 0.8
    assert langgen.words_heard(s, "Excuse me, is there a ramen shop?") == 0.0
    assert (
        langgen.words_heard("Bonjour, je voudrais un café.", "bonjour je voudrais un cafe") == 1.0
    )
