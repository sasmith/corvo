"""`corvo feedback`: learners' in-app feedback (feedback.py), for Alex.

    corvo feedback list [--status for_alex] [--course c]
    corvo feedback show <id>
    corvo feedback apply <id> <proposal> [--hold] [--note …]
                                                approve: apply a settings proposal, or
                                                queue a content/bug/feature one (the
                                                cron files a ready card; --hold: blocked)
    corvo feedback done <id> <proposal> --note "<what shipped, commit>"
                                                the card's worker: it shipped
    corvo feedback reject <id> <proposal>
    corvo feedback undo <id> [--proposal n] [--force]
    corvo feedback stats                        auto-applies per setting key
    corvo feedback outbox [--json]              approved proposals waiting for a card
    corvo feedback outbox-done <entry> --card <task id>

These act on the cloud deployment with the operator profile, like `corvo accounts`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from .cli import ConfigOpt, app
from .cli_accounts import CLOUD_SETTINGS, TableOpt, _accounts, _when

feedback_app = typer.Typer(no_args_is_help=True, help="Learners' in-app feedback and decisions.")
app.add_typer(feedback_app, name="feedback")

ME = "cli"


def _service(config: Path | None, table: str | None) -> Any:
    """The feedback service against the deployment: its accounts table and storage, and
    the courses as the Lambdas see them (bundled course.toml with its app overlay, or
    an app-made course's course.toml from storage)."""
    from .cloud import _store
    from .config import COURSE_FILE, _fetched_body, course_config, find_config, shared_settings
    from .feedback import FeedbackService
    from .spend import owners_or_default

    cfg, store, acc = _accounts(config, table)
    found = config or find_config()
    # The courses as the Lambdas see them: the deployed shared settings (the voice pool,
    # [llm]) when run from the repo, with this machine's storage.
    base = shared_settings(CLOUD_SETTINGS) if CLOUD_SETTINGS.exists() else {}
    if not base and found:
        base = shared_settings(found)
    base.setdefault("storage", cfg.storage.model_dump(mode="json", exclude_none=True))
    courses_dir = Path(base.get("courses_dir", "courses"))

    def bundled(name: str) -> str | None:
        """A course deployed with the image: its course.toml here (not a fetched copy of
        an app-made one)."""
        path = courses_dir / name / COURSE_FILE
        if not path.exists():
            return None
        text = path.read_text(encoding="utf-8")
        return None if _fetched_body(text) is not None else text

    def course(name: str):
        from .course_settings import OVERLAY_FILE, apply_overlay

        text = bundled(name)
        if text is not None:  # lay the app's settings over it, as the Lambdas do
            overlay = store.get(f"courses/{name}/{OVERLAY_FILE}")
            merged = apply_overlay(text, overlay)
            if merged != text:
                import tempfile

                tmp = Path(tempfile.mkdtemp()) / name
                tmp.mkdir(parents=True)
                (tmp / COURSE_FILE).write_text(merged, encoding="utf-8")
                data = {**base, "courses_dir": str(tmp.parent)}
                c = course_config(data, name)
                return c
        return course_config(base, name)

    def can_edit(email: str, name: str) -> bool:
        admin = cfg.accounts.admin_email
        if admin and email == admin or (acc.user(email) or {}).get("admin"):
            return True
        return owners_or_default(acc.owners(), [name], admin).get(name) == email

    return FeedbackService(
        accounts=acc,
        shared=store,
        course=course,
        bundled=bundled,
        state_store=_store,
        can_edit=can_edit,
        admin_email=cfg.accounts.admin_email,
    )


def _fail(e: Exception) -> NoReturn:
    typer.echo(f"Error: {e}", err=True)
    raise typer.Exit(1)


def _line(i: dict[str, Any]) -> str:
    where = i.get("course") or "general"
    if i.get("lesson"):
        where += f"/{i['lesson']}"
    kinds = ",".join(f"{p['kind']}:{p['status']}" for p in i.get("proposals", [])) or "-"
    text = " ".join(i["text"].split())
    return (
        f"{i['id']}  {_when(i['created'])}  {i['status']:<12}  {i.get('email') or 'link'}  "
        f"{where}  [{kinds}]  {text[:60]}{'…' if len(text) > 60 else ''}"
    )


@feedback_app.command("list")
def feedback_list(
    status: Annotated[str | None, typer.Option(help="new, for_alex, auto_applied, closed")] = None,
    course: Annotated[str | None, typer.Option("--course", help="One course only.")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Every feedback item, newest first."""
    svc = _service(config, table)
    items = [
        i
        for i in svc.accounts.feedback_items()
        if (status is None or i["status"] == status)
        and (course is None or i.get("course") == course)
    ]
    if as_json:
        typer.echo(json.dumps(items, indent=1, ensure_ascii=False))
        return
    for i in items:
        typer.echo(_line(i))
    if not items:
        typer.echo("No feedback.")


@feedback_app.command("show")
def feedback_show(
    feedback_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """One item: the text, resolved segment, proposals, what was applied, its history."""
    from .feedback import FeedbackError, render_email

    svc = _service(config, table)
    try:
        item = svc._load(feedback_id)
    except FeedbackError as e:
        _fail(e)
    if as_json:
        typer.echo(json.dumps(item, indent=1, ensure_ascii=False))
        return
    subject, text, _ = render_email(item, svc.public_url)
    typer.echo(subject)
    typer.echo(text)
    typer.echo("\nHistory:")
    for h in item.get("history", []):
        n = f" [{h['proposal']}]" if h.get("proposal") is not None else ""
        typer.echo(f"  {_when(h['at'])}  {h['by']}: {h['action']}{n} {h.get('detail', '')}")


@feedback_app.command("apply")
def feedback_apply(
    feedback_id: str,
    proposal: int,
    hold: Annotated[
        bool, typer.Option("--hold", help="File the card blocked (default: ready, it starts).")
    ] = False,
    note: Annotated[str, typer.Option(help="Context for the worker, put on the card.")] = "",
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Approve a proposal: apply a settings one (whitelisted keys only), or put a
    content/bug/feature one in the outbox (the cron files a ready card, or a blocked
    one with --hold)."""
    from .feedback import FeedbackError

    svc = _service(config, table)
    try:
        item = svc.approve(feedback_id, proposal, ME, "hold" if hold else "start", note)
    except (FeedbackError, ValueError) as e:
        _fail(e)
    typer.echo(f"{feedback_id} [{proposal}]: {item['history'][-1].get('detail', 'approved')}")


@feedback_app.command("done")
def feedback_done(
    feedback_id: str,
    proposal: int,
    note: Annotated[str, typer.Option(help="What shipped, and the commit.")],
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Mark an approved content/bug/feature proposal as shipped (its card's worker runs
    this last), so /admin/feedback shows the outcome."""
    from .feedback import FeedbackError

    svc = _service(config, table)
    try:
        svc.done(feedback_id, proposal, ME, note)
    except FeedbackError as e:
        _fail(e)
    typer.echo(f"{feedback_id} [{proposal}]: done")


@feedback_app.command("reject")
def feedback_reject(
    feedback_id: str,
    proposal: int,
    note: Annotated[str, typer.Option(help="Why, for the record.")] = "",
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    from .feedback import FeedbackError

    svc = _service(config, table)
    try:
        svc.reject(feedback_id, proposal, ME, note)
    except FeedbackError as e:
        _fail(e)
    typer.echo(f"{feedback_id} [{proposal}]: rejected")


@feedback_app.command("undo")
def feedback_undo(
    feedback_id: str,
    proposal: Annotated[int | None, typer.Option(help="Only this proposal.")] = None,
    force: Annotated[bool, typer.Option(help="Even keys changed again since.")] = False,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Put back what feedback changed (from the course's next lesson)."""
    from .feedback import FeedbackError

    svc = _service(config, table)
    try:
        item = svc.undo(feedback_id, ME, proposal, force=force)
    except (FeedbackError, ValueError) as e:
        _fail(e)
    typer.echo(f"{feedback_id}: undone ({item['history'][-1].get('detail', '')})")


@feedback_app.command("stats")
def feedback_stats(
    as_json: Annotated[bool, typer.Option("--json")] = False,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """How often feedback auto-applied each setting: many learners slowing the same one
    hints that its default is wrong."""
    from .feedback import stats_line

    svc = _service(config, table)
    stats = svc.stats()
    if as_json:
        typer.echo(json.dumps(stats, indent=1))
        return
    for s in stats:
        typer.echo(stats_line(s))
    if not stats:
        typer.echo("Feedback hasn't changed any settings yet.")


@feedback_app.command("outbox")
def feedback_outbox(
    as_json: Annotated[bool, typer.Option("--json", help="For the Hermes cron.")] = False,
    every: Annotated[bool, typer.Option("--all", help="Carded ones too.")] = False,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Approved content, bug and feature proposals waiting to become Kanban cards."""
    svc = _service(config, table)
    entries = [e for e in svc.accounts.outbox() if every or e.get("status") == "queued"]
    if as_json:
        typer.echo(json.dumps(entries, indent=1, ensure_ascii=False))
        return
    for e in entries:
        typer.echo(f"{e['id']}  {e['status']:<7}  {e['kind']:<8}  {e['title']}")
    if not entries:
        typer.echo("The outbox is empty.")


@feedback_app.command("outbox-done")
def feedback_outbox_done(
    entry: str,
    card: Annotated[str, typer.Option(help="The Kanban card made from it.")] = "",
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Mark an outbox entry as turned into a card (the cron calls this)."""
    import time

    svc = _service(config, table)
    result = svc.accounts.ack_outbox(entry, card, int(time.time()))
    if result == "missing":
        _fail(ValueError(f"no outbox entry {entry}"))
    if result == "conflict":
        _fail(ValueError(f"{entry} is already carded as another card"))
    typer.echo(f"{entry}: carded {card}".rstrip())
