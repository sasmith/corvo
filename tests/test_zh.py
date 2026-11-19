"""Mandarin (zh): tokenization, pinyin, validation, prompts, planning, and an offline
end-to-end render of the hand-written fixture."""

import hashlib
import json
import shutil
import tomllib
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from corvo import generate
from corvo.cli import app
from corvo.config import Config, LLMConfig, PoolVoice, StateConfig, TTSConfig
from corvo.langs import get_language
from corvo.langs.zh import align_pinyin, ruby
from corvo.planner import plan_next
from corvo.schema import LessonScript, LessonSpec
from corvo.sequence import build_timeline, buildup_fragments
from corvo.speechrate import dialog_rates
from corvo.state import LearnerState
from corvo.syllabus import load_syllabus
from corvo.validate import validate_script
from corvo.voices import cast_for

ROOT = Path(__file__).resolve().parent.parent
ZH_FIXTURE = ROOT / "fixtures" / "lessons" / "zh-0001.json"
zh = get_language("zh")


@pytest.fixture
def zh_script() -> LessonScript:
    return LessonScript.model_validate_json(ZH_FIXTURE.read_text(encoding="utf-8"))


def zh_spec(**kw) -> LessonSpec:
    return LessonSpec(
        id="zh-0001",
        lang="zh",
        topic="Ordering coffee at a café",
        grammar_points=["zh.a1.measure_words", "zh.a1.haishi_or", "zh.a1.modal_verbs"],
        **kw,
    )


# -- words and build-up ---------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "你好！请问，你想喝点儿什么？",
        "再来一块蛋糕。我可以用手机付钱吗？",
        "“你好，”他说。",
        "我有一部 iPhone 手机。",
    ],
)
def test_words_join_back_into_the_line(line):
    words = zh.words(line)
    assert zh.join(words) == line
    assert [line[o:] for o in zh.word_offsets(line)] == [
        zh.join(words[k:]) for k in range(len(words))
    ]
    assert all(w.strip("，。？！、“”") for w in words)  # punctuation rides on a word


def test_buildup_is_built_from_words_without_spaces():
    line = "再来一块蛋糕。我可以用手机付钱吗？"
    frags = buildup_fragments(line, 4, "zh")
    assert frags[-1] == line and " " not in "".join(frags)
    assert "我可以用手机付钱吗？" in frags  # the final sentence on its own, with its punctuation
    for frag in frags[:-1]:
        assert zh.strip_punct(line).replace(" ", "").endswith(zh.strip_punct(frag))


def test_buildup_never_strands_a_negation_or_measure_word():
    for line in ["他今天不想喝咖啡。", "我要一杯咖啡，不要糖。"]:
        words = zh.words(line)
        for frag in buildup_fragments(line, 4, "zh")[:-1]:
            k = next(
                k
                for k in range(len(words))
                if zh.strip_punct(zh.join(words[k:])) == zh.strip_punct(frag)
            )
            assert zh.normalize_token(words[k - 1]) not in zh.bound_words, (line, frag)


def test_one_syllable_per_character():
    assert zh.syllables("我要一杯咖啡，不要糖。") == 9
    assert zh.native_syllables_per_s == 5.2


# -- pinyin -------------------------------------------------------------------------------


def test_pinyin_lines_up_with_characters():
    assert align_pinyin("你想喝点儿什么？", "Nǐ xiǎng hē diǎnr shénme?") == [
        "nǐ", "xiǎng", "hē", "diǎn", "r", "shén", "me",
    ]  # fmt: skip
    assert align_pinyin("西安", "Xī'ān") == ["xī", "ān"]
    assert align_pinyin("绿茶", "lǜchá") == ["lǜ", "chá"]
    assert align_pinyin("蛋糕", "dàngāo le") is None  # an extra syllable
    assert align_pinyin("蛋糕", "dàn") is None  # a missing one
    assert align_pinyin("蛋糕", "miànbāo") is None  # the wrong word


def test_ruby_falls_back_to_pypinyin_when_pinyin_does_not_fit():
    pieces = ruby("不要糖。", "wrong")
    assert pieces == [("不", "bú"), ("要", "yào"), ("糖", "táng"), ("。", "")]
    assert [p for _, p in ruby("好，谢谢！", "Hǎo, xièxie!")] == ["hǎo", "", "xiè", "xie", ""]


# -- schema, validation -----------------------------------------------------------------


def test_spec_and_script_take_chinese_defaults():
    spec = LessonSpec(id="zh-0002", lang="zh", topic="x")
    assert (spec.dialect, spec.gender_drills, spec.measure_word_drills) == ("zh-CN", 0, 1)
    es = LessonSpec(id="es-0002", topic="x")
    assert (es.dialect, es.gender_drills, es.measure_word_drills) == ("es-MX", 1, 0)
    assert LessonSpec(id="zh-0003", lang="zh", topic="x", gender_drills=2).gender_drills == 2


def test_fixture_passes_validation(zh_script):
    issues = validate_script(zh_script, zh_spec(known_words=["你好", "谢谢", "我", "要"]))
    assert not [i for i in issues if i.severity == "error"], issues
    assert not [i for i in issues if i.code != "possibly_unknown_tokens"], issues


def test_validation_catches_chinese_mistakes(zh_script):
    data = json.loads(ZH_FIXTURE.read_text(encoding="utf-8"))
    data["dialog"][0]["pinyin"] = ""
    data["dialog"][1]["pinyin"] = "Wǒ yào yì bēi chá."
    data["dialog"][2]["translation"] = "Sure. 大杯 or small?"
    data["drills"][0]["items"][0]["cue"] = "一本书"
    bad = LessonScript.model_validate(data)
    codes = {(i.severity, i.code) for i in validate_script(bad, zh_spec())}
    assert ("error", "missing_pinyin") in codes
    assert ("warning", "pinyin_mismatch") in codes
    assert ("error", "non_english_text") in codes
    assert ("error", "measure_word_cue_not_bare") in codes

    data = json.loads(ZH_FIXTURE.read_text(encoding="utf-8"))
    data["drills"] = [d for d in data["drills"] if d.get("mode") != "measure_word"]
    codes = {i.code for i in validate_script(LessonScript.model_validate(data), zh_spec())}
    assert "too_few_measure_word_drills" in codes and "too_few_gender_drills" not in codes


def test_spanish_scripts_dump_without_pinyin(script):
    assert "pinyin" not in script.model_dump_json()


# -- generation prompts -----------------------------------------------------------------


def test_spanish_prompts_and_cache_keys_are_unchanged():
    """The Spanish prompts are pinned byte for byte: a change regenerates every cached
    Spanish lesson, so it should only ever be on purpose (last: dialog calibration,
    t_1ea5dfa2: DIALOG_CALIBRATION_RULE / DIALOG_CALIBRATION_REVIEW on grammar fit,
    purpose, asking rather than announcing, references, turn shape and procedures;
    scene-library notes enter the key only for a spec that matches a scene, and
    es-0002 doesn't).
    Before that: lesson acceptance,
    t_17419f41: the grammar note's examples written with their own punctuation and
    accents, response drills keep the dialog's facts and one register, drills on one
    point share out the material, gustar cues said in the answer, and STYLE_MINOR in
    the reviewer.
    Before that: the spoken grammar note, every language: GRAMMAR_SPOKEN in the
    generator's prompt and GRAMMAR_SPOKEN_REVIEW in the reviewer's; and dialog
    coherence, every language: the hidden scene plan with each speaker's reason and the
    scene's flow, COHERENCE_RULE / COHERENCE_REVIEW with believable order, sensible
    advice and handled objections, and the grammar note's culture line)."""

    def sha(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    assert sha(generate.system_prompt("es")) == (
        "38ee5c04da0f93fae7a2cd3c65a8dd319b9c1f488dba6f4ca56bde6f63d17a9f"
    )
    assert sha(generate.review_system("es")) == (
        "24b026e1bf6dff8d43f59eb0d18638474531cfbf183851b1ea0d03486dea4fea"
    )
    spec = LessonSpec.from_file(ROOT / "examples/specs/es-0002.yaml")
    assert generate._spec_hash(spec, LLMConfig()) == "af5504137c21424daeca"


def test_chinese_prompt_and_tool_schema():
    prompt = generate.system_prompt("zh")
    assert 'mode "measure_word"' in prompt and 'mode "gender"' not in prompt
    assert "pinyin" in prompt and "¿" not in prompt
    review = generate.review_system("zh")
    assert "measure word" in review and "usted" not in review

    spec = zh_spec(vocabulary_note="Assume the HSK 1-2 vocabulary.")
    text = generate.spec_prompt(spec)
    assert "1 measure-word drill(s)" in text and "gender" not in text
    assert "HSK 1-2" in text and "beginner" not in text

    defs = generate.lesson_tool_schema("zh")["$defs"]
    assert "pinyin" in defs["DialogLine"]["required"] and "pinyin" in defs["NewWord"]["required"]
    assert defs["SubstitutionDrill"]["properties"]["mode"]["enum"] == [
        "simple", "measure_word", "progressive",
    ]  # fmt: skip
    es = generate.lesson_tool_schema("es")["$defs"]
    assert "pinyin" not in es["DialogLine"]["properties"]
    assert es["SubstitutionDrill"]["properties"]["mode"]["enum"] == [
        "simple", "gender", "progressive",
    ]  # fmt: skip


# -- timeline -----------------------------------------------------------------------------


def test_timeline_has_measure_word_section_and_chinese_cues(zh_script):
    t = build_timeline(zh_script)
    titles = [c.title for c in t.chapters]
    assert "Measure words" in titles and "Noun genders" not in titles
    assert "Say it in Chinese" in titles
    cues = [s.text for s in t.segments if s.kind == "drill_cue" and s.chapter == "Measure words"]
    written = [it.cue for d in zh_script.drills if getattr(d, "mode", "") == "measure_word"
               for it in d.items]  # fmt: skip
    assert sorted(cues) == sorted(written) and cues != written  # shuffled, like gender cues
    # Pinyin names in English narration are read by the English voice, not marked as Chinese.
    assert all(not s.terms for s in t.segments if s.voice == "narrator")


def test_final_listen_aims_at_the_chinese_rate(zh_script):
    def fixed(voice, lang, text, rate, terms=(), term_lang="", tempo=1.0, context=None):
        return round(len(text) / 4.0 / rate / tempo, 3)  # ~4 characters/s

    t = build_timeline(zh_script, duration_of=fixed)
    rates = dialog_rates([s for s in t.segments if s.chapter != "Listen again"], "zh")
    assert set(rates) == {"male_1", "female_1"} and all(3 < r < 4.2 for r in rates.values())
    last = {s.rate for s in t.segments if s.chapter == "Listen again" and s.kind == "dialog"}
    assert last == {1.1}  # 4.7 / ~3.6, capped at max_tempo


# -- syllabus, planning, courses ------------------------------------------------------------


def test_syllabus_covers_hsk_1_to_4():
    syl = load_syllabus("zh")
    bands = [p.band for p in syl.points]
    assert bands[0] == "HSK1" and bands[-1] == "HSK4" and bands == sorted(bands)
    assert len(syl.points) >= 60
    through = syl.through("HSK2")
    assert through[-1] == "zh.a2.yibian" and len(through) == bands.count("HSK1") + bands.count(
        "HSK2"
    )
    for g in json.loads(ZH_FIXTURE.read_text(encoding="utf-8"))["grammar_points"]:
        assert g in syl


def test_placement_at_hsk2_plans_hsk3_with_vocabulary_note(tmp_path):
    state = LearnerState(tmp_path / "state.db")
    state.assume_grammar("zh", load_syllabus("zh").through("HSK2"))
    spec = plan_next(state, StateConfig(), lang="zh", topic="Ordering coffee at a café")
    point = load_syllabus("zh").get(spec.grammar_points[0])
    assert point.band == "HSK3" and spec.level == "A2 (HSK3)"
    assert spec.id == "zh-0001" and spec.dialect == "zh-CN"
    assert spec.drill_plan and spec.measure_word_drills == 0 and spec.gender_drills == 0
    assert "HSK 1-2 vocabulary" in spec.vocabulary_note


def test_course_add_and_placement_from_the_cli(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CORVO_COURSE", raising=False)
    monkeypatch.delenv("COMENIUS_COURSE", raising=False)
    runner = CliRunner()

    def run(*args):
        result = runner.invoke(app, list(args))
        assert result.exit_code == 0, result.output
        return result.output

    run("course", "add", "friend-zh", "--lang", "zh")
    toml = tomllib.loads((tmp_path / "courses/friend-zh/course.toml").read_text())
    assert toml["lang"] == "zh" and toml["lesson"]["final_listen_syllables_per_s"] == 4.7
    assert toml["feed"]["title"] == "Corvo: Chinese (friend-zh)"
    assert "49 new point(s)" in run("--course", "friend-zh", "state", "assume", "--through", "HSK2")
    out = run("--course", "friend-zh", "state", "show")
    assert "next: zh.a2.potential_complements" in out


# -- voices, PDF, render ----------------------------------------------------------------------


def test_pool_casts_mandarin_voices(zh_script):
    tts = TTSConfig(provider="pool")
    cast = cast_for(zh_script, tts, available={"polly", "azure"})
    assert all(cast[r].voice.startswith("zh-CN-") for r in ("female_1", "male_1"))
    assert cast["male_1"].provider == "azure"
    assert TTSConfig().voice_map("espeak", "zh")["female_1"] == "cmn+f3"
    assert TTSConfig().voice_map("espeak", "es")["female_1"] == "es-419+f3"


ZH_FEMALE = {f"zh-CN-{n}Neural" for n in ("Xiaoxiao", "Xiaochen", "Xiaohan", "Xiaomeng", "Xiaorui")}
ZH_MALE = {f"zh-CN-{n}Neural" for n in ("Yunxi", "Yunjian", "Yunyang")}
ROLES = ("female_1", "female_2", "male_1", "male_2")


def _zh_lesson(zh_script, i: int):
    speakers = [
        zh_script.speakers[0].model_copy(update={"id": f"S{k}", "name": f"S{k}", "voice_role": r})
        for k, r in enumerate(ROLES)
    ]
    return zh_script.model_copy(update={"id": f"zh-{i:04d}", "speakers": speakers})


def test_pool_mandarin_voices_drop_xiaoyi():
    tts = TTSConfig(provider="pool")
    zh = [v for v in tts.pool_voices() if v.lang == "zh"]
    assert {v.voice for v in zh if v.gender == "female"} == ZH_FEMALE
    assert {v.voice for v in zh if v.gender == "male"} == ZH_MALE
    assert not any("Xiaoyi" in v.voice for v in tts.pool_voices())
    for name in ("azure", "espeak", "polly"):
        assert not any("Xiaoyi" in v for v in tts.voice_map(name, "zh").values())
    assert tts.voice_map("azure", "zh")["female_2"] == "zh-CN-XiaochenNeural"
    assert tts.voice_map("azure", "es")["female_2"] == "es-MX-RenataNeural"  # Spanish as before


def test_pool_casts_all_five_mandarin_women_never_xiaoyi_no_shared_voice(zh_script):
    tts = TTSConfig(provider="pool")
    seen: set[str] = set()
    for i in range(1, 201):
        lesson = _zh_lesson(zh_script, i)
        cast = cast_for(lesson, tts, available={"polly", "azure", "elevenlabs"})
        voices = [cast[r].voice for r in ROLES]
        assert len(set(voices)) == len(ROLES)  # no two roles share a voice
        assert {cast["female_1"].voice, cast["female_2"].voice} <= ZH_FEMALE
        assert {cast["male_1"].voice, cast["male_2"].voice} <= ZH_MALE
        assert cast_for(lesson, tts, available={"polly", "azure"}) == cast  # same every time
        seen |= {cast["female_1"].voice, cast["female_2"].voice}
    assert seen == ZH_FEMALE


def test_polly_falls_back_to_neural_for_voices_without_the_engine():
    import io

    from corvo.tts import PollyProvider

    class NotSupported(Exception):
        pass

    class FakePolly:
        exceptions = type("E", (), {"EngineNotSupportedException": NotSupported})
        calls: list = []

        def synthesize_speech(self, **kw):
            self.calls.append(kw["Engine"])
            if kw["Engine"] == "generative":
                raise NotSupported()
            return {"AudioStream": io.BytesIO(b"\x00\x00")}

    provider = PollyProvider.__new__(PollyProvider)
    provider.engine, provider.client = "generative", FakePolly()
    provider.synthesize("你好", "Zhiyu", "zh", 1.0)
    assert provider.client.calls == ["generative", "neural"]


def test_polly_falls_back_to_neural_on_the_validation_error_it_really_sends():
    """What Polly actually raised for Zhiyu + generative in the web intake (2026-10-26):
    a ValidationException, not EngineNotSupportedException."""
    import io

    ClientError = pytest.importorskip("botocore.exceptions").ClientError

    from corvo.tts import PollyProvider

    def refused(code: str, msg: str) -> Exception:
        return ClientError({"Error": {"Code": code, "Message": msg}}, "SynthesizeSpeech")

    class FakePolly:
        calls: list = []

        def synthesize_speech(self, **kw):
            self.calls.append(kw["Engine"])
            if kw["Engine"] == "generative":
                raise refused(
                    "ValidationException",
                    "This voice does not support the selected engine: generative",
                )
            return {"AudioStream": io.BytesIO(b"\x00\x00")}

    provider = PollyProvider.__new__(PollyProvider)
    provider.engine, provider.client = "generative", FakePolly()
    provider.synthesize("你好", "Zhiyu", "zh", 1.0)
    assert provider.client.calls == ["generative", "neural"]

    class OtherError(FakePolly):
        calls: list = []

        def synthesize_speech(self, **kw):
            self.calls.append(kw["Engine"])
            raise refused("ValidationException", "Text too long")

    provider.client = OtherError()
    with pytest.raises(ClientError):
        provider.synthesize("你好", "Zhiyu", "zh", 1.0)
    assert provider.client.calls == ["generative"]  # other errors aren't retried


def test_pdf_has_pinyin_ruby_and_the_bundled_font(zh_script, tmp_path):
    from corvo.pdf import FONTS, _data, render_pdf

    data = json.loads(_data(zh_script))
    assert data["dialog"][0]["ruby"][:2] == [["你", "nǐ"], ["好", "hǎo"]]
    assert data["new_words"][0]["form"] == "kāfēi" and data["word_note"] == "Pinyin"
    assert [d["mode"] for d in data["substitution"]][0] == "measure_word"
    assert (FONTS / "NotoSansSC-Regular.otf").is_file()
    pdf = render_pdf(zh_script, tmp_path / "lesson.pdf").read_bytes()
    assert pdf.startswith(b"%PDF") and b"NotoSansSC" in pdf


@pytest.mark.skipif(not shutil.which("espeak-ng"), reason="needs espeak-ng")
def test_render_chinese_fixture_end_to_end_offline(zh_script, tmp_path):
    """Hand-written zh lesson -> MP3, PDF, Anki deck with espeak (no network, no keys)."""
    from corvo.render import render_lesson

    tts = TTSConfig(
        provider="pool",
        cache_dir=tmp_path / "cache",
        narrators=["espeak:en-us"],
        pool=[
            PoolVoice(provider="espeak", voice="cmn+f3", lang="zh", gender="female"),
            PoolVoice(provider="espeak", voice="cmn+m3", lang="zh", gender="male"),
        ],
    )
    cfg = Config(out_dir=tmp_path / "out", tts=tts)
    result = render_lesson(zh_script, cfg)
    meta = json.loads(result.files["meta.json"].read_text())
    assert meta["lang"] == "zh" and meta["voices"]["male_1"] == "espeak:cmn+m3"
    assert set(meta["syllables_per_s"]) == {"male_1", "female_1"}
    assert result.files["lesson.mp3"].stat().st_size > 100_000
    assert result.files["lesson.pdf"].read_bytes().startswith(b"%PDF")
    with zipfile.ZipFile(result.files["lesson.apkg"]) as z:
        assert "media" in z.namelist()
    assert "Measure words" in result.files["transcript.txt"].read_text()
