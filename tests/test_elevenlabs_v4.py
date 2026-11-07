"""Eleven v4 (turbo): no speed setting (Corvo time-stretches), an accent tag for Latin
American Spanish, per-voice settings, half-price billing, and the deployed pool."""

import base64
import io
import json
import tomllib
import wave
from pathlib import Path

import httpx
import pytest

from corvo import tts
from corvo.config import TTSConfig
from corvo.schema import SpeechContext
from corvo.tts import ClipCache, ElevenLabsProvider, VoiceRef, elevenlabs_model

ROOT = Path(__file__).resolve().parents[1]
SR = tts.SAMPLE_RATE
ERIC, SARAH, GEORGE = "cjVigY5qzO86Huf0OWal", "EXAVITQu4vr4xnSDxMaL", "JBFqnCBsd6RMkjVDRZzb"
TAGS = {"es": "[Mexican accent]"}


def _pcm(seconds: float) -> bytes:
    import math
    import struct

    n = round(SR * seconds)
    return b"".join(
        struct.pack("<h", round(8000 * math.sin(2 * math.pi * 220 * i / SR))) for i in range(n)
    )


def _seconds(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav)) as w:
        return w.getnframes() / w.getframerate()


@pytest.fixture
def sent(monkeypatch):
    """Requests ElevenLabs got; it answers with 1 s of audio (and timing for each character)."""
    out: list[dict] = []

    def post(url, **kw):
        out.append({"url": url, **kw["json"]})
        if url.endswith("/with-timestamps"):
            chars = list(kw["json"]["text"])
            body = {
                "audio_base64": base64.b64encode(_pcm(1.0)).decode(),
                "alignment": {
                    "characters": chars,
                    "character_start_times_seconds": [i * 0.02 for i in range(len(chars))],
                },
            }
            return httpx.Response(200, json=body, request=httpx.Request("POST", url))
        return httpx.Response(200, content=_pcm(1.0), request=httpx.Request("POST", url))

    monkeypatch.setenv("ELEVENLABS_API_KEY", "xi-test")
    monkeypatch.setattr(tts.httpx, "post", post)
    return out


def test_model_capabilities():
    v4t, v4, v2 = (
        elevenlabs_model(m) for m in ("eleven_v4_turbo", "eleven_v4", "eleven_multilingual_v2")
    )
    assert not v4t.supports_speed and not v4.supports_speed and v2.supports_speed
    assert v4t.native_pace == v4.native_pace == 0.9 and v2.native_pace == 1.0
    assert v4t.audio_tags and not v2.audio_tags
    assert (v4t.credits_per_char, v4.credits_per_char, v2.credits_per_char) == (0.5, 1.0, 1.0)


def test_v4_drops_speed_and_tags_spanish(sent):
    p = ElevenLabsProvider(
        "eleven_v4_turbo", accent_tags=TAGS, voice_settings={SARAH: {"stability": 0.7}}
    )
    ctx = SpeechContext(previous="Hola.", next="Adiós.")
    p.synthesize("Gracias, Lucía.", SARAH, "es", 0.9, ctx)
    body = sent[-1]
    assert body["text"] == "[Mexican accent] Gracias, Lucía."
    assert body["voice_settings"] == {"stability": 0.7}  # no speed: v4 ignores it
    assert body["language_code"] == "es" and body["model_id"] == "eleven_v4_turbo"
    # The tag only goes in the text: in previous_text it did nothing.
    assert (body["previous_text"], body["next_text"]) == ("Hola.", "Adiós.")
    # No settings for this voice -> no voice_settings at all; Mandarin gets no tag.
    p.synthesize("你好。", ERIC, "zh", 1.0)
    assert sent[-1]["text"] == "你好。" and "voice_settings" not in sent[-1]


def test_v2_keeps_its_speed_and_never_gets_a_tag(sent):
    p = ElevenLabsProvider("eleven_multilingual_v2", accent_tags=TAGS)
    p.synthesize("Gracias.", ERIC, "es", 0.9)
    assert sent[-1]["text"] == "Gracias."  # v2 would read the tag aloud
    assert sent[-1]["voice_settings"] == {"speed": 0.9}


@pytest.mark.parametrize(("rate", "seconds"), [(0.9, 1.0), (1.0, 0.9), (1.08, 0.833)])
def test_v4_is_time_stretched_to_the_rate(sent, rate, seconds):
    # v4 at its own pace is about Corvo's 0.9: build-up (0.9) is left alone, the
    # dialog (1.0) and final listen (up to 1.1) are sped up by rate / 0.9.
    wav = ElevenLabsProvider("eleven_v4_turbo").synthesize("Hola.", ERIC, "es", rate)
    assert _seconds(wav) == pytest.approx(seconds, abs=0.02)


def test_v4_alignment_skips_the_tag_and_follows_the_stretch(sent):
    p = ElevenLabsProvider("eleven_v4_turbo", accent_tags=TAGS)
    text = "Son las cinco."
    wav, starts = p.synthesize_aligned(text, ERIC, "es", 1.08)
    assert len(starts) == len(text)
    skip = len("[Mexican accent] ")
    assert starts[0] == pytest.approx(skip * 0.02 / 1.2, abs=1e-3)
    assert starts[5] == pytest.approx((skip + 5) * 0.02 / 1.2, abs=1e-3)
    assert _seconds(wav) == pytest.approx(1 / 1.2, abs=0.02)


def test_billed_characters(sent):
    turbo = ElevenLabsProvider("eleven_v4_turbo", accent_tags=TAGS)
    assert turbo.billed_chars("Gracias.", "es") == round((17 + 8) / 2)
    assert turbo.billed_chars("你好。", "zh") == 2
    assert (
        ElevenLabsProvider("eleven_multilingual_v2", accent_tags=TAGS).billed_chars(
            "Gracias.", "es"
        )
        == 8
    )


def _cache(tmp_path, model, **cfg):
    cast = {"male_1": VoiceRef(provider="elevenlabs", voice=ERIC)}
    return ClipCache(TTSConfig(cache_dir=tmp_path, elevenlabs_model=model, **cfg), cast)


def test_cache_keys(sent, tmp_path):
    # multilingual_v2 without voice settings: the same key as before this change, so
    # its cached clips stay valid.
    v2 = _cache(tmp_path, "eleven_multilingual_v2")
    legacy = json.dumps(
        {"provider": "elevenlabs", "model": "eleven_multilingual_v2", "voice": ERIC,
         "lang": "es", "rate": 1.0, "text": "Hola."},
        sort_keys=True, ensure_ascii=False,
    )  # fmt: skip
    import hashlib

    assert (
        v2.key("male_1", "es", "Hola.", 1.0, (), "")
        == hashlib.sha256(legacy.encode()).hexdigest()[:24]
    )
    # v4: the tag, voice settings and pace are part of the key.
    a = _cache(tmp_path, "eleven_v4_turbo").key("male_1", "es", "Hola.", 1.0, (), "")
    b = _cache(tmp_path, "eleven_v4_turbo", elevenlabs_accent_tags={}).key(
        "male_1", "es", "Hola.", 1.0, (), ""
    )
    assert len({a, b, v2.key("male_1", "es", "Hola.", 1.0, (), "")}) == 3


def test_clip_cache_bills_credits_and_uses_pool_settings(sent, tmp_path):
    from corvo.config import PoolVoice

    voice = PoolVoice(
        provider="elevenlabs", voice=ERIC, lang="es", gender="male", settings={"stability": 0.3}
    )
    cache = _cache(tmp_path, "eleven_v4_turbo", extra_voices=[voice])
    cache.clip("male_1", "es", "Son las cinco.")
    assert sent[-1]["voice_settings"] == {"stability": 0.3}
    assert sent[-1]["text"].startswith("[Mexican accent] ")
    assert cache.characters == {"elevenlabs": round((17 + 14) / 2)}


def test_build_up_fragment_is_cut_from_the_stretched_line(sent, tmp_path):
    cache = _cache(tmp_path, "eleven_v4_turbo")
    frag = SpeechContext(slice_of="Son las cinco y diez.", slice_from=2)
    path = cache.clip("male_1", "es", "cinco y diez.", rate=0.9, context=frag)
    assert path.exists() and sent[-1]["url"].endswith("/with-timestamps")


def test_deployed_pool_is_v4_turbo_without_george():
    data = tomllib.loads((ROOT / "infra" / "corvo.cloud.toml").read_text())
    cfg = TTSConfig.model_validate(data["tts"])
    assert cfg.elevenlabs_model == "eleven_v4_turbo"
    assert cfg.elevenlabs_accent_tags == TAGS
    pool = cfg.pool_voices()
    eleven = {v.voice: v for v in pool if v.provider == "elevenlabs" and v.lang == "es"}
    assert GEORGE not in eleven  # c/z like "th" on every model, even with the tag
    assert ERIC in eleven
    assert cfg.voice_settings("elevenlabs")[SARAH] == {"stability": 0.7}
    # Mandarin stays on Azure.
    assert not [v for v in cfg.pool_voices() if v.lang == "zh" and v.provider == "elevenlabs"]
    # Japanese has the three Eleven voices verified for it that passed its gates (George
    # among them: the c/z problem is Spanish's).
    ja = {v.voice for v in cfg.pool_voices() if v.lang == "ja" and v.provider == "elevenlabs"}
    assert GEORGE in ja and len(ja) == 3
