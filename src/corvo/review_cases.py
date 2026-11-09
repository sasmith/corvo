"""Stored review cases: published lessons with a known dialog problem that the reviewer
(generate.review_system) must flag as an error. They pin the coherence and realism
rubric (feedback 20261109-165216-c05b6b, es-0022; 20261109-184529-210bd1, es-0023)
against the real model:

    uv run python -m corvo.review_cases [--model M] [--backend claude-code|api]

Each case (data/review_cases/*.json) holds the lesson's spec, its script and
`must_flag`: the dialog line indexes at least one review error has to point at. The
test suite checks the cases load and that `flagged` reads review issues right; the
command above runs the live reviewer on them (one call per case).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .schema import LessonScript, LessonSpec

CASES_DIR = Path(__file__).parent / "data" / "review_cases"


@dataclass
class ReviewCase:
    id: str
    problem: str
    must_flag: list[int]
    spec: LessonSpec
    script: LessonScript


def load_cases(directory: Path = CASES_DIR) -> list[ReviewCase]:
    cases = []
    for path in sorted(directory.glob("*.json")):
        d = json.loads(path.read_text(encoding="utf-8"))
        cases.append(
            ReviewCase(
                id=d["id"],
                problem=d["problem"],
                must_flag=list(d["must_flag"]),
                spec=LessonSpec.model_validate(d["spec"]),
                script=LessonScript.model_validate(d["script"]),
            )
        )
    return cases


def _lines_named(issue: dict[str, Any], script: LessonScript) -> set[int]:
    """The dialog lines an issue points at: by index (`dialog[8]`, `dialog line 8`) or
    by quoting the line's text in its location."""
    where = str(issue.get("location", ""))
    found = {int(n) for n in re.findall(r"dialog\s*(?:\[|line\s*)(\d+)", where, re.I)}
    for i, line in enumerate(script.dialog):
        if line.text.strip(" .¿?¡!") and line.text.strip(" .¿?¡!") in where:
            found.add(i)
    return found


def flagged(case: ReviewCase, issues: list[dict[str, Any]]) -> list[int]:
    """The `must_flag` lines that no error-severity issue points at (empty: passed)."""
    hit: set[int] = set()
    for issue in issues:
        if issue.get("severity") == "error":
            hit |= _lines_named(issue, case.script)
    return [n for n in case.must_flag if n not in hit]


def main(argv: list[str] | None = None) -> int:
    from .config import LLMConfig
    from .generate import Generator

    ap = argparse.ArgumentParser(description="Run the live reviewer on the stored cases.")
    ap.add_argument("--model", default="claude-opus-5-5")
    ap.add_argument("--backend", default="claude-code", choices=["claude-code", "api"])
    args = ap.parse_args(argv)
    gen = Generator(LLMConfig(backend=args.backend, model=args.model))
    failed = 0
    for case in load_cases():
        issues = gen.review(case.script, case.spec)
        missed = flagged(case, issues)
        status = "ok" if not missed else f"MISSED lines {missed}"
        print(f"{case.id}: {status}")
        for i in issues:
            print(f"  [{i.get('severity')}] {i.get('location')}: {i.get('problem')}")
        failed += bool(missed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
