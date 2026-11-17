"""Where a learner is in each lesson, from the page's in-app player (player.js).

`courses/<course>/web/positions.json`:

    {"lessons": {"es-0012": {"pos": 254.3, "dur": 1028.0, "played": [[0, 260.1]],
                             "at": 1794874000000, "no_auto": false}}}

- `pos`: where to resume, in seconds; the latest by `at` (the device's clock, ms) wins.
- `played`: the parts of the lesson that have been played, as merged [start, end]
  ranges in seconds. Ranges only grow (a union across devices); seeking doesn't add to
  them, so ">= 80% played" means the learner heard 80% of it, not skipped there.
- `no_auto`: the learner took an automatic Listened back (Undo); don't mark it again.

The page keeps its own copy in localStorage and sends what changed with
POST /courses/<c>/positions; GET returns them all, so a lesson resumes on another device.
"""

from __future__ import annotations

import json
import math
from typing import Any

from .config import Config
from .storage import Storage

POSITIONS = ("web", "positions.json")
MAX_RANGES = 200  # per lesson; more than this is noise (merged on the way in anyway)
MAX_SECONDS = 6 * 3600.0


def read_positions(cfg: Config, store: Storage) -> dict[str, dict[str, Any]]:
    data = store.get(cfg.storage_key(*POSITIONS))
    return json.loads(data).get("lessons", {}) if data else {}


def _num(x: Any) -> float:
    v = float(x)
    if not math.isfinite(v) or v < 0 or v > MAX_SECONDS:
        raise ValueError(f"not a time in seconds: {x!r}")
    return round(v, 2)


def merge_ranges(ranges: list[list[float]]) -> list[list[float]]:
    """Sorted, non-overlapping [start, end] ranges (touching ones joined)."""
    out: list[list[float]] = []
    for a, b in sorted([r[0], r[1]] for r in ranges if r[1] > r[0]):
        if out and a <= out[-1][1] + 0.5:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def played_seconds(ranges: list[list[float]]) -> float:
    return sum(b - a for a, b in ranges)


def clean(entry: Any) -> dict[str, Any]:
    """One lesson's entry from the page, checked; raises ValueError."""
    if not isinstance(entry, dict):
        raise ValueError("an entry must be an object")
    ranges = entry.get("played") or []
    if not isinstance(ranges, list) or len(ranges) > 1000:
        raise ValueError("played must be a list of [start, end]")
    played = merge_ranges([[_num(r[0]), _num(r[1])] for r in ranges])[:MAX_RANGES]
    out: dict[str, Any] = {
        "pos": _num(entry.get("pos", 0)),
        "played": played,
        "at": int(entry.get("at") or 0),
    }
    if entry.get("dur"):
        out["dur"] = _num(entry["dur"])
    if entry.get("no_auto"):
        out["no_auto"] = True
    return out


def combine(old: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
    """Two copies of a lesson's entry as one: the union of what was played, the newer
    position (and Undo flag)."""
    if not old:
        return new
    latest = new if new.get("at", 0) >= old.get("at", 0) else old
    out = {
        "pos": latest["pos"],
        "played": merge_ranges(old.get("played", []) + new.get("played", []))[:MAX_RANGES],
        "at": latest.get("at", 0),
    }
    if dur := (new.get("dur") or old.get("dur")):
        out["dur"] = dur
    if latest.get("no_auto"):
        out["no_auto"] = True
    return out


def save_positions(
    cfg: Config, store: Storage, updates: dict[str, Any], lessons: set[str]
) -> dict[str, dict[str, Any]]:
    """Merge the page's entries (lesson id -> entry) into the saved ones; returns the
    merged entries for those lessons. Unknown lessons raise ValueError."""
    unknown = sorted(set(updates) - lessons)
    if unknown:
        raise ValueError(f"no published lesson {unknown[0]}")
    current = read_positions(cfg, store)
    for lesson, entry in updates.items():
        current[lesson] = combine(current.get(lesson), clean(entry))
    body = {"lessons": dict(sorted(current.items()))}
    store.put(cfg.storage_key(*POSITIONS), json.dumps(body).encode())
    return {lesson: current[lesson] for lesson in updates}
