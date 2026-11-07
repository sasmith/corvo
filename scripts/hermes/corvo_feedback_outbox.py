#!/usr/bin/env python3
"""Corvo feedback outbox -> blocked Kanban cards (a no-agent Hermes cron, every 15 min).

Alex-approved content/bug/feature proposals wait in Corvo's outbox. For each queued
entry this files one card on the default board, then acks the entry with the card id
(the admin page then shows "card t_..."). docs/FEEDBACK-AND-LANGUAGES.md, "Outbox cron".

Exactly once, even if a run dies halfway: the card is created with the idempotency key
corvo-feedback-<entry id> (a rerun gets the same card back), and the ack comes last (a
retried ack naming the same card is a no-op on the server).

Silent when there's nothing new; one line per card filed. Failures (site, token, board)
stay quiet until they've lasted an hour (4 runs), then say so once per streak.

Canonical copy: ~/code/comenius/scripts/hermes/corvo_feedback_outbox.py; the cron runs
the copy in ~/.hermes/scripts/ (cron scripts must live there; symlinks are refused).

Environment (all optional; tests set them):
  CORVO_OUTBOX_URL      site base URL (default https://heycorvo.com)
  CORVO_OUTBOX_TOKEN    the service token (default: macOS keychain, service
                        corvo-outbox-token, account corvo)
  CORVO_HERMES          the hermes binary
  CORVO_NOTIFY_SESSION  Alex's desktop chat session id ("" = no chat subscriptions)
  CORVO_OUTBOX_STATE    state dir (failure streak)
  CORVO_REPO            the card's workspace dir (default ~/code/comenius)
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path.home()
URL = os.environ.get("CORVO_OUTBOX_URL", "https://heycorvo.com").rstrip("/")
HERMES = os.environ.get("CORVO_HERMES") or str(HOME / ".hermes/hermes-agent/.hermes/bin/hermes")
SESSION = os.environ.get("CORVO_NOTIFY_SESSION", "20261022_223813_386e7a")
STATE = Path(os.environ.get("CORVO_OUTBOX_STATE") or HOME / ".hermes/cache/corvo-feedback-outbox")
REPO = os.environ.get("CORVO_REPO") or str(HOME / "code/comenius")
KEYCHAIN = ("corvo-outbox-token", "corvo")  # service, account
REASON = "Approved feedback proposal — unblock to start"
ALERT_AFTER = 4  # consecutive failed runs (an hour at every 15m) before saying anything


class Transient(Exception):
    """The site or the token didn't work this time."""


def token() -> str:
    if tok := os.environ.get("CORVO_OUTBOX_TOKEN"):
        return tok
    r = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN[0], "-a", KEYCHAIN[1], "-w"],
        capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    if r.returncode or not r.stdout.strip():
        raise Transient(f"no {KEYCHAIN[0]} item in the keychain")
    return r.stdout.strip()


def call(method: str, path: str, tok: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(URL + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {tok}")
    req.add_header("User-Agent", "corvo-feedback-outbox-cron")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            out = json.loads(e.read() or b"{}")
        except ValueError:
            out = {}
        return e.code, out
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise Transient(f"{URL}: {e}") from e


def hermes(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([HERMES, *args], input=stdin, capture_output=True, text=True, timeout=120)


def summary_of(entry: dict) -> str:
    s = entry.get("summary") or re.sub(r"^corvo feedback \([^)]*\):\s*", "", entry.get("title", ""))
    return " ".join(s.split())[:120] or entry["id"]


def card_body(entry: dict) -> str:
    link = f"{URL}/admin/feedback/{entry['feedback']}"
    return "\n".join(
        [
            f"Alex approved this {entry.get('kind', 'feedback')} proposal from Corvo's in-app "
            f"feedback (outbox entry {entry['id']}, proposal {entry.get('proposal')}).",
            "",
            "## Proposal and evidence",
            "",
            entry.get("body", "").strip(),
            "",
            f"Feedback item: {link} (the admin page, signed in as Alex)",
            "",
            "## Repo",
            "",
            f"Workspace: {REPO} (package `corvo`). Feedback design and code map: "
            "docs/FEEDBACK-AND-LANGUAGES.md (F1). Deploy rules: README / docs/ACCOUNTS.md.",
            "",
            "This card was created blocked by the corvo-feedback-outbox cron: nothing runs or "
            "spends money until Alex unblocks it.",
        ]
    )


def file_card(entry: dict) -> str:
    """Create (or find again) the card for one entry; returns its id."""
    r = hermes(
        "kanban", "create", f"[feedback] {summary_of(entry)}",
        "--assignee", "default",
        "--initial-status", "blocked",
        "--idempotency-key", f"corvo-feedback-{entry['id']}",
        "--workspace", f"dir:{REPO}",
        "--created-by", "corvo-feedback",
        "--body-file", "-", "--json",
        stdin=card_body(entry),
    )  # fmt: skip
    try:
        out = json.loads(r.stdout)
        tid = out.get("id") or out.get("task_id") or (out.get("task") or {}).get("id")
    except (ValueError, AttributeError):
        tid = None
    if r.returncode or not tid:
        raise RuntimeError(f"kanban create failed: {(r.stderr or r.stdout).strip()[:300]}")
    if SESSION:
        # Alex's desktop chat: the default local subscription and a tui one. They start
        # caught up, so subscribing before the block below makes that block event (with the
        # reason) the chat's notice of the new card, then whatever happens after.
        hermes(
            "kanban", "notify-subscribe", tid, "--platform", "local", "--chat-id", SESSION,
            "--user-id", "uid:501", "--chat-type", "dm", "--delivery-mode", "notify+wake",
        )  # fmt: skip
        hermes(
            "kanban", "notify-subscribe", tid, "--platform", "tui",
            "--chat-id", f"agent:main:local:dm:{SESSION}", "--chat-type", "dm",
        )  # fmt: skip
    # The reason on the board (a fresh initial-status card is untyped, so this types it in
    # place; on a rerun it's already typed and the CLI refuses, which is fine).
    hermes("kanban", "block", tid, "--kind", "needs_input", REASON)
    return tid


def streak(failed: bool, why: str = "") -> str | None:
    """Count consecutive failed runs; the line to print once a streak reaches ALERT_AFTER."""
    STATE.mkdir(parents=True, exist_ok=True)
    f = STATE / "failures.json"
    n = json.loads(f.read_text()).get("n", 0) if f.exists() else 0
    n = n + 1 if failed else 0
    f.write_text(json.dumps({"n": n, "why": why}))
    if failed and n == ALERT_AFTER:
        return f"corvo outbox cron: failing for {n} runs: {why}"
    return None


def main() -> int:
    try:
        tok = token()
        status, out = call("GET", "/admin/feedback/outbox", tok)
        if status != 200:
            raise Transient(f"GET outbox: HTTP {status} {out.get('error', '')}".strip())
    except Transient as e:
        print(e, file=sys.stderr)
        if line := streak(True, str(e)):
            print(line)
        return 0
    errors = []
    for entry in out.get("outbox", []):
        if entry.get("status") != "queued":
            continue
        try:
            tid = file_card(entry)
            status, ack = call(
                "POST", f"/admin/feedback/outbox/{entry['id']}/ack", tok, {"card": tid}
            )
        except (RuntimeError, Transient, subprocess.TimeoutExpired) as e:
            errors.append(f"{entry['id']}: {e}")
            continue
        if status == 200:
            note = "" if ack.get("acked") else " (ack retried)"
            print(f"Filed {tid} (blocked): [feedback] {summary_of(entry)}{note}")
        elif status == 409:
            errors.append(f"{entry['id']}: the outbox already names {ack.get('card')}, not {tid}")
        else:
            errors.append(f"{entry['id']}: ack HTTP {status} {ack.get('error', '')}".strip())
    for e in errors:
        print(f"corvo feedback {e}", file=sys.stderr)
    if line := streak(bool(errors), "; ".join(errors)[:500]):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
