"""Speech to text for a learner's own recordings (recordings.py), with word timings.

Azure Speech **fast transcription** (the key in the deployment's secret, `[tts]
azure_region`): one synchronous request for the whole recording, words with offsets.
It works on the free (F0) resource, which gives 5 audio hours a month; past them
requests fail (no charge). If fast transcription is refused (`fallback`), the audio
goes in ≤ 55 s pieces, cut at the quietest moment, to the short-audio REST API, whose
`wordLevelTimestamps` gives the same word timings.

The audio is first made 16 kHz mono FLAC with ffmpeg (Voice Memos' m4a, mp3 or wav in;
lossless out, since wind noise is hard enough on recognition). `loudness()` reads the
same file as 100 ms frames in dBFS, for telling a quiet gap from an unclear one.
"""

from __future__ import annotations

import json
import logging
import math
import subprocess
import time
from array import array
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("corvo")

FAST_API_VERSION = "2024-11-15"
RATE = 16000
FRAME_S = 0.1  # loudness frames
SHORT_MAX_S = 55.0  # the short-audio API takes up to 60 s


class SpeechError(RuntimeError):
    pass


@dataclass
class Word:
    text: str
    start: float  # seconds into the recording
    end: float
    conf: float = 0.0  # its phrase's confidence (fast transcription gives no per-word one)


@dataclass
class Transcript:
    words: list[Word]
    duration_s: float
    locale: str
    api: str = "fast"  # or "short"
    requests: int = 1
    phrases: list[dict[str, Any]] = field(default_factory=list)  # text, start, end, conf

    def to_dict(self) -> dict[str, Any]:
        return {
            "locale": self.locale,
            "api": self.api,
            "requests": self.requests,
            "duration_s": round(self.duration_s, 2),
            "words": [
                [w.text, round(w.start, 2), round(w.end, 2), round(w.conf, 3)] for w in self.words
            ],
            "phrases": self.phrases,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Transcript:
        words = [Word(t, s, e, c) for t, s, e, c in d.get("words", [])]
        return cls(
            words, d.get("duration_s", 0.0), d.get("locale", ""), d.get("api", "fast"),
            d.get("requests", 1), d.get("phrases", []),
        )  # fmt: skip


def ffmpeg() -> str:
    from .tts import ffmpeg_exe

    return ffmpeg_exe()


def prepare_audio(src: Path, dst: Path) -> float:
    """Any audio ffmpeg reads → 16 kHz mono FLAC at `dst`; returns its length (s)."""
    r = subprocess.run(
        [ffmpeg(), "-y", "-loglevel", "error", "-i", str(src), "-vn", "-ac", "1",
         "-ar", str(RATE), "-sample_fmt", "s16", str(dst)],
        capture_output=True, check=False,
    )  # fmt: skip
    if r.returncode != 0 or not dst.exists():
        raise SpeechError(f"couldn't read that audio: {r.stderr.decode(errors='replace')[:300]}")
    return len(pcm(dst)) / RATE


def pcm(path: Path) -> array:
    """The file's samples as 16-bit mono at RATE."""
    r = subprocess.run(
        [ffmpeg(), "-loglevel", "error", "-i", str(path), "-f", "s16le", "-ac", "1",
         "-ar", str(RATE), "-"],
        capture_output=True, check=False,
    )  # fmt: skip
    if r.returncode != 0:
        raise SpeechError(f"ffmpeg decode failed: {r.stderr.decode(errors='replace')[:300]}")
    samples = array("h")
    samples.frombytes(r.stdout[: len(r.stdout) // 2 * 2])
    return samples


def loudness(samples: array, frame_s: float = FRAME_S) -> list[float]:
    """dBFS per frame (−100 for digital silence)."""
    n = int(RATE * frame_s)
    out = []
    for i in range(0, len(samples) - n + 1, n):
        chunk = samples[i : i + n]
        ms = sum(x * x for x in chunk) / n
        out.append(10 * math.log10(ms / (32768.0**2)) if ms > 0 else -100.0)
    return out


def _post(url: str, retries: int = 5, **kw: Any) -> Any:
    """POST with backoff on 429 (the resource's rate limit clears in seconds)."""
    import httpx

    for attempt in range(1, retries + 1):
        r = httpx.post(url, timeout=600, **kw)
        if r.status_code != 429 or attempt == retries:
            return r
        try:
            wait = float(r.headers.get("Retry-After", ""))
        except ValueError:
            wait = 2.0**attempt
        time.sleep(min(max(wait, 1.0), 30.0))
    raise AssertionError("unreachable")


def transcribe_fast(flac: Path, locale: str, region: str, key: str) -> Transcript:
    definition = {"locales": [locale], "profanityFilterMode": "None"}
    r = _post(
        f"https://{region}.api.cognitive.microsoft.com/speechtotext/transcriptions:transcribe",
        params={"api-version": FAST_API_VERSION},
        headers={"Ocp-Apim-Subscription-Key": key},
        files={"audio": ("recording.flac", flac.read_bytes(), "audio/flac")},
        data={"definition": json.dumps(definition)},
    )
    if r.status_code != 200:
        raise SpeechError(f"Azure fast transcription {r.status_code}: {r.text[:300]}")
    return parse_fast(r.json(), locale)


def parse_fast(data: dict[str, Any], locale: str) -> Transcript:
    words: list[Word] = []
    phrases = []
    for p in data.get("phrases") or []:
        conf = float(p.get("confidence") or 0.0)
        start = float(p.get("offsetMilliseconds") or 0) / 1000
        end = start + float(p.get("durationMilliseconds") or 0) / 1000
        phrases.append(
            {"text": p.get("text", ""), "start": round(start, 2), "end": round(end, 2),
             "conf": round(conf, 3)}
        )  # fmt: skip
        for w in p.get("words") or []:
            ws = float(w.get("offsetMilliseconds") or 0) / 1000
            we = ws + float(w.get("durationMilliseconds") or 0) / 1000
            words.append(Word(str(w.get("text", "")), ws, we, conf))
    words.sort(key=lambda w: w.start)
    duration = float(data.get("durationMilliseconds") or 0) / 1000
    return Transcript(words, duration, locale, "fast", 1, phrases)


def _cuts(level: list[float], total_s: float, max_s: float = SHORT_MAX_S) -> list[float]:
    """Cut points for ≤ max_s pieces, each at the quietest frame of its last 15 s."""
    cuts = [0.0]
    while total_s - cuts[-1] > max_s:
        lo = int((cuts[-1] + max_s - 15) / FRAME_S)
        hi = int((cuts[-1] + max_s) / FRAME_S)
        window = level[lo:hi] or [0.0]
        cuts.append((lo + min(range(len(window)), key=window.__getitem__)) * FRAME_S)
    return cuts + [total_s]


def transcribe_short(samples: array, locale: str, region: str, key: str) -> Transcript:
    """The short-audio REST API, a piece at a time."""
    import io
    import wave

    total = len(samples) / RATE
    cuts = _cuts(loudness(samples), total)
    url = (
        f"https://{region}.stt.speech.microsoft.com/speech/recognition/conversation/"
        "cognitiveservices/v1"
    )
    words: list[Word] = []
    phrases = []
    for a, b in zip(cuts, cuts[1:], strict=False):
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(samples[int(a * RATE) : int(b * RATE)].tobytes())
        r = _post(
            url,
            params={"language": locale, "format": "detailed", "wordLevelTimestamps": "true",
                    "profanity": "raw"},
            headers={"Ocp-Apim-Subscription-Key": key,
                     "Content-Type": "audio/wav; codecs=audio/pcm; samplerate=16000"},
            content=buf.getvalue(),
        )  # fmt: skip
        if r.status_code != 200:
            raise SpeechError(f"Azure short-audio STT {r.status_code}: {r.text[:300]}")
        data = r.json()
        if data.get("RecognitionStatus") != "Success":
            continue
        best = (data.get("NBest") or [{}])[0]
        conf = float(best.get("Confidence") or 0.0)
        start = a + float(data.get("Offset") or 0) / 1e7
        phrases.append(
            {"text": data.get("DisplayText", ""), "start": round(start, 2),
             "end": round(start + float(data.get("Duration") or 0) / 1e7, 2),
             "conf": round(conf, 3)}
        )  # fmt: skip
        for w in best.get("Words") or []:
            ws = a + float(w.get("Offset") or 0) / 1e7
            words.append(
                Word(str(w.get("Word", "")), ws, ws + float(w.get("Duration") or 0) / 1e7, conf)
            )
    return Transcript(words, total, locale, "short", len(cuts) - 1, phrases)


def transcribe(flac: Path, locale: str, region: str, key: str, *, samples: array | None = None,
               fallback: bool = True) -> Transcript:  # fmt: skip
    """Fast transcription; on a refusal other than a rate limit, the short-audio API."""
    try:
        t = transcribe_fast(flac, locale, region, key)
    except SpeechError as e:
        if not fallback or " 429" in str(e):
            raise
        log.warning("fast transcription refused (%s); using the short-audio API", e)
        t = transcribe_short(samples if samples is not None else pcm(flac), locale, region, key)
    if not t.duration_s:
        t.duration_s = len(samples) / RATE if samples is not None else t.duration_s
    return t


def words_json(words: list[Word]) -> str:
    return json.dumps([asdict(w) for w in words], ensure_ascii=False)
