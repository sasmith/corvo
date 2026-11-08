"""The command-line loop end to end: state, queue, plan, feed, publish (mock S3), anki push."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import boto3
import pytest
import typer
from moto import mock_aws
from typer.testing import CliRunner

from corvo.cli import app
from corvo.config import FeedConfig
from corvo.publish import publish
from corvo.render import render_lesson

from .conftest import FIXTURE


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "corvo.toml"
    path.write_text(
        f'out_dir = "{tmp_path / "out"}"\n'
        # The fake model's lesson is a legacy one (fixed noun + progressive drills).
        f'[state]\npath = "{tmp_path / "state.db"}"\nfsi_drills = false\n'
        f'[feed]\nsite_dir = "{tmp_path / "site"}"\n',
        encoding="utf-8",
    )
    return path


def run(*args: str) -> str:
    result = CliRunner().invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def test_all_commands_are_registered():
    commands = typer.main.get_command(app).commands  # not --help text: CI adds color codes
    names = ("render", "generate", "plan", "state", "queue", "syllabus", "feed", "publish", "anki")
    for name in names:
        assert name in commands, name
    assert {"add", "show", "assume"} <= set(commands["state"].commands)


def test_state_queue_plan_loop(config, tmp_path):
    c = str(config)
    run("state", "assume", "--through", "es.a1.questions", "-c", c)
    assert "lesson #1" in run("state", "add", str(FIXTURE), "-c", c)
    run("queue", "add", "Navigating the airport", "--lessons", "2", "-c", c)
    spec_path = tmp_path / "next.yaml"
    out = run("plan", "-o", str(spec_path), "-c", c)
    assert "Topic: Navigating the airport" in out and spec_path.exists()
    assert "es-0002" in spec_path.read_text()
    shown = run("state", "show", "-c", c)
    assert "Lessons: 1" in shown and "Due for review" in shown
    assert "0/2 lessons" in run("queue", "list", "-c", c)


@mock_aws
def test_publish_uploads_changed_files_and_feed_last(script, tmp_path):
    from corvo.config import Config, TTSConfig

    cfg = Config(out_dir=tmp_path / "out", tts=TTSConfig(cache_dir=tmp_path / "cache"))
    render_lesson(script, cfg, provider="espeak", anki=False)
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="lessons")
    feed_cfg = FeedConfig(
        bucket="lessons", prefix="abc123", base_url="https://cdn.example/abc123",
        site_dir=tmp_path / "site",
    )  # fmt: skip

    first = publish(cfg.out_dir, feed_cfg, client=s3)
    assert first.uploaded[-1] == "abc123/feed.xml"
    assert "abc123/es-0001.mp3" in first.uploaded
    head = s3.head_object(Bucket="lessons", Key="abc123/es-0001.mp3")
    assert head["ContentType"] == "audio/mpeg"
    assert first.feed_url == "https://cdn.example/abc123/feed.xml"

    second = publish(cfg.out_dir, feed_cfg, client=s3)
    assert "abc123/es-0001.mp3" in second.unchanged


@mock_aws
def test_publish_derives_public_url_from_bucket_region_and_prefix(script, tmp_path):
    from corvo.config import Config, TTSConfig

    cfg = Config(out_dir=tmp_path / "out", tts=TTSConfig(cache_dir=tmp_path / "cache"))
    render_lesson(script, cfg, provider="espeak", pdf=False, anki=False)
    s3 = boto3.client("s3", region_name="us-east-2")
    s3.create_bucket(
        Bucket="lessons", CreateBucketConfiguration={"LocationConstraint": "us-east-2"}
    )
    feed_cfg = FeedConfig(bucket="lessons", prefix="abc123", site_dir=tmp_path / "site")

    result = publish(cfg.out_dir, feed_cfg, client=s3)  # region looked up from the bucket
    base = "https://lessons.s3.us-east-2.amazonaws.com/abc123"
    assert result.feed_url == f"{base}/feed.xml"
    feed = s3.get_object(Bucket="lessons", Key="abc123/feed.xml")["Body"].read().decode()
    assert f'<enclosure url="{base}/es-0001.mp3"' in feed


class FakeAnkiConnect(BaseHTTPRequestHandler):
    """Answers like AnkiConnect and records each action."""

    calls: list[dict] = []

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeAnkiConnect.calls.append(req)
        result = {"version": 6, "importPackage": True, "sync": None}[req["action"]]
        body = json.dumps({"result": result, "error": None}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_anki_push_imports_every_lesson_deck_then_syncs(script, config, tmp_path):
    from corvo.config import Config, TTSConfig

    cfg = Config(out_dir=tmp_path / "out", tts=TTSConfig(cache_dir=tmp_path / "cache"))
    render_lesson(script, cfg, provider="espeak", mp3=False, pdf=False)
    server = HTTPServer(("127.0.0.1", 0), FakeAnkiConnect)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with config.open("a", encoding="utf-8") as f:
        f.write(f'[anki]\nurl = "http://127.0.0.1:{server.server_port}"\n')

    out = run("anki", "push", "-c", str(config))
    server.shutdown()

    assert "Imported 1 lesson deck(s) and synced" in out
    actions = [c["action"] for c in FakeAnkiConnect.calls]
    assert actions == ["version", "importPackage", "sync"]
    deck = FakeAnkiConnect.calls[1]["params"]["path"]
    assert deck == str((tmp_path / "out" / "es-0001" / "lesson.apkg").resolve())


def test_next_plans_generates_renders_and_records_in_sequence(
    script, config, tmp_path, monkeypatch
):
    from .test_generate import FAKE_CLAUDE, lesson_data, main_forms_only

    fake = tmp_path / "claude"
    fake.write_text(FAKE_CLAUDE)
    fake.chmod(0o755)
    lesson = tmp_path / "lesson.json"
    lesson.write_text(json.dumps(main_forms_only(lesson_data(script))))
    monkeypatch.setenv("FAKE_CLAUDE_LESSON", str(lesson))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.chdir(tmp_path)
    with config.open("a", encoding="utf-8") as f:
        f.write(
            f'[llm]\nbackend = "claude-code"\nclaude_binary = "{fake}"\n'
            f'cache_dir = "{tmp_path / "llm"}"\n'
            f'[tts]\nprovider = "espeak"\ncache_dir = "{tmp_path / "tts"}"\n'
        )

    out = run("next", "--count", "2", "-c", str(config))

    from corvo.state import LearnerState
    from corvo.topics import load_topics

    assert "Made 2 lesson(s)." in out
    lessons = LearnerState(tmp_path / "state.db").lessons("es")
    assert [lsn.id for lsn in lessons] == ["es-0001", "es-0002"]
    # Each lesson is planned after the one before: next topic, and earlier words known.
    defaults = [t.situation for t in load_topics().topics]
    assert [lsn.topic for lsn in lessons] == defaults[:2]
    assert "llanta" in (tmp_path / "specs" / "es-0002.yaml").read_text()
    assert (tmp_path / "out" / "es-0002" / "lesson.mp3").exists()


FAKE_RMAPI = r"""#!/usr/bin/env python3
# Stands in for rmapi: a reMarkable cloud kept in a JSON file.
import json, os, sys
path = os.environ["FAKE_RMAPI_STATE"]
cloud = json.load(open(path)) if os.path.exists(path) else {"/": []}
cmd, *args = sys.argv[1:]
with open(path + ".log", "a") as log:
    log.write(" ".join([cmd, *args]) + "\n")
if cmd == "ls":
    for kind, name in cloud.get(args[0], []):
        print(f"[{kind}]\t{name}")
elif cmd == "mkdir":
    cloud["/"].append(["d", args[0].strip("/")])
    cloud[args[0]] = []
elif cmd == "put":
    assert os.path.getsize(args[0]) > 0
    cloud[args[1]].append(["f", os.path.basename(args[0])[: -len(".pdf")]])
json.dump(cloud, open(path, "w"))
"""


def test_remarkable_push_uploads_each_lesson_pdf_once(script, config, tmp_path, monkeypatch):
    from corvo.config import Config, TTSConfig

    cfg = Config(out_dir=tmp_path / "out", tts=TTSConfig(cache_dir=tmp_path / "cache"))
    render_lesson(script, cfg, provider="espeak", mp3=False, anki=False)
    fake = tmp_path / "rmapi"
    fake.write_text(FAKE_RMAPI)
    fake.chmod(0o755)
    state = tmp_path / "cloud.json"
    monkeypatch.setenv("FAKE_RMAPI_STATE", str(state))
    with config.open("a", encoding="utf-8") as f:
        f.write(f'[remarkable]\nrmapi = "{fake}"\n')

    first = run("remarkable", "push", "-c", str(config))
    second = run("remarkable", "push", "-c", str(config))

    title = f"es-0001 {script.title}"
    assert f"uploaded {title}" in first and "1 new PDF(s) in /Comenius" in first
    assert "0 new PDF(s)" in second
    cloud = json.loads(state.read_text())
    assert cloud["/"] == [["d", "Comenius"]] and cloud["/Comenius"] == [["f", title]]
