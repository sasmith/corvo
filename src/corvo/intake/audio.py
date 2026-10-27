"""Speaking probes aloud through the TTS layer, and playing the clip locally."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from ..config import Config
from ..tts import ClipCache, TTSError, VoiceRef
from ..voices import POOL, pool_providers

ROLE = "female_1"


def probe_voice(cfg: Config, provider: str | None = None) -> VoiceRef:
    """One native voice for the course's language: the provider's female_1, or in pool
    mode the first usable female (else male) pool voice."""
    name = provider or cfg.tts.provider
    if name != POOL:
        voices = cfg.tts.voice_map(name, cfg.lang)
        if ROLE not in voices:
            raise TTSError(f"No {name} voice for {ROLE}; set [tts.voices.{name}]")
        return VoiceRef(provider=name, voice=voices[ROLE])
    usable = pool_providers(cfg.tts)[0]
    options = [v for v in cfg.tts.pool_voices() if v.lang == cfg.lang and v.provider in usable]
    options.sort(key=lambda v: v.gender != "female")
    if not options:
        raise TTSError(f"No usable {cfg.lang} voice in the pool (providers: {sorted(usable)})")
    return VoiceRef(provider=options[0].provider, voice=options[0].voice)


def player() -> list[str] | None:
    """A command that plays a WAV file and exits, if one is installed."""
    for cmd in (
        ["afplay"],
        ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet"],
        ["aplay", "-q"],
    ):
        if shutil.which(cmd[0]):
            return cmd
    return None


class ProbeAudio:
    """Clips go to the local TTS cache only (not durable storage): nothing about the
    course is written before the proposal is accepted."""

    def __init__(self, cfg: Config, provider: str | None = None) -> None:
        self.voice = probe_voice(cfg, provider)
        self.cache = ClipCache(cfg.tts, {ROLE: self.voice}, remote=None)
        self.lang = cfg.lang
        self.command = player()
        if self.command is None:
            raise TTSError("no audio player found (afplay, ffplay, or aplay)")

    def clip(self, text: str) -> Path:
        return self.cache.clip(ROLE, self.lang, text, rate=0.9)

    def play(self, text: str) -> None:
        assert self.command is not None
        subprocess.run([*self.command, str(self.clip(text))], check=False)

    @property
    def characters(self) -> dict[str, int]:
        return self.cache.characters


class ClipAudio:
    """Probe clips for the web app (intake/web.py): an MP3 to send to the page. The
    TTS cache is shared with the lessons (`remote`, the S3 tts/ prefix), so a clip
    made once costs nothing again."""

    def __init__(self, cfg: Config, remote=None) -> None:
        self.voice = probe_voice(cfg)
        self.cache = ClipCache(cfg.tts, {ROLE: self.voice}, remote=remote)
        self.lang = cfg.lang

    def mp3(self, text: str) -> bytes:
        import tempfile

        from ..audio import clip_to_mp3

        wav = self.cache.clip(ROLE, self.lang, text, rate=0.9)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "probe.mp3"
            clip_to_mp3(wav, out, bitrate="64k")
            return out.read_bytes()

    @property
    def characters(self) -> dict[str, int]:
        return self.cache.characters
