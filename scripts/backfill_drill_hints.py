"""Backfill `category:` and `drills:` hints (drills.py) into a syllabus YAML with the model.

    uv run python scripts/backfill_drill_hints.py src/corvo/data/syllabus/es.yaml [--model M]

One structured call per syllabus (Claude Code's sign-in by default, so no API spend),
then the two lines are inserted after each point's `title:` line, keeping the file's
comments and formatting. Points that already have `drills:` are left alone. Review
the diff: the hints decide which drills every lesson on that point gets.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from corvo.config import LLMConfig
from corvo.drills import CATEGORY_DEFAULTS
from corvo.llm import make_backend
from corvo.syllabus import Syllabus
from corvo.yamlio import load_yaml

SYSTEM = """\
You are an experienced language teacher who knows the FSI Basic Courses (Spanish, \
Chinese, Japanese) and Eleanor Jorden's Japanese: The Spoken Language. For each grammar \
point of a syllabus, say what kind of point it is and which FSI drill types practise it \
best, best first (2-3 types; at most 4).

Drill types:
- replacement: fast single-slot swaps on the lesson's sentences where the swap forces \
agreement or another change (Este edificio es moderno. -> casas -> Estas casas son \
modernas.; a noun swap that changes a measure word or counter).
- substitution: a pattern drill: words put into a model sentence that has the new \
structure (also particle drills: cues needing a different particle).
- person_number: the model sentence said for each person and number (verb endings; \
gustar-type verbs).
- variation: English variants of a model sentence, said in the target language.
- response: questions answered with full natural sentences; `kinds` from choice, \
information, yes_no, answer_no (the FSI "answer no" group).
- transformation: change a sentence from one form to another; give `from` and `to` \
(present -> preterite, affirmative -> negative, statement -> question, polite -> plain).
- politeness_level: Japanese only, polite <-> plain transformation (from/to optional).
- noun: a standalone noun-category drill (noun gender and articles; Chinese measure \
words; Japanese counters). Only for the points that teach that category.

Categories: phrases (set phrases, greetings), verb_form (a tense, mood or conjugation), \
agreement (gender/number agreement, determiners, adjectives), noun_class (noun gender, \
measure words, counters), question (question words and forms), particle, politeness, \
structure (any other construction), negation, comparison.

Rules: pick what really practises the point: a new tense or form gets a transformation \
from a form the learner already knows (earlier in the syllabus) and usually \
person_number; question points get response drills (information, choice); negation \
gets a transformation affirmative -> negative and answer_no responses; points about \
agreement get replacement drills. Add a short `note` only when it tells the writer \
something the title doesn't (which contrast to drill). Every point gets an entry.\
"""

HINT = {
    "type": "object",
    "properties": {
        "type": {
            "type": "string",
            "enum": [
                "replacement", "substitution", "person_number", "variation", "response",
                "transformation", "politeness_level", "noun",
            ],
        },
        "from": {"type": "string"},
        "to": {"type": "string"},
        "kinds": {
            "type": "array",
            "items": {"type": "string", "enum": ["choice", "information", "yes_no", "answer_no"]},
        },
        "note": {"type": "string"},
    },
    "required": ["type"],
}  # fmt: skip
SCHEMA = {
    "type": "object",
    "properties": {
        "points": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "category": {"type": "string", "enum": sorted(CATEGORY_DEFAULTS)},
                    "drills": {"type": "array", "items": HINT, "minItems": 1, "maxItems": 4},
                },
                "required": ["id", "category", "drills"],
            },
        }
    },
    "required": ["points"],
}


def _scalar(v: str) -> str:
    return v if re.fullmatch(r"[a-z_]+", v) else json.dumps(v, ensure_ascii=False)


def hint_yaml(h: dict) -> str:
    """A hint in flow YAML: a bare name, or {type: {from: .., to: .., ...}}."""
    body = {k: h[k] for k in ("from", "to", "kinds", "note") if h.get(k)}
    if not body:
        return h["type"]
    parts = []
    for k, v in body.items():
        if isinstance(v, list):
            parts.append(f"{k}: [{', '.join(_scalar(x) for x in v)}]")
        else:
            parts.append(f"{k}: {_scalar(v)}")
    return f"{{{h['type']}: {{{', '.join(parts)}}}}}"


def insert_hints(text: str, hints: dict[str, dict]) -> str:
    """Put `category:` and `drills:` after each hinted point's title line."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    current = None
    for line in lines:
        out.append(line)
        m = re.match(r"^\s*-\s+id:\s*(\S+)", line)
        if m:
            current = m.group(1)
            continue
        t = re.match(r"^(\s*)title:", line)
        if t and current in hints:
            indent = t.group(1)
            h = hints.pop(current)
            out.append(f"{indent}category: {h['category']}\n")
            out.append(f"{indent}drills: [{', '.join(hint_yaml(d) for d in h['drills'])}]\n")
            current = None
    return "".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("syllabus", type=Path)
    ap.add_argument("--model", default="claude-opus-5-5")
    ap.add_argument("--out", type=Path, help="default: rewrite the file in place")
    args = ap.parse_args()

    text = args.syllabus.read_text(encoding="utf-8")
    syl = Syllabus.model_validate(load_yaml(text))
    todo = [p for p in syl.points if not p.drills]
    if not todo:
        print("every point already has drills")
        return 0
    listing = "\n".join(
        json.dumps(
            {
                "id": p.id,
                "level": p.band or p.level,
                "title": p.title,
                "description": p.description,
                "examples": p.examples[:3],
            },
            ensure_ascii=False,
        )
        for p in todo
    )
    backend = make_backend(LLMConfig(backend="claude-code", model=args.model))
    data = backend.call(
        model=args.model,
        system=SYSTEM,
        name="submit_hints",
        schema=SCHEMA,
        turns=[
            (
                "user",
                f"Syllabus: {syl.language} ({syl.dialect}), in teaching order. Points:\n{listing}",
            )
        ],
        max_tokens=16000,
    )
    hints = {p["id"]: p for p in data["points"] if p["id"] in {q.id for q in todo}}
    missing = [p.id for p in todo if p.id not in hints]
    new = insert_hints(text, dict(hints))
    Syllabus.model_validate(load_yaml(new))  # still a valid syllabus
    (args.out or args.syllabus).write_text(new, encoding="utf-8")
    print(f"{len(hints)} points hinted; usage {getattr(backend, 'usage', [])}")
    if missing:
        print("no hints for:", ", ".join(missing), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
