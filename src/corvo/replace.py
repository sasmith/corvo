"""Replace a published lesson with a new version of it (feedback 20261110-013730-f04783).

A learner who found a lesson poor, and maybe said so with 💬 (which can change the
course's settings at once, or lead to a fix in the prompts), can ask for a new version
of it from the lesson's feedback form. The new version:

- comes from the lesson's own spec (`courses/<c>/specs/<id>.yaml`): the same topic,
  grammar points, review items and drills plan, so it fits where the old one was and
  the lessons after it still follow on; with a note asking for a different scene than
  the old version's (its title), and without the generation cache;
- is written with today's prompts and checks, and rendered with the course's current
  settings and voices: whatever feedback has changed by then is in it;
- keeps the lesson's id and number (es-0023 stays es-0023), and gets version n+1. Its
  files are published under new names (`es-0023-v2.mp3`, ...) with a new episode GUID,
  since the CDN keeps episodes for days and podcast apps never fetch an episode twice;
  the feed lists the new one in the old one's place. The page's row links to the new
  files and shows it as not yet Listened;
- replaces the old version in the learner state (state.replace_lesson) and in the
  flashcards: cards of words and lines both versions have keep their history, the old
  version's other cards leave the deck.

The old version's script, metadata, timeline, transcript and cards are kept under
`courses/<c>/replaced/<id>/v<n>/`; its audio stays in the feed's folder under its old
name. A new version that fails its checks isn't published: the old one stays, the
attempt goes to `courses/<c>/review/<id>-v<n>/`, and the course carries on (it isn't
paused). Requests are recorded in `courses/<c>/replace.json` (the page shows the one
in progress and the latest outcome); one at a time per course, at most DAILY_LIMIT a
day, and the course's spending caps apply as to any lesson. Only someone who may change
the course's settings (its owner, or the admin) may ask.

The Web Lambda queues the request on the lesson queue (`{"course", "replace": id}`,
the course's FIFO group, so it never overlaps the course's other runs); the worker runs
`replace_lesson`. `corvo cloud replace <id>` runs it here.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from . import manifest
from .config import Config
from .storage import Storage

log = logging.getLogger("corvo")

RECORD = "replace.json"
DAILY_LIMIT = 3  # replacements asked for per course in 24 hours
STALE = timedelta(minutes=30)  # a request still "queued"/"working" after this has died
SHOWN = timedelta(days=3)  # how long the page shows a finished one
QUEUED, WORKING, DONE, FAILED = "queued", "working", "done", "failed"
ARCHIVED = ("script.json", "meta.json", "timeline.json", "transcript.txt", "cards.json")


class ReplaceRefused(ValueError):
    """A request that can't be taken: `status` is the HTTP status the API answers."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


# -- the record ----------------------------------------------------------------------


def read(cfg: Config, store: Storage) -> dict[str, Any]:
    """{"current": the latest request or None, "history": [{"lesson", "at", "by"}]}."""
    raw = store.get(cfg.storage_key(RECORD))
    doc = json.loads(raw) if raw else {}
    return {"current": doc.get("current"), "history": list(doc.get("history", []))}


def _write(cfg: Config, store: Storage, doc: dict[str, Any]) -> None:
    """Save the record, and the course index the page reads it from (listened.py)."""
    from .listened import write_index

    store.put(cfg.storage_key(RECORD), json.dumps(doc, indent=2, ensure_ascii=False).encode())
    write_index(cfg, store)


def _in_progress(current: dict[str, Any] | None, now: datetime) -> bool:
    if not current or current.get("status") not in (QUEUED, WORKING):
        return False
    return now - datetime.fromisoformat(current["at"]) < STALE


def set_status(
    cfg: Config, store: Storage, lesson: str, status: str, now: datetime | None = None, **fields
) -> dict[str, Any]:
    doc = read(cfg, store)
    current = dict(doc["current"] or {"lesson": lesson})
    if current.get("lesson") != lesson:
        current = {"lesson": lesson}
    for k in ("message", "version", "title"):
        current.pop(k, None)
    current.update(status=status, at=_iso(now or _now()), **fields)
    doc["current"] = current
    _write(cfg, store, doc)
    return current


def request(
    cfg: Config,
    store: Storage,
    lesson: str,
    by: str,
    *,
    entries: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Check and record a request to replace `lesson`; the caller queues it. Raises
    ReplaceRefused (with the status to answer) when it can't be taken."""
    from .cloud import remote_entries
    from .listened import published_ids

    now = now or _now()
    if entries is None:
        entries = remote_entries(cfg, store)
    if lesson not in published_ids(entries):
        raise ReplaceRefused(f"no published lesson {lesson}", 404)
    if not store.exists(cfg.storage_key("specs", f"{lesson}.yaml")):
        raise ReplaceRefused(f"{lesson} is too old to make again (its plan wasn't kept)")
    doc = read(cfg, store)
    if _in_progress(doc["current"], now):
        busy = doc["current"]["lesson"]
        raise ReplaceRefused(f"A new version of {busy} is being made; try again when it's done.")
    since = now - timedelta(days=1)
    recent = [h for h in doc["history"] if datetime.fromisoformat(h["at"]) > since]
    if len(recent) >= DAILY_LIMIT:
        raise ReplaceRefused(
            f"That's {DAILY_LIMIT} new versions today, the most for a day; try again tomorrow.",
            429,
        )
    at = _iso(now)
    doc["current"] = {"lesson": lesson, "status": QUEUED, "at": at, "requested_at": at, "by": by}
    doc["history"] = [*doc["history"], {"lesson": lesson, "at": at, "by": by}][-50:]
    _write(cfg, store, doc)
    return doc["current"]


def page_view(doc: dict[str, Any], now: datetime | None = None) -> dict[str, Any] | None:
    """What the course page shows: the request in progress, or the latest outcome for a
    few days (None: nothing)."""
    now = now or _now()
    current = doc.get("current")
    if not current:
        return None
    at = datetime.fromisoformat(current["at"])
    status = current.get("status")
    if status in (QUEUED, WORKING):
        if not _in_progress(current, now):
            status = FAILED
            current = {**current, "message": "That didn't finish; you can ask again."}
    elif now - at > SHOWN:
        return None
    out = {"lesson": current["lesson"], "status": status, "at": current["at"]}
    for k in ("message", "version"):
        if current.get(k) is not None:
            out[k] = current[k]
    return out


# -- making the new version (the worker) ---------------------------------------------


def _note(spec: Any, old_title: str) -> str:
    asked = (
        f"This is a new version of a lesson the learner asked to replace (the earlier "
        f'version was "{old_title}"). Teach the same material in a different scene.'
    )
    return f"{spec.situation} {asked}".strip()


def replace_lesson(
    cfg: Config,
    lesson: str,
    *,
    store: Storage | None = None,
    s3_client: Any | None = None,
    backend: Any | None = None,
    guard: Any | None = None,
    now: datetime | None = None,
    settings_store: Storage | None = None,
) -> Any:
    """Make, check and publish a new version of `lesson` in its place (module doc).
    Returns a cloud.RunResult: ok, or failed with the reason (the old version stays).
    `guard`: as in cloud.run_course. `settings_store`: the shared storage, for the
    course's reactions (casting weights and exemplars, reactions.apply_signals)."""
    from .cli import _write_spec
    from .cloud import OK, RunResult, _put_file, _store, remote_entries
    from .cost import log_llm
    from .courses import course_state
    from .generate import GenerationError, Generator
    from .listened import set_heard
    from .publish import publish_lessons
    from .render import render_lesson
    from .schema import LessonSpec
    from .yamlio import load_yaml

    assert cfg.course, "replacing is per course"
    course: str = cfg.course
    store = store or _store(cfg)

    def failed(message: str) -> Any:
        set_status(cfg, store, lesson, FAILED, message=message)
        return RunResult(course, FAILED, lesson, message)

    entry = next(
        (e for e in remote_entries(cfg, store) if e["id"] == lesson and "lesson.mp3" in e["files"]),
        None,
    )
    raw = store.get(cfg.storage_key("specs", f"{lesson}.yaml"))
    if entry is None or raw is None:
        return failed(f"{lesson} can't be made again (it isn't published, or its plan is gone).")
    spec = LessonSpec.model_validate(load_yaml(raw.decode()))
    spec = spec.model_copy(update={"situation": _note(spec, entry.get("title", lesson))})
    old = manifest.version(entry)
    new = old + 1
    set_status(cfg, store, lesson, WORKING)

    def capped() -> bool:
        return guard is not None and not guard().ok

    if capped():
        return failed("New lessons are paused for the rest of the month (spending cap).")

    with course_state(cfg) as state:
        if lesson not in {x.id for x in state.lessons(cfg.lang)}:
            return failed(f"{lesson} isn't in this course's record.")
        exemplars = None
        if settings_store is not None:
            from .reactions import apply_signals

            try:  # casting weights on cfg.tts, and the lessons the learner liked
                exemplars = apply_signals(cfg, settings_store, store, skip={lesson})
            except Exception:
                log.exception("%s: reading the course's reactions failed", cfg.course)
        generator = Generator(cfg.llm, backend, exemplars=exemplars)
        try:
            script, report = generator.generate(spec, use_cache=False)
        except GenerationError as e:
            log_llm(cfg, lesson, list(getattr(generator.backend, "usage", [])))
            return failed(f"The new version couldn't be written ({e}); the old one stays.")
        log_llm(cfg, lesson, report.usage)
        cfg.lessons_dir.mkdir(parents=True, exist_ok=True)
        spec_path = cfg.specs_dir / f"{lesson}-v{new}.yaml"
        script_path = cfg.lessons_dir / f"{lesson}-v{new}.json"
        report_path = cfg.lessons_dir / f"{lesson}-v{new}.report.json"
        _write_spec(spec, spec_path)
        script_path.write_text(script.model_dump_json(indent=2), encoding="utf-8")
        report_path.write_text(
            json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
        )
        if not report.accepted:
            for path, name in (
                (spec_path, spec_path.name),
                (script_path, f"{lesson}.json"),
                (report_path, f"{lesson}.report.json"),
            ):
                _put_file(store, path, cfg.storage_key("review", f"{lesson}-v{new}", name))
            log.warning(
                "%s: new version of %s failed its checks: %s", cfg.course, lesson, report.issues
            )
            return failed("The new version didn't pass its checks, so the old one stays.")
        if capped():
            return failed("New lessons are paused for the rest of the month (spending cap).")

        # Keep the old version, then put the new one in its place.
        for name in ARCHIVED:
            data = store.get(cfg.storage_key("out", lesson, name))
            if data is not None:
                store.put(cfg.storage_key("replaced", lesson, f"v{old}", name), data)
        _put_file(store, script_path, cfg.storage_key("lessons", f"{lesson}.json"))
        _put_file(store, report_path, cfg.storage_key("lessons", f"{lesson}.report.json"))
        _put_file(store, spec_path, cfg.storage_key("replaced", lesson, f"v{new}", "spec.yaml"))
        result = render_lesson(script, cfg, version=new)  # uploads out/<id>/, the manifest
        published = publish_lessons(
            [result.lesson_dir], manifest.load(cfg.out_dir), cfg.feed, client=s3_client
        )
        state.replace_lesson(script)
    set_heard(cfg, store, [lesson], False)  # a new lesson to hear; rewrites the index
    set_status(cfg, store, lesson, DONE, version=new, title=script.title)
    message = f"replaced {lesson} with version {new}: {script.title}"
    return RunResult(course, OK, lesson, message, published.feed_url)
