"""Corvo Reader: translate quality vs cost on real pages, on Claude Code (no API spend).

    uv run python scripts/reader_eval.py --seed <dir with courses/alex-es/...> \
        --out <dir> [--models claude-haiku-4-5,claude-sonnet-5-5] [--densities 2,4]

`--seed` is a copy of the course's storage files (state.db, reviews/, out/*/cards.json,
out/manifest.json), e.g. from `aws s3 sync s3://<bucket>/data/courses/alex-es/ ...`.
For each page: the first paragraphs a reader would see (<p> with >= 25 words, up to
--paragraphs), one translate call per model and density through ReaderService (the same
prompt, validation and bucketing as the API), then an Opus judge grades every span.

Token counts: `claude -p` adds its own prompt, so each call's input is measured as the
CLI's total minus a baseline call's (same flags, a one-word prompt); output tokens are
exact (thinking off). Cost is priced at API list prices (spend.LLM_PRICES), cold (no
prompt cache) and warm (the system prompt read from the cache, as on a second call
within 5 minutes).
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from corvo.config import Config, ReaderConfig
from corvo.reader import ReaderService, cost_usd, translate_system
from corvo.spend import LLM_PRICES
from corvo.storage import LocalStorage

PAGES = [
    "https://en.wikipedia.org/wiki/Axolotl",
    "https://en.wikipedia.org/wiki/Mexico_City",
    "https://en.wikipedia.org/wiki/Bicycle",
    "https://en.wikipedia.org/wiki/Coffee",
    "https://en.wikipedia.org/wiki/Moon",
    "https://simple.wikipedia.org/wiki/Dog",
    "https://simple.wikipedia.org/wiki/Family",
]
CLI_MODEL = {"claude-haiku-4-5": "haiku", "claude-sonnet-5-5": "claude-sonnet-5-5"}


class Paragraphs(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.out: list[str] = []
        self.buf: list[str] | None = None
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("script", "style", "sup", "table"):
            self.skip += 1
        if tag == "p":
            self.buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "sup", "table"):
            self.skip = max(0, self.skip - 1)
        if tag == "p" and self.buf is not None:
            text = re.sub(r"\s+", " ", "".join(self.buf)).strip()
            if text:
                self.out.append(text)
            self.buf = None

    def handle_data(self, data: str) -> None:
        if self.buf is not None and not self.skip:
            self.buf.append(data)


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 corvo-reader-eval"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def page_paragraphs(url: str, n: int) -> list[str]:
    p = Paragraphs()
    p.feed(fetch(url))
    paras = [html.unescape(t) for t in p.out if len(t.split()) >= 25]
    return paras[:n]


def npr_stories(k: int) -> list[str]:
    home = fetch("https://text.npr.org/")
    ids = re.findall(r'href="/(nx-s1-\d+)"', home)
    seen: list[str] = []
    for i in ids:
        if i not in seen:
            seen.append(i)
    return [f"https://text.npr.org/{i}" for i in seen[:k]]


class MeasuredCLI:
    """`claude -p` like llm.ClaudeCodeBackend, thinking off, with token accounting."""

    baseline: dict[str, int] = {}
    system_memo: dict[str, int] = {}

    def __init__(self) -> None:
        self.binary = shutil.which("claude") or "claude"
        self.usage: list[dict[str, Any]] = []

    def _run(
        self, model: str, system: str, schema: dict[str, Any], user: str, strict: bool = True
    ) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as tmp:
            sf = Path(tmp) / "system.txt"
            sf.write_text(system, encoding="utf-8")
            r = subprocess.run(
                [self.binary, "-p", "--output-format", "json", "--json-schema",
                 json.dumps(schema), "--system-prompt-file", str(sf), "--model",
                 CLI_MODEL.get(model, model), "--tools", "", "--disallowedTools", "mcp__*",
                 "--strict-mcp-config", "--safe-mode", "--no-session-persistence"],
                input=user, capture_output=True, text=True, cwd=tmp, check=False,
                env={**os.environ, "MAX_THINKING_TOKENS": "0"},
            )  # fmt: skip
        out = json.loads(r.stdout)
        if strict and (out.get("is_error") or "structured_output" not in out):
            raise RuntimeError(f"claude failed: {str(out.get('result'))[:300]}")
        return out

    @staticmethod
    def _total_in(out: dict[str, Any]) -> int:
        """Input tokens of the first model request (the CLI may make a second, a
        tool-result round trip an API call doesn't have)."""
        u = out.get("usage") or {}
        it = (u.get("iterations") or [u])[0]
        return sum(
            int(it.get(k) or 0)
            for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )

    @staticmethod
    def _out(out: dict[str, Any]) -> int:
        u = out.get("usage") or {}
        return int((u.get("iterations") or [u])[0].get("output_tokens") or 0)

    def _base(self, model: str, schema: dict[str, Any]) -> int:
        key = f"{model}:{len(json.dumps(schema))}"
        if key not in self.baseline:
            out = self._run(model, "x", schema, "x", strict=False)
            self.baseline[key] = self._total_in(out) - 2
        return self.baseline[key]

    def call(
        self,
        *,
        model: str,
        system: str,
        name: str,
        schema: dict[str, Any],
        turns: list,
        max_tokens: int,
    ) -> dict[str, Any]:
        user = "\n\n".join(c for role, c in turns if role == "user")
        base = self._base(model, schema)
        t0 = time.monotonic()
        out = self._run(model, system, schema, user)
        secs = time.monotonic() - t0
        sys_key = f"{model}:{hash(system)}"
        if sys_key not in self.system_memo:
            sys_out = self._run(
                model, system, {"type": "object", "properties": {}}, "x", strict=False
            )
            self.system_memo[sys_key] = self._total_in(sys_out) - self._base(
                model, {"type": "object", "properties": {}}
            )
        sys_tokens = self.system_memo[sys_key]
        # The API sends the schema as a tool too: about a token per 3.5 characters of JSON.
        schema_tokens = len(json.dumps(schema)) // 3.5
        self.usage.append(
            {
                "model": model,
                "input_tokens": int(max(0, self._total_in(out) - base) + schema_tokens),
                "output_tokens": self._out(out),
                "system_tokens": max(0, sys_tokens),
                "seconds": round(secs, 1),
            }
        )
        return dict(out["structured_output"])


def price(u: dict[str, Any], warm: bool) -> float:
    p_in, p_out, _, p_read = LLM_PRICES[u["model"]]
    inp, sys_t = u["input_tokens"], min(u["system_tokens"], u["input_tokens"])
    if warm:
        return ((inp - sys_t) * p_in + sys_t * p_read + u["output_tokens"] * p_out) / 1e6
    return (inp * p_in + u["output_tokens"] * p_out) / 1e6


JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "spans": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "ok": {"type": "boolean"},
                    "issue": {"type": "string"},
                },
                "required": ["n", "ok", "issue"],
            },
        },
    },
    "required": ["spans"],
}
JUDGE = """You check a Spanish (es-MX) learner tool. English paragraphs had some spans \
replaced by Spanish ("diglot weave"). For each numbered span, decide whether the Spanish \
is correct and natural for that span in this sentence: meaning kept, gender/number \
agreement, the verb form the subject and time need, articles and contractions, word order. \
Mixing languages is intended; judge only the Spanish span and whether it fits its slot. \
`ok` false only for a real error a teacher would mark; `issue` says what (empty when ok)."""


def judge(paragraphs: list[str], result: dict[str, Any]) -> list[dict[str, Any]]:
    lines, n = [], 0
    for text, p in zip(paragraphs, result["paragraphs"], strict=True):
        for s in p["spans"]:
            n += 1
            lines.append(f"[{n}] in: {text}\n    span: {s['en']!r} -> {s['tl']!r}")
    if not lines:
        return []
    cli = MeasuredCLI()
    out = cli._run("claude-opus-5-5", JUDGE, JUDGE_SCHEMA, "\n\n".join(lines))
    return list(out["structured_output"]["spans"])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--models", default="claude-haiku-4-5")
    ap.add_argument("--densities", default="2,4")
    ap.add_argument("--paragraphs", type=int, default=6)
    ap.add_argument("--npr", type=int, default=3)
    ap.add_argument("--npr-skip", type=int, default=0, help="skip the first N NPR stories")
    ap.add_argument("--pages", default="")
    ap.add_argument("--no-judge", action="store_true")
    ap.add_argument(
        "--api",
        action="store_true",
        help="call the Anthropic API (ANTHROPIC_API_KEY; spends) with the reader's thinking "
        "and effort settings, for exact tokens and cost; default: Claude Code, no spend",
    )
    ap.add_argument("--thinking", default=None, help="[reader] thinking for --api")
    ap.add_argument("--effort", default=None, help="[reader] effort")
    ap.add_argument("--tool", action="store_true", help="[reader] json_output = false")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    pages = [p for p in a.pages.split(",") if p] or PAGES[:]
    if a.npr:
        found = npr_stories(a.npr_skip + a.npr + 3)[a.npr_skip :]
        pages += [u for u in found if u not in pages][: a.npr]
    store = LocalStorage(a.seed)
    cfg = Config.model_validate(
        {"course": "alex-es", "lang": "es", "storage": {"url": str(a.seed)}}
    )
    rows = []
    for url in pages:
        try:
            paras = page_paragraphs(url, a.paragraphs)
        except Exception as e:
            print(f"skip {url}: {e}", file=sys.stderr)
            continue
        if not paras:
            print(f"skip {url}: no paragraphs", file=sys.stderr)
            continue
        for model in a.models.split(","):
            for density in [int(d) for d in a.densities.split(",")]:
                cli: Any = MeasuredCLI()
                if a.api:
                    from corvo.llm import APIBackend

                    cli = APIBackend()
                tuning: dict[str, Any] = {
                    k: v
                    for k, v in (("thinking", a.thinking), ("effort", a.effort))
                    if v is not None
                }
                if a.tool:
                    tuning["json_output"] = False
                svc = ReaderService(
                    settings=ReaderConfig(
                        model=model, daily_calls=10_000, max_paragraphs=16, **tuning
                    ),
                    course_cfg=lambda name: cfg,
                    store_of=lambda c: store,
                    backend=lambda c=cli: c,
                )
                user = {"email": "eval", "courses": ["alex-es"]}
                res = svc.translate(
                    user,
                    {
                        "course": "alex-es",
                        "host": "example.org",
                        "density": density,
                        "paragraphs": paras,
                    },
                )
                if not cli.usage:
                    print(f"{url} {model} d{density}: cached, skipped")
                    continue
                u = cli.usage[-1]
                spans = [s for p in res["paragraphs"] for s in p["spans"]]
                buckets = {
                    b: sum(1 for s in spans for i in s["items"] if i["bucket"] == b)
                    for b in ("known", "learning", "new")
                }
                words = sum(len(p.split()) for p in paras)
                tl_words = sum(len(s["en"].split()) for s in spans)
                verdicts = [] if a.no_judge else judge(paras, res)
                bad = [v for v in verdicts if not v["ok"]]
                row = {
                    "url": url,
                    "model": model,
                    "density": density,
                    "paragraphs": len(paras),
                    "words": words,
                    "spans": len(spans),
                    "share_tl": round(tl_words / words, 3),
                    "items": buckets,
                    "judged": len(verdicts),
                    "errors": len(bad),
                    "usage": u,
                    **(
                        {"usd": round(cost_usd(cli.usage), 5)}
                        if a.api
                        else {
                            "cold_usd": round(price(u, False), 5),
                            "warm_usd": round(price(u, True), 5),
                        }
                    ),
                }
                rows.append(row)
                slug = re.sub(r"[^a-z0-9]+", "-", url.lower())[-40:]
                (a.out / f"{slug}-{model}-d{density}.json").write_text(
                    json.dumps(
                        {
                            "row": row,
                            "paragraphs": paras,
                            "result": res,
                            "verdicts": verdicts,
                            "system": translate_system(svc.lexicon(cfg, store), density, 1),
                        },
                        ensure_ascii=False,
                        indent=1,
                    ),
                    encoding="utf-8",
                )
                print(json.dumps(row), flush=True)
    (a.out / "summary.json").write_text(json.dumps(rows, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
