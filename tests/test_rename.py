"""Corvo was called Comenius: the old package, config file names and env vars still work."""

import importlib
import pickle
import warnings

import pytest

import corvo.aws_lambda
import corvo.intake.setup
import corvo.schema
from corvo.config import env, find_config, load_config, shared_settings


def test_comenius_package_is_an_alias_for_corvo():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        old = importlib.import_module("comenius.aws_lambda")
        import comenius.intake.setup as old_setup
        from comenius.schema import LessonScript
    assert old is corvo.aws_lambda
    # The deployed stack's handler names: comenius.aws_lambda.{work,dispatch,api}
    assert old.work is corvo.aws_lambda.work and old.dispatch and old.api
    assert old_setup is corvo.intake.setup
    assert LessonScript is corvo.schema.LessonScript
    # A pickle made before the rename names comenius.schema; it loads as the corvo class.
    stored = pickle.dumps(LessonScript, protocol=0).replace(b"corvo.schema", b"comenius.schema")
    assert b"comenius.schema" in stored
    assert pickle.loads(stored) is corvo.schema.LessonScript


def test_config_falls_back_to_comenius_toml_with_a_notice(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert find_config() is None and shared_settings() == {}
    (tmp_path / "comenius.toml").write_text('[feed]\ntitle = "old"\n')
    (tmp_path / "comenius.local.toml").write_text("")
    assert load_config().feed.title == "old"
    assert find_config("corvo.local.toml").name == "comenius.local.toml"
    err = capsys.readouterr().err
    assert "mv comenius.toml corvo.toml" in err and err.count("comenius.toml corvo") == 1
    (tmp_path / "corvo.toml").write_text('[feed]\ntitle = "new"\n')
    assert load_config().feed.title == "new"
    assert capsys.readouterr().err == ""


def test_default_feed_title_is_corvo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = load_config()
    assert cfg.feed.title == "Corvo"
    assert cfg.feed.guid_prefix == "comenius"  # stored in podcast apps: unchanged


@pytest.mark.parametrize(
    ("corvo", "comenius", "expected"),
    [("new", "old", "new"), (None, "old", "old"), (None, None, "default")],
)
def test_env_prefers_corvo_then_comenius(monkeypatch, corvo, comenius, expected):
    for name, value in (("CORVO_X_TEST", corvo), ("COMENIUS_X_TEST", comenius)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert env("X_TEST", "default") == expected
