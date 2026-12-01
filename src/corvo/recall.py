"""Recall: what flashcard reviews say about each learner-state item (roadmap signal 2).

Cards map to items through their notes (cards.py): a vocab note teaches a word
(its lemma), a sentence note a phrase (its text). Per item, over its cards:

- **struggling**: at least `review.lapses_to_review` lapses (Again on a learned card)
  in the last 30 days. The item is due in the next lesson's review, even if the
  exposure schedule says it's done.
- **known**: every reviewed card is a review card with stability of at least
  `review.known_after_days` and no recent lapse. It comes up in lesson review half as
  often (one extra interval at its stage). A word or sentence the learner retired from
  flashcards ("too easy") is known too, whatever its reviews say.

Items without reviews keep the exposure schedule (state.py).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .srs import AGAIN, DAY, REVIEW

RECENT_DAYS = 30


@dataclass
class ItemRecall:
    item: str
    reviews: int = 0
    recent_lapses: int = 0
    cards: int = 0  # cards of this item that have been reviewed
    min_stability: float | None = None  # over those cards, if all are review cards
    struggling: bool = False
    known: bool = False


def item_recall(
    card_items: dict[str, str],
    result: Any,
    now_ms: int,
    *,
    lapses_to_review: int = 2,
    known_after_days: float = 21,
) -> dict[str, ItemRecall]:
    """Per item, from a reviews.Replay and the deck's card → item map."""
    out: dict[str, ItemRecall] = {}
    since = now_ms - RECENT_DAYS * DAY
    for e in result.entries:
        item = card_items.get(e["card"])
        if not item:
            continue
        r = out.setdefault(item, ItemRecall(item))
        r.reviews += 1
        if e["at"] >= since and e["grade"] == AGAIN and result.before[e["id"]] == REVIEW:
            r.recent_lapses += 1
    for cid, card in result.cards.items():
        item = card_items.get(cid)
        if not item or item not in out:
            continue
        r = out[item]
        r.cards += 1
        stable = card["stability"] if card["state"] == REVIEW else 0.0
        r.min_stability = stable if r.min_stability is None else min(r.min_stability, stable)
    for r in out.values():
        r.struggling = r.recent_lapses >= lapses_to_review
        r.known = (
            not r.struggling
            and r.recent_lapses == 0
            and r.min_stability is not None
            and r.min_stability >= known_after_days
        )
    # A word or sentence the learner retired from flashcards (too easy) is known.
    retired = getattr(result, "retired", set())
    for cid, item in card_items.items():
        if cid.rpartition("/")[0] in retired:
            r = out.setdefault(item, ItemRecall(item))
            r.known, r.struggling = True, False
    return out


def load_recall(cfg: Any, store: Any = None, now_ms: int | None = None) -> dict[str, ItemRecall]:
    """The course's recall signal from storage; empty without storage or reviews."""
    from .cards import load_deck
    from .cloud import remote_entries
    from .listened import published_ids
    from .reviews import _now_ms, read_log, replay, scheduler_for
    from .storage import make_storage

    store = store or make_storage(cfg.storage)
    if store is None:
        return {}
    log = read_log(cfg, store)
    if not log:
        return {}
    from .manifest import version

    entries = remote_entries(cfg, store)
    versions = {e["id"]: version(e) for e in entries}
    deck = load_deck(cfg, store, published_ids(entries), versions)
    from .reader import reader_notes

    deck.notes += [("reader", n) for n in reader_notes(cfg, store)]  # Corvo Reader's cards
    return item_recall(
        deck.items(),
        replay(log, scheduler_for(cfg, store)),
        now_ms or _now_ms(),
        lapses_to_review=cfg.review.lapses_to_review,
        known_after_days=cfg.review.known_after_days,
    )
