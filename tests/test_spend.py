"""Monthly spending caps (spend.py) in the dispatcher, the worker and run_course, with
fake costs in the cost logs."""

import json
from datetime import UTC, datetime

import pytest

from corvo import cloud, spend
from corvo.config import SpendConfig
from tests.test_cloud import NOW, _cfg, _store, aws, fake_generate, lambda_env  # noqa: F401, F811

MONTH = datetime.now(UTC).strftime("%Y-%m")


def llm(usd_in_opus: float, at: str | None = None) -> dict:
    """A cost-log entry costing `usd_in_opus` at claude-opus-5-5's $4/MTok input."""
    return {
        "at": at or f"{MONTH}-01T00:00:00+00:00",
        "kind": "llm",
        "model": "claude-opus-5-5",
        "input_tokens": int(usd_in_opus / 4 * 1e6),
        "output_tokens": 0,
    }


def put_costs(store, course, entries):
    store.put(
        f"courses/{course}/cost.jsonl", "".join(json.dumps(e) + "\n" for e in entries).encode()
    )


def test_prices():
    opus = {
        "kind": "llm",
        "model": "claude-opus-5-5",
        "input_tokens": 1_000_000,
        "output_tokens": 1_000_000,
        "cache_read_input_tokens": 1_000_000,
        "cache_creation_input_tokens": 1_000_000,
    }
    assert spend.entry_usd(opus) == pytest.approx(4 + 20 + 0.2 + 5)
    sonnet = {
        "kind": "llm",
        "model": "claude-sonnet-5-5",
        "input_tokens": 4353,
        "output_tokens": 9992,
    }
    assert spend.entry_usd(sonnet) == pytest.approx((4353 * 2 + 9992 * 10) / 1e6)
    unknown = {"kind": "llm", "model": "claude-next", "input_tokens": 1_000_000}
    assert spend.entry_usd(unknown) == max(p[0] for p in spend.LLM_PRICES.values())
    assert spend.entry_usd({"kind": "tts", "provider": "polly", "characters": 1_000_000}) == 30
    assert spend.entry_usd({"kind": "tts", "provider": "azure", "characters": 1000}) == 0.016
    assert spend.entry_usd({"kind": "tts", "provider": "elevenlabs", "characters": 1000}) == 0.3
    assert spend.entry_usd({"kind": "tts", "provider": "espeak", "characters": 10**6}) == 0


def test_only_this_months_entries_count():
    entries = [llm(1.0), llm(5.0, at="2020-01-15T00:00:00+00:00"), {"kind": "other"}]
    assert spend.course_spend(entries, MONTH)["llm"] == pytest.approx(1.0)


def test_caps_per_account_and_overall():
    s = spend.Spend(MONTH, owners={"a-es": "a@x", "a-zh": "a@x", "b-es": "b@x"})
    s.courses = {
        "a-es": {"llm": 6, "tts": 0},
        "a-zh": {"llm": 0, "tts": 4.5},
        "b-es": {"llm": 1, "tts": 0},
    }
    cfg = SpendConfig(account_monthly_usd=10, total_monthly_usd=50)
    assert spend.verdict(s, "a-es", cfg).scope == "account"  # 10.5 >= 10
    assert spend.verdict(s, "b-es", cfg).ok
    assert spend.verdict(s, "a-es", cfg, account_cap=20).ok  # the account's own cap
    s.courses["b-es"]["llm"] = 45
    v = spend.verdict(s, "b-es", cfg, account_cap=100)
    assert not v.ok and v.scope == "total" and "all courses" in v.reason


def test_run_course_stops_before_the_llm_when_capped(aws, tmp_path, fake_generate):  # noqa: F811
    _, calls = fake_generate
    no = spend.Verdict(False, "account", 10.2, 10, "a@x")
    result = cloud.run_course(_cfg(tmp_path), s3_client=aws, now=NOW, guard=lambda: no)
    assert result.status == cloud.CAPPED and calls == []
    status = cloud.read_status(_cfg(tmp_path), _store(aws))
    assert status["status"] == cloud.CAPPED and "10.20" in status["reason"]


def test_run_course_stops_before_the_voices_when_the_llm_crossed_the_cap(
    aws,  # noqa: F811
    tmp_path,
    fake_generate,  # noqa: F811
):
    _, calls = fake_generate
    answers = iter([spend.Verdict(True), spend.Verdict(False, "total", 50.1, 50)])
    result = cloud.run_course(_cfg(tmp_path), s3_client=aws, now=NOW, guard=lambda: next(answers))
    assert result.status == cloud.CAPPED and len(calls) == 1
    assert "Contents" not in aws.list_objects_v2(Bucket="comenius-data-test", Prefix="feeds/")
    # What the LLM cost is still in the course's log (synced at the end of the run).
    assert b"claude-test" in _store(aws).get("courses/learner-es/cost.jsonl")


def test_dispatcher_and_worker_pause_a_capped_account_and_alert_once(
    lambda_env,  # noqa: F811
    monkeypatch,
    fake_generate,  # noqa: F811
):
    aws_lambda, sqs, queue = lambda_env
    sent = []
    monkeypatch.setattr(aws_lambda, "alert", lambda subject, msg: sent.append(subject))
    cfg = aws_lambda.course_cfg("learner-es")
    store = cloud._store(cfg)
    put_costs(store, "learner-es", [llm(6.0), llm(4.5)])  # $10.50 > the $10 account cap

    out = aws_lambda.dispatch({})
    assert out["learner-es"] == {"queued": 0, "reason": "capped"}
    status = cloud.read_status(cfg, store)
    assert status["status"] == cloud.CAPPED and "admin@example.com" in status["reason"]
    assert sent == ["Corvo: spending cap reached (admin@example.com)"]
    aws_lambda.dispatch({})
    assert len(sent) == 1  # once a month
    # A queued message from before the cap doesn't spend either.
    _, calls = fake_generate
    out = aws_lambda.work({"Records": [{"body": json.dumps({"course": "learner-es"})}]})
    assert out["learner-es"]["status"] == "capped" and calls == []

    # Raising the cap (or a new month) lets it go on, and clears the pause.
    (aws_lambda.WORK / "corvo.toml").write_text(
        '[tts]\nprovider = "espeak"\n[spend]\naccount_monthly_usd = 20\n'
    )
    out = aws_lambda.dispatch({})
    assert out["learner-es"]["queued"] == 2
    assert cloud.read_status(cfg, store)["status"] == cloud.OK


def test_the_overall_cap_counts_every_course(lambda_env, monkeypatch, fake_generate):  # noqa: F811
    aws_lambda, *_ = lambda_env
    sent = []
    monkeypatch.setattr(aws_lambda, "alert", lambda subject, msg: sent.append(subject))
    store = cloud._store(aws_lambda.course_cfg("learner-es"))
    (aws_lambda.WORK / "corvo.toml").write_text(
        '[tts]\nprovider = "espeak"\n[spend]\naccount_monthly_usd = 1000\ntotal_monthly_usd = 5\n'
    )
    put_costs(store, "alex-es", [llm(5.0)])  # an unscheduled course's spend counts too
    assert aws_lambda.dispatch({})["learner-es"]["reason"] == "capped"
    assert sent == ["Corvo: spending cap reached (total)"]


def test_the_learner_sees_a_calm_note(lambda_env):  # noqa: F811
    aws_lambda, *_ = lambda_env
    from corvo import listened

    cfg = aws_lambda.course_cfg("learner-es")
    store = cloud._store(cfg)
    token = listened.ensure_token(cfg, store)
    cloud.write_status(cfg, store, cloud.CAPPED, reason="monthly spending cap reached")
    aws_lambda._memo.clear()  # a warm container's remembered status
    event = {
        "rawPath": "/courses/learner-es/lessons",
        "requestContext": {"http": {"method": "GET", "path": "/courses/learner-es/lessons"}},
        "headers": {"authorization": f"Bearer {token}"},
    }
    body = json.loads(aws_lambda.api(event)["body"])
    assert body["notice"] == cloud.CAPPED_NOTE
    assert "cap" not in body["notice"] and "$" not in body["notice"]
