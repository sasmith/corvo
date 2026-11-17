"""Fit the FSRS parameters to each learner's own review log.

FSRS-6 ships with parameters fitted to millions of Anki users; a learner's own
history predicts their memory better once there's enough of it (Alex's alex-es: 97%
recalled, mostly Easy, where the defaults expect 90%). Like Anki, the fit uses the
FSRS team's Rust optimizer (fsrs-rs, via `fsrs-rs-python`; py-fsrs's own optimizer
needs PyTorch, far too big for the Lambda image).

When (the optimizer's guidance, and ours):

- fsrs-rs fits nothing below 8 training items and only the four initial stabilities
  below 64; the FSRS authors found ~100-200 reviews are needed before fitted parameters
  predict the *next* thousand well (ankitects/anki#3094). So a course is fitted once it
  has MIN_REVIEWS reviews of cards on a later day than the card's previous review
  ("long-term" reviews, the only ones the loss counts), and refitted every REFIT_DAYS
  (Anki's FAQ: monthly is plenty; weekly here, as reviews pile up fast at first).
- New parameters are used only if they predict this learner's log better (lower log
  loss) than both the defaults and the parameters in use, as Anki does.

Per course in storage, `courses/<course>/reviews/fsrs.json`:

    {"checked_at": iso, "status": "fitted" | "defaults" | "too_few" | "off",
     "parameters": [21 floats] | null,  # what scheduling uses (null: the defaults)
     "reviews": n long-term reviews, "cards": n, "library": "fsrs-rs-python 0.9.3",
     "log_loss": {"defaults": x, "fitted": y, "previous": z}, "rmse": {...}}

Scheduling reads it (reviews.settings_for): the server's replay and the page's
ts-fsrs both get the same parameters, and cards.json is rebuilt when they change
(reviews._read_state_doc compares a fingerprint). Run from the daily dispatcher
(aws_lambda.dispatch → fit_due_courses) and `corvo cloud fsrs`.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from importlib import metadata
from typing import Any

import fsrs

from .config import Config
from .srs import DAY
from .storage import Storage

log = logging.getLogger("corvo")

FIT = ("reviews", "fsrs.json")
MIN_REVIEWS = 200
REFIT_DAYS = 7
DECIMALS = 4
DEFAULTS = tuple(fsrs.scheduler.DEFAULT_PARAMETERS)
# py-fsrs's bounds (srs.Scheduler checks them), and ts-fsrs's floor for w19 with
# short-term scheduling on (it clips there; both sides must use the same numbers).
LOWER = list(fsrs.scheduler.LOWER_BOUNDS_PARAMETERS)
LOWER[19] = max(LOWER[19], 0.01)
UPPER = list(fsrs.scheduler.UPPER_BOUNDS_PARAMETERS)


def library() -> str:
    try:
        return f"fsrs-rs-python {metadata.version('fsrs-rs-python')}"
    except metadata.PackageNotFoundError:
        return "fsrs-rs-python ?"


def clean(params: Any) -> tuple[float, ...] | None:
    """Parameters both schedulers accept exactly: 21 finite numbers, rounded and inside
    the bounds; None if they aren't 21 numbers."""
    try:
        values = [float(x) for x in params]
    except (TypeError, ValueError):
        return None
    if len(values) != len(DEFAULTS) or any(
        v != v or v in (float("inf"), float("-inf")) for v in values
    ):
        return None
    return tuple(
        min(max(round(v, DECIMALS), lo), hi) for v, lo, hi in zip(values, LOWER, UPPER, strict=True)
    )


# -- the training data ------------------------------------------------------------------


def histories(entries: list[dict[str, Any]]) -> dict[str, list[tuple[int, int]]]:
    """Per card, its graded reviews in time order as (grade, days since the previous
    review): UTC calendar days, as srs.py and ts-fsrs count them."""
    from .reviews import graded

    out: dict[str, list[tuple[int, int]]] = {}
    last: dict[str, int] = {}
    for e in sorted(graded(entries), key=lambda e: (e["at"], e["id"])):
        prev = last.get(e["card"])
        days = 0 if prev is None else e["at"] // DAY - prev // DAY
        out.setdefault(e["card"], []).append((e["grade"], days))
        last[e["card"]] = e["at"]
    return out


def training_items(entries: list[dict[str, Any]]) -> list[Any]:
    """fsrs-rs training items: for every long-term review (a later day than the card's
    previous one), the card's history up to and including it."""
    import fsrs_rs_python as rs

    items = []
    for revs in histories(entries).values():
        for i in range(1, len(revs)):
            if revs[i][1] > 0:
                items.append(rs.FSRSItem([rs.FSRSReview(g, d) for g, d in revs[: i + 1]]))
    return items


def _evaluate(items: list[Any], params: tuple[float, ...]) -> tuple[float, float]:
    import fsrs_rs_python as rs

    e = rs.FSRS(list(params)).evaluate(items)
    return round(e.log_loss, 5), round(e.rmse_bins, 5)


def fit(entries: list[dict[str, Any]], previous: tuple[float, ...] | None = None) -> dict[str, Any]:
    """Fit parameters to a review log (no storage). `previous`: the parameters in use,
    kept unless the new ones predict the log better."""
    import fsrs_rs_python as rs

    items = training_items(entries)
    doc: dict[str, Any] = {
        "reviews": len(items),
        "cards": len(histories(entries)),
        "library": library(),
        "min_reviews": MIN_REVIEWS,
    }
    if len(items) < MIN_REVIEWS:
        return {**doc, "status": "too_few", "parameters": list(previous) if previous else None}
    raw = rs.FSRS(list(DEFAULTS)).compute_parameters(
        items, enable_short_term=True, num_relearning_steps=1
    )
    new = clean(raw)
    candidates: dict[str, tuple[float, ...]] = {"defaults": DEFAULTS}
    if previous and previous != DEFAULTS:
        candidates["previous"] = previous
    if new:
        candidates["fitted"] = new
    scores = {k: _evaluate(items, p) for k, p in candidates.items()}
    best = min(scores, key=lambda k: (scores[k][0], k != "fitted"))
    doc["log_loss"] = {k: s[0] for k, s in scores.items()}
    doc["rmse"] = {k: s[1] for k, s in scores.items()}
    if new:
        doc["candidate"] = list(new)
    if best == "defaults":
        return {**doc, "status": "defaults", "parameters": None}
    return {**doc, "status": "fitted", "parameters": list(candidates[best])}


# -- storage ------------------------------------------------------------------------------


def read_fit(cfg: Config, store: Storage) -> dict[str, Any] | None:
    data = store.get(cfg.storage_key(*FIT))
    if not data:
        return None
    try:
        doc = json.loads(data)
    except ValueError:
        log.warning("%s: %s isn't JSON; using the default FSRS parameters", cfg.course, FIT[-1])
        return None
    return doc if isinstance(doc, dict) else None


def fitted_parameters(cfg: Config, store: Storage) -> tuple[float, ...] | None:
    """The parameters to schedule with, or None for the FSRS-6 defaults (fitting off,
    not fitted yet, or a broken file)."""
    if not cfg.review.fit_parameters:
        return None
    doc = read_fit(cfg, store)
    if not doc or not doc.get("parameters"):
        return None
    return clean(doc["parameters"])


def is_due(doc: dict[str, Any] | None, now: datetime) -> bool:
    if not doc or not doc.get("checked_at"):
        return True
    try:
        at = datetime.fromisoformat(doc["checked_at"])
    except ValueError:
        return True
    return now - at >= timedelta(days=REFIT_DAYS) - timedelta(hours=1)  # a daily run's jitter


def run(
    cfg: Config, store: Storage, *, now: datetime | None = None, force: bool = False
) -> dict[str, Any] | None:
    """Refit the course if it's due (or `force`), store the result, and rebuild the card
    state if the parameters in use changed. None if nothing was due."""
    from .reviews import read_log, rebuild

    now = now or datetime.now(UTC)
    old = read_fit(cfg, store)
    if not force and not is_due(old, now):
        return None
    if not cfg.review.fit_parameters:
        doc: dict[str, Any] = {"status": "off", "parameters": None}
    else:
        previous = clean(old["parameters"]) if old and old.get("parameters") else None
        doc = fit(read_log(cfg, store), previous)
    doc["checked_at"] = now.isoformat(timespec="seconds")
    if old and old.get("fitted_at") and doc.get("parameters") == old.get("parameters"):
        doc["fitted_at"] = old["fitted_at"]
    elif doc.get("parameters"):
        doc["fitted_at"] = doc["checked_at"]
    store.put(cfg.storage_key(*FIT), json.dumps(doc, indent=1).encode())
    if (old or {}).get("parameters") != doc.get("parameters"):
        rebuild(cfg, store)
        log.info("%s: FSRS parameters now %s (%s)", cfg.course, doc["status"], doc.get("log_loss"))
    return doc


def summary(doc: dict[str, Any] | None) -> dict[str, Any]:
    """For the settings page: how this course's cards are scheduled."""
    if not doc or doc.get("status") in (None, "too_few"):
        n = (doc or {}).get("reviews", 0)
        return {"fitted": False, "reviews": n, "needs": MIN_REVIEWS}
    return {
        "fitted": doc.get("status") == "fitted",
        "reviews": doc.get("reviews", 0),
        "at": doc.get("fitted_at") or doc.get("checked_at"),
        "off": doc.get("status") == "off",
    }
