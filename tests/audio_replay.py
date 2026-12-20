"""Replays the suite's espeak and ffmpeg calls instead of running them again.

Most tests that render a lesson need a lesson to exist (publishing, replace requests,
holds, cost logs), not fresh audio; yet each render ran about 150 espeak and ffmpeg
processes and one loudness-normalised MP3 encode, ~17 s a lesson. Many tests render the
same fixture lesson, so this keeps, for the whole session, what each external call
produced, keyed by its arguments and the bytes of every input file (temp file names
are replaced by their content hashes). The first call with a given key runs the real
binary; a repeat gets the same bytes back. Nothing above the subprocess boundary
changes: ClipCache still keys, bills, stores and fetches clips, write_wav still
assembles the timeline, render still writes every file.

One deliberate difference: a lesson MP3 encode that no test has run yet skips its
loudnorm filter (about 85% of an encode). The MP3 has the same length, chapters, tags
and, at constant bitrate, the same size; only its loudness isn't normalised. The
real_audio tests encode with the filter.

A call it doesn't model (an argument that looks like a path but is neither an existing
input nor the call's one output) runs for real and isn't stored; a successful ffmpeg
call that didn't write its output is an error. Failed calls are never stored, so error
paths run for real.

Tests marked `real_audio` run every call for real (their outputs are stored, so later
tests replay them): the end-to-end renders that check the audio itself or the clip
cache (test_render, the zh and ja renders, test_storage, the scheduled-run test in
test_cloud). `CORVO_REAL_AUDIO=1` turns replay off for a whole run.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

_REAL_RUN = subprocess.run


class _Store:
    """Session-wide: key -> (stdout, stderr, output file bytes or None)."""

    def __init__(self) -> None:
        self.entries: dict[str, tuple[bytes | str | None, bytes | str | None, bytes | None]] = {}
        self.hits = 0
        self.misses = 0
        self.passed = 0  # calls it doesn't model, run for real and not stored


STORE = _Store()


def _digest(path: Path) -> str:
    return "file:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _binary_kind(exe: str) -> str | None:
    name = os.path.basename(exe)
    if name.startswith("ffmpeg"):
        return "ffmpeg"
    if name.startswith("espeak"):
        return "espeak"
    return None


def _plan(argv: list[str]) -> tuple[list[str], Path | None] | None:
    """(argv with every input file replaced by its content hash, the output file), or
    None for a call it doesn't model (a path-like argument that isn't an existing file,
    e.g. a missing input): that call just runs for real."""
    kind = _binary_kind(argv[0])
    out: Path | None = None
    if kind == "ffmpeg" and argv[-1] != "-":
        out = Path(os.path.abspath(argv[-1]))
    args: list[str] = [kind or ""]
    for i, a in enumerate(argv[1:], start=1):
        if out is not None and i == len(argv) - 1:
            args.append("<out:" + out.suffix + ">")
        elif os.path.isfile(a):
            args.append(_digest(Path(a)))
        elif os.path.isabs(a) or (os.sep in a and Path(a).suffix):
            return None
        else:
            args.append(a)
    return args, out


_MODELLED_KW = {"capture_output", "check", "input", "text"}


def _key(argv: list[str], args: list[str], kw: dict) -> str:
    stdin = kw.get("input")
    return hashlib.sha256(
        json.dumps(
            {
                "exe": argv[0],  # a test that points ffmpeg_exe at a fake gets its own entries
                "args": args,
                "input": hashlib.sha256(stdin).hexdigest() if stdin else None,
                "capture": bool(kw.get("capture_output")),
                "text": bool(kw.get("text")),
            }
        ).encode()
    ).hexdigest()


def _without_loudnorm(argv: list[str]) -> list[str] | None:
    """The lesson encode without its loudness filter, or None if `argv` isn't one.
    loudnorm resamples to 192 kHz and takes ~85% of an encode; the MP3 is otherwise the
    same (same length, chapters, tags, and size: it's constant bitrate)."""
    for i, a in enumerate(argv[:-1]):
        if a == "-af" and argv[i + 1].startswith("loudnorm=") and "," not in argv[i + 1]:
            return argv[:i] + argv[i + 2 :]
    return None


def run(argv, *a, _replay=True, **kw):
    if a or not isinstance(argv, list | tuple) or _binary_kind(str(argv[0])) is None:
        return _REAL_RUN(argv, *a, **kw)
    argv = [str(x) for x in argv]
    # env= or cwd= could change what the call does without changing its arguments.
    plan = _plan(argv) if set(kw) <= _MODELLED_KW else None
    if plan is None:
        STORE.passed += 1
        return _REAL_RUN(argv, **kw)
    args, out = plan
    key = _key(argv, args, kw)
    hit = STORE.entries.get(key) if _replay else None
    if hit is None and _replay and (fast := _without_loudnorm(argv)) is not None:
        # Replaying tests never listen to the lesson MP3 (the real_audio ones do), so an
        # encode nobody has run yet skips the loudness pass.
        argv = fast
        args, out = _plan(argv) or (args, out)
        key = _key(argv, args, kw)
        hit = STORE.entries.get(key)
    if hit is None:
        STORE.misses += 1
        result = _REAL_RUN(argv, **kw)
        if result.returncode == 0:
            if out is not None and not out.is_file():
                raise AssertionError(f"audio_replay: {argv[0]} wrote no {out}")
            data = out.read_bytes() if out is not None else None
            STORE.entries[key] = (result.stdout, result.stderr, data)
        return result
    STORE.hits += 1
    stdout, stderr, data = hit
    if out is not None:
        assert data is not None
        out.write_bytes(data)
    return subprocess.CompletedProcess(argv, 0, stdout, stderr)


class Shim:
    """Stands in for the `subprocess` module inside corvo.tts and corvo.audio.
    `replay=False` (real_audio tests): every call runs for real, and is stored for the
    tests that replay."""

    def __init__(self, replay: bool = True) -> None:
        self._replay = replay

    def run(self, argv, *a, **kw):
        return run(argv, *a, _replay=self._replay, **kw)

    def __getattr__(self, name):
        return getattr(subprocess, name)
