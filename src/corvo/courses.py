"""Courses: one learner learning one language.

A course has its own directory under `courses_dir` (default ./courses):

    courses/<name>/
      course.toml   settings that override corvo.toml for this course (lang, feed, pacing)
      state.db      learner state: lessons done, review schedule, queue
      specs/        planned lesson specs
      lessons/      generated lesson scripts and generation reports
      out/          rendered lessons, plus out/manifest.json (the feed's episode list)
      site/         the built podcast site
      cost.jsonl    LLM tokens and TTS characters spent on this course

API keys, voices, the LLM backend, and the TTS and LLM caches stay shared.
Without a course (no --course, CORVO_COURSE, or default_course) the
single-course layout from corvo.toml is used, as before courses existed.
"""

from __future__ import annotations

import json
import secrets
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .config import COURSE_FILE, Config, ConfigError, course_root
from .langs import get_language
from .state import LearnerState
from .storage import download, make_storage, upload


@contextmanager
def course_files(cfg: Config) -> Iterator[None]:
    """With `[storage]` set, download the course's state.db and cost log (the durable
    copy wins) and upload them afterward, even if the run failed partway (lessons
    recorded before the failure stay recorded). Without storage, does nothing. Runs for
    one course must not overlap; on AWS the per-course SQS FIFO group ensures that."""
    store = make_storage(cfg.storage)
    synced = [(cfg.state.path.expanduser(), cfg.storage_key("state.db"))]
    if cfg.cost_log is not None:
        synced.append((Path(cfg.cost_log).expanduser(), cfg.storage_key("cost.jsonl")))
    if store:
        for path, key in synced:
            download(store, key, path)
    try:
        yield
    finally:
        if store:
            for path, key in synced:
                if path.exists():
                    upload(store, path, key)


@contextmanager
def course_state(cfg: Config) -> Iterator[LearnerState]:
    """The course's learner state, synced with durable storage (see course_files)."""
    with course_files(cfg):
        yield LearnerState(cfg.state.path)


def _q(s: str) -> str:
    """A TOML basic string (JSON's escapes are valid TOML)."""
    return json.dumps(s, ensure_ascii=False)


def course_toml(lang: str, title: str, prefix: str, description: str | None = None) -> str:
    """A new course.toml. The [lesson] section starts with the language's own settings
    (Chinese: a slower final-listen target), since corvo.toml's are usually Spanish's."""
    lng = get_language(lang)
    if description is None:
        description = f"Generated audio {lng.name} lessons."
    lesson = lng.course_toml_lesson()
    return (
        "# Settings for this course only; everything else comes from corvo.toml.\n"
        "# Any corvo.toml section can be overridden here ([lesson], [state], [tts], ...).\n"
        f"lang = {_q(lang)}\n"
        "\n[feed]\n"
        f"title = {_q(title)}\n"
        f"description = {_q(description)}\n"
        f"prefix = {_q(prefix)}   # private: the feed URL is the only password\n"
        + ("\n[lesson]\n" + lesson if lesson else "\n# [lesson]\n")
        + "# pause_multiplier = 1.5\n"
        "# line_translations = true\n"
        "# introduce_new_words = true\n"
        "# guideposts = true\n"
        '# grammar_audio = "before_drills"   # or "after_dialog", "end", "off"\n'
    )


def add_course(courses_dir: Path, name: str, lang: str, title: str | None = None) -> Path:
    root = course_root(courses_dir, name)
    path = root / COURSE_FILE
    if path.exists():
        raise ConfigError(f"Course {name!r} already exists ({path})")
    title = title or f"Corvo: {get_language(lang).name} ({name})"
    root.mkdir(parents=True, exist_ok=True)
    path.write_text(course_toml(lang, title, secrets.token_urlsafe(16)), encoding="utf-8")
    return path


@dataclass
class CourseInfo:
    name: str
    lang: str
    lessons: int
    feed_title: str
    root: Path


def list_courses(courses_dir: Path, shared: dict) -> list[CourseInfo]:
    from .config import course_config

    found = []
    for path in sorted(courses_dir.glob(f"*/{COURSE_FILE}")):
        cfg = course_config(shared, path.parent.name)
        state = cfg.state.path.expanduser()
        lessons = len(LearnerState(state).lessons(cfg.lang)) if state.exists() else 0
        found.append(CourseInfo(path.parent.name, cfg.lang, lessons, cfg.feed.title, path.parent))
    return found


@dataclass
class Adoption:
    root: Path
    moves: list[tuple[Path, Path]] = field(default_factory=list)  # (from, to)
    course_file: Path | None = None


def adopt(legacy: Config, courses_dir: Path, name: str, *, dry_run: bool = False) -> Adoption:
    """Move the single-course layout (state, specs, lessons, out, site) into course `name`.

    The new course.toml keeps the feed's prefix, URL, and episode GUIDs, so the
    podcast subscription carries on without duplicate episodes.
    """
    root = course_root(courses_dir, name)
    if (root / COURSE_FILE).exists():
        raise ConfigError(f"Course {name!r} already exists ({root / COURSE_FILE})")
    plan = Adoption(root=root, course_file=root / COURSE_FILE)
    candidates = [
        (legacy.state.path.expanduser(), root / "state.db"),
        (legacy.specs_dir, root / "specs"),
        (legacy.lessons_dir, root / "lessons"),
        (legacy.out_dir, root / "out"),
        (legacy.feed.site_dir, root / "site"),
    ]
    for src, dst in candidates:
        if src.exists():
            if dst.exists():
                raise ConfigError(f"{dst} already exists; move it aside first")
            plan.moves.append((src, dst))
    if dry_run:
        return plan

    root.mkdir(parents=True, exist_ok=True)
    for src, dst in plan.moves:
        shutil.move(src, dst)
    feed = legacy.feed
    keep = [f"guid_prefix = {_q(feed.guid_prefix)}   # the GUIDs subscribers already have"]
    if feed.base_url:
        keep.append(f"base_url = {_q(feed.base_url)}")
    text = course_toml(legacy.lang, feed.title, feed.prefix, feed.description)
    text = text.replace("\n[feed]\n", "\n[feed]\n" + "\n".join(keep) + "\n", 1)
    assert plan.course_file is not None
    plan.course_file.write_text(text, encoding="utf-8")
    return plan
