"""Expand a LessonScript into a Timeline of timed audio segments.

All pacing lives here, in code: backward build-up, graduated interval recall,
learner pauses, and chapter structure. The generator only supplies content.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from .config import LessonConfig
from .langs import Language, get_language
from .schema import (
    NO_CONTEXT,
    Chapter,
    LessonScript,
    ResponseDrill,
    Segment,
    SegmentKind,
    SpeechContext,
    SpokenPart,
    Sting,
    SubstitutionDrill,
    Timeline,
    TransformationDrill,
    TranslationDrill,
    VoiceRole,
)
from .speechrate import dialog_rates
from .sting import TICK
from .sting import duration as sting_duration
from .sting import intro as sting_intro
from .sting import outro as sting_outro
from .tts import terms_in

# (voice, lang, text, rate, native terms, term lang, tempo, context) -> duration in seconds
DurationFn = Callable[[str, str, str, float, Sequence[str], str, float, SpeechContext], float]

NARRATOR: VoiceRole = "narrator"
NARRATOR_LANG = "en"
# The short pause between a spoken grammar example and its English: time to take the
# example in, not to repeat it.
GRAMMAR_EXAMPLE_PAUSE_S = 1.0


def estimate_duration(
    voice: str,
    lang: str,
    text: str,
    rate: float,
    terms: Sequence[str] = (),
    term_lang: str = "",
    tempo: float = 1.0,
    context: SpeechContext | None = None,
) -> float:
    """Rough speech-duration estimate (no TTS): ~14 chars/second at rate 1.0."""
    return round(max(0.4, len(text) / 14.0) / max(rate, 0.1) / tempo, 3)


# ---------------------------------------------------------------------------
# Text helpers. Language-specific ones live in langs/; these are the space-separated
# defaults, kept for callers that have no lesson language at hand.

_DEFAULT = Language()


def split_sentences(text: str, lang: str = "") -> list[str]:
    return (get_language(lang) if lang else _DEFAULT).split_sentences(text)


def strip_punct(text: str) -> str:
    return _DEFAULT.strip_punct(text)


def normalize_token(token: str) -> str:
    return _DEFAULT.normalize_token(token)


def tokens(text: str) -> list[str]:
    return _DEFAULT.tokens(text)


def _sentence_starts(words: list[str], lng: Language) -> list[int]:
    """Where each sentence starts. A question or exclamation opening mid-line
    ("Muy bien, ¿para cuándo...?") starts one too, unless it's a one-word tag ("¿no?")."""
    starts = [0]
    for i, w in enumerate(words[:-1]):
        if lng.ends_sentence(w) or (
            lng.opens_sentence(words[i + 1]) and not lng.ends_sentence(words[i + 1])
        ):
            starts.append(i + 1)
    return starts


_INNER_PUNCT = set(",;:¿¡?!.…，、；：？！。")


def _fragment_text(lng: Language, words: list[str], start: int) -> str:
    """The fragment from word `start` to the end of the line, inside the final sentence.

    Its outer punctuation is dropped (so TTS doesn't give it question intonation),
    unless it has punctuation inside ("hoy, ¿no?"), which keeps its phrasing.
    """
    text = lng.join(words[start:])
    if not set(lng.join(words[start:-1])) & _INNER_PUNCT:
        return lng.strip_punct(text)
    # Keep it, minus a closing ? or ! whose opening ¿ or ¡ was cut off.
    for opening, closing in (("¿", "?"), ("¡", "!")):
        if opening not in text and closing in text[-2:]:
            text = text.rstrip(closing + '"”»)').rstrip()
    return text


def buildup_starts(
    line: str, max_steps: int = 4, lang: str = "es", chunks: Sequence[str] | None = None
) -> list[int]:
    """Word indices the build-up fragments start at, shortest fragment first (the
    full line, index 0, is left out).

    A fragment may start
    - inside the final sentence, at a word the language allows (`Language.can_start`:
      never right after a word that leans on the next, never on a conjunction or a
      bare preposition, never inside a number), or
    - at the start of an earlier sentence, so no fragment begins partway through one
      sentence and runs on into the next.
    If the generator marked chunk boundaries (`chunks`, prosodic phrases), only those
    are used (a chunk that opens with a conjunction starts after it), falling back to
    the rules alone when none of them is allowed. Phrase boundaries (a sentence start,
    after a comma, a chunk start) are preferred over other words.
    """
    lng = get_language(lang)
    words = lng.words(line)
    n = len(words)
    if n <= lng.buildup_short_line or max_steps <= 1:
        return []
    sentence_starts = _sentence_starts(words, lng)
    last = sentence_starts[-1]
    ok = [c for c in range(1, n) if (c >= last or c in sentence_starts) and lng.can_start(words, c)]
    phrase = {c for c in ok if c in sentence_starts or lng.ends_phrase(words[c - 1])}

    marked = lng.chunk_starts(line, list(chunks)) if chunks else None
    if marked:
        chosen: set[int] = set()
        for c in marked:
            # "y hace veinte grados" -> start at "hace"
            while (
                0 < c < n - 1
                and c not in ok
                and words[c]
                and (lng.normalize_token(words[c]) in lng.no_start_words)
            ):
                c += 1
            if c in ok:
                chosen.add(c)
        if chosen:
            ok = sorted(chosen)
            phrase = set(ok)

    # A fragment of just the line's last word is too little, unless it's a sentence (or,
    # where a word is a whole phrase, `buildup_min_fragment` is 1).
    shortest = lng.buildup_min_fragment
    candidates = [c for c in ok if c <= n - shortest or c in sentence_starts]
    # Every step adds at least `buildup_min_step` words, the jump to the full line
    # included, so a short line isn't built up one tiny word ("es", "tu") at a time: a
    # start sits that far from every other start and from the line's start. So "Hola, me
    # llamo Laura." isn't split ("llamo Laura" would cut off "me", and "me llamo Laura"
    # leaves only "Hola," to add). The one exception is the final sentence, taught on
    # its own even when what comes before it is one word ("Perdón, ¿dónde está...?"):
    # it's a whole sentence, not a fragment.
    gap = lng.buildup_min_step

    def fits(c: int, chosen: set[int]) -> bool:
        return all(abs(c - s) >= gap for s in (0, *chosen))

    # Always teach the final sentence on its own; then one start per step, nearest the
    # even spacing.
    starts: set[int] = {last} if last > 0 else set()
    steps = min(max_steps, n - shortest + 1)
    for i in range(1, steps):
        target = n - max(shortest, round(n * i / steps))
        pool = [c for c in candidates if c not in starts and fits(c, starts)]
        if target <= 0 or not pool:
            continue
        starts.add(min(pool, key=lambda c: (abs(c - target) - (c in phrase), -c)))
    return _skip_lead_word_steps(lng, words, sorted(starts, reverse=True))


def _skip_lead_word_steps(lng: Language, words: list[str], starts: list[int]) -> list[int]:
    """Drop a step whose next step only adds one leading function word: "hablarme de
    tú · puedes hablarme de tú · Y puedes hablarme de tú." loses the middle step, since
    repeating it with just "Y" in front teaches nothing new."""
    if not lng.step_lead_words:
        return starts
    out = []
    for k, s in enumerate(starts):
        longer = starts[k + 1] if k + 1 < len(starts) else 0  # 0: the full line
        if longer == s - 1 and lng.normalize_token(words[longer]) in lng.step_lead_words:
            continue
        out.append(s)
    return out


def buildup_fragments(
    line: str, max_steps: int = 4, lang: str = "es", chunks: Sequence[str] | None = None
) -> list[str]:
    """Backward build-up of a whole dialog line.

    Fragments grow from the end of the line toward its beginning; the last element
    is the full line. See buildup_starts for where fragments may start. A fragment
    that reaches back into an earlier sentence starts at that sentence's start and
    keeps its punctuation.

    >>> buildup_fragments("Buenas tardes. ¿En qué le puedo ayudar?")
    ['le puedo ayudar', '¿En qué le puedo ayudar?', \
'Buenas tardes. ¿En qué le puedo ayudar?']
    >>> buildup_fragments("Sí, hace treinta y dos grados.")
    ['treinta y dos grados', 'Sí, hace treinta y dos grados.']
    >>> buildup_fragments("El autobús cuarenta y cinco llega en diez minutos.")
    ['llega en diez minutos', 'cuarenta y cinco llega en diez minutos', \
'El autobús cuarenta y cinco llega en diez minutos.']
    """
    lng = get_language(lang)
    words = lng.words(line)
    last = _sentence_starts(words, lng)[-1] if words else 0
    frags = [
        _fragment_text(lng, words, s) if s > last else lng.join(words[s:])
        for s in buildup_starts(line, max_steps, lang, chunks)
    ]
    return [*frags, line]


# ---------------------------------------------------------------------------
# Builder


@dataclass
class _Recall:
    due_s: float
    line_index: int
    prompt_en: str
    answer: str
    voice: VoiceRole


@dataclass
class _Builder:
    script: LessonScript
    cfg: LessonConfig
    duration_of: DurationFn
    segments: list[Segment] = field(default_factory=list)
    chapters: list[Chapter] = field(default_factory=list)
    stings: list[Sting] = field(default_factory=list)
    clock: float = 0.0
    current_chapter: str = ""
    pending: list[_Recall] = field(default_factory=list)
    recalled_lines: set[int] = field(default_factory=set)
    last_recalled: int | None = None
    _phrase_i: int = 0

    @property
    def lang(self) -> str:
        return self.script.lang

    @property
    def language(self) -> Language:
        return get_language(self.script.lang)

    def chapter(self, title: str) -> None:
        self.current_chapter = title
        self.chapters.append(Chapter(title=title, start_s=round(self.clock, 3)))

    def sting(self, name: str, gap_after: float = 0.0) -> None:
        """Place a sting (sting.py) at the clock and move past it."""
        d = sting_duration(name)
        self.stings.append(Sting(name=name, start_s=round(self.clock, 3), duration_s=d))
        self.clock += d + gap_after

    def native(self, lang: str, text: str) -> list[str]:
        """Names and terms in English narration to pronounce in the lesson's language."""
        if lang != NARRATOR_LANG:
            return []
        native = [t for t in self.script.native_terms() if self.language.native_term(t)]
        return terms_in(text, native)

    def dur(
        self,
        voice: str,
        lang: str,
        text: str,
        rate: float = 1.0,
        tempo: float = 1.0,
        context: SpeechContext = NO_CONTEXT,
    ) -> float:
        terms = self.native(lang, text)
        return self.duration_of(voice, lang, text, rate, terms, self.script.dialect, tempo, context)

    def line_context(self, i: int) -> SpeechContext:
        """The dialog lines around line i, so it's voiced as part of the conversation."""
        dialog = self.script.dialog
        return SpeechContext(
            previous=dialog[i - 1].text if i > 0 else "",
            next=dialog[i + 1].text if i + 1 < len(dialog) else "",
        )

    def clip_context(self, lang: str, text: str, context: SpeechContext) -> SpeechContext:
        """A short target-language clip ("doctor") gets the language's carrier as the
        context it lacks, so a multilingual voice doesn't read it as English. Off by
        default (`[lesson] short_clip_carrier`): to Alex's ear the carrier made the word
        sound odd, which was worse than the occasional English reading."""
        lng = self.language
        prev, nxt = lng.short_clip_context
        if (
            not self.cfg.short_clip_carrier
            or lang != self.lang
            or not (prev or nxt)
            or context.slice_of
            or len(lng.words(text)) > lng.short_clip_words
        ):
            return context
        return context.model_copy(
            update={"previous": context.previous or prev, "next": context.next or nxt}
        )

    def say(
        self,
        kind: SegmentKind,
        voice: VoiceRole,
        lang: str,
        text: str,
        *,
        rate: float = 1.0,
        tempo: float = 1.0,
        pause_after: float = 0.0,
        context: SpeechContext = NO_CONTEXT,
    ) -> Segment:
        context = self.clip_context(lang, text, context)
        d = self.dur(voice, lang, text, rate, tempo, context)
        terms = self.native(lang, text)
        seg = Segment(
            chapter=self.current_chapter,
            kind=kind,
            voice=voice,
            lang=lang,
            text=text,
            rate=rate,
            tempo=tempo,
            terms=terms,
            term_lang=self.script.dialect if terms else "",
            context=context,
            pause_after_s=round(pause_after, 3),
            start_s=round(self.clock, 3),
            duration_s=d,
        )
        self.segments.append(seg)
        self.clock += d + pause_after
        return seg

    def narrate(self, text: str, pause_after: float | None = None) -> None:
        gap = self.cfg.gap_s if pause_after is None else pause_after
        self.say("narration", NARRATOR, NARRATOR_LANG, text, pause_after=gap)

    def guide(self, text: str, pause_after: float | None = None) -> None:
        """Instructional narration, only when guideposts are enabled."""
        if self.cfg.guideposts:
            self.narrate(text, pause_after)

    def section(self, chapter: str, signpost: str) -> None:
        """Start a chapter and, if enabled, mark it with a tick and announce it."""
        self.chapter(chapter)
        if self.cfg.section_sting:
            self.sting(TICK, gap_after=self.cfg.gap_s)
        if self.cfg.signposts:
            self.narrate(signpost, pause_after=self.cfg.step_gap_s)

    def learner_pause_for(
        self, voice: str, text: str, rate: float = 1.0, context: SpeechContext = NO_CONTEXT
    ) -> float:
        context = self.clip_context(self.lang, text, context)  # the clip that will be said
        return self.cfg.learner_pause(self.dur(voice, self.lang, text, rate, context=context))

    def prompt_then_answer(
        self,
        kind: SegmentKind,
        prompt_voice: VoiceRole,
        prompt_lang: str,
        prompt: str,
        answer_voice: VoiceRole,
        answer: str,
        prompt_context: SpeechContext = NO_CONTEXT,
    ) -> None:
        """Cue, learner pause sized to the answer, then the answer."""
        pause = self.learner_pause_for(answer_voice, answer)
        self.say(kind, prompt_voice, prompt_lang, prompt, pause_after=pause, context=prompt_context)
        self.say("drill_answer", answer_voice, self.lang, answer, pause_after=self.cfg.step_gap_s)

    def repeat_after_me(
        self, voice: VoiceRole, text: str, rate: float = 1.0, context: SpeechContext = NO_CONTEXT
    ) -> None:
        """Target audio and a pause to repeat, twice, with identical pauses."""
        pause = self.learner_pause_for(voice, text, rate, context)
        for _ in range(2):
            self.say(
                "buildup", voice, self.lang, text, rate=rate, pause_after=pause, context=context
            )

    # -- the spoken grammar note --------------------------------------------------

    def grammar(self, voices: list[VoiceRole]) -> None:
        """The grammar note written for the ear (`grammar_spoken`), as its own section:
        each part's English from the narrator, then its example in a native voice, a
        short pause, and the example's English; then a quick review of earlier points.
        Nothing for a lesson without one (made before it existed)."""
        spoken = self.script.grammar_spoken
        if spoken is None:
            return
        self.section("Grammar", "A word on the grammar.")
        n = 0
        for part in spoken.parts:
            n = self.grammar_part(part, voices, n)
        if spoken.review:
            self.say(
                "grammar", NARRATOR, NARRATOR_LANG, "Quick review.", pause_after=self.cfg.gap_s
            )
            for part in spoken.review:
                n = self.grammar_part(part, voices, n)
        self.clock += self.cfg.section_gap_s

    def grammar_part(self, part: SpokenPart, voices: list[VoiceRole], n: int) -> int:
        """One part; returns the next example's index (examples alternate voices)."""
        self.say("grammar", NARRATOR, NARRATOR_LANG, part.say, pause_after=self.cfg.gap_s)
        if not part.example:
            return n
        # An example from the dialog keeps its speaker's voice: a whole line also its
        # context, a part of one ("¿Para cuándo la necesita?") just the voice.
        example = self.language.strip_punct(part.example).lower()
        dialog = self.script.dialog
        whole = next(
            (i for i, d in enumerate(dialog) if d.text.strip() == part.example.strip()), None
        )
        inside = [
            i for i, d in enumerate(dialog) if example in self.language.strip_punct(d.text).lower()
        ]
        voice = voices[n % len(voices)]
        context = NO_CONTEXT
        if whole is not None:
            voice = self.script.speaker(dialog[whole].speaker).voice_role
            context = self.line_context(whole)
        elif example and len({dialog[i].speaker for i in inside}) == 1:
            voice = self.script.speaker(dialog[inside[0]].speaker).voice_role
        self.say(
            "grammar_example", voice, self.lang, part.example,
            pause_after=GRAMMAR_EXAMPLE_PAUSE_S, context=context,
        )  # fmt: skip
        if part.example_en:
            self.say(
                "grammar", NARRATOR, NARRATOR_LANG, part.example_en, pause_after=self.cfg.line_gap_s
            )
        return n + 1

    # -- recall scheduling ---------------------------------------------------

    def schedule_recalls(self, line_index: int) -> None:
        if not self.cfg.in_lesson_recall:
            return
        line = self.script.dialog[line_index]
        voice = self.script.speaker(line.speaker).voice_role
        for interval in self.cfg.recall_intervals_s:
            self.pending.append(
                _Recall(self.clock + interval, line_index, line.translation, line.text, voice)
            )
        self.pending.sort(key=lambda r: r.due_s)

    def maybe_recall(self, limit: int = 1) -> None:
        """At an insertion point, fire up to `limit` recalls that are due.

        A line is never recalled twice at one insertion point; after a recall,
        any of that line's other entries that have already come due are dropped
        (the recall just served them).
        """
        fired: set[int] = set()
        while len(fired) < limit:
            due = [
                p
                for p in self.pending
                if p.due_s <= self.clock
                and p.line_index not in fired
                and p.line_index != self.last_recalled  # never the same line twice in a row
            ]
            if not due:
                break
            r = due[0]
            self.pending.remove(r)
            self.do_recall(r)
            fired.add(r.line_index)
            self.pending = [
                p
                for p in self.pending
                if not (p.line_index == r.line_index and p.due_s <= self.clock)
            ]

    def do_recall(self, r: _Recall) -> None:
        self.prompt_then_answer(
            "recall", NARRATOR, NARRATOR_LANG, self.recall_phrase(r.prompt_en), r.voice, r.answer
        )
        self.recalled_lines.add(r.line_index)
        self.last_recalled = r.line_index

    def recall_phrase(self, english: str) -> str:
        if not self.cfg.guideposts:
            return english
        templates = (
            "How do you say: {}",
            "Say: {}",
            "Do you remember how to say: {}",
            "How would you say: {}",
        )
        t = templates[self._phrase_i % len(templates)]
        self._phrase_i += 1
        return t.format(english)

    def flush_recalls(self) -> None:
        """Final consolidation: one more recall of each line still pending."""
        seen: set[int] = set()
        remaining = sorted(
            self.pending, key=lambda r: (r.line_index == self.last_recalled, r.line_index)
        )
        self.pending = []
        for r in remaining:
            if r.line_index in seen:
                continue
            seen.add(r.line_index)
            self.do_recall(r)


# ---------------------------------------------------------------------------
# Lesson structure


def _practice_voices(script: LessonScript) -> list[VoiceRole]:
    voices: list[VoiceRole] = []
    for s in script.speakers:
        if s.voice_role != NARRATOR and s.voice_role not in voices:
            voices.append(s.voice_role)
    return voices or ["female_1"]


def build_timeline(
    script: LessonScript,
    cfg: LessonConfig | None = None,
    duration_of: DurationFn = estimate_duration,
) -> Timeline:
    cfg = cfg or LessonConfig()
    if script.extra is not None:
        return build_extra_timeline(script, cfg, duration_of)
    b = _Builder(script=script, cfg=cfg, duration_of=duration_of)
    voices = _practice_voices(script)
    lang = script.lang
    lng = get_language(lang)

    def line_voice(i: int) -> VoiceRole:
        return script.speaker(script.dialog[i].speaker).voice_role

    # 1. Introduction, opened by the intro sting
    b.chapter("Introduction")
    if cfg.intro_sting:
        b.sting(sting_intro(cfg.sting), gap_after=cfg.sting_gap_s)
    b.narrate(f"{script.title}.")
    b.narrate(script.setting)
    b.clock += cfg.section_gap_s / 2

    # 2. Dialog at natural speed
    b.chapter("Listen")  # no signpost: the English intro leads straight into the dialog
    for i, line in enumerate(script.dialog):
        b.say(
            "dialog", line_voice(i), lang, line.text, pause_after=cfg.line_gap_s,
            context=b.line_context(i),
        )  # fmt: skip
    b.clock += cfg.section_gap_s
    if cfg.grammar_audio == "after_dialog":
        b.grammar(voices)

    # 3. Build-up, line by line, with recall woven in
    b.section(
        "Line by line",
        "Now let's build it up, line by line. Repeat each phrase after the speaker.",
    )
    # New word -> the ways it has been said so far. A word is introduced before the first
    # line with it, as that line reads it, and again before a line that reads it another
    # way (Japanese 人: じん in アメリカ人, then ひと in あの人).
    introduced: dict[int, list[str]] = {}
    for i, line in enumerate(script.dialog):
        voice = line_voice(i)
        name = script.speaker(line.speaker).name
        if cfg.line_translations:
            b.narrate(f"{name} says: {line.translation}")
        elif i:
            b.clock += cfg.line_gap_s  # audible break between lines instead

        for w_i, word in enumerate(script.new_words):
            if not cfg.introduce_new_words:
                break
            forms: list[str | None] = [word.form or "", word.lemma]
            if not lng.has_word(forms, line.text):
                continue
            said = introduced.setdefault(w_i, [])
            for spoken in lng.spoken_word(word.form or word.lemma, line.text, line.pinyin or ""):
                if spoken in said:
                    continue
                if said:
                    b.narrate(f"Here, '{word.gloss}' is said")
                else:
                    b.narrate(f"The word for '{word.gloss}' is")
                said.append(spoken)
                b.repeat_after_me(voice, spoken, cfg.buildup_rate)

        starts = buildup_starts(line.text, cfg.max_buildup_steps, lang, line.chunks)
        frags = buildup_fragments(line.text, cfg.max_buildup_steps, lang, line.chunks)
        around = b.line_context(i)
        if len(frags) > 1:
            # Hear the whole line once, with a pause to try it, before building it up.
            pause = b.learner_pause_for(voice, line.text, context=around)
            b.say("preview", voice, lang, line.text, pause_after=pause, context=around)
        for start, frag in zip(starts, frags[:-1], strict=True):
            cut = SpeechContext(slice_of=line.text, slice_from=start)
            b.repeat_after_me(voice, frag, cfg.buildup_rate, cut)
        if len(frags) > 1:
            b.guide("Now the whole line.")
        b.repeat_after_me(voice, line.text, context=around)

        b.maybe_recall(limit=2)
        b.schedule_recalls(i)

    leftover = [w for w_i, w in enumerate(script.new_words) if w_i not in introduced]
    if leftover and cfg.introduce_new_words:
        b.guide("A few more words.")
        for word in leftover:
            b.narrate(f"The word for '{word.gloss}' is")
            b.repeat_after_me(voices[0], word.form or word.lemma, cfg.buildup_rate)
    b.maybe_recall(limit=2)
    b.clock += cfg.section_gap_s

    # 4. Dialog with pauses (shadowing)
    b.section("Your turn", "Now the whole conversation again. Say each line after you hear it.")
    for i, line in enumerate(script.dialog):
        pause = b.learner_pause_for(line_voice(i), line.text, context=b.line_context(i))
        b.say(
            "shadow", line_voice(i), lang, line.text, pause_after=pause, context=b.line_context(i)
        )
    b.maybe_recall(limit=2)
    b.clock += cfg.section_gap_s

    # 4b. The grammar, explained right before it's drilled (FSI notes precede drills)
    if cfg.grammar_audio == "before_drills":
        b.grammar(voices)

    # 5. Substitution drills: noun drills (genders, measure words), then swap-a-word
    # (simple, progressive, replacement), then person-number
    subs = [d.in_lesson_order(script.id) for d in script.drills if isinstance(d, SubstitutionDrill)]
    noun = lng.noun_drill
    swaps = [d for d in subs if d.mode not in (noun.mode, "person_number")]
    swap_signpost = (
        "Now swap in a new word. Each word changes the sentence you just said. "
        "Say the new sentence before you hear it."
    )
    if any(d.mode == "replacement" for d in swaps):
        swap_signpost = (
            "Now swap in a new word. Each word changes the sentence you just said, and "
            "whatever goes with it changes too. Say the new sentence before you hear it."
        )
    sections = [
        (noun.chapter, noun.signpost, [d for d in subs if d.mode == noun.mode]),
        ("Swap a word", swap_signpost, swaps),
        (
            "Change the person",
            "Now change who it's about. Say the sentence for each person before you hear it.",
            [d for d in subs if d.mode == "person_number"],
        ),
    ]
    d_i = 0
    for chapter, signpost, drills in sections:
        if not drills:
            continue
        b.section(chapter, signpost)
        for drill in drills:
            voice = voices[d_i % len(voices)]
            d_i += 1
            b.guide("Practice this sentence.")
            b.repeat_after_me(voice, drill.model)
            for item in drill.items:
                # A bare cue word, heard after the model sentence, is voiced in the
                # lesson's language.
                b.prompt_then_answer(
                    "drill_cue", voice, lang, item.cue, voice, item.answer,
                    prompt_context=SpeechContext(previous=drill.model),
                )  # fmt: skip
                b.maybe_recall(limit=1)
            b.clock += cfg.line_gap_s
        b.clock += cfg.section_gap_s

    # 5b. Transformation drills (FSI): hear a sentence, say it in the other form
    transforms = [d for d in script.drills if isinstance(d, TransformationDrill)]
    if transforms:
        b.section("Change it", "Now change each sentence. Say the new one before you hear it.")
        for drill in transforms:
            voice = voices[d_i % len(voices)]
            d_i += 1
            b.narrate(drill.instruction_en, pause_after=cfg.step_gap_s)
            for item in drill.items:
                b.prompt_then_answer("drill_cue", voice, lang, item.given, voice, item.answer)
                b.maybe_recall(limit=1)
            b.clock += cfg.line_gap_s
        b.clock += cfg.section_gap_s

    # 5c. Response drills (FSI): a question, a pause to answer, then the model answer
    responses = [d for d in script.drills if isinstance(d, ResponseDrill)]
    if responses:
        b.section(
            "Answer the question",
            "Now answer each question with a whole sentence, before you hear the answer.",
        )
        for drill in responses:
            asker = voices[d_i % len(voices)]
            answerer = voices[(d_i + 1) % len(voices)]
            d_i += 1
            if drill.kind == "answer_no":
                b.narrate("This time, answer no.", pause_after=cfg.step_gap_s)
            for item in drill.items:
                if item.cue:
                    b.say("drill_cue", asker, lang, item.question, pause_after=cfg.line_gap_s)
                    b.prompt_then_answer("drill_cue", asker, lang, item.cue, answerer, item.answer)
                else:
                    b.prompt_then_answer(
                        "drill_cue", asker, lang, item.question, answerer, item.answer
                    )
                b.maybe_recall(limit=1)
            b.clock += cfg.line_gap_s
        b.clock += cfg.section_gap_s

    # 6. Translation drills: variations on a model sentence (FSI), groups of prompts
    # sharing one structure, then review groups on earlier points
    trans = [d for d in script.drills if isinstance(d, TranslationDrill)]
    order = {"variation": 0, "pattern": 1, "review": 2}
    trans.sort(key=lambda d: order[d.kind])
    if trans:
        lang_name = lng.name
        b.section(f"Say it in {lang_name}", f"Now say these in {lang_name}.")
        n = 0
        for drill in trans:
            if drill.kind == "variation" and drill.model:
                b.guide("Practice this sentence.")
                b.repeat_after_me(voices[n % len(voices)], drill.model)
            for item in drill.items:
                voice = voices[n % len(voices)]
                n += 1
                b.prompt_then_answer(
                    "drill_cue", NARRATOR, NARRATOR_LANG, item.prompt_en, voice, item.answers[0]
                )
                b.maybe_recall(limit=1)
            b.clock += cfg.line_gap_s
        b.clock += cfg.section_gap_s

    # 7. Review: earlier lessons (minus what this lesson already practiced), then a final
    # pass over today's lines
    review = script.review_to_prompt()
    if review or b.pending:
        b.section("Review", "A few phrases from earlier lessons.")
        if review:
            for r_i, item in enumerate(review):
                b.prompt_then_answer(
                    "review",
                    NARRATOR,
                    NARRATOR_LANG,
                    b.recall_phrase(item.prompt_en),
                    voices[r_i % len(voices)],
                    item.answer,
                )
        if b.pending:
            b.guide("And from today's conversation.")
            b.flush_recalls()
        b.clock += cfg.section_gap_s

    # 8. Final listening
    # Faster than the voices' own speed, toward native rate: each voice is sped up by
    # target / its measured syllable rate (languages with a syllable counter; capped at
    # max_tempo), either by stretching the normal clip or by asking the provider for a
    # faster rate. The target defaults to the language's (Spanish 7.0, Chinese 4.7).
    tempo: dict[str, float] = {}
    target = cfg.final_listen_syllables_per_s
    if target is None:
        target = lng.final_listen_syllables_per_s
    if target:
        for voice, rate in dialog_rates(b.segments, lang).items():
            ratio = target / rate
            tempo[voice] = round(min(cfg.max_tempo, max(1.0, ratio)), 2)
    b.section("Listen again", "One last listen. Notice how much more you catch now.")
    for i, line in enumerate(script.dialog):
        voice = line_voice(i)
        speed = tempo.get(voice, 1.0)
        if cfg.tempo_method == "provider":
            b.say(
                "dialog", voice, lang, line.text, rate=speed, pause_after=cfg.line_gap_s,
                context=b.line_context(i),
            )  # fmt: skip
        else:
            b.say(
                "dialog", voice, lang, line.text, tempo=speed, pause_after=cfg.line_gap_s,
                context=b.line_context(i),
            )  # fmt: skip
    if cfg.grammar_audio == "end" and script.grammar_spoken is not None:
        b.clock += cfg.section_gap_s - cfg.line_gap_s
        b.grammar(voices)
    b.guide(f"That's the end of this lesson: {script.title}.", pause_after=0.0)
    if cfg.outro_sting:
        # The final line's gap, a little more, then the outro sting closes the episode.
        b.clock += cfg.sting_gap_s
        b.sting(sting_outro(cfg.sting))

    return Timeline(
        lesson_id=script.id,
        segments=b.segments,
        chapters=b.chapters,
        duration_s=round(b.clock, 3),
        stings=b.stings,
    )


def build_extra_timeline(
    script: LessonScript,
    cfg: LessonConfig | None = None,
    duration_of: DurationFn = estimate_duration,
) -> Timeline:
    """Extra listening (extras.py): the intro, each new word once (its English from the
    narrator, then the word in a native voice), then the story or dialog straight through
    at the voices' own speed. No build-up, no pauses to speak, no drills."""
    cfg = cfg or LessonConfig()
    assert script.extra is not None
    b = _Builder(script=script, cfg=cfg, duration_of=duration_of)
    voices = _practice_voices(script)
    lang = script.lang

    b.chapter("Introduction")
    if cfg.intro_sting:
        b.sting(sting_intro(cfg.sting), gap_after=cfg.sting_gap_s)
    b.narrate(f"Extra listening. {script.title}.")
    b.narrate(script.setting)
    if script.new_words:
        b.clock += cfg.section_gap_s / 2
        b.chapter("New words")
        b.narrate("A few new words first." if len(script.new_words) > 1 else "One new word first.")
        for w_i, word in enumerate(script.new_words):
            b.narrate(f"The word for '{word.gloss}' is", pause_after=cfg.gap_s)
            b.say(
                "grammar_example", voices[w_i % len(voices)], lang, word.form or word.lemma,
                pause_after=cfg.step_gap_s,
            )  # fmt: skip
    b.clock += cfg.section_gap_s / 2

    b.chapter("Listen")
    for i, line in enumerate(script.dialog):
        voice = script.speaker(line.speaker).voice_role
        b.say(
            "dialog", voice, lang, line.text, pause_after=cfg.line_gap_s, context=b.line_context(i)
        )
    if cfg.outro_sting:
        b.clock += cfg.sting_gap_s
        b.sting(sting_outro(cfg.sting))
    return Timeline(
        lesson_id=script.id,
        segments=b.segments,
        chapters=b.chapters,
        duration_s=round(b.clock, 3),
        stings=b.stings,
    )


def short_clips(timeline: Timeline, lang: str) -> list[tuple[Segment, bool]]:
    """Target-language segments short enough (`Language.short_clip_words`) that a
    multilingual voice may guess the wrong language, each with whether it's spelled like
    an English word ("doctor"). Build-up fragments are left out: they're cut from the
    whole line."""
    lng = get_language(lang)
    out = []
    for seg in timeline.segments:
        if seg.lang != lang or seg.context.slice_of:
            continue
        if lng.is_short_clip(seg.text):
            out.append((seg, lng.is_short_homograph(seg.text)))
    return out
