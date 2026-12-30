"""Put a container image on Corvo's functions, check the site, and undo it if that fails
(docs/DEPLOY.md). Run by .github/workflows in the approved `production` job.

    python3 -I infra/release.py deploy TAG LOCAL_IMAGE
    python3 -I infra/release.py rollback TAG          # an image deployed earlier

Standard library, docker and the aws CLI only: nothing is installed next to the credentials.
Logs are public, so it never prints an AWS reply (a function's settings hold secrets).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request


class Failed(Exception):
    pass


def run(*cmd: str, text: str | None = None) -> str:
    r = subprocess.run(cmd, input=text, capture_output=True, text=True)
    if r.returncode:
        raise Failed(f"{' '.join(cmd[:3])}: {r.stderr.strip()[-600:]}")
    return r.stdout


def aws(*args: str) -> object:
    out = run("aws", *args, "--output", "json")
    return json.loads(out) if out.strip() else None


def registry() -> str:
    account = os.environ["AWS_ROLE_ARN"].split(":")[4]
    return f"{account}.dkr.ecr.{os.environ['AWS_REGION']}.amazonaws.com"


def pushed(tag: str) -> str | None:
    """The digest of an image already in the repository."""
    try:
        return str(
            aws(
                "ecr", "describe-images", "--repository-name", os.environ["ECR_REPOSITORY"],
                "--image-ids", f"imageTag={tag}", "--query", "imageDetails[0].imageDigest",
            )
        )  # fmt: skip
    except Failed as e:
        if "ImageNotFoundException" in str(e):
            return None
        raise


def push(tag: str, local: str) -> None:
    host = registry()
    password = run("aws", "ecr", "get-login-password")
    run("docker", "login", "--username", "AWS", "--password-stdin", host, text=password)
    remote = f"{host}/{os.environ['ECR_REPOSITORY']}:{tag}"
    run("docker", "tag", local, remote)
    run("docker", "push", remote)


def preflight(functions: list[str]) -> None:
    """The images GitHub builds don't hold the admin's address, so the functions must."""
    query = "Environment.Variables.CORVO_ADMIN_EMAIL && 'yes'"
    for f in functions:
        have = aws(
            "lambda", "get-function-configuration", "--function-name", f, "--query", query
        )  # fmt: skip
        if have != "yes":
            raise Failed(f"{f} has no CORVO_ADMIN_EMAIL: run infra/deploy.sh from main once")


def current(function: str) -> str:
    query = "Code.ResolvedImageUri"
    return str(aws("lambda", "get-function", "--function-name", function, "--query", query))


def point(images: dict[str, str]) -> None:
    for f, uri in images.items():
        aws(
            "lambda", "update-function-code", "--function-name", f, "--image-uri", uri,
            "--query", "LastUpdateStatus",
        )  # fmt: skip
    for f in images:
        run("aws", "lambda", "wait", "function-updated-v2", "--function-name", f)
        print(f"updated {f}", flush=True)


def check_site(tries: int = 5, pause: float = 5) -> None:
    site = os.environ["SITE_URL"].rstrip("/")
    for path in ("/", "/sw.js"):
        for left in reversed(range(tries)):
            try:
                with urllib.request.urlopen(site + path, timeout=30) as r:
                    if r.status == 200 and r.read(1):
                        break
                    problem = f"status {r.status}, or an empty page"
            except OSError as e:  # URLError and HTTPError too
                problem = str(e)
            if not left:
                raise Failed(f"{site}{path}: {problem}")
            time.sleep(pause)
        print(f"ok {site}{path}", flush=True)


def release(uri: str, functions: list[str]) -> None:
    before = {f: current(f) for f in functions}
    try:
        point({f: uri for f in functions})
        check_site()
    except Failed as e:
        print(f"FAILED: {e}\nPutting the previous version back.", flush=True)
        point(before)
        check_site()
        raise Failed("not deployed; the previous version is back") from e


def main(argv: list[str]) -> None:
    command, tag = argv[0], argv[1]
    functions = os.environ["LAMBDA_FUNCTIONS"].split()
    if not functions:
        raise Failed("LAMBDA_FUNCTIONS is empty")
    preflight(functions)
    if command == "deploy" and not pushed(tag):
        push(tag, argv[2])
    digest = pushed(tag)
    if not digest:
        raise Failed(f"no image {tag} in the repository")
    release(f"{registry()}/{os.environ['ECR_REPOSITORY']}@{digest}", functions)
    print(f"{tag} is live")


if __name__ == "__main__":
    if len(sys.argv) != {"deploy": 4, "rollback": 3}.get(sys.argv[1] if sys.argv[1:] else ""):
        raise SystemExit(__doc__)
    try:
        main(sys.argv[1:])
    except Failed as e:
        raise SystemExit(f"FAILED: {e}") from None
