"""Aligning a learner's recording with the lesson it was made during (recordings.py).

The recording (a Voice Memo, headphones on) holds only the learner's voice and starts at
an unknown moment before the lesson; the lesson may be paused, skipped or played at
another speed. The lesson's timeline (timeline.json) says when every prompt ends and
every answer gap begins, and what the learner should say there. So:

1. **Events** (`events`): every place the learner speaks, in lesson time: an *attempt*
   (a drill cue or review prompt, then the gap, then the model answer: the production
   items that get scored), a *repeat* (a line or build-up fragment to say after the
   speaker) and an *echo* (the pause after a model answer, where many learners repeat
   it). Repeats and echoes are only anchors for the alignment; they're never scored.
2. **Anchors**: each event's expected words against the transcript's utterances
   (words ≤ 0.5 s apart), by token similarity on the best-matching stretch.
3. **Chain** (`align`): the best monotone chain of anchors where the recording's time
   follows the lesson's (rec = offset + k·lesson, k = 1/playback speed) to within
   ~1.5 s; a forward jump in the recording is a pause (penalised), a backward one a skip
   ahead (penalised more). Tried for 1×, 0.8× and 1.2×.
4. **Pieces**: the chain split at the pauses, each with its offset (median) and spread.
   An attempt inside a piece (or ≤ 20 s beyond its ends, with no pause in the way) gets
   that piece's mapping; one between two pieces is matched by content only, else left
   unscored ("alignment uncertain") rather than guessed.
5. **Windows**: the attempt is the speech starting in [gap start − 0.3 s, model answer
   + 0.4 s] in recording time (an utterance that started there runs on); later speech
   up to the next prompt is the echo. Latency = first word − gap start.

Without headphones the lesson itself is in the recording: speech heard while the model
answer plays is counted (`bleed`), and over half the answers heard that way flags the
recording; words inside the lesson's own speech are then left out of the attempts.
"""

from __future__ import annotations

import bisect
import re
import statistics
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from .speech import Word

PROMPT_KINDS = ("drill_cue", "review", "recall")
REPEAT_KINDS = ("preview", "buildup", "shadow")
PLAYBACK_KINDS = ("dialog", "preview", "buildup", "shadow", "drill_cue", "drill_answer")
PLAYBACK_WEIGHT = 0.6
# How much an anchor counts: the attempts are what's scored; the lesson's own voice (no
# headphones) is matched by an echo just as well as by the learner, so it counts less.
WEIGHT = {"attempt": 1.0, "repeat": 0.8, "echo": 0.5, "playback": PLAYBACK_WEIGHT}
SPEEDS = (1.0, 1 / 1.2, 1 / 0.8)  # recording seconds per lesson second
LATENCY = {"attempt": 0.9, "repeat": 0.6, "echo": 0.4, "playback": 0.0}  # onset after gap opens
TOL_S = 1.5  # anchors consistent with each other
PAUSE_PENALTY = 2.0
SKIP_PENALTY = 3.0
EXTEND_S = 20.0  # how far past a piece's last anchor its mapping is trusted
UTTERANCE_GAP_S = 0.5
MIN_SIM = 0.45


@dataclass
class Event:
    kind: str  # attempt | repeat | echo
    seg: int  # timeline segment of the prompt (or of the answer, for an echo)
    section: str
    expected: str
    gap_start: float  # lesson time the learner's turn opens
    gap_end: float  # lesson time the next segment starts
    cue: str = ""
    cue_lang: str = ""
    answer_seg: int | None = None
    answer_start: float = 0.0
    answer_end: float = 0.0
    item: int = 0  # attempts: 1-based production item number


def events(timeline: dict[str, Any]) -> list[Event]:
    segs = timeline["segments"]
    out: list[Event] = []
    item = 0

    def end(s: dict[str, Any]) -> float:
        return float(s["start_s"]) + float(s["duration_s"])

    for i, s in enumerate(segs):
        nxt = segs[i + 1] if i + 1 < len(segs) else None
        pause = float(s.get("pause_after_s") or 0)
        if s["kind"] in PROMPT_KINDS and nxt is not None and nxt["kind"] == "drill_answer":
            item += 1
            out.append(
                Event(
                    "attempt", i, s["chapter"], nxt["text"], end(s), float(nxt["start_s"]),
                    cue=s["text"], cue_lang=s["lang"], answer_seg=i + 1,
                    answer_start=float(nxt["start_s"]), answer_end=end(nxt), item=item,
                )
            )  # fmt: skip
        elif s["kind"] in REPEAT_KINDS and pause > 0.8:
            stop = float(nxt["start_s"]) if nxt else end(s) + pause
            out.append(Event("repeat", i, s["chapter"], s["text"], end(s), stop))
        elif s["kind"] == "drill_answer" and pause > 0.8:
            stop = float(nxt["start_s"]) if nxt else end(s) + pause
            out.append(Event("echo", i, s["chapter"], s["text"], end(s), stop))
    # The lesson's own target-language speech, at its own time: anchors only when the
    # recording picks the lesson up (no headphones), weighted down (PLAYBACK_WEIGHT).
    target = _target_lang(segs)
    for i, s in enumerate(segs):
        if s["kind"] in PLAYBACK_KINDS and s["lang"] == target and len(s["text"].split()) >= 2:
            out.append(Event("playback", i, s["chapter"], s["text"], float(s["start_s"]), end(s)))
    out.sort(key=lambda e: e.gap_start)
    return out


def _target_lang(segs: list[dict[str, Any]]) -> str:
    langs = [s["lang"] for s in segs if s["kind"] == "drill_answer"] or [
        s["lang"] for s in segs if s["kind"] == "dialog"
    ]
    return max(set(langs), key=langs.count) if langs else ""


# -- text similarity -------------------------------------------------------------------

_ONES = "cero uno dos tres cuatro cinco seis siete ocho nueve diez once doce trece catorce " \
    "quince dieciséis diecisiete dieciocho diecinueve veinte veintiuno veintidós veintitrés " \
    "veinticuatro veinticinco veintiséis veintisiete veintiocho veintinueve".split()  # fmt: skip
_TENS = {30: "treinta", 40: "cuarenta", 50: "cincuenta", 60: "sesenta", 70: "setenta",
         80: "ochenta", 90: "noventa"}  # fmt: skip
_HUNDREDS = {100: "ciento", 200: "doscientos", 300: "trescientos", 400: "cuatrocientos",
             500: "quinientos", 600: "seiscientos", 700: "setecientos", 800: "ochocientos",
             900: "novecientos"}  # fmt: skip


def spanish_number(n: int) -> str:
    """0 ≤ n < 1,000,000 in words ("cien", "doscientos cincuenta", "mil quinientos")."""
    if n < 30:
        return _ONES[n]
    if n < 100:
        t, u = divmod(n, 10)
        return _TENS[t * 10] + ("" if not u else " y " + _ONES[u])
    if n == 100:
        return "cien"
    if n < 1000:
        h, r = divmod(n, 100)
        return _HUNDREDS[h * 100] + ("" if not r else " " + spanish_number(r))
    th, r = divmod(n, 1000)
    head = "mil" if th == 1 else spanish_number(th) + " mil"
    return head + ("" if not r else " " + spanish_number(r))


def normalize(text: str, lang: str = "es") -> list[str]:
    """Lowercase tokens without accents or punctuation; digits as words (es)."""
    if lang == "es":
        text = re.sub(
            r"\d{1,6}", lambda m: spanish_number(int(m.group())) if int(m.group()) < 10**6
            else m.group(), text.replace(":00", ""),
        )  # fmt: skip
    text = unicodedata.normalize("NFD", text.lower())
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    if lang in ("zh", "ja"):
        return [c for c in text if c.isalnum()]
    return re.findall(r"[a-zñ0-9']+", text)


def _tok_match(a: str, b: str) -> bool:
    return a == b or (min(len(a), len(b)) >= 3 and SequenceMatcher(None, a, b).ratio() >= 0.75)


def dice(a: list[str], b: list[str]) -> float:
    """Token Dice coefficient with fuzzy token matches, in order (LCS-like)."""
    if not a or not b:
        return 0.0
    # longest common subsequence with fuzzy equality
    prev = [0] * (len(b) + 1)
    for x in a:
        cur = [0] * (len(b) + 1)
        for j, y in enumerate(b, 1):
            cur[j] = prev[j - 1] + 1 if _tok_match(x, y) else max(prev[j], cur[j - 1])
        prev = cur
    return 2 * prev[-1] / (len(a) + len(b))


def best_span(expected: list[str], tokens: list[str]) -> tuple[float, int, int]:
    """The stretch of `tokens` most like `expected`: (similarity, start, end)."""
    n = len(expected)
    best = (0.0, 0, 0)
    for i in range(len(tokens)):
        for j in range(i + max(1, n - 2), min(len(tokens), i + n + 2) + 1):
            s = dice(expected, tokens[i:j])
            if s > best[0]:
                best = (s, i, j)
    return best


# -- utterances and anchors -------------------------------------------------------------


@dataclass
class Utterance:
    words: list[Word]
    tokens: list[str]
    token_word: list[int]  # token index → index into words

    @property
    def start(self) -> float:
        return self.words[0].start


def utterances(words: list[Word], lang: str = "es") -> list[Utterance]:
    out: list[Utterance] = []
    cur: list[Word] = []
    for w in words:
        if cur and w.start - cur[-1].end > UTTERANCE_GAP_S:
            out.append(_utt(cur, lang))
            cur = []
        cur.append(w)
    if cur:
        out.append(_utt(cur, lang))
    return out


def _utt(words: list[Word], lang: str) -> Utterance:
    tokens, owner = [], []
    for i, w in enumerate(words):
        for t in normalize(w.text, lang):
            tokens.append(t)
            owner.append(i)
    return Utterance(words, tokens, owner)


@dataclass
class Anchor:
    event: int
    lesson_t: float  # expected onset, lesson time
    rec_t: float  # matched onset, recording time
    rec_end: float
    sim: float
    utt: int
    kind: str = "attempt"


def anchors(evs: list[Event], utts: list[Utterance], lang: str = "es") -> list[Anchor]:
    out: list[Anchor] = []
    exp = [normalize(e.expected, lang) for e in evs]
    for i, e in enumerate(evs):
        found = []
        for u_i, u in enumerate(utts):
            if not u.tokens:
                continue
            s, a, b = best_span(exp[i], u.tokens)
            if s >= MIN_SIM:
                w0, w1 = u.words[u.token_word[a]], u.words[u.token_word[b - 1]]
                weight = WEIGHT[e.kind]
                found.append(
                    Anchor(i, e.gap_start + LATENCY[e.kind], w0.start, w1.end, s * weight, u_i,
                           e.kind)
                )  # fmt: skip
        found.sort(key=lambda a: -a.sim)
        out += found[:4]
    out.sort(key=lambda a: (a.lesson_t, a.rec_t))
    return out


# -- the chain ---------------------------------------------------------------------------


@dataclass
class Piece:
    anchors: list[Anchor]
    k: float
    offset: float  # rec = offset + k * lesson
    spread: float  # median |residual|, s

    @property
    def lesson_start(self) -> float:
        return self.anchors[0].lesson_t

    @property
    def lesson_end(self) -> float:
        return self.anchors[-1].lesson_t

    def rec(self, lesson_t: float) -> float:
        return self.offset + self.k * lesson_t


def _chain(an: list[Anchor], k: float) -> tuple[float, list[int], list[bool]]:
    """Best chain for speed k: (score, anchor indices, break-before flags)."""
    n = len(an)
    best = [0.0] * n
    back = [-1] * n
    brk = [False] * n
    for a in range(n):
        A = an[a]
        best[a] = A.sim
        for b in range(a):
            B = an[b]
            if B.event == A.event or B.lesson_t >= A.lesson_t or A.rec_t < B.rec_end - 0.1:
                continue
            delta = (A.rec_t - B.rec_t) - k * (A.lesson_t - B.lesson_t)
            tol = TOL_S + 0.01 * (A.lesson_t - B.lesson_t)
            if abs(delta) <= tol:
                gain, is_break = 0.3, False
            elif delta > tol:
                gain, is_break = -PAUSE_PENALTY, True
            else:
                gain, is_break = -SKIP_PENALTY, True
            score = best[b] + gain + A.sim
            if score > best[a]:
                best[a], back[a], brk[a] = score, b, is_break
    if not n:
        return 0.0, [], []
    end = max(range(n), key=best.__getitem__)
    path, breaks = [], []
    while end >= 0:
        path.append(end)
        breaks.append(brk[end])
        end = back[end]
    path.reverse()
    breaks.reverse()
    return best[path[-1]], path, breaks


def _pieces(an: list[Anchor], path: list[int], breaks: list[bool], k: float) -> list[Piece]:
    groups: list[list[Anchor]] = []
    for idx, is_break in zip(path, breaks, strict=True):
        if is_break or not groups:
            groups.append([])
        groups[-1].append(an[idx])
    out = []
    for g in groups:
        offsets = [a.rec_t - k * a.lesson_t for a in g]
        # The offset from the attempts when there are a few (their latency is the one
        # the windows assume); echoes and the lesson's own voice sit a little off it.
        own = [o for a, o in zip(g, offsets, strict=True) if a.kind == "attempt"]
        off = statistics.median(own if len(own) >= 3 else offsets)
        spread = statistics.median([abs(o - off) for o in offsets])
        out.append(Piece(g, k, off, spread))
    return out


@dataclass
class Alignment:
    k: float = 1.0
    pieces: list[Piece] = field(default_factory=list)
    score: float = 0.0
    anchors_used: int = 0

    def mappings(self, lesson_t: float) -> list[tuple[Piece, float]]:
        """The pieces that may cover this lesson time, with a confidence for each."""
        out = []
        for i, p in enumerate(self.pieces):
            prev_end = self.pieces[i - 1].lesson_end if i else float("-inf")
            next_start = (
                self.pieces[i + 1].lesson_start if i + 1 < len(self.pieces) else float("inf")
            )
            if p.lesson_start <= lesson_t <= p.lesson_end:
                conf = 1.0 if len(p.anchors) >= 3 else 0.6
            elif p.lesson_end < lesson_t <= min(p.lesson_end + EXTEND_S, next_start):
                conf = 0.7 if lesson_t < next_start else 0.0
            elif max(p.lesson_start - EXTEND_S, prev_end) <= lesson_t < p.lesson_start:
                conf = 0.7
            else:
                continue
            if p.spread > 1.0:
                conf *= 0.6
            out.append((p, conf))
        return out


def align(evs: list[Event], words: list[Word], lang: str = "es") -> Alignment:
    """The best chain over the candidate speeds. Each step of a chain only checks its
    neighbour, so a wrong speed can creep along with a regular lesson; the pieces'
    spread (anchors' distance from their piece's offset) decides between speeds."""
    utts = utterances(words, lang)
    an = anchors(evs, utts, lang)
    best, best_adj = Alignment(), float("-inf")
    for k in SPEEDS:
        score, path, breaks = _chain(an, k)
        if not path:
            continue
        pieces = _pieces(an, path, breaks, k)
        drift = sum(min(abs(a.rec_t - p.rec(a.lesson_t)), 3.0) for p in pieces for a in p.anchors)
        adj = score - 0.5 * drift
        if adj > best_adj:
            best, best_adj = Alignment(k, pieces, score, len(path)), adj
    return best


# -- the attempts -----------------------------------------------------------------------


@dataclass
class Attempt:
    event: Event
    status: str  # aligned | uncertain
    confidence: float = 0.0
    gap_start_rec: float | None = None
    said: str = ""  # the attempt's words
    words: list[Word] = field(default_factory=list)
    echo: str = ""  # repeated after the model answer
    latency_s: float | None = None
    stt_conf: float | None = None
    peak_db: float | None = None
    speechlike: bool = False  # loud enough to be speech, whatever was recognised
    sim: float = 0.0  # attempt vs the expected answer

    def to_dict(self) -> dict[str, Any]:
        e = self.event
        return {
            "item": e.item, "section": e.section, "cue": e.cue, "cue_lang": e.cue_lang,
            "expected": e.expected, "lesson_gap_s": round(e.gap_start, 2),
            "alignment": self.status, "confidence": round(self.confidence, 2),
            "rec_gap_s": None if self.gap_start_rec is None else round(self.gap_start_rec, 2),
            "said": self.said, "echo": self.echo,
            "latency_s": None if self.latency_s is None else round(self.latency_s, 2),
            "stt_conf": self.stt_conf, "peak_db": self.peak_db, "speechlike": self.speechlike,
            "sim": round(self.sim, 2),
        }  # fmt: skip


def _words_in(words: list[Word], starts: list[float], a: float, b: float) -> list[Word]:
    return words[bisect.bisect_left(starts, a) : bisect.bisect_left(starts, b)]


@dataclass
class Result:
    alignment: Alignment
    attempts: list[Attempt]
    bleed: float  # share of model answers heard while they played
    noise_floor_db: float | None
    speech_db: float | None

    @property
    def bleeding(self) -> bool:
        return self.bleed > 0.5


def attempts(
    evs: list[Event],
    words: list[Word],
    timeline: dict[str, Any],
    level: list[float] | None = None,
    frame_s: float = 0.1,
    lang: str = "es",
    min_confidence: float = 0.5,
) -> Result:
    al = align(evs, words, lang)
    starts = [w.start for w in words]
    segs = timeline["segments"]
    floor = speech = None
    inside: list[bool] = []
    if level:
        # noise: the median frame away from any recognised word; speech: inside words
        inside = [False] * len(level)
        for w in words:
            for f in range(
                max(0, int((w.start - 0.3) / frame_s)),
                min(len(level), int((w.end + 0.3) / frame_s) + 1),
            ):
                inside[f] = True
        quiet = sorted(x for x, i in zip(level, inside, strict=True) if not i)
        loud = sorted(
            level[f]
            for w in words
            for f in range(
                max(0, int(w.start / frame_s)), min(len(level), int(w.end / frame_s) + 1)
            )
        )
        ordered = sorted(level)
        floor = quiet[len(quiet) // 2] if quiet else ordered[int(len(ordered) * 0.2)]
        speech = loud[len(loud) // 2] if loud else ordered[int(len(ordered) * 0.97)]

    def peak(a: float, b: float) -> float | None:
        if not level:
            return None
        frames = level[max(0, int(a / frame_s)) : max(0, int(b / frame_s)) + 1]
        return max(frames) if frames else None

    def speechlike(a: float, b: float) -> bool:
        """Loud enough for long enough to be a voice, against the noise around it (wind
        gusts come and go; a fixed floor calls them speech)."""
        if not level or floor is None:
            return False
        lo, hi = max(0, int(a / frame_s)), min(len(level), int(b / frame_s) + 1)
        span = int(10 / frame_s)
        around = sorted(
            level[f] for f in range(max(0, lo - span), min(len(level), hi + span)) if not inside[f]
        )
        local = around[len(around) // 2] if around else floor
        run = best = 0
        for f in range(lo, hi):
            run = run + 1 if level[f] > local + 10 else 0
            best = max(best, run)
        return best * frame_s >= 0.4

    # Lesson speech in the recording (no headphones): model answers heard as they play.
    heard = total = 0
    playing: list[tuple[float, float]] = []
    for e in evs:
        if e.kind != "attempt":
            continue
        maps = al.mappings(e.answer_start)
        if not maps:
            continue
        p = max(maps, key=lambda m: m[1])[0]
        a, b = p.rec(e.answer_start), p.rec(e.answer_end)
        total += 1
        during = _words_in(words, starts, a - 0.1, b)
        if (
            during
            and dice(normalize(e.expected, lang), normalize(" ".join(w.text for w in during), lang))
            >= 0.6
        ):
            heard += 1
    bleed = heard / total if total else 0.0
    if bleed > 0.5:
        for p in al.pieces:
            for s in segs:
                if s["kind"] != "narration" and s["lang"]:
                    t0, t1 = float(s["start_s"]), float(s["start_s"]) + float(s["duration_s"])
                    if p.lesson_start - EXTEND_S <= t0 <= p.lesson_end + EXTEND_S:
                        playing.append((p.rec(t0), p.rec(t1)))
        playing.sort()

    def during_playback(w: Word) -> bool:
        """The word overlaps the lesson's own speech (with a little slack: recognised
        words' edges are loose)."""
        i = bisect.bisect_right(playing, (w.end + 0.2, float("inf"))) - 1
        while i >= 0 and playing[i][1] > w.start - 3.0:
            if playing[i][0] - 0.2 <= w.end and w.start <= playing[i][1] + 0.2:
                mid = (w.start + w.end) / 2
                if playing[i][0] - 0.2 <= mid <= playing[i][1] + 0.2:
                    return True
            i -= 1
        return False

    out: list[Attempt] = []
    for e in evs:
        if e.kind != "attempt":
            continue
        options = []
        for p, conf in al.mappings(e.gap_start):
            if conf <= 0:
                continue
            options.append(
                (p, conf, _window(e, p, words, starts, lang, during_playback if playing else None))
            )
        if not options:
            out.append(Attempt(e, "uncertain"))
            continue
        if len(options) > 1:
            # between two pieces (a pause somewhere): only content can decide
            options.sort(key=lambda o: -o[2][2])
            p, conf, win = options[0]
            if win[2] < 0.5 or (len(options) > 1 and options[1][2][2] >= win[2] - 0.1):
                out.append(Attempt(e, "uncertain", confidence=0.3))
                continue
            conf = min(conf, 0.7)
        else:
            p, conf, win = options[0]
        g = p.rec(e.gap_start)
        att_words, echo_words, sim = win
        att = Attempt(e, "aligned", conf, g, " ".join(w.text for w in att_words), att_words,
                      " ".join(w.text for w in echo_words), sim=sim)  # fmt: skip
        if att_words:
            att.latency_s = max(-0.5, att_words[0].start - g)
            att.stt_conf = round(min(w.conf for w in att_words), 3)
        a_end = p.rec(e.answer_start) + 0.6
        loud = peak(g, a_end)
        att.peak_db = None if loud is None else round(loud, 1)
        att.speechlike = speechlike(g, a_end)
        if conf < min_confidence:
            att.status = "uncertain"
        out.append(att)
    return Result(al, out, bleed, floor, speech)


def _window(e: Event, p: Piece, words: list[Word], starts: list[float], lang: str,
            skip: Any) -> tuple[list[Word], list[Word], float]:  # fmt: skip
    """(attempt words, echo words, similarity of the attempt to the expected answer)."""
    g, a = p.rec(e.gap_start), p.rec(e.answer_start)
    # an answer may run on through the model answer and most of the pause after it
    stop = p.rec(e.gap_end if e.answer_end == 0 else e.answer_end) + 1.2
    nxt = p.rec(e.answer_end) + 2.5
    lead = 0.1 if skip else -0.3  # with the lesson audible, its cue's last word is right there
    att = [w for w in _words_in(words, starts, g + lead, a + 0.4) if not (skip and skip(w))]
    # Words that continue an utterance begun before the window (an echo of the last
    # answer running into this gap) aren't this attempt: keep the run from where it
    # best matches the expected answer, else drop its first words.
    if att:
        i = bisect.bisect_left(starts, att[0].start)
        if (
            i > 0
            and att[0].start - words[i - 1].end <= UTTERANCE_GAP_S
            and words[i - 1].start < g - 0.3
        ):
            toks, owner = [], []
            for n, w in enumerate(att):
                for t in normalize(w.text, lang):
                    toks.append(t)
                    owner.append(n)
            s, a0, _ = best_span(normalize(e.expected, lang), toks)
            if s >= 0.35 and owner:
                att = att[owner[a0] :]
            else:
                att = [w for w in att if w.start >= g + 0.4]
    if att:  # an utterance that started in the gap runs on
        i = bisect.bisect_left(starts, att[-1].start) + 1
        while (
            i < len(words)
            and words[i].start - words[i - 1].end <= UTTERANCE_GAP_S
            and words[i].start < stop
        ):
            if not (skip and skip(words[i])):
                att.append(words[i])
            i += 1
    after = att[-1].end if att else a + 0.6
    echo = [w for w in _words_in(words, starts, max(after, a + 0.6), nxt)
            if w not in att and not (skip and skip(w))]  # fmt: skip
    sim = dice(normalize(e.expected, lang), normalize(" ".join(w.text for w in att), lang))
    return att, echo, sim
