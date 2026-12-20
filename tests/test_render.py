"""End-to-end rendering with the offline espeak provider."""

import json
import shutil
import subprocess
import zipfile

import pytest

from corvo.config import Config, TTSConfig
from corvo.feed import build_feed
from corvo.render import render_lesson

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("espeak-ng")),
    reason="needs ffmpeg and espeak-ng",
)


@pytest.mark.skipif(not shutil.which("ffprobe"), reason="needs ffprobe to read the MP3's chapters")
@pytest.mark.real_audio
def test_render_all_outputs(script, tmp_path):
    cfg = Config(out_dir=tmp_path / "out", tts=TTSConfig(cache_dir=tmp_path / "cache"))
    result = render_lesson(script, cfg, provider="espeak")
    rates = json.loads(result.files["meta.json"].read_text())["syllables_per_s"]
    assert set(rates) == {sp.voice_role for sp in script.speakers}
    assert all(2 < r < 15 for r in rates.values())
    # The final listen is re-synthesized faster, toward 7 syllables/s (espeak is ~4.3, so
    # it hits the 1.1 cap).
    meta = json.loads(result.files["meta.json"].read_text())
    final = meta["final_listen_syllables_per_s"]
    assert meta["tempo_method"] == "provider"
    last = [
        s for s in result.timeline.segments if s.chapter == "Listen again" and s.kind == "dialog"
    ]
    assert {(s.rate, s.tempo) for s in last} == {(1.1, 1.0)}
    assert all(final[v] > 1.04 * rates[v] for v in rates)

    mp3 = result.files["lesson.mp3"]
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_chapters", "-show_format", "-of", "json", str(mp3)],
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(probe.stdout)
    # "Grammar" is the spoken grammar note ([lesson] grammar_audio = before_drills).
    chapters = ["Introduction", "Listen", "Line by line", "Your turn", "Grammar", "Noun genders",
                "Swap a word", "Say it in Spanish", "Review", "Listen again"]  # fmt: skip
    assert [c.title for c in result.timeline.chapters] == chapters
    assert [c["tags"]["title"] for c in info["chapters"]] == chapters
    assert abs(float(info["format"]["duration"]) - result.timeline.duration_s) < 1.0

    assert result.files["lesson.pdf"].read_bytes().startswith(b"%PDF")
    with zipfile.ZipFile(result.files["lesson.apkg"]) as z:
        names = z.namelist()
    assert "media" in names and any(n.startswith("collection") for n in names)

    feed = build_feed(cfg.out_dir, tmp_path / "site", cfg.feed, "https://cdn.example/x")
    xml = feed.read_text()
    assert "es-0001.mp3" in xml and "<itunes:duration>" in xml
    assert (tmp_path / "site" / "es-0001.mp3").exists()


def test_second_render_uses_cache(script, tmp_path):
    cfg = Config(out_dir=tmp_path / "out", tts=TTSConfig(cache_dir=tmp_path / "cache"))
    render_lesson(script, cfg, provider="espeak", mp3=False, pdf=False, anki=False)
    clips = len(list((tmp_path / "cache" / "espeak").glob("*.wav")))
    render_lesson(script, cfg, provider="espeak", mp3=False, pdf=False, anki=False)
    assert len(list((tmp_path / "cache" / "espeak").glob("*.wav"))) == clips


def test_spanish_syllables():
    from corvo.speechrate import spanish_syllables

    cases = {
        "Buenos días": 4,  # bue-nos dí-as
        "¿Qué quieres?": 3,  # qué quie-res
        "Hoy muy bien": 3,
        "El país y la guía": 7,  # el pa-ís y la guí-a
        "pingüino": 3,
        "ahora leer": 5,  # a-ho-ra le-er
    }
    assert {text: spanish_syllables(text) for text in cases} == cases


def test_stretch_tempo_method_speeds_up_the_normal_clip(script, tmp_path):
    from corvo.config import LessonConfig

    cfg = Config(
        out_dir=tmp_path / "out",
        tts=TTSConfig(cache_dir=tmp_path / "cache"),
        lesson=LessonConfig(tempo_method="stretch"),
    )
    result = render_lesson(script, cfg, provider="espeak", mp3=False, pdf=False, anki=False)
    last = [
        s for s in result.timeline.segments if s.chapter == "Listen again" and s.kind == "dialog"
    ]
    assert {(s.rate, s.tempo) for s in last} == {(1.0, 1.1)}
    meta = json.loads(result.files["meta.json"].read_text())
    base, final = meta["syllables_per_s"], meta["final_listen_syllables_per_s"]
    assert all(abs(final[v] / base[v] - 1.1) < 0.03 for v in base)


def test_stings_are_mixed_in_at_their_times(tmp_path, script):
    """The WAV has the sting's samples at 0 and the first speech after the gap."""
    import wave

    from corvo import sting
    from corvo.audio import write_wav
    from corvo.config import LessonConfig
    from corvo.schema import Segment, Timeline
    from corvo.sequence import build_timeline
    from corvo.tts import SAMPLE_RATE

    t = build_timeline(script, LessonConfig())
    seg = t.segments[0]
    clip = tmp_path / "clip.wav"
    with wave.open(str(clip), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(SAMPLE_RATE)
        w.writeframes(b"\x01\x00" * SAMPLE_RATE)  # 1 s of a constant non-zero sample

    class OneClip:
        def clip(self, *args, **kwargs):
            return clip

    tl = Timeline(
        lesson_id=t.lesson_id,
        segments=[Segment(**{**seg.model_dump(), "duration_s": 1.0})],
        chapters=t.chapters[:1],
        duration_s=seg.start_s + 1.0,
        stings=t.stings[:1],
    )
    out = tmp_path / "out.wav"
    total = write_wav(tl, OneClip(), out)  # type: ignore[arg-type]
    assert abs(total - (seg.start_s + 1.0)) < 0.01
    with wave.open(str(out), "rb") as w:
        frames = w.readframes(w.getnframes())
    with wave.open(str(sting.asset("bell-intro")), "rb") as w:
        intro = w.readframes(w.getnframes())
    assert frames[: len(intro)] == intro
    at = round(seg.start_s * SAMPLE_RATE) * 2
    assert frames[len(intro) : at] == b"\x00" * (at - len(intro))  # the gap
    assert frames[at : at + 4] == b"\x01\x00\x01\x00"
