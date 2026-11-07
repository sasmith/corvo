"""Mandarin Chinese code hooks: the jieba tokenizer, the Han script, pinyin, HSK.

The data (word lists, voices, prompts, defaults) is in data/langs/zh.json.

Words come from jieba, with punctuation attached to the word before it, so a line
is its words joined with no spaces. One syllable per character. Pinyin is written
by the generator for every dialog line and new word; for ruby (pinyin over each
character, in the PDF) it is aligned to the characters, falling back to pypinyin
where it doesn't fit.

The classes are mixins: `get_language` puts the ones a pack names in front of
`Language`, so `self` is the language.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from functools import cache

# CJK ideographs: Extension A, URO, compatibility, Extensions B and on.
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003134f]")
_PUNCT = (
    "，。？！、；：“”‘’（）《》〈〉「」『』【】…—～·"  # Chinese, full width
    "?!.,;:\"'()[]-~¿¡«»"
)
_STRIP = re.compile("[" + re.escape(_PUNCT) + "]")
_OPENING = set("“‘（《〈「『【(\"'[")
_CLOSING = "”’）》〉」』】)\"']"
_SENTENCE = re.compile(r"[^。？！…?!]+[。？！…?!]+[”’」』）)]*|[^。？！…?!]+$")


def is_han(ch: str) -> bool:
    return bool(_HAN.fullmatch(ch))


def han_count(text: str) -> int:
    return len(_HAN.findall(text))


def _is_punct(tok: str) -> bool:
    return all(c in _PUNCT or c.isspace() for c in tok)


@cache
def _jieba():
    import jieba

    jieba.setLogLevel(logging.WARNING)
    return jieba


# -- tokenizer ---------------------------------------------------------------------


class Jieba:
    """Words from jieba, punctuation attached to the word before (an opening mark to
    the word after); a line is its words joined with nothing between."""

    def words(self, text: str) -> list[str]:
        out: list[str] = []
        prefix = ""
        for tok in _jieba().lcut(text):
            if _is_punct(tok):
                if out and not (tok[0] in _OPENING and tok[0] not in _CLOSING):
                    out[-1] += tok
                else:
                    prefix += tok
            else:
                out.append(prefix + tok)
                prefix = ""
        if prefix:
            if out:
                out[-1] += prefix
            else:
                out.append(prefix)
        return out

    def join(self, words: list[str]) -> str:
        return "".join(words)

    def word_offsets(self, text: str) -> list[int]:
        offsets, at = [], 0
        for w in self.words(text):  # type: ignore[attr-defined]
            offsets.append(at)
            at += len(w)
        return offsets

    def unknown_words(self, tokens: set[str], known: set[str]) -> list[str]:
        # jieba joins words into larger tokens (一杯, 我要, 大杯), so a token whose
        # characters all appear in known words counts as known.
        chars = {c for w in known for c in w}
        return sorted(t for t in tokens - known if not all(c in chars for c in t))


# -- script ------------------------------------------------------------------------


class Han:
    """Chinese characters: full-width punctuation, matching without spaces, no
    characters in English fields, and Noto Sans SC in the PDF."""

    # Latin text keeps Typst's default serif; characters it lacks come from Noto Sans SC.
    pdf_fonts = ["Libertinus Serif", "Noto Sans SC"]
    # Chinese text itself (and its pinyin) is all Noto Sans SC, full-width punctuation included.
    pdf_target_fonts = ["Noto Sans SC"]

    def strip_punct(self, text: str) -> str:
        return " ".join(_STRIP.sub("", text).split())

    def _bare(self, text: str) -> str:
        return "".join(self.strip_punct(text).split()).lower()

    def contains(self, text: str, phrase: str) -> bool:
        needle = self._bare(phrase)
        return needle != "" and needle in self._bare(text)

    def has_word(self, forms: list[str | None], text: str) -> bool:
        return any(f and self.contains(text, f) for f in forms)

    def mentions(self, forms: list[str | None], text: str) -> bool:
        return self.has_word(forms, text)

    def ends_sentence(self, word: str) -> bool:
        return word.rstrip(_CLOSING).endswith(("。", "？", "！", "…", "?", "!"))

    def ends_phrase(self, word: str) -> bool:
        return word.rstrip(_CLOSING).endswith(("，", "、", "；", "：", ",", ";"))

    def split_sentences(self, text: str) -> list[str]:
        return [m.group(0).strip() for m in _SENTENCE.finditer(text) if m.group(0).strip()]

    def non_english(self, text: str) -> bool:
        return bool(_HAN.search(text))

    def native_term(self, term: str) -> bool:
        # Names in English text are pinyin, which the English narrator reads well enough;
        # only characters need a Chinese voice.
        return bool(_HAN.search(term))


# -- pinyin ------------------------------------------------------------------------


def _letters(pinyin: str) -> list[tuple[str, int]]:
    """Each letter of `pinyin` without its tone mark (ü -> v), with its index."""
    out = []
    for i, ch in enumerate(pinyin):
        d = unicodedata.normalize("NFD", ch.lower())
        base = "v" if d[0] == "u" and "\u0308" in d else d[0]
        if "a" <= base <= "z":
            out.append((base, i))
    return out


@cache
def _readings(ch: str) -> tuple[str, ...]:
    """Every toneless reading pypinyin knows for a character (ü as v)."""
    from pypinyin import Style, pinyin

    found = {r.replace("ü", "v") for r in pinyin(ch, heteronym=True, style=Style.NORMAL)[0]}
    if ch == "儿":
        found.add("r")  # erhua, written as a bare r: yìdiǎnr
    return tuple(sorted(found, key=len, reverse=True))


def align_pinyin(text: str, pinyin: str) -> list[str] | None:
    """The syllable of `pinyin` for each Chinese character of `text`, or None if the
    pinyin doesn't spell those characters (wrong syllable, missing, or extra)."""
    hans = [c for c in text if is_han(c)]
    pinyin = unicodedata.normalize("NFC", pinyin)
    letters = _letters(pinyin)
    stream = "".join(b for b, _ in letters)
    # back[i][end] = start: char i spans stream[start:end] on some full path.
    back: list[dict[int, int]] = []
    reach = {0}
    for ch in hans:
        nxt: dict[int, int] = {}
        for start in sorted(reach):
            for r in _readings(ch):
                if stream.startswith(r, start):
                    nxt.setdefault(start + len(r), start)
        if not nxt:
            return None
        back.append(nxt)
        reach = set(nxt)
    if len(stream) not in reach:
        return None
    spans = []
    end = len(stream)
    for step in reversed(back):
        start = step[end]
        spans.append((start, end))
        end = start
    spans.reverse()
    return [pinyin[letters[a][1] : letters[b - 1][1] + 1].lower() for a, b in spans]


def pinyin_of(text: str) -> list[str]:
    """pypinyin's reading of each Chinese character in `text` (tone marks, with the
    tone changes of 一 and 不)."""
    from pypinyin import Style, lazy_pinyin

    out: list[str] = []
    for run in re.findall(_HAN.pattern + "+", text):
        got = lazy_pinyin(run, style=Style.TONE, tone_sandhi=True)
        out += got if len(got) == len(run) else [""] * len(run)
    return out


def ruby(text: str, pinyin: str = "") -> list[tuple[str, str]]:
    """`text` as (characters, reading) pieces: each Chinese character with its
    syllable, and runs of anything else with "". Readings come from `pinyin` when it
    lines up with the characters, else from pypinyin."""
    readings = (align_pinyin(text, pinyin) if pinyin else None) or pinyin_of(text)
    pieces: list[tuple[str, str]] = []
    k = 0
    for ch in text:
        if is_han(ch):
            pieces.append((ch, readings[k]))
            k += 1
        elif pieces and not pieces[-1][1] and not is_han(pieces[-1][0][-1]):
            pieces[-1] = (pieces[-1][0] + ch, "")
        else:
            pieces.append((ch, ""))
    return pieces


class Pinyin:
    """Pinyin with every dialog line and new word: checked against the characters,
    printed over them in the PDF (ruby), and the new words' form column."""

    has_pinyin = True
    pdf_word_note = "Pinyin"
    typed_reading_note = " (in characters; typed pinyin is matched automatically)"

    def ruby(self, text: str, pinyin: str = "") -> list[tuple[str, str]]:
        return ruby(text, pinyin)

    def reading_key(self, text: str) -> str:
        """Toneless pypinyin of the characters, letters only."""
        from pypinyin import lazy_pinyin

        from . import fold_accents

        return "".join(fold_accents(s) for s in lazy_pinyin(text) if s.strip() and s.isalnum())

    def typed_reading(self, answer: str) -> str:
        from . import fold_accents

        return re.sub(r"[^a-z]", "", fold_accents(answer.lower().replace("ü", "v")))

    def script_issues(self, script) -> list[tuple[str, str, str]]:
        issues = []
        for i, line in enumerate(script.dialog):
            if not (line.pinyin or "").strip():
                issues.append(("error", "missing_pinyin", f"dialog[{i}] has no pinyin"))
            elif align_pinyin(line.text, line.pinyin) is None:
                issues.append(
                    (
                        "warning",
                        "pinyin_mismatch",
                        f"dialog[{i}] pinyin {line.pinyin!r} doesn't spell {line.text!r}",
                    )
                )
        for w in script.new_words:
            if not (w.pinyin or "").strip():
                issues.append(("error", "missing_pinyin", f"new word {w.lemma!r} has no pinyin"))
            elif align_pinyin(w.lemma, w.pinyin) is None:
                issues.append(
                    (
                        "warning",
                        "pinyin_mismatch",
                        f"new word {w.lemma!r} pinyin {w.pinyin!r} doesn't spell it",
                    )
                )
        return issues


# -- level scale -------------------------------------------------------------------


def hsk_vocabulary_note(band: str) -> str:
    """At HSKn (n >= 2), assume the vocabulary of the levels below."""
    m = re.fullmatch(r"HSK(\d)", band)
    if not m or int(m.group(1)) < 2:
        return ""
    below = int(m.group(1)) - 1
    levels = "HSK 1" if below == 1 else f"HSK 1-{below}"
    return (
        f"Assume the learner knows the {levels} vocabulary, plus any known words listed "
        "below; other words count as new."
    )
