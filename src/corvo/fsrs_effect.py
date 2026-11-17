"""What a scheduling change would do to a learner's reviews: the numbers behind a fit
(fsrs_fit.py) or a focus change, for `corvo cloud fsrs --effect`.

Two views, each for any number of schedulers (reviews.CourseScheduler):

- `intervals`: the learner's cards as they stand, replayed under that scheduler: how
  far apart reviews are now, and how many come due in the next week and month.
- `simulate`: the next N days, day by day: the cards already started plus the ones
  waiting (introduced under the course's daily limit and focus), reviewed when due.
  Whether a card is remembered comes from one "truth" memory model (the fitted
  parameters, which predict this learner's log best); grades come from the learner's
  own history (how often Hard/Good/Easy, by card kind and phase). New lessons that
  would arrive meanwhile aren't counted, so loads are lower bounds.
"""

from __future__ import annotations

import random
import statistics
from collections import Counter
from dataclasses import dataclass
from typing import Any

from .reviews import CourseScheduler, graded, is_receptive, replay
from .srs import AGAIN, DAY, LEARNING, MINUTE, NEW, RELEARNING, REVIEW, Card, Scheduler

LOOP = 8  # at most this many learning steps a day for one card


def intervals(entries: list[dict[str, Any]], sched: CourseScheduler, now_ms: int) -> dict:
    """The current cards under `sched`: median interval by kind, and reviews due soon."""
    cards = replay(entries, sched).cards
    out: dict[str, Any] = {}
    for kind, rec in (("production", False), ("receptive", True)):
        days = [
            c["scheduled_days"]
            for cid, c in cards.items()
            if c["state"] == REVIEW and is_receptive(cid) == rec
        ]
        out[kind] = {
            "cards": len(days),
            "median_days": statistics.median(days) if days else None,
            "mean_days": round(statistics.fmean(days), 1) if days else None,
        }
    due = [c["due"] for c in cards.values()]
    out["due_7d"] = sum(1 for d in due if d < now_ms + 7 * DAY)
    out["due_30d"] = sum(1 for d in due if d < now_ms + 30 * DAY)
    return out


def path(sched: Scheduler, grades: list[int], t0: int) -> list[float]:
    """Days from each review to the next for a new card graded `grades`, each review
    on the day it falls due (learning steps included as fractions of a day)."""
    card, at, out = None, t0, []
    for g in grades:
        card = sched.review(card, g, at)
        out.append(round((card["due"] - at) / DAY, 2))
        at = card["due"]
    return out


@dataclass
class Habits:
    """How the learner grades, from their log: per card kind (receptive or not) and
    phase (first sight, learning steps, recalled in review)."""

    first: dict[bool, Counter]
    learning: dict[bool, Counter]
    recalled: dict[bool, Counter]

    @classmethod
    def from_log(cls, entries: list[dict[str, Any]]) -> Habits:
        r = replay(entries, Scheduler())
        first: dict[bool, Counter] = {True: Counter(), False: Counter()}
        learning: dict[bool, Counter] = {True: Counter(), False: Counter()}
        recalled: dict[bool, Counter] = {True: Counter(), False: Counter()}
        for e in r.entries:
            rec, before = is_receptive(e["card"]), r.before[e["id"]]
            if before == NEW:
                first[rec][e["grade"]] += 1
            elif before in (LEARNING, RELEARNING):
                learning[rec][e["grade"]] += 1
            elif e["grade"] != AGAIN:
                recalled[rec][e["grade"]] += 1
        return cls(first, learning, recalled)

    @staticmethod
    def pick(rng: random.Random, counts: Counter, default: dict[int, int]) -> int:
        c = counts if sum(counts.values()) >= 10 else Counter(default)
        grades = sorted(c)
        return rng.choices(grades, weights=[c[g] for g in grades])[0]


def simulate(
    entries: list[dict[str, Any]],
    sched: CourseScheduler,
    truth: Scheduler,
    waiting: list[str],
    *,
    new_per_day: int,
    focus: str,
    receptive_share: float,
    now_ms: int,
    days: int = 30,
    seed: int = 1,
    runs: int = 20,
) -> dict[str, Any]:
    """Reviews a day over the next `days` (mean of `runs` runs), with `sched`."""
    habits = Habits.from_log(entries)
    played = replay(entries, sched)
    retired = played.retired  # retired words and sentences don't come up
    start_sched = {c: s for c, s in played.cards.items() if c.rpartition("/")[0] not in retired}
    start_truth = replay(entries, CourseScheduler(truth)).cards
    totals: list[list[int]] = []
    sims: list[_Run] = []
    for run in range(runs):
        sim = _Run(
            random.Random(seed * 1000 + run),
            habits,
            sched,
            truth,
            {cid: dict(c) for cid, c in start_sched.items()},
            {cid: dict(c) for cid, c in start_truth.items()},
        )
        queue = list(waiting)
        per_day: list[int] = []
        for d in range(days):
            day0 = now_ms + d * DAY
            noon = day0 + 12 * 60 * MINUTE
            before = sim.reviews
            for cid in sorted(sim.cards, key=lambda k: sim.cards[k]["due"]):
                c = sim.cards[cid]
                if c["due"] < day0 + DAY:
                    phase = "learning" if c["state"] != REVIEW else "review"
                    sim.study(cid, max(noon, c["due"]), phase, day0 + DAY)
            for cid in _todays_new(queue, new_per_day, focus, receptive_share):
                queue.remove(cid)
                sim.introduced += 1
                sim.study(cid, noon, "first", day0 + DAY)
            per_day.append(sim.reviews - before)
        totals.append(per_day)
        sims.append(sim)
    mean_day = [statistics.fmean(run[d] for run in totals) for d in range(days)]
    shown = sum(s.shown for s in sims)
    return {
        "reviews_per_day": round(statistics.fmean(mean_day), 1),
        "first_week_per_day": round(statistics.fmean(mean_day[:7]), 1),
        "last_week_per_day": round(statistics.fmean(mean_day[-7:]), 1),
        "busiest_day": round(max(mean_day), 1),
        "recalled": round(sum(s.recalled for s in sims) / shown, 3) if shown else None,
        "new_cards": round(sum(s.introduced for s in sims) / runs),
    }


@dataclass
class _Run:
    """One simulated run: the cards as scheduled (`cards`) and as remembered (`mem`)."""

    rng: random.Random
    habits: Habits
    sched: CourseScheduler
    truth: Scheduler
    cards: dict[str, Card]
    mem: dict[str, Card]
    reviews: int = 0
    shown: int = 0  # reviews of learned cards
    recalled: int = 0
    introduced: int = 0

    def grade(self, cid: str, at: int, phase: str) -> int:
        rec, h = is_receptive(cid), self.habits
        if phase == "first":
            return Habits.pick(self.rng, h.first[rec], {1: 1, 3: 6, 4: 3})
        if phase == "learning":
            return Habits.pick(self.rng, h.learning[rec], {1: 1, 3: 8, 4: 1})
        m = self.mem[cid]
        t = at // DAY - (m["last_review"] or at) // DAY
        if self.rng.random() >= self.truth.forgetting_curve(t, max(m["stability"], 0.001)):
            return AGAIN
        return Habits.pick(self.rng, h.recalled[rec], {2: 1, 3: 6, 4: 3})

    def study(self, cid: str, at: int, phase: str, day_end: int) -> None:
        """Review a card, and its learning steps that fall on the same day."""
        for _ in range(LOOP):
            g = self.grade(cid, at, phase)
            if phase == "review":
                self.shown += 1
                self.recalled += g != AGAIN
            self.cards[cid] = self.sched.for_card(cid).review(self.cards.get(cid), g, at)
            self.mem[cid] = self.truth.review(self.mem.get(cid), g, at)
            self.reviews += 1
            c = self.cards[cid]
            if c["state"] == REVIEW or c["due"] >= day_end:
                return
            at, phase = max(at, c["due"]), "learning"


def _todays_new(queue: list[str], limit: int, focus: str, share: float) -> list[str]:
    """Today's new cards from the waiting list (in deck order), as review.js picks them."""
    if limit <= 0:
        return list(queue)
    if focus != "speaking":
        return queue[:limit]
    prod = [c for c in queue if not is_receptive(c)]
    rec = [c for c in queue if is_receptive(c)]
    r_cap = min(-(-limit * share // 1), len(rec)) if rec else 0
    p = prod[: limit - int(r_cap)] if rec else prod[:limit]
    return p + rec[: limit - len(p)]


def log_summary(entries: list[dict[str, Any]]) -> dict[str, Any]:
    g = graded(entries)
    return {"reviews": len(g), "grades": dict(sorted(Counter(e["grade"] for e in g).items()))}
