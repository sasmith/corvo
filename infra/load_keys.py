"""Merge API keys from a .env file into the worker's secret, without printing them.

    AWS_PROFILE=corvo-operator uv run python infra/load_keys.py [--target corvo] KEY ...

Reads the named keys from the .env file, merges them into the secret's JSON (keys
already there and not named are kept), and prints only the key names afterward. The
secret and region come from the target in infra/targets.local.json (--secret overrides).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parent))
import targets  # noqa: E402


def read_env(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def main() -> None:
    ap = argparse.ArgumentParser(description="Merge API keys from .env into the secret.")
    ap.add_argument("keys", nargs="+")
    ap.add_argument("--env", type=Path, default=Path(".env"))
    ap.add_argument("--target", help="an entry of infra/targets.local.json (default: its default)")
    ap.add_argument("--secret", help="default: the target's <slug>/api-keys")
    ap.add_argument("--region", help="default: the target's region")
    args = ap.parse_args()
    target = targets.load(args.target)
    args.secret = args.secret or target.secret_name
    args.region = args.region or target.region

    env = read_env(args.env)
    missing = [k for k in args.keys if not env.get(k)]
    if missing:
        raise SystemExit(f"Not set in {args.env}: {', '.join(missing)}")
    sm = boto3.client("secretsmanager", region_name=args.region)
    current = json.loads(sm.get_secret_value(SecretId=args.secret)["SecretString"] or "{}")
    current.pop("UNUSED_PLACEHOLDER", None)  # from the stack's generated initial value
    current.update({k: env[k] for k in args.keys})
    sm.put_secret_value(SecretId=args.secret, SecretString=json.dumps(current))
    stored = json.loads(sm.get_secret_value(SecretId=args.secret)["SecretString"])
    print("keys in", args.secret + ":", ", ".join(sorted(stored)))


if __name__ == "__main__":
    main()
