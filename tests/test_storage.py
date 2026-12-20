"""Durable storage: S3 (through moto) and local directories, for state, outputs, and TTS."""

import boto3
import pytest
from moto import mock_aws

from corvo import manifest
from corvo.config import Config, StateConfig, StorageConfig, TTSConfig
from corvo.courses import course_state
from corvo.render import render_lesson
from corvo.storage import LocalStorage, S3Storage, StorageError, open_storage

BUCKET = "comenius-test"


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield client


def _exercise(store):
    assert store.get("a/b.txt") is None and not store.exists("a/b.txt")
    store.put("a/b.txt", b"hello")
    store.put("a/c/d.json", b"{}")
    store.put("z.txt", b"z")
    assert store.get("a/b.txt") == b"hello" and store.exists("a/b.txt")
    assert store.keys("a/") == ["a/b.txt", "a/c/d.json"]
    store.put("a/b.txt", b"again")
    assert store.get("a/b.txt") == b"again"


def test_s3_storage_under_a_prefix(s3):
    store = S3Storage(BUCKET, "/private/", client=s3)
    _exercise(store)
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET)["Contents"]]
    assert sorted(keys) == ["private/a/b.txt", "private/a/c/d.json", "private/z.txt"]
    head = s3.head_object(Bucket=BUCKET, Key="private/a/c/d.json")
    assert head["ContentType"] == "application/json"


def test_s3_access_denied_names_the_profile(s3, monkeypatch):
    """Running as the wrong AWS profile (e.g. a work one) says so, instead of a botocore
    traceback; other errors pass through."""
    from botocore.exceptions import ClientError

    store = S3Storage(BUCKET, "data", client=s3)

    def refuse(code):
        def call(**kwargs):
            raise ClientError({"Error": {"Code": code, "Message": "no"}}, "GetObject")

        return call

    monkeypatch.setenv("AWS_PROFILE", "softmax")
    monkeypatch.setattr(s3, "get_object", refuse("AccessDenied"))
    with pytest.raises(
        StorageError, match=r"reading s3://comenius-test/data/x as AWS_PROFILE=softmax"
    ):
        store.get("x")
    monkeypatch.setattr(s3, "head_object", refuse("403"))
    with pytest.raises(StorageError, match="checking"):
        store.exists("x")
    monkeypatch.setattr(s3, "put_object", refuse("SlowDown"))
    with pytest.raises(ClientError):
        store.put("x", b"1")


def test_local_storage(tmp_path):
    store = open_storage(f"file://{tmp_path / 'store'}")
    assert isinstance(store, LocalStorage)
    _exercise(store)
    with pytest.raises(StorageError):
        store.put("../outside", b"")


def _course_cfg(tmp_path, local: str, **over) -> Config:
    root = tmp_path / local
    return Config(
        course="learner-es",
        out_dir=root / "out",
        cost_log=root / "cost.jsonl",
        state=StateConfig(path=root / "state.db"),
        tts=TTSConfig(cache_dir=root / "tts"),
        storage=StorageConfig(url=f"s3://{BUCKET}/prod", region="us-east-1"),
        **over,
    )


def test_state_round_trips_through_s3(s3, script, tmp_path):
    first = _course_cfg(tmp_path, "run1")
    with course_state(first) as st:
        st.record_lesson(script)
    assert s3.head_object(Bucket=BUCKET, Key="prod/courses/learner-es/state.db")

    # A fresh machine (e.g. the next Lambda invocation) starts from the stored state.
    second = _course_cfg(tmp_path, "run2")
    assert not second.state.path.exists()
    with course_state(second) as st:
        assert [lsn.id for lsn in st.lessons("es")] == ["es-0001"]
        st.record_lesson(script.model_copy(update={"id": "es-0002"}))
    with course_state(_course_cfg(tmp_path, "run3")) as st:
        assert [lsn.seq for lsn in st.lessons("es")] == [1, 2]


def test_state_is_saved_even_when_the_run_fails(s3, script, tmp_path):
    with pytest.raises(RuntimeError), course_state(_course_cfg(tmp_path, "a")) as st:
        st.record_lesson(script)
        raise RuntimeError("render failed")
    with course_state(_course_cfg(tmp_path, "b")) as st:
        assert len(st.lessons("es")) == 1


@pytest.mark.real_audio
def test_render_uploads_lessons_and_shares_the_tts_cache(s3, script, tmp_path):
    first = render_lesson(
        script, _course_cfg(tmp_path, "run1"), provider="espeak", pdf=False, anki=False
    )
    assert first.tts_characters["espeak"] > 100
    store = S3Storage(BUCKET, "prod", client=s3)
    assert "courses/learner-es/out/es-0001/lesson.mp3" in store.keys("courses/learner-es/out/")
    clips = store.keys("tts/espeak/")
    assert clips and all(k.endswith((".wav", ".json")) for k in clips)

    # Another machine, empty local cache and outputs: every clip comes from S3.
    cfg2 = _course_cfg(tmp_path, "run2")
    second = render_lesson(script, cfg2, provider="espeak", pdf=False, anki=False)
    assert second.tts_characters == {}
    assert second.timeline.duration_s == first.timeline.duration_s

    # A second lesson rendered on a third machine is added to the stored manifest.
    other = script.model_copy(update={"id": "es-0002"})
    render_lesson(other, _course_cfg(tmp_path, "run3"), provider="espeak", mp3=False, anki=False)
    stored = tmp_path / "check" / manifest.MANIFEST
    stored.parent.mkdir()
    stored.write_bytes(store.get("courses/learner-es/out/manifest.json"))
    assert [e["id"] for e in manifest.load(stored.parent)] == ["es-0001", "es-0002"]


def test_without_storage_nothing_leaves_the_machine(script, tmp_path):
    cfg = Config(state=StateConfig(path=tmp_path / "s.db"))
    with course_state(cfg) as st:
        st.record_lesson(script)
    assert cfg.storage.url is None and (tmp_path / "s.db").exists()
