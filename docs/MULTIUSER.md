# Comenius — Multi-user plan

*Drafted 2026-10-22. Companion to [ROADMAP.md](ROADMAP.md) (this expands item 4.3 and
pulls 4.1, 4.2, 2, 6 and 8 forward for concrete learners).*

## Targets

| Course | Learner | Notes |
|---|---|---|
| `learner-es` | A beginner learner on iPhone, Spanish | Zero setup. Lessons generated on a schedule. No Anki. |
| `alex-es` | Alex | Current personal loop; keeps Anki and reMarkable delivery. |
| `alex-zh` | Alex | Mandarin, simplified. |
| `friend-zh` | Friend, ~1 year of college Mandarin | Simplified. A learner on Alex's hosting, not self-hosted. |

Scheduled jobs run on AWS (Lambda), not a laptop.

### alex-es left the image (2026-11-07)

alex-es was the last course bundled in the Lambda image (`courses/alex-es/course.toml`,
with the app's settings in `settings.json` laid over it). It is now app-made like every
other course: `corvo cloud unbundle-course alex-es --yes --archive
~/code/comenius-archive/alex-es-pre-migration` wrote `data/courses/alex-es/course.toml`
(the bundled file with `settings.json` folded in, comments kept), set the
`COURSE#alex-es` owner item to `source: "app"` (owner unchanged), and moved the local
folder to the archive; `infra/targets.local.json` corvo `bundled_courses` is `[]`. The feed
(prefix, GUIDs `comenius-es-NNNN`, the old mirror, retired 2026-12-19), the state and the schedule stay as
they were. Settings saves now go into course.toml; `settings.json` is no longer read. As
an app-made course its owner can now delete it from its settings page (two taps).
The archive also keeps copies of the storage prefix and both feed.xml files from before.

**Rollback** (if alex-es misbehaves after the deploy):

1. `aws s3 cp s3://corvo-data-<corvo-prod-id>-us-east-2/data/courses/alex-es/course.toml
   courses/alex-es/course.toml` (storage's copy, which has any settings saved since; the
   archived `local/course.toml` plus `storage/.../settings.json` is the pre-move state),
   or restore the whole archived `local/` folder as `courses/alex-es/` and then copy
   storage's course.toml over it.
2. `infra/targets.local.json` corvo `bundled_courses: ["alex-es"]`.
3. Drop the owner item's `source` (`Accounts.set_owner("alex-es", "admin@example.com")`
   rewrites it without one), so the dispatcher stops listing it as app-made and the app
   won't offer Delete.
4. `infra/deploy.sh corvo` from that checkout. The image's copy wins over storage's, and
   app saves go to `settings.json` again.

## Design decisions

### The unit is a course (learner × language)

Today `LearnerState.next_seq()` counts lessons across all languages, and review intervals
(`due_seq`) are measured in that shared counter, so a learner doing two languages would have
one language's lessons advance the other's reviews. Each course gets its own state database,
feed, settings, lesson-ID sequence, and output directories. A learner groups courses and
holds shared integrations (reMarkable sign-in).

### Shared vs per-course

| Resource | Today | Multi-user |
|---|---|---|
| Learner state | One SQLite file at `[state] path` | One `state.db` per course |
| `specs/`, `lessons/` | Hardcoded `Path("specs")`, `Path("lessons")` in `cli.py` (131, 339, 386–387) | Per-course config keys under the course root |
| `out_dir`, `site_dir` | Config, cwd-relative | Per course (S3 prefix in production) |
| Pacing, narration flags | `corvo.toml` | Per course (beginner course: `line_translations`, `guideposts`, `introduce_new_words` on, higher `pause_multiplier`) |
| API keys, TTS pool, LLM backend | `corvo.toml` / env | Shared, from Secrets Manager in production |
| TTS cache | `.cache/tts`, content-hashed | Shared as is (S3 in production) |
| LLM cache | `.cache/llm`, keyed by spec hash | Shared; rarely hits across courses |
| Feed | One bucket/prefix, GUID `comenius-<id>` | Shared bucket, private prefix per course; course in the GUID |
| Anki | AnkiConnect on a local desktop | Alex only, via a local `corvo sync`; others use the web app |
| reMarkable | rmapi's single sign-in | Alex only, local |

### Pacing: don't outrun the learner

`corvo next` records a lesson as done when it's generated. That is fine when run by
hand; on a schedule it makes lessons and their review sections run ahead of what the learner
has heard. Podcast apps don't report playback.

- **Start:** fixed cadence (e.g. 3/week), generate only when fewer than 2 unheard lessons are
  waiting, and record lessons as done when generated.
- **Then:** record a lesson as done only when the learner taps **Done** in the web app; a
  Done also triggers generation of the next lesson.

### iPhone delivery

- **Audio stays in Apple Podcasts** (set up once with "Follow a Show by URL"). Home-screen
  web apps (PWAs) on iOS are unreliable at playing audio in the background with the screen
  locked, which rules them out for driving.
- **A home-screen web app** (link with a private token, "Add to Home Screen", no login):
  lesson list, PDFs, Done / Too hard / Too fast, and audio flashcards with simple spaced
  review (Again / Good / Easy). Web push (iOS 16.4+) for "next lesson ready".
- **Progress is stored server-side**, not in the phone's local storage, so iOS eviction
  can't lose it and the scheduler can read it. This replaces Anki for every learner and
  provides the review signal (roadmap 2) and feedback channel (roadmap 8).

### Lambda constraints

- **LLM backend is the Anthropic API.** `claude-code` needs a signed-in CLI and a personal
  subscription; it can't run in Lambda and shouldn't serve other people. API key in Secrets
  Manager; cost logged per course.
- **Cloud TTS only** (Polly, Azure, optionally ElevenLabs). Kokoro and espeak stay local.
- **One lesson per invocation.** es-0011 took ~1 min to generate (1 attempt) and ~1.5 min to
  render (spec/script/mp3 mtimes); 3 attempts still fit well under Lambda's 15 min limit.
- **Container image** for ffmpeg (imageio-ffmpeg), typst, jieba, and fonts (Noto Sans SC).
- **No local persistence**, so everything lives in S3:
  - TTS cache: S3 lookups by the existing content hash (160 MB today, shared).
  - `state.db`: download at start, upload at end. An SQS FIFO queue with
    `MessageGroupId = course` guarantees one run per course at a time, so `state.py` stays
    as is.
  - Rendered lessons go straight to S3; the feed is rebuilt from a per-course lesson
    manifest instead of scanning `out/*/meta.json`.
- **Anki and reMarkable stay local** for Alex: `corvo sync` pulls decks and PDFs from S3
  and pushes them.

```
EventBridge Scheduler (daily backstop)          Web app (S3 + CloudFront)
        │                                        │  Done / Too hard / grades
        ▼                                        ▼
 dispatcher Lambda ◄──── "Done" event ──── API Gateway + events Lambda ──► DynamoDB (events)
   for each course: waiting lessons < 2?
        │ yes
        ▼
 SQS FIFO (group = course) ──► worker Lambda (container image)
   1. load state.db from S3, fold in DynamoDB events
   2. plan → generate (API) → validate → render (TTS cache in S3)
   3. upload mp3/pdf/apkg, rebuild feed.xml, save state.db
   failure → "held" (email; retried from scratch the next day);
             held 2 days in a row → "needs review" (paused) + SNS email alert
```

Infrastructure as AWS CDK (Python) in this repo; the Lambda handler calls the same
functions as the CLI.

## Chinese (Mandarin, simplified, ~HSK 2–3 start)

Spanish and space-separated text are assumed in several places:

| Where | Spanish-only today | Chinese needs |
|---|---|---|
| `sequence.py` build-up, `validate.py` word counts, `anki.py` sentence matching | `text.split()` | A tokenizer (jieba); fragments joined without spaces |
| `speechrate.py` | Spanish syllable rules, 7.8 syl/s target | One syllable per character, ~5.2 syl/s |
| `schema.py` | `LANG_NAMES` has no `zh`; drill modes simple/gender/progressive | Pinyin field on lines and words; measure-word drills instead of gender; tone drills later |
| `generate.py` prompts, `validate.py` function-word allowlist | Spanish | Per-language prompt fragments and allowlists |
| `config.py` default pool | Spanish voices only | Azure zh-CN neural voices (female Xiaoxiao, Xiaochen, Xiaohan, Xiaomeng, Xiaorui; male Yunxi, Yunjian, Yunyang) |
| `pdf.py` | Typst default fonts (no CJK) | Bundled Noto Sans SC, pinyin as ruby above characters |
| Syllabus | `es.yaml` | `zh.yaml` from HSK 3.0 grammar, levels 1–4; placement via `state assume` |

Approach: move these into a per-language module chosen by `lang`, with Spanish first, and
show the golden tests unchanged. Then add `zh`. `topics.yaml` is already language-neutral.

## Phases

| Phase | Work | Outcome | Size |
|---|---|---|---|
| **1. Courses + storage refactor** | Course unit with its own sequence · config keys for hardcoded paths · storage interface (local / S3) for state, TTS cache, lesson outputs · feed from a lesson manifest · cost log per course | CLI unchanged for current use; code ready for Lambda and multiple courses | ~1 weekend |
| **2. First learner live on AWS** | CDK stack: scheduler, SQS FIFO, container-image worker, API backend · `learner-es` settings · secrets · alerts · feed on the learner's iPhone · fixed cadence, buffer of 2 | Lessons arrive on a schedule; nothing for her to do | 1–2 weekends |
| **3. Learner web app** | Home-screen web app: lessons, PDFs, Done/feedback, audio flashcards · events API + DynamoDB · worker folds events into state · Done triggers the next lesson · optional web push | Pacing and review follow what she actually does; no Anki | 1–2 weekends |
| **3′. Chinese** (after 1, parallel with 2–3) | Language-layer refactor (Spanish golden tests unchanged) · `zh` syllabus, tokenizer, pinyin, voices, font, measure-word drills · `alex-zh`, `friend-zh` | Chinese lessons for Alex and friend | 2–3 weekends |
| **Local delivery** (with 2) | `corvo sync`: pull from S3, push to Anki and reMarkable | Alex's current setup keeps working | ½ weekend |
| **Later** | Multi-tenant hosting (Postgres, accounts) only if more people want it | | |

## Cost per lesson

Measured on es-0011 (prompt sizes from the code, output from the lesson JSON), priced at
`claude-sonnet-5-5` ($2 / $10 per million tokens in / out):

| | Input tokens | Output tokens | Cost |
|---|---|---|---|
| Typical (1 attempt + review) | ~6.3k | ~3k | ~$0.04–0.05 |
| Worst case (3 attempts + reviews) | ~28k | ~9k | ~$0.15 |

The known-words list grows the spec by ~3k tokens per 1,000 words (<1¢). TTS is likely the
larger cost: ~3–5k unique characters per lesson, roughly 8–15¢ at Azure neural / Polly
generative rates (verify current prices). All in, ~10–20¢ per lesson; four courses at
3 lessons/week is a few dollars a month. Phase 1's cost log replaces these estimates.
