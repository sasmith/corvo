"""Make a synthetic "learner recording" of a lesson, for testing recordings.py.

    uv run --with numpy python scripts/synth_recording.py <lesson dir> <out.m4a> \
        [--voice Samantha] [--lead 37] [--pause 600:45] [--speed 1.0] [--snr 10] \
        [--noise wind|pink|none] [--bleed -18] [--seed 1]

<lesson dir> holds timeline.json and script.json (and lesson.mp3 for --bleed). A macOS
`say` voice speaks what a learner would: the expected answers in the drill gaps, with
deliberate errors (a verb ending, an article's gender, a dropped word), other phrasings,
some skipped (silent), some late; repeats of lines and fragments; some echoes of the
model answer. The track starts `--lead` s before the lesson, may pause the lesson
(`--pause lesson_s:len_s`, repeatable) and play it at another speed. Noise is mixed in
at the given SNR (speech RMS over noise RMS, dB): "wind" is brown noise with gusts,
"pink" steady. `--bleed -18` mixes the lesson audio in at -18 dB (no headphones).
Writes <out>.truth.json: what was said for every production item, and where.
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from corvo.align import events  # noqa: E402
from corvo.speech import ffmpeg  # noqa: E402

RATE = 16000


def say(text: str, voice: str, rate: int, tmp: Path, n: int) -> np.ndarray:
    aiff = tmp / f"u{n}.aiff"
    subprocess.run(["say", "-v", voice, "-r", str(rate), "-o", str(aiff), text], check=True)
    raw = subprocess.run(
        [ffmpeg(), "-loglevel", "error", "-i", str(aiff), "-f", "s16le", "-ac", "1", "-ar",
         str(RATE), "-"], capture_output=True, check=True,
    ).stdout  # fmt: skip
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768
    nz = np.nonzero(np.abs(x) > 0.01)[0]  # trim say's leading/trailing silence
    return x[nz[0] : nz[-1] + 1] if len(nz) else x


VERB_SWAPS = [("amos", "o"), ("emos", "o"), ("imos", "o"), ("an", "a"), ("en", "e"), ("o", "a"),
              ("es", "e"), ("as", "a"), ("e", "o")]  # fmt: skip
GENDER = {"el": "la", "la": "el", "los": "las", "las": "los", "un": "una", "una": "un"}


def mutate(text: str, rng: random.Random) -> tuple[str, str] | None:
    """A learner-like error: (new text, what changed), or None if none applies."""
    words = text.split()
    kinds = ["gender", "verb", "drop"]
    rng.shuffle(kinds)
    for kind in kinds:
        if kind == "gender":
            idx = [i for i, w in enumerate(words) if w.lower().strip("¿¡,.") in GENDER]
            if idx:
                i = rng.choice(idx)
                core = words[i].strip("¿¡,.")
                new = GENDER[core.lower()]
                words[i] = words[i].replace(core, new if core.islower() else new.capitalize())
                return " ".join(words), f"{core} → {new}"
        if kind == "verb":
            for i in rng.sample(range(len(words)), len(words)):
                w = words[i].strip("¿¡,.?!")
                if len(w) < 5 or w.lower() in GENDER:
                    continue
                for a, b in VERB_SWAPS:
                    if w.endswith(a):
                        new = w[: -len(a)] + b
                        words[i] = words[i].replace(w, new)
                        return " ".join(words), f"{w} → {new}"
        if kind == "drop" and len(words) >= 3:
            i = rng.randrange(1, len(words))
            dropped = words.pop(i)
            return " ".join(words), f"dropped {dropped.strip('¿¡,.?!')}"
    return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("lesson", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--voice", default="Samantha")
    ap.add_argument("--rate", type=int, default=165)
    ap.add_argument("--lead", type=float, default=37.0)
    ap.add_argument("--pause", action="append", default=[])
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--snr", type=float, default=10.0)
    ap.add_argument("--noise", default="wind")
    ap.add_argument("--bleed", type=float, default=None)
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()
    rng = random.Random(args.seed)
    timeline = json.loads((args.lesson / "timeline.json").read_text())
    script = json.loads((args.lesson / "script.json").read_text())
    alternatives = {}
    for d in script.get("drills", []):
        for it in d.get("items", []):
            if len(it.get("answers") or []) > 1:
                alternatives[it["answers"][0]] = it["answers"][1:]
    pauses = sorted((float(a), float(b)) for a, b in (p.split(":") for p in args.pause))

    def rec_time(lesson_t: float) -> float:
        held = sum(length for at, length in pauses if at <= lesson_t)
        return args.lead + lesson_t / args.speed + held

    evs = events(timeline)
    answers = [e.expected for e in evs if e.kind == "attempt"]
    total = rec_time(timeline["duration_s"]) + 8
    track = np.zeros(int(total * RATE), dtype=np.float32)
    truth = []
    n = 0
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)

        def place(text: str, lesson_t: float) -> tuple[float, float]:
            nonlocal n
            n += 1
            clip = say(text, args.voice, args.rate, tmp, n)
            start = rec_time(lesson_t)
            i = int(start * RATE)
            j = min(len(track), i + len(clip))
            track[i:j] += clip[: j - i]
            return start, start + len(clip) / RATE

        for e in evs:
            if e.kind == "repeat":
                if rng.random() < 0.8:
                    place(e.expected, e.gap_start + rng.uniform(0.3, 0.9))
                continue
            if e.kind == "echo":
                if rng.random() < 0.3:
                    place(e.expected, e.gap_start + rng.uniform(0.2, 0.5))
                continue
            r = rng.random()
            latency = rng.uniform(0.5, 1.6)
            entry = {"item": e.item, "expected": e.expected, "cue": e.cue}
            if r < 0.12:
                entry.update(outcome="silent")
            elif r < 0.32 and (m := mutate(e.expected, rng)):
                said, err = m
                entry.update(outcome="error", said=said, error=err)
            elif 0.32 <= r < 0.40 and e.expected in alternatives:
                entry.update(outcome="alternative", said=alternatives[e.expected][0])
            elif 0.40 <= r < 0.46:
                other = rng.choice([a for a in answers if a != e.expected])
                entry.update(outcome="other", said=other)
            else:
                entry.update(outcome="correct", said=e.expected)
                if r > 0.93:
                    latency = rng.uniform(2.0, 2.8)  # slow, still before the model answer
                    entry["slow"] = True
            if "said" in entry:
                a, b = place(entry["said"], e.gap_start + latency)
                entry.update(rec_start=round(a, 2), rec_end=round(b, 2), latency=round(latency, 2))
            truth.append(entry)
        speech_rms = float(np.sqrt(np.mean(track[np.abs(track) > 0.01] ** 2)))
        mix = track.copy()
        nsamp = len(track)
        if args.noise != "none":
            white = np.random.default_rng(args.seed).standard_normal(nsamp).astype(np.float32)
            if args.noise == "wind":
                brown = np.cumsum(white)
                brown -= np.convolve(brown, np.ones(4001) / 4001, mode="same")  # drift out
                t = np.arange(nsamp) / RATE
                gust = 0.5 + 0.5 * np.sin(2 * np.pi * 0.13 * t) * np.sin(2 * np.pi * 0.031 * t + 1)
                noise = brown * (0.3 + 1.4 * gust**2)
            else:  # pink-ish: white through a 1/f-like filter
                noise = np.convolve(white, 1 / np.sqrt(np.arange(1, 64)), mode="same")
            noise = noise / np.sqrt(np.mean(noise**2)) * speech_rms / (10 ** (args.snr / 20))
            mix += noise.astype(np.float32)
        if args.bleed is not None:
            raw = subprocess.run(
                [ffmpeg(), "-loglevel", "error", "-i", str(args.lesson / "lesson.mp3"), "-af",
                 "lowpass=f=3000", "-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"],
                capture_output=True, check=True,
            ).stdout  # fmt: skip
            lesson = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768
            # placed segment by segment so pauses and speed match the learner's track
            for s in timeline["segments"]:
                a, b = int(s["start_s"] * RATE), int((s["start_s"] + s["duration_s"]) * RATE)
                clip = lesson[a:b]
                if args.speed != 1.0:
                    idx = np.arange(0, len(clip), args.speed).astype(int)
                    clip = clip[idx[idx < len(clip)]]
                i = int(rec_time(s["start_s"]) * RATE)
                j = min(len(mix), i + len(clip))
                mix[i:j] += clip[: j - i] * (10 ** (args.bleed / 20))
        mix = np.clip(mix / max(1.0, float(np.max(np.abs(mix))) / 0.95), -1, 1)
        wav = tmp / "mix.wav"
        pcm16 = (mix * 32767).astype(np.int16).tobytes()
        subprocess.run(
            [ffmpeg(), "-y", "-loglevel", "error", "-f", "s16le", "-ar", str(RATE), "-ac", "1",
             "-i", "-", str(wav)], input=pcm16, check=True,
        )  # fmt: skip
        args.out.parent.mkdir(parents=True, exist_ok=True)
        codec = ["-c:a", "aac", "-b:a", "64k"] if args.out.suffix == ".m4a" else []
        cmd = [ffmpeg(), "-y", "-loglevel", "error", "-i", str(wav), *codec, str(args.out)]
        subprocess.run(cmd, check=True)
    outcomes: dict[str, int] = {}
    for t in truth:
        outcomes[t["outcome"]] = outcomes.get(t["outcome"], 0) + 1
    meta = {
        "lesson": timeline["lesson_id"], "voice": args.voice, "lead_s": args.lead,
        "pauses": pauses, "speed": args.speed, "snr_db": args.snr, "noise": args.noise,
        "bleed_db": args.bleed, "seed": args.seed, "duration_s": round(total, 1),
        "outcomes": outcomes, "items": truth,
    }  # fmt: skip
    Path(str(args.out) + ".truth.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False))
    print(json.dumps({k: v for k, v in meta.items() if k != "items"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
