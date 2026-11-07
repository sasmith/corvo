"""The feedback outbox for the Hermes cron (docs/FEEDBACK-AND-LANGUAGES.md, "Outbox cron"):
the service-token endpoint (it reads the outbox and acks entries, nothing else), ack
idempotency, and scripts/hermes/corvo_feedback_outbox.py run against a fake site (an
HTTP server in front of the real handler) and a fake `hermes`."""

import hashlib
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import boto3
import pytest

from tests.test_accounts import KEY, site, table  # noqa: F401 (fixtures)
from tests.test_feedback import fbapp, reply, send, triage  # noqa: F401 (fixtures)
from tests.test_intake_web import app  # noqa: F401 (fixtures)
from tests.test_listened import REGION, aws, web  # noqa: F401 (fixtures)

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "hermes" / "corvo_feedback_outbox.py"
TOKEN = "cvo_outbox_" + "x" * 43
OTHER = "cvo_outbox_" + "y" * 43


def _sha(t):
    return hashlib.sha256(t.encode()).hexdigest()


@pytest.fixture
def box(fbapp, monkeypatch):  # noqa: F811
    """fbapp plus the token's hash in the environment and two approved proposals
    (a feature and a bug) queued in the outbox."""
    from corvo import aws_lambda

    f = fbapp
    monkeypatch.setenv("OUTBOX_TOKEN_SHA256", _sha(TOKEN))
    aws_lambda._memo.clear()
    f["script"]["reply"] = reply(
        {"kind": "feature", "summary": "Verb cards", "details": "Flashcards for verbs"},
        {"kind": "bug", "summary": "Play didn't work", "details": "iPhone, lesson page"},
    )  # fmt: skip
    fid = send(f, {"text": "cards for verbs? also play broke", "course": f["course"],
                   "lesson": "es-0001", "position": "4:31"})[1]["id"]  # fmt: skip
    triage(f, fid)
    for n in (0, 1):
        r = f["req"]("POST", f"/admin/api/feedback/{fid}/approve", {"proposal": n},
                     bearer=f["admin"])  # fmt: skip
        assert r[0] == 200, r
    f["fid"] = fid
    f["call"] = lambda *a, **k: call(*a, **k)
    return f


def call(method, path, body=None, token=TOKEN, query=""):
    """A request with the service token (or `token`) as the bearer."""
    from corvo import aws_lambda

    headers = {"authorization": f"Bearer {token}"} if token else {}
    event = {
        "rawPath": path,
        "rawQueryString": query,
        "requestContext": {"http": {"method": method, "path": path, "sourceIp": "1.2.3.4"}},
        "headers": headers,
    }
    if body is not None:
        event["body"] = json.dumps(body)
    out = aws_lambda.api(event)
    ctype = out["headers"]["content-type"]
    return out["statusCode"], json.loads(out["body"]) if "json" in ctype else out["body"]


# -- the endpoint ------------------------------------------------------------------------


def test_the_token_reads_the_queued_outbox(box):
    status, out = call("GET", "/admin/feedback/outbox")
    assert status == 200
    entries = out["outbox"]
    assert [(e["kind"], e["summary"], e["status"]) for e in entries] == [
        ("feature", "Verb cards", "queued"),
        ("bug", "Play didn't work", "queued"),
    ]
    e = entries[0]
    assert e["feedback"] == box["fid"] and e["id"] == f"{box['fid']}-0"
    assert e["course"] == box["course"] and e["lesson"] == "es-0001"
    assert "Learner: " in e["body"] and "Segment " in e["body"]  # the evidence
    assert set(out) == {"outbox"}  # no feedback items, no stats


def test_the_outbox_takes_the_token_and_nothing_else(box):
    assert call("GET", "/admin/feedback/outbox", token=None)[0] == 401
    assert call("GET", "/admin/feedback/outbox", token=OTHER)[0] == 401
    assert call("GET", "/admin/feedback/outbox", token="cvo_outbox_short")[0] == 401
    assert call("GET", "/admin/feedback/outbox", token=box["admin"])[0] == 401  # a session
    assert call("GET", "/admin/feedback/outbox", token=box["pat"])[0] == 401
    eid = f"{box['fid']}-0"
    assert call("POST", f"/admin/feedback/outbox/{eid}/ack", {"card": "t_abc123"},
                token=box["admin"])[0] == 401  # fmt: skip
    assert box["acc"].outbox_entry(eid)["status"] == "queued"


def test_the_token_opens_no_other_route(box):
    fid, course = box["fid"], box["course"]
    reads = [
        "/admin/api/feedback",
        f"/admin/api/feedback/{fid}",
        "/me",
        f"/feedback/{fid}",
        f"/courses/{course}/lessons",
        f"/courses/{course}/settings",
        f"/courses/{course}/review",
        "/intake",
        "/langs/requests",
    ]
    for path in reads:
        status, out = call("GET", path)
        assert status in (401, 403, 404), (path, status, out)
    writes = [
        (f"/admin/api/feedback/{fid}/approve", {"proposal": 0}),
        (f"/admin/api/feedback/{fid}/reject", {"proposal": 0}),
        (f"/admin/api/feedback/{fid}/edit", {"proposal": 0, "fields": {"summary": "x"}}),
        (f"/admin/api/feedback/{fid}/undo", {}),
        (f"/courses/{course}/settings", {"lesson": {}}),
        (f"/courses/{course}/heard", {"lesson": "es-0001", "heard": True}),
        ("/feedback", {"text": "hi"}),
    ]
    for path, body in writes:
        status, out = call("POST", path, body)
        assert status in (401, 403, 404), (path, status, out)
    # ...and the outbox routes themselves only do what they say.
    assert call("POST", "/admin/feedback/outbox", {})[0] == 405
    assert call("GET", f"/admin/feedback/outbox/{fid}-0/ack")[0] == 405
    assert call("GET", "/admin/feedback/outbox/../../admin/api/feedback")[0] == 404
    assert call("POST", f"/admin/feedback/outbox/{fid}-0/approve", {"card": "t_1"})[0] == 404
    item = box["acc"].feedback(fid)
    assert [p["status"] for p in item["proposals"]] == ["approved", "approved"]


def test_ack_is_exactly_once(box):
    eid, other = f"{box['fid']}-0", f"{box['fid']}-1"
    url = f"/admin/feedback/outbox/{eid}/ack"
    assert call("POST", url, {"card": "not a card"})[0] == 400
    assert call("POST", url, {})[0] == 400
    assert call("POST", url, {"card": "t_ab12cd34; rm"})[0] == 400
    status, out = call("POST", url, {"card": "t_ab12cd34"})
    assert status == 200 and out == {"id": eid, "card": "t_ab12cd34", "acked": True}
    first = box["acc"].outbox_entry(eid)
    assert first["status"] == "carded" and first["card"] == "t_ab12cd34"
    # A retried ack (the cron died after acking, before printing) is a no-op.
    status, out = call("POST", url, {"card": "t_ab12cd34"})
    assert status == 200 and out.get("already") is True
    assert box["acc"].outbox_entry(eid)["carded_at"] == first["carded_at"]
    # A different card for the same entry is refused, and the first one stays.
    status, out = call("POST", url, {"card": "t_ffff0000"})
    assert status == 409 and out["card"] == "t_ab12cd34"
    assert box["acc"].outbox_entry(eid)["card"] == "t_ab12cd34"
    missing = "0" * 32 + "-9"
    assert call("POST", f"/admin/feedback/outbox/{missing}/ack", {"card": "t_ab12cd34"})[0] == 404
    # Carded entries leave the default view; ?all=1 shows them, and so does the admin page.
    assert [e["id"] for e in call("GET", "/admin/feedback/outbox")[1]["outbox"]] == [other]
    every = call("GET", "/admin/feedback/outbox", query="all=1")[1]["outbox"]
    assert {e["id"]: e.get("card") for e in every} == {eid: "t_ab12cd34", other: None}
    admin = box["req"]("GET", "/admin/api/feedback", bearer=box["admin"])[1]["outbox"]
    assert {e["id"]: e.get("card") for e in admin}[eid] == "t_ab12cd34"


def test_revoking_and_rotating(box, monkeypatch):
    from corvo import aws_lambda

    monkeypatch.setenv("OUTBOX_TOKEN_SHA256", f"{_sha(OTHER)},{_sha(TOKEN)}")  # rotation
    aws_lambda._memo.clear()
    assert call("GET", "/admin/feedback/outbox", token=OTHER)[0] == 200
    assert call("GET", "/admin/feedback/outbox")[0] == 200
    monkeypatch.delenv("OUTBOX_TOKEN_SHA256")
    aws_lambda._memo.clear()  # what MEMO_SECONDS does in a warm container
    assert call("GET", "/admin/feedback/outbox")[0] == 401


def test_the_hash_is_reread_from_the_secret(box, monkeypatch):
    """Deployed, the hash comes from the secret on each memo expiry, so dropping it from
    the secret revokes the token without a redeploy; a secret that can't be read fails
    closed."""
    from corvo import aws_lambda

    sm = boto3.client("secretsmanager", region_name=REGION)
    arn = sm.create_secret(
        Name="corvo/api-keys", SecretString=json.dumps({"OUTBOX_TOKEN_SHA256": _sha(OTHER)})
    )["ARN"]
    monkeypatch.setenv("COMENIUS_SECRET_ARN", arn)
    monkeypatch.setenv("OUTBOX_TOKEN_SHA256", _sha(TOKEN))  # stale copy from the cold start
    aws_lambda._memo.clear()
    assert aws_lambda._outbox_token_hashes() == [_sha(OTHER)]
    assert call("GET", "/admin/feedback/outbox", token=OTHER)[0] == 200
    assert call("GET", "/admin/feedback/outbox")[0] == 401
    sm.put_secret_value(SecretId=arn, SecretString=json.dumps({"OTHER": "1"}))
    aws_lambda._memo.clear()
    assert call("GET", "/admin/feedback/outbox", token=OTHER)[0] == 401
    sm.delete_secret(SecretId=arn, ForceDeleteWithoutRecovery=True)
    aws_lambda._memo.clear()
    assert aws_lambda._outbox_token_hashes() == []


# -- the cron script against a fake site and a fake hermes ----------------------------------

FAKE_HERMES = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
state = Path(os.environ["FAKE_HERMES_STATE"])
log = state / "calls.jsonl"
cards = json.loads((state / "cards.json").read_text()) if (state / "cards.json").exists() else {}
args = sys.argv[1:]
stdin = sys.stdin.read() if "-" in args else ""
with log.open("a") as f:
    f.write(json.dumps({"argv": args, "stdin": stdin}) + "\n")
if os.environ.get("FAKE_HERMES_FAIL") and args[:2] == ["kanban", "create"]:
    print("database is locked", file=sys.stderr); sys.exit(1)
if args[:2] == ["kanban", "create"]:
    key = args[args.index("--idempotency-key") + 1]
    tid = cards.get(key) or "t_%08x" % (len(cards) + 0xa0)
    cards[key] = tid
    (state / "cards.json").write_text(json.dumps(cards))
    print(json.dumps({"id": tid, "status": "blocked"}))
elif args[:2] == ["kanban", "block"]:
    blocked = state / "blocked.json"
    done = json.loads(blocked.read_text()) if blocked.exists() else []
    if args[2] in done:
        print("cannot block", file=sys.stderr); sys.exit(1)
    blocked.write_text(json.dumps(done + [args[2]]))
"""


@pytest.fixture
def fake_site(box):
    """An HTTP server that hands each request to aws_lambda.api; `drop_acks` makes acks
    fail with a 502 (the site down between create and ack)."""
    from corvo import aws_lambda

    ctl = {"drop_acks": False, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def _go(self):
            path, _, query = self.path.partition("?")
            n = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(n).decode() if n else None
            ctl["requests"].append((self.command, path))
            if ctl["drop_acks"] and path.endswith("/ack"):
                self.send_response(502)
                self.end_headers()
                return
            event = {
                "rawPath": path,
                "rawQueryString": query,
                "requestContext": {"http": {"method": self.command, "path": path}},
                "headers": {k.lower(): v for k, v in self.headers.items()},
            }
            if body:
                event["body"] = body
            out = aws_lambda.api(event)
            data = out["body"].encode()
            self.send_response(out["statusCode"])
            self.send_header("content-type", out["headers"]["content-type"])
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _go

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ctl["url"] = f"http://127.0.0.1:{server.server_address[1]}"
    yield box, ctl
    server.shutdown()


@pytest.fixture
def cron(fake_site, tmp_path):
    box, ctl = fake_site
    hermes = tmp_path / "hermes"
    hermes.write_text(FAKE_HERMES)
    hermes.chmod(0o755)
    state = tmp_path / "hermes-state"
    state.mkdir()
    env = {
        **os.environ,
        "CORVO_OUTBOX_URL": ctl["url"],
        "CORVO_OUTBOX_TOKEN": TOKEN,
        "CORVO_HERMES": str(hermes),
        "CORVO_NOTIFY_SESSION": "20261022_223813_386e7a",
        "CORVO_OUTBOX_STATE": str(tmp_path / "cron-state"),
        "CORVO_REPO": "/Users/sasmith/code/comenius",
        "FAKE_HERMES_STATE": str(state),
    }

    def run(**extra):
        r = subprocess.run([sys.executable, str(SCRIPT)], env={**env, **extra},
                           capture_output=True, text=True, timeout=60)  # fmt: skip
        assert r.returncode == 0, r.stderr
        return r.stdout

    def calls():
        log = state / "calls.jsonl"
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    return box, ctl, run, calls


def test_the_cron_files_one_blocked_card_per_entry_and_acks_it(cron):
    box, ctl, run, calls = cron
    out = run()
    lines = out.strip().splitlines()
    assert lines == [
        "Filed t_000000a0 (blocked): [feedback] Verb cards",
        "Filed t_000000a1 (blocked): [feedback] Play didn't work",
    ]
    creates = [c for c in calls() if c["argv"][:2] == ["kanban", "create"]]
    assert len(creates) == 2
    argv, body = creates[0]["argv"], creates[0]["stdin"]
    assert argv[2] == "[feedback] Verb cards"
    assert "--triage" not in argv
    opt = {argv[i]: argv[i + 1] for i in range(3, len(argv) - 1) if argv[i].startswith("--")}
    assert opt["--initial-status"] == "blocked"
    assert opt["--idempotency-key"] == f"corvo-feedback-{box['fid']}-0"
    assert opt["--workspace"] == "dir:/Users/sasmith/code/comenius"
    assert opt["--assignee"] == "default"
    # The body: the proposal, the evidence, the admin link and the repo.
    assert "Flashcards for verbs" in body and "Learner: " in body and "Segment " in body
    assert f"/admin/feedback/{box['fid']}" in body and "/Users/sasmith/code/comenius" in body
    # Per card: create, subscribe Alex's chat, then block (so the chat hears the block).
    verbs = [c["argv"][1] for c in calls()]
    assert verbs[:4] == ["create", "notify-subscribe", "notify-subscribe", "block"]
    blocks = [c["argv"] for c in calls() if c["argv"][:2] == ["kanban", "block"]]
    assert blocks[0] == ["kanban", "block", "t_000000a0", "--kind", "needs_input",
                         "Approved feedback proposal — unblock to start"]  # fmt: skip
    subs = [c["argv"] for c in calls() if c["argv"][:2] == ["kanban", "notify-subscribe"]]
    platforms = {(a[2], a[a.index("--platform") + 1], a[a.index("--chat-id") + 1]) for a in subs}
    assert platforms == {
        (t, "local", "20261022_223813_386e7a") for t in ("t_000000a0", "t_000000a1")
    } | {(t, "tui", "agent:main:local:dm:20261022_223813_386e7a")
         for t in ("t_000000a0", "t_000000a1")}  # fmt: skip
    cards = {e["id"]: e["card"] for e in box["acc"].outbox()}
    assert cards == {f"{box['fid']}-0": "t_000000a0", f"{box['fid']}-1": "t_000000a1"}
    # Nothing new: silent, and no hermes calls at all.
    n = len(calls())
    assert run() == ""
    assert len(calls()) == n


def test_a_run_that_dies_before_the_ack_files_no_second_card(cron):
    box, ctl, run, calls = cron
    ctl["drop_acks"] = True
    assert run() == ""  # cards made, acks lost: quiet (one bad run isn't news)
    assert {e["status"] for e in box["acc"].outbox()} == {"queued"}
    ctl["drop_acks"] = False
    lines = run().strip().splitlines()
    assert lines == [
        "Filed t_000000a0 (blocked): [feedback] Verb cards",
        "Filed t_000000a1 (blocked): [feedback] Play didn't work",
    ]
    keys = [c["argv"][c["argv"].index("--idempotency-key") + 1]
            for c in calls() if c["argv"][:2] == ["kanban", "create"]]  # fmt: skip
    assert len(keys) == 4 and len(set(keys)) == 2  # asked twice, same keys -> same cards
    assert {e["card"] for e in box["acc"].outbox()} == {"t_000000a0", "t_000000a1"}


def test_failures_are_quiet_until_they_last_an_hour(cron):
    box, ctl, run, calls = cron
    for _ in range(3):
        assert run(CORVO_OUTBOX_TOKEN=OTHER) == ""
    assert "failing for 4 runs" in run(CORVO_OUTBOX_TOKEN=OTHER)
    assert run(CORVO_OUTBOX_TOKEN=OTHER) == ""  # once per streak
    assert calls() == []  # nothing reached the board
    assert len(run().strip().splitlines()) == 2  # recovered: the backlog is filed
    # The site unreachable counts the same way, and so does a board that won't take cards.
    for _ in range(3):
        assert run(CORVO_OUTBOX_URL="http://127.0.0.1:9") == ""
    assert "failing for 4 runs" in run(CORVO_OUTBOX_URL="http://127.0.0.1:9")


def test_a_board_failure_leaves_the_entry_queued(cron):
    box, ctl, run, calls = cron
    assert run(FAKE_HERMES_FAIL="1") == ""
    assert {e["status"] for e in box["acc"].outbox()} == {"queued"}
    assert not any(p.endswith("/ack") for _, p in ctl["requests"])
    assert len(run().strip().splitlines()) == 2
