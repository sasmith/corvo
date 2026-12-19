# Corvo

Generated, audio-first language lessons for running, driving, and commuting.

Each lesson starts from a short dialog in the target language and becomes a
spoken lesson in the FSI/Pimsleur tradition: backward build-up of each line,
substitution and translation drills, and recall of earlier material at
increasing intervals. Every lesson also produces a PDF companion and Anki
flashcards, and lessons can be published as a private podcast feed.

- [Design](docs/DESIGN.md)
- [Implementation plan](docs/PLAN.md)
- [Roadmap](docs/ROADMAP.md)
- [Corvo Reader](docs/READER.md): the Chrome extension (Spanish woven into English pages)

## Setup

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/). ffmpeg comes bundled
(a system ffmpeg is used if present). The default offline voice needs espeak-ng;
the Kokoro voices below don't.

```sh
brew install espeak-ng               # or: apt install espeak-ng (only for --provider espeak)
uv sync
```

## Usage

Render the hand-written sample lesson with offline speech:

```sh
uv run corvo render fixtures/lessons/es-0001.json
# -> out/es-0001/lesson.mp3, lesson.pdf, lesson.apkg, transcript.txt, timeline.json
```

For good free voices, use Kokoro, an open-weights neural model that runs
locally (about 350 MB; Spanish voices Dora and Alex):

```sh
uv sync --extra kokoro
mkdir -p ~/.cache/comenius/kokoro && cd ~/.cache/comenius/kokoro && \
  curl -LO https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx \
       -LO https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin
uv run corvo render fixtures/lessons/es-0001.json --provider kokoro
```

Or a paid voice provider (see `corvo.example.toml` for voices):

```sh
uv sync --extra aws && uv run corvo render ... --provider polly   # AWS credentials as usual
AZURE_SPEECH_KEY=... uv run corvo render fixtures/lessons/es-0001.json --provider azure
OPENAI_API_KEY=...   uv run corvo render fixtures/lessons/es-0001.json --provider openai
ELEVENLABS_API_KEY=... uv run corvo render ... --provider elevenlabs  # set voice ids in config
```

To hear many native accents rather than one, use the voice pool:

```sh
uv run corvo render fixtures/lessons/es-0001.json --provider pool   # or provider = "pool" in config
```

Each lesson casts its speakers from a pool of native Latin American voices
across Polly and Azure (`tts.pool`), using only providers you have
credentials for. The choice is seeded by the lesson id, so re-rendering a
lesson keeps its voices. The English narrator stays the same across lessons:
the first available entry in `tts.narrators`. `meta.json` records who spoke.
Providers whose keys or credentials are missing are skipped, and the command says
which (`Voice pool: skipping elevenlabs (ELEVENLABS_API_KEY not set)`). Keys come from
the environment; keeping them in a git-ignored `.env` and running
`uv run --env-file .env corvo ...` (or `export UV_ENV_FILE=.env`) works well.

To add ElevenLabs voices to the pool, create an API key, add some native Spanish voices
to your account from the ElevenLabs voice library, and list them:

```sh
export ELEVENLABS_API_KEY=...
uv run corvo voices elevenlabs >> corvo.toml   # or paste what it prints
```

It prints `[[tts.extra_voices]]` entries, which add to the default pool instead of
replacing it. Check each voice's gender and accent before keeping it.

Generate a new lesson from a spec with Claude, then render it:

```sh
ANTHROPIC_API_KEY=... uv run corvo generate examples/specs/es-0002.yaml --render
```

Or use a Claude subscription instead of an API key. Install
[Claude Code](https://code.claude.com/docs/en/overview), sign in once by running
`claude`, and set the backend in `corvo.toml`:

```toml
[llm]
backend = "claude-code"
```

Corvo then runs `claude -p` with tools, plugins, hooks, and project files turned
off, and generation counts against your plan's usage limits.

Generation runs code checks (new-word budget, required words, English-only
narrator text, drill sanity) and a native-speaker review pass, regenerating up
to three times. A `<id>.report.json` next to the script records what happened.
Before the dialog the model writes a short hidden `scene_plan` (why each speaker is
there, their goal and what they know at the start, the `flow` such a scene really
follows, the facts each line establishes), and the review reads the dialog line by
line as a real scene against it: consistency (nothing the listener already knows is
told as news), answers that fit their questions, a believable order (no topic jumps
without a lead-in), plausible motives (no line there only to drill a word), sensible
advice with a believable scope, objections met with an alternative or a reason, and
regional realism. `uv run python -m corvo.review_cases` runs the live reviewer on
stored lessons it must flag (`src/corvo/data/review_cases/`: es-0022's second-floor
exchange, es-0023's doctor visit).

### A course that builds on itself

Learner state lives in a small SQLite database (`~/.local/share/comenius/state.db`
by default). Record lessons as you do them, and plan the next one from it:

```sh
uv run corvo state assume --through es.a1.questions   # grammar you already know (optional)
uv run corvo state add fixtures/lessons/es-0001.json  # record lessons you've done
uv run corvo queue add "Navigating the airport" --lessons 3   # things you want to learn
uv run corvo queue add --words "pasaporte, equipaje, maleta"
uv run corvo plan                                      # -> specs/es-0002.yaml
uv run corvo generate specs/es-0002.yaml --render --record --publish
uv run corvo state show                                # progress and what's due
```

Or do it all in one step: `corvo next` plans, generates, renders, and records lessons
one after another, each planned from the state the previous one left:

```sh
uv run corvo next --count 3 --provider pool --publish --anki
```

It stops at the first lesson that fails its checks (fix it, `corvo state add` it, and
run again).

A planned lesson teaches the next syllabus point, treats words from earlier lessons
as known, and reviews lines and words that are due. Its topic is `--topic` if given, else
the first unfinished situation in the queue, else the next unused built-in topic
([`topics.yaml`](src/corvo/data/topics.yaml): 47 everyday situations, A1→B1, not tied
to one language). Up to three queued words are worked in.
`corvo queue list` shows progress. Items come back for review
after 1, 2, 4, 8, then 16 more lessons; each review moves an item to the next interval.

### Courses: several learners and languages

A course is one learner learning one language. Each has its own learner state, lesson
numbering, review schedule, specs, lessons, rendered output, podcast feed, and cost log,
under `courses/<name>/`. Voices, API keys, the LLM backend, and the TTS cache stay shared.

```sh
uv run corvo course add learner-es --lang es      # -> courses/learner-es/course.toml
uv run corvo course list
uv run corvo --course learner-es state assume --through es.a1.questions
uv run corvo --course learner-es next --count 2 --provider pool --publish
export CORVO_COURSE=learner-es                     # same as --course on every command
```

`course.toml` overrides `corvo.toml` for that course only, so a beginner can have
`line_translations`, `guideposts`, and `introduce_new_words` on and a higher
`pause_multiplier`. `course add` gives each course its own random `[feed] prefix`, so
every course is a separate private podcast in the shared bucket; episode GUIDs include
the course name. Paths a course doesn't set (`state.db`, `specs/`, `lessons/`, `out/`,
`site/`, `cost.jsonl`) are inside its directory and never taken from `corvo.toml`.

Without a course, everything works as before, from the paths in `corvo.toml`. To move
that setup into a course:

```sh
uv run corvo course adopt alex-es --dry-run   # shows what would move
uv run corvo course adopt alex-es
```

This moves the state database, `specs/`, `lessons/`, `out/`, and `site/` into
`courses/alex-es/` and keeps the feed's prefix and episode GUIDs, so the podcast
subscription carries on unchanged. Then use `--course alex-es`, or put
`default_course = "alex-es"` at the top of `corvo.toml`.

Each lesson number counts only lessons in the same language, so even a single state
database with two languages keeps their review schedules apart. Older databases are
renumbered automatically; a single-language one is unchanged.

#### Intake: placement and settings from a short conversation

```sh
uv run corvo intake --course learner-es --learner-name Sam          # existing course
uv run corvo intake --course pat-es --lang es --provider polly  # new course, Polly audio
```

The intake asks the learner a few things in English: goals, past study, the situations
they care about, how they'll listen, and how much English help they want. Then it runs
up to 10 probes in the target language. Each probe tests one syllabus point, built from
that point's examples. The kinds are **listen** (the sentence is played and the learner
says what it means), **say it** (translate an English sentence, typed or dictated) and
**respond** (answer a question). The probes run a binary search over the syllabus
order, then check for gaps below the level it finds. Translations are graded without
the model, up to accents, case, punctuation and a small typo (for Chinese, typed pinyin
also counts). The model grades only English meanings and free replies. After at most 20
replies the intake must make its proposal.

The proposal covers known grammar (gaps allowed), likely-known words, queue situations,
dialect and voice notes, `[lesson]`, `[schedule]` and `[review]` settings, and a
rationale that cites the probes. It is shown with the exact `course.toml` diff and the
commands it stands for (`state assume --ids/--through/--words`, `queue add`). From there
you can **accept**, **edit** (opens the proposal YAML in `$EDITOR`, then validates it
again), **re-probe** (go back to the conversation with a little more budget), or
**quit**. Nothing is written until you accept. Then it writes `course.toml`, updates the
state (through `[storage]` if the course has it), and saves the transcript, probes,
proposal and edits to `courses/<name>/intake/<timestamp>.json` (also in storage). It
leaves `[schedule] enabled` alone. On AWS the `course.toml` change takes effect at the
next deploy.

Probe audio uses the course's TTS settings (`--provider` overrides them; `pool` picks a
native voice) and plays with `afplay`, `ffplay` or `aplay`. Use `--no-audio` to show the
text instead. While a probe is open, `/replay` plays it again, `/show` shows its text
(this is logged), `/propose` ends the conversation now, and `/quit` exits. A full intake
on `claude-code` with Opus took about 17 model calls and 2 minutes. That was about 89k
input tokens (almost all of it cached) and 7k output tokens, about $0.44 at API prices.
The conversation engine (`corvo.intake.engine`) doesn't do any terminal I/O; the web app
uses it too (below).

**In the app** (`https://heycorvo.com/new`, for accounts that may make courses): the
same intake as a chat on the phone, one request per reply. Listen probes play a short
clip from the voice pool (cached with the lessons' clips); say-it and respond answers are
typed, or spoken with the keyboard's dictation. The proposal is a form: where to start
(a slider over the syllabus, each step explained, Corvo's pick marked), topics, English
help, pace, and flashcards. **Start** makes the course: `course.toml` in storage (the
Lambdas read it from there), a private feed under `feeds/`, the state and transcript, the
account as owner, and the first lesson queued. Limits: one intake at a time per account,
`[accounts] max_courses` courses (default 2), and the account's monthly spending cap
(each step checks it; an intake's cost counts toward the account). Details:
`src/corvo/intake/web.py` and docs/ACCOUNTS.md.

Cost: the first real app intake (9JPCi0tGx4fJ, zh, before prompt caching) took 14 model
calls, 81k input tokens (none cached) and 6k output, about $0.44 of LLM. Since 2026-10-27
the API backend marks the system prompt and tool schema (about 3k tokens) cacheable, so
replies after the first read them from the cache; the estimate is about $0.30, not yet
measured. Each call's usage is in `intakes/<id>/session.json` in storage;
`corvo cloud intakes --show <id>` totals it, including `cache_read_input_tokens`.

```sh
corvo cloud intakes                     # recent ones: who, replies, probes, cost, course
corvo cloud intakes --show <id>         # one conversation and its proposal
corvo cloud delete-course <name> --yes  # a course made in the app, feed and all
corvo cloud retire-course <name> --yes --archive <dir>  # a bundled one (then deploy)
```

`corvo cost` totals the course's `cost.jsonl`: LLM tokens per model (as the API, or
Claude Code, reports them) and characters sent to each TTS provider (cache hits are free).

For running without a local disk (AWS Lambda), set `[storage] url = "s3://<bucket>/<prefix>"`.
Each run then downloads the course's `state.db` and cost log first and uploads them
afterward, uploads each rendered lesson and `out/manifest.json` (the list the feed is
built from), and shares synthesized clips through `tts/` in the bucket. Runs for one
course must not overlap.

### Scheduled lessons on AWS

`infra/` is an AWS CDK app that makes lessons on a schedule, with nothing to run
locally: EventBridge Scheduler (daily, 06:00 Pacific) → dispatcher Lambda → SQS FIFO
queue (one message group per course, so runs for a course never overlap) → worker Lambda
(container image from `infra/Dockerfile`), one lesson per message. The worker plans,
generates with the Anthropic API, validates, renders with Polly, publishes the episode,
rebuilds `feed.xml` from the course manifest, and records the lesson. It all lives in one
bucket, `<slug>-data-<account>-<region>` (`corvo-data-…`): courses under `data/` (private) and feeds
under `feeds/<random prefix>/` (public, not listable).

A course is scheduled when its `course.toml` has `[schedule] enabled = true` (this is
never inherited from `corvo.toml`). Podcast apps don't report listening, so the worker
assumes one lesson heard every `7 / lessons_per_week` days and makes a lesson only while
fewer than `buffer` (default 2) are unheard. A lesson that fails its checks isn't
published: its files go to `data/courses/<course>/review/<id>/attempt-<n>/`, the course
is "held", and an email says it will retry tomorrow (no action needed). The next day's
run makes that lesson again from scratch (same plan, fresh generation; it counts toward
the spending caps). Held on 2 consecutive days, the course pauses until
`corvo --course <course> cloud clear`, with a second email. `corvo cloud status` shows
which (e.g. "es-0026 held once, retrying tomorrow"). Crashes also email
(and retry once, then go to a dead-letter queue).

The image bundles `infra/corvo.cloud.toml` as `corvo.toml` and every
`courses/*/course.toml` (less corvo's local copies of app-made courses, whose first line
is `# corvo: fetched from ...`), so redeploy after editing a course. `courses/` is
gitignored, so the set comes from the checkout you deploy from: the target's
`bundled_courses` in `infra/targets.local.json` lists it, and the CDK app refuses to synth when
the checkout differs. For corvo the list is empty: since 2026-11-07 every course,
alex-es included, is app-made (course.toml in storage), so any checkout (a fresh worktree
too) deploys the same image. Turn a bundled course into an app-made one with
`corvo cloud unbundle-course <name> --yes --archive <dir>` (folds its `settings.json`
into a course.toml in storage, marks the owner item `source: "app"`, moves the local
folder; the rollback is in docs/MULTIUSER.md), or retire it with
`corvo cloud retire-course <name> --yes --archive <dir>` (storage, feed, owner, lists;
moves its local folder); either way take it out of `bundled_courses` and deploy. A
scheduled course's `course.toml` sets `[storage] url = "s3://corvo-data-<account>-<region>/data"`,
`[feed] bucket` and `region`, and `[feed] prefix = "feeds/<random>"`, so local commands
(`--course alex-es state assume ...`, `queue add`, `cloud status`) work on the same data.
A course can keep publishing to a feed outside the stack's bucket (an existing
subscription): set its `[feed] bucket` and `prefix`, and list `"bucket/prefix"` in the
target's `extra_feeds` in `infra/targets.local.json` so the worker may write there (a bucket in
another account also needs `infra/iam/feed-access.sh`). IAM users in the `operators`
context get the bucket, the secret, and Lambda invoke, so day-to-day commands don't need
an admin role (deploying still does).

```sh
uv sync --group infra
infra/iam/setup.sh corvo          # once per account, as its admin (docs/AWS-ACCOUNT.md)
infra/deploy.sh corvo             # cdk deploy with the corvo-deploy profile
AWS_PROFILE=corvo-operator uv run python infra/load_keys.py --target corvo ANTHROPIC_API_KEY ...
AWS_PROFILE=corvo-operator uv run corvo --course learner-es cloud status    # feed URL, unheard lessons, last run
aws lambda invoke --function-name <DispatcherName output> \
  --payload '{"course": "learner-es", "force": true}' --cli-binary-format raw-in-base64-out /dev/stdout
```

The account, region, stack name and everything named after them come from
`infra/targets.local.json`, which is gitignored (account ids, profile names and the alert
and admin addresses stay out of this public repo): copy
[`infra/targets.example.json`](infra/targets.example.json) there and fill it in, or point
`CORVO_TARGETS_FILE` at your copy. [docs/AWS-ACCOUNT.md](docs/AWS-ACCOUNT.md) covers the accounts,
profiles, the move to the corvo-prod member account, and the monthly budget.

`corvo --course NAME cloud run [--force]` does one worker run from your machine with
your own `[llm]` backend, and `corvo cost` totals what the course has used.

Lessons you make locally stay local. `corvo sync` pulls decks and PDFs of lessons made
elsewhere from `[storage]`, then pushes them to Anki and the reMarkable
(`--no-anki` / `--no-remarkable` to skip one).

#### The lesson page and "heard" pacing

Each course has a private page, `<WebUrl>/c/<course>#t=<token>`, served by the stack's
`Web` Lambda (a function URL). It lists published lessons, newest first, with the PDF and
a **Listened** toggle, and plays lessons in the app (a ▶ on each row and a player bar with
lock-screen controls, resume across devices, speed and offline copies of the next two;
once 80% of a lesson has been played it's marked Listened by itself, with Undo: see
[docs/PLAYER.md](docs/PLAYER.md), including what iOS allows a home-screen app compared
with a podcast app). Podcast apps still work too. Open it in Safari and use
Share → Add to Home Screen: it installs as the "Corvo" app, and the token stays in the
link, so there's no login. The token lives in storage (`data/courses/<course>/web/token`),
never in git.

The page is built to open instantly from the home screen. A service worker
(`data/web/sw.js`) keeps the app shell, the last episode list and flashcard deck are drawn
from the phone's storage at once and then checked with the server (ETag / 304), and the
server reads one small course index (`data/courses/<course>/web/index.json`: the lessons
and their Listened marks), rewritten whenever a lesson is published or a mark changes.
`corvo cloud index` rebuilds it by hand if it ever drifts. Each deploy changes the
service worker's version, so phones pick up a new shell on their next visit.

Flashcard review works offline once the page has been opened online: grades queue on the
phone and sync later (each grade is queued, and sent, at once; the phone also keeps the
ones the server has confirmed for two days and re-applies them to any deck fetched before
they landed, so stopping a session partway can't bring answered cards back as due), and
the clips of the next ~30 cards (due first, then new) are kept
in the browser's Cache API. Reading the clips needs CORS on the feed's bucket; the stack
sets it on its own bucket, and a feed in another bucket (`extra_feeds`) needs it once:
`aws s3api put-bucket-cors --bucket <bucket> --cors-configuration file://infra/iam/feed-cors.json`.

**Retire this word / sentence** (under a flashcard, or X) stops a word or sentence the
learner doesn't need to practise (too easy) from coming up: both its cards leave review,
keeping their schedule, and lesson planning treats it as known. Undo takes it back, and
**Retired from review (N)** under the Review button lists them with Bring back. It's a
retire line in the append-only review log (`reviews.py`); `corvo cloud reviews` counts them.
A card rated Easy three times running, or remembered for over a year (FSRS stability ≥
365 days), offers it outright once its answer is up: **Retire this? You know it**. It's
only ever an offer; nothing is retired without the tap.

**Scheduling fitted to the learner.** Once a course has 200 reviews of cards on a later day
than their previous review, the daily dispatcher fits the FSRS parameters to its review log
with the FSRS team's optimizer (`fsrs-rs-python`, as Anki does; `fsrs_fit.py`) and refits
weekly. The fit is used only if it predicts the log better than the defaults (and than the
parameters in use); it's stored in `courses/<c>/reviews/fsrs.json`, and the server's replay
and the page's ts-fsrs both schedule with it. `[review] fit_parameters = false` keeps the
FSRS-6 defaults. `corvo --course <c> cloud fsrs` shows the fit, `--fit` refits now, and
`--effect` compares intervals and a 30-day simulated review load, defaults vs fitted, by
focus and with or without the cap (read-only). **`[review] max_interval_days`** (default
180) caps every gap between reviews, fitted or not: a fit from a few weeks of reviews
predicts gaps of a year or more, which it can't yet back up. Raise it once the log is a
few months long. (Where Hard < Good < Easy must stay a day apart, as in ts-fsrs and Anki,
a gap can run up to 2 days past it.)

**Focus** (`[review] focus`, ⚙︎ settings "New cards favour"): `"speaking"` (alex-es)
puts each lesson's say-the-sentence cards first, then its give-the-word cards, and keeps
at most a quarter of the day's new cards for recognition/listening cards while production
ones are waiting; recognition/listening cards graduate after one Good (a single 10-minute
step) and aim for 85% recall instead of 90% (longer intervals). `"even"` (the default) is
the old order: each lesson's recognition cards, then its production cards.

**Listen in your podcast app** (at the top of a course page, for whoever can open the page)
shows the course's private feed URL with a Copy button and one-tap links for Apple
Podcasts, Overcast, and Pocket Casts; any other app takes the URL through its "Add by URL" /
"Follow a Show by URL".

```sh
uv run corvo --course alex-es cloud link            # print the link (made on first use)
uv run corvo --course alex-es cloud link --rotate   # new token; the old link stops working
uv run corvo --course alex-es cloud heard --through es-0010   # mark lessons by hand
```

With `[schedule] pacing = "heard"` in `course.toml`, a lesson counts as unheard until
it's marked Listened, instead of the `lessons_per_week` estimate, and each Listened mark
queues a run, so the buffer refills within minutes. The daily schedule still runs as a
backstop. Marks are kept in `data/courses/<course>/listened.json`, and every toggle is
logged under `events/`.

#### Email sign-in

The page also has an email sign-in, so one home-screen app covers all of someone's
courses. Open `<WebUrl>/` (no course, no token) and enter your email: one message from
`login@heycorvo.com` holds a link (signs in whichever browser opens it) and a 6-digit
code (for the home-screen app). Sessions roll for 30 days. Accounts are invite-only and
live in DynamoDB; course links keep working alongside.

```sh
uv run corvo invite create --email learner@example.com --note Sam   # → heycorvo.com/join/<code>
uv run corvo accounts list
uv run corvo accounts add admin@example.com --course alex-es    # or remove / signout
```

Run these as `AWS_PROFILE=corvo-operator`. The full runbook (sign-in, invites, SES,
rate limits, spending caps) is [docs/ACCOUNTS.md](docs/ACCOUNTS.md).

#### When a voice service runs out of credits

In pool mode, a provider that refuses a request for lack of credits (ElevenLabs
`quota_exceeded`, Azure 429 that persists after retries, or Azure's "out of call volume
quota") is dropped for that lesson, and the lesson is recast from the other voices (the
narrator is still the first available of `tts.narrators`). The lesson ships; its
`meta.json` gets a `recast` entry with what was dropped and the voices it would have had,
and the course status records `voices_dropped`. One alert goes out per provider per
outage ("ElevenLabs out of credits; lessons continuing without it"), and one more when a
later lesson gets audio from it again. The outage state is shared by all courses, in
`data/providers.json`. Other TTS errors, and Anthropic errors, still fail the run.

A provider that rejects its key or subscription (Azure or ElevenLabs 401/403, Polly
refusing the AWS credentials) is handled the same way but recorded as **down**: each
scheduled run first checks every pool provider's key with a free request (Azure
`issueToken`, ElevenLabs `/v1/user`, Polly `DescribeVoices`) and leaves a down one out
of the cast, `meta.json`'s `recast` lists it under `auth_failed`, `cloud status` shows
"Azure: down since <time>: Azure TTS 401 ...", and the alert ("Azure TTS rejected the
key (401); lessons are using ElevenLabs/Polly until it's fixed") repeats at most once a
day per provider. A passing check brings it back (with a "working again" note). If the
down provider leaves the course's language without a narrator or a voice of either
gender, the run fails before any LLM call.

#### Turning a voice service off

`[tts] disabled_providers = ["azure"]` (in `infra/corvo.cloud.toml`, or a course's
`course.toml`) turns a provider off on purpose: its voices are left out of casting and the
narrator list from the start, the English-homograph clips use the speakers' own voices,
the start-of-run key check skips it (no calls, no alerts), `cloud status` shows "Azure:
disabled (config)" and the ⚙︎ settings page shows its voices greyed out as "turned off".
The deployed config keeps it empty (every provider on; a rejected key is handled as
"down", below); see [docs/VOICES.md](docs/VOICES.md) for how to turn one off and on, and
which languages Azure's absence leaves without voices. A dialog with two speakers of a
gender the pool has only one voice for reuses it for the second, pitch-shifted.

An accepted lesson whose render or publishing fails is kept under
`courses/<course>/pending/<id>/` (spec, script, report, and the plan hash). The next run
for the same plan re-renders it without calling the LLM (no `llm` lines in the cost log);
a changed plan discards it. This is separate from held lessons, which failed their
checks.

The daily dispatcher also checks ElevenLabs' remaining characters
(`GET /v1/user/subscription`) and alerts once when less than `tts.elevenlabs_low_credits`
(default 0.2) of the quota is left; it alerts again only after the balance recovers and
drops again. The check needs the key's **User: Read** (`user_read`) permission. Without
it, the check is skipped and `cloud status` says so. `corvo --course NAME cloud status`
shows each provider's health, the credits left, and the last quota alert.

### Chinese (Mandarin, simplified)

Languages are packs: data in `src/corvo/data/langs/` (`es.json`, `zh.json`; storage can
override them or add new ones, see docs/FEEDBACK-AND-LANGUAGES.md § L1) plus code hooks in
`src/corvo/langs/` (jieba, pinyin), chosen by a course's
`lang`. A Chinese course works like a Spanish one, with these differences:

- Lines are split into words with jieba (punctuation stays on the word before it), so
  build-up fragments are joined without spaces, and a fragment never starts right after
  a word that leans on the next one (不, 很, 一, 这, measure words, prepositions).
- Every dialog line and new word has `pinyin`. The PDF (bundled Noto Sans SC) prints it
  above each character; where the generator's pinyin doesn't line up with the
  characters, pypinyin fills in and validation warns (`pinyin_mismatch`).
- Measure-word drills replace noun-gender drills: each cue is a bare noun and the learner
  supplies its measure word (我要一杯咖啡 + 书 -> 我要一本书).
- One syllable per character; the final listen aims at 4.7 syllables/s (native is about
  5.2). `course add --lang zh` writes that into `course.toml`, since `corvo.toml`'s
  value is usually Spanish's.
- The pool adds Azure zh-CN neural voices: female Xiaoxiao, Xiaochen, Xiaohan, Xiaomeng,
  Xiaorui; male Yunxi, Yunjian, Yunyang. (Not Xiaoyi, which was hard to follow, nor Polly
  Zhiyu; `--provider polly` still uses Zhiyu, neural since it has no generative engine.) Speaker names
  in English narration are pinyin, read by the English narrator. espeak-ng (`cmn`) works
  offline for testing.
- The syllabus (`data/syllabus/zh.yaml`) follows HSK 3.0 grammar, levels 1-4, and each
  point has its HSK `band`. Place a learner by band; planned lessons then assume that
  vocabulary:

```sh
uv run corvo course add friend-zh --lang zh
uv run corvo --course friend-zh state assume --through HSK2   # ~1 year of college Mandarin
uv run corvo --course friend-zh plan
```

### Publishing to your podcast app

`corvo publish` builds the podcast site (feed, MP3s, PDFs, decks) and uploads
it to an S3 bucket, sending only files that changed and the feed last.

1. Pick a private prefix: `python -c "import secrets; print(secrets.token_urlsafe(16))"`.
2. Create a bucket used only for this (e.g. `comenius-<you>`). Under Permissions, turn
   off "Block public access", then add a bucket policy that makes only the prefix readable:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Effect": "Allow",
       "Principal": "*",
       "Action": "s3:GetObject",
       "Resource": "arn:aws:s3:::comenius-<you>/<random prefix>/*"
     }]
   }
   ```

3. Configure `corvo.toml`:

   ```toml
   [feed]
   bucket = "comenius-<you>"
   prefix = "<random prefix>"
   ```

   The public URL is built from these as
   `https://<bucket>.s3.<region>.amazonaws.com/<prefix>`, with the region looked up from
   the bucket (or set `region` to skip the lookup).

4. `uv sync --extra aws`, then `uv run corvo publish` with your usual AWS credentials
   (`AWS_PROFILE` or access keys; the IAM user needs `s3:PutObject`, `s3:ListBucket`, and
   `s3:GetBucketLocation` on the bucket). Subscribe to the printed feed URL in your podcast app (Overcast and
   Pocket Casts accept a URL; in Apple Podcasts use "Follow a Show by URL").

Anyone with the URL can download the lessons, so keep the prefix private. To keep the
bucket fully private instead, put CloudFront in front of it with origin access control
and use the CloudFront domain as `base_url`.

S3-compatible stores work too. For Cloudflare R2, set `endpoint_url =
"https://<account-id>.r2.cloudflarestorage.com"`, turn on the bucket's public `r2.dev`
subdomain, and use `https://pub-<id>.r2.dev/<random prefix>` as `base_url`.

### Getting the cards into Anki

Each lesson's deck goes into one `Comenius::Spanish` deck, and card IDs are stable, so
importing a lesson again updates its cards instead of duplicating them. You can open
`out/<lesson>/lesson.apkg` by hand, or tap the "Anki deck" link in the episode notes.
With Anki desktop open and the [AnkiConnect](https://ankiweb.net/shared/info/2055492159)
add-on installed:

```sh
uv run corvo anki push            # import every rendered lesson, then sync to AnkiWeb
uv run corvo anki push --no-sync  # skip the AnkiWeb sync
```

### Getting the PDFs onto a reMarkable

Install [rmapi](https://github.com/ddvk/rmapi), an unofficial reMarkable cloud client,
and run `rmapi` once to sign in (it asks for a code from my.remarkable.com). Then:

```sh
uv run corvo remarkable push   # upload lesson PDFs not already in /Comenius
uv run corvo next --count 3 --provider pool --publish --anki --remarkable
```

The tablet downloads them the next time it syncs. rmapi uses reMarkable's private cloud
API, so a reMarkable update can break it until rmapi catches up.

Other commands:

```sh
uv run corvo timeline fixtures/lessons/es-0001.json --full   # preview pacing, no TTS
uv run corvo validate lessons/es-0002.json --spec examples/specs/es-0002.yaml
uv run corvo feed                                          # build the podcast site locally only
uv run corvo schema script                                 # JSON Schema for lesson scripts
uv run corvo syllabus --level A1 --full                    # grammar syllabus
uv run corvo syllabus --known es.a1.greetings,es.a1.present_ar  # what to teach next
```

## Configuration

Copy `corvo.example.toml` to `corvo.toml`. The main pacing knob is
`lesson.pause_multiplier` (raise it for running). Synthesized clips are cached
in `.cache/tts/` by content hash, so re-rendering after a pacing change is fast
and free.

## Development

```sh
uv run pytest           # includes an end-to-end espeak render if espeak-ng is installed
uv run ruff check src tests && uv run ruff format src tests
UPDATE_GOLDEN=1 uv run pytest tests/test_sequence.py   # accept sequencer changes
```

Named for Odin's ravens (Portuguese and Italian *corvo*, "raven"), Huginn and
Muninn, thought and memory, who fly out each day and come back with what they
heard. Its first name was Comenius, for Jan Amos Comenius (1592–1670), author of
*Janua Linguarum* and often called the father of modern education.

### Renamed from Comenius

The command is `corvo`; `comenius` still works as an alias, and so do
`import comenius` (an alias package for `corvo`), a `comenius.toml` or
`comenius.local.toml` (read when there's no `corvo.toml`, with a one-line notice:
`mv comenius.toml corvo.toml`) and `COMENIUS_COURSE` (after `CORVO_COURSE`).

AWS names are Corvo's in the corvo-prod account (stack `Corvo`, `corvo-data-…` bucket,
`corvo/api-keys`, `Corvo*` policies, `corvo.aws_lambda.*` handlers, `CORVO_*` variables).
The original account's stack keeps the old ones until it is torn down
(docs/AWS-ACCOUNT.md): the CDK stack
`Comenius`, its buckets, roles, policies, `comenius/api-keys` secret, user pool,
bootstrap qualifier, Lambda handlers (`comenius.aws_lambda.*`) and `COMENIUS_*`
environment variables. Stored names keep the old name everywhere, since changing them
would break subscriptions or duplicate data: episode GUIDs (`comenius-<course>-…`); Anki note types,
deck and note GUIDs (`Comenius Vocab`, `Comenius::Spanish`); the reMarkable
`/Comenius` folder; the default state and Kokoro paths under
`~/.local/share/comenius` and `~/.cache/comenius`; and the lesson page's
browser storage keys.
