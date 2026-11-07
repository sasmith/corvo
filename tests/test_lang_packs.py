"""Language packs (langs/pack.py): bundled packs, storage overrides and new packs, the
schema's checks, hooks, and `corvo langs`. Equivalence with the code they replaced is
test_lang_packs_golden.py."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from typer.testing import CliRunner

from corvo.cli import app
from corvo.config import Config
from corvo.langs import get_language, pack
from corvo.storage import LocalStorage

BUNDLED = Path(pack.__file__).resolve().parent.parent / "data" / "langs"

FR = {
    "code": "fr",
    "name": "French",
    "status": "beta",
    "requester": "learner@example.com",
    "dialect": "fr-FR",
    "word_lists": {"articles": ["le", "la", "les", "un", "une", "des"]},
    "buildup": {"bound_words": ["@articles"]},
    "noun_cue": {
        "leading": "word",
        "reject": ["@articles"],
        "issue": "gender_cue_has_article",
        "message": "gender drill cue {cue} must be a bare noun",
    },
    "voices": {
        "pool": [{"provider": "azure", "voice": "fr-FR-DeniseNeural", "gender": "female"}],
        "elevenlabs_accent_tag": "[Parisian accent]",
    },
    "prompts": {"review_checks": "agreement, liaison. "},
}


@pytest.fixture
def store(tmp_path) -> LocalStorage:
    s = LocalStorage(tmp_path / "storage")
    pack.use_store(s)
    return s


def put(store: LocalStorage, key: str, data: dict | str | bytes) -> None:
    if isinstance(data, dict):
        data = json.dumps(data, ensure_ascii=False)
    store.put(key, data.encode() if isinstance(data, str) else data)


def test_bundled_packs_validate_and_are_enabled():
    assert pack.bundled_codes() == ["es", "ja", "zh"]
    es, zh = pack.load_pack("es"), pack.load_pack("zh")
    assert es is not None and zh is not None
    assert (es.status, zh.status) == ("enabled", "enabled")
    assert zh.hooks.tokenizer == "jieba" and zh.hooks.romanizer == "pinyin"
    assert es.hooks.syllables == "spanish" and es.hooks.romanizer is None
    assert pack.pack_source("es") == "package"
    ja = pack.load_pack("ja")  # Japanese: in beta for Alex until he enables it
    assert ja is not None and (ja.status, ja.requester) == ("beta", "admin@example.com")
    assert (ja.hooks.tokenizer, ja.hooks.romanizer) == ("fugashi", "furigana")


def test_a_code_without_a_pack_gets_the_default():
    lng = get_language("fr")
    assert lng.name == "French" and lng.pack.status == "disabled"
    assert lng.prompt_drills == get_language("es").prompt_drills  # Spanish-style prompts
    assert lng.syllables("bonjour") is None and not lng.bound_words


def test_storage_adds_a_pack_without_a_redeploy(store):
    from corvo.intake.web import languages

    put(store, "langs/fr.json", FR)
    lng = get_language("fr-FR")
    assert lng.pack.status == "beta" and lng.pack.requester == "learner@example.com"
    assert lng.name == "French" and lng.default_dialect == "fr-FR"
    assert lng.review_checks == "agreement, liaison. "
    assert lng.prompt_drills == get_language("es").prompt_drills  # the rest from default.json
    assert lng.noun_cue_error("le chat")[0] == "gender_cue_has_article"
    assert lng.noun_cue_error("chat") is None
    assert not lng.can_start(["Je", "vois", "le", "chat."], 3)
    cfg = Config()
    fr = [v for v in cfg.tts.pool if v.lang == "fr"]
    assert [v.voice for v in fr] == ["fr-FR-DeniseNeural"]
    assert cfg.tts.elevenlabs_accent_tags == {"es": "[Mexican accent]", "fr": "[Parisian accent]"}
    assert "fr" not in languages()  # beta: not in everyone's picker (L2 offers it)
    put(store, "langs/fr.json", {**FR, "status": "enabled", "requester": ""})
    pack.clear_cache()
    assert languages() == {"es": "Spanish", "fr": "French", "zh": "Chinese (Mandarin)"}


def test_storage_overrides_the_bundled_pack_and_is_cached(store, monkeypatch):
    es = json.loads((BUNDLED / "es.json").read_text())
    put(store, "langs/es.json", {**es, "name": "Castellano"})
    assert get_language("es").name == "Castellano"
    assert pack.pack_source("es") == "storage"
    put(store, "langs/es.json", {**es, "name": "Español"})
    assert get_language("es").name == "Castellano"  # cached for a minute
    now = pack.time.monotonic()
    monkeypatch.setattr(pack.time, "monotonic", lambda: now + pack.STORAGE_TTL_S + 1)
    assert get_language("es").name == "Español"
    lng = get_language("es")
    assert get_language("es") is lng  # unchanged pack: the same object


def test_an_invalid_storage_pack_falls_back_to_the_bundled_one(store, caplog):
    put(store, "langs/es.json", {"code": "es", "name": "Spanish", "status": "beta"})
    put(store, "langs/xx.json", b"{not json")
    with caplog.at_level(logging.WARNING):
        assert get_language("es").default_dialect == "es-MX"
        assert pack.load_pack("xx") is None
    assert "beta pack needs its requester" in caplog.text
    assert pack.pack_source("es") == "package"


def test_a_storage_syllabus_overrides_the_bundled_one(store):
    from corvo.syllabus import load_syllabus

    put(store, "langs/fr.json", {**FR, "syllabus": "fr-test"})
    put(
        store,
        "syllabus/fr-test.yaml",
        "language: fr\ndialect: fr-FR\npoints:\n"
        "  - {id: fr.a1.etre, level: A1, title: être, description: To be.}\n",
    )
    assert [p.id for p in load_syllabus("fr").points] == ["fr.a1.etre"]
    assert len(load_syllabus("es").points) > 50  # no storage copy: the bundled one


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"hooks": {"tokenizer": "mecab"}}, "unknown tokenizer hook 'mecab'"),
        ({"buildup": {"bound_words": ["@nope"]}}, "'@nope' names no list"),
        ({"requester": ""}, "beta pack needs its requester"),
        ({"status": "live"}, "status"),
        ({"colour": "blue"}, "colour"),
    ],
)
def test_the_schema_rejects_bad_packs(change, error):
    with pytest.raises(ValueError, match=error):
        pack.parse_pack({**FR, **change})


def test_a_pack_must_be_stored_under_its_code():
    with pytest.raises(ValueError, match="stored as 'it'"):
        pack.parse_pack(FR, "it")


def test_hooks_are_composed_in_front_of_language():
    zh = get_language("zh")
    assert zh.has_pinyin and zh.pdf_fonts and zh.pdf_word_note == "Pinyin"
    assert zh.join(zh.words("我想喝咖啡。")) == "我想喝咖啡。"
    assert [p for p in zh.ruby("你好", "nǐ hǎo") if p[1]] == [("你", "nǐ"), ("好", "hǎo")]
    es = get_language("es")
    assert not es.has_pinyin and es.pdf_fonts is None and es.syllables("hola") == 2
    with pytest.raises(NotImplementedError):
        es.ruby("hola")


def test_langs_check_push_list_show(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "corvo.toml").write_text(f'[storage]\nurl = "{tmp_path / "storage"}"\n')
    path = tmp_path / "fr.json"
    path.write_text(json.dumps(FR))
    syl = tmp_path / "fr.yaml"
    syl.write_text(
        "language: fr\ndialect: fr-FR\npoints:\n"
        "  - {id: fr.a1.etre, level: A1, title: être, description: To be.}\n"
    )
    runner = CliRunner()
    r = runner.invoke(app, ["langs", "check", str(path), "--syllabus", str(syl)])
    assert r.exit_code == 0, r.output
    assert "ok: fr French [beta for learner@example.com]" in r.output
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**FR, "hooks": {"romanizer": "romaji"}}))
    r = runner.invoke(app, ["langs", "check", str(bad)])
    assert r.exit_code == 1 and "unknown romanizer hook 'romaji'" in r.output

    r = runner.invoke(app, ["langs", "push", str(path), "--syllabus", str(syl)])
    assert r.exit_code == 0, r.output
    stored = tmp_path / "storage"
    assert json.loads((stored / "langs" / "fr.json").read_text())["code"] == "fr"
    assert (stored / "syllabus" / "fr.yaml").exists()

    r = runner.invoke(app, ["langs", "list"])
    assert r.exit_code == 0, r.output
    lines = r.output.splitlines()
    assert [ln.split()[0] for ln in lines] == ["es", "fr", "ja", "zh"]
    assert lines[1].endswith("(storage)") and lines[0].endswith("(package)")

    r = runner.invoke(app, ["langs", "show", "fr"])
    assert r.exit_code == 0 and json.loads(r.output)["requester"] == "learner@example.com"
