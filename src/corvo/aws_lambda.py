"""AWS Lambda entry points: the daily dispatcher and the per-lesson worker.

Both run from the same container image (infra/Dockerfile). The image bundles the
cloud settings (infra/corvo.cloud.toml as corvo.toml) and every
courses/*/course.toml; Lambda's disk is read-only apart from /tmp, so they're
copied to /tmp/corvo and the run works there. Durable state is in S3
([storage], see storage.py).

Environment (set by the CDK stack). Each is read as CORVO_<name>, else
COMENIUS_<name> (config.env): the Corvo stack sets CORVO_, the old Comenius stack
(infra/targets.local.json, legacy_names) still sets COMENIUS_.

- STORAGE_URL   s3://bucket/prefix for state, outputs, and the TTS cache
- FEED_BUCKET   bucket the public feeds are uploaded to
- REGION        region of both
- QUEUE_URL     SQS FIFO queue the dispatcher sends to (dispatcher only)
- SECRET_ARN    Secrets Manager secret: a JSON object of environment
                variables, e.g. {"ANTHROPIC_API_KEY": "..."} (worker, and the
                dispatcher for the ElevenLabs credit check)
- ALERT_TOPIC   SNS topic for failures and lessons that need review
- ACCOUNTS_TABLE  DynamoDB table of accounts, invites, sign-ins, sessions (accounts.py)
- SESSION_KEY   key that signs session cookies and bearer tokens (web only)
- MAIL_FROM, MAIL_CONFIGURATION_SET, PUBLIC_URL   sign-in mail (signin.py)

The secret may also hold TURNSTILE_SITE_KEY and TURNSTILE_SECRET (Cloudflare Turnstile
on the sign-in form; without them the form has no challenge).

The Corvo stack names the handlers corvo.aws_lambda.*; the old Comenius stack names them
comenius.aws_lambda.* (the `comenius` alias package resolves them to this module).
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

from .config import (
    CONFIG_FILE,
    COURSE_FILE,
    Config,
    course_config,
    env,
    find_config,
    shared_settings,
)

log = logging.getLogger("corvo")
log.setLevel(logging.INFO)

BUNDLE = Path(env("BUNDLE") or Path(__file__).resolve().parent / "bundle")
WORK = Path(env("WORK", "/tmp/corvo"))

_ready = False


def _required(name: str) -> str:
    value = env(name)
    if not value:
        raise KeyError(f"CORVO_{name}")
    return value


def _setup() -> None:
    """Once per container: writable working copy of the bundled settings, and secrets."""
    global _ready
    if _ready:
        return
    os.environ.setdefault("HOME", "/tmp")  # typst, boto3 and friends want a writable home
    WORK.mkdir(parents=True, exist_ok=True)
    bundled = find_config(directory=BUNDLE)
    if bundled is None:
        raise FileNotFoundError(BUNDLE / CONFIG_FILE)
    shutil.copy2(bundled, WORK / CONFIG_FILE)
    for course_file in (BUNDLE / "courses").glob(f"*/{COURSE_FILE}"):
        dst = WORK / "courses" / course_file.parent.name / COURSE_FILE
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(course_file, dst)
    os.chdir(WORK)
    arn = env("SECRET_ARN")
    if arn:
        import boto3

        secret = boto3.client("secretsmanager").get_secret_value(SecretId=arn)["SecretString"]
        for key, value in json.loads(secret).items():
            if value:
                os.environ[key] = str(value)
    if env("STORAGE_URL"):
        from .langs.pack import use_store

        # Language packs and syllabi in storage (langs/, syllabus/ under the storage root,
        # i.e. s3://<bucket>/data/langs/) override the bundled ones; read lazily, cached
        # for a minute (langs/pack.py).
        use_store(_shared_store)
    _ready = True


def shared() -> dict[str, Any]:
    """corvo.toml with the deployment's storage and feed bucket filled in."""
    _setup()
    data = shared_settings(WORK / CONFIG_FILE)
    region = env("REGION")
    if url := env("STORAGE_URL"):
        data["storage"] = {**data.get("storage", {}), "url": url, "region": region}
    if bucket := env("FEED_BUCKET"):
        data["feed"] = {**data.get("feed", {}), "bucket": bucket, "region": region}
    return data


def course_cfg(name: str) -> Config:
    _app_course(name)
    return course_config(shared(), name)


def _app_course(name: str) -> None:
    """A course made in the app (intake/web.py) has its course.toml in storage, not in
    the image: copy it into the working courses/ (re-read at most once a minute). A
    course deployed with the image gets its app settings (course_settings.py,
    settings.json in storage) laid over the bundled course.toml the same way."""
    from .config import COURSE_NAME

    if not COURSE_NAME.fullmatch(name):
        return
    data = shared()
    path = Path(data.get("courses_dir", "courses")) / name / COURSE_FILE
    bundled = BUNDLE / "courses" / name / COURSE_FILE
    if bundled.exists():
        from .course_settings import OVERLAY_FILE, apply_overlay

        def overlay() -> bytes | None:
            store = _shared_store()
            return store.get(f"courses/{name}/{OVERLAY_FILE}") if store else None

        raw = _memoized(f"course-overlay:{name}", overlay)
        text = apply_overlay(bundled.read_text(encoding="utf-8"), raw).encode("utf-8")
        if not path.exists() or path.read_bytes() != text:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text)
        return

    def read() -> bytes | None:
        store = _shared_store()
        return store.get(f"courses/{name}/{COURSE_FILE}") if store else None

    text = _memoized(f"course-toml:{name}", read)
    path = Path(data.get("courses_dir", "courses")) / name / COURSE_FILE
    if text:
        if not path.exists() or path.read_bytes() != text:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text)
    elif path.exists():
        path.unlink()  # deleted (corvo cloud delete-course)


def scheduled_courses() -> list[str]:
    data = shared()
    return [n for n in all_courses() if course_config(data, n).schedule.enabled]


def alert(subject: str, message: str) -> None:
    topic = env("ALERT_TOPIC")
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
    queue = _required("QUEUE_URL")
    force = bool(event.get("force"))
    courses = [event["course"]] if event.get("course") else scheduled_courses()
    # A course everyone who has it has hidden gets no new lessons (asked for by name,
    # it still does).
    unwatched: set[str] = set()
    if not event.get("course") and (accounts := accounts_table()) is not None:
        try:
            unwatched = accounts.unwatched()
        except Exception:
            log.exception("reading hidden courses failed")
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    sent: dict[str, Any] = {}
    caps = spend_guard()
    for name in courses:
        if name in unwatched:
            log.info("%s: hidden by everyone who has it; queueing 0", name)
            sent[name] = {"queued": 0, "reason": "hidden"}
            continue
        cfg = course_cfg(name)
        if not _under_caps(cfg, caps):
            sent[name] = {"queued": 0, "reason": "capped"}
            continue
        d = due(cfg)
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
        sent["_fsrs"] = fit_due_courses(context)
    return sent


def fit_due_courses(context: Any = None) -> dict[str, str]:
    """Refit the FSRS parameters of every course whose fit is a week old (fsrs_fit.py),
    after the lessons are queued, within the dispatcher's time. A failure is logged and
    leaves that course's parameters as they were."""
    from . import fsrs_fit
    from .cloud import _store

    out: dict[str, str] = {}
    for name in all_courses():
        if context is not None and context.get_remaining_time_in_millis() < 20_000:
            out[name] = "no time left; tomorrow"
            continue
        try:
            cfg = course_cfg(name)
            store = _store(cfg)
            doc = fsrs_fit.run(cfg, store) if store is not None else None
            out[name] = doc["status"] if doc else "not due"
        except Exception as e:
            log.exception("%s: fitting FSRS parameters failed", name)
            out[name] = f"failed: {type(e).__name__}"
    log.info("FSRS fits: %s", out)
    return out


# -- spending caps (spend.py) ---------------------------------------------------------


def all_courses() -> list[str]:
    """The bundled courses and the ones made in the app (fetched from storage)."""
    data = shared()
    accounts = accounts_table()
    if accounts is not None:
        try:
            for name in accounts.app_courses():
                _app_course(name)
        except Exception:
            log.exception("listing the app's courses failed")
    found = Path(data.get("courses_dir", "courses")).glob(f"*/{COURSE_FILE}")
    return sorted(p.parent.name for p in found)


class SpendGuard:
    """This month's spend, read once per run, and the caps it's checked against."""

    def __init__(self) -> None:
        from .config import AccountsConfig, SpendConfig
        from .spend import month_of, owners_or_default, read_spend

        data = shared()
        self.config = SpendConfig.model_validate(data.get("spend", {}))
        self.admin = AccountsConfig.model_validate(data.get("accounts", {})).admin_email
        accounts = accounts_table()
        names = all_courses()
        owners = accounts.owners() if accounts else {}
        self.owners = owners_or_default(owners, names, self.admin)
        self.store = _shared_store()
        month = month_of()
        intakes = accounts.intake_spend(month) if accounts else {}
        self.spend = read_spend(self.store, names, self.owners, month, intakes)
        self.caps: dict[str, float | None] = {}
        if accounts:
            for email in set(self.owners.values()):
                user = accounts.user(email) or {}
                self.caps[email] = user.get("cap_usd")

    def check(self, course: str) -> Any:
        from .spend import verdict

        owner = self.owners.get(course)
        v = verdict(self.spend, course, self.config, self.caps.get(owner) if owner else None)
        v.month = self.spend.month  # type: ignore[attr-defined]
        return v

    def refresh(self, cfg: Config) -> Any:
        """Re-read the course's own cost log and check again. Mid-run, the working copy
        (cfg.cost_log) holds what the run has spent so far; storage gets it at the end."""
        from .spend import cost_log_key, stored_course_spend

        assert cfg.course
        local = Path(cfg.cost_log).expanduser() if cfg.cost_log else None
        if local is not None and local.exists():
            data: bytes | None = local.read_bytes()
        else:
            data = self.store.get(cost_log_key(cfg.course))
        self.spend.courses[cfg.course] = stored_course_spend(
            self.store, cfg.course, self.spend.month, data or b""
        )
        return self.check(cfg.course)


def spend_guard() -> SpendGuard | None:
    """None if the spend can't be read (never stops lessons over bookkeeping)."""
    try:
        return SpendGuard()
    except Exception:
        log.exception("reading this month's spend failed")
        return None


def _under_caps(cfg: Config, guard: SpendGuard | None) -> bool:
    """Check a course against the caps; over one: pause it, and tell Alex once."""
    from .cloud import CAPPED, OK, _store, read_status, write_status
    from .spend import alert_once

    if guard is None or not cfg.course:
        return True
    v = guard.check(cfg.course)
    store = _store(cfg)
    status = read_status(cfg, store)
    if v.ok:
        if status.get("status") == CAPPED:  # a new month, or a raised cap
            write_status(cfg, store, OK, uncapped=status)
        return True
    log.warning("%s: %s", cfg.course, v.reason)
    if status.get("status") != CAPPED:
        write_status(cfg, store, CAPPED, reason=v.reason, month=guard.spend.month)
    alert_once(guard.store, v, guard.spend.month, alert)
    return False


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
    from .cloud import ERROR, HELD, NEEDS_REVIEW, _store, run_course, write_status

    _setup()
    results = {}
    for record in event.get("Records", [event]):
        body = json.loads(record["body"]) if "body" in record else record
        name = body["course"]
        cfg = course_cfg(name)
        if body.get("recording"):  # a learner's recording of a lesson (recordings.py)
            results[name] = _recording(cfg, dict(body["recording"]))
            continue
        if cfg.tts.provider == "pool":
            from .voices import pool_providers

            usable, skipped = pool_providers(cfg.tts)
            log.info(
                "%s: voice pool providers %s; skipping %s",
                name,
                ", ".join(sorted(usable)) or "none",
                ", ".join(f"{p} ({why})" for p, why in skipped.items()) or "none",
            )
        caps = spend_guard()
        if not _under_caps(cfg, caps):
            results[name] = {"status": "capped", "lesson": None, "message": "spending cap"}
            if body.get("replace"):
                from .cloud import _store
                from .replace import FAILED, set_status

                why = "New lessons are paused for the rest of the month (spending cap)."
                set_status(cfg, _store(cfg), str(body["replace"]), FAILED, message=why)
            continue
        first = [True]

        def guard(caps=caps, cfg=cfg, first=first) -> Any:
            # The first check was just made; later ones re-read what the run spent.
            if caps is None:
                from .spend import Verdict

                return Verdict(True)
            if first[0]:
                first[0] = False
                return caps.check(cfg.course)
            v = caps.refresh(cfg)
            if not v.ok:
                from .spend import alert_once

                alert_once(caps.store, v, caps.spend.month, alert)
            return v

        if body.get("replace"):
            results[name] = _replace(cfg, str(body["replace"]), guard)
            continue
        if body.get("extra"):
            results[name] = _extra(cfg, body, guard)
            continue
        try:
            result = run_course(
                cfg,
                force=bool(body.get("force")),
                guard=guard,
                settings_store=_shared_store(),
                notify=alert,  # provider alerts go out even if the run then fails
            )
        except Exception as e:
            log.exception("%s failed", name)
            try:
                write_status(cfg, _store(cfg), ERROR, error=f"{type(e).__name__}: {e}"[:2000])
            finally:
                alert(f"Corvo: {name} run failed", f"{type(e).__name__}: {e}")
            raise  # SQS retries, then the dead-letter queue
        log.info("%s: %s %s", name, result.status, result.message)
        for a in result.alerts:
            alert(a.subject, a.message)
        if result.status == HELD:
            alert(
                f"Corvo: {name} {result.lesson} held, will retry tomorrow",
                f"{result.message}. It will retry tomorrow with a fresh generation; no "
                "action needed. If it fails again tomorrow, the course pauses for review.\n\n"
                + "\n".join(f"- {i}" for i in result.issues)
                + "\n\nFiles: "
                f"{cfg.storage_key('review', result.lesson or '', result.attempt)}/ in "
                f"{cfg.storage.url}",
            )
        if result.status == NEEDS_REVIEW:
            days = (
                f" It was held on {result.held} days in a row; every attempt is in "
                f"{cfg.storage_key('review', result.lesson or '')}/attempt-N/."
                if result.held > 1
                else ""
            )
            alert(
                f"Corvo: {name} {result.lesson} needs review",
                f"{result.message}.{days}\n\n" + "\n".join(f"- {i}" for i in result.issues) + "\n\n"
                f"Files: {cfg.storage_key('review', result.lesson or '', result.attempt)}/ in "
                f"{cfg.storage.url}\nResume with: corvo --course {name} cloud clear",
            )
        results[name] = {
            "status": result.status,
            "lesson": result.lesson,
            "message": result.message,
        }
        if result.status == "ok" and result.lesson and cfg.extras.per_lesson:
            results[name]["extras_queued"] = queue_extras(cfg, result.lesson, cfg.extras.per_lesson)
    return results


def queue_extras(cfg: Config, lesson: str, count: int) -> int:
    """After a new lesson: queue its `[extras] per_lesson` extras (extras.py), each its
    own run after this one (same message group). Never fails the lesson's run, but a
    failure isn't silent: one alert per lesson, and extras/status.json says `failed`
    (the course page's button and `cloud status` show it)."""
    import boto3

    name = cfg.course or ""
    queued = 0
    errors: list[str] = []
    for slot in range(1, count + 1):
        try:
            boto3.client("sqs").send_message(
                QueueUrl=_required("QUEUE_URL"),
                MessageBody=json.dumps(
                    {"course": name, "extra": "per_lesson", "of": lesson, "slot": slot}
                ),
                MessageGroupId=name,
                MessageDeduplicationId=f"{name}-extra-{lesson}-{slot}"[:128],
            )
            queued += 1
        except Exception as e:
            log.exception("%s: queueing extra %d after %s failed", name, slot, lesson)
            errors.append(f"slot {slot}: {type(e).__name__}: {e}")
    if errors:
        msg = f"queueing {len(errors)} of {count} extras after {lesson} failed: " + "; ".join(
            errors
        )
        try:
            from .cloud import _store
            from .extras import write_last

            write_last(cfg, _store(cfg), "failed", of=lesson, message=msg[:500])
        except Exception:
            log.exception("%s: recording the queueing failure failed", name)
        finally:
            alert(f"Corvo: {name} extras after {lesson} not queued", msg)
    return queued


def _extra(cfg: Config, body: dict[str, Any], guard: Any) -> dict[str, Any]:
    """A queued extra (extras.py). Never re-raised and never touches the course's
    status: an extra failing must not hold up or retry-spend on the lessons; Alex hears
    of a failure, and the page's button shows it."""
    from .extras import run_extra, write_last

    name = cfg.course or ""
    slot = body.get("slot")
    try:
        result = run_extra(
            cfg,
            trigger=str(body.get("extra")),
            of=body.get("of"),
            slot=int(slot) if slot else None,
            guard=guard,
            notify=alert,
            settings_store=_shared_store(),
        )
    except Exception as e:
        log.exception("%s: extra failed", name)
        try:
            from .cloud import _store

            write_last(cfg, _store(cfg), "failed", message=f"{type(e).__name__}: {e}"[:500])
        finally:
            alert(f"Corvo: {name} extra failed", f"{type(e).__name__}: {e}")
        return {"status": "failed", "lesson": None, "message": str(e)[:500]}
    log.info("%s: extra %s %s", name, result.status, result.message)
    if result.status == "failed":
        alert(
            f"Corvo: {name} extra {result.extra} failed its checks",
            f"{result.message}. Nothing else is affected (lessons go on as usual).\n\n"
            + "\n".join(f"- {i}" for i in result.issues[:10]),
        )
    return {"status": result.status, "lesson": result.extra, "message": result.message}


def _replace(cfg: Config, lesson: str, guard: Any) -> dict[str, Any]:
    """A queued request for a new version of a lesson (replace.py). Never re-raised: a
    retry would spend again, and the old version stays either way; Alex is told."""
    from .replace import FAILED, replace_lesson, set_status

    name = cfg.course or ""
    try:
        result = replace_lesson(cfg, lesson, guard=guard, settings_store=_shared_store())
    except Exception as e:
        log.exception("%s: replacing %s failed", name, lesson)
        try:
            from .cloud import _store

            why = "That didn't work; the old version stays. You can ask again later."
            set_status(cfg, _store(cfg), lesson, FAILED, message=why)
        finally:
            alert(f"Corvo: {name} {lesson} replacement failed", f"{type(e).__name__}: {e}")
        return {"status": FAILED, "lesson": lesson, "message": str(e)[:500]}
    log.info("%s: %s %s", name, result.status, result.message)
    if result.status == FAILED:
        alert(f"Corvo: {name} {lesson} replacement failed", result.message)
    return {"status": result.status, "lesson": lesson, "message": result.message}


def _recording(cfg: Config, body: dict[str, Any]) -> dict[str, Any]:
    """A learner's recording of a lesson (recordings.py): transcribe, align, score, then
    email the course's owner the report. Never re-raised (a retry would score again);
    the record says what went wrong, and Alex gets an alert."""
    from .cloud import _store
    from .courses import course_files
    from .recordings import DONE, FAILED, process, read_record, write_record

    name = cfg.course or ""
    lesson, rid = str(body.get("lesson", "")), str(body.get("id", ""))
    store = _store(cfg)
    caps = spend_guard()

    def guard() -> Any:
        if caps is None:
            from .spend import Verdict

            return Verdict(True)
        return caps.check(name)

    try:
        recall = None
        try:
            from .recall import load_recall

            recall = load_recall(cfg, store)
        except Exception:
            log.exception("%s: reading flashcard recall failed", name)
        with course_files(cfg):  # the cost log: the scoring is counted in the caps
            out = process(
                cfg, store, lesson, rid,
                azure_key=os.environ.get("AZURE_SPEECH_KEY", ""),
                region=os.environ.get("AZURE_SPEECH_REGION") or cfg.tts.azure_region,
                guard=guard, workdir=WORK, recall=recall,
            )  # fmt: skip
    except Exception as e:
        log.exception("%s: recording %s/%s failed", name, lesson, rid)
        try:
            rec = read_record(cfg, store, lesson, rid)
            if rec is not None:
                rec.update(status=FAILED, message="Processing failed; Alex has been told.",
                           error=f"{type(e).__name__}: {e}"[:500])  # fmt: skip
                write_record(cfg, store, rec)
        finally:
            alert(f"Corvo: {name} recording of {lesson} failed", f"{type(e).__name__}: {e}")
        return {"status": FAILED, "lesson": lesson, "message": str(e)[:500]}
    log.info("%s: recording %s/%s %s: %s", name, lesson, rid, out.status, out.message)
    if out.status == DONE:
        try:
            _mail_report(cfg, out.record, recall is not None)
        except Exception:
            log.exception("%s: mailing the recording report failed", name)
    elif out.status == FAILED:
        alert(f"Corvo: {name} recording of {lesson} not processed", out.message)
    return {"status": out.status, "lesson": lesson, "message": out.message,
            "cost_usd": round(out.cost_usd, 4)}  # fmt: skip


def report_mailer() -> Any:
    """SES for recording reports, from recordings@<the site's domain>."""
    from .signin import Mailer

    sender = env("REPORT_FROM")
    if not sender and (mail_from := env("MAIL_FROM")):
        sender = "recordings@" + mail_from.split("@", 1)[1]
    if not sender:
        return None
    site = (env("PUBLIC_URL") or "").rstrip("/")
    return Mailer(sender, site, env("MAIL_CONFIGURATION_SET"), region=env("REGION"))


def _mail_report(cfg: Config, rec: dict[str, Any], with_view: bool) -> None:
    """The short report email to the course's owner (or the admin)."""
    from .config import AccountsConfig
    from .recordings import production_key, report_text
    from .spend import owners_or_default

    mailer = report_mailer()
    if mailer is None:
        return
    name = cfg.course or ""
    admin = AccountsConfig.model_validate(shared().get("accounts", {})).admin_email
    accounts = accounts_table()
    to = owners_or_default(accounts.owners() if accounts else {}, [name], admin).get(name)
    if not to:
        return
    from .cloud import _store

    store = _store(cfg)
    view = None
    if with_view:
        raw = store.get(production_key(cfg))
        view = (json.loads(raw).get("view") if raw else None) or None
    title = ""
    raw = store.get(cfg.storage_key("out", rec["lesson"], "script.json"))
    if raw:
        title = json.loads(raw).get("title", "")
    link = f"{mailer.site}/c/{name}#recording={rec['lesson']}" if mailer.site else ""
    text = report_text(rec, title=title, view=view, link=link)
    mailer.send_plain(
        to, f"Corvo: your recording of {rec['lesson']}" + (f" ({title})" if title else ""), text
    )


# -- the learner's page and its API (Lambda function URL) ---------------------------

WEB = Path(__file__).resolve().parent / "data" / "web"
PAGE = WEB / "index.html"
JS = "text/javascript; charset=utf-8"
# The app shell, served from data/web. sw.js caches all of it (data/web/sw.js), keyed by
# a version made from these files, so a deploy that changes any of them updates the app.
STATIC = {
    "/app.js": ("app.js", JS),
    "/player.js": ("player.js", JS),
    "/intake.js": ("intake.js", JS),
    "/admin.js": ("admin.js", JS),
    "/review.js": ("review.js", JS),
    "/ts-fsrs.js": ("ts-fsrs.js", JS),
    "/sw.js": ("sw.js", JS),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/apple-touch-icon.png": ("icons/apple-touch-icon.png", "image/png"),
    "/icons/icon-192.png": ("icons/icon-192.png", "image/png"),
    "/icons/icon-512.png": ("icons/icon-512.png", "image/png"),
    "/icons/maskable-512.png": ("icons/maskable-512.png", "image/png"),
}
SCRIPTS = tuple(p for p, (_, ctype) in STATIC.items() if ctype == JS)
_PATH = re.compile(r"^/(?:c|courses)/([a-z0-9][a-z0-9-]{0,62})(/[a-z]+)?/?$")
_JOIN = re.compile(r"^/join/[A-Za-z0-9_-]{8,64}/?$")
_AUTH_SLOT = "/*AUTH*/null"  # in index.html: replaced with the sign-in settings
_VERSION_SLOT = '/*VERSION*/"dev"'  # in sw.js: replaced with the shell's version
MEMO_SECONDS = 60  # how long a container trusts a course token or user record it read


def _reply(
    status: int,
    body: Any,
    content_type: str = "application/json",
    cache: str = "no-store",
    cookie: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "statusCode": status,
        "headers": {
            "content-type": content_type,
            "cache-control": cache,
            "referrer-policy": "no-referrer",
            "x-content-type-options": "nosniff",
        },
    }
    if isinstance(body, bytes):
        import base64

        out["body"] = base64.b64encode(body).decode()
        out["isBase64Encoded"] = True
    else:
        out["body"] = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    if cookie:
        out["cookies"] = [cookie]  # function URL payload 2.0: becomes Set-Cookie
    return out


def etag_of(data: bytes) -> str:
    import hashlib

    return '"' + hashlib.sha256(data).hexdigest()[:32] + '"'


def etag_matches(header: str | None, tag: str) -> bool:
    """If-None-Match against our (strong) ETag; weak validators and lists are fine."""
    if not header:
        return False
    if header.strip() == "*":
        return True
    return any(t.strip().removeprefix("W/") == tag for t in header.split(","))


def _validated(
    headers: dict[str, str], status: int, body: Any, content_type: str, cache: str
) -> dict[str, Any]:
    """A GET reply with an ETag, or 304 Not Modified when the client already has it."""
    if isinstance(body, bytes):
        raw = body
    else:
        raw = (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)).encode()
    tag = etag_of(raw)
    if etag_matches(headers.get("if-none-match"), tag):
        reply = _reply(304, "", content_type, cache)
    else:
        reply = _reply(status, body, content_type, cache)
    reply["headers"]["etag"] = tag
    return reply


def _api_get(headers: dict[str, str], body: Any) -> dict[str, Any]:
    # private: it's behind a token; no-cache: the browser may keep it but must revalidate
    return _validated(headers, 200, body, "application/json", "private, no-cache")


_memo: dict[str, tuple[float, Any]] = {}


def _memoized(key: str, read: Any) -> Any:
    """read(), remembered for MEMO_SECONDS per container: a rotated token or a changed
    user record takes up to that long to reach a warm container."""
    import time

    hit = _memo.get(key)
    if hit and time.monotonic() - hit[0] < MEMO_SECONDS:
        return hit[1]
    value = read()
    _memo[key] = (time.monotonic(), value)
    return value


def queue_run(name: str, reason: str) -> None:
    """Ask the worker for a run of one course now (it re-checks whether one is due)."""
    import time

    import boto3

    boto3.client("sqs").send_message(
        QueueUrl=_required("QUEUE_URL"),
        MessageBody=json.dumps({"course": name, "reason": reason}),
        MessageGroupId=name,
        MessageDeduplicationId=f"{name}-{reason}-{time.time_ns()}"[:128],
    )


def _auth_settings() -> dict[str, Any] | None:
    """What the page needs to sign in: that email sign-in is on, and the Turnstile site
    key. None: no sign-in at all (only private course links)."""
    if signin() is None:
        return None
    return {"signin": True, "turnstile": os.environ.get("TURNSTILE_SITE_KEY") or None}


_accounts: Any = None


def accounts_table() -> Any:
    """The accounts table (accounts.py), or None when the stack has none."""
    global _accounts
    name = env("ACCOUNTS_TABLE")
    if not name:
        return None
    if _accounts is None or _accounts.table.name != name:
        from .accounts import Accounts

        _accounts = Accounts.connect(name, env("REGION"))
    return _accounts


_signin: Any = None


def signin() -> Any:
    """Email sign-in (signin.py) for this deployment, or None if it isn't set up."""
    global _signin
    accounts, key = accounts_table(), env("SESSION_KEY")
    sender, site = env("MAIL_FROM"), (env("PUBLIC_URL") or "").rstrip("/")
    if not (accounts and key and sender and site):
        return None
    if _signin is None or _signin.accounts is not accounts:
        from .config import AccountsConfig
        from .signin import Mailer, SignIn

        _setup()
        _signin = SignIn(
            accounts,
            Mailer(sender, site, env("MAIL_CONFIGURATION_SET"), region=env("REGION")),
            key,
            AccountsConfig.model_validate(shared().get("accounts", {})),
            turnstile_secret=os.environ.get("TURNSTILE_SECRET") or None,
        )
    return _signin


def _shared_store() -> Any:
    from .config import StorageConfig
    from .storage import make_storage

    return make_storage(StorageConfig.model_validate(shared().get("storage", {})))


def _page_html() -> str:
    html = PAGE.read_text(encoding="utf-8")
    settings = json.dumps(_auth_settings()).replace("<", "\\u003c")
    return html.replace(_AUTH_SLOT, settings)


def shell_version() -> str:
    """A hash of everything sw.js caches (and the sign-in settings baked into the page)."""
    import hashlib

    h = hashlib.sha256(_page_html().encode())
    for path, (name, _) in sorted(STATIC.items()):
        h.update(path.encode() + b"\0" + (WEB / name).read_bytes())
    return h.hexdigest()[:16]


def _asset(path: str) -> tuple[bytes | str, str]:
    name, ctype = STATIC[path]
    if path == "/sw.js":
        text = (WEB / name).read_text(encoding="utf-8")
        return text.replace(_VERSION_SLOT, json.dumps(shell_version())), ctype
    data = (WEB / name).read_bytes()
    return (data if ctype.startswith("image/") else data.decode("utf-8")), ctype


def _static(headers: dict[str, str], path: str) -> dict[str, Any]:
    body, ctype = _asset(path)
    # no-cache: the service worker keeps the copy that's used; this stops the HTTP cache
    # from handing it a stale one when it updates.
    return _validated(headers, 200, body, ctype, "no-cache")


def _page(headers: dict[str, str]) -> dict[str, Any]:
    return _validated(headers, 200, _page_html(), "text/html; charset=utf-8", "no-cache")


def _json_body(event: dict[str, Any]) -> Any:
    import base64

    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode()
    return json.loads(raw)


def _cookies(event: dict[str, Any], headers: dict[str, str]) -> str:
    """The request's cookies as one header (function URLs pass them as a list)."""
    if event.get("cookies"):
        return "; ".join(event["cookies"])
    return headers.get("cookie", "")


def _who(event: dict[str, Any], headers: dict[str, str], given: str) -> dict[str, Any]:
    """Who's asking: {"user", "via" ("session" or "cookie"), "why", "cookie"}, from a
    bearer token or the session cookie (signin.py)."""
    from .accounts import HIDDEN
    from .signin import BEARER_PREFIX, set_cookie

    si = signin()
    if si is not None:
        bearer = given if given.startswith(BEARER_PREFIX) else ""
        session, token = si.session_for(_cookies(event, headers), bearer)
        if session:
            user = session["user"]
            out = {
                "user": {
                    "email": user["email"],
                    "courses": list(user.get("courses", [])),
                    "hidden": list(user.get(HIDDEN, [])),
                    "can_create": bool(user.get("can_create")),
                    # the end-of-lesson "How was this one?" (reactions.py), off by default
                    "lesson_prompt": bool(user.get("lesson_prompt")),
                    # the speaking pilot (recordings.py), off by default
                    "recordings": bool(user.get("recordings")),
                },
                "via": "session" if bearer else "cookie",
            }
            if session.get("touched") and not bearer:  # roll the cookie's expiry too
                out["cookie"] = set_cookie(si.key, token)
            return out
        if bearer:
            return {"user": None, "why": "signed out"}
    return {"user": None, "why": None}


def _same_origin(headers: dict[str, str]) -> bool:
    """A cookie-authenticated POST must come from the site's own pages (SameSite=Lax
    already keeps other sites' POSTs from carrying the cookie; this is belt and braces)."""
    origin = headers.get("origin")
    if not origin:
        return True
    public = (env("PUBLIC_URL") or "").rstrip("/")
    host = headers.get("host", "")
    return origin in {public, f"https://{host}"} if public or host else False


def _auth_api(
    method: str, action: str, event: dict[str, Any], headers: dict[str, str], via_cdn: bool
) -> dict[str, Any]:
    """POST /auth/start, /auth/link, /auth/verify, /auth/signout (signin.py)."""
    from .signin import client_ip

    si = signin()
    if si is None:
        return _reply(404, {"error": "sign-in isn't set up"})
    if method != "POST":
        return _reply(405, {"error": "method not allowed"})
    if not _same_origin(headers):
        return _reply(403, {"error": "wrong origin"})
    try:
        body = _json_body(event)
    except ValueError:
        return _reply(400, {"error": "expected JSON"})
    ip = client_ip(event, headers, via_cdn)
    agent = headers.get("user-agent", "")
    if action == "start":
        r = si.start(body, ip)
    elif action == "link":
        r = si.link(body, agent)
    elif action == "verify":
        r = si.verify(body, ip, agent)
    elif action == "signout":
        r = si.sign_out(
            _cookies(event, headers),
            headers.get("authorization", "").removeprefix("Bearer ").strip(),
        )
    else:
        return _reply(404, {"error": "not found"})
    return _reply(r.status, r.body, cookie=r.cookie)


ORIGIN_HEADER = "x-corvo-origin"  # infra/stack.py: CloudFront adds it to every page request


# -- the in-app intake (intake/web.py) --------------------------------------------------

_INTAKE = re.compile(
    r"^/intake(?:/([A-Za-z0-9_-]{8,32})"
    r"(?:/(turn|propose|accept|abandon|reveal|retry|audio/(\d{1,3})))?)?/?$"
)


def intake_backend(llm: Any) -> Any:
    """The LLM for intakes: the API backend (tests swap this for a scripted one)."""
    from .llm import make_backend

    return make_backend(llm)


def intake_audio(data: dict[str, Any], store: Any, lang: str) -> Any:
    """Probe clips through the course voices' pool, with the shared TTS cache."""
    from .intake.audio import ClipAudio

    return ClipAudio(Config.model_validate({**data, "lang": lang}), remote=store)


def _course_taken(name: str) -> bool:
    from .config import COURSE_NAME

    if not COURSE_NAME.fullmatch(name) or (BUNDLE / "courses" / name / COURSE_FILE).exists():
        return True
    accounts = accounts_table()
    if accounts is not None and name in accounts.owners():
        return True
    store = _shared_store()
    return bool(store) and any(
        store.exists(f"courses/{name}/{f}") for f in (COURSE_FILE, "cost.jsonl", "status.json")
    )


def _account_verdict(email: str, extra: float = 0.0) -> Any:
    """Whether an account is under its monthly cap (None if that can't be read: the
    intake goes on, as lessons do, rather than stop over bookkeeping). `extra`: the
    expected cost of what's about to start (a language build), which must fit too."""
    from .config import AccountsConfig, SpendConfig
    from .spend import account_verdict, alert_once, month_of, owners_or_default, read_spend

    try:
        data = shared()
        caps = SpendConfig.model_validate(data.get("spend", {}))
        admin = AccountsConfig.model_validate(data.get("accounts", {})).admin_email
        accounts = accounts_table()
        store = _shared_store()
        names = all_courses()
        month = month_of()
        owners = owners_or_default(accounts.owners(), names, admin)
        spend = read_spend(store, names, owners, month, accounts.intake_spend(month))
        v = account_verdict(
            spend, email, caps, (accounts.user(email) or {}).get("cap_usd"), extra=extra
        )
        if not v.ok and not extra:  # with `extra` the cap may not be reached yet
            alert_once(store, v, month, alert)
        return v
    except Exception:
        log.exception("reading this month's spend for %s failed", email)
        return None


def intake_service() -> Any:
    from .config import LLMConfig
    from .intake.web import IntakeService

    data = shared()
    llm = LLMConfig.model_validate(data.get("llm", {}))
    store = _shared_store()
    return IntakeService(
        accounts=accounts_table(),
        store=store,
        shared=data,
        backend=lambda: intake_backend(llm),
        model=llm.model,
        audio=lambda lang: intake_audio(data, store, lang),
        queue_run=queue_run,
        spend_ok=_account_verdict,
        taken=_course_taken,
        public_url=(env("PUBLIC_URL") or "").rstrip("/") or None,
        feed_bucket=env("FEED_BUCKET"),
        region=env("REGION"),
    )


def _intake_api(
    method: str, path: str, event: dict[str, Any], headers: dict[str, str], given: str
) -> dict[str, Any]:
    """GET  /intake                      {intake (the active one, or null), can_start,
                                          languages}
    POST /intake                      {lang, name?}: start one; the first message
    GET  /intake/<id>                 the conversation so far (and the proposal)
    POST /intake/<id>/turn            {text}: the learner's reply; the next message
    POST /intake/<id>/reveal          show the pending listen/respond probe's text
    POST /intake/<id>/retry           ask again for an opening message that failed
    POST /intake/<id>/propose         end the talk (if it isn't over) and make the proposal
    POST /intake/<id>/accept          {proposal}: Start (makes the course)
    POST /intake/<id>/abandon         drop it
    GET  /intake/<id>/audio/<n>       probe n's clip (audio/mpeg)
    """
    from .intake.web import IntakeHTTPError

    who = _who(event, headers, given)
    user = who["user"]
    if user is None:
        why = who.get("why")
        if not why or why == "signed out":
            return _reply(401, {"error": "sign in first"})
        return _reply(403, {"error": why})
    if accounts_table() is None:
        return _reply(404, {"error": "accounts aren't set up here"})
    if who.get("via") == "cookie" and method != "GET" and not _same_origin(headers):
        return _reply(403, {"error": "wrong origin"})
    m = _INTAKE.match(path)
    if not m:
        return _reply(404, {"error": "not found"})
    intake_id, action, clip = m.groups()
    svc = intake_service()
    try:
        body = _json_body(event) if method == "POST" else {}
        if not isinstance(body, dict):
            raise ValueError("expected a JSON object")
    except ValueError:
        return _reply(400, {"error": "expected JSON"})
    try:
        if intake_id is None:
            if method == "GET":
                out = svc.active(user)
            elif method == "POST":
                out = svc.start(user, body)
            else:
                return _reply(405, {"error": "method not allowed"})
        elif clip is not None:
            if method != "GET":
                return _reply(405, {"error": "method not allowed"})
            data = svc.audio_clip(user, intake_id, int(clip))
            return _reply(200, data, "audio/mpeg", "private, max-age=86400")
        elif action is None:
            if method != "GET":
                return _reply(405, {"error": "method not allowed"})
            out = svc.view(user, intake_id)
        elif method != "POST":
            return _reply(405, {"error": "method not allowed"})
        elif action == "turn":
            out = svc.turn(user, intake_id, body)
        elif action == "reveal":
            out = svc.reveal(user, intake_id)
        elif action == "retry":
            out = svc.retry(user, intake_id)
        elif action == "propose":
            out = svc.propose(user, intake_id)
        elif action == "accept":
            out = svc.accept(user, intake_id, body)
        else:
            out = svc.abandon(user, intake_id)
    except IntakeHTTPError as e:
        return _reply(e.status, e.body)
    reply = _reply(200, out)
    if who.get("cookie"):
        reply["cookies"] = [who["cookie"]]
    return reply


# -- in-app feedback (feedback.py) ------------------------------------------------------

_FEEDBACK = re.compile(r"^/feedback(?:/([0-9a-f-]{20,40}))?/?$")
_ADMIN_PAGE = re.compile(r"^/admin/feedback(?:/[0-9a-f-]{20,40})?/?$")
_ADMIN_API = re.compile(
    r"^/admin/api/feedback(?:/([0-9a-f-]{20,40})(?:/(approve|reject|edit|undo))?)?/?$"
)


def _admin_email() -> str | None:
    from .config import AccountsConfig

    return AccountsConfig.model_validate(shared().get("accounts", {})).admin_email


def _is_admin(user: dict[str, Any] | None) -> bool:
    """The admin: [accounts] admin_email, or an account with the admin flag."""
    if not user:
        return False
    email = user["email"]
    admin = _admin_email()
    if admin and email == admin:
        return True
    accounts = accounts_table()
    if accounts is None:
        return False
    return _memoized(f"admin:{email}", lambda: bool((accounts.user(email) or {}).get("admin")))


def feedback_backend(llm: Any) -> Any:
    """The LLM for feedback triage: the API backend (tests swap in a scripted one)."""
    from .llm import make_backend

    return make_backend(llm)


def feedback_mailer() -> Any:
    """SES for Alex's feedback emails, from feedback@<the site's domain>."""
    from .signin import Mailer

    sender = env("FEEDBACK_FROM")
    if not sender and (mail_from := env("MAIL_FROM")):
        sender = "feedback@" + mail_from.split("@", 1)[1]
    site = (env("PUBLIC_URL") or "").rstrip("/")
    if not sender:
        return None
    return Mailer(sender, site, env("MAIL_CONFIGURATION_SET"), region=env("REGION"))


def _invoke_triage(feedback_id: str) -> None:
    """Start the FeedbackTriage Lambda on one new item (asynchronously)."""
    name = env("FEEDBACK_FUNCTION")
    if not name:
        return
    import boto3

    boto3.client("lambda", region_name=env("REGION")).invoke(
        FunctionName=name, InvocationType="Event", Payload=json.dumps({"id": feedback_id})
    )


def feedback_service(*, triage: bool = False) -> Any:
    """The feedback service (feedback.py) for this deployment. triage=True: with the
    model and the mail (the FeedbackTriage Lambda)."""
    from .cloud import _store
    from .config import LLMConfig
    from .feedback import FeedbackService

    data = shared()
    llm = LLMConfig.model_validate(data.get("llm", {}))

    def bundled(name: str) -> str | None:
        path = BUNDLE / "courses" / name / COURSE_FILE
        return path.read_text(encoding="utf-8") if path.exists() else None

    def refresh(name: str) -> Config:
        forget(name)
        return course_cfg(name)

    def forget(name: str) -> None:
        for key in (f"course-toml:{name}", f"course-overlay:{name}", f"feedback-notes:{name}"):
            _memo.pop(key, None)

    return FeedbackService(
        accounts=accounts_table(),
        shared=_shared_store(),
        course=refresh,
        bundled=bundled,
        state_store=_store,
        can_edit=lambda email, name: _can_edit({"email": email}, name),
        backend=(lambda: feedback_backend(llm)) if triage else None,
        model=llm.model,
        mailer=feedback_mailer() if triage else None,
        admin_email=_admin_email(),
        public_url=(env("PUBLIC_URL") or "").rstrip("/") or None,
        invoke=None if triage else _invoke_triage,
        changed=forget,
    )


def _user_or_reply(event: dict[str, Any], headers: dict[str, str], given: str, method: str):
    """(who, None) for a signed-in request, else (None, the error reply)."""
    who = _who(event, headers, given)
    if who["user"] is None:
        why = who.get("why")
        if not why or why == "signed out":
            return None, _reply(401, {"error": "sign in first"})
        return None, _reply(403, {"error": why})
    if who.get("via") == "cookie" and method != "GET" and not _same_origin(headers):
        return None, _reply(403, {"error": "wrong origin"})
    return who, None


def _feedback_api(
    method: str, path: str, event: dict[str, Any], headers: dict[str, str], given: str
) -> dict[str, Any]:
    """POST /feedback        {text, chip?, course?, lesson?, position?, page?}: send one
                              (signed in, or with a course's private link for that course)
    GET  /feedback/<id>      the sender's own item: status and what was changed
    """
    from .feedback import FeedbackError

    if accounts_table() is None:
        return _reply(404, {"error": "feedback isn't set up here"})
    m = _FEEDBACK.match(path)
    if not m:
        return _reply(404, {"error": "not found"})
    feedback_id = m.group(1)
    svc = feedback_service()
    if method == "POST" and feedback_id is None:
        try:
            body = _json_body(event)
        except ValueError:
            return _reply(400, {"error": "expected JSON"})
        who = _who(event, headers, given)
        user, link_course = who["user"], None
        if user is None and isinstance(body, dict) and body.get("course") and given:
            from .cloud import _store
            from .config import ConfigError
            from .listened import read_token, token_ok

            name = str(body["course"])
            try:
                cfg = course_cfg(name)
                store = _store(cfg)
                if token_ok(
                    _memoized(f"token:{cfg.storage.url}:{name}", lambda: read_token(cfg, store)),
                    given,
                ):
                    link_course = name
            except ConfigError:
                pass
        if user is None and link_course is None:
            return _reply(401, {"error": "sign in first"})
        if who.get("via") == "cookie" and not _same_origin(headers):
            return _reply(403, {"error": "wrong origin"})
        try:
            item = svc.capture(
                user,
                body,
                link_course=link_course,
                agent=headers.get("user-agent", ""),
                app_version=shell_version(),
            )
        except FeedbackError as e:
            return _reply(e.status, e.body)
        return _reply(200, svc.learner_view(item))
    if method == "GET" and feedback_id:
        who, error = _user_or_reply(event, headers, given, method)
        if error:
            return error
        item = svc.accounts.feedback(feedback_id)
        if item is None or item.get("email") != who["user"]["email"]:
            return _reply(404, {"error": "no such feedback"})
        return _reply(200, svc.learner_view(item))
    return _reply(405, {"error": "method not allowed"})


def _admin_api(
    method: str, path: str, event: dict[str, Any], headers: dict[str, str], given: str
) -> dict[str, Any]:
    """Alex's view of feedback (admin only):
    GET  /admin/api/feedback                 {items, stats, outbox, reactions: {week: [{course,
                                              line}], reactions: [latest]}} (reactions.py)
    GET  /admin/api/feedback/<id>            one item
    POST /admin/api/feedback/<id>/approve    {proposal, mode?: start|hold, note?}
    POST /admin/api/feedback/<id>/reject     {proposal, note?}
    POST /admin/api/feedback/<id>/edit       {proposal, fields: {summary, details, kind, changes}}
    POST /admin/api/feedback/<id>/undo       {proposal?, force?}
    """
    from .feedback import FeedbackError

    who, error = _user_or_reply(event, headers, given, method)
    if error:
        return error
    user = who["user"]
    if not _is_admin(user):
        return _reply(403, {"error": "only the admin can see feedback"})
    if accounts_table() is None:
        return _reply(404, {"error": "feedback isn't set up here"})
    m = _ADMIN_API.match(path)
    if not m:
        return _reply(404, {"error": "not found"})
    feedback_id, action = m.groups()
    svc = feedback_service()
    try:
        if action is None:
            if method != "GET":
                return _reply(405, {"error": "method not allowed"})
            if feedback_id:
                return _reply(200, {"item": svc._load(feedback_id)})
            from .reactions import admin_view

            return _reply(
                200,
                {
                    "items": svc.accounts.feedback_items(),
                    "stats": svc.stats(),
                    "outbox": svc.accounts.outbox(),
                    "reactions": admin_view(svc.accounts.reactions(), svc.now()),
                },
            )
        if method != "POST":
            return _reply(405, {"error": "method not allowed"})
        try:
            body = _json_body(event)
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return _reply(400, {"error": "expected a JSON object"})
        by = user["email"]
        n = body.get("proposal")
        if action == "approve":
            item = svc.approve(
                feedback_id, n, by, str(body.get("mode") or "start"), body.get("note") or ""
            )
        elif action == "reject":
            item = svc.reject(feedback_id, n, by, str(body.get("note") or ""))
        elif action == "edit":
            item = svc.edit(feedback_id, n, by, body.get("fields") or {})
        else:
            item = svc.undo(feedback_id, by, n, force=bool(body.get("force")))
    except FeedbackError as e:
        return _reply(e.status, e.body)
    except ValueError as e:
        return _reply(400, {"error": str(e)})
    log.info("feedback %s: %s by %s", feedback_id, action, user["email"])
    return _reply(200, {"item": item})


# -- the feedback outbox for the Hermes cron on Alex's Mac ------------------------------
#
# A service token, not a sign-in: the cron runs unattended and the admin's SSO session
# lapses daily. The token reads the outbox and acks entries, nothing else: no other
# route accepts it (it isn't a session token), and these two routes accept nothing else.
# The secret holds only its SHA-256 (OUTBOX_TOKEN_SHA256, comma-separated for a
# rotation); the token itself lives in Alex's macOS keychain. Revoke: drop the key from
# the secret (warm containers re-read it within MEMO_SECONDS).

OUTBOX_TOKEN_PREFIX = "cvo_outbox_"
_OUTBOX = re.compile(r"^/admin/feedback/outbox(?:/([0-9a-f-]{20,48})/ack)?/?$")
_CARD = re.compile(r"^t_[0-9a-z]{4,40}$")


def _outbox_token_hashes() -> list[str]:
    raw = os.environ.get("OUTBOX_TOKEN_SHA256", "")
    if arn := env("SECRET_ARN"):
        try:
            import boto3

            secret = boto3.client("secretsmanager").get_secret_value(SecretId=arn)
            raw = json.loads(secret["SecretString"]).get("OUTBOX_TOKEN_SHA256", "")
        except Exception:  # fail closed: no token works until the secret reads again
            log.exception("outbox token: can't read the secret")
            return []
    return [h.strip().lower() for h in str(raw or "").split(",") if len(h.strip()) == 64]


def _outbox_token_ok(given: str) -> bool:
    import hashlib
    import hmac

    if not given.startswith(OUTBOX_TOKEN_PREFIX) or len(given) < len(OUTBOX_TOKEN_PREFIX) + 32:
        return False
    digest = hashlib.sha256(given.encode()).hexdigest()
    hashes = _memoized("outbox-token-hashes", _outbox_token_hashes)
    return any(hmac.compare_digest(digest, h) for h in hashes)


def _outbox_api(method: str, path: str, event: dict[str, Any], given: str) -> dict[str, Any]:
    """The Hermes cron's view of the outbox (the service token only):
    GET  /admin/feedback/outbox[?all=1]     {outbox: [queued entries (every entry with all)]}
    POST /admin/feedback/outbox/<id>/ack    {card: "t_..."}: mark it carded, once
                                            (200 {acked} / {already}; 409 another card)
    """
    import time

    if not _outbox_token_ok(given):
        return _reply(401, {"error": "outbox token required"})
    accounts = accounts_table()
    if accounts is None:
        return _reply(404, {"error": "feedback isn't set up here"})
    m = _OUTBOX.match(path)
    if not m:
        return _reply(404, {"error": "not found"})
    entry_id = m.group(1)
    if entry_id is None:
        if method != "GET":
            return _reply(405, {"error": "method not allowed"})
        every = "all=1" in (event.get("rawQueryString") or "").split("&")
        entries = [e for e in accounts.outbox() if every or e.get("status") == "queued"]
        return _reply(200, {"outbox": entries})
    if method != "POST":
        return _reply(405, {"error": "method not allowed"})
    try:
        body = _json_body(event)
    except ValueError:
        body = None
    card = body.get("card") if isinstance(body, dict) else None
    if not isinstance(card, str) or not _CARD.match(card):
        return _reply(400, {"error": 'expected {"card": "t_..."}'})
    result = accounts.ack_outbox(entry_id, card, int(time.time()))
    if result == "missing":
        return _reply(404, {"error": f"no outbox entry {entry_id}"})
    if result == "conflict":
        entry = accounts.outbox_entry(entry_id) or {}
        return _reply(409, {"error": "already carded", "card": entry.get("card")})
    log.info("outbox %s: carded %s (%s)", entry_id, card, result)
    return _reply(200, {"id": entry_id, "card": card, result: True})


def _feedback_notes(name: str) -> list[dict[str, Any]]:
    """The course page's notes about settings feedback changed (feedback.py)."""
    try:
        store = _shared_store()
        if store is None:
            return []

        def read() -> list[dict[str, Any]]:
            from .feedback import FeedbackService

            svc = FeedbackService(None, store, None, None, None, None)  # type: ignore[arg-type]
            return [{"id": n["id"], "at": n["at"], "text": n["text"]} for n in svc.notes(name)]

        return _memoized(f"feedback-notes:{name}", read)
    except Exception:
        log.exception("reading %s's feedback notes failed", name)
        return []


def feedback_triage(event: dict[str, Any] | None = None, context: Any = None) -> dict[str, Any]:
    """The FeedbackTriage Lambda: {"id": ...} from the Web Lambda for a new item, or {}
    from the schedule (every item still to triage or email, and any language build that
    stalled)."""
    _setup()
    event = event or {}
    svc = feedback_service(triage=True)
    ids = [event["id"]] if event.get("id") else svc.pending()
    done: dict[str, Any] = {}
    for feedback_id in ids:
        try:
            item = svc.process(feedback_id)
            done[feedback_id] = item["status"] if item else "missing"
        except Exception as e:
            log.exception("feedback %s failed", feedback_id)
            done[feedback_id] = f"error: {type(e).__name__}"
    if not event.get("id") and env("LANGBUILD_FUNCTION"):
        try:
            done["langreqs"] = langreq_service().sweep()
        except Exception:
            log.exception("sweeping language builds failed")
    return done


# -- language requests (langreq.py) -------------------------------------------------------

_LANGS = re.compile(
    r"^/langs(?:/request(?:/(\d{8}-[a-z0-9]{8})(?:/file/([a-z0-9.-]{1,40}))?)?)?/?$"
)


def langreq_backend(llm: Any) -> Any:
    """The LLM for drafting packs and the test lesson (tests swap in a scripted one)."""
    from .llm import make_backend

    return make_backend(llm)


def langreq_voices(data: dict[str, Any]) -> Any:
    """Azure and ElevenLabs for the voice gates (tests swap in fakes)."""
    from .langreq import real_voices

    return real_voices(data)


def _invoke_langbuild(request_id: str) -> None:
    """Start (or carry on) a language build in the LangBuild Lambda, asynchronously."""
    name = env("LANGBUILD_FUNCTION") or (
        os.environ.get("AWS_LAMBDA_FUNCTION_NAME") if env("LANGBUILD_SELF") else None
    )
    if not name:
        log.warning("no LangBuild function here; build %s waits", request_id)
        return
    import boto3

    boto3.client("lambda", region_name=env("REGION")).invoke(
        FunctionName=name, InvocationType="Event", Payload=json.dumps({"id": request_id})
    )


def _put_feedback_now(item: dict[str, Any]) -> None:
    """A feedback item for Alex (F1's queue), emailed now rather than at the next sweep."""
    accounts_table().put_feedback(item)
    try:
        _invoke_triage(item["id"])
    except Exception:
        log.exception("starting the email of feedback %s failed; the sweep will", item["id"])


def langreq_service(*, build: bool = False) -> Any:
    """The language requests (langreq.py). build=True: with the model, the voice
    services and the mail (the LangBuild Lambda)."""
    from .config import LLMConfig
    from .langreq import LanguageRequests

    data = shared()
    llm = LLMConfig.model_validate(data.get("llm", {}))
    return LanguageRequests(
        accounts=accounts_table(),
        store=_shared_store(),
        shared=data,
        backend=(lambda: langreq_backend(llm)) if build else None,
        model=llm.model,
        voices=langreq_voices(data) if build else None,
        spend_ok=_account_verdict,
        start_build=_invoke_langbuild,
        put_feedback=_put_feedback_now,
        mailer=feedback_mailer() if build else None,
        admin_email=_admin_email(),
        public_url=(env("PUBLIC_URL") or "").rstrip("/") or None,
    )


def _langs_api(
    method: str, path: str, event: dict[str, Any], headers: dict[str, str], given: str
) -> dict[str, Any]:
    """GET  /langs                          {catalog, requests, limits}: the request form
    POST /langs/request                  {name, dialect}: ask for a language
    GET  /langs/request/<id>             the request: status, stage, message
    GET  /langs/request/<id>/file/<f>    lesson.mp3, lesson.pdf, transcript.txt,
                                          report.json, pack.json, syllabus.yaml,
                                          voice-<n>.mp3 (the requester's, or the admin)
    """
    from .langreq import LangRequestError

    who, error = _user_or_reply(event, headers, given, method)
    if error:
        return error
    if accounts_table() is None:
        return _reply(404, {"error": "accounts aren't set up here"})
    m = _LANGS.match(path)
    if not m:
        return _reply(404, {"error": "not found"})
    request_id, fname = m.groups()
    user = who["user"]
    svc = langreq_service()
    try:
        if path.rstrip("/") == "/langs":
            if method != "GET":
                return _reply(405, {"error": "method not allowed"})
            out = svc.overview(user)
        elif request_id is None:
            if method != "POST":
                return _reply(405, {"error": "method not allowed"})
            try:
                body = _json_body(event)
            except ValueError:
                return _reply(400, {"error": "expected JSON"})
            out = svc.request(user, body)
        elif method != "GET":
            return _reply(405, {"error": "method not allowed"})
        elif fname:
            data, ctype = svc.file(user, request_id, fname)
            if ctype == "redirect":
                reply = _reply(302, "", "text/plain; charset=utf-8")
                reply["headers"]["location"] = data
                return reply
            return _reply(200, data, ctype, "private, max-age=300")
        else:
            out = svc.view(user, request_id)
    except LangRequestError as e:
        return _reply(e.status, e.body)
    reply = _reply(200, out)
    if who.get("cookie"):
        reply["cookies"] = [who["cookie"]]
    return reply


def lang_build(event: dict[str, Any] | None = None, context: Any = None) -> dict[str, Any]:
    """The LangBuild Lambda: {"id": ...} runs (or carries on) one language build."""
    _setup()
    event = event or {}
    if not event.get("id"):
        return {"error": "no id"}

    def remaining() -> float:
        if context is None:
            return 900.0
        return context.get_remaining_time_in_millis() / 1000 - 20

    svc = langreq_service(build=True)
    return {"id": event["id"], "status": svc.run(event["id"], remaining)}


def _via_cdn(headers: dict[str, str]) -> bool:
    import hmac

    secret = env("ORIGIN_SECRET")
    return bool(secret) and hmac.compare_digest(
        headers.get(ORIGIN_HEADER, "").encode(), (secret or "").encode()
    )


def _off_site(
    method: str, path: str, event: dict[str, Any], headers: dict[str, str]
) -> dict[str, Any] | None:
    """With the site on (ORIGIN_SECRET and ENFORCE_ORIGIN, docs/DOMAIN.md), a request
    that didn't come through CloudFront (no matching x-corvo-origin header) is sent to
    the same path on PUBLIC_URL (GET/HEAD) or refused; None lets it through."""
    import hmac

    secret, public = env("ORIGIN_SECRET"), (env("PUBLIC_URL") or "").rstrip("/")
    if not (secret and env("ENFORCE_ORIGIN")):
        return None
    if hmac.compare_digest(headers.get(ORIGIN_HEADER, "").encode(), secret.encode()):
        return None
    if method in ("GET", "HEAD") and public:
        query = event.get("rawQueryString") or ""
        # The path is our own (rawPath starts with "/"), so this stays on the site.
        reply = _reply(308, "", "text/plain; charset=utf-8")
        reply["headers"]["location"] = public + path + (f"?{query}" if query else "")
        return reply
    return _reply(403, {"error": f"use {public or 'the site'}"})


# -- Corvo Reader, the Chrome extension (reader.py, docs/READER.md) ---------------------------

_reader: Any = None


def reader_backend(llm: Any) -> Any:
    """The LLM for the reader: the API backend (tests swap in a scripted one)."""
    from .llm import make_backend

    return make_backend(llm)


def _reader_settings() -> Any:
    from .config import ReaderConfig

    return ReaderConfig.model_validate(shared().get("reader", {}))


def _reader_verdict(cfg: Any) -> Any:
    """The course's spend verdict, read at most once a minute per container."""
    guard = _memoized("reader-spend", spend_guard)
    return guard.check(cfg.course) if guard is not None and cfg.course else None


def _polly_mp3(text: str, voice: str, lang: str) -> bytes:
    import boto3

    from .config import TTSConfig

    tts = TTSConfig.model_validate(shared().get("tts", {}))
    polly = boto3.client("polly", region_name=tts.polly_region)
    try:
        r = polly.synthesize_speech(
            Text=text, VoiceId=voice, OutputFormat="mp3", Engine=tts.polly_engine
        )
    except Exception:  # a voice without the generative engine
        r = polly.synthesize_speech(Text=text, VoiceId=voice, OutputFormat="mp3", Engine="neural")
    return r["AudioStream"].read()


def _put_card_media(cfg: Any, name: str, data: bytes) -> str | None:
    """A reader card's clip next to the lessons' clips (<feed>/media/), so the review page
    plays it the same way. Returns the media base URL."""
    import boto3

    from .cards import MEDIA_DIR, media_base

    bucket = cfg.feed.bucket or env("FEED_BUCKET")
    if not bucket or not cfg.feed.prefix:
        return None
    boto3.client("s3", region_name=cfg.feed.region or env("REGION")).put_object(
        Bucket=bucket,
        Key=f"{cfg.feed.prefix.strip('/')}/{MEDIA_DIR}/{name}",
        Body=data,
        ContentType="audio/mpeg",
    )
    return media_base(cfg.feed)


def reader_service() -> Any:
    """The reader service for this deployment (one per container: it keeps the lexicons)."""
    global _reader
    if _reader is None:
        from .cloud import _store
        from .config import LLMConfig
        from .reader import ReaderService

        llm = LLMConfig.model_validate(shared().get("llm", {}))
        _reader = ReaderService(
            settings=_reader_settings(),
            course_cfg=course_cfg,
            store_of=_store,
            backend=lambda: reader_backend(llm),
            spend_ok=_reader_verdict,
            synth=_polly_mp3,
            put_media=_put_card_media,
        )
    return _reader


def _reader_user(given: str) -> dict[str, Any] | None:
    """The account behind a reader token (cr1.), or None."""
    from .reader import read_token, token_user

    claims = read_token(env("SESSION_KEY") or "", given)
    accounts = accounts_table()
    if claims is None or accounts is None:
        return None
    email = claims["e"]
    user = _memoized(f"reader-user:{email}", lambda: accounts.user(email))
    if not token_user(claims, user):
        return None
    from .accounts import HIDDEN

    return {
        "email": email,
        "courses": list(user.get("courses", [])),
        "hidden": user.get(HIDDEN, []),
    }


def _reader_api(
    method: str, path: str, event: dict[str, Any], headers: dict[str, str], given: str
) -> dict[str, Any]:
    """/reader/*: the Chrome extension's API (reader.py has the list). Everything but the
    connect page and /reader/token takes a reader token (Authorization: Bearer cr1...)."""
    from urllib.parse import parse_qs

    from .reader import CONNECT_JS, CONNECT_PAGE, ReaderError, make_token

    settings = _reader_settings()
    if not settings.enabled:
        return _reply(404, {"error": "not found"})
    action = path.removeprefix("/reader").strip("/")
    if action == "connect" and method == "GET":
        return _reply(200, CONNECT_PAGE, "text/html; charset=utf-8", "no-cache")
    if action == "connect.js" and method == "GET":
        return _reply(200, CONNECT_JS, "text/javascript; charset=utf-8", "no-cache")
    if action == "token":
        if method != "POST":
            return _reply(405, {"error": "method not allowed"})
        who = _who(event, headers, given)
        if who["user"] is None:
            return _reply(401, {"error": "sign in first"})
        if who.get("via") != "cookie" or not _same_origin(headers):
            return _reply(403, {"error": "connect from the Corvo site"})
        key = env("SESSION_KEY") or ""
        if not key:
            return _reply(503, {"error": "sign-in isn't set up here"})
        user = who["user"]
        log.info("reader: token issued to %s", user["email"])
        return _reply(
            200,
            {
                "token": make_token(key, user["email"], settings.token_days),
                "email": user["email"],
                "courses": user["courses"],
                "days": settings.token_days,
            },
        )
    user = _reader_user(given)
    if user is None:
        return _reply(401, {"error": "connect the extension again (heycorvo.com/reader/connect)"})
    svc = reader_service()
    query = parse_qs(event.get("rawQueryString") or "")
    try:
        if method == "GET":
            if action == "courses":
                return _reply(200, {"email": user["email"], "courses": user["courses"]})
            if action == "lexicon":
                cfg, store = svc.course(user, (query.get("course") or [""])[0])
                return _api_get(headers, svc.lexicon(cfg, store))
            if action == "audio":
                data = svc.audio(
                    user, (query.get("course") or [""])[0], (query.get("text") or [""])[0]
                )
                return _reply(200, data, "audio/mpeg", "private, max-age=86400")
            return _reply(404, {"error": "not found"})
        if method != "POST":
            return _reply(405, {"error": "method not allowed"})
        try:
            body = _json_body(event)
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return _reply(400, {"error": "expected a JSON object"})
        handlers = {
            "translate": svc.translate,
            "lookup": svc.lookup,
            "events": svc.events,
            "card": svc.add_card,
            "known": svc.known,
        }
        if action not in handlers:
            return _reply(404, {"error": "not found"})
        return _reply(200, handlers[action](user, body))
    except ReaderError as e:
        return _reply(e.status, e.body)


MIC_TEST = WEB / "mic-test.html"


def _mic_test(
    method: str, path: str, event: dict[str, Any], headers: dict[str, str], given: str
) -> dict[str, Any]:
    """GET /labs/mic-test: does web capture survive a locked screen? (a page on its own,
    data/web/mic-test.html). POST /labs/mic-test/result: a signed-in account's result,
    kept in storage (labs/mic-test/<time>.json) for Alex."""
    if path.rstrip("/") == "/labs/mic-test":
        if method != "GET":
            return _reply(405, {"error": "method not allowed"})
        html = MIC_TEST.read_text(encoding="utf-8")
        return _validated(headers, 200, html, "text/html; charset=utf-8", "no-cache")
    if method != "POST":
        return _reply(405, {"error": "method not allowed"})
    who = _who(event, headers, given)
    user = who["user"]
    if user is None:
        return _reply(401, {"error": "sign in first (or use Copy)"})
    if who.get("via") == "cookie" and not _same_origin(headers):
        return _reply(403, {"error": "wrong origin"})
    raw = event.get("body") or ""
    if len(raw) > 32_000:
        return _reply(413, {"error": "too big"})
    try:
        result = _json_body(event)
        if not isinstance(result, dict):
            raise ValueError
    except ValueError:
        return _reply(400, {"error": "expected a JSON object"})
    store = _shared_store()
    if store is None:
        return _reply(503, {"error": "no storage here"})
    import secrets

    at = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    doc = {"at": at, "email": user["email"], "result": result}
    store.put(f"labs/mic-test/{at}-{secrets.token_hex(2)}.json",
              json.dumps(doc, ensure_ascii=False, indent=1).encode())  # fmt: skip
    log.info("mic test result from %s: %s", user["email"], str(result.get("verdict"))[:200])
    return _reply(200, {"saved": True})


def _can_edit(user: dict[str, Any] | None, name: str) -> bool:
    """Course settings: the course's owner, or the admin (accounts' admin flag or
    [accounts] admin_email). Courses with no recorded owner are the admin's."""
    if not user:
        return False
    from .config import AccountsConfig
    from .spend import owners_or_default

    admin = AccountsConfig.model_validate(shared().get("accounts", {})).admin_email
    email = user["email"]
    if admin and email == admin:
        return True
    accounts = accounts_table()
    if accounts is None:
        return False

    def check() -> bool:
        if (accounts.user(email) or {}).get("admin"):
            return True
        return owners_or_default(accounts.owners(), [name], admin).get(name) == email

    return _memoized(f"can-edit:{email}:{name}", check)


def _settings_api(
    method: str, name: str, cfg: Any, event: dict[str, Any], user: dict[str, Any] | None
) -> dict[str, Any]:
    """GET/POST /courses/<course>/settings (course_settings.py)."""
    from . import course_settings as cs

    editable = _can_edit(user, name)
    shared_store = _shared_store()
    if method == "GET":
        from .cloud import _store

        body = cs.view(cfg, state_store=_store(cfg), shared=shared_store, editable=editable)
        body["hidden"] = name in (user or {}).get("hidden", [])
        body["can_delete"] = _can_delete(user, name)
        return _reply(200, body)
    if not editable:
        return _reply(403, {"error": "only the course's owner can change its settings"})
    if shared_store is None:
        return _reply(503, {"error": "no storage here"})
    try:
        s = cs.parse(_json_body(event), cfg.lang)
    except (ValueError, TypeError) as e:
        return _reply(400, {"error": f"those settings aren't valid: {e}"})
    bundled = BUNDLE / "courses" / name / COURSE_FILE
    try:
        out = cs.save(
            cfg,
            s,
            shared=shared_store,
            bundled_text=bundled.read_text(encoding="utf-8") if bundled.exists() else None,
        )
    except ValueError as e:
        return _reply(400, {"error": f"those settings aren't valid: {e}"})
    # This container sees the save at once; others within MEMO_SECONDS.
    _memo.pop(f"course-toml:{name}", None)
    _memo.pop(f"course-overlay:{name}", None)
    _memo.pop(f"status:{cfg.storage.url}:{name}", None)
    log.info("%s: settings saved by %s", name, user["email"] if user else "?")
    return _reply(200, out)


# Course actions that read who's asking even with the course's private link, and the
# ones that need a signed-in account that has the course in its list.
USER_ACTIONS = (
    "settings", "hide", "delete", "replace", "reactions", "weights", "extra", "recordings",
)  # fmt: skip
SIGNED_IN_ACTIONS = ("hide", "delete", "reactions")


def _recordings_on(user: dict[str, Any] | None, name: str) -> bool:
    """The speaking pilot (recordings.py): the account's `recordings` flag, on a course it
    may edit (its owner, or the admin)."""
    return bool(user and user.get("recordings")) and _can_edit(user, name)


def recording_presigner(cfg: Any) -> Any:
    """Signed PUTs into the course's storage bucket (tests swap this)."""
    from .recordings import s3_presigner

    url = cfg.storage.url or ""
    if not url.startswith("s3://"):
        raise RuntimeError("recordings need S3 storage")
    bucket, _, prefix = url.removeprefix("s3://").partition("/")
    return s3_presigner(bucket, prefix, env("REGION") or cfg.storage.region)


def _recordings_api(
    method: str, name: str, cfg: Any, store: Any, event: dict[str, Any], user: dict[str, Any] | None
) -> dict[str, Any]:
    """GET  /courses/<c>/recordings[?lesson=<id>]  every recording's summary and the
                                                 production view; with a lesson, its
                                                 records in full (reports included)
    POST /courses/<c>/recordings {"action": "start", "lesson", "filename", "size"}:
                                 a record and a signed PUT for the file
    POST /courses/<c>/recordings {"action": "uploaded", "lesson", "id"}: queue it
    The speaking pilot (recordings.py): the owner or admin, with the account's flag."""
    from . import recordings as rc

    if not _recordings_on(user, name):
        return _reply(403, {"error": "recordings aren't on for this account"})
    assert user is not None
    if method == "GET":
        from urllib.parse import parse_qs

        from .manifest import LESSON_ID

        query = parse_qs(event.get("rawQueryString") or "")
        lesson = (query.get("lesson") or [""])[0].strip()
        if lesson:
            if not LESSON_ID.match(lesson):
                return _reply(400, {"error": "lesson: an id like es-0012"})
            rows = rc.read_index(cfg, store).get(lesson, [])
            full = []
            for row in rows[:10]:
                rec = rc.read_record(cfg, store, lesson, row["id"])
                if rec:
                    full.append(rc.page_view(rec))
            return _reply(200, {"lesson": lesson, "recordings": full})
        prod = rc._read_json(store, rc.production_key(cfg), {})
        return _reply(
            200,
            {"recordings": rc.read_index(cfg, store), "view": prod.get("view"),
             "items": len(prod.get("items") or {}), "updated_at": prod.get("updated_at")},
        )  # fmt: skip
    if method != "POST":
        return _reply(405, {"error": "method not allowed"})
    try:
        body = _json_body(event)
        action, lesson = str(body.get("action", "")), str(body.get("lesson", ""))
    except (ValueError, AttributeError):
        return _reply(400, {"error": "expected JSON"})
    try:
        if action == "start":
            from .listened import read_index

            published = {x["id"] for x in read_index(cfg, store)["lessons"]}
            size = body.get("size")
            out = rc.start_upload(
                cfg, store, lesson, str(body.get("filename", "")),
                int(size) if isinstance(size, int | float) else -1, user["email"],
                recording_presigner(cfg), published,
            )  # fmt: skip
            log.info(
                "%s: recording of %s started by %s (%s)", name, lesson, user["email"], out["id"]
            )
            return _reply(200, out)
        if action == "uploaded":
            rec = rc.finish_upload(cfg, store, lesson, str(body.get("id", "")))
            if rec["status"] == rc.QUEUED:
                import boto3

                boto3.client("sqs").send_message(
                    QueueUrl=_required("QUEUE_URL"),
                    MessageBody=json.dumps({"course": name, "recording": {"lesson": lesson,
                                                                          "id": rec["id"]}}),
                    MessageGroupId=name,  # after (never during) the course's other runs
                    MessageDeduplicationId=f"{name}-recording-{rec['id']}"[:128],
                )  # fmt: skip
                log.info("%s: recording %s/%s queued", name, lesson, rec["id"])
            return _reply(202, {"recording": rc.summary(rec)})
    except rc.RecordingError as e:
        return _reply(e.status, {"error": str(e)})
    return _reply(400, {"error": 'action: "start" or "uploaded"'})


def _lesson_voices(cfg: Any, store: Any, lesson: str) -> dict[str, str]:
    """{role: provider:voice} of a published lesson (its meta.json), {} if none."""
    raw = store.get(cfg.storage_key("out", lesson, "meta.json"))
    try:
        return dict(json.loads(raw).get("voices") or {}) if raw else {}
    except ValueError:
        return {}


def reaction_service() -> Any:
    """The reactions service (reactions.py) for this deployment."""
    from .cloud import _store
    from .reactions import ReactionService

    def voices(name: str, lesson: str) -> dict[str, str]:
        cfg = course_cfg(name)
        return _lesson_voices(cfg, _store(cfg), lesson)

    return ReactionService(
        accounts=accounts_table(),
        shared=_shared_store(),
        lesson_voices=voices,
        feedback=feedback_service(),
    )


def _reactions_api(
    method: str,
    name: str,
    cfg: Any,
    store: Any,
    event: dict[str, Any],
    headers: dict[str, str],
    user: dict[str, Any],
) -> dict[str, Any]:
    """GET  /courses/<c>/reactions[?lesson=<id>]  {reactions: {lesson: {target: {value,
                                                  text?}}}, prompt: the end-of-lesson
                                                  prompt is on for this account; with a
                                                  lesson, its voices: [{ref, name, role}]}
    POST /courses/<c>/reactions  {lesson, target, value: up|down|null, text?, position?,
                                  version?}: save one (reactions.py)"""
    from .reactions import ReactionError, voice_name

    if accounts_table() is None:
        return _reply(404, {"error": "reactions aren't set up here"})
    svc = reaction_service()
    if method == "GET":
        body: dict[str, Any] = {
            "reactions": svc.mine(user, name),
            "prompt": bool(user.get("lesson_prompt")),
        }
        from urllib.parse import parse_qs

        query = parse_qs(event.get("rawQueryString") or "")
        lesson = (query.get("lesson") or [""])[0].strip()
        if lesson:
            from .manifest import LESSON_ID

            if not LESSON_ID.match(lesson):
                return _reply(400, {"error": "lesson: an id like es-0012"})
            seen: dict[str, dict[str, str]] = {}
            for role, ref in _lesson_voices(cfg, store, lesson).items():
                if ref not in seen:
                    seen[ref] = {"ref": ref, "name": voice_name(ref), "role": role}
            body["lesson"] = lesson
            body["voices"] = list(seen.values())
        return _reply(200, body)
    if method != "POST":
        return _reply(405, {"error": "method not allowed"})
    try:
        payload = _json_body(event)
    except ValueError:
        return _reply(400, {"error": "expected JSON"})
    try:
        saved = svc.save(
            user, name, payload, agent=headers.get("user-agent", ""), app_version=shell_version()
        )
    except ReactionError as e:
        return _reply(e.status, e.body)
    return _reply(200, {"reaction": saved})


def _weights_api(name: str, cfg: Any, user: dict[str, Any] | None) -> dict[str, Any]:
    """POST /courses/<c>/weights: reset the course's voice casting weights to neutral
    (the owner or the admin); returns the settings page's weights."""
    from .course_settings import _voice_weights

    if not _can_edit(user, name):
        return _reply(403, {"error": "only the course's owner can change its settings"})
    if accounts_table() is None:
        return _reply(404, {"error": "reactions aren't set up here"})
    reaction_service().reset_weights(name)
    log.info("%s: voice weights reset by %s", name, (user or {}).get("email", "?"))
    return _reply(200, {"voice_weights": _voice_weights(cfg, _shared_store())})


def _extra_api(name: str, cfg: Any, store: Any, user: dict[str, Any] | None) -> dict[str, Any]:
    """POST /courses/<course>/extra: queue one extra (extras.py) now; the course's owner
    or the admin, at most `[extras] daily_on_demand` a UTC day. Returns the button's
    new state ("extras")."""
    from .extras import ExtraRefused, button_view, request, write_last

    if not _can_edit(user, name):
        return _reply(403, {"error": "only the course's owner can ask for extras"})
    from .cloud import CAPPED, read_status

    if read_status(cfg, store).get("status") == CAPPED:  # the worker checks again
        return _reply(402, {"error": "New lessons are paused for the rest of the month."})
    try:
        req = request(cfg, store, (user or {}).get("email", "?"))
    except ExtraRefused as e:
        return _reply(e.status, {"error": str(e), "extras": button_view(cfg, store)})
    import boto3

    boto3.client("sqs").send_message(
        QueueUrl=_required("QUEUE_URL"),
        MessageBody=json.dumps({"course": name, "extra": "on_demand"}),
        MessageGroupId=name,  # after (never during) the course's other runs
        MessageDeduplicationId=f"{name}-extra-{req['at']}"[:128],
    )
    write_last(cfg, store, "queued", by=req["by"])
    log.info("%s: extra asked for by %s", name, req["by"])
    return _reply(202, {"queued": True, "extras": button_view(cfg, store)})


def _replace_api(
    name: str, cfg: Any, store: Any, event: dict[str, Any], user: dict[str, Any] | None
) -> dict[str, Any]:
    """POST /courses/<course>/replace {"lesson": "es-0023"}: queue a new version of a
    published lesson (replace.py); the course's owner or the admin only."""
    from .replace import ReplaceRefused, request

    if not _can_edit(user, name):
        return _reply(403, {"error": "only the course's owner can replace its lessons"})
    try:
        lesson = str(_json_body(event)["lesson"])
    except (ValueError, KeyError, TypeError):
        return _reply(400, {"error": 'body must be {"lesson": "<id>"}'})
    from .cloud import CAPPED, read_status

    if read_status(cfg, store).get("status") == CAPPED:  # the worker checks again
        return _reply(402, {"error": "New lessons are paused for the rest of the month."})
    try:
        current = request(cfg, store, lesson, (user or {}).get("email", "?"))
    except ReplaceRefused as e:
        return _reply(e.status, {"error": str(e)})
    import boto3

    boto3.client("sqs").send_message(
        QueueUrl=_required("QUEUE_URL"),
        MessageBody=json.dumps({"course": name, "replace": lesson}),
        MessageGroupId=name,  # after (never during) the course's other runs
        MessageDeduplicationId=f"{name}-replace-{lesson}-{current['at']}"[:128],
    )
    log.info("%s: new version of %s asked for by %s", name, lesson, current.get("by"))
    return _reply(202, {"replace": current})


def _app_made(name: str) -> bool:
    """Made in the app (its course.toml is in storage): the only courses the app deletes.
    The bundled ones (Alex's, in the image) go by a repo change."""
    accounts = accounts_table()
    if accounts is None:
        return False
    items = _memoized("course-items", accounts.course_items)
    return any(i["course"] == name and i.get("source") == "app" for i in items)


def _can_delete(user: dict[str, Any] | None, name: str) -> bool:
    """Delete a course for good: one made in the app, by its owner or the admin."""
    return bool(user) and _app_made(name) and _can_edit(user, name)


def _hide_api(name: str, event: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """POST /courses/<course>/hide {"hidden": true|false}: this account's list only.
    When every account that has the course hides it, the schedule makes no new lessons
    for it (dispatch); showing it again picks them up."""
    try:
        hidden = _json_body(event).get("hidden", True)
        if not isinstance(hidden, bool):
            raise TypeError("hidden must be true or false")
    except (ValueError, TypeError, AttributeError) as e:
        return _reply(400, {"error": f'body must be {{"hidden": true}}: {e}'})
    accounts = accounts_table()
    if accounts is None:
        return _reply(503, {"error": "no accounts here"})
    try:
        now = accounts.set_hidden(user["email"], name, hidden)
    except ValueError as e:
        return _reply(403, {"error": str(e)})
    log.info("%s: %s by %s", name, "hidden" if hidden else "shown", user["email"])
    return _reply(200, {"course": name, "hidden": hidden, "hidden_courses": now})


def _delete_api(name: str, cfg: Any, event: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """POST /courses/<course>/delete {"confirm": "<course>"}: delete an app-made course
    for good (cloud.delete_app_course), for everyone who has it."""
    from .cloud import app_course_files, delete_app_course

    try:
        confirm = _json_body(event).get("confirm")
    except (ValueError, AttributeError):
        confirm = None
    if confirm != name:
        return _reply(400, {"error": f'body must be {{"confirm": "{name}"}}'})
    _memo.pop("course-items", None)
    if not _can_delete(user, name):
        why = (
            "only a course made in the app can be deleted here"
            if not _app_made(name)
            else "only the course's owner can delete it"
        )
        return _reply(403, {"error": why})
    accounts, store = accounts_table(), _shared_store()
    if accounts is None or store is None:
        return _reply(503, {"error": "no storage here"})
    bucket = env("FEED_BUCKET") or (cfg.storage.url or "").removeprefix("s3://").split("/")[0]
    files = app_course_files(store, name, bucket, env("REGION") or cfg.storage.region)
    delete_app_course(store, accounts, name, files)
    for key in (
        "course-items",
        f"course-toml:{name}",
        f"course-overlay:{name}",
        f"status:{cfg.storage.url}:{name}",
        f"token:{cfg.storage.url}:{name}",
    ):
        _memo.pop(key, None)
    for key in [k for k in _memo if k.startswith("can-edit:") and k.endswith(f":{name}")]:
        _memo.pop(key, None)
    _app_course(name)  # drops this container's copy of its course.toml
    log.warning(
        "%s deleted by %s: %d file(s), %d feed file(s)",
        name,
        user["email"],
        len(files.keys),
        len(files.feed_keys),
    )
    return _reply(200, {"course": name, "deleted": True})


def api(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    """The course page and its API, behind a Lambda function URL (payload format 2.0).

    GET  /                              the page: sign in, then the list of your courses
    GET  /c/<course>                    the page for one course (sign-in or #t=<token>)
    GET  /join/<invite code>            the page, signing up with an invite
    GET  /auth/link?t=<token>           the page, which signs in with the emailed link
    POST /auth/start|link|verify|signout   email sign-in (signin.py)
    GET  /me                            {"email", "courses": [{"course", "title"}],
                                         "can_create", "can_start", "intake"}
    GET  /new                           the page, setting up a course (the intake)
    /intake...                          the in-app intake (_intake_api, intake/web.py)
    /langs...                           language requests (_langs_api, langreq.py)
    /admin/feedback/outbox...           the Hermes cron's outbox read + ack, with the outbox
                                         service token only (_outbox_api)
    GET  /courses/<course>/lessons      {"course", "title", "feed", "lessons", "can_edit"}:
                                         published lessons, newest first, with heard flags,
                                         from the course index (listened.py)
    GET  /c/<course>/settings           the page: the course's settings
    GET  /courses/<course>/settings     the settings as the form shows them (course_settings)
    POST /courses/<course>/settings     {lesson, schedule, review, start?, topics?}: save
                                         (the owner or the admin only); from the next lesson
    POST /courses/<course>/hide         {"hidden": true|false}: off (or back on) this
                                         account's list; /me marks it "hidden"
    POST /courses/<course>/delete       {"confirm": "<course>"}: an app-made course, for
                                         good (its owner or the admin; /me "can_delete")
    POST /courses/<course>/heard        {"lesson": "es-0012", "heard": true}
    GET  /courses/<course>/positions    {"positions": {lesson: {pos, dur, played, at}}}:
                                         where the in-app player is in each lesson
    POST /courses/<course>/positions    {"positions": {lesson: {...}}}: merge (positions.py)
    POST /courses/<course>/replace      {"lesson": "es-0023"}: queue a new version of it
                                         (replace.py; the owner or the admin only); GET
                                         .../lessons then says how it's going ("replace")
    GET  /courses/<course>/reactions    this account's 👍/👎 and whether the end-of-lesson
                                         prompt is on; ?lesson=<id> adds its voices
    POST /courses/<course>/reactions    {lesson, target, value, text?, position?}: one
                                         tap (reactions.py; signed in)
    POST /courses/<course>/weights      reset the voice casting weights (owner or admin)
    GET  /courses/<course>/review       flashcards and their FSRS state (reviews.review_view)
    POST /courses/<course>/reviews      {"reviews": [{"id", "card", "grade", "at",
                                         "elapsed_ms", "client"}]}: adds them to the log
                                         (each id once), returns the cards' new state;
                                         undo and retire lines too (reviews.py)
    GET  /app.js, /sw.js, ...           the app shell (STATIC, from data/web)

    GETs carry an ETag and answer a matching If-None-Match with 304. API calls carry
    the session cookie, or an Authorization header with a session's bearer token (the
    home-screen app), or the course's own token from a private link (listened.py).
    """
    from .cloud import _store
    from .config import ConfigError
    from .listened import app_title, read_token, token_ok

    _setup()
    http = event.get("requestContext", {}).get("http", {})
    method = http.get("method", "GET")
    path = event.get("rawPath") or http.get("path") or "/"
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    if (moved := _off_site(method, path, event, headers)) is not None:
        return moved
    given = headers.get("authorization", "").removeprefix("Bearer ").strip()

    if path == "/" and method == "GET":
        return _page(headers)
    if path in STATIC and method == "GET":
        return _static(headers, path)
    if method == "GET" and (path in ("/auth/link", "/new") or _JOIN.match(path)):
        return _page(headers)
    if path.startswith("/auth/"):
        return _auth_api(
            method, path.removeprefix("/auth/").rstrip("/"), event, headers, _via_cdn(headers)
        )
    if path.rstrip("/") == "/intake" or path.startswith("/intake/"):
        return _intake_api(method, path, event, headers, given)
    if path.rstrip("/") == "/langs" or path.startswith("/langs/"):
        return _langs_api(method, path, event, headers, given)
    if path.rstrip("/") == "/feedback" or path.startswith("/feedback/"):
        return _feedback_api(method, path, event, headers, given)
    if path.rstrip("/") == "/admin/feedback/outbox" or path.startswith("/admin/feedback/outbox/"):
        return _outbox_api(method, path, event, given)
    if method == "GET" and _ADMIN_PAGE.match(path):
        return _page(headers)  # admin.js asks /admin/api/feedback, which checks the admin
    if path.startswith("/admin/api/"):
        return _admin_api(method, path, event, headers, given)
    if path == "/reader" or path.startswith("/reader/"):
        return _reader_api(method, path, event, headers, given)
    if path.rstrip("/") == "/labs/mic-test" or path == "/labs/mic-test/result":
        return _mic_test(method, path, event, headers, given)
    if path.rstrip("/") in ("/me", "/courses"):
        who = _who(event, headers, given)
        user = who["user"]
        if user is None:
            why = who.get("why")
            if not why or why == "signed out":
                return _reply(401, {"error": "sign in first"})
            return _reply(403, {"error": why})
        if who.get("via") == "cookie" and method != "GET" and not _same_origin(headers):
            return _reply(403, {"error": "wrong origin"})
        if path.rstrip("/") == "/courses":
            if method != "POST":
                return _reply(405, {"error": "method not allowed"})
            # Courses are made by the in-app intake: POST /intake, then .../accept.
            return _reply(404, {"error": "set up a course with POST /intake"})
        if method != "GET":
            return _reply(405, {"error": "method not allowed"})
        courses = []
        hidden = set(user.get("hidden", []))
        for name in user["courses"]:
            try:
                title = app_title(course_cfg(name))
            except ConfigError:
                continue  # in the map but not deployed (yet)
            courses.append(
                {
                    "course": name,
                    "title": title,
                    "settings": _can_edit(user, name),
                    "hidden": name in hidden,
                    "can_delete": _can_delete(user, name),
                }
            )
        me: dict[str, Any] = {
            "email": user["email"],
            "courses": courses,
            "can_create": bool(user.get("can_create")),
            "via": who.get("via"),
        }
        if _is_admin(user):
            me["admin"] = True  # the page offers the feedback inbox
        if user.get("can_create"):
            try:
                acc = accounts_table()
                me["can_start"] = intake_service().can_start(user)
                me["intake"] = acc.active_intake(user["email"]) if acc else None
            except Exception:
                log.exception("reading intake state for /me failed")
        reply = _api_get(headers, me)
        if who.get("cookie"):
            reply["cookies"] = [who["cookie"]]
        return reply

    match = _PATH.match(path)
    if not match:
        return _reply(404, {"error": "not found"})
    name, action = match.group(1), (match.group(2) or "").lstrip("/")
    if path.startswith("/c/") and method == "GET" and action in ("", "settings"):
        return _page(headers)
    try:
        cfg = course_cfg(name)
    except ConfigError:
        return _reply(404, {"error": "not found"})
    store = _store(cfg)
    link_ok = bool(given) and token_ok(
        _memoized(f"token:{cfg.storage.url}:{name}", lambda: read_token(cfg, store)), given
    )
    user = None
    if not link_ok or action in USER_ACTIONS:
        who = _who(event, headers, given)
        user = who["user"]
        if user is None and (not link_ok or action in SIGNED_IN_ACTIONS):
            why = who.get("why")
            if not why or why == "signed out":
                return _reply(401, {"error": "bad or missing token"})
            return _reply(403, {"error": why})
        if (
            user is not None
            and name not in user["courses"]
            and (not link_ok or action in SIGNED_IN_ACTIONS)
        ):
            return _reply(403, {"error": f"{user['email']} can't open {name}"})
        if who.get("via") == "cookie" and method != "GET" and not _same_origin(headers):
            return _reply(403, {"error": "wrong origin"})

    if action == "settings" and method in ("GET", "POST"):
        return _settings_api(method, name, cfg, event, user)
    if action == "recordings":
        return _recordings_api(method, name, cfg, store, event, user)
    if action == "reactions" and user is not None:
        return _reactions_api(method, name, cfg, store, event, headers, user)
    if action == "weights" and method == "POST":
        return _weights_api(name, cfg, user)
    if action in SIGNED_IN_ACTIONS and user is not None and method == "POST":
        if action == "hide":
            return _hide_api(name, event, user)
        return _delete_api(name, cfg, event, user)
    if method == "GET" and action == "lessons":
        from .cloud import CAPPED, CAPPED_NOTE, read_status
        from .listened import page_lessons, read_index

        index = read_index(cfg, store)
        body = page_lessons(cfg, index)
        status = _memoized(f"status:{cfg.storage.url}:{name}", lambda: read_status(cfg, store))
        if status.get("status") == CAPPED:
            body["notice"] = CAPPED_NOTE
        body["can_edit"] = _can_edit(user, name) if user else False
        if body["can_edit"]:
            from .extras import button_view

            try:  # the "Make an extra" button (extras.py)
                body["extras"] = button_view(cfg, store)
            except Exception:
                log.exception("%s: reading the extras' state failed", name)
        body["feedback_notes"] = _feedback_notes(name)
        if user is not None and body["can_edit"] and user.get("recordings"):
            from .recordings import read_index as recordings_index

            try:  # the speaking pilot's rows (recordings.py)
                body["recordings"] = recordings_index(cfg, store)
            except Exception:
                log.exception("%s: reading the recordings index failed", name)
        from .replace import page_view

        if (shown := page_view({"current": index.get("replace")})) is not None:
            body["replace"] = shown
        return _api_get(headers, body)
    if method == "POST" and action == "replace":
        return _replace_api(name, cfg, store, event, user)
    if method == "POST" and action == "extra":
        return _extra_api(name, cfg, store, user)
    if method == "POST" and action == "heard":
        try:
            body = _json_body(event)
            lesson, heard = str(body["lesson"]), bool(body.get("heard", True))
        except (ValueError, KeyError, TypeError):
            return _reply(400, {"error": 'body must be {"lesson": "<id>", "heard": true}'})
        from .listened import read_index, set_heard

        if lesson not in {x["id"] for x in read_index(cfg, store)["lessons"]}:
            return _reply(404, {"error": f"no published lesson {lesson}"})
        set_heard(cfg, store, [lesson], heard)  # rewrites the index too
        queued = False
        from .manifest import is_extra

        # An extra (extras.py) never paces the lessons: its mark queues nothing.
        if (
            heard
            and cfg.schedule.enabled
            and cfg.schedule.pacing == "heard"
            and not is_extra(lesson)
        ):
            queue_run(name, f"heard-{lesson}")
            queued = True
        log.info("%s: %s heard=%s (queued run: %s)", name, lesson, heard, queued)
        return _reply(200, {"lesson": lesson, "heard": heard, "queued": queued})
    if action == "positions" and method in ("GET", "POST"):
        from .positions import read_positions, save_positions

        if method == "GET":
            return _api_get(headers, {"positions": read_positions(cfg, store)})
        from .listened import read_index

        try:
            updates = _json_body(event)["positions"]
            if not isinstance(updates, dict) or len(updates) > 100:
                raise ValueError("positions must be an object of at most 100 lessons")
            known = {x["id"] for x in read_index(cfg, store)["lessons"]}
            saved = save_positions(cfg, store, updates, known)
        except (ValueError, KeyError, TypeError, IndexError) as e:
            return _reply(400, {"error": f"bad positions: {e}"})
        return _reply(200, {"positions": saved})
    if method == "GET" and action == "review":
        from .listened import read_index
        from .reviews import review_view

        lessons = [x for x in read_index(cfg, store)["lessons"] if not x.get("extra")]
        published = sorted(x["id"] for x in lessons)  # in lesson order
        heard = {x["id"] for x in lessons if x["heard"]}
        versions = {x["id"]: x["version"] for x in lessons if x.get("version")}
        return _api_get(
            headers, {"course": name, **review_view(cfg, store, published, heard, versions)}
        )
    if method == "POST" and action == "reviews":
        from .reviews import sync

        try:
            reviews = _json_body(event)["reviews"]
            if not isinstance(reviews, list) or len(reviews) > 1000:
                raise ValueError("reviews must be a list of at most 1000")
            result = sync(cfg, store, reviews)
        except (ValueError, KeyError, TypeError) as e:
            return _reply(400, {"error": f"bad reviews: {e}"})
        log.info(
            "%s: %d review(s) synced, %d duplicate(s)",
            name,
            len(result.accepted),
            len(result.duplicates),
        )
        return _reply(
            200,
            {
                "accepted": result.accepted,
                "duplicates": result.duplicates,
                "states": result.states,
                "retire": result.retire,
            },
        )
    return _reply(405, {"error": "method not allowed"})


# -- SES bounces and complaints -------------------------------------------------------


def mail_events(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    """SNS-triggered (the MailEvents topic, from the Corvo-Mail configuration set):
    addresses that bounce for good or complain get no more sign-in mail (accounts.py
    SUPPRESS items), and Alex hears about each."""
    accounts = accounts_table()
    suppressed: list[str] = []
    for record in event.get("Records", []):
        try:
            message = json.loads(record["Sns"]["Message"])
        except (KeyError, ValueError):
            log.warning("not an SES event: %s", str(record)[:500])
            continue
        kind = message.get("eventType") or message.get("notificationType") or "?"
        reason, addresses = None, []
        if kind == "Bounce":
            bounce = message.get("bounce", {})
            if bounce.get("bounceType") == "Permanent":
                reason = f"bounce: {bounce.get('bounceSubType', '')}"
                addresses = [r.get("emailAddress") for r in bounce.get("bouncedRecipients", [])]
        elif kind == "Complaint":
            complaint = message.get("complaint", {})
            reason = f"complaint: {complaint.get('complaintFeedbackType', 'unspecified')}"
            addresses = [r.get("emailAddress") for r in complaint.get("complainedRecipients", [])]
        log.info("SES %s event (%s)", kind, reason or "no action")
        if reason is None:
            if kind in ("Reject", "Rendering Failure", "RenderingFailure"):
                alert(f"Corvo: SES {kind}", json.dumps(message, indent=2)[:4000])
            continue
        for address in filter(None, addresses):
            if accounts is not None:
                try:
                    accounts.suppress(address, reason)
                except ValueError:
                    continue
            suppressed.append(address)
            alert(
                f"Corvo: no more mail to {address}",
                f"SES reported a {reason} for {address}; sign-in mail to it is now "
                f"suppressed.\nUndo with: corvo accounts unsuppress {address}",
            )
    return {"suppressed": suppressed}
