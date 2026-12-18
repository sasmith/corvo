"""PDF companion, rendered with Typst.

Lesson data goes in as JSON via sys.inputs, so lesson text is never parsed as
Typst markup (no escaping issues with *, #, _, etc.).

Chinese uses the bundled Noto Sans SC (data/fonts) and prints pinyin above each
character of the dialog (ruby), from the lesson's pinyin where it lines up: the
fonts come from the language's script hook, the ruby from its romanizer (langs/).
Japanese uses Noto Sans JP, furigana over the kanji and a romaji line under each
dialog line (the pack's `reading` toggles both), and Typst's Japanese line breaking.
"""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path

import typst

from .langs import get_language
from .schema import (
    LessonScript,
    ResponseDrill,
    SubstitutionDrill,
    TransformationDrill,
    TranslationDrill,
)
from .syllabus import load_syllabus

FONTS = resources.files("corvo.data") / "fonts"

TEMPLATE = r"""
#let d = json(bytes(sys.inputs.data))
#set page(paper: "us-letter", margin: (x: 0.9in, y: 0.8in),
  footer: context [#set text(8pt, fill: luma(120)); Corvo · #d.id #h(1fr) #counter(page).display()])
#set text(size: 10.5pt, lang: "en")
#show: body => if d.at("fonts", default: ()).len() > 0 { set text(font: d.fonts); body } else { body }
#let tl(..args) = if "target_fonts" in d { text(lang: d.lang, font: d.target_fonts, ..args) } else { text(lang: d.lang, ..args) }
#let ruby(pieces) = {
  // Japanese: furigana a little smaller, and no gap between plain kana.
  let ja = d.lang == "ja"
  tl(pieces.map(p => box(inset: (x: if ja and p.at(1) == "" { 0pt } else if ja { 0.3pt } else { 0.8pt }),
    stack(dir: ttb, spacing: 2.5pt,
    align(center, text(size: if ja { 6pt } else { 7pt }, fill: luma(80), if p.at(1) == "" { hide[ǎ] } else { p.at(1) })),
    align(center, p.at(0))))).join())
}
#let target(l) = {
  let t = if "ruby" in l { ruby(l.ruby) } else { tl(l.text) }
  if "romaji" in l { [#t \ #text(size: 8pt, fill: luma(100), style: "italic", l.romaji)] } else { t }
}
#set par(justify: false, leading: 0.6em)
#show heading.where(level: 1): set text(size: 20pt)
#show heading.where(level: 2): it => { v(0.8em); text(size: 12.5pt, weight: "bold", it.body); v(0.2em) }

= #d.title
#text(fill: luma(90), style: "italic", d.setting)
#v(0.3em)
#text(size: 8.5pt, fill: luma(110))[#d.dialect #if d.grammar_points.len() > 0 [ · #d.grammar_points.join(", ")]]

== Dialog
#table(
  columns: (auto, 1fr, 1fr), stroke: none, inset: (x: 4pt, y: 5pt),
  fill: (_, row) => if calc.odd(row) { luma(245) } else { none },
  ..d.dialog.map(l => (text(weight: "bold", l.name), target(l),
    text(fill: luma(70), l.translation))).flatten()
)

#if d.new_words.len() > 0 [
== New words
#table(
  columns: (auto, auto, 1fr), stroke: (x, y) => if y == 0 { (bottom: 0.5pt) } else { none },
  inset: (x: 4pt, y: 4pt),
  [*Word*], [*#d.at("word_note", default: "In the dialog")*], [*Meaning*],
  ..d.new_words.map(w => (tl(weight: "bold", w.lemma),
    tl(w.form), [#w.gloss #text(size: 8pt, fill: luma(120), w.pos)])).flatten()
)
]

#if d.grammar_note != "" [
== Notes
#block(fill: luma(246), inset: 10pt, radius: 3pt, width: 100%, d.grammar_note)
]
#if d.at("recycled", default: ()).len() > 0 [
#text(size: 9.5pt)[*Review:* #d.recycled.join(" · ")]
]

#let drill-label = (mode) => if mode in d.at("drill_labels", default: (:)) [#d.drill_labels.at(mode)] else if mode == "gender" [Noun genders: give the article] else if mode == "measure_word" [Measure words: give the measure word] else if mode == "progressive" [Swap a word: each cue changes the previous sentence] else if mode == "replacement" [Replacement: each cue changes the previous sentence; make everything agree] else if mode == "person_number" [Change the person: say it for each subject] else [Swap a word]

#if d.substitution.len() > 0 [
== Substitution drills
#for (i, s) in d.substitution.enumerate() {
  block(breakable: false)[
    *#(i + 1).* #tl(s.model) #text(fill: luma(90))[— #s.model_translation] \
    #text(size: 8.5pt, fill: luma(110), drill-label(s.mode))#if s.at("review", default: "") != "" [#text(size: 8.5pt, fill: luma(110))[ · #s.review]]
    #enum(..s.items.map(it => tl(it.cue)))
  ]
}
]

#if d.at("transformation", default: ()).len() > 0 [
== Change it
#for x in d.transformation {
  block(breakable: false)[
    *#x.instruction_en* #text(size: 8.5pt, fill: luma(110))[(#x.from_form → #x.to_form)#if x.at("review", default: "") != "" [ · #x.review]]
    #enum(..x.items.map(it => tl(it.given)))
  ]
}
]

#if d.at("response", default: ()).len() > 0 [
== Answer the question
#for r in d.response {
  block(breakable: false)[
    #text(size: 8.5pt, fill: luma(110), r.label)
    #enum(..r.items.map(it => [#tl(it.question) #if it.at("cue", default: "") != "" [#text(fill: luma(110))[(#tl(it.cue))]]]))
  ]
}
]

#if d.translation.len() > 0 [
== Translate
#for g in d.translation {
  block(breakable: false)[
    #if g.pattern != "" [*#g.pattern*]
    #if g.at("model", default: "") != "" [#text(fill: luma(90))[Model: #tl(g.model)]]
    #enum(..g.items.map(it => it.prompt_en))
  ]
}
]

#if d.review.len() > 0 [
== Review from earlier lessons
#enum(..d.review.map(it => it.prompt_en))
]

#pagebreak()
= Answers
#if d.substitution.len() > 0 [
== Substitution drills
#for (i, s) in d.substitution.enumerate() {
  block(breakable: false)[
    *#(i + 1).* #tl(s.model)
    #enum(..s.items.map(it => tl(it.answer)))
  ]
}
]
#if d.at("transformation", default: ()).len() > 0 [
== Change it
#for x in d.transformation {
  block(breakable: false)[
    *#x.instruction_en*
    #enum(..x.items.map(it => tl(it.answer)))
  ]
}
]
#if d.at("response", default: ()).len() > 0 [
== Answer the question
#for r in d.response {
  block(breakable: false)[
    #text(size: 8.5pt, fill: luma(110), r.label)
    #enum(..r.items.map(it => tl(it.answer)))
  ]
}
]
#if d.translation.len() > 0 [
== Translate
#for g in d.translation {
  block(breakable: false)[
    #if g.pattern != "" [*#g.pattern*]
    #enum(..g.items.map(it => tl(it.answers.join(" / "))))
  ]
}
]
#if d.review.len() > 0 [
== Review
#enum(..d.review.map(it => tl(it.answer)))
]
"""


_RESPONSE_LABELS = {
    "choice": "Either-or questions",
    "information": "Questions: answer with a whole sentence",
    "yes_no": "Answer yes, with a whole sentence",
    "answer_no": "Answer no, with a whole sentence",
}


def _with_review(drill: dict, review_of: str, title) -> dict:
    """A drill's PDF data, with "Review: <point>" on a review drill of an earlier point."""
    if review_of:
        drill["review"] = f"Review: {title(review_of)}"
    return drill


def _data(script: LessonScript, romaji: str = "always") -> str:
    """`romaji`: the course's `[lesson] romaji` (always / fade / off). Only a language
    whose romanized line is optional (Japanese) looks at it; the ruby always shows."""
    lng = get_language(script.lang)
    show_romaji = lng.romaji_shown(romaji, script.grammar_points)
    names = {s.id: s.name for s in script.speakers}
    subs = [d.in_lesson_order(script.id) for d in script.drills if isinstance(d, SubstitutionDrill)]
    # Same order as the audio: noun drills, swap-a-word, then person-number.
    subs.sort(key=lambda d: (d.mode != lng.noun_drill.mode, d.mode == "person_number"))
    trans = [d for d in script.drills if isinstance(d, TranslationDrill)]
    order = {"variation": 0, "pattern": 1, "review": 2}
    trans.sort(key=lambda d: order[d.kind])
    transforms = [d for d in script.drills if isinstance(d, TransformationDrill)]
    responses = [d for d in script.drills if isinstance(d, ResponseDrill)]
    syllabus = load_syllabus(script.lang)

    def titles(g: str) -> str:
        return syllabus.get(g).title if g in syllabus else g

    payload = {
        "id": script.id,
        "lang": script.lang,
        "dialect": script.dialect,
        "title": script.title,
        "setting": script.setting,
        "grammar_points": script.grammar_points,
        "grammar_note": script.grammar_note,
        "dialog": [
            {"name": names[line.speaker], "text": line.text, "translation": line.translation}
            for line in script.dialog
        ],
        "new_words": [
            {"lemma": w.lemma, "form": w.form or "", "pos": w.pos, "gloss": w.gloss}
            for w in script.new_words
        ],
        "substitution": [_with_review(s.model_dump(), s.review_of, titles) for s in subs],
        "translation": [t.model_dump() for t in trans],
        "review": [r.model_dump() for r in script.review_to_prompt()],  # as in the audio
    }
    recycled = list(dict.fromkeys(script.review_points))
    if recycled:
        payload["recycled"] = [titles(g) for g in recycled]
    if transforms:
        payload["transformation"] = [
            _with_review(x.model_dump(), x.review_of, titles) for x in transforms
        ]
    if responses:
        payload["response"] = [
            {**r.model_dump(), "label": _RESPONSE_LABELS[r.kind]} for r in responses
        ]
    if lng.pdf_fonts:
        payload["fonts"] = lng.pdf_fonts
        payload["target_fonts"] = lng.pdf_target_fonts
    if lng.noun_drill.pdf_label != _DRILL_LABELS.get(lng.noun_drill.mode, lng.noun_drill.pdf_label):
        payload["drill_labels"] = {lng.noun_drill.mode: lng.noun_drill.pdf_label}
    if lng.has_pinyin:
        payload["word_note"] = lng.pdf_word_note
        for entry, line in zip(payload["dialog"], script.dialog, strict=True):
            if lng.reading_ruby:
                entry["ruby"] = lng.ruby(line.text, line.pinyin or "")
            if lng.reading_line and show_romaji:
                entry["romaji"] = lng.romanized(line.text, line.pinyin or "")
        for entry, word in zip(payload["new_words"], script.new_words, strict=True):
            if show_romaji:
                entry["form"] = lng.word_reading(word.lemma, word.pinyin or "")
            else:
                entry["form"] = lng.word_reading_unromanized(word.lemma, word.pinyin or "")
    return json.dumps(payload, ensure_ascii=False)


# The template's own caption for each noun-drill mode (a pack's differing one is passed in).
_DRILL_LABELS = {
    "gender": "Noun genders: give the article",
    "measure_word": "Measure words: give the measure word",
}


def render_pdf(script: LessonScript, out: Path, romaji: str = "always") -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    with resources.as_file(FONTS) as fonts:
        pdf = typst.compile(
            TEMPLATE.encode(),
            sys_inputs={"data": _data(script, romaji)},
            font_paths=[str(fonts)],
        )
    out.write_bytes(pdf)
    return out
