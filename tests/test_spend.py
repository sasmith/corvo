"""Monthly spending caps (spend.py) in the dispatcher, the worker and run_course, with
fake costs in the cost logs."""

import json
import re
from datetime import UTC, datetime

import pytest

from corvo import cloud, spend
from corvo.config import SpendConfig
from tests.test_accounts import table  # noqa: F401 (fixture)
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


@pytest.fixture
def owned(lambda_env, table, monkeypatch):  # noqa: F811
    """lambda_env with the accounts table: learner-es belongs to pat@example.com."""
    from tests.test_accounts import TABLE

    aws_lambda, *_ = lambda_env
    monkeypatch.setenv("COMENIUS_ACCOUNTS_TABLE", TABLE)
    monkeypatch.setattr(aws_lambda, "_accounts", None)
    acc = aws_lambda.accounts_table()
    acc.set_owner("learner-es", "pat@example.com")
    acc.put_user("pat@example.com", ["learner-es"])
    return aws_lambda, acc


def test_an_accounts_own_cap_pauses_its_scheduled_run(owned, monkeypatch, fake_generate):  # noqa: F811
    """An account's cap_usd (`corvo spend cap`) overrides [spend] account_monthly_usd ($10)
    for the scheduled run, both lower and higher."""
    aws_lambda, acc = owned
    sent = []
    monkeypatch.setattr(aws_lambda, "alert", lambda subject, msg: sent.append(subject))
    cfg = aws_lambda.course_cfg("learner-es")
    store = cloud._store(cfg)
    put_costs(store, "learner-es", [llm(3.0)])  # under the default cap, over Pat's own
    acc.set_user_field("pat@example.com", "cap_usd", 2)

    assert aws_lambda.dispatch({})["learner-es"] == {"queued": 0, "reason": "capped"}
    status = cloud.read_status(cfg, store)
    assert status["status"] == cloud.CAPPED and "pat@example.com" in status["reason"]
    assert sent == ["Corvo: spending cap reached (pat@example.com)"]

    put_costs(store, "learner-es", [llm(6.0), llm(4.5)])  # over the default $10
    acc.set_user_field("pat@example.com", "cap_usd", 25)
    assert aws_lambda.dispatch({})["learner-es"]["queued"] == 2
    assert cloud.read_status(cfg, store)["status"] == cloud.OK


def test_spend_check_fails_open_when_the_spend_cannot_be_read(lambda_env, monkeypatch):  # noqa: F811
    """CURRENT BEHAVIOUR, FAIL-OPEN (aws_lambda.spend_guard: "never stops lessons over
    bookkeeping"): when this month's spend can't be read, the caps are not checked and
    the run goes ahead, even for an account already over its cap. Pinned so a change
    either way is deliberate; whether it should fail closed is Alex's call."""
    aws_lambda, *_ = lambda_env
    store = cloud._store(aws_lambda.course_cfg("learner-es"))
    put_costs(store, "learner-es", [llm(6.0), llm(4.5)])  # $10.50 > the $10 account cap
    assert aws_lambda.dispatch({})["learner-es"]["reason"] == "capped"  # readable: paused

    def unreadable(*a, **k):
        raise RuntimeError("storage unreachable")

    monkeypatch.setattr(spend, "read_spend", unreadable)
    assert aws_lambda.spend_guard() is None
    out = aws_lambda.dispatch({})["learner-es"]
    assert out["queued"] == 2 and out["reason"] != "capped"


def test_spend_cap_command_sets_and_clears_an_accounts_cap(aws, table, tmp_path, monkeypatch):  # noqa: F811
    """`corvo spend cap <email> <usd|default>` and the spend report that shows it."""
    from typer.testing import CliRunner

    from corvo.accounts import Accounts
    from corvo.cli import app as cli
    from corvo.storage import S3Storage
    from tests.test_accounts import TABLE
    from tests.test_cloud import BUCKET, REGION

    monkeypatch.chdir(tmp_path)
    toml = f'[storage]\nurl = "s3://{BUCKET}/data"\nregion = "{REGION}"\n'
    (tmp_path / "corvo.toml").write_text(toml)
    acc = Accounts(table)
    acc.put_user("pat@example.com", [])
    run = CliRunner().invoke

    out = run(cli, ["spend", "cap", "Pat@Example.com", "25", "--table", TABLE])
    assert out.exit_code == 0, out.output
    assert "cap $25.00 a month" in out.output
    assert acc.user("pat@example.com")["cap_usd"] == 25  # the address is normalised
    acc.set_owner("pat-es", "pat@example.com")
    put_costs(S3Storage(BUCKET, "data", client=aws), "pat-es", [llm(30.0)])
    out = run(cli, ["spend", "--table", TABLE])
    assert out.exit_code == 0, out.output
    assert re.search(r"pat@example\.com +\$ *30\.00 of \$25\.00 +CAPPED", out.output), out.output
    out = run(cli, ["spend", "cap", "pat@example.com", "default", "--table", TABLE])
    assert out.exit_code == 0 and "cap default a month" in out.output
    assert "cap_usd" not in acc.user("pat@example.com")
    assert run(cli, ["spend", "cap", "pat@example.com", "lots", "--table", TABLE]).exit_code != 0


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


# -- ElevenLabs: characters within the prepaid quota cost $0 (docs/ACCOUNTS.md) ------


def test_elevenlabs_overage_fields():
    from corvo.cost import elevenlabs_overage

    within = elevenlabs_overage(1000, {"character_count": 5000, "character_limit": 100_000})
    assert within == {"quota_used": 5000, "quota_limit": 100_000, "overage_characters": 0}
    # This render took the count from 99,600 to 100,400: only 400 are past the quota.
    crossing = elevenlabs_overage(
        800,
        {
            "character_count": 100_400,
            "character_limit": 100_000,
            "reset": "2027-01-01T00:00:00+00:00",
        },
    )
    assert crossing["overage_characters"] == 400
    assert crossing["quota_reset"] == "2027-01-01T00:00:00+00:00"
    past = elevenlabs_overage(800, {"character_count": 150_000, "character_limit": 100_000})
    assert past["overage_characters"] == 800
    assert elevenlabs_overage(800, {}) == {}  # unreadable: no field, priced in full


def test_elevenlabs_priced_by_overage_only():
    base = {"kind": "tts", "provider": "elevenlabs", "characters": 1000}
    assert spend.entry_usd(base) == pytest.approx(0.30)  # quota unknown: in full
    assert spend.entry_usd({**base, "overage_characters": 0}) == 0.0
    assert spend.entry_usd({**base, "overage_characters": 400}) == pytest.approx(0.12)
    # Extras' entries (kind "extra") follow the same rule; other providers don't.
    assert spend.entry_usd({**base, "kind": "extra", "overage_characters": 0}) == 0.0
    polly = {"kind": "tts", "provider": "polly", "characters": 1000, "overage_characters": 0}
    assert spend.entry_usd(polly) == pytest.approx(0.03)


def test_log_tts_records_quota_and_caps_ignore_prepaid(tmp_path, monkeypatch):
    from corvo import cost
    from corvo.config import Config

    cfg = Config(course="c1", cost_log=tmp_path / "cost.jsonl")
    monkeypatch.setattr(
        cost,
        "_read_elevenlabs_quota",
        lambda: {"character_count": 2000, "character_limit": 100_000, "reset": "R"},
    )
    cost.log_tts(cfg, "es-0001", {"elevenlabs": 2000, "polly": 1000})
    entries = cost.read(tmp_path / "cost.jsonl")
    el = next(e for e in entries if e["provider"] == "elevenlabs")
    assert el["characters"] == 2000  # usage stays visible
    assert (el["quota_used"], el["quota_limit"], el["quota_reset"]) == (2000, 100_000, "R")
    assert el["overage_characters"] == 0
    assert "quota_used" not in next(e for e in entries if e["provider"] == "polly")
    month = entries[0]["at"][:7]
    assert spend.course_spend(entries, month)["tts"] == pytest.approx(0.03)  # Polly only


def test_elevenlabs_quota_reads_subscription(monkeypatch):
    from corvo import health

    class R:
        status_code = 200

        def json(self):
            return {
                "character_count": 10,
                "character_limit": 100,
                "next_character_count_reset_unix": 1798761600,
            }

    monkeypatch.setenv("ELEVENLABS_API_KEY", "xi-test")
    monkeypatch.setattr(health, "_get", lambda url, key: R())
    q = health.elevenlabs_quota()
    assert q == {
        "character_count": 10,
        "character_limit": 100,
        "reset": "2027-01-01T00:00:00+00:00",
    }

    def boom(url, key):
        raise OSError("offline")

    monkeypatch.setattr(health, "_get", boom)
    assert health.elevenlabs_quota() is None
    monkeypatch.delenv("ELEVENLABS_API_KEY")
    assert health.elevenlabs_quota() is None
