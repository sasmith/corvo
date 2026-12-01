"""TTS provider health for scheduled runs: credit outages and low-balance warnings.

A pool provider that runs out of credits is dropped from the lesson being made
(render.py recasts from the other voices), and the run reports it here. Health is
kept in one shared object in storage, `providers.json`, because credits belong to
the account, not to a course: every course sees the same outage, and the alert
goes out once per provider per outage. The first lesson that gets new audio from
the provider again clears it (with a short "working again" note).

The daily dispatcher also asks ElevenLabs how many characters are left
(GET /v1/user/subscription) and warns once when it drops below
`tts.elevenlabs_low_credits` of the quota. That call needs the key's user_read
permission; without it the check is recorded as skipped, never an error.

A provider that rejects its key or subscription (401/403, a disabled subscription) is
"down": dropped the same way, recorded with the time and the error, and alerted once
per provider per UTC day while it lasts. Every scheduled run first checks each pool
provider's key cheaply (`probe`: Azure issueToken, ElevenLabs /v1/user, Polly
DescribeVoices), so a dead key is known before casting; a passing check clears "down".
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .storage import Storage

log = logging.getLogger("corvo")

HEALTH_KEY = "providers.json"  # shared, not per course
NAMES = {"elevenlabs": "ElevenLabs", "azure": "Azure", "polly": "Polly", "openai": "OpenAI"}
OK, UNAVAILABLE, DOWN = "ok", "unavailable", "down"  # DOWN: rejected its key/subscription
NO_USER_READ = "ElevenLabs key lacks the user_read permission; credits left aren't checked"
PROBE = "start-of-run check"  # the "lesson" a probe failure is recorded against


@dataclass
class Alert:
    subject: str
    message: str


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def display(provider: str) -> str:
    return NAMES.get(provider, provider)


def read_health(store: Storage) -> dict[str, Any]:
    data = store.get(HEALTH_KEY)
    return json.loads(data) if data else {"providers": {}}


def write_health(store: Storage, health: dict[str, Any]) -> None:
    store.put(HEALTH_KEY, json.dumps(health, indent=2, ensure_ascii=False).encode())


def _record(health: dict[str, Any], alert: Alert, kind: str, provider: str, at: str) -> Alert:
    health["last_alert"] = {
        "at": at,
        "kind": kind,
        "provider": provider,
        "subject": alert.subject,
        "message": alert.message,
    }
    return alert


def _auth_code(reason: str) -> str:
    """The status code ("401" in "Azure TTS 401: ...") or the error's name, for the subject."""
    if m := re.search(r"\b(40[13])\b", reason):
        return m.group(1)
    if m := re.match(r"\w+ (\w+(?:Exception|Error))", reason):
        return m.group(1)
    return "auth error"


def _down_alert(name: str, reason: str, where: str, remaining: set[str] | None) -> Alert:
    code = _auth_code(reason)
    others = sorted(display(p) for p in (remaining or set()) - {name})
    using = (
        f"lessons are using {'/'.join(others)} until it's fixed"
        if others
        else "lessons that need its voices fail until it's fixed"
    )
    return Alert(
        f"Corvo: {display(name)} TTS rejected the key ({code})",
        f"{display(name)} TTS rejected the key ({code}); {using}.\n\n"
        f"  {reason}\n  (seen on {where})\n\n"
        f"Fix the key or subscription in the deployment's secret; the next run checks it "
        f"before casting and says so when {display(name)} works again. While it's down "
        "this message repeats at most once a day.",
    )


def note_run(
    store: Storage,
    *,
    course: str,
    lesson: str,
    unavailable: dict[str, str],
    working: set[str],
    down: dict[str, str] | None = None,
    probed_ok: set[str] | None = None,
    remaining: set[str] | None = None,
    now: str | None = None,
) -> list[Alert]:
    """Record a lesson's provider outcomes; return the alerts to send (de-duplicated).

    `unavailable`: providers dropped for credits/quota, with the reason.
    `down`: providers that rejected their key or subscription (in `unavailable` or not):
    state DOWN, alerted once per provider per UTC day.
    `working`: providers that synthesized new audio for the lesson.
    `probed_ok`: providers whose start-of-run check passed (clears DOWN, not UNAVAILABLE:
    a good key says nothing about credits).
    `remaining`: the providers lessons can still use, for the DOWN alert.
    """
    down = down or {}
    probed_ok = probed_ok or set()
    if not unavailable and not working and not down and not probed_ok:
        return []
    at = now or _now()
    health = read_health(store)
    providers = health.setdefault("providers", {})
    alerts: list[Alert] = []
    where = f"{course} {lesson}"
    for name, reason in sorted({**unavailable, **down}.items()):
        entry = providers.setdefault(name, {})
        if name in down:
            if entry.get("state") != DOWN:
                entry.update(state=DOWN, since=at)
            again = str(entry.get("alerted_at", ""))[:10] != at[:10]
            if again or entry.get("alerted_kind") != DOWN:
                entry.update(alerted_at=at, alerted_kind=DOWN)
                alert = _down_alert(name, reason, where, remaining)
                alerts.append(_record(health, alert, DOWN, name, at))
        elif entry.get("state") != UNAVAILABLE:
            entry.update(state=UNAVAILABLE, since=at, alerted_at=at, alerted_kind=UNAVAILABLE)
            alert = Alert(
                f"Corvo: {display(name)} out of credits; lessons continuing without it",
                f"{display(name)} refused a request for {course} {lesson}:\n  {reason}\n\n"
                f"Lessons are being recast from the other voices in the pool until it works "
                f"again. Top up or upgrade the {display(name)} account to bring its voices back; "
                f"there'll be one more message when it's back.",
            )
            alerts.append(_record(health, alert, "unavailable", name, at))
        entry.update(last_failure=at, last_failure_lesson=where, reason=reason)
    failed = set(unavailable) | set(down)
    for name in sorted((working | probed_ok) - failed):
        entry = providers.setdefault(name, {})
        if name not in working:  # only its key check passed
            entry["last_check_ok"] = at
            if entry.get("state") != DOWN:
                continue
        if entry.get("state") in (UNAVAILABLE, DOWN):
            how = "made audio for" if name in working else "accepted its key on"
            was = "down" if entry.get("state") == DOWN else "out"
            alerts.append(
                _record(
                    health,
                    Alert(
                        f"Corvo: {display(name)} is working again",
                        f"{display(name)} {how} {where}; it's back in the voice pool "
                        f"(it was {was} since {entry.get('since')}).",
                    ),
                    "recovered",
                    name,
                    at,
                )
            )
        for stale in ("since", "alerted_at", "alerted_kind", "reason"):
            entry.pop(stale, None)
        entry["state"] = OK
        if name in working:
            entry.update(last_ok=at, last_ok_lesson=where)
    write_health(store, health)
    return alerts


def describe(
    health: dict[str, Any], providers: list[str], disabled: set[str] | frozenset[str] = frozenset()
) -> list[str]:
    """Lines for `corvo cloud status`: each provider's health and the last alert.
    `disabled`: providers turned off in config (tts.disabled_providers): shown as such,
    whatever was recorded for them before."""
    entries = health.get("providers", {})
    lines = ["Voice providers:" if providers else "Voice providers: nothing recorded yet"]
    for name in providers:
        e = entries.get(name, {})
        if name in disabled:
            lines.append(f"  {display(name)}: disabled (config)")
            continue
        if e.get("state") == DOWN:
            text = (
                f"down since {e.get('since')}: {e.get('reason', '')} (last failure "
                f"{e.get('last_failure')}, {e.get('last_failure_lesson')})"
            )
        elif e.get("state") == UNAVAILABLE:
            text = f"out of credits since {e.get('since')} ({e.get('reason', '')})"
        elif e.get("state") == OK and e.get("last_ok"):
            text = f"ok (last new audio {e.get('last_ok')}, {e.get('last_ok_lesson')})"
        elif e.get("state") == OK:
            text = f"ok (key check passed {e.get('last_check_ok')})"
        else:
            text = "no outages seen"
        lines.append(f"  {display(name)}: {text}")
        sub = e.get("subscription")
        if sub:
            if "character_limit" in sub:
                left = max(0, sub["character_limit"] - sub["character_count"])
                lines.append(
                    f"    {left:,} of {sub['character_limit']:,} characters left "
                    f"({sub.get('left_fraction', 0):.0%}) at {sub.get('checked_at')}"
                    + (f", resets {sub['reset']}" if sub.get("reset") else "")
                    + (" (stale)" if "error" in sub else "")
                )
            if "error" in sub:
                lines.append(f"    credit check: {sub['error']} ({sub.get('error_at')})")
    last = health.get("last_alert")
    lines.append(
        f"Last quota alert: {last['at']}: {last['subject']}" if last else "Last quota alert: none"
    )
    return lines


def _get(url: str, key: str) -> Any:
    import httpx

    return httpx.get(url, headers={"xi-api-key": key}, timeout=20)


def elevenlabs_quota() -> dict[str, Any] | None:
    """The ElevenLabs subscription's quota now: {"character_count", "character_limit",
    "reset"} (reset: when the count goes back to 0, ISO UTC, if reported), or None when
    there's no key or the check fails (never raises). Spend uses it to price only the
    characters beyond the prepaid quota (cost.log_tts, docs/ACCOUNTS.md)."""
    from .tts import ELEVENLABS_API

    key = os.environ.get("ELEVENLABS_API_KEY")
    if not key:
        return None
    try:
        r = _get(f"{ELEVENLABS_API}/v1/user/subscription", key)
        if r.status_code != 200:
            log.warning("ElevenLabs quota check: %s", r.status_code)
            return None
        data = r.json()
        out: dict[str, Any] = {
            "character_count": int(data["character_count"]),
            "character_limit": int(data["character_limit"]),
        }
        if reset := data.get("next_character_count_reset_unix"):
            out["reset"] = datetime.fromtimestamp(int(reset), UTC).isoformat(timespec="seconds")
        return out
    except Exception as e:
        log.warning("ElevenLabs quota check failed: %s", e)
        return None


def check_elevenlabs(store: Storage, threshold: float, now: str | None = None) -> list[Alert]:
    """Check ElevenLabs credits left; return a low-balance alert once per dip below
    `threshold`. Never raises: problems are logged and recorded in providers.json."""
    from .tts import ELEVENLABS_API, elevenlabs_detail

    key = os.environ.get("ELEVENLABS_API_KEY")
    if not key or threshold <= 0:
        return []
    at = now or _now()
    health = read_health(store)
    entry = health.setdefault("providers", {}).setdefault("elevenlabs", {})
    sub = entry.get("subscription", {})
    alerts: list[Alert] = []
    try:
        r = _get(f"{ELEVENLABS_API}/v1/user/subscription", key)
        if r.status_code == 200:
            data = r.json()
            used, limit = int(data["character_count"]), int(data["character_limit"])
            left = max(0, limit - used)
            fraction = left / limit if limit else 0.0
            low = fraction < threshold
            sub = {
                "checked_at": at,
                "character_count": used,
                "character_limit": limit,
                "left_fraction": round(fraction, 4),
                "low_alerted_at": sub.get("low_alerted_at") if low else None,
            }
            if reset := data.get("next_character_count_reset_unix"):
                sub["reset"] = datetime.fromtimestamp(int(reset), UTC).isoformat(timespec="seconds")
            if low and not sub["low_alerted_at"]:
                sub["low_alerted_at"] = at
                alert = Alert(
                    f"Corvo: ElevenLabs credits low ({fraction:.0%} left)",
                    f"ElevenLabs has {left:,} of {limit:,} characters left this billing "
                    f"period ({fraction:.0%}, below the {threshold:.0%} warning level). When "
                    "they run out, lessons continue with the other voices in the pool.",
                )
                alerts.append(_record(health, alert, "low_credits", "elevenlabs", at))
            log.info("ElevenLabs: %d of %d characters left (%.0f%%)", left, limit, fraction * 100)
        else:
            status, message = elevenlabs_detail(r)
            if status in ("missing_permissions", "insufficient_permissions") or (
                r.status_code == 403
            ):
                error = NO_USER_READ
            else:
                error = f"subscription check failed: {r.status_code} {status} {message}"[:300]
            log.warning("ElevenLabs: %s", error)
            sub = {**sub, "error_at": at, "error": error}
    except Exception as e:  # never fail the dispatcher over this
        log.warning("ElevenLabs subscription check failed: %s", e)
        sub = {**sub, "error_at": at, "error": f"subscription check failed: {e}"[:300]}
    entry["subscription"] = sub
    write_health(store, health)
    return alerts


# -- the start-of-run key check ----------------------------------------------------


@dataclass
class Probe:
    """What the start-of-run check found: `down` rejected their key (provider ->
    reason), `ok` accepted it, `unknown` couldn't be checked (network, 5xx: casting
    goes ahead with them, and a real failure is caught while synthesizing)."""

    down: dict[str, str]
    ok: set[str]
    unknown: dict[str, str]


def _probe_azure(region: str) -> str | None:
    import httpx

    region = os.environ.get("AZURE_SPEECH_REGION", region)
    r = httpx.post(
        f"https://{region}.api.cognitive.microsoft.com/sts/v1.0/issueToken",
        headers={"Ocp-Apim-Subscription-Key": os.environ["AZURE_SPEECH_KEY"],
                 "Content-Length": "0"},
        timeout=15,
    )  # fmt: skip
    if r.status_code == 200:
        return None
    if r.status_code in (401, 403):
        return f"Azure TTS {r.status_code}: {r.text[:200]}".rstrip(": ")
    raise RuntimeError(f"issueToken {r.status_code}: {r.text[:200]}")


# Key works, it just can't read the account: not a reason to drop ElevenLabs.
ELEVENLABS_KEY_OK = {"missing_permissions", "insufficient_permissions"}


def _probe_elevenlabs() -> str | None:
    from .tts import ELEVENLABS_API, elevenlabs_detail

    r = _get(f"{ELEVENLABS_API}/v1/user", os.environ["ELEVENLABS_API_KEY"])
    if r.status_code == 200:
        return None
    status, message = elevenlabs_detail(r)
    if r.status_code in (401, 403) and status not in ELEVENLABS_KEY_OK:
        return f"ElevenLabs {r.status_code} {status}: {message[:200]}"
    if r.status_code in (401, 403):
        return None
    raise RuntimeError(f"/v1/user {r.status_code}: {message[:200]}")


def _probe_polly(region: str) -> str | None:
    import boto3

    from .tts import aws_auth_error

    try:
        boto3.client("polly", region_name=region).describe_voices(LanguageCode="en-US")
    except Exception as e:
        # Not allowed to list voices says nothing about synthesizing: unknown, not down.
        code = getattr(e, "response", {}).get("Error", {}).get("Code", type(e).__name__)
        if aws_auth_error(e) and code not in ("AccessDeniedException", "AccessDenied"):
            return f"Polly {type(e).__name__}: {e}"[:300]
        raise
    return None


def probe(cfg: Any, providers: set[str]) -> Probe:
    """Check each of `providers` (a TTSConfig's pool providers) with a free request.
    Never raises; providers without a check (espeak, ...) are left out."""
    checks = {
        "azure": lambda: _probe_azure(cfg.azure_region),
        "elevenlabs": _probe_elevenlabs,
        "polly": lambda: _probe_polly(cfg.polly_region),
    }
    result = Probe({}, set(), {})
    off = set(getattr(cfg, "disabled_providers", []))  # turned off: never called
    for name in sorted((providers & set(checks)) - off):
        try:
            reason = checks[name]()
        except Exception as e:
            log.warning("%s key check: %s", display(name), e)
            result.unknown[name] = f"{type(e).__name__}: {e}"[:300]
            continue
        if reason is None:
            result.ok.add(name)
        else:
            log.warning("%s key check failed: %s", display(name), reason)
            result.down[name] = reason
    return result
