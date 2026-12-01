"""The learner's lesson page: which lessons have been heard, and its private link.

Every course gets one page (served by the API Lambda, see aws_lambda.api) at
`<web url>/c/<course>#t=<token>`. It lists the published lessons, newest first,
with their PDF and audio, and a "Listened" toggle. The token is the only password;
it lives in storage, never in git:

- `courses/<course>/web/token`        the page's token (`corvo cloud link --rotate`)
- `courses/<course>/web/index.json`   lessons + Listened marks for the page (see below)
- `courses/<course>/listened.json`    {"lessons": {"es-0001": "<when marked>", ...}}
- `courses/<course>/events/<ts>-<lesson>.json`   every toggle, for the record

With `[schedule] pacing = "heard"`, the dispatcher counts a published lesson as
unheard until it's marked Listened (cloud.due), and marking one Listened queues a run.
Extras (extras.py, "es-0028-x1") have Listened marks of their own in the same file, but
never count as unheard lessons and marking one queues nothing.
"""

from __future__ import annotations

import hmac
import json
import secrets
from datetime import UTC, datetime
from typing import Any

from .config import Config
from .manifest import file_stem, is_extra, version
from .storage import Storage

LISTENED = "listened.json"
TOKEN = ("web", "token")
INDEX = ("web", "index.json")
INDEX_VERSION = 1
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
    write_index(cfg, store, listened=current)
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
        stem = file_stem(e)  # a replaced lesson's files have new names
        row = {
            "id": lid,
            "title": e.get("title", lid),
            "date": e.get("rendered_at", "")[:10],
            "duration_s": e.get("duration_s"),
            "audio": f"{base}/{stem}.mp3" if base else None,
            "pdf": f"{base}/{stem}.pdf" if base and "lesson.pdf" in files else None,
            "heard": lid in listened,
        }
        if is_extra(e):
            # Extra listening (extras.py): marked as one; never paces the lessons.
            row["title"] = f"Extra: {row['title']}"
            row["extra"] = True
        if version(e) > 1:
            row["version"] = version(e)
        out.append(row)
    return out


def published_ids(entries: list[dict[str, Any]], *, extras: bool = False) -> list[str]:
    """Published lessons' ids; extras (extras.py) only with `extras`: pacing, flashcards
    and their stats are about the lessons."""
    return [
        e["id"]
        for e in entries
        if "lesson.mp3" in e.get("files", {}) and (extras or not is_extra(e))
    ]


# -- the course index: what the page's episode list needs, in one object ---------------
#
# `courses/<course>/web/index.json` holds the published lessons with their Listened
# marks, so GET .../lessons is one small read instead of the manifest plus listened.json.
# It's rebuilt whenever either changes: after a lesson is published (cloud.run_course,
# `corvo publish`), on every Listened toggle (set_heard), and by `corvo cloud
# index`; a missing one is built on first read.


def feed_url(cfg: Config) -> str | None:
    try:
        return f"{cfg.feed.public_url()}/feed.xml"
    except Exception:
        return None


def build_index(
    cfg: Config, entries: list[dict[str, Any]], listened: dict[str, str]
) -> dict[str, Any]:
    return {
        "version": INDEX_VERSION,
        "built_at": _now().isoformat(timespec="seconds"),
        "lessons": lessons_view(cfg, entries, listened),
    }


def write_index(
    cfg: Config,
    store: Storage,
    entries: list[dict[str, Any]] | None = None,
    listened: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Rebuild index.json from the manifest and Listened marks (read unless given)."""
    if entries is None:
        from .cloud import remote_entries

        entries = remote_entries(cfg, store)
    if listened is None:
        listened = read_listened(cfg, store)
    index = build_index(cfg, entries, listened)
    from .replace import read as read_replace

    if (current := read_replace(cfg, store)["current"]) is not None:
        index["replace"] = current  # a new version of a lesson (replace.py)
    store.put(cfg.storage_key(*INDEX), json.dumps(index, ensure_ascii=False).encode())
    return index


def read_index(cfg: Config, store: Storage) -> dict[str, Any]:
    """The course index, built (and saved) if there's none yet or it's an old format."""
    data = store.get(cfg.storage_key(*INDEX))
    if data:
        index = json.loads(data)
        if index.get("version") == INDEX_VERSION:
            return index
    return write_index(cfg, store)


# The feed's title names the show in podcast apps ("Corvo: Spanish"); inside the app the
# brand is already on screen, so pages show the course's own name ("Spanish").
_BRANDS = ("Corvo:", "Comenius:")


def app_title(cfg: Config) -> str:
    """The course's name for the app: its feed title without a "Corvo: " prefix."""
    title = (cfg.feed.title or "").strip()
    for brand in _BRANDS:
        if title.lower().startswith(brand.lower()):
            title = title[len(brand) :].strip()
            break
    return title or cfg.course or ""


def page_lessons(cfg: Config, index: dict[str, Any]) -> dict[str, Any]:
    """GET .../lessons: the course's title and private feed URL with its lessons."""
    return {
        "course": cfg.course,
        "title": app_title(cfg),
        "feed": feed_url(cfg),
        "lessons": index["lessons"],
    }
