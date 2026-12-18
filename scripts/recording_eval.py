"""Transcribe (cached) + align a synthetic recording, and compare with its truth file.

uv run python scripts/recording_eval.py <lesson dir> <recording> [--fresh]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from corvo import align, speech  # noqa: E402


def azure_key() -> str:
    if os.environ.get("AZURE_SPEECH_KEY"):
        return os.environ["AZURE_SPEECH_KEY"]
    for line in (Path.home() / "code/comenius/.env").read_text().splitlines():
        if line.startswith("AZURE_SPEECH_KEY="):
            return line.split("=", 1)[1].strip().strip('"')
    raise SystemExit("no AZURE_SPEECH_KEY")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("lesson", type=Path)
    ap.add_argument("recording", type=Path)
    ap.add_argument("--fresh", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    timeline = json.loads((args.lesson / "timeline.json").read_text())
    cache = Path(str(args.recording) + ".stt.json")
    with tempfile.TemporaryDirectory() as tmp:
        flac = Path(tmp) / "r.flac"
        dur = speech.prepare_audio(args.recording, flac)
        samples = speech.pcm(flac)
        level = speech.loudness(samples)
        if cache.exists() and not args.fresh:
            t = speech.Transcript.from_dict(json.loads(cache.read_text()))
        else:
            t = speech.transcribe(flac, "es-MX", "westus2", azure_key(), samples=samples)
            cache.write_text(json.dumps(t.to_dict(), ensure_ascii=False))
    evs = align.events(timeline)
    res = align.attempts(evs, t.words, timeline, level)
    al = res.alignment
    print(
        f"audio {dur:.0f}s, {len(t.words)} words, k={al.k:.3f}, score {al.score:.1f}, "
        f"anchors {al.anchors_used}, bleed {res.bleed:.2f}, floor {res.noise_floor_db}, "
        f"speech {res.speech_db}"
    )
    for p in al.pieces:
        print(
            f"  piece lesson {p.lesson_start:7.1f}-{p.lesson_end:7.1f} offset {p.offset:7.2f} "
            f"spread {p.spread:.2f} n={len(p.anchors)}"
        )
    truth_path = Path(str(args.recording) + ".truth.json")
    truth = (
        {t["item"]: t for t in json.loads(truth_path.read_text())["items"]}
        if truth_path.exists()
        else {}
    )
    ok = bad = unc = 0
    for a in res.attempts:
        tr = truth.get(a.event.item, {})
        expect_rec = tr.get("rec_start")
        err = ""
        if a.status == "aligned" and expect_rec is not None and a.words:
            d = a.words[0].start - expect_rec
            err = f"Δ{d:+.2f}"
            ok += abs(d) < 0.6
            bad += abs(d) >= 0.6
        elif a.status == "aligned" and expect_rec is not None and not a.words:
            err = "MISSED"
            bad += 1
        elif a.status == "aligned" and expect_rec is None and a.words:
            err = "PHANTOM"
            bad += 1
        elif a.status == "aligned":
            ok += 1
        else:
            unc += 1
        if not args.quiet:
            print(
                f"{a.event.item:3d} {a.status[:5]} c={a.confidence:.2f} "
                f"{tr.get('outcome', '?'):11s} "
                f"lat={a.latency_s if a.latency_s is None else round(a.latency_s, 2)} {err:8s} "
                f"| exp: {a.event.expected[:40]:40s} | said: {tr.get('said', '')[:40]:40s} "
                f"| heard: {a.said[:50]}" + (f" | echo: {a.echo[:30]}" if a.echo else "")
            )
    print(f"right {ok}, wrong {bad}, uncertain {unc} of {len(res.attempts)}")


if __name__ == "__main__":
    main()
