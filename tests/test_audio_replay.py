"""The test-only replay of espeak and ffmpeg calls (tests/audio_replay.py): a repeat gets
the first call's bytes without running anything, and nothing else is ever replayed."""

import stat

import pytest

from tests import audio_replay


@pytest.fixture
def fake_ffmpeg(tmp_path):
    """An 'ffmpeg' that copies its input to its output with a run number appended, and
    fails when the input says so; each run is logged."""
    exe = tmp_path / "bin" / "ffmpeg"
    exe.parent.mkdir()
    log = tmp_path / "runs.log"
    exe.write_text(
        "#!/bin/sh\n"
        f'echo run >> "{log}"\n'
        'in="$2"; out="$3"\n'
        'grep -q fail "$in" && exit 1\n'
        f'cat "$in" > "$out"; wc -l < "{log}" >> "$out"\n'
    )
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return exe, log


def _runs(log):
    return len(log.read_text().splitlines()) if log.exists() else 0


def test_a_repeat_call_gets_the_same_bytes_without_running(fake_ffmpeg, tmp_path):
    exe, log = fake_ffmpeg
    src = tmp_path / "a.wav"
    src.write_text("audio\n")
    shim = audio_replay.Shim()
    shim.run([str(exe), "-i", str(src), str(tmp_path / "one.mp3")], check=True)
    shim.run([str(exe), "-i", str(src), str(tmp_path / "two.mp3")], check=True)
    assert _runs(log) == 1
    assert (tmp_path / "two.mp3").read_bytes() == (tmp_path / "one.mp3").read_bytes()

    # Different input bytes under the same name: a new call.
    src.write_text("other audio\n")
    shim.run([str(exe), "-i", str(src), str(tmp_path / "three.mp3")], check=True)
    assert _runs(log) == 2 and (tmp_path / "three.mp3").read_text().startswith("other")


def test_failures_and_real_audio_runs_are_never_replayed(fake_ffmpeg, tmp_path):
    exe, log = fake_ffmpeg
    bad = tmp_path / "bad.wav"
    bad.write_text("fail\n")
    shim = audio_replay.Shim()
    for _ in range(2):
        assert shim.run([str(exe), "-i", str(bad), str(tmp_path / "x.mp3")]).returncode == 1
    assert _runs(log) == 2

    good = tmp_path / "good.wav"
    good.write_text("fine\n")
    real = audio_replay.Shim(replay=False)
    for _ in range(2):
        real.run([str(exe), "-i", str(good), str(tmp_path / "y.mp3")], check=True)
    assert _runs(log) == 4
    # ...but what they made is there for the replaying tests.
    shim.run([str(exe), "-i", str(good), str(tmp_path / "z.mp3")], check=True)
    assert _runs(log) == 4


def test_calls_it_does_not_model_run_for_real(fake_ffmpeg, tmp_path):
    exe, log = fake_ffmpeg
    src = tmp_path / "a.wav"
    src.write_text("audio\n")
    shim = audio_replay.Shim()
    argv = [str(exe), "-i", str(src), str(tmp_path / "o.mp3")]
    for _ in range(2):  # env= could change what it does
        shim.run(argv, check=True, env={"PATH": "/usr/bin:/bin"})
    missing = [str(exe), "-i", str(tmp_path / "missing.wav"), str(tmp_path / "o.mp3")]
    for _ in range(2):
        shim.run(missing)
    assert _runs(log) == 4
