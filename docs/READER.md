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

1. `git clone` / pull the repo (`main`).
2. Chrome → `chrome://extensions` → turn on **Developer mode** (top right) →
   **Load unpacked** → pick the repo's `extension/` folder.
3. Pin "Corvo Reader" (puzzle icon → pin). Leave "Allow in Incognito" off (the manifest
   says `not_allowed`, so Chrome doesn't offer it anyway).
4. Click the icon → **Connect**. That opens `heycorvo.com/reader/connect`; with the usual
   Corvo session cookie, **Connect the extension** hands the extension a reader token
   (30 days). Not signed in: sign in at heycorvo.com first, then reopen the page.
5. Open an English page and press **Translate this page** in the popup (or **Alt+Shift+R**,
   or right-click → **Corvo: translate this page**). New installs start with the global
   switch **off**, so nothing is read until you ask (below). The popup shows the page's
   status, what the page has cost so far ("This page: $0.012 (2 calls)"; cached
   paragraphs are free), the global switch and the density slider (1–5, applies on
   reload).

**This page only vs every page.** The popup's **Weave Spanish into every page** switch is
the global one (default off since 0.3.0; installs from before 0.3.0 kept it on when they
updated, until it's switched off). With it off:

- **Translate this page** (popup button, Alt+Shift+R — change it at
  `chrome://extensions/shortcuts` — or the right-click menu item) weaves **the current tab's
  page only**, until it reloads or navigates away (an in-page route change to another path
  counts; a `#fragment` doesn't). Pressing it again (or the shortcut) stops and puts the
  English back. The badge shows **on** (blue) while a page is on.
- The paragraphs on screen when you ask are translated first and woven in **as soon as
  they come back** (visible changes there are fine: you asked). Everything else follows
  the usual rule: translated ahead, woven in only off screen.
- On a page the privacy list skips, the button is greyed out with the reason
  ("Not reading this page: skip list: paypal.com."), and the shortcut and menu item do
  nothing (badge "–"). On browser pages, the Corvo site, or a tab opened before the
  extension was (re)loaded, it is greyed out too: reload the tab.

With the global switch on, every English page is woven as before; the shortcut or menu
item then turns weaving **off** for the current page (and back on).

The state lives in the service worker's `chrome.storage.session` (one entry per tab, tied
to the content script's document id); the state machine is `CorvoLogic.pageNext` /
`pageButton` in `logic.js`, tested in `tests/reader_ext.test.js`.

Updating: `git pull`, then the reload arrow on the extension's card in
`chrome://extensions`.

Trying it before the backend is deployed: `uv run python scripts/reader_dev_server.py
--seed <copy of the course's storage files>` serves the same API on `localhost:8787`
with Claude Code as the model (no API spend) and macOS `say` for audio; in the popup set
**Server** to `http://localhost:8787` and press Connect.

## What it does

**English pages (weave).** Paragraphs (`p`, `li`, `blockquote`, `dd`, `figcaption` with
12+ words, not mostly links, not inside nav/header/footer/aside/form/code/editable
areas, reference lists, citations or navigation boxes) are translated **ahead of the
reader**: everything from a screen above to three screens below the viewport, one
request at a time (the first of up to 6 paragraphs, then up to 16), so what scrolls into
view is usually woven in already. **Text never changes on screen**: a result for a
paragraph that is (even partly) visible waits until it has left the screen and goes in
then; only in the first second after load may the first screen still change (a revisit
answered from the cache). On a first visit the first screen therefore stays English
while it's read and is woven when scrolled past (after an explicit "Translate this page",
the screen in view is woven as soon as it comes back instead). The server picks **targets** in each
paragraph: English words that a word in the learner's
lexicon translates (matched through the lexicon's English glosses, with regular
inflections: house/houses, live/lived/living). About 40 % learning words (due ones
first), the rest known words; from density 3 up also "glue" words (my, but, very, of).
The number of targets per paragraph is the density: 1 per 40 / 20 / 12 / 7 / 4.5 words.
Paragraphs without a target never reach the model. The model sees only the sentences
that hold a target (joined with "…"), the targets, and the lexicon words whose glosses
occur there; it rewrites a short span around each target in context (the noun with its
article and adjective, the verb with its subject), with agreement and verb forms right
for the sentence, and answers one line per span: `excerpt|en|tl|words`, where `words`
gives each word's lemma when it differs from the form, a noun's gender, and a gloss only
for a word outside the lexicon (`casas=casa:f; viejas=viejo`). Glosses, parts of speech
and buckets of lexicon words come from the lexicon. Spanish `o` becomes `u` before an o
sound, also before an English word ("figs u olives").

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

What is sent and kept: the text of the paragraphs within reach (a screen above to three
below the viewport) and the page's **host** (not the URL); the model gets only the
sentences of them that hold a target. The server keeps each translated paragraph in `reader/cache/` (that is page
text in S3, under the course) and events with the host and the span, never the URL.
The extension's permissions are `storage` and `contextMenus` (the right-click item); host
access is heycorvo.com (and
localhost for the dev server). The token lives in `chrome.storage.local`; content
scripts never see it.

Turn it off: the popup's switch (spans already woven in are put back), or for one page
the "Stop translating this page" button / Alt+Shift+R. Turn the server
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
  look-up), 300 audio clips, 16 paragraphs per request, 1,500 characters per paragraph.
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

Those figures came through Claude Code (no API spend) and are superseded by the API
measurements below.

### Cost per page (v2, 2026-12-01)

**Where Alex's first long page went** (Wikipedia, density 3, 46 paragraphs, 25 calls,
$0.21 at list prices, `reader/cost.jsonl`): output tokens $0.152 (72 %), uncached input
$0.027 (13 %), cache writes $0.021 (10 %), cache reads $0.010 (5 %). The prompt cache
worked (a 4,180-token system prompt of rules + lexicon read at a tenth of the price). The
output was mostly **thinking**: Sonnet 5.5 thinks before answering by default (adaptive
thinking, high effort), about two thirds of a call's output tokens; the visible answer
(verbose JSON with an object per word) was the rest. Calls were small (2–4 paragraphs:
one per scroll step).

**What changed:** the answer is one line per span (`excerpt|en|tl|words`) as
schema-constrained JSON text (`output_config.format`; no tool, nothing written before
it); glosses, parts of speech and buckets come from the lexicon; the model sees only the
sentences that hold a target; the lexicon goes in the user turn as a slice (the words
whose glosses occur in the request), so the cached system prompt (rules, function words,
grammar: ~1.9k tokens) no longer changes with every review; up to 16 paragraphs a call,
one call at a time; reference lists, citations and navigation boxes are skipped.

Whole page, Wikipedia Axolotl at density 3 (58 paragraphs, 54 with a target), API, list
prices (`scripts/reader_page_cost.py`):

| | calls | input (uncached) | output | $ | spans / ¶ | s / call |
|---|---|---|---|---|---|---|
| before (r10, 6 ¶ a call) | 10 | 18.4k | 20.0k | 0.251 | 1.50 | – |
| now: Sonnet 5.5 (r11, 16 ¶ a call) | 4 | 8.2k | 15.2k | 0.174 | 1.60 | 15–37 |
| Haiku 5.5 (r11, 16 ¶ a call), not deployed | 4 | 8.2k | 43–46k | 0.022–0.024 | 1.19–1.35 | 32–65 |

Scrolled through with the extension (Axolotl, density 3, a screen every 6 s, dev server on
the API, `corvo-w` insertions watched from the page): **before** 27 calls, $0.25, 106
spans, **49 spans in 26 paragraphs changed on screen**; **now** 4 calls, $0.21, 89 spans,
**none on screen** (4 first-screen paragraphs were woven after they had scrolled away).
Live after the deploy (heycorvo.com, alex-es, same page and pace): 5 calls, $0.195, 87
spans, none on screen.

Quality, 10 pages × 6 paragraphs at densities 2 / 4, Opus 5.5 judge, API (`reader_eval.py
--api`); wrong spans / spans, and $ per call:

| | held-out pages (the earlier eval) | 10 fresh pages | $ per call d2 / d4 |
|---|---|---|---|
| before: Sonnet 5.5, r10 | 0/32, 2/75 | 0/44, 1/66 | 0.015–0.019 / 0.022–0.026 |
| now: Sonnet 5.5, r11 | 0/36, 2/95 | 0/51, 0/95 | 0.011–0.014 / 0.018–0.021 |
| Haiku 5.5, r11 (medium effort) | 0/41, 0/66 | 1/43, 3/65 | 0.0015–0.0020 / 0.0024–0.0025 |
| Haiku 5.5, r11, low effort | 0/35, 2/60 | – | 0.0010 / 0.0016 |

Fresh pages: Wikipedia Chocolate, Honey bee, River, Horse, Pizza; Simple Apple, Rain; 3
NPR stories. **Sonnet's thinking can't be turned down:** with the r11 prompt (before its
last rules), `thinking: between_tools` made 41 % of spans wrong, effort low 33 %, effort
medium 28–33 % (mostly spans whose Spanish drops part of the English: "market share" →
"mercado"); asking it to "think briefly" saved under 10 %. So on Sonnet a long page costs
about $0.17 (−30 %), and the remaining cost is thinking. The ≤ $0.03 target needs Haiku
5.5 (`[reader] model = "claude-haiku-5-5"`, about 8× cheaper per page), which waits for
Alex's decision: slightly more wrong spans (4/215 vs 2/277), fewer spans per paragraph
on long pages, and slower calls (it thinks 10k tokens a call).

The daily cap (40 calls) is now about ten long pages.

### r12: rules for Haiku's error patterns (2026-12-01; deployed on Sonnet 5.5)

r12 adds three prompt rules to r11 (but after a negation is sino / sino que; adjectives and
junto/solo/mismo/todo agree with their noun outside the span, or the target is skipped; skip
a target whose lexicon word is a near miss in sense, e.g. food as a foodstuff vs comida)
and two local checks: a span with pero for a "but" after a negation in the same sentence
is dropped, and o → u also inside a span. Same pages, Opus judge and prompt as above; the
long page (Axolotl d3, 16 ¶ a call) judged the same way. Wrong / spans:

| | held-out d2, d4 | fresh d2, d4 | Axolotl d3 | spans / ¶ (sets; Axolotl) | $ / long page | s / call (16 ¶) |
|---|---|---|---|---|---|---|
| Sonnet r11 (deployed) | 0/36, 2/95 | 0/51, 0/95 | 4/93 | 1.19; 1.60 | 0.174 | 15–37 |
| Sonnet r12 | 0/42, 1/94 | 0/41, 0/90 | 0/76 | 1.15; 1.31 | 0.194 | 19–42 |
| Haiku r11 | 0/41, 0/66 | 1/43, 3/65 | 4/69 | 0.93; 1.19 | 0.022 | 32–65 |
| Haiku r12 | 0/39, 2/61 | 1/35, 2/56 | 1/58 | 0.82; 1.00 | 0.023 | 28–63 |

- **Haiku r12: 6/249 wrong (2.4 %)** vs Sonnet r12's 1/343 (0.3 %). The targeted patterns
  are gone (no pero/sino, agreement or comida errors), but others take their place: spans
  that drop part of the English ("a few animals live" → "animales viven", "clouds can no
  longer" → "ya no pueden"), an article after an English adjective ("Fresh las
  tortillas"), "guitar market" → "mercado". Its rate stays at 2–3 % across runs with the
  errors moving between kinds, so it isn't switched (the agreed bar was ≤ 1 % and ≤
  Sonnet's).
- **Sonnet r12:** 1/343 wrong vs r11's 6/370 (Axolotl r11: "o otras", "comidas" for
  foods, "agua oxigenada" = hydrogen peroxide, "recibir" for a body accepting a
  transplant); 7 % fewer spans (−3.6 % on the sets, −18 % on Axolotl), $0.02 more on the
  long page. Haiku r11's Axolotl errors were its known patterns again (pero after "do
  not heal… but", junto for two residues) plus "números" and "cine" for movies; Haiku
  r12's one was "arreglar" for repairing a limb.

Spend for this eval: $0.93 API; judge on Max.

**Decision (Alex, 2026-12-01): r12 is deployed on Sonnet 5.5** — fewer wrong spans are worth
the coverage loss and $0.02 a page. Haiku stays off.

## What deploying changes

- New code in the web Lambda (same image): `/reader/*` routes, `reader.py`; no new AWS
  resources, IAM, routes in CloudFront or secrets (the web function already reads and
  writes the data bucket, calls Polly, reads the Anthropic key).
- `review_view` and recall also read `reader/cards.json` (absent: no change).
- spend.py counts `reader/cost.jsonl` (absent: $0); spend output gains "reader $x".
- `[reader]` settings in `infra/corvo.cloud.toml`.
- Needs a working Anthropic key in `corvo/api-keys` for translate and look-up
  (lexicon, events, cards and audio work without it). Replaced 2026-11-30.
