"""Where the learner is in the syllabus: a noisy binary search over its teaching order.

The syllabus is ordered, so a learner's knowledge is roughly a prefix: they know the
points before some frontier and not the ones after. Each probe tests one point. The
frontier estimate is the boundary that disagrees least with the results so far
(correct before it, wrong after; partial counts half, and a miss below the boundary,
a gap, counts half a lucky pass above it), so one surprising answer
doesn't throw the search off. The next probe is the middle of the untested points
still compatible with that boundary. Once the frontier is pinned, the remaining
probes look for gaps below it (the untested point farthest from any tested one)
and confirm the edge just above it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..syllabus import Syllabus
from .grading import Verdict

_WEIGHT = {"correct": 0.0, "partial": 0.5, "wrong": 1.0}
GAP_COST = 0.5


@dataclass
class Placement:
    order: list[str]  # syllabus ids, in teaching order
    results: list[tuple[int, Verdict]] = field(default_factory=list)

    @classmethod
    def for_syllabus(cls, syllabus: Syllabus) -> Placement:
        return cls([p.id for p in syllabus.points])

    @property
    def n(self) -> int:
        return len(self.order)

    def record(self, point_id: str, verdict: Verdict) -> None:
        self.results.append((self.order.index(point_id), verdict))

    def tested(self) -> set[int]:
        return {i for i, _ in self.results}

    def _errors(self, b: int) -> float:
        """How badly the boundary b (know [0, b), not [b, n)) disagrees with the results.
        A miss below the boundary costs half as much as a pass above it: gaps in what
        someone knows are common, lucky passes on harder points are not."""
        err = 0.0
        for i, v in self.results:
            miss = _WEIGHT[v]
            err += GAP_COST * miss if i < b else 1.0 - miss
        return err

    def frontier_range(self) -> tuple[int, int]:
        """The boundaries (lo..hi, inclusive) that fit the results best."""
        scores = [self._errors(b) for b in range(self.n + 1)]
        best = min(scores)
        fits = [b for b, s in enumerate(scores) if s == best]
        return fits[0], fits[-1]

    def frontier(self) -> int:
        """Best single estimate: the middle of the best-fitting boundaries."""
        lo, hi = self.frontier_range()
        return (lo + hi) // 2

    def converged(self) -> bool:
        """No untested point would narrow the boundary further."""
        lo, hi = self.frontier_range()
        return not [i for i in range(lo, hi) if i not in self.tested()]

    def suggestions(self) -> list[str]:
        """Point ids to probe next, best first (at most three)."""
        tested = self.tested()
        lo, hi = self.frontier_range()
        open_ = [i for i in range(lo, hi) if i not in tested]
        picks: list[int] = []
        if open_:
            picks.append(open_[len(open_) // 2])
            # Quartiles: for a learner who is clearly near one end of the range.
            picks += [open_[len(open_) // 4], open_[(3 * len(open_)) // 4]]
        else:
            b = self.frontier()
            below = [i for i in range(b) if i not in tested]
            if below:
                anchors = sorted(tested) or [b]
                picks.append(max(below, key=lambda i: (min(abs(i - t) for t in anchors), i)))
            above = [i for i in range(b, min(self.n, b + 3)) if i not in tested]
            picks += above[:1]
            picks += [i for i in range(b - 1, -1, -1) if i not in tested and i not in picks][:1]
        return [self.order[i] for i in dict.fromkeys(picks)]

    def likely_known(self) -> list[str]:
        """Points before the frontier, minus any probed wrong (gaps)."""
        b = self.frontier()
        missed = {i for i, v in self.results if v == "wrong"}
        passed = {i for i, v in self.results if v == "correct"}
        return [self.order[i] for i in range(self.n) if (i < b and i not in missed) or i in passed]
