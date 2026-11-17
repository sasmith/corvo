"""Courses (learner × language): isolation, config layering, adopt, manifest feed, cost log."""

import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from corvo import cost, manifest
from corvo.cli import app
from corvo.config import ConfigError, FeedConfig, load_config
from corvo.feed import build_feed, feed_xml
from corvo.state import LearnerState

from .conftest import FIXTURE

SHARED = """\
out_dir = "legacy-out"

[lesson]
pause_multiplier = 1.3

[state]
path = "{tmp}/legacy-state.db"
review_items = 4

[feed]
title = "Shared title"
bucket = "lessons"
prefix = "legacy-prefix"
site_dir = "legacy-site"

[tts]
provider = "espeak"
cache_dir = "{tmp}/tts"

[llm]
cache_dir = "{tmp}/llm"
"""


def run(*args: str, ok: bool = True) -> str:
    result = CliRunner().invoke(app, list(args))
    if ok:
        assert result.exit_code == 0, result.output
    else:
        assert result.exit_code != 0, result.output
    return result.output


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CORVO_COURSE", raising=False)
    monkeypatch.delenv("COMENIUS_COURSE", raising=False)
    (tmp_path / "corvo.toml").write_text(SHARED.format(tmp=tmp_path), encoding="utf-8")
    return tmp_path


@pytest.fixture
def fr_lesson(script, tmp_path):
    """The fixture lesson relabeled as French (state doesn't need a French syllabus)."""
    path = tmp_path / "fr-0001.json"
    path.write_text(script.model_copy(update={"id": "fr-0001", "lang": "fr"}).model_dump_json())
    return path


# -- state: one lesson counter per language -------------------------------------------


def test_other_languages_lessons_dont_bring_reviews_due(script, tmp_path):
    st = LearnerState(tmp_path / "state.db")
    st.record_lesson(script)
    due_before = st.due("es", limit=100)
    for n in (1, 2, 3):
        fr = script.model_copy(update={"id": f"fr-{n:04d}", "lang": "fr"})
        assert st.record_lesson(fr) == n  # French counts from 1
    assert st.next_seq("es") == 2 and st.next_seq("fr") == 4
    assert st.due("es", limit=100) == due_before  # still "due next es lesson", no earlier
    nxt = script.model_copy(update={"id": "es-0002", "review": st.due_review_items("es", 3)})
    assert st.record_lesson(nxt) == 2


def _snapshot(db_path):
    db = sqlite3.connect(db_path)
    items = db.execute("SELECT id, first_seq, stage, due_seq FROM items ORDER BY id").fetchall()
    exp = db.execute("SELECT * FROM exposures ORDER BY item_id, lesson_seq, role").fetchall()
    db.close()
    return items, exp


def test_migration_renumbers_a_mixed_language_database(script, tmp_path):
    """A database written with one counter for every language (es #1, fr #2, es #3)
    is renumbered per language, with each item's schedule kept relative to the lesson
    that set it."""
    path = tmp_path / "state.db"
    st = LearnerState(path)
    st.record_lesson(script)
    st.record_lesson(script.model_copy(update={"id": "fr-0001", "lang": "fr"}))
    st.record_lesson(
        script.model_copy(update={"id": "es-0002", "review": st.due_review_items("es", 3)})
    )
    expected = _snapshot(path)

    # Rewrite it the way the old code numbered it: global seq 1, 2, 3.
    db = sqlite3.connect(path)
    anchors = dict(
        db.execute(
            "SELECT item_id, MAX(lesson_seq) FROM exposures WHERE role IN ('new','review') "
            "GROUP BY item_id"
        ).fetchall()
    )
    old = {("es", 1): 1, ("fr", 1): 2, ("es", 2): 3}
    for iid, lang, first, due in db.execute("SELECT id, lang, first_seq, due_seq FROM items"):
        if due is not None:
            due += old[(lang, anchors[iid])] - anchors[iid]
        db.execute(
            "UPDATE items SET first_seq = ?, due_seq = ? WHERE id = ?",
            (old.get((lang, first), first), due, iid),
        )
    rows = db.execute(
        "SELECT e.item_id, e.lesson_seq, e.role, i.lang FROM exposures e JOIN items i "
        "ON i.id = e.item_id"
    ).fetchall()
    db.execute("DELETE FROM exposures")
    db.executemany(
        "INSERT INTO exposures VALUES (?,?,?)", [(i, old[(lg, s)], r) for i, s, r, lg in rows]
    )
    db.execute("ALTER TABLE lessons DROP COLUMN lang_seq")
    db.commit()
    db.close()
    assert _snapshot(path) != expected

    migrated = LearnerState(path)
    assert _snapshot(path) == expected
    assert [lsn.seq for lsn in migrated.lessons("es")] == [1, 2]
    assert [lsn.seq for lsn in migrated.lessons("fr")] == [1]


# -- config layering ----------------------------------------------------------------------


def test_course_commands_are_registered():
    import typer

    commands = typer.main.get_command(app).commands
    assert "cost" in commands
    assert {"add", "list", "adopt"} <= set(commands["course"].commands)


def test_course_settings_layer_over_shared_ones(workdir):
    run("course", "add", "learner-es", "--lang", "es")
    course_toml = workdir / "courses" / "learner-es" / "course.toml"
    course_toml.write_text(
        course_toml.read_text() + "\n[lesson]\nline_translations = true\npause_multiplier = 1.8\n"
    )
    cfg = load_config(course="learner-es")
    root = Path("courses") / "learner-es"  # relative to the working directory, like other paths
    assert cfg.course == "learner-es" and cfg.lang == "es"
    assert cfg.state.path == root / "state.db"
    assert (cfg.out_dir, cfg.specs_dir, cfg.lessons_dir) == (
        root / "out",
        root / "specs",
        root / "lessons",
    )
    assert cfg.feed.site_dir == root / "site" and cfg.cost_log == root / "cost.jsonl"
    # Per course: pacing override, own feed prefix and GUIDs. Shared: bucket, caches, review.
    assert cfg.lesson.pause_multiplier == 1.8 and cfg.lesson.line_translations
    assert cfg.feed.prefix not in ("", "legacy-prefix") and len(cfg.feed.prefix) >= 16
    assert cfg.feed.guid_prefix == "comenius-learner-es"
    assert cfg.feed.bucket == "lessons" and cfg.tts.cache_dir == workdir / "tts"
    assert cfg.state.review_items == 4

    legacy = load_config()  # no course: exactly the old layout
    assert legacy.course is None and str(legacy.out_dir) == "legacy-out"
    assert legacy.feed.prefix == "legacy-prefix" and legacy.feed.guid_prefix == "comenius"
    assert legacy.lesson.pause_multiplier == 1.3


def test_unknown_course_and_bad_names_are_errors(workdir):
    with pytest.raises(ConfigError, match="No course"):
        load_config(course="nobody-es")
    with pytest.raises(ConfigError, match="lowercase"):
        load_config(course="../escape")
    assert "No course 'nobody-es'" in run("--course", "nobody-es", "state", "show", ok=False)


# -- isolation through the CLI ----------------------------------------------------------


def test_two_courses_two_languages_keep_separate_state_and_schedules(
    workdir, script, fr_lesson, monkeypatch
):
    run("course", "add", "alex-es", "--lang", "es")
    run("course", "add", "alex-fr", "--lang", "fr")

    assert "lesson #1" in run("--course", "alex-es", "state", "add", str(FIXTURE))
    for n in (1, 2, 3):  # three French lessons...
        path = workdir / f"fr-{n}.json"
        path.write_text(fr_lesson.read_text().replace("fr-0001", f"fr-000{n}"))
        assert f"lesson #{n}" in run("--course", "alex-fr", "state", "add", str(path))
    # ...leave the Spanish course's lessons and review schedule alone.
    es = LearnerState(workdir / "courses" / "alex-es" / "state.db")
    fr = LearnerState(workdir / "courses" / "alex-fr" / "state.db")
    assert [lsn.id for lsn in es.lessons("es")] == ["es-0001"] and es.lessons("fr") == []
    assert [lsn.id for lsn in fr.lessons("fr")] == ["fr-0001", "fr-0002", "fr-0003"]
    assert es.next_seq("es") == 2
    assert len(es.due("es", limit=100)) == len(script.dialog) + len(script.new_words)
    assert not (workdir / "legacy-state.db").exists()

    # The language comes from the course; a lesson in another language is refused.
    assert "Course: alex-es (es)" in run("--course", "alex-es", "state", "show")
    run("--course", "alex-es", "state", "add", str(fr_lesson), ok=False)
    run("--course", "alex-es", "queue", "list", "--lang", "fr", ok=False)

    # Planning writes into the course, from its own state; CORVO_COURSE selects too.
    monkeypatch.setenv("CORVO_COURSE", "alex-es")
    out = run("plan", "--topic", "at the market")
    spec = workdir / "courses" / "alex-es" / "specs" / "es-0002.yaml"
    assert spec.exists() and "--course alex-es generate" in out
    assert "llanta" in spec.read_text()

    listed = run("course", "list")
    assert "alex-es" in listed and "alex-fr" in listed and "3 lesson(s)" in listed


# -- adopt --------------------------------------------------------------------------------


def test_adopt_moves_todays_files_into_a_course_and_keeps_the_feed(workdir, script):
    LearnerState(workdir / "legacy-state.db").record_lesson(script)
    for name in ("specs/es-0001.yaml", "lessons/es-0001.json", "legacy-out/es-0001/meta.json"):
        (workdir / name).parent.mkdir(parents=True, exist_ok=True)
        (workdir / name).write_text("{}")
    (workdir / "legacy-site").mkdir()

    dry = run("course", "adopt", "--dry-run")
    assert "Would move" in dry and (workdir / "specs").exists()
    assert not (workdir / "courses" / "alex-es" / "course.toml").exists()

    run("course", "adopt")
    root = workdir / "courses" / "alex-es"
    assert not (workdir / "specs").exists() and not (workdir / "legacy-state.db").exists()
    assert (root / "specs" / "es-0001.yaml").exists() and (root / "lessons").is_dir()
    assert (root / "out" / "es-0001" / "meta.json").exists() and (root / "site").is_dir()
    cfg = load_config(course="alex-es")
    assert cfg.feed.prefix == "legacy-prefix" and cfg.feed.guid_prefix == "comenius"
    assert cfg.feed.title == "Shared title"
    assert "Lessons: 1 (last: es-0001)" in run("--course", "alex-es", "state", "show")
    run("course", "adopt", ok=False)  # already exists


# -- feed from the manifest -----------------------------------------------------------------


def _fake_rendered(out_dir, lid, title="A lesson"):
    lesson = out_dir / lid
    lesson.mkdir(parents=True)
    (lesson / "lesson.mp3").write_bytes(b"x" * 1234)
    (lesson / "lesson.pdf").write_bytes(b"%PDF")
    meta = {"id": lid, "title": title, "setting": "", "lang": "es", "duration_s": 61.0}
    meta |= {"chapters": [], "rendered_at": "2026-10-20T10:00:00+00:00"}
    (lesson / "meta.json").write_text(json.dumps(meta))
    return meta


def test_feed_comes_from_the_manifest_and_course_guids(tmp_path):
    out = tmp_path / "out"
    _fake_rendered(out, "es-0001")
    _fake_rendered(out, "es-0002")
    # No manifest yet (rendered before it existed): built once from the lesson dirs.
    entries = manifest.load(out)
    assert [e["id"] for e in entries] == ["es-0001", "es-0002"]
    assert (out / manifest.MANIFEST).exists() and entries[0]["files"]["lesson.mp3"] == 1234

    # From then on the manifest is the episode list, without scanning.
    (out / "es-0003").mkdir()
    (out / "es-0003" / "meta.json").write_text(json.dumps({"id": "es-0003"}))
    cfg = FeedConfig(guid_prefix="comenius-learner-es", site_dir=tmp_path / "site")
    feed = build_feed(out, cfg.site_dir, cfg, "https://cdn.example/p").read_text()
    assert '<guid isPermaLink="false">comenius-learner-es-es-0001</guid>' in feed
    assert 'length="1234"' in feed and "es-0003" not in feed
    assert (cfg.site_dir / "es-0002.mp3").exists() and (cfg.site_dir / "es-0002.pdf").exists()
    # The XML needs only manifest entries (as on Lambda, with lessons in S3).
    xml = feed_xml(entries, FeedConfig(), "https://x")
    assert '<guid isPermaLink="false">comenius-es-0002</guid>' in xml


# -- cost log ------------------------------------------------------------------------------


def test_generation_reports_token_usage(script, tmp_path):
    from types import SimpleNamespace

    from corvo.config import LLMConfig
    from corvo.generate import Generator
    from corvo.llm import APIBackend

    from .test_generate import FakeClient, lesson_data, make_spec

    client = FakeClient([lesson_data(script)], [[]])
    create = client.messages.create

    def with_usage(**kwargs):
        response = create(**kwargs)
        response.usage = SimpleNamespace(input_tokens=1000, output_tokens=200)
        return response

    client.messages.create = with_usage
    gen = Generator(LLMConfig(cache_dir=tmp_path, model="m"), backend=APIBackend(client))
    _, report = gen.generate(make_spec())
    assert report.usage == [{"model": "m", "input_tokens": 1000, "output_tokens": 200}] * 2
    _, cached = gen.generate(make_spec())
    assert cached.usage == []  # a cache hit costs nothing


def test_next_in_a_course_logs_costs_and_builds_its_feed(workdir, script, monkeypatch):
    from .conftest import every_drill
    from .test_generate import FAKE_CLAUDE, lesson_data, main_forms_only

    fake = workdir / "claude"
    fake.write_text(
        FAKE_CLAUDE.replace(
            '"structured_output": out}',
            '"structured_output": out, "total_cost_usd": 0.01, '
            '"usage": {"input_tokens": 500, "output_tokens": 50}}',
        )
    )
    fake.chmod(0o755)
    lesson = workdir / "lesson.json"
    # One drill of every FSI type, so the faked model passes whatever the planner asks for;
    # lesson 2 recycles lesson 1's point (greetings), so a review drill on it too.
    faked = every_drill(script, reviews=("es.a1.greetings",))
    lesson.write_text(json.dumps(main_forms_only(lesson_data(faked))))
    monkeypatch.setenv("FAKE_CLAUDE_LESSON", str(lesson))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(workdir / "calls.jsonl"))
    with (workdir / "corvo.toml").open("a") as f:
        f.write(f'backend = "claude-code"\nclaude_binary = "{fake}"\n')  # into [llm]
    run("course", "add", "learner-es")

    out = run("--course", "learner-es", "next", "--count", "2")

    root = workdir / "courses" / "learner-es"
    assert "Made 2 lesson(s)." in out
    assert (root / "specs" / "es-0002.yaml").exists() and (
        root / "lessons" / "es-0002.json"
    ).exists()
    assert not (workdir / "specs").exists() and not (workdir / "lessons").exists()
    assert [e["id"] for e in manifest.load(root / "out")] == ["es-0001", "es-0002"]

    entries = cost.read(root / "cost.jsonl")
    llm = [e for e in entries if e["kind"] == "llm"]
    assert len(llm) == 4 and {e["course"] for e in entries} == {"learner-es"}  # 2 x (gen + review)
    assert llm[0]["input_tokens"] == 500 and llm[0]["cost_usd"] == 0.01
    tts = [e for e in entries if e["kind"] == "tts"]
    assert tts and tts[0]["provider"] == "espeak" and tts[0]["characters"] > 100
    summary = run("--course", "learner-es", "cost")
    assert "2,000 in / 200 out tokens, 4 call(s), 2 lesson(s), $0.04 reported" in summary

    cfg = load_config(course="learner-es")
    feed = build_feed(cfg.out_dir, cfg.feed.site_dir, cfg.feed, "https://cdn.example/learner")
    assert "comenius-learner-es-es-0002" in feed.read_text()
    assert feed.resolve().parent == (root / "site").resolve()
