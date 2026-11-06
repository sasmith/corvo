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

    monkeypatch.setattr(Generator, "__init__", lambda self, cfg, backend=None: None)
    monkeypatch.setattr(Generator, "generate", generate)
    return state, calls


def _store(s3):
    return S3Storage(BUCKET, "data", client=s3)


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


def test_failed_checks_pause_the_course_without_publishing(aws, tmp_path, fake_generate):
    state, calls = fake_generate
    state["accepted"] = False
    result = cloud.run_course(_cfg(tmp_path), s3_client=aws, now=NOW)
    assert result.status == cloud.NEEDS_REVIEW and result.issues == ["too many new words"]
    assert "Contents" not in aws.list_objects_v2(Bucket=BUCKET, Prefix="feeds/")
    store = _store(aws)
    assert store.exists("courses/learner-es/review/es-0001/es-0001.report.json")
    assert cloud.due(_cfg(tmp_path), store, NOW).lessons == 0  # paused

    # Paused runs don't call the model again.
    assert cloud.run_course(_cfg(tmp_path, "run2"), s3_client=aws, now=NOW).status == "skipped"
    assert len(calls) == 1

    # After `corvo cloud clear`, the same lesson is planned again (it wasn't recorded).
    cloud.write_status(_cfg(tmp_path), store, cloud.OK)
    state["accepted"] = True
    again = cloud.run_course(_cfg(tmp_path, "run3"), s3_client=aws, now=NOW)
    assert again.status == cloud.OK and again.lesson == "es-0001"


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
        assert out["learner-es"]["status"] == "ok" and "without elevenlabs" in out["learner-es"]["message"]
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
