# Lesson reactions: one-tap 👍 / 👎

Design agreed with Alex on 2026-11-16 (Kanban t_b663c6a3). Code: `src/corvo/reactions.py`,
routes in `aws_lambda` (`/courses/<c>/reactions`, `/courses/<c>/weights`), the page in
`data/web/app.js` (rows, player bar, the sheet), `player.js` (the `ended` hook),
`intake.js` (the weights on ⚙︎ settings) and `admin.js` (the reactions view). Tests:
`tests/test_reactions.py`, `tests/test_reactions_page.py`.

## What the learner sees

- **On every lesson row**, next to ▶ and 💬: 👍 and 👎 (only when signed in; a private
  course link has no account to react as). **In the player bar**: the same two, for the
  lesson playing.
- **One tap saves** a reaction to the whole lesson. When the player is playing that lesson,
  its position goes with it. Tapping the same thumb again takes it back (undo); tapping
  the other one switches.
- A tap also opens a small **sheet** at the bottom (above the player): the lesson's title,
  the two thumbs, and optional **chips**: *Dialog*, *Drills*, *Pace*, *Grammar note*, and
  *Voice: <name>* for each voice in that lesson (from its `meta.json`). A chip saves a
  reaction to that part with the same thumb; tapping it again takes it back. An optional
  line of text and **Send**, which saves the text (if any) and closes the sheet, the thanks
  showing in the page's note line; on an error it stays open with the words kept. × closes
  it too. Nothing in the sheet is required.
- **End-of-lesson prompt** ("How was this one?", the lesson's title under it, the same
  thumbs and chips): opens by itself when the player reaches the end of a lesson or marks
  it Listened at 80%, at most once a lesson per page load, and not for a lesson the
  learner already reacted to. **Only for accounts with the `lesson_prompt` flag**:
  `corvo accounts lesson-prompt <email> on|off`. Off by default; on for
  Alex's own account only (Alex wants to be asked around 2026-12-01 whether to turn it on
  for everyone).

## Storage

`REACTION#<course>` / `<email>#<lesson>#<target>` in the accounts table: the latest value
(`up`, `down`, or none once taken back), the text, position, the lesson version, and a
history of the last 20 changes. The latest one per learner × lesson × target wins.
`target` is `lesson`, `dialog`, `drills`, `pace`, `grammar` or `voice:<provider:voice>`.

Every change rewrites `courses/<c>/reactions.json` in the shared storage: the course's
standing reactions (every learner's) and `voice_reset_at`. Lesson runs read only that file.

**No cards, no mail.** A reaction is a signal. Only a **👎 with text** also becomes a
normal `FEEDBACK#` item (text `👎 (<chips>): <words>`, chip `voices` / `difficulty` /
`content` from the 👎 chips, the position), so triage and Alex see it as before. A 👍 with
text stays on the reaction (Alex sees it in the reactions view).

## How it's used

**Casting weights** (`voice_weights`, applied in `cloud.run_course` and
`replace.replace_lesson` before the lesson is cast): per course, each 👍 on a voice adds
half a doubling to its weight and each 👎 takes half a doubling off, fading with a 60-day
half-life, held to 0.5×–2×. `voices.cast_for` picks a role's voice with
`random.choices(weights)` (seeded by the lesson id, as before); with every weight neutral
it uses `random.choice` exactly as before, so old lessons recast the same. A weight never
reaches zero: leaving a voice out is still the settings page's checkbox (or feedback's
`voices.exclude`). ⚙︎ settings shows each pool voice's weight ("· even" / "· cast ×1.41")
and **Reset to even** (owner or admin; sets `voice_reset_at`, so earlier voice reactions
stop counting).

**Exemplars** (`exemplars`): lessons someone liked (👍 on the lesson or its dialog) and
nobody disliked (👎 on either), most recently liked first, at most 3, while the estimate
fits 2,400 tokens; a lesson replaced since it was liked is left out. Each is its title,
setting and dialog with the English, plus the grammar note or two items of each drill
when those chips were liked, and the learner's words. They go after the request in the
generator's first user turn ("Lessons this learner liked, for reference ... Don't copy")
and in the reviewer's prompt ("Judge this lesson by your checks, not by how close it is
to these"). The system prompts don't change, so their cache holds; the spec cache key
includes the exemplars only when there are some.

Cost, from alex-es's es-0022..26: one exemplar is ~300–360 tokens (≈700 with drills and
grammar note), three ≈1,050 (≈2,100 at most). A lesson makes 2–4 model calls (1–2
attempts, each with a review), so ≈2–4k more input tokens: about $0.01–0.02 a lesson at
Opus 5.5's $4/M (≤ $0.035 in the worst case).

## Alex's view

`/admin/feedback` gains a **"Reactions, last 7 days"** card, a line a course
(`4 👍 2 👎; Jorge 👍×3`: the lesson and its parts counted together, each voice on its
own), and a **👍👎 Reactions** filter listing the latest reactions (who, lesson, what,
text, position, and the feedback item a 👎 with text became).
