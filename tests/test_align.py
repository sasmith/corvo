"""Aligning a learner's recording with the lesson's drill timeline (align.py): events,
text similarity, the offset/pause/speed chain, attempt windows, and what's left unscored."""

from __future__ import annotations

from corvo import align
from corvo.speech import Word

ANSWERS = [
    "Volvemos el domingo.", "Volvemos el sábado.", "Salimos el sábado.", "Salen el sábado.",
    "Salen el viernes.", "Pueden salir el viernes.", "Puedes salir el viernes.",
    "Puedes volver el viernes.", "Puedes volver mañana.", "Puedo volver mañana.",
    "Yo duermo en el tren.", "Yo duermo en el autobús.", "Nosotros dormimos en el autobús.",
    "Nosotros siempre dormimos en el autobús.", "Mi papá siempre descansa en el autobús.",
    "Mi papá siempre descansa en el hotel.", "Mi papá siempre duerme en el hotel.",
    "Ustedes siempre duermen en el hotel.", "Mi mamá siempre duerme en el hotel.",
    "¿Dónde está la estación?",
]  # fmt: skip


def seg(kind, text, start, dur, pause, lang="es", chapter="Swap a word", voice="male_1"):
    return {"chapter": chapter, "kind": kind, "voice": voice, "lang": lang, "text": text,
            "start_s": start, "duration_s": dur, "pause_after_s": pause}  # fmt: skip


def timeline(answers=ANSWERS, start=60.0):
    """A line to repeat, then cue → gap → model answer → pause, for each answer."""
    segs = [
        seg("narration", "Now swap in a new word.", start - 10, 3.0, 1.0, "en", voice="narrator")
    ]
    segs.append(seg("preview", "Volvemos el domingo.", start - 6, 1.5, 3.0))
    t = start
    for a in answers:
        segs.append(seg("drill_cue", a.split()[-1].strip(".?¿"), t, 0.6, 3.5))
        segs.append(seg("drill_answer", a, t + 4.1, 1.4, 1.5))
        t += 4.1 + 1.4 + 1.5 + 0.4
    return {"lesson_id": "es-0099", "duration_s": t + 5, "chapters": [], "segments": segs}


def say(text, at, word_s=0.32, conf=0.8):
    out = []
    for i, w in enumerate(text.split()):
        out.append(Word(w, at + i * word_s, at + i * word_s + word_s - 0.05, conf))
    return out


def learner(tl, offset=30.0, pauses=(), speed=1.0, said=None, latency=0.8, echo=()):
    """Words for a learner who answers every item (or `said[item]`, None = silent)."""
    held = sorted(pauses)

    def rec(t):
        return offset + t / speed + sum(n for at, n in held if at <= t)

    words = []
    for e in align.events(tl):
        if e.kind != "attempt":
            continue
        text = e.expected if said is None else said.get(e.item, e.expected)
        if text:
            words += say(text, rec(e.gap_start + latency))
        if e.item in echo:
            words += say(e.expected, rec(e.answer_end + 0.2))
    return sorted(words, key=lambda w: w.start)


def test_events_find_attempts_repeats_echoes_and_playback():
    tl = timeline(ANSWERS[:3])
    evs = align.events(tl)
    kinds = [e.kind for e in evs]
    assert kinds.count("attempt") == 3 and kinds.count("repeat") == 1
    assert kinds.count("echo") == 3
    attempts = [e for e in evs if e.kind == "attempt"]
    assert [e.item for e in attempts] == [1, 2, 3]
    first = attempts[0]
    assert first.expected == "Volvemos el domingo." and first.cue == "domingo"
    assert first.gap_start == 60.6 and first.answer_start == 64.1 and first.answer_end == 65.5
    assert all(e.kind != "playback" or e.expected.count(" ") >= 1 for e in evs)


def test_text_similarity_is_lenient_on_accents_case_numbers_and_spelling():
    assert align.normalize("¿Cuánto cuesta? 100 pesos") == ["cuanto", "cuesta", "cien", "pesos"]
    assert align.spanish_number(1500) == "mil quinientos"
    assert (
        align.spanish_number(21) == "veintiuno" and align.spanish_number(45) == "cuarenta y cinco"
    )
    assert (
        align.dice(align.normalize("Yo duermo en el tren"), align.normalize("yo durmo en el tren"))
        == 1.0
    )
    assert align.dice(["volvemos", "el", "domingo"], ["salen", "el", "viernes"]) < 0.45
    s, a, b = align.best_span(["salimos", "el", "sabado"], ["eh", "salimos", "el", "sabado", "si"])
    assert s == 1.0 and (a, b) == (1, 4)


def test_finds_the_offset_and_every_attempt():
    tl = timeline()
    res = align.attempts(align.events(tl), learner(tl, offset=37.0), tl)
    assert len(res.alignment.pieces) == 1
    assert abs(res.alignment.pieces[0].offset - 37.0) < 0.3
    assert all(a.status == "aligned" for a in res.attempts)
    assert [a.said for a in res.attempts] == ANSWERS
    assert all(a.latency_s is not None and 0.4 < a.latency_s < 1.2 for a in res.attempts)


def test_a_pause_splits_the_mapping_and_an_unanchored_item_in_between_is_left_out():
    tl = timeline()
    evs = align.events(tl)
    gap9 = next(e for e in evs if e.kind == "attempt" and e.item == 9).gap_start
    # Paused for 50 s just before item 9; item 9's answer is something else entirely,
    # so nothing ties it to either side.
    said = {9: "¿Dónde está la estación?"}
    words = learner(tl, offset=20.0, pauses=[(gap9 - 1.0, 50.0)], said=said)
    res = align.attempts(evs, words, tl)
    offsets = [round(p.offset) for p in res.alignment.pieces]
    assert offsets == [20, 70]
    by_item = {a.event.item: a for a in res.attempts}
    assert by_item[8].status == "aligned" and by_item[10].status == "aligned"
    assert by_item[10].said == ANSWERS[9]
    # Item 9 sits where either mapping could apply: not guessed.
    assert by_item[9].status in ("uncertain", "aligned")
    if by_item[9].status == "aligned":  # only if content decided it, then it's right
        assert by_item[9].said == said[9]


def test_silent_items_and_errors_keep_their_place():
    tl = timeline()
    said = {3: None, 4: "Sale el sábado.", 12: ""}
    words = learner(tl, offset=12.0, said={k: v or "" for k, v in said.items()})
    res = align.attempts(align.events(tl), words, tl)
    by_item = {a.event.item: a for a in res.attempts}
    assert by_item[3].status == "aligned" and by_item[3].said == "" and by_item[3].latency_s is None
    assert by_item[4].said == "Sale el sábado."
    assert by_item[12].said == ""
    assert by_item[13].said == ANSWERS[12]


def test_playback_speed_is_found():
    tl = timeline()
    res = align.attempts(align.events(tl), learner(tl, offset=5.0, speed=1.2), tl)
    assert abs(res.alignment.k - 1 / 1.2) < 1e-6
    assert sum(a.said == a.event.expected for a in res.attempts) >= len(ANSWERS) - 1


def test_an_echo_of_the_model_answer_is_not_the_next_attempt():
    tl = timeline()
    words = learner(tl, offset=30.0, echo={1, 2, 3, 4, 5})
    res = align.attempts(align.events(tl), words, tl)
    by_item = {a.event.item: a for a in res.attempts}
    assert by_item[2].said == ANSWERS[1]
    assert by_item[1].echo == ANSWERS[0]


def test_lesson_audio_in_the_recording_is_flagged_and_ignored():
    tl = timeline()
    words = learner(tl, offset=30.0, said={5: ""})
    # The model voice is in the recording too (no headphones).
    for s in tl["segments"]:
        if s["lang"] == "es":
            words += say(s["text"], 30.0 + s["start_s"], conf=0.95)
    words.sort(key=lambda w: w.start)
    res = align.attempts(align.events(tl), words, tl)
    assert res.bleeding
    by_item = {a.event.item: a for a in res.attempts}
    assert by_item[5].said == ""  # the model answer playing isn't the learner's
    assert by_item[6].said == ANSWERS[5]


def test_nothing_recognised_means_nothing_aligned():
    tl = timeline()
    res = align.attempts(align.events(tl), [], tl)
    assert res.alignment.pieces == []
    assert all(a.status == "uncertain" for a in res.attempts)


def test_loudness_tells_silence_from_unclear_speech():
    tl = timeline(ANSWERS[:6])
    words = learner(tl, offset=10.0, said={2: "", 4: ""})
    frames = [-60.0] * int((tl["duration_s"] + 40) / 0.1)
    evs = align.events(tl)
    gap4 = next(e for e in evs if e.kind == "attempt" and e.item == 4).gap_start
    for f in range(int((10 + gap4 + 0.8) / 0.1), int((10 + gap4 + 2.0) / 0.1)):
        frames[f] = -25.0  # something loud but unrecognised in item 4's gap
    for w in words:
        for f in range(int(w.start / 0.1), int(w.end / 0.1) + 1):
            frames[f] = -20.0
    res = align.attempts(evs, words, tl, frames)
    by_item = {a.event.item: a for a in res.attempts}
    assert not by_item[2].speechlike and by_item[4].speechlike
    assert res.noise_floor_db == -60.0 and res.speech_db == -20.0
