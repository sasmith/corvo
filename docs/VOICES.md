# Voices: which services are on, and what each language has

Corvo's lessons cast their speakers from a pool of native voices across Amazon Polly,
Azure Speech and ElevenLabs (README § voice pool; the default pool is every language
pack's `voices.pool`, plus `[[tts.extra_voices]]` in `infra/corvo.cloud.toml`). The English
narrator is the first available entry of `tts.narrators` (`polly:Ruth`).

## Turning a service off (and on again)

```toml
# infra/corvo.cloud.toml (every deployed course), or a course's course.toml [tts]
[tts]
disabled_providers = ["azure"]
```

A provider listed there is off on purpose, not "down":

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

**To turn it back on**: delete `"azure"` from `disabled_providers` in
`infra/corvo.cloud.toml` (an empty list is fine), then `infra/deploy.sh corvo`. The next
run checks the key again (and alerts once a day if it's still rejected). A course whose
`course.toml` sets its own `disabled_providers` keeps that setting.

## Since 2026-11-30: Azure is off

Azure's free account ran out and its key has been rejected (401) since about 2026-11-18;
Alex is deciding about upgrading. Until then the deployed config has
`disabled_providers = ["azure"]`, so lessons use Polly and ElevenLabs only.

What each enabled language has without Azure (dialog voices per gender; narrator
`polly:Ruth` for all):

| Language | Female | Male | Usable? |
|---|---|---|---|
| es | Polly Mia, Lupe; ElevenLabs Sarah, Matilda | Polly Andres, Pedro; ElevenLabs Roger, Charlie, Will, Eric | yes (Azure Dalia, Renata, Paloma, Jorge, Liberto, Alonso off) |
| ja (beta) | ElevenLabs Alice, Jessica | ElevenLabs George | partly: one male voice, so a dialog with two men (male_1 + male_2) can't be cast; and all three are English-native voices that passed the ja gates (ja.json notes: "if Alex hears an accent, drop them"), now the only ja voices |
| zh | none | none | **no**: every zh voice was Azure (Xiaoxiao, Xiaochen, Xiaohan, Xiaomeng, Xiaorui; Yunxi, Yunjian, Yunyang); Polly Zhiyu was left out on purpose (README § Chinese). zh lessons stop, before any spend, until Azure is back or zh gets Polly/ElevenLabs voices |
