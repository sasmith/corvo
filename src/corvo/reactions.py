"""One-tap lesson reactions: 👍 / 👎 on a lesson, or on a part of it (docs/REACTIONS.md).

A learner taps 👍 or 👎 on a lesson's row, in the player, or in the end-of-lesson prompt
("How was this one?", behind the account's `lesson_prompt` flag). One tap saves. Chips
say what the reaction is about: the dialog, the drills, the pace, the grammar note, or
one of the lesson's voices (from its meta.json). Each (learner, lesson, target) keeps
only its latest reaction; tapping it again clears it (undo), and the history stays.

Stored in the accounts table (accounts.py) as REACTION#<course> / <email>#<lesson>#<target>
items. Reactions are signals, not messages: they make no Kanban card and no email. Only a
👎 that comes with text becomes a normal FEEDBACK# item (feedback.py), so triage sees it
as before; a bare 👎, and any 👍, is just a signal.

The signal is used two ways, both from `courses/<c>/reactions.json` in the shared storage
(a snapshot of the course's live reactions, rewritten on every change):

- **Voice casting weights** (`voice_weights`): per course, each 👍 on a voice raises its
  weight and each 👎 lowers it, by half a doubling, decaying with a 60-day half-life,
  bounded to 0.5×–2×. Casting (voices.cast_for) picks a role's voice in proportion to
  the weights. A weight never reaches zero: leaving a voice out stays a settings action.
  The settings page shows the weights and can reset them (`voice_reset_at`).
- **Exemplars** (`exemplars`): the most recent lessons the learner liked (👍 on the lesson
  or its dialog, and no 👎 on either) go to the generator and the reviewer as "what good
  looks like for this learner": at most 3, within EXEMPLAR_TOKENS.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .manifest import LESSON_ID as _LESSON  # a lesson's or an extra's (extras.py)
from .manifest import is_extra

log = logging.getLogger("corvo")

UP, DOWN = "up", "down"
VALUES = (UP, DOWN)
# Targets other than a voice ("voice:<provider:voice>").
PARTS = {
    "lesson": "the lesson",
    "dialog": "dialog",
    "drills": "drills",
    "pace": "pace",
    "grammar": "grammar note",
}
# A 👎 with text becomes feedback with this chip (feedback.CHIPS).
FEEDBACK_CHIP = {"dialog": "content", "drills": "content", "grammar": "content",
                 "pace": "difficulty", "voice": "voices"}  # fmt: skip
EMOJI = {UP: "👍", DOWN: "👎"}
MAX_TEXT = 2000
PER_HOUR = 200  # reaction saves one account may make an hour
SNAPSHOT = "reactions.json"

# Casting weights: a reaction moves a voice's weight by STEP doublings, fading with
# HALF_LIFE_DAYS; the total is held to ±BOUND doublings (0.5×–2×).
STEP = 0.5
HALF_LIFE_DAYS = 60.0
BOUND = 1.0
MIN_WEIGHT, MAX_WEIGHT = 2.0**-BOUND, 2.0**BOUND

MAX_EXEMPLARS = 3
EXEMPLAR_TOKENS = 2400  # all exemplars together, estimated (estimate_tokens)


_VOICE = re.compile(r"^voice:[a-z]{2,16}:[A-Za-z0-9_.-]{1,64}$")


class ReactionError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.body = {"error": message}


def target_ok(target: Any) -> bool:
    return isinstance(target, str) and (target in PARTS or bool(_VOICE.match(target)))


def target_label(target: str, names: Callable[[str], str] | None = None) -> str:
    if target.startswith("voice:"):
        ref = target.removeprefix("voice:")
        return "voice: " + (names(ref) if names else ref)
    return PARTS.get(target, target)


def voice_name(ref: str) -> str:
    """'azure:es-MX-JorgeNeural' -> 'Jorge' (course_settings.voice_name without the provider)."""
    from .course_settings import voice_name as full

    return full(ref).rsplit(" (", 1)[0]


# -- the signal -----------------------------------------------------------------------------


def live(reactions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reactions that stand (not undone)."""
    return [r for r in reactions if r.get("value") in VALUES]


def voice_weights(
    reactions: list[dict[str, Any]], now: float, reset_at: float = 0
) -> dict[str, float]:
    """{provider:voice: casting weight} from a course's voice reactions since the last
    reset. 1.0 is neutral; always within [MIN_WEIGHT, MAX_WEIGHT] (never zero)."""
    score: dict[str, float] = {}
    for r in live(reactions):
        target = str(r.get("target", ""))
        at = float(r.get("at") or 0)
        if not target.startswith("voice:") or (reset_at and at <= reset_at):
            continue
        ref = target.removeprefix("voice:")
        age_days = max(0.0, now - at) / 86400
        sign = 1 if r["value"] == UP else -1
        score[ref] = score.get(ref, 0.0) + sign * STEP * 0.5 ** (age_days / HALF_LIFE_DAYS)
    return {ref: round(2.0 ** max(-BOUND, min(BOUND, s)), 3) for ref, s in sorted(score.items())}


def clamp_weight(w: Any) -> float:
    try:
        w = float(w)
    except (TypeError, ValueError):
        return 1.0
    if math.isnan(w):
        return 1.0
    return max(MIN_WEIGHT, min(MAX_WEIGHT, w))


def liked_lessons(
    reactions: list[dict[str, Any]], skip: set[str] | frozenset[str] = frozenset()
) -> list[str]:
    """Lessons someone liked (👍 on the lesson or its dialog) that nobody disliked (👎 on
    either), most recently liked first."""
    disliked = {
        r["lesson"]
        for r in live(reactions)
        if r["value"] == DOWN and r["target"] in ("lesson", "dialog")
    }
    latest: dict[str, float] = {}
    for r in live(reactions):
        if r["value"] == UP and r["target"] in ("lesson", "dialog"):
            lesson = r["lesson"]
            if lesson in disliked or lesson in skip:
                continue
            latest[lesson] = max(latest.get(lesson, 0.0), float(r.get("at") or 0))
    return sorted(latest, key=lambda x: (-latest[x], x))


def estimate_tokens(text: str) -> int:
    """A conservative token estimate: ~3.5 Latin characters a token, ~1 token per CJK
    character (the API's count is what's billed; this only keeps the prompt in budget)."""
    wide = sum(1 for c in text if ord(c) >= 0x2E80)
    return math.ceil((len(text) - wide) / 3.5 + wide)


_DRILL_KEYS = ("cue", "given", "question", "prompt_en", "answer")


def exemplar_block(script: dict[str, Any], liked: list[str], words: list[str] | None = None) -> str:
    """One liked lesson for the prompt: title, setting, the dialog with its English, and
    the grammar note or drills when those were liked."""
    names = {s.get("id"): s.get("name", s.get("id")) for s in script.get("speakers", [])}
    head = f"Lesson {script.get('id')}: {script.get('title', '')}"
    lines = [head, f"Liked: {', '.join(liked)}."]
    for w in words or []:
        lines.append(f"The learner said: {w}")
    if script.get("setting"):
        lines.append(f"Setting: {script['setting']}")
    lines.append("Dialog:")
    for d in script.get("dialog", []):
        name = names.get(d.get("speaker"), d.get("speaker"))
        lines.append(f"  {name}: {d.get('text', '')} ({d.get('translation', '')})")
    if "grammar note" in liked and script.get("grammar_note"):
        lines.append("Grammar note: " + " ".join(str(script["grammar_note"]).split())[:600])
    if "drills" in liked:
        for drill in script.get("drills", [])[:6]:
            items = drill.get("items", [])[:2]
            kind = drill.get("type", "") + (f" ({drill['mode']})" if drill.get("mode") else "")
            shown = "; ".join(" → ".join(str(i[k]) for k in _DRILL_KEYS if i.get(k)) for i in items)
            lines.append(f"Drill, {kind}: {shown}")
    return "\n".join(lines)


EXEMPLAR_INTRO = (
    "Lessons this learner liked, for reference: what a good lesson looks like for them "
    "(level, tone, kind of scene). Don't copy their scenes, lines or words; today's lesson "
    "follows today's request."
)
REVIEW_INTRO = (
    "For reference, lessons this learner liked (what good looks like for them). Judge "
    "this lesson by your checks, not by how close it is to these."
)


@dataclass
class Exemplars:
    lessons: list[str] = field(default_factory=list)
    text: str = ""
    tokens: int = 0
    skipped: dict[str, str] = field(default_factory=dict)  # lesson -> why left out

    def prompt(self, intro: str = EXEMPLAR_INTRO) -> str:
        return f"{intro}\n\n{self.text}" if self.text else ""


def exemplars(
    reactions: list[dict[str, Any]],
    script_of: Callable[[str], dict[str, Any] | None],
    *,
    skip: set[str] | frozenset[str] = frozenset(),
    versions: dict[str, int] | None = None,
    budget: int = EXEMPLAR_TOKENS,
    limit: int = MAX_EXEMPLARS,
) -> Exemplars:
    """The exemplars for a course's next lesson: the most recently liked lessons whose
    script is at hand and still the version that was liked, while they fit `budget`."""
    out = Exemplars()
    blocks: list[str] = []
    for lesson in liked_lessons(reactions, skip):
        if len(out.lessons) >= limit:
            break
        if is_extra(lesson):
            continue  # extra listening (extras.py): no lesson to imitate
        mine = [r for r in live(reactions) if r["lesson"] == lesson and r["value"] == UP]
        liked_version = max(int(r.get("version") or 1) for r in mine)
        if versions is not None and versions.get(lesson, 1) != liked_version:
            out.skipped[lesson] = "replaced since it was liked"
            continue
        try:
            script = script_of(lesson)
        except Exception as e:
            log.warning("exemplar %s: %s", lesson, e)
            script = None
        if not script:
            out.skipped[lesson] = "no script"
            continue
        parts = sorted({target_label(r["target"], voice_name) for r in mine})
        words = [" ".join(str(r["text"]).split())[:300] for r in mine if r.get("text")]
        block = exemplar_block(script, parts, words)
        cost = estimate_tokens(block) + 2
        if out.tokens + cost > budget:
            out.skipped[lesson] = f"over the budget ({cost} tokens)"
            continue
        blocks.append(block)
        out.lessons.append(lesson)
        out.tokens += cost
    out.text = "\n\n".join(blocks)
    if out.text:
        out.tokens = estimate_tokens(EXEMPLAR_INTRO) + 2 + estimate_tokens(out.text)
    return out


# -- the snapshot in the shared storage --------------------------------------------------------


def snapshot_key(course: str) -> str:
    return "/".join(["courses", course, SNAPSHOT])


def read_snapshot(shared: Any, course: str) -> dict[str, Any]:
    raw = shared.get(snapshot_key(course)) if shared is not None else None
    try:
        doc = json.loads(raw) if raw else {}
    except ValueError:
        doc = {}
    return {"reactions": doc.get("reactions", []), "voice_reset_at": doc.get("voice_reset_at", 0)}


def write_snapshot(shared: Any, course: str, reactions: list[dict[str, Any]], **extra: Any) -> None:
    doc = read_snapshot(shared, course)
    keep = ("lesson", "target", "value", "at", "email", "version", "text")
    doc["reactions"] = [{k: r[k] for k in keep if r.get(k) is not None} for r in live(reactions)]
    doc.update(extra)
    shared.put(snapshot_key(course), json.dumps(doc, ensure_ascii=False).encode())


def weights_view(
    pool: list[dict[str, Any]], snapshot: dict[str, Any], now: float
) -> list[dict[str, Any]]:
    """The settings page's casting weights: each pool voice with its weight and the
    reactions behind it (since the last reset)."""
    weights = voice_weights(snapshot["reactions"], now, snapshot.get("voice_reset_at", 0))
    reset_at = snapshot.get("voice_reset_at", 0)
    counts: dict[str, Counter] = {}
    for r in live(snapshot["reactions"]):
        at = float(r.get("at") or 0)
        if str(r.get("target", "")).startswith("voice:") and (not reset_at or at > reset_at):
            counts.setdefault(r["target"].removeprefix("voice:"), Counter())[r["value"]] += 1
    return [
        {
            "ref": v["ref"],
            "name": v["name"],
            # A turned-off provider's voice is never cast, so its weight doesn't apply.
            "weight": 1.0 if v.get("off") else weights.get(v["ref"], 1.0),
            "up": counts.get(v["ref"], Counter())[UP],
            "down": counts.get(v["ref"], Counter())[DOWN],
            "off": bool(v.get("off")),
        }
        for v in pool
    ]


def apply_signals(
    cfg: Any,
    shared: Any,
    store: Any,
    *,
    now: float | None = None,
    skip: set[str] | frozenset[str] = frozenset(),
) -> Exemplars:
    """Before a lesson is made (cloud.run_course, replace.replace_lesson): set the
    course's casting weights on `cfg.tts` and return its exemplars."""
    snap = read_snapshot(shared, cfg.course)
    cfg.tts.voice_weights = voice_weights(
        snap["reactions"], now if now is not None else time.time(), snap["voice_reset_at"]
    )
    if not snap["reactions"]:
        return Exemplars()

    def script_of(lesson: str) -> dict[str, Any] | None:
        raw = store.get(cfg.storage_key("lessons", f"{lesson}.json"))
        return json.loads(raw) if raw else None

    versions = None
    try:
        from .listened import read_index

        versions = {x["id"]: int(x.get("version") or 1) for x in read_index(cfg, store)["lessons"]}
    except Exception:
        log.exception("%s: reading lesson versions for exemplars failed", cfg.course)
    ex = exemplars(snap["reactions"], script_of, skip=skip, versions=versions)
    if ex.lessons or ex.skipped:
        log.info(
            "%s: exemplars %s (~%d tokens)%s", cfg.course, ex.lessons, ex.tokens,
            f"; left out {ex.skipped}" if ex.skipped else "",
        )  # fmt: skip
    if cfg.tts.voice_weights:
        log.info("%s: casting weights %s", cfg.course, cfg.tts.voice_weights)
    return ex


# -- the service (the Web Lambda) ---------------------------------------------------------------


def _clean_text(value: Any) -> str:
    text = " ".join(str(value or "").split(" ")).strip()
    if len(text) > MAX_TEXT:
        raise ReactionError(400, f"at most {MAX_TEXT} characters")
    return text


@dataclass
class ReactionService:
    """Saving and reading reactions. `feedback`: the FeedbackService, for a 👎 with text."""

    accounts: Any
    shared: Any
    lesson_voices: Callable[[str, str], dict[str, str]]  # (course, lesson) -> {role: ref}
    feedback: Any = None
    now: Callable[[], float] = time.time
    changed: Callable[[str], None] | None = None

    def save(
        self,
        user: dict[str, Any],
        course: str,
        body: Any,
        *,
        agent: str = "",
        app_version: str = "",
    ) -> dict[str, Any]:
        """POST /courses/<c>/reactions {lesson, target, value: up|down|null, text?,
        position?, version?}. Returns the stored reaction (value None: cleared)."""
        from .feedback import FeedbackError, parse_position

        if not isinstance(body, dict):
            raise ReactionError(400, "expected a JSON object")
        if course not in user.get("courses", []):
            raise ReactionError(403, f"{user['email']} can't open {course}")
        lesson = body.get("lesson")
        if not isinstance(lesson, str) or not _LESSON.match(lesson):
            raise ReactionError(400, "lesson: an id like es-0012")
        target = body.get("target") or "lesson"
        if not target_ok(target):
            raise ReactionError(400, f"target: one of {', '.join(PARTS)} or voice:<provider:voice>")
        value = body.get("value")
        if value not in (*VALUES, None):
            raise ReactionError(400, "value: up, down or null")
        if target.startswith("voice:"):
            voices = set(self.lesson_voices(course, lesson).values())
            if target.removeprefix("voice:") not in voices:
                raise ReactionError(400, f"{target[6:]} isn't a voice of {lesson}")
        text = _clean_text(body.get("text"))
        try:
            position = parse_position(body.get("position"))
        except ValueError as e:
            raise ReactionError(400, str(e)) from None
        version = body.get("version") or 1
        if isinstance(version, bool) or not isinstance(version, int) or not 1 <= version < 1000:
            raise ReactionError(400, "version: a lesson version")
        email = user["email"]
        if self.accounts.hit("reaction", email, 3600) > PER_HOUR:
            raise ReactionError(429, "that's a lot of taps for one hour; try again later")

        now = int(self.now())
        old = self.accounts.reaction(course, email, lesson, target) or {}
        if "text" not in body:
            text = old.get("text", "") if value is not None and value == old.get("value") else ""
        entry: dict[str, Any] = {"at": now, "value": value}
        if text:
            entry["text"] = text
        if position is not None:
            entry["position_s"] = position
        item: dict[str, Any] = {
            "course": course,
            "email": email,
            "lesson": lesson,
            "target": target,
            "value": value,
            "text": text or None,
            "position_s": position if position is not None else old.get("position_s"),
            "version": version,
            "created": old.get("created", now),
            "at": now,
            "history": [*old.get("history", []), entry][-20:],
            "feedback": old.get("feedback"),
        }
        # A 👎 with new words goes to the feedback flow (triage, Alex); nothing else does.
        if value == DOWN and text and (text != old.get("text") or old.get("value") != DOWN):
            if self.feedback is not None:
                try:
                    fb = self.feedback.capture(
                        user,
                        self._feedback_body(course, lesson, target, text, position, email),
                        agent=agent,
                        app_version=app_version,
                    )
                    item["feedback"] = fb["id"]
                except FeedbackError as e:
                    raise ReactionError(e.status, str(e)) from None
        self.accounts.put_reaction(item)
        self.refresh(course)
        log.info("reaction %s %s/%s %s: %s", email, course, lesson, target, value)
        return self.public(item)

    def _feedback_body(
        self, course: str, lesson: str, target: str, text: str, position: float | None, email: str
    ) -> dict[str, Any]:
        downs = [
            r["target"]
            for r in self.accounts.reactions(course, email)
            if r["lesson"] == lesson and r.get("value") == DOWN
        ]
        targets = list(dict.fromkeys([t for t in [target, *downs] if t != "lesson"]))
        kinds = [t.split(":", 1)[0] for t in targets]
        chip = next((FEEDBACK_CHIP[k] for k in ("voice", "pace", "dialog", "drills", "grammar")
                     if k in kinds), None)  # fmt: skip
        about = ", ".join(target_label(t, voice_name) for t in targets)
        return {
            "course": course,
            "lesson": lesson,
            "chip": chip,
            "text": f"👎{f' ({about})' if about else ''}: {text}",
            "position": position,
            "page": "reaction",
        }

    def refresh(self, course: str, **extra: Any) -> None:
        """Rewrite the course's snapshot from the table (every learner's reactions)."""
        if self.shared is None:
            return
        write_snapshot(self.shared, course, self.accounts.reactions(course), **extra)
        if self.changed is not None:
            self.changed(course)

    def reset_weights(self, course: str) -> None:
        self.refresh(course, voice_reset_at=int(self.now()))

    @staticmethod
    def public(r: dict[str, Any]) -> dict[str, Any]:
        out = {k: r.get(k) for k in ("lesson", "target", "value", "at")}
        if r.get("text"):
            out["text"] = r["text"]
        if r.get("feedback"):
            out["feedback"] = r["feedback"]
        return out

    def mine(self, user: dict[str, Any], course: str) -> dict[str, dict[str, Any]]:
        """{lesson: {target: {value, text?}}}: this learner's standing reactions."""
        out: dict[str, dict[str, Any]] = {}
        for r in live(self.accounts.reactions(course, user["email"])):
            shown = {"value": r["value"]}
            if r.get("text"):
                shown["text"] = r["text"]
            out.setdefault(r["lesson"], {})[r["target"]] = shown
        return out


# -- Alex's view ------------------------------------------------------------------------------


def week_line(reactions: list[dict[str, Any]], now: float, days: int = 7) -> str:
    """'4 👍 2 👎; Jorge 👍×3': a course's reactions over the last week (the parts of a
    lesson counted with it; each voice on its own)."""
    since = now - days * 86400
    recent = [r for r in live(reactions) if float(r.get("at") or 0) >= since]
    if not recent:
        return "no reactions"
    parts = Counter(r["value"] for r in recent if not r["target"].startswith("voice:"))
    line = " ".join(f"{parts[v]} {EMOJI[v]}" for v in VALUES if parts[v]) or "0 👍"
    voices: dict[str, Counter] = {}
    for r in recent:
        if r["target"].startswith("voice:"):
            voices.setdefault(voice_name(r["target"][6:]), Counter())[r["value"]] += 1
    bits = [
        f"{name} {EMOJI[v]}×{n}"
        for name, c in sorted(voices.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))
        for v, n in ((v, c[v]) for v in VALUES)
        if n
    ]
    return line + (("; " + ", ".join(bits)) if bits else "")


def admin_view(reactions: list[dict[str, Any]], now: float, limit: int = 300) -> dict[str, Any]:
    """/admin/api/feedback's reactions: a line a course for the last week, and the
    latest reactions (cleared ones too, marked)."""
    courses = sorted({r["course"] for r in reactions})
    week = [
        {"course": c, "line": week_line([r for r in reactions if r["course"] == c], now)}
        for c in courses
    ]
    latest = sorted(reactions, key=lambda r: -float(r.get("at") or 0))[:limit]
    rows = [
        {
            **{k: r.get(k) for k in ("course", "email", "lesson", "target", "value", "at")},
            "label": target_label(r["target"], voice_name),
            **({"text": r["text"]} if r.get("text") else {}),
            **({"feedback": r["feedback"]} if r.get("feedback") else {}),
            **({"position_s": r["position_s"]} if r.get("position_s") is not None else {}),
        }
        for r in latest
    ]
    return {"week": week, "reactions": rows}
