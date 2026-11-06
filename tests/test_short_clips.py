"""Short target-language clips ("doctor") are voiced in the target language, not English."""

import httpx

from corvo import tts
from corvo.config import LessonConfig
from corvo.langs import get_language
from corvo.schema import ReviewItem, SpeechContext
from corvo.sequence import build_timeline, short_clips
from corvo.tts import ElevenLabsProvider

SHORT_CLIP_CONTEXT = get_language("es").short_clip_context

COGNATES = ["doctor", "hotel", "hospital", "taxi", "chocolate", "normal"]


def _with_review(script, words):
    return script.model_copy(update={"review": [ReviewItem(prompt_en=w, answer=w) for w in words]})


CARRIER = LessonConfig(short_clip_carrier=True)


def test_the_carrier_is_off_by_default(script):
    # Alex found the carrier version odd; the default is the old behaviour.
    t = build_timeline(_with_review(script, COGNATES), LessonConfig())
    answers = [s for s in t.segments if s.kind == "drill_answer" and s.text in COGNATES]
    assert answers and all(not s.context.previous and not s.context.next for s in answers)


def test_lone_cognates_get_a_spanish_carrier_when_enabled(script):
    t = build_timeline(_with_review(script, COGNATES), CARRIER)
    answers = {s.text: s for s in t.segments if s.kind == "drill_answer" and s.text in COGNATES}
    assert set(answers) == set(COGNATES)
    prev, nxt = SHORT_CLIP_CONTEXT
    for seg in answers.values():
        assert (seg.context.previous, seg.context.next) == (prev, nxt), seg.text


def test_the_check_lists_short_clips_spelled_like_english(script):
    t = build_timeline(_with_review(script, [*COGNATES, "llanta"]), LessonConfig())
    found = {seg.text: english for seg, english in short_clips(t, "es")}
    for w in COGNATES:
        assert found[w] is True, w
    assert found["llanta"] is False
    # With the carrier on, every short clip is covered, homograph or not.
    t = build_timeline(_with_review(script, [*COGNATES, "llanta"]), CARRIER)
    assert all(seg.context.previous or seg.context.next for seg, _ in short_clips(t, "es"))


def test_existing_context_is_kept_and_long_clips_are_left_alone(script):
    t = build_timeline(script, CARRIER)
    cues = [s for s in t.segments if s.kind == "drill_cue" and s.lang == "es"]
    short = [s for s in cues if len(s.text.split()) <= 2]
    assert short
    for seg in short:  # the model sentence stays the previous text; the carrier follows
        assert seg.context.previous != SHORT_CLIP_CONTEXT[0]
        assert seg.context.next == SHORT_CLIP_CONTEXT[1]
    lines = [s for s in t.segments if s.kind in ("dialog", "shadow")]
    assert all(SHORT_CLIP_CONTEXT[0] not in (s.context.previous, s.context.next) for s in lines)
    frags = [s for s in t.segments if s.context.slice_of]
    assert frags and all(not s.context.previous and not s.context.next for s in frags)
    # Narration is English: no carrier.
    assert all(not s.context.previous for s in t.segments if s.voice == "narrator")


def test_chinese_has_no_carrier(script):
    assert get_language("zh").short_clip_context == ("", "")


def test_a_cognate_cue_is_the_plain_english_prompt(script):
    # No "doctor, in Spanish": Alex found it unneeded.
    t = build_timeline(_with_review(script, ["doctor"]), LessonConfig())
    i = next(i for i, s in enumerate(t.segments) if s.kind == "drill_answer" and s.text == "doctor")
    assert t.segments[i - 1].text == "doctor"


def test_elevenlabs_gets_the_carrier_as_previous_and_next_text(monkeypatch):
    sent = {}

    def post(url, **kw):
        sent.update(kw["json"])
        return httpx.Response(200, content=b"\x00\x00" * 10, request=httpx.Request("POST", url))

    monkeypatch.setenv("ELEVENLABS_API_KEY", "xi-test")
    monkeypatch.setattr(tts.httpx, "post", post)
    prev, nxt = SHORT_CLIP_CONTEXT
    ctx = SpeechContext(previous=prev, next=nxt)
    ElevenLabsProvider("eleven_multilingual_v2").synthesize("doctor", "v", "es", 1.0, ctx)
    assert sent["text"] == "doctor"
    assert (sent["previous_text"], sent["next_text"]) == (prev, nxt)


# -- Short homographs through Azure es-MX (Dalia/Jorge) --------------------------------


def _tone(seconds: float = 0.3) -> bytes:
    import math
    import struct

    n = round(tts.SAMPLE_RATE * seconds)
    pcm = b"".join(
        struct.pack("<h", round(8000 * math.sin(2 * math.pi * 220 * i / tts.SAMPLE_RATE)))
        for i in range(n)
    )
    return tts._pcm_to_wav(pcm)


class FakeVoice:
    """The cast's own provider (stands in for ElevenLabs)."""

    name = "fake"

    def __init__(self):
        self.said = []

    def synthesize(self, text, voice, lang, rate):
        self.said.append(text)
        return _tone()


def _cache(tmp_path, monkeypatch, status=200, **cfg):
    from corvo.config import TTSConfig
    from corvo.tts import ClipCache, VoiceRef

    sent = []

    def post(url, **kw):
        sent.append(kw["content"].decode())
        body = _tone() if status == 200 else b"boom"
        return httpx.Response(status, content=body, request=httpx.Request("POST", url))

    monkeypatch.setenv("AZURE_SPEECH_KEY", "az-test")
    monkeypatch.setattr(tts.httpx, "post", post)
    cast = {r: VoiceRef(provider="fake", voice=r) for r in ("narrator", "female_1", "male_1")}
    cache = ClipCache(TTSConfig(cache_dir=tmp_path, **cfg), cast)
    fake = cache._providers["fake"] = FakeVoice()
    return cache, fake, sent


def test_short_homographs_route_to_azure_by_gender(tmp_path, monkeypatch):
    cache, _, _ = _cache(tmp_path, monkeypatch)
    v = cache.homograph_voice
    assert v("male_1", "es", "doctor") == "es-MX-JorgeNeural"
    assert v("male_2", "es", "¿El hotel?") == "es-MX-JorgeNeural"
    assert v("female_1", "es", "Chocolate.") == "es-MX-DaliaNeural"
    assert v("female_1", "es", "llanta") is None  # not spelled like English
    assert v("female_1", "es", "el doctor está aquí") is None  # not short
    assert v("narrator", "es", "doctor") is None  # no gender to keep
    assert v("female_1", "zh", "doctor") is None  # zh has no homograph list


def test_the_routing_is_configurable_and_can_be_turned_off(tmp_path, monkeypatch):
    voices = {"male": "es-ES-AlvaroNeural", "female": "es-ES-ElviraNeural"}
    cache, _, _ = _cache(tmp_path / "a", monkeypatch, short_homograph_voice=voices)
    assert cache.homograph_voice("female_1", "es", "doctor") == "es-ES-ElviraNeural"
    off, _, _ = _cache(tmp_path / "b", monkeypatch, short_homograph_voice={})
    assert off.homograph_voice("female_1", "es", "doctor") is None


def test_a_short_homograph_is_synthesized_by_azure_in_es_mx(tmp_path, monkeypatch):
    cache, fake, sent = _cache(tmp_path, monkeypatch)
    path = cache.clip("male_1", "es", "doctor")
    assert path.parent.name == "azure" and path.exists()
    assert len(sent) == 1 and fake.said == []
    ssml = sent[0]
    assert '<voice name="es-MX-JorgeNeural">' in ssml
    assert 'xml:lang="es-MX"' in ssml and ">doctor<" in ssml
    assert cache.characters == {"azure": len("doctor")}
    # Cached: the duration pass and the MP3 pass don't call Azure twice.
    assert cache.clip("male_1", "es", "doctor") == path and len(sent) == 1
    # Everything else is the cast's voice.
    cache.clip("female_1", "es", "llanta")
    cache.clip("female_1", "es", "El doctor llega mañana por la tarde.")
    cache.clip("narrator", "en", "doctor")
    assert fake.said == ["llanta", "El doctor llega mañana por la tarde.", "doctor"]
    assert len(sent) == 1


def test_build_up_fragments_are_not_routed(tmp_path, monkeypatch):
    cache, _, sent = _cache(tmp_path, monkeypatch)
    assert cache._homograph_clip("male_1", "es", "doctor", 1.0) is not None
    sent.clear()
    frag = SpeechContext(slice_of="Necesito un doctor", slice_from=2)
    # Fragments are cut from the whole line by the cast's provider, never Azure.
    called = []
    monkeypatch.setattr(cache, "_cut_from_line", lambda *a: called.append(a) or _tone())
    cache._providers["fake"].synthesize_aligned = lambda *a: None
    cache.clip("male_1", "es", "doctor", context=frag)
    assert called and sent == []


def test_azure_failure_falls_back_to_the_speakers_voice(tmp_path, monkeypatch, caplog):
    cache, fake, sent = _cache(tmp_path, monkeypatch, status=500)
    with caplog.at_level("WARNING", logger="corvo"):
        path = cache.clip("female_1", "es", "hotel")
    assert path.parent.name == "fake" and fake.said == ["hotel"]
    assert "Azure es-MX-DaliaNeural failed" in caplog.text
    # Azure isn't retried for every clip of the lesson.
    cache.clip("male_1", "es", "doctor")
    assert len(sent) == 1 and fake.said == ["hotel", "doctor"]


def test_no_azure_key_falls_back_too(tmp_path, monkeypatch, caplog):
    cache, fake, _ = _cache(tmp_path, monkeypatch)
    monkeypatch.delenv("AZURE_SPEECH_KEY")
    with caplog.at_level("WARNING", logger="corvo"):
        cache.clip("male_1", "es", "taxi")
    assert fake.said == ["taxi"] and "AZURE_SPEECH_KEY" in caplog.text
