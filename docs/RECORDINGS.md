# Recordings: the speaking pilot

Card t_256f2583. **Goal:** measure what the learner can *produce*, item by item. FSRS
on flashcards only measures cued recognition and recall.

**How it works.** The learner records themselves with Voice Memos during a lesson and
uploads the memo on the lesson's row. Corvo then:

1. transcribes the memo;
2. lines the answers up with the drill gaps;
3. scores each attempted item;
4. writes a separate production evidence log, and emails a report.

**Log only.** Nothing here changes FSRS, planning, pacing, the Reader or extras. Steering
from this evidence comes later, once Alex has judged the scores.

## Turning it on

The pilot is per account. Turn it on or off with:

```
corvo accounts recordings <email> on|off
```

Once it's on, each lesson row gets a 🎙 button, and so does the in-app player's bar. A
"🎙 …" tag shows the latest recording's status. The report email links to
`/c/<course>#recording=<lesson>`, which opens the dialog.

## Recording a lesson (what to tell the learner)

1. Put headphones on. Without them the lesson's own voice ends up in the memo; see
   "No headphones" below.
2. Start a Voice Memo, then start the lesson. The memo can start any time before the
   lesson; Corvo finds the offset.
3. Pausing, skipping and playing at another speed (0.8×, 1×, 1.2×) are all fine.
4. Afterwards, in Voice Memos: ⋯ → Save to Files. On the lesson row tap 🎙 → choose the
   file → Upload. m4a, mp3, wav and aac files are accepted, up to 250 MB.
5. Processing takes about a minute or two. The dialog shows the result, and the course
   owner gets an email.

**Apple Shortcut (optional, not built).** A Shortcut can do steps 1–2 from one tap:

- "Record a new voice memo" (Voice Memos) to start the memo;
- "Open URL" `https://heycorvo.com/c/<course>` to open the lesson;
- then the learner presses play.

Shortcuts can't press play inside a web page.

## Pipeline (recordings.py, align.py, speech.py)

**Upload** (`POST /courses/<c>/recordings`, `action: start`):

- Creates a record and returns a presigned S3 PUT (an hour).
- The browser PUTs the file straight to S3. A memo of 20 MB or more doesn't fit through
  the Lambda.
- `action: uploaded` checks that the object is there, marks it `queued`, and sends
  `{"course", "recording": {"lesson", "id"}}` to the worker queue.

**Transcription** (speech.py):

- ffmpeg converts the memo to 16 kHz mono FLAC.
- Azure fast transcription (`2024-11-15`) gives word timings, in the lesson's dialect
  locale (es-MX).
- If fast transcription isn't available, it falls back to the short-audio REST API, in
  pieces of 55 s or less cut at quiet points.
- It also measures loudness in 100 ms frames, which separates "silent" from "unclear".

**Alignment** (align.py):

- The memo starts at an unknown offset and holds only the learner's voice, so the lesson
  is matched by content.
- Anchors come from four kinds of event:
  - **attempts** (a prompt, then the gap);
  - **repeats** (preview/buildup/shadow);
  - **echoes** (repeating the model answer);
  - **playback**, when the lesson itself is audible.
- Text similarity is lenient about accents, numbers and spelling.
- A monotone chain over the anchors gives pieces of the form *rec = offset + k·lesson*
  (k ∈ 1, 1/1.2, 1/0.8). A pause starts a new piece.
- An item between pieces is matched by content, or else left **unscored ("alignment
  uncertain")** rather than guessed.
- Per item it records what was said in the gap, the echo after it, the latency (gap
  start → first word), and whether the gap was loud like speech.

**Scoring** (one model call per recording, tool `score_items`):

- Inputs: the expected answer, any accepted alternatives, the cue, the drill type, the
  heard text and the targets.
- Statuses:
  - `produced`
  - `produced_with_errors` (said → expected, plus the kind of error)
  - `avoided_or_other`
  - `silent`
  - `unclear_audio`
- Per target (word / form / grammar point): correct, error or missing.
- It is lenient about likely mis-hearings: a vowel ending, b/v, split words. Clearly
  transcribed wrong articles, endings or words, and dropped words, count as errors.
- Items with nothing heard are `silent` without asking the model.
- In production: the api backend with the course's model (Opus). For dev,
  `scripts/recording_demo.py` uses Max (`--backend claude-code`).

**Evidence** (`production.json`):

- Rebuilt from every processed recording, so it is idempotent.
- Per item id (`es:word:<lemma>`, `es:form:<form>`, `es:grammar:<id>`, the same ids as
  `state.py`) it keeps: attempts, successes, errors, missing, last seen, mean latency on
  successes, and the last five attempts.
- The course view (in the dialog): items **recognised on flashcards** (FSRS known) but
  not yet produced in a recording, and items tried and missed.

**Report:** the lesson dialog and a short email, covering:

- produced, with errors (each error as "said → expected"), something else, silent, unclear;
- per-section rates and the latency trend (first half against second half);
- audio quality (speech dB over noise) and alignment (pieces, pauses, speed, items left
  out).

## Where things live (privacy)

Everything is in the private data bucket (`s3://corvo-data-<account>-<region>/data/`):

| What | Key | Kept |
|---|---|---|
| Raw audio | `recordings-raw/<course>/<lesson>/<id>.<ext>` | **90 days**: an S3 lifecycle rule (`RecordingsRawAudio90Days`, infra/stack.py) deletes it |
| Record (status, scores, report data, cost) | `courses/<c>/recordings/<lesson>/<id>.json` | yes |
| Transcript (words with timings) | `courses/<c>/recordings/<lesson>/<id>.transcript.json` | yes |
| Index, evidence | `courses/<c>/recordings/index.json`, `production.json` | yes |

- The raw audio sits outside the course folder because a lifecycle rule needs a fixed
  prefix, and the stack's permission boundary doesn't allow object tags.
- Deleting a course (`corvo cloud delete-course`) removes its `recordings-raw/<course>/`
  too.
- The audio is sent to Azure Speech (Microsoft) for transcription. Azure's fast
  transcription doesn't keep it.
- The transcript text goes to Anthropic for scoring.
- Only signed-in owners and members of the course can upload or see recordings.
- Mic-test results go to `labs/mic-test/`.

## Cost

Measured on es-0021 (53 drill items, 19–21 min) with synthetic recordings:

| Recording | STT (Azure F0) | Scoring (Opus, API price) |
|---|---|---|
| a: headphones, one pause, wind at 10 dB SNR | 20.9 min, $0 | $0.128 |
| b: 1.2×, two pauses, pink noise at 5 dB | 18.9 min, $0 | $0.131 |
| c: no headphones (lesson at −15 dB) | 20.6 min, $0 | $0.159 |

- That is about **$0.13 a lesson**, under the $0.15 aim.
- The cost is logged as kind `recording` against the account and total caps. A capped
  course isn't scored, and its record says why.
- Azure F0 gives 5 audio hours a month, about 15 lessons. Past that Azure returns errors
  instead of billing. The record then fails with "Speech to text failed: Azure … 403/429",
  and the audio stays until day 90. There's no retry button yet.

## Accuracy (synthetic recordings, `scripts/synth_recording.py` + `recording_eval.py`)

The test voice is macOS `say` (English Samantha, Mexican Paulina) speaking the expected
answers with deliberate errors (about 20%), other answers, silences, pauses and offsets.
Wind or pink noise is mixed in.

**Alignment.** Out of 212 items across a–d: 208 right, 2 wrong, 2 left out as uncertain.
That includes the 1.2× recording, the 0 dB-SNR one, and the no-headphones one.

**Scoring** (headphones, a + b):

- correct → produced: 54/56;
- deliberate errors caught as errors: 15/19;
- other answers → avoided_or_other: 15/17;
- silent → silent: 14/14.

**Errors the model normalised away** were ones the transcription itself had already
smoothed over: "sábada" heard as "Sabada" and scored produced, "vierne", "Dóndo" heard as
"Dónde". With a real Spanish learner's voice the transcript is the limit, not the scorer.

**No headphones (c).** About 10 of 53 items are mis-scored. When the learner talks over
the model answer, their words are dropped as lesson audio, which truncates the answer.
English review prompts get heard as answers. The report flags such recordings ("the
lesson's audio is in the recording"). **Use headphones.**

## The lock-screen mic test (`/labs/mic-test`)

- A tiny page: MediaRecorder for N minutes, playback, then "captured X of Y s".
- It answers one question: does iOS Safari (or the home-screen PWA) keep recording from a
  web page while the screen is locked?
- If it does, in-player recording (no Voice Memos step) becomes the path, and a native
  app is unnecessary.
- The result is saved for Alex when signed in, or can be copied.

## Dev

```
# a synthetic recording (macOS say + numpy noise) and its truth file
uv run --with numpy python scripts/synth_recording.py <lesson out dir> out.m4a --voice Samantha \
    --lead 37 --pause 800:45 --noise wind --snr 10
# alignment against the truth (caches the transcript in <rec>.stt.json)
uv run python scripts/recording_eval.py <lesson out dir> out.m4a
# the whole pipeline, local storage, Max for scoring
env -u AWS_PROFILE uv run python scripts/recording_demo.py <lesson out dir> out.m4a <scratch dir>
```

The Azure key comes from `AZURE_SPEECH_KEY` or `.env`; the region is `westus2`.
