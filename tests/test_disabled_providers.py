"""`[tts] disabled_providers`: a voice service turned off on purpose (Azure, 2026-11-30,
its free account ran out). Casting, narrators and the English-homograph clips leave it
out from the start; the start-of-run key check never calls it and never alerts; `cloud
status` says "disabled (config)"; the settings page shows its voices as turned off."""

from pathlib import Path

import pytest

from corvo import cloud, health
from corvo.config import Config, TTSConfig, shared_settings
from corvo.course_settings import pool_voices
from corvo.reactions import weights_view
from corvo.tts import TTSError
from corvo.voices import DISABLED, REUSE_PITCH, cast_for, pool_gaps, pool_providers
from tests.test_tts_auth_fallback import (  # noqa: F401 (fixtures)
    AZURE_AND_ESPEAK,
    AZURE_NARRATOR,
    _cfg,
    _store,
    _tts,
    aws,
    fake_generate,
)

CLOUD = Path(__file__).resolve().parents[1] / "infra" / "corvo.cloud.toml"
EVERY = {"azure", "polly", "elevenlabs"}  # every key present


def _cloud(lang: str) -> Config:
    """The deployed settings (infra/corvo.cloud.toml) for a course in `lang`, with Azure
    turned off (as `disabled_providers = ["azure"]` there would)."""
    shared = shared_settings(CLOUD)
    tts = {**shared.get("tts", {}), "disabled_providers": ["azure"]}
    return Config.model_validate({**shared, "tts": tts, "lang": lang})


def test_the_deployed_config_keeps_every_provider_on():
    """Available but off: Alex is fixing the Azure account instead (2026-11-30)."""
    shared = shared_settings(CLOUD)
    tts = Config.model_validate({**shared, "lang": "es"}).tts
    assert tts.disabled_providers == []
    assert not any(tts.disabled(p) for p in ("azure", "polly", "elevenlabs"))


def test_disabled_is_a_skip_reason_and_names_are_normalized(monkeypatch):
    monkeypatch.setenv("AZURE_SPEECH_KEY", "a-key-that-would-work")
    tts = TTSConfig(provider="pool", disabled_providers=[" Azure "])
    assert tts.disabled_providers == ["azure"]
    usable, skipped = pool_providers(tts)
    assert "azure" not in usable and skipped["azure"] == DISABLED == "disabled (config)"


@pytest.mark.parametrize("lang", ["es", "ja"])
def test_casting_leaves_azure_out_for_every_lesson(script, lang):
    """es and ja keep a narrator and both genders without Azure; no lesson is cast with
    an Azure voice even when the caller says Azure is available."""
    tts = _cloud(lang).tts
    assert pool_gaps(tts, lang, EVERY - {"azure"}) == set()
    seen = set()
    for n in range(40):
        s = script.model_copy(update={"id": f"{lang}-{n:04d}", "lang": lang})
        cast = cast_for(s, tts, available=EVERY)
        assert str(cast["narrator"]) == "polly:Ruth"
        assert all(ref.provider != "azure" for ref in cast.values())
        seen |= {str(ref) for role, ref in cast.items() if role != "narrator"}
    assert seen  # a real choice of voices, not one fallback


def test_the_narrator_skips_a_disabled_first_choice(script):
    tts = TTSConfig(provider="pool", narrators=[AZURE_NARRATOR, "polly:Ruth"],
                    disabled_providers=["azure"])  # fmt: skip
    assert str(cast_for(script, tts, available=EVERY)["narrator"]) == "polly:Ruth"


def _two_men(script, lang: str):
    speakers = [
        s.model_copy(update={"voice_role": r})
        for s, r in zip(script.speakers, ["male_1", "male_2"], strict=True)
    ]
    return script.model_copy(update={"lang": lang, "speakers": speakers})


def test_ja_two_men_reuse_the_one_male_voice_pitch_shifted(script):
    """ja keeps both genders without Azure, but only one man (ElevenLabs George): a
    dialog with two men casts him twice, the second pitch-shifted, instead of failing
    at render after the text was paid for."""
    tts = _cloud("ja").tts
    for n in range(10):
        s = _two_men(script, "ja").model_copy(update={"id": f"ja-{n:04d}"})
        cast = cast_for(s, tts, available=EVERY)
        assert cast["male_1"].voice == cast["male_2"].voice == "JBFqnCBsd6RMkjVDRZzb"
        assert cast["male_1"].pitch == 1.0 and cast["male_2"].pitch == REUSE_PITCH["male"]
        assert str(cast["male_2"]) == "elevenlabs:JBFqnCBsd6RMkjVDRZzb"  # reactions: plain


def test_two_voices_are_still_two_voices(script):
    """With a second voice of the gender in the pool nobody is reused."""
    cast = cast_for(_two_men(script, "es"), _cloud("es").tts, available=EVERY)
    assert cast["male_1"].voice != cast["male_2"].voice
    assert {cast["male_1"].pitch, cast["male_2"].pitch} == {1.0}


def test_a_reused_voice_renders_pitch_shifted(
    aws,  # noqa: F811
    tmp_path,
    script,
    monkeypatch,
):
    """End to end: a scheduled run whose dialog has two men and a pool with one male
    voice makes the lesson; meta.json records the shift; the clips differ but last
    the same."""
    import json
    import shutil
    import wave

    from corvo.generate import GenerationReport, Generator
    from corvo.tts import ClipCache, VoiceRef

    if not shutil.which("espeak-ng"):
        pytest.skip("needs espeak-ng")
    two_men = _two_men(script, "es")

    def generate(self, spec, *, use_cache=True, review=True):
        return two_men.model_copy(update={"id": spec.id}), GenerationReport(
            attempts=1, accepted=True, usage=[]
        )

    monkeypatch.setattr(Generator, "__init__", lambda self, cfg, backend=None, exemplars=None: None)
    monkeypatch.setattr(Generator, "generate", generate)
    tts = _tts(tmp_path, AZURE_AND_ESPEAK)
    tts.disabled_providers = ["azure"]  # one male voice left: espeak es-419
    result = cloud.run_course(_cfg(tmp_path, tts), s3_client=aws, force=True,
                              notify=lambda s, m: None)  # fmt: skip
    assert result.status == cloud.OK
    meta = json.loads(_store(aws).get(f"courses/alex-es/out/{result.lesson}/meta.json"))
    assert meta["voices"]["male_1"] == meta["voices"]["male_2"] == "espeak:es-419"
    assert meta["voice_pitch"] == {"male_2": REUSE_PITCH["male"]}

    male = VoiceRef(provider="espeak", voice="es-419")
    cache = ClipCache(tts, {"male_1": male, "male_2": male.model_copy(update={"pitch": 0.92})})
    plain, shifted = cache.clip("male_1", "es", "Hola"), cache.clip("male_2", "es", "Hola")
    assert plain.read_bytes() != shifted.read_bytes()

    def seconds(p):
        with wave.open(str(p)) as w:
            return w.getnframes() / w.getframerate()

    assert abs(seconds(plain) - seconds(shifted)) < 0.05
    assert set(cache.cast) == {"male_1", "male_2"}  # the plain twin stays out of meta


def test_zh_has_no_voices_without_azure():
    """Every zh pool voice is Azure (Polly Zhiyu was left out on purpose): with Azure off
    a zh course has no dialog voices of either gender. Reported, not papered over."""
    tts = _cloud("zh").tts
    assert {v.provider for v in tts.pool_voices() if v.lang == "zh"} == {"azure"}
    assert pool_gaps(tts, "zh", EVERY - {"azure"}) == {"female zh voice", "male zh voice"}


def test_casting_weights_for_disabled_voices_are_ignored(script):
    tts = TTSConfig(provider="pool", disabled_providers=["azure"],
                    voice_weights={"azure:es-MX-DaliaNeural": 2.0})  # fmt: skip
    for n in range(30):
        s = script.model_copy(update={"id": f"es-{n:04d}"})
        assert str(cast_for(s, tts, available=EVERY)["female_1"]).startswith("polly:")


def test_short_homographs_use_the_speakers_own_voice():
    assert TTSConfig().homograph_voices("es")  # Dalia/Jorge when Azure is on
    assert TTSConfig(disabled_providers=["azure"]).homograph_voices("es") == {}


# -- no key check, no alert, status says disabled ------------------------------------


def test_probe_never_calls_a_disabled_provider(monkeypatch):
    called = []
    monkeypatch.setattr(health, "_probe_azure", lambda region: called.append("azure"))
    monkeypatch.setattr(health, "_probe_polly", lambda region: called.append("polly"))
    found = health.probe(TTSConfig(disabled_providers=["azure"]), {"azure", "polly"})
    assert called == ["polly"] and "azure" not in {*found.down, *found.ok, *found.unknown}


def test_status_line_says_disabled_whatever_was_recorded(aws):  # noqa: F811
    store = _store(aws)
    down = {"azure": "Azure TTS 401"}
    health.note_run(store, course="alex-es", lesson="es-0027", unavailable={}, working=set(),
                    down=down, now="2026-11-19T03:37:00+00:00")  # fmt: skip
    h = health.read_health(store)
    assert health.describe(h, ["azure", "polly"])[1].startswith("  Azure: down since")
    lines = health.describe(h, ["azure", "polly"], {"azure"})
    assert lines[1] == "  Azure: disabled (config)"


def test_scheduled_run_with_azure_disabled_checks_no_key_and_sends_no_alert(
    aws,  # noqa: F811
    tmp_path,
    fake_generate,  # noqa: F811
    monkeypatch,
):
    """Azure's key is dead too, but it's turned off: no key check, no synthesis request,
    no alert, and the lesson is made from the rest of the pool."""
    import shutil

    if not shutil.which("espeak-ng"):
        pytest.skip("needs espeak-ng")
    monkeypatch.setenv("AZURE_SPEECH_KEY", "dead-key")
    checked = []
    monkeypatch.setattr(health, "_probe_azure", lambda region: checked.append(1) or "401")
    tts = _tts(tmp_path, AZURE_AND_ESPEAK)
    tts.disabled_providers = ["azure"]
    sent = []
    result = cloud.run_course(_cfg(tmp_path, tts), s3_client=aws, force=True,
                              notify=lambda s, m: sent.append(s))  # fmt: skip
    assert result.status == cloud.OK
    assert checked == [] and sent == []
    store = _store(aws)
    assert "azure" not in health.read_health(store).get("providers", {})
    import json

    meta = json.loads(store.get(f"courses/alex-es/out/{result.lesson}/meta.json"))
    assert all(not v.startswith("azure:") for v in meta["voices"].values())
    assert "recast" not in meta  # planned without Azure, not recast mid-run


def test_a_language_left_without_voices_fails_before_the_llm(
    aws,  # noqa: F811
    tmp_path,
    fake_generate,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setenv("AZURE_SPEECH_KEY", "dead-key")
    monkeypatch.setattr(health, "_probe_azure", lambda region: 1 / 0)
    tts = _tts(tmp_path, AZURE_AND_ESPEAK[:2])  # Azure voices only (zh's situation)
    tts.disabled_providers = ["azure"]
    sent = []
    with pytest.raises(TTSError, match=r"No female es voice, male es voice in the es voice "
                       r"pool with Azure disabled \(config"):  # fmt: skip
        cloud.run_course(_cfg(tmp_path, tts), s3_client=aws, force=True,
                         notify=lambda s, m: sent.append(s))  # fmt: skip
    assert fake_generate == [] and sent == []  # nothing spent, nothing alerted


# -- the settings page --------------------------------------------------------------


def test_settings_page_marks_disabled_voices_off_and_ignores_their_weights():
    cfg = Config(
        lang="es",
        tts=TTSConfig(
            provider="pool",
            disabled_providers=["azure"],
            exclude_voices=["azure:es-MX-LibertoNeural"],
        ),
    )
    voices = pool_voices(cfg)
    off = {v["ref"] for v in voices if v["off"]}
    assert off and all(r.startswith("azure:") for r in off)
    assert all(not v["off"] for v in voices if v["ref"].startswith("polly:"))
    # The course's own exclusion is kept for when Azure comes back.
    assert {v["ref"]: v["excluded"] for v in voices}["azure:es-MX-LibertoNeural"] is True
    snap = {"reactions": [{"target": "voice:azure:es-MX-DaliaNeural", "value": "up", "at": 1},
                          {"target": "voice:polly:Mia", "value": "up", "at": 1}],
            "voice_reset_at": 0}  # fmt: skip
    view = {w["ref"]: w for w in weights_view(voices, snap, 2)}
    assert view["azure:es-MX-DaliaNeural"]["weight"] == 1.0
    assert view["azure:es-MX-DaliaNeural"]["off"] is True
    assert view["polly:Mia"]["off"] is False
    # The endpoint test (GET /courses/<c>/settings) is in test_feedback.py, by its fixtures.
