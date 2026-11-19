# Dialog calibration (card t_1ea5dfa2): how it was made

Everything here is scratch; nothing was written to the live state or to main.

- **Level and constraints.** Four real planned specs, es-0027 to es-0030, from a copy of alex-es's
  live state (`~/.hermes/cache/scratch/acc/base_state.db`, snapshot 2026-11-17 18:18Z, after
  es-0026; the acceptance card's chain `acc/baseA`). Today's AWS SSO token for a fresh copy had
  expired. Each scene keeps its spec's grammar point, known words, new-word budget, drill plan and
  review points, but gets its own topic and a one-sentence situation (`scenes.json`). The grammar
  points are direct object pronouns (s01, s09, s12), ir a + inf (s07, s10, s11), tener que (s02, s04, s08)
  and irregular yo (s03, s05, s06).
- **Prompts.** Production prompts, schema and validation from main 7a08aae (worktree `main/`),
  through `Generator.generate(review=False)`. Retries were driven only by the deterministic checks.
  These are first drafts before any reviewer edits, so the reviewer's flags can be compared with
  Alex's ratings. No liked-lesson exemplars were used, because the reactions store is in S3.
- **Claude models on Max.** The `claude` CLI is logged out on this Mac (OAuth expired), so
  `maxbackend.py` calls the Messages API with Hermes's own Anthropic OAuth (hermes_pkce, Max 20x)
  through Hermes's client. Generations used no extended thinking. Models: claude-opus-5-5
  (production, all 12 scenes) and claude-opus-5 (6 paired scenes). claude-fable-5-1 was also
  selectable but wasn't used, to keep four versions per scene.
- **OpenRouter (approved, cap $3).** `orbackend.py` sent the same system prompt, user prompt
  and JSON schema as a forced function call, with the provider's default reasoning, using
  google/gemini-4-argon and moonshotai/kimi-k3.1-pro. The spend ledger is `spend.json`,
  with a worst-case reservation before every call. The total was $2.906: Gemini $0.464 over 10 calls,
  Kimi $2.443 over 12 calls. Kimi s07 was missing because the cap stopped it.
- **Cap raised to $8 (Alex, 13:00).** Kimi s07 re-run (reason: skipped for cap), with the Wafer
  provider ignored. 4 new Kimi calls: the first, on AkashML, ended finish=error after 19.5k reasoning
  tokens (format event; OpenRouter reported cost $0, ~$0.17 at list price), json_schema
  fallback, then 2 validation retries (0 new words). Final total by OpenRouter usage: $3.426
  (Gemini $0.464 / 10 calls, Kimi $2.962 / 16 calls). The s07 labels alone were re-randomized; the
  other groups kept theirs.
- **Format problems, kept separate from naturalness.**
  - Kimi: three first or second attempts, all routed to the "Wafer" provider, returned a
    stub lesson with no drills, no new words and about 1.1k output tokens. These are s02 (twice), s06 (twice) and s09.
  - Kimi's valid attempts then reasoned for 18–27k tokens, at $0.23–0.41 each.
  - Opus 5: four of six first attempts left out required schema fields.
  - Gemini: first attempts went over the new-word budget (s03, s07). One wrote Portuguese "estou" in a line (s07, fixed on retry).
- **Blind labels.** `hidden/key.json` (seed 20261118).
- **LLM judgments (hidden).** `judge.py` ran claude-opus-5-5 on Max over all 29 versions:
  - the production reviewer (`Generator.review`, unchanged)
  - a scene/lines 1–5 judge with line flags
  - a literal gloss for the page
  The results are collected in `hidden/llm_judgments.json`. The judge is Opus 5.5 rating, among others,
  its own outputs (self-preference risk), and it gave 4/4 to almost everything.
