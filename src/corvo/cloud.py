"""Scheduled lesson generation: what the AWS dispatcher and worker Lambdas do.

Nothing here is Lambda-specific (aws_lambda.py is the thin wrapper), so the same
run can be tried locally with `corvo cloud run`.

Pacing (docs/MULTIUSER.md, "Pacing"): podcast apps don't report playback, so the
learner is assumed to finish one lesson every 7 / `lessons_per_week` days, each
starting once it's published and the previous one is finished. A course gets a
new lesson only while fewer than `schedule.buffer` lessons are still unheard by
that estimate, and lessons are recorded as done when they're published.

With `schedule.pacing = "heard"`, unheard means published but not marked Listened
on the course's page (listened.py) instead, and each Listened mark queues a run.

A lesson that fails its checks is not published: its spec, script, and report go
to `courses/<course>/review/<id>/attempt-<n>/` in storage, and the course is "held":
the next day's run tries that lesson again from scratch (a fresh generation of the
same plan). Only when it's held on HOLD_DAYS consecutive days does the course's status
become "needs_review", which pauses it until `corvo cloud clear`.

A course over a monthly spending cap (spend.py) is "capped": the run stops before any
LLM or TTS call, and the dispatcher queues nothing for it until the month turns or the
cap is raised.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import manifest
from .config import Config, ConfigError
from .health import Alert, note_run
from .storage import Storage, make_storage

STATUS = "status.json"
OK, NEEDS_REVIEW, ERROR, SKIPPED, CAPPED = "ok", "needs_review", "error", "skipped", "capped"
HELD = "held"  # a lesson failed its checks; it's retried on the next day's run
HOLD_DAYS = 2  # consecutive held days for one lesson before the course pauses
CAPPED_NOTE = (
    "New lessons are paused for the rest of the month. Everything you have is still "
    "here: keep listening and reviewing your cards."
)


def _now() -> datetime:
    return datetime.now(UTC)


def _store(cfg: Config) -> Storage:
    store = make_storage(cfg.storage)
    if store is None:
        raise ConfigError("Scheduled runs need [storage] url (e.g. s3://bucket/prefix)")
    return store


# -- deleting a course made in the app ---------------------------------------------


@dataclass
class CourseFiles:
    """What deleting an app-made course removes: its files in storage and its feed."""

    keys: list[str]
    bucket: str
    prefix: str
    feed_keys: list[str]
    region: str | None = None


def app_course_files(
    store: Storage, name: str, bucket: str, region: str | None, toml: bytes | None = None
) -> CourseFiles:
    """A course's files: everything under courses/<name>/ in storage (and its raw
    recordings under recordings-raw/<name>/, recordings.py), and its podcast feed (its
    course.toml's [feed] prefix, which must be under feeds/). The course.toml is the one
    in storage (an app-made course) unless `toml` gives it (a bundled one)."""
    import tomllib

    import boto3

    from .config import COURSE_FILE
    from .recordings import RAW_PREFIX

    keys = store.keys(f"courses/{name}/") + store.keys(f"{RAW_PREFIX}/{name}/")
    if toml is None:
        toml = store.get(f"courses/{name}/{COURSE_FILE}")
    feed = tomllib.loads(toml.decode()).get("feed", {}) if toml else {}
    bucket = feed.get("bucket") or bucket
    prefix = (feed.get("prefix") or "").strip("/")
    region = feed.get("region") or region
    feed_keys: list[str] = []
    if bucket and prefix.startswith("feeds/") and len(prefix) > len("feeds/"):
        s3 = boto3.client("s3", region_name=region)
        for page in s3.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Prefix=prefix + "/"
        ):
            feed_keys += [o["Key"] for o in page.get("Contents", [])]
    return CourseFiles(keys, bucket, prefix, feed_keys, region)


def archive_course_files(store: Storage, files: CourseFiles, to: Path) -> int:
    """Copy a course's files to `to` before deleting them: storage keys under
    to/storage/<key>, feed objects under to/feed/<key>. Returns how many it copied."""
    import boto3

    n = 0
    for key in files.keys:
        data = store.get(key)
        if data is not None:
            dest = to / "storage" / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            n += 1
    if files.feed_keys:
        s3 = boto3.client("s3", region_name=files.region)
        for key in files.feed_keys:
            dest = to / "feed" / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(s3.get_object(Bucket=files.bucket, Key=key)["Body"].read())
            n += 1
    return n


def delete_app_course(store: Storage, accounts: Any, name: str, files: CourseFiles) -> None:
    """Delete an app-made course for good: its files, its feed, its owner record, and
    it from every account's list (accounts.delete_course). Its feedback items stay."""
    import boto3

    for key in files.keys:
        store.delete(key)
    if files.feed_keys:
        s3 = boto3.client("s3", region_name=files.region)
        for i in range(0, len(files.feed_keys), 1000):
            s3.delete_objects(
                Bucket=files.bucket,
                Delete={"Objects": [{"Key": k} for k in files.feed_keys[i : i + 1000]]},
            )
    accounts.delete_course(name)


# -- pacing ------------------------------------------------------------------------


def unheard(entries: list[dict[str, Any]], lessons_per_week: float, now: datetime) -> int:
    """Published lessons the learner probably hasn't finished yet (see module doc)."""
    pace = timedelta(days=7 / lessons_per_week)
    finished: datetime | None = None
    waiting = 0
    for e in sorted(entries, key=lambda e: (e.get("rendered_at", ""), e["id"])):
        published = datetime.fromisoformat(e["rendered_at"]) if "rendered_at" in e else now
        start = max(published, finished) if finished else published
        finished = start + pace
        if finished > now:
            waiting += 1
    return waiting


def remote_entries(cfg: Config, store: Storage) -> list[dict[str, Any]]:
    data = store.get(cfg.storage_key("out", manifest.MANIFEST))
    return json.loads(data)["lessons"] if data else []


# -- status --------------------------------------------------------------------------


def read_status(cfg: Config, store: Storage) -> dict[str, Any]:
    data = store.get(cfg.storage_key(STATUS))
    return json.loads(data) if data else {"status": OK}


def write_status(cfg: Config, store: Storage, status: str, **fields: Any) -> dict[str, Any]:
    body = {"status": status, "at": _now().isoformat(timespec="seconds"), **fields}
    store.put(cfg.storage_key(STATUS), json.dumps(body, indent=2, ensure_ascii=False).encode())
    return body


def _day(now: datetime | None = None) -> str:
    """The UTC date: holds retry on a later one (the dispatcher runs daily)."""
    return (now or _now()).astimezone(UTC).strftime("%Y-%m-%d")


def held_today(status: dict[str, Any], now: datetime | None = None) -> bool:
    return status.get("status") == HELD and status.get("held_on") == _day(now)


def hold_summary(status: dict[str, Any], now: datetime | None = None) -> str:
    """What `cloud status` says about a held or paused lesson ("" if neither)."""
    n = int(status.get("held") or 0)
    times = {1: "once", 2: "twice"}.get(n, f"{n} times")
    lesson = status.get("lesson", "?")
    if status.get("status") == HELD:
        when = "tomorrow" if held_today(status, now) else "on the next run"
        return f"{lesson} held {times}, retrying {when}"
    if status.get("status") == NEEDS_REVIEW:
        days = f" on {n} days in a row" if n > 1 else ""
        return f"{lesson} held{days}; paused until `corvo cloud clear`"
    return ""


@dataclass
class Due:
    course: str
    lessons: int  # how many to make now (0: none)
    reason: str
    unheard: int = 0


def due(cfg: Config, store: Storage | None = None, now: datetime | None = None) -> Due:
    """Whether a scheduled course needs lessons now, and how many."""
    assert cfg.course
    store = store or _store(cfg)
    status = read_status(cfg, store)
    if status["status"] == NEEDS_REVIEW:
        return Due(cfg.course, 0, f"paused: {status.get('lesson')} needs review")
    if held_today(status, now):
        return Due(cfg.course, 0, hold_summary(status, now))
    # Extras (extras.py) are listening on the side: they never hold up a lesson.
    entries = [e for e in remote_entries(cfg, store) if not manifest.is_extra(e)]
    if cfg.schedule.pacing == "heard":
        from .listened import published_ids, read_listened

        heard = read_listened(cfg, store)
        waiting = sum(1 for lid in published_ids(entries) if lid not in heard)
        how = "not marked Listened"
    else:
        waiting = unheard(entries, cfg.schedule.lessons_per_week, now or _now())
        how = f"by the {cfg.schedule.lessons_per_week:g}/week estimate"
    need = max(0, cfg.schedule.buffer - waiting)
    reason = f"{waiting} unheard ({how}), buffer {cfg.schedule.buffer}"
    return Due(cfg.course, need, reason, waiting)


# -- local delivery ----------------------------------------------------------------

# What `corvo sync` needs from each lesson: the deck, the PDF, and meta.json
# (reMarkable titles). Audio stays in the feed.
SYNCED = ("lesson.apkg", "lesson.pdf", "meta.json")


def pull_outputs(cfg: Config, store: Storage) -> list[Path]:
    """Download decks, PDFs, and metadata of lessons rendered elsewhere into out_dir.

    Files already present locally are left alone (lessons don't change once made),
    except a lesson replaced since (replace.py): its manifest version is newer than the
    local meta.json's, so its files are fetched again.
    """
    from .storage import download

    prefix = cfg.storage_key("out") + "/"
    remote = {e["id"]: manifest.version(e) for e in remote_entries(cfg, store)}
    stale: set[str] = set()
    for lid, n in remote.items():
        meta = cfg.out_dir / lid / "meta.json"
        if n > 1 and meta.exists():
            if manifest.version(json.loads(meta.read_text(encoding="utf-8"))) < n:
                stale.add(lid)
    pulled = []
    for key in store.keys(prefix):
        rel = key[len(prefix) :]
        parts = rel.split("/")
        if len(parts) != 2 or parts[1] not in SYNCED:
            continue
        path = cfg.out_dir / rel
        if (not path.exists() or parts[0] in stale) and download(store, key, path):
            pulled.append(path)
    download(store, prefix + manifest.MANIFEST, cfg.out_dir / manifest.MANIFEST)
    return pulled


# -- one run -------------------------------------------------------------------------


@dataclass
class RunResult:
    course: str
    status: str  # ok, held, needs_review, skipped, capped
    lesson: str | None = None
    message: str = ""
    feed_url: str | None = None
    issues: list[str] = field(default_factory=list)
    alerts: list[Alert] = field(default_factory=list)  # provider outages/recoveries to send
    held: int = 0  # held / needs_review: consecutive held days for this lesson
    attempt: str = ""  # held / needs_review: review/<lesson>/<attempt>/ has the files


def _put_file(store: Storage, path: Path, key: str) -> None:
    if path.exists():
        store.put(key, path.read_bytes())


def _attempt_dir(cfg: Config, store: Storage, lesson: str) -> str:
    """review/<lesson>/attempt-<n>: the next free n, so every held attempt stays."""
    prefix = cfg.storage_key("review", lesson) + "/"
    taken = set()
    for key in store.keys(prefix):
        part = key[len(prefix) :].split("/")[0]
        if part.startswith("attempt-") and part[len("attempt-") :].isdigit():
            taken.add(int(part[len("attempt-") :]))
    n = 1
    while n in taken:
        n += 1
    return f"attempt-{n}"


def _held_spec(cfg: Config, store: Storage, state: Any, prior: dict[str, Any]) -> Any:
    """The plan of the held lesson being retried (its spec from the last held attempt),
    or None: not held, the spec is gone, or the state has moved past that lesson."""
    from .planner import next_lesson_id
    from .schema import LessonSpec
    from .yamlio import load_yaml

    lesson = prior.get("lesson")
    if prior.get("status") != HELD or not lesson or not prior.get("spec_key"):
        return None
    if next_lesson_id(state, cfg.lang) != lesson:
        return None
    raw = store.get(prior["spec_key"])
    if raw is None:
        return None
    try:
        spec = LessonSpec.model_validate(load_yaml(raw.decode()))
    except Exception:  # an unreadable spec: plan afresh
        logging.getLogger("corvo").exception("reading the held spec failed")
        return None
    if not spec.translation_forms and not any(d.forms for d in spec.drill_plan):
        # Held before form plans existed (forms.py): deal its forms now, else the
        # retry repeats the hold's cause (a form drilled twice, another never).
        from .forms import plan_forms

        spec = plan_forms(spec, state.sentences(cfg.lang))
    return spec


def _hold(
    cfg: Config,
    store: Storage,
    prior: dict[str, Any],
    lesson: str,
    files: list[Path],
    issues: list[str],
    message: str,
    now: datetime | None,
) -> RunResult:
    """A lesson failed its checks: keep this attempt's files under review/<id>/attempt-n/
    and hold the course (retried on the next day's run), or, on the HOLD_DAYS-th
    consecutive held day for the same lesson, pause it for review."""
    assert cfg.course
    same = prior.get("status") == HELD and prior.get("lesson") == lesson
    held = int(prior.get("held") or 0) + 1 if same else 1
    attempt = _attempt_dir(cfg, store, lesson)
    for path in files:
        _put_file(store, path, cfg.storage_key("review", lesson, attempt, path.name))
    spec_key = cfg.storage_key("review", lesson, attempt, f"{lesson}.yaml")
    attempts = [*prior.get("attempts", []), attempt] if same else [attempt]
    fields = dict(lesson=lesson, issues=issues, held=held, attempts=attempts)
    if held >= HOLD_DAYS:
        write_status(cfg, store, NEEDS_REVIEW, **fields)
        return RunResult(
            cfg.course, NEEDS_REVIEW, lesson, message, issues=issues, held=held, attempt=attempt
        )
    write_status(cfg, store, HELD, held_on=_day(now), spec_key=spec_key, **fields)
    return RunResult(cfg.course, HELD, lesson, message, issues=issues, held=held, attempt=attempt)


def _pending_key(cfg: Config, lesson: str, name: str = "") -> str:
    return cfg.storage_key("pending", lesson, *([name] if name else []))


PENDING_FILES = ("pending.json", "spec.yaml", "script.json", "report.json")


def plan_hash(spec: Any) -> str:
    """The plan a generated lesson answers: a kept lesson is reused only for the same one."""
    import hashlib

    return hashlib.sha256(spec.model_dump_json().encode()).hexdigest()[:16]


def _keep_pending(
    cfg: Config, store: Storage, lesson: str, digest: str, files: dict[str, Path], error: str
) -> None:
    """An accepted lesson whose audio or publishing failed: keep it under pending/<id>/
    so the next run re-renders it instead of paying for the text again."""
    for name, path in files.items():
        _put_file(store, path, _pending_key(cfg, lesson, name))
    body = {"lesson": lesson, "plan_hash": digest, "at": _now().isoformat(timespec="seconds"),
            "error": error[:1000]}  # fmt: skip
    store.put(_pending_key(cfg, lesson, "pending.json"), json.dumps(body, indent=2).encode())


def drop_pending(cfg: Config, store: Storage, lesson: str) -> None:
    for name in PENDING_FILES:
        store.delete(_pending_key(cfg, lesson, name))


def pending_renders(cfg: Config, store: Storage) -> list[dict[str, Any]]:
    """Accepted lessons waiting to be re-rendered (for `cloud status`)."""
    out = []
    prefix = cfg.storage_key("pending") + "/"
    for key in store.keys(prefix):
        if key.endswith("/pending.json") and (raw := store.get(key)):
            out.append(json.loads(raw))
    return out


def _pending(cfg: Config, store: Storage, lesson: str, digest: str) -> tuple[Any, bytes] | None:
    """The kept (script, report JSON) for `lesson` if it was made for this same plan;
    a kept lesson for a plan that has changed since is discarded."""
    from .schema import LessonScript

    log = logging.getLogger("corvo")
    raw = store.get(_pending_key(cfg, lesson, "pending.json"))
    if raw is None:
        return None
    try:
        kept = json.loads(raw)
        if kept.get("plan_hash") != digest:
            log.info("%s: the plan changed since its render failed; generating afresh", lesson)
            drop_pending(cfg, store, lesson)
            return None
        script = LessonScript.model_validate_json(
            store.get(_pending_key(cfg, lesson, "script.json")) or b""
        )
        return script, store.get(_pending_key(cfg, lesson, "report.json")) or b"{}"
    except Exception:  # unreadable: generate afresh
        log.exception("reading the kept lesson %s failed", lesson)
        drop_pending(cfg, store, lesson)
        return None


def _probe_voices(cfg: Config, store: Storage, emit: Any) -> dict[str, str]:
    """The start-of-run key check (health.probe) of the pool's providers: returns the
    ones that are down. Fails clearly, before any LLM call, when they leave the
    course's language without a narrator or a voice of either gender."""
    from .health import PROBE, display, probe
    from .tts import TTSError
    from .voices import pool_gaps, pool_providers

    log = logging.getLogger("corvo")
    usable = pool_providers(cfg.tts)[0]
    off = set(cfg.tts.disabled_providers)
    if off and (lost := pool_gaps(cfg.tts, cfg.lang, usable)):
        # Turned off on purpose (tts.disabled_providers): say so before any spend rather
        # than fail at casting after the LLM has been paid for.
        named = {v.provider for v in cfg.tts.pool_voices()} | {
            n.split(":")[0] for n in cfg.tts.narrators
        }
        if lost - pool_gaps(cfg.tts, cfg.lang, usable | (off & named)):
            raise TTSError(
                f"No {', '.join(sorted(lost))} in the {cfg.lang} voice pool with "
                f"{', '.join(display(p) for p in sorted(off & named))} disabled (config, "
                "tts.disabled_providers); no lesson made, nothing spent"
            )
    try:
        found = probe(cfg.tts, usable)
    except Exception:  # probe never raises; belt and braces
        log.exception("provider key check failed")
        return {}
    remaining = usable - set(found.down)
    try:
        emit(
            note_run(store, course=cfg.course or "", lesson=PROBE, unavailable={},
                     working=set(), down=found.down, probed_ok=found.ok, remaining=remaining)
        )  # fmt: skip
    except Exception:
        log.exception("recording provider health failed")
    if found.down:
        lost = pool_gaps(cfg.tts, cfg.lang, remaining) - pool_gaps(cfg.tts, cfg.lang, usable)
        if lost:
            why = "; ".join(f"{display(p)}: {r}" for p, r in sorted(found.down.items()))
            raise TTSError(
                f"No {', '.join(sorted(lost))} left in the {cfg.lang} voice pool with "
                f"{', '.join(display(p) for p in sorted(found.down))} down ({why}); no lesson "
                "made, nothing spent"
            )
    return found.down


def run_course(
    cfg: Config,
    *,
    force: bool = False,
    store: Storage | None = None,
    s3_client: Any | None = None,
    backend: Any | None = None,
    now: datetime | None = None,
    guard: Any | None = None,
    settings_store: Storage | None = None,
    notify: Any | None = None,
) -> RunResult:
    """Make at most one lesson: plan → generate → validate → render → publish → record.

    Re-checks `due` first (unless `force`), so a duplicate queue message is harmless.
    `guard()` (spend.Verdict-like: .ok, .reason) is asked before the LLM is called and
    again before the voices are; when it says no, the course is "capped" and nothing
    more is spent. `settings_store`: where the app's course settings wait to be applied
    to the state (course_settings.apply_pending), before planning. `notify(subject,
    message)` sends provider alerts as they happen (so they go out even when the run
    then fails); without it they're returned in RunResult.alerts.

    A pool course first checks its providers' keys (health.probe): a provider that
    rejects its key is left out of the cast and alerted. An accepted lesson whose
    render fails is kept under pending/<id>/ and re-rendered by the next run for the
    same plan, without calling the LLM again.
    """
    from .cli import _write_spec
    from .cost import log_llm
    from .courses import course_state
    from .generate import GenerationError, Generator
    from .planner import NothingToPlan, plan_next
    from .publish import publish_lessons
    from .render import RecastFailed, render_lesson
    from .voices import POOL, pool_providers

    assert cfg.course, "scheduled runs are per course"
    store = store or _store(cfg)
    prior = read_status(cfg, store)
    if not force:
        d = due(cfg, store, now)
        if d.lessons == 0:
            return RunResult(cfg.course, SKIPPED, message=d.reason)
    unsent: list[Alert] = []

    def emit(alerts: list[Alert]) -> None:
        if notify is None:
            unsent.extend(alerts)
            return
        for a in alerts:
            notify(a.subject, a.message)

    def capped() -> RunResult | None:
        if guard is None:
            return None
        v = guard()
        if v.ok:
            return None
        write_status(cfg, store, CAPPED, reason=v.reason, month=getattr(v, "month", None))
        return RunResult(cfg.course, CAPPED, message=v.reason)

    if (stop := capped()) is not None:
        return stop
    # A dead key is known before casting (and before the LLM is paid for).
    down = _probe_voices(cfg, store, emit) if cfg.tts.provider == POOL else {}

    from .recall import load_recall

    try:
        recall = load_recall(cfg, store, int((now or _now()).timestamp() * 1000))
    except Exception:  # planning without it beats not planning
        logging.getLogger("corvo").exception("reading review results failed")
        recall = {}
    with course_state(cfg) as state:
        if settings_store is not None:
            from .course_settings import apply_pending

            try:
                apply_pending(cfg, settings_store, state)
            except Exception:  # a bad save shouldn't stop the lesson
                logging.getLogger("corvo").exception("applying saved course settings failed")
        try:
            spec = _held_spec(cfg, store, state, prior) or plan_next(
                state, cfg.state, lang=cfg.lang, recall=recall
            )
        except NothingToPlan as e:
            return RunResult(cfg.course, SKIPPED, message=str(e))
        spec_path = cfg.specs_dir / f"{spec.id}.yaml"
        _write_spec(spec, spec_path)
        _put_file(store, spec_path, cfg.storage_key("specs", spec_path.name))

        exemplars = None
        if settings_store is not None:
            from .reactions import apply_signals

            try:  # casting weights on cfg.tts, and the lessons the learner liked
                exemplars = apply_signals(cfg, settings_store, store, skip={spec.id})
            except Exception:  # a lesson without them beats no lesson
                logging.getLogger("corvo").exception("reading the course's reactions failed")
        generator = Generator(cfg.llm, backend, exemplars=exemplars)
        digest = plan_hash(spec)
        cfg.lessons_dir.mkdir(parents=True, exist_ok=True)
        script_path = cfg.lessons_dir / f"{spec.id}.json"
        report_path = cfg.lessons_dir / f"{spec.id}.report.json"
        if (kept := _pending(cfg, store, spec.id, digest)) is not None:
            # Accepted last time, but its audio failed: re-render it, no LLM call.
            script, report_raw = kept
            logging.getLogger("corvo").info(
                "%s: re-rendering the lesson kept from a failed render (no LLM call)", spec.id
            )
            script_path.write_text(script.model_dump_json(indent=2), encoding="utf-8")
            report_path.write_bytes(report_raw)
        else:
            try:
                # Only accepted lessons are cached, so a retried one is a fresh generation.
                script, report = generator.generate(spec)
            except GenerationError as e:
                log_llm(cfg, spec.id, list(getattr(generator.backend, "usage", [])))
                return _hold(cfg, store, prior, spec.id, [spec_path], [str(e)], str(e), now)
            log_llm(cfg, spec.id, report.usage)

            script_path = cfg.lessons_dir / f"{script.id}.json"
            report_path = cfg.lessons_dir / f"{script.id}.report.json"
            script_path.write_text(script.model_dump_json(indent=2), encoding="utf-8")
            report_path.write_text(
                json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
            )
            if not report.accepted:
                return _hold(
                    cfg,
                    store,
                    prior,
                    spec.id,
                    [spec_path, script_path, report_path],
                    report.issues,
                    f"{spec.id} failed its checks after {report.attempts} attempt(s)",
                    now,
                )
        for path in (script_path, report_path):
            _put_file(store, path, cfg.storage_key("lessons", path.name))

        if (stop := capped()) is not None:  # the LLM spent; check again before voices
            for path in (spec_path, script_path, report_path):
                _put_file(store, path, cfg.storage_key("capped", spec.id, path.name))
            return stop
        try:
            result = render_lesson(script, cfg, down=down)  # uploads out/<id>/, the manifest
            published = publish_lessons(
                [result.lesson_dir], manifest.load(cfg.out_dir), cfg.feed, client=s3_client
            )
        except Exception as e:
            files = {"spec.yaml": spec_path, "script.json": script_path,
                     "report.json": report_path}  # fmt: skip
            try:
                _keep_pending(cfg, store, spec.id, digest, files, f"{type(e).__name__}: {e}")
            except Exception:
                logging.getLogger("corvo").exception("keeping %s for a re-render failed", spec.id)
            if isinstance(e, RecastFailed):
                try:
                    usable = pool_providers(cfg.tts)[0] - set(e.dropped)
                    emit(note_run(store, course=cfg.course, lesson=script.id,
                                  unavailable=e.dropped, working=set(), down=e.down,
                                  remaining=usable))  # fmt: skip
                except Exception:
                    logging.getLogger("corvo").exception("recording provider health failed")
            raise
        if kept is not None:
            drop_pending(cfg, store, spec.id)
        state.record_lesson(script)
    try:
        from .listened import write_index

        write_index(cfg, store)  # the page's episode list (listened.py)
    except Exception:
        logging.getLogger("corvo").exception("updating the course index failed")
    try:
        emit(
            note_run(
                store,
                course=cfg.course,
                lesson=script.id,
                unavailable=result.unavailable,
                working=result.synthesized_by,
                down=result.down,
                remaining=pool_providers(cfg.tts)[0] - set(result.unavailable),
            )
        )
    except Exception:  # the lesson is out; don't fail the run over bookkeeping
        logging.getLogger("corvo").exception("recording provider health failed")
    extra: dict[str, Any] = {"voices_dropped": result.unavailable} if result.unavailable else {}
    if result.down:
        extra["voices_down"] = sorted(result.down)
    if kept is not None:
        extra["rerendered"] = True  # from the lesson kept after a failed render
    write_status(cfg, store, OK, lesson=script.id, **extra)
    message = f"published {script.id}: {script.title}"
    if kept is not None:
        message += " (re-rendered, no LLM call)"
    if result.unavailable:
        why = ", ".join(
            f"{p}: {'key rejected' if p in result.down else 'out of credits'}"
            for p in sorted(result.unavailable)
        )
        message += f" (without {why})"
    return RunResult(cfg.course, OK, script.id, message, published.feed_url, alerts=unsent)
