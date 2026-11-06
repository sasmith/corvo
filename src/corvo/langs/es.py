"""Spanish code hooks: the syllable counter. Everything else is data (data/langs/es.json)."""

from __future__ import annotations

import re
import unicodedata

STRONG = set("aeoáéóíú")  # accented i/u break a diphthong, so they count as strong
WEAK = set("iuü")


def spanish_syllables(text: str) -> int:
    """Canonical syllable count (word by word, no merging across word boundaries)."""
    total = 0
    for word in re.findall(r"[^\W\d_]+", unicodedata.normalize("NFC", text.lower())):
        word = re.sub(r"([qg])u([eéií])", r"\1\2", word)  # silent u in que/qui/gue/gui
        if word.endswith("y"):
            word = word[:-1] + "i"  # hoy, muy, y: final y is a vowel
        prev = ""
        for ch in word:
            if ch in STRONG or ch in WEAK:
                # A new syllable starts unless this vowel forms a diphthong with the last.
                if not prev or (prev in STRONG and ch in STRONG):
                    total += 1
                prev = ch
            else:
                prev = ""
    return total
