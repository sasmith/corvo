"""Measure how fast each dialog voice speaks, in syllables per second.

Native read speech runs about 7.8 syllables/s in Spanish and 5.2 in Mandarin
(Pellegrino, Coupé & Marsico 2011). Comparing rendered voices against that tells us
how far a lesson's "natural speed" dialog is from real speech. Syllable counting is
per language (langs/); languages without a counter get no rates.
"""

from __future__ import annotations

from collections.abc import Iterable

from .langs import get_language
from .langs.es import spanish_syllables
from .schema import Segment

__all__ = ["dialog_rates", "spanish_syllables"]


def dialog_rates(segments: Iterable[Segment], lang: str) -> dict[str, float]:
    """Syllables per second for each voice over the dialog lines in `segments`.

    Clips are trimmed of leading and trailing silence, so this is articulation rate:
    pauses between lines are excluded. Callers pick which lines (e.g. by chapter).
    """
    language = get_language(lang)
    syllables: dict[str, int] = {}
    seconds: dict[str, float] = {}
    for seg in segments:
        if seg.kind == "dialog":
            n = language.syllables(seg.text)
            if n is None:
                return {}
            syllables[seg.voice] = syllables.get(seg.voice, 0) + n
            seconds[seg.voice] = seconds.get(seg.voice, 0.0) + seg.duration_s
    return {v: round(syllables[v] / seconds[v], 2) for v in syllables}
