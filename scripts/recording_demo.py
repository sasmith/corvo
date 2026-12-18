"""Run the whole recordings pipeline locally on a recording (no AWS): a scratch course in
local storage, the lesson's timeline/script copied in, then recordings.process with the
claude-code backend (Max) unless --backend api. Prints the report.

    uv run python scripts/recording_demo.py <lesson dir> <recording> <work dir> \
        [--course demo-es] [--backend claude-code] [--model claude-opus-5-5]

A cached transcript next to the recording (<recording>.stt.json, as recording_eval.py
writes) is reused, so reruns spend no Azure minutes.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from recording_eval import azure_key  # noqa: E402

from corvo import recordings, speech  # noqa: E402
from corvo.config import course_config  # noqa: E402
from corvo.storage import LocalStorage  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("lesson", type=Path)
    ap.add_argument("recording", type=Path)
    ap.add_argument("work", type=Path)
    ap.add_argument("--course", default="demo-es")
    ap.add_argument("--backend", default="claude-code")
    ap.add_argument("--model", default="claude-opus-5-5")
    ap.add_argument("--fresh", action="store_true", help="don't reuse a cached transcript")
    args = ap.parse_args()
    work = args.work.resolve()
    (work / "courses" / args.course).mkdir(parents=True, exist_ok=True)
    (work / "courses" / args.course / "course.toml").write_text('lang = "es"\n')
    store_dir = work / "storage"
    shared = {
        "courses_dir": str(work / "courses"),
        "llm": {"backend": args.backend, "model": args.model},
        "storage": {"url": str(store_dir)},
    }
    cfg = course_config(shared, args.course)
    store = LocalStorage(store_dir)
    timeline = json.loads((args.lesson / "timeline.json").read_text())
    lesson = timeline["lesson_id"]
    for name in ("timeline.json", "script.json"):
        store.put(cfg.storage_key("out", lesson, name), (args.lesson / name).read_bytes())
    ext = args.recording.suffix.lower()
    out = recordings.start_upload(
        cfg, store, lesson, args.recording.name, args.recording.stat().st_size, "demo",
        presign=lambda key, ctype: {"url": "local", "headers": {}}, published={lesson},
    )  # fmt: skip
    rid = out["id"]
    store.put(recordings.audio_key(cfg, lesson, rid, ext), args.recording.read_bytes())
    recordings.finish_upload(cfg, store, lesson, rid)
    cache = Path(str(args.recording) + ".stt.json")

    def transcribe(flac, locale, region, key, samples=None):
        if cache.exists() and not args.fresh:
            return speech.Transcript.from_dict(json.loads(cache.read_text()))
        t = speech.transcribe(flac, locale, region, key, samples=samples)
        cache.write_text(json.dumps(t.to_dict(), ensure_ascii=False))
        return t

    result = recordings.process(
        cfg, store, lesson, rid, azure_key=azure_key(), region="westus2", transcribe=transcribe
    )
    rec = result.record
    print(
        f"status {result.status}: {result.message}; scoring ${result.cost_usd:.4f} "
        f"(llm {json.dumps(rec.get('llm', {}).get('calls'))})"
    )
    print()
    print(
        recordings.report_text(
            rec, title=json.loads((args.lesson / "script.json").read_text())["title"]
        )
    )
    (work / "last_record.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1))
    shutil.copy(cfg.cost_log, work / "cost.jsonl") if Path(cfg.cost_log).exists() else None


if __name__ == "__main__":
    main()
