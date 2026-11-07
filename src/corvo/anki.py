"""Anki deck export (genanki).

Note GUIDs are derived from language + content, so re-exporting a lesson, or
meeting the same word in a later lesson, updates notes instead of duplicating.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import genanki

from .audio import clip_to_mp3
from .langs import get_language
from .schema import NO_CONTEXT, LessonScript, SpeechContext, VoiceRole
from .tts import ClipCache

CSS = """
.card { font-family: -apple-system, Helvetica, Arial, sans-serif; font-size: 22px;
        text-align: center; color: #1d1d1f; background: #fff; }
.target { font-size: 30px; font-weight: 600; }
.meaning { color: #444; }
.pinyin { color: #555; font-size: 20px; }
.meta { font-size: 13px; color: #888; margin-top: 12px; }
.nightMode .card, .card.nightMode { color: #eee; background: #1e1e1e; }
.nightMode .meaning { color: #bbb; }
"""

VOCAB_MODEL = genanki.Model(
    1_607_392_011,
    "Comenius Vocab",
    fields=[{"name": n} for n in ("Word", "Form", "Meaning", "POS", "Audio", "Lesson")],
    templates=[
        {
            "name": "Recognition",
            "qfmt": '<div class="target">{{Word}}</div>{{Audio}}',
            "afmt": '{{FrontSide}}<hr id="answer"><div class="meaning">{{Meaning}}</div>'
            '<div class="meta">{{#Form}}{{Form}} · {{/Form}}{{POS}}</div>',
        },
        {
            "name": "Production",
            "qfmt": '<div class="meaning">{{Meaning}}</div>',
            "afmt": '{{FrontSide}}<hr id="answer"><div class="target">{{Word}}</div>{{Audio}}'
            '<div class="meta">{{#Form}}{{Form}} · {{/Form}}{{POS}}</div>',
        },
    ],
    css=CSS,
)

SENTENCE_MODEL = genanki.Model(
    1_607_392_012,
    "Comenius Sentence",
    fields=[{"name": n} for n in ("Text", "Translation", "Audio", "Lesson")],
    templates=[
        {
            "name": "Listening",
            "qfmt": '{{Audio}}<div class="meta">Listen. What does it mean?</div>',
            "afmt": '{{FrontSide}}<hr id="answer"><div class="target">{{Text}}</div>'
            '<div class="meaning">{{Translation}}</div>',
        },
        {
            "name": "Production",
            "qfmt": '<div class="meaning">{{Translation}}</div>',
            "afmt": '{{FrontSide}}<hr id="answer"><div class="target">{{Text}}</div>{{Audio}}',
        },
    ],
    css=CSS,
)


# Chinese note types add a Pinyin field. They're separate models (new ids) so the
# Spanish note types, already in people's collections, never change shape.
VOCAB_PINYIN_MODEL = genanki.Model(
    1_607_392_013,
    "Comenius Vocab (pinyin)",
    fields=[{"name": n} for n in ("Word", "Pinyin", "Meaning", "POS", "Audio", "Lesson")],
    templates=[
        {
            "name": "Recognition",
            "qfmt": '<div class="target">{{Word}}</div>{{Audio}}',
            "afmt": '{{FrontSide}}<hr id="answer"><div class="pinyin">{{Pinyin}}</div>'
            '<div class="meaning">{{Meaning}}</div><div class="meta">{{POS}}</div>',
        },
        {
            "name": "Production",
            "qfmt": '<div class="meaning">{{Meaning}}</div>',
            "afmt": '{{FrontSide}}<hr id="answer"><div class="target">{{Word}}</div>'
            '<div class="pinyin">{{Pinyin}}</div>{{Audio}}<div class="meta">{{POS}}</div>',
        },
    ],
    css=CSS,
)

SENTENCE_PINYIN_MODEL = genanki.Model(
    1_607_392_014,
    "Comenius Sentence (pinyin)",
    fields=[{"name": n} for n in ("Text", "Pinyin", "Translation", "Audio", "Lesson")],
    templates=[
        {
            "name": "Listening",
            "qfmt": '{{Audio}}<div class="meta">Listen. What does it mean?</div>',
            "afmt": '{{FrontSide}}<hr id="answer"><div class="target">{{Text}}</div>'
            '<div class="pinyin">{{Pinyin}}</div><div class="meaning">{{Translation}}</div>',
        },
        {
            "name": "Production",
            "qfmt": '<div class="meaning">{{Translation}}</div>',
            "afmt": '{{FrontSide}}<hr id="answer"><div class="target">{{Text}}</div>'
            '<div class="pinyin">{{Pinyin}}</div>{{Audio}}',
        },
    ],
    css=CSS,
)

# Noun-category review items (drills.py: genders, measure words, counters): the word
# with its article / measure word / counter. A separate model so the state item is the
# noun's "cue" item (recall.py tapers the rotation by these cards), keyed by `Noun`.
NOUN_MODEL = genanki.Model(
    1_607_392_015,
    "Comenius Noun",
    fields=[{"name": n} for n in ("Word", "Reading", "Meaning", "Kind", "Audio", "Lesson", "Noun")],
    templates=[
        {
            "name": "Recognition",
            "qfmt": '<div class="target">{{Word}}</div>{{Audio}}',
            "afmt": '{{FrontSide}}<hr id="answer"><div class="pinyin">{{Reading}}</div>'
            '<div class="meaning">{{Meaning}}</div><div class="meta">{{Kind}}</div>',
        },
        {
            "name": "Production",
            "qfmt": '<div class="meaning">{{Meaning}}</div>',
            "afmt": '{{FrontSide}}<hr id="answer"><div class="target">{{Word}}</div>'
            '<div class="pinyin">{{Reading}}</div>{{Audio}}<div class="meta">{{Kind}}</div>',
        },
    ],
    css=CSS,
)


def _stable_id(*parts: str) -> int:
    return int(hashlib.sha1("|".join(parts).encode()).hexdigest()[:8], 16)


def deck_name(lang: str) -> str:
    return f"Comenius::{get_language(lang).name}"


def render_anki(script: LessonScript, cache: ClipCache, out: Path, media_dir: Path) -> Path:
    deck = genanki.Deck(_stable_id("deck", script.lang), deck_name(script.lang))
    lng = get_language(script.lang)
    pinyin = lng.has_pinyin
    media: list[str] = []
    tags = [f"comenius::{script.id}", script.dialect.replace(" ", "_")]

    def audio(role: VoiceRole, text: str, context: SpeechContext = NO_CONTEXT) -> str:
        clip = cache.clip(role, script.lang, text, 1.0, context=context)
        name = f"comenius_{clip.stem}.mp3"
        target = media_dir / name
        clip_to_mp3(clip, target)
        media.append(str(target))
        return f"[sound:{name}]"

    default_voice = next(
        (s.voice_role for s in script.speakers if s.voice_role != "narrator"), "female_1"
    )
    lines = [line.text for line in script.dialog]
    for word in script.new_words:
        # A lone word is voiced after a line that uses it, so it sounds like the language.
        example = next((t for t in lines if lng.mentions([word.lemma, word.form], t)), lines[0])
        sound = audio(default_voice, word.lemma, SpeechContext(previous=example))
        deck.add_note(
            genanki.Note(
                model=VOCAB_PINYIN_MODEL if pinyin else VOCAB_MODEL,
                fields=[
                    word.lemma,
                    (word.pinyin or "") if pinyin else (word.form or ""),
                    word.gloss,
                    word.pos,
                    sound,
                    script.id,
                ],
                guid=genanki.guid_for("comenius", script.lang, "vocab", word.lemma.lower()),
                tags=tags,
            )
        )
    for i, line in enumerate(script.dialog):
        voice = script.speaker(line.speaker).voice_role
        # The same context the lesson uses, so the clip is shared with the audio.
        around = SpeechContext(
            previous=lines[i - 1] if i else "", next=lines[i + 1] if i + 1 < len(lines) else ""
        )
        sound = audio(voice, line.text, around)
        fields = [line.text, line.translation, sound, script.id]
        if pinyin:
            fields.insert(1, line.pinyin or "")
        deck.add_note(
            genanki.Note(
                model=SENTENCE_PINYIN_MODEL if pinyin else SENTENCE_MODEL,
                fields=fields,
                guid=genanki.guid_for("comenius", script.lang, "sentence", line.text),
                tags=tags,
            )
        )

    # Noun review items drilled in this lesson (gender, measure word, counter), with
    # their English, so flashcard recall can taper their rotation (drills.py).
    from .drills import drilled_noun_items

    kind = lng.noun_drill.prompt_label
    for item in drilled_noun_items(script):
        if not item.gloss:
            continue
        example = next((t for t in lines if item.noun in t), lines[0])
        sound = audio(default_voice, item.form, SpeechContext(previous=example))
        deck.add_note(
            genanki.Note(
                model=NOUN_MODEL,
                fields=[item.form, item.reading, item.gloss, kind, sound, script.id, item.noun],
                guid=genanki.guid_for("comenius", script.lang, "noun", item.noun.lower()),
                tags=tags,
            )
        )

    out.parent.mkdir(parents=True, exist_ok=True)
    genanki.Package(deck, media_files=sorted(set(media))).write_to_file(str(out))
    return out
