"""The learner's page (listened.py, aws_lambda.api) and "heard" pacing, against moto."""

import json

import boto3
import pytest
from moto import mock_aws

from corvo import cloud, listened, manifest
from corvo.config import (
    Config,
    FeedConfig,
    ScheduleConfig,
    StorageConfig,
    load_config,
)
from corvo.storage import S3Storage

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
    (tmp_path / "corvo.toml").write_text('[schedule]\npacing = "heard"\n')
    (tmp_path / "courses" / "c1").mkdir(parents=True)
    (tmp_path / "courses" / "c1" / "course.toml").write_text('lang = "es"\n')
    monkeypatch.chdir(tmp_path)
    assert load_config(None, "c1").schedule.pacing == "time"


# -- the API Lambda ----------------------------------------------------------------


@pytest.fixture
def web(aws, tmp_path, monkeypatch):
    from corvo import aws_lambda

    sqs = boto3.client("sqs", region_name=REGION)
    queue = sqs.create_queue(QueueName="lessons.fifo", Attributes={"FifoQueue": "true"})["QueueUrl"]
    bundle = tmp_path / "bundle"
    for name, extra in (("learner-es", 'pacing = "heard"\n'), ("alex-es", "")):
        (bundle / "courses" / name).mkdir(parents=True)
        (bundle / "courses" / name / "course.toml").write_text(
            f'lang = "es"\n[feed]\nprefix = "feeds/{name}"\n[schedule]\nenabled = true\n{extra}'
        )
    (bundle / "corvo.toml").write_text('[tts]\nprovider = "espeak"\n')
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
        status == 200 and "<title>Corvo</title>" in body and "#t=" not in body.split("<script>")[0]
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
        "POST",
        "/courses/learner-es/heard",
        tokens["learner-es"],
        {"lesson": "es-0001", "heard": True},
    )
    assert status == 200 and body["queued"] is True
    assert queued() == [{"course": "learner-es", "reason": "heard-es-0001"}]
    lessons = call("GET", "/courses/learner-es/lessons", tokens["learner-es"])[1]["lessons"]
    assert {x["id"]: x["heard"] for x in lessons} == {"es-0002": False, "es-0001": True}

    # Unmarking saves too, but doesn't queue anything.
    body = call(
        "POST",
        "/courses/learner-es/heard",
        tokens["learner-es"],
        {"lesson": "es-0001", "heard": False},
    )[1]
    assert body["queued"] is False and queued() == []

    # Time pacing (alex-es here): marks are kept but don't trigger runs.
    body = call("POST", "/courses/alex-es/heard", tokens["alex-es"], {"lesson": "es-0001"})[1]
    assert body == {"lesson": "es-0001", "heard": True, "queued": False}

    assert (
        call("POST", "/courses/learner-es/heard", tokens["learner-es"], {"lesson": "es-0099"})[0]
        == 404
    )
    assert call("POST", "/courses/learner-es/heard", tokens["learner-es"], {"nope": 1})[0] == 400
    assert call("POST", "/courses/learner-es/heard", None, {"lesson": "es-0001"})[0] == 401


# -- the course index and conditional GETs ---------------------------------------------


def test_course_index_follows_publishing_and_listened_marks(aws):
    store = _store(aws)
    cfg = _cfg(pacing="heard")
    key = "courses/learner-es/web/index.json"
    _publish(store, "learner-es", ["es-0001", "es-0002"])
    assert store.get(key) is None
    index = listened.read_index(cfg, store)  # built on first read, and kept
    assert [x["id"] for x in index["lessons"]] == ["es-0002", "es-0001"]
    assert json.loads(store.get(key)) == index

    # A Listened toggle rewrites it.
    listened.set_heard(cfg, store, ["es-0001"], True)
    heard = {x["id"]: x["heard"] for x in listened.read_index(cfg, store)["lessons"]}
    assert heard == {"es-0002": False, "es-0001": True}

    # A newly published lesson shows once the index is rebuilt (run_course does that
    # after publishing; see test_cloud), and keeps the marks.
    _publish(store, "learner-es", ["es-0001", "es-0002", "es-0003"])
    assert len(listened.read_index(cfg, store)["lessons"]) == 2
    listened.write_index(cfg, store)
    index = listened.read_index(cfg, store)
    assert [(x["id"], x["heard"]) for x in index["lessons"]] == [
        ("es-0003", False),
        ("es-0002", False),
        ("es-0001", True),
    ]

    # An index in an older format is rebuilt rather than served.
    store.put(key, json.dumps({"version": 0, "lessons": []}).encode())
    assert len(listened.read_index(cfg, store)["lessons"]) == 3

    view = listened.page_lessons(cfg, index)
    base = f"https://{BUCKET}.s3.{REGION}.amazonaws.com/feeds/secret"
    assert view["feed"] == f"{base}/feed.xml" and view["title"] == "Sam"


@pytest.mark.parametrize(
    "feed_title, shown",
    [
        ("Comenius: Spanish", "Spanish"),
        ("Corvo: Chinese (alex-zh)", "Chinese (alex-zh)"),
        ("corvo:Spanish", "Spanish"),
        ("Spanish for Sam", "Spanish for Sam"),
        ("Corvo:", "learner-es"),
        ("", "learner-es"),
    ],
)
def test_the_app_shows_a_course_by_its_own_name(feed_title, shown):
    cfg = Config(course="learner-es", feed=FeedConfig(title=feed_title))
    assert listened.app_title(cfg) == shown


def _raw(aws_lambda, method, path, token=None, body=None, **headers):
    hdrs = dict(headers)
    if token:
        hdrs["authorization"] = f"Bearer {token}"
    event = {
        "rawPath": path,
        "requestContext": {"http": {"method": method, "path": path}},
        "headers": hdrs,
    }
    if body is not None:
        event["body"] = json.dumps(body)
    return aws_lambda.api(event)


def test_lessons_answer_if_none_match_with_304(web):
    from corvo import aws_lambda

    call, tokens, _, _ = web
    tok = tokens["learner-es"]
    first = _raw(aws_lambda, "GET", "/courses/learner-es/lessons", tok)
    tag = first["headers"]["etag"]
    assert first["statusCode"] == 200 and tag.startswith('"')
    assert first["headers"]["cache-control"] == "private, no-cache"
    body = json.loads(first["body"])
    assert body["feed"].endswith("/feeds/learner-es/feed.xml")

    again = _raw(aws_lambda, "GET", "/courses/learner-es/lessons", tok, **{"If-None-Match": tag})
    assert again["statusCode"] == 304 and again["body"] == ""
    assert again["headers"]["etag"] == tag
    weak = _raw(
        aws_lambda, "GET", "/courses/learner-es/lessons", tok, **{"if-none-match": "W/" + tag}
    )
    assert weak["statusCode"] == 304
    other = _raw(aws_lambda, "GET", "/courses/learner-es/lessons", tok, **{"if-none-match": '"x"'})
    assert other["statusCode"] == 200

    # No token, no 304 (nor anything else) for a stolen ETag.
    assert (
        _raw(aws_lambda, "GET", "/courses/learner-es/lessons", **{"if-none-match": tag})[
            "statusCode"
        ]
        == 401
    )

    # A Listened mark changes the list, so the old ETag no longer matches.
    call("POST", "/courses/learner-es/heard", tok, {"lesson": "es-0001"})
    changed = _raw(aws_lambda, "GET", "/courses/learner-es/lessons", tok, **{"if-none-match": tag})
    assert changed["statusCode"] == 200 and changed["headers"]["etag"] != tag
    assert {x["id"]: x["heard"] for x in json.loads(changed["body"])["lessons"]}["es-0001"]

    # The deck revalidates the same way.
    deck = _raw(aws_lambda, "GET", "/courses/learner-es/review", tok)
    assert deck["statusCode"] == 200
    hdr = {"if-none-match": deck["headers"]["etag"]}
    assert _raw(aws_lambda, "GET", "/courses/learner-es/review", tok, **hdr)["statusCode"] == 304


def test_warm_lesson_list_reads_only_the_index(web, monkeypatch):
    from corvo import aws_lambda
    from corvo.storage import S3Storage

    call, tokens, _, _ = web
    tok = tokens["learner-es"]
    assert call("GET", "/courses/learner-es/lessons", tok)[0] == 200  # builds the index
    reads = []
    real_get = S3Storage.get

    def get(self, key):
        reads.append(key)
        return real_get(self, key)

    monkeypatch.setattr(S3Storage, "get", get)
    for _ in range(3):
        assert call("GET", "/courses/learner-es/lessons", tok)[0] == 200
    assert reads == ["courses/learner-es/web/index.json"] * 3  # one read; the token is remembered
    assert aws_lambda.MEMO_SECONDS <= 60


def test_app_shell_is_served_with_a_versioned_service_worker(web):
    from corvo import aws_lambda

    call, *_ = web
    sw = _raw(aws_lambda, "GET", "/sw.js")
    assert sw["statusCode"] == 200 and sw["headers"]["content-type"].startswith("text/javascript")
    version = aws_lambda.shell_version()
    assert f'const VERSION = "{version}";' in sw["body"] and "/*VERSION*/" not in sw["body"]
    assert (
        _raw(aws_lambda, "GET", "/sw.js", **{"if-none-match": sw["headers"]["etag"]})["statusCode"]
        == 304
    )

    status, manifest = call("GET", "/manifest.webmanifest")
    assert status == 200 and manifest["name"] == "Corvo" and manifest["display"] == "standalone"
    assert manifest["start_url"] == "/"
    # ...and a course page links a copy that starts there, so an app added from a
    # private link keeps its token (app.js, linkManifest).
    assert "m.start_url = location.href" in call("GET", "/app.js")[1]
    sizes = {i["sizes"] for i in manifest["icons"]}
    assert {"192x192", "512x512"} <= sizes
    import base64

    for icon in manifest["icons"]:
        out = _raw(aws_lambda, "GET", icon["src"])
        assert out["statusCode"] == 200 and out["isBase64Encoded"] is True
        png = base64.b64decode(out["body"])
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        width = int.from_bytes(png[16:20], "big")
        assert f"{width}x{width}" == icon["sizes"]

    page = call("GET", "/c/learner-es")[1]
    for needed in (
        '<link rel="manifest" href="/manifest.webmanifest">',
        '<link rel="apple-touch-icon" href="/apple-touch-icon.png">',
        '<meta name="apple-mobile-web-app-title" content="Corvo">',
        '<script src="/app.js" defer></script>',
    ):
        assert needed in page
    # The in-app player (player.js) is back, alongside the podcast feed.
    assert '<script src="/player.js" defer></script>' in page
    assert '<audio id="lesson-audio"' in page and 'id="subscribe"' in page
    assert "navigator.mediaSession" in call("GET", "/player.js")[1]

    # Any change to the shell is a new version, so a deploy replaces the cached one.
    html = aws_lambda._page_html()
    aws_lambda_page = aws_lambda._page_html
    try:
        aws_lambda._page_html = lambda: html + "<!-- changed -->"
        assert aws_lambda.shell_version() != version
    finally:
        aws_lambda._page_html = aws_lambda_page
