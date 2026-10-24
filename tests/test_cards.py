"""Review cards (cards.py): the same notes, GUIDs, and templates as the Anki deck."""

import json
import wave
from pathlib import Path

import genanki
import pytest

from comenius import cards
from comenius.anki import render_anki
from comenius.config import FeedConfig
from comenius.schema import LessonScript
from comenius.state import item_id
from comenius.storage import LocalStorage

ZH = Path(__file__).resolve().parent.parent / "fixtures" / "lessons" / "zh-0001.json"


class FakeClips:
    """Stands in for tts.ClipCache: one short silent WAV per distinct text."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)

    def clip(self, role, lang, text, rate=1.0, context=None, **_) -> Path:
        import hashlib

        path = self.folder / (hashlib.sha1(f"{role}|{text}".encode()).hexdigest()[:24] + ".wav")
        if not path.exists():
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(8000)
                w.writeframes(b"\0\0" * 800)
        return path


def make_deck(script: LessonScript, tmp_path: Path) -> Path:
    lesson_dir = tmp_path / "out" / script.id
    return render_anki(
        script,
        FakeClips(tmp_path / "clips"),
        lesson_dir / "lesson.apkg",
        lesson_dir / "media",
    )


def test_card_ids_are_the_anki_note_guids_and_templates(script, tmp_path):
    apkg = make_deck(script, tmp_path)
    notes, media = cards.notes_from_apkg(apkg.read_bytes(), "es")

    vocab = [n for n in notes if n.kind == "vocab"]
    sentences = [n for n in notes if n.kind == "sentence"]
    assert [n.guid for n in vocab] == [
        genanki.guid_for("comenius", "es", "vocab", w.lemma.lower()) for w in script.new_words
    ]
    assert [n.guid for n in sentences] == [
        genanki.guid_for("comenius", "es", "sentence", line.text) for line in script.dialog
    ]
    first = vocab[0]
    assert first.card_ids() == [f"{first.guid}/0", f"{first.guid}/1"]
    assert cards.split_card_id(first.card_ids()[1]) == (first.guid, 1)
    assert first.fields["word"] == script.new_words[0].lemma
    assert first.fields["meaning"] == script.new_words[0].gloss
    assert first.item == item_id("es", "word", script.new_words[0].lemma)
    assert sentences[0].fields["translation"] == script.dialog[0].translation
    assert sentences[0].item == item_id("es", "phrase", script.dialog[0].text)
    # Every note has its clip, and the clips are in the deck's media.
    assert all(n.audio and n.audio in media for n in notes)

    # The deck itself has two cards per note, ords 0 and 1, as the page does.
    import sqlite3
    import zipfile

    with zipfile.ZipFile(apkg) as z:
        (tmp_path / "c.anki2").write_bytes(z.read("collection.anki2"))
    db = sqlite3.connect(tmp_path / "c.anki2")
    rows = db.execute("SELECT n.guid, c.ord FROM cards c JOIN notes n ON n.id = c.nid").fetchall()
    assert {f"{g}/{o}" for g, o in rows} == {cid for n in notes for cid in n.card_ids()}


def test_mandarin_cards_carry_pinyin_for_the_answer_side(tmp_path):
    script = LessonScript.model_validate_json(ZH.read_text(encoding="utf-8"))
    notes, _ = cards.notes_from_apkg(make_deck(script, tmp_path).read_bytes(), "zh")
    vocab = next(n for n in notes if n.kind == "vocab")
    sentence = next(n for n in notes if n.kind == "sentence")
    assert vocab.fields["pinyin"] == script.new_words[0].pinyin
    assert sentence.fields["pinyin"] == script.dialog[0].pinyin
    assert "form" not in vocab.fields


def test_write_cards_and_backfill(script, tmp_path):
    apkg = make_deck(script, tmp_path)
    feed = FeedConfig(bucket="b", region="us-east-2", prefix="feeds/x")
    path = cards.write_cards(apkg.parent, "es", feed)
    doc = json.loads(path.read_text())
    assert doc["media"] == "https://b.s3.us-east-2.amazonaws.com/feeds/x/media/"
    assert doc["lesson"] == script.id and len(doc["notes"]) == len(script.new_words + script.dialog)

    # Backfill: a published lesson with a deck in storage but no cards.json.
    from comenius.config import Config

    store = LocalStorage(tmp_path / "store")
    cfg = Config(course="learner-es", feed=feed)
    store.put(cfg.storage_key("out", script.id, "lesson.apkg"), apkg.read_bytes())

    class S3:
        def __init__(self):
            self.put = []

        def put_object(self, **kw):
            self.put.append(kw["Key"])

    s3 = S3()
    b = cards.backfill_lesson(cfg, store, script.id, s3)
    assert b.notes == len(doc["notes"]) and b.media_uploaded == len(s3.put) > 0
    assert all(k.startswith("feeds/x/media/comenius_") for k in s3.put)
    stored = json.loads(store.get(cfg.storage_key("out", script.id, cards.CARDS)))
    assert stored == doc
    assert cards.backfill_lesson(cfg, store, script.id, s3).skipped == "has cards.json"

    deck = cards.load_deck(cfg, store, [script.id, "es-0099"])
    assert len(deck.notes) == len(doc["notes"]) and deck.media[script.id] == doc["media"]


@pytest.mark.parametrize("guid", ["kby/g%T5Lf", "abc", "a/b/c"])
def test_card_ids_split_from_the_right(guid):
    assert cards.split_card_id(cards.card_id(guid, 1)) == (guid, 1)
