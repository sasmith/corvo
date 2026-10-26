"""Make Corvo's sonic identity: intro/outro stings and a section tick, synthesized here.

Deterministic (no randomness without a fixed seed), so the checked-in WAVs in
src/corvo/data/stings/ can be rebuilt byte for byte, and there's nothing to license.
Each candidate is a pair: `<name>-intro.wav` (rising) and `<name>-outro.wav` (falling).
`[lesson] sting` picks the candidate. Files are 24 kHz mono 16-bit, the clip format
audio.write_wav splices, loudness-matched to speech clips (STING_LUFS) so the final
loudnorm to -16 LUFS treats them like the voices.

    uv run --with numpy python scripts/make_stings.py          # writes the assets
    uv run --with numpy python scripts/make_stings.py --check  # verifies they're current
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import wave
from pathlib import Path

import imageio_ffmpeg
import numpy as np

SR = 24_000
OUT = Path(__file__).resolve().parents[1] / "src" / "corvo" / "data" / "stings"
STING_LUFS = -24.5  # speech clips measure about -23.5 LUFS: the sting sits ~1 dB under
TICK_PEAK = 0.12  # ~-18 dBFS peak: too short (0.3 s) for a loudness measurement


def note(name: str) -> float:
    """'A3' -> Hz (equal temperament, A4 = 440)."""
    m = re.fullmatch(r"([A-G])(#|b)?(\d)", name)
    assert m, name
    semis = {"C": -9, "D": -7, "E": -5, "F": -4, "G": -2, "A": 0, "B": 2}[m.group(1)]
    semis += {"#": 1, "b": -1, None: 0}[m.group(2)] + 12 * (int(m.group(3)) - 4)
    return 440.0 * 2 ** (semis / 12)


def env(n: int, attack: float, decay: float) -> np.ndarray:
    t = np.arange(n) / SR
    a = np.clip(t / attack, 0, 1) if attack > 0 else np.ones(n)
    return a * np.exp(-t / decay)


def mallet(freq: float, dur: float, decay: float = 0.45, glide_cents: float = 0.0) -> np.ndarray:
    """A soft, wooden mallet tone: a few low partials, fast attack, exponential decay.
    `glide_cents` starts the pitch that far above and settles in ~70 ms (a hint of a
    raven's "kraa" at the onset)."""
    n = int(dur * SR)
    t = np.arange(n) / SR
    bend = 2 ** ((glide_cents / 1200) * np.exp(-t / 0.025))
    phase = 2 * np.pi * np.cumsum(freq * bend) / SR
    tone = (
        1.00 * np.sin(phase)
        + 0.28 * np.sin(2 * phase) * np.exp(-t / (decay * 0.5))
        + 0.10 * np.sin(4 * phase) * np.exp(-t / (decay * 0.2))
        + 0.05 * np.sin(0.5 * phase)  # a little body underneath
    )
    return tone * env(n, 0.006, decay)


def bell(freq: float, dur: float, decay: float = 0.9) -> np.ndarray:
    """A warm FM bell: low modulation index that falls as it rings."""
    n = int(dur * SR)
    t = np.arange(n) / SR
    index = 1.2 * np.exp(-t / 0.25)
    mod = np.sin(2 * np.pi * freq * 2.0 * t)
    tone = np.sin(2 * np.pi * freq * t + index * mod)
    return tone * env(n, 0.004, decay)


def flap(dur: float = 0.16, seed: int = 0) -> np.ndarray:
    """A soft wingbeat: low band-passed noise with a quick swell."""
    n = int(dur * SR)
    noise = np.random.default_rng(seed).standard_normal(n + 400)
    # Band-pass ~150-900 Hz with two one-pole filters (deterministic, no scipy).
    lp = np.zeros_like(noise)
    a = np.exp(-2 * np.pi * 900 / SR)
    for i in range(1, len(noise)):
        lp[i] = (1 - a) * noise[i] + a * lp[i - 1]
    hp = lp - np.convolve(lp, np.ones(80) / 80, mode="same")
    t = np.arange(n) / SR
    shape = np.sin(np.pi * np.clip(t / dur, 0, 1)) ** 2
    return hp[200 : 200 + n] * shape


def mix(total: float, *parts: tuple[float, np.ndarray, float]) -> np.ndarray:
    """Place (start_s, signal, gain) on a buffer `total` seconds long."""
    out = np.zeros(int(total * SR))
    for start, sig, gain in parts:
        i = int(start * SR)
        seg = sig[: len(out) - i]
        out[i : i + len(seg)] += gain * seg
    return out


def fade_out(sig: np.ndarray, seconds: float = 0.25) -> np.ndarray:
    n = int(seconds * SR)
    sig = sig.copy()
    sig[-n:] *= np.linspace(1, 0, n) ** 2
    return sig


def candidates() -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """name -> (intro, outro)."""
    out = {}

    # "kraa": two mallet notes a minor third apart, each with a small pitch drop at the
    # onset; rising to open, falling to close. Over a quiet low G.
    lo, hi = note("G3"), note("Bb3")
    out["kraa"] = (
        fade_out(
            mix(
                1.9,
                (0.0, mallet(lo, 1.9, 0.5, 40), 1.0),
                (0.26, mallet(hi, 1.6, 0.6, 40), 1.0),
                (0.0, mallet(note("G2"), 1.9, 0.9), 0.35),
            )
        ),
        fade_out(
            mix(
                2.1,
                (0.0, mallet(hi, 2.1, 0.5, 40), 1.0),
                (0.30, mallet(lo, 1.8, 0.8, 40), 1.0),
                (0.30, mallet(note("G2"), 1.8, 0.9), 0.35),
            )
        ),
    )

    # "wings": two soft wingbeats, then a warm open fifth (D3 + A3); the outro is the
    # fifth first, with the wingbeats fading away after it.
    dyad = (mallet(note("D3"), 1.7, 0.6) + 0.8 * mallet(note("A3"), 1.7, 0.55)) / 1.8
    out["wings"] = (
        fade_out(mix(2.1, (0.0, flap(seed=1), 0.9), (0.20, flap(seed=2), 1.0), (0.42, dyad, 1.0))),
        fade_out(mix(2.2, (0.0, dyad, 1.0), (0.85, flap(seed=3), 0.6), (1.05, flap(seed=4), 0.4))),
    )

    # "bell": a three-note rising arpeggio on a soft FM bell (G3 B3 D4); falling to close.
    g, b, d = note("G3"), note("B3"), note("D4")
    out["bell"] = (
        fade_out(
            mix(2.2, (0.0, bell(g, 2.2), 0.8), (0.18, bell(b, 2.0), 0.7), (0.36, bell(d, 1.8), 0.7))
        ),
        fade_out(
            mix(
                2.4,
                (0.0, bell(d, 2.4), 0.7),
                (0.20, bell(b, 2.2), 0.7),
                (0.40, bell(g, 2.0, 1.1), 0.8),
            )
        ),
    )
    return out


def tick() -> np.ndarray:
    """A short, soft woodblock for section changes."""
    return fade_out(mix(0.3, (0.0, mallet(note("E5"), 0.3, 0.05), 1.0)), 0.05)


def lufs(sig: np.ndarray) -> float:
    """Integrated loudness, measured by ffmpeg's EBU R128 loudnorm analysis."""
    raw = _wav_bytes(sig)
    r = subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-i", "pipe:0",
         "-af", "loudnorm=print_format=json", "-f", "null", "-"],
        input=raw, capture_output=True, check=True,
    )  # fmt: skip
    text = r.stderr.decode()
    block = re.findall(r"\{[^{}]*\}", text)[-1]
    return float(json.loads(block)["input_i"])


def _wav_bytes(sig: np.ndarray) -> bytes:
    pcm = (np.clip(sig, -1, 1) * 32767).round().astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm)
    return buf.getvalue()


def normalized(sig: np.ndarray, target: float) -> np.ndarray:
    sig = sig / np.max(np.abs(sig)) * 0.5
    gain = 10 ** ((target - lufs(sig)) / 20)
    sig = sig * gain
    peak = np.max(np.abs(sig))
    return sig * (0.89 / peak) if peak > 0.89 else sig  # keep ~1 dB of headroom


def assets() -> dict[str, bytes]:
    files = {}
    for name, (intro, outro) in candidates().items():
        files[f"{name}-intro.wav"] = _wav_bytes(normalized(intro, STING_LUFS))
        files[f"{name}-outro.wav"] = _wav_bytes(normalized(outro, STING_LUFS))
    files["tick.wav"] = _wav_bytes(tick() / np.max(np.abs(tick())) * TICK_PEAK)
    return files


def main() -> int:
    files = assets()
    if "--check" in sys.argv:
        stale = [n for n, b in files.items() if (OUT / n).read_bytes() != b]
        print("stale:", stale) if stale else print("up to date")
        return 1 if stale else 0
    OUT.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (OUT / name).write_bytes(data)
        print(f"{OUT / name}  {len(data) // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
