"""The learner's page (listened.py, aws_lambda.api) and "heard" pacing, against moto."""

import json

import boto3
import pytest
from moto import mock_aws

from comenius import cloud, listened, manifest
from comenius.config import (
    Config,
    FeedConfig,
    ScheduleConfig,
    StorageConfig,
    load_config,
)
from comenius.storage import S3Storage

BUCKET = "comenius-data-test"
REGION = "us-east-1"


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET)
        yield s3


def _store(s3):
    return S3Storage(BUCKET, "data", client=s3)


def _publish(store, course, ids):
    entries = [
        {
            "id": lid,
            "title": f"Lesson {lid}",
            "rendered_at": f"2026-10-{10 + i:02d}T06:00:00+00:00",
            "duration_s": 600,
            "files": {"lesson.mp3": 1, "lesson.pdf": 1},
        }
        for i, lid in enumerate(ids)
    ]
    store.put(
        f"courses/{course}/out/{manifest.MANIFEST}", json.dumps({"lessons": entries}).encode()
    )


def _cfg(**schedule) -> Config:
    return Config(
        course="learner-es",
        storage=StorageConfig(url=f"s3://{BUCKET}/data", region=REGION),
        feed=FeedConfig(bucket=BUCKET, region=REGION, prefix="feeds/secret", title="Sam"),
        schedule=ScheduleConfig(enabled=True, **schedule),
    )


def test_heard_pacing_counts_lessons_not_marked_listened(aws):
    store = _store(aws)
    _publish(store, "learner-es", ["es-0001", "es-0002", "es-0003"])
    cfg = _cfg(pacing="heard", buffer=2)
    d = cloud.due(cfg, store)
    assert (d.unheard, d.lessons) == (3, 0)

    listened.set_heard(cfg, store, ["es-0001", "es-0002"], True)
    d = cloud.due(cfg, store)
    assert (d.unheard, d.lessons) == (1, 1)
    assert "not marked Listened" in d.reason

    listened.set_heard(cfg, store, ["es-0002"], False)
    assert cloud.due(cfg, store).lessons == 0
    assert list(listened.read_listened(cfg, store)) == ["es-0001"]
    assert len(store.keys("courses/learner-es/events/")) == 2  # every toggle is logged

    # The time model ignores the marks: by 3/week, all three are heard by Oct 23.
    from datetime import UTC, datetime

    later = datetime(2026, 10, 23, tzinfo=UTC)
    assert cloud.due(_cfg(buffer=2), store, later).unheard == 0


def test_token_is_made_once_rotated_on_request_and_compared_safely(aws):
    store, cfg = _store(aws), _cfg()
    assert listened.read_token(cfg, store) is None
    first = listened.ensure_token(cfg, store)
    assert listened.ensure_token(cfg, store) == first
    second = listened.ensure_token(cfg, store, rotate=True)
    assert second != first and listened.read_token(cfg, store) == second
    assert listened.token_ok(second, second)
    assert not listened.token_ok(second, first)
    assert not listened.token_ok(None, "")
    assert not listened.token_ok(second, None)
    assert listened.page_url("https://x.lambda-url.aws/", "learner-es", "tok") == (
        "https://x.lambda-url.aws/c/learner-es#t=tok"
    )


def test_pacing_is_never_inherited(tmp_path, monkeypatch):
    (tmp_path / "comenius.toml").write_text('[schedule]\npacing = "heard"\n')
    (tmp_path / "courses" / "c1").mkdir(parents=True)
    (tmp_path / "courses" / "c1" / "course.toml").write_text('lang = "es"\n')
    monkeypatch.chdir(tmp_path)
    assert load_config(None, "c1").schedule.pacing == "time"


# -- the API Lambda ----------------------------------------------------------------


@pytest.fixture
def web(aws, tmp_path, monkeypatch):
    from comenius import aws_lambda

    sqs = boto3.client("sqs", region_name=REGION)
    queue = sqs.create_queue(QueueName="lessons.fifo", Attributes={"FifoQueue": "true"})["QueueUrl"]
    bundle = tmp_path / "bundle"
    for name, extra in (("learner-es", 'pacing = "heard"\n'), ("alex-es", "")):
        (bundle / "courses" / name).mkdir(parents=True)
        (bundle / "courses" / name / "course.toml").write_text(
            f'lang = "es"\n[feed]\nprefix = "feeds/{name}"\n[schedule]\nenabled = true\n{extra}'
        )
    (bundle / "comenius.toml").write_text('[tts]\nprovider = "espeak"\n')
    monkeypatch.setattr(aws_lambda, "BUNDLE", bundle)
    monkeypatch.setattr(aws_lambda, "WORK", tmp_path / "work")
    monkeypatch.setattr(aws_lambda, "_ready", False)
    monkeypatch.chdir(tmp_path)
    for key, value in {
        "COMENIUS_STORAGE_URL": f"s3://{BUCKET}/data",
        "COMENIUS_FEED_BUCKET": BUCKET,
        "COMENIUS_REGION": REGION,
        "COMENIUS_QUEUE_URL": queue,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("COMENIUS_SECRET_ARN", raising=False)
    store = _store(aws)
    _publish(store, "learner-es", ["es-0001", "es-0002"])
    _publish(store, "alex-es", ["es-0001"])
    tokens = {
        name: listened.ensure_token(aws_lambda.course_cfg(name), store)
        for name in ("learner-es", "alex-es")
    }

    def call(method, path, token=None, body=None):
        event = {
            "rawPath": path,
            "requestContext": {"http": {"method": method, "path": path}},
            "headers": {"authorization": f"Bearer {token}"} if token else {},
        }
        if body is not None:
            event["body"] = json.dumps(body)
        out = aws_lambda.api(event)
        ctype = out["headers"]["content-type"]
        return out["statusCode"], json.loads(out["body"]) if "json" in ctype else out["body"]

    def queued():
        got = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10).get("Messages", [])
        return [json.loads(m["Body"]) for m in got]

    return call, tokens, queued, store


def test_page_is_served_without_a_token(web):
    call, *_ = web
    status, body = call("GET", "/c/learner-es")
    assert (
        status == 200
        and "<title>Lessons</title>" in body
        and "#t=" not in body.split("<script>")[0]
    )


def test_lessons_need_the_courses_own_token(web):
    call, tokens, *_ = web
    assert call("GET", "/courses/learner-es/lessons")[0] == 401
    assert call("GET", "/courses/learner-es/lessons", "wrong")[0] == 401
    assert call("GET", "/courses/learner-es/lessons", tokens["alex-es"])[0] == 401
    assert call("GET", "/courses/nobody/lessons", tokens["learner-es"])[0] == 404
    assert call("GET", "/../etc/passwd")[0] == 404

    status, body = call("GET", "/courses/learner-es/lessons", tokens["learner-es"])
    assert status == 200
    assert [lesson["id"] for lesson in body["lessons"]] == ["es-0002", "es-0001"]  # newest first
    first = body["lessons"][0]
    base = f"https://{BUCKET}.s3.{REGION}.amazonaws.com/feeds/learner-es"
    assert first["pdf"] == f"{base}/es-0002.pdf" and first["audio"] == f"{base}/es-0002.mp3"
    assert first["date"] == "2026-10-11" and first["heard"] is False


def test_marking_listened_saves_and_queues_a_run_for_heard_pacing(web):
    call, tokens, queued, store = web
    status, body = call(
        "POST", "/courses/learner-es/heard", tokens["learner-es"], {"lesson": "es-0001", "heard": True}
    )
    assert status == 200 and body["queued"] is True
    assert queued() == [{"course": "learner-es", "reason": "heard-es-0001"}]
    lessons = call("GET", "/courses/learner-es/lessons", tokens["learner-es"])[1]["lessons"]
    assert {x["id"]: x["heard"] for x in lessons} == {"es-0002": False, "es-0001": True}

    # Unmarking saves too, but doesn't queue anything.
    body = call(
        "POST", "/courses/learner-es/heard", tokens["learner-es"], {"lesson": "es-0001", "heard": False}
    )[1]
    assert body["queued"] is False and queued() == []

    # Time pacing (alex-es here): marks are kept but don't trigger runs.
    body = call("POST", "/courses/alex-es/heard", tokens["alex-es"], {"lesson": "es-0001"})[1]
    assert body == {"lesson": "es-0001", "heard": True, "queued": False}

    assert call("POST", "/courses/learner-es/heard", tokens["learner-es"], {"lesson": "es-0099"})[0] == 404
    assert call("POST", "/courses/learner-es/heard", tokens["learner-es"], {"nope": 1})[0] == 400
    assert call("POST", "/courses/learner-es/heard", None, {"lesson": "es-0001"})[0] == 401
