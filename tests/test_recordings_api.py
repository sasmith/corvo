"""The speaking pilot through the page's API and the worker (aws_lambda): the account
flag, the signed upload, queueing, the lesson rows, the worker's message and its email,
and the lock-screen mic test page."""

from __future__ import annotations

import json

import boto3

from corvo import recordings as rc
from tests.test_accounts import KEY, site, table  # noqa: F401 (fixtures)
from tests.test_feedback import ADMIN, fbapp  # noqa: F401 (fixtures)
from tests.test_intake_web import PAT, app  # noqa: F401 (fixtures)
from tests.test_listened import REGION, _publish, aws, web  # noqa: F401 (fixtures)


def path(f, query=""):
    return f"/courses/{f['course']}/recordings" + (f"?{query}" if query else "")


def on(f, monkeypatch):
    from corvo import aws_lambda

    f["acc"].set_user_field(PAT, "recordings", True)
    _publish(f["store"], f["course"], ["es-0001"])
    monkeypatch.setattr(
        aws_lambda, "recording_presigner",
        lambda cfg: lambda key, ctype: {"url": f"https://s3.invalid/{key}",
                                        "headers": {"content-type": ctype}},
    )  # fmt: skip


def test_off_unless_the_account_has_the_flag(fbapp, monkeypatch):  # noqa: F811
    f = fbapp
    _publish(f["store"], f["course"], ["es-0001"])
    status, out, _ = f["req"]("GET", path(f), bearer=f["pat"])
    assert status == 403
    _, lessons, _ = f["req"]("GET", f"/courses/{f['course']}/lessons", bearer=f["pat"])
    assert "recordings" not in lessons  # the page shows no 🎙
    on(f, monkeypatch)
    _, lessons, _ = f["req"]("GET", f"/courses/{f['course']}/lessons", bearer=f["pat"])
    assert lessons["recordings"] == {}
    # Someone without the course can't, flag or not.
    other = f["login"]("someone@example.com")
    f["acc"].put_user("someone@example.com", [])
    f["acc"].set_user_field("someone@example.com", "recordings", True)
    assert f["req"]("GET", path(f), bearer=other)[0] == 403
    assert f["req"]("GET", path(f))[0] == 401


def test_upload_queue_and_status(fbapp, monkeypatch):  # noqa: F811
    f = fbapp
    on(f, monkeypatch)
    req = f["req"]
    status, out, _ = req("POST", path(f), {"action": "start", "lesson": "es-0001",
                                           "filename": "New Recording.m4a", "size": 1234},
                         bearer=f["pat"])  # fmt: skip
    assert status == 200, out
    rid = out["id"]
    key = f"recordings-raw/{f['course']}/es-0001/{rid}.m4a"
    assert out["upload"]["url"].endswith(key)
    assert req("POST", path(f), {"action": "start", "lesson": "es-0009", "filename": "a.m4a",
                                 "size": 5}, bearer=f["pat"])[0] == 404  # fmt: skip
    # The browser's PUT hasn't landed: not queued.
    status, out, _ = req("POST", path(f), {"action": "uploaded", "lesson": "es-0001", "id": rid},
                         bearer=f["pat"])  # fmt: skip
    assert status == 409
    f["store"].put(key, b"audio")
    status, out, _ = req("POST", path(f), {"action": "uploaded", "lesson": "es-0001", "id": rid},
                         bearer=f["pat"])  # fmt: skip
    assert status == 202 and out["recording"]["status"] == "queued"
    sqs = boto3.client("sqs", region_name=REGION)
    queue = __import__("os").environ["COMENIUS_QUEUE_URL"]
    msgs = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10).get("Messages", [])
    bodies = [json.loads(m["Body"]) for m in msgs]
    assert {"course": f["course"], "recording": {"lesson": "es-0001", "id": rid}} in bodies
    # The row's tag and the dialog's records (no storage keys).
    _, lessons, _ = req("GET", f"/courses/{f['course']}/lessons", bearer=f["pat"])
    assert lessons["recordings"]["es-0001"][0]["status"] == "queued"
    _, one, _ = req("GET", path(f, "lesson=es-0001"), bearer=f["pat"])
    assert one["recordings"][0]["id"] == rid and "audio_key" not in one["recordings"][0]
    assert req("GET", path(f, "lesson=nope"), bearer=f["pat"])[0] == 400


def test_the_worker_processes_the_message_and_mails_the_owner(fbapp, monkeypatch):  # noqa: F811
    from corvo import aws_lambda

    f = fbapp
    on(f, monkeypatch)
    sent, alerts = [], []

    class Mailer:
        site = "https://heycorvo.test"

        def send_plain(self, to, subject, text):
            sent.append((to, subject, text))

    monkeypatch.setattr(aws_lambda, "report_mailer", lambda: Mailer())
    monkeypatch.setattr(aws_lambda, "alert", lambda s, m: alerts.append((s, m)))
    done = {"id": "20261217-120000-abcd", "lesson": "es-0001", "status": "done",
            "message": "Said 1 of 1 right.", "items": [],
            "summary": rc.summarize([], {"bleed": 0}),
            "quality": {"audio_s": 60, "words": 3, "pieces": [], "speed": 1.0}}  # fmt: skip
    seen = {}

    def fake_process(cfg, store, lesson, rid, **kw):
        seen.update(lesson=lesson, rid=rid, region=kw["region"], guard=kw["guard"]())
        return rc.Outcome(rc.DONE, "ok", done)

    monkeypatch.setattr(rc, "process", fake_process)
    body = {"course": f["course"], "recording": {"lesson": "es-0001", "id": done["id"]}}
    out = aws_lambda.work({"Records": [{"body": json.dumps(body)}]})
    assert out[f["course"]]["status"] == "done"
    assert seen["lesson"] == "es-0001" and seen["guard"].ok
    [(to, subject, text)] = sent
    assert to == PAT and "es-0001" in subject
    assert f"https://heycorvo.test/c/{f['course']}#recording=es-0001" in text
    assert alerts == []

    # A crash: the record says so, Alex is told, the message isn't retried.
    rec = {**done, "status": "queued", "audio_key": "x"}
    rc.write_record(aws_lambda.course_cfg(f["course"]), f["store"], rec)

    def boom(*a, **kw):
        raise RuntimeError("ffmpeg exploded")

    monkeypatch.setattr(rc, "process", boom)
    out = aws_lambda.work({"Records": [{"body": json.dumps(body)}]})
    assert out[f["course"]]["status"] == "failed"
    assert alerts and "ffmpeg exploded" in alerts[0][1]
    cfg = aws_lambda.course_cfg(f["course"])
    assert rc.read_record(cfg, f["store"], "es-0001", done["id"])["status"] == "failed"


def test_the_flag_is_set_from_the_cli(fbapp, monkeypatch, tmp_path):  # noqa: F811
    from typer.testing import CliRunner

    from corvo.cli import app as cli
    from tests.test_accounts import BUCKET, TABLE

    monkeypatch.chdir(tmp_path)
    (tmp_path / "corvo.toml").write_text(
        f'[storage]\nurl = "s3://{BUCKET}/data"\nregion = "{REGION}"\n'
    )
    out = CliRunner().invoke(cli, ["accounts", "recordings", PAT, "on", "--table", TABLE])
    assert out.exit_code == 0, out.output
    assert fbapp["acc"].user(PAT)["recordings"] is True
    CliRunner().invoke(cli, ["accounts", "recordings", PAT, "off", "--table", TABLE])
    assert "recordings" not in fbapp["acc"].user(PAT)


def test_the_mic_test_page_and_its_result(fbapp):  # noqa: F811
    f = fbapp
    status, html, _ = f["req"]("GET", "/labs/mic-test")
    assert status == 200 and "Lock-screen mic test" in html and "MediaRecorder" in html
    result = {"verdict": "❌ Recording stopped", "elapsed_s": 130.2, "captured_s": 41.0}
    assert f["req"]("POST", "/labs/mic-test/result", result)[0] == 401
    status, out, _ = f["req"]("POST", "/labs/mic-test/result", result, bearer=f["pat"])
    assert status == 200 and out == {"saved": True}
    [key] = [k for k in f["store"].keys("labs/mic-test/")]
    doc = json.loads(f["store"].get(key))
    assert doc["email"] == PAT and doc["result"]["captured_s"] == 41.0
