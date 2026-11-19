"""TTS credit outages: provider errors, pool recasting, alert de-dupe, the credit check."""

import json
import shutil

import boto3
import httpx
import pytest
from moto import mock_aws

from corvo import health, tts
from corvo.config import Config, PoolVoice, TTSConfig
from corvo.storage import S3Storage
from corvo.tts import AzureProvider, ElevenLabsProvider, ProviderUnavailable, TTSError
from corvo.voices import cast_for

QUOTA = {
    "detail": {
        "status": "quota_exceeded",
        "message": "This request exceeds your quota of 10000. You have 12 credits remaining, "
        "while 140 credits are required for this request.",
    }
}


def _reply(status, body=None, headers=None):
    request = httpx.Request("POST", "https://example.test")
    if isinstance(body, dict):
        return httpx.Response(status, json=body, headers=headers, request=request)
    return httpx.Response(status, content=(body or "").encode(), headers=headers, request=request)


# -- provider errors ---------------------------------------------------------------


def test_elevenlabs_quota_is_provider_unavailable(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "xi-test")
    monkeypatch.setattr(tts.httpx, "post", lambda *a, **k: _reply(401, QUOTA))
    with pytest.raises(ProviderUnavailable) as e:
        ElevenLabsProvider("eleven_multilingual_v2").synthesize("Hola", "voice", "es", 1.0)
    assert e.value.provider == "elevenlabs" and "quota_exceeded" in e.value.reason
    assert e.value.kind == tts.QUOTA

    # A bad key drops the provider too (alerted as down, not out of credits).
    bad = {"detail": {"status": "invalid_api_key", "message": "Invalid API key"}}
    monkeypatch.setattr(tts.httpx, "post", lambda *a, **k: _reply(401, bad))
    with pytest.raises(ProviderUnavailable) as e2:
        ElevenLabsProvider("eleven_multilingual_v2").synthesize("Hola", "voice", "es", 1.0)
    assert e2.value.kind == tts.AUTH and "invalid_api_key" in e2.value.reason
    # Anything else is still a real error.
    monkeypatch.setattr(tts.httpx, "post", lambda *a, **k: _reply(422, {"detail": "bad text"}))
    with pytest.raises(TTSError) as e3:
        ElevenLabsProvider("eleven_multilingual_v2").synthesize("Hola", "voice", "es", 1.0)
    assert not isinstance(e3.value, ProviderUnavailable)


def test_azure_retries_429_then_gives_up_as_unavailable(monkeypatch):
    monkeypatch.setenv("AZURE_SPEECH_KEY", "az-test")
    sleeps, replies = [], []
    monkeypatch.setattr(tts, "_sleep", sleeps.append)

    def post(*a, **k):
        return replies.pop(0)

    monkeypatch.setattr(tts.httpx, "post", post)
    azure = AzureProvider("westus2")

    replies[:] = [_reply(429, "", {"Retry-After": "1"}), _reply(200, "RIFF")]
    assert azure.synthesize("Hola", "es-MX-DaliaNeural", "es", 1.0) == b"RIFF"
    assert sleeps == [1.0]

    replies[:] = [_reply(429, "Too many requests")] * AzureProvider.TRIES
    with pytest.raises(ProviderUnavailable, match="429"):
        azure.synthesize("Hola", "es-MX-DaliaNeural", "es", 1.0)

    quota = '{"error":{"code":"403","message":"Out of call volume quota."}}'
    replies[:] = [_reply(403, quota)]
    with pytest.raises(ProviderUnavailable):
        azure.synthesize("Hola", "es-MX-DaliaNeural", "es", 1.0)
    replies[:] = [_reply(401, "bad key")]
    with pytest.raises(ProviderUnavailable) as e:
        azure.synthesize("Hola", "es-MX-DaliaNeural", "es", 1.0)
    assert e.value.kind == tts.AUTH and e.value.reason == "Azure TTS 401: bad key"
    replies[:] = [_reply(400, "bad SSML")]
    with pytest.raises(TTSError) as e:
        azure.synthesize("Hola", "es-MX-DaliaNeural", "es", 1.0)
    assert not isinstance(e.value, ProviderUnavailable)


# -- the pool drops an exhausted provider and the lesson still renders ---------------

ESPEAK_AND_ELEVEN = [
    PoolVoice(provider="espeak", voice="es", lang="es", gender="female"),
    PoolVoice(provider="espeak", voice="es-419", lang="es", gender="male"),
    PoolVoice(provider="elevenlabs", voice="el-female", lang="es", gender="female"),
    PoolVoice(provider="elevenlabs", voice="el-male", lang="es", gender="male"),
]


@pytest.mark.skipif(not shutil.which("espeak-ng"), reason="needs espeak-ng")
def test_pool_recasts_without_an_exhausted_provider(script, tmp_path, monkeypatch):
    from corvo.render import render_lesson

    monkeypatch.setenv("ELEVENLABS_API_KEY", "xi-test")
    calls = []

    def post(url, *a, **k):
        calls.append(url)
        return _reply(401, QUOTA)

    monkeypatch.setattr(tts.httpx, "post", post)
    tcfg = TTSConfig(
        provider="pool", pool=ESPEAK_AND_ELEVEN, narrators=["espeak:en"], cache_dir=tmp_path / "c"
    )
    both = {"espeak", "elevenlabs"}
    # A lesson whose seeded cast includes an ElevenLabs voice.
    for n in range(1, 50):
        lesson = script.model_copy(update={"id": f"es-{n:04d}"})
        if any(r.provider == "elevenlabs" for r in cast_for(lesson, tcfg, available=both).values()):
            break
    cfg = Config(tts=tcfg, out_dir=tmp_path / "out", cost_log=tmp_path / "cost.jsonl")
    result = render_lesson(lesson, cfg, mp3=False, pdf=False, anki=False)

    assert calls, "ElevenLabs was tried first"
    assert set(result.unavailable) == {"elevenlabs"}
    assert result.synthesized_by == {"espeak"}
    meta = json.loads((result.lesson_dir / "meta.json").read_text())
    assert {v.split(":")[0] for v in meta["voices"].values()} == {"espeak"}
    assert meta["voices"]["narrator"] == "espeak:en"  # narrator rule kept
    assert "elevenlabs" in meta["recast"]["dropped"]
    assert any(v.startswith("elevenlabs:") for v in meta["recast"]["planned_voices"].values())


@pytest.mark.skipif(not shutil.which("espeak-ng"), reason="needs espeak-ng")
def test_single_provider_mode_still_fails(script, tmp_path, monkeypatch):
    from corvo.render import render_lesson

    monkeypatch.setenv("ELEVENLABS_API_KEY", "xi-test")
    monkeypatch.setattr(tts.httpx, "post", lambda *a, **k: _reply(401, QUOTA))
    tcfg = TTSConfig(
        provider="elevenlabs",
        voices={"elevenlabs": {"narrator": "n", "female_1": "f", "male_1": "m"}},
        cache_dir=tmp_path / "c",
    )
    cfg = Config(tts=tcfg, out_dir=tmp_path / "out", cost_log=tmp_path / "cost.jsonl")
    with pytest.raises(ProviderUnavailable):
        render_lesson(script, cfg, mp3=False, pdf=False, anki=False)


# -- alert de-dupe through S3 --------------------------------------------------------

BUCKET = "comenius-health-test"


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        yield S3Storage(BUCKET, "data", client=s3)


def test_one_alert_per_provider_per_outage(store):
    down = {"elevenlabs": "ElevenLabs 401 quota_exceeded: ..."}
    first = health.note_run(store, course="learner-es", lesson="es-0003", unavailable=down,
                            working={"polly"})  # fmt: skip
    assert [a.subject for a in first] == [
        "Corvo: ElevenLabs out of credits; lessons continuing without it"
    ]
    # Same outage, another lesson and another course: no new alert.
    assert health.note_run(store, course="learner-es", lesson="es-0004", unavailable=down,
                           working={"polly"}) == []  # fmt: skip
    assert health.note_run(store, course="alex-es", lesson="es-0013", unavailable=down,
                           working=set()) == []  # fmt: skip
    h = health.read_health(store)
    assert h["providers"]["elevenlabs"]["state"] == health.UNAVAILABLE
    assert h["providers"]["elevenlabs"]["last_failure_lesson"] == "alex-es es-0013"
    assert h["last_alert"]["kind"] == "unavailable"

    # Polly working all along: nothing to say. ElevenLabs back: one note, state cleared.
    back = health.note_run(store, course="learner-es", lesson="es-0005", unavailable={},
                           working={"elevenlabs", "polly"})  # fmt: skip
    assert [a.subject for a in back] == ["Corvo: ElevenLabs is working again"]
    assert health.read_health(store)["providers"]["elevenlabs"]["state"] == health.OK
    assert health.note_run(store, course="learner-es", lesson="es-0006", unavailable={},
                           working={"elevenlabs"}) == []  # fmt: skip

    # A new outage alerts again.
    again = health.note_run(store, course="learner-es", lesson="es-0007", unavailable=down,
                            working=set())  # fmt: skip
    assert len(again) == 1

    lines = health.describe(health.read_health(store), ["elevenlabs", "polly", "azure"])
    assert lines[1].startswith("  ElevenLabs: out of credits since")
    assert lines[2].startswith("  Polly: ok")
    assert lines[3] == "  Azure: no outages seen"
    assert lines[-1].startswith("Last quota alert: ") and "out of credits" in lines[-1]


# -- the dispatcher's low-balance check ---------------------------------------------


def _subscription(monkeypatch, *replies):
    queue = list(replies)
    monkeypatch.setattr(health, "_get", lambda url, key: queue.pop(0))
    return queue


def test_low_credit_alert_once_per_dip(store, monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "xi-test")

    def sub(used, limit=100_000):
        return _reply(200, {"tier": "creator", "character_count": used, "character_limit": limit})

    _subscription(monkeypatch, sub(50_000), sub(85_000), sub(90_000), sub(1_000), sub(95_000))
    assert health.check_elevenlabs(store, 0.2) == []  # 50% left
    low = health.check_elevenlabs(store, 0.2)  # 15% left
    assert [a.subject for a in low] == ["Corvo: ElevenLabs credits low (15% left)"]
    assert "15,000 of 100,000" in low[0].message
    assert health.check_elevenlabs(store, 0.2) == []  # still low, already told
    assert health.check_elevenlabs(store, 0.2) == []  # new billing period: reset
    assert len(health.check_elevenlabs(store, 0.2)) == 1  # low again
    h = health.read_health(store)
    assert h["providers"]["elevenlabs"]["subscription"]["character_count"] == 95_000
    assert h["last_alert"]["kind"] == "low_credits"
    assert "5,000 of 100,000 characters left (5%)" in "\n".join(health.describe(h, ["elevenlabs"]))


def test_credit_check_without_user_read_is_noted_not_fatal(store, monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "xi-test")
    denied = {
        "detail": {
            "status": "missing_permissions",
            "message": "The API key you used is missing the permission user_read to execute "
            "this operation.",
        }
    }
    _subscription(monkeypatch, _reply(401, denied))
    assert health.check_elevenlabs(store, 0.2) == []
    sub = health.read_health(store)["providers"]["elevenlabs"]["subscription"]
    assert sub["error"] == health.NO_USER_READ
    assert any("user_read" in line for line in health.describe(health.read_health(store),
                                                               ["elevenlabs"]))  # fmt: skip

    def boom(url, key):
        raise httpx.ConnectError("no network")

    monkeypatch.setattr(health, "_get", boom)
    assert health.check_elevenlabs(store, 0.2) == []  # logged, recorded, not raised
    assert (
        "no network"
        in health.read_health(store)["providers"]["elevenlabs"]["subscription"]["error"]
    )


def test_credit_check_skipped_without_key_or_threshold(store, monkeypatch):
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    monkeypatch.setattr(health, "_get", lambda *a: pytest.fail("no call expected"))
    assert health.check_elevenlabs(store, 0.2) == []
    monkeypatch.setenv("ELEVENLABS_API_KEY", "xi-test")
    assert health.check_elevenlabs(store, 0) == []
