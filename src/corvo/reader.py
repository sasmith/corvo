"""Corvo Reader: the API behind the Chrome extension (extension/, docs/READER.md).

The extension rewrites parts of English pages into the learner's target language along
the edge of what they know (a "diglot weave"), and shows a gloss, audio, "Add to
flashcards" and "I know this" on hover. Everything model-related happens here; the
extension never holds a model key.

    GET  /reader/courses                 the signed-in account's courses
    GET  /reader/lexicon?course=<c>      lemmas with buckets (known / learning), grammar
    POST /reader/translate               {course, density 1-5, host, paragraphs: [text]}
    POST /reader/lookup                  {course, host, word, sentence}: lemma + gloss
    POST /reader/events                  {course, events: [...]}: logged, never scheduled
    POST /reader/card                    {course, lemma, gloss, pos, gender, form, ...}
    POST /reader/known                   {course, lemma, known: bool}
    GET  /reader/audio?course=<c>&text=  an mp3 of a word (Polly, cached)
    POST /reader/token                   (session cookie, same origin) a reader token
    GET  /reader/connect                 the page that hands that token to the extension

Storage, under `courses/<course>/reader/`:

    cache/<sha>.json      one translated paragraph (key: model, prompt version,
                          lexicon version, density, text)
    lookup/<sha>.json     one looked-up word in its sentence
    usage/<day>.json      calls, paragraphs, audio clips that day (the daily cap)
    cost.jsonl            model and Polly usage, kind "reader" (spend.py counts it)
    events/<ts>-<r>.jsonl one batch of reading events
    known.json            lemmas marked "I know this" (lexicon: known)
    cards.json            notes added from the reader, a deck like a lesson's (cards.py)
    audio/<sha>.mp3       hover audio

Reading signals are logged only: nothing here changes lesson planning or flashcard
scheduling (docs/READER.md has the model for using them later).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import tempfile
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

log = logging.getLogger("corvo")

PROMPT_VERSION = "r12"
DAY_S = 86_400
DAY_MS = DAY_S * 1000

KNOWN, LEARNING, NEW = "known", "learning", "new"
COGNATE = "cognate"  # not in the lexicon, but read at sight (capital, hotel): free, like known
# A word counts as known for reading when its recognition card has been stable for this
# long and is still well remembered, or (no card reviewed yet) after this many lesson
# reviews. Lower than recall.py's known_after_days (21, "review it less in lessons"):
# reading only needs recognition, and a gloss is one hover away.
KNOWN_STABILITY_DAYS = 7.0
KNOWN_RETRIEVABILITY = 0.85
KNOWN_STAGE = 3
# A learning word is "due" (the translator prefers it) when its recognition card is due
# or below this retrievability, or the lesson schedule has it due.
DUE_RETRIEVABILITY = 0.9
PHRASE_MAX_WORDS = 4  # longer "phrase" items are whole lines from dialogs, not chunks

DENSITY = {
    1: "very light: about one span every two or three sentences; single known words or "
    "short noun phrases",
    2: "light: about one span per sentence; words and short noun phrases",
    3: "medium: one or two spans per sentence; short phrases are fine",
    4: "heavy: about a third of the words; phrases and short clauses",
    5: "very heavy: about half the words; whole clauses where the learner knows most of them",
}

EVENT_TYPES = ("shown", "hovered", "audio", "added", "known", "unknown", "lookup")
MAX_EVENTS = 500


class ReaderError(Exception):
    def __init__(self, status: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.body = {"error": message, **extra}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _day(now_ms: int | None = None) -> str:
    return datetime.fromtimestamp((now_ms or _now_ms()) / 1000, UTC).strftime("%Y-%m-%d")


def _sha(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("utf-8") + b"\0")
    return h.hexdigest()


def _key(cfg: Any, *parts: str) -> str:
    return cfg.storage_key("reader", *parts)


def norm(text: str) -> str:
    """Lemma matching key: NFC, lower case, trimmed."""
    return unicodedata.normalize("NFC", text).strip().lower()


# -- privacy -------------------------------------------------------------------------------


@cache
def skip_list() -> dict[str, Any]:
    """data/reader_skip.json: schemes, domains and host patterns never read (docs/READER.md)."""
    raw = resources.files("corvo").joinpath("data/reader_skip.json").read_text(encoding="utf-8")
    return json.loads(raw)


def host_blocked(host: str) -> str | None:
    """Why text from this host must not be sent, or None. Mirrors extension/logic.js."""
    host = (host or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        bare = host[4:]
    else:
        bare = host
    if not host:
        return "no host"
    skip = skip_list()
    for d in skip["domains"]:
        if bare == d or bare.endswith("." + d) or host == d:
            return f"skip list: {d}"
    for p in skip["host_prefixes"]:
        if bare.startswith(p):
            return f"skip list: {p}*"
    labels = re.split(r"[.\-]", bare)
    for w in skip["host_words"]:
        if any(label == w or label.startswith(w) or label.endswith(w) for label in labels):
            return f"skip list: *{w}*"
    return None


# -- reader tokens -------------------------------------------------------------------------
#
# A reader token is scoped: only /reader/* accepts it (the rest of the API takes session
# cookies and cv1. bearer tokens, signin.py). It's stateless, an HMAC under the stack's
# session key, and checked against the account on every use: an account that's gone, or
# whose `reader_revoked_before` is later than the token, is refused.

TOKEN_PREFIX = "cr1."


def _token_sig(key: str, payload: str) -> str:
    k = hmac.new(key.encode(), b"corvo-reader-token", hashlib.sha256).digest()
    return hmac.new(k, payload.encode(), hashlib.sha256).hexdigest()[:40]


def make_token(key: str, email: str, days: int = 30, now: int | None = None) -> str:
    now = int(now if now is not None else time.time())
    body = {"e": email, "iat": now, "exp": now + days * DAY_S, "n": secrets.token_hex(6)}
    payload = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":")).encode())
    p = payload.decode().rstrip("=")
    return f"{TOKEN_PREFIX}{p}.{_token_sig(key, p)}"


def read_token(key: str, token: str, now: int | None = None) -> dict[str, Any] | None:
    """The token's claims if it's ours, intact and unexpired; else None."""
    if not key or not token or not token.startswith(TOKEN_PREFIX):
        return None
    p, dot, sig = token[len(TOKEN_PREFIX) :].rpartition(".")
    if not dot or not hmac.compare_digest(sig.encode(), _token_sig(key, p).encode()):
        return None
    try:
        body = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
    except ValueError:
        return None
    now = int(now if now is not None else time.time())
    if not isinstance(body, dict) or int(body.get("exp", 0)) <= now:
        return None
    return body


def token_user(claims: dict[str, Any] | None, user: dict[str, Any] | None) -> bool:
    """Whether the account behind a token may still use it."""
    if not claims or not user:
        return False
    revoked = user.get("reader_revoked_before")
    return not (revoked is not None and int(claims.get("iat", 0)) < int(revoked))


# -- the lexicon ---------------------------------------------------------------------------


@dataclass
class Entry:
    id: str  # learner-state item id (es:word:casa), or reader:<lemma> for reader cards
    lemma: str
    gloss: str
    kind: str  # word | phrase | function
    bucket: str
    due: bool = False
    r: float | None = None  # recognition retrievability now
    s: float | None = None  # its stability (days)
    stage: int | None = None
    pos: str = ""
    source: str = "lesson"  # lesson | reader | function | marked

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "lemma": self.lemma,
            "gloss": self.gloss,
            "kind": self.kind,
        }
        out["bucket"] = self.bucket
        if self.due:
            out["due"] = True
        if self.r is not None:
            out["r"] = round(self.r, 3)
        if self.s is not None:
            out["s"] = round(self.s, 1)
        if self.stage is not None:
            out["stage"] = self.stage
        if self.pos:
            out["pos"] = self.pos
        if self.source != "lesson":
            out["source"] = self.source
        return out


def bucket_for(
    *,
    stage: int | None,
    exposure_due: bool,
    recog: dict[str, Any] | None,
    r: float | None,
    marked: bool | None,
    retired: bool,
    now_ms: int,
) -> tuple[str, bool]:
    """(bucket, due) for one introduced item.

    - marked "I know this" in the reader, or retired from flashcards: known
    - a reviewed recognition card: known when stability >= KNOWN_STABILITY_DAYS and
      retrievability >= KNOWN_RETRIEVABILITY, else learning; due when the card is due
      or retrievability < DUE_RETRIEVABILITY
    - no reviewed card: known at lesson stage >= KNOWN_STAGE, else learning, due when
      the lesson schedule has it due
    `marked` False ("I don't know this") keeps it learning whatever the rest says.
    """
    if marked is False:
        return LEARNING, True
    if marked or retired:
        return KNOWN, False
    from .srs import NEW as NEW_CARD
    from .srs import REVIEW

    if recog is not None and recog.get("state") != NEW_CARD and r is not None:
        stable = recog.get("state") == REVIEW and float(recog.get("stability") or 0) >= (
            KNOWN_STABILITY_DAYS
        )
        if stable and r >= KNOWN_RETRIEVABILITY:
            return KNOWN, False
        due = r < DUE_RETRIEVABILITY or int(recog.get("due") or 0) <= now_ms
        return LEARNING, due
    if stage is not None and stage >= KNOWN_STAGE:
        return KNOWN, False
    # No card reviewed yet: due when the lesson schedule has it due and it has been
    # reviewed in at most one lesson (the newest words, which reading reinforces most).
    return LEARNING, exposure_due and (stage is None or stage <= 1)


def _read_items(db_path: Path, lang: str) -> tuple[list[dict[str, Any]], list[str], int]:
    """(word and phrase items, taught grammar ids, next lesson seq) from state.db."""
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        items = [
            dict(r)
            for r in db.execute(
                "SELECT id, kind, answer, prompt_en, stage, due_seq, first_seq FROM items "
                "WHERE lang = ? AND kind IN ('word', 'phrase') ORDER BY first_seq, id",
                (lang,),
            )
        ]
        grammar = [
            r[0]
            for r in db.execute(
                "SELECT answer FROM items WHERE lang = ? AND kind = 'grammar' ORDER BY first_seq",
                (lang,),
            )
        ]
        row = db.execute(
            "SELECT COALESCE(MAX(lang_seq), 0) FROM lessons WHERE lang = ?", (lang,)
        ).fetchone()
        next_seq = int(row[0] or 0) + 1
    finally:
        db.close()
    return items, grammar, next_seq


_state_memo: dict[str, tuple[str, Any]] = {}


def _state_items(cfg: Any, store: Any) -> tuple[list[dict[str, Any]], list[str], int]:
    raw = store.get(cfg.storage_key("state.db"))
    if not raw:
        return [], [], 1
    digest = hashlib.sha256(raw).hexdigest()
    hit = _state_memo.get(cfg.course or "")
    if hit and hit[0] == digest:
        return hit[1]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.db"
        path.write_bytes(raw)
        out = _read_items(path, cfg.lang)
    _state_memo[cfg.course or ""] = (digest, out)
    return out


def read_json(store: Any, key: str, default: Any) -> Any:
    raw = store.get(key)
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def known_marks(cfg: Any, store: Any) -> dict[str, dict[str, Any]]:
    """known.json: {lemma: {"known": bool, "at": ms}}."""
    return read_json(store, _key(cfg, "known.json"), {})


def reader_notes(cfg: Any, store: Any) -> list[Any]:
    """Notes added from the reader (cards.json under reader/), as cards.Note."""
    return reader_deck(cfg, store)[0]


def reader_deck(cfg: Any, store: Any) -> tuple[list[Any], str | None]:
    """(notes added from the reader, the media base URL their clips were put under)."""
    from .cards import notes_from_doc

    doc = read_json(store, _key(cfg, "cards.json"), None)
    return (notes_from_doc(doc), doc.get("media")) if doc else ([], None)


def build_lexicon(cfg: Any, store: Any, now_ms: int | None = None) -> dict[str, Any]:
    """The learner's words with reading buckets, from the learner state (state.db), the
    flashcards' FSRS state, the reader's own marks and cards, and the language pack's
    function words. `version` changes whenever a bucket does (the translate cache key)."""
    from .cards import load_deck
    from .cloud import remote_entries
    from .langs import get_language
    from .listened import published_ids
    from .manifest import version as lesson_version
    from .reviews import read_retire, read_state, scheduler_for

    now_ms = now_ms or _now_ms()
    items, grammar, next_seq = _state_items(cfg, store)
    entries = remote_entries(cfg, store)
    versions = {e["id"]: lesson_version(e) for e in entries}
    deck = load_deck(cfg, store, published_ids(entries), versions)
    extra = reader_notes(cfg, store)
    states = read_state(cfg, store)
    retire = read_retire(cfg, store)
    sched = scheduler_for(cfg, store)
    marks = known_marks(cfg, store)

    # item id -> its vocab note's recognition card (ord 0), guid, pos
    recog_of: dict[str, tuple[str, Any]] = {}
    for _, note in [*deck.notes, *(("reader", n) for n in extra)]:
        if note.item and note.item not in recog_of:
            recog_of[note.item] = (f"{note.guid}/0", note)

    def retrievability(cid: str, card: dict[str, Any] | None) -> float | None:
        if not card or not card.get("last_review") or not card.get("stability"):
            return None
        elapsed = max(0.0, (now_ms - int(card["last_review"])) / DAY_MS)
        return sched.for_card(cid).forgetting_curve(elapsed, float(card["stability"]))

    out: dict[str, Entry] = {}
    for it in items:
        lemma = it["answer"].strip()
        if it["kind"] == "phrase" and (
            len(lemma.split()) > PHRASE_MAX_WORDS or any(c in lemma for c in ".,;:?!¿¡")
        ):
            continue  # a line from a dialog, not a chunk to weave in
        cid, note = recog_of.get(it["id"], (None, None))
        card = states.get(cid) if cid else None
        r = retrievability(cid, card) if cid else None
        mark = marks.get(norm(lemma))
        bucket, due = bucket_for(
            stage=it["stage"],
            exposure_due=it["due_seq"] is not None and it["due_seq"] <= next_seq,
            recog=card,
            r=r,
            marked=mark.get("known") if mark else None,
            retired=bool(note and (retire.get(note.guid) or {}).get("retired")),
            now_ms=now_ms,
        )
        out[norm(lemma)] = Entry(
            id=it["id"],
            lemma=lemma,
            gloss=it["prompt_en"],
            kind=it["kind"],
            bucket=bucket,
            due=due,
            r=r,
            s=float(card["stability"]) if card and card.get("stability") else None,
            stage=it["stage"],
            pos=(note.fields.get("pos", "") if note else ""),
            source="marked" if mark else "lesson",
        )
    # Words added from the reader that no lesson has taught yet: learning.
    for note in extra:
        k = norm(note.key)
        if k in out:
            continue
        cid = f"{note.guid}/0"
        card = states.get(cid)
        r = retrievability(cid, card)
        mark = marks.get(k)
        bucket, due = bucket_for(
            stage=None,
            exposure_due=True,
            recog=card,
            r=r,
            marked=mark.get("known") if mark else None,
            retired=bool((retire.get(note.guid) or {}).get("retired")),
            now_ms=now_ms,
        )
        out[k] = Entry(
            id=note.item or f"reader:{k}",
            lemma=note.key,
            gloss=note.fields.get("meaning", ""),
            kind="word",
            bucket=bucket,
            due=due,
            r=r,
            pos=note.fields.get("pos", ""),
            source="reader",
        )
    # Marked known in the reader without being taught: known.
    for k, mark in marks.items():
        if k not in out and mark.get("known"):
            out[k] = Entry(
                id=f"reader:{k}",
                lemma=mark.get("lemma") or k,
                gloss=mark.get("gloss", ""),
                kind="word",
                bucket=KNOWN,
                source="marked",
            )
    lng = get_language(cfg.lang)
    function = sorted({norm(w) for w in lng.pack.function_words} - set(out))

    titles: dict[str, str] = {}
    try:
        from .syllabus import load_syllabus

        syl = load_syllabus(cfg.lang)
        titles = {p.id: p.title for p in syl.points}
    except Exception:
        log.exception("reader: no syllabus for %s", cfg.lang)
    entries_json = [e.to_json() for e in out.values()]
    fingerprint = json.dumps(
        sorted((e["lemma"], e["bucket"], bool(e.get("due"))) for e in entries_json)
        + [function, grammar],
        ensure_ascii=False,
    )
    counts = {b: sum(1 for e in out.values() if e.bucket == b) for b in (KNOWN, LEARNING)}
    counts["due"] = sum(1 for e in out.values() if e.due)
    return {
        "course": cfg.course,
        "lang": cfg.lang,
        "language": lng.name,
        "dialect": lng.pack.dialect,
        "version": _sha(fingerprint)[:12],
        "items": entries_json,
        "function_words": function,
        "grammar": [{"id": g, "title": titles.get(g, g)} for g in grammar],
        "counts": counts,
    }


# -- the model calls -----------------------------------------------------------------------

# The answer is one line per span (`i|en|tl|words`, parse_spans): about a third of the
# tokens of a JSON object per span with an object per word, and output is most of a
# call's price. Glosses, parts of speech and buckets of lexicon words come from the
# lexicon here, not from the model.
SPAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"spans": {"type": "string"}},
    "required": ["spans"],
}

LOOKUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "lemma": {"type": "string"},
        "pos": {"type": "string"},
        "gender": {"type": "string"},
        "gloss": {"type": "string"},
        "in_context": {"type": "string"},
    },
    "required": ["lemma", "pos", "gloss", "in_context"],
}


def translate_system(lex: dict[str, Any], density: int, new_max: int) -> str:
    """The translate prompt: rules, function words and grammar taught. It holds nothing
    that changes from request to request or with a review (the lexicon words go in the
    user turn, lexicon_slice), so the API's prompt cache keeps serving it while the
    learner's buckets move."""
    lang, dialect = lex.get("language") or lex["lang"], lex.get("dialect") or lex["lang"]
    grammar = "; ".join(g["title"] for g in lex.get("grammar", [])) or "(none yet)"
    function = ", ".join(lex.get("function_words", [])) or "(none)"
    new_rule = (
        f"Besides the targets, at most {new_max} extra span in this whole request may bring "
        "in one common, useful word that isn't in the lexicon, when the context makes its "
        "meaning clear."
        if new_max > 0
        else "Use no content word that isn't in the lexicon."
    )
    return f"""You help an English speaker who is learning {lang} ({dialect}) read English web \
pages. Each numbered excerpt in the request is from one English paragraph: the sentences \
that matter, with "…" where others were left out. A few English words in it have been picked \
because the learner knows (or is learning) the {lang} word for them: the excerpt's targets, \
written `english=lemma`. For each target you write one span: a short piece of the excerpt \
around that word, rewritten in {lang}. Everything else stays English.

Rules
1. `en` is copied exactly, character for character, from the excerpt (same case and \
punctuation) and contains the target's English word in that sentence. Make it the smallest \
natural unit around it: the noun with its article and an adjective or possessive ("the old \
house" -> "la casa vieja", "my brother" -> "mi hermano"), the verb with its subject pronoun or \
object when {lang} needs them. At most {MAX_SPAN_WORDS[density]} English words. Never part of \
a word, never across a name, number, quotation or "…". Spans of an excerpt are in text order \
and never overlap; skip a target that would overlap an earlier span.
2. `tl` is correct, natural {lang} ({dialect}) for that span in this sentence: gender and \
number agreement, articles and contractions (de + el = del), the verb form the sentence's \
subject and time need, {lang} word order inside the span. Never word by word. The English \
around it must still read naturally with the span in {lang}. `tl` says everything `en` \
says, no more and no less: when part of the English has no lexicon word, end the span before \
it ("coffee is traded" -> just "coffee" -> "el café"). A verb agrees with its subject \
even when the subject stays English ("the structures can" -> "pueden"). So does an \
adjective, and an adverb-like adjective (junto, solo, mismo, todo), with its noun outside \
the span ("the doors are very wide" -> "muy anchas", "the two sisters live \
together" -> "juntas"); if you can't tell what it agrees with, skip the target. An adjective, \
determiner or pronoun target ("other", "big", "my") goes in a span with its noun; if that \
noun can't be in the span (rule 3), skip the target, since its gender would be a guess. \
Articles follow {lang}, not English: a generic plural subject takes one ("Volcanoes can" -> \
"Los volcanes pueden"), a bare noun in a list doesn't ("flour, water and salt" -> "agua"), \
and none goes inside an English noun phrase ("the guitar market", "large eruptions": \
"mercado", not "el mercado"). A purpose "to" + verb is para + infinitive ("a meal to start \
the day" -> "para empezar"). A "but" ("but instead", "but rather") that replaces a \
negated idea (not, never, seldom, rarely, no) is sino, or sino que before a verb ("not \
red but blue" -> "sino azul"); pero only when the first idea still holds.
3. Every word of `tl` must be the target, a function word or a word from the request's \
lexicon list, or at most one transparent cognate a beginner reads at sight (hotel, \
importante, chocolate). If the natural span would need another word, shrink the span to the \
target with its article, or skip the target.
4. Verb forms: only grammar taught so far (below). With only the present taught, a target verb \
in a past or future English sentence is skipped.
5. Skip a target whose English word means something else here than the target's gloss \
("right" as correct vs. derecha = right-hand side, "park" the verb vs. parque, "early" in \
"the early 1900s", "fair" as just vs. a county fair), a noun used to modify another noun \
("coffee production"), a word talked about as a word ("the word coffee"), and a target \
inside a construction the grammar taught can't carry ("asked that she leave", "want him to \
go"). Also skip it when the lexicon word's sense differs from the English one here, \
even slightly: "food" as a foodstuff isn't comida (a meal: "rice is a basic food" -> \
alimento or skip), "early" meaning first or oldest isn't temprano ("the early days" -> \
"los primeros días" or skip). A missing span is better than a near miss.
6. {new_rule} Never more than one.

Function words (known): {function}
Grammar taught: {grammar}

Answer
`spans` has one line per span and nothing else:
excerpt number|en|tl|words
`words` lists every word of `tl` except function words, separated by "; ": the form as in \
the span, then "=lemma" when the dictionary form differs (infinitive, masculine singular \
adjective; the lexicon's spelling), then ":m" or ":f" after a noun. A word that isn't in the \
lexicon list ends with its English gloss: "+gloss" for the new word of rule 6, "~gloss" for a \
cognate. For example:
3|the old houses|las casas viejas|casas=casa:f; viejas=viejo
3|my brother lives|mi hermano vive|hermano:m; vive=vivir
5|a big hotel|un hotel grande|hotel:m~hotel; grande
Leave out targets that don't work; `spans` is empty when none does."""


def lexicon_slice(texts: list[str], lex: dict[str, Any]) -> list[dict[str, Any]]:
    """The lexicon words a span in these texts could use: every entry one of whose
    English glosses (with regular inflections) is in them. A span rewrites English words
    into the lexicon words for them, so these are the words it can be made of; sending
    them instead of the whole lexicon keeps the request small and the cached system
    prompt the same from one review to the next."""
    index = _index(lex)
    seen: dict[str, dict[str, Any]] = {}
    for text in texts:
        low = [m.group(0).lower() for m in re.finditer(r"[A-Za-z]+(?:'[a-z]+)?", text)]
        for n in (1, 2, 3):
            for i in range(len(low) - n + 1):
                for e, _ in index.get(tuple(low[i : i + n]), []):
                    seen.setdefault(e["lemma"], e)
    return sorted(seen.values(), key=lambda e: norm(e["lemma"]))


def translate_user(excerpts: list[tuple[str, list[dict[str, Any]]]], lex: dict[str, Any]) -> str:
    """The user turn: the lexicon slice, then each excerpt with its targets."""
    words = lexicon_slice([t for t, _ in excerpts], lex)
    lines = [
        "Lexicon list (the learner's words that fit here): "
        + (
            "; ".join(
                f"{e['lemma']} ({e['gloss']})" if e.get("gloss") else e["lemma"] for e in words
            )
            or "(none)"
        ),  # fmt: skip
        "",
    ]
    for n, (text, targets) in enumerate(excerpts):
        lines.append(f"[{n}] {text}")
        lines.append("targets: " + "; ".join(f"{t['english']}={t['lemma']}" for t in targets))
    return "\n".join(lines)


def parse_spans(raw: Any) -> dict[int, list[dict[str, Any]]]:
    """`i|en|tl|words` lines -> {i: [{"en", "tl", "items"}]}; lines that don't parse are
    dropped. A word is `form[=lemma][:m|:f][+gloss|~gloss]` (translate_system)."""
    out: dict[int, list[dict[str, Any]]] = {}
    for line in str(raw or "").splitlines():
        parts = [p.strip() for p in line.strip().strip("`").split("|")]
        if len(parts) < 3 or not parts[0].strip("[]").isdigit():
            continue
        items = []
        for w in (parts[3] if len(parts) > 3 else "").split(";"):
            w = w.strip()
            if not w:
                continue
            gloss, cognate = "", False
            cut = min((k for k in (w.find("+"), w.find("~")) if k >= 0), default=-1)
            if cut >= 0:
                gloss, cognate = w[cut + 1 :].strip(), w[cut] == "~"
                w = w[:cut].strip()
            gender = ""
            if len(w) > 2 and w[-2] == ":" and w[-1].lower() in "mf":
                gender, w = w[-1].lower(), w[:-2].strip()
            form, _, lemma = (x.strip() for x in w.partition("="))
            if not form:
                continue
            items.append(
                {
                    "lemma": lemma or form,
                    "form": form,
                    "gender": gender,
                    "gloss": gloss,
                    **({"cognate": True} if cognate else {}),
                }  # fmt: skip
            )
        out.setdefault(int(parts[0].strip("[]")), []).append(
            {"en": parts[1], "tl": parts[2], "items": items}
        )
    return out


def lookup_system(lex: dict[str, Any]) -> str:
    lang = lex.get("language") or lex["lang"]
    return (
        f"You are a {lang}-English learner's dictionary. Given a {lang} word and the sentence "
        "it appears in, give its dictionary lemma (infinitive for verbs, masculine singular "
        "for adjectives), part of speech (NOUN, VERB, ADJ, ADV, EXPR, OTHER), gender m or f "
        "for nouns (else empty), a short English gloss of the lemma, and `in_context`: what "
        "this form means here, in a few English words (e.g. 'they lived')."
    )


@dataclass
class Usage:
    """One day's reader usage for a course (usage/<day>.json): the daily caps."""

    calls: int = 0
    paragraphs: int = 0
    audio: int = 0
    cached: int = 0


def read_usage(cfg: Any, store: Any, day: str) -> Usage:
    d = read_json(store, _key(cfg, "usage", f"{day}.json"), {})
    return Usage(**{k: int(d.get(k, 0)) for k in Usage.__dataclass_fields__})


def write_usage(cfg: Any, store: Any, day: str, u: Usage) -> None:
    store.put(_key(cfg, "usage", f"{day}.json"), json.dumps(u.__dict__).encode())


def log_cost(cfg: Any, store: Any, entries: list[dict[str, Any]]) -> None:
    """Append to reader/cost.jsonl (kind "reader"). A separate object from the lesson
    cost.jsonl: the worker downloads that one at the start of a run and uploads it at the
    end, which would drop lines added in between."""
    if not entries:
        return
    key = _key(cfg, "cost.jsonl")
    old = store.get(key) or b""
    at = datetime.now(UTC).isoformat(timespec="seconds")
    lines = b"".join(
        (json.dumps({"at": at, "course": cfg.course, "kind": "reader", **e}) + "\n").encode()
        for e in entries
    )
    store.put(key, old + lines)


def cost_usd(entries: list[dict[str, Any]]) -> float:
    from .spend import entry_usd

    return sum(entry_usd({"kind": "reader", **e}) for e in entries)


def model_options(settings: Any) -> dict[str, Any]:
    """API request fields for the reader's calls: `[reader] thinking` and `effort`, when
    set. Sonnet 5.5's own default (adaptive thinking at high effort) is most of a translate
    call's output tokens, but turning it down ("between_tools", or effort low/medium) made
    a third of the spans wrong (docs/READER.md), so both are empty by default."""
    out: dict[str, Any] = {}
    if getattr(settings, "thinking", ""):
        out["thinking"] = {"type": settings.thinking}
    if getattr(settings, "effort", ""):
        out["output_config"] = {"effort": settings.effort}
    return out


SPANS_PER_WORD = {1: 1 / 40, 2: 1 / 20, 3: 1 / 12, 4: 1 / 7, 5: 1 / 4.5}
# English glosses too common to be useful as hints (de = of, o = or, hacer = it is).
_EN_STOP = set(
    "a an the of in on at or and but for to from with by it is are was be this that these "
    "those my your his her its our their there one each also only very too since".split()
)
_GLOSS_SKIP = {"have", "do", "make", "get", "go", "take"} | _EN_STOP
_EN_WORD = re.compile(r"[a-z]+(?:'[a-z]+)?")


def _gloss_heads(gloss: str) -> list[tuple[str, bool]]:
    """English words a lexicon gloss offers as targets: "to be called, to be named" ->
    [("be called", False), ("be named", False)]; parenthetical notes and leading
    to/a/the dropped. True marks glue: a gloss of only common words (mi = my, pero = but),
    offered from density 3 up."""
    gloss = re.sub(r"\([^)]*\)", "", gloss.lower())
    out = []
    for part in re.split(r"[,;/]", gloss):
        words = _EN_WORD.findall(part)
        while words and words[0] in ("to", "a", "an", "the"):
            words = words[1:]
        if not 1 <= len(words) <= 3:
            continue
        if not all(w in _GLOSS_SKIP for w in words):
            out.append((" ".join(words), False))
        elif not any(w in _NEVER_GLUE for w in words) and not all(w in _PREPS for w in words):
            out.append((" ".join(words), True))
    return out


# Never a target on their own: too ambiguous (hacer = "it is", ser = "be").
_NEVER_GLUE = {"have", "do", "make", "get", "go", "take", "it", "is", "are", "was", "be", "there"}
# A lone preposition (de = of, en = in) teaches little and reads badly: never a glue target.
_PREPS = {"of", "in", "on", "at", "from", "to", "for", "with", "by", "since"}
GLUE_SHARE = 1 / 3  # of a paragraph's targets at most


def _variants(word: str) -> set[str]:
    """Regular English inflections of one word (house -> houses, live -> lived, living)."""
    out = {word, word + "s", word + "es", word + "ed", word + "d", word + "ing"}
    if word.endswith("e"):
        out.add(word[:-1] + "ing")
    if word.endswith("y") and len(word) > 2:
        out |= {word[:-1] + "ies", word[:-1] + "ied"}
    if len(word) >= 3 and word[-1] not in "aeiouwxy" and word[-2] in "aeiou":
        out |= {word + word[-1] + "ed", word + word[-1] + "ing"}
    return out


def _hint_index(lex: dict[str, Any]) -> dict[tuple[str, ...], list[tuple[dict[str, Any], bool]]]:
    index: dict[tuple[str, ...], list[tuple[dict[str, Any], bool]]] = {}
    for e in lex["items"]:
        for head, glue in _gloss_heads(e.get("gloss") or ""):
            words = head.split()
            for last in {words[-1]} if glue else _variants(words[-1]):
                index.setdefault((*words[:-1], last), []).append((e, glue))
    return index


_hint_memo: dict[str, dict[tuple[str, ...], list[tuple[dict[str, Any], bool]]]] = {}
LEARNING_SHARE = 0.4  # of a paragraph's targets, when it has both kinds
GLUE_FROM_DENSITY = 3


def _index(lex: dict[str, Any]) -> dict[tuple[str, ...], list[tuple[dict[str, Any], bool]]]:
    index = _hint_memo.get(lex["version"])
    if index is None:
        index = _hint_memo[lex["version"]] = _hint_index(lex)
    return index


def candidates(text: str, lex: dict[str, Any], glue: bool = False) -> list[dict[str, Any]]:
    """English words in the paragraph that a lexicon word translates (by its gloss), first
    occurrence per lemma: [{"english", "at", "lemma", "gloss", "bucket", "due", "glue"}].
    A capitalized word inside a sentence is taken for a name and skipped; glue words
    (my, but, very) only with `glue`."""
    index = _index(lex)
    toks = [(m.group(0), m.start()) for m in re.finditer(r"[A-Za-z]+(?:'[a-z]+)?", text)]
    low = [t.lower() for t, _ in toks]
    found: dict[str, dict[str, Any]] = {}
    taken: set[int] = set()
    for n in (3, 2, 1):
        for i in range(len(toks) - n + 1):
            if any(j in taken for j in range(i, i + n)):
                continue
            word, at = toks[i]
            sentence_start = at == 0 or text[:at].rstrip()[-1:] in '.!?:"“'
            if any(toks[j][0][:1].isupper() for j in range(i, i + n)) and not (
                sentence_start and all(not toks[j][0][:1].isupper() for j in range(i + 1, i + n))
            ):
                continue
            for e, is_glue in index.get(tuple(low[i : i + n]), []):
                if e["lemma"] in found or (is_glue and not glue):
                    continue
                found[e["lemma"]] = {
                    "english": " ".join(t for t, _ in toks[i : i + n]),
                    "at": at,
                    "lemma": e["lemma"],
                    "gloss": e.get("gloss", ""),
                    "bucket": e["bucket"],
                    "due": bool(e.get("due")),
                    "glue": is_glue,
                }
                taken.update(range(i, i + n))
                break
    return sorted(found.values(), key=lambda c: c["at"])


def pick_targets(text: str, lex: dict[str, Any], wanted: int, density: int = 2) -> list[dict]:
    """Up to `wanted` candidates: LEARNING_SHARE learning words (due ones first), the
    rest known; either kind fills in when the other runs short; content words before glue
    words. In text order."""
    found = candidates(text, lex, glue=density >= GLUE_FROM_DENSITY)
    content = [c for c in found if not c["glue"]]
    glue_cap = max(1, int(wanted * GLUE_SHARE)) if content else 1
    found = content + [c for c in found if c["glue"]][:glue_cap]
    learning = sorted(
        (c for c in found if c["bucket"] == LEARNING), key=lambda c: (c["glue"], not c["due"])
    )
    known = sorted((c for c in found if c["bucket"] == KNOWN), key=lambda c: c["glue"])
    n_learning = min(len(learning), max(1, round(wanted * LEARNING_SHARE)) if learning else 0)
    n_known = min(len(known), wanted - n_learning)
    n_learning = min(len(learning), wanted - n_known)
    chosen = learning[:n_learning] + known[:n_known]
    return [
        {k: c[k] for k in ("english", "at", "lemma", "gloss", "bucket")}
        | ({"due": True} if c["due"] else {})
        for c in sorted(chosen, key=lambda c: c["at"])
    ]


# A sentence ends at . ! ? (and any closing quote or bracket) before a space and a capital
# or digit. Abbreviations ("St. Louis") split early, which only shortens an excerpt.
_SENTENCE_END = re.compile(r"[.!?][\"”’')\]]*\s+(?=[\"“‘(\[]?[A-Z0-9])")


def sentences(text: str) -> list[tuple[int, int]]:
    """[start, end) of each sentence in the paragraph."""
    out, start = [], 0
    for m in _SENTENCE_END.finditer(text):
        end = m.start() + len(m.group(0).rstrip())
        out.append((start, end))
        start = m.end()
    if start < len(text):
        out.append((start, len(text)))
    return out


def excerpt(text: str, targets: list[dict[str, Any]]) -> tuple[str, list[tuple[int, int]]]:
    """The sentences of the paragraph that hold a target, joined with " … " where others
    were left out, and their [start, end) in the paragraph. The model only sees these:
    the rest of a paragraph is most of a request's input and a span never leaves its
    sentence."""
    keep = [r for r in sentences(text) if any(r[0] <= t["at"] < r[1] for t in targets)]
    if not keep:
        return text, [(0, len(text))]
    parts: list[str] = []
    for n, (a, b) in enumerate(keep):
        if n:
            gap = text[keep[n - 1][1] : a]
            parts.append(gap if not gap.strip() else " … ")
        parts.append(text[a:b])
    return "".join(parts), keep


def spans_wanted(text: str, density: int) -> int:
    return max(1, round(len(text.split()) * SPANS_PER_WORD[density]))


def match_case(en: str, tl: str) -> str:
    """The span starts in the case the English did: "Los perros" mid-sentence becomes "los
    perros", "la casa" at a sentence start "La casa". Inverted punctuation (¿¡) is kept."""
    lead = len(tl) - len(tl.lstrip("¿¡\"“'"))
    if not en[:1].isalpha() or len(tl) <= lead or not tl[lead].isalpha():
        return tl
    first = tl[lead].upper() if en[0].isupper() else tl[lead].lower()
    return tl[:lead] + first + tl[lead + 1 :]


def _find(text: str, en: str, cursor: int, ranges: list[tuple[int, int]] | None) -> int:
    """Where `en` is in `text` from `cursor` on, as whole words inside one of `ranges`
    (the sentences the model saw; None: anywhere); exact case first, then any case (the
    model sometimes lower-cases a sentence start). -1 if nowhere."""
    for hay, needle in ((text, en), (text.lower(), en.lower())):
        at = hay.find(needle, cursor)
        while at >= 0:
            end = at + len(en)
            before = text[at - 1] if at > 0 else " "
            after = text[end] if end < len(text) else " "
            inside = ranges is None or any(a <= at and end <= b for a, b in ranges)
            if inside and not before.isalnum() and not after.isalnum():
                return at
            at = hay.find(needle, at + 1)
    return -1


def euphony(tl: str, after: str) -> str:
    """Spanish o -> u before an o sound, also when the next word stays English ("figs u
    olives"): the span's last word against the text that follows it. (y -> e before an
    i sound is left alone: English i is often /ai/, as in "idea".) Inside the span too
    ("o otras" -> "u otras")."""
    tl = re.sub(r"\b([oO]) (?=[hH]?[oOóÓ])", lambda m: ("u" if m[1] == "o" else "U") + " ", tl)
    last, nxt = tl.rsplit(" ", 1)[-1], after.lstrip().lower()
    if last in ("o", "O") and re.match(r"h?o(?!nce\b|nes?\b)", nxt):
        return tl[: -len(last)] + ("u" if last == "o" else "U")
    return tl


_NEGATION = re.compile(r"\b(?:not|no|never|seldom|rarely|hardly|neither|nor|without)\b|n't\b", re.I)


def negated_but(text: str, at: int, en: str, tl: str) -> bool:
    """A span that renders "but" as pero after a negation in the same sentence ("seldom
    run straight, but instead…", "not only … but also"): Spanish wants sino there, so
    the span is dropped (a missing span beats a wrong one; a pero that was right after
    a negation is lost too, which is rare)."""
    m = re.search(r"\bbut\b", en, re.I)
    if not m or not re.search(r"\bpero\b", tl, re.I):
        return False
    but = at + m.start()
    start = max((a for a, _ in sentences(text) if a <= but), default=0)
    return bool(_NEGATION.search(text[start:but]))


def find_spans(
    text: str, spans: list[dict[str, Any]], ranges: list[tuple[int, int]] | None = None
) -> list[dict[str, Any]]:
    """Spans whose `en` is in `text` in order and not overlapping, with offsets
    (`start`, `end`); the rest are dropped. With `ranges`, only inside those
    [start, end) (the excerpt the model saw)."""
    out, cursor = [], 0
    for s in spans:
        en = (s.get("en") or "").strip()
        tl = (s.get("tl") or "").strip()
        if not en or not tl or en == tl:
            continue
        at = _find(text, en, cursor, ranges)
        if at < 0:
            continue
        en = text[at : at + len(en)]
        if negated_but(text, at, en, tl):
            continue
        tl = euphony(match_case(en, tl), text[at + len(en) :])
        out.append({**s, "en": en, "tl": tl, "start": at, "end": at + len(en)})
        cursor = at + len(en)
    return out


MAX_SPAN_WORDS = {1: 3, 2: 4, 3: 5, 4: 7, 5: 10}  # English words in one span, by density
MAX_COGNATES = 1  # cognates in one span
_TL_WORD = re.compile(r"[^\W\d_]+")


def unlisted_words(
    tl: str, items: list[dict[str, Any]], by_lemma: dict[str, Any], function: set[str]
) -> list[str]:
    """Words of the target-language span that are neither a function word, a lexicon
    lemma, nor a form or lemma of one of the span's items."""
    allowed = set(function) | set(by_lemma)
    for i in items:
        allowed |= {w.lower() for w in _TL_WORD.findall(f"{i['form']} {i['lemma']}")}
    return [w for w in _TL_WORD.findall(tl.lower()) if w not in allowed]


def classify(
    spans: list[dict[str, Any]], lex: dict[str, Any], new_max: int, density: int = 5
) -> tuple[list, int]:
    """Give each span's items their bucket and lexicon id, and keep only spans that fit
    the learner: no digits, at most MAX_SPAN_WORDS[density] English words, at least one
    lexicon word (known or learning), at most MAX_COGNATES cognates, and a new word only
    in the first `new_max` spans that have one. Returns (spans, new spans kept)."""
    by_lemma = {norm(e["lemma"]): e for e in lex["items"]}
    function = set(lex.get("function_words", []))
    kept, new_used = [], 0
    for s in spans:
        if re.search(r"\d", s["en"]) or len(s["en"].split()) > MAX_SPAN_WORDS[density]:
            continue
        items, new_here = [], False
        for it in s.get("items") or []:
            lemma = norm(it.get("lemma", ""))
            if not lemma:
                continue
            e = (
                by_lemma.get(lemma)
                or by_lemma.get(lemma + "se")
                or by_lemma.get(lemma.removesuffix("se"))
            )
            if e is not None:
                bucket, iid = e["bucket"], e["id"]
            elif lemma in function:
                bucket, iid = KNOWN, f"function:{lemma}"
            elif it.get("cognate"):
                bucket, iid = COGNATE, f"cognate:{lemma}"
            else:
                bucket, iid, new_here = NEW, f"new:{lemma}", True
            gender = (it.get("gender") or "").strip().lower()[:1]
            gender = gender if gender in ("m", "f") else ""
            pos = (it.get("pos") or (e or {}).get("pos") or ("NOUN" if gender else "")).strip()
            items.append(
                {
                    "lemma": (e or {}).get("lemma") or it.get("lemma", "").strip(),
                    "form": (it.get("form") or "").strip(),
                    "pos": pos.upper(),
                    "gender": gender,
                    "gloss": ((e or {}).get("gloss") or it.get("gloss") or "").strip(),
                    "bucket": bucket,
                    "id": iid,
                    **({"due": True} if e and e.get("due") else {}),
                }
            )
        lexical = [i for i in items if i["bucket"] in (KNOWN, LEARNING)]
        if not any(not i["id"].startswith("function:") for i in lexical) and not new_here:
            continue  # nothing from the lexicon: cognates and function words only
        if sum(1 for i in items if i["bucket"] == COGNATE) > MAX_COGNATES:
            continue
        if unlisted_words(s["tl"], items, by_lemma, function):
            continue  # a word the model didn't account for: can't tell if it's known
        if new_here:
            if new_used >= new_max:
                continue
            new_used += 1
        bucket = (
            NEW
            if any(i["bucket"] == NEW for i in items)
            else LEARNING
            if any(i["bucket"] == LEARNING for i in items)
            else KNOWN
        )
        kept.append({**s, "items": items, "bucket": bucket})
    return kept, new_used


# -- the service -----------------------------------------------------------------------------


@dataclass
class ReaderService:
    """The reader API for one deployment. `course_cfg(name)` and `store_of(cfg)` reach the
    course; `backend()` makes an LLM backend (llm.py); `spend_ok(cfg)` is None or a
    spend.Verdict for the course; `synth(text, voice, lang)` returns mp3 bytes and
    `put_media(cfg, name, data)` publishes a card's clip, returning its URL base."""

    settings: Any  # ReaderConfig
    course_cfg: Callable[[str], Any]
    store_of: Callable[[Any], Any]
    backend: Callable[[], Any]
    spend_ok: Callable[[Any], Any] = lambda cfg: None
    synth: Callable[[str, str, str], bytes] | None = None
    put_media: Callable[[Any, str, bytes], str | None] | None = None
    lexicon_seconds: int = 300

    def __post_init__(self) -> None:
        self._lex: dict[str, tuple[float, dict[str, Any]]] = {}

    # -- access

    def course(self, user: dict[str, Any], name: Any) -> tuple[Any, Any]:
        if not isinstance(name, str) or not name:
            courses = list(user.get("courses") or [])
            if len(courses) != 1:
                raise ReaderError(400, "course: which course?", courses=courses)
            name = courses[0]
        if name not in (user.get("courses") or []):
            raise ReaderError(403, f"{user.get('email')} can't open {name}")
        cfg = self.course_cfg(name)
        return cfg, self.store_of(cfg)

    def lexicon(self, cfg: Any, store: Any, fresh: bool = False) -> dict[str, Any]:
        hit = self._lex.get(cfg.course)
        if hit and not fresh and time.monotonic() - hit[0] < self.lexicon_seconds:
            return hit[1]
        lex = build_lexicon(cfg, store)
        self._lex[cfg.course] = (time.monotonic(), lex)
        return lex

    def tuned(self, backend: Any) -> Any:
        """The backend with the reader's thinking and effort settings (API request fields;
        ClaudeCodeBackend takes the effort). Backends without `extra` are left alone."""
        if hasattr(backend, "extra"):
            backend.extra = model_options(self.settings)
        if hasattr(backend, "structured"):
            backend.structured = self.settings.json_output
        return backend

    def _guard(self, cfg: Any, host: Any) -> None:
        why = host_blocked(host if isinstance(host, str) else "")
        if why:
            raise ReaderError(403, f"not reading this page ({why})", skipped=True)
        v = self.spend_ok(cfg)
        if v is not None and not v.ok:
            raise ReaderError(402, f"Corvo's spend cap is reached: {v.reason}", capped=True)

    def _take_call(self, cfg: Any, store: Any, paragraphs: int = 0) -> tuple[str, Usage]:
        day = _day()
        u = read_usage(cfg, store, day)
        if u.calls >= self.settings.daily_calls:
            raise ReaderError(
                429, f"today's reader limit ({self.settings.daily_calls} calls) is used up"
            )
        u.calls += 1
        u.paragraphs += paragraphs
        write_usage(cfg, store, day, u)
        return day, u

    # -- translate

    def cache_key(self, lex: dict[str, Any], density: int, text: str) -> str:
        return _sha(self.settings.model, PROMPT_VERSION, lex["version"], str(density), text)

    def translate(self, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        cfg, store = self.course(user, body.get("course"))
        self._guard(cfg, body.get("host"))
        paragraphs = body.get("paragraphs")
        if not isinstance(paragraphs, list) or not paragraphs:
            raise ReaderError(400, "paragraphs: a list of strings")
        if len(paragraphs) > self.settings.max_paragraphs:
            raise ReaderError(400, f"at most {self.settings.max_paragraphs} paragraphs a request")
        try:
            density = int(body.get("density", 2))
        except (TypeError, ValueError):
            density = 2
        density = min(5, max(1, density))
        texts = [
            str(p)[: self.settings.max_chars] if isinstance(p, str) else "" for p in paragraphs
        ]
        lex = self.lexicon(cfg, store)
        out: list[dict[str, Any] | None] = [None] * len(texts)
        misses: list[int] = []
        targets: dict[int, list[dict[str, Any]]] = {}
        for i, text in enumerate(texts):
            if len(text.split()) >= 4:
                targets[i] = pick_targets(text, lex, spans_wanted(text, density), density)
            if not targets.get(i):
                out[i] = {"hash": _sha(text)[:16], "spans": [], "cached": True}
                continue
            hit = read_json(
                store, _key(cfg, "cache", self.cache_key(lex, density, text) + ".json"), None
            )
            if hit is not None:
                out[i] = {**hit, "cached": True}
            else:
                misses.append(i)
        cost = 0.0
        if misses:
            day, u = self._take_call(cfg, store, len(misses))
            backend = self.tuned(self.backend())
            parts = {i: excerpt(texts[i], targets[i]) for i in misses}
            user_turn = translate_user([(parts[i][0], targets[i]) for i in misses], lex)
            started = time.monotonic()
            try:
                result = backend.call(
                    model=self.settings.model,
                    system=translate_system(lex, density, self.settings.max_new_per_call),
                    name="weave",
                    schema=SPAN_SCHEMA,
                    turns=[("user", user_turn)],
                    max_tokens=16000,  # thinking counts; only what is used is billed
                )
            finally:
                usage = [dict(c, purpose="translate") for c in getattr(backend, "usage", [])]
                log_cost(cfg, store, usage)
                cost = cost_usd(usage)
            log.info(
                "reader %s: %d paragraph(s) translated in %.1fs, $%.4f",
                cfg.course,
                len(misses),
                time.monotonic() - started,
                cost,
            )
            got = parse_spans(result.get("spans"))
            new_left = self.settings.max_new_per_call
            for n, i in enumerate(misses):
                spans = find_spans(texts[i], got.get(n, []), parts[i][1])
                spans, used = classify(spans, lex, new_left, density)
                new_left -= used
                entry = {"hash": _sha(texts[i])[:16], "spans": spans}
                store.put(
                    _key(cfg, "cache", self.cache_key(lex, density, texts[i]) + ".json"),
                    json.dumps(entry, ensure_ascii=False).encode(),
                )
                out[i] = {**entry, "cached": False}
        return {
            "course": cfg.course,
            "lexicon": lex["version"],
            "density": density,
            "paragraphs": out,
            "cost_usd": round(cost, 6),
            "model": self.settings.model,
        }

    # -- look-up on target-language pages

    def lookup(self, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        cfg, store = self.course(user, body.get("course"))
        word = str(body.get("word") or "").strip()[:60]
        sentence = str(body.get("sentence") or "").strip()[:400]
        if not word:
            raise ReaderError(400, "word: the word to look up")
        lex = self.lexicon(cfg, store)
        e = next((x for x in lex["items"] if norm(x["lemma"]) == norm(word)), None)
        if e is not None:
            return {
                "word": word,
                "lemma": e["lemma"],
                "gloss": e["gloss"],
                "bucket": e["bucket"],
                "id": e["id"],
                "pos": e.get("pos", ""),
                "gender": "",
                "in_context": e["gloss"],
                "cached": True,
            }
        self._guard(cfg, body.get("host"))
        key = _key(
            cfg, "lookup", _sha(self.settings.model, PROMPT_VERSION, norm(word), sentence) + ".json"
        )
        hit = read_json(store, key, None)
        if hit is None:
            self._take_call(cfg, store)
            backend = self.tuned(self.backend())
            try:
                got = backend.call(
                    model=self.settings.model,
                    system=lookup_system(lex),
                    name="lookup",
                    schema=LOOKUP_SCHEMA,
                    turns=[
                        (
                            "user",
                            json.dumps({"word": word, "sentence": sentence}, ensure_ascii=False),
                        )
                    ],
                    max_tokens=300,
                )
            finally:
                log_cost(
                    cfg, store, [dict(c, purpose="lookup") for c in getattr(backend, "usage", [])]
                )
            hit = {
                k: str(got.get(k) or "").strip()
                for k in ("lemma", "pos", "gender", "gloss", "in_context")
            }
            store.put(key, json.dumps(hit, ensure_ascii=False).encode())
            cached = False
        else:
            cached = True
        lemma = norm(hit.get("lemma") or word)
        e = next((x for x in lex["items"] if norm(x["lemma"]) == lemma), None)
        bucket = e["bucket"] if e else (KNOWN if lemma in lex.get("function_words", []) else NEW)
        return {
            "word": word,
            **hit,
            "bucket": bucket,
            "id": e["id"] if e else f"new:{lemma}",
            "cached": cached,
        }

    # -- events

    def events(self, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        cfg, store = self.course(user, body.get("course"))
        raw = body.get("events")
        if not isinstance(raw, list) or len(raw) > MAX_EVENTS:
            raise ReaderError(400, f"events: a list of at most {MAX_EVENTS}")
        clean = [e for e in (clean_event(x) for x in raw) if e is not None]
        if clean:
            name = f"{datetime.now(UTC).strftime('%Y-%m-%dT%H%M%SZ')}-{secrets.token_hex(3)}.jsonl"
            data = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in clean)
            store.put(_key(cfg, "events", name), data.encode())
        return {"accepted": len(clean), "dropped": len(raw) - len(clean)}

    # -- marks and cards

    def known(self, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        cfg, store = self.course(user, body.get("course"))
        lemma = str(body.get("lemma") or "").strip()[:60]
        if not lemma:
            raise ReaderError(400, "lemma: the word")
        marks = known_marks(cfg, store)
        known = body.get("known", True)
        if known is None:
            marks.pop(norm(lemma), None)
        else:
            marks[norm(lemma)] = {
                "lemma": lemma,
                "known": bool(known),
                "gloss": str(body.get("gloss") or "")[:120],
                "at": _now_ms(),
            }
        store.put(_key(cfg, "known.json"), json.dumps(marks, ensure_ascii=False).encode())
        self._lex.pop(cfg.course, None)
        return {"lemma": lemma, "known": known}

    def add_card(self, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        """A vocab note in the course's flashcards (review_view shows reader notes after
        the lessons'), keyed like anki.py's so a word a lesson teaches later is the same
        note: same card ids, same FSRS state."""
        import genanki

        from .cards import Note, cards_doc, notes_from_doc
        from .state import item_id

        cfg, store = self.course(user, body.get("course"))
        lemma = str(body.get("lemma") or "").strip()[:60]
        gloss = str(body.get("gloss") or "").strip()[:120]
        if not lemma or not gloss:
            raise ReaderError(400, "lemma and gloss are required")
        key = lemma.lower()
        guid = genanki.guid_for("comenius", cfg.lang, "vocab", key)
        lex = self.lexicon(cfg, store)
        item_key = item_id(cfg.lang, "word", lemma)
        in_deck = any(n.guid == guid or n.item == item_key for n in _deck_notes(cfg, store))
        doc = read_json(store, _key(cfg, "cards.json"), None) or {
            "lesson": "reader",
            "lang": cfg.lang,
            "media": None,
            "notes": [],
        }
        notes = notes_from_doc(doc)
        if in_deck or any(n.guid == guid for n in notes):
            return {"lemma": lemma, "added": False, "why": "already in your flashcards"}
        gender = str(body.get("gender") or "").strip().lower()[:1]
        pos = str(body.get("pos") or "").strip().upper()[:8]
        fields = {"word": lemma, "meaning": gloss, "pos": pos}
        if gender in ("m", "f") and pos == "NOUN":
            fields["meaning"] = f"{gloss} ({'m.' if gender == 'm' else 'f.'})"
        form = str(body.get("form") or "").strip()[:60]
        if form and norm(form) != norm(lemma):
            fields["form"] = form
        if s := str(body.get("sentence") or "").strip()[:300]:
            fields["example"] = s
        audio_name, media = None, doc.get("media")
        if self.synth is not None and self.put_media is not None:
            try:
                data = self.audio_bytes(cfg, store, lemma)
                audio_name = f"reader_{_sha(cfg.lang, lemma)[:24]}.mp3"
                media = self.put_media(cfg, audio_name, data) or media
            except Exception:
                log.exception("reader: card audio for %r failed", lemma)
                audio_name = None
        known_item = next((x["id"] for x in lex["items"] if norm(x["lemma"]) == norm(lemma)), None)
        item = (
            known_item
            if known_item and not known_item.startswith("reader:")
            else item_id(cfg.lang, "word", lemma)
        )
        notes.append(Note(guid, "vocab", key, fields, audio_name, item))
        out = cards_doc("reader", cfg.lang, notes, media)
        store.put(_key(cfg, "cards.json"), json.dumps(out, ensure_ascii=False, indent=1).encode())
        self._lex.pop(cfg.course, None)
        return {"lemma": lemma, "added": True, "cards": [f"{guid}/0", f"{guid}/1"]}

    # -- audio

    def audio_bytes(self, cfg: Any, store: Any, text: str) -> bytes:
        if self.synth is None:
            raise ReaderError(404, "no audio here")
        text = text.strip()[:80]
        voice = reader_voice(cfg.lang)
        key = _key(cfg, "audio", _sha(cfg.lang, voice, text)[:32] + ".mp3")
        data = store.get(key)
        if data:
            return data
        day = _day()
        u = read_usage(cfg, store, day)
        if u.audio >= self.settings.daily_audio:
            raise ReaderError(429, "today's audio limit is used up")
        u.audio += 1
        write_usage(cfg, store, day, u)
        data = self.synth(text, voice, cfg.lang)
        log_cost(cfg, store, [{"purpose": "audio", "provider": "polly", "characters": len(text)}])
        store.put(key, data)
        return data

    def audio(self, user: dict[str, Any], course: Any, text: Any) -> bytes:
        cfg, store = self.course(user, course)
        if not isinstance(text, str) or not text.strip():
            raise ReaderError(400, "text: what to say")
        return self.audio_bytes(cfg, store, text)


def _deck_notes(cfg: Any, store: Any) -> list[Any]:
    from .cards import load_deck
    from .cloud import remote_entries
    from .listened import published_ids
    from .manifest import version as lesson_version

    entries = remote_entries(cfg, store)
    deck = load_deck(
        cfg, store, published_ids(entries), {e["id"]: lesson_version(e) for e in entries}
    )
    return [n for _, n in deck.notes]


def reader_voice(lang: str) -> str:
    """The pack's first Polly voice in its dialect (es: Mia, es-MX)."""
    from .langs import get_language

    pack = get_language(lang).pack
    polly = [v for v in pack.voices.pool if v.provider == "polly"]
    best = [v for v in polly if v.accent == pack.dialect] or polly
    return best[0].voice if best else "Mia"


def clean_event(raw: Any) -> dict[str, Any] | None:
    """One reading event as logged, or None. Hosts only: never a URL or page text other
    than the span itself."""
    if not isinstance(raw, dict) or raw.get("type") not in EVENT_TYPES:
        return None
    out: dict[str, Any] = {"type": raw["type"]}
    try:
        out["at"] = int(raw.get("at") or _now_ms())
    except (TypeError, ValueError):
        return None
    for k, n in (
        ("id", 80),
        ("lemma", 60),
        ("form", 60),
        ("tl", 160),
        ("bucket", 10),
        ("host", 120),
        ("para", 16),
        ("mode", 10),
        ("session", 24),
    ):
        v = raw.get(k)
        if isinstance(v, str) and v:
            out[k] = v[:n]
    for k in ("ms", "density"):
        v = raw.get(k)
        if isinstance(v, int | float) and 0 <= v < 10**8:
            out[k] = int(v)
    if isinstance(raw.get("hovered"), bool):
        out["hovered"] = raw["hovered"]
    if out.get("host") and host_blocked(out["host"]):
        return None
    return out


# -- spend (spend.py reads this) -------------------------------------------------------------


def cost_log_key(course: str) -> str:
    return f"courses/{course}/reader/cost.jsonl"


# -- the connect page ------------------------------------------------------------------------

CONNECT_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect Corvo Reader</title>
<style>
body{font:16px/1.5 system-ui,sans-serif;max-width:34rem;margin:3rem auto;padding:0 1rem;color:#222}
button{font:inherit;padding:.5rem 1rem;border-radius:.4rem;border:1px solid #444;background:#222;
color:#fff;cursor:pointer}
#status{margin-top:1rem}
</style></head>
<body>
<h1>Corvo Reader</h1>
<p>Connect the Chrome extension to your Corvo account. It gets a token that only works for
the reader (your lexicon, translations and reading events) and lasts 30 days.</p>
<button id="go">Connect the extension</button>
<p id="status"></p>
<script src="/reader/connect.js"></script>
</body></html>
"""

CONNECT_JS = """(function () {
  var status = document.getElementById('status');
  document.getElementById('go').addEventListener('click', function () {
    status.textContent = 'Connecting\\u2026';
    fetch('/reader/token', {method: 'POST', credentials: 'same-origin',
      headers: {'content-type': 'application/json'}, body: '{}'})
      .then(function (r) { return r.json().then(function (b) { return [r.status, b]; }); })
      .then(function (res) {
        if (res[0] === 401) {
          status.innerHTML = 'Sign in first: <a href="/?next=/reader/connect">heycorvo.com</a>, ' +
            'then come back here.';
          return;
        }
        if (res[0] !== 200) { status.textContent = res[1].error || 'Failed.'; return; }
        window.postMessage({type: 'corvo-reader-token', token: res[1].token,
          email: res[1].email, courses: res[1].courses}, location.origin);
        status.textContent = 'Sent to the extension. If it is installed, its icon now shows ' +
          res[1].email + '. You can close this tab.';
      })
      .catch(function (e) { status.textContent = 'Failed: ' + e; });
  });
})();
"""
