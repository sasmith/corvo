"""Scheduled runs (cloud.py) and the Lambda handlers, against moto S3/SQS/SNS/Secrets."""

import json
from datetime import UTC, datetime, timedelta

import boto3
import pytest
from moto import mock_aws

from corvo import cloud, manifest
from corvo.config import (
    Config,
    FeedConfig,
    ScheduleConfig,
    StateConfig,
    StorageConfig,
    TTSConfig,
    load_config,
)
from corvo.generate import GenerationReport, Generator
from corvo.storage import S3Storage

BUCKET = "comenius-data-test"
REGION = "us-east-1"
NOW = datetime(2026, 10, 23, 13, 0, tzinfo=UTC)


def _entry(lid, days_ago):
    at = (NOW - timedelta(days=days_ago)).isoformat(timespec="seconds")
    return {"id": lid, "rendered_at": at, "files": {"lesson.mp3": 1}}


def test_unheard_assumes_one_lesson_per_pace_interval():
    pace = 3.5  # lessons/week: one every 2 days
    assert cloud.unheard([], pace, NOW) == 0
    assert cloud.unheard([_entry("es-0001", 0.5)], pace, NOW) == 1
    assert cloud.unheard([_entry("es-0001", 3)], pace, NOW) == 0
    # Two published together: the second starts once the first is heard (day 2), done day 4.
    both = [_entry("es-0001", 3), _entry("es-0002", 3)]
    assert cloud.unheard(both, pace, NOW) == 1
    assert cloud.unheard(both, pace, NOW + timedelta(days=1.5)) == 0


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET)
        yield s3


def _cfg(tmp_path, local="run1", **schedule) -> Config:
    root = tmp_path / local
    return Config(
        course="learner-es",
        out_dir=root / "out",
        specs_dir=root / "specs",
        lessons_dir=root / "lessons",
        cost_log=root / "cost.jsonl",
        state=StateConfig(path=root / "state.db"),
        tts=TTSConfig(provider="espeak", cache_dir=root / "tts"),
        storage=StorageConfig(url=f"s3://{BUCKET}/data", region=REGION),
        feed=FeedConfig(bucket=BUCKET, region=REGION, prefix="feeds/secret", title="Sam"),
        schedule=ScheduleConfig(enabled=True, **schedule),
    )


@pytest.fixture
def fake_generate(monkeypatch, script):
    """Generation returns the fixture lesson under the planned id; `accepted` is settable."""
    calls = []
    state = {"accepted": True}

    def generate(self, spec, *, use_cache=True, review=True):
        calls.append(spec)
        usage = [{"model": "claude-test", "input_tokens": 6000, "output_tokens": 3000}]
        report = GenerationReport(attempts=1, accepted=state["accepted"], usage=usage)
        if not state["accepted"]:
            report.issues = ["too many new words"]
        return script.model_copy(update={"id": spec.id}), report

    monkeypatch.setattr(Generator, "__init__", lambda self, cfg, backend=None, exemplars=None: None)
    monkeypatch.setattr(Generator, "generate", generate)
    return state, calls


def _store(s3):
    return S3Storage(BUCKET, "data", client=s3)


@pytest.mark.real_audio
def test_scheduled_run_publishes_records_and_logs_cost(aws, tmp_path, fake_generate):
    result = cloud.run_course(_cfg(tmp_path), s3_client=aws, now=NOW)
    assert result.status == cloud.OK and result.lesson == "es-0001"
    assert result.feed_url == f"https://{BUCKET}.s3.{REGION}.amazonaws.com/feeds/secret/feed.xml"

    feed = aws.get_object(Bucket=BUCKET, Key="feeds/secret/feed.xml")["Body"].read().decode()
    assert '<guid isPermaLink="false">comenius-es-0001</guid>' in feed
    published = {o["Key"] for o in aws.list_objects_v2(Bucket=BUCKET, Prefix="feeds/")["Contents"]}
    assert {"feeds/secret/es-0001.mp3", "feeds/secret/es-0001.pdf"} <= published

    store = _store(aws)
    assert cloud.read_status(_cfg(tmp_path), store)["status"] == cloud.OK
    assert store.exists("courses/learner-es/lessons/es-0001.json")
    costs = [json.loads(line) for line in store.get("courses/learner-es/cost.jsonl").splitlines()]
    assert {c["kind"] for c in costs} == {"llm", "tts"}
    assert costs[0]["input_tokens"] == 6000

    # A fresh machine: the lesson is recorded, so the next plan is es-0002, and the
    # buffer (2) isn't full yet, so one more is due.
    second = cloud.run_course(_cfg(tmp_path, "run2"), s3_client=aws, now=NOW)
    assert second.lesson == "es-0002"
    feed = aws.get_object(Bucket=BUCKET, Key="feeds/secret/feed.xml")["Body"].read().decode()
    assert feed.count("<item>") == 2

    # Two unheard lessons waiting: nothing to do (and no generation call).
    state, calls = fake_generate
    third = cloud.run_course(_cfg(tmp_path, "run3"), s3_client=aws, now=NOW)
    assert third.status == cloud.SKIPPED and len(calls) == 2
    assert cloud.due(_cfg(tmp_path), store, NOW).lessons == 0
    # Some days later the learner has (probably) heard one. (rendered_at is the real
    # clock, not NOW, so count from whichever is later.)
    later = max(NOW, datetime.now(UTC)) + timedelta(days=3)
    assert cloud.due(_cfg(tmp_path), store, later).lessons == 1


def test_a_failed_lesson_is_held_retried_the_next_day_then_paused(aws, tmp_path, fake_generate):
    state, calls = fake_generate
    state["accepted"] = False
    store = _store(aws)
    result = cloud.run_course(_cfg(tmp_path), s3_client=aws, now=NOW)
    assert result.status == cloud.HELD and result.issues == ["too many new words"]
    assert result.held == 1 and result.attempt == "attempt-1"
    assert "Contents" not in aws.list_objects_v2(Bucket=BUCKET, Prefix="feeds/")
    for name in ("es-0001.yaml", "es-0001.json", "es-0001.report.json"):
        assert store.exists(f"courses/learner-es/review/es-0001/attempt-1/{name}")
    status = cloud.read_status(_cfg(tmp_path), store)
    assert status["status"] == cloud.HELD and status["held"] == 1
    assert status["held_on"] == "2026-10-23"
    assert cloud.hold_summary(status, NOW) == "es-0001 held once, retrying tomorrow"

    # Not paused, but not again today: a same-day run (a Listened mark) makes nothing.
    d = cloud.due(_cfg(tmp_path), store, NOW + timedelta(hours=8))
    assert d.lessons == 0 and d.reason == "es-0001 held once, retrying tomorrow"
    later = cloud.run_course(_cfg(tmp_path, "run2"), s3_client=aws, now=NOW + timedelta(hours=8))
    assert later.status == cloud.SKIPPED and len(calls) == 1

    # The next day: the same plan (the held spec, not a new plan), generated afresh.
    raw = store.get("courses/learner-es/review/es-0001/attempt-1/es-0001.yaml").decode()
    store.put(
        "courses/learner-es/review/es-0001/attempt-1/es-0001.yaml",
        raw.replace(f"topic: {calls[0].topic}", "topic: The held plan").encode(),
    )
    tomorrow = NOW + timedelta(days=1)
    assert cloud.hold_summary(status, tomorrow) == "es-0001 held once, retrying on the next run"
    assert cloud.due(_cfg(tmp_path), store, tomorrow).lessons >= 1
    second = cloud.run_course(_cfg(tmp_path, "run3"), s3_client=aws, now=tomorrow)
    assert len(calls) == 2 and calls[1].id == "es-0001" and calls[1].topic == "The held plan"
    # Held on two days in a row: now the course pauses for review, as before.
    assert second.status == cloud.NEEDS_REVIEW and second.held == 2
    assert second.attempt == "attempt-2"
    assert store.exists("courses/learner-es/review/es-0001/attempt-1/es-0001.report.json")
    assert store.exists("courses/learner-es/review/es-0001/attempt-2/es-0001.report.json")
    status = cloud.read_status(_cfg(tmp_path), store)
    assert status["status"] == cloud.NEEDS_REVIEW
    assert status["attempts"] == ["attempt-1", "attempt-2"]
    assert "2 days in a row" in cloud.hold_summary(status, tomorrow)
    # Both days' generations are in the spend log (the caps count retries).
    costs = [json.loads(line) for line in store.get("courses/learner-es/cost.jsonl").splitlines()]
    assert sum(c["kind"] == "llm" for c in costs) == 2

    # Paused: later days don't call the model again.
    day3 = NOW + timedelta(days=2)
    assert cloud.run_course(_cfg(tmp_path, "run4"), s3_client=aws, now=day3).status == "skipped"
    assert len(calls) == 2

    # After `corvo cloud clear`, the same lesson is planned again (it wasn't recorded).
    cloud.write_status(_cfg(tmp_path), store, cloud.OK)
    state["accepted"] = True
    again = cloud.run_course(_cfg(tmp_path, "run5"), s3_client=aws, now=day3)
    assert again.status == cloud.OK and again.lesson == "es-0001"
    assert calls[-1].topic == calls[0].topic  # planned afresh, not the held spec


def test_a_retry_that_passes_publishes_and_ends_the_hold(aws, tmp_path, fake_generate):
    state, calls = fake_generate
    store = _store(aws)
    state["accepted"] = False
    assert cloud.run_course(_cfg(tmp_path), s3_client=aws, now=NOW).status == cloud.HELD
    state["accepted"] = True
    tomorrow = NOW + timedelta(days=1)
    ok = cloud.run_course(_cfg(tmp_path, "run2"), s3_client=aws, now=tomorrow)
    assert ok.status == cloud.OK and ok.lesson == "es-0001"
    assert cloud.read_status(_cfg(tmp_path), store)["status"] == cloud.OK
    # A later lesson's hold starts its own count: held once, not paused.
    state["accepted"] = False
    nxt = cloud.run_course(_cfg(tmp_path, "run3"), s3_client=aws, now=tomorrow, force=True)
    assert nxt.status == cloud.HELD and nxt.lesson == "es-0002" and nxt.held == 1


def test_a_held_lesson_is_not_retried_over_the_spending_cap(aws, tmp_path, fake_generate):
    from corvo.spend import Verdict

    state, calls = fake_generate
    store = _store(aws)
    state["accepted"] = False
    assert cloud.run_course(_cfg(tmp_path), s3_client=aws, now=NOW).status == cloud.HELD
    tomorrow = NOW + timedelta(days=1)
    capped = cloud.run_course(
        _cfg(tmp_path, "run2"),
        s3_client=aws,
        now=tomorrow,
        guard=lambda: Verdict(False, "over the $10.00 monthly cap"),
    )
    assert capped.status == cloud.CAPPED and len(calls) == 1
    assert cloud.read_status(_cfg(tmp_path), store)["status"] == cloud.CAPPED


def test_a_generation_error_is_held_too(aws, tmp_path, monkeypatch):
    from corvo.generate import GenerationError

    def fail(self, spec, *, use_cache=True, review=True):
        raise GenerationError("No schema-valid lesson after 3 attempts")

    monkeypatch.setattr(Generator, "__init__", lambda self, cfg, backend=None, exemplars=None: None)
    monkeypatch.setattr(Generator, "generate", fail)
    monkeypatch.setattr(Generator, "backend", None, raising=False)
    result = cloud.run_course(_cfg(tmp_path), s3_client=aws, now=NOW)
    assert result.status == cloud.HELD and result.lesson == "es-0001"
    assert _store(aws).exists("courses/learner-es/review/es-0001/attempt-1/es-0001.yaml")


def test_pull_outputs_fetches_decks_and_pdfs_not_audio(aws, tmp_path, fake_generate):
    cloud.run_course(_cfg(tmp_path), s3_client=aws, now=NOW)
    local = _cfg(tmp_path, "laptop")
    pulled = cloud.pull_outputs(local, _store(aws))
    assert sorted(p.name for p in pulled) == ["lesson.apkg", "lesson.pdf", "meta.json"]
    assert not (local.out_dir / "es-0001" / "lesson.mp3").exists()
    assert [e["id"] for e in manifest.load(local.out_dir)] == ["es-0001"]
    assert cloud.pull_outputs(local, _store(aws)) == []  # nothing new


# -- Lambda handlers ----------------------------------------------------------------


def _bundle(tmp_path, cost_log=True):
    bundle = tmp_path / "bundle"
    (bundle / "courses" / "learner-es").mkdir(parents=True)
    (bundle / "courses" / "alex-es").mkdir(parents=True)
    (bundle / "corvo.toml").write_text('[tts]\nprovider = "espeak"\n')
    (bundle / "courses" / "learner-es" / "course.toml").write_text(
        'lang = "es"\n[feed]\nprefix = "feeds/secret"\n[schedule]\nenabled = true\n'
    )
    (bundle / "courses" / "alex-es" / "course.toml").write_text('lang = "es"\n')
    return bundle


@pytest.fixture
def lambda_env(aws, tmp_path, monkeypatch):
    from corvo import aws_lambda

    sqs = boto3.client("sqs", region_name=REGION)
    queue = sqs.create_queue(QueueName="lessons.fifo", Attributes={"FifoQueue": "true"})["QueueUrl"]
    topic = boto3.client("sns", region_name=REGION).create_topic(Name="alerts")["TopicArn"]
    secret = boto3.client("secretsmanager", region_name=REGION).create_secret(
        Name="comenius/api-keys", SecretString=json.dumps({"ANTHROPIC_API_KEY": "sk-test"})
    )["ARN"]
    monkeypatch.setattr(aws_lambda, "BUNDLE", _bundle(tmp_path))
    monkeypatch.setattr(aws_lambda, "WORK", tmp_path / "work")
    monkeypatch.setattr(aws_lambda, "_ready", False)
    monkeypatch.chdir(tmp_path)
    for key, value in {
        "COMENIUS_STORAGE_URL": f"s3://{BUCKET}/data",
        "COMENIUS_FEED_BUCKET": BUCKET,
        "COMENIUS_REGION": REGION,
        "COMENIUS_QUEUE_URL": queue,
        "COMENIUS_ALERT_TOPIC": topic,
        "COMENIUS_SECRET_ARN": secret,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return aws_lambda, sqs, queue


def test_dispatch_queues_due_courses_and_worker_runs_them(lambda_env, fake_generate):
    aws_lambda, sqs, queue = lambda_env
    assert aws_lambda.scheduled_courses() == ["learner-es"]  # alex-es isn't scheduled
    import os

    assert os.environ["ANTHROPIC_API_KEY"] == "sk-test"  # from Secrets Manager

    sent = aws_lambda.dispatch({})
    assert sent["learner-es"]["queued"] == 2  # empty course, buffer 2
    messages = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10)["Messages"]
    assert len(messages) == 2
    for m in messages:
        out = aws_lambda.work({"Records": [{"body": m["Body"]}]})
        assert out["learner-es"]["status"] == "ok"
    cfg = aws_lambda.course_cfg("learner-es")
    assert cfg.feed.bucket == BUCKET and cfg.storage.url == f"s3://{BUCKET}/data"
    assert [e["id"] for e in cloud.remote_entries(cfg, cloud._store(cfg))] == [
        "es-0001",
        "es-0002",
    ]
    # Each publish rewrote the page's episode list (listened.py's course index).
    raw = cloud._store(cfg).get("courses/learner-es/web/index.json")
    assert raw is not None
    assert [x["id"] for x in json.loads(raw)["lessons"]] == ["es-0002", "es-0001"]
    assert aws_lambda.dispatch({})["learner-es"]["queued"] == 0


def test_worker_emails_a_hold_as_no_action_then_a_pause(lambda_env, monkeypatch, fake_generate):
    aws_lambda, _, _ = lambda_env
    state, calls = fake_generate
    state["accepted"] = False
    sent = []
    monkeypatch.setattr(aws_lambda, "alert", lambda subject, msg: sent.append((subject, msg)))
    clock = [NOW]
    monkeypatch.setattr(cloud, "_now", lambda: clock[0])
    body = {"Records": [{"body": json.dumps({"course": "learner-es"})}]}

    assert aws_lambda.work(body)["learner-es"]["status"] == cloud.HELD
    subject, msg = sent[-1]
    assert subject == "Corvo: learner-es es-0001 held, will retry tomorrow"
    assert "will retry tomorrow" in msg and "no action needed" in msg
    assert "courses/learner-es/review/es-0001/attempt-1/" in msg and "cloud clear" not in msg
    # The dispatcher queues nothing more today; tomorrow it queues the retry.
    assert aws_lambda.dispatch({})["learner-es"]["queued"] == 0
    clock[0] = NOW + timedelta(days=1)
    assert aws_lambda.dispatch({})["learner-es"]["queued"] >= 1

    assert aws_lambda.work(body)["learner-es"]["status"] == cloud.NEEDS_REVIEW
    subject, msg = sent[-1]
    assert subject == "Corvo: learner-es es-0001 needs review"
    assert "held on 2 days in a row" in msg and "attempt-2/" in msg
    assert "Resume with: corvo --course learner-es cloud clear" in msg
    assert len(calls) == 2


def test_worker_marks_errors_and_reraises(lambda_env, monkeypatch, fake_generate):
    aws_lambda, _, _ = lambda_env
    sent = []
    monkeypatch.setattr(aws_lambda, "alert", lambda subject, msg: sent.append(subject))

    def boom(*a, **k):
        raise RuntimeError("polly down")

    monkeypatch.setattr("corvo.render.render_lesson", boom)
    with pytest.raises(RuntimeError):
        aws_lambda.work({"Records": [{"body": json.dumps({"course": "learner-es"})}]})
    cfg = aws_lambda.course_cfg("learner-es")
    status = cloud.read_status(cfg, cloud._store(cfg))
    assert status["status"] == cloud.ERROR and "polly down" in status["error"]
    assert sent == ["Corvo: learner-es run failed"]


def test_worker_alerts_once_when_a_provider_runs_out(lambda_env, monkeypatch, fake_generate):
    """Lessons still ship without the provider; the outage is alerted once (via S3)."""
    from corvo import render

    aws_lambda, _, _ = lambda_env
    sent = []
    monkeypatch.setattr(aws_lambda, "alert", lambda subject, msg: sent.append(subject))
    real = render.render_lesson

    def without_elevenlabs(script, cfg, **kw):
        result = real(script, cfg, **kw)
        result.unavailable = {"elevenlabs": "ElevenLabs 401 quota_exceeded: ..."}
        return result

    monkeypatch.setattr(render, "render_lesson", without_elevenlabs)
    body = json.dumps({"course": "learner-es", "force": True})
    for _ in range(2):
        out = aws_lambda.work({"Records": [{"body": body}]})
        assert (
            out["learner-es"]["status"] == "ok"
            and "without elevenlabs" in out["learner-es"]["message"]
        )
    assert sent == ["Corvo: ElevenLabs out of credits; lessons continuing without it"]
    cfg = aws_lambda.course_cfg("learner-es")
    status = cloud.read_status(cfg, cloud._store(cfg))
    assert status["voices_dropped"] == {"elevenlabs": "ElevenLabs 401 quota_exceeded: ..."}


def test_dispatcher_warns_once_on_low_elevenlabs_credits(lambda_env, monkeypatch, fake_generate):
    import httpx

    from corvo import health

    aws_lambda, _, _ = lambda_env
    sent = []
    monkeypatch.setattr(aws_lambda, "alert", lambda subject, msg: sent.append(subject))
    monkeypatch.setenv("ELEVENLABS_API_KEY", "xi-test")
    request = httpx.Request("GET", "https://api.elevenlabs.io/v1/user/subscription")
    low = {"character_count": 9_500, "character_limit": 10_000}
    monkeypatch.setattr(health, "_get", lambda *a: httpx.Response(200, json=low, request=request))
    aws_lambda.dispatch({})
    aws_lambda.dispatch({})
    assert sent == ["Corvo: ElevenLabs credits low (5% left)"]

    # A broken check never stops the dispatcher.
    monkeypatch.setattr(health, "_get", lambda *a: 1 / 0)
    assert aws_lambda.dispatch({})["learner-es"]["queued"] == 2


def test_schedule_enabled_is_never_inherited(tmp_path, monkeypatch):
    (tmp_path / "corvo.toml").write_text("[schedule]\nenabled = true\nbuffer = 3\n")
    (tmp_path / "courses" / "c1").mkdir(parents=True)
    (tmp_path / "courses" / "c1" / "course.toml").write_text('lang = "es"\n')
    monkeypatch.chdir(tmp_path)
    cfg = load_config(None, "c1")
    assert cfg.schedule.enabled is False and cfg.schedule.buffer == 3


def test_lambdas_read_language_packs_from_storage(lambda_env):
    """A pack put in the bucket (data/langs/<code>.json) is live without a redeploy."""
    from corvo.langs import get_language
    from corvo.langs.pack import pack_source

    aws_lambda, _, _ = lambda_env
    s3 = boto3.client("s3", region_name=REGION)
    fr = {
        "code": "fr",
        "name": "French",
        "status": "enabled",
        "dialect": "fr-FR",
        "voices": {
            "pool": [{"provider": "azure", "voice": "fr-FR-DeniseNeural", "gender": "female"}]
        },
    }
    s3.put_object(Bucket=BUCKET, Key="data/langs/fr.json", Body=json.dumps(fr).encode())
    aws_lambda.shared()  # the container's setup registers the bucket for packs
    assert get_language("fr").default_dialect == "fr-FR" and pack_source("fr") == "storage"
    assert pack_source("es") == "package"  # nothing in storage: the bundled copy
    cfg = aws_lambda.course_cfg("learner-es")
    assert "fr-FR-DeniseNeural" in {v.voice for v in cfg.tts.pool}
