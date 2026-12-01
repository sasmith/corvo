"""Corvo Reader dev server: the /reader/* API on localhost, for trying the extension
before the backend is deployed. No AWS, no API key, no spend.

    uv run python scripts/reader_dev_server.py --seed <dir> [--port 8787] [--model claude-haiku-4-5]

`--seed` is a copy of the course's storage files (state.db, reviews/, out/*/cards.json,
out/manifest.json; e.g. `aws s3 sync s3://<bucket>/data/courses/alex-es/
<seed>/courses/alex-es/ --exclude '*' --include state.db --include 'reviews/*'
--include 'out/*.json' --include 'out/*/cards.json'`). Reader writes (cache, events,
cards, known.json, cost.jsonl) go under <seed>/courses/<course>/reader/.

The model runs through Claude Code (your subscription), measured the way
scripts/reader_eval.py does so `cost_usd` is the API-list-price equivalent. Audio is
macOS `say` (Paulina/Eddy), not Polly. Sign-in is stubbed: /reader/connect hands out a
token for --email right away. Point the extension's popup "Server" at
http://localhost:<port> and press Connect.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

from reader_eval import MeasuredCLI  # noqa: E402

from corvo.config import Config, ReaderConfig  # noqa: E402
from corvo.reader import (  # noqa: E402
    CONNECT_JS,
    CONNECT_PAGE,
    ReaderError,
    ReaderService,
    make_token,
    read_token,
)
from corvo.storage import LocalStorage  # noqa: E402

KEY = "reader-dev-key"


def say_mp3(text: str, voice: str, lang: str) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        aiff, mp3 = Path(tmp) / "a.aiff", Path(tmp) / "a.mp3"
        subprocess.run(["say", "-v", "Paulina", "-o", str(aiff), text], check=False)
        if not aiff.exists():
            subprocess.run(
                ["say", "-v", "Eddy (Spanish (Mexico))", "-o", str(aiff), text], check=True
            )
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y", "-i", str(aiff), str(mp3)], check=True
        )
        return mp3.read_bytes()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=Path, required=True)
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--course", default="alex-es")
    ap.add_argument("--lang", default="es")
    ap.add_argument("--email", default="admin@example.com")
    ap.add_argument("--model", default="claude-haiku-4-5")
    ap.add_argument(
        "--api",
        action="store_true",
        help="the Anthropic API instead of Claude Code (ANTHROPIC_API_KEY; spends), with "
        "[reader]'s thinking/effort/json_output defaults: the deployed latency and cost",
    )
    ap.add_argument(
        "--delay", type=float, default=0.0, help="seconds added to every translate (latency tests)"
    )
    a = ap.parse_args()
    store = LocalStorage(a.seed)
    cfg = Config.model_validate(
        {"course": a.course, "lang": a.lang, "storage": {"url": str(a.seed)}}
    )
    media = a.seed / "media"
    media.mkdir(exist_ok=True)

    def put_media(c, name, data):
        (media / name).write_bytes(data)
        return f"http://localhost:{a.port}/media/"

    def backend():
        if a.api:
            from corvo.llm import APIBackend

            return APIBackend()
        return MeasuredCLI()

    svc = ReaderService(
        settings=ReaderConfig(model=a.model),
        course_cfg=lambda name: cfg,
        store_of=lambda c: store,
        backend=backend,
        synth=say_mp3,
        put_media=put_media,
    )
    if a.delay:
        translate = svc.translate

        def slow(user, body):
            import time

            time.sleep(a.delay)
            return translate(user, body)

        svc.translate = slow  # type: ignore[method-assign]
    user = {"email": a.email, "courses": [a.course]}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, body, ctype="application/json"):
            data = (
                body
                if isinstance(body, bytes)
                else (
                    body.encode()
                    if isinstance(body, str)
                    else json.dumps(body, ensure_ascii=False).encode()
                )
            )
            self.send_response(status)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authed(self) -> bool:
            token = self.headers.get("authorization", "").removeprefix("Bearer ").strip()
            claims = read_token(KEY, token)
            return bool(claims and claims["e"] == a.email)

        def do_GET(self):  # noqa: N802
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/reader/connect":
                return self._send(200, CONNECT_PAGE, "text/html; charset=utf-8")
            if u.path == "/reader/connect.js":
                return self._send(200, CONNECT_JS, "text/javascript")
            if u.path.startswith("/media/"):
                f = media / Path(u.path).name
                return (
                    self._send(200, f.read_bytes(), "audio/mpeg")
                    if f.exists()
                    else self._send(404, {})
                )
            if not self._authed():
                return self._send(401, {"error": "connect first"})
            try:
                if u.path == "/reader/lexicon":
                    return self._send(
                        200, svc.lexicon(*svc.course(user, (q.get("course") or [""])[0]))
                    )
                if u.path == "/reader/courses":
                    return self._send(200, user)
                if u.path == "/reader/audio":
                    data = svc.audio(user, (q.get("course") or [""])[0], (q.get("text") or [""])[0])
                    return self._send(200, data, "audio/mpeg")
            except ReaderError as e:
                return self._send(e.status, e.body)
            return self._send(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            u = urlparse(self.path)
            n = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            if u.path == "/reader/token":
                return self._send(
                    200,
                    {
                        "token": make_token(KEY, a.email),
                        "email": a.email,
                        "courses": [a.course],
                        "days": 30,
                    },
                )
            if not self._authed():
                return self._send(401, {"error": "connect first"})
            handlers = {"/reader/translate": svc.translate, "/reader/lookup": svc.lookup,
                        "/reader/events": svc.events, "/reader/card": svc.add_card,
                        "/reader/known": svc.known}  # fmt: skip
            if u.path not in handlers:
                return self._send(404, {"error": "not found"})
            try:
                out = handlers[u.path](user, body)
            except ReaderError as e:
                return self._send(e.status, e.body)
            return self._send(200, out)

        def log_message(self, fmt, *args):
            sys.stderr.write("reader-dev: " + fmt % args + "\n")

    print(
        f"Corvo Reader dev server on http://localhost:{a.port} ({a.course}, {a.model})", flush=True
    )
    ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
