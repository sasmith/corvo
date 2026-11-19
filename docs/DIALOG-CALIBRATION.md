# Dialog calibration (card t_1ea5dfa2, November 2026)

Alex rated a batch of Spanish dialogs at alex-es's level. This doc compares his ratings with
the LLM judge and the production reviewer and shows what the generator changes do. The
data is in `docs/calibration/2026-11-dialogs/`. The scripts and raw outputs are in
`~/.local/share/corvo-dialog-calibration/`.

## What was rated

- **Scenes.** 12, one per scene type: shop, doctor, rental, directions, restaurant, phone
  appointment, neighbour, workplace, hotel complaint, making plans, family, missed bus.
- **Constraints.** Each scene took a real planned spec, es-0027 to es-0030, from a copy of
  alex-es's state: its grammar point, known words, new-word budget and drill plan.
- **Models.** Opus 5.5, the production model, wrote all 12 scenes. Six of them also got
  versions from Opus 5, Gemini 4 Argon and Kimi K3.1 Pro, shown blind as A to D. That makes
  30 dialogs, all first drafts with validation retries only and no reviewer edits.
- **Spend.** OpenRouter cost $3.43 of the $8 cap. Everything else ran on Max.
- **Ratings.** Alex rated each dialog for **scene** (does this make sense as real life) and
  **lines** (do they sound like what people say), and picked the most natural version in
  each group. He rated lines on only 14 dialogs, where he felt able to judge them.

## Agreement with the LLM judge and the reviewer

| measure | value |
|---|---|
| Judge: scene ratings it used | only 2, 3 and 4; it gave 4 to 26 of the 30 |
| Judge vs Alex, scene (Spearman) | 0.20; same rating on 15/30, within 1 on 28/30 |
| Judge vs Alex, lines (Spearman, n=14) | 0.73 |
| Judge's top version = Alex's pick | 4 of 6 groups* |
| Reviewer at card time (7a08aae) vs Alex scene (Spearman, −dialog errors) | 0.28 |
| Today's main reviewer, same | 0.07 |
| Branch reviewer, same | 0.25 |

\* s07: Alex's recorded pick was C, which he rated 2 and criticised. He confirmed
(2026-11-18) that it was a mis-click and that **B** (Opus 5.5) is his most natural pick.
The counts here and below use the corrected pick, which matches the judge's top version.

So the judge can't tell good dialogs from weak ones on scene, which is the scale Alex cares
about most. It tracks him better on lines. A single 1–5 judge isn't worth keeping in the
pipeline. The reviewer's per-line flags carry more signal.

### His 33 specific complaints

These are hand-coded from his comments, with the line and the kind of problem. Full list:
`complaints.json`.

| kind | n | judge caught (yes / partly) | reviewer at 7a08aae (yes / partly) |
|---|---|---|---|
| 1. line with no purpose, non sequitur | 10 | 6 / 1 | 7 / 0 |
| 2. facts that don't fit real life (procedures, distance vs time) | 8 | 1 / 2 | 2 / 2 |
| 3. answer to a question nobody asked | 1 | 0 / 0 | 1 / 0 |
| 4. announcing instead of asking; oddly framed question | 7 | 3 / 1 | 2 / 1 |
| 5. grammar point leaking into a line | 2 | 2 / 0 | 1 / 0 |
| 6. unclear reference | 4 | 2 / 1 | 2 / 0 |
| 7. content split unnaturally across turns | 1 | 0 / 0 | 0 / 0 |
| **all** | **33** | **14 / 5** | **15 / 3** |

- **Judge or reviewer:** at least one of them caught 19 complaints. Three more were only
  partly caught, with the right line flagged for a different reason.
- **Missed by both (11):**
  - the doctor's unnamed "infection"
  - a patient asking "do I have to rest?"
  - a repeated welcome
  - a strangely specific missing desk
  - where the bike goes
  - "do you have to buy the ticket" for "can I" (twice)
  - a route split across turns
  - X-rays
  - "I'll print them" with nothing to print
  - a clerk vouching for a shower he hasn't seen
  - handing back a key while your things are still in the room
- **Prescriptions for a cold (2):** both were only partly caught. Judge and reviewer
  flagged the word *resfriado*, not the prescription.
- **What the misses have in common:** real-world procedures, who knows what, and questions
  shaped by the grammar point. The new rules target these three.

**The grammar point on most lines.** The point's density is the share of a dialog's lines
tagged with it. Dialogs at 60% or more averaged scene **3.4** (n=10); dialogs below that
averaged **4.3** (n=20). The exception is s11, a family-lunch plan written almost entirely
in *ir a*, which Alex rated 5. The 12 dialogs where the judge or reviewer flagged a line as
"there only to use the structure" averaged 3.67; the 18 without such a flag averaged 4.22.

**Alex can't judge Spanish-only problems, and the reviewer flags them anyway.** He gave 5
to s06.A, yet the reviewer found real es-MX errors in it: "oficina" for consultorio, and
"hay una hora" for a free slot, which is Spain or Chile usage. Reviewer errors on dialogs he
rated 5 are therefore not false alarms by default.

## Models (blind groups; n is tiny, so no winner should be claimed)

| model | mean scene (n=6) | top or tied top | lowest | picks | format failures | cost |
|---|---|---|---|---|---|---|
| Opus 5.5 (production) | 4.33 | 4 | 1 | 3 | 0 | Max |
| Kimi K3.1 Pro | 4.33 | 4 | 0 | 2 | 6 failed attempts (4 Wafer stubs, 1 provider error, 1 schema fallback) | $2.96, with 18–27k reasoning tokens per lesson |
| Opus 5 | 3.83 | 3 | 0 | 1 | 4 of 6 first attempts left out schema fields | Max |
| Gemini 4 Argon | 3.00 | 1 | 5 | 0 | 2 over the word budget, 1 Portuguese word | $0.46 |

- **Gemini** was rated lowest on its own in 5 of 6 groups.
- **Kimi** ties Opus 5.5 on these six, but it costs about $0.50 a lesson through OpenRouter
  and fails half its first attempts.
- **Recommendation:** keep Opus 5.5.

## Changes on branch `dialog-calibration`, each with its evidence

1. **Generator rule (`DIALOG_CALIBRATION_RULE`, part of `COHERENCE_RULE`)**, one clause per
   recurring kind of complaint:
   - Today's grammar only where a speaker would choose it, usually on half the lines or
     fewer. Never phrase a request, instruction, question or suggestion in it when people
     say it another way. *Evidence:* the density split above, s02.A "tiene que abrir la
     boca", s04.C/D "¿hay que comprar…?", s10 "¿vamos a comer tacos?".
   - Every line has a purpose; no answers to questions nobody asked. *Evidence:* kind 1
     (10 complaints) and kind 3.
   - What the other person decides is asked, not announced. *Evidence:* s06.B and s06.C
     ("vengo en la mañana", "vengo el viernes"), s07.A ("vamos a tomar un café"), s07.C (an
     invitation never made), s07.D (an offer of help announced), s07.B (a guest bringing
     the cake; the reviewer flagged it).
   - Clear references, and each speaker knows only what they could know. *Evidence:* s04.B,
     s08, s09.B, s03.A.
   - A turn says what belongs together, and its numbers agree. *Evidence:* s04.A, s04.D.
   - Procedures are what really happens: a diagnosis is named; a prescription only for a
     condition that gets one, with medicine, dose and days; the key is handed back after the
     move. *Evidence:* s02.A, s02.C, s02.D, s09.C.
2. **Reviewer rubric (`DIALOG_CALIBRATION_REVIEW`, part of `COHERENCE_REVIEW`):** the same
   six checks as errors at the line.
3. **Scene library (`data/scenes.yaml`, `scenes.py`):**
   - **Contents.** 12 scene types, each with its usual steps, a watch list (each line names
     the dialog it came from) and es-MX realism notes. Examples of the realism notes:
     taquilla and the rechargeable metro card; consultorio and "tengo un espacio";
     regadera; junta; "para las dos y media".
   - **Matching.** A lesson gets the notes either through its topics.yaml id, or when its
     topic and situation contain at least two of a scene's match words. One word misled on
     the held-out set: "office" pulled a post-office scene into the workplace entry, and
     "shop" did the same for a bike repair shop.
   - **Generator only.** Given the notes, the reviewer treated them as requirements ("the
     scene notes ask for 'junta'"). On the rated set it raised dialog errors from 2.2 to 4.1
     per dialog, and from 2.0 to 3.1 on dialogs Alex rated 5.
4. **Exemplars:**
   - **Stored.** The scene library carries three dialogs Alex rated 5 that the reviewer found
     no dialog error in: s05 (restaurant), s11 (family) and s12 (missed bus). s12 has one
     small edit: "Aquí está mi boleto", so the ticket is actually handed over, which today's
     reviewer flagged.
   - **Not stored**, until a native speaker checks them: s03.C, s02.B, s07.B, s06.A, s06.C
     and s06.D. Alex rated them 5, but the reviewer found Spanish errors he can't see:
     "la calle" for la colonia, "su garganta", the guest's cake, "oficina", "hay una hora".
5. **Validator warning `grammar_point_density`:** today's point on 60% or more of the
   dialog's lines. It is a warning, not an error, because of s11.

## Before and after (Opus 5.5 on Max, first drafts)

| set | measure | main prompts | branch prompts |
|---|---|---|---|
| the 12 rated scenes (in-sample: the notes were written from them) | dialog errors per dialog, main's reviewer | 0.67 (6/12 clean) | 0.25 (9/12 clean) |
| | branch reviewer | 1.33 (3/12 clean) | 0.50 (7/12 clean) |
| | theme audit (Alex's 7 kinds, 3 samples) | 1.56 per dialog | 0.56 |
| | grammar-point density | 0.47 | 0.34 |
| 6 held-out scenes, no scene notes (pharmacy, post office, bike repair, barber, lost and found, birthday party) | main's reviewer | 0.83 | 0.33 (3 pairs better, 1 worse) |
| | branch reviewer | 2.33 | 0.67 (6 of 6 better) |
| | theme audit | 1.33 | 0.72 |

**Acceptance.** Two chains of es-0027 to es-0030 ran from the same alex-es copy as the
acceptance card's runs, with the full pipeline and the reviewer on:

| | main (fixA/fixB) | branch (dcalA/dcalB) |
|---|---|---|
| accepted | 7/8 | 8/8 |
| mean attempts | 2.38 | 2.50 |
| dialog review errors across both chains | 14 | 12 |

The branch reviewer is stricter on main-style drafts: 2.2 dialog errors per rated dialog
against 1.27 for main's. That didn't turn into more rejections, because the branch's drafts
give it less to flag.

## Caveats

- **Who rated.** One rater, Alex, who is a learner; no native speaker yet. The judge, the
  audit and the reviewer are all Opus 5.5, and the theme audit uses Alex's own complaint
  kinds as its rubric.
- **In-sample results.** The in-sample numbers are optimistic. The held-out set and the
  acceptance chains are the honest test, and they are small (n=6 and n=8).

## Next steps

- Have Alex rate the new drafts of the 12 scenes blind, mixed with the old ones.
- A native-speaker pass on the stored exemplars and the realism notes.
- Grow the library as new scene types come up in lessons.
