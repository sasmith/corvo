"""Deterministic grading of probe answers.

A target-language answer that matches an expected one up to accents, case,
punctuation, spacing and a small typo is correct without asking the model. For
Chinese, toneless pinyin typed for the expected characters also matches. Anything
else that isn't an obvious "don't know" goes to the model, which may know another
right answer (a dropped pronoun, a synonym). Meanings given in English, and replies
to questions, are always the model's call.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from ..langs import fold_accents, get_language

Verdict = Literal["correct", "partial", "wrong"]

_DONT_KNOW = {
    "",
    "?",
    "??",
    "idk",
    "i dont know",
    "i don't know",
    "dont know",
    "don't know",
    "no idea",
    "pass",
    "skip",
    "no se",
    "no sé",
    "不知道",
    "bu zhidao",
}
_CJK = re.compile(r"[\u3400-\u9fff]")


@dataclass
class Grade:
    verdict: Verdict
    how: str  # e.g. "exact", "1 typo", "pinyin", "don't know", "model"


def dont_know(answer: str) -> bool:
    text = " ".join(answer.lower().replace("’", "'").strip(" .!¡¿").split())
    return text in _DONT_KNOW


def normalize(lang: str, text: str) -> str:
    """Folded tokens: no accents, case, or punctuation. Chinese has no spaces."""
    lng = get_language(lang)
    tokens = [fold_accents(t) for t in lng.tokens(text)]
    return ("" if lng.has_pinyin else " ").join(tokens)


def _pinyin(text: str) -> str:
    from pypinyin import lazy_pinyin

    return "".join(fold_accents(s) for s in lazy_pinyin(text) if s.strip() and s.isalnum())


def _typed_pinyin(answer: str) -> str:
    return re.sub(r"[^a-z]", "", fold_accents(answer.lower().replace("ü", "v")))


def edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def typo_allowance(expected: str) -> int:
    return max(1, len(expected) // 10) if len(expected) >= 4 else 0


def grade_target(lang: str, answer: str, expected: list[str]) -> Grade | None:
    """Grade a target-language answer against the accepted ones; None means 'ask the model'."""
    if dont_know(answer):
        return Grade("wrong", "don't know")
    lng = get_language(lang)
    if lng.has_pinyin and not _CJK.search(answer):
        typed = _typed_pinyin(answer)
        for e in expected:
            want = _pinyin(e)
            if typed == want:
                return Grade("correct", "pinyin")
            if want and edit_distance(typed, want) <= typo_allowance(want):
                return Grade("correct", "pinyin, 1 typo")
        return None
    got = normalize(lang, answer)
    for e in expected:
        want = normalize(lang, e)
        if got == want:
            return Grade("correct", "exact")
        if lng.has_pinyin:
            continue  # one wrong character is a different word
        d = edit_distance(got, want)
        if d <= typo_allowance(want):
            return Grade("correct", f"{d} typo" + ("s" if d > 1 else ""))
    return None


def grade_open(answer: str) -> Grade | None:
    """English meanings and free replies: only 'don't know' is decided here."""
    return Grade("wrong", "don't know") if dont_know(answer) else None
