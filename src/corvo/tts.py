"""Text-to-speech providers and a content-addressed clip cache.

Every clip is normalized to 24 kHz mono 16-bit WAV with leading/trailing
silence trimmed, so pacing is controlled entirely by the sequencer.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import wave
from collections.abc import Sequence
from functools import cache
from pathlib import Path
from typing import Protocol
from xml.sax.saxutils import escape

import httpx
import imageio_ffmpeg
from pydantic import BaseModel

from .config import TTSConfig
from .langs import get_language
from .schema import NO_CONTEXT, SpeechContext
from .storage import Storage, download, upload

SAMPLE_RATE = 24_000
log = logging.getLogger("corvo")


@cache
def ffmpeg_exe() -> str:
    """System ffmpeg if installed, else the static binary bundled with imageio-ffmpeg."""
    return shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()


class TTSError(RuntimeError):
    pass


QUOTA, AUTH = "quota", "auth"


class ProviderUnavailable(TTSError):
    """The provider is out of credits or quota (`kind` QUOTA), or rejects its key or
    subscription (AUTH: 401/403, a disabled subscription): drop it for this run (the
    voice pool recasts from the rest). Other errors still fail the lesson."""

    def __init__(self, provider: str, reason: str, kind: str = QUOTA) -> None:
        super().__init__(f"{provider} unavailable: {reason}")
        self.provider = provider
        self.reason = reason
        self.kind = kind


# ElevenLabs puts the cause in detail.status (docs: help center, "API - Error Code 400
# or 401"); quota_exceeded comes with a 401: "insufficient quota to complete the request".
ELEVENLABS_QUOTA = {"quota_exceeded"}
_sleep = time.sleep  # tests replace it


def elevenlabs_detail(r: httpx.Response) -> tuple[str, str]:
    """(detail.status, detail.message) of an ElevenLabs error response, or ("", text)."""
    try:
        detail = r.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, dict):
        status = detail.get("status") or detail.get("code") or ""
        return str(status), str(detail.get("message", ""))
    return "", (detail if isinstance(detail, str) else r.text)[:300]


# A run of text and the language to pronounce it in, e.g. ("Ana", "es-MX").
Run = tuple[str, str]
_PUNCT = ",.;:!?…"


def language_runs(text: str, lang: str, terms: Sequence[str], term_lang: str) -> list[Run]:
    """Split `text` into runs, with whole-word occurrences of `terms` in `term_lang`.

    >>> language_runs("The mechanic, Don Luis, greets her.", "en", ["Don Luis"], "es-MX")
    [('The mechanic, ', 'en'), ('Don Luis', 'es-MX'), (', greets her.', 'en')]
    """
    if not terms:
        return [(text, lang)]
    alternatives = "|".join(re.escape(t) for t in sorted(set(terms), key=len, reverse=True))
    parts = re.split(rf"(?<!\w)({alternatives})(?!\w)", text)
    runs = [(part, term_lang if i % 2 else lang) for i, part in enumerate(parts)]
    return [(t, lg) for t, lg in runs if t]


def terms_in(text: str, terms: Sequence[str]) -> list[str]:
    return [t for t in terms if re.search(rf"(?<!\w){re.escape(t)}(?!\w)", text)]


class TTSProvider(Protocol):
    name: str

    def synthesize(self, text: str, voice: str, lang: str, rate: float) -> bytes:
        """Return audio bytes in any format ffmpeg can read."""
        ...


def _pcm_to_wav(pcm: bytes, rate: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


ELEVENLABS_API = "https://api.elevenlabs.io"


def _require_env(var: str) -> str:
    value = os.environ.get(var)
    if not value:
        raise TTSError(f"Set {var} to use this TTS provider.")
    return value


# espeak-ng's voice for a language code, where they differ ("zh" is a different,
# MBROLA-based voice that usually isn't installed).
ESPEAK_LANGS = {"zh": "cmn"}


class EspeakProvider:
    """Offline and free, robotic. Good for testing pipeline and pacing."""

    name = "espeak"
    per_run_language = True

    def __init__(self) -> None:
        self.binary = shutil.which("espeak-ng") or shutil.which("espeak")
        if not self.binary:
            raise TTSError("espeak-ng not found (apt install espeak-ng / brew install espeak-ng)")

    def synthesize(self, text: str, voice: str, lang: str, rate: float) -> bytes:
        wpm = str(int(165 * rate))
        base = lang.split("-")[0]
        base = ESPEAK_LANGS.get(base, base)
        if not voice.startswith(base):
            voice = base  # e.g. the English narrator voice reading a Spanish name
        result = subprocess.run(
            [self.binary, "-v", voice, "-s", wpm, "--stdout", text],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0 or not result.stdout:
            raise TTSError(f"espeak failed: {result.stderr.decode(errors='replace')}")
        return result.stdout


class OpenAIProvider:
    name = "openai"
    url = "https://api.openai.com/v1/audio/speech"

    def __init__(self, model: str) -> None:
        self.model = model
        self.key = _require_env("OPENAI_API_KEY")

    def synthesize(self, text: str, voice: str, lang: str, rate: float) -> bytes:
        body: dict[str, object] = {
            "model": self.model,
            "voice": voice,
            "input": text,
            "speed": rate,
            "response_format": "wav",
        }
        if lang != "en":
            body["instructions"] = (
                f"Speak naturally and clearly as a native speaker of {lang}. "
                "Do not add anything to the text."
            )
        r = httpx.post(
            self.url, json=body, headers={"Authorization": f"Bearer {self.key}"}, timeout=60
        )
        if r.status_code != 200:
            raise TTSError(f"OpenAI TTS {r.status_code}: {r.text[:300]}")
        return r.content


class AzureProvider:
    name = "azure"

    def __init__(self, region: str) -> None:
        self.key = _require_env("AZURE_SPEECH_KEY")
        self.region = os.environ.get("AZURE_SPEECH_REGION", region)

    def synthesize(self, text: str, voice: str, lang: str, rate: float) -> bytes:
        locale = "-".join(voice.split("-")[:2])
        pct = f"{round((rate - 1.0) * 100):+d}%"
        ssml = (
            f'<speak version="1.0" xml:lang="{locale}">'
            f'<voice name="{voice}"><prosody rate="{pct}">{escape(text)}</prosody></voice>'
            "</speak>"
        )
        return self._post(ssml)

    def synthesize_runs(self, runs: list[Run], voice: str, rate: float, lang: str) -> bytes:
        """One request; foreign runs wrapped in <lang> (needs a Multilingual voice)."""
        locale = "-".join(voice.split("-")[:2])
        pct = f"{round((rate - 1.0) * 100):+d}%"
        body = "".join(
            escape(t) if lg.split("-")[0] == locale.split("-")[0]
            else f'<lang xml:lang="{lg}">{escape(t)}</lang>'
            for t, lg in runs
        )  # fmt: skip
        ssml = (
            f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" '
            f'xmlns:mstts="https://www.w3.org/2001/mstts" xml:lang="{locale}">'
            f'<voice name="{voice}"><prosody rate="{pct}">{body}</prosody></voice></speak>'
        )
        return self._post(ssml)

    def synthesize_in_locale(self, text: str, voice: str, rate: float) -> bytes:
        """`text` explicitly in the voice's locale (xml:lang on <speak> and <lang>), for a
        short word a voice might otherwise read as English ("doctor")."""
        locale = "-".join(voice.split("-")[:2])
        pct = f"{round((rate - 1.0) * 100):+d}%"
        ssml = (
            f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" '
            f'xml:lang="{locale}"><voice name="{voice}"><lang xml:lang="{locale}">'
            f'<prosody rate="{pct}">{escape(text)}</prosody></lang></voice></speak>'
        )
        return self._post(ssml)

    TRIES = 3

    def _post(self, ssml: str) -> bytes:
        # 429: "You exceeded the quota or rate of requests allowed for your resource"
        # (REST API docs). Rate limits and autoscaling clear in seconds, so retry a
        # little; still 429 means the quota (e.g. F0's monthly characters) is used up.
        attempt = 1
        while True:
            r = httpx.post(
                f"https://{self.region}.tts.speech.microsoft.com/cognitiveservices/v1",
                content=ssml.encode(),
                headers={
                    "Ocp-Apim-Subscription-Key": self.key,
                    "Content-Type": "application/ssml+xml",
                    "X-Microsoft-OutputFormat": "riff-24khz-16bit-mono-pcm",
                    "User-Agent": "corvo",
                },
                timeout=60,
            )
            if r.status_code != 429 or attempt >= self.TRIES:
                break
            try:
                wait = float(r.headers.get("Retry-After", ""))
            except ValueError:
                wait = 2.0 * attempt
            _sleep(min(max(wait, 0.5), 10.0))
            attempt += 1
        if r.status_code == 429:
            raise ProviderUnavailable(
                self.name, f"Azure TTS 429 after {self.TRIES} tries (quota): {r.text[:200]}"
            )
        if r.status_code == 403 and "quota" in r.text.lower():
            # Azure API Management's "Out of call volume quota" form.
            raise ProviderUnavailable(self.name, f"Azure TTS 403: {r.text[:200]}")
        if r.status_code in (401, 403):
            # A rejected key, a key for another region, or a disabled subscription:
            # every later request fails the same way (es-0027 failed on a 401).
            raise ProviderUnavailable(
                self.name, f"Azure TTS {r.status_code}: {r.text[:200]}".rstrip(": "), AUTH
            )
        if r.status_code != 200:
            raise TTSError(f"Azure TTS {r.status_code}: {r.text[:300]}")
        return r.content


class ElevenLabsAlignment(BaseModel):
    characters: list[str]
    character_start_times_seconds: list[float]


class ElevenLabsTimedAudio(BaseModel):
    audio_base64: str
    alignment: ElevenLabsAlignment


class ElevenLabsModel(BaseModel):
    """What an ElevenLabs model can do, where Corvo has to work around it."""

    supports_speed: bool = True  # voice_settings.speed; v4 accepts it and ignores it
    native_pace: float = 1.0  # its pace at speed 1.0, relative to multilingual_v2's
    audio_tags: bool = False  # "[Mexican accent]" steers delivery; older models say it aloud
    credits_per_char: float = 1.0  # turbo and flash models bill half


def elevenlabs_model(model: str) -> ElevenLabsModel:
    """Measured 2026-10-27 (A/B in ~/.hermes/cache/scratch/eleven-v4-ab): v4 and v4 turbo
    return 200 for any speed and sound the same; at 1.0 they talk ~0.9x as fast as
    multilingual_v2; v4 turbo bills half the characters."""
    half = 0.5 if ("turbo" in model or "flash" in model) else 1.0
    if model.startswith("eleven_v4"):
        return ElevenLabsModel(
            supports_speed=False, native_pace=0.9, audio_tags=True, credits_per_char=half
        )
    return ElevenLabsModel(credits_per_char=half)


def time_stretch(wav: bytes, tempo: float) -> bytes:
    """`wav` played `tempo` times as fast, same pitch (ffmpeg atempo), as 24 kHz mono WAV."""
    result = subprocess.run(
        [ffmpeg_exe(), "-loglevel", "error", "-i", "-", "-af", f"atempo={tempo:.4f}",
         "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1", "-"],
        input=wav,
        capture_output=True,
        check=True,
    )  # fmt: skip
    return _pcm_to_wav(result.stdout)


class ElevenLabsProvider:
    """ElevenLabs. Uses neighboring text as context (`previous_text`/`next_text`) and
    can return per-character timing, so build-up fragments are cut from the full line.

    Models without a speed setting (Eleven v4) are asked for their own pace and the
    clip is time-stretched to `rate` (tempo = rate / the model's native pace). Models
    that take audio tags get the language's accent tag (`accent_tags`) before the text.
    `voice_settings` are per voice id (e.g. stability)."""

    name = "elevenlabs"
    uses_context = True

    def __init__(
        self,
        model: str,
        accent_tags: dict[str, str] | None = None,
        voice_settings: dict[str, dict[str, float]] | None = None,
        native_pace: float | None = None,
    ) -> None:
        self.model = model
        self.info = elevenlabs_model(model)
        if native_pace:
            self.info = self.info.model_copy(update={"native_pace": native_pace})
        self.supports_speed = self.info.supports_speed
        self.accent_tags = accent_tags or {}
        self.voice_settings = voice_settings or {}
        self.key = _require_env("ELEVENLABS_API_KEY")

    def tag(self, lang: str) -> str:
        """The accent tag and a space put before the text, or ''."""
        tag = self.accent_tags.get(lang.split("-")[0], "") if self.info.audio_tags else ""
        return f"{tag} " if tag else ""

    def tempo(self, rate: float) -> float:
        """How much the returned clip is sped up afterward (1.0: not at all)."""
        if self.supports_speed:
            return 1.0
        return round(min(2.0, max(0.5, rate / self.info.native_pace)), 3)

    def key_extra(self, voice: str, lang: str) -> dict[str, object]:
        """Request details beyond text/voice/model/rate that change the audio (cache key)."""
        out: dict[str, object] = {}
        if self.tag(lang):
            out["tag"] = self.tag(lang).strip()
        if self.voice_settings.get(voice):
            out["settings"] = dict(sorted(self.voice_settings[voice].items()))
        if not self.supports_speed:
            out["pace"] = self.info.native_pace
        return out

    def billed_chars(self, text: str, lang: str) -> int:
        """Credits a request for `text` uses (the tag counts; turbo bills half)."""
        return round((len(self.tag(lang)) + len(text)) * self.info.credits_per_char)

    def _post(
        self, path: str, text: str, voice: str, lang: str, rate: float, context: SpeechContext
    ):
        settings: dict[str, float] = dict(self.voice_settings.get(voice, {}))
        if self.supports_speed:
            settings["speed"] = max(0.7, min(1.2, rate))
        body: dict[str, object] = {
            "text": self.tag(lang) + text,
            "model_id": self.model,
            "language_code": lang.split("-")[0],  # ignored by models without it
        }
        if settings:
            body["voice_settings"] = settings
        if context.previous:
            body["previous_text"] = context.previous
        if context.next:
            body["next_text"] = context.next
        r = httpx.post(
            f"{ELEVENLABS_API}{path}",
            params={"output_format": "pcm_24000"},
            json=body,
            headers={"xi-api-key": self.key},
            timeout=60,
        )
        if r.status_code != 200:
            status, message = elevenlabs_detail(r)
            if status in ELEVENLABS_QUOTA or r.status_code == 402:
                raise ProviderUnavailable(
                    self.name,
                    f"ElevenLabs {r.status_code} {status or 'payment required'}: {message[:200]}",
                )
            if r.status_code in (401, 403):  # invalid_api_key, a disabled account, ...
                raise ProviderUnavailable(
                    self.name, f"ElevenLabs {r.status_code} {status}: {message[:200]}", AUTH
                )
            raise TTSError(f"ElevenLabs TTS {r.status_code}: {r.text[:300]}")
        return r

    def _paced(self, wav: bytes, rate: float) -> bytes:
        tempo = self.tempo(rate)
        return wav if abs(tempo - 1.0) < 0.005 else time_stretch(wav, tempo)

    def synthesize(
        self, text: str, voice: str, lang: str, rate: float, context: SpeechContext = NO_CONTEXT
    ) -> bytes:
        r = self._post(f"/v1/text-to-speech/{voice}", text, voice, lang, rate, context)
        return self._paced(_pcm_to_wav(r.content), rate)

    def synthesize_aligned(
        self, text: str, voice: str, lang: str, rate: float
    ) -> tuple[bytes, list[float]]:
        """WAV of `text` (untrimmed) and the start time of each of its characters."""
        r = self._post(
            f"/v1/text-to-speech/{voice}/with-timestamps", text, voice, lang, rate, NO_CONTEXT
        )
        timed = ElevenLabsTimedAudio.model_validate(r.json())
        skip = len(self.tag(lang))  # the tag's characters come back first, nearly silent
        if "".join(timed.alignment.characters)[skip:] != text:
            raise TTSError(f"ElevenLabs alignment doesn't match the text: {text!r}")
        wav = self._paced(_pcm_to_wav(base64.b64decode(timed.audio_base64)), rate)
        tempo = self.tempo(rate)
        starts = timed.alignment.character_start_times_seconds[skip:]
        return wav, [round(t / tempo, 4) for t in starts]


KOKORO_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
KOKORO_LANGS = {"en": "en-us", "es": "es", "fr": "fr-fr", "it": "it", "pt": "pt-br"}


class KokoroProvider:
    """Open-weights neural TTS that runs locally (pip install 'corvo[kokoro]')."""

    name = "kokoro"
    per_run_language = True

    def __init__(self, model_dir: Path) -> None:
        model_dir = Path(os.path.expanduser(str(model_dir)))
        model, voices = model_dir / "kokoro-v1.0.onnx", model_dir / "voices-v1.0.bin"
        if not (model.exists() and voices.exists()):
            raise TTSError(
                f"Kokoro model files not found in {model_dir}. Download them with:\n"
                f"  mkdir -p {model_dir} && cd {model_dir} && "
                f"curl -LO {KOKORO_URL}/kokoro-v1.0.onnx -LO {KOKORO_URL}/voices-v1.0.bin"
            )
        try:
            from kokoro_onnx import Kokoro
        except ImportError:
            raise TTSError("Install the kokoro extra: uv sync --extra kokoro") from None
        self.model = "kokoro-v1.0"
        self.kokoro = Kokoro(str(model), str(voices))

    def synthesize(self, text: str, voice: str, lang: str, rate: float) -> bytes:
        import numpy as np

        samples, sr = self.kokoro.create(
            text, voice=voice, speed=rate, lang=KOKORO_LANGS[lang.split("-")[0]]
        )
        pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()
        return _pcm_to_wav(pcm, sr)


# AWS errors for credentials Polly won't take (bad, expired, missing, not allowed).
AWS_AUTH_ERRORS = {
    "UnrecognizedClientException", "InvalidSignatureException", "AccessDeniedException",
    "AccessDenied", "ExpiredTokenException", "ExpiredToken", "InvalidClientTokenId",
    "SignatureDoesNotMatch", "UnauthorizedOperation", "NoCredentialsError",
    "TokenRetrievalError", "UnauthorizedSSOTokenError",
}  # fmt: skip


def aws_auth_error(e: Exception) -> bool:
    """`e` says the AWS credentials were refused or missing (not a bad request)."""
    if type(e).__name__ in AWS_AUTH_ERRORS:
        return True
    code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
    return code in AWS_AUTH_ERRORS


def _engine_unsupported(e: Exception) -> bool:
    """Polly refused the engine for this voice (not some other error)."""
    if type(e).__name__ == "EngineNotSupportedException":
        return True
    code = getattr(e, "response", {}).get("Error", {}).get("Code", type(e).__name__)
    return code in ("ValidationException", "EngineNotSupportedException") and (
        "engine" in str(e).lower()
    )


class PollyProvider:
    """Amazon Polly. Credentials from the usual AWS environment/profile (needs boto3)."""

    name = "polly"

    def __init__(self, engine: str, region: str) -> None:
        try:
            import boto3
        except ImportError:
            raise TTSError("Polly needs boto3: uv sync --extra aws") from None
        self.engine = engine
        self.model = f"polly-{engine}"
        self.client = boto3.client("polly", region_name=region)

    def _speak(self, body: str, voice: str, rate: float, ssml: bool) -> bytes:
        if rate != 1.0:
            body = f'<prosody rate="{round(rate * 100)}%">{body}</prosody>'
            ssml = True
        request = dict(
            Text=f"<speak>{body}</speak>" if ssml else body,
            TextType="ssml" if ssml else "text",
            VoiceId=voice,
            # Polly's PCM tops out at 16 kHz; MP3 goes to 24 kHz. normalize_audio decodes it.
            OutputFormat="mp3",
            SampleRate=str(SAMPLE_RATE),
        )
        try:
            r = self._call(Engine=self.engine, **request)
        except ProviderUnavailable:
            raise
        except Exception as e:
            # Not every voice has every engine (Zhiyu, the Mandarin voice, has no
            # generative one); neural is the next best. Polly says so either with
            # EngineNotSupportedException or with a ValidationException ("This voice
            # does not support the selected engine").
            unsupported = getattr(
                getattr(self.client, "exceptions", None), "EngineNotSupportedException", ()
            )
            if self.engine == "neural" or not (
                isinstance(e, unsupported) or _engine_unsupported(e)
            ):
                raise
            r = self._call(Engine="neural", **request)
        return r["AudioStream"].read()

    def _call(self, **request):
        try:
            return self.client.synthesize_speech(**request)
        except Exception as e:
            if aws_auth_error(e):
                reason = f"Polly {type(e).__name__}: {e}"[:300]
                raise ProviderUnavailable(self.name, reason, AUTH) from e
            raise

    def synthesize(self, text: str, voice: str, lang: str, rate: float) -> bytes:
        return self._speak(escape(text), voice, rate, ssml=False)

    def synthesize_runs(self, runs: list[Run], voice: str, rate: float, lang: str) -> bytes:
        body = "".join(
            escape(t) if lg == lang else f'<lang xml:lang="{lg}">{escape(t)}</lang>'
            for t, lg in runs
        )
        return self._speak(body, voice, rate, ssml=True)


def make_provider(cfg: TTSConfig, name: str | None = None) -> TTSProvider:
    name = name or cfg.provider
    if name == "espeak":
        return EspeakProvider()
    if name == "openai":
        return OpenAIProvider(cfg.openai_model)
    if name == "azure":
        return AzureProvider(cfg.azure_region)
    if name == "elevenlabs":
        return ElevenLabsProvider(
            cfg.elevenlabs_model,
            accent_tags=cfg.elevenlabs_accent_tags,
            voice_settings=cfg.voice_settings("elevenlabs"),
            native_pace=cfg.elevenlabs_native_pace,
        )
    if name == "kokoro":
        return KokoroProvider(cfg.kokoro_dir)
    if name == "polly":
        return PollyProvider(cfg.polly_engine, cfg.polly_region)
    raise TTSError(f"Unknown TTS provider {name!r}")


def wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / w.getframerate()


_TRIM = (
    "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.03,"
    "areverse,"
    "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05,"
    "areverse"
)


def normalize_audio(raw: bytes, out: Path) -> None:
    """Decode anything ffmpeg reads -> trimmed 24 kHz mono s16 WAV."""
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
        f.write(raw)
        src = f.name
    try:
        result = subprocess.run(
            [
                ffmpeg_exe(), "-y", "-loglevel", "error", "-i", src,
                "-af", _TRIM, "-ar", str(SAMPLE_RATE), "-ac", "1", "-sample_fmt", "s16",
                str(out),
            ],
            capture_output=True,
            check=False,
        )  # fmt: skip
        if result.returncode != 0:
            raise TTSError(f"ffmpeg normalize failed: {result.stderr.decode(errors='replace')}")
    finally:
        os.unlink(src)


class VoiceRef(BaseModel):
    """A concrete voice: which provider, and that provider's voice id."""

    provider: str
    voice: str
    # A voice reused for a second speaker of the same gender (the pool has only one,
    # voices.cast_for) is pitch-shifted by this factor so the two speakers sound apart.
    # Not in str(): reactions and weights belong to the underlying voice.
    pitch: float = 1.0

    def __str__(self) -> str:
        return f"{self.provider}:{self.voice}"


def pitch_shift(src: Path, out: Path, factor: float) -> None:
    """`src` with its pitch times `factor`, same length (resample + atempo back)."""
    subprocess.run(
        [ffmpeg_exe(), "-y", "-loglevel", "error", "-i", str(src), "-af",
         f"asetrate={SAMPLE_RATE * factor:.0f},aresample={SAMPLE_RATE},atempo={1 / factor:.5f}",
         "-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le", str(out)],
        check=True,
    )  # fmt: skip


class ClipCache:
    """Synthesizes clips on demand, keyed by a hash of everything that affects audio.

    `cast` maps each voice role (narrator, female_1, ...) to a provider and voice, so
    one lesson can mix providers. Providers are created on first use.
    """

    def __init__(
        self,
        cfg: TTSConfig,
        cast: dict[str, VoiceRef],
        remote: Storage | None = None,
        down: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        self.cfg = cfg
        self.cast = cast
        # Providers known to be down this run (no new requests; cached clips still play),
        # and the ones that turned out to be, for render to record.
        self.down = set(down)
        self.failed: dict[str, ProviderUnavailable] = {}
        self.remote = remote  # shared durable copy (e.g. S3), under tts/<provider>/<file>
        self._providers: dict[str, TTSProvider] = {}
        self.synthesized = 0
        self.hits = 0
        self.characters: dict[str, int] = {}  # sent to each provider, for the cost log
        self._homograph_failed = False  # Azure failed once: the rest use the cast voices
        self._plain: dict[str, VoiceRef] = {}  # unshifted twins of pitch-shifted roles

    def _bill(self, provider: TTSProvider, text: str, lang: str = "") -> None:
        billed = getattr(provider, "billed_chars", None)
        n = billed(text, lang) if billed else len(text)
        self.characters[provider.name] = self.characters.get(provider.name, 0) + n

    def _remote_key(self, path: Path) -> str:
        return "tts/" + path.relative_to(Path(self.cfg.cache_dir)).as_posix()

    def _fetch(self, *paths: Path) -> bool:
        """Fill missing local cache files from the remote store; True if all are present."""
        for path in paths:
            if not path.exists() and not (
                self.remote and download(self.remote, self._remote_key(path), path)
            ):
                return False
        return True

    def _store(self, *paths: Path) -> None:
        if self.remote:
            for path in paths:
                upload(self.remote, path, self._remote_key(path))

    def voice_ref(self, role: str) -> VoiceRef:
        if role in self._plain:
            return self._plain[role]
        try:
            return self.cast[role]
        except KeyError:
            raise TTSError(f"No voice cast for role {role!r}") from None

    def provider_for(self, role: str) -> TTSProvider:
        name = self.voice_ref(role).provider
        if name not in self._providers:
            self._providers[name] = make_provider(self.cfg, name)
        return self._providers[name]

    def voice_for(self, role: str) -> str:
        return self.voice_ref(role).voice

    def key(
        self,
        role: str,
        lang: str,
        text: str,
        rate: float,
        terms: Sequence[str],
        term_lang: str,
        context: SpeechContext = NO_CONTEXT,
    ) -> str:
        provider = self.provider_for(role)
        # Context only changes audio for providers that use it, so it's left out of
        # everyone else's key and their cached clips stay valid.
        ctx = context.model_dump(exclude_defaults=True) if _uses_context(provider) else {}
        # Model options that change the audio (ElevenLabs accent tag, voice settings,
        # time-stretch pace). Empty for everyone else, so their keys don't move.
        key_extra = getattr(provider, "key_extra", None)
        extra = key_extra(self.voice_for(role), lang) if key_extra else {}
        payload = json.dumps(
            {
                "provider": provider.name,
                "model": getattr(provider, "model", None),
                "voice": self.voice_for(role),
                "lang": lang,
                "rate": round(rate, 3),
                "text": text,
                **({"terms": sorted(terms), "term_lang": term_lang} if terms else {}),
                **({"context": ctx} if ctx else {}),
                **({"options": extra} if extra else {}),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode()).hexdigest()[:24]

    def clip(
        self,
        role: str,
        lang: str,
        text: str,
        rate: float = 1.0,
        terms: Sequence[str] = (),
        term_lang: str = "",
        tempo: float = 1.0,
        context: SpeechContext = NO_CONTEXT,
    ) -> Path:
        """Synthesize `text`; whole-word `terms` inside it are pronounced in `term_lang`.

        Providers with in-request language switching (Azure) get one request.
        Providers that take a language per call (Kokoro, espeak) synthesize each run
        in the same voice and the runs are spliced. Others ignore `terms`.
        `tempo` speeds the synthesized clip up afterward, keeping pitch. `context`
        (see SpeechContext) is used only by providers that support it.
        """
        if tempo != 1.0:
            base = self.clip(role, lang, text, rate, terms, term_lang, context=context)
            fast = base.with_name(f"{base.stem}-x{tempo:.2f}.wav")
            if not self._fetch(fast):
                tmp = fast.with_suffix(".tmp.wav")
                subprocess.run(
                    [ffmpeg_exe(), "-y", "-loglevel", "error", "-i", str(base),
                     "-af", f"atempo={tempo:.2f}", str(tmp)],
                    check=True,
                )  # fmt: skip
                tmp.replace(fast)
                self._store(fast)
            return fast
        ref = self.voice_ref(role)
        if ref.pitch != 1.0:
            # A reused voice (cast_for): synthesize as the plain voice, then shift it.
            plain = f"{role}~plain"  # kept out of self.cast, which render writes to meta
            self._plain[plain] = VoiceRef(provider=ref.provider, voice=ref.voice)
            base = self.clip(plain, lang, text, rate, terms, term_lang, context=context)
            shifted = base.with_name(f"{base.stem}-p{ref.pitch:.2f}.wav")
            if not self._fetch(shifted):
                tmp = shifted.with_suffix(".tmp.wav")
                pitch_shift(base, tmp, ref.pitch)
                tmp.replace(shifted)
                self._store(shifted)
            return shifted
        if not terms and not context.slice_of:
            routed = self._homograph_clip(role, lang, text, rate)
            if routed is not None:
                return routed
        provider = self.provider_for(role)
        runs = language_runs(text, lang, terms, term_lang)
        if len(runs) == 1 or not (
            hasattr(provider, "synthesize_runs") or getattr(provider, "per_run_language", False)
        ):
            terms = ()
        folder = Path(self.cfg.cache_dir) / provider.name
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{self.key(role, lang, text, rate, terms, term_lang, context)}.wav"
        if self._fetch(path):
            self.hits += 1
            return path
        tmp = path.with_suffix(".tmp.wav")
        if context.slice_of and hasattr(provider, "synthesize_aligned"):
            normalize_audio(self._cut_from_line(role, lang, rate, context, folder), tmp)
        elif _uses_context(provider):
            voice = self.voice_for(role)
            self._bill(provider, text, lang)
            normalize_audio(provider.synthesize(text, voice, lang, rate, context), tmp)
        elif not terms:
            self._bill(provider, text, lang)
            normalize_audio(provider.synthesize(text, self.voice_for(role), lang, rate), tmp)
        elif hasattr(provider, "synthesize_runs"):
            self._bill(provider, text, lang)
            normalize_audio(provider.synthesize_runs(runs, self.voice_for(role), rate, lang), tmp)
        else:
            # Each run is synthesized on its own (and cached); a comma or period at
            # a join becomes a short pause, otherwise the pieces nearly touch.
            spoken = [(t.strip().strip(_PUNCT).strip(), t, lg) for t, lg in runs]
            spoken = [r for r in spoken if r[0]]
            with wave.open(str(tmp), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(SAMPLE_RATE)
                for n, (_, raw_text, run_lang) in enumerate(spoken):
                    if n:
                        prev = spoken[n - 1][1].rstrip()
                        joint = prev[-1:] + raw_text.lstrip()[:1]
                        gap = 0.22 if set(joint) & set(_PUNCT) else 0.05
                        out.writeframes(b"\x00\x00" * round(gap * SAMPLE_RATE))
                    # Keep sentence-final punctuation on the last piece for intonation.
                    text_n = raw_text.strip().lstrip(_PUNCT).strip()
                    with wave.open(str(self.clip(role, run_lang, text_n, rate)), "rb") as w:
                        out.writeframes(w.readframes(w.getnframes()))
        tmp.replace(path)
        self.synthesized += 1
        self._store(path)
        return path

    def homograph_voice(self, role: str, lang: str, text: str) -> str | None:
        """The Azure voice that says `text` instead of the role's voice: a target-language
        clip of a word or two spelled like English ("doctor"), which the cast's
        multilingual voices tend to read as English. Same gender as the role."""
        if self._homograph_failed:
            return None
        voices = self.cfg.homograph_voices(lang)
        if not voices or not get_language(lang).is_short_homograph(text):
            return None
        gender = next((g for g in ("female", "male") if role.startswith(g)), None)
        return voices.get(gender) if gender else None

    def _homograph_clip(self, role: str, lang: str, text: str, rate: float) -> Path | None:
        voice = self.homograph_voice(role, lang, text)
        if voice is None:
            return None
        payload = json.dumps(
            {"provider": "azure", "voice": voice, "lang": lang, "rate": round(rate, 3),
             "text": text, "explicit_locale": True},
            sort_keys=True,
            ensure_ascii=False,
        )  # fmt: skip
        folder = Path(self.cfg.cache_dir) / "azure"
        path = folder / f"{hashlib.sha256(payload.encode()).hexdigest()[:24]}.wav"
        if self._fetch(path):
            self.hits += 1
            return path
        if "azure" in self.down:
            self._homograph_failed = True
            return None
        tmp = path.with_suffix(".tmp.wav")
        try:
            if "azure" not in self._providers:
                self._providers["azure"] = make_provider(self.cfg, "azure")
            provider = self._providers["azure"]
            raw = provider.synthesize_in_locale(text, voice, rate)  # type: ignore[attr-defined]
            self._bill(provider, text)
            folder.mkdir(parents=True, exist_ok=True)
            normalize_audio(raw, tmp)
        except (TTSError, httpx.HTTPError, OSError) as e:
            # Not worth failing a lesson over: the speaker's own voice says it instead.
            log.warning(
                "short homograph %r: Azure %s failed (%s); the speakers' own voices say "
                "short homographs for the rest of this lesson",
                text, voice, e,
            )  # fmt: skip
            self._homograph_failed = True
            if isinstance(e, ProviderUnavailable):  # Azure itself is down: render notes it
                self.failed[e.provider] = e
                self.down.add(e.provider)
            tmp.unlink(missing_ok=True)
            return None
        tmp.replace(path)
        self.synthesized += 1
        self._store(path)
        return path

    def _cut_from_line(
        self, role: str, lang: str, rate: float, context: SpeechContext, folder: Path
    ) -> bytes:
        """A build-up fragment: the tail of the full line from word `slice_from`, cut from
        one synthesis of the whole line so it keeps the line's intonation."""
        provider = self.provider_for(role)
        line = context.slice_of
        full = folder / f"{self.key(role, lang, line, rate, (), '')}-timed.wav"
        times = full.with_suffix(".json")
        if not self._fetch(full, times):
            self._bill(provider, line, lang)
            wav, starts = provider.synthesize_aligned(line, self.voice_for(role), lang, rate)
            times.write_text(json.dumps(starts), encoding="utf-8")
            full.write_bytes(wav)
            self.synthesized += 1
            self._store(full, times)
        starts = json.loads(times.read_text(encoding="utf-8"))
        offset = get_language(lang).word_offsets(line)[context.slice_from]
        at = max(0.0, starts[offset] - 0.03)  # a little lead-in so the onset isn't clipped
        result = subprocess.run(
            [ffmpeg_exe(), "-loglevel", "error", "-ss", f"{at:.3f}", "-i", str(full),
             "-f", "wav", "-"],
            capture_output=True,
            check=True,
        )  # fmt: skip
        return result.stdout

    def duration(
        self,
        role: str,
        lang: str,
        text: str,
        rate: float = 1.0,
        terms: Sequence[str] = (),
        term_lang: str = "",
        tempo: float = 1.0,
        context: SpeechContext = NO_CONTEXT,
    ) -> float:
        path = self.clip(role, lang, text, rate, terms, term_lang, tempo, context)
        return round(wav_duration(path), 3)


def _uses_context(provider: TTSProvider) -> bool:
    return getattr(provider, "uses_context", False)
