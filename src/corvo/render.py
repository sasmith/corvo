"""Render one LessonScript to all outputs in out/<lesson-id>/.

The lesson is added to out/manifest.json (which the feed is built from), the TTS
characters it cost go to the cost log, and with `[storage]` configured the lesson
directory and manifest are uploaded and the clip cache is shared through it.
"""

from __future__ import annotations

import json
import logging
import shutil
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
from .tts import AUTH, ClipCache, ProviderUnavailable, TTSError, VoiceRef
from .voices import POOL, cast_for, pool_providers

log = logging.getLogger("corvo")


@dataclass
class RenderResult:
    lesson_dir: Path
    timeline: Timeline
    files: dict[str, Path] = field(default_factory=dict)
    # voice role -> ("provider:voice", syllables/s of normal dialog, of the final listen)
    speech_rates: dict[str, tuple[str, float, float]] = field(default_factory=dict)
    tts_characters: dict[str, int] = field(default_factory=dict)  # newly synthesized
    lang: str = ""
    # Pool providers dropped for this lesson (out of credits): provider -> reason.
    unavailable: dict[str, str] = field(default_factory=dict)
    # Of those, the ones that rejected their key or subscription (tts.AUTH).
    down: dict[str, str] = field(default_factory=dict)
    # Providers that synthesized new audio for the final cast (so they work).
    synthesized_by: set[str] = field(default_factory=set)


class RecastFailed(TTSError):
    """No cast is left once the providers that failed this run are dropped."""

    def __init__(self, message: str, dropped: dict[str, str], down: dict[str, str]) -> None:
        super().__init__(message)
        self.dropped = dropped
        self.down = down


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


def _synthesize(
    script: LessonScript,
    cfg: Config,
    cache: ClipCache,
    lesson_dir: Path,
    *,
    mp3: bool,
    anki: bool,
) -> tuple[Timeline, dict[str, Path]]:
    """Everything that needs TTS: the timeline, the MP3, and the Anki deck."""
    # Durations come from real (cached) TTS clips, so pauses fit the actual audio.
    timeline = build_timeline(script, cfg.lesson, cache.duration)
    files: dict[str, Path] = {}
    if mp3:
        from .audio import render_mp3

        path = lesson_dir / "lesson.mp3"
        render_mp3(timeline, cache, path, title=f"{script.id}: {script.title}", artist="Corvo")
        files["lesson.mp3"] = path
    if anki:
        from .anki import render_anki

        files["lesson.apkg"] = render_anki(
            script, cache, lesson_dir / "lesson.apkg", lesson_dir / "media"
        )
    return timeline, files


def render_lesson(
    script: LessonScript,
    cfg: Config,
    *,
    provider: str | None = None,
    mp3: bool = True,
    pdf: bool = True,
    anki: bool = True,
    out_dir: Path | None = None,
    version: int | None = None,
    down: dict[str, str] | None = None,
) -> RenderResult:
    """`version`: the lesson's version when it replaces an earlier one (replace.py).
    `down`: pool providers already known to reject their key this run (health.probe),
    provider -> reason; they're left out of the cast from the start."""
    lesson_dir = (out_dir or cfg.out_dir) / script.id
    lesson_dir.mkdir(parents=True, exist_ok=True)
    if script.extra is not None:
        anki = False  # extra listening (extras.py): no flashcards
    store = make_storage(cfg.storage)
    # In pool mode a provider that's out of credits or rejects its key
    # (ProviderUnavailable) is dropped and the lesson recast from the rest; clips already
    # made by the others are cached.
    pool = (provider or cfg.tts.provider) == POOL
    usable = pool_providers(cfg.tts)[0] if pool else None
    auth: dict[str, str] = {}
    dropped: dict[str, str] = {}
    first_cast: dict[str, VoiceRef] | None = None
    if usable is not None and (known := {p: r for p, r in (down or {}).items() if p in usable}):
        try:  # the cast the lesson would have had, for meta.json
            first_cast = cast_for(script, cfg.tts, provider, available=usable)
        except TTSError:
            pass
        dropped.update(known)
        auth.update(known)
        usable = usable - set(known)
    billed: dict[str, int] = {}  # characters sent, over every attempt
    while True:
        try:
            cast = cast_for(script, cfg.tts, provider, available=usable)
        except TTSError as e:
            if not dropped:
                raise
            raise RecastFailed(f"{e} (dropped for this run: {dropped})", dropped, auth) from e
        first_cast = first_cast or cast
        cache = ClipCache(cfg.tts, cast, remote=store, down=set(dropped))
        try:
            timeline, media = _synthesize(script, cfg, cache, lesson_dir, mp3=mp3, anki=anki)
            break
        except ProviderUnavailable as e:
            if usable is None or e.provider not in usable:
                raise
            log.warning("%s: %s; recasting without it", script.id, e)
            dropped[e.provider] = e.reason
            if e.kind == AUTH:
                auth[e.provider] = e.reason
            usable = usable - {e.provider} - set(cache.failed)
            shutil.rmtree(lesson_dir / "media", ignore_errors=True)  # partial deck audio
        finally:
            for name, n in cache.characters.items():
                billed[name] = billed.get(name, 0) + n
            for name, failed in cache.failed.items():  # short homographs: Azure failed,
                dropped.setdefault(name, failed.reason)  # the speakers said them
                if failed.kind == AUTH:
                    auth.setdefault(name, failed.reason)

    final = [s for s in timeline.segments if s.chapter == "Listen again"]
    rest = [s for s in timeline.segments if s.chapter != "Listen again"]
    rates = dialog_rates(rest, script.lang)
    final_rates = dialog_rates(final, script.lang)
    result = RenderResult(
        lesson_dir=lesson_dir,
        timeline=timeline,
        lang=script.lang,
        speech_rates={
            role: (str(cast[role]), r, final_rates.get(role, r))  # an extra has no final listen
            for role, r in rates.items()
        },
        unavailable=dropped,
        down=auth,
        synthesized_by={p for p, n in cache.characters.items() if n},
    )
    result.files.update(media)
    if "lesson.apkg" in media:
        from .cards import write_cards

        # The page's review cards: the deck's notes, read back from the deck itself.
        if cards := write_cards(lesson_dir, script.lang, cfg.feed, script.formulas):
            result.files[cards.name] = cards

    def write(name: str, text: str) -> None:
        path = lesson_dir / name
        path.write_text(text, encoding="utf-8")
        result.files[name] = path

    write("script.json", script.model_dump_json(indent=2))
    write("timeline.json", timeline.model_dump_json(indent=2))
    write("transcript.txt", transcript(timeline, script))

    if pdf:
        from .pdf import render_pdf

        result.files["lesson.pdf"] = render_pdf(
            script, lesson_dir / "lesson.pdf", romaji=cfg.lesson.romaji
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
        # A second speaker reusing the only voice of their gender, pitch-shifted.
        **(
            {"voice_pitch": {r: ref.pitch for r, ref in cast.items() if ref.pitch != 1.0}}
            if any(ref.pitch != 1.0 for ref in cast.values())
            else {}
        ),
        "syllables_per_s": rates,
        "final_listen_syllables_per_s": final_rates,
        "tempo_method": cfg.lesson.tempo_method,
        "rendered_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "files": sorted(result.files),
    }
    if version and version > 1:
        meta["version"] = version
    if script.extra is not None:
        meta["extra"] = script.extra.model_dump()
    if dropped and first_cast is not None:
        # Recast because a provider was out of credits: what was dropped, and the cast
        # the lesson would have had.
        meta["recast"] = {
            "dropped": dropped,
            "planned_voices": {role: str(ref) for role, ref in first_cast.items()},
            # rejected their key or subscription (vs. out of credits)
            **({"auth_failed": sorted(auth)} if auth else {}),
        }
    write("meta.json", json.dumps(meta, indent=2, ensure_ascii=False))
    result.tts_characters = billed
    log_tts(cfg, script.id, result.tts_characters, kind="tts" if script.extra is None else "extra")

    out = out_dir or cfg.out_dir
    if store:
        # The durable manifest is the truth (local out/ may be scratch, as on Lambda).
        download(store, cfg.storage_key("out", manifest.MANIFEST), out / manifest.MANIFEST)
    manifest.upsert(out, manifest.entry(meta, lesson_dir))
    if store:
        upload_tree(store, lesson_dir, cfg.storage_key("out", script.id))
        upload(store, out / manifest.MANIFEST, cfg.storage_key("out", manifest.MANIFEST))
    return result
