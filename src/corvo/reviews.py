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


RECEPTIVE_STEPS = (10,)  # one right answer graduates a recognition/listening card
RECEPTIVE_RETENTION_DROP = 0.05  # and it aims a little lower: longer intervals
RECEPTIVE_SHARE = 0.25  # "speaking": at most this share of a day's new cards are receptive
EASY_RUN_TO_RETIRE = 3  # Easy this many times in a row: suggest retiring the card
STABLE_TO_RETIRE = 365.0  # or FSRS stability (days) this long


def is_receptive(card_id: str) -> bool:
    """Template 0 of a note: word recognition or sentence listening (cards.TEMPLATES);
    template 1 is production (meaning → word, meaning → say the sentence)."""
    return card_id.rpartition("/")[2] == "0"


def settings_for(cfg: Config, store: Storage | None = None) -> Settings:
    """The course's scheduler settings: its fitted FSRS parameters (fsrs_fit.py) when it
    has them and [review] fit_parameters is on, else the FSRS-6 defaults; intervals are
    capped at [review] max_interval_days."""
    from .fsrs_fit import fitted_parameters

    params = fitted_parameters(cfg, store) if store is not None else None
    cap = cfg.review.max_interval_days
    if params is None:
        return Settings(desired_retention=cfg.review.desired_retention, maximum_interval=cap)
    return Settings(
        parameters=params, desired_retention=cfg.review.desired_retention, maximum_interval=cap
    )


def receptive_settings_for(cfg: Config, main: Settings) -> Settings | None:
    """With [review] focus = "speaking", recognition and listening cards graduate after
    one right answer and are scheduled for a slightly lower retention (longer intervals);
    None when they're scheduled like the rest."""
    if cfg.review.focus != "speaking":
        return None
    return Settings(
        parameters=main.parameters,
        desired_retention=round(max(0.7, main.desired_retention - RECEPTIVE_RETENTION_DROP), 4),
        learning_steps=RECEPTIVE_STEPS,
        relearning_steps=main.relearning_steps,
        maximum_interval=main.maximum_interval,
    )


@dataclass
class CourseScheduler:
    """The scheduler for each card of a course: production cards use `main`, recognition
    and listening cards `receptive` when the course has one."""

    main: Scheduler
    receptive: Scheduler | None = None

    def for_card(self, card_id: str) -> Scheduler:
        if self.receptive is not None and is_receptive(card_id):
            return self.receptive
        return self.main

    def fingerprint(self) -> str:
        """Changes whenever any card would be scheduled differently (cards.json is rebuilt)."""
        import hashlib

        parts = [self.main.settings.to_json()]
        if self.receptive is not None:
            parts.append(self.receptive.settings.to_json())
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]


def scheduler_for(cfg: Config, store: Storage | None = None) -> CourseScheduler:
    main = settings_for(cfg, store)
    receptive = receptive_settings_for(cfg, main)
    return CourseScheduler(Scheduler(main), Scheduler(receptive) if receptive else None)


def suggest_retire(state: Card | None) -> bool:
    """A card to offer retiring ("Retire this? You know it"): rated Easy the last
    EASY_RUN_TO_RETIRE times in a row, or remembered for very long (stability). Only
    ever a suggestion: the learner taps to retire (review.js suggestRetire is the same)."""
    if not state or state.get("state") != REVIEW:
        return False
    return (state.get("easy_run") or 0) >= EASY_RUN_TO_RETIRE or (
        state.get("stability") or 0
    ) >= STABLE_TO_RETIRE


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


EXTRA = ("first_review", "easy_run")  # kept beside the FSRS state, not part of it


def replay(entries: list[dict[str, Any]], scheduler: Scheduler | CourseScheduler) -> Replay:
    """Card states from the log: every review not undone, applied in time order.

    Besides the FSRS state, a card keeps `first_review` (when it was introduced) and
    `easy_run` (how many of its latest grades in a row were Easy), as review.js does.
    """
    out = Replay(entries=sorted(graded(entries), key=lambda e: (e["at"], e["id"])))
    out.retire = retirements(entries)
    pick = scheduler.for_card if isinstance(scheduler, CourseScheduler) else None
    for e in out.entries:
        card = out.cards.get(e["card"])
        out.before[e["id"]] = card["state"] if card else NEW
        state = {k: v for k, v in card.items() if k not in EXTRA} if card else None
        if state and e["at"] < (state.get("last_review") or 0):
            continue  # can't happen after sorting; guards hand-edited logs
        sched = pick(e["card"]) if pick else scheduler
        new = sched.review(state, e["grade"], e["at"])
        new["first_review"] = card["first_review"] if card else e["at"]
        new["easy_run"] = ((card or {}).get("easy_run") or 0) + 1 if e["grade"] == 4 else 0
        out.cards[e["card"]] = new
    return out


def write_state(
    cfg: Config, store: Storage, result: Replay, scheduler: CourseScheduler | None = None
) -> None:
    body = {
        "rebuilt_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "log_entries": len(result.entries),
        "scheduler": (scheduler or scheduler_for(cfg, store)).fingerprint(),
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
    """cards.json, rebuilt from the log when it's missing or was made with other
    scheduler settings (new fitted parameters, a changed focus or retention)."""
    sched = scheduler_for(cfg, store)
    data = store.get(cfg.storage_key(*STATE))
    if data:
        doc = json.loads(data)
        if doc.get("scheduler") == sched.fingerprint():
            return doc
    entries = read_log(cfg, store)
    if not entries:
        return {"cards": {}}
    result = replay(entries, sched)
    write_state(cfg, store, result, sched)
    return {"cards": result.cards, "retire": result.retire}


def rebuild(cfg: Config, store: Storage) -> Replay:
    sched = scheduler_for(cfg, store)
    result = replay(read_log(cfg, store), sched)
    write_state(cfg, store, result, sched)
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
    sched = scheduler_for(cfg, store)
    result = replay(log, sched)
    if accepted or not store.exists(cfg.storage_key(*STATE)):
        write_state(cfg, store, result, sched)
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
    speaking = cfg.review.focus == "speaking"
    # Within a lesson: "even" puts every recognition/listening card before the production
    # ones; "speaking" puts saying its sentences first, then producing its words, then
    # the rest (review.js also gives production cards most of the daily new cards).
    order: list[tuple[int, str | None]] = (
        [(1, "sentence"), (1, "vocab"), (0, "sentence"), (0, "vocab")]
        if speaking
        else [(0, None), (1, None)]
    )
    for lesson in published:
        notes = by_lesson.get(lesson, [])
        for ord_, kind in order:
            for note in notes:
                if kind is not None and note.kind != kind:
                    continue
                if ord_ and not note.produce and f"{note.guid}/{ord_}" not in states:
                    continue  # a variant's line: listening card only (formulas.py)
                if from_all or lesson in listened or f"{note.guid}/{ord_}" in states:
                    add(lesson, note, ord_)
    # Words added from Corvo Reader (reader.py): after the lessons', always offered. A
    # word a lesson already teaches is the same note (same GUID) and stays the lesson's.
    from .reader import reader_deck

    extra, extra_media = reader_deck(cfg, store)
    if extra:
        from .cards import media_base

        deck.media["reader"] = media_base(cfg.feed) or extra_media or ""
        for note in extra:
            for ord_ in (0, 1):
                add("reader", note, ord_)
    sched = scheduler_for(cfg, store)
    settings: dict[str, Any] = {
        "fsrs": sched.main.settings.to_json(),
        "new_per_day": cfg.review.new_per_day,
        "day_starts_at": cfg.review.day_starts_at,
        "focus": cfg.review.focus,
        "retire_suggest": {"easy_run": EASY_RUN_TO_RETIRE, "stability": STABLE_TO_RETIRE},
    }
    if sched.receptive is not None:
        settings["fsrs_receptive"] = sched.receptive.settings.to_json()
        settings["receptive_share"] = RECEPTIVE_SHARE
    return {"settings": settings, "cards": cards}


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
    result = replay(read_log(cfg, store), scheduler_for(cfg, store))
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
