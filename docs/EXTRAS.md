# Extra listening

Extras are drill-free stories and dialogs made from words the learner already knows. They
sit beside the lessons: the lessons teach and drill, and pacing limits how many arrive.
Extras add listening (comprehensible input) without holding anything up. The code is in
`src/corvo/extras.py`. The card was t_2c20786e.

## What an extra is

There are two formats, used in alternation (a story first):

- **story**: a short story or monologue. A target-language narrator (speaker `N`)
  frames it and moves it along, and one character speaks in their own words.
- **dialog**: a longer conversation than a lesson's (40–56 lines), with no build-up
  and no drills.

Each extra lasts about 3–5 minutes. The episode opens with the English narrator reading
"Extra listening. <title>." and the setting. The narrator then glosses each new word
once ("The word for 'star' is" + *estrella*, in a native voice). The text then plays
straight through at the voices' own speed. There are no learner pauses, no
"Listen again" and no flashcards. A slower second pass isn't built; one pass is the
default the card asked for.

Ids follow the regular lesson they come after: `es-0028-x1` is the first extra after
`es-0028`. In the feed an extra is a bonus episode (`<itunes:episodeType>bonus`) titled
"Extra: <title>". It has no episode number, so the lessons keep theirs. Its GUID is
`<guid_prefix>-es-0028-x1` and stays stable. On the page and in the in-app player it is
listed as "Extra: <title>". It is never "Next up", it has no "Make a new version", and
its 👍/👎 and 💬 work as for a lesson. Liked extras are never used as lesson exemplars.

## What goes into one

`plan_extra` builds the request from the course's state, the same state the lessons
use:

- **Words**: the known-word list, plus "about 95% known". At most `[extras] new_words`
  (3) new words, which go in `new_words` with a gloss. A deterministic coverage check
  (`coverage`) sends the text back when under 85% of the running words are known
  forms. Known forms are a known word, a regular form of one, a form heard in a lesson
  line, a function word, a name or a glossed word. Between 85% and 92% it warns. The
  check is token-level, so irregular verb forms count as unknown and the real share
  is higher.
- **Review**: the due words and lesson lines (`state.due`), the grammar points the
  recycling schedule has due, and the latest lesson's points. The text uses them where
  they fit and tags the lines.
- **Continuity**: the last two lessons' titles, settings, speakers and lines. The
  model is told to continue their scenes and characters with a plot of its own, and
  not to repeat earlier extras (their titles are listed).
- **Rules**: the dialog calibration rules (`COHERENCE_RULE`, docs/DIALOG-CALIBRATION.md)
  and the language's English-only and names rules. Stories have extra rules: the
  narrator only frames, uses one tense, never answers the character, frames other
  people's words, and sets up whatever the ending needs.

The pipeline matches the lessons': generate → deterministic checks (`validate_extra`:
`validate_script`'s drill-free checks, length, words per line, speakers and voice roles,
the narrator's share of a story, the new-word budget, coverage, grammar density) → the
native-speaker reviewer (`COHERENCE_REVIEW`, the level, plus story checks) → fix. A fix
asks for changes only (`submit_changes`: replace, insert or delete numbered lines) and
not a new text, so lines that were fine stay as they were. The follow-up review checks
the flagged problems and the changed lines, not the whole text again. There are at most
`[extras] max_attempts` (4) tries. Detail that is merely atypical (a price, a time) is
minor for an extra: it is heard once and never drilled.

## When they're made

- **The button.** "Make an extra (about $X)" sits on the course page, above the
  list. It is shown to the course's owner or the admin, and the first tap arms it.
  It calls `POST /courses/<c>/extra`, which allows at most `[extras] daily_on_demand`
  (3) presses per course per UTC day; more get a 429. A capped course gets a 402. The
  press queues `{"course", "extra": "on_demand"}` on the lessons' FIFO queue, in the
  course's message group, so it runs after (never during) the course's other runs.
  `GET .../lessons` returns the button's state (`extras`: presses left, the estimate,
  and the last run's status), and the page checks again every 30 s while one is being
  made.
- **Per lesson.** With `[extras] per_lesson = 1 | 2` (the ⚙︎ page has "Extra listening:
  Off / 1 per lesson / 2 per lesson", default off), each new lesson the worker publishes
  queues that many `{"extra": "per_lesson", "of": <lesson>, "slot": k}` messages. A
  repeated message for a slot that's already filled does nothing.

## What they never do

- **Pacing.** `cloud.due` leaves extras out, under both heard and time pacing.
  `published_ids` leaves them out unless asked for, so flashcards, stats and
  replacements leave them out too. An extra has its own Listened mark in
  `listened.json`, set by the in-app player at 80% as for a lesson, and that mark
  queues no run.
- **Holding the course.** A failed extra (checks or reviewer, after every attempt)
  publishes nothing. Its files go to `review/<id>/attempt-n/` and Alex gets one alert.
  `status.json` is untouched, so a held or paused lesson stays as it was. The run never
  re-raises, so SQS never retries it and spends again. The button's state lives in
  `courses/<c>/extras/status.json`, and presses are counted in
  `courses/<c>/extras/requests.json`.

## Known-word state: logged, not counted (why)

`state.record_extra` records the extra (in table `extras`) and what it used, in
`extra_exposures`, which is kept apart from the lessons' `exposures`. It logs each known
word and lesson line heard again and each grammar point used (role `used`), and each
glossed word (role `new`). It changes no schedule. This follows the rules the lessons
already have:

- Hearing a known item again in new material is a `used` exposure, and in a lesson that
  never advances its stage. Only being prompted for it in a lesson's review does
  (`record_lesson`).
- A lesson word becomes known because the lesson teaches it, with build-up, drills and
  a flashcard. An extra glosses a word once and doesn't teach it, so the word stays
  new. A later extra may gloss it again, and a lesson may still teach it.
- Extras are optional. Nothing in the schedule should depend on whether one was
  heard.

## Spend

Model calls and voice characters are logged as kind `extra` in the course's
`cost.jsonl` and priced like lessons (`spend.entry_usd`). They count toward the account
and total caps. A run checks the caps before the model and again before the voices,
like a lesson run. `cloud status` shows "Extras: N per lesson; M published (k marked
Listened), $x each on average; presses left today" and the last run. The spend line and
`corvo spend` show `extras $x`. The button's estimate is the course's average over its
last 10 extras, or `[extras] estimate_usd` until there are any.

Two cost levers exist, both off by default:

- `[extras] providers = ["polly"]` casts extras only from those voice services.
- `[extras] model = "claude-sonnet-5-5"` sets the model for the text and its review.

### Measured (2026-12-01, alex-es after es-0028, a copy of the live state)

The texts were generated on Max (`claude -p`) and the voices rendered with the deployed
pool (Azure was down, so ElevenLabs and Polly were used). The text figures are what
`APIBackend` would pay: exact token counts from `count_tokens` for every call as it
would be sent (no thinking), at list prices, with the system prompt and tool cached
after each kind's first call (`scratch/extras/api_cost.py`).

| sample | length | attempts | text | voices | total |
|---|---|---|---|---|---|
| story, Opus 5.5 + the pool (default) | 2.9 min, 30 lines | 3 | $0.35 | $0.35 (1,145 ElevenLabs credits, 181 Polly chars) | **$0.70** |
| dialog, Opus 5.5 + the pool (default) | 3.3 min, 46 lines | 2 | $0.31 | $0.43 (1,394 ElevenLabs, 277 Polly) | **$0.74** |
| story, Sonnet 5.5 + Polly only | 3.0 min, 30 lines | 3 | $0.16 | $0.06 | **$0.22** |

Where the money goes:

- **Text.** The first text costs ≈ $0.12–0.14. Each review costs $0.03–0.06, and each fix
  (changes only) $0.03–0.07. The first fix version re-sent the whole text and cost
  about twice as much. It also usually brought new problems, and the reviewer, which
  re-read everything each time, failed 2 of the first 4 samples after 4 attempts. A
  follow-up review now checks only the flagged problems and the changed lines.
- **Voices.** ElevenLabs characters within the subscription's monthly quota are priced
  at $0 (prepaid; docs/ACCOUNTS.md, "ElevenLabs: prepaid quota is $0 marginal"), and
  only characters past it at the overage rate ($0.30 per 1,000 credits). An extra
  uses about 1,100–1,650 ElevenLabs credits, so within the quota an extra costs about
  **$0.33–0.36** (text plus a cent of Polly); past it, about $0.70. Polly generative is
  $0.03 per 1,000 characters. The table above prices ElevenLabs in full, as measured
  before the quota rule.

The defaults (the course's model and pool) cost about $0.70 per extra priced in full,
well over the card's $0.10–0.25 target, and about $0.35 with ElevenLabs inside its
prepaid quota. Sonnet text with Polly voices comes in at about $0.22, but the text is
plainer: the narrator says "Rosa dice: …" every other line. Alex chose the defaults for
alex-es (2026-11-30), at 1 per lesson. `estimate_usd` is 0.35, the default setup with
ElevenLabs inside the quota.
