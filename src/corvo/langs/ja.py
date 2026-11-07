"""Japanese code hooks: the fugashi tokenizer (bunsetsu), the Japanese script, furigana
and romaji, the mora counter, and JLPT levels.

The data (word lists, voices, prompts, defaults) is in data/langs/ja.json.

- **Words** are bunsetsu (phrases): a content word with the particles, auxiliaries,
  suffixes and punctuation that lean on it (私は | 東京に | 住んでいます。), from fugashi
  with the UniDic-lite dictionary (MeCab). A line is its phrases joined with nothing
  between, so a build-up fragment can only start at a phrase: never inside a word,
  never between a verb and its auxiliaries (住んで|います) or before a particle.
- **Readings**: the generator writes every dialog line and new word in Hepburn romaji
  (in the `pinyin` field, as for Chinese). Furigana (hiragana over the kanji, in the
  PDF) come from the tokenizer's readings, except where the romaji spells a kanji word
  another way (私 watashi, not the dictionary's watakushi; 三本 sanbon): there the
  romaji wins. The romaji line under each dialog line is the generator's.
- **Saying a new word alone**: before a line, a new word is said as the line reads it
  (`spoken_in_line`): a voice reads a bare 人 as ひと, so before アメリカ人 the word is
  sent in kana (じん), and introduced again before a line that reads it the other way.
- **Mora** are the syllable count (speech rate, pacing): every kana of the reading
  counts, except the small ゃゅょぁぃぅぇぉ, which join the kana before; っ, ん and the
  long mark ー count.
- **JLPT**: Jonathan Waller's N5-N1 vocabulary lists (data/jlpt/, CC BY) for the
  vocabulary note (as HSK is for Chinese) and `jlpt_level`.

The classes are mixins: `get_language` puts the ones a pack names in front of
`Language`, so `self` is the language.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import cache, lru_cache

# Kanji (CJK ideographs, plus 々 〆 ヶ, which behave like kanji in readings).
_KANJI = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003134f々〆ヶ]")
_KANA = re.compile(r"[\u3041-\u3096\u309d\u309e\u30a1-\u30fa\u30fc\u30fd\u30fe\uff66-\uff9f]")
_JAPANESE = re.compile(_KANJI.pattern[:-1] + _KANA.pattern[1:])
_PUNCT = (
    "。、！？「」『』（）【】〈〉《》〔〕…‥・〜～：；，．"  # Japanese, full width
    "?!.,;:\"'()[]-~¿¡«»“”‘’"
)
_STRIP = re.compile("[" + re.escape(_PUNCT) + "]")
_CLOSING = "」』）】〉》〕)\"'”’]"
_SENTENCE = re.compile(r"[^。？！…?!]+[。？！…?!]+[」』）)”’]*|[^。？！…?!]+$")
_SMALL = set("ゃゅょぁぃぅぇぉゎャュョァィゥェォヮ")


def has_kanji(text: str) -> bool:
    return bool(_KANJI.search(text))


def is_japanese(text: str) -> bool:
    """Whether `text` has any kana or kanji."""
    return bool(_JAPANESE.search(text))


def hiragana(text: str) -> str:
    """Katakana to hiragana (ー and everything else unchanged)."""
    return "".join(chr(ord(c) - 0x60) if "\u30a1" <= c <= "\u30f6" else c for c in text)


# -- the tokenizer -----------------------------------------------------------------------


@dataclass(frozen=True)
class Morph:
    """One MeCab token (UniDic): surface, part of speech, conjugation, readings."""

    surface: str
    start: int  # character offset in the text
    pos1: str  # 名詞, 動詞, 助詞, ...
    pos2: str
    pos3: str
    cform: str  # conjugated form (連用形-一般, ...)
    kana: str  # reading as written (katakana): トウキョウ
    pron: str  # as pronounced: トーキョー
    base: str  # dictionary form as written: 飲む for 飲み

    @property
    def is_punct(self) -> bool:
        return self.pos1 in ("補助記号", "記号", "空白") or all(
            c in _PUNCT or c.isspace() for c in self.surface
        )


@cache
def _tagger():
    import fugashi

    return fugashi.Tagger()  # UniDic-lite, the dictionary installed with it


def _field(f, name: str) -> str:
    v = getattr(f, name, None)
    return "" if v in (None, "*") else str(v)


@lru_cache(maxsize=8192)
def morphs(text: str) -> tuple[Morph, ...]:
    """The tokens of `text`, with their offsets."""
    out: list[Morph] = []
    at = 0
    for w in _tagger()(text):
        surface = w.surface
        start = text.find(surface, at)
        if start < 0:  # MeCab never changes the text, but be safe
            start = at
        at = start + len(surface)
        f = w.feature
        kana = _field(f, "kana")
        if not kana and _KANA.search(surface) and not has_kanji(surface):
            kana = surface
        out.append(
            Morph(
                surface,
                start,
                _field(f, "pos1"),
                _field(f, "pos2"),
                _field(f, "pos3"),
                _field(f, "cForm"),
                kana,
                _field(f, "pron") or kana,
                _field(f, "orthBase") or surface,
            )
        )
    return tuple(out)


# Formal nouns lean on the clause before them (泳ぐ|ことが -> 泳ぐことが).
FORMAL_NOUNS = frozenset("こと もの ところ ため とき はず つもり わけ まま ほう".split())
_SURU = frozenset(("する", "為る", "できる", "出来る"))


def _starts_phrase(m: Morph, prev: Morph | None) -> bool:
    """Whether morph `m` begins a new bunsetsu, after `prev`."""
    if prev is None:
        return True
    if prev.pos1 == "接頭辞" or (prev.pos1 == "補助記号" and "括弧開" in prev.pos2):
        return False  # お|茶, 「|はい
    if m.pos1 in ("助詞", "助動詞", "接尾辞"):
        return False
    if m.is_punct:
        return "括弧開" in m.pos2  # an opening bracket starts the next phrase
    if m.pos1 == "動詞" and m.pos2 == "非自立可能":
        if prev.pos1 == "助詞" and prev.pos2 == "接続助詞":
            return False  # 住んで|いる, 待って|ください, 行かなければ|なりません
        if prev.pos1 == "動詞" and prev.cform.startswith("連用形"):
            return False  # 食べ|始める
        if prev.pos1 == "名詞" and m.base in _SURU:
            return False  # 勉強|する
    if m.pos1 == "形容詞" and m.pos2 == "非自立可能":
        if prev.pos1 in ("動詞", "形容詞", "助動詞") or (
            prev.pos1 == "助詞" and prev.pos2 == "接続助詞"
        ):
            return False  # 食べたく|ない, 来て|ほしい
    if m.pos1 == "名詞":
        if m.surface in FORMAL_NOUNS and prev.pos1 in ("動詞", "形容詞", "助動詞"):
            return False
        if prev.pos1 == "名詞" and not prev.is_punct:
            # Compound nouns and numbers (日本|語, 東京|駅, 三|時|半, 二十|五), but not
            # after an adverbial noun (今日|田中さんに).
            return prev.pos3 == "副詞可能" and prev.pos2 != "数詞" and m.pos2 != "数詞"
    return True


@lru_cache(maxsize=8192)
def phrases(text: str) -> tuple[str, ...]:
    """`text` as bunsetsu, with punctuation and spaces attached to the phrase before
    (an opening bracket to the phrase after); joined, they give `text` back."""
    ms = morphs(text)
    if not ms:
        return (text,) if text else ()
    cuts = [0]
    prev = None
    for i, m in enumerate(ms):
        if i and _starts_phrase(m, prev):
            cuts.append(m.start)
        prev = m
    cuts.append(len(text))
    return tuple(text[a:b] for a, b in zip(cuts, cuts[1:], strict=False) if text[a:b])


class Fugashi:
    """Words are bunsetsu from fugashi (MeCab, UniDic-lite); a line is its phrases
    joined with nothing between."""

    def words(self, text: str) -> list[str]:
        return list(phrases(text))

    def join(self, words: list[str]) -> str:
        return "".join(words)

    def word_offsets(self, text: str) -> list[int]:
        offsets, at = [], 0
        for w in phrases(text):
            offsets.append(at)
            at += len(w)
        return offsets

    def can_start(self, words: list[str], i: int) -> bool:
        # Never on a particle, auxiliary or suffix (a phrase starts with one only after
        # punctuation, e.g. a line opening "、が"), nor on a dependent verb or adjective
        # bound to the phrase before without a particle (ありがとう|ございます,
        # 一つ|ください: "ございます" alone teaches nothing).
        if i > 0:
            first = morphs(words[i].strip())
            if first and first[0].pos1 in ("助詞", "助動詞", "接尾辞"):
                return False
            before = [m for m in morphs(words[i - 1].strip()) if not m.is_punct]
            if (
                first
                and first[0].pos2 == "非自立可能"
                and first[0].pos1 in ("動詞", "形容詞")
                and before
                and before[-1].pos1 != "助詞"
                and not self.ends_phrase(words[i - 1])  # type: ignore[attr-defined]
                and not self.ends_sentence(words[i - 1])  # type: ignore[attr-defined]
            ):
                return False
        return super().can_start(words, i)  # type: ignore[misc]

    def unknown_words(self, tokens: set[str], known: set[str]) -> list[str]:
        """Phrases with a content word that isn't known (by its form or dictionary form,
        accents folded as `known` is; or, as for Chinese, every kanji of it in a known word)."""
        from . import fold_accents

        chars = {c for w in known for c in w if has_kanji(c)}
        out = []
        for t in tokens:
            if t in known:
                continue
            for m in morphs(t):
                if m.is_punct or m.pos1 in ("助詞", "助動詞", "接尾辞", "接頭辞"):
                    continue
                if not is_japanese(m.surface) or m.surface.isdigit():
                    continue
                forms = {
                    fold_accents(m.surface),
                    fold_accents(m.base),
                    fold_accents(hiragana(m.kana)),
                }
                if forms & known:
                    continue
                kanji = [c for c in m.surface if has_kanji(c)]
                if kanji and all(c in chars for c in kanji):
                    continue
                out.append(t)
                break
        return sorted(set(out))


# -- the script ---------------------------------------------------------------------------


class Japanese:
    """Kanji, hiragana and katakana: full-width punctuation, matching without spaces (and
    by dictionary form), no Japanese in English fields, and Noto Sans JP in the PDF."""

    pdf_fonts = ["Libertinus Serif", "Noto Sans JP"]
    pdf_target_fonts = ["Noto Sans JP"]

    def strip_punct(self, text: str) -> str:
        return " ".join(_STRIP.sub("", text).split())

    def _bare(self, text: str) -> str:
        return "".join(self.strip_punct(text).split()).lower()

    def folded_tokens(self, text: str) -> set[str]:
        # fold_accents would strip the dakuten (が -> か); kana have no accents to fold.
        return set(self.tokens(text))  # type: ignore[attr-defined]

    def contains(self, text: str, phrase: str) -> bool:
        needle = self._bare(phrase)
        return needle != "" and needle in self._bare(text)

    def has_word(self, forms: list[str | None], text: str) -> bool:
        """A form written in the text, or a word whose dictionary form is one of them
        (食べる in 食べました)."""
        wanted = [f for f in forms if f and f.strip()]
        if any(self.contains(text, f) for f in wanted):
            return True
        bases = {m.base for m in morphs(text)}
        return any(self._bare(f) in bases for f in wanted)

    def mentions(self, forms: list[str | None], text: str) -> bool:
        return self.has_word(forms, text)

    def ends_sentence(self, word: str) -> bool:
        return word.rstrip().rstrip(_CLOSING).endswith(("。", "？", "！", "…", "?", "!"))

    def ends_phrase(self, word: str) -> bool:
        return word.rstrip().rstrip(_CLOSING).endswith(("、", "，", "；", "：", ",", ";"))

    def split_sentences(self, text: str) -> list[str]:
        return [m.group(0).strip() for m in _SENTENCE.finditer(text) if m.group(0).strip()]

    def non_english(self, text: str) -> bool:
        return is_japanese(text)

    def native_term(self, term: str) -> bool:
        # Names in English text are romaji, which the English narrator reads well enough;
        # only kana and kanji need a Japanese voice.
        return is_japanese(term)


# -- romaji -----------------------------------------------------------------------------

_MONO = dict(
    zip(
        "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよ"
        "らりるれろわゐゑをんがぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽゔ"
        "ぁぃぅぇぉゃゅょゎ",
        "a i u e o ka ki ku ke ko sa shi su se so ta chi tsu te to na ni nu ne no "
        "ha hi fu he ho ma mi mu me mo ya yu yo ra ri ru re ro wa i e o n "
        "ga gi gu ge go za ji zu ze zo da ji zu de do ba bi bu be bo pa pi pu pe po vu "
        "a i u e o ya yu yo wa".split(),
        strict=True,
    )
)
_YOON = {"き": "ky", "ぎ": "gy", "し": "sh", "じ": "j", "ち": "ch", "ぢ": "j", "に": "ny",
         "ひ": "hy", "び": "by", "ぴ": "py", "み": "my", "り": "ry"}  # fmt: skip
_DIGRAPHS = {k + s: v + r
             for k, v in _YOON.items()
             for s, r in (("ゃ", "a"), ("ゅ", "u"), ("ょ", "o"))}  # fmt: skip
_DIGRAPHS.update({
    "しぇ": "she", "じぇ": "je", "ちぇ": "che", "ふぁ": "fa", "ふぃ": "fi", "ふぇ": "fe",
    "ふぉ": "fo", "てぃ": "ti", "でぃ": "di", "とぅ": "tu", "どぅ": "du", "うぃ": "wi",
    "うぇ": "we", "うぉ": "wo", "ゔぁ": "va", "ゔぃ": "vi", "ゔぇ": "ve", "ゔぉ": "vo",
    "つぁ": "tsa", "いぇ": "ye",
})  # fmt: skip
_MACRON = {"a": "ā", "i": "ī", "u": "ū", "e": "ē", "o": "ō"}
_VOWEL_OF = {k: v[-1] for k, v in {**_MONO, **_DIGRAPHS}.items() if v[-1] in "aiueo"}


def _long_marked(kana: str, pron: str) -> str:
    """The reading (hiragana) as said: the pronunciation's kana where it differs from the
    spelling (こんにちは -> こんにちわ), with ー for a long vowel spelled with a vowel kana
    (とうきょう, pron トーキョー -> とーきょー), except ei and ii, which Hepburn keeps
    (せんせい, ちいさい)."""
    kana, pron = hiragana(kana), hiragana(pron)
    if len(kana) != len(pron):
        return kana
    out = []
    for k, p in zip(kana, pron, strict=True):
        if p != "ー":
            out.append(p)
            continue
        prev = _VOWEL_OF.get(out[-1], "") if out else ""
        if k == "ー":
            out.append("ー")
        elif k in "あいうえお" and prev:
            v = _MONO[k]
            long = v == prev and v != "i" or (prev == "o" and v == "u")
            out.append("ー" if long else k)
        else:
            out.append(k)
    return "".join(out)


def kana_romaji(kana: str) -> str:
    """Hepburn romaji of a reading (hiragana or katakana; ー as a macron)."""
    s = hiragana(kana)
    sylls: list[str] = []
    i = 0
    while i < len(s):
        two = s[i : i + 2]
        if two in _DIGRAPHS:
            sylls.append(_DIGRAPHS[two])
            i += 2
            continue
        c = s[i]
        if c == "っ":
            sylls.append("っ")
        elif c == "ー":
            sylls.append("ー")
        elif c in _MONO:
            sylls.append(_MONO[c])
        else:
            sylls.append(c)  # not kana: as it is
        i += 1
    out: list[str] = []
    for j, syl in enumerate(sylls):
        nxt = sylls[j + 1] if j + 1 < len(sylls) else ""
        if syl == "っ":
            if nxt[:1].isalpha() and nxt[0] not in "aiueon":
                out.append("t" if nxt.startswith("ch") else nxt[0])
            elif not nxt:
                out.append("っ")  # doubles the next word's consonant (_sokuon)
        elif syl == "ー":
            if out and out[-1] and out[-1][-1] in _MACRON:
                out[-1] = out[-1][:-1] + _MACRON[out[-1][-1]]
        elif syl == "n" and s and nxt[:1] in ("a", "i", "u", "e", "o", "y"):
            out.append("n'")
        else:
            out.append(syl)
    return "".join(out)


_SOKUON = re.compile(r"っ\s*(ch|[bcdfghjkmprstvwz])?")


def _sokuon(text: str) -> str:
    """A っ left at the end of one morph (降っ|て) doubles the next one's consonant."""
    return _SOKUON.sub(lambda m: ("t" + m.group(1)) if m.group(1) == "ch"
                       else (m.group(1) or "") * 2, text)  # fmt: skip


_PARTICLES = {"は": "wa", "へ": "e", "を": "o"}
_PUNCT_ROMAJI = {"。": ".", "、": ",", "？": "?", "！": "!", "「": "“", "」": "”", "『": "“",
                 "』": "”", "（": "(", "）": ")", "…": "…", "・": " ", "〜": "~", "～": "~",
                 "：": ":", "；": ";", "，": ","}  # fmt: skip
# Morphs written onto the one before in romaji (tabe+mashi+ta), except the copula.
_ATTACHED = ("助動詞",)
_COPULA = frozenset("です でした でしょう だ だった だろう じゃ".split())


def morph_romaji(m: Morph) -> str:
    if m.pos1 == "助詞" and m.surface in _PARTICLES:
        return _PARTICLES[m.surface]
    if m.is_punct:
        return "".join(_PUNCT_ROMAJI.get(c, c) for c in m.surface.strip())
    if not m.kana:
        return m.surface.lower()
    return kana_romaji(_long_marked(m.kana, m.pron))


def romaji(text: str) -> str:
    """Hepburn romaji of `text` from the tokenizer's readings: words apart, auxiliaries
    and the te-form written on (tabemashita, sunde imasu), each sentence capitalized."""
    out = ""
    prev: Morph | None = None
    for m in morphs(text):
        r = morph_romaji(m)
        if not r:
            continue
        glue = (
            not out
            or m.is_punct and r[:1] not in "“("
            or prev is not None and prev.is_punct and prev.surface.strip()[-1:] in "「『（"
            or m.pos1 in _ATTACHED and m.surface not in _COPULA
            or (m.pos1 == "助詞" and m.pos2 == "接続助詞" and m.surface in ("て", "で", "ば"))
            or (m.pos1 == "助詞" and m.pos2 == "準体助詞" and m.surface == "ん")
            or (m.pos1 == "接尾辞" and prev is not None and prev.pos2 == "数詞")
            or (m.pos1 == "名詞" and prev is not None and prev.pos1 == "名詞"
                and not prev.is_punct and (prev.pos2 == "数詞" or m.pos2 == "数詞"))
            or prev is not None and prev.pos1 == "接頭辞"
        )  # fmt: skip
        if m.pos1 == "接尾辞" and not glue:
            r = "-" + r
            glue = True
        out += r if glue else " " + r
        prev = m
    sentences = re.split(r"([.?!…]\s*)", _sokuon(out.strip()))
    return "".join(s[:1].upper() + s[1:] if k % 2 == 0 else s for k, s in enumerate(sentences))


# -- canonical romaji: comparing readings -------------------------------------------------

_EXPAND = {"ā": "aa", "ī": "ii", "ū": "uu", "ē": "ee", "ō": "ou",
           "â": "aa", "î": "ii", "û": "uu", "ê": "ee", "ô": "ou"}  # fmt: skip
_CANON = [("sh", "sy"), ("ch", "ty"), ("ts", "t"), ("j", "zy"), ("fu", "hu"),
          ("sy" + "i", "si"), ("ty" + "i", "ti"), ("zy" + "i", "zi")]  # fmt: skip


def canon(romaji_text: str) -> str:
    """Romaji spelled one way, letters only: macrons as two vowels (ō -> ou), Hepburn and
    Nihon-shiki alike (shi/si, chi/ti, tsu/tu, fu/hu, ji/zi, sha/sya), m before b/p/m as
    n (shimbun), particle wo as o."""
    s = unicodedata.normalize("NFC", romaji_text.lower())
    s = "".join(_EXPAND.get(c, c) for c in s)
    s = re.sub(r"\bwo\b", "o", s)
    s = re.sub(r"[^a-z]", "", s)
    for a, b in _CANON:
        s = s.replace(a, b)
    s = re.sub(r"m(?=[bpm])", "n", s)
    return s


def collapse(s: str) -> tuple[str, list[int]]:
    """Long vowels as one (toukyou, tookyoo -> tokyo), and where each kept letter was."""
    out, where = [], []
    for i, c in enumerate(s):
        if out and c in "aiueo" and (out[-1] == c or (out[-1] == "o" and c == "u")):
            continue
        out.append(c)
        where.append(i)
    return "".join(out), where


def reading_key(text: str) -> str:
    """How `text` sounds, for comparing answers: Japanese through the tokenizer's
    readings, romaji as typed; canonical, long vowels collapsed."""
    if is_japanese(text):
        text = _sokuon("".join(morph_romaji(m) for m in morphs(text) if not m.is_punct))
    return collapse(canon(text))[0]


_CANON_KANA: dict[str, str] = {}
for _k, _v in {**_MONO, **_DIGRAPHS}.items():
    _c = canon(_v)
    if _c and _c not in _CANON_KANA and _k not in "ゐゑをぢづぁぃぅぇぉゃゅょゎ":
        _CANON_KANA[_c] = _k
_CANON_KANA.update({"o": "お", "zi": "じ", "zu": "ず", "n": "ん"})


def canon_kana(s: str) -> str | None:
    """Hiragana for canonical romaji (the inverse of `canon` on a reading), or None."""
    out, i = [], 0
    while i < len(s):
        c = s[i]
        if c == "n" and (i + 1 == len(s) or s[i + 1] not in "aiueoy"):
            out.append("ん")
            i += 1
            continue
        if i + 1 < len(s) and c == s[i + 1] and c not in "aiueon":
            out.append("っ")
            i += 1
            continue
        for size in (3, 2, 1):
            piece = s[i : i + size]
            if piece in _CANON_KANA and piece != "n":
                out.append(_CANON_KANA[piece])
                i += size
                break
        else:
            return None
    return "".join(out)


# -- furigana --------------------------------------------------------------------------------


def _keys(ms: tuple[Morph, ...]) -> list[str]:
    """Each morph's reading as canonical romaji, long vowels collapsed; a morph ending
    in っ takes the next one's first consonant (降っ|て: futt|e)."""
    raw = ["" if m.is_punct else morph_romaji(m) for m in ms]
    keys = [collapse(canon(r))[0] for r in raw]
    for i, r in enumerate(raw):
        if r.endswith("っ"):
            nxt = next((k for k in keys[i + 1 :] if k), "")
            if nxt[:1] and nxt[0] not in "aiueon":
                keys[i] += nxt[0]
    return keys


def _ends(key: str, s: str, p: int) -> set[int]:
    """Where `key` (long vowels collapsed) can end when spelled from s[p:] (where long
    vowels may be written out: toukyou, or with doubled letters)."""
    pos = {p}
    for c in key:
        nxt: set[int] = set()
        for x in pos:
            if x < len(s) and s[x] == c:
                nxt.add(x + 1)
                if c in "aiueo" and x + 1 < len(s) and (s[x + 1] == c or c + s[x + 1] == "ou"):
                    nxt.add(x + 2)
        pos = nxt
        if not pos:
            break
    return pos


def align_romaji(text: str, romaji_text: str, strict: bool = True) -> list[str] | None:
    """Each morph's reading (hiragana), following `romaji_text` where it spells a kanji
    word differently from the dictionary (私 watashi), or None if the romaji doesn't
    line up with the words (a word missing or added; with `strict`, also a kana word
    spelled unlike its kana, e.g. a name written in English)."""
    ms = morphs(text)
    full = canon(romaji_text)
    n, L = len(ms), len(full)
    keys = _keys(ms)
    inf = 10**9
    # best[i][p]: least cost to spell morphs[:i] with full[:p]; back[i][p]: (start, other).
    best: list[dict[int, float]] = [dict() for _ in range(n + 1)]
    best[0][0] = 0
    back: list[dict[int, tuple[int, bool]]] = [dict() for _ in range(n + 1)]
    for i, m in enumerate(ms):
        k = keys[i]
        kanji = has_kanji(m.surface)
        for p, cost in best[i].items():
            options = [(q, 0, False) for q in _ends(k, full, p)]
            if kanji:  # another reading of the kanji, as the romaji spells it
                hi = min(L, p + max(2 * len(k), 6) + 2)
                # Ties go to the span nearest the dictionary reading's length: 月曜日
                # getsuyōbi is げつよう|び, not げつよ|うび (both one other reading).
                options += [
                    (q, 1 + abs(q - p - len(k)) / 1000, True) for q in range(p + 1, hi + 1)
                ]
            elif k and not strict:  # a kana word spelled its own way (a name)
                hi = min(L, p + len(k) + 6)
                options += [(q, 3, False) for q in range(p + 1, hi + 1)]
            for q, c, other in options:
                if cost + c < best[i + 1].get(q, inf):
                    best[i + 1][q] = cost + c
                    back[i + 1][q] = (p, other)
    if L not in best[n]:
        return None
    out: list[str] = []
    q = L
    for i in range(n, 0, -1):
        p, other = back[i][q]
        m = ms[i - 1]
        reading = hiragana(m.kana) if m.kana else ""
        if other:
            reading = canon_kana(full[p:q]) or reading
        out.append(reading)
        q = p
    return out[::-1]


def _okurigana(surface: str, reading: str) -> list[tuple[str, str]]:
    """A word's pieces with the reading over its kanji only (飲み のみ -> 飲/の, み)."""
    runs = re.findall(f"{_KANJI.pattern}+|[^{_KANJI.pattern[1:-1]}]+", surface)
    if not reading or len(runs) == 1 and has_kanji(runs[0]):
        return [(surface, reading)]
    pattern = "".join("(.+?)" if has_kanji(r) else f"({re.escape(hiragana(r))})" for r in runs)
    m = re.fullmatch(pattern, hiragana(reading))
    if not m:
        return [(surface, reading)]
    return [(r, g if has_kanji(r) else "") for r, g in zip(runs, m.groups(), strict=True)]


def ruby(text: str, romaji_text: str = "") -> list[tuple[str, str]]:
    """`text` as (characters, reading) pieces: each run of kanji with its furigana,
    and everything else with "". Readings follow `romaji_text` where it lines up (see
    align_romaji), else the tokenizer's."""
    ms = morphs(text)
    readings = (align_romaji(text, romaji_text, strict=False) if romaji_text else None) or [
        hiragana(m.kana) for m in ms
    ]
    pieces: list[tuple[str, str]] = []

    def add(chars: str, reading: str) -> None:
        if not reading and pieces and not pieces[-1][1]:
            pieces[-1] = (pieces[-1][0] + chars, "")
        else:
            pieces.append((chars, reading))

    at = 0
    for m, reading in zip(ms, readings, strict=True):
        if m.start > at:
            add(text[at : m.start], "")
        if has_kanji(m.surface):
            for chars, r in _okurigana(m.surface, reading):
                add(chars, r)
        else:
            add(m.surface, "")
        at = m.start + len(m.surface)
    if at < len(text):
        add(text[at:], "")
    return pieces


# Kinsoku: never at the start of a line (closing marks, small kana, the long mark), and
# never at the end of one (opening marks).
_NO_LINE_START = set("。、，．！？」』）】〉》〕…‥ー・：；!?),.") | _SMALL | set("っッ")
_NO_LINE_END = set("「『（【〈《〔(")


def breakable(pieces: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Ruby pieces with the plain runs cut into characters, so the PDF can break a line
    between any two (Japanese has no spaces), keeping kinsoku: closing punctuation,
    small kana and ー stay with the character before, opening brackets with the one after."""
    out: list[tuple[str, str]] = []
    carry = ""
    for chars, reading in pieces:
        units = [(chars, reading)] if reading else [(c, "") for c in chars]
        for u, r in units:
            if carry:
                u, carry = carry + u, ""
            if u in _NO_LINE_END or (u and u[-1] in _NO_LINE_END):
                carry = u
                continue
            if out and not r and u[:1] in _NO_LINE_START:
                prev_c, prev_r = out[-1]
                if not prev_r:
                    out[-1] = (prev_c + u, "")
                    continue
            if out and not r and u.isspace():
                out[-1] = (out[-1][0] + u, out[-1][1])
                continue
            out.append((u, r))
    if carry:
        out.append((carry, ""))
    return out


def reading_of(text: str, romaji_text: str = "") -> str:
    """The whole of `text` in hiragana (kanji by their furigana)."""
    return "".join(hiragana(r) if r else hiragana(c) for c, r in ruby(text, romaji_text))


def _unvoiced_first(kana: str) -> str:
    """The reading with its first kana unvoiced (ぼん -> ほん, ぷん -> ふん)."""
    if not kana:
        return kana
    first = unicodedata.normalize("NFD", kana[0]).replace("\u3099", "").replace("\u309a", "")
    return unicodedata.normalize("NFC", first) + kana[1:]


def _line_form(said: str, alone: str) -> str | None:
    """The kana to say for a word the line reads `said` where the word alone reads
    `alone`, or None when saying the word as written is right: the same sound, a closing
    っ (一 いっ in 一分), or a rendaku whose plain form is the reading alone (本 ぼん in
    三本: 本 is ほん). A rendaku of another reading says the plain form (分 ぷん in 三分,
    but 分 alone is ぶん: ふん)."""
    s, a = hiragana(said), hiragana(alone)

    def key(x: str) -> str:
        return collapse(canon(kana_romaji(x)))[0]

    if key(s) == key(a):
        return None
    if len(s) > 1 and s.endswith("っ") and a.startswith(s[:-1]):
        return None
    base = _unvoiced_first(s)
    if base != s and _unvoiced_first(a) == base:
        return None if key(base) == key(a) else base
    return s


def spoken_in_line(word: str, line: str, romaji_text: str = "") -> list[str]:
    """What to say for a new word introduced before `line`, once for each way the line
    reads it: the word as written where the line reads it as the word alone would be
    read, and its kana where the line reads it otherwise (人 alone is ひと, but アメリカ人 is
    アメリカじん; 月 is つき, 三月 is さんがつ). A text-to-speech voice reads a bare kanji
    by its usual reading, so a suffix or counter said alone would teach the wrong one.
    A rendaku (三本 さんぼん) or a closing っ is the same word (`_line_form`).
    Readings come from the line's romaji; without romaji that lines up, the word as
    written."""
    w = word.strip()
    if not w or not has_kanji(w) or w not in line or not romaji_text.strip():
        return [word]
    # The line's readings from its romaji only: the dictionary alone reads アメリカ人 as
    # アメリカにん. Without romaji that lines up word for word (strictly: a loose match
    # can hand a kanji the reading of the kana before it), the word as written.
    readings = align_romaji(line, romaji_text, strict=True)
    if readings is None:
        return [word]
    alone = "".join(hiragana(m.kana) for m in morphs(w) if not m.is_punct)
    ms = morphs(line)
    out: list[str] = []
    at = line.find(w)
    while at >= 0:
        end = at + len(w)
        inside = [(m, r) for m, r in zip(ms, readings, strict=True) if at <= m.start < end]
        whole = (
            inside
            and inside[0][0].start == at
            and inside[-1][0].start + len(inside[-1][0].surface) == end
        )
        said = "".join(r for _, r in inside)
        kana = _line_form(said, alone) if whole and said and alone else None
        # Read as alone, or inside a longer word (人 in 一人): as written.
        form = kana or word
        if form not in out:
            out.append(form)
        at = line.find(w, end)
    return out


class Furigana:
    """Hepburn romaji with every dialog line and new word (written by the generator,
    checked against the tokenizer's readings); furigana over the kanji in the PDF, the
    romaji line under each line, and the reading of each new word."""

    has_pinyin = True
    pdf_word_note = "Reading"
    reading_field = {
        "DialogLine": "The line in Hepburn romaji with macrons for long vowels, words "
        "apart and particles as said: 'Watashi wa Tōkyō ni sunde imasu.'",
        "NewWord": "The word in Hepburn romaji with macrons, e.g. 'tabemasu', 'gakkō'.",
    }
    typed_reading_note = (
        " (in kanji and kana as usually written; typed romaji or kana is matched automatically)"
    )

    def ruby(self, text: str, pinyin: str = "") -> list[tuple[str, str]]:
        return breakable(ruby(text, pinyin))

    def romanized(self, text: str, pinyin: str = "") -> str:
        return (pinyin or "").strip() or romaji(text)

    def word_reading(self, lemma: str, pinyin: str = "") -> str:
        rom = (pinyin or "").strip() or romaji(lemma)
        if not has_kanji(lemma):
            return rom  # kana already says how it reads
        kana = reading_of(lemma, pinyin or "")
        return f"{kana} · {rom}" if kana and kana != lemma else rom

    def spoken_word(self, word: str, line: str = "", line_reading: str = "") -> list[str]:
        return spoken_in_line(word, line, line_reading or "")

    def word_reading_unromanized(self, lemma: str, pinyin: str = "") -> str:
        if not has_kanji(lemma):
            return ""  # kana already says how it reads
        kana = reading_of(lemma, pinyin or "")
        return kana if kana and kana != lemma else ""

    def reading_key(self, text: str) -> str:
        return reading_key(text)

    def typed_reading(self, answer: str) -> str:
        return reading_key(answer)

    def script_issues(self, script) -> list[tuple[str, str, str]]:
        issues = []
        items = [(f"dialog[{i}]", ln.text, ln.pinyin) for i, ln in enumerate(script.dialog)]
        items += [(f"new word {w.lemma!r}", w.lemma, w.pinyin) for w in script.new_words]
        for where, text, rom in items:
            if not (rom or "").strip():
                issues.append(("error", "missing_romaji", f"{where} has no romaji"))
            elif is_japanese(rom):
                issues.append(
                    ("error", "romaji_not_latin", f"{where} romaji {rom!r} has kana or kanji")
                )
            elif align_romaji(text, rom) is None:
                issues.append(
                    (
                        "warning",
                        "romaji_mismatch",
                        f"{where} romaji {rom!r} doesn't spell {text!r} "
                        f"(the dictionary reads it {romaji(text)!r})",
                    )
                )
        return issues


# -- mora --------------------------------------------------------------------------------------


def mora(kana: str) -> int:
    """Mora in a reading: every kana but the small ゃゅょぁぃぅぇぉゎ; っ ん ー count."""
    return sum(1 for c in kana if (_KANA.fullmatch(c) or c == "ー") and c not in _SMALL)


def mora_count(text: str) -> int:
    """Mora in `text`, from the tokenizer's readings (a kanji without one counts 2)."""
    total = 0
    for m in morphs(text):
        if m.is_punct:
            continue
        if m.kana:
            total += mora(m.kana)
        else:
            total += mora(m.surface) + 2 * len(_KANJI.findall(m.surface))
    return total


# -- JLPT ---------------------------------------------------------------------------------------

JLPT_LEVELS = ("N5", "N4", "N3", "N2", "N1")
JLPT_SOURCE = "Jonathan Waller's JLPT lists (tanos.co.uk, CC BY)"


@cache
def jlpt_words() -> dict[str, list[tuple[str, str]]]:
    """Level -> [(word, reading)] (data/jlpt/vocab.tsv)."""
    from importlib import resources

    raw = resources.files("corvo.data").joinpath("jlpt/vocab.tsv").read_text(encoding="utf-8")
    out: dict[str, list[tuple[str, str]]] = {lv: [] for lv in JLPT_LEVELS}
    for line in raw.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        level, word, reading = line.split("\t")
        out[level].append((word, reading))
    return out


@cache
def _level_of() -> dict[str, str]:
    found: dict[str, str] = {}
    for level in JLPT_LEVELS:  # easiest first: a word listed twice keeps its lower level
        for word, reading in jlpt_words()[level]:
            found.setdefault(word, level)
            found.setdefault(reading, level)
    return found


def jlpt_level(word: str) -> str | None:
    """The JLPT level of a word (dictionary form, as written or in kana), or None."""
    return _level_of().get(word.strip())


def jlpt_vocabulary_note(band: str) -> str:
    """At Nn (below N5), assume the vocabulary of the easier levels."""
    if band not in JLPT_LEVELS or band == "N5":
        return ""
    below = JLPT_LEVELS[: JLPT_LEVELS.index(band)]
    count = sum(len(jlpt_words()[lv]) for lv in below)
    levels = below[0] if len(below) == 1 else f"{below[0]}-{below[-1]}"
    return (
        f"Assume the learner knows the JLPT {levels} vocabulary (about {count:,} words, as "
        f"in {JLPT_SOURCE}), plus any known words listed below; other words count as new."
    )
