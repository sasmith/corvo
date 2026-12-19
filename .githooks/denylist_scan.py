#!/usr/bin/env python3
"""Scan text on stdin for the private denylist's strings; exit 1 on a hit.

    git log -p origin/main..HEAD | python3 .githooks/denylist_scan.py [DENYLIST]

The denylist is kept outside this public repo (it holds the strings): $CORVO_DENYLIST,
else ~/.config/corvo/denylist.txt. Its format is git filter-repo's --replace-text
(`literal==>replacement` or `regex:<python regex>==>replacement`, `#` comments), so the
same file both scrubs history and guards pushes; only the left-hand side is scanned.
Literals match case-sensitively; regexes as written (e.g. `(?i)`). Standard library only.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

DEFAULT = Path.home() / ".config" / "corvo" / "denylist.txt"


def denylist_path(arg: str | None = None) -> Path | None:
    for c in (arg, os.environ.get("CORVO_DENYLIST"), str(DEFAULT)):
        if c and Path(c).expanduser().is_file():
            return Path(c).expanduser()
    return None


def patterns(path: Path) -> list[re.Pattern[str]]:
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        left = raw.split("==>", 1)[0]
        if left.startswith("regex:"):
            out.append(re.compile(left[len("regex:") :]))
        elif left.startswith("glob:"):
            continue  # filter-repo globs don't make sense on a diff
        else:
            out.append(re.compile(re.escape(left.removeprefix("literal:"))))
    return out


def scan(text: str, pats: list[re.Pattern[str]]) -> list[tuple[int, str]]:
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        if any(p.search(line) for p in pats):
            hits.append((n, line))
    return hits


def main(argv: list[str]) -> int:
    path = denylist_path(argv[1] if len(argv) > 1 else None)
    if path is None:
        print("denylist_scan: no denylist (CORVO_DENYLIST or ~/.config/corvo/denylist.txt)",
              file=sys.stderr)
        return 2
    pats = patterns(path)
    hits = scan(sys.stdin.read(), pats)
    for n, line in hits[:20]:
        print(f"  line {n}: {line[:160]}", file=sys.stderr)
    if hits:
        print(f"denylist_scan: {len(hits)} line(s) match {path}", file=sys.stderr)
        return 1
    print(f"denylist_scan: 0 hits ({len(pats)} patterns from {path})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
