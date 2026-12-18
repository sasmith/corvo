"""Monthly spending caps: what each account and the whole deployment spent this month.

Spend is computed from the courses' cost logs (cost.jsonl in storage, cost.py), priced
with PRICES below. The log keeps raw usage (tokens, characters), so a price change here
reprices the whole month.

Caps (`[spend]` in corvo.toml; an account's `cap_usd` in accounts.py overrides its own):

- `account_monthly_usd` (default $10): every course an account owns, together
- `total_monthly_usd` (default $50): every course in the deployment

The dispatcher and the worker call `check()` before any LLM or TTS work. Over a cap,
the course is paused for the rest of the month (status "capped", cloud.py), Alex gets
one alert per month and scope, and the learner's page shows a calm note.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .config import SpendConfig
from .storage import Storage

log = logging.getLogger("corvo")

# USD per million tokens: (input, output, cache write, cache read). Anthropic list
# prices, checked 2026-10-26 (docs.anthropic.com/en/docs/about-claude/pricing); cache
# writes at the 5-minute rate.
LLM_PRICES: dict[str, tuple[float, float, float, float]] = {
    "claude-fable-5-1": (10.0, 50.0, 12.5, 0.25),
    "claude-opus-5-5": (4.0, 20.0, 5.0, 0.20),
    "claude-opus-5": (5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-8": (5.0, 25.0, 6.25, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0, 2.5, 0.10),
    "claude-haiku-4-5": (1.0, 5.0, 1.25, 0.10),  # Corvo Reader (reader.py)
    # Prompts up to 100k tokens (over: 5x); checked 2026-11-30.
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
}
# A model missing from the table is priced as the dearest one, so a cap errs early.
UNKNOWN_LLM = max(LLM_PRICES.values())

# USD per million characters billed (cache hits cost nothing, cost.log_tts).
# Polly: generative (what the cloud config uses), us-east-1. Azure: neural voices.
# ElevenLabs: a subscription's credits. Characters within the monthly quota are
# prepaid, so they cost $0 here; an entry's `overage_characters` (cost.log_tts) are
# priced at the Creator plan's overage rate ($0.30 per 1,000). An entry without that
# field (quota unreadable, or logged before it existed) is priced in full, erring
# high. Its count is credits, not characters sent: turbo models bill half, and an
# accent tag counts (ElevenLabsProvider.billed_chars). docs/ACCOUNTS.md.
TTS_PRICES: dict[str, float] = {
    "polly": 30.0,
    "azure": 16.0,
    "elevenlabs": 300.0,
    "kokoro": 0.0,  # local
    "espeak": 0.0,  # local
    # Speech to text of the learner's recordings (recordings.py): the free (F0) Speech
    # resource's 5 hours a month; past them requests fail rather than bill.
    "azure-stt": 0.0,
}
UNKNOWN_TTS = max(TTS_PRICES.values())


def entry_usd(e: dict[str, Any]) -> float:
    """One cost-log entry's price. Corvo Reader's entries (kind "reader", reader.py) and
    extra listening's (kind "extra", extras.py) are priced as a model call when they name
    a model, else as voice characters."""
    side = e.get("kind") in ("reader", "extra", "recording")
    if e.get("kind") == "llm" or (side and e.get("model")):
        p_in, p_out, p_write, p_read = LLM_PRICES.get(str(e.get("model")), UNKNOWN_LLM)
        tokens = (
            (e.get("input_tokens") or 0) * p_in
            + (e.get("output_tokens") or 0) * p_out
            + (e.get("cache_creation_input_tokens") or 0) * p_write
            + (e.get("cache_read_input_tokens") or 0) * p_read
        )
        return tokens / 1e6
    if e.get("kind") == "tts" or (side and e.get("provider")):
        chars = e.get("characters") or 0
        if e.get("provider") == "elevenlabs" and "overage_characters" in e:
            # Prepaid quota: only characters past it cost anything (cost.log_tts).
            chars = e["overage_characters"] or 0
        return chars * TTS_PRICES.get(str(e.get("provider")), UNKNOWN_TTS) / 1e6
    return 0.0


def month_of(when: datetime | None = None) -> str:
    return (when or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m")


def parse_log(data: bytes | None) -> list[dict[str, Any]]:
    if not data:
        return []
    out = []
    for line in data.decode("utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue  # a torn last line from an interrupted run
    return out


def course_spend(entries: Iterable[dict[str, Any]], month: str) -> dict[str, float]:
    """{"llm": usd, "tts": usd, "reader": usd, "extra": usd, "recording": usd} of the
    entries logged in `month` (YYYY-MM, UTC). "reader" is Corvo Reader's model and audio
    use (reader.py), "extra" extra listening's (extras.py), "recording" the scoring of the
    learner's own recordings (recordings.py)."""
    out = {"llm": 0.0, "tts": 0.0, "reader": 0.0, "extra": 0.0, "recording": 0.0}
    for e in entries:
        if str(e.get("at", "")).startswith(month) and e.get("kind") in out:
            out[e["kind"]] += entry_usd(e)
    return out


def cost_log_key(course: str) -> str:
    return f"courses/{course}/cost.jsonl"


def reader_log_key(course: str) -> str:
    """Corvo Reader's cost log (reader.py): its own object, since the worker rewrites
    cost.jsonl at the end of each run."""
    return f"courses/{course}/reader/cost.jsonl"


def stored_course_spend(
    store: Storage, course: str, month: str, lessons_log: bytes | None = None
) -> dict[str, float]:
    """A course's spend from storage: its cost log (or `lessons_log`, a working copy)
    plus the reader's."""
    data = store.get(cost_log_key(course)) if lessons_log is None else lessons_log
    entries = parse_log(data) + parse_log(store.get(reader_log_key(course)))
    return course_spend(entries, month)


@dataclass
class Spend:
    """One month's spend, per course and per owning account."""

    month: str
    courses: dict[str, dict[str, float]] = field(default_factory=dict)  # course -> kind -> usd
    owners: dict[str, str] = field(default_factory=dict)  # course -> account email
    # In-app intakes not (yet) turned into a course, per account (Accounts.intake_spend).
    intakes: dict[str, float] = field(default_factory=dict)

    def course(self, name: str) -> float:
        return sum(self.courses.get(name, {}).values())

    def account(self, email: str) -> float:
        own = sum(self.course(c) for c, owner in self.owners.items() if owner == email)
        return own + self.intakes.get(email, 0.0)

    @property
    def total(self) -> float:
        return sum(self.course(c) for c in self.courses) + sum(self.intakes.values())

    def by_account(self) -> dict[str, float]:
        out: dict[str, float] = defaultdict(float)
        for c in self.courses:
            out[self.owners.get(c, "")] += self.course(c)
        for email, usd in self.intakes.items():
            out[email] += usd
        return dict(out)


def read_spend(
    store: Storage,
    courses: Iterable[str],
    owners: dict[str, str],
    month: str | None = None,
    intakes: dict[str, float] | None = None,
) -> Spend:
    month = month or month_of()
    spend = Spend(month, owners=dict(owners), intakes=dict(intakes or {}))
    for name in sorted(set(courses) | set(owners)):
        spend.courses[name] = stored_course_spend(store, name, month)
    return spend


@dataclass
class Verdict:
    ok: bool
    scope: str = ""  # "account" or "total" when not ok
    spent: float = 0.0
    cap: float = 0.0
    owner: str | None = None

    @property
    def reason(self) -> str:
        if self.ok:
            return "under the spending caps"
        who = f"account {self.owner}" if self.scope == "account" else "all courses"
        return f"monthly spending cap reached for {who}: ${self.spent:.2f} of ${self.cap:.2f}"


def verdict(
    spend: Spend, course: str, cfg: SpendConfig, account_cap: float | None = None
) -> Verdict:
    """Whether `course` may spend more this month."""
    if spend.total >= cfg.total_monthly_usd:
        return Verdict(False, "total", spend.total, cfg.total_monthly_usd)
    owner = spend.owners.get(course)
    if owner:
        cap = cfg.account_monthly_usd if account_cap is None else account_cap
        spent = spend.account(owner)
        if spent >= cap:
            return Verdict(False, "account", spent, cap, owner)
    return Verdict(True, owner=owner)


def account_verdict(
    spend: Spend,
    email: str,
    cfg: SpendConfig,
    account_cap: float | None = None,
    extra: float = 0.0,
) -> Verdict:
    """Whether an account may spend more this month (an in-app intake has no course yet).
    `extra`: what the next piece of work is expected to cost (a language request), which
    must fit under the caps too."""
    if spend.total + extra >= cfg.total_monthly_usd:
        return Verdict(False, "total", spend.total, cfg.total_monthly_usd)
    cap = cfg.account_monthly_usd if account_cap is None else account_cap
    spent = spend.account(email)
    if spent + extra >= cap:
        return Verdict(False, "account", spent, cap, email)
    return Verdict(True, owner=email)


ALERTS = "spend/alerts"  # storage: one marker per month and scope, so Alex hears once


def alert_once(store: Storage, v: Verdict, month: str, send: Callable[[str, str], None]) -> bool:
    """Send the cap alert for this month and scope unless it went out already."""
    scope = v.owner if v.scope == "account" and v.owner else "total"
    key = f"{ALERTS}/{month}/{scope.replace('/', '_')}.json"
    if store.exists(key):
        return False
    store.put(key, json.dumps({"at": datetime.now(UTC).isoformat(), "reason": v.reason}).encode())
    send(
        f"Corvo: spending cap reached ({scope})",
        f"{v.reason} in {month}.\n\nCourses are paused until next month. To go on now, "
        "raise the cap: [spend] in infra/corvo.cloud.toml (deploy), or for one account "
        "`corvo spend cap <email> <usd>`.",
    )
    return True


def parse_month(value: str | None) -> str:
    if not value:
        return month_of()
    datetime.strptime(value, "%Y-%m")  # ValueError if not YYYY-MM
    return value


def owners_or_default(owners: dict[str, str], courses: Iterable[str], admin: str | None) -> dict:
    """Courses with no recorded owner belong to the admin (Alex's courses predate accounts)."""
    out = dict(owners)
    for c in courses:
        if c not in out and admin:
            out[c] = admin
    return out


def log_cap_check(course: str, v: Verdict) -> None:
    if not v.ok:
        log.warning("%s: %s", course, v.reason)
