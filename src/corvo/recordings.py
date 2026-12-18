"""Speaking-production pilot: the learner's own recording of a lesson → which drill items
they could actually say (docs/RECORDINGS.md).

FSRS measures cued recognition and recall on flashcards. This measures production: the
learner records themselves (a Voice Memo, headphones on) while doing a lesson, uploads
it on the lesson's row, and the worker

1. transcribes it with word timings (speech.py: Azure fast transcription, F0),
2. aligns it with the lesson's drill timeline (align.py),
3. has the model score each drill item the learner attempted (`score_items`):
   produced / produced_with_errors (with the error) / avoided_or_other / silent /
   unclear_audio, the words and patterns attempted; latency comes from the alignment,
4. writes the result next to the recording, rebuilds the course's **production evidence**
   (`production.json`: per word / grammar point / form: attempts, successes, last seen,
   latency) and emails the course's owner a short report.

**Log-only.** Nothing here changes FSRS, planning, pacing, the Reader or extras.

Storage (keys under the storage root, s3://<bucket>/data/):

- `recordings-raw/<course>/<lesson>/<id>.<ext>`: the raw audio, private. The bucket's
  lifecycle rule deletes everything under `recordings-raw/` 90 days after upload
  (infra/stack.py). It sits outside the course's folder because a lifecycle rule needs
  a fixed prefix, and the stack's permission boundary allows no object tags.
- `courses/<c>/recordings/<lesson>/<id>.json`: the record (status, then the result:
  items, summary, quality, cost); `<id>.transcript.json`: the words with timings. Kept.
- `courses/<c>/recordings/index.json`: every recording's summary, for the page;
  `production.json`: the evidence and the course view (items recognised on flashcards
  but not produced yet).

Cost: one model call per recording (kind "recording" in the cost log, counted in the
caps like any other); speech to text is logged as `azure-stt` seconds, priced $0 (F0).
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .storage import Storage

log = logging.getLogger("corvo")

UPLOADING, QUEUED, WORKING, DONE, FAILED = "uploading", "queued", "working", "done", "failed"
STATUSES = (UPLOADING, QUEUED, WORKING, DONE, FAILED)
RAW_PREFIX = "recordings-raw"  # infra/stack.py: everything under it expires after RAW_DAYS
RAW_DAYS = 90
MAX_BYTES = 250 * 1024 * 1024
TYPES = {
    ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".aac": "audio/aac", ".mp3": "audio/mpeg",
    ".wav": "audio/wav", ".caf": "audio/x-caf", ".flac": "audio/flac", ".ogg": "audio/ogg",
    ".opus": "audio/ogg", ".webm": "audio/webm",
}  # fmt: skip
STATES = ("produced", "produced_with_errors", "avoided_or_other", "silent", "unclear_audio")
NOT_SCORED = "not_scored"  # alignment uncertain: left out rather than guessed
_ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[a-z0-9]{4}$")


class RecordingError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def new_id() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)


def valid_id(rid: str) -> bool:
    return bool(_ID.match(rid or ""))


def _key(cfg: Any, *parts: str) -> str:
    return cfg.storage_key("recordings", *parts)


def record_key(cfg: Any, lesson: str, rid: str) -> str:
    return _key(cfg, lesson, f"{rid}.json")


def transcript_key(cfg: Any, lesson: str, rid: str) -> str:
    return _key(cfg, lesson, f"{rid}.transcript.json")


def audio_key(cfg: Any, lesson: str, rid: str, ext: str) -> str:
    """The raw audio: under RAW_PREFIX (not the course's folder) so one lifecycle rule
    can expire it; the stack's permission boundary allows no object tags."""
    return f"{RAW_PREFIX}/{cfg.course or 'default'}/{lesson}/{rid}{ext}"


def index_key(cfg: Any) -> str:
    return _key(cfg, "index.json")


def production_key(cfg: Any) -> str:
    return _key(cfg, "production.json")


def _read_json(store: Storage, key: str, default: Any) -> Any:
    raw = store.get(key)
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def _put_json(store: Storage, key: str, doc: Any) -> None:
    store.put(key, json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8"))


def read_record(cfg: Any, store: Storage, lesson: str, rid: str) -> dict[str, Any] | None:
    return _read_json(store, record_key(cfg, lesson, rid), None)


def summary(rec: dict[str, Any]) -> dict[str, Any]:
    """What the page's lesson rows need of a record."""
    out = {k: rec.get(k) for k in ("id", "lesson", "status", "created_at", "updated_at",
                                   "message", "filename")}  # fmt: skip
    if rec.get("summary"):
        s = rec["summary"]
        out["counts"] = s.get("counts")
        out["scored"] = s.get("scored")
    return out


def write_record(cfg: Any, store: Storage, rec: dict[str, Any]) -> dict[str, Any]:
    rec["updated_at"] = now_iso()
    _put_json(store, record_key(cfg, rec["lesson"], rec["id"]), rec)
    index = _read_json(store, index_key(cfg), {})
    rows = [r for r in index.get(rec["lesson"], []) if r.get("id") != rec["id"]]
    index[rec["lesson"]] = sorted([*rows, summary(rec)], key=lambda r: r["id"], reverse=True)
    _put_json(store, index_key(cfg), index)
    return rec


def read_index(cfg: Any, store: Storage) -> dict[str, list[dict[str, Any]]]:
    return _read_json(store, index_key(cfg), {})


# -- upload (aws_lambda: POST /courses/<c>/recordings) --------------------------------------


def start_upload(
    cfg: Any,
    store: Storage,
    lesson: str,
    filename: str,
    size: int,
    by: str,
    presign: Callable[[str, str], dict[str, Any]],
    published: set[str],
) -> dict[str, Any]:
    """A record in `uploading` and where to PUT the file: {"id", "upload": {"url",
    "headers"}}. `presign(key, content_type)` makes the signed PUT (S3)."""
    if lesson not in published:
        raise RecordingError(f"no published lesson {lesson}", 404)
    ext = Path(filename or "").suffix.lower()
    if ext not in TYPES:
        raise RecordingError("upload an audio file: m4a (Voice Memos), mp3 or wav")
    if not isinstance(size, int) or size <= 0 or size > MAX_BYTES:
        raise RecordingError(f"that file is too big (at most {MAX_BYTES // 2**20} MB)", 413)
    rid = new_id()
    key = audio_key(cfg, lesson, rid, ext)
    rec = {
        "id": rid, "lesson": lesson, "status": UPLOADING, "created_at": now_iso(),
        "by": by, "filename": Path(filename).name[:120], "ext": ext, "size": size,
        "audio_key": key, "message": "Uploading…",
    }  # fmt: skip
    upload = presign(key, TYPES[ext])
    write_record(cfg, store, rec)
    return {"id": rid, "upload": upload, "recording": summary(rec)}


def finish_upload(cfg: Any, store: Storage, lesson: str, rid: str) -> dict[str, Any]:
    """The browser's PUT is done: check the file is there, mark the record queued."""
    rec = read_record(cfg, store, lesson, rid) if valid_id(rid) else None
    if rec is None:
        raise RecordingError("no such recording", 404)
    if rec["status"] != UPLOADING:
        return rec
    if not store.exists(rec["audio_key"]):
        raise RecordingError("the upload didn't arrive; try again", 409)
    rec.update(status=QUEUED, message="Waiting to be processed (a few minutes).")
    return write_record(cfg, store, rec)


def s3_presigner(bucket: str, prefix: str, region: str | None) -> Callable[[str, str], dict]:
    """A signed PUT straight to S3 (the page can't send 20 MB through the Lambda). The
    browser must send exactly these headers."""
    import boto3
    from botocore.config import Config as BotoConfig

    client = boto3.client(
        "s3", region_name=region,
        endpoint_url=f"https://s3.{region}.amazonaws.com" if region else None,
        config=BotoConfig(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )  # fmt: skip

    def presign(key: str, content_type: str) -> dict[str, Any]:
        full = f"{prefix.strip('/')}/{key}" if prefix.strip("/") else key
        url = client.generate_presigned_url(
            "put_object",
            Params={"Bucket": bucket, "Key": full, "ContentType": content_type},
            ExpiresIn=3600,
        )
        return {"url": url, "headers": {"content-type": content_type}}

    return presign


# -- the lesson's items --------------------------------------------------------------------


def _norm(text: str) -> str:
    from .align import normalize

    return " ".join(normalize(text))


def drill_info(script: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Normalized answer text → what the script says about that drill item: the drill's
    type, its point (review_of), the other accepted answers, the cue."""
    out: dict[str, dict[str, Any]] = {}
    for d in script.get("drills") or []:
        kind = d.get("type", "")
        sub = d.get("mode") or d.get("kind") or ""
        point = d.get("review_of") or ""
        for it in d.get("items") or []:
            answers = it.get("answers") or [it.get("answer") or ""]
            info = {"drill": f"{kind}:{sub}" if sub else kind, "point": point,
                    "accepted": [a for a in answers[1:] if a]}  # fmt: skip
            if kind == "transformation":
                info["given"] = it.get("given", "")
            if kind == "response":
                info["question"] = it.get("question", "")
            out.setdefault(_norm(answers[0]), info)
    for r in script.get("review") or []:
        out.setdefault(_norm(r.get("answer", "")), {"drill": "review", "point": "", "accepted": []})
    for n in script.get("noun_items") or []:
        out.setdefault(_norm(n.get("form", "")), {"drill": "noun", "point": n.get("point", ""),
                                                   "accepted": []})  # fmt: skip
    return out


def grammar_notes(script: dict[str, Any], lang: str) -> dict[str, str]:
    """The lesson's grammar points (and the ones it reviews) → their titles."""
    ids: list[str] = list(dict.fromkeys([*(script.get("grammar_points") or []),
                                         *(script.get("review_points") or [])]))  # fmt: skip
    out: dict[str, str] = {}
    try:
        from .syllabus import load_syllabus

        syl = load_syllabus(lang)
        for i in ids:
            out[i] = syl.get(i).title if i in syl else ""
    except Exception:
        out = {i: "" for i in ids}
    return out


# -- scoring ----------------------------------------------------------------------------------

SCORE_TOOL = "score_items"
SCORE_EFFORT = "medium"  # the model's thinking: most of the output tokens (cost)
ERROR_KINDS = ("verb_form", "gender", "agreement", "word_choice", "missing_word", "extra_word",
               "word_order", "pronunciation", "other")  # fmt: skip


def score_schema() -> dict[str, Any]:
    ids = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "integer"},
                        "status": {"type": "string", "enum": list(STATES[:3]) + ["unclear_audio"]},
                        "heard_as": {"type": "string"},
                        "errors": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "said": {"type": "string"},
                                    "expected": {"type": "string"},
                                    "kind": {"type": "string", "enum": list(ERROR_KINDS)},
                                },
                                "required": ["said", "expected", "kind"],
                            },
                        },
                        "ok": ids,
                        "wrong": ids,
                        "missing": ids,
                    },
                    "required": ["item", "status", "ok", "wrong", "missing"],
                },
            }
        },
        "required": ["items"],
    }  # fmt: skip


def score_system(lang_name: str) -> str:
    return f"""You score a {lang_name} learner's spoken answers in an audio lesson's drills.

The learner recorded themselves (often while running, so wind and breathing) during a
lesson: after each cue there's a pause for them to say the answer, then the model answer.
For each drill item you get the cue, the model answer (and other accepted answers), the
words and grammar it targets, and what speech-to-text heard in the pause. Speech-to-text
is the weak link: it's noisy, drops accents and punctuation, writes numbers as digits,
and turns non-native pronunciation into look-alike words, sometimes English ("Durham and
el tren" for "duermo en el tren", "Canto" for "Cuánto"). Judge what the learner most
plausibly said, not the spelling.

For each item decide:
- produced: the answer, or a valid alternative (another correct phrasing that fits the
  cue: a dropped or added subject pronoun, usted/tú when the cue allows, a synonym, other
  word order). Ignore transcription artifacts and plausible accent.
- produced_with_errors: they attempted it and made errors a teacher would correct (wrong
  verb form or person, gender or number agreement, a wrong or missing word). List each as
  said → expected ("traio" → "traigo", "la tren" → "el tren"), smallest span that shows it.
  Don't call a likely mis-hearing an error: the benefit of the doubt is for sounds that
  speech-to-text confuses in accented or noisy speech (a vowel ending, b/v, s/z, a
  word split or run together, a garbled word). A clearly transcribed wrong article,
  ending or word ("comemos la pan", "vamos parque" for "vamos al parque") is an
  error, as is a word left out of an otherwise clear transcript.
- avoided_or_other: they said something else: another sentence, English, or a phrasing
  that avoids the target structure.
- unclear_audio: there's speech but it's too garbled to tell what was said.

Targets: the model answer's content words (nouns, verbs, adjectives, adverbs, numbers)
as word:<dictionary form> (word:dormir for "duermo"), its conjugated verb forms as
form:<form> (form:duermo, form:traigo), and the grammar points it exercises as
grammar:<id> (the item's own if listed, else from the lesson's list; none if none
applies). Put each target in ok (said right), wrong (attempted but wrong; a gender error
counts against the noun) or missing (not said, including when they said something
else). Function words (articles, prepositions, pronouns) aren't targets. Content words
said right beyond the targets (in a valid alternative, or in something else they said)
go in ok too.
heard_as: your reading of what they said, in normal spelling; leave it empty when that's
just the model answer. errors: empty unless produced_with_errors.
Keep it brief: no commentary."""


def score_prompt(items: list[dict[str, Any]], grammar: dict[str, str]) -> str:
    lines = ["Grammar points in this lesson:"]
    lines += [f"- {gid}: {title}" for gid, title in grammar.items()] or ["- (none)"]
    lines.append("\nItems:")
    for it in items:
        bits = [f"item {it['item']} ({it['section']}; {it['drill']})", f"cue: {it['cue']}"]
        if it.get("given"):
            bits.append(f"sentence to change: {it['given']}")
        bits.append(f"model answer: {it['expected']}")
        if it.get("accepted"):
            bits.append("also accepted: " + " | ".join(it["accepted"]))
        if it.get("points"):
            bits.append("grammar: " + ", ".join(it["points"]))
        if it.get("forms"):
            bits.append("forms: " + ", ".join(it["forms"]))
        conf = it.get("stt_conf")
        bits.append(f"heard: {it['said']!r}" + (f" (recognition confidence {conf:.2f})"
                                                if conf is not None else ""))  # fmt: skip
        lines.append("\n".join(bits) + "\n")
    lines.append(f"Score all {len(items)} items, by item number.")
    return "\n".join(lines)


def score_items(
    items: list[dict[str, Any]], grammar: dict[str, str], llm: Any, backend: Any, lang_name: str
) -> list[dict[str, Any]]:
    """The model's verdict for each item heard (one call)."""
    if not items:
        return []
    if hasattr(backend, "extra") and SCORE_EFFORT:
        backend.extra = {**backend.extra, "output_config": {"effort": SCORE_EFFORT}}
    out = backend.call(
        model=llm.model,
        system=score_system(lang_name),
        name=SCORE_TOOL,
        schema=score_schema(),
        turns=[("user", score_prompt(items, grammar))],
        max_tokens=max(16000, llm.max_tokens),
    )
    got = {int(x.get("item", -1)): x for x in out.get("items") or [] if isinstance(x, dict)}
    return [got.get(it["item"], {"item": it["item"], "status": "unclear_audio",
                                 "heard_as": "", "errors": [], "ok": [], "wrong": [],
                                 "missing": [], "missing_from_reply": True})
            for it in items]  # fmt: skip


def targets_of(score: dict[str, Any]) -> list[dict[str, str]]:
    """The model's ok / wrong / missing lists as [{"id", "result"}] (first one wins)."""
    out: dict[str, str] = {}
    for field_, result in (("ok", "correct"), ("wrong", "error"), ("missing", "missing")):
        for raw in score.get(field_) or []:
            if isinstance(raw, str) and raw.strip():
                out.setdefault(raw.strip(), result)
    return [{"id": k, "result": v} for k, v in out.items()]


# -- processing (the worker: {"course": c, "recording": {"lesson", "id"}}) -------------------


@dataclass
class Outcome:
    status: str
    message: str
    record: dict[str, Any]
    cost_usd: float = 0.0


def _lang_name(lang: str) -> str:
    try:
        from .langs import get_language

        return get_language(lang).name
    except Exception:
        return lang


def process(
    cfg: Any,
    store: Storage,
    lesson: str,
    rid: str,
    *,
    azure_key: str,
    region: str,
    backend: Any | None = None,
    guard: Callable[[], Any] | None = None,
    workdir: Path | None = None,
    transcribe: Callable[..., Any] | None = None,
    recall: dict[str, Any] | None = None,
) -> Outcome:
    """Transcribe, align, score; write the record, the transcript and production.json.
    Never raises for a bad recording: the record says what went wrong."""
    import tempfile

    from . import align, speech
    from .cost import log as cost_log
    from .cost import log_llm

    rec = read_record(cfg, store, lesson, rid)
    if rec is None:
        raise RecordingError(f"no recording {lesson}/{rid}", 404)
    if rec["status"] == DONE:
        return Outcome(DONE, "already processed", rec)
    rec.update(status=WORKING, message="Listening to your recording…", error=None)
    write_record(cfg, store, rec)

    def fail(msg: str) -> Outcome:
        rec.update(status=FAILED, message=msg)
        write_record(cfg, store, rec)
        return Outcome(FAILED, msg, rec)

    timeline = _read_json(store, cfg.storage_key("out", lesson, "timeline.json"), None)
    script = _read_json(store, cfg.storage_key("out", lesson, "script.json"), None)
    if not timeline or not script:
        return fail(f"{lesson}'s timeline isn't in storage, so there's nothing to align to.")
    raw = store.get(rec["audio_key"])
    if not raw:
        return fail("The audio file is gone (raw audio is deleted after 90 days).")
    lang = script.get("lang") or cfg.lang
    locale = script.get("dialect") or lang
    with tempfile.TemporaryDirectory(dir=workdir) as tmp:
        src = Path(tmp) / f"in{rec.get('ext') or '.m4a'}"
        src.write_bytes(raw)
        flac = Path(tmp) / "speech.flac"
        try:
            duration = speech.prepare_audio(src, flac)
        except speech.SpeechError as e:
            return fail(f"Couldn't read that audio file ({e}).")
        samples = speech.pcm(flac)
        level = speech.loudness(samples)
        started = datetime.now(UTC)
        try:
            t = (transcribe or speech.transcribe)(flac, locale, region, azure_key, samples=samples)
        except speech.SpeechError as e:
            return fail(f"Speech to text failed: {e}")
    stt_s = (datetime.now(UTC) - started).total_seconds()
    cost_log(cfg, "recording", lesson=lesson, recording=rid, provider="azure-stt",
        api=t.api, audio_seconds=round(duration, 1), requests=t.requests,
        characters=0, transcript_characters=sum(len(w.text) + 1 for w in t.words))  # fmt: skip
    _put_json(store, transcript_key(cfg, lesson, rid), t.to_dict())

    evs = align.events(timeline)
    res = align.attempts(evs, t.words, timeline, level, lang=lang)
    info = drill_info(script)
    grammar = grammar_notes(script, lang)
    rows: list[dict[str, Any]] = []
    to_score: list[dict[str, Any]] = []
    for a in res.attempts:
        row = a.to_dict()
        d = info.get(_norm(a.event.expected), {})
        row["drill"] = d.get("drill") or _section_drill(a.event.section)
        row["accepted"] = d.get("accepted", [])
        row["points"] = [p for p in [d.get("point")] if p]
        if d.get("given"):
            row["given"] = d["given"]
        if a.status != "aligned":
            row["status"] = NOT_SCORED
        elif not a.words:
            row["status"] = "unclear_audio" if a.speechlike else "silent"
        else:
            row["status"] = None  # the model decides
            to_score.append(row)
        rows.append(row)

    usd = 0.0
    if to_score:
        if guard is not None:
            v = guard()
            if not v.ok:
                return fail(f"Not scored: {v.reason}")
        from .llm import make_backend

        llm = backend if backend is not None else make_backend(cfg.llm)
        n0 = len(getattr(llm, "usage", []))
        try:
            scores = score_items(to_score, grammar, cfg.llm, llm, _lang_name(lang))
        except Exception as e:
            log_llm(cfg, lesson, list(llm.usage[n0:]), kind="recording")
            return fail(f"Scoring failed: {type(e).__name__}: {str(e)[:300]}")
        calls = list(llm.usage[n0:])
        log_llm(cfg, lesson, calls, kind="recording")
        from .spend import entry_usd

        usd = sum(entry_usd({"kind": "recording", **c}) for c in calls)
        by_item = {s["item"]: s for s in scores}
        for row in to_score:
            s = by_item.get(row["item"], {})
            row["status"] = s.get("status") if s.get("status") in STATES else "unclear_audio"
            row["heard_as"] = s.get("heard_as") or ""
            row["errors"] = (
                (s.get("errors") or []) if row["status"] == "produced_with_errors" else []
            )
            row["targets"] = targets_of(s)
        rec["llm"] = {"model": cfg.llm.model, "backend": cfg.llm.backend, "calls": calls,
                      "usd": round(usd, 4)}  # fmt: skip
    rec["items"] = rows
    rec["quality"] = {
        "audio_s": round(duration, 1),
        "words": len(t.words),
        "stt": t.api,
        "stt_seconds": round(stt_s, 1),
        "noise_floor_db": _r(res.noise_floor_db),
        "speech_db": _r(res.speech_db),
        "snr_db": _r(res.speech_db - res.noise_floor_db)
        if res.speech_db is not None and res.noise_floor_db is not None else None,
        "speed": round(1 / res.alignment.k, 2),
        "pieces": [{"lesson_from": round(p.lesson_start, 1), "lesson_to": round(p.lesson_end, 1),
                    "offset_s": round(p.offset, 2), "spread_s": round(p.spread, 2),
                    "anchors": len(p.anchors)} for p in res.alignment.pieces],
        "anchors": res.alignment.anchors_used,
        "bleed": round(res.bleed, 2),
    }  # fmt: skip
    rec["summary"] = summarize(rows, rec["quality"])
    rec["status"] = DONE
    rec["message"] = headline(rec["summary"])
    rec["processed_at"] = now_iso()
    rec["cost_usd"] = round(usd, 4)
    write_record(cfg, store, rec)
    try:
        rebuild_production(cfg, store, recall=recall)
    except Exception:
        log.exception("%s: rebuilding production.json failed", cfg.course)
    return Outcome(DONE, rec["message"], rec, usd)


def _r(x: float | None) -> float | None:
    return None if x is None else round(x, 1)


def _section_drill(section: str) -> str:
    return section.lower().replace(" ", "_")


def summarize(rows: list[dict[str, Any]], quality: dict[str, Any]) -> dict[str, Any]:
    counts = dict.fromkeys([*STATES, NOT_SCORED], 0)
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    scored = len(rows) - counts[NOT_SCORED]
    lat = [
        r["latency_s"] for r in rows if r["status"] in STATES[:2] and r.get("latency_s") is not None
    ]
    by_section: dict[str, dict[str, int]] = {}
    for r in rows:
        if r["status"] == NOT_SCORED:
            continue
        s = by_section.setdefault(r["section"], {"items": 0, "produced": 0, "with_errors": 0})
        s["items"] += 1
        s["produced"] += r["status"] == "produced"
        s["with_errors"] += r["status"] == "produced_with_errors"
    errors: dict[str, int] = {}
    for r in rows:
        for e in r.get("errors") or []:
            errors[e.get("kind", "other")] = errors.get(e.get("kind", "other"), 0) + 1
    half = len(lat) // 2
    return {
        "items": len(rows),
        "scored": scored,
        "counts": counts,
        "produced_rate": round(counts["produced"] / scored, 3) if scored else None,
        "attempted_rate": round((counts["produced"] + counts["produced_with_errors"]) / scored, 3)
        if scored else None,
        "latency_median_s": round(sorted(lat)[len(lat) // 2], 2) if lat else None,
        "latency_first_half_s": round(sum(lat[:half]) / half, 2) if half else None,
        "latency_second_half_s": (
            round(sum(lat[half:]) / (len(lat) - half), 2) if lat[half:] else None
        ),
        "by_section": by_section,
        "error_kinds": errors,
        "alignment_uncertain": counts[NOT_SCORED],
        "bleed": quality.get("bleed", 0) > 0.5,
    }  # fmt: skip


def headline(s: dict[str, Any]) -> str:
    c = s["counts"]
    if not s["scored"]:
        return "Couldn't line the recording up with the lesson; nothing scored."
    return (
        f"Said {c['produced']} of {s['scored']} right, {c['produced_with_errors']} with "
        f"errors, {c['avoided_or_other']} something else, {c['silent']} silent"
        + (f", {c['unclear_audio']} unclear" if c["unclear_audio"] else "")
        + (f"; {c[NOT_SCORED]} not scored (alignment uncertain)" if c[NOT_SCORED] else "")
        + "."
    )


# -- production evidence (log-only) ----------------------------------------------------------


def rebuild_production(cfg: Any, store: Storage, recall: dict[str, Any] | None = None) -> dict:
    """production.json from every processed recording (idempotent): per item id
    (<lang>:word:<lemma>, <lang>:grammar:<id>, <lang>:form:<form>) attempts, successes,
    errors, misses, last seen, latency; and the course view against flashcard recall."""
    lang = cfg.lang
    index = read_index(cfg, store)
    items: dict[str, dict[str, Any]] = {}
    recordings = []
    for lesson, rows in sorted(index.items()):
        for row in rows:
            if row.get("status") != DONE:
                continue
            rec = read_record(cfg, store, lesson, row["id"])
            if not rec or rec.get("status") != DONE:
                continue
            recordings.append({"id": rec["id"], "lesson": lesson, "at": rec.get("processed_at"),
                               "counts": rec["summary"]["counts"]})  # fmt: skip
            for it in rec.get("items") or []:
                if it["status"] not in STATES[:3]:
                    continue
                seen = set()
                for t in it.get("targets") or []:
                    iid = _item_id(lang, str(t.get("id", "")))
                    if not iid or iid in seen:
                        continue
                    seen.add(iid)
                    _count(items, iid, t.get("result"), rec, it)
    for v in items.values():
        n = v.pop("_lat_n", 0)
        v["latency_s"] = round(v.pop("_lat_sum", 0.0) / n, 2) if n else None
    doc = {"updated_at": now_iso(), "lang": lang, "recordings": recordings, "items": items}
    if recall is not None:
        doc["view"] = production_view(items, recall)
    else:
        old = _read_json(store, production_key(cfg), {})
        if old.get("view"):
            doc["view"] = old["view"]
    _put_json(store, production_key(cfg), doc)
    return doc


def _item_id(lang: str, raw: str) -> str | None:
    kind, _, key = raw.partition(":")
    key = key.strip()
    if kind not in ("word", "grammar", "form") or not key:
        return None
    if kind == "word":
        key = key.lower()
    return f"{lang}:{kind}:{key}"


def _count(items: dict[str, Any], iid: str, result: Any, rec: dict[str, Any], it: dict) -> None:
    v = items.setdefault(iid, {"attempts": 0, "successes": 0, "errors": 0, "missing": 0,
                               "last_seen": None, "last_lesson": None, "recent": []})  # fmt: skip
    result = result if result in ("correct", "error", "missing") else "missing"
    v["attempts"] += 1
    v["successes"] += result == "correct"
    v["errors"] += result == "error"
    v["missing"] += result == "missing"
    at = rec.get("processed_at") or rec.get("created_at")
    if not v["last_seen"] or at >= v["last_seen"]:
        v["last_seen"], v["last_lesson"] = at, rec["lesson"]
    if result == "correct" and it.get("latency_s") is not None:
        v["_lat_sum"] = v.get("_lat_sum", 0.0) + it["latency_s"]
        v["_lat_n"] = v.get("_lat_n", 0) + 1
    said = it.get("heard_as") or it.get("said", "")
    seen = {"lesson": rec["lesson"], "item": it["item"], "result": result, "said": said}
    v["recent"] = ([seen] + v["recent"])[:5]


def production_view(items: dict[str, Any], recall: dict[str, Any], limit: int = 40) -> dict:
    """Words recognised on flashcards (known, or reviewed without struggling) against what
    the recordings show was produced."""
    recognised = []
    for iid, r in recall.items():
        if ":word:" not in iid:
            continue
        reviews = getattr(r, "reviews", 0)
        if getattr(r, "known", False) or (reviews >= 3 and not getattr(r, "struggling", False)):
            recognised.append((iid, r))
    produced, tried, never = [], [], []
    for iid, r in recognised:
        p = items.get(iid)
        stab = getattr(r, "min_stability", None)
        row = {"id": iid, "word": iid.split(":", 2)[2], "reviews": getattr(r, "reviews", 0),
               "stability_days": None if stab is None else round(stab, 1),
               "known": bool(getattr(r, "known", False))}  # fmt: skip
        if p and p["successes"]:
            produced.append({**row, "successes": p["successes"], "attempts": p["attempts"]})
        elif p:
            tried.append({**row, "attempts": p["attempts"], "errors": p["errors"],
                          "last": (p["recent"] or [{}])[0].get("said", "")})  # fmt: skip
        else:
            never.append(row)

    def by_stability(x: dict[str, Any]) -> float:
        return -(x["stability_days"] or 0)

    return {
        "recognised": len(recognised),
        "produced": len(produced),
        "tried_not_produced": sorted(tried, key=by_stability)[:limit],
        "not_seen_in_recordings": len(never),
        "not_seen_sample": sorted(never, key=by_stability)[:limit],
    }


# -- the report (the page and a short email) -------------------------------------------------


def report_text(rec: dict[str, Any], title: str = "", view: dict[str, Any] | None = None,
                link: str = "") -> str:  # fmt: skip
    s, q = rec["summary"], rec["quality"]
    c = s["counts"]
    out = [f"Your recording of {rec['lesson']}{': ' + title if title else ''}", "",
           rec.get("message", ""), ""]  # fmt: skip
    rows = rec.get("items") or []

    def section(name: str, status: str, fmt: Callable[[dict[str, Any]], str]) -> None:
        picked = [r for r in rows if r["status"] == status]
        if picked:
            out.append(f"{name} ({len(picked)}):")
            out.extend("  " + fmt(r) for r in picked)
            out.append("")

    section(
        "Said with errors",
        "produced_with_errors",
        lambda r: (
            f"{r['item']}. {r['expected']}  you: {r.get('heard_as') or r['said']}  "
            + "; ".join(f"{e['said']} → {e['expected']}" for e in r.get("errors") or [])
        ),
    )
    section(
        "Said something else",
        "avoided_or_other",
        lambda r: f"{r['item']}. {r['expected']}  you: {r.get('heard_as') or r['said']}",
    )
    section("Silent", "silent", lambda r: f"{r['item']}. {r['cue']} → {r['expected']}")
    section("Unclear audio", "unclear_audio", lambda r: f"{r['item']}. {r['expected']}")
    good = [r for r in rows if r["status"] == "produced"]
    if good:
        out.append(f"Said right ({len(good)}): " + ", ".join(str(r["item"]) for r in good))
        out.append("")
    rates = [f"{name}: {v['produced']}/{v['items']} right" + (f", {v['with_errors']} with errors"
             if v["with_errors"] else "") for name, v in s["by_section"].items()]  # fmt: skip
    if rates:
        out.append("By section: " + "; ".join(rates))
    if s.get("latency_median_s") is not None:
        trend = ""
        if s.get("latency_first_half_s") is not None and s.get("latency_second_half_s") is not None:
            trend = (f" (first half {s['latency_first_half_s']:.1f} s, second half "
                     f"{s['latency_second_half_s']:.1f} s)")  # fmt: skip
        out.append(
            f"Answer latency: median {s['latency_median_s']:.1f} s after the pause opened{trend}"
        )
    out.append(
        f"Audio: {q['audio_s'] / 60:.0f} min, {q['words']} words recognised"
        + (f", speech {q['snr_db']:.0f} dB over the noise" if q.get("snr_db") is not None else "")
        + f". Alignment: {len(q['pieces'])} stretch(es) (pauses: {max(0, len(q['pieces']) - 1)}), "
        f"{s['scored']} of {s['items']} items scored"
        + (f", {c[NOT_SCORED]} left out as uncertain" if c[NOT_SCORED] else "")
        + (f"; played at {q['speed']}×" if abs(q.get("speed", 1) - 1) > 0.05 else "")
        + ("; the lesson's audio is in the recording (no headphones?), so speech over it was "
           "ignored" if s.get("bleed") else "")
        + "."
    )  # fmt: skip
    if view:
        out += ["", f"Flashcards vs speaking: {view['recognised']} words you recognise on "
                f"flashcards; {view['produced']} of them said in a recording so far."]  # fmt: skip
        tried = view.get("tried_not_produced") or []
        if tried:
            out.append("Tried but not yet right: " + ", ".join(t["word"] for t in tried[:15]))
    out += ["", "Log only for now: this doesn't change your lessons or flashcards."]
    if link:
        out.append(link)
    return "\n".join(out)


def page_view(rec: dict[str, Any]) -> dict[str, Any]:
    """A record as the page shows it: no storage keys, no model usage."""
    hide = {"audio_key", "llm", "by"}
    return {k: v for k, v in rec.items() if k not in hide}
