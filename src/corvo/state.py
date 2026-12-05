"""Learner state: which lessons you've done, what they taught, and what's due for review.

SQLite, one database per course (learner × language). Lessons are numbered in the
order they're recorded, separately for each language (`lang_seq`), and review is
scheduled in lessons rather than days: an item comes back after
REVIEW_INTERVALS[stage] more lessons in its language, and each review moves it
to the next stage. Past the last stage an item is considered known and stops
being scheduled. That's the exposure signal; flashcard reviews on the lesson page
(recall.py) adjust it when planning: items you keep forgetting come back sooner,
items you know well less often.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from . import recycle
from .langs import fold_accents, get_language
from .schema import LessonScript, ReviewItem, SubstitutionDrill

REVIEW_INTERVALS = [1, 2, 4, 8, 16]  # lessons until the next review, by stage

ItemKind = Literal["grammar", "word", "phrase", "cue"]
# "cue": a noun used as a noun-drill cue (gender, measure word). Only exposures are
# recorded for cues (role "cue"), never an item: they aren't taught words, but the
# planner spaces out the ones it picks (gender_cues) by when they were last drilled.

SCHEMA = """
CREATE TABLE IF NOT EXISTS lessons (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    id          TEXT UNIQUE NOT NULL,
    lang        TEXT NOT NULL,
    title       TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    script_json TEXT NOT NULL,
    lang_seq    INTEGER
);
CREATE TABLE IF NOT EXISTS items (
    id          TEXT PRIMARY KEY,
    lang        TEXT NOT NULL,
    kind        TEXT NOT NULL,
    answer      TEXT NOT NULL,
    prompt_en   TEXT NOT NULL,
    first_seq   INTEGER NOT NULL,
    stage       INTEGER NOT NULL,
    due_seq     INTEGER
);
CREATE TABLE IF NOT EXISTS queue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    lang        TEXT NOT NULL,
    kind        TEXT NOT NULL,
    text        TEXT NOT NULL,
    lessons     INTEGER NOT NULL,
    added_at    TEXT NOT NULL,
    removed     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS exposures (
    item_id     TEXT NOT NULL,
    lesson_seq  INTEGER NOT NULL,
    role        TEXT NOT NULL,
    PRIMARY KEY (item_id, lesson_seq, role)
);
CREATE TABLE IF NOT EXISTS grammar_srs (
    item_id     TEXT PRIMARY KEY,
    lang        TEXT NOT NULL,
    stability   REAL NOT NULL,
    due_seq     INTEGER NOT NULL,
    last_seq    INTEGER NOT NULL,
    reps        INTEGER NOT NULL DEFAULT 0,
    lapses      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS extras (
    id          TEXT PRIMARY KEY,
    lang        TEXT NOT NULL,
    of_id       TEXT NOT NULL,
    format      TEXT NOT NULL,
    title       TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    script_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS extra_exposures (
    item_id     TEXT NOT NULL,
    extra_id    TEXT NOT NULL,
    role        TEXT NOT NULL,
    PRIMARY KEY (item_id, extra_id, role)
);
"""
# grammar_srs: taught grammar points as spaced-repetition items (recycle.py), scheduled
# in lessons. Assumed (placement) points have no row: they're never recycled.
#
# extras / extra_exposures: extra listening (extras.py). What an extra used ("used": a
# known word, phrase or grammar point heard again; "new": a word it glossed) is logged
# here, apart from `exposures`, and changes no schedule: as in a lesson, hearing a known
# item again in new material never advances its stage (only being prompted for it in a
# lesson's review does), and an extra's glossed word isn't taught (no build-up, drills or
# flashcard), so it doesn't become a known word. Nothing depends on an optional extra
# being heard.


class Item(BaseModel):
    id: str
    lang: str
    kind: ItemKind
    answer: str
    prompt_en: str
    first_seq: int
    stage: int
    due_seq: int | None


class LessonRecord(BaseModel):
    seq: int
    id: str
    title: str
    topic: str
    recorded_at: str


QueueKind = Literal["situation", "words"]


class QueueEntry(BaseModel):
    """Something you want to work toward: a situation (a series of lessons) or words."""

    id: int
    lang: str
    kind: QueueKind
    text: str
    lessons: int
    added_at: str
    done: int = 0  # lessons recorded on this situation, or queued words now known
    total: int = 0  # lessons wanted, or number of words

    @property
    def complete(self) -> bool:
        return self.done >= self.total

    def words(self) -> list[str]:
        return [w.strip() for w in self.text.split(",") if w.strip()]


def item_id(lang: str, kind: ItemKind, key: str) -> str:
    """Stable id; phrases are keyed by normalized text so punctuation and case don't split them."""
    if kind == "phrase":
        key = fold_accents(get_language(lang).strip_punct(key).lower())
    elif kind in ("word", "cue"):
        key = key.lower()
    return f"{lang}:{kind}:{key}"


def _noun_cues(script: LessonScript) -> list[str]:
    """The cue nouns of a script's noun drills (gender, measure word), normalized; and
    the noun review items (script.noun_items) used as cues in any substitution drill
    (FSI plans fold them into a replacement drill)."""
    lng = get_language(script.lang)
    mode = lng.noun_drill.mode
    review = {lng.strip_punct(i.noun).lower() for i in script.noun_items}
    cues = [
        cue
        for d in script.drills
        if isinstance(d, SubstitutionDrill)
        for item in d.items
        if (cue := lng.strip_punct(item.cue).lower())
        and (d.mode == mode or cue in review or _cue_has_noun(lng, cue, review))
    ]
    return [c for c in dict.fromkeys(cues) if c]


def _cue_has_noun(lng, cue: str, nouns: set[str]) -> str | None:
    """A replacement cue that carries a review noun with something else ("las llaves",
    "三张桌子"): the noun it carries."""
    if not nouns:
        return None
    spaced = lng.pack.hooks.tokenizer == "spaces"
    return next((n for n in nouns if (lng.contains(cue, n) if spaced else n in cue)), None)


def _record_cues(db: sqlite3.Connection, script: LessonScript, seq: int) -> None:
    lng = get_language(script.lang)
    review = {lng.strip_punct(i.noun).lower() for i in script.noun_items}
    keys = []
    for c in _noun_cues(script):
        keys.append(c if c in review else (_cue_has_noun(lng, c, review) or c))
    db.executemany(
        "INSERT OR IGNORE INTO exposures VALUES (?,?,?)",
        [(item_id(script.lang, "cue", c), seq, "cue") for c in dict.fromkeys(keys)],
    )
    # Earlier grammar points drilled in this lesson's review groups.
    db.executemany(
        "INSERT OR IGNORE INTO exposures VALUES (?,?,?)",
        [(item_id(script.lang, "grammar", g), seq, "drilled") for g in script.review_points],
    )


def _backfill_cues(db: sqlite3.Connection) -> None:
    """Cue exposures for lessons recorded before cues were tracked (read from their scripts)."""
    if db.execute("SELECT 1 FROM exposures WHERE role = 'cue' LIMIT 1").fetchone():
        return
    for seq, script_json in db.execute(
        "SELECT lang_seq, script_json FROM lessons WHERE lang_seq IS NOT NULL"
    ).fetchall():
        try:
            script = LessonScript.model_validate_json(script_json)
        except ValueError:
            continue
        _record_cues(db, script, seq)


def _due(seq: int, stage: int) -> int | None:
    return seq + REVIEW_INTERVALS[stage] if stage < len(REVIEW_INTERVALS) else None


def _introduce(
    db: sqlite3.Connection, script: LessonScript, seq: int, kept: set[str] | None = None
) -> None:
    """Record what lesson `seq` teaches: its grammar points, new words and dialog lines.
    A new item starts at stage 0; one known already is "used" (seen again in new
    material, which doesn't advance its stage), except one in `kept`: an item the
    lesson's earlier version introduced (replace_lesson), which stays its "new" item."""
    kept = set(kept or ())

    def introduce(kind: ItemKind, key: str, answer: str, prompt_en: str) -> None:
        iid = item_id(script.lang, kind, key)
        existing = db.execute("SELECT first_seq FROM items WHERE id = ?", (iid,)).fetchone()
        if existing is None:
            db.execute(
                "INSERT INTO items VALUES (?,?,?,?,?,?,?,?)",
                (iid, script.lang, kind, answer, prompt_en, seq, 0, _due(seq, 0)),
            )
            if kind == "grammar":
                _put_card(db, script.lang, recycle.new_card(key, seq), insert_only=True)
            role = "new"
        elif iid in kept:
            kept.discard(iid)
            role = "new"  # the new version teaches it too, in its own words
            db.execute("UPDATE items SET prompt_en = ? WHERE id = ?", (prompt_en, iid))
        else:
            role = "used"
            # An assumed word (intake) gets its English from the first lesson using it.
            db.execute(
                "UPDATE items SET prompt_en = ? WHERE id = ? AND first_seq = 0 "
                "AND prompt_en = answer",
                (prompt_en, iid),
            )
        db.execute("INSERT OR IGNORE INTO exposures VALUES (?,?,?)", (iid, seq, role))

    for g in script.grammar_points:
        introduce("grammar", g, g, g)
    for w in script.new_words:
        introduce("word", w.lemma, w.lemma, w.gloss)
    for line in script.dialog:
        introduce("phrase", line.text, line.text, line.translation)


def _put_card(
    db: sqlite3.Connection, lang: str, card: recycle.GrammarCard, insert_only: bool = False
) -> None:
    verb = "INSERT OR IGNORE" if insert_only else "INSERT OR REPLACE"
    db.execute(
        f"{verb} INTO grammar_srs VALUES (?,?,?,?,?,?,?)",
        (
            item_id(lang, "grammar", card.point),
            lang,
            card.stability,
            card.due_seq,
            card.last_seq,
            card.reps,
            card.lapses,
        ),
    )


def _get_cards(db: sqlite3.Connection, lang: str) -> dict[str, recycle.GrammarCard]:
    prefix = item_id(lang, "grammar", "")
    rows = db.execute(
        "SELECT item_id, stability, due_seq, last_seq, reps, lapses FROM grammar_srs "
        "WHERE lang = ?",
        (lang,),
    ).fetchall()
    return {
        r[0][len(prefix) :]: recycle.GrammarCard(r[0][len(prefix) :], *tuple(r)[1:]) for r in rows
    }


def _record_recycled(db: sqlite3.Connection, script: LessonScript, seq: int) -> None:
    """The earlier points lesson `seq` recycled (script.review_points) move on in their
    schedule; those it recycled after a lapse (script.lapsed_points) lose stability."""
    cards = _get_cards(db, script.lang)
    lapsed = set(script.lapsed_points)
    for g in dict.fromkeys(script.review_points):
        card = cards.get(g)
        if card is None:  # e.g. a point only assumed at placement: start it now
            card = recycle.new_card(g, seq)
            _put_card(db, script.lang, card)
            continue
        if card.last_seq >= seq:
            continue
        _put_card(db, script.lang, recycle.recycled(card, seq, lapsed=g in lapsed))


def _seed_grammar_srs(db: sqlite3.Connection) -> None:
    """Migration: schedule the points taught before grammar recycling existed (and any
    taught point without a row), staggered so the backlog doesn't flood one lesson
    (recycle.seed). Last practised: the lesson that taught it or a later review group."""
    rows = db.execute(
        "SELECT i.id, i.lang, i.answer, i.first_seq FROM items i "
        "LEFT JOIN grammar_srs g ON g.item_id = i.id "
        "WHERE i.kind = 'grammar' AND i.first_seq > 0 AND g.item_id IS NULL "
        "ORDER BY i.lang, i.first_seq, i.id"
    ).fetchall()
    by_lang: dict[str, list[tuple[str, int]]] = {}
    for iid, lang, point, first in rows:
        (drilled,) = db.execute(
            "SELECT MAX(lesson_seq) FROM exposures WHERE item_id = ? AND role = 'drilled'",
            (iid,),
        ).fetchone()
        by_lang.setdefault(lang, []).append((point, max(first, drilled or 0)))
    for lang, points in by_lang.items():
        for card in recycle.seed(points, _next_seq(db, lang)):
            _put_card(db, lang, card, insert_only=True)


def _taught_ids(script: LessonScript) -> set[str]:
    """The item ids `_introduce` records for a script."""
    lang = script.lang
    return (
        {item_id(lang, "grammar", g) for g in script.grammar_points}
        | {item_id(lang, "word", w.lemma) for w in script.new_words}
        | {item_id(lang, "phrase", line.text) for line in script.dialog}
    )


def _next_seq(db: sqlite3.Connection, lang: str) -> int:
    (last,) = db.execute(
        "SELECT COALESCE(MAX(lang_seq), 0) FROM lessons WHERE lang = ?", (lang,)
    ).fetchone()
    return last + 1


def _number_lessons_per_language(db: sqlite3.Connection) -> None:
    """Migrate a database from one lesson counter across languages to one per language.

    Before courses, `seq` counted every lesson, so in a database with two languages
    one language's lessons brought the other's reviews due early. Lessons get a
    `lang_seq`, and items and exposures are renumbered onto it. Each item's due
    lesson keeps its distance from the lesson that last scheduled it (its newest
    "new" or "review" exposure). A single-language database is unchanged apart from
    the new column, since its two counters agree.
    """
    if "lang_seq" not in {r[1] for r in db.execute("PRAGMA table_info(lessons)")}:
        db.execute("ALTER TABLE lessons ADD COLUMN lang_seq INTEGER")
    pending = db.execute("SELECT seq, lang FROM lessons WHERE lang_seq IS NULL ORDER BY seq")
    renumber: dict[tuple[str, int], int] = {}
    for seq, lang in pending.fetchall():
        n = _next_seq(db, lang)
        db.execute("UPDATE lessons SET lang_seq = ? WHERE seq = ?", (n, seq))
        renumber[(lang, seq)] = n
    if all(seq == n for (_, seq), n in renumber.items()):
        return

    item_lang = dict(db.execute("SELECT id, lang FROM items").fetchall())
    exposures = db.execute("SELECT item_id, lesson_seq, role FROM exposures").fetchall()
    anchor: dict[str, int] = {}  # item -> global seq of the lesson that last scheduled it
    for iid, seq, role in exposures:
        if role in ("new", "review"):
            anchor[iid] = max(anchor.get(iid, 0), seq)

    def new(iid: str, seq: int) -> int:
        return renumber.get((item_lang.get(iid, ""), seq), seq)

    db.execute("DELETE FROM exposures")
    db.executemany(
        "INSERT OR IGNORE INTO exposures VALUES (?,?,?)",
        [(iid, new(iid, seq), role) for iid, seq, role in exposures],
    )
    for iid, first, due in db.execute("SELECT id, first_seq, due_seq FROM items").fetchall():
        if due is not None and iid in anchor:
            due = due - anchor[iid] + new(iid, anchor[iid])
        db.execute(
            "UPDATE items SET first_seq = ?, due_seq = ? WHERE id = ?", (new(iid, first), due, iid)
        )


class LearnerState:
    def __init__(self, path: Path) -> None:
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)
            _number_lessons_per_language(db)
            _backfill_cues(db)
            _seed_grammar_srs(db)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        finally:
            db.close()

    # -- recording ---------------------------------------------------------------

    def record_lesson(self, script: LessonScript) -> int:
        """Record a lesson as done. Returns its number among this language's lessons.
        Errors if already recorded."""
        with self._db() as db:
            if db.execute("SELECT 1 FROM lessons WHERE id = ?", (script.id,)).fetchone():
                raise ValueError(f"lesson {script.id} is already recorded")
            seq = _next_seq(db, script.lang)
            db.execute(
                "INSERT INTO lessons (id, lang, title, recorded_at, script_json, lang_seq) "
                "VALUES (?,?,?,?,?,?)",
                (
                    script.id,
                    script.lang,
                    script.title,
                    datetime.now(UTC).isoformat(timespec="seconds"),
                    script.model_dump_json(),
                    seq,
                ),
            )
            _introduce(db, script, seq)
            _record_cues(db, script, seq)
            _record_recycled(db, script, seq)

            # Review items prompted in this lesson advance a stage.
            for r in script.review:
                iid = item_id(script.lang, "phrase", r.answer)
                row = db.execute("SELECT stage FROM items WHERE id = ?", (iid,)).fetchone()
                if row is None:
                    iid = item_id(script.lang, "word", r.answer)
                    row = db.execute("SELECT stage FROM items WHERE id = ?", (iid,)).fetchone()
                if row is None:
                    continue  # review of something not tracked (e.g. hand-written fixture)
                stage = row["stage"] + 1
                db.execute(
                    "UPDATE items SET stage = ?, due_seq = ? WHERE id = ?",
                    (stage, _due(seq, stage), iid),
                )
                db.execute("INSERT OR IGNORE INTO exposures VALUES (?,?,?)", (iid, seq, "review"))
            return seq

    def replace_lesson(self, script: LessonScript) -> int:
        """Swap a recorded lesson's script for a new version of it (replace.py), keeping
        its number. The new version comes from the same spec, so it teaches the same
        grammar and asks the same review items (their stages stay as they are); what it
        introduces can differ: items only the old version introduced, and nothing
        later used, are forgotten, the new version's are introduced at this lesson's
        number, and the noun-drill cues are recorded again. Returns the lesson number."""
        prefix = f"{script.lang}:"
        with self._db() as db:
            row = db.execute(
                "SELECT lang_seq FROM lessons WHERE id = ? AND lang = ?", (script.id, script.lang)
            ).fetchone()
            if row is None:
                raise ValueError(f"lesson {script.id} isn't recorded")
            seq = row["lang_seq"]
            introduced = {
                r[0]
                for r in db.execute(
                    "SELECT id FROM items WHERE lang = ? AND first_seq = ?", (script.lang, seq)
                )
            }
            # Everything this lesson recorded except its reviews (the same in both versions).
            db.execute(
                "DELETE FROM exposures WHERE lesson_seq = ? AND role != 'review' "
                "AND substr(item_id, 1, ?) = ?",
                (seq, len(prefix), prefix),
            )
            new = _taught_ids(script)
            for iid in introduced - new:
                (later,) = db.execute(
                    "SELECT MIN(lesson_seq) FROM exposures WHERE item_id = ?", (iid,)
                ).fetchone()
                if later is None:
                    db.execute("DELETE FROM items WHERE id = ?", (iid,))
                else:  # a later lesson used it: that's where it's from now
                    db.execute("UPDATE items SET first_seq = ? WHERE id = ?", (later, iid))
            _introduce(db, script, seq, kept=introduced & new)
            _record_cues(db, script, seq)
            db.execute(
                "UPDATE lessons SET title = ?, script_json = ? WHERE id = ?",
                (script.title, script.model_dump_json(), script.id),
            )
            return seq

    # -- extra listening (extras.py) ------------------------------------------------

    def record_extra(self, script: LessonScript) -> dict[str, int]:
        """Record a published extra and log what it used (see the extra_exposures note
        above): known words and lesson lines heard again, grammar points it used, and
        the words it glossed. Changes no schedule. Returns counts per role."""
        assert script.extra is not None
        lang = script.lang
        lng = get_language(lang)
        text = " ".join(d.text for d in script.dialog)
        folded = fold_accents(lng.strip_punct(text).lower())
        rows: list[tuple[str, str, str]] = []
        with self._db() as db:
            if db.execute("SELECT 1 FROM extras WHERE id = ?", (script.id,)).fetchone():
                raise ValueError(f"extra {script.id} is already recorded")
            db.execute(
                "INSERT INTO extras VALUES (?,?,?,?,?,?,?)",
                (
                    script.id, lang, script.extra.of, script.extra.format, script.title,
                    datetime.now(UTC).isoformat(timespec="seconds"), script.model_dump_json(),
                ),
            )  # fmt: skip
            new = {fold_accents(w.lemma.lower()) for w in script.new_words}
            for r in db.execute(
                "SELECT id, kind, answer FROM items WHERE lang = ? AND kind IN ('word', 'phrase')",
                (lang,),
            ).fetchall():
                if r["kind"] == "word":
                    if fold_accents(r["answer"].lower()) in new:
                        continue
                    hit = lng.has_word([r["answer"]], text)
                else:
                    phrase = fold_accents(lng.strip_punct(r["answer"]).lower())
                    hit = len(phrase) > 3 and phrase in folded
                if hit:
                    rows.append((r["id"], script.id, "used"))
            tags = {g for line in script.dialog for g in line.grammar_tags}
            rows += [(item_id(lang, "grammar", g), script.id, "used") for g in sorted(tags)]
            rows += [(item_id(lang, "word", w.lemma), script.id, "new") for w in script.new_words]
            db.executemany("INSERT OR IGNORE INTO extra_exposures VALUES (?,?,?)", rows)
        out: dict[str, int] = {}
        for _, _, role in rows:
            out[role] = out.get(role, 0) + 1
        return out

    def extras(self, lang: str) -> list[dict[str, Any]]:
        """Recorded extras, oldest first: id, of, format, title, script (LessonScript)."""
        with self._db() as db:
            rows = db.execute(
                "SELECT id, of_id, format, title, recorded_at, script_json FROM extras "
                "WHERE lang = ? ORDER BY recorded_at, id",
                (lang,),
            ).fetchall()
        return [
            {
                "id": r["id"], "of": r["of_id"], "format": r["format"], "title": r["title"],
                "recorded_at": r["recorded_at"],
                "script": LessonScript.model_validate_json(r["script_json"]),
            }
            for r in rows
        ]  # fmt: skip

    def extra_exposures(self, extra: str) -> list[tuple[str, str]]:
        """(item id, role) of what one extra used."""
        with self._db() as db:
            return [
                (r[0], r[1])
                for r in db.execute(
                    "SELECT item_id, role FROM extra_exposures WHERE extra_id = ? ORDER BY 1",
                    (extra,),
                )
            ]

    def assume_grammar(self, lang: str, point_ids: list[str]) -> int:
        """Mark syllabus points as already known (placement). They're never scheduled."""
        done = len(REVIEW_INTERVALS)
        added = 0
        with self._db() as db:
            for g in point_ids:
                cur = db.execute(
                    "INSERT OR IGNORE INTO items VALUES (?,?,?,?,?,?,?,?)",
                    (item_id(lang, "grammar", g), lang, "grammar", g, g, 0, done, None),
                )
                added += cur.rowcount
        return added

    def forget_assumed_grammar(self, lang: str, point_ids: list[str]) -> int:
        """Un-assume syllabus points that were only assumed known (never taught in a
        lesson: first_seq 0), so the planner teaches them. Taught points stay."""
        ids = [item_id(lang, "grammar", g) for g in point_ids]
        if not ids:
            return 0
        with self._db() as db:
            marks = ",".join("?" * len(ids))
            cur = db.execute(
                f"DELETE FROM items WHERE kind = 'grammar' AND first_seq = 0 AND id IN ({marks}) "
                "AND id NOT IN (SELECT item_id FROM exposures)",
                ids,
            )
            return cur.rowcount

    def assume_words(self, lang: str, words: list[str]) -> int:
        """Mark words (dictionary forms) as already known, e.g. from an intake. Like
        assumed grammar they're never scheduled; lessons count them as known."""
        done = len(REVIEW_INTERVALS)
        added = 0
        with self._db() as db:
            for w in dict.fromkeys(w.strip() for w in words if w.strip()):
                cur = db.execute(
                    "INSERT OR IGNORE INTO items VALUES (?,?,?,?,?,?,?,?)",
                    (item_id(lang, "word", w), lang, "word", w, w, 0, done, None),
                )
                added += cur.rowcount
        return added

    # -- queries -----------------------------------------------------------------

    def lessons(self, lang: str) -> list[LessonRecord]:
        with self._db() as db:
            rows = db.execute(
                "SELECT lang_seq, id, title, recorded_at, script_json FROM lessons "
                "WHERE lang = ? ORDER BY lang_seq",
                (lang,),
            ).fetchall()
        return [
            LessonRecord(
                seq=r["lang_seq"],
                id=r["id"],
                title=r["title"],
                topic=LessonScript.model_validate_json(r["script_json"]).topic,
                recorded_at=r["recorded_at"],
            )
            for r in rows
        ]

    def dialogs(self, lang: str) -> list[list[str]]:
        """Each recorded lesson's dialog lines, in lesson order (formulas.plan)."""
        with self._db() as db:
            rows = db.execute(
                "SELECT script_json FROM lessons WHERE lang = ? ORDER BY lang_seq", (lang,)
            ).fetchall()
        return [
            [line.text for line in LessonScript.model_validate_json(r["script_json"]).dialog]
            for r in rows
        ]

    def sentences(self, lang: str) -> list[str]:
        """Every target-language sentence of the recorded lessons: dialog lines and drill
        answers (forms.plan_forms: which of a point's forms were practised)."""
        from .schema import ResponseDrill, SubstitutionDrill, TransformationDrill, TranslationDrill

        with self._db() as db:
            rows = db.execute(
                "SELECT script_json FROM lessons WHERE lang = ? ORDER BY lang_seq", (lang,)
            ).fetchall()
        out: list[str] = []
        for r in rows:
            try:
                script = LessonScript.model_validate_json(r["script_json"])
            except ValueError:
                continue
            out += [line.text for line in script.dialog]
            for d in script.drills:
                if isinstance(d, SubstitutionDrill | ResponseDrill | TransformationDrill):
                    out += [it.answer for it in d.items]
                elif isinstance(d, TranslationDrill):
                    out += [it.answers[0] for it in d.items if it.answers]
        return out

    # -- queue ---------------------------------------------------------------------

    def queue_add(self, lang: str, kind: QueueKind, text: str, lessons: int = 1) -> int:
        with self._db() as db:
            cur = db.execute(
                "INSERT INTO queue (lang, kind, text, lessons, added_at) VALUES (?,?,?,?,?)",
                (lang, kind, text, lessons, datetime.now(UTC).isoformat(timespec="seconds")),
            )
            assert cur.lastrowid is not None
            return cur.lastrowid

    def queue_remove(self, entry_id: int) -> None:
        with self._db() as db:
            if db.execute("UPDATE queue SET removed = 1 WHERE id = ?", (entry_id,)).rowcount != 1:
                raise ValueError(f"no queue entry {entry_id}")

    def queue(self, lang: str) -> list[QueueEntry]:
        """Active entries in the order added, with progress filled in."""
        with self._db() as db:
            rows = db.execute(
                "SELECT id, lang, kind, text, lessons, added_at FROM queue "
                "WHERE lang = ? AND removed = 0 ORDER BY id",
                (lang,),
            ).fetchall()
        topics = [lesson.topic for lesson in self.lessons(lang)]
        known = {w.lower() for w in self.known_words(lang)}
        entries = []
        for r in rows:
            e = QueueEntry(**dict(r))
            if e.kind == "situation":
                e.done, e.total = topics.count(e.text), e.lessons
            else:
                words = e.words()
                e.done, e.total = sum(w.lower() in known for w in words), len(words)
            entries.append(e)
        return entries

    def next_seq(self, lang: str) -> int:
        """Number the next `lang` lesson will get. Review intervals count lessons in the
        same language, so another language's lessons never bring these items due."""
        with self._db() as db:
            return _next_seq(db, lang)

    def items(self, lang: str, kind: ItemKind) -> list[Item]:
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM items WHERE lang = ? AND kind = ? ORDER BY first_seq, id",
                (lang, kind),
            ).fetchall()
        return [Item(**dict(r)) for r in rows]

    def known_grammar(self, lang: str) -> set[str]:
        return {i.answer for i in self.items(lang, "grammar")}

    def known_words(self, lang: str) -> list[str]:
        return [i.answer for i in self.items(lang, "word")]

    def cue_history(self, lang: str) -> dict[str, int]:
        """Noun-drill cue (lowercase noun) -> the last lesson number it was drilled in."""
        prefix = item_id(lang, "cue", "")
        with self._db() as db:
            rows = db.execute(
                "SELECT item_id, MAX(lesson_seq) FROM exposures WHERE role = 'cue' "
                "AND substr(item_id, 1, ?) = ? GROUP BY item_id",
                (len(prefix), prefix),
            ).fetchall()
        return {r[0][len(prefix) :]: r[1] for r in rows}

    def cue_exposures(self, lang: str) -> dict[str, list[int]]:
        """Noun-drill cue (lowercase noun) -> every lesson number it was drilled in."""
        prefix = item_id(lang, "cue", "")
        out: dict[str, list[int]] = {}
        with self._db() as db:
            rows = db.execute(
                "SELECT item_id, lesson_seq FROM exposures WHERE role = 'cue' "
                "AND substr(item_id, 1, ?) = ? ORDER BY lesson_seq",
                (len(prefix), prefix),
            ).fetchall()
        for iid, seq in rows:
            out.setdefault(iid[len(prefix) :], []).append(seq)
        return out

    def grammar_practiced(self, lang: str) -> dict[str, int]:
        """Grammar points taught in a lesson -> the last lesson that taught or drilled
        them (review groups). Points only assumed at placement are left out."""
        prefix = item_id(lang, "grammar", "")
        with self._db() as db:
            taught = db.execute(
                "SELECT answer, first_seq FROM items WHERE lang = ? AND kind = 'grammar' "
                "AND first_seq > 0",
                (lang,),
            ).fetchall()
            drilled = db.execute(
                "SELECT item_id, MAX(lesson_seq) FROM exposures WHERE role = 'drilled' "
                "AND substr(item_id, 1, ?) = ? GROUP BY item_id",
                (len(prefix), prefix),
            ).fetchall()
        out = {r[0]: r[1] for r in taught}
        for iid, seq in drilled:
            g = iid[len(prefix) :]
            if g in out:
                out[g] = max(out[g], seq)
        return out

    def grammar_schedule(self, lang: str) -> list[recycle.GrammarCard]:
        """Each taught grammar point's recycling schedule (recycle.py), soonest due first."""
        with self._db() as db:
            cards = _get_cards(db, lang)
        return sorted(cards.values(), key=lambda c: (c.due_seq, c.point))

    def grammar_lines(self, lang: str) -> dict[str, list[str]]:
        """Grammar point -> the phrase item ids of the dialog lines tagged with it
        (grammar_tags), whose flashcards are the point's lapse signal."""
        out: dict[str, list[str]] = {}
        with self._db() as db:
            rows = db.execute(
                "SELECT script_json FROM lessons WHERE lang = ? ORDER BY lang_seq", (lang,)
            ).fetchall()
        for (script_json,) in rows:
            try:
                script = LessonScript.model_validate_json(script_json)
            except ValueError:
                continue
            for line in script.dialog:
                for g in line.grammar_tags:
                    out.setdefault(g, []).append(item_id(lang, "phrase", line.text))
        return out

    def due(self, lang: str, limit: int, recall: dict[str, Any] | None = None) -> list[Item]:
        """Phrases and words due by the next lesson, most overdue first.

        `recall` (item id → recall.ItemRecall, from flashcard reviews) adjusts the
        exposure schedule: struggling items are due now and come first, even past the
        last stage; well-known items come up one interval later. Items without reviews
        keep the exposure schedule.
        """
        recall = recall or {}
        upcoming = self.next_seq(lang)
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM items WHERE lang = ? AND kind IN ('phrase', 'word')",
                (lang,),
            ).fetchall()
        picked: list[tuple[int, int, str, int, Item]] = []
        for row in rows:
            item = Item(**dict(row))
            r = recall.get(item.id)
            due = item.due_seq
            if r is not None and r.struggling:
                picked.append((0, min(due or upcoming, upcoming), item.kind, item.first_seq, item))
                continue
            if due is None:
                continue
            if r is not None and r.known:
                due += REVIEW_INTERVALS[min(item.stage, len(REVIEW_INTERVALS) - 1)]
            if due <= upcoming:
                picked.append((1, due, item.kind, item.first_seq, item))  # phrases before words
        picked.sort(key=lambda p: (p[0], p[1], p[2], p[3], p[4].id))
        return [p[4] for p in picked[:limit]]

    def due_review_items(
        self, lang: str, limit: int, recall: dict[str, Any] | None = None
    ) -> list[ReviewItem]:
        lessons_by_seq = {lesson.seq: lesson.id for lesson in self.lessons(lang)}
        # first_seq 0: assumed at placement, not taught in a lesson.
        return [
            ReviewItem(
                prompt_en=i.prompt_en,
                answer=i.answer,
                source_lesson=lessons_by_seq.get(i.first_seq),
            )
            for i in self.due(lang, limit, recall)
        ]
