"""Corvo Reader: what one whole page costs, read top to bottom.

    uv run python scripts/reader_page_cost.py --seed <dir> --url <page> [--density 2]
        [--batch 16] [--api] [--thinking ...] [--effort ...] [--tool]

Takes the page's paragraphs the way the extension does (p, li, blockquote, dd,
figcaption with 12+ words, outside nav/header/footer/aside/table), sends them through
ReaderService in requests of --batch paragraphs in page order (the extension's
translate-ahead queue, scrolling at reading speed), and reports calls, tokens, dollars
and spans per paragraph. --api spends (ANTHROPIC_API_KEY); without it, Claude Code with
API-equivalent pricing (scripts/reader_eval.py).
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from reader_eval import MeasuredCLI, fetch, price  # noqa: E402

from corvo.config import Config, ReaderConfig  # noqa: E402
from corvo.reader import ReaderService, cost_usd  # noqa: E402
from corvo.storage import LocalStorage  # noqa: E402

BLOCKS = {"p", "li", "blockquote", "dd", "figcaption"}
SKIP = {"script", "style", "sup", "table", "nav", "header", "footer", "aside", "form", "code",
        "pre", "math", "svg", "cite"}  # fmt: skip
# Class names the extension skips too (content.js EXCLUDE): reference lists, citations,
# navigation boxes.
SKIP_CLASS = {"references", "reflist", "refbegin", "mw-references-wrap", "citation", "navbox",
              "metadata", "toc", "hatnote"}  # fmt: skip
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source",
        "track", "wbr"}  # fmt: skip


class PageParagraphs(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.out: list[str] = []
        self.stack: list[list[str]] = []
        self.skip = 0
        self.skip_tag: str | None = None
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if self.skip_tag:
            self.skip_depth += tag == self.skip_tag
            return
        cls = set((dict(attrs).get("class") or "").split())
        if tag not in VOID and (tag in SKIP or cls & SKIP_CLASS):
            self.skip_tag, self.skip_depth = tag, 1
            return
        if tag in BLOCKS:
            self.stack.append([])

    def handle_endtag(self, tag: str) -> None:
        if self.skip_tag:
            if tag == self.skip_tag:
                self.skip_depth -= 1
                if not self.skip_depth:
                    self.skip_tag = None
            return
        if tag in BLOCKS and self.stack:
            text = re.sub(r"\s+", " ", "".join(self.stack.pop())).strip()
            if len(re.findall(r"[^\W\d_']+", text)) >= 12:
                self.out.append(html.unescape(text))

    def handle_data(self, data: str) -> None:
        if self.stack and not self.skip_tag:
            self.stack[-1].append(data)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=Path, required=True)
    ap.add_argument("--url", required=True)
    ap.add_argument("--density", type=int, default=2)
    ap.add_argument("--batch", type=int, default=16)
    ap.add_argument("--api", action="store_true")
    ap.add_argument("--model", default=None, help="[reader] model (default: the config's)")
    ap.add_argument("--thinking", default=None)
    ap.add_argument("--effort", default=None)
    ap.add_argument("--tool", action="store_true")
    ap.add_argument("--out", type=Path, default=None, help="write every result here (JSON)")
    ap.add_argument("--dry", action="store_true", help="count paragraphs and targets only")
    a = ap.parse_args()
    p = PageParagraphs()
    p.feed(fetch(a.url))
    paras = p.out
    store = LocalStorage(a.seed)
    cfg = Config.model_validate(
        {"course": "alex-es", "lang": "es", "storage": {"url": str(a.seed)}}
    )
    if a.dry:
        from corvo.reader import build_lexicon, pick_targets, spans_wanted

        lex = build_lexicon(cfg, store)
        n = [len(pick_targets(t, lex, spans_wanted(t, a.density), a.density)) for t in paras]
        words = sum(len(t.split()) for t in paras)
        print(json.dumps({"paragraphs": len(paras), "words": words,
                          "with_targets": sum(1 for x in n if x), "targets": sum(n)}))  # fmt: skip
        return
    tuning: dict[str, Any] = {
        k: v
        for k, v in (("thinking", a.thinking), ("effort", a.effort), ("model", a.model))
        if v is not None
    }
    if a.tool:
        tuning["json_output"] = False
    backends: list[Any] = []

    def backend() -> Any:
        if a.api:
            from corvo.llm import APIBackend

            b: Any = APIBackend()
        else:
            b = MeasuredCLI()
        backends.append(b)
        return b

    svc = ReaderService(
        settings=ReaderConfig(daily_calls=10_000, max_paragraphs=max(16, a.batch), **tuning),
        course_cfg=lambda name: cfg,
        store_of=lambda c: store,
        backend=backend,
    )
    user = {"email": "page-cost", "courses": ["alex-es"]}
    results = []
    seconds = []
    for i in range(0, len(paras), a.batch):
        batch = paras[i : i + a.batch]
        t0 = time.monotonic()
        res = svc.translate(
            user,
            {"course": "alex-es", "host": "example.org", "density": a.density, "paragraphs": batch},
        )
        seconds.append(round(time.monotonic() - t0, 1))
        results += res["paragraphs"]
    usage = [u for b in backends for u in b.usage]
    if a.api:
        usd = cost_usd(usage)
    else:
        usd = sum(price(u, warm=n > 0) for n, u in enumerate(usage))
    sent = sum(1 for r in results if not r.get("cached"))
    spans = sum(len(r["spans"]) for r in results)
    keys = (
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
    )
    out = {
        "url": a.url,
        "density": a.density,
        "paragraphs": len(paras),
        "paragraphs_sent_to_model": sent,
        "calls": len(usage),
        "tokens": {k: sum(int(u.get(k) or 0) for u in usage) for k in keys},
        "usd": round(usd, 4),
        "spans": spans,
        "spans_per_paragraph": round(spans / max(1, len(paras)), 3),
        "spans_per_paragraph_sent": round(spans / max(1, sent), 3),
        "seconds_per_request": seconds,
    }
    print(json.dumps(out))
    if a.out:
        a.out.write_text(
            json.dumps(
                {"summary": out, "paragraphs": paras, "results": results}, ensure_ascii=False
            )
        )


if __name__ == "__main__":
    main()
