"""A course made in the app keeps course.toml in storage only; local corvo fetches it."""

import pytest
from typer.testing import CliRunner

from corvo.cli import app
from corvo.config import ConfigError, load_config
from corvo.courses import course_toml
from corvo.storage import LocalStorage

KEY = "courses/app-zh/course.toml"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """A local checkout like Alex's: corvo.toml without [storage]; alex-es (deployed with
    the image) names the storage in its own course.toml; app-zh exists only in storage."""
    for var in ("CORVO_COURSE", "COMENIUS_COURSE", "CORVO_STORAGE_URL", "COMENIUS_STORAGE_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)
    store_dir = tmp_path / "store"
    (tmp_path / "corvo.toml").write_text('[tts]\nprovider = "espeak"\n')
    es = tmp_path / "courses" / "alex-es"
    es.mkdir(parents=True)
    (es / "course.toml").write_text(
        course_toml("es", "Spanish", "es-prefix") + f'\n[storage]\nurl = "{store_dir}"\n'
    )
    store = LocalStorage(store_dir)
    store.put(KEY, course_toml("zh", "Chinese", "feeds/abc").encode())
    return tmp_path, store


def run(*args):
    return CliRunner().invoke(app, list(args))


def test_cloud_status_fetches_an_app_course(setup):
    tmp_path, store = setup
    local = tmp_path / "courses" / "app-zh" / "course.toml"
    assert not local.exists()

    result = run("--course", "app-zh", "cloud", "status")
    assert result.exit_code == 0, result.output
    assert "Course: app-zh" in result.output

    text = local.read_text()
    assert text.startswith(f"# corvo: fetched from {tmp_path / 'store'} (sha256 ")
    assert "source of truth" in text
    assert store.get(KEY).decode() in text
    cfg = load_config(None, "app-zh")
    assert (cfg.lang, cfg.feed.prefix) == ("zh", "feeds/abc")
    assert cfg.storage.url == str(tmp_path / "store")  # carried, since corvo.toml lacks it

    # The app's settings page changes storage: the next run picks it up.
    store.put(KEY, store.get(KEY).replace(b'"Chinese"', b'"Mandarin"'))
    assert load_config(None, "app-zh").feed.title == "Mandarin"
    assert "Mandarin" in local.read_text()

    # A local edit is refused, not silently used.
    local.write_text(local.read_text().replace("Mandarin", "Edited"))
    with pytest.raises(ConfigError, match="edited locally"):
        load_config(None, "app-zh")
    result = run("--course", "app-zh", "cloud", "status")
    assert result.exit_code == 1 and "edited locally" in result.output

    # Deleting the local copy fetches storage's again.
    local.unlink()
    assert load_config(None, "app-zh").feed.title == "Mandarin"


def test_shared_storage_is_used_and_not_copied(setup):
    tmp_path, store = setup
    (tmp_path / "corvo.toml").write_text(f'[storage]\nurl = "{tmp_path / "store"}"\n')
    cfg = load_config(None, "app-zh")
    assert cfg.lang == "zh"
    text = (tmp_path / "courses" / "app-zh" / "course.toml").read_text()
    assert "[storage]" not in text


def test_local_courses_and_missing_ones_are_untouched(setup):
    tmp_path, store = setup
    es = tmp_path / "courses" / "alex-es" / "course.toml"
    before = es.read_text()
    store.put("courses/alex-es/course.toml", b'lang = "fr"\n')  # never consulted
    assert load_config(None, "alex-es").lang == "es"
    assert es.read_text() == before
    with pytest.raises(ConfigError, match="No course 'nope'"):
        load_config(None, "nope")
    assert not (tmp_path / "courses" / "nope").exists()


def test_course_deleted_from_storage(setup):
    tmp_path, store = setup
    load_config(None, "app-zh")
    store.delete(KEY)
    with pytest.raises(ConfigError, match="gone from storage"):
        load_config(None, "app-zh")


def test_unreachable_storage_keeps_the_local_copy(setup, monkeypatch, capsys):
    tmp_path, store = setup
    load_config(None, "app-zh")

    def boom(self, key):
        raise OSError("offline")

    monkeypatch.setattr(LocalStorage, "get", boom)
    assert load_config(None, "app-zh").lang == "zh"
    assert "couldn't check" in capsys.readouterr().err
