"""FSRS scheduling for the review cards, identical on the server and on the page.

The page schedules with ts-fsrs (data/web/ts-fsrs.js, version below) so reviews work
offline; the server replays the review log (reviews.py) to get the authoritative card
state. The two must agree to the millisecond, or a card would jump when the page syncs.

py-fsrs (`fsrs`) supplies the FSRS-6 default parameters and their bounds check
(and later, its optimizer could fit parameters to the log). Its step function isn't used, because it
differs from ts-fsrs in ways no setting changes: it counts elapsed days as whole
24-hour periods (ts-fsrs counts UTC calendar days), keeps fractional learning
steps (5.5 min "Hard"; ts-fsrs rounds to 6), doesn't keep Hard < Good < Easy for
review intervals, and doesn't round memory state to 8 decimals. So `review()`
below is ts-fsrs 5.4's BasicScheduler (short-term on, fuzz off) written out in
Python, and tests/test_srs.py runs both on the same review sequences.

Card state is plain JSON, shared with the page (data/web/review.js):

    {"state": 0-3, "step": int, "stability": float, "difficulty": float,
     "due": ms, "last_review": ms | None, "reps": int, "lapses": int,
     "scheduled_days": int, "elapsed_days": int}

States follow ts-fsrs: 0 New, 1 Learning, 2 Review, 3 Relearning (py-fsrs uses the
same numbers and has no New). Times are epoch milliseconds.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import fsrs

TS_FSRS_VERSION = "5.4.2"
NEW, LEARNING, REVIEW, RELEARNING = 0, 1, 2, 3
AGAIN, HARD, GOOD, EASY = 1, 2, 3, 4
MINUTE = 60_000
DAY = 86_400_000
S_MIN, S_MAX = 0.001, 36500.0

Card = dict[str, Any]


def _round(x: float) -> int:
    """JavaScript's Math.round: halves go up (Python's round() goes to even)."""
    return math.floor(x + 0.5)


def _round8(x: float) -> float:
    return _round(x * 1e8) / 1e8


def _clamp(x: float, lo: float, hi: float) -> float:
    return min(max(x, lo), hi)


def new_card(now_ms: int) -> Card:
    return {
        "state": NEW,
        "step": 0,
        "stability": 0.0,
        "difficulty": 0.0,
        "due": now_ms,
        "last_review": None,
        "reps": 0,
        "lapses": 0,
        "scheduled_days": 0,
        "elapsed_days": 0,
    }


@dataclass(frozen=True)
class Settings:
    """Scheduler settings; the page gets the same values from GET .../review."""

    parameters: tuple[float, ...] = tuple(fsrs.scheduler.DEFAULT_PARAMETERS)
    desired_retention: float = 0.9
    learning_steps: tuple[int, ...] = (1, 10)  # minutes
    relearning_steps: tuple[int, ...] = (10,)
    maximum_interval: int = 36500

    def to_json(self) -> dict[str, Any]:
        """ts-fsrs's FSRSParameters, as the page passes them to fsrs()."""
        return {
            "w": list(self.parameters),
            "request_retention": self.desired_retention,
            "learning_steps": [f"{m}m" for m in self.learning_steps],
            "relearning_steps": [f"{m}m" for m in self.relearning_steps],
            "maximum_interval": self.maximum_interval,
            "enable_fuzz": False,
            "enable_short_term": True,
        }


@dataclass
class Scheduler:
    settings: Settings = field(default_factory=Settings)

    def __post_init__(self) -> None:
        s = self.settings
        # py-fsrs checks the parameters' count and bounds, and gives us the curve.
        self.py = fsrs.Scheduler(
            parameters=s.parameters,
            desired_retention=s.desired_retention,
            maximum_interval=s.maximum_interval,
            enable_fuzzing=False,
        )
        w = s.parameters
        self.w = w
        self.decay = -w[20]
        self.factor = _round8(math.exp(math.log(0.9) / self.decay) - 1)
        if not 0 < s.desired_retention <= 1:
            raise ValueError("desired retention must be in (0, 1]")
        self.interval_modifier = _round8(
            (math.pow(s.desired_retention, 1 / self.decay) - 1) / self.factor
        )

    # -- FSRS-6 formulas (ts-fsrs FSRSAlgorithm) ----------------------------------------

    def forgetting_curve(self, elapsed_days: float, stability: float) -> float:
        return _round8(math.pow(1 + self.factor * elapsed_days / stability, self.decay))

    def init_stability(self, g: int) -> float:
        return max(self.w[g - 1], 0.1)

    def init_difficulty(self, g: int) -> float:
        return _round8(self.w[4] - math.exp((g - 1) * self.w[5]) + 1)

    def next_difficulty(self, d: float, g: int) -> float:
        delta = -self.w[6] * (g - 3)
        next_d = d + _round8(delta * (10 - d) / 9)
        init = self.init_difficulty(EASY)
        return _clamp(_round8(self.w[7] * init + (1 - self.w[7]) * next_d), 1, 10)

    def next_recall_stability(self, d: float, s: float, r: float, g: int) -> float:
        w = self.w
        hard = w[15] if g == HARD else 1
        easy = w[16] if g == EASY else 1
        inc = math.exp(w[8]) * (11 - d) * math.pow(s, -w[9]) * (math.exp((1 - r) * w[10]) - 1)
        return _round8(_clamp(s * (1 + inc * hard * easy), S_MIN, S_MAX))

    def next_forget_stability(self, d: float, s: float, r: float) -> float:
        w = self.w
        sf = w[11] * math.pow(d, -w[12]) * (math.pow(s + 1, w[13]) - 1) * math.exp((1 - r) * w[14])
        return _round8(_clamp(sf, S_MIN, S_MAX))

    def next_short_term_stability(self, s: float, g: int) -> float:
        w = self.w
        sinc = math.pow(s, -w[19]) * math.exp(w[17] * (g - 3 + w[18]))
        if g >= HARD:
            sinc = max(sinc, 1)
        return _round8(_clamp(s * sinc, S_MIN, S_MAX))

    def next_state(
        self, d: float, s: float, t: int, g: int, r: float | None = None
    ) -> tuple[float, float]:
        """(difficulty, stability) after grade g, t calendar days after the last review."""
        if d == 0 and s == 0:
            return _clamp(self.init_difficulty(g), 1, 10), self.init_stability(g)
        if r is None:
            r = self.forgetting_curve(t, s)
        if t == 0:
            new_s = self.next_short_term_stability(s, g)
        elif g == AGAIN:
            after_fail = self.next_forget_stability(d, s, r)
            floor = s / math.exp(self.w[17] * self.w[18])
            new_s = _clamp(_round8(floor), S_MIN, after_fail)
        else:
            new_s = self.next_recall_stability(d, s, r, g)
        return self.next_difficulty(d, g), new_s

    def next_interval(self, stability: float) -> int:
        days = _round(stability * self.interval_modifier)
        return min(max(1, days), self.settings.maximum_interval)

    # -- learning steps (ts-fsrs BasicLearningStepsStrategy) ----------------------------

    def _step(self, state: int, step: int, g: int) -> tuple[int, int]:
        """(minutes until due, next step) for a card in learning; (0, 0) means graduate."""
        steps: Sequence[int] = (
            self.settings.relearning_steps
            if state in (REVIEW, RELEARNING)
            else self.settings.learning_steps
        )
        if not steps or step >= len(steps):
            return 0, 0
        if state == REVIEW:
            return (steps[max(0, step)], 0) if g == AGAIN else (0, 0)
        if g == AGAIN:
            return steps[0], 0
        if g == HARD:
            if len(steps) == 1:
                return _round(steps[0] * 1.5), step
            return _round((steps[0] + steps[1]) / 2), step
        if g == GOOD and step + 1 < len(steps) and steps[step + 1]:
            return steps[step + 1], step + 1
        return 0, 0

    def _apply_steps(self, before: Card, card: Card, g: int, to_state: int, now: int) -> None:
        minutes, next_step = self._step(before["state"], before["step"] or 0, g)
        minutes = max(0, minutes)
        if 0 < minutes < 1440:
            card.update(step=next_step, scheduled_days=0, state=to_state)
            card["due"] = now + _round(minutes) * MINUTE
        elif minutes >= 1440:
            card.update(step=next_step, state=REVIEW, scheduled_days=minutes // 1440)
            card["due"] = now + _round(minutes) * MINUTE
        else:
            days = self.next_interval(card["stability"])
            card.update(step=0, state=REVIEW, scheduled_days=days, due=now + days * DAY)

    # -- one review ------------------------------------------------------------------

    def review(self, card: Card | None, grade: int, now_ms: int) -> Card:
        """The card after a review graded 1 (Again) .. 4 (Easy) at now_ms."""
        if grade not in (AGAIN, HARD, GOOD, EASY):
            raise ValueError(f"grade must be 1-4, not {grade!r}")
        before = dict(card) if card else new_card(now_ms)
        t = 0
        if before["state"] != NEW and before.get("last_review") is not None:
            t = now_ms // DAY - before["last_review"] // DAY
        if t < 0:
            raise ValueError("review is earlier than the card's last review")
        base = {**before, "last_review": now_ms, "elapsed_days": t, "reps": before["reps"] + 1}
        d, s = before["difficulty"], before["stability"]
        state = before["state"]

        if state in (NEW, LEARNING, RELEARNING):
            nd, ns = self.next_state(d, s, t, grade)
            out = {**base, "difficulty": nd, "stability": ns}
            self._apply_steps(before, out, grade, LEARNING if state == NEW else state, now_ms)
            return out

        # Review: every grade from the same retrievability; keep Hard < Good < Easy.
        r = self.forgetting_curve(t, s)
        nexts = {g: self.next_state(d, s, t, g, r) for g in (AGAIN, HARD, GOOD, EASY)}
        nd, ns = nexts[grade]
        out = {**base, "difficulty": nd, "stability": ns}
        if grade == AGAIN:
            self._apply_steps(before, out, AGAIN, RELEARNING, now_ms)
            out["lapses"] = before["lapses"] + 1
            return out
        hard = self.next_interval(nexts[HARD][1])
        good = self.next_interval(nexts[GOOD][1])
        hard = min(hard, good)
        good = max(good, hard + 1)
        easy = max(self.next_interval(nexts[EASY][1]), good + 1)
        days = {HARD: hard, GOOD: good, EASY: easy}[grade]
        out.update(state=REVIEW, step=0, scheduled_days=days, due=now_ms + days * DAY)
        return out
