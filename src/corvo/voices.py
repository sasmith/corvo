"""Choose which voice speaks each role in a lesson (the "cast").

Single-provider mode uses that provider's voice map. Pool mode picks each dialog
speaker from `tts.pool` plus `tts.extra_voices`, limited to providers you have
credentials for: the same lesson always gets the same cast, different lessons get
different voices, and two speakers in a lesson never share a voice (unless the pool has
only one voice of their gender: the second speaker then reuses it pitch-shifted). The
narrator is the first available entry of `tts.narrators`.
"""

from __future__ import annotations

import hashlib
import logging
import os
import random
import shutil
from functools import cache
from pathlib import Path

from pydantic import BaseModel

from .config import PoolVoice, TTSConfig
from .schema import LessonScript
from .tts import TTSError, VoiceRef

POOL = "pool"
log = logging.getLogger("corvo")
# Pitch for a second speaker who has to reuse the only pool voice of their gender.
REUSE_PITCH = {"female": 1.08, "male": 0.92}


@cache
def _aws_credentials() -> bool:
    try:
        import boto3
    except ImportError:
        return False
    return boto3.Session().get_credentials() is not None


API_KEYS = {
    "azure": "AZURE_SPEECH_KEY",
    "openai": "OPENAI_API_KEY",
    "elevenlabs": "ELEVENLABS_API_KEY",
}


DISABLED = "disabled (config)"  # tts.disabled_providers


def unavailable_reason(name: str, cfg: TTSConfig) -> str | None:
    """Why a provider can't be used here (turned off in config, credentials, binaries,
    model files), or None."""
    if cfg.disabled(name):
        return DISABLED
    if name == "espeak":
        found = shutil.which("espeak-ng") or shutil.which("espeak")
        return None if found else "espeak-ng not installed"
    if name == "kokoro":
        d = Path(os.path.expanduser(str(cfg.kokoro_dir)))
        if (d / "kokoro-v1.0.onnx").exists() and (d / "voices-v1.0.bin").exists():
            return None
        return f"model files not in {d}"
    if name == "polly":
        return None if _aws_credentials() else "no AWS credentials (or boto3 not installed)"
    if name not in API_KEYS:
        return "unknown provider"
    return None if os.environ.get(API_KEYS[name]) else f"{API_KEYS[name]} not set"


def pool_providers(cfg: TTSConfig) -> tuple[set[str], dict[str, str]]:
    """Providers the pool and narrator list mention: (usable, {skipped: reason})."""
    named = {v.provider for v in cfg.pool_voices()} | {n.split(":")[0] for n in cfg.narrators}
    reasons = {p: unavailable_reason(p, cfg) for p in sorted(named)}
    usable = {p for p, why in reasons.items() if why is None}
    return usable, {p: why for p, why in reasons.items() if why is not None}


def _roles(script: LessonScript) -> list[str]:
    return ["narrator"] + list(dict.fromkeys(s.voice_role for s in script.speakers))


def pool_gaps(cfg: TTSConfig, lang: str, usable: set[str]) -> set[str]:
    """What no lesson in `lang` could be cast with from `usable` providers: "narrator",
    "female es voice", "male es voice" (empty: every kind of role has a voice)."""
    gaps = set() if any(n.split(":")[0] in usable for n in cfg.narrators) else {"narrator"}
    for gender in ("female", "male"):
        if not any(
            v.provider in usable and v.lang == lang and v.gender == gender
            for v in cfg.pool_voices()
        ):
            gaps.add(f"{gender} {lang} voice")
    return gaps


def _weight(cfg: TTSConfig, v: PoolVoice) -> float:
    """A pool voice's casting weight for this course, bounded (reactions.clamp_weight)."""
    from .reactions import clamp_weight

    w = cfg.voice_weights.get(f"{v.provider}:{v.voice}")
    return 1.0 if w is None else clamp_weight(w)


def cast_for(
    script: LessonScript,
    cfg: TTSConfig,
    provider: str | None = None,
    available: set[str] | None = None,
) -> dict[str, VoiceRef]:
    name = provider or cfg.provider
    if name != POOL:
        voices = cfg.voice_map(name, script.lang)
        missing = [r for r in _roles(script) if r not in voices]
        if missing:
            raise TTSError(f"No {name} voice for {missing}; set [tts.voices.{name}]")
        return {role: VoiceRef(provider=name, voice=voices[role]) for role in _roles(script)}

    usable = available if available is not None else pool_providers(cfg)[0]
    usable = {p for p in usable if not cfg.disabled(p)}  # whatever the caller passed
    excluded = set(cfg.exclude_voices)
    narrators = [n for n in cfg.narrators if n.split(":")[0] in usable]
    # An excluded narrator is skipped unless it's the only one left.
    narrator = next(
        (n for n in narrators if n not in excluded), narrators[0] if narrators else None
    )
    if narrator is None:
        raise TTSError(f"No narrator available from {cfg.narrators}")
    prov, voice = narrator.split(":", 1)
    cast = {"narrator": VoiceRef(provider=prov, voice=voice)}

    seed = int(hashlib.sha256(script.id.encode()).hexdigest()[:16], 16)
    rng = random.Random(seed)
    taken: list[PoolVoice] = []
    for role in _roles(script)[1:]:
        gender = "female" if role.startswith("female") else "male"
        options = [
            v
            for v in cfg.pool_voices()
            if v.provider in usable and v.lang == script.lang and v.gender == gender
            and v not in taken
        ]  # fmt: skip
        if not options and (same := [v for v in taken if v.gender == gender]):
            # Two speakers of a gender the pool has only one voice for (ja male without
            # Azure): the second reuses it, pitch-shifted, rather than fail at render
            # after the text was paid for.
            log.warning("%s: one %s %s voice for two speakers; %s reuses %s:%s, "
                        "pitch x%.2f", script.id, gender, script.lang, role,
                        same[0].provider, same[0].voice, REUSE_PITCH[gender])  # fmt: skip
            cast[role] = VoiceRef(
                provider=same[0].provider, voice=same[0].voice, pitch=REUSE_PITCH[gender]
            )
            continue
        if excluded:
            # The course's excluded voices (feedback, settings) are left out, unless that
            # would leave the role with no voice at all.
            kept = [v for v in options if f"{v.provider}:{v.voice}" not in excluded]
            options = kept or options
        if not options:
            raise TTSError(
                f"No available {gender} {script.lang} voice in the pool for {role} "
                f"(usable providers: {sorted(usable) or 'none'})"
            )
        weights = [_weight(cfg, v) for v in options]
        if all(w == 1.0 for w in weights):
            pick = rng.choice(options)  # as before weights: the same casts for old lessons
        else:
            # The learner's 👍/👎 on voices (reactions.py): more or less often, never never.
            pick = rng.choices(options, weights=weights)[0]
        taken.append(pick)
        cast[role] = VoiceRef(provider=pick.provider, voice=pick.voice)
    return cast


class ElevenLabsLanguage(BaseModel):
    # The API sends null for unknown accent or locale.
    language: str
    accent: str | None = None
    locale: str | None = None


class ElevenLabsVoice(BaseModel):
    voice_id: str
    name: str
    labels: dict[str, str | None] = {}
    verified_languages: list[ElevenLabsLanguage] = []

    def speaks(self, lang: str) -> ElevenLabsLanguage | None:
        return next((v for v in self.verified_languages if v.language == lang), None)


class ElevenLabsVoicePage(BaseModel):
    voices: list[ElevenLabsVoice]
    has_more: bool = False
    next_page_token: str | None = None


def elevenlabs_voices(lang: str) -> list[ElevenLabsVoice]:
    """Voices in your ElevenLabs account (including ones added from the library) that are
    verified for `lang`."""
    import httpx

    from . import tts

    key = tts._require_env("ELEVENLABS_API_KEY")
    found: list[ElevenLabsVoice] = []
    token: str | None = None
    while True:
        params = {"page_size": "100"} | ({"next_page_token": token} if token else {})
        r = httpx.get(
            f"{tts.ELEVENLABS_API}/v2/voices",
            params=params,
            headers={"xi-api-key": key},
            timeout=60,
        )
        if r.status_code != 200:
            raise TTSError(f"ElevenLabs voices {r.status_code}: {r.text[:300]}")
        page = ElevenLabsVoicePage.model_validate(r.json())
        found += [v for v in page.voices if v.speaks(lang)]
        if not page.has_more:
            return found
        token = page.next_page_token
