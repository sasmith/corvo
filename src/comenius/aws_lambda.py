"""AWS Lambda entry points: the daily dispatcher and the per-lesson worker.

Both run from the same container image (infra/Dockerfile). The image bundles the
cloud settings (infra/comenius.cloud.toml as comenius.toml) and every
courses/*/course.toml; Lambda's disk is read-only apart from /tmp, so they're
copied to /tmp/comenius and the run works there. Durable state is in S3
([storage], see storage.py).

Environment (set by the CDK stack):

- COMENIUS_STORAGE_URL   s3://bucket/prefix for state, outputs, and the TTS cache
- COMENIUS_FEED_BUCKET   bucket the public feeds are uploaded to
- COMENIUS_REGION        region of both
- COMENIUS_QUEUE_URL     SQS FIFO queue the dispatcher sends to (dispatcher only)
- COMENIUS_SECRET_ARN    Secrets Manager secret: a JSON object of environment
                         variables, e.g. {"ANTHROPIC_API_KEY": "..."} (worker, and the
                         dispatcher for the ElevenLabs credit check)
- COMENIUS_ALERT_TOPIC   SNS topic for failures and lessons that need review
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import COURSE_FILE, Config, course_config, shared_settings

log = logging.getLogger("comenius")
log.setLevel(logging.INFO)

BUNDLE = Path(os.environ.get("COMENIUS_BUNDLE", Path(__file__).resolve().parent / "bundle"))
WORK = Path(os.environ.get("COMENIUS_WORK", "/tmp/comenius"))

_ready = False


def _setup() -> None:
    """Once per container: writable working copy of the bundled settings, and secrets."""
    global _ready
    if _ready:
        return
    os.environ.setdefault("HOME", "/tmp")  # typst, boto3 and friends want a writable home
    WORK.mkdir(parents=True, exist_ok=True)
    shutil.copy2(BUNDLE / "comenius.toml", WORK / "comenius.toml")
    for course_file in (BUNDLE / "courses").glob(f"*/{COURSE_FILE}"):
        dst = WORK / "courses" / course_file.parent.name / COURSE_FILE
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(course_file, dst)
    os.chdir(WORK)
    arn = os.environ.get("COMENIUS_SECRET_ARN")
    if arn:
        import boto3

        secret = boto3.client("secretsmanager").get_secret_value(SecretId=arn)["SecretString"]
        for key, value in json.loads(secret).items():
            if value:
                os.environ[key] = str(value)
    _ready = True


def shared() -> dict[str, Any]:
    """comenius.toml with the deployment's storage and feed bucket filled in."""
    _setup()
    data = shared_settings(WORK / "comenius.toml")
    region = os.environ.get("COMENIUS_REGION")
    if url := os.environ.get("COMENIUS_STORAGE_URL"):
        data["storage"] = {**data.get("storage", {}), "url": url, "region": region}
    if bucket := os.environ.get("COMENIUS_FEED_BUCKET"):
        data["feed"] = {**data.get("feed", {}), "bucket": bucket, "region": region}
    return data


def course_cfg(name: str) -> Config:
    return course_config(shared(), name)


def scheduled_courses() -> list[str]:
    data = shared()
    found = Path(data.get("courses_dir", "courses")).glob(f"*/{COURSE_FILE}")
    names = sorted(p.parent.name for p in found)
    return [n for n in names if course_config(data, n).schedule.enabled]


def alert(subject: str, message: str) -> None:
    topic = os.environ.get("COMENIUS_ALERT_TOPIC")
    log.warning("%s\n%s", subject, message)
    if topic:
        import boto3

        boto3.client("sns").publish(TopicArn=topic, Subject=subject[:100], Message=message)


def dispatch(event: dict[str, Any] | None = None, context: Any = None) -> dict[str, Any]:
    """Queue a lesson for every scheduled course that's due (or event["course"] only).

    `{"course": "learner-es", "force": true}` queues one lesson regardless of pacing.
    """
    import boto3

    from .cloud import due

    _setup()
    event = event or {}
    sqs = boto3.client("sqs")
    queue = os.environ["COMENIUS_QUEUE_URL"]
    force = bool(event.get("force"))
    courses = [event["course"]] if event.get("course") else scheduled_courses()
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    sent: dict[str, Any] = {}
    for name in courses:
        d = due(course_cfg(name))
        count = 1 if force else d.lessons
        log.info("%s: %s; queueing %d", name, d.reason, count)
        for n in range(count):
            sqs.send_message(
                QueueUrl=queue,
                MessageBody=json.dumps({"course": name, "force": force}),
                MessageGroupId=name,  # one run per course at a time
                # Same day + slot = same message, so a re-run dispatcher adds nothing.
                MessageDeduplicationId=f"{name}-{today}-{n}" + ("-force" if force else ""),
            )
        sent[name] = {"queued": count, "reason": d.reason}
    if not event.get("course"):
        _check_credits()
    return sent


def _check_credits() -> None:
    """The daily ElevenLabs balance check (health.py); never fails the dispatcher."""
    from .config import StorageConfig, TTSConfig
    from .health import check_elevenlabs
    from .storage import make_storage

    try:
        data = shared()
        store = make_storage(StorageConfig.model_validate(data.get("storage", {})))
        if store is None:
            return
        threshold = TTSConfig.model_validate(data.get("tts", {})).elevenlabs_low_credits
        for a in check_elevenlabs(store, threshold):
            alert(a.subject, a.message)
    except Exception:
        log.exception("ElevenLabs credit check failed")


def work(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    """SQS-triggered: one lesson per message (batch size 1)."""
    from .cloud import ERROR, NEEDS_REVIEW, _store, run_course, write_status

    _setup()
    results = {}
    for record in event.get("Records", [event]):
        body = json.loads(record["body"]) if "body" in record else record
        name = body["course"]
        cfg = course_cfg(name)
        if cfg.tts.provider == "pool":
            from .voices import pool_providers

            usable, skipped = pool_providers(cfg.tts)
            log.info(
                "%s: voice pool providers %s; skipping %s",
                name,
                ", ".join(sorted(usable)) or "none",
                ", ".join(f"{p} ({why})" for p, why in skipped.items()) or "none",
            )
        try:
            result = run_course(cfg, force=bool(body.get("force")))
        except Exception as e:
            log.exception("%s failed", name)
            try:
                write_status(cfg, _store(cfg), ERROR, error=f"{type(e).__name__}: {e}"[:2000])
            finally:
                alert(f"comenius: {name} run failed", f"{type(e).__name__}: {e}")
            raise  # SQS retries, then the dead-letter queue
        log.info("%s: %s %s", name, result.status, result.message)
        for a in result.alerts:
            alert(a.subject, a.message)
        if result.status == NEEDS_REVIEW:
            alert(
                f"comenius: {name} {result.lesson} needs review",
                f"{result.message}\n\n" + "\n".join(f"- {i}" for i in result.issues) + "\n\n"
                f"Files: {cfg.storage_key('review', result.lesson or '')}/ in "
                f"{cfg.storage.url}\nResume with: comenius --course {name} cloud clear",
            )
        results[name] = {
            "status": result.status,
            "lesson": result.lesson,
            "message": result.message,
        }
    return results


# -- the learner's page and its API (Lambda function URL) ---------------------------

PAGE = Path(__file__).resolve().parent / "data" / "web" / "index.html"
_PATH = re.compile(r"^/(?:c|courses)/([a-z0-9][a-z0-9-]{0,62})(/[a-z]+)?/?$")


def _reply(status: int, body: Any, content_type: str = "application/json") -> dict[str, Any]:
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return {
        "statusCode": status,
        "headers": {
            "content-type": content_type,
            "cache-control": "no-store",
            "referrer-policy": "no-referrer",
            "x-content-type-options": "nosniff",
        },
        "body": text,
    }


def queue_run(name: str, reason: str) -> None:
    """Ask the worker for a run of one course now (it re-checks whether one is due)."""
    import time

    import boto3

    boto3.client("sqs").send_message(
        QueueUrl=os.environ["COMENIUS_QUEUE_URL"],
        MessageBody=json.dumps({"course": name, "reason": reason}),
        MessageGroupId=name,
        MessageDeduplicationId=f"{name}-{reason}-{time.time_ns()}"[:128],
    )


def api(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    """The course page and its API, behind a Lambda function URL (payload format 2.0).

    GET  /c/<course>                    the page (token in the URL fragment, never sent)
    GET  /courses/<course>/lessons      published lessons, newest first, with heard flags
    POST /courses/<course>/heard        {"lesson": "es-0012", "heard": true}

    The API calls carry `Authorization: Bearer <token>`.
    """
    import base64

    from .cloud import _store
    from .config import ConfigError
    from .listened import lessons_view, read_listened, read_token, set_heard, token_ok

    _setup()
    http = event.get("requestContext", {}).get("http", {})
    method = http.get("method", "GET")
    match = _PATH.match(event.get("rawPath") or http.get("path") or "/")
    if not match:
        return _reply(404, {"error": "not found"})
    name, action = match.group(1), (match.group(2) or "").lstrip("/")
    is_page = (event.get("rawPath") or "").startswith("/c/")
    if is_page and method == "GET" and not action:
        return _reply(200, PAGE.read_text(encoding="utf-8"), "text/html; charset=utf-8")
    try:
        cfg = course_cfg(name)
    except ConfigError:
        return _reply(404, {"error": "not found"})
    store = _store(cfg)
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    given = headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not token_ok(read_token(cfg, store), given):
        return _reply(401, {"error": "bad or missing token"})

    if method == "GET" and action == "lessons":
        from .cloud import remote_entries

        lessons = lessons_view(cfg, remote_entries(cfg, store), read_listened(cfg, store))
        title = cfg.feed.title or name
        return _reply(200, {"course": name, "title": title, "lessons": lessons})
    if method == "POST" and action == "heard":
        raw = event.get("body") or "{}"
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw).decode()
        try:
            body = json.loads(raw)
            lesson, heard = str(body["lesson"]), bool(body.get("heard", True))
        except (ValueError, KeyError, TypeError):
            return _reply(400, {"error": 'body must be {"lesson": "<id>", "heard": true}'})
        from .cloud import remote_entries
        from .listened import published_ids

        if lesson not in published_ids(remote_entries(cfg, store)):
            return _reply(404, {"error": f"no published lesson {lesson}"})
        set_heard(cfg, store, [lesson], heard)
        queued = False
        if heard and cfg.schedule.enabled and cfg.schedule.pacing == "heard":
            queue_run(name, f"heard-{lesson}")
            queued = True
        log.info("%s: %s heard=%s (queued run: %s)", name, lesson, heard, queued)
        return _reply(200, {"lesson": lesson, "heard": heard, "queued": queued})
    return _reply(405, {"error": "method not allowed"})
