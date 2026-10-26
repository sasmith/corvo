"""Corvo's sonic identity: the stings that open and close every episode.

The audio is synthesized by scripts/make_stings.py and checked in under
data/stings/ (24 kHz mono 16-bit, the clip format, loudness-matched to speech), so
there's nothing to license. Each candidate has a rising `<name>-intro.wav` and a
falling `<name>-outro.wav`; `tick.wav` is the optional soft tick at section changes.
"""

from __future__ import annotations

import wave
from functools import cache
from importlib import resources
from pathlib import Path

CANDIDATES = ("kraa", "wings", "bell")
DEFAULT = "kraa"
TICK = "tick"


def asset(name: str) -> Path:
    """Path of a sting asset, e.g. 'kraa-intro' or 'tick'."""
    path = Path(str(resources.files("corvo.data") / "stings" / f"{name}.wav"))
    if not path.exists():
        raise FileNotFoundError(f"no sting {name!r} ({path})")
    return path


@cache
def duration(name: str) -> float:
    with wave.open(str(asset(name)), "rb") as w:
        return round(w.getnframes() / w.getframerate(), 3)


def intro(candidate: str) -> str:
    return f"{candidate}-intro"


def outro(candidate: str) -> str:
    return f"{candidate}-outro"
