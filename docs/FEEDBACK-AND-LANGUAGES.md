# In-app feedback and self-serve languages

Design agreed with Alex on 2026-10-28. Build order: feedback (F1) → language packs (L1) →
pack generation and in-app requests (L2). Cards: see the end.

## F1. Feedback

### Capture (learner)
- 💬 on each lesson row and the lesson page; "Send feedback" in the ⋯ menu for general feedback.
- Fields: free text (keyboard 🎤 works), optional chip (*language*, *voices*, *too hard / too easy*,
  *content*, *feature request*, *bug*, *other*), optional position in the lesson ("at about 4:30",
  prefilled from the in-app player when it's open).
- The form says plainly that Alex reads feedback.

### Stored item (Accounts DynamoDB table, new item type `FEEDBACK#<id>`)
- user email, course, lesson (optional), created_at, chip, text, app version, device/user agent
- **resolved segment** when a position is given: from the lesson's `timeline.json`, the segment
  index, text, voice role, provider:voice and rate at that time
- snapshot of the course's settings at the time
- triage result and decision history (below); never deleted

### Triage (cloud, automatic)
A Lambda (on new item, or every few minutes) has the model classify each item into proposals:

| Kind | Example | Proposal | Applied by |
|---|---|---|---|
| `settings` | "too fast", "less English" | diff to **this learner's course** settings | **automatically**, whitelist only |
| `voice` | "can't understand her" | drop the voice for this course (settings, auto) or from the pool (Alex) | auto / Alex |
| `content` | "mapa again", "sounded English" | prompt / syllabus / rule change + evidence | Alex → Kanban card |
| `bug` | "Play didn't work" | bug report with device, page, logs | Alex → card |
| `feature` | "can I get cards for verbs?" | feature request summary | Alex → card |
| `none` | thanks, unclear | acknowledge | — |

**Auto-apply whitelist** (enforced in code, not the prompt): the per-course learner settings the
settings page already exposes — pacing, lessons waiting, flashcards/day, cards before/after,
English help, time to answer, topics, start point, excluded voices, speech rate within bounds.
Nothing else: never account fields, roles, admin flags, caps, ownership, other users' courses,
or global config. A proposal touching anything else is downgraded to "for Alex".
Each auto-apply: logged on the item (before/after), counted per setting key
(`corvo feedback stats` shows e.g. "pacing slowed 4× across 3 learners", a hint that a default
is wrong), learner told on the page ("changed from your next lesson"), and Alex can undo.

### Alex's view (everything, for now)
- **Every feedback item and its decision** reaches Alex: an email per item (SES; Alex's address
  is verified) with the text, resolved segment, proposals and what was auto-applied, plus an
  undo link; and an admin page `/admin/feedback` listing all items with status, proposals and
  Approve / Edit / Reject / Undo.
- CLI: `corvo feedback list|show|apply|reject|undo|stats`.
- Approved `content` / `bug` / `feature` proposals go to an outbox; a Hermes cron on Alex's Mac
  turns outbox entries into Kanban cards (the cloud never touches the board).

### As built (2026-11-06)
- Code: `src/corvo/feedback.py` (capture, segment resolution, triage prompt and schema, the
  whitelist `check_change`, apply/undo through `course_settings.save`, the email), routes in
  `aws_lambda` (`POST /feedback`, `GET /feedback/<id>`, `/admin/feedback`,
  `/admin/api/feedback[/<id>/approve|reject|edit|undo]`), `cli_feedback.py`, the page in
  `data/web/app.js` (💬 on rows, the header's 💬 for the course, ⋯ → Send feedback; the
  position is typed, or filled from an in-app `<audio data-lesson>` if one is playing — the
  page has no player since "Play here" was dropped in e4fad17, so that's for later) and
  `data/web/admin.js`.
- Infra: a `FeedbackTriage` Lambda (same image, `corvo.aws_lambda.feedback_triage`), started by
  the Web Lambda for each new item and swept every 10 minutes (`FeedbackSweep`) for anything
  missed or an email that failed. It mails Alex from `feedback@heycorvo.com` with Reply-To the
  learner. No IAM change was needed: the boundary already allows SES from `*@<domain>`,
  Corvo-* invokes and the table.
- The model is `[llm] model` (Opus in `infra/corvo.cloud.toml`) on the API backend; the long
  system prompt is the cached prefix and the item goes in the user turn as JSON (data, not
  instructions). Each item records the call's tokens (cache reads included) and cost.
- Whitelist keys: `lesson.{line_translations,introduce_new_words,guideposts,pause_multiplier}`,
  `schedule.{pacing,buffer,lessons_per_week}`, `review.{new_per_day,new_cards_from}`, `start`,
  `topics`, `speech.buildup_rate` (0.7–1.0), `speech.max_tempo` (1.0–1.15) and
  `voices.exclude` (a voice of the course's pool; `[tts] exclude_voices`, which casting skips).
  The settings page shows speech speed and voices too. Auto-apply also needs: the item's own
  course (the model can't name one), a learner who may change its settings (owner or admin;
  a shared course's other listeners and private-link senders go to Alex), and fewer than six
  automatic changes to that course in a day. Alex's Approve goes through the same whitelist.
- Learners see the result in the form (it polls `GET /feedback/<id>`) and a note on the course
  page (`courses/<c>/web/feedback-notes.json`, 30 days, dismissable).
- Outbox: `corvo feedback outbox --json` lists queued entries (`id`, `kind`, `title`, `body`
  with the evidence); after making a card, `corvo feedback outbox-done <id> --card <task>`.
  The Hermes cron that does this on Alex's Mac isn't built yet.
- Trying it on copies of real data: `corvo cloud copy-course <src> <dst> --owner <email>`
  (schedule off, its own feed), `corvo accounts test-session <email>` (a bearer token for the
  page), then `corvo cloud delete-course <dst> --yes` and `corvo accounts remove <email>`.

## L1. Language packs (refactor)
A language becomes a **pack**: data (word lists, voices per provider, accent tag, short-clip
context, prompt snippets, review checks, dialect defaults, syllabus) in a JSON/YAML file loaded
from storage at runtime, with code hooks only for tokenizers (jieba), romanizers (pinyin) and
script/font needs. es and zh become the first packs; tests prove lessons and timelines are
byte-identical to before.

## L2. Pack generation and in-app requests
- The language picker lists enabled packs; "Don't see yours? Request it".
- **Tier 1** (Latin script with spaces: fr, it, pt, de, nl, sv, …): an agent drafts the pack
  (syllabus of ~60 points in the es syllabus's shape, word lists, voice candidates from the
  Azure locale list and ElevenLabs v4 with an accent tag, dialect choice asked of the requester).
  Automatic gates: schema, every voice synthesizes, speech-to-text confirms language and accent,
  a full test lesson renders and validates. Pass → enabled as **beta** for the requester, Alex
  notified (not asked). Fail → queued for Alex. Cost ~$2–4 per language, counted against the
  requester's cap.
- **Tier 2** (ja, ko, ar, ru, hi, …): needs code (tokenizer, romanizer, RTL/fonts); queued for
  Alex as a request.
- Beta feedback flows into F1's queue with `kind=content` and the pack as the target.
