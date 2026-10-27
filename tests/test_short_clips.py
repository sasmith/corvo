"""Short target-language clips ("doctor") are voiced in the target language, not English."""

import httpx

from corvo import tts
from corvo.config import LessonConfig
from corvo.langs import get_language
from corvo.langs.es import SHORT_CLIP_CONTEXT
from corvo.schema import ReviewItem, SpeechContext
from corvo.sequence import build_timeline, short_clips
from corvo.tts import ElevenLabsProvider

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
