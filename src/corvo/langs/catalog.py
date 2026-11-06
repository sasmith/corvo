"""Languages a learner may ask for, and what each would take (FEEDBACK-AND-LANGUAGES.md, L2).

The "Request it" form asks for a language name, then a dialect. `classify` turns the two
into a `Classification`: the base code and locale, and the tier.

- **Tier 1**: Latin script, words separated by spaces, nothing a pack can't say as data
  (the "spaces" tokenizer and "latin" script hooks). Corvo drafts the pack itself
  (langgen.py) and it goes through the automatic gates.
- **Tier 2**: needs code first: a tokenizer (no spaces, or spaces between syllables),
  a romanizer, right-to-left text, or another script and its fonts. It goes to Alex as a
  feature request.

A name Corvo doesn't know is Tier 2 too (Alex looks at it), so nothing unknown is ever
built automatically. The table is deliberately plain data; add a row to offer a language.

This module imports nothing else from corvo.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

TIER1, TIER2 = 1, 2


@dataclass(frozen=True)
class Dialect:
    label: str  # "European", "Québécois"
    locale: str  # "fr-FR", "fr-CA": Azure's voices/list Locale
    accent_tag: str = ""  # a suggested ElevenLabs v4 tag; the draft may refine it
    accent_check: str = ""  # langgen.ACCENT_CHECKS key, where an acoustic check exists


@dataclass(frozen=True)
class CatalogLanguage:
    code: str  # ISO 639-1
    name: str  # English name
    iso3: str  # ISO 639-3, as speech-to-text reports it (ElevenLabs: "fra")
    dialects: tuple[Dialect, ...]
    script: str = "latin"
    spaces: bool = True  # words separated by spaces
    needs: tuple[str, ...] = ()  # why it's Tier 2: "tokenizer", "romanizer", "rtl", "fonts"
    aliases: tuple[str, ...] = ()

    @property
    def tier(self) -> int:
        return TIER1 if self.script == "latin" and self.spaces and not self.needs else TIER2


def _d(label: str, locale: str, accent_tag: str = "", check: str = "") -> Dialect:
    return Dialect(label, locale, accent_tag, check)


def _t2(code, name, iso3, dialects, script, needs, aliases=(), spaces=True) -> CatalogLanguage:
    return CatalogLanguage(code, name, iso3, dialects, script, spaces, needs, aliases)


# fmt: off
CATALOG: tuple[CatalogLanguage, ...] = (
    # -- Tier 1: Latin script with spaces -----------------------------------------------
    CatalogLanguage(
        "fr", "French", "fra",
        (_d("European", "fr-FR"), _d("Québécois", "fr-CA", "[Quebecois accent]"),
         _d("Belgian", "fr-BE", "[Belgian accent]"), _d("Swiss", "fr-CH", "[Swiss accent]")),
        aliases=("francais", "français"),
    ),
    CatalogLanguage(
        "it", "Italian", "ita", (_d("Standard", "it-IT"),), aliases=("italiano",)
    ),
    CatalogLanguage(
        "pt", "Portuguese", "por",
        (_d("Brazilian", "pt-BR", "[Brazilian accent]"),
         _d("European", "pt-PT", "[European Portuguese accent]")),
        aliases=("portugues", "português", "brazilian"),
    ),
    CatalogLanguage(
        "es", "Spanish", "spa",
        (_d("Mexican", "es-MX", "[Mexican accent]", "seseo"),
         _d("European (Spain)", "es-ES", "[Castilian Spanish accent]"),
         _d("Argentine", "es-AR", "[Argentine accent]", "seseo"),
         _d("Colombian", "es-CO", "[Colombian accent]", "seseo")),
        aliases=("espanol", "español", "castellano"),
    ),
    CatalogLanguage(
        "de", "German", "deu",
        (_d("Germany", "de-DE"), _d("Austrian", "de-AT", "[Austrian accent]"),
         _d("Swiss", "de-CH", "[Swiss German accent]")),
        aliases=("deutsch",),
    ),
    CatalogLanguage("nl", "Dutch", "nld", (_d("Netherlands", "nl-NL"), _d("Flemish", "nl-BE")),
                    aliases=("nederlands", "flemish")),
    CatalogLanguage("sv", "Swedish", "swe", (_d("Sweden", "sv-SE"),), aliases=("svenska",)),
    CatalogLanguage("da", "Danish", "dan", (_d("Denmark", "da-DK"),), aliases=("dansk",)),
    CatalogLanguage("nb", "Norwegian", "nor", (_d("Bokmål", "nb-NO"),),
                    aliases=("norsk", "bokmal", "bokmål")),
    CatalogLanguage("fi", "Finnish", "fin", (_d("Finland", "fi-FI"),), aliases=("suomi",)),
    CatalogLanguage("pl", "Polish", "pol", (_d("Poland", "pl-PL"),), aliases=("polski",)),
    CatalogLanguage("cs", "Czech", "ces", (_d("Czechia", "cs-CZ"),), aliases=("cestina",)),
    CatalogLanguage("sk", "Slovak", "slk", (_d("Slovakia", "sk-SK"),)),
    CatalogLanguage("sl", "Slovenian", "slv", (_d("Slovenia", "sl-SI"),), aliases=("slovene",)),
    CatalogLanguage("hr", "Croatian", "hrv", (_d("Croatia", "hr-HR"),)),
    CatalogLanguage("ro", "Romanian", "ron", (_d("Romania", "ro-RO"),)),
    CatalogLanguage("hu", "Hungarian", "hun", (_d("Hungary", "hu-HU"),), aliases=("magyar",)),
    CatalogLanguage("ca", "Catalan", "cat", (_d("Catalonia", "ca-ES"),), aliases=("catala",)),
    CatalogLanguage("gl", "Galician", "glg", (_d("Galicia", "gl-ES"),)),
    CatalogLanguage("eu", "Basque", "eus", (_d("Basque Country", "eu-ES"),), aliases=("euskara",)),
    CatalogLanguage("tr", "Turkish", "tur", (_d("Turkey", "tr-TR"),), aliases=("turkce",)),
    CatalogLanguage("id", "Indonesian", "ind", (_d("Indonesia", "id-ID"),),
                    aliases=("bahasa indonesia",)),
    CatalogLanguage("ms", "Malay", "msa", (_d("Malaysia", "ms-MY"),), aliases=("bahasa melayu",)),
    CatalogLanguage("sw", "Swahili", "swa", (_d("Kenya", "sw-KE"), _d("Tanzania", "sw-TZ")),
                    aliases=("kiswahili",)),
    CatalogLanguage("fil", "Filipino", "fil", (_d("Philippines", "fil-PH"),),
                    aliases=("tagalog",)),
    CatalogLanguage("et", "Estonian", "est", (_d("Estonia", "et-EE"),)),
    CatalogLanguage("lv", "Latvian", "lav", (_d("Latvia", "lv-LV"),)),
    CatalogLanguage("lt", "Lithuanian", "lit", (_d("Lithuania", "lt-LT"),)),
    CatalogLanguage("cy", "Welsh", "cym", (_d("Wales", "cy-GB"),), aliases=("cymraeg",)),
    CatalogLanguage("ga", "Irish", "gle", (_d("Ireland", "ga-IE"),), aliases=("gaelic",)),
    CatalogLanguage("is", "Icelandic", "isl", (_d("Iceland", "is-IS"),)),
    CatalogLanguage("af", "Afrikaans", "afr", (_d("South Africa", "af-ZA"),)),
    # -- Tier 2: needs code first --------------------------------------------------------
    _t2("ja", "Japanese", "jpn", (_d("Standard", "ja-JP"),), "japanese",
        ("tokenizer", "romanizer", "fonts"), ("nihongo",), spaces=False),
    _t2("ko", "Korean", "kor", (_d("Seoul", "ko-KR"),), "hangul", ("romanizer", "fonts")),
    _t2("zh", "Chinese", "zho",
        (_d("Mandarin (Mainland)", "zh-CN"), _d("Mandarin (Taiwan)", "zh-TW")),
        "han", ("tokenizer", "romanizer", "fonts"), ("mandarin",), spaces=False),
    _t2("yue", "Cantonese", "yue", (_d("Hong Kong", "zh-HK"),), "han",
        ("tokenizer", "romanizer", "fonts"), spaces=False),
    _t2("ar", "Arabic", "ara", (_d("Modern Standard", "ar-SA"), _d("Egyptian", "ar-EG")),
        "arabic", ("rtl", "romanizer", "fonts")),
    _t2("he", "Hebrew", "heb", (_d("Israel", "he-IL"),), "hebrew", ("rtl", "fonts")),
    _t2("fa", "Persian", "fas", (_d("Iran", "fa-IR"),), "arabic", ("rtl", "fonts"), ("farsi",)),
    _t2("ur", "Urdu", "urd", (_d("Pakistan", "ur-PK"),), "arabic", ("rtl", "fonts")),
    _t2("ru", "Russian", "rus", (_d("Russia", "ru-RU"),), "cyrillic", ("romanizer", "fonts")),
    _t2("uk", "Ukrainian", "ukr", (_d("Ukraine", "uk-UA"),), "cyrillic", ("romanizer", "fonts")),
    _t2("bg", "Bulgarian", "bul", (_d("Bulgaria", "bg-BG"),), "cyrillic", ("romanizer", "fonts")),
    _t2("sr", "Serbian", "srp", (_d("Serbia", "sr-RS"),), "cyrillic", ("romanizer", "fonts")),
    _t2("el", "Greek", "ell", (_d("Greece", "el-GR"),), "greek", ("romanizer", "fonts")),
    _t2("hi", "Hindi", "hin", (_d("India", "hi-IN"),), "devanagari", ("romanizer", "fonts")),
    _t2("bn", "Bengali", "ben", (_d("Bangladesh", "bn-BD"),), "bengali",
        ("romanizer", "fonts"), ("bangla",)),
    _t2("ta", "Tamil", "tam", (_d("India", "ta-IN"),), "tamil", ("romanizer", "fonts")),
    _t2("th", "Thai", "tha", (_d("Thailand", "th-TH"),), "thai",
        ("tokenizer", "romanizer", "fonts"), spaces=False),
    # Latin script, but spaces separate syllables, not words: a tokenizer.
    _t2("vi", "Vietnamese", "vie", (_d("Northern", "vi-VN"),), "latin", ("tokenizer",)),
)
# fmt: on

NEED_TEXT = {
    "tokenizer": "a word splitter (its words aren't separated by spaces)",
    "romanizer": "a romanization written with every line",
    "rtl": "right-to-left text",
    "fonts": "another script and its fonts",
}


def _key(text: str) -> str:
    """Lowercase, accents folded, spaces collapsed: 'Français ' -> 'francais'."""
    folded = "".join(
        c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn"
    )
    return " ".join(re.sub(r"[^a-z ]+", " ", folded.lower()).split())


def find(name: str) -> CatalogLanguage | None:
    """The catalog entry for a language name, code or alias, if any."""
    k = _key(name)
    if not k:
        return None
    for lang in CATALOG:
        if k in (_key(lang.name), lang.code, *(_key(a) for a in lang.aliases)):
            return lang
    return None


def by_code(code: str) -> CatalogLanguage | None:
    return next((lang for lang in CATALOG if lang.code == code), None)


@dataclass
class Classification:
    name: str  # what the learner typed, cleaned up
    tier: int
    code: str = ""  # "" when the language isn't in the catalog
    language: str = ""  # the catalog's English name
    dialect: str = ""  # the dialect's label ("European")
    locale: str = ""  # "fr-FR"
    iso3: str = ""
    accent_tag: str = ""
    accent_check: str = ""
    needs: list[str] = field(default_factory=list)
    reason: str = ""

    @property
    def label(self) -> str:
        """ "French (European)", for the page and Alex's mail."""
        lang = self.language or self.name
        return f"{lang} ({self.dialect})" if self.dialect else lang


def classify(name: str, dialect: str = "") -> Classification:
    """Tier and locale for a requested language and dialect (see the module doc).

    A dialect that isn't one of the language's listed ones is matched loosely (by label
    or locale); none given means the first listed. An unknown dialect of a Tier 1
    language goes to Alex too: Corvo can't pick its voices."""
    clean = " ".join(str(name or "").split())[:60]
    wanted = " ".join(str(dialect or "").split())[:60]
    lang = find(clean)
    if lang is None:
        return Classification(
            name=clean,
            tier=TIER2,
            dialect=wanted,
            reason="not a language Corvo knows how to build yet",
        )
    d = _match_dialect(lang, wanted)
    out = Classification(
        name=clean,
        tier=lang.tier,
        code=lang.code,
        language=lang.name,
        iso3=lang.iso3,
        needs=list(lang.needs),
    )
    if d is None:
        out.tier = TIER2
        out.dialect = wanted
        out.reason = f"a dialect Corvo has no voices listed for ({wanted})"
        return out
    out.dialect, out.locale = d.label, d.locale
    out.accent_tag, out.accent_check = d.accent_tag, d.accent_check
    if lang.tier == TIER2:
        out.reason = "needs " + ", ".join(NEED_TEXT.get(n, n) for n in lang.needs)
    return out


def _match_dialect(lang: CatalogLanguage, wanted: str) -> Dialect | None:
    if not wanted:
        return lang.dialects[0]
    k = _key(wanted)
    for d in lang.dialects:
        if k in (_key(d.label), _key(d.locale), _key(d.locale.replace("-", " "))):
            return d
    for d in lang.dialects:  # "European French" for "European", "Brazil" for "Brazilian"
        dk = _key(d.label)
        if dk and (dk in k or k in dk):
            return d
    return None


def picker_catalog() -> list[dict[str, object]]:
    """The request form's suggestions: every catalog language and its dialects."""
    return [
        {
            "code": lang.code,
            "name": lang.name,
            "tier": lang.tier,
            "dialects": [d.label for d in lang.dialects],
        }
        for lang in sorted(CATALOG, key=lambda x: x.name)
    ]
