# Voices: which services are on, and what each language has

Corvo's lessons cast their speakers from a pool of native voices across Amazon Polly,
Azure Speech and ElevenLabs (README § voice pool; the default pool is every language
pack's `voices.pool`, plus `[[tts.extra_voices]]` in `infra/corvo.cloud.toml`). The English
narrator is the first available entry of `tts.narrators` (`polly:Ruth`).

## Turning a service off (and on again)

Available, and **off** in the deployed config (`disabled_providers = []`): every provider
is on. To turn one off:

```toml
# infra/corvo.cloud.toml (every deployed course), or a course's course.toml [tts]
[tts]
disabled_providers = ["azure"]
```

then `infra/deploy.sh corvo`. A provider listed there is off on purpose, not "down":

- Casting and the narrator list leave its voices out from the start (the lesson is
  planned without it, not recast mid-run; `meta.json` has no `recast` entry for it).
- Short English-homograph clips (es: Azure Dalia/Jorge for "doctor", "hotel") use the
  speaker's own voice, as they do when Azure fails.
- The start-of-run key check never calls it and no alert is ever sent for it.
- `corvo --course <c> cloud status` shows `Azure: disabled (config)`, whatever
  `providers.json` recorded before.
- The ⚙︎ settings page shows its voices greyed out, "turned off", with no box to change;
  their 👍/👎 casting weights are ignored (shown even), and the course's own exclusions
  are kept for when it comes back.
- The intake's probe audio leaves it out too.
- If turning it off leaves a course's language without a narrator or a voice of either
  gender, each scheduled run fails before any LLM call ("No female zh voice, male zh
  voice in the zh voice pool with Azure disabled (config ...); no lesson made, nothing
  spent"), shown as the course's error in `cloud status`.

**To turn it back on**: delete it from `disabled_providers` in `infra/corvo.cloud.toml`
(an empty list is fine), then `infra/deploy.sh corvo`. The next run checks the key again
(and alerts once a day if it's still rejected). A course whose `course.toml` sets its own
`disabled_providers` keeps that setting.

A provider whose key is rejected (Azure's free account since about 2026-11-18) is
"down" instead: lessons fall back to the rest of the pool, `cloud status` shows
`Azure: down`, and one alert goes out a day. The coverage table below applies then too.

## One voice for two speakers

When a lesson has two speakers of a gender the pool has only one voice for (ja male
without Azure: George), the second speaker reuses that voice pitch-shifted (male x0.92,
female x1.08; ffmpeg, same length) instead of failing at render after the text was paid
for. `meta.json` lists it under `voice_pitch`; 👍/👎 on it count for the plain voice.

## What each language has without Azure (checked 2026-11-30)

Dialog voices per gender from Polly + ElevenLabs only (deployed packs: es and zh
bundled, fr/it/ja from storage); narrator `polly:Ruth` for all.

| Language | Female | Male | Usable? |
|---|---|---|---|
| es | Polly Mia, Lupe; ElevenLabs Sarah, Matilda | Polly Andres, Pedro; ElevenLabs Roger, Charlie, Will, Eric | yes |
| fr | ElevenLabs Sarah, Matilda | ElevenLabs Roger, Eric | yes (2 + 2) |
| it (beta) | ElevenLabs (2) | none | **no male voice**: runs fail before any spend; no course uses it today |
| ja | ElevenLabs Alice, Jessica | ElevenLabs George | yes; two-man dialogs reuse George pitch-shifted. All three are English-native voices that passed the ja gates (ja.json: "if Alex hears an accent, drop them") |
| zh | none | none | **no**: every zh voice is Azure; Polly Zhiyu was left out on purpose (README § Chinese). zh lessons stop, before any spend, until Azure is back or zh gets Polly/ElevenLabs voices |
