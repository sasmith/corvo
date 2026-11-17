"""Grammar recycling: taught grammar points as spaced-repetition items.

FSI keeps reworking earlier units' patterns in later units. Here each grammar point
a lesson teaches becomes a review item in the course's state (state.py, table
`grammar_srs`): a stability (in lessons), the lesson it's due, when it was last
practised, how often it has been recycled, and its lapses. Each lesson recycles the
1-2 most overdue points with short production drills (a transformation or
substitution drill on the old pattern, written with today's vocabulary; drills.py)
and the review translation groups, the way due noun items come back.

Scheduling is by lessons, not days, like the rest of the learner state: lessons are
what the learner actually works through, and a week off shouldn't pile up a backlog.
It's time-based (an expanding schedule), since nothing yet grades how well the
learner produced an old pattern:

- A point taught in lesson n is first due in lesson n + FIRST_INTERVAL.
- Each recycle multiplies its stability by GROWTH (2 -> 5 -> 12.5 -> 31 lessons): the
  FSRS shape (stability grows with each successful review) without per-review
  grades. A point recycled early (pulled ahead) grows in proportion to how much of its
  interval had passed, as FSRS gives less for an early review.
- Lapse: flashcards are the one recall signal there is. When a dialog line tagged
  with the point (grammar_tags) is being forgotten on its flashcard (recall.py:
  struggling), the point is due now, ahead of the others, and its stability halves
  when it's recycled.
- Past ~30 lessons a point rarely comes due again within a course: by then later
  lessons lean on it anyway.

With one new point a lesson and two recycle slots, the schedule asks for more
reviews (about four a point) than there are slots, so the most overdue points go
first (overdue relative to their interval); a point recycled late still only grows
by GROWTH, so nothing is skipped.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

FIRST_INTERVAL = 2  # lessons from teaching a point to its first recycle
GROWTH = 2.5  # stability multiplier per recycle
LAPSE_FACTOR = 0.5  # stability multiplier when it's recycled after a lapse
MIN_STABILITY = 2.0
SEED_MAX_STABILITY = 15.0  # migration: the most an unrecycled backlog point is credited


@dataclass
class GrammarCard:
    """One grammar point's schedule (a row of `grammar_srs`)."""

    point: str
    stability: float  # lessons
    due_seq: int
    last_seq: int  # the lesson that taught or last recycled it
    reps: int = 0  # times recycled
    lapses: int = 0


def new_card(point: str, seq: int) -> GrammarCard:
    """A point taught in lesson `seq`."""
    return GrammarCard(point, float(FIRST_INTERVAL), seq + FIRST_INTERVAL, seq)


def recycled(card: GrammarCard, seq: int, *, lapsed: bool = False) -> GrammarCard:
    """The card after it was recycled in lesson `seq`. It's due again a whole
    stability later (rounded up, so a point recycled on time grows by GROWTH)."""
    s = card.stability
    if lapsed:
        s = max(MIN_STABILITY, s * LAPSE_FACTOR)
    else:
        elapsed = max(0, seq - card.last_seq)
        s = s * (1 + (GROWTH - 1) * min(1.0, elapsed / s))
    s = round(s, 3)
    return GrammarCard(
        card.point,
        s,
        seq + max(1, math.ceil(s)),
        seq,
        card.reps + 1,
        card.lapses + (1 if lapsed else 0),
    )


def seed(points: list[tuple[str, int]], upcoming: int) -> list[GrammarCard]:
    """Cards for points taught before grammar recycling existed (migration).

    `points`: (point, the lesson that last taught or drilled it). A point practised
    within FIRST_INTERVAL lessons is on the normal schedule. The rest are a backlog,
    which mustn't flood one lesson: most recently practised first (least
    consolidated), they come due one a lesson from `upcoming` on, leaving the other
    recycle slot for points taught from now on. Their stability is credited at half
    their age (2-15 lessons), since every later lesson leaned on them a little; they
    count as never recycled (reps 0).
    """
    cards: list[GrammarCard] = []
    backlog: list[tuple[str, int]] = []
    for point, last in points:
        if upcoming - last <= FIRST_INTERVAL:
            cards.append(new_card(point, last))
        else:
            backlog.append((point, last))
    backlog.sort(key=lambda p: -p[1])  # stable: ties keep the caller's (syllabus) order
    for i, (point, last) in enumerate(backlog):
        s = min(SEED_MAX_STABILITY, max(MIN_STABILITY, (upcoming - last) / 2))
        cards.append(GrammarCard(point, s, upcoming + i, last))
    return cards


def struggling_points(
    lines: dict[str, list[str]], recall: dict | None, cards: Iterable[GrammarCard], upcoming: int
) -> set[str]:
    """Points whose tagged dialog lines are being forgotten on their flashcards
    (`lines`: point -> phrase item ids). A point practised within FIRST_INTERVAL
    lessons isn't lapsed again (the recall window is ~30 days)."""
    if not recall:
        return set()
    out = set()
    for card in cards:
        if upcoming - card.last_seq < FIRST_INTERVAL:
            continue
        for iid in lines.get(card.point, []):
            r = recall.get(iid)
            if r is not None and getattr(r, "struggling", False):
                out.add(card.point)
                break
    return out


def pick(
    cards: Iterable[GrammarCard],
    upcoming: int,
    *,
    max_points: int,
    exclude: Iterable[str] = (),
    lapsed: Iterable[str] = (),
    order: dict[str, int] | None = None,
) -> list[str]:
    """The points to recycle in lesson `upcoming`, due first: lapsed ones, then due
    ones, most overdue for their interval first (ties: due earlier, then syllabus
    order). When none is due, the one due soonest is pulled ahead, so every lesson
    reworks an earlier pattern."""
    if max_points <= 0:
        return []
    skip = set(exclude)
    lapsed = set(lapsed)
    order = order or {}
    pool = [c for c in cards if c.point not in skip and c.last_seq < upcoming]

    def rank(c: GrammarCard) -> tuple:
        overdue = (upcoming - c.due_seq) / max(c.stability, 1.0)
        return (c.point not in lapsed, -overdue, c.due_seq, order.get(c.point, 0), c.point)

    due = sorted((c for c in pool if c.point in lapsed or c.due_seq <= upcoming), key=rank)
    if due:
        return [c.point for c in due[:max_points]]
    ahead = sorted(pool, key=lambda c: (c.due_seq, order.get(c.point, 0), c.point))
    return [ahead[0].point] if ahead else []
