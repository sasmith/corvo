# Corvo Reader

A Chrome extension that weaves the learner's target language into the English pages
they read, at the edge of what they know, and offers look-ups on pages already in that
language. MVP for one learner (Alex, `alex-es`), loaded unpacked; no Web Store.

- Extension: `extension/` (MV3; `logic.js` holds the pure logic, tested in node by
  `tests/reader_ext.test.js`)
- API: `src/corvo/reader.py`, routed as `/reader/*` by `aws_lambda.api`
- Tests: `tests/test_reader.py` (runs the node tests too)
- Quality/cost eval: `scripts/reader_eval.py`; local API without AWS:
  `scripts/reader_dev_server.py`

## Install (Load unpacked)

1. `git clone` / pull the repo (branch `corvo-reader` until it's merged).
2. Chrome → `chrome://extensions` → turn on **Developer mode** (top right) →
   **Load unpacked** → pick the repo's `extension/` folder.
3. Pin "Corvo Reader" (puzzle icon → pin). Leave "Allow in Incognito" off (the manifest
   says `not_allowed`, so Chrome doesn't offer it anyway).
4. Click the icon → **Connect**. That opens `heycorvo.com/reader/connect`; with the usual
   Corvo session cookie, **Connect the extension** hands the extension a reader token
   (30 days). Not signed in: sign in at heycorvo.com first, then reopen the page.
5. Read any English page. The badge shows how many spans were woven in; the popup shows
   the page's status, the on/off switch and the density slider (1–5, applies on reload).

Updating: `git pull`, then the reload arrow on the extension's card in
`chrome://extensions`.

Trying it before the backend is deployed: `uv run python scripts/reader_dev_server.py
--seed <copy of the course's storage files>` serves the same API on `localhost:8787`
with Claude Code as the model (no API spend) and macOS `say` for audio; in the popup set
**Server** to `http://localhost:8787` and press Connect.

## What it does

**English pages (weave).** Paragraphs (`p`, `li`, `blockquote`, `dd`, `figcaption` with
12+ words, not mostly links, not inside nav/header/footer/aside/form/code/editable
areas) are sent when they come within 400 px of the screen, in batches of up to 6. The
server picks **targets** in each paragraph: English words that a word in the learner's
lexicon translates (matched through the lexicon's English glosses, with regular
inflections: house/houses, live/lived/living). About 40 % learning words (due ones
first), the rest known words; from density 3 up also "glue" words (my, but, very, of).
The number of targets per paragraph is the density: 1 per 40 / 20 / 12 / 7 / 4.5 words.
The model then rewrites a short span around each target in context (the noun with its
article and adjective, the verb with its subject), with agreement and verb forms right
for the sentence, and lists every word it used.

Every span is checked before it's shown: it must be in the paragraph verbatim, whole
words, no digits, at most 3/4/5/7/10 English words by density; every target-language
word must be a function word, a lexicon word, one of the span's listed items, or at most
one marked cognate; at least one lexicon word; and only one span per request may bring a
word that isn't in the lexicon (a "new" word). Spans that fail are dropped, not fixed.

**Pages in the course's language (look-up).** Detected from the text (stopword
profile), else `<html lang>`. Nothing is rewritten; resting the pointer on a word for
about half a second shows its lemma, gloss and what this form means here. Function words
and known words stay silent. A word in the lexicon is answered from the lexicon; others
go to the model once (cached per word and sentence).

**Hover card.** The span, the original English, one line per word
(`casas → casa, f., house`) with its bucket (known / learning · due / new word /
cognate), 🔊 (Polly, cached), **+ Flashcards** and **I know this** (on a known word:
**Not sure**).

- **+ Flashcards** adds a real vocab note to the course's deck: same GUID scheme as the
  lesson decks (`genanki.guid_for("comenius", lang, "vocab", lemma)`), so a word a lesson
  teaches later is the same note and keeps its FSRS state. Reader notes live in
  `courses/<c>/reader/cards.json`; the review page lists them after the lessons' cards
  and always offers them (not gated by Listened). Their clip goes next to the lessons'
  under `<feed>/media/`. A word already in the deck isn't added twice.
- **I know this** marks the lemma known for the reader only (`reader/known.json`): it
  changes the lexicon bucket, not lesson planning or flashcard scheduling.

## Lexicon buckets

`GET /reader/lexicon` lists the course's word items (and phrase items of up to 4 words
without sentence punctuation; longer "phrases" are dialog lines) from `state.db`, each
with a bucket:

| | rule |
|---|---|
| known | marked "I know this", or the note is retired from flashcards, or its recognition card is a review card with stability ≥ 7 days and retrievability ≥ 0.85 now, or (no card reviewed yet) lesson stage ≥ 3 |
| learning | everything else that has been taught |
| learning · due | recognition card due or retrievability < 0.9; without a reviewed card, the lesson schedule has it due and it has been reviewed in at most one lesson |
| new | not in the lexicon (a word the model brought in) |
| cognate | not in the lexicon, but read at sight (hotel, importante); at most one per span |

Retrievability is the course's own FSRS curve (fitted parameters, receptive scheduler
for recognition cards). The thresholds are lower than recall.py's "known" (21 days)
because reading only needs recognition and the gloss is one hover away. The pack's
function words (articles, prepositions, pronouns) count as known. Taught grammar points
go to the model too, so it keeps verbs to forms the learner has had (with only the
present taught, a past-tense verb stays English).

On alex-es (2026-11-30): 233 words, 126 known, 107 learning (all 107 due: most are from
lessons whose cards he hasn't reviewed yet), 36 function words, 27 grammar points.

## Privacy

The extension never sends text from:

- **incognito** windows (manifest `"incognito": "not_allowed"`, and the content script
  checks `inIncognitoContext` too);
- non-web pages: `chrome:`, `chrome-extension:`, `chrome-untrusted:`, `devtools:`,
  `edge:`, `about:`, `file:`, `view-source:`, `data:`, `blob:`, `javascript:`;
- **pages with sensitive fields**, checked before every request (fields can appear
  later): `input[type=password]`, `input[autocomplete^=cc-]`, one-time-code fields,
  inputs named/id'd like card number / CVV / CVC, Stripe and Braintree card iframes;
- **the skip list** (`src/corvo/data/reader_skip.json`, copied to
  `extension/privacy.json`; a test keeps them equal):
  - mail and sign-in: mail.google.com, accounts.google.com, outlook.live.com /
    office.com / office365.com, login.live.com, login.microsoftonline.com,
    mail.yahoo.com, login.yahoo.com, mail.aol.com, mail.proton.me, account.proton.me,
    app.fastmail.com, icloud.com, appleid.apple.com, app.hey.com, mail.zoho.com,
    superhuman.com
  - payments and wallets: paypal.com, venmo.com, cash.app, stripe.com, squareup.com,
    wise.com, revolut.com, klarna.com, affirm.com, zelle.com, pay/payments/wallet.google.com
  - banks and brokers: chase.com, bankofamerica.com, wellsfargo.com, citi.com,
    citibank.com, capitalone.com, usbank.com, pnc.com, tdbank.com, ally.com, sofi.com,
    discover.com, americanexpress.com, schwab.com, fidelity.com, vanguard.com,
    etrade.com, robinhood.com, coinbase.com, kraken.com, mercury.com, brex.com,
    ramp.com, hsbc.com, barclays.co.uk
  - password managers: 1password.com, bitwarden.com, lastpass.com, dashlane.com
  - tax, credit, health: irs.gov, ssa.gov, turbotax.intuit.com, mint.intuit.com,
    creditkarma.com, mychart.org
  - heycorvo.com itself
  - any host starting with `mail.`, `webmail.`, `login.`, `signin.`, `auth.`,
    `accounts.`, `secure.`, `checkout.`, `billing.`, `pay.`, `payments.`, `wallet.`
  - any host with a label starting or ending with `bank`, `banking`, `creditunion`,
    `mychart`, `patientportal` (this also skips e.g. bankrate.com: erring safe)
- the server refuses `translate` and `lookup` for a skip-listed host too (403), and
  drops reading events that name one.

What is sent and kept: the text of the visible paragraphs and the page's **host** (not
the URL). The server keeps each translated paragraph in `reader/cache/` (that is page
text in S3, under the course) and events with the host and the span, never the URL.
The extension's only permission is `storage`; host access is heycorvo.com (and
localhost for the dev server). The token lives in `chrome.storage.local`; content
scripts never see it.

Turn it off: the popup's switch (spans already woven in are put back). Turn the server
side off: `[reader] enabled = false` in `infra/corvo.cloud.toml` and deploy.

## Auth and limits

- `POST /reader/token` takes the session cookie from a same-origin page
  (`/reader/connect`) and returns a `cr1.` token: an HMAC under the stack's session key
  over {email, issued, expires, nonce}, 30 days. Only `/reader/*` accepts it; the rest of
  the API ignores it, and `/reader/*` accepts nothing else. Each use re-reads the account
  (cached a minute): a deleted account, a course the account no longer has, or
  `reader_revoked_before` (epoch seconds, on the user item) later than the token's issue
  time refuses it.
- Caps per course per UTC day (`[reader]` in corvo.toml): 40 model calls (translate +
  look-up), 300 audio clips, 8 paragraphs per request, 1,500 characters per paragraph.
  Cached answers don't count.
- Spend: model and Polly use is logged to `courses/<c>/reader/cost.jsonl` with kind
  `reader` and counts in the account's and the deployment's monthly caps with the
  lessons (spend.py reads both logs; a separate object because the worker rewrites
  `cost.jsonl` at the end of every run). Over a cap, translate answers 402 and the popup
  says so. `corvo spend` and `cloud status` show it: `(LLM $x, voices $y, reader $z)`.

## Reading events

`POST /reader/events` stores each batch as one JSON-lines object under
`courses/<c>/reader/events/<time>-<random>.jsonl`. Types: `shown` (a span ≥ 90 % on
screen; sent when the page is hidden or closed, only if on screen ≥ 1.5 s, with whether
it was hovered and the time on screen), `hovered` (pointer on the span ≥ 250 ms, with
ms), `audio`, `added` (to flashcards), `known` / `unknown`, `lookup`. Every event
carries the item id, lemma, form, the span, its bucket, the paragraph hash, the host,
the mode, the density and a per-page session id.

```json
{"type": "shown", "at": 1796100421337, "id": "es:word:perro", "lemma": "perro", "form": "perros", "tl": "Los perros", "bucket": "known", "para": "4c1d…", "host": "simple.wikipedia.org", "mode": "weave", "session": "k2j9x0qa", "density": 2, "ms": 6120, "hovered": false}
{"type": "hovered", "at": 1796100433012, "id": "es:word:servir", "lemma": "servir", "form": "sirven", "tl": "sirven", "bucket": "learning", "para": "4c1d…", "host": "simple.wikipedia.org", "mode": "weave", "session": "k2j9x0qa", "density": 2, "ms": 1840}
```

**Nothing reads them yet**: they change neither lesson planning nor flashcard scheduling.

### Using them later: a fractional model (design, not built)

Per item and day: `u` = unhovered sightings (shown ≥ 1.5 s, not hovered), `h` = hovers
(with their length), `a` = added / marked.

1. **Familiarity signal for the planner (first).** `F(item) = Σ 0.5^(age/14d) · (log(1+u)
   − λ·h)`, kept next to recall.py's per-item signal. High F: the item comes up in lesson
   review less often (like recall "known"); a hover (or several within a week) makes it
   due in the next lesson's review (like recall "struggling"). Reversible, touches no
   FSRS state, and the planner already has the hooks.
2. **Weak FSRS review (only after calibration).** At most once per item per day, on the
   recognition card only, never production: N unhovered sightings (N≈3) act as a
   fraction w of a Good review (`S' = S · (1 + w·(SInc_good − 1))`, w≈0.1–0.2, no rep
   counted); a hover acts as a fraction w_h of a lapse (`S' = S − w_h·(S − S_fail)`, no
   lapse counted). Kept in a separate log the replay mixes in, so it can be switched off
   and the cards rebuilt.

**Calibration** (does unhovered reading predict recall?): for each recognition-card
review, count the item's reader events in the 7 days before it. Fit
`P(recall) = σ(logit(R_fsrs) + β_u·log(1+u) + β_h·log(1+h))` on the review log. β_u > 0
(and β_h < 0) with confidence means reading carries information beyond FSRS; the size of
β_u converts to w (the stability multiplier that shifts R by the same log-odds at the
typical review interval). Watch for selection: targets are chosen from known/learning
words, and hovering is partly curiosity, so compare against items shown but never
hovered and against hover length. Expect to need a few hundred reviews with reader
events before the fit says anything; until then, collect.

## Model, quality and cost

`[reader] model` (default `claude-sonnet-5-5`). Measured with `scripts/reader_eval.py` on
10 real pages each, the first 6 paragraphs of 25+ words (about one screen to a screen and a
half), densities 2 and 4, through Claude Code (no API spend), every span graded by an Opus
5.5 judge (and spot-checked by hand):

| model | density | spans / 6 ¶ | words in Spanish | spans graded wrong | items known / learning / new | $ per call, cold / warm | seconds |
|---|---|---|---|---|---|---|---|
| Haiku 4.5 | 2 | 3.3 | 1.6 % | 6 / 33 (18 %) | 22 / 17 / 0 | 0.0088 / 0.0065 | 6 |
| Haiku 4.5 | 4 | 4.2 | 2.4 % | 16 / 42 (38 %) | 28 / 27 / 3 | 0.0165 / 0.0142 | 13 |
| Sonnet 5.5 | 2 | 3.9 | 1.5 % | 4 / 39 (10 %) | 30 / 14 / 2 | 0.0188 / 0.0123 | 7 |
| Sonnet 5.5 | 4 | 8.5 | 2.8 % | 5 / 85 (6 %) | 43 / 51 / 1 | 0.0304 / 0.0240 | 13 |
| Sonnet 5.5, held-out pages, after fixes | 2 | 2.9 | 1.2 % | 0 / 29 | 21 / 12 / 0 | 0.0187 / 0.0121 | 7 |
| Sonnet 5.5, held-out pages, after fixes | 4 | 7.4 | 2.6 % | 0 / 74 | 41 / 39 / 0 | 0.0287 / 0.0220 | 13 |

Pages: Wikipedia Axolotl, Mexico City, Bicycle, Coffee, Moon; Simple English Wikipedia Dog,
Family; 3 NPR stories. Held-out: Wikipedia Tortilla, Guitar, Volcano, Train, Breakfast;
Simple Cat, Bread; 3 other NPR stories. The fixes between the runs came from the first
run's errors: an adjective or pronoun goes with its noun or not at all ("the other" → "el
otro" for a feminine wheel), a verb agrees with an English subject, `tl` covers all of `en`,
and senses that don't match the gloss are skipped. After the held-out run, two more changes
weren't re-measured: glue words are at most a third of a paragraph's targets, and lone
prepositions (de, en, para) are never targets.

Haiku gets spans wrong 18–38 % of the time (wrong sense, dropped words, lexicon words it
didn't list); **the default is Sonnet 5.5**. Coverage is the lexicon's limit, not the
model's: with ~230 A1 words, an encyclopedia paragraph has one or two words he knows.
Simple English pages and everyday topics get several per paragraph.

Cost is at API list prices: input tokens measured as the CLI's total minus a baseline
call, plus the schema; "warm" reads the system prompt (lexicon and rules, ~3.3k tokens
on Sonnet) from the prompt cache, as calls within 5 minutes do. A page takes one call per
6 paragraphs as you scroll (the first screen is one call); revisits are free (cache). On
Sonnet that is about $0.012–0.03 a screen: an article read to the end (2–4 calls) $0.03–0.10.
Ten articles a day at density 2 is roughly $10 a month of the account's $25. The daily cap
(40 calls) stops a day at about $1.

## What deploying changes

- New code in the web Lambda (same image): `/reader/*` routes, `reader.py`; no new AWS
  resources, IAM, routes in CloudFront or secrets (the web function already reads and
  writes the data bucket, calls Polly, reads the Anthropic key).
- `review_view` and recall also read `reader/cards.json` (absent: no change).
- spend.py counts `reader/cost.jsonl` (absent: $0); spend output gains "reader $x".
- `[reader]` settings in `infra/corvo.cloud.toml`.
- Needs a working Anthropic key in `corvo/api-keys` for translate and look-up (the
  current one is rejected; lexicon, events, cards and audio work without it).
