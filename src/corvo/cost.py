"""Per-course cost log: LLM tokens (as the API reports them) and TTS characters.

One JSON object per line in the course's cost.jsonl (`cost_log` in config; unset
outside courses means no log). Prices change and differ by plan, so the log keeps
raw usage; `corvo cost` totals it.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .llm import USAGE_FIELDS

if TYPE_CHECKING:
    from .config import Config


def log(cfg: Config, kind: str, **fields: Any) -> None:
    if cfg.cost_log is None:
        return
    entry = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "course": cfg.course,
        "kind": kind,
        **fields,
    }
    path = Path(cfg.cost_log).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def log_llm(cfg: Config, lesson: str, usage: list[dict[str, Any]], kind: str = "llm") -> None:
    """One entry per model call (generation attempts and reviews). `kind` "extra": an
    extra's (extras.py), shown on its own in spend and counted in the caps the same."""
    for call in usage:
        log(cfg, kind, lesson=lesson, backend=cfg.llm.backend, **call)


def log_tts(cfg: Config, lesson: str, characters: dict[str, int], kind: str = "tts") -> None:
    """Characters actually sent to each provider (cache hits cost nothing)."""
    for provider, chars in sorted(characters.items()):
        if chars:
            log(cfg, kind, lesson=lesson, provider=provider, characters=chars)


def read(path: Path) -> list[dict[str, Any]]:
    path = Path(path).expanduser()
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def totals(entries: list[dict[str, Any]]) -> dict[str, dict[str, dict[str, float]]]:
    """{"llm": {model: {field: sum}}, "tts": {provider: {"characters": sum}}}, plus
    "lessons" per kind/name, and "cost_usd" where the backend reported one."""
    out: dict[str, dict[str, dict[str, float]]] = {"llm": {}, "tts": {}}
    lessons: dict[tuple[str, str], set[str]] = defaultdict(set)
    for e in entries:
        kind = e.get("kind")
        if kind == "extra":  # an extra's (extras.py): a model call or voice characters
            kind = "llm" if e.get("model") else "tts"
        if kind == "llm":
            name, fields = e.get("model", "?"), (*USAGE_FIELDS, "cost_usd")
        elif kind == "tts":
            name, fields = e.get("provider", "?"), ("characters",)
        else:
            continue
        bucket = out[kind].setdefault(name, {})
        for f in fields:
            if isinstance(e.get(f), int | float):
                bucket[f] = bucket.get(f, 0) + e[f]
        bucket["calls"] = bucket.get("calls", 0) + 1
        lessons[(kind, name)].add(e.get("lesson", ""))
    for (kind, name), ids in lessons.items():
        out[kind][name]["lessons"] = len(ids)
    return out
