"""The learner's lesson page: which lessons have been heard, and its private link.

Every course gets one page (served by the API Lambda, see aws_lambda.api) at
`<web url>/c/<course>#t=<token>`. It lists the published lessons, newest first,
with their PDF and audio, and a "Listened" toggle. The token is the only password;
it lives in storage, never in git:

- `courses/<course>/web/token`        the page's token (`comenius cloud link --rotate`)
- `courses/<course>/listened.json`    {"lessons": {"es-0001": "<when marked>", ...}}
- `courses/<course>/events/<ts>-<lesson>.json`   every toggle, for the record

With `[schedule] pacing = "heard"`, the dispatcher counts a published lesson as
unheard until it's marked Listened (cloud.due), and marking one Listened queues a run.
"""

from __future__ import annotations

import hmac
import json
import secrets
from datetime import UTC, datetime
from typing import Any

from .config import Config
from .storage import Storage

LISTENED = "listened.json"
TOKEN = ("web", "token")
WEB_URL_KEY = "web/url"  # shared, not per course: the API's base URL, cached by `cloud link`


def _now() -> datetime:
    return datetime.now(UTC)


# -- token ---------------------------------------------------------------------------


def read_token(cfg: Config, store: Storage) -> str | None:
    data = store.get(cfg.storage_key(*TOKEN))
    return data.decode().strip() if data else None


def ensure_token(cfg: Config, store: Storage, *, rotate: bool = False) -> str:
    """The course's token, made if there's none yet (or replaced, with `rotate`)."""
    token = None if rotate else read_token(cfg, store)
    if not token:
        token = secrets.token_urlsafe(24)
        store.put(cfg.storage_key(*TOKEN), token.encode())
    return token


def token_ok(expected: str | None, given: str | None) -> bool:
    """Constant-time comparison; no token set means no access."""
    if not expected or not given:
        return False
    return hmac.compare_digest(expected.encode(), given.encode())


def page_url(base: str, course: str, token: str) -> str:
    return f"{base.rstrip('/')}/c/{course}#t={token}"


# -- listened ------------------------------------------------------------------------


def read_listened(cfg: Config, store: Storage) -> dict[str, str]:
    """Lesson id → when it was marked Listened."""
    data = store.get(cfg.storage_key(LISTENED))
    return json.loads(data)["lessons"] if data else {}


def set_heard(
    cfg: Config, store: Storage, lessons: list[str], heard: bool, now: datetime | None = None
) -> dict[str, str]:
    """Mark lessons Listened (or not), log the event, and return the new listened map."""
    at = (now or _now()).isoformat(timespec="seconds")
    current = read_listened(cfg, store)
    for lesson in lessons:
        if heard:
            current.setdefault(lesson, at)
        else:
            current.pop(lesson, None)
    body = {"lessons": dict(sorted(current.items()))}
    store.put(cfg.storage_key(LISTENED), json.dumps(body, indent=2).encode())
    stamp = at.replace(":", "").replace("+0000", "Z")
    name = lessons[0] if len(lessons) == 1 else f"{len(lessons)}-lessons"
    event = {"at": at, "kind": "heard", "lessons": lessons, "heard": heard}
    store.put(
        cfg.storage_key("events", f"{stamp}-{secrets.token_hex(3)}-{name}.json"),
        json.dumps(event).encode(),
    )
    return current


# -- the page's data -----------------------------------------------------------------


def lessons_view(
    cfg: Config, entries: list[dict[str, Any]], listened: dict[str, str]
) -> list[dict[str, Any]]:
    """Published lessons for the page, newest first, with links to the public feed files."""
    try:
        base = cfg.feed.public_url()
    except Exception:
        base = None
    out = []
    for e in sorted(entries, key=lambda e: e["id"], reverse=True):
        files = e.get("files", {})
        if "lesson.mp3" not in files:
            continue  # not in the feed
        lid = e["id"]
        out.append(
            {
                "id": lid,
                "title": e.get("title", lid),
                "date": e.get("rendered_at", "")[:10],
                "duration_s": e.get("duration_s"),
                "audio": f"{base}/{lid}.mp3" if base else None,
                "pdf": f"{base}/{lid}.pdf" if base and "lesson.pdf" in files else None,
                "heard": lid in listened,
            }
        )
    return out


def published_ids(entries: list[dict[str, Any]]) -> list[str]:
    return [e["id"] for e in entries if "lesson.mp3" in e.get("files", {})]
