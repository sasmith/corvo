"""Render one LessonScript to all outputs in out/<lesson-id>/.

The lesson is added to out/manifest.json (which the feed is built from), the TTS
characters it cost go to the cost log, and with `[storage]` configured the lesson
directory and manifest are uploaded and the clip cache is shared through it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from . import manifest
from .config import Config
from .cost import log_tts
from .schema import LessonScript, Timeline
from .sequence import build_timeline
from .speechrate import dialog_rates
from .storage import download, make_storage, upload, upload_tree
from .tts import ClipCache
from .voices import cast_for


@dataclass
class RenderResult:
    lesson_dir: Path
    timeline: Timeline
    files: dict[str, Path] = field(default_factory=dict)
    # voice role -> ("provider:voice", syllables/s of normal dialog, of the final listen)
    speech_rates: dict[str, tuple[str, float, float]] = field(default_factory=dict)
    tts_characters: dict[str, int] = field(default_factory=dict)  # newly synthesized
    lang: str = ""


def _mmss(seconds: float) -> str:
    m, s = divmod(int(round(seconds)), 60)
    return f"{m:02d}:{s:02d}"


def transcript(timeline: Timeline, script: LessonScript) -> str:
    names = {"narrator": "Narrator"}
    for sp in script.speakers:
        names.setdefault(sp.voice_role, sp.name)
    out: list[str] = [f"{script.title} ({script.id})", ""]
    chapter = None
    for seg in timeline.segments:
        if seg.chapter != chapter:
            chapter = seg.chapter
            out += ["", f"## {chapter}", ""]
        pause = f"   [pause {seg.pause_after_s:.1f}s]" if seg.pause_after_s >= 1.0 else ""
        out.append(f"[{_mmss(seg.start_s)}] {names.get(seg.voice, seg.voice)}: {seg.text}{pause}")
    out += ["", f"Total: {_mmss(timeline.duration_s)}"]
    return "\n".join(out) + "\n"


def render_lesson(
    script: LessonScript,
    cfg: Config,
    *,
    provider: str | None = None,
    mp3: bool = True,
    pdf: bool = True,
    anki: bool = True,
    out_dir: Path | None = None,
) -> RenderResult:
    lesson_dir = (out_dir or cfg.out_dir) / script.id
    lesson_dir.mkdir(parents=True, exist_ok=True)

    store = make_storage(cfg.storage)
    cast = cast_for(script, cfg.tts, provider)
    cache = ClipCache(cfg.tts, cast, remote=store)

    # Durations come from real (cached) TTS clips, so pauses fit the actual audio.
    timeline = build_timeline(script, cfg.lesson, cache.duration)
    final = [s for s in timeline.segments if s.chapter == "Listen again"]
    rest = [s for s in timeline.segments if s.chapter != "Listen again"]
    rates = dialog_rates(rest, script.lang)
    final_rates = dialog_rates(final, script.lang)
    result = RenderResult(
        lesson_dir=lesson_dir,
        timeline=timeline,
        lang=script.lang,
        speech_rates={role: (str(cast[role]), r, final_rates[role]) for role, r in rates.items()},
    )

    def write(name: str, text: str) -> None:
        path = lesson_dir / name
        path.write_text(text, encoding="utf-8")
        result.files[name] = path

    write("script.json", script.model_dump_json(indent=2))
    write("timeline.json", timeline.model_dump_json(indent=2))
    write("transcript.txt", transcript(timeline, script))

    if mp3:
        from .audio import render_mp3

        path = lesson_dir / "lesson.mp3"
        render_mp3(timeline, cache, path, title=f"{script.id}: {script.title}", artist="Comenius")
        result.files["lesson.mp3"] = path
    if pdf:
        from .pdf import render_pdf

        result.files["lesson.pdf"] = render_pdf(script, lesson_dir / "lesson.pdf")
    if anki:
        from .anki import render_anki

        result.files["lesson.apkg"] = render_anki(
            script, cache, lesson_dir / "lesson.apkg", lesson_dir / "media"
        )

    meta = {
        "id": script.id,
        "title": script.title,
        "setting": script.setting,
        "lang": script.lang,
        "dialect": script.dialect,
        "duration_s": timeline.duration_s,
        "learner_pause_s": round(timeline.learner_pause_s(), 1),
        "chapters": [c.model_dump() for c in timeline.chapters],
        "voices": {role: str(ref) for role, ref in cast.items()},
        "syllables_per_s": rates,
        "final_listen_syllables_per_s": final_rates,
        "tempo_method": cfg.lesson.tempo_method,
        "rendered_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "files": sorted(result.files),
    }
    write("meta.json", json.dumps(meta, indent=2, ensure_ascii=False))
    result.tts_characters = dict(cache.characters)
    log_tts(cfg, script.id, result.tts_characters)

    out = out_dir or cfg.out_dir
    if store:
        # The durable manifest is the truth (local out/ may be scratch, as on Lambda).
        download(store, cfg.storage_key("out", manifest.MANIFEST), out / manifest.MANIFEST)
    manifest.upsert(out, manifest.entry(meta, lesson_dir))
    if store:
        upload_tree(store, lesson_dir, cfg.storage_key("out", script.id))
        upload(store, out / manifest.MANIFEST, cfg.storage_key("out", manifest.MANIFEST))
    return result
