"""Spanish (Mexican by default)."""

from __future__ import annotations

import re
import unicodedata

from . import Language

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


ARTICLES = frozenset({"el", "la", "los", "las", "un", "una", "unos", "unas"})

# Object pronouns, articles and contractions, possessives, and "no": starting a
# fragment right after one cuts it off ("me llamo Laura" -> "llamo Laura").
BOUND_WORDS = frozenset(
    {
        "me", "te", "se", "lo", "la", "le", "nos", "os", "los", "las", "les",
        "el", "un", "una", "unos", "unas", "al", "del",
        "mi", "mis", "tu", "tus", "su", "sus",
        "nuestro", "nuestra", "nuestros", "nuestras", "vuestro", "vuestra", "vuestros", "vuestras",
        "no",
    }
)  # fmt: skip

# Coordinating conjunctions and simple prepositions: a build-up fragment never starts
# with one ("y dos grados", "o tarjeta", "de tú", "a mi casa"), and never starts right
# after a preposition either ("hablarme de | tú").
CONJUNCTIONS = frozenset({"y", "e", "o", "u", "ni", "pero", "sino"})
PREPOSITIONS = frozenset(
    {
        "a", "ante", "bajo", "con", "contra", "de", "desde", "durante", "en", "entre",
        "hacia", "hasta", "para", "por", "según", "sin", "sobre", "tras",
    }
)  # fmt: skip
# Set phrases that may start a fragment although they open with a preposition.
FIXED_STARTS = frozenset(
    {
        "por favor", "por supuesto", "por cierto", "de nada", "de acuerdo", "con permiso",
        "sin embargo", "a veces", "en serio",
    }
)  # fmt: skip

TENS = frozenset({"treinta", "cuarenta", "cincuenta", "sesenta", "setenta", "ochenta", "noventa"})
NUMBERS = TENS | frozenset(
    """
    un uno dos tres cuatro cinco seis siete ocho nueve diez once doce trece catorce
    quince dieciséis diecisiete dieciocho diecinueve veinte veintiuno veintiún veintiuna
    veintidós veintitrés veinticuatro veinticinco veintiséis veintisiete veintiocho
    veintinueve cien ciento doscientos doscientas trescientos trescientas cuatrocientos
    cuatrocientas quinientos quinientas seiscientos seiscientas setecientos setecientas
    ochocientos ochocientas novecientos novecientas mil millón millones
    """.split()
)

FUNCTION_WORDS = frozenset(
    """
    a al con de del el en la las lo los mi mis no o para pero por que qué quién su sus
    te tu tú un una unos unas y ya yo me se le les nos es son está están hay muy sí bien
    """.split()
)

# Nouns whose gender a learner is likely to get wrong: -a nouns that are masculine,
# -o nouns that are feminine, -e and consonant endings, and el agua (feminine, but el in
# the singular). The planner gives each lesson's gender drill one or two of these
# (LessonSpec.gender_cues), ones that haven't been drilled recently.
GENDER_CUES = (
    "el día", "la mano", "el mapa", "la foto", "el problema", "la moto", "el idioma",
    "la radio", "el tema", "la flor", "el sistema", "la sal", "el planeta", "la luz",
    "el clima", "la leche", "el programa", "la calle", "el sofá", "la noche", "el agua",
    "la carne", "el lápiz", "la gente", "el árbol", "la clase", "el reloj", "la canción",
    "el avión", "la ciudad", "el pan", "la llave", "el papel", "la nariz",
)  # fmt: skip


class Spanish(Language):
    code = "es"
    default_dialect = "es-MX"
    # Read speech, Pellegrino, Coupé & Marsico (2011).
    native_syllables_per_s = 7.8
    final_listen_syllables_per_s = 7.0
    bound_words = BOUND_WORDS | PREPOSITIONS
    no_start_words = CONJUNCTIONS | PREPOSITIONS
    fixed_starts = FIXED_STARTS
    number_words = NUMBERS
    tens_words = TENS
    number_joiner = "y"
    function_words = FUNCTION_WORDS
    gender_cue_pool = GENDER_CUES

    def syllables(self, text: str) -> int:
        return spanish_syllables(text)

    def noun_cue_error(self, cue: str) -> tuple[str, str] | None:
        toks = self.tokens(cue)
        if toks and toks[0] in ARTICLES:
            return (
                "gender_cue_has_article",
                f"gender drill cue {cue!r} must be a bare noun, without an article",
            )
        return None
