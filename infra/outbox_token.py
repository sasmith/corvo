"""The feedback outbox's service token (docs/FEEDBACK-AND-LANGUAGES.md, "Outbox cron").

    AWS_PROFILE=corvo-admin uv run python infra/outbox_token.py new [--target corvo] [--keep-old]
    AWS_PROFILE=corvo-admin uv run python infra/outbox_token.py check
    AWS_PROFILE=corvo-admin uv run python infra/outbox_token.py revoke

new: makes a token, puts it in the macOS login keychain (service corvo-outbox-token,
account corvo; fed to `security -i` on stdin, so it's never in argv or on screen) and
its SHA-256 in the target's <slug>/api-keys secret as OUTBOX_TOKEN_SHA256 (--keep-old
keeps the previous hash working too, for a rotation). The token is never printed.
check: whether the keychain's token matches a hash in the secret. revoke: drops the
hash from the secret (warm Web Lambdas stop accepting it within a minute) and deletes
the keychain item.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import subprocess
import sys
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parent))
import targets  # noqa: E402

PREFIX = "cvo_outbox_"  # aws_lambda.OUTBOX_TOKEN_PREFIX
SERVICE, ACCOUNT = "corvo-outbox-token", "corvo"
KEY = "OUTBOX_TOKEN_SHA256"
SECURITY = "/usr/bin/security"


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def keychain_token() -> str | None:
    r = subprocess.run(
        [SECURITY, "find-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-w"],
        capture_output=True, text=True,
    )  # fmt: skip
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def main() -> None:
    ap = argparse.ArgumentParser(description="The feedback outbox's service token.")
    ap.add_argument("action", choices=["new", "check", "revoke"])
    ap.add_argument("--target", help="an entry of infra/targets.local.json (default: its default)")
    ap.add_argument("--keep-old", action="store_true", help="new: the old hash keeps working")
    args = ap.parse_args()
    target = targets.load(args.target)
    sm = boto3.client("secretsmanager", region_name=target.region)
    name = target.secret_name
    current = json.loads(sm.get_secret_value(SecretId=name)["SecretString"] or "{}")
    hashes = [h for h in str(current.get(KEY, "")).split(",") if h]

    if args.action == "check":
        tok = keychain_token()
        ok = bool(tok) and digest(tok) in hashes
        print(f"keychain item: {'present' if tok else 'missing'}; {name} {KEY}: "
              f"{len(hashes)} hash(es); match: {'yes' if ok else 'no'}")  # fmt: skip
        sys.exit(0 if ok else 1)

    if args.action == "revoke":
        tok = keychain_token()
        keep = [h for h in hashes if not tok or h != digest(tok)] if args.keep_old else []
        if keep:
            current[KEY] = ",".join(keep)
        else:
            current.pop(KEY, None)
        sm.put_secret_value(SecretId=name, SecretString=json.dumps(current))
        subprocess.run([SECURITY, "delete-generic-password", "-s", SERVICE, "-a", ACCOUNT],
                       capture_output=True)  # fmt: skip
        print(f"revoked: {name} {KEY} now has {len(keep)} hash(es); keychain item deleted")
        return

    tok = PREFIX + secrets.token_urlsafe(32)  # [A-Za-z0-9_-]: safe inside "..." for security -i
    cmd = f'add-generic-password -U -s {SERVICE} -a {ACCOUNT} -l "Corvo outbox token" -w "{tok}"\n'
    r = subprocess.run([SECURITY, "-i"], input=cmd, capture_output=True, text=True)
    if r.returncode or keychain_token() != tok:
        raise SystemExit("couldn't store the token in the keychain; nothing changed in AWS")
    current.pop("UNUSED_PLACEHOLDER", None)
    current[KEY] = ",".join(([*hashes] if args.keep_old else []) + [digest(tok)])
    sm.put_secret_value(SecretId=name, SecretString=json.dumps(current))
    stored = json.loads(sm.get_secret_value(SecretId=name)["SecretString"])
    n = len(str(stored.get(KEY, "")).split(","))
    print(f"token in the keychain ({SERVICE}); {name} {KEY}: {n} hash(es), "
          f"newest {digest(tok)[:8]}…")  # fmt: skip


if __name__ == "__main__":
    main()
