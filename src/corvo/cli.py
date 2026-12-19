"""Corvo: generated, audio-first language lessons. `comenius`, its old name, also works."""

from __future__ import annotations

import json
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from .config import Config, ConfigError, load_config
from .schema import LessonScript, LessonSpec
from .state import LearnerState

if TYPE_CHECKING:
    from .generate import GenerationReport
    from .render import RenderResult

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)

ConfigOpt = Annotated[
    Path | None, typer.Option("--config", "-c", help="Path to corvo.toml.", show_default=False)
]
LangOpt = Annotated[
    str | None,
    typer.Option(help="Language code (default: the course's, else es).", show_default=False),
]

_course: str | None = None


@app.callback()
def main(
    course: Annotated[
        str | None,
        typer.Option(
            "--course",
            envvar=["CORVO_COURSE", "COMENIUS_COURSE"],
            help="Course (learner × language) to work on; see `corvo course list`.",
            show_default=False,
        ),
    ] = None,
) -> None:
    """Generated, audio-first language lessons."""
    global _course
    _course = course


def _cfg(path: Path | None) -> Config:
    try:
        return load_config(path, _course)
    except ConfigError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from None


def _lang(cfg: Config, lang: str | None) -> str:
    """--lang if given, else the configured (course) language. A course has one language."""
    if lang and cfg.course and lang != cfg.lang:
        raise typer.BadParameter(f"course {cfg.course} is {cfg.lang!r}, not {lang!r}")
    return lang or cfg.lang


def _state(cfg: Config) -> AbstractContextManager[LearnerState]:
    from .courses import course_state

    return course_state(cfg)


def _files(cfg: Config) -> AbstractContextManager[None]:
    from .courses import course_files

    return course_files(cfg)


def _warn_skipped_voices(cfg: Config, provider: str | None) -> None:
    """In pool mode, say which providers' voices are left out and why."""
    from .voices import POOL, pool_providers

    if (provider or cfg.tts.provider) != POOL:
        return
    skipped = pool_providers(cfg.tts)[1]
    if skipped:
        why = ", ".join(f"{p} ({reason})" for p, reason in skipped.items())
        typer.echo(f"Voice pool: skipping {why}", err=True)


def _load_script(path: Path) -> LessonScript:
    return LessonScript.model_validate_json(path.read_text(encoding="utf-8"))


def _load_spec(path: Path) -> LessonSpec:
    return LessonSpec.from_file(path)


def _mmss(s: float) -> str:
    return f"{int(s // 60)}:{int(s % 60):02d}"


@app.command()
def render(
    lessons: Annotated[list[Path], typer.Argument(help="Lesson script JSON file(s).")],
    provider: Annotated[
        str | None,
        typer.Option(
            help="espeak, kokoro, polly, azure, openai, elevenlabs, or pool (mix providers)."
        ),
    ] = None,
    out: Annotated[Path | None, typer.Option(help="Output directory.")] = None,
    mp3: bool = True,
    pdf: bool = True,
    anki: bool = True,
    config: ConfigOpt = None,
) -> None:
    """Render lesson scripts to MP3, PDF, and Anki deck."""
    cfg = _cfg(config)
    _warn_skipped_voices(cfg, provider)
    with _files(cfg):
        for path in lessons:
            _render_one(_load_script(path), cfg, provider, mp3, pdf, anki, out)


def _render_one(
    script: LessonScript,
    cfg: Config,
    provider: str | None,
    mp3: bool,
    pdf: bool,
    anki: bool,
    out: Path | None,
) -> None:
    from .render import render_lesson

    typer.echo(f"Rendering {script.id}: {script.title} ...")
    result = render_lesson(script, cfg, provider=provider, mp3=mp3, pdf=pdf, anki=anki, out_dir=out)
    t = result.timeline
    typer.echo(
        f"  {_mmss(t.duration_s)} total, "
        f"{round(100 * t.learner_pause_s() / t.duration_s)}% learner pauses, "
        f"{len(t.segments)} segments"
    )
    _echo_rates(result)
    for name in sorted(result.files):
        typer.echo(f"  {result.files[name]}")


@app.command()
def timeline(
    lesson: Annotated[Path, typer.Argument(help="Lesson script JSON.")],
    full: Annotated[bool, typer.Option(help="Print every segment.")] = False,
    buildup: Annotated[
        bool, typer.Option(help="Print each dialog line's build-up fragments, for review.")
    ] = False,
    short_clips: Annotated[
        bool,
        typer.Option(
            "--short-clips",
            help="List target-language clips of one or two words (marking those spelled like "
            "English words) and the context they're voiced with.",
        ),
    ] = False,
    config: ConfigOpt = None,
) -> None:
    """Preview a lesson's structure using estimated durations (no TTS)."""
    from .sequence import build_timeline, buildup_fragments
    from .sequence import short_clips as find_short_clips

    cfg = _cfg(config)
    script = _load_script(lesson)
    if short_clips:
        clips = find_short_clips(build_timeline(script, cfg.lesson), script.lang)
        for seg, english in clips:
            mark = "EN-homograph" if english else ""
            ctx = "carrier" if seg.context.previous or seg.context.next else "NO CONTEXT"
            typer.echo(f"{_mmss(seg.start_s):>6} {seg.kind:<12} {seg.text:<20} {mark:<13} {ctx}")
        typer.echo(f"{len(clips)} short clips, {sum(e for _, e in clips)} spelled like English")
        return
    if buildup:
        for i, line in enumerate(script.dialog):
            source = "chunks" if line.chunks else "rules"
            typer.echo(f"[{i}] {line.text}   ({source})")
            frags = buildup_fragments(
                line.text, cfg.lesson.max_buildup_steps, script.lang, line.chunks
            )
            for frag in frags[:-1]:
                typer.echo(f"      {frag}")
        return
    t = build_timeline(script, cfg.lesson)
    typer.echo(f"~{_mmss(t.duration_s)} estimated, {len(t.segments)} segments")
    for c in t.chapters:
        typer.echo(f"  {_mmss(c.start_s):>6}  {c.title}")
    if full:
        for s in t.segments:
            pause = f"  [{s.pause_after_s:.1f}s]" if s.pause_after_s >= 1 else ""
            typer.echo(f"{_mmss(s.start_s):>6} {s.kind:<12} {s.voice:<9} {s.text}{pause}")


@app.command()
def validate(
    lesson: Annotated[Path, typer.Argument(help="Lesson script JSON.")],
    spec: Annotated[Path | None, typer.Option(help="Check against a lesson spec.")] = None,
) -> None:
    """Run deterministic checks on a lesson script."""
    from .validate import validate_script

    issues = validate_script(_load_script(lesson), _load_spec(spec) if spec else None)
    for issue in issues:
        typer.echo(str(issue))
    if not issues:
        typer.echo("No issues.")
    if any(i.severity == "error" for i in issues):
        raise typer.Exit(1)


@app.command()
def generate(
    spec: Annotated[Path, typer.Argument(help="Lesson spec (YAML or JSON).")],
    out: Annotated[
        Path | None,
        typer.Option(
            help="Directory for generated scripts (default: lessons_dir).", show_default=False
        ),
    ] = None,
    then_render: Annotated[bool, typer.Option("--render", help="Render after generating.")] = False,
    provider: Annotated[str | None, typer.Option(help="TTS provider for --render.")] = None,
    cache: Annotated[bool, typer.Option(help="Reuse a cached generation for this spec.")] = True,
    review: Annotated[bool, typer.Option(help="Run the native-speaker review pass.")] = True,
    record: Annotated[
        bool, typer.Option(help="Record the lesson in learner state once accepted.")
    ] = False,
    then_publish: Annotated[
        bool, typer.Option("--publish", help="Upload the podcast site after rendering.")
    ] = False,
    config: ConfigOpt = None,
) -> None:
    """Generate a lesson script with Claude ([llm] backend: API key or Claude Code)."""
    cfg = _cfg(config)
    with _files(cfg):
        _generate_cmd(
            cfg, _load_spec(spec), out, then_render, provider, cache, review, record, then_publish
        )


def _generate_cmd(
    cfg: Config,
    spec: LessonSpec,
    out: Path | None,
    then_render: bool,
    provider: str | None,
    cache: bool,
    review: bool,
    record: bool,
    then_publish: bool,
) -> None:
    script, report = _generate_and_save(
        spec, cfg, out or cfg.lessons_dir, cache=cache, review=review
    )
    if then_render:
        from .render import render_lesson

        _warn_skipped_voices(cfg, provider)
        result = render_lesson(script, cfg, provider=provider)
        typer.echo(f"  rendered to {result.lesson_dir}")
        _echo_rates(result)
    if record:
        if not report.accepted:
            typer.echo("  not recorded: lesson needs review first (corvo state add after fixing)")
            raise typer.Exit(1)
        seq = LearnerState(cfg.state.path).record_lesson(script)
        typer.echo(f"  recorded as lesson #{seq} in {cfg.state.path}")
    if then_publish:
        if not then_render:
            raise typer.BadParameter("--publish needs --render")
        _publish(cfg)


def _generate_and_save(
    spec: LessonSpec, cfg: Config, out: Path, *, cache: bool = True, review: bool = True
) -> tuple[LessonScript, GenerationReport]:
    """Generate a lesson, write <out>/<id>.json and its .report.json, and print the outcome."""
    from .cost import log_llm
    from .generate import Generator

    typer.echo(f"Generating {spec.id} ({spec.topic}) with {cfg.llm.model} ...")
    script, report = Generator(cfg.llm).generate(spec, use_cache=cache, review=review)
    log_llm(cfg, spec.id, report.usage)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{script.id}.json"
    path.write_text(script.model_dump_json(indent=2), encoding="utf-8")
    (out / f"{script.id}.report.json").write_text(
        json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    status = "accepted" if report.accepted else "NEEDS REVIEW"
    typer.echo(f"  {status} after {report.attempts} attempt(s): {path}")
    for line in report.issues + [f"(minor) {m}" for m in report.review_minor]:
        typer.echo(f"  - {line}")
    return script, report


def _write_spec(spec: LessonSpec, path: Path) -> None:
    import yaml

    text = yaml.safe_dump(
        spec.model_dump(mode="json", exclude_defaults=False), allow_unicode=True, sort_keys=False
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@app.command()
def feed(
    out: Annotated[Path | None, typer.Option(help="Rendered lessons directory.")] = None,
    config: ConfigOpt = None,
) -> None:
    """Build the podcast site (feed.xml + MP3/PDF/decks) locally, without uploading."""
    from .feed import build_feed

    cfg = _cfg(config)
    try:
        base = cfg.feed.public_url()
    except ConfigError as e:
        typer.echo(str(e))
        raise typer.Exit(1) from None
    path = build_feed(out or cfg.out_dir, cfg.feed.site_dir, cfg.feed, base)
    typer.echo(f"Wrote {path}")


def _echo_rates(result: RenderResult) -> None:
    from .langs import get_language

    lng = get_language(result.lang)
    for role, (voice, rate, final) in sorted(result.speech_rates.items()):
        typer.echo(
            f"  {role} ({voice}): {rate:.1f} syllables/s "
            f"(native {lng.name} ~{lng.native_syllables_per_s}); "
            f"final listen {final:.1f} (×{final / rate:.2f})"
        )


def _publish(cfg: Config, out: Path | None = None) -> None:
    from .publish import PublishError, publish

    if cfg.course and not cfg.feed.prefix.strip("/"):
        typer.echo(f"Set [feed] prefix in {cfg.courses_dir / cfg.course / 'course.toml'}")
        raise typer.Exit(1)
    try:
        result = publish(out or cfg.out_dir, cfg.feed)
    except (PublishError, ConfigError) as e:
        typer.echo(str(e))
        raise typer.Exit(1) from None
    typer.echo(f"Uploaded {len(result.uploaded)} file(s), {len(result.unchanged)} unchanged.")
    typer.echo(f"Feed: {result.feed_url}")
    if cfg.course and cfg.storage.url:
        from .listened import write_index
        from .storage import make_storage

        store = make_storage(cfg.storage)
        if store is not None:
            write_index(cfg, store)  # the lesson page's episode list


@app.command("publish")
def publish_cmd(
    out: Annotated[Path | None, typer.Option(help="Rendered lessons directory.")] = None,
    config: ConfigOpt = None,
) -> None:
    """Build the podcast site and upload it to the bucket set under feed in corvo.toml."""
    _publish(_cfg(config), out)


state_app = typer.Typer(no_args_is_help=True, help="Learner state: lessons done, review schedule.")
app.add_typer(state_app, name="state")


@state_app.command("add")
def state_add(
    lessons: Annotated[list[Path], typer.Argument(help="Lesson script JSON file(s), in order.")],
    config: ConfigOpt = None,
) -> None:
    """Record lessons as done: their grammar, words, and lines become review items."""
    cfg = _cfg(config)
    with _state(cfg) as st:
        for path in lessons:
            script = _load_script(path)
            if cfg.course and script.lang != cfg.lang:
                raise typer.BadParameter(f"{path} is {script.lang!r}; {cfg.course} is {cfg.lang!r}")
            seq = st.record_lesson(script)
            typer.echo(f"Recorded {script.id} ({script.title}) as lesson #{seq}")


@state_app.command("assume")
def state_assume(
    through: Annotated[
        str | None,
        typer.Option(
            help="Mark every syllabus point up to and including this id, or through the end "
            "of a band (e.g. HSK2)."
        ),
    ] = None,
    ids: Annotated[str | None, typer.Option(help="Comma-separated syllabus ids.")] = None,
    words: Annotated[
        str | None,
        typer.Option(help="Comma-separated words (dictionary forms) the learner already knows."),
    ] = None,
    lang: LangOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Mark grammar (and words) you already know, so planning starts at the right place."""
    from .syllabus import load_syllabus

    cfg = _cfg(config)
    lang = _lang(cfg, lang)
    syl = load_syllabus(lang)
    chosen: list[str] = []
    if through:
        try:
            chosen += syl.through(through)
        except KeyError:
            raise typer.BadParameter(f"{through!r} is not a {lang} syllabus id or band") from None
    if ids:
        try:
            chosen += [syl.get(i.strip()).id for i in ids.split(",") if i.strip()]
        except KeyError as e:
            raise typer.BadParameter(f"{e.args[0]!r} is not a {lang} syllabus id") from None
    known_words = [w.strip() for w in (words or "").split(",") if w.strip()]
    if not chosen and not known_words:
        raise typer.BadParameter("give --through, --ids, or --words")
    with _state(cfg) as st:
        added = st.assume_grammar(lang, chosen) if chosen else 0
        added_words = st.assume_words(lang, known_words) if known_words else 0
    if chosen:
        typer.echo(f"Marked {added} new point(s) as known ({len(chosen)} given).")
    if known_words:
        typer.echo(f"Marked {added_words} new word(s) as known ({len(known_words)} given).")


@state_app.command("show")
def state_show(
    lang: LangOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Summarize what's been learned and what's due."""
    from .syllabus import load_syllabus

    cfg = _cfg(config)
    lang = _lang(cfg, lang)
    with _state(cfg) as st:
        lessons = st.lessons(lang)
        known = st.known_grammar(lang)
        words = st.known_words(lang)
        due = st.due(lang, limit=100)
    syl = load_syllabus(lang)
    if cfg.course:
        typer.echo(f"Course: {cfg.course} ({lang})")
    typer.echo(f"State: {st.path}")
    typer.echo(f"Lessons: {len(lessons)}" + (f" (last: {lessons[-1].id})" if lessons else ""))
    typer.echo(f"Grammar: {len(known & {p.id for p in syl.points})}/{len(syl.points)} points")
    nxt = syl.next_points(known, n=1)
    if nxt:
        typer.echo(f"  next: {nxt[0].id} ({nxt[0].title})")
    typer.echo(f"Words: {len(words)}")
    typer.echo(f"Due for review in the next lesson: {len(due)}")
    for item in due[: cfg.state.review_items]:
        typer.echo(f"  {item.prompt_en} -> {item.answer}")


@app.command()
def plan(
    topic: Annotated[
        str | None,
        typer.Option(
            help="What the lesson is about (default: next in the queue, else next built-in topic)."
        ),
    ] = None,
    situation: Annotated[str, typer.Option(help="Optional scene for the dialog.")] = "",
    lang: LangOpt = None,
    out: Annotated[Path | None, typer.Option("-o", "--out", help="Write the spec here.")] = None,
    config: ConfigOpt = None,
) -> None:
    """Plan the next lesson spec from learner state, the syllabus, and the queue."""
    from .planner import NothingToPlan, plan_next

    cfg = _cfg(config)
    lang = _lang(cfg, lang)
    from .recall import load_recall

    recall = load_recall(cfg)
    try:
        with _state(cfg) as st:
            spec = plan_next(
                st, cfg.state, lang=lang, topic=topic, situation=situation, recall=recall
            )
    except NothingToPlan as e:
        typer.echo(str(e))
        raise typer.Exit(1) from None
    path = out or cfg.specs_dir / f"{spec.id}.yaml"
    _write_spec(spec, path)
    typer.echo(f"Topic: {spec.topic}")
    if spec.required_words:
        typer.echo(f"Queued words: {', '.join(spec.required_words)}")
    typer.echo(
        f"Wrote {path}: grammar {spec.grammar_points or '(syllabus complete)'}, "
        f"{len(spec.known_words)} known words, {len(spec.review)} review items"
    )
    course = f"--course {cfg.course} " if cfg.course else ""
    typer.echo(f"Next: uv run corvo {course}generate {path} --render --record")


@app.command("next")
def next_lessons(
    count: Annotated[int, typer.Option(help="How many lessons to make.")] = 1,
    provider: Annotated[str | None, typer.Option(help="TTS provider (e.g. pool).")] = None,
    then_publish: Annotated[
        bool, typer.Option("--publish", help="Upload the podcast site at the end.")
    ] = False,
    anki: Annotated[
        bool, typer.Option("--anki", help="Push decks to Anki (AnkiConnect) at the end.")
    ] = False,
    remarkable: Annotated[
        bool, typer.Option("--remarkable", help="Upload new PDFs to the reMarkable at the end.")
    ] = False,
    lang: LangOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Plan, generate, render, and record the next lessons, each planned after the last.

    Stops at the first lesson that fails its checks: it isn't recorded, so planning
    again would only repeat it. Fix it and `corvo state add` it, then run again.
    """
    cfg = _cfg(config)
    lang = _lang(cfg, lang)
    _warn_skipped_voices(cfg, provider)
    with _state(cfg) as state:
        made = _make_lessons(cfg, state, lang, count, provider)
    typer.echo(f"Made {made} lesson(s).")
    if made and then_publish:
        _publish(cfg)
    if made and anki:
        from .ankiconnect import AnkiConnect, AnkiConnectError, push_decks

        try:
            decks = push_decks(cfg.out_dir, AnkiConnect(cfg.anki.url))
        except AnkiConnectError as e:
            typer.echo(str(e))
            raise typer.Exit(1) from None
        typer.echo(f"Pushed {len(decks)} deck(s) to Anki and synced.")
    if made and remarkable:
        _push_remarkable(cfg)
    if made < count:
        raise typer.Exit(1)


def _make_lessons(
    cfg: Config, state: LearnerState, lang: str, count: int, provider: str | None
) -> int:
    from .planner import NothingToPlan, plan_next
    from .recall import load_recall
    from .render import render_lesson

    made = 0
    for n in range(1, count + 1):
        try:
            spec = plan_next(state, cfg.state, lang=lang, recall=load_recall(cfg))
        except NothingToPlan as e:
            typer.echo(str(e))
            break
        typer.echo(f"[{n}/{count}] {spec.id}: {spec.topic}")
        _write_spec(spec, cfg.specs_dir / f"{spec.id}.yaml")
        script, report = _generate_and_save(spec, cfg, cfg.lessons_dir)
        if not report.accepted:
            report_path = cfg.lessons_dir / f"{spec.id}.report.json"
            typer.echo(f"  stopped: {spec.id} needs review (see {report_path})")
            break
        result = render_lesson(script, cfg, provider=provider)
        typer.echo(f"  rendered to {result.lesson_dir}")
        _echo_rates(result)
        seq = state.record_lesson(script)
        typer.echo(f"  recorded as lesson #{seq}")
        made += 1
    return made


queue_app = typer.Typer(no_args_is_help=True, help="Things you want to learn, used by plan.")
app.add_typer(queue_app, name="queue")


@queue_app.command("add")
def queue_add(
    situation: Annotated[
        str | None, typer.Argument(help='A situation, e.g. "Navigating the airport".')
    ] = None,
    lessons: Annotated[int, typer.Option(help="How many lessons on this situation.")] = 1,
    words: Annotated[
        str | None, typer.Option(help="Comma-separated words to work into lessons.")
    ] = None,
    lang: LangOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Add a situation (a short series of lessons) or words to the queue."""
    if (situation is None) == (words is None):
        raise typer.BadParameter("give a situation or --words, not both")
    cfg = _cfg(config)
    lang = _lang(cfg, lang)
    with _state(cfg) as st:
        if situation is not None:
            entry = st.queue_add(lang, "situation", situation, lessons)
        else:
            assert words is not None
            entry = st.queue_add(lang, "words", words, 1)
    typer.echo(f"Added #{entry}")


@queue_app.command("list")
def queue_list(
    lang: LangOpt = None,
    all_: Annotated[bool, typer.Option("--all", help="Include finished entries.")] = False,
    config: ConfigOpt = None,
) -> None:
    """Show the queue with progress."""
    cfg = _cfg(config)
    with _state(cfg) as st:
        entries = st.queue(_lang(cfg, lang))
    shown = [e for e in entries if all_ or not e.complete]
    if not shown:
        typer.echo("Queue is empty.")
    for e in shown:
        unit = "lessons" if e.kind == "situation" else "words known"
        mark = "done" if e.complete else f"{e.done}/{e.total} {unit}"
        typer.echo(f"#{e.id:<3} {e.kind:<9} {e.text}  [{mark}]")


@queue_app.command("remove")
def queue_remove(
    entry_id: Annotated[int, typer.Argument(help="Entry number from queue list.")],
    config: ConfigOpt = None,
) -> None:
    """Remove an entry from the queue."""
    with _state(_cfg(config)) as st:
        st.queue_remove(entry_id)
    typer.echo(f"Removed #{entry_id}")


@app.command()
def syllabus(
    lang: Annotated[str, typer.Option(help="Language code.")] = "es",
    level: Annotated[str | None, typer.Option(help="Only this CEFR level, e.g. A1.")] = None,
    known: Annotated[
        str | None, typer.Option(help="Comma-separated known ids; show what's next.")
    ] = None,
    full: Annotated[bool, typer.Option(help="Show descriptions and examples.")] = False,
) -> None:
    """List the grammar syllabus, or the next teachable points given what's known."""
    from .syllabus import load_syllabus

    syl = load_syllabus(lang)
    if known is not None:
        known_ids = {k.strip() for k in known.split(",") if k.strip()}
        points = syl.next_points(known_ids, n=5)
        typer.echo(f"Next after {len(known_ids)} known point(s):")
    else:
        points = [p for p in syl.points if level is None or p.level == level.upper()]
    for p in points:
        typer.echo(f"{p.level}  {p.id:<34} {p.title}")
        if full:
            typer.echo(f"      {p.description}")
            typer.echo(f"      e.g. {' / '.join(p.examples)}")


@app.command()
def schema(
    kind: Annotated[str, typer.Argument(help="script or spec")] = "script",
) -> None:
    """Print the JSON Schema for lesson scripts or specs."""
    model = {"script": LessonScript, "spec": LessonSpec}[kind]
    typer.echo(json.dumps(model.model_json_schema(), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    app()


anki_app = typer.Typer(no_args_is_help=True, help="Anki desktop, through the AnkiConnect add-on.")
app.add_typer(anki_app, name="anki")


@anki_app.command("push")
def anki_push(
    out: Annotated[Path | None, typer.Option(help="Rendered lessons directory.")] = None,
    sync: Annotated[bool, typer.Option(help="Sync to AnkiWeb afterward.")] = True,
    config: ConfigOpt = None,
) -> None:
    """Import every rendered lesson's deck into Anki (updates, never duplicates), then sync."""
    from .ankiconnect import AnkiConnect, AnkiConnectError, push_decks

    cfg = _cfg(config)
    try:
        decks = push_decks(out or cfg.out_dir, AnkiConnect(cfg.anki.url), sync=sync)
    except AnkiConnectError as e:
        typer.echo(str(e))
        raise typer.Exit(1) from None
    typer.echo(
        f"Imported {len(decks)} lesson deck(s)" + (" and synced to AnkiWeb." if sync else ".")
    )


@anki_app.command("import-history")
def anki_import_history(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show what would be imported; change nothing.")
    ] = False,
    config: ConfigOpt = None,
) -> None:
    """Copy your Anki review history for this course's cards into its review log, so the
    lesson page's FSRS starts from it. Reads the revlog through AnkiConnect (Anki must be
    open); re-running adds only reviews not imported yet."""
    from .ankiconnect import AnkiConnect, AnkiConnectError, history_entries
    from .reviews import sync

    cfg = _cloud_cfg(config)
    try:
        entries, cards = history_entries(AnkiConnect(cfg.anki.url), cfg.lang)
    except AnkiConnectError as e:
        typer.echo(str(e))
        raise typer.Exit(1) from None
    if not entries:
        typer.echo("No Corvo reviews found in Anki for this course's language.")
        return
    first, last = (_iso_day(entries[0]["at"]), _iso_day(entries[-1]["at"]))
    typer.echo(f"Anki: {len(entries)} review(s) of {cards} card(s), {first} to {last}.")
    if dry_run:
        return
    from .storage import make_storage

    store = make_storage(cfg.storage)
    assert store is not None
    result = sync(cfg, store, entries)
    typer.echo(
        f"Added {len(result.accepted)} to {cfg.course}'s review log "
        f"({len(result.duplicates)} were already there)."
    )


def _iso_day(ms: int) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d")


voices_app = typer.Typer(no_args_is_help=True, help="Find voices to add to the pool.")
app.add_typer(voices_app, name="voices")


@voices_app.command("elevenlabs")
def voices_elevenlabs(lang: Annotated[str, typer.Option(help="Language code.")] = "es") -> None:
    """List your ElevenLabs voices that speak LANG, as [[tts.extra_voices]] entries to paste."""
    from .tts import TTSError
    from .voices import elevenlabs_voices

    try:
        voices = elevenlabs_voices(lang)
    except TTSError as e:
        typer.echo(str(e), err=True)  # stdout may be appended to corvo.toml
        raise typer.Exit(1) from None
    if not voices:
        typer.echo(
            f"No voices verified for {lang!r} in your account. Add some from the ElevenLabs "
            "voice library (filter by language), then run this again.",
            err=True,
        )
        raise typer.Exit(1)
    typer.echo(
        "# Paste into corvo.toml (after the [tts] section). These add to the default pool.\n"
        "# Keep native speakers whose accent you want."
    )
    for v in voices:
        spoken = v.speaks(lang)
        accent = spoken.locale or spoken.accent or v.labels.get("accent") or ""
        gender = v.labels.get("gender") or ""
        typer.echo(f"\n# {v.name}: {v.labels.get('description') or ''} {accent}".rstrip())
        if gender not in ("female", "male"):
            typer.echo("# gender not labeled: set female or male")
        typer.echo("[[tts.extra_voices]]")
        typer.echo('provider = "elevenlabs"')
        typer.echo(f'voice = "{v.voice_id}"')
        typer.echo(f'lang = "{lang}"')
        typer.echo(f'gender = "{gender if gender in ("female", "male") else "female"}"')
        typer.echo(f'accent = "{accent}"')


def _push_remarkable(cfg: Config, out: Path | None = None) -> None:
    from .remarkable import RemarkableError, Rmapi, push_pdfs

    try:
        uploaded = push_pdfs(out or cfg.out_dir, Rmapi(cfg.remarkable.rmapi), cfg.remarkable.folder)
    except RemarkableError as e:
        typer.echo(str(e))
        raise typer.Exit(1) from None
    for name in uploaded:
        typer.echo(f"  uploaded {name}")
    typer.echo(
        f"{len(uploaded)} new PDF(s) in /{cfg.remarkable.folder.strip('/')} on the reMarkable."
    )


remarkable_app = typer.Typer(no_args_is_help=True, help="reMarkable tablet, through rmapi.")
app.add_typer(remarkable_app, name="remarkable")


@remarkable_app.command("push")
def remarkable_push(
    out: Annotated[Path | None, typer.Option(help="Rendered lessons directory.")] = None,
    config: ConfigOpt = None,
) -> None:
    """Upload every rendered lesson PDF that isn't on the reMarkable yet."""
    _push_remarkable(_cfg(config), out)


course_app = typer.Typer(no_args_is_help=True, help="Courses: one learner learning one language.")
app.add_typer(course_app, name="course")


def _shared(config: Path | None) -> dict:
    from .config import shared_settings

    return shared_settings(config)


@course_app.command("add")
def course_add(
    name: Annotated[str, typer.Argument(help="Course name, e.g. learner-es.")],
    lang: Annotated[str, typer.Option(help="Language code.")] = "es",
    title: Annotated[str | None, typer.Option(help="Podcast title.")] = None,
    config: ConfigOpt = None,
) -> None:
    """Create a course: courses/NAME/course.toml with its language and a private feed prefix."""
    from .courses import add_course

    courses_dir = Config.model_validate(_shared(config)).courses_dir
    try:
        path = add_course(courses_dir, name, lang, title)
    except ConfigError as e:
        typer.echo(str(e))
        raise typer.Exit(1) from None
    typer.echo(f"Created {path}. Edit it to override settings for this course.")
    typer.echo(f"Use it with --course {name} or CORVO_COURSE={name}.")


@course_app.command("list")
def course_list(config: ConfigOpt = None) -> None:
    """List courses with their language and lesson count."""
    from .courses import list_courses

    shared = _shared(config)
    courses = list_courses(Config.model_validate(shared).courses_dir, shared)
    if not courses:
        typer.echo("No courses yet (corvo course add NAME --lang es).")
    for c in courses:
        mark = " (default)" if shared.get("default_course") == c.name else ""
        typer.echo(f"{c.name:<16} {c.lang:<4} {c.lessons:>3} lesson(s)  {c.feed_title}{mark}")


@course_app.command("adopt")
def course_adopt(
    name: Annotated[str, typer.Argument(help="Course to move today's files into.")] = "alex-es",
    lang: LangOpt = None,
    dry_run: Annotated[bool, typer.Option(help="Only show what would move.")] = False,
    config: ConfigOpt = None,
) -> None:
    """Move the single-course layout (state.db, specs/, lessons/, out/, site/) into a course.

    The course keeps the feed's bucket prefix and episode GUIDs, so podcast
    subscribers see no change. Afterward, pass --course NAME (or set
    CORVO_COURSE, or default_course in corvo.toml).
    """
    from .courses import adopt

    shared = _shared(config)
    legacy = Config.model_validate(shared)  # the layout without a course, whatever the default
    if lang:
        legacy = legacy.model_copy(update={"lang": lang})
    try:
        plan = adopt(legacy, legacy.courses_dir, name, dry_run=dry_run)
    except ConfigError as e:
        typer.echo(str(e))
        raise typer.Exit(1) from None
    verb = "Would move" if dry_run else "Moved"
    for src, dst in plan.moves:
        typer.echo(f"{verb} {src} -> {dst}")
    if not plan.moves:
        typer.echo("Nothing to move.")
    if dry_run:
        return
    typer.echo(f"Wrote {plan.course_file}")
    typer.echo(
        f'Use --course {name}, export CORVO_COURSE={name}, or put default_course = "{name}" '
        "at the top of corvo.toml."
    )


@app.command()
def intake(
    course: Annotated[
        str | None,
        typer.Option("--course", help="Course to set up (created on accept if it's new)."),
    ] = None,
    lang: Annotated[
        str | None, typer.Option(help="Language (es, zh); required for a new course.")
    ] = None,
    learner_name: Annotated[
        str | None, typer.Option("--learner-name", help="What to call the learner.")
    ] = None,
    no_audio: Annotated[
        bool, typer.Option("--no-audio", help="Show probe sentences instead of playing them.")
    ] = False,
    provider: Annotated[
        str | None, typer.Option(help="TTS provider for probe audio (default: [tts] provider).")
    ] = None,
    model: Annotated[str | None, typer.Option(help="Model (default: [llm] model).")] = None,
    max_turns: Annotated[int, typer.Option(help="Learner replies before a proposal.")] = 20,
    max_probes: Annotated[int, typer.Option(help="Target-language probes at most.")] = 10,
    config: ConfigOpt = None,
) -> None:
    """Interview a learner, probe their level, and propose a course setup to review.

    A short chat (English, then a few probes in the target language) ends in a
    proposal: known grammar and words, queue topics, and [lesson], [schedule] and
    [review] settings. You see it with the exact course.toml diff and the commands it
    would run, then accept, edit it in $EDITOR, re-probe, or quit. Nothing is written
    before you accept.
    """
    from .config import course_config, course_root
    from .intake import IntakeSession, Limits
    from .intake.setup import existing_state
    from .intake.terminal import TerminalIntake
    from .llm import make_backend
    from .storage import StorageError
    from .tts import TTSError

    name = course or _course
    if not name:
        raise typer.BadParameter("give --course NAME")
    shared = _shared(config)
    base = Config.model_validate(shared)
    try:
        exists = (course_root(base.courses_dir, name) / "course.toml").exists()
        cfg = course_config(shared, name) if exists else None
    except ConfigError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from None
    if cfg is None:
        if not lang:
            raise typer.BadParameter(f"course {name} is new: give --lang")
        cfg = base.model_copy(update={"lang": lang, "course": name})
        background = "a new course: nothing recorded yet."
    else:
        lang = _lang(cfg, lang)
        try:
            grammar, words, queued, lessons = existing_state(cfg)
        except StorageError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(1) from None
        background = (
            f"{lessons} lesson(s) recorded, {len(grammar)} grammar point(s) and {len(words)} "
            f"word(s) already known, queue: {', '.join(sorted(queued)) or 'empty'}."
        )
    audio = None
    if not no_audio:
        from .intake.audio import ProbeAudio

        try:
            audio = ProbeAudio(cfg, provider)
        except TTSError as e:
            typer.echo(f"No probe audio ({e}); showing text instead.", err=True)
    backend = make_backend(cfg.llm)
    session = IntakeSession(
        lang=lang,
        backend=backend,
        model=model or cfg.llm.model,
        learner=learner_name or "the learner",
        limits=Limits(max_turns=max_turns, max_probes=max_probes),
        background=background,
    )
    ui = TerminalIntake(session, shared=shared, course=name, audio=audio, say=typer.echo)
    try:
        ui.run()
    except StorageError as e:
        typer.echo(f"\n{e}\nNothing more was written.", err=True)
        raise typer.Exit(1) from None
    finally:
        typer.echo(_usage_line(backend.usage))


def _usage_line(usage: list[dict]) -> str:
    fields = ("input_tokens", "output_tokens", "cache_creation_input_tokens")
    total = {k: sum(c.get(k, 0) for c in usage) for k in (*fields, "cache_read_input_tokens")}
    cost = sum(c.get("cost_usd", 0) for c in usage)
    return (
        f"LLM: {len(usage)} call(s), {total['input_tokens']:,} input "
        f"(+{total['cache_creation_input_tokens']:,} cache write, "
        f"{total['cache_read_input_tokens']:,} cache read), "
        f"{total['output_tokens']:,} output tokens"
        + (f", ~${cost:.2f} API-equivalent" if cost else "")
    )


@app.command()
def cost(config: ConfigOpt = None) -> None:
    """Total the course's cost log: LLM tokens per model and TTS characters per provider."""
    from . import cost as cost_log

    cfg = _cfg(config)
    if cfg.cost_log is None:
        typer.echo("No cost log configured (set cost_log, or use a course).")
        raise typer.Exit(1)
    with _files(cfg):
        entries = cost_log.read(cfg.cost_log)
    sums = cost_log.totals(entries)
    typer.echo(f"Cost log: {cfg.cost_log} ({len(entries)} entries)")
    for model, s in sorted(sums["llm"].items()):
        usd = f", ${s['cost_usd']:.2f} reported" if "cost_usd" in s else ""
        typer.echo(
            f"  LLM {model}: {int(s.get('input_tokens', 0)):,} in / "
            f"{int(s.get('output_tokens', 0)):,} out tokens, {int(s['calls'])} call(s), "
            f"{int(s['lessons'])} lesson(s){usd}"
        )
    for provider, s in sorted(sums["tts"].items()):
        typer.echo(
            f"  TTS {provider}: {int(s['characters']):,} characters, {int(s['lessons'])} lesson(s)"
        )


@app.command()
def sync(
    anki: Annotated[bool, typer.Option(help="Push decks to Anki (AnkiConnect).")] = True,
    remarkable: Annotated[bool, typer.Option(help="Upload new PDFs to the reMarkable.")] = True,
    config: ConfigOpt = None,
) -> None:
    """Pull decks and PDFs made elsewhere (e.g. on AWS) from storage, then push them to Anki
    and the reMarkable. Without [storage], pushes what's in out_dir."""
    from .cloud import pull_outputs
    from .storage import make_storage

    cfg = _cfg(config)
    store = make_storage(cfg.storage)
    if store:
        pulled = pull_outputs(cfg, store)
        typer.echo(f"Pulled {len(pulled)} file(s) from {cfg.storage.url} into {cfg.out_dir}.")
    if anki:
        from .ankiconnect import AnkiConnect, AnkiConnectError, push_decks

        try:
            decks = push_decks(cfg.out_dir, AnkiConnect(cfg.anki.url))
        except AnkiConnectError as e:
            typer.echo(str(e))
            raise typer.Exit(1) from None
        typer.echo(f"Pushed {len(decks)} deck(s) to Anki and synced.")
    if remarkable:
        _push_remarkable(cfg)


cloud_app = typer.Typer(
    no_args_is_help=True, help="Scheduled generation on AWS (see docs/MULTIUSER.md, infra/)."
)
app.add_typer(cloud_app, name="cloud")


def _cloud_cfg(config: Path | None) -> Config:
    cfg = _cfg(config)
    if not cfg.course or not cfg.storage.url:
        typer.echo("Pick a course with [storage] url set (--course NAME).")
        raise typer.Exit(1)
    return cfg


def _deployed_tts(cfg: Config):
    """The course's [tts] as deployed: infra/corvo.cloud.toml (what the Lambdas run with)
    under the course's own course.toml, when run from the repo; else the local one. So
    `cloud status` reports tts.disabled_providers as set for the cloud."""
    from .cli_accounts import CLOUD_SETTINGS
    from .config import course_config, shared_settings

    if not CLOUD_SETTINGS.exists() or not cfg.course:
        return cfg.tts
    try:
        cloud = {**shared_settings(CLOUD_SETTINGS), "courses_dir": str(cfg.courses_dir)}
        return course_config(cloud, cfg.course).tts
    except Exception:  # an unreadable file: the local settings beat no status
        return cfg.tts


@cloud_app.command("status")
def cloud_status(config: ConfigOpt = None) -> None:
    """The course's last scheduled run, unheard lessons, and whether one is due."""
    from .cloud import due, hold_summary, read_status, remote_entries
    from .storage import make_storage

    cfg = _cloud_cfg(config)
    store = make_storage(cfg.storage)
    assert store is not None
    status = read_status(cfg, store)
    entries = remote_entries(cfg, store)
    d = due(cfg, store)
    typer.echo(f"Course: {cfg.course} (schedule {'on' if cfg.schedule.enabled else 'off'})")
    typer.echo(f"Status: {status['status']}" + (f" at {status['at']}" if "at" in status else ""))
    for key in ("lesson", "error"):
        if status.get(key):
            typer.echo(f"  {key}: {status[key]}")
    if hold := hold_summary(status):
        typer.echo(f"  {hold}")
    if status.get("attempts") and status.get("lesson"):
        where = cfg.storage_key("review", status["lesson"])
        typer.echo(f"  attempts: {', '.join(f'{where}/{a}/' for a in status['attempts'])}")
    for issue in status.get("issues", []):
        typer.echo(f"  - {issue}")
    lessons = [e for e in entries if not e.get("extra") and "-x" not in e["id"]]
    typer.echo(f"Published: {len(lessons)}" + (f" (last: {lessons[-1]['id']})" if lessons else ""))
    if cfg.schedule.pacing == "heard":
        from .listened import read_listened

        typer.echo(f"Pacing: heard ({len(read_listened(cfg, store))} marked Listened)")
    typer.echo(f"Due now: {d.lessons} ({d.reason})")
    if status.get("status") == "capped" and status.get("reason"):
        typer.echo(f"  paused: {status['reason']}")
    _echo_extras(cfg, store, entries)
    _echo_spend(cfg, store)
    _echo_review_stats(cfg, store, entries)
    from .health import describe, read_health
    from .voices import POOL

    if status.get("voices_dropped"):
        down = set(status.get("voices_down", []))
        dropped = ", ".join(
            f"{p} ({'key rejected' if p in down else 'out of credits'})"
            for p in sorted(status["voices_dropped"])
        )
        typer.echo(f"  last lesson made without: {dropped}")
    from .cloud import pending_renders

    for p in pending_renders(cfg, store):
        typer.echo(
            f"  {p['lesson']}: render failed at {p['at']} ({p.get('error', '')[:200]}); the "
            "accepted text is kept, and the next run re-renders it without the LLM"
        )
    health = read_health(store)
    # Credits are per account, so this is what the cloud saw for every course.
    named = set(health.get("providers", {}))
    tts = _deployed_tts(cfg)  # the voices the Lambdas run with, not the local corvo.toml's
    if tts.provider == POOL:
        named |= {v.provider for v in tts.pool_voices()}
        named |= {n.split(":")[0] for n in tts.narrators}
    for line in describe(health, sorted(named), set(tts.disabled_providers)):
        typer.echo(line)
    try:
        typer.echo(f"Feed: {cfg.feed.public_url()}/feed.xml")
    except ConfigError:
        pass


def _echo_extras(cfg: Config, store, entries: list) -> None:
    """Extra listening (extras.py): the setting, how many, today's presses left, the
    last run, and what they cost."""
    from . import manifest
    from .extras import cost_per_extra, left_today, read_last
    from .listened import read_listened
    from .spend import cost_log_key, parse_log

    extras = [e["id"] for e in entries if manifest.is_extra(e)]
    last = read_last(cfg, store)
    if not extras and not last and not cfg.extras.per_lesson:
        return
    heard = set(read_listened(cfg, store))
    costs = cost_per_extra(parse_log(store.get(cost_log_key(cfg.course or ""))))
    avg = f", ${sum(costs.values()) / len(costs):.2f} each on average" if costs else ""
    typer.echo(
        f"Extras: {cfg.extras.per_lesson} per lesson; {len(extras)} published "
        f"({sum(1 for x in extras if x in heard)} marked Listened){avg}; "
        f"{left_today(cfg, store)}/{cfg.extras.daily_on_demand} presses left today"
    )
    if last:
        bits = [last.get("status", "?"), last.get("extra") or "", last.get("message") or ""]
        typer.echo(f"  last: {' '.join(b for b in bits if b)} at {last.get('at', '?')}")


def _echo_spend(cfg: Config, store) -> None:
    """This month's spend for the course, its owner, and everything (spend.py)."""
    from .accounts import Accounts
    from .cli_accounts import TABLE_KEY, spend_lines

    try:
        name = _stack_output(store, "AccountsTable", TABLE_KEY, None, cfg.storage.region)
        acc = Accounts.connect(name, cfg.storage.region) if name else None
        for line in spend_lines(cfg, store, acc, course=cfg.course):
            typer.echo(line)
    except Exception as e:  # a report line isn't worth failing status over
        typer.echo(f"Spend: couldn't read it ({type(e).__name__}: {e})")


def _echo_review_stats(cfg: Config, store, entries: list) -> None:
    from .listened import published_ids, read_listened
    from .reviews import stats

    st = stats(cfg, store, published_ids(entries), set(read_listened(cfg, store)))
    if not st.reviewed_cards and not st.new_waiting:
        typer.echo("Flashcards: none yet (cards come from lessons marked Listened)")
        return
    retention = (
        f"{st.retention:.0%} of {st.retention_reviews} in {30} days"
        if st.retention is not None
        else "no reviews of learned cards yet"
    )
    typer.echo(
        f"Flashcards: {st.due} due, {st.reviews_today} reviewed today, "
        f"{st.new_today}/{cfg.review.new_per_day or 'unlimited'} new today "
        f"({st.new_waiting} waiting), "
        f"retention {retention}; {st.reviewed_cards} cards started"
    )


@cloud_app.command("cards")
def cloud_cards(
    force: Annotated[bool, typer.Option(help="Rewrite cards.json that already exist.")] = False,
    config: ConfigOpt = None,
) -> None:
    """Write the review cards (cards.json) of published lessons that don't have them yet,
    from their decks in storage, and publish their clip audio with the feed."""
    from .cards import backfill_lesson
    from .cloud import remote_entries
    from .listened import published_ids
    from .storage import make_storage

    cfg = _cloud_cfg(config)
    store = make_storage(cfg.storage)
    assert store is not None
    for lid in published_ids(remote_entries(cfg, store)):
        b = backfill_lesson(cfg, store, lid, force=force)
        if b.skipped:
            typer.echo(f"{lid}: skipped ({b.skipped})")
        else:
            typer.echo(f"{lid}: {b.notes} notes, {b.media_uploaded} clips published")


@cloud_app.command("annotate-formulas")
def cloud_annotate_formulas(
    lessons: Annotated[list[str], typer.Argument(help="Lesson ids, e.g. es-0009 es-0012.")],
    act: Annotated[
        str, typer.Option(help="Only routine acts whose name contains this, e.g. handing.")
    ] = "",
    yes: Annotated[bool, typer.Option("--yes", help="Write (default: dry run).")] = False,
    backup: Annotated[
        Path | None, typer.Option(help="Where to copy each cards.json first (needed with --yes).")
    ] = None,
    config: ConfigOpt = None,
) -> None:
    """Add "also" and the note to published sentence cards that use a routine act's
    variant ("Aquí está su pan": also aquí tiene), for lessons made before formulas.py.
    Card ids, the production card and review history stay as they are; no audio."""
    from .cards import annotate_past
    from .storage import make_storage

    if yes and backup is None:
        raise typer.BadParameter("--yes needs --backup DIR")
    cfg = _cloud_cfg(config)
    store = make_storage(cfg.storage)
    assert store is not None
    done = annotate_past(cfg, store, lessons, act=act, write=yes, backup=backup)
    for a in done:
        typer.echo(f"{a.lesson} [{a.index}] {a.text}")
        for f, v in a.added.items():
            typer.echo(f"    {f}: {v}")
    verb = "annotated" if yes else "would annotate (dry run; --yes --backup DIR to write)"
    typer.echo(f"{len(done)} card(s) {verb}")


@cloud_app.command("reviews")
def cloud_reviews(
    rebuild: Annotated[
        bool, typer.Option(help="Recompute every card's state from the review log.")
    ] = False,
    config: ConfigOpt = None,
) -> None:
    """Flashcard review totals; --rebuild replays the log into the card state."""
    from .reviews import graded, read_log, retirements
    from .reviews import rebuild as rebuild_state
    from .storage import make_storage

    cfg = _cloud_cfg(config)
    store = make_storage(cfg.storage)
    assert store is not None
    log = read_log(cfg, store)
    kept = len(graded(log))
    undone = sum(1 for e in log if "undo" in e)
    typer.echo(f"Review log: {kept} review(s)" + (f" ({undone} undone)" if undone else ""))
    retired = sum(1 for r in retirements(log).values() if r["retired"])
    if retired:
        typer.echo(f"Retired by the learner: {retired} word(s)/sentence(s)")
    if rebuild:
        result = rebuild_state(cfg, store)
        typer.echo(f"Rebuilt the state of {len(result.cards)} card(s) from the log.")


@cloud_app.command("fsrs")
def cloud_fsrs(
    fit: Annotated[
        bool, typer.Option(help="Fit now (even if the last fit is under a week old) and save.")
    ] = False,
    effect: Annotated[
        bool,
        typer.Option(help="Compare intervals and daily reviews: defaults vs fitted, by focus."),
    ] = False,
    days: Annotated[int, typer.Option(help="Days to simulate for --effect.")] = 30,
    config: ConfigOpt = None,
) -> None:
    """The course's FSRS parameters: fitted to its review log, or the defaults (fsrs_fit.py)."""
    import json as json_

    from . import fsrs_effect, fsrs_fit
    from .cloud import remote_entries
    from .listened import published_ids, read_listened
    from .reviews import (
        RECEPTIVE_SHARE,
        CourseScheduler,
        read_log,
        receptive_settings_for,
        review_view,
    )
    from .srs import Scheduler, Settings
    from .storage import ReadOnlyStorage, make_storage

    cfg = _cloud_cfg(config)
    store = make_storage(cfg.storage)
    assert store is not None
    if fit:
        doc = fsrs_fit.run(cfg, store, force=True)
    else:
        doc = fsrs_fit.read_fit(cfg, store)
    if doc:
        typer.echo(json_.dumps({k: v for k, v in doc.items() if k != "candidate"}, indent=1))
    else:
        typer.echo("Not fitted yet: scheduling uses the FSRS-6 defaults.")
    if not effect:
        return

    store = ReadOnlyStorage(store)  # a what-if: nothing below is saved
    log = read_log(cfg, store)
    trial = fsrs_fit.fit(log, fsrs_fit.fitted_parameters(cfg, store))
    fitted = tuple(trial.get("candidate") or trial.get("parameters") or fsrs_fit.DEFAULTS)
    typer.echo(f"\nFit on today's log ({trial['reviews']} long-term reviews): {trial['status']}")
    typer.echo(f"  log loss {trial.get('log_loss')}, RMSE {trial.get('rmse')}")
    typer.echo("  w = " + ", ".join(f"{x:g}" for x in fitted))
    typer.echo("  defaults: " + ", ".join(f"{x:g}" for x in fsrs_fit.DEFAULTS))

    def scheduler(params: tuple[float, ...], focus: str, cap: int) -> CourseScheduler:
        main = Settings(
            parameters=params,
            desired_retention=cfg.review.desired_retention,
            maximum_interval=cap,
        )
        c = cfg.model_copy(deep=True)
        c.review.focus = focus  # type: ignore[assignment]
        rec = receptive_settings_for(c, main)
        return CourseScheduler(Scheduler(main), Scheduler(rec) if rec else None)

    entries = remote_entries(cfg, store)
    published = published_ids(entries)
    listened = set(read_listened(cfg, store))
    now = int(__import__("time").time() * 1000)
    truth = Scheduler(Settings(parameters=fitted))
    cap, uncapped = cfg.review.max_interval_days, Settings().maximum_interval
    scenarios = [
        ("before: defaults, even", fsrs_fit.DEFAULTS, "even", uncapped),
        ("defaults, even, capped", fsrs_fit.DEFAULTS, "even", cap),
        ("fitted, even, uncapped", fitted, "even", uncapped),
        ("fitted, even, capped", fitted, "even", cap),
        ("fitted, speaking, uncapped", fitted, "speaking", uncapped),
        ("fitted, speaking, capped", fitted, "speaking", cap),
    ]
    typer.echo(f"\nDeck: {fsrs_effect.log_summary(log)}; new_per_day {cfg.review.new_per_day}")
    typer.echo(f"Cap: [review] max_interval_days = {cap}")
    typer.echo("Path of a new card (days to the next review) under each:")
    for label, params, focus, mx in scenarios:
        s = scheduler(params, focus, mx)
        prod, rec = s.main, s.for_card("x/0")
        typer.echo(
            f"  {label:28} production G,G,G,G {fsrs_effect.path(prod, [3, 3, 3, 3, 3], now)}"
            f"  E,E,E {fsrs_effect.path(prod, [4, 4, 4], now)}"
            f"  | receptive G,G,G {fsrs_effect.path(rec, [3, 3, 3, 3], now)}"
        )
    typer.echo(f"\nNow and the next {days} days (simulated; memory from the fitted model):")
    for label, params, focus, mx in scenarios:
        s = scheduler(params, focus, mx)
        c = cfg.model_copy(deep=True)
        c.review.focus = focus  # type: ignore[assignment]
        view = review_view(c, store, published, listened)
        waiting = [x["id"] for x in view["cards"] if x["state"] is None and not x["retired"]]
        iv = fsrs_effect.intervals(log, s, now)
        sim = fsrs_effect.simulate(
            log,
            s,
            truth,
            waiting,
            new_per_day=cfg.review.new_per_day,
            focus=focus,
            receptive_share=RECEPTIVE_SHARE,
            now_ms=now,
            days=days,
        )
        typer.echo(f"  {label}: intervals {json_.dumps(iv)}")
        typer.echo(f"  {' ' * len(label)}  load {json_.dumps(sim)}")


@cloud_app.command("run")
def cloud_run(
    force: Annotated[bool, typer.Option(help="Make a lesson even if none is due.")] = False,
    config: ConfigOpt = None,
) -> None:
    """Do one scheduled run here, exactly as the AWS worker would (uses your [llm] backend)."""
    from .cloud import HELD, NEEDS_REVIEW, run_course

    cfg = _cloud_cfg(config)
    _warn_skipped_voices(cfg, None)
    result = run_course(cfg, force=force)
    typer.echo(f"{result.status}: {result.message}")
    for a in result.alerts:
        typer.echo(f"Alert: {a.subject}", err=True)
    for issue in result.issues:
        typer.echo(f"  - {issue}")
    if result.feed_url:
        typer.echo(f"Feed: {result.feed_url}")
    if result.status == HELD:
        typer.echo("Held: the next day's run retries it from scratch.")
    if result.status in (HELD, NEEDS_REVIEW):
        raise typer.Exit(1)


@cloud_app.command("extra")
def cloud_extra(
    fmt: Annotated[
        str | None, typer.Option("--format", help="story or dialog (default: alternate).")
    ] = None,
    config: ConfigOpt = None,
) -> None:
    """Make one extra (extras.py) here, as the AWS worker would for a "Make an extra"
    press (uses your [llm] backend; spends like one; no daily limit)."""
    from .extras import FORMATS, run_extra

    if fmt is not None and fmt not in FORMATS:
        typer.echo(f"--format: one of {', '.join(FORMATS)}")
        raise typer.Exit(2)
    cfg = _cloud_cfg(config)
    _warn_skipped_voices(cfg, None)
    result = run_extra(cfg, fmt=fmt)  # type: ignore[arg-type]
    typer.echo(f"{result.status}: {result.message} (${result.cost_usd:.2f})")
    for issue in result.issues:
        typer.echo(f"  - {issue}")
    if result.status == "failed":
        raise typer.Exit(1)


@cloud_app.command("clear")
def cloud_clear(config: ConfigOpt = None) -> None:
    """Resume a course paused (or held) because a lesson needed review (the next run
    plans afresh)."""
    from .cloud import OK, read_status, write_status
    from .storage import make_storage

    cfg = _cloud_cfg(config)
    store = make_storage(cfg.storage)
    assert store is not None
    before = read_status(cfg, store)
    write_status(cfg, store, OK, cleared=before)
    typer.echo(f"{cfg.course}: {before['status']} -> ok")


def _web_url(store, url: str | None, region: str | None = None) -> str | None:
    """The page's base URL: --url, else the stack's PublicUrl (the site, docs/DOMAIN.md)
    or WebUrl (the function URL) output (cached in storage)."""
    from .listened import WEB_URL_KEY

    found = _stack_output(store, ("PublicUrl", "WebUrl"), WEB_URL_KEY, url, region)
    return found.rstrip("/") if found else None


STACK_NAMES = ("Corvo", "Comenius")  # infra/targets.local.json: the new account's, then the old's


def _stack_output(
    store, output: str | tuple[str, ...], cache_key: str, given: str | None, region: str | None
) -> str | None:
    """`given`, else the output of the AWS stack $CORVO_STACK, else "Corvo", else the old
    "Comenius" (whichever the current credentials' account has; looked up, then cached
    in storage). Several output names: the first one the stack has."""
    wanted = (output,) if isinstance(output, str) else output
    if given:
        store.put(cache_key, given.rstrip("/").encode())
        return given
    try:
        import os

        import boto3

        cfn = boto3.client("cloudformation", region_name=region)
        names = [n for n in (os.environ.get("CORVO_STACK"),) if n] or list(STACK_NAMES)
        for name in names:
            try:
                stack = cfn.describe_stacks(StackName=name)["Stacks"][0]
            except Exception:
                continue
            outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
            if found := next((outputs[k] for k in wanted if outputs.get(k)), None):
                store.put(cache_key, found.rstrip("/").encode())
                return found
    except Exception:
        pass
    cached = store.get(cache_key)
    return cached.decode() if cached else None


@cloud_app.command("link")
def cloud_link(
    rotate: Annotated[
        bool, typer.Option(help="Make a new token; the old link stops working.")
    ] = False,
    url: Annotated[
        str | None, typer.Option(help="The stack's WebUrl, if it can't be looked up.")
    ] = None,
    config: ConfigOpt = None,
) -> None:
    """Print the course's private page link (made on first use), or --rotate it."""
    from .listened import ensure_token, page_url
    from .storage import make_storage

    cfg = _cloud_cfg(config)
    store = make_storage(cfg.storage)
    assert store is not None
    token = ensure_token(cfg, store, rotate=rotate)
    base = _web_url(store, url, cfg.storage.region)
    if not base:
        typer.echo("Couldn't find the page URL (stack output WebUrl); pass --url.")
        raise typer.Exit(1)
    if rotate:
        typer.echo("New token; the old link no longer works.")
    typer.echo(page_url(base, cfg.course or "", token))


@cloud_app.command("heard")
def cloud_heard(
    lessons: Annotated[list[str] | None, typer.Argument(help="Lesson ids.")] = None,
    through: Annotated[
        str | None, typer.Option(help="Every published lesson up to and including this id.")
    ] = None,
    undo: Annotated[bool, typer.Option("--not", help="Mark them not Listened.")] = False,
    config: ConfigOpt = None,
) -> None:
    """Mark lessons Listened, as the page does (without queueing a run)."""
    from .cloud import remote_entries
    from .listened import published_ids, set_heard
    from .storage import make_storage

    cfg = _cloud_cfg(config)
    store = make_storage(cfg.storage)
    assert store is not None
    published = published_ids(remote_entries(cfg, store), extras=True)
    chosen = list(lessons or [])
    if through:
        if through not in published:
            typer.echo(f"{through} isn't published.")
            raise typer.Exit(1)
        chosen += [lid for lid in published if lid <= through]
    unknown = [lid for lid in chosen if lid not in published]
    if unknown or not chosen:
        typer.echo(
            f"Not published: {', '.join(unknown)}" if unknown else "Name lessons or --through."
        )
        raise typer.Exit(1)
    chosen = sorted(set(chosen))
    listened = set_heard(cfg, store, chosen, not undo)
    verb = "Unmarked" if undo else "Marked"
    typer.echo(f"{verb} {len(chosen)}: {', '.join(chosen)}")
    waiting = [lid for lid in published if lid not in listened]
    typer.echo(f"Unheard now: {len(waiting)}" + (f" ({', '.join(waiting)})" if waiting else ""))


@cloud_app.command("replace")
def cloud_replace(
    lesson: Annotated[str, typer.Argument(help="The published lesson, e.g. es-0023.")],
    config: ConfigOpt = None,
) -> None:
    """Make a new version of a published lesson here and put it in its place, as the
    page's "Make a new version" does on AWS (replace.py; uses your [llm] backend). No
    daily limit; the outcome goes in replace.json like the page's."""
    from .replace import replace_lesson

    cfg = _cloud_cfg(config)
    _warn_skipped_voices(cfg, None)
    result = replace_lesson(cfg, lesson)
    typer.echo(f"{result.status}: {result.message}")
    if result.status != "ok":
        raise typer.Exit(1)


@cloud_app.command("index")
def cloud_index(config: ConfigOpt = None) -> None:
    """Rebuild the page's episode list (web/index.json) from the manifest and Listened
    marks. Publishing and Listened toggles keep it current; this is for repairs."""
    from .listened import write_index
    from .storage import make_storage

    cfg = _cloud_cfg(config)
    store = make_storage(cfg.storage)
    assert store is not None
    index = write_index(cfg, store)
    heard = sum(1 for lesson in index["lessons"] if lesson["heard"])
    typer.echo(f"{cfg.course}: {len(index['lessons'])} lesson(s), {heard} marked Listened")


from . import (  # noqa: E402  (registers the commands defined there)
    cli_accounts,  # noqa: F401  (invite, accounts, spend)
    cli_feedback,  # noqa: F401  (feedback)
    cli_langs,  # noqa: F401  (langs)
)
