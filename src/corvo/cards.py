"""Review cards: the same notes and cards as the Anki deck, for the lesson page.

Each lesson's deck (lesson.apkg, from anki.py) is read back into `cards.json`
next to it, so a card in the page is the card in Anki: same note GUID
(`genanki.guid_for("comenius", lang, kind, key)`) and same template:

    vocab     card 0  word + audio → meaning       card 1  meaning → word
    sentence  card 0  audio → meaning               card 1  meaning → say it

A card's id is "<note guid>/<template ord>" (a GUID can itself contain "/", so
split from the right). The clip audio is published with the feed under
`<feed>/media/<file>`, which is the URL in cards.json.

    {"lesson": "es-0003", "lang": "es", "media": "<base url>/media/",
     "notes": [{"guid", "kind", "key", "item", "fields": {...}, "audio": "comenius_…mp3"}]}

`item` is the learner-state item the note teaches (state.item_id), which is how
review results reach lesson planning (recall.py).
"""

from __future__ import annotations

import io
import json
import re
import sqlite3
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CARDS = "cards.json"
MEDIA_DIR = "media"
SOUND = re.compile(r"\[sound:([^\]]+)\]")

# genanki model ids (anki.py) → note kind and field names.
MODELS: dict[int, tuple[str, tuple[str, ...]]] = {
    1_607_392_011: ("vocab", ("word", "form", "meaning", "pos", "audio", "lesson")),
    1_607_392_012: ("sentence", ("text", "translation", "audio", "lesson")),
    1_607_392_013: ("vocab", ("word", "pinyin", "meaning", "pos", "audio", "lesson")),
    1_607_392_014: ("sentence", ("text", "pinyin", "translation", "audio", "lesson")),
    # Noun review items (anki.NOUN_MODEL): shown like vocab, the state item is the cue.
    1_607_392_015: ("vocab", ("word", "pinyin", "meaning", "pos", "audio", "lesson", "noun")),
}
NOUN_MODEL_ID = 1_607_392_015
TEMPLATES = {"vocab": ("recognition", "production"), "sentence": ("listening", "speaking")}
# Sentence-note fields added for routine acts (formulas.py, annotate_formulas).
FORMULA_FIELDS = ("also", "formula_note")


def card_id(guid: str, ord_: int) -> str:
    return f"{guid}/{ord_}"


def split_card_id(cid: str) -> tuple[str, int]:
    guid, _, ord_ = cid.rpartition("/")
    return guid, int(ord_)


@dataclass
class Note:
    guid: str
    kind: str  # vocab | sentence
    key: str  # word lemma or sentence text, as in the GUID
    fields: dict[str, str]
    audio: str | None
    item: str = ""
    produce: bool = True  # False: listening/recognition card only (formulas.py variants)

    def card_ids(self) -> list[str]:
        n = len(TEMPLATES[self.kind]) if self.produce else 1
        return [card_id(self.guid, o) for o in range(n)]


@dataclass
class Deck:
    """Every published lesson's notes, in lesson order, first appearance wins."""

    notes: list[tuple[str, Note]] = field(default_factory=list)  # (lesson id, note)
    media: dict[str, str] = field(default_factory=dict)  # lesson id → media base URL

    def by_card(self) -> dict[str, tuple[str, Note, int]]:
        out: dict[str, tuple[str, Note, int]] = {}
        for lesson, note in self.notes:
            for o, cid in enumerate(note.card_ids()):
                out.setdefault(cid, (lesson, note, o))
        return out

    def items(self) -> dict[str, str]:
        """Card id → learner-state item id."""
        return {cid: note.item for cid, (_, note, _) in self.by_card().items()}


def notes_from_apkg(data: bytes, lang: str) -> tuple[list[Note], dict[str, bytes]]:
    """The Comenius notes in an .apkg, in deck order, and its media files by name."""
    from .state import item_id

    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = json.loads(z.read("media")) if "media" in z.namelist() else {}
        media = {name: z.read(idx) for idx, name in names.items()}
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "collection.anki2"
            db_path.write_bytes(z.read("collection.anki2"))
            db = sqlite3.connect(db_path)
            try:
                rows = db.execute("SELECT guid, mid, flds FROM notes ORDER BY id").fetchall()
            finally:
                db.close()
    notes = []
    for guid, mid, flds in rows:
        if mid not in MODELS:
            continue
        kind, names_ = MODELS[mid]
        values = dict(zip(names_, flds.split("\x1f"), strict=False))
        sound = SOUND.search(values.pop("audio", "") or "")
        values.pop("lesson", None)
        noun = values.pop("noun", "") if mid == NOUN_MODEL_ID else ""
        key = values["word"].lower() if kind == "vocab" else values["text"]
        if noun:
            item = item_id(lang, "cue", noun)
        else:
            item = item_id(lang, "word" if kind == "vocab" else "phrase", key)
        fields = {k: v for k, v in values.items() if v}
        notes.append(Note(guid, kind, key, fields, sound.group(1) if sound else None, item))
    return notes, media


def cards_doc(lesson: str, lang: str, notes: list[Note], media_base: str | None) -> dict[str, Any]:
    return {
        "lesson": lesson,
        "lang": lang,
        "media": media_base,
        "notes": [
            {
                "guid": n.guid,
                "kind": n.kind,
                "key": n.key,
                "item": n.item,
                "fields": n.fields,
                "audio": n.audio,
                **({} if n.produce else {"produce": False}),
            }
            for n in notes
        ],
    }


def notes_from_doc(doc: dict[str, Any]) -> list[Note]:
    return [
        Note(
            n["guid"],
            n["kind"],
            n["key"],
            n["fields"],
            n.get("audio"),
            n.get("item", ""),
            n.get("produce", True),
        )
        for n in doc["notes"]
    ]


def annotate_formulas(notes: list[Note], uses: list[Any]) -> int:
    """Sentence notes using a routine act's formula (formulas.annotate) get `also` (the
    other accepted forms) and `formula_note` fields; a line with a variant is listening
    only. Returns how many notes changed."""
    from .formulas import annotate

    changed = 0
    for n in notes:
        if n.kind != "sentence":
            continue
        extra = annotate(uses, n.fields.get("text", ""))
        if not extra:
            continue
        produce = extra.pop("produce", True)
        fields = {**n.fields, **{k: v for k, v in extra.items() if v}}
        if fields != n.fields or produce != n.produce:
            n.fields, n.produce = fields, produce and n.produce
            changed += 1
    return changed


def media_base(feed: Any) -> str | None:
    """`<feed public url>/media/`, or None when the feed has no public URL."""
    try:
        return f"{feed.public_url()}/{MEDIA_DIR}/"
    except Exception:
        return None


def write_cards(
    lesson_dir: Path, lang: str, feed: Any, uses: list[Any] | None = None
) -> Path | None:
    """cards.json from the lesson's deck (render_lesson calls this after the deck);
    `uses` is the script's routine acts (LessonScript.formulas)."""
    apkg = lesson_dir / "lesson.apkg"
    if not apkg.exists():
        return None
    notes, _ = notes_from_apkg(apkg.read_bytes(), lang)
    if uses:  # the routine acts the lesson was planned with (formulas.py)
        annotate_formulas(notes, uses)
    path = lesson_dir / CARDS
    doc = cards_doc(lesson_dir.name, lang, notes, media_base(feed))
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


# -- reading the deck from storage ----------------------------------------------------

# A lesson's cards don't change once published, except when the lesson is replaced
# (replace.py), which gives it a new version: the version is part of the cache key.
_cache: dict[str, dict[str, Any] | None] = {}


def load_deck(
    cfg: Any, store: Any, lessons: list[str], versions: dict[str, int] | None = None
) -> Deck:
    """The notes of these lessons (in this order), from their cards.json in storage.
    `versions`: lesson id → its version (manifest.version), for lessons past 1."""
    deck = Deck()
    current = media_base(cfg.feed)  # clips live under the feed, wherever it is now
    where = getattr(store, "bucket", None) or str(getattr(store, "root", id(store)))
    where += "/" + (getattr(store, "prefix", "") or "")
    for lid in lessons:
        key = cfg.storage_key("out", lid, CARDS)
        memo = f"{where}{key}#v{(versions or {}).get(lid, 1)}"
        if _cache.get(memo) is None:
            raw = store.get(key)
            _cache[memo] = json.loads(raw) if raw else None
        doc = _cache[memo]
        if doc is None:
            continue
        deck.media[lid] = current or doc.get("media") or ""
        deck.notes += [(lid, n) for n in notes_from_doc(doc)]
    return deck


# -- backfill ------------------------------------------------------------------------


@dataclass
class Backfill:
    lesson: str
    notes: int
    media_uploaded: int
    skipped: str = ""


def backfill_lesson(
    cfg: Any, store: Any, lesson: str, s3: Any | None = None, *, force: bool = False
) -> Backfill:
    """Write cards.json for a published lesson from its deck in storage, and publish its
    clip audio next to the feed (only clips not there yet)."""
    from .publish import put_media

    key = cfg.storage_key("out", lesson, CARDS)
    if store.exists(key) and not force:
        return Backfill(lesson, 0, 0, "has cards.json")
    data = store.get(cfg.storage_key("out", lesson, "lesson.apkg"))
    if data is None:
        return Backfill(lesson, 0, 0, "no lesson.apkg")
    notes, media = notes_from_apkg(data, cfg.lang)
    raw_script = store.get(cfg.storage_key("out", lesson, "script.json"))
    if raw_script:  # the routine acts the lesson was planned with (formulas.py)
        from .schema import FormulaUse

        uses = json.loads(raw_script).get("formulas") or []
        annotate_formulas(notes, [FormulaUse.model_validate(u) for u in uses])
    old = store.get(key) if force else None
    if old:  # keep annotations made since (corvo cloud annotate-formulas)
        kept = {n.guid: n for n in notes_from_doc(json.loads(old))}
        for n in notes:
            if (k := kept.get(n.guid)) is not None:
                n.fields.update({f: k.fields[f] for f in FORMULA_FIELDS if f in k.fields})
                n.produce = n.produce and k.produce
    uploaded = put_media(cfg.feed, media, client=s3)
    doc = cards_doc(lesson, cfg.lang, notes, media_base(cfg.feed))
    store.put(key, json.dumps(doc, ensure_ascii=False, indent=1).encode())
    _cache.clear()
    return Backfill(lesson, len(notes), uploaded)


@dataclass
class Annotated:
    lesson: str
    index: int  # the dialog line (its place among the lesson's sentence notes)
    text: str
    added: dict[str, str]


def annotate_past(
    cfg: Any,
    store: Any,
    lessons: list[str],
    *,
    act: str = "",
    write: bool = False,
    backup: Path | None = None,
) -> list[Annotated]:
    """Annotate published lessons' sentence cards that use a routine act's variant
    (formulas.py), for lessons made before staging: `also` (the main form) and
    `formula_note` only. Card ids, items, the production card and review history are
    left alone. `act`: only groups whose act contains it. With `write`, each changed
    cards.json is first copied as it was to `backup`/<lesson>.cards.json."""
    from .formulas import all_unlocked, find

    uses = [u for u in all_unlocked(cfg.lang) if act.lower() in u.act.lower()]
    out: list[Annotated] = []
    for lesson in lessons:
        key = cfg.storage_key("out", lesson, CARDS)
        raw = store.get(key)
        if raw is None:
            continue
        doc = json.loads(raw)
        changed = False
        line = -1
        for n in doc["notes"]:
            if n["kind"] != "sentence":
                continue
            line += 1  # sentence notes are the dialog lines, in order
            text = n["fields"].get("text", "")
            mine = [u for u in uses if find(u.main, u.unlocked, text)[1]]
            note = Note(n["guid"], n["kind"], n["key"], dict(n["fields"]), n.get("audio"))
            if not mine or not annotate_formulas([note], mine):
                continue
            added = {f: note.fields[f] for f in FORMULA_FIELDS if note.fields.get(f)}
            if all(n["fields"].get(f) == v for f, v in added.items()):
                continue
            n["fields"].update(added)  # only these fields; `produce` stays as it was
            out.append(Annotated(lesson, line, text, added))
            changed = True
        if changed and write:
            assert backup is not None, "a backup directory is required"
            backup.mkdir(parents=True, exist_ok=True)
            (backup / f"{lesson}.{CARDS}").write_bytes(raw)
            store.put(key, json.dumps(doc, ensure_ascii=False, indent=1).encode())
    _cache.clear()
    return out
