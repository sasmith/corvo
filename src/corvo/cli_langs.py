"""`corvo langs`: language packs (langs/pack.py; docs/FEEDBACK-AND-LANGUAGES.md, L1).

    corvo langs list                     every pack: status, where it comes from, hooks
    corvo langs show <code>              a pack as Corvo reads it (over default.json)
    corvo langs check <pack.json> [--syllabus <file.yaml>]
    corvo langs push <pack.json> [--syllabus <file.yaml>]
                                         check, then put it in storage (langs/<code>.json,
                                         syllabus/<name>.yaml): live within a minute,
                                         no redeploy
    corvo langs set-status <code> enabled|beta|disabled
                                         a storage pack's status (e.g. a requested
                                         language Alex has listened to: enabled)
    corvo langs requests                 language requests from the app (langreq.py)
    corvo langs request <id>             one request and its gate report

`list`, `show` and `push` use the storage of the course or corvo.toml (--config,
--course): for the deployment, run them as an operator with its storage.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from .cli import ConfigOpt, _cfg, app

langs_app = typer.Typer(no_args_is_help=True, help="Language packs: list, check, push.")
app.add_typer(langs_app, name="langs")

SyllabusOpt = Annotated[
    Path | None,
    typer.Option("--syllabus", help="The pack's syllabus YAML, checked (and pushed) with it."),
]


def _use_storage(config: Path | None):
    """The configured store, registered for pack reads; None if there's none."""
    from .langs import pack
    from .storage import make_storage

    store = make_storage(_cfg(config).storage)
    pack.use_store(store)
    return store


def _check(path: Path, syllabus: Path | None):
    from .langs.pack import parse_pack
    from .syllabus import Syllabus
    from .yamlio import load_yaml

    try:
        p = parse_pack(path.read_bytes())
    except ValueError as e:
        typer.echo(f"{path}: not a valid language pack:\n{e}", err=True)
        raise typer.Exit(1) from None
    syl = None
    if syllabus is not None:
        try:
            syl = Syllabus.model_validate(load_yaml(syllabus.read_text(encoding="utf-8")))
        except ValueError as e:
            typer.echo(f"{syllabus}: not a valid syllabus:\n{e}", err=True)
            raise typer.Exit(1) from None
        if syl.language != p.code:
            typer.echo(f"{syllabus} is the {syl.language!r} syllabus, not {p.code!r}", err=True)
            raise typer.Exit(1)
    return p, syl


def _summary(p) -> str:
    hooks = ", ".join(f"{k}={v}" for k, v in p.hooks.model_dump().items() if v)
    who = f" for {p.requester}" if p.requester else ""
    voices = f"{len(p.voices.pool)} pool voice(s)"
    return f"{p.code} {p.label} [{p.status}{who}] {hooks}; {voices}"


@langs_app.command("list")
def langs_list(config: ConfigOpt = None) -> None:
    """Every language pack, bundled or in storage (storage's copy wins)."""
    from .langs import pack

    _use_storage(config)
    stored = set(pack.storage_codes())
    for p in pack.all_packs():
        where = pack.pack_source(p.code) or "?"
        if p.code in stored and where != "storage":
            where += "; storage's copy is invalid"
        elif where == "storage" and p.code in pack.bundled_codes():
            where += ", over the package's"
        typer.echo(f"{_summary(p)}  ({where})")


@langs_app.command("show")
def langs_show(code: str, config: ConfigOpt = None) -> None:
    """A pack as Corvo reads it: its file over default.json."""
    from .langs.pack import load_pack

    _use_storage(config)
    p = load_pack(code)
    if p is None:
        typer.echo(f"No pack {code!r}.", err=True)
        raise typer.Exit(1)
    typer.echo(json.dumps(p.model_dump(mode="json"), ensure_ascii=False, indent=2))


@langs_app.command("check")
def langs_check(path: Path, syllabus: SyllabusOpt = None) -> None:
    """Validate a pack file (schema, hook names, '@list' references) and its syllabus."""
    p, syl = _check(path, syllabus)
    typer.echo(f"ok: {_summary(p)}" + (f"; syllabus of {len(syl.points)} points" if syl else ""))


@langs_app.command("push")
def langs_push(path: Path, syllabus: SyllabusOpt = None, config: ConfigOpt = None) -> None:
    """Check a pack, then put it (and its syllabus) in storage, where it overrides the
    package's copy within a minute."""
    p, syl = _check(path, syllabus)
    store = _use_storage(config)
    if store is None:
        typer.echo("No [storage] url: nowhere to push to (--config / --course).", err=True)
        raise typer.Exit(1)
    store.put(f"langs/{p.code}.json", path.read_bytes())
    typer.echo(f"pushed langs/{p.code}.json: {_summary(p)}")
    if syllabus is not None and syl is not None:
        name = p.syllabus or p.code
        store.put(f"syllabus/{name}.yaml", syllabus.read_bytes())
        typer.echo(f"pushed syllabus/{name}.yaml ({len(syl.points)} points)")


@langs_app.command("set-status")
def langs_set_status(
    code: str,
    status: Annotated[str, typer.Argument(help="enabled, beta or disabled.")],
    requester: Annotated[
        str | None, typer.Option(help="For beta: who may pick it (default: as it is).")
    ] = None,
    config: ConfigOpt = None,
) -> None:
    """Change a storage pack's status: `enabled` offers it to everyone, `beta` to its
    requester, `disabled` to no one. Live within a minute, no redeploy."""
    from .langs import pack

    store = _use_storage(config)
    raw = store.get(f"langs/{code}.json") if store is not None else None
    if raw is None:
        typer.echo(f"No langs/{code}.json in storage (bundled packs change with a deploy).",
                   err=True)  # fmt: skip
        raise typer.Exit(1)
    if status not in ("enabled", "beta", "disabled"):
        typer.echo("status: enabled, beta or disabled", err=True)
        raise typer.Exit(1)
    data = json.loads(raw)
    data["status"] = status
    if requester is not None:
        data["requester"] = requester
    try:
        p = pack.parse_pack(data, code)
    except ValueError as e:
        typer.echo(f"That wouldn't validate: {e}", err=True)
        raise typer.Exit(1) from None
    store.put(f"langs/{code}.json", json.dumps(data, ensure_ascii=False, indent=2).encode())
    typer.echo(f"langs/{code}.json: {_summary(p)}")


@langs_app.command("requests")
def langs_requests(
    table: Annotated[str | None, typer.Option(help="The accounts table.")] = None,
    config: ConfigOpt = None,
) -> None:
    """Language requests from the app (langreq.py), newest first."""
    from .cli_accounts import _accounts
    from .langreq import classification

    _, _, acc = _accounts(config, table)
    for r in acc.langreqs():
        c = classification(r)
        stage = f" at {r['stage']}" if r.get("status") == "building" and r.get("stage") else ""
        fb = f" feedback {r['feedback']}" if r.get("feedback") else ""
        typer.echo(
            f"{r['id']}  {r['status']}{stage}  T{r.get('tier')}  {c.label} ({c.locale or '?'})  "
            f"{r['email']}  ${float(r.get('cost_usd') or 0):.2f}{fb}"
        )


@langs_app.command("request")
def langs_request_show(
    request_id: str,
    table: Annotated[str | None, typer.Option(help="The accounts table.")] = None,
    config: ConfigOpt = None,
) -> None:
    """One request: its record and, once the build ended, the gate report."""
    from .cli_accounts import _accounts
    from .langreq import key, report_text

    _, store, acc = _accounts(config, table)
    r = acc.langreq(request_id)
    if r is None:
        typer.echo(f"No request {request_id}.", err=True)
        raise typer.Exit(1)
    typer.echo(json.dumps(r, ensure_ascii=False, indent=2, default=str))
    raw = store.get(key(request_id, "report.json")) if store is not None else None
    if raw:
        typer.echo("")
        typer.echo(report_text(json.loads(raw), None))
