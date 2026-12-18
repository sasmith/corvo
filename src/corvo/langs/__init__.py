"""Everything that depends on the target language, behind one interface.

A language is a pack (pack.py: data/langs/<code>.json, or storage's copy) plus the
code hooks the pack names (hooks.py: tokenizer, script, romanizer, syllable
counter, level scale). `get_language` turns a lesson's `lang` code ("es", "zh", or a
dialect such as "zh-CN") into a `Language`: how text is split into words and joined
back, punctuation, syllable counting and native speech rate, the words that can't be
cut off in a build-up, function words assumed known, the noun drill (Spanish noun
genders, Chinese measure words), the generator's prompt fragments, and default voices.

A code without a pack gets default.json: space-separated words, no syllable counting,
no bound words, and the Spanish-style prompts the generator always used.

This package imports nothing else from corvo, so any module can use it.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from . import hooks
from .pack import LanguagePack, default_pack, load_pack

# Names used in narration ("Now say these in Spanish.") and deck names, for codes
# without a pack (a pack has its own `name`).
LANG_NAMES = {
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "pt": "Portuguese",
    "zh": "Chinese",
}


def base_code(lang: str) -> str:
    """'zh-CN' -> 'zh'."""
    return lang.split("-")[0].lower()


def fold_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")


# Plural and gender endings: (token ending, dictionary-form ending).
_NOMINAL_ENDINGS = (
    ("s", ""), ("es", ""), ("a", "o"), ("as", "o"), ("os", "o"), ("a", "e"), ("as", "e"),
    ("os", "e"),
)  # fmt: skip
# The last stem vowel's changes in a stem-changing verb (quer -> quier, pod -> pued).
_STEM_CHANGES = {"e": ("ie", "i"), "o": ("ue",), "u": ("ue",)}


def _verb_stems(lemma: str) -> set[str]:
    """A known -ar/-er/-ir verb's stems: as written and with its last vowel changed."""
    if lemma.endswith("se"):  # llamarse
        lemma = lemma[:-2]
    if len(lemma) < 4 or lemma[-2:] not in ("ar", "er", "ir") or " " in lemma:
        return set()
    stem = lemma[:-2]
    stems = {stem}
    for i in range(len(stem) - 1, -1, -1):
        if stem[i] in "aeiou":
            for new in _STEM_CHANGES.get(stem[i], ()):
                stems.add(stem[:i] + new + stem[i + 1 :])
            break
    return {s for s in stems if len(s) >= 3}


def regular_form_of(token: str, known: set[str]) -> bool:
    """Whether a token (accent-folded, lowercase) is, by spelling, a regular form of a
    known word: a plural or the other gender (tomates, buena, estas), or a verb form on
    its stem or its changed stem (caminan, quiere, duermo). Spaced Romance-style
    spelling; a guess good enough for a warning."""
    for cut, add in _NOMINAL_ENDINGS:
        base = token[: -len(cut)] + add
        # Short bases are function words that only look like a stem (dos is not de + s).
        if token.endswith(cut) and len(base) >= 3 and base in known:
            return True
    for lemma in known:
        for stem in _verb_stems(lemma):
            if token.startswith(stem) and len(token) - len(stem) <= 5:
                return True
    return False


@dataclass(frozen=True)
class NounDrill:
    """The substitution drill where each cue is a bare noun and the learner supplies
    what agrees with it: the article (Spanish) or the measure word (Chinese)."""

    mode: str  # SubstitutionDrill.mode
    spec_field: str  # LessonSpec field with how many to write
    prompt_label: str  # "Drills: 1 gender drill(s) and ..."
    chapter: str  # audio chapter title
    signpost: str  # narrated at the start of the chapter
    pdf_label: str  # caption under each drill in the PDF


_STRIP_LATIN = re.compile(r"[¿¡?!.,;:…\"“”«»()]")
_SENTENCE_LATIN = re.compile(r"[^.?!…]+[.?!…]+|[^.?!…]+$")


class Language:
    """A language from its pack. Its own methods are the "spaces" tokenizer and the
    "latin" script; get_language adds the hooks a pack names in front."""

    has_pinyin = False
    pdf_fonts: list[str] | None = None
    pdf_target_fonts: list[str] | None = None
    pdf_word_note = ""
    # Romanizers: descriptions of the reading field (`pinyin`) in the generator's tool
    # schema, by model (DialogLine, NewWord), where they differ from schema.py's; and
    # what the intake tells the model about typed answers.
    reading_field: dict[str, str] = {}
    typed_reading_note = ""

    def __init__(self, code: str = "", pack: LanguagePack | None = None) -> None:
        if pack is None:
            pack = default_pack(code, LANG_NAMES.get(code, code))
        self.pack = pack
        self.code = code or pack.code
        self.default_dialect = pack.dialect
        self.noun_drill = NounDrill(**pack.noun_drill.model_dump())
        # Syllables per second of native read speech, and the default target for the
        # final "Listen again" (None: no syllable counter, so no speed-up).
        self.native_syllables_per_s = pack.speech.native_syllables_per_s
        self.final_listen_syllables_per_s = pack.speech.final_listen_syllables_per_s
        b = pack.buildup
        # Words that lean on the next word; a build-up fragment never starts right after one.
        self.bound_words = pack.words(b.bound_words)
        # Words a build-up fragment never starts with (coordinating conjunctions, bare
        # prepositions: "y dos grados", "de tú"), unless they open a `fixed_starts` phrase.
        self.no_start_words = pack.words(b.no_start_words)
        self.fixed_starts = pack.words(b.fixed_starts)
        # A build-up step is skipped when the next one only adds one of these in front
        # ("puedes hablarme de tú" before "Y puedes hablarme de tú.").
        self.step_lead_words = pack.words(b.step_lead_words)
        # Number words, and the word joining tens and units ("treinta y dos"): a fragment
        # never starts inside a number. Scripts without spaces: numeral characters.
        self.number_words = pack.words(b.number_words)
        self.tens_words = pack.words(b.tens_words)
        self.number_joiner = b.number_joiner
        self.numeral_chars = frozenset(b.numeral_chars)
        # Lines this short get no build-up; the shortest fragment has this many words.
        self.buildup_short_line = b.short_line_words
        self.buildup_min_fragment = b.min_fragment_words
        # Fewest words each build-up step adds, the jump to the full line included
        # ("muy bueno · Tu café es muy bueno.", not "... · es muy bueno · ..."). Unset, it
        # follows min_fragment_words, so Japanese (1) keeps one-bunsetsu steps and a
        # storage copy of a pack written before the field behaves the same.
        self.buildup_min_step = b.min_step_words or b.min_fragment_words
        # Function words assumed known from lesson one (known-vocabulary check).
        self.function_words = frozenset(pack.function_words)
        # Irregular form (accents folded) -> its dictionary forms (known-vocabulary check).
        self.irregular_lemmas: dict[str, frozenset[str]] = {}
        for lemma, forms in pack.irregular_forms.items():
            for f in forms:
                key = fold_accents(f.lower())
                self.irregular_lemmas[key] = self.irregular_lemmas.get(key, frozenset()) | {
                    fold_accents(lemma.lower())
                }
        # Nouns with a surprising gender ("el mapa"), rotated through gender drills.
        self.gender_cue_pool = tuple(pack.gender_cue_pool) or tuple(
            i.form for i in pack.drills.noun_pool if pack.noun_drill.mode == "gender"
        )
        # FSI-style drills (drills.py): the level after which the drill mix shifts, the
        # words of a bare yes/no answer and of a negative one, and the noun-category
        # review items (genders, measure words, counters) with the point that teaches them.
        d = pack.drills
        self.drill_shift_after = d.shift_after
        self.yes_no_words = frozenset(w.lower() for w in d.yes_no_words)
        self.negation_words = frozenset(w.lower() for w in d.negation_words)
        self.noun_point = d.noun_point
        self.noun_pool: tuple[dict[str, str], ...] = tuple(
            i.model_dump() for i in d.noun_pool
        ) or tuple(
            {
                "noun": c.split(maxsplit=1)[-1],
                "form": c,
                "gloss": "",
                "reading": "",
                "marker": c.split(maxsplit=1)[0] if " " in c else "",
                "point": d.noun_point,
            }
            for c in pack.gender_cue_pool
        )
        self.prompt_fsi_drills = pack.prompts.fsi_drills
        # Words spelled like English ones (accents folded), which a multilingual voice may
        # read as English when said alone; and the (previous, next) text given as context
        # to target-language clips of `short_clip_words` words or fewer so they're voiced
        # in this language. Empty: no carrier.
        self.english_homographs = frozenset(pack.short_clips.english_homographs)
        self.short_clip_context = tuple(pack.short_clips.context)
        self.short_clip_words = pack.short_clips.max_words
        # Azure voices ({"male": ..., "female": ...}) that say a short clip spelled like an
        # English word (`is_short_homograph`) instead of the speaker's voice, with SSML
        # xml:lang set to the voice's locale. [tts] short_homograph_voice overrides it.
        self.short_homograph_voice = dict(pack.voices.short_homograph)
        # Characters that must not appear in English fields (read by the English narrator).
        self.non_english_marks = frozenset(pack.non_english_marks)
        # Default voices by provider (role -> voice) for single-provider mode; a provider
        # missing here falls back to config.DEFAULT_VOICES.
        self.default_voices = {p: dict(v) for p, v in pack.voices.defaults.items()}
        # LessonSpec fields whose default differs for this language.
        self.spec_defaults = dict(pack.spec_defaults)
        # Prompt fragments (generate.py), and what the native-speaker review checks
        # after naturalness and grammar.
        p = pack.prompts
        self.prompt_new_words = p.new_words
        self.prompt_text_extra = p.text_extra
        self.prompt_drills = p.drills
        self.prompt_english_only = p.english_only
        self.prompt_names = p.names
        # Routine acts: one main form to produce, variants to recognize (formulas.py).
        self.formulas = list(p.formulas)
        self.review_checks = p.review_checks
        # How a romanizer's readings show in the PDF: over the characters, and as a line.
        self.reading_ruby = pack.reading.ruby
        self.reading_line = pack.reading.line
        self.romaji_fade_after = pack.reading.romaji_fade_after
        self._syllables = hooks.SYLLABLE_COUNTERS.get(pack.hooks.syllables or "")
        self._level_scale = hooks.LEVEL_SCALES.get(pack.hooks.level_scale or "")

    @property
    def name(self) -> str:
        return self.pack.name or LANG_NAMES.get(self.code, self.code)

    # -- words -------------------------------------------------------------------

    def words(self, text: str) -> list[str]:
        """The line's words with their punctuation attached; join() gives the line back."""
        return text.split()

    def join(self, words: list[str]) -> str:
        return " ".join(words)

    def word_offsets(self, text: str) -> list[int]:
        """Character offset in `text` where each of words(text) starts."""
        return [m.start() for m in re.finditer(r"\S+", text)]

    def strip_punct(self, text: str) -> str:
        return " ".join(_STRIP_LATIN.sub("", text).split())

    def normalize_token(self, token: str) -> str:
        return self.strip_punct(token).lower()

    def tokens(self, text: str) -> list[str]:
        """Normalized words (no punctuation, lowercase), for matching."""
        return [t for t in (self.normalize_token(w) for w in self.words(text)) if t]

    def is_short_clip(self, text: str) -> bool:
        toks = self.tokens(text)
        return 0 < len(toks) <= self.short_clip_words

    def is_short_homograph(self, text: str) -> bool:
        """A clip of `short_clip_words` words or fewer with a word spelled like English
        ("doctor"), which a multilingual voice may read as English."""
        return self.is_short_clip(text) and any(
            fold_accents(t) in self.english_homographs for t in self.tokens(text)
        )

    def folded_tokens(self, text: str) -> set[str]:
        return {fold_accents(t) for t in self.tokens(text)}

    def contains(self, text: str, phrase: str) -> bool:
        """Accent- and case-insensitive whole-word phrase containment."""
        hay = " " + " ".join(fold_accents(t) for t in self.tokens(text)) + " "
        needle = " " + " ".join(fold_accents(t) for t in self.tokens(phrase)) + " "
        return needle.strip() != "" and needle in hay

    def has_word(self, forms: list[str | None], text: str) -> bool:
        """Whether any of a word's forms appears in `text` as a whole word."""
        toks = self.folded_tokens(text)
        return any(fold_accents(self.normalize_token(f)) in toks for f in forms if f)

    def mentions(self, forms: list[str | None], text: str) -> bool:
        """Looser, case-insensitive match used to pick a word's example line for Anki
        (kept as it was so cached clips, keyed by that context, stay valid)."""
        wanted = {f.lower() for f in forms if f}
        return bool(wanted & {w.strip("¿?¡!.,;:").lower() for w in text.split()})

    def ends_sentence(self, word: str) -> bool:
        return word.rstrip('"”»)').endswith((".", "?", "!", "…"))

    def ends_phrase(self, word: str) -> bool:
        return word.endswith(",")

    def opens_sentence(self, word: str) -> bool:
        """Whether a word opens a question or exclamation (Spanish ¿ ¡)."""
        return word.lstrip('"“«(').startswith(("¿", "¡"))

    def split_sentences(self, text: str) -> list[str]:
        parts = [m.group(0).strip() for m in _SENTENCE_LATIN.finditer(text)]
        return [p for p in parts if p]

    # -- build-up cut points -------------------------------------------------------

    def inside_number(self, words: list[str], i: int) -> bool:
        """Whether a cut before words[i] splits a number ("treinta y | dos"; or, with
        numeral characters, "三十|二" as jieba may cut it)."""
        if self.numeral_chars:
            if i <= 0 or i >= len(words):
                return False
            prev, cur = self.strip_punct(words[i - 1]), self.strip_punct(words[i])
            numeral = self.numeral_chars
            return bool(prev and cur) and set(prev) <= numeral and set(cur) <= numeral
        if not self.number_words or i <= 0 or i >= len(words):
            return False
        norm = [self.normalize_token(w) for w in words]
        if self.ends_phrase(words[i - 1]) or self.ends_sentence(words[i - 1]):
            return False
        prev, cur = norm[i - 1], norm[i]
        if prev in self.number_words and cur in self.number_words:
            return True  # "ciento | veinte"
        j = self.number_joiner
        if j and cur == j and prev in self.tens_words:
            return i + 1 < len(words) and norm[i + 1] in self.number_words  # "treinta | y dos"
        if j and prev == j and cur in self.number_words:
            return i >= 2 and norm[i - 2] in self.tens_words  # "treinta y | dos"
        return False

    def can_start(self, words: list[str], i: int) -> bool:
        """Whether a build-up fragment may start at words[i]."""
        if i == 0:
            return True
        if self.normalize_token(words[i - 1]) in self.bound_words and not (
            self.ends_phrase(words[i - 1]) or self.ends_sentence(words[i - 1])
        ):
            return False
        first = self.normalize_token(words[i])
        if first in self.no_start_words:
            pair = self.strip_punct(" ".join(words[i : i + 2])).lower()
            if pair not in self.fixed_starts:
                return False
        return not self.inside_number(words, i)

    def chunk_starts(self, text: str, chunks: list[str]) -> list[int] | None:
        """Word index where each chunk starts, or None unless the chunks rejoin to
        `text` exactly and each starts on a word."""
        if not chunks or any(not c.strip() for c in chunks):
            return None
        if self.join([c.strip() for c in chunks]) != text.strip():
            return None
        offsets = self.word_offsets(text)
        lead = len(text) - len(text.lstrip())
        starts, pos = [], lead
        for c in chunks:
            c = c.strip()
            if pos not in offsets:
                return None
            starts.append(offsets.index(pos))
            pos += len(c)
            pos += len(self.join(["", ""]))  # the separator join() puts between words
        return starts

    # -- speech --------------------------------------------------------------------

    def syllables(self, text: str) -> int | None:
        """Syllables in `text`, or None if this language has no counter."""
        return self._syllables(text) if self._syllables else None

    # -- checks ----------------------------------------------------------------------

    def non_english(self, text: str) -> bool:
        return bool(self.non_english_marks & set(text))

    def native_term(self, term: str) -> bool:
        """Whether a name or term in English narration is voiced in this language."""
        return True

    def noun_cue_error(self, cue: str) -> tuple[str, str] | None:
        """(issue code, message) if a noun-drill cue isn't a bare noun, else None."""
        rule = self.pack.noun_cue
        if rule is None:
            return None
        reject = self.pack.words(rule.reject)
        if rule.leading == "word":
            toks = self.tokens(cue)
            bad = bool(toks) and toks[0] in reject
        else:
            bare = "".join(self.strip_punct(cue).split()).lower()
            bad = bool(bare) and bare[0] in reject
        return (rule.issue, rule.message.replace("{cue}", repr(cue))) if bad else None

    def script_issues(self, script) -> list[tuple[str, str, str]]:
        """Language-specific checks: (severity, code, message)."""
        return []

    # -- response drills -------------------------------------------------------------

    def _spaced(self) -> bool:
        return self.pack.hooks.tokenizer == "spaces"

    def answer_content(self, answer: str) -> str:
        """What a response-drill answer says beyond yes or no: its words without the
        pack's yes/no words (spaced scripts), or its characters without them."""
        if self._spaced():
            return " ".join(t for t in self.tokens(answer) if t not in self.yes_no_words)
        rest = "".join(self.strip_punct(answer).split())
        for w in sorted(self.yes_no_words, key=len, reverse=True):
            rest = rest.replace(w, "")
        return rest

    def bare_yes_no(self, answer: str) -> bool:
        """Whether an answer is only yes or no ("Sí.", "No, no es.", "はい、そうです。"):
        one content word or less (one character or less without spaces)."""
        rest = self.answer_content(answer)
        if self._spaced():
            return len(rest.split()) < 2
        return len(rest) <= 1

    def has_negation(self, text: str) -> bool:
        if self._spaced():
            return bool(set(self.tokens(text)) & self.negation_words)
        return any(w in text for w in self.negation_words)

    def unknown_words(self, tokens: set[str], known: set[str]) -> list[str]:
        """Dialog tokens not covered by the known words (known-vocabulary check). Both
        come accent-folded and lowercase. With spaced words a token is also known when
        it is a word of a known phrase ("buenos" in "buenos días"), an irregular form of
        a known word (the pack's `irregular_forms`: voy for ir), or a regular form of
        one by spelling (`regular_form_of`: tomates, buena, estas, quiere, traigo)."""
        unknown = tokens - known
        if self.pack.hooks.tokenizer != "spaces" or not unknown:
            return sorted(unknown)
        words = set(known) | {w for k in known for w in k.split() if w}
        out = []
        for t in unknown:
            if t in words or self.irregular_lemmas.get(t, frozenset()) & words:
                continue
            if regular_form_of(t, words):
                continue
            out.append(t)
        return sorted(out)

    def vocabulary_note(self, band: str) -> str:
        """What vocabulary to assume beyond the known-words list, from a syllabus band."""
        return self._level_scale(band) if self._level_scale else ""

    def course_toml_lesson(self) -> str:
        """[lesson] lines a new course in this language starts with."""
        return self.pack.course_toml_lesson

    def ruby(self, text: str, pinyin: str = "") -> list[tuple[str, str]]:
        """(characters, reading) pieces for the PDF; only with a romanizer."""
        raise NotImplementedError(f"{self.code} has no romanizer")

    def romanized(self, text: str, pinyin: str = "") -> str:
        """The line romanized, for the PDF's reading line (romanizers only)."""
        return pinyin or ""

    def word_reading(self, lemma: str, pinyin: str = "") -> str:
        """A new word's reading column in the PDF (romanizers only)."""
        return pinyin or ""

    def spoken_word(self, word: str, line: str = "", line_reading: str = "") -> list[str]:
        """What text-to-speech says to introduce a new word before `line` (with the line's
        reading, `pinyin`): one clip per way the line reads it. The word itself, except
        where a romanizer knows the line reads it unlike the word alone (Japanese 人:
        ひと alone, じん in アメリカ人), which gets its reading in kana."""
        return [word]

    def word_reading_unromanized(self, lemma: str, pinyin: str = "") -> str:
        """The reading column without romaji (romaji off): the kana, for Japanese."""
        return ""

    @property
    def romaji_optional(self) -> bool:
        """Whether a course's `[lesson] romaji` applies: a romanizer whose romanized line
        is in the PDF (Japanese). Chinese pinyin is ruby only, so it never fades."""
        return self.has_pinyin and self.reading_line

    def romaji_shown(self, mode: str, grammar_points: list[str]) -> bool:
        """Whether a lesson on these points gets romaji in its PDF, by the course's
        `[lesson] romaji` (always / fade / off). fade: on while every point of the lesson
        is at or before the pack's `romaji_fade_after` (a point id or band; default the
        syllabus's first band, N5 for Japanese), off after."""
        if not self.romaji_optional or mode == "always":
            return True
        if mode == "off":
            return False
        from ..syllabus import load_syllabus

        syl = load_syllabus(self.code)
        target = self.romaji_fade_after or next((p.band for p in syl.points if p.band), "")
        try:
            early = set(syl.through(target))
        except KeyError:
            return True
        return all(p in early for p in grammar_points if p in syl)

    def reading_key(self, text: str) -> str:
        """How target-language text sounds, letters only, for matching a typed
        romanization (romanizers only)."""
        raise NotImplementedError(f"{self.code} has no romanizer")

    def typed_reading(self, answer: str) -> str:
        """A typed romanized answer in `reading_key`'s form (romanizers only)."""
        raise NotImplementedError(f"{self.code} has no romanizer")


_classes: dict[tuple[str, str, str], type[Language]] = {}
_languages: dict[str, tuple[LanguagePack | None, Language]] = {}


def _language_class(pack: LanguagePack) -> type[Language]:
    """Language with the pack's tokenizer, script and romanizer mixins in front."""
    h = pack.hooks
    key = (h.tokenizer, h.script, h.romanizer or "")
    if key not in _classes:
        bases = [
            *([hooks.ROMANIZERS[h.romanizer]] if h.romanizer else []),
            hooks.SCRIPTS[h.script],
            hooks.TOKENIZERS[h.tokenizer],
            Language,
        ]
        name = "Language_" + "_".join(k for k in key if k)
        _classes[key] = type(name, tuple(bases), {})
    return _classes[key]


def get_language(lang: str) -> Language:
    """The Language for a code or dialect. The same object while its pack is unchanged
    (pack.py caches storage reads)."""
    code = base_code(lang)
    pack = load_pack(code)
    hit = _languages.get(code)
    if hit is not None and hit[0] is pack:
        return hit[1]
    lng = _language_class(pack)(code, pack) if pack is not None else Language(code)
    _languages[code] = (pack, lng)
    return lng
