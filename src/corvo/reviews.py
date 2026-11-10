"""Review progress: an append-only log of graded cards, and the card state it implies.

Per course, in storage:

- `courses/<course>/reviews/log.jsonl`  one review per line, never edited:
      {"id": "<client uuid>", "card": "<guid>/<ord>", "grade": 1-4, "at": <epoch ms>,
       "elapsed_ms": <time on the card>, "client": "<device id>"}
- `courses/<course>/reviews/cards.json` the derived FSRS state of every reviewed card
  (srs.py), rebuilt from the whole log on every sync, so replaying the log always
  gives it back.

A grade taken back on the page (Undo, e.g. after a mis-tap) is a line of its own, so the
log stays append-only: {"id": "<client uuid>", "undo": "<review id>", "card": ..., "at":
<when it was undone>, "client": ...}. Replay leaves out the reviews undone and the undo
lines themselves; an undo that arrives before its review (or without one) is harmless.

A learner can retire a word or sentence they don't need to practise (too easy, e.g.
"mamá"; feedback 20261109-161916-9ec643) from the card in front of them, and bring it
back later: {"id": ..., "card": "<guid>/<ord>", "retire": true|false, "at": ..., "client":
...}. It counts for the card's note, so all its cards (a word's recognition and
production cards both stop); the note's latest retire line not undone decides. Its
cards keep their FSRS state and history; they're just not shown (review.js) or counted
as due, and recall treats the item as known. An undo line can take a retire line back.

The page queues reviews while offline and sends them with POST .../reviews. A review's
`id` is made on the device, so a batch sent twice (a retry after a lost reply, two tabs)
is stored once. Reviews are replayed in time order, so ones synced late from another
device still land in the right place.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .config import Config
from .srs import AGAIN, DAY, NEW, REVIEW, Card, Scheduler, Settings
from .storage import Storage

LOG = ("reviews", "log.jsonl")
STATE = ("reviews", "cards.json")
EARLIEST = 1_500_000_000_000  # 2017: older timestamps are a client bug (Anki history is fine)
RETENTION_DAYS = 30


def _now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


def settings_for(cfg: Config) -> Settings:
    return Settings(desired_retention=cfg.review.desired_retention)


def scheduler_for(cfg: Config) -> Scheduler:
    return Scheduler(settings_for(cfg))


# -- the log -------------------------------------------------------------------------


def clean_entry(raw: Any, now_ms: int | None = None) -> dict[str, Any]:
    """A log entry from untrusted input, or ValueError."""
    if not isinstance(raw, dict):
        raise ValueError("a review must be an object")
    if "undo" in raw:
        return _clean_undo(raw, now_ms)
    if "retire" in raw:
        return _clean_retire(raw, now_ms)
    try:
        entry = {
            "id": str(raw["id"]),
            "card": str(raw["card"]),
            "grade": int(raw["grade"]),
            "at": int(raw["at"]),
            "elapsed_ms": max(0, int(raw.get("elapsed_ms") or 0)),
            "client": str(raw.get("client") or ""),
        }
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError(f"bad review: {e}") from None
    if not 0 < len(entry["id"]) <= 100 or not 2 < len(entry["card"]) <= 200:
        raise ValueError("bad review id or card")
    if "/" not in entry["card"] or not entry["card"].rpartition("/")[2].isdigit():
        raise ValueError(f"bad card id {entry['card']!r}")
    if entry["grade"] not in (1, 2, 3, 4):
        raise ValueError("grade must be 1-4")
    limit = (now_ms or _now_ms()) + DAY
    if not EARLIEST <= entry["at"] <= limit and not entry["id"].startswith("anki-"):
        raise ValueError("review time is out of range")
    entry["client"] = entry["client"][:100]
    entry["elapsed_ms"] = min(entry["elapsed_ms"], 3_600_000)
    return entry


def _clean_undo(raw: dict[str, Any], now_ms: int | None) -> dict[str, Any]:
    try:
        entry = {
            "id": str(raw["id"]),
            "undo": str(raw["undo"]),
            "card": str(raw["card"]),
            "at": int(raw["at"]),
            "client": str(raw.get("client") or "")[:100],
        }
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError(f"bad undo: {e}") from None
    if not 0 < len(entry["id"]) <= 100 or not 0 < len(entry["undo"]) <= 100:
        raise ValueError("bad undo id")
    if entry["id"] == entry["undo"]:
        raise ValueError("an undo can't undo itself")
    if not 2 < len(entry["card"]) <= 200 or "/" not in entry["card"]:
        raise ValueError(f"bad card id {entry['card']!r}")
    if not EARLIEST <= entry["at"] <= (now_ms or _now_ms()) + DAY:
        raise ValueError("undo time is out of range")
    return entry


def _clean_retire(raw: dict[str, Any], now_ms: int | None) -> dict[str, Any]:
    if not isinstance(raw["retire"], bool):
        raise ValueError("retire must be true or false")
    try:
        entry = {
            "id": str(raw["id"]),
            "card": str(raw["card"]),
            "retire": raw["retire"],
            "at": int(raw["at"]),
            "client": str(raw.get("client") or "")[:100],
        }
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError(f"bad retire: {e}") from None
    if not 0 < len(entry["id"]) <= 100:
        raise ValueError("bad retire id")
    card = entry["card"]
    if not 2 < len(card) <= 200 or "/" not in card or not card.rpartition("/")[2].isdigit():
        raise ValueError(f"bad card id {card!r}")
    if not EARLIEST <= entry["at"] <= (now_ms or _now_ms()) + DAY:
        raise ValueError("retire time is out of range")
    return entry


def is_undo(entry: dict[str, Any]) -> bool:
    return "undo" in entry


def is_retire(entry: dict[str, Any]) -> bool:
    return "retire" in entry


def note_of(card: str) -> str:
    """The note guid of a card id ("<guid>/<ord>"; a guid may contain "/")."""
    return card.rpartition("/")[0]


def graded(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The reviews that count: not undo or retire lines, and not undone."""
    undone = {e["undo"] for e in entries if is_undo(e)}
    return [e for e in entries if not is_undo(e) and not is_retire(e) and e["id"] not in undone]


def retirements(entries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per note guid, {"retired": bool, "at": ms} from its latest retire line not undone."""
    undone = {e["undo"] for e in entries if is_undo(e)}
    lines = [e for e in entries if is_retire(e) and e["id"] not in undone]
    out: dict[str, dict[str, Any]] = {}
    for e in sorted(lines, key=lambda e: (e["at"], e["id"])):
        out[note_of(e["card"])] = {"retired": e["retire"], "at": e["at"]}
    return out


def read_log(cfg: Config, store: Storage) -> list[dict[str, Any]]:
    data = store.get(cfg.storage_key(*LOG))
    if not data:
        return []
    return [json.loads(line) for line in data.decode().splitlines() if line.strip()]


def _write_log(cfg: Config, store: Storage, entries: list[dict[str, Any]]) -> None:
    body = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries)
    store.put(cfg.storage_key(*LOG), body.encode())


# -- replay --------------------------------------------------------------------------


@dataclass
class Replay:
    cards: dict[str, Card] = field(default_factory=dict)  # card id → state (+ first_review)
    before: dict[str, int] = field(default_factory=dict)  # review id → card state before it
    entries: list[dict[str, Any]] = field(default_factory=list)  # in replay order
    retire: dict[str, dict[str, Any]] = field(default_factory=dict)  # retirements()

    @property
    def retired(self) -> set[str]:
        """The note guids retired now."""
        return {n for n, r in self.retire.items() if r["retired"]}


def replay(entries: list[dict[str, Any]], scheduler: Scheduler) -> Replay:
    """Card states from the log: every review not undone, applied in time order."""
    out = Replay(entries=sorted(graded(entries), key=lambda e: (e["at"], e["id"])))
    out.retire = retirements(entries)
    for e in out.entries:
        card = out.cards.get(e["card"])
        out.before[e["id"]] = card["state"] if card else NEW
        state = {k: v for k, v in card.items() if k != "first_review"} if card else None
        if state and e["at"] < (state.get("last_review") or 0):
            continue  # can't happen after sorting; guards hand-edited logs
        new = scheduler.review(state, e["grade"], e["at"])
        new["first_review"] = card["first_review"] if card else e["at"]
        out.cards[e["card"]] = new
    return out


def write_state(cfg: Config, store: Storage, result: Replay) -> None:
    body = {
        "rebuilt_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "log_entries": len(result.entries),
        "cards": result.cards,
        "retire": result.retire,
    }
    store.put(cfg.storage_key(*STATE), json.dumps(body, separators=(",", ":")).encode())


def read_state(cfg: Config, store: Storage) -> dict[str, Card]:
    """The derived card states (rebuilt from the log if the file is missing)."""
    return _read_state_doc(cfg, store)["cards"]


def read_retire(cfg: Config, store: Storage) -> dict[str, dict[str, Any]]:
    """Per note guid, {"retired": bool, "at": ms} from its latest retire line."""
    return _read_state_doc(cfg, store).get("retire") or {}


def _read_state_doc(cfg: Config, store: Storage) -> dict[str, Any]:
    data = store.get(cfg.storage_key(*STATE))
    if data:
        return json.loads(data)
    entries = read_log(cfg, store)
    if not entries:
        return {"cards": {}}
    result = replay(entries, scheduler_for(cfg))
    write_state(cfg, store, result)
    return {"cards": result.cards, "retire": result.retire}


def rebuild(cfg: Config, store: Storage) -> Replay:
    result = replay(read_log(cfg, store), scheduler_for(cfg))
    write_state(cfg, store, result)
    return result


# -- sync ----------------------------------------------------------------------------


@dataclass
class SyncResult:
    accepted: list[str]
    duplicates: list[str]
    states: dict[str, Card | None]  # the cards these touched, after them (None: unreviewed)
    # the touched cards' notes: {"retired": bool, "at": ms of the latest retire line | None}
    retire: dict[str, dict[str, Any]] = field(default_factory=dict)


def sync(cfg: Config, store: Storage, raw: list[Any], now_ms: int | None = None) -> SyncResult:
    """Add reviews to the log (each id once) and rebuild the card state.

    The page sends one batch at a time, but two devices could sync at once: after
    writing, the log is read back, and anything a concurrent write dropped is put back.
    """
    entries = [clean_entry(r, now_ms) for r in raw]
    batch: dict[str, dict[str, Any]] = {}
    for e in entries:
        batch.setdefault(e["id"], e)
    log = read_log(cfg, store)
    seen = {e["id"] for e in log}
    accepted = [i for i in batch if i not in seen]
    duplicates = [e["id"] for e in entries if e["id"] not in accepted]
    if accepted:
        for _ in range(3):
            _write_log(cfg, store, log + [batch[i] for i in accepted if i not in seen])
            log = read_log(cfg, store)
            seen = {e["id"] for e in log}
            if all(i in seen for i in accepted):
                break
        else:
            raise RuntimeError("the review log kept changing underneath; try again")
    result = replay(log, scheduler_for(cfg))
    if accepted or not store.exists(cfg.storage_key(*STATE)):
        write_state(cfg, store, result)
    touched = {e["card"] for e in entries}
    notes = {note_of(c) for c in touched}
    retire = {n: result.retire.get(n) or {"retired": False, "at": None} for n in notes}
    return SyncResult(accepted, duplicates, {c: result.cards.get(c) for c in touched}, retire)


# -- days and due cards ----------------------------------------------------------------


def day_bounds(now_ms: int, tz: str, starts_at: int) -> tuple[int, int]:
    """(start, end) in epoch ms of the review day containing now (days begin at `starts_at`
    o'clock local time, as in Anki)."""
    zone = ZoneInfo(tz)
    local = datetime.fromtimestamp(now_ms / 1000, zone)
    start = local.replace(hour=starts_at, minute=0, second=0, microsecond=0)
    if start > local:
        start -= timedelta(days=1)
    end = (start + timedelta(days=1)).replace(hour=starts_at)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def is_due(card: Card | None, now_ms: int, day_end: int) -> bool:
    """A learned card that should be reviewed now: learning steps when their minute comes,
    review cards any time on the day they fall due (data/web/review.js does the same)."""
    if not card or card["state"] == NEW:
        return False
    if card["state"] == REVIEW:
        return card["due"] < day_end
    return card["due"] <= now_ms


# -- the page's view ---------------------------------------------------------------------


def review_view(
    cfg: Config,
    store: Storage,
    published: list[str],
    listened: set[str],
    versions: dict[str, int] | None = None,
) -> dict[str, Any]:
    """GET .../review: settings, and the cards the page may show, in introduction order.

    New cards come from lessons marked Listened (or from every published lesson when
    `review.new_cards_from = "published"`), lesson by lesson, each lesson's
    recognition/listening cards before its production cards. Cards already reviewed come
    whatever lesson they're from. A retired note's cards come with "retired": true (the
    page leaves them out of sessions and lists them to bring back); "retired_at" is the
    time of the note's latest retire line, so the page can tell which of its own it has.
    """
    from .cards import TEMPLATES, load_deck

    deck = load_deck(cfg, store, published, versions)
    states = read_state(cfg, store)
    retire = read_retire(cfg, store)
    cards: list[dict[str, Any]] = []
    placed: set[str] = set()

    def add(lesson: str, note: Any, ord_: int) -> None:
        cid = f"{note.guid}/{ord_}"
        if cid in placed:
            return
        placed.add(cid)
        base = deck.media.get(lesson) or ""
        cards.append(
            {
                "id": cid,
                "note": note.guid,
                "ord": ord_,
                "kind": note.kind,
                "template": TEMPLATES[note.kind][ord_],
                "lesson": lesson,
                "fields": note.fields,
                "audio": base + note.audio if base and note.audio else None,
                "state": states.get(cid),
                "retired": bool((retire.get(note.guid) or {}).get("retired")),
                "retired_at": (retire.get(note.guid) or {}).get("at"),
            }
        )

    by_lesson: dict[str, list[Any]] = {}
    for lesson, note in deck.notes:
        by_lesson.setdefault(lesson, []).append(note)
    from_all = cfg.review.new_cards_from == "published"
    for lesson in published:
        notes = by_lesson.get(lesson, [])
        for ord_ in (0, 1):
            for note in notes:
                if ord_ and not note.produce and f"{note.guid}/{ord_}" not in states:
                    continue  # a variant's line: listening card only (formulas.py)
                if from_all or lesson in listened or f"{note.guid}/{ord_}" in states:
                    add(lesson, note, ord_)
    return {
        "settings": {
            "fsrs": settings_for(cfg).to_json(),
            "new_per_day": cfg.review.new_per_day,
            "day_starts_at": cfg.review.day_starts_at,
        },
        "cards": cards,
    }


# -- stats (cloud status) ----------------------------------------------------------------


@dataclass
class Stats:
    reviewed_cards: int
    due: int
    new_today: int
    new_waiting: int
    reviews_today: int
    retention: float | None  # share of review-state cards recalled, last 30 days
    retention_reviews: int
    retired_notes: int = 0  # words and sentences retired from review


def stats(
    cfg: Config,
    store: Storage,
    published: list[str],
    listened: set[str],
    now_ms: int | None = None,
) -> Stats:
    now = now_ms or _now_ms()
    start, end = day_bounds(now, cfg.review.timezone, cfg.review.day_starts_at)
    result = replay(read_log(cfg, store), scheduler_for(cfg))
    view = review_view(cfg, store, published, listened)
    live = [c for c in view["cards"] if not c["retired"]]
    due = sum(1 for c in live if is_due(result.cards.get(c["id"]), now, end))
    waiting = sum(1 for c in live if c["id"] not in result.cards)
    new_today = sum(1 for c in result.cards.values() if c["first_review"] >= start)
    since = now - RETENTION_DAYS * DAY
    graded = [e for e in result.entries if e["at"] >= since and result.before[e["id"]] == REVIEW]
    recalled = sum(1 for e in graded if e["grade"] != AGAIN)
    return Stats(
        reviewed_cards=len(result.cards),
        due=due,
        new_today=new_today,
        new_waiting=waiting,
        reviews_today=sum(1 for e in result.entries if e["at"] >= start),
        retention=recalled / len(graded) if graded else None,
        retention_reviews=len(graded),
        retired_notes=len(result.retired),
    )
