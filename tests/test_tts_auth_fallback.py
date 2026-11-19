"""A provider that rejects its key (the 2026-11-19 Azure 401 on es-0027): the pool
recasts, the run alerts once a day, `cloud status` says down; and an accepted lesson
whose render fails is re-rendered by the next run without another LLM call."""

import json
import shutil
from datetime import UTC, datetime

import boto3
import httpx
import pytest
from moto import mock_aws

from corvo import cloud, health, tts
from corvo.config import (
    Config,
    FeedConfig,
    PoolVoice,
    ScheduleConfig,
    StateConfig,
    StorageConfig,
    TTSConfig,
)
from corvo.generate import GenerationReport, Generator
from corvo.storage import S3Storage
from corvo.tts import TTSError

needs_espeak = pytest.mark.skipif(not shutil.which("espeak-ng"), reason="needs espeak-ng")
BUCKET = "comenius-auth-test"
REGION = "us-east-1"
NOW = datetime(2026, 11, 19, 3, 37, tzinfo=UTC)
AZURE_NARRATOR = "azure:en-US-AndrewMultilingualNeural"

AZURE_AND_ESPEAK = [
    PoolVoice(provider="azure", voice="es-MX-DaliaNeural", lang="es", gender="female"),
    PoolVoice(provider="azure", voice="es-MX-JorgeNeural", lang="es", gender="male"),
    PoolVoice(provider="espeak", voice="es", lang="es", gender="female"),
    PoolVoice(provider="espeak", voice="es-419", lang="es", gender="male"),
]
AZURE_ONLY = AZURE_AND_ESPEAK[:2]


def _reply(status, body=""):
    request = httpx.Request("POST", "https://westus2.tts.speech.microsoft.com/cognitiveservices/v1")
    return httpx.Response(status, content=body.encode(), request=request)


@pytest.fixture
def azure_401(monkeypatch):
    """Azure has a key, and every synthesis request is refused with a 401."""
    monkeypatch.setenv("AZURE_SPEECH_KEY", "dead-key")
    calls = []

    def post(url, *a, **k):
        calls.append(url)
        return _reply(401)

    monkeypatch.setattr(tts.httpx, "post", post)
    return calls


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET)
        yield s3


def _store(s3):
    return S3Storage(BUCKET, "data", client=s3)


def _tts(tmp_path, pool, narrators=(AZURE_NARRATOR, "espeak:en")) -> TTSConfig:
    return TTSConfig(
        provider="pool", pool=pool, narrators=list(narrators), cache_dir=tmp_path / "tts"
    )


def _cfg(tmp_path, tcfg, local="run1") -> Config:
    root = tmp_path / local
    return Config(
        course="alex-es",
        out_dir=root / "out",
        specs_dir=root / "specs",
        lessons_dir=root / "lessons",
        cost_log=root / "cost.jsonl",
        state=StateConfig(path=root / "state.db"),
        tts=tcfg,
        storage=StorageConfig(url=f"s3://{BUCKET}/data", region=REGION),
        feed=FeedConfig(bucket=BUCKET, region=REGION, prefix="feeds/secret", title="Alex"),
        schedule=ScheduleConfig(enabled=True),
    )


@pytest.fixture
def fake_generate(monkeypatch, script):
    calls = []

    def generate(self, spec, *, use_cache=True, review=True):
        calls.append(spec.id)
        usage = [{"model": "claude-test", "input_tokens": 6000, "output_tokens": 3000}]
        return script.model_copy(update={"id": spec.id}), GenerationReport(
            attempts=1, accepted=True, usage=usage
        )

    monkeypatch.setattr(Generator, "__init__", lambda self, cfg, backend=None, exemplars=None: None)
    monkeypatch.setattr(Generator, "generate", generate)
    return calls


# -- provider errors -----------------------------------------------------------------


def test_polly_rejected_credentials_are_auth_unavailable():
    class UnrecognizedClientException(Exception):
        response = {"Error": {"Code": "UnrecognizedClientException"}}

    class Client:
        def synthesize_speech(self, **request):
            raise UnrecognizedClientException("The security token included is invalid.")

    polly = tts.PollyProvider.__new__(tts.PollyProvider)
    polly.engine, polly.client = "generative", Client()
    with pytest.raises(tts.ProviderUnavailable) as e:
        polly.synthesize("Hola", "Mia", "es", 1.0)
    assert e.value.kind == tts.AUTH and "UnrecognizedClientException" in e.value.reason


# -- render: an Azure 401 recasts the lesson from the rest of the pool ----------------


@needs_espeak
def test_azure_401_recasts_from_the_rest_of_the_pool(script, tmp_path, azure_401):
    from corvo.render import render_lesson
    from corvo.voices import cast_for

    tcfg = _tts(tmp_path, AZURE_AND_ESPEAK)
    both = {"azure", "espeak"}
    for n in range(1, 50):  # a lesson whose seeded cast has an Azure speaker too
        lesson = script.model_copy(update={"id": f"es-{n:04d}"})
        cast = cast_for(lesson, tcfg, available=both)
        if sum(r.provider == "azure" for r in cast.values()) >= 2:
            break
    cfg = Config(tts=tcfg, out_dir=tmp_path / "out", cost_log=tmp_path / "cost.jsonl")
    result = render_lesson(lesson, cfg, mp3=False, pdf=False, anki=False)

    assert azure_401, "Azure was tried first"
    assert set(result.down) == {"azure"} and set(result.unavailable) == {"azure"}
    assert result.down["azure"].startswith("Azure TTS 401")
    meta = json.loads((result.lesson_dir / "meta.json").read_text())
    assert meta["voices"]["narrator"] == "espeak:en"  # the next narrator preference
    assert {v.split(":")[0] for v in meta["voices"].values()} == {"espeak"}
    assert meta["recast"]["auth_failed"] == ["azure"]
    assert meta["recast"]["planned_voices"]["narrator"] == AZURE_NARRATOR
    # Speakers keep one voice each through the lesson, two speakers never share one.
    speakers = [v for role, v in meta["voices"].items() if role != "narrator"]
    assert len(speakers) == len(set(speakers))


@needs_espeak
def test_known_down_provider_is_left_out_before_casting(script, tmp_path, azure_401):
    """The start-of-run check already found Azure down: no Azure request at all, the
    short-homograph clips included (the speakers' own voices say them)."""
    from corvo.render import render_lesson

    cfg = Config(
        tts=_tts(tmp_path, AZURE_AND_ESPEAK), out_dir=tmp_path / "out",
        cost_log=tmp_path / "cost.jsonl",
    )  # fmt: skip
    result = render_lesson(
        script, cfg, mp3=False, pdf=False, anki=False, down={"azure": "Azure TTS 401"}
    )
    assert azure_401 == []
    assert result.down == {"azure": "Azure TTS 401"}
    meta = json.loads((result.lesson_dir / "meta.json").read_text())
    assert meta["recast"]["dropped"] == {"azure": "Azure TTS 401"}
    assert meta["recast"]["planned_voices"]["narrator"] == AZURE_NARRATOR
    assert meta["voices"]["narrator"] == "espeak:en"


def test_an_empty_pool_fails_clearly(script, tmp_path, azure_401):
    from corvo.render import RecastFailed, render_lesson

    cfg = Config(tts=_tts(tmp_path, AZURE_ONLY), out_dir=tmp_path / "out")
    with pytest.raises(RecastFailed, match="No available (fe)?male es voice") as e:
        render_lesson(script, cfg, mp3=False, pdf=False, anki=False)
    assert "azure" in str(e.value) and set(e.value.down) == {"azure"}


# -- health: down, alerted once a day, shown as down ---------------------------------


@pytest.fixture
def store(aws):
    return _store(aws)


def test_down_is_alerted_once_per_provider_per_day(store):
    down = {"azure": "Azure TTS 401"}
    kw = dict(unavailable=down, working={"espeak"}, down=down,
              remaining={"polly", "elevenlabs"})  # fmt: skip

    def note(course, lesson, now):
        return health.note_run(store, course=course, lesson=lesson, now=now, **kw)

    first = note("alex-es", "es-0027", "2026-11-19T03:37:00+00:00")
    assert [a.subject for a in first] == ["Corvo: Azure TTS rejected the key (401)"]
    assert first[0].message.startswith(
        "Azure TTS rejected the key (401); lessons are using ElevenLabs/Polly until it's fixed."
    )
    assert note("learner-es", "es-0040", "2026-11-19T09:00:00+00:00") == []  # same day
    assert len(note("alex-es", "es-0028", "2026-11-20T03:37:00+00:00")) == 1  # next day

    lines = health.describe(health.read_health(store), ["azure", "espeak"])
    assert lines[1].startswith("  Azure: down since 2026-11-19T03:37:00+00:00: Azure TTS 401")
    assert "last failure 2026-11-20T03:37:00+00:00, alex-es es-0028" in lines[1]

    # A passing key check brings it back, once.
    back = health.note_run(store, course="alex-es", lesson=health.PROBE, unavailable={},
                           working=set(), probed_ok={"azure"})  # fmt: skip
    assert [a.subject for a in back] == ["Corvo: Azure is working again"]
    assert health.read_health(store)["providers"]["azure"]["state"] == health.OK


def test_a_passing_key_check_does_not_clear_out_of_credits(store):
    health.note_run(store, course="c", lesson="l", unavailable={"elevenlabs": "quota"},
                    working=set())  # fmt: skip
    assert health.note_run(store, course="c", lesson=health.PROBE, unavailable={},
                           working=set(), probed_ok={"elevenlabs"}) == []  # fmt: skip
    assert health.read_health(store)["providers"]["elevenlabs"]["state"] == health.UNAVAILABLE


def test_probe(monkeypatch):
    monkeypatch.setenv("AZURE_SPEECH_KEY", "k")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "xi")
    seen = []

    def post(url, **k):
        seen.append(url)
        return _reply(401, "invalid subscription key or wrong API endpoint")

    monkeypatch.setattr(httpx, "post", post)
    no_read = httpx.Response(
        401, json={"detail": {"status": "missing_permissions", "message": "user_read"}},
        request=httpx.Request("GET", "https://api.elevenlabs.io/v1/user"),
    )  # fmt: skip
    monkeypatch.setattr(health, "_get", lambda url, key: no_read)
    monkeypatch.setattr(health, "_probe_polly", lambda region: 1 / 0)  # network trouble
    found = health.probe(TTSConfig(), {"azure", "elevenlabs", "polly", "espeak"})
    assert seen == ["https://westus2.api.cognitive.microsoft.com/sts/v1.0/issueToken"]
    assert found.down == {"azure": "Azure TTS 401: invalid subscription key or wrong API endpoint"}
    assert found.ok == {"elevenlabs"}  # the key works; it just can't read the account
    assert set(found.unknown) == {"polly"}


# -- a scheduled run with Azure's key dead ---------------------------------------------


@needs_espeak
def test_scheduled_run_with_azure_down_falls_back_alerts_once_and_shows_down(
    aws, tmp_path, fake_generate, azure_401, monkeypatch
):
    monkeypatch.setattr(health, "_probe_azure", lambda region: "Azure TTS 401")
    sent = []
    notify = lambda subject, message: sent.append(subject)  # noqa: E731
    cfg = _cfg(tmp_path, _tts(tmp_path, AZURE_AND_ESPEAK))
    result = cloud.run_course(cfg, s3_client=aws, now=NOW, force=True, notify=notify)
    assert result.status == cloud.OK and "without azure: key rejected" in result.message
    assert sent == ["Corvo: Azure TTS rejected the key (401)"]
    assert azure_401 == []  # known before casting: no synthesis request was wasted

    store = _store(aws)
    meta = json.loads(store.get(f"courses/alex-es/out/{result.lesson}/meta.json"))
    assert meta["voices"]["narrator"] == "espeak:en"
    assert meta["recast"]["auth_failed"] == ["azure"]
    status = cloud.read_status(cfg, store)
    assert status["voices_down"] == ["azure"]
    lines = health.describe(health.read_health(store), ["azure", "espeak"])
    assert lines[1].startswith("  Azure: down since ")

    # The next run the same day: still down, no second email.
    second = cloud.run_course(_cfg(tmp_path, cfg.tts, "run2"), s3_client=aws, force=True,
                              notify=notify)  # fmt: skip
    assert second.status == cloud.OK and sent == ["Corvo: Azure TTS rejected the key (401)"]


def test_scheduled_run_fails_before_the_llm_when_the_pool_would_be_empty(
    aws, tmp_path, fake_generate, monkeypatch
):
    monkeypatch.setenv("AZURE_SPEECH_KEY", "dead-key")
    monkeypatch.setattr(health, "_probe_azure", lambda region: "Azure TTS 401")
    sent = []
    cfg = _cfg(tmp_path, _tts(tmp_path, AZURE_ONLY))
    with pytest.raises(TTSError, match=r"No female es voice, male es voice left .* Azure down"):
        cloud.run_course(cfg, s3_client=aws, force=True,
                         notify=lambda s, m: sent.append(s))  # fmt: skip
    assert fake_generate == []  # nothing spent on text that couldn't be voiced
    assert sent == ["Corvo: Azure TTS rejected the key (401)"]


# -- a failed render keeps the accepted lesson; the next run only re-renders ----------


def test_failed_render_keeps_the_lesson_and_the_next_run_rerenders_it(
    aws, tmp_path, fake_generate, monkeypatch
):
    from corvo import render

    real = render.render_lesson
    fail = [True]

    def flaky(script, cfg, **kw):
        if fail[0]:
            raise TTSError("Azure TTS 401:")
        return real(script, cfg, **kw)

    monkeypatch.setattr(render, "render_lesson", flaky)
    espeak = TTSConfig(provider="espeak", cache_dir=tmp_path / "tts")
    store = _store(aws)

    with pytest.raises(TTSError):
        cloud.run_course(_cfg(tmp_path, espeak), s3_client=aws, now=NOW)
    assert fake_generate == ["es-0001"]
    kept = json.loads(store.get("courses/alex-es/pending/es-0001/pending.json"))
    assert kept["lesson"] == "es-0001" and "Azure TTS 401" in kept["error"]
    for name in ("spec.yaml", "script.json", "report.json"):
        assert store.exists(f"courses/alex-es/pending/es-0001/{name}")
    assert [p["lesson"] for p in cloud.pending_renders(_cfg(tmp_path, espeak), store)] == [
        "es-0001"
    ]

    fail[0] = False  # fixed; a new machine, as on Lambda
    result = cloud.run_course(_cfg(tmp_path, espeak, "run2"), s3_client=aws, now=NOW)
    assert result.status == cloud.OK and result.lesson == "es-0001"
    assert "re-rendered, no LLM call" in result.message
    assert fake_generate == ["es-0001"]  # no second generation
    costs = [json.loads(x) for x in store.get("courses/alex-es/cost.jsonl").splitlines()]
    assert [c["lesson"] for c in costs if c["kind"] == "llm"] == ["es-0001"]  # paid once
    assert not store.keys("courses/alex-es/pending/")
    assert cloud.read_status(_cfg(tmp_path, espeak), store)["rerendered"] is True


def test_a_kept_lesson_for_a_changed_plan_is_generated_afresh(
    aws, tmp_path, fake_generate, monkeypatch
):
    from corvo import render

    real = render.render_lesson
    fail = [True]

    def flaky(script, cfg, **kw):
        if fail[0]:
            raise TTSError("boom")
        return real(script, cfg, **kw)

    monkeypatch.setattr(render, "render_lesson", flaky)
    espeak = TTSConfig(provider="espeak", cache_dir=tmp_path / "tts")
    store = _store(aws)
    with pytest.raises(TTSError):
        cloud.run_course(_cfg(tmp_path, espeak), s3_client=aws, now=NOW)
    key = "courses/alex-es/pending/es-0001/pending.json"
    kept = json.loads(store.get(key))
    store.put(key, json.dumps({**kept, "plan_hash": "another-plan"}).encode())

    fail[0] = False
    result = cloud.run_course(_cfg(tmp_path, espeak, "run2"), s3_client=aws, now=NOW)
    assert result.status == cloud.OK and "re-rendered" not in result.message
    assert fake_generate == ["es-0001", "es-0001"]
    assert not store.keys("courses/alex-es/pending/")
