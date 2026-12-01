"""Course settings from the app: the ⚙︎ page for a course that already exists.

The page shows the same controls as the intake's plan form (intake.js): where lessons
go on from, topics, English help, time to answer, pacing, lessons waiting, flashcards a
day, and whether a lesson's cards come before or after listening. Saving takes effect
from the next lesson; nothing already made changes.

Where a save goes (all in the shared storage, the data/ prefix):

- [lesson], [schedule] and [review] keys: an app-made course's course.toml lives in
  storage (`courses/<name>/course.toml`), so it's rewritten there, comments kept. A
  course deployed with the image (Alex's own courses) keeps its course.toml in the
  image; its changes go to `courses/<name>/settings.json`, which the Lambdas lay over
  the bundled file (aws_lambda._course_file), so a later deploy doesn't undo them and
  they don't undo the deploy's other edits.
- Where to start and the topics are learner state (state.db), which only the course's
  lesson run may write (runs for one course never overlap; see courses.course_files).
  So they go to `courses/<name>/settings-pending.json` and the next run applies them
  before it plans (`apply_pending`, called from cloud.run_course).

Moving the start re-plans from that point: every point before it counts as known
(assumed, like an intake's placement), and points from it on that were only assumed
known (never taught in a lesson) are taught again. Lessons already made, and points
they taught, stay as they are.
"""

from __future__ import annotations

import json
import logging
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import COURSE_FILE, Config, GrammarAudio
from .intake.proposal import LessonSettings, ReviewSettings, ScheduleSettings
from .intake.setup import set_keys
from .langs import get_language
from .listened import app_title
from .state import LearnerState
from .storage import Storage, download
from .syllabus import load_syllabus

log = logging.getLogger("corvo")

OVERLAY_FILE = "settings.json"
PENDING_FILE = "settings-pending.json"
SECTIONS = ("lesson", "schedule", "review", "tts", "extras")
MAX_TOPICS = 8
NOTE = "Saved. The changes apply from your next lesson; lessons already made stay as they are."

# Speech speed bounds (the settings page's choices, and what feedback may set).
BUILDUP_RATE = (0.7, 1.0)  # [lesson] buildup_rate: the line-by-line part (0.9 default)
MAX_TEMPO = (1.0, 1.15)  # [lesson] max_tempo: the final listen's speed-up (1.0 = none)
MAX_EXCLUDED = 12

# The deployed pool's ElevenLabs voices (infra/corvo.cloud.toml) by id, for people.
ELEVENLABS_NAMES = {
    "CwhRBWXzGAHq8TQ4Fs17": "Roger",
    "EXAVITQu4vr4xnSDxMaL": "Sarah",
    "IKne3meq5aSn9XLyUdCD": "Charlie",
    "XrExE9yKIg1WjnnlVkGX": "Matilda",
    "bIHbv24MWmeRgasZH58o": "Will",
    "cjVigY5qzO86Huf0OWal": "Eric",
}


class SpeechSettings(BaseModel):
    """How fast the voices speak: the build-up and the final 'Listen again'."""

    model_config = ConfigDict(extra="forbid")

    buildup_rate: float = Field(
        ge=BUILDUP_RATE[0], le=BUILDUP_RATE[1], description="Line-by-line speed (0.9 default)."
    )
    max_tempo: float = Field(
        ge=MAX_TEMPO[0], le=MAX_TEMPO[1], description="Final listen speed-up cap (1.0 = none)."
    )


class VoiceSettings(BaseModel):
    """Voices this course never casts ('provider:voice')."""

    model_config = ConfigDict(extra="forbid")

    exclude: list[str] = Field(default_factory=list, max_length=MAX_EXCLUDED)

    @field_validator("exclude")
    @classmethod
    def _refs(cls, refs: list[str]) -> list[str]:
        import re

        out = list(dict.fromkeys(r.strip() for r in refs if r.strip()))
        bad = [r for r in out if not re.fullmatch(r"[a-z]{2,16}:[A-Za-z0-9_.-]{1,64}", r)]
        if bad:
            raise ValueError(f"not provider:voice: {bad}")
        return out


class CourseLessonSettings(LessonSettings):
    """The page's [lesson] keys: an intake's, the romaji in the PDF for a language
    where that's optional (Japanese; None elsewhere, and left unwritten), and where the
    lesson audio explains the grammar (None: unchanged, e.g. from an older page)."""

    romaji: Literal["always", "fade", "off"] | None = Field(
        None, description="Romaji in the PDF: always, fade (off after N5) or off."
    )
    grammar_audio: GrammarAudio | None = Field(
        None,
        description="Where the audio explains the grammar: before_drills, after_dialog, "
        "end or off.",
    )


class CourseReviewSettings(ReviewSettings):
    """The page's [review] keys: an intake's, and what the flashcards favour (None:
    unchanged, e.g. from an older page)."""

    focus: Literal["speaking", "even"] | None = Field(
        None, description="'speaking': favour saying sentences; 'even': lesson order."
    )


class ExtrasSettings(BaseModel):
    """Extra listening (extras.py): how many extras each new lesson brings."""

    model_config = ConfigDict(extra="forbid")

    per_lesson: Literal[0, 1, 2] = Field(description="0 (off), 1 or 2 per lesson.")


class CourseSettings(BaseModel):
    """What the settings page sends (and shows)."""

    model_config = ConfigDict(extra="forbid")

    lesson: CourseLessonSettings
    schedule: ScheduleSettings
    review: CourseReviewSettings
    speech: SpeechSettings | None = Field(None, description="Speech speed; None: unchanged.")
    voices: VoiceSettings | None = Field(None, description="Excluded voices; None: unchanged.")
    extras: ExtrasSettings | None = Field(None, description="Extra listening; None: unchanged.")
    start: str | None = Field(None, description="Syllabus id lessons go on from.")
    topics: list[str] | None = Field(None, description="Situations wanted, first first.")

    @field_validator("topics")
    @classmethod
    def _topics(cls, topics: list[str] | None) -> list[str] | None:
        if topics is None:
            return None
        out = list(dict.fromkeys(" ".join(t.split())[:80] for t in topics if t.strip()))
        if any(len(t) < 3 for t in out):
            raise ValueError("a topic needs at least 3 characters")
        if len(out) > MAX_TOPICS:
            raise ValueError(f"at most {MAX_TOPICS} topics")
        return out


def toml_values(s: CourseSettings | dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The course.toml keys a save sets, by section."""
    data = s.model_dump() if isinstance(s, BaseModel) else s
    out = {k: dict(data[k]) for k in ("lesson", "schedule", "review") if data.get(k)}
    if out.get("lesson", {}).get("romaji", "") is None:
        del out["lesson"]["romaji"]  # not a Japanese course: nothing to write
    if out.get("lesson", {}).get("grammar_audio", "") is None:
        del out["lesson"]["grammar_audio"]  # not sent: unchanged
    if out.get("review", {}).get("focus", "") is None:
        del out["review"]["focus"]  # not sent: unchanged
    if out.get("schedule", {}).get("pacing") == "heard":
        out["schedule"].pop("lessons_per_week", None)  # only used by time pacing
    if data.get("speech"):
        out.setdefault("lesson", {}).update(data["speech"])
    if data.get("voices") is not None:
        out["tts"] = {"exclude_voices": list(data["voices"]["exclude"])}
    if data.get("extras") is not None:
        out["extras"] = {"per_lesson": int(data["extras"]["per_lesson"])}
    return out


def with_values(text: str, values: dict[str, dict[str, Any]]) -> str:
    """course.toml text with these [section] keys set (comments and the rest kept)."""
    import tomllib

    for section in SECTIONS:
        if values.get(section):
            text = set_keys(text, section, values[section])
    Config.model_validate(tomllib.loads(text))  # still a valid course
    return text


# -- reading the state (read-only) -----------------------------------------------------


def _read_state(cfg: Config, store: Storage | None) -> dict[str, Any]:
    """Known grammar (and which of it a lesson taught), active topics and lessons made,
    from a temporary copy of the durable state.db (never uploaded back)."""

    def read(path: Path) -> dict[str, Any]:
        st = LearnerState(path)
        items = st.items(cfg.lang, "grammar")
        return {
            "known": {i.answer for i in items},
            "taught": {i.answer for i in items if i.first_seq > 0},
            "topics": [
                {"id": e.id, "situation": e.text, "lessons": e.lessons, "done": e.done}
                for e in st.queue(cfg.lang)
                if e.kind == "situation" and not e.complete
            ],
            "lessons": len(st.lessons(cfg.lang)),
        }

    empty: dict[str, Any] = {"known": set(), "taught": set(), "topics": [], "lessons": 0}
    if store is not None:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "state.db"
            if download(store, cfg.storage_key("state.db"), copy):
                return read(copy)
            return empty
    local = cfg.state.path.expanduser()
    return read(local) if local.exists() else empty


def start_index(known: set[str], lang: str) -> int:
    """Where lessons go on from: the first point not known (the planner teaches points
    in order, skipping known ones)."""
    points = load_syllabus(lang).points
    return next((i for i, p in enumerate(points) if p.id not in known), len(points) - 1)


def read_pending(shared: Storage | None, cfg: Config) -> dict[str, Any] | None:
    if shared is None:
        return None
    data = shared.get(cfg.storage_key(PENDING_FILE))
    return json.loads(data) if data else None


def view(
    cfg: Config, *, state_store: Storage | None, shared: Storage | None, editable: bool
) -> dict[str, Any]:
    """GET /courses/<c>/settings: the current settings, as the form shows them. A save
    not yet applied by a lesson run shows as it will be."""
    from .intake.web import syllabus_steps

    st = _read_state(cfg, state_store)
    known = st["known"]
    pending = read_pending(shared, cfg)
    topics = [t["situation"] for t in st["topics"]]
    start = load_syllabus(cfg.lang).points[start_index(known, cfg.lang)].id
    if pending:
        start = pending.get("start") or start
        if pending.get("topics") is not None:
            topics = pending["topics"]
    return {
        "course": cfg.course,
        "title": app_title(cfg),
        "lang": cfg.lang,
        "editable": editable,
        "settings": {
            "lesson": {
                "line_translations": cfg.lesson.line_translations,
                "introduce_new_words": cfg.lesson.introduce_new_words,
                "guideposts": cfg.lesson.guideposts,
                "pause_multiplier": cfg.lesson.pause_multiplier,
                "grammar_audio": cfg.lesson.grammar_audio,
                # Only where the romaji is optional (Japanese): the page shows it then.
                **({"romaji": cfg.lesson.romaji} if get_language(cfg.lang).romaji_optional else {}),
            },
            "schedule": {
                "pacing": cfg.schedule.pacing,
                "buffer": cfg.schedule.buffer,
                "lessons_per_week": cfg.schedule.lessons_per_week,
            },
            "review": {
                "new_per_day": cfg.review.new_per_day,
                "new_cards_from": cfg.review.new_cards_from,
                "focus": cfg.review.focus,
            },
            "speech": {
                "buildup_rate": cfg.lesson.buildup_rate,
                "max_tempo": cfg.lesson.max_tempo,
            },
            "voices": {"exclude": list(cfg.tts.exclude_voices)},
            # Extra listening (extras.py): per lesson; the page shows the cost estimate.
            "extras": {"per_lesson": cfg.extras.per_lesson},
            "start": start,
            "topics": topics,
        },
        "extras_estimate_usd": _extras_estimate(cfg, state_store),
        "voice_pool": pool_voices(cfg),
        "voice_weights": _voice_weights(cfg, shared),
        "scheduling": _scheduling(cfg, state_store),
        "known": sorted(known, key=_order(cfg.lang)),
        "taught": sorted(st["taught"], key=_order(cfg.lang)),
        "lessons": st["lessons"],
        "pending": bool(pending),
        "syllabus": syllabus_steps(cfg.lang),
    }


def _extras_estimate(cfg: Config, store: Storage | None) -> float:
    from .extras import estimate_usd

    return estimate_usd(cfg, store)


def _voice_weights(cfg: Config, shared: Storage | None) -> list[dict[str, Any]]:
    """The pool voices' casting weights from the learner's 👍/👎 (reactions.py)."""
    import time

    from .reactions import read_snapshot, weights_view

    pool = pool_voices(cfg)
    try:
        snap = read_snapshot(shared, cfg.course or "")
    except Exception:
        log.exception("%s: reading reactions failed", cfg.course)
        snap = {"reactions": [], "voice_reset_at": 0}
    return weights_view(pool, snap, time.time())


def _scheduling(cfg: Config, store: Storage | None) -> dict[str, Any]:
    """How the course's flashcards are scheduled (fsrs_fit.summary), for the page."""
    from .fsrs_fit import read_fit, summary

    if not cfg.review.fit_parameters:
        return {"fitted": False, "off": True}
    try:
        return summary(read_fit(cfg, store) if store is not None else None)
    except Exception:
        log.exception("%s: reading the FSRS fit failed", cfg.course)
        return {"fitted": False}


def _order(lang: str):
    order = {p.id: n for n, p in enumerate(load_syllabus(lang).points)}
    return lambda pid: order.get(pid, len(order))


def pool_voices(cfg: Config) -> list[dict[str, Any]]:
    """The course language's pool voices ({ref, name, gender, excluded, off}), for the
    page. `off`: its provider is turned off (tts.disabled_providers): shown greyed out,
    never cast, its casting weight ignored."""
    if cfg.tts.provider != "pool":
        return []
    out = []
    for v in cfg.tts.pool_voices():
        if v.lang != cfg.lang:
            continue
        ref = f"{v.provider}:{v.voice}"
        out.append(
            {
                "ref": ref,
                "name": voice_name(ref),
                "gender": v.gender,
                "excluded": ref in cfg.tts.exclude_voices,
                "off": cfg.tts.disabled(v.provider),
            }
        )
    return out


def voice_name(ref: str) -> str:
    """A voice's name for people: 'azure:es-MX-DaliaNeural' -> 'Dalia (azure)'."""
    import re

    provider, _, voice = ref.partition(":")
    name = ELEVENLABS_NAMES.get(voice, voice)
    m = re.fullmatch(r"[a-z]{2}-[A-Z]{2}-(\w+?)(?:Multilingual)?Neural", name)
    if m:
        name = m.group(1)
    return f"{name} ({provider})"


# -- saving ------------------------------------------------------------------------------


def parse(body: Any, lang: str) -> CourseSettings:
    """The page's body, validated (raises ValueError with a readable message)."""
    from pydantic import ValidationError

    try:
        s = CourseSettings.model_validate(body)
    except ValidationError as e:
        raise ValueError(
            "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
        ) from None
    if s.start is not None and s.start not in load_syllabus(lang):
        raise ValueError(f"{s.start!r} is not in the {lang} syllabus")
    return s


def save(
    cfg: Config,
    s: CourseSettings,
    *,
    shared: Storage,
    bundled_text: str | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Write the save (see the module doc). `bundled_text`: the image's course.toml for
    a deployed course (its keys go to the overlay); None for an app-made course."""
    values = toml_values(s)
    if s.voices is not None:
        pool = {v["ref"] for v in pool_voices(cfg)}
        unknown = [r for r in s.voices.exclude if r not in pool and r not in cfg.tts.exclude_voices]
        if unknown:
            raise ValueError(f"not voices of this course's pool: {unknown}")
    if bundled_text is None:
        key = cfg.storage_key(COURSE_FILE)
        old = shared.get(key)
        if old is None:
            raise FileNotFoundError(f"{key} is missing from storage")
        shared.put(key, with_values(old.decode("utf-8"), values).encode("utf-8"))
        where = key
    else:
        # Keys an earlier save set (the speech speed, excluded voices) stay unless this
        # save sets them again.
        where = cfg.storage_key(OVERLAY_FILE)
        raw = shared.get(where)
        try:
            earlier = json.loads(raw) if raw else {}
        except ValueError:
            earlier = {}
        merged = {
            section: {**(earlier.get(section) or {}), **values.get(section, {})}
            for section in SECTIONS
            if earlier.get(section) or values.get(section)
        }
        with_values(bundled_text, merged)  # it must still make a valid course
        shared.put(where, json.dumps(merged, indent=1).encode())
    at = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    if s.start is not None or s.topics is not None:
        key = cfg.storage_key(PENDING_FILE)
        old = shared.get(key)
        pending = json.loads(old) if old else {}  # an earlier save not yet applied
        if s.start is not None:
            pending["start"] = s.start
        if s.topics is not None:
            pending["topics"] = s.topics
        pending["at"] = at
        shared.put(key, json.dumps(pending, indent=1).encode())
    log.info("%s: settings saved (%s)", cfg.course, where)
    return {"saved": True, "note": NOTE, "at": at}


def apply_overlay(text: str, overlay: bytes | None) -> str:
    """A deployed course's course.toml with its app settings (settings.json) laid over."""
    if not overlay:
        return text
    try:
        return with_values(text, json.loads(overlay))
    except Exception:
        log.exception("course settings overlay is invalid; using the deployed course.toml")
        return text


# -- applying the state part (from the lesson run) -------------------------------------------


def apply_pending(cfg: Config, shared: Storage | None, state: LearnerState) -> list[str]:
    """Apply a saved start point and topics to the course state, inside the course's
    lesson run (before planning). Returns what changed, for the log."""
    if shared is None:
        return []
    key = cfg.storage_key(PENDING_FILE)
    raw = shared.get(key)
    if not raw:
        return []
    pending = json.loads(raw)
    done: list[str] = []
    lang = cfg.lang
    points = [p.id for p in load_syllabus(lang).points]
    start = pending.get("start")
    if start in points:
        k = points.index(start)
        known = state.known_grammar(lang)
        added = state.assume_grammar(lang, [p for p in points[:k] if p not in known])
        dropped = state.forget_assumed_grammar(lang, points[k:])
        done.append(f"start at {start}: {added} point(s) now known, {dropped} to teach again")
    topics = pending.get("topics")
    if topics is not None:
        active = [e for e in state.queue(lang) if e.kind == "situation" and not e.complete]
        if [e.text for e in active] != topics:
            # Rebuild in the learner's order (the planner takes the first unfinished
            # topic). Progress survives: it's counted from the lessons' topics.
            lessons = {e.text: e.lessons for e in active}
            for e in active:
                state.queue_remove(e.id)
                if e.text not in topics:
                    done.append(f"topic removed: {e.text}")
            for t in topics:
                state.queue_add(lang, "situation", t, lessons.get(t, 1))
                if t not in lessons:
                    done.append(f"topic added: {t}")
            done.append("topics now: " + "; ".join(topics) if topics else "no topics")
    # Delete only what was applied: a save made during this run waits for the next.
    if shared.get(key) == raw:
        shared.delete(key)
    for line in done:
        log.info("%s: settings: %s", cfg.course, line)
    return done
