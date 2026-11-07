"""Smoke test inside the Lambda image: bundled settings, then a full render (MP3 via
the bundled ffmpeg, PDF via typst, Anki deck) with a tone generator standing in for
TTS, so no AWS calls or spend. From the repo root:

    docker build --platform linux/arm64 -f infra/Dockerfile -t corvo-lambda:dev .
    docker run --platform linux/arm64 --entrypoint /var/lang/bin/python3 \
      -e PYTHONPATH=/var/task -e AWS_ACCESS_KEY_ID=x -e AWS_SECRET_ACCESS_KEY=x \
      -v $PWD/infra/smoke_test.py:/smoke.py:ro -v $PWD/fixtures/lessons:/f:ro \
      corvo-lambda:dev /smoke.py /f/es-0001.json

(The dummy keys only make Polly count as available; the tone generator replaces it.)
"""

import io
import math
import struct
import sys
import wave
from pathlib import Path

from corvo import aws_lambda, tts
from corvo.config import course_config
from corvo.render import render_lesson
from corvo.schema import LessonScript


class Tone:
    name = "polly"
    model = "fake"

    def synthesize(self, text, voice, lang, rate):
        sr, secs = 24000, max(0.3, len(text) / 15)
        frames = b"".join(
            struct.pack("<h", int(3000 * math.sin(2 * math.pi * 440 * i / sr)))
            for i in range(int(sr * secs))
        )
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(frames)
        return buf.getvalue()


tts.make_provider = lambda cfg, name=None: Tone()  # ClipCache looks it up at call time

print("scheduled:", aws_lambda.scheduled_courses())  # none: every course is in storage
# A course like the app makes (its course.toml would come from storage), read the way
# the Lambdas read one; no storage here, so its files stay local.
shared = aws_lambda.shared()
work = Path(shared.get("courses_dir", "courses")) / "smoke-es"
work.mkdir(parents=True, exist_ok=True)
(work / "course.toml").write_text('lang = "es"\n[lesson]\npause_multiplier = 1.3\n')
cfg = course_config(shared, "smoke-es")
cfg = cfg.model_copy(update={"storage": cfg.storage.model_copy(update={"url": None})})
print("lesson settings:", cfg.lesson.pause_multiplier, cfg.lesson.line_translations)
script = LessonScript.model_validate_json(Path(sys.argv[1]).read_text())
result = render_lesson(script, cfg)
for name, path in sorted(result.files.items()):
    print(f"{name}: {path.stat().st_size} bytes")
print("duration", round(result.timeline.duration_s), "s")
