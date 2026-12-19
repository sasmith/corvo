"""`corvo invite`, `corvo accounts` and `corvo spend`: invite-only accounts and spending.

These act on the cloud deployment with the operator profile: the accounts table
(the stack's AccountsTable output, cached in storage), the course data in S3, and SES.
"""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from .cli import ConfigOpt, _cfg, _stack_output, _web_url, app
from .config import COURSE_FILE, AccountsConfig, SpendConfig, shared_settings

TABLE_KEY = "web/accounts-table"  # shared: the stack's AccountsTable, cached for the CLI
CLOUD_SETTINGS = Path("infra/corvo.cloud.toml")  # what the Lambdas run with

TableOpt = Annotated[
    str | None,
    typer.Option("--table", help="The stack's AccountsTable, if it can't be looked up."),
]


def _store_and_cfg(config: Path | None):
    from .storage import make_storage

    cfg = _cfg(config)
    store = make_storage(cfg.storage)
    if store is None:
        typer.echo("Needs [storage] url (the cloud's storage) in corvo.toml or a course.")
        raise typer.Exit(1)
    return cfg, store


def _accounts(config: Path | None, table: str | None):
    from .accounts import Accounts

    cfg, store = _store_and_cfg(config)
    name = _stack_output(store, "AccountsTable", TABLE_KEY, table, cfg.storage.region)
    if not name:
        typer.echo("Couldn't find the accounts table (stack output AccountsTable); pass --table.")
        raise typer.Exit(1)
    return cfg, store, Accounts.connect(name, cfg.storage.region)


def _cloud_settings(cfg) -> dict[str, Any]:
    """The deployed settings ([spend], [accounts]): infra/corvo.cloud.toml when run from
    the repo, else the local corvo.toml."""
    if CLOUD_SETTINGS.exists():
        return shared_settings(CLOUD_SETTINGS)
    return {"spend": cfg.spend.model_dump(), "accounts": cfg.accounts.model_dump()}


def _ses(region: str | None):
    import boto3

    return boto3.client("sesv2", region_name=region)


def _sandbox(ses) -> bool:
    try:
        return not ses.get_account().get("ProductionAccessEnabled")
    except Exception:
        return True


def _identity(ses, email: str) -> str:
    try:
        got = ses.get_email_identity(EmailIdentity=email)
    except ses.exceptions.NotFoundException:
        return "missing"
    if got.get("VerifiedForSendingStatus"):
        return "verified"
    return "failed" if got.get("VerificationStatus") == "FAILED" else "pending"


def _duration(text: str) -> int:
    m = re.fullmatch(r"(\d+)\s*([dhm])", text.strip())
    if not m:
        raise typer.BadParameter("use e.g. 14d, 48h or 30m")
    return int(m.group(1)) * {"d": 86400, "h": 3600, "m": 60}[m.group(2)]


def _when(ts: int | float) -> str:
    return datetime.fromtimestamp(ts, UTC).astimezone().strftime("%Y-%m-%d %H:%M")


# -- invites -------------------------------------------------------------------------

invite_app = typer.Typer(no_args_is_help=True, help="Invite links: the only way to sign up.")
app.add_typer(invite_app, name="invite")

# Printed only if SES is in the sandbox (production access since 2026-11; docs/DOMAIN.md).
AWS_NOTE = (
    "SES is in the sandbox, so Amazon Web Services emails {who} a verification link "
    'first (from no-reply-aws@amazon.com, subject "Amazon Web Services – Email Address '
    "Verification Request\"). Tell them to expect it and click it; sign-in mail can't "
    "reach them until they do."
)


@invite_app.command("create")
def invite_create(
    email: Annotated[str | None, typer.Option(help="Only this address may use the invite.")] = None,
    uses: Annotated[int, typer.Option(help="How many accounts it can make.")] = 1,
    expires: Annotated[str, typer.Option(help="How long it's good for: 14d, 48h, 30m.")] = "14d",
    note: Annotated[str, typer.Option(help="For you: who it's for.")] = "",
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Make an invite link (heycorvo.com/join/<code>). Opening it, they enter their email,
    get a sign-in email, and their account is made."""
    from .accounts import normalize_email

    cfg, store, acc = _accounts(config, table)
    if email:
        try:
            email = normalize_email(email)
        except ValueError as e:
            raise typer.BadParameter(str(e)) from None
    if uses < 1:
        raise typer.BadParameter("--uses must be at least 1")
    code, item = acc.create_invite(
        email=email, uses=uses, expires_in=_duration(expires), note=note, by="cli"
    )
    base = _web_url(store, None, cfg.storage.region) or "https://heycorvo.com"
    typer.echo(
        f"Invite {item['id']}: {uses} use(s), until {_when(item['expires'])}"
        + (f", for {email}" if email else "")
    )
    typer.echo(f"{base}/join/{code}")
    ses = _ses(cfg.storage.region)
    if _sandbox(ses):
        if email:
            status = _identity(ses, email)
            if status in ("missing", "failed"):
                if status == "failed":
                    ses.delete_email_identity(EmailIdentity=email)
                ses.create_email_identity(EmailIdentity=email)
                typer.echo(f"Asked SES to verify {email}.")
            elif status == "verified":
                typer.echo(f"{email} is already verified with SES.")
        typer.echo("")
        typer.echo(AWS_NOTE.format(who=email or "the invitee (once they enter their email)"))


@invite_app.command("list")
def invite_list(
    all_: Annotated[bool, typer.Option("--all", help="Include used, expired, revoked.")] = False,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Invites, newest first, with their state and the accounts they made."""
    from .accounts import invite_state

    cfg, _, acc = _accounts(config, table)
    now = int(time.time())
    ses = _ses(cfg.storage.region)
    sandbox = _sandbox(ses)
    shown = 0
    for inv in acc.invites():
        state = invite_state(inv, now)
        if state != "open" and not all_:
            continue
        shown += 1
        bits = [f"{inv['used']}/{inv['uses']} used", f"until {_when(inv['expires'])}"]
        if inv.get("email"):
            bits.append(f"for {inv['email']}")
        if inv.get("note"):
            bits.append(f"note: {inv['note']}")
        typer.echo(f"{inv['id']}  {state:8}  " + ", ".join(bits))
        waiting = [inv["email"]] if inv.get("email") else []
        waiting += [e for e in inv.get("pending", []) if e not in waiting]
        for e in waiting:
            if e in inv.get("accounts", []):
                continue
            if sandbox:
                status = _identity(ses, e)
                label = {
                    "verified": "email verified, not signed in yet",
                    "pending": "waiting for email verification (the AWS email)",
                    "failed": "AWS verification expired; they can ask again on the page",
                    "missing": "not asked yet",
                }[status]
            else:
                label = "not signed in yet"
            typer.echo(f"    {e}: {label}")
        for e in inv.get("accounts", []):
            typer.echo(f"    {e}: account made")
    if not shown:
        typer.echo("No open invites." + ("" if all_ else " (--all for the rest)"))


@invite_app.command("revoke")
def invite_revoke(
    invite: Annotated[str, typer.Argument(help="The invite's id (from `corvo invite list`).")],
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Stop an invite from making more accounts (accounts it made stay)."""
    _, _, acc = _accounts(config, table)
    if not acc.revoke_invite(invite):
        typer.echo(f"No invite {invite}.")
        raise typer.Exit(1)
    typer.echo(f"Revoked {invite}.")


# -- accounts --------------------------------------------------------------------------

accounts_app = typer.Typer(no_args_is_help=True, help="Accounts that sign in by email.")
app.add_typer(accounts_app, name="accounts")


@accounts_app.command("list")
def accounts_list(table: TableOpt = None, config: ConfigOpt = None) -> None:
    """Every account: its courses, where it came from, and its sessions."""
    _, _, acc = _accounts(config, table)
    owners = acc.owners()
    sessions = acc.sessions()
    for u in acc.users():
        owned = sorted(c for c, o in owners.items() if o == u["email"])
        bits = [f"courses: {', '.join(u.get('courses', [])) or '(none)'}"]
        if owned:
            bits.append(f"owns: {', '.join(owned)}")
        bits.append(f"invite {u['invite']}" if u.get("invite") else "added by the CLI")
        if u.get("cap_usd") is not None:
            bits.append(f"cap ${u['cap_usd']:.2f}")
        if u.get("lesson_prompt"):
            bits.append("lesson prompt on")
        if u.get("recordings"):
            bits.append("recordings on")
        n = sum(1 for s in sessions if s["email"] == u["email"])
        bits.append(f"{n} session(s)")
        if u.get("disabled"):
            bits.append("DISABLED")
        typer.echo(f"{u['email']}: " + "; ".join(bits))


@accounts_app.command("add")
def accounts_add(
    email: Annotated[str, typer.Argument(help="Their email address.")],
    courses: Annotated[
        list[str] | None, typer.Option("--course", help="A course they may open (repeatable).")
    ] = None,
    own: Annotated[
        bool, typer.Option(help="They own those courses (spend counts to them).")
    ] = False,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Give someone an account (without an invite) or more courses."""
    from .accounts import normalize_email

    _, _, acc = _accounts(config, table)
    email = normalize_email(email)
    before = acc.user(email) or {}
    record = acc.put_user(email, [*before.get("courses", []), *(courses or [])])
    assert record is not None
    if own:
        for c in courses or []:
            acc.set_owner(c, email)
    typer.echo(f"{email}: {', '.join(record['courses']) or '(no courses)'}")


@accounts_app.command("remove")
def accounts_remove(
    email: Annotated[str, typer.Argument(help="Their email address.")],
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Delete an account and sign it out everywhere (its courses stay)."""
    _, _, acc = _accounts(config, table)
    acc.delete_user(email)
    typer.echo(f"Removed {email}.")


@accounts_app.command("test-session")
def accounts_test_session(
    email: Annotated[str, typer.Argument(help="An existing account (e.g. a throwaway one).")],
    secret: Annotated[
        str, typer.Option(help="The stack's session-key secret.")
    ] = "corvo/session-key",
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Print a bearer token signed in as `email`, for trying the deployed app as that
    account without its mail (the page keeps it in localStorage "corvo-bearer"). It
    lasts like any session; `corvo accounts signout` or `remove` ends it."""
    import boto3

    from .signin import bearer

    cfg, _, acc = _accounts(config, table)
    if acc.user(email) is None:
        typer.echo(f"No account {email}.")
        raise typer.Exit(1)
    key = boto3.client("secretsmanager", region_name=cfg.storage.region).get_secret_value(
        SecretId=secret
    )["SecretString"]
    typer.echo(bearer(key, acc.create_session(email, "test", "corvo accounts test-session")))


@accounts_app.command("signout")
def accounts_signout(
    email: Annotated[str, typer.Argument(help="Their email address.")],
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Revoke every session of an account (each browser and app must sign in again)."""
    _, _, acc = _accounts(config, table)
    acc.revoke_sessions(email)
    typer.echo(f"Signed {email} out everywhere.")


@accounts_app.command("max-courses")
def accounts_max_courses(
    email: Annotated[str, typer.Argument(help="The account.")],
    n: Annotated[str, typer.Argument(help="Courses it may make in the app, or 'default'.")],
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Let one account own more (or fewer) courses than [accounts] max_courses."""
    _, _, acc = _accounts(config, table)
    value = None if n == "default" else int(n)
    acc.set_user_field(email, "max_courses", value)
    typer.echo(f"{email}: {'the default number of' if value is None else value} course(s)")


@accounts_app.command("lesson-prompt")
def accounts_lesson_prompt(
    email: Annotated[str, typer.Argument(help="The account.")],
    state: Annotated[str, typer.Argument(help="on or off.")],
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Turn the end-of-lesson "How was this one?" on or off for one account (off by
    default; reactions.py)."""
    if state not in ("on", "off"):
        raise typer.BadParameter("on or off")
    _, _, acc = _accounts(config, table)
    if acc.user(email) is None:
        raise typer.BadParameter(f"no account {email}")
    acc.set_user_field(email, "lesson_prompt", True if state == "on" else None)
    typer.echo(f"{email}: end-of-lesson prompt {state}")


@accounts_app.command("recordings")
def accounts_recordings(
    email: Annotated[str, typer.Argument(help="The account.")],
    state: Annotated[str, typer.Argument(help="on or off.")],
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Turn the speaking pilot on or off for one account: "Upload my recording" on the
    lessons of the courses it owns (off by default; recordings.py)."""
    if state not in ("on", "off"):
        raise typer.BadParameter("on or off")
    _, _, acc = _accounts(config, table)
    if acc.user(email) is None:
        raise typer.BadParameter(f"no account {email}")
    acc.set_user_field(email, "recordings", True if state == "on" else None)
    typer.echo(f"{email}: recordings {state}")


@accounts_app.command("unsuppress")
def accounts_unsuppress(
    email: Annotated[str, typer.Argument(help="An address that bounced or complained.")],
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Allow sign-in mail to an address again (after a bounce or complaint). SES's own
    suppression list may still hold it: `aws sesv2 delete-suppressed-destination`."""
    _, _, acc = _accounts(config, table)
    acc.unsuppress(email)
    typer.echo(f"{email} can get sign-in mail again.")


def _known_courses(cfg, store) -> list[str]:
    names = {p.parent.name for p in Path(cfg.courses_dir).glob(f"*/{COURSE_FILE}")}
    for key in store.keys("courses/"):
        parts = key.split("/")
        if len(parts) > 2 and parts[2] in ("status.json", "cost.jsonl"):
            names.add(parts[1])
    return sorted(names)


def _old_users(store) -> list[dict]:
    """The old (Cognito) sign-in's users: storage users/<email>.json, {"email", "courses"}."""
    import json

    out = []
    for key in store.keys("users/"):
        if key.endswith(".json") and (data := store.get(key)):
            out.append(json.loads(data))
    return sorted(out, key=lambda u: u["email"])


@accounts_app.command("migrate")
def accounts_migrate(
    admin: Annotated[
        str | None, typer.Option(help="Who owns the existing courses ([accounts] admin_email).")
    ] = None,
    dry_run: Annotated[bool, typer.Option(help="Show what would change.")] = False,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Copy the old sign-in's users (storage users/*.json) into accounts, and record the
    admin as the owner of every course that has none."""
    cfg, store, acc = _accounts(config, table)
    admin = (
        admin or AccountsConfig.model_validate(_cloud_settings(cfg).get("accounts", {})).admin_email
    )
    seen: set[str] = set()
    for u in _old_users(store):
        seen.add(u["email"])
        have = acc.user(u["email"]) or {}
        courses = sorted(set(have.get("courses", [])) | set(u["courses"]))
        typer.echo(f"account {u['email']}: {', '.join(courses)}")
        if not dry_run:
            acc.put_user(
                u["email"], courses, admin=u["email"] == admin, can_create=u["email"] == admin
            )
    if admin not in seen and acc.user(admin) is None:
        typer.echo(f"account {admin} (admin): no courses yet")
        if not dry_run:
            acc.put_user(admin, [], admin=True, can_create=True)
    owners = acc.owners()
    for name in _known_courses(cfg, store):
        if name not in owners:
            typer.echo(f"owner of {name}: {admin}")
            if not dry_run:
                acc.set_owner(name, admin)
    if dry_run:
        typer.echo("(dry run: nothing written)")


# -- spend -----------------------------------------------------------------------------

spend_app = typer.Typer(
    invoke_without_command=True,
    help="This month's spend per course and account, against the caps.",
)
app.add_typer(spend_app, name="spend")


def spend_lines(cfg, store, acc, month: str | None = None, course: str | None = None) -> list[str]:
    """The report `corvo spend` prints (and `cloud status` with `course`)."""
    from .spend import month_of, owners_or_default, read_spend, verdict

    settings = _cloud_settings(cfg)
    caps = SpendConfig.model_validate(settings.get("spend", {}))
    admin = AccountsConfig.model_validate(settings.get("accounts", {})).admin_email
    names = _known_courses(cfg, store)
    owners = owners_or_default(acc.owners() if acc else {}, names, admin)
    month = month or month_of()
    spend = read_spend(store, names, owners, month, acc.intake_spend(month) if acc else {})
    users = {u["email"]: u for u in acc.users()} if acc else {}

    def cap_of(email: str) -> float:
        own = (users.get(email) or {}).get("cap_usd")
        return caps.account_monthly_usd if own is None else float(own)

    if course:
        owner = owners.get(course, "")
        v = verdict(spend, course, caps, (users.get(owner) or {}).get("cap_usd"))
        k = spend.courses.get(course, {})
        return [
            f"Spend {spend.month}: ${spend.course(course):.2f} this course "
            f"(LLM ${k.get('llm', 0):.2f}, voices ${k.get('tts', 0):.2f}, "
            f"reader ${k.get('reader', 0):.2f}, extras ${k.get('extra', 0):.2f}, "
            f"recordings ${k.get('recording', 0):.2f}); "
            f"{owner or 'no owner'} ${spend.account(owner):.2f} of ${cap_of(owner):.2f}; "
            f"all courses ${spend.total:.2f} of ${caps.total_monthly_usd:.2f}"
            + ("" if v.ok else f"  CAPPED: {v.reason}")
        ]
    lines = [f"Spend in {spend.month} (UTC), priced from the cost logs (src/corvo/spend.py):"]
    for name in sorted(spend.courses):
        k = spend.courses[name]
        if not any(k.values()):
            continue
        lines.append(
            f"  {name:12} ${spend.course(name):7.2f}  (LLM ${k['llm']:.2f}, voices "
            f"${k['tts']:.2f}, reader ${k.get('reader', 0):.2f}, "
            f"extras ${k.get('extra', 0):.2f}, recordings ${k.get('recording', 0):.2f})  "
            f"owner {owners.get(name, '-')}"
        )
    lines.append("Accounts:")
    if spend.intakes:
        lines.append(
            "  (including in-app intakes not yet made into a course: "
            + ", ".join(f"{e} ${u:.2f}" for e, u in sorted(spend.intakes.items()))
            + ")"
        )
    for email, usd in sorted(spend.by_account().items()):
        cap = cap_of(email)
        flag = "  CAPPED" if usd >= cap else ""
        lines.append(f"  {email or '(no owner)':28} ${usd:7.2f} of ${cap:.2f}{flag}")
    total_flag = "  CAPPED" if spend.total >= caps.total_monthly_usd else ""
    lines.append(f"All courses: ${spend.total:.2f} of ${caps.total_monthly_usd:.2f}{total_flag}")
    return lines


@spend_app.callback()
def spend_report(
    ctx: typer.Context,
    month: Annotated[str | None, typer.Option(help="YYYY-MM (default: this month).")] = None,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """This month's spend per course and account, against the caps."""
    if ctx.invoked_subcommand:
        return
    from .spend import parse_month

    try:
        month = parse_month(month)
    except ValueError:
        raise typer.BadParameter("--month is YYYY-MM") from None
    cfg, store, acc = _accounts(config, table)
    for line in spend_lines(cfg, store, acc, month):
        typer.echo(line)


@spend_app.command("cap")
def spend_cap(
    email: Annotated[str, typer.Argument(help="The account.")],
    usd: Annotated[str, typer.Argument(help="Monthly cap in USD, or 'default'.")],
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Set one account's monthly cap (overrides [spend] account_monthly_usd)."""
    _, _, acc = _accounts(config, table)
    value = None if usd == "default" else float(usd)
    acc.set_user_field(email, "cap_usd", value)
    typer.echo(f"{email}: cap {'default' if value is None else f'${value:.2f}'} a month")


# -- in-app intakes and the courses they make (intake/web.py) ---------------------------

from .cli import cloud_app  # noqa: E402


@cloud_app.command("intakes")
def cloud_intakes(
    email: Annotated[str | None, typer.Option(help="Only this account's.")] = None,
    limit: Annotated[int, typer.Option(help="How many, newest first.")] = 20,
    show: Annotated[
        str | None, typer.Option(help="Print one intake's conversation and proposal.")
    ] = None,
    delete: Annotated[
        str | None, typer.Option(help="Delete one intake's record and files (not its course).")
    ] = None,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Recent in-app intakes: who, when, how far they got, what they cost, and the course
    they made. Each course keeps its transcript at courses/<course>/intake/<stamp>.json."""
    import json

    from .intake.web import session_key, usage_usd

    _, store, acc = _accounts(config, table)
    if delete:
        item = acc.intake(delete)
        if item is None:
            typer.echo(f"No intake {delete}.")
            raise typer.Exit(1)
        for key in store.keys(f"intakes/{delete}/"):
            store.delete(key)
        acc.end_intake(item["email"], delete)
        acc.delete_intake(delete)
        typer.echo(f"Deleted intake {delete} ({item['email']}).")
        return
    if show:
        data = store.get(session_key(show))
        if data is None:
            typer.echo(f"No intake {show}.")
            raise typer.Exit(1)
        record = json.loads(data)
        for m in record.get("messages", []):
            who = {"agent": "Corvo", "learner": "Learner", "operator": "Alex"}[m["role"]]
            tag = f" [P{m['probe']}]" if m.get("probe") else ""
            typer.echo(f"{who}{tag}: {m['text']}")
        for p in record.get("probes", []):
            typer.echo(
                f"  P{p['n']} {p['kind']:<7} {p['point_id']:<32} {p.get('verdict') or '-':<8} "
                f"{p['text']!r} -> {p.get('answer')!r}"
            )
        if record.get("proposal"):
            typer.echo(json.dumps(record["proposal"], indent=1, ensure_ascii=False))
        from .cli import _usage_line

        usage = record.get("usage", [])
        cost = usage_usd(usage, record.get("tts", {}))
        typer.echo(f"{_usage_line(usage)}; ${cost:.2f} with TTS")
        return
    items = acc.intakes(email)[:limit]
    if not items:
        typer.echo("No intakes.")
        return
    owners = acc.owners()
    total = 0.0
    for i in items:
        cost = float(i.get("cost_usd") or 0)
        total += cost
        outcome = i.get("status", "?")
        if i.get("course"):
            outcome += f" -> {i['course']}" + ("" if i["course"] in owners else " (deleted)")
        if i.get("error"):
            outcome += f"; last error: {i['error'][:80]}"
        typer.echo(
            f"{_when(i['created'])}  {i['id']}  {i['email']:28} {i.get('lang', '?'):3} "
            f"{int(i.get('turns', 0)):2} replies {int(i.get('probes', 0)):2} probes  "
            f"${cost:5.2f}  {outcome}"
        )
    typer.echo(f"{len(items)} intake(s), ${total:.2f} in all.")


@cloud_app.command("delete-course")
def cloud_delete_course(
    name: Annotated[str, typer.Argument(help="A course made in the app.")],
    yes: Annotated[bool, typer.Option("--yes", help="Really delete it.")] = False,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Delete a course made in the app: its files in storage (state, lessons, cost log,
    transcript), its podcast feed, its owner, and it from every account's list."""
    from .cloud import app_course_files, delete_app_course

    cfg, store, acc = _accounts(config, table)
    item = next((i for i in acc.course_items() if i["course"] == name), None)
    if item is None or item.get("source") != "app":
        typer.echo(f"{name} isn't a course made in the app; delete it by hand if you mean it.")
        raise typer.Exit(1)
    bucket = (cfg.storage.url or "").removeprefix("s3://").split("/")[0]
    files = app_course_files(store, name, bucket, cfg.storage.region)
    typer.echo(
        f"{name} (owner {item['owner']}): {len(files.keys)} file(s) in storage, "
        f"{len(files.feed_keys)} in its feed s3://{files.bucket}/{files.prefix}/"
    )
    if not yes:
        typer.echo("Nothing deleted; add --yes.")
        return
    delete_app_course(store, acc, name, files)
    typer.echo(f"Deleted {name}. (Lambdas drop their copy of its course.toml within a minute.)")


@cloud_app.command("retire-course")
def cloud_retire_course(
    name: Annotated[str, typer.Argument(help="A bundled course (not made in the app).")],
    archive: Annotated[
        Path | None,
        typer.Option(
            help="Copy its storage files and feed here first (storage/, feed/), and move "
            "its local courses/<name> folder here (local/)."
        ),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Really retire it.")] = False,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Retire a bundled course (one deployed from courses/, not made in the app): its
    files in storage, its podcast feed, its owner, and it from every account's list,
    like delete-course. The image keeps bundling it until its courses/<name> folder is
    gone and the stack is deployed again (and infra/targets.local.json's bundled_courses
    no longer lists it)."""
    import shutil

    from .cloud import app_course_files, archive_course_files, delete_app_course
    from .config import _FETCHED

    cfg, store, acc = _accounts(config, table)
    item = next((i for i in acc.course_items() if i["course"] == name), None)
    if item is not None and item.get("source") == "app":
        typer.echo(f"{name} was made in the app; use `corvo cloud delete-course {name}`.")
        raise typer.Exit(1)
    local = Path(cfg.courses_dir) / name
    toml = local / COURSE_FILE
    data = toml.read_bytes() if toml.exists() else None
    if data is not None and _FETCHED.match(data.decode("utf-8", "replace")):
        typer.echo(f"{toml} is a copy of a course made in the app; use delete-course.")
        raise typer.Exit(1)
    bucket = (cfg.storage.url or "").removeprefix("s3://").split("/")[0]
    files = app_course_files(store, name, bucket, cfg.storage.region, toml=data)
    if item is None and data is None and not files.keys:
        typer.echo(f"No course {name}: no owner, no files in storage, no {toml}.")
        raise typer.Exit(1)
    lists = [u["email"] for u in acc.users() if name in u.get("courses", [])]
    typer.echo(
        f"{name} (owner {item['owner'] if item else 'none'}; in the list of "
        f"{', '.join(lists) or 'no account'}): {len(files.keys)} file(s) in storage, "
        f"{len(files.feed_keys)} in its feed"
        + (f" s3://{files.bucket}/{files.prefix}/" if files.feed_keys else "")
        + (f"; local folder {local}" if local.exists() else "")
    )
    if not yes:
        typer.echo("Nothing changed; add --yes.")
        return
    if archive is not None and local.exists() and (archive / "local").exists():
        typer.echo(f"{archive / 'local'} exists; nothing changed.")
        raise typer.Exit(1)
    if archive is not None:
        n = archive_course_files(store, files, archive)
        typer.echo(f"Archived {n} file(s) to {archive}.")
        if local.exists():
            shutil.move(str(local), str(archive / "local"))
            typer.echo(f"Moved {local} to {archive / 'local'}.")
    delete_app_course(store, acc, name, files)
    typer.echo(
        f"Retired {name}."
        + (f" Move {local} out of courses/," if local.exists() else "")
        + " Take it out of infra/targets.local.json's bundled_courses and deploy, so the image"
        " stops bundling it."
    )


@cloud_app.command("unbundle-course")
def cloud_unbundle_course(
    name: Annotated[str, typer.Argument(help="A bundled course (courses/<name>/course.toml).")],
    archive: Annotated[
        Path | None,
        typer.Option(help="Move its local courses/<name> folder here (local/) afterwards."),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Really make it app-made.")] = False,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """Turn a bundled course into one made in the app, keeping everything else: its
    course.toml, with the app's settings (settings.json) folded in and its comments kept,
    goes to storage, and its owner item gets source "app" (same owner). State, lessons and
    feed are untouched. The image still bundles it (and lays settings.json over it) until
    the folder is out of courses/, infra/targets.local.json's bundled_courses drops it and the
    stack is deployed; from then on the Lambdas read storage's course.toml, which reads
    the same. Rollback: docs/MULTIUSER.md."""
    import shutil
    import tomllib

    from .config import _FETCHED
    from .course_settings import OVERLAY_FILE, with_values

    cfg, store, acc = _accounts(config, table)
    item = next((i for i in acc.course_items() if i["course"] == name), None)
    if item is not None and item.get("source") == "app":
        typer.echo(f"{name} is already made in the app (its owner item says so).")
        raise typer.Exit(1)
    local = Path(cfg.courses_dir) / name
    toml = local / COURSE_FILE
    if not toml.exists():
        typer.echo(f"No {toml}: run this from the checkout that bundles {name}.")
        raise typer.Exit(1)
    text = toml.read_bytes().decode("utf-8")
    if _FETCHED.match(text):
        typer.echo(f"{toml} is a copy of a course made in the app already.")
        raise typer.Exit(1)
    key = f"courses/{name}/{COURSE_FILE}"
    overlay = store.get(f"courses/{name}/{OVERLAY_FILE}")
    folded = with_values(text, json.loads(overlay)) if overlay else text
    if tomllib.loads(folded).get("storage", {}).get("url") is None and not cfg.storage.url:
        typer.echo(f"{toml} names no [storage] and corvo.toml has none: where would it go?")
        raise typer.Exit(1)
    there = store.get(key)
    if there is not None and there.decode("utf-8") != folded:
        typer.echo(f"{key} is already in storage, and differs; nothing changed.")
        raise typer.Exit(1)
    owner = item["owner"] if item else cfg.accounts.admin_email
    typer.echo(
        f"{name} (owner {owner}): storage {key} = {toml}"
        + (f" with {OVERLAY_FILE} folded in:" if overlay else " (no app settings to fold in)")
    )
    if overlay:
        import difflib

        for line in difflib.unified_diff(
            text.splitlines(), folded.splitlines(), str(toml), key, lineterm="", n=1
        ):
            typer.echo("  " + line)
    if not yes:
        typer.echo("Nothing changed; add --yes.")
        return
    if archive is not None and (archive / "local").exists():
        typer.echo(f"{archive / 'local'} exists; nothing changed.")
        raise typer.Exit(1)
    if there is None:
        store.put(key, folded.encode("utf-8"))
    acc.set_owner(name, owner, source="app")
    typer.echo(f"Wrote {key}; {name} is app-made (owner {owner}).")
    if archive is not None:
        archive.mkdir(parents=True, exist_ok=True)
        shutil.move(str(local), str(archive / "local"))
        typer.echo(f"Moved {local} to {archive / 'local'}.")
    typer.echo(
        (f"Move {local} out of courses/; t" if archive is None else "T")
        + f"ake {name} out of infra/targets.local.json's bundled_courses and deploy. Until then"
        f" the image's copy (with {OVERLAY_FILE}) is used; after, {key}. corvo --course"
        f" {name} fetches it from storage."
    )


@cloud_app.command("copy-course")
def cloud_copy_course(
    src: Annotated[str, typer.Argument(help="The course to copy (deployed or app-made).")],
    dst: Annotated[str, typer.Argument(help="The new course's name.")],
    owner: Annotated[str, typer.Option(help="Its owner (an account; made if missing).")],
    lessons: Annotated[int, typer.Option(help="Its newest published lessons to copy.")] = 1,
    table: TableOpt = None,
    config: ConfigOpt = None,
) -> None:
    """A throwaway copy of a course, for trying things on copies of real data: its
    course.toml (as an app-made course, schedule off, its own private feed) and its
    newest lessons (timeline, meta, script, MP3; no learner state). Delete it with
    `corvo cloud delete-course <dst> --yes`."""
    import secrets
    import tomllib
    from urllib.parse import urlsplit

    import boto3

    from .accounts import normalize_email
    from .config import COURSE_NAME, Config
    from .intake.setup import set_keys

    cfg, store, acc = _accounts(config, table)
    owner = normalize_email(owner)
    if not COURSE_NAME.fullmatch(dst):
        typer.echo(f"{dst!r} isn't a course name.")
        raise typer.Exit(1)
    if dst in acc.owners() or store.exists(f"courses/{dst}/{COURSE_FILE}"):
        typer.echo(f"{dst} exists already.")
        raise typer.Exit(1)
    local = Path("courses") / src / COURSE_FILE
    raw = local.read_text(encoding="utf-8") if local.exists() else None
    if raw is None:
        data = store.get(f"courses/{src}/{COURSE_FILE}")
        if data is None:
            typer.echo(f"No course {src}.")
            raise typer.Exit(1)
        raw = data.decode("utf-8")
    old = tomllib.loads(raw)
    feed = old.get("feed", {})
    if feed.get("mirrors"):
        typer.echo(f"{src} publishes to mirrors; copy one without.")
        raise typer.Exit(1)
    bucket = feed.get("bucket") or (cfg.storage.url or "").removeprefix("s3://").split("/")[0]
    prefix = "feeds/" + secrets.token_urlsafe(16)
    site = urlsplit(feed.get("base_url") or "")
    values: dict[str, Any] = {
        "prefix": prefix,
        "title": f"Test copy of {src}",
        "guid_prefix": f"corvo-{dst}",
    }
    if site.netloc:
        values["base_url"] = f"{site.scheme}://{site.netloc}/{prefix}"
    text = set_keys(raw, "feed", values)
    text = set_keys(text, "schedule", {"enabled": False})
    text = f"# A test copy of {src} (corvo cloud copy-course); delete when done.\n" + text
    Config.model_validate(tomllib.loads(text))
    manifest_raw = store.get(f"courses/{src}/out/manifest.json")
    entries = json.loads(manifest_raw)["lessons"] if manifest_raw else []
    keep = sorted((e for e in entries if "lesson.mp3" in e.get("files", {})), key=lambda e: e["id"])
    keep = keep[-lessons:] if lessons > 0 else []
    s3 = boto3.client("s3", region_name=feed.get("region") or cfg.storage.region)
    for e in keep:
        for name in ("meta.json", "timeline.json", "script.json", "transcript.txt"):
            body = store.get(f"courses/{src}/out/{e['id']}/{name}")
            if body is not None:
                store.put(f"courses/{dst}/out/{e['id']}/{name}", body)
        if feed.get("prefix"):
            s3.copy_object(
                Bucket=bucket,
                Key=f"{prefix}/{e['id']}.mp3",
                CopySource={"Bucket": bucket, "Key": f"{feed['prefix'].strip('/')}/{e['id']}.mp3"},
            )
    store.put(f"courses/{dst}/out/manifest.json", json.dumps({"lessons": keep}).encode())
    store.put(f"courses/{dst}/{COURSE_FILE}", text.encode("utf-8"))
    if acc.user(owner) is None:
        acc.put_user(owner, [dst])
    else:
        acc.add_course(owner, dst)
    acc.set_owner(dst, owner, source="app")
    typer.echo(
        f"{dst}: a copy of {src} with {len(keep)} lesson(s) ({', '.join(e['id'] for e in keep)}), "
        f"owned by {owner}, schedule off. Delete with: corvo cloud delete-course {dst} --yes"
    )
