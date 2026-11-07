"""The code a language pack can name (pack.Hooks): one registry per kind.

Everything declarative about a language is in its pack (data/langs/<code>.json); a
hook is for what needs code. Tokenizers, scripts and romanizers are mixin classes
that `get_language` puts in front of `Language` (whose own methods are the
"spaces" tokenizer and "latin" script); syllable counters and level scales are
functions. A new hook is a class or function here plus its name in a registry.
"""

from __future__ import annotations

from collections.abc import Callable

from . import es, ja, zh


class Spaces:
    """Words are separated by spaces (Language's own methods)."""


class Latin:
    """Latin script: ¿ ¡ « », words matched whole, accents folded (Language's own
    methods); the PDF's default fonts."""

    pdf_fonts: list[str] | None = None
    pdf_target_fonts: list[str] | None = None


TOKENIZERS: dict[str, type] = {"spaces": Spaces, "jieba": zh.Jieba, "fugashi": ja.Fugashi}
SCRIPTS: dict[str, type] = {"latin": Latin, "han": zh.Han, "japanese": ja.Japanese}
ROMANIZERS: dict[str, type] = {"pinyin": zh.Pinyin, "furigana": ja.Furigana}
SYLLABLE_COUNTERS: dict[str, Callable[[str], int]] = {
    "spanish": es.spanish_syllables,
    "han": zh.han_count,  # one syllable per character
    "mora": ja.mora_count,  # Japanese: mora, from the tokenizer's readings
}
LEVEL_SCALES: dict[str, Callable[[str], str]] = {
    "hsk": zh.hsk_vocabulary_note,
    "jlpt": ja.jlpt_vocabulary_note,
}

# pack.Hooks field -> its registry.
REGISTRIES: dict[str, dict] = {
    "tokenizer": TOKENIZERS,
    "script": SCRIPTS,
    "syllables": SYLLABLE_COUNTERS,
    "romanizer": ROMANIZERS,
    "level_scale": LEVEL_SCALES,
}
