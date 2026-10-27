"""Mandarin Chinese, simplified characters (Mainland usage).

Words come from jieba, with punctuation attached to the word before it, so a line
is its words joined with no spaces. One syllable per character. Pinyin is written
by the generator for every dialog line and new word; for ruby (pinyin over each
character, in the PDF) it is aligned to the characters, falling back to pypinyin
where it doesn't fit.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from functools import cache

from . import Language, NounDrill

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

# Numerals and demonstratives come before a measure word; a measure-word cue that
# starts with one isn't a bare noun ("一杯咖啡" instead of "咖啡").
_COUNTING = set("一二两三四五六七八九十百千几这那哪每半")

# Words that lean on the next word: starting a build-up fragment right after one
# cuts it off ("我不喜欢" -> "喜欢", "一杯咖啡" -> "杯咖啡").
BOUND_WORDS = frozenset(
    {
        "不", "没", "别", "很", "太", "最", "更", "真", "都", "也", "就", "才", "还", "又", "再",
        "一", "两", "几", "这", "那", "哪", "每", "第",
        "在", "跟", "和", "给", "对", "从", "把", "被", "比", "离", "往", "向",
        "个", "本", "杯", "张", "件", "条", "只", "位", "家", "辆", "双", "块", "点", "次",
        "瓶", "碗", "种", "些",
    }
)  # fmt: skip

FUNCTION_WORDS = frozenset(
    """
    的 了 吗 呢 吧 啊 是 不 没 没有 很 也 都 在 有 和 我 你 您 他 她 它 我们 你们 他们 她们
    这 那 这个 那个 哪 个 什么 谁 好 一 二 两 三 四 五 六 七 八 九 十 百 就 还 要 会 能 想
    去 来 说 对
    """.split()
)

MEASURE_WORD_DRILL = NounDrill(
    mode="measure_word",
    spec_field="measure_word_drills",
    prompt_label="measure-word",
    chapter="Measure words",
    signpost="Now swap in a new noun. Say the new sentence, with the right measure word, "
    "before you hear it.",
    pdf_label="Measure words: give the measure word",
)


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


# -- pinyin ----------------------------------------------------------------------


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


# -- the language ----------------------------------------------------------------


class Chinese(Language):
    code = "zh"
    default_dialect = "zh-CN"
    noun_drill = MEASURE_WORD_DRILL
    # Mandarin read speech runs about 5.2 syllables/s (Pellegrino et al. 2011).
    native_syllables_per_s = 5.2
    final_listen_syllables_per_s = 4.7
    has_pinyin = True
    bound_words = BOUND_WORDS
    # A fragment doesn't start on a conjunction ("和咖啡", "还是茶").
    no_start_words = frozenset({"和", "跟", "或", "或者", "还是", "但是", "可是", "而且"})
    function_words = FUNCTION_WORDS

    def inside_number(self, words: list[str], i: int) -> bool:
        """Whether a cut before words[i] splits a number (jieba may cut "三十|二")."""
        if i <= 0 or i >= len(words):
            return False
        prev, cur = self.strip_punct(words[i - 1]), self.strip_punct(words[i])
        numeral = set("零一二两三四五六七八九十百千万")
        return bool(prev and cur) and set(prev) <= numeral and set(cur) <= numeral

    spec_defaults = {"dialect": "zh-CN", "gender_drills": 0, "measure_word_drills": 1}
    default_voices = {
        "espeak": {
            "narrator": "en-us",
            "female_1": "cmn+f3",
            "male_1": "cmn+m3",
            "female_2": "cmn+f4",
            "male_2": "cmn+m4",
        },
        "azure": {
            "narrator": "en-US-AndrewMultilingualNeural",
            "female_1": "zh-CN-XiaoxiaoNeural",
            "male_1": "zh-CN-YunxiNeural",
            "female_2": "zh-CN-XiaochenNeural",  # not Xiaoyi: hard to follow
            "male_2": "zh-CN-YunjianNeural",
        },
        # Polly has one Mandarin voice.
        "polly": {
            "narrator": "Ruth",
            "female_1": "Zhiyu",
            "male_1": "Zhiyu",
            "female_2": "Zhiyu",
            "male_2": "Zhiyu",
        },
        "kokoro": {},
    }

    prompt_new_words = (
        "- The new words: only words the learner is meeting for the first time. Give each "
        "in simplified characters as `lemma`, with its `pinyin`. Leave `form` empty: "
        "Chinese words don't inflect.\n"
    )
    prompt_text_extra = (
        "- The `pinyin` of every dialog line: tone marks on every syllable except neutral "
        'tones (xièxie, péngyou), syllables of one word written together ("Nǐ hǎo, wǒ jiào '
        'Wáng Lì."), capitals and punctuation as in English. Give 一 and 不 the tone they '
        "are said with (yí gè, bú shì, yìqǐ).\n"
    )
    prompt_drills = (
        "- Substitution drills. Each has a short model sentence taken from or close to the "
        "dialog, and cues in Chinese. Every answer is a full, natural sentence. Use a "
        "different model sentence for each drill. Two kinds:\n"
        '  - mode "measure_word" (measure-word practice): the model has one noun counted '
        'or pointed at with a number or 这/那/哪 and its measure word ("我想买一本书。"). '
        'Each cue is a BARE noun with no number, demonstrative or measure word ("咖啡", '
        'never "一杯咖啡"); the answer puts it into the MODEL sentence with the right '
        'measure word ("我想买一杯咖啡。"). Use 个 for at most a third of the cues and '
        "spread the rest over several others (本, 杯, 张, 件, 条, 只, 辆, 双, 把, 位, 瓶, 碗, "
        "家, 节), including some that are easy to get wrong when they fit the sentence "
        "naturally (一张桌子, 一条裤子, 一把椅子, 一辆车). Cue nouns may be any common, "
        "concrete nouns at the learner's level; they don't count toward the new-word budget.\n"
        '  - mode "progressive": each cue changes ONE element of the PREVIOUS answer (the '
        "first cue changes the model), so the sentence drifts step by step. Vary what "
        'changes: a verb (cue "喝" turns "我想买一杯咖啡。" into "我想喝一杯咖啡。"), a noun '
        '("茶" -> "我想喝一杯茶。"), a subject ("他" -> "他想喝一杯茶。"), a time word ("明天" '
        '-> "他明天想喝一杯茶。"), a modal verb, an adverb, a number. Keep the word order '
        "right (time and place before the verb) and every answer natural.\n"
    )
    prompt_english_only = (
        "- title, setting, translations, glosses, translation-group patterns and prompt_en "
        "are English only: an English narrator voice reads them aloud. No Chinese characters "
        'in them; write names in them in pinyin without tone marks ("Wang Li", "Xiao Chen"). '
        "The grammar_note is in English and may quote short Chinese examples.\n"
    )
    prompt_names = (
        '- Speaker `name`s are pinyin without tone marks ("Wang Li"); the dialog itself '
        "writes names in characters (王丽). Leave `foreign_terms` empty.\n"
        "- Simplified characters and Mainland usage only. Write numbers, times and prices "
        "in the dialog in characters (三点半, 二十块) so they are read correctly.\n"
    )
    review_checks = (
        "measure words, word order, aspect (了, 过, 着) and particles, register consistency "
        "(你 vs 您), simplified characters only, translation accuracy, the pinyin of every "
        "dialog line and new word (each syllable's tone; 一 and 不 with the tone they are "
        'said with; neutral tones unmarked), and level-appropriateness. In "progressive" '
        "substitution drills each cue changes the PREVIOUS answer (the first changes the "
        'model); check every step. In "measure_word" drills check every measure word. '
    )

    # -- words -------------------------------------------------------------------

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
        for w in self.words(text):
            offsets.append(at)
            at += len(w)
        return offsets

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

    # -- speech --------------------------------------------------------------------

    def syllables(self, text: str) -> int:
        return han_count(text)

    # -- checks ----------------------------------------------------------------------

    def non_english(self, text: str) -> bool:
        return bool(_HAN.search(text))

    def native_term(self, term: str) -> bool:
        # Names in English text are pinyin, which the English narrator reads well enough;
        # only characters need a Chinese voice.
        return bool(_HAN.search(term))

    def noun_cue_error(self, cue: str) -> tuple[str, str] | None:
        bare = self._bare(cue)
        if bare and bare[0] in _COUNTING:
            return (
                "measure_word_cue_not_bare",
                f"measure-word drill cue {cue!r} must be a bare noun, without a number, "
                "demonstrative or measure word",
            )
        return None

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

    def unknown_words(self, tokens: set[str], known: set[str]) -> list[str]:
        # jieba joins words into larger tokens (一杯, 我要, 大杯), so a token whose
        # characters all appear in known words counts as known.
        chars = {c for w in known for c in w}
        return sorted(t for t in tokens - known if not all(c in chars for c in t))

    def vocabulary_note(self, band: str) -> str:
        m = re.fullmatch(r"HSK(\d)", band)
        if not m or int(m.group(1)) < 2:
            return ""
        below = int(m.group(1)) - 1
        levels = "HSK 1" if below == 1 else f"HSK 1-{below}"
        return (
            f"Assume the learner knows the {levels} vocabulary, plus any known words listed "
            "below; other words count as new."
        )

    def course_toml_lesson(self) -> str:
        return "final_listen_syllables_per_s = 4.7   # native Mandarin is ~5.2 syllables/s\n"
