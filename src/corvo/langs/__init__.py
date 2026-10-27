"""Everything that depends on the target language, behind one interface.

Each supported language is a `Language` subclass in its own module (es.py, zh.py),
chosen by a lesson's `lang` code ("es", "zh", or a dialect such as "zh-CN"). It
covers how text is split into words and joined back, punctuation, syllable counting
and native speech rate, the words that can't be cut off in a build-up, function
words assumed known, the noun drill (Spanish noun genders, Chinese measure words),
the generator's prompt fragments, and default voices.

Other codes get `Language`, the space-separated default (no syllable counting, no
bound words), with the Spanish-style prompts the generator always used.

This package imports nothing else from corvo, so any module can use it.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import cache

# Names used in narration ("Now say these in Spanish.") and deck names.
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


GENDER_DRILL = NounDrill(
    mode="gender",
    spec_field="gender_drills",
    prompt_label="gender",
    chapter="Noun genders",
    signpost="Now swap in a new noun. Say the new sentence, with the right article, "
    "before you hear it.",
    pdf_label="Noun genders: give the article",
)

# Prompt pieces every language shares; see generate.system_prompt.
_STRIP_LATIN = re.compile(r"[¿¡?!.,;:…\"“”«»()]")
_SENTENCE_LATIN = re.compile(r"[^.?!…]+[.?!…]+|[^.?!…]+$")


class Language:
    """A language written with spaces between words (the default)."""

    code = ""
    default_dialect = ""
    noun_drill: NounDrill = GENDER_DRILL
    # Syllables per second of native read speech, and the default target for the
    # final "Listen again" (None: no syllable counter, so no speed-up).
    native_syllables_per_s: float | None = None
    final_listen_syllables_per_s: float = 7.0
    has_pinyin = False
    # Words that lean on the next word; a build-up fragment never starts right after one.
    bound_words: frozenset[str] = frozenset()
    # Words a build-up fragment never starts with (coordinating conjunctions, bare
    # prepositions: "y dos grados", "de tú"), unless they open a `fixed_starts` phrase.
    no_start_words: frozenset[str] = frozenset()
    fixed_starts: frozenset[str] = frozenset()  # e.g. "por favor"
    # A build-up step is skipped when the next one only adds one of these in front
    # ("puedes hablarme de tú" before "Y puedes hablarme de tú.").
    step_lead_words: frozenset[str] = frozenset()
    # Number words, and the word joining tens and units ("treinta y dos"): a fragment
    # never starts inside a number.
    number_words: frozenset[str] = frozenset()
    tens_words: frozenset[str] = frozenset()
    number_joiner: str = ""
    # Function words assumed known from lesson one (known-vocabulary check).
    function_words: frozenset[str] = frozenset()
    # Nouns with a surprising gender ("el mapa"), rotated through gender drills.
    gender_cue_pool: tuple[str, ...] = ()
    # Words spelled like English ones (accents folded), which a multilingual voice may
    # read as English when said alone; and the (previous, next) text given as context to
    # target-language clips of `short_clip_words` words or fewer so they're voiced in
    # this language. Empty: no carrier.
    english_homographs: frozenset[str] = frozenset()
    short_clip_context: tuple[str, str] = ("", "")
    short_clip_words = 2
    # Azure voices ({"male": ..., "female": ...}) that say a short clip spelled like an
    # English word (`is_short_homograph`) instead of the speaker's voice, with SSML
    # xml:lang set to the voice's locale. [tts] short_homograph_voice overrides it.
    short_homograph_voice: dict[str, str] = {}
    # Characters that must not appear in English fields (read by the English narrator).
    non_english_marks: frozenset[str] = frozenset("¿¡ñÑ")
    # Default voices by provider (role -> voice) for single-provider mode; a provider
    # missing here falls back to config.DEFAULT_VOICES.
    default_voices: dict[str, dict[str, str]] = {}
    # LessonSpec fields whose default differs for this language.
    spec_defaults: dict[str, object] = {}

    # -- prompt fragments (generate.py) ------------------------------------------
    prompt_new_words = (
        "- The new words: only words the learner is meeting for the first time. Give the "
        "dictionary lemma, and `form` when the dialog uses an inflected form "
        '(lemma "costar", form "cuesta").\n'
    )
    prompt_text_extra = ""
    prompt_drills = (
        "- Substitution drills. Each has a short model sentence taken from or close to the "
        "dialog, and cues in the target language. Every answer is a full sentence with "
        "everything adjusted to agree (gender, number, articles, adjectives, verb forms). "
        "Use a different model sentence for each drill. Two kinds:\n"
        '  - mode "gender" (noun-gender practice): the model has one noun with an article or '
        "determiner that shows gender. Each cue is a BARE singular noun with no article "
        '("carro", never "el carro"); the answer puts it into the MODEL sentence with the '
        "right article and agreement. Mix masculine and feminine about evenly. If the request "
        "lists gender cues (nouns whose gender is easy to get wrong), use each of them as a "
        "cue; otherwise don't reach for such exceptions. Cue nouns may be any common, concrete "
        "nouns at the learner's level; they don't count toward the new-word budget.\n"
        '  - mode "progressive": each cue changes ONE element of the PREVIOUS answer (the '
        "first cue changes the model), so the sentence drifts step by step. Vary the part "
        'of speech: a verb given as its infinitive (cue "querer" turns "Tengo una '
        'bicicleta." into "Quiero una bicicleta."), a noun ("gato" -> "Quiero un gato."), a '
        'determiner or quantifier ("algunos" -> "Quiero algunos gatos."), a subject '
        'pronoun ("nosotros" -> "Queremos algunos gatos."), an adjective, a possessive, a '
        "number. Every answer must be a natural sentence.\n"
        "  - Subject pronouns, in every substitution drill: follow the model sentence. If the "
        'model leaves the subject implicit ("Somos maestros."), no answer states a subject '
        'pronoun; a pronoun cue changes only the verb ("ustedes" -> "Son maestros."). If the '
        'model states its subject ("El señor es maestro."), every answer states one ("yo" -> '
        '"Yo soy maestro."). Never mix the two styles within a drill; use both styles across '
        "the lesson's drills.\n"
    )
    prompt_english_only = (
        "- title, setting, translations, glosses, grammar_note and prompt_en are English "
        "only: an English narrator voice reads them aloud. No ¿ ¡ ñ or target-language "
        "words in them except unavoidable names.\n"
    )
    prompt_names = (
        "- Speaker names in English text are pronounced natively automatically. If English "
        "text uses any other target-language word (a place, a dish), list it in "
        "`foreign_terms` exactly as written so it's pronounced natively too.\n"
    )
    # What the native-speaker review checks, after naturalness and grammar.
    review_checks = (
        "agreement errors in drill answers, translation accuracy, register consistency "
        '(tú vs usted), and level-appropriateness. In "progressive" substitution drills '
        "each cue changes the PREVIOUS answer (the first changes the model); check every "
        'step. In "gender" drills check every article. Within each substitution drill, answers '
        "must handle subject pronouns the same way as the model sentence: all implicit if the "
        "model's subject is implicit, all stated if it is stated; flag a drill that mixes them as "
        "an error. "
    )

    def __init__(self, code: str = "") -> None:
        if code:
            self.code = code

    @property
    def name(self) -> str:
        return LANG_NAMES.get(self.code, self.code)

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
        """Whether a cut before words[i] splits a number ("treinta y | dos")."""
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
        return None

    # -- checks ----------------------------------------------------------------------

    def non_english(self, text: str) -> bool:
        return bool(self.non_english_marks & set(text))

    def native_term(self, term: str) -> bool:
        """Whether a name or term in English narration is voiced in this language."""
        return True

    def noun_cue_error(self, cue: str) -> tuple[str, str] | None:
        """(issue code, message) if a noun-drill cue isn't a bare noun, else None."""
        return None

    def script_issues(self, script) -> list[tuple[str, str, str]]:
        """Language-specific checks: (severity, code, message)."""
        return []

    def unknown_words(self, tokens: set[str], known: set[str]) -> list[str]:
        """Dialog tokens not covered by the known words (known-vocabulary check)."""
        return sorted(tokens - known)

    def vocabulary_note(self, band: str) -> str:
        """What vocabulary to assume beyond the known-words list, from a syllabus band."""
        return ""

    def course_toml_lesson(self) -> str:
        """[lesson] lines a new course in this language starts with."""
        return ""


@cache
def get_language(lang: str) -> Language:
    code = base_code(lang)
    if code == "es":
        from .es import Spanish

        return Spanish()
    if code == "zh":
        from .zh import Chinese

        return Chinese()
    return Language(code)
