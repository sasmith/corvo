"""Corvo Reader (reader.py, the /reader/* API in aws_lambda.py, extension/logic.js).

Covers lexicon bucketing, target picking and span validation, the translate cache, the
daily cap and the spend cap, reader tokens and the routes' auth, the privacy skip list
(server and extension agree), events, "I know this" and "Add to flashcards".
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from corvo import reader
from corvo.config import Config, ReaderConfig
from corvo.reader import (
    KNOWN,
    LEARNING,
    NEW,
    ReaderError,
    ReaderService,
    bucket_for,
    build_lexicon,
    classify,
    clean_event,
    find_spans,
    host_blocked,
    make_token,
    pick_targets,
    read_token,
    token_user,
)
from corvo.spend import read_spend, stored_course_spend
from corvo.srs import NEW as NEW_CARD
from corvo.srs import REVIEW
from corvo.state import SCHEMA
from corvo.storage import LocalStorage
from tests.test_accounts import KEY, SITE, site, table, token_of  # noqa: F401 (fixtures)
from tests.test_listened import aws, web  # noqa: F401 (fixtures)

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000_000
DAY = 86_400_000
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
MEDIA = "https://x/media/"


# -- a small course in local storage -----------------------------------------------------------

WORDS = [
    # (lemma, gloss, stage, due_seq)
    ("casa", "house", 4, None),  # stage >= 3, no card: known
    ("hermano", "brother", 1, 3),  # learning, due by the lesson schedule
    ("perro", "dog", 0, 9),  # learning, not due
    ("tren", "train", 1, 9),  # card reviewed, stable: known
    ("calle", "street", 1, 9),  # card reviewed, weak: learning + due
    ("mi", "my", 2, 9),  # glue
    ("vivir", "to live", 2, 9),
    ("grande", "big", 3, 9),
]


def _course(tmp_path: Path) -> tuple[Config, LocalStorage]:
    root = tmp_path / "store"
    store = LocalStorage(root)
    cfg = Config.model_validate(
        {"course": "alex-es", "lang": "es", "storage": {"url": str(root)}, "feed": {"prefix": "f"}}
    )
    db_path = tmp_path / "state.db"
    db = sqlite3.connect(db_path)
    db.executescript(SCHEMA)
    db.execute(
        "INSERT INTO lessons (id, lang, title, recorded_at, script_json, lang_seq) "
        "VALUES ('es-0001', 'es', 't', '2026-11-01', '{}', 2)"
    )
    for lemma, gloss, stage, due in WORDS:
        db.execute(
            "INSERT INTO items VALUES (?, 'es', 'word', ?, ?, 1, ?, ?)",
            (f"es:word:{lemma}", lemma, gloss, stage, due),
        )
    db.execute(
        "INSERT INTO items VALUES ('es:phrase:x', 'es', 'phrase', '¿Dónde está la calle?', "
        "'where is the street?', 1, 1, 2)"
    )
    db.execute(
        "INSERT INTO items VALUES ('es:grammar:es.a1.plurals', 'es', 'grammar', "
        "'es.a1.plurals', 'es.a1.plurals', 1, 0, 2)"
    )
    db.commit()
    db.close()
    store.put("courses/alex-es/state.db", db_path.read_bytes())
    entries = [{"id": "es-0001", "files": {"lesson.mp3": 1}}]
    store.put("courses/alex-es/out/manifest.json", json.dumps({"lessons": entries}).encode())
    notes = [
        {"guid": f"g-{w}", "kind": "vocab", "key": w, "item": f"es:word:{w}",
         "fields": {"word": w, "meaning": g, "pos": "NOUN"}, "audio": None}
        for w, g, *_ in WORDS
    ]  # fmt: skip
    doc = {"lesson": "es-0001", "lang": "es", "media": None, "notes": notes}
    store.put("courses/alex-es/out/es-0001/cards.json", json.dumps(doc).encode())
    return cfg, store


def _review(cfg, store, card, grades, start):
    from corvo.reviews import sync

    raw = [
        {"id": f"{card}-{i}", "card": card, "grade": g, "at": start + i * 10 * DAY}
        for i, g in enumerate(grades)
    ]
    sync(cfg, store, raw, now_ms=NOW)


@pytest.fixture
def course(tmp_path):
    cfg, store = _course(tmp_path)
    # tren: easy reviews well spread -> stable; calle: forgotten -> weak
    _review(cfg, store, "g-tren/0", [3, 3, 4, 4], NOW - 60 * DAY)
    _review(cfg, store, "g-calle/0", [3, 1], NOW - 40 * DAY)
    return cfg, store


# -- buckets -------------------------------------------------------------------------------------


def test_bucket_rules():
    kw = {"stage": 0, "exposure_due": False, "recog": None, "r": None, "marked": None,
          "retired": False, "now_ms": NOW}  # fmt: skip
    assert bucket_for(**kw) == (LEARNING, False)
    assert bucket_for(**{**kw, "stage": 3}) == (KNOWN, False)
    assert bucket_for(**{**kw, "exposure_due": True}) == (LEARNING, True)
    assert bucket_for(**{**kw, "stage": 2, "exposure_due": True}) == (LEARNING, False)
    assert bucket_for(**{**kw, "marked": True}) == (KNOWN, False)
    assert bucket_for(**{**kw, "stage": 4, "marked": False}) == (LEARNING, True)
    assert bucket_for(**{**kw, "retired": True}) == (KNOWN, False)
    stable = {"state": REVIEW, "stability": 30.0, "due": NOW + 9 * DAY}
    assert bucket_for(**{**kw, "recog": stable, "r": 0.95}) == (KNOWN, False)
    assert bucket_for(**{**kw, "recog": stable, "r": 0.8}) == (LEARNING, True)
    young = {"state": REVIEW, "stability": 3.0, "due": NOW + DAY}
    assert bucket_for(**{**kw, "recog": young, "r": 0.95}) == (LEARNING, False)
    assert bucket_for(**{**kw, "recog": {**young, "due": NOW - 1}, "r": 0.95}) == (LEARNING, True)
    # a card never reviewed falls back to the lesson stage
    fresh = {"state": NEW_CARD, "stability": 0.0, "due": NOW}
    assert bucket_for(**{**kw, "stage": 3, "recog": fresh, "r": None}) == (KNOWN, False)


def test_lexicon_from_state_cards_and_marks(course):
    cfg, store = course
    lex = build_lexicon(cfg, store, now_ms=NOW)
    by = {e["lemma"]: e for e in lex["items"]}
    assert by["casa"]["bucket"] == KNOWN and "r" not in by["casa"]
    assert by["tren"]["bucket"] == KNOWN and by["tren"]["r"] > 0.85
    assert by["calle"]["bucket"] == LEARNING and by["calle"]["due"]
    assert by["hermano"]["bucket"] == LEARNING and by["hermano"]["due"]
    assert by["perro"]["bucket"] == LEARNING and not by["perro"].get("due")
    assert "¿Dónde está la calle?" not in by  # a dialog line, not a chunk
    assert lex["grammar"] == [{"id": "es.a1.plurals", "title": "Plurals"}]
    assert "la" in lex["function_words"]
    v1 = lex["version"]
    store.put(
        "courses/alex-es/reader/known.json",
        json.dumps({"perro": {"lemma": "perro", "known": True, "at": NOW}}).encode(),
    )
    lex2 = build_lexicon(cfg, store, now_ms=NOW)
    assert {e["lemma"]: e for e in lex2["items"]}["perro"]["bucket"] == KNOWN
    assert lex2["version"] != v1  # the translate cache moves on


# -- picking targets and checking spans ---------------------------------------------------------


def _lex(**buckets):
    items = [{"id": f"es:word:{w}", "lemma": w, "gloss": g, "bucket": b,
              **({"due": True} if d else {})}
             for w, (g, b, d) in buckets.items()]  # fmt: skip
    return {"version": json.dumps(sorted(buckets)), "items": items,
            "function_words": ["el", "la", "los", "las", "un", "una", "de", "y", "en"]}  # fmt: skip


LEX = _lex(
    casa=("house", KNOWN, False),
    hermano=("brother", LEARNING, True),
    perro=("dog", LEARNING, False),
    grande=("big", KNOWN, False),
    mi=("my", KNOWN, False),
    vivir=("to live", KNOWN, False),
)


def test_targets_mix_known_and_learning_skip_names_and_glue_waits_for_density_3():
    text = "My brother lives in a big house with Dog the cat and a dog. Houses are big."
    t2 = pick_targets(text, LEX, 3, density=2)
    assert [t["lemma"] for t in t2] == ["hermano", "vivir", "grande"]
    assert t2[0]["due"] and t2[0]["bucket"] == LEARNING
    allt = pick_targets(text, LEX, 10, density=2)
    assert "mi" not in [t["lemma"] for t in allt]  # glue only from density 3
    assert [t for t in allt if t["lemma"] == "perro"][0]["english"] == "dog"  # not "Dog"
    assert "mi" in [t["lemma"] for t in pick_targets(text, LEX, 10, density=3)]


def test_spans_must_be_in_the_text_in_order_and_whole_words():
    text = "My brother lives in the big house."
    spans = find_spans(text, [
        {"en": "the big house", "tl": "La casa grande", "items": []},
        {"en": "My brother", "tl": "Mi hermano", "items": []},  # before the cursor: dropped
        {"en": "big hous", "tl": "x", "items": []},  # part of a word
        {"en": "not there", "tl": "x", "items": []},
    ])  # fmt: skip
    assert [(s["en"], s["start"], s["tl"]) for s in spans] == [
        ("the big house", 20, "la casa grande")
    ]
    assert reader.match_case("Dogs", "los perros") == "Los perros"
    assert reader.match_case("where", "¿Dónde") == "¿dónde"
    # o -> u before an o sound, even an English one
    figs = "figs or olives, figs or one fig"
    spans = find_spans(figs, [{"en": "or", "tl": "o", "items": []},
                              {"en": "or", "tl": "o", "items": []}])  # fmt: skip
    assert [s["tl"] for s in spans] == ["u", "o"]
    assert reader.euphony("o otras condiciones", "") == "u otras condiciones"
    assert reader.euphony("O hoteles o casas", "") == "U hoteles o casas"
    assert reader.euphony("el oso", "") == "el oso"


def test_but_after_a_negation_is_never_pero():
    river = "Rivers seldom run a straight course, but instead they meander. It rains, but not much."
    spans = find_spans(river, [{"en": "but instead", "tl": "pero en cambio", "items": []}])
    assert spans == []  # seldom … but: sino
    spans = find_spans(river, [{"en": "but", "tl": "pero", "items": []}], [(63, len(river))])
    assert [(s["en"], s["start"]) for s in spans] == [("but", river.index("but not"))]
    # sino is kept; a negation in an earlier sentence doesn't count
    text = "It isn't red. It is big but light, not only red but also blue."
    spans = find_spans(text, [
        {"en": "big but light", "tl": "grande pero ligero", "items": []},
        {"en": "but also blue", "tl": "sino también azul", "items": []},
    ])  # fmt: skip
    assert [s["tl"] for s in spans] == ["grande pero ligero", "sino también azul"]
    assert reader.negated_but("He didn't eat, but she did.", 15, "but", "pero")


def test_translate_prompt_has_the_r12_rules():
    system = reader.translate_system({**LEX, "lang": "es"}, 2, 1)
    assert "sino que" in system and "pero only when the first idea still holds" in system
    assert "junto, solo, mismo" in system and "agrees with" in system
    assert "A missing span is better than a near miss" in system
    assert reader.PROMPT_VERSION == "r12"  # a new version: cached r11 spans aren't reused


def _span(en, tl, *items, start=0):
    keys = ("lemma", "form", "pos", "gender", "gloss", "cognate")
    return {"en": en, "tl": tl, "start": start, "end": start + len(en),
            "items": [dict(zip(keys, i, strict=False)) for i in items]}  # fmt: skip


def test_classify_buckets_and_rejects_what_the_learner_cant_read():
    ok = _span("the big house", "la casa grande", ("casa", "casa", "NOUN", "f", "house"),
               ("grande", "grande", "ADJ", "", "big"))  # fmt: skip
    kept, _ = classify([ok], LEX, 1, density=4)
    assert kept[0]["bucket"] == KNOWN and [i["bucket"] for i in kept[0]["items"]] == [KNOWN] * 2
    assert kept[0]["items"][0]["gender"] == "f"
    learning = _span("my brother", "mi hermano", ("hermano", "hermano", "NOUN", "m", "brother"))
    assert classify([learning], LEX, 1, density=2)[0][0]["bucket"] == LEARNING
    digits = _span("the 3 houses", "las 3 casas", ("casa", "casas", "NOUN", "f", "house"))
    too_long = _span("the big house of my brother", "la casa grande de mi hermano",
                     ("casa", "casa", "NOUN", "f", "house"), ("grande", "grande", "ADJ", "", "big"),
                     ("hermano", "hermano", "NOUN", "m", "brother"))  # fmt: skip
    unlisted = _span("the big house", "la casa enorme", ("casa", "casa", "NOUN", "f", "house"))
    cognates = _span("a big hotel and chocolate", "un hotel grande y chocolate",
                     ("grande", "grande", "ADJ", "", "big"),
                     ("hotel", "hotel", "NOUN", "m", "hotel", True),
                     ("chocolate", "chocolate", "NOUN", "m", "chocolate", True))  # fmt: skip
    only_cognate = _span("the hotel", "el hotel", ("hotel", "hotel", "NOUN", "m", "hotel", True))
    for bad in (digits, too_long, unlisted, cognates, only_cognate):
        assert classify([bad], LEX, 1, density=3)[0] == [], bad["en"]
    assert classify([too_long], LEX, 1, density=5)[0]  # fine when heavy
    one_cognate = _span("a big hotel", "un hotel grande", ("grande", "grande", "ADJ", "", "big"),
                        ("hotel", "hotel", "NOUN", "m", "hotel", True))  # fmt: skip
    assert classify([one_cognate], LEX, 1, density=4)[0][0]["items"][1]["bucket"] == "cognate"


def test_at_most_new_max_spans_bring_a_new_word():
    n1 = _span("the cat", "el gato", ("gato", "gato", "NOUN", "m", "cat"))
    n2 = _span("the bird", "el pájaro", ("pájaro", "pájaro", "NOUN", "m", "bird"))
    kept, used = classify([n1, n2], LEX, 1, density=3)
    assert [s["tl"] for s in kept] == ["el gato"] and used == 1
    assert kept[0]["bucket"] == NEW
    assert classify([n1], LEX, 0, density=3)[0] == []


def test_the_model_sees_only_the_sentences_with_targets():
    text = ("The city is old. My brother lives there. It rains a lot in spring. "
            "Dogs sleep in a big house. The end.")  # fmt: skip
    targets = pick_targets(text, LEX, 5, density=2)
    ex, ranges = reader.excerpt(text, targets)
    assert ex == "My brother lives there. … Dogs sleep in a big house."
    assert [text[a:b] for a, b in ranges] == ["My brother lives there.",
                                              "Dogs sleep in a big house."]  # fmt: skip
    # a span is placed inside the sentences the model saw, never in another one
    twice = "A big house stood here. … The village had a big house too."
    spans = find_spans(twice, [{"en": "a big house", "tl": "una casa grande", "items": []}],
                       [(26, len(twice))])  # fmt: skip
    assert spans[0]["start"] == twice.index("a big house too")
    # no target sentence found (shouldn't happen): the whole paragraph
    assert reader.excerpt("No targets here.", [{"at": 99}]) == ("No targets here.", [(0, 16)])
    # the lexicon slice: the words whose glosses are in the text
    words = [e["lemma"] for e in reader.lexicon_slice([ex], LEX)]
    assert words == ["casa", "grande", "hermano", "mi", "perro", "vivir"]


def test_compact_answer_lines():
    got = reader.parse_spans(
        "0|the old houses|las casas viejas|casas=casa:f; viejas=viejo\n"
        "chatter that isn't a line\n"
        "2|a hotel|un hotel|hotel:m~hotel\n"
        "2|the motto|el lema|lema:m+motto\n"
        "3|lives|vive|vive=vivir\n"
    )
    assert sorted(got) == [0, 2, 3]
    assert got[0][0]["items"] == [
        {"lemma": "casa", "form": "casas", "gender": "f", "gloss": ""},
        {"lemma": "viejo", "form": "viejas", "gender": "", "gloss": ""},
    ]
    assert got[2][0]["items"][0] == {"lemma": "hotel", "form": "hotel", "gender": "m",
                                     "gloss": "hotel", "cognate": True}  # fmt: skip
    assert got[2][1]["items"][0]["gloss"] == "motto" and "cognate" not in got[2][1]["items"][0]
    # a parsed line goes through the same checks as before
    span = find_spans("He lives here.", got[3])
    kept, _ = classify(span, LEX, 1, density=2)
    assert kept[0]["items"][0]["lemma"] == "vivir" and kept[0]["items"][0]["gloss"] == "to live"


def test_reader_calls_answer_in_json_with_the_configured_thinking():
    from corvo.llm import APIBackend

    class Client:
        def __init__(self):
            self.messages = self
            self.kw = {}

        def create(self, **kw):
            self.kw = kw

            class Block:
                type, text = "text", '{"spans": "0|a dog|un perro|perro:m"}'

            class R:
                content = [Block()]
                usage = {"input_tokens": 10, "output_tokens": 5}

            return R()

    client = Client()
    backend = APIBackend(client)
    cfg = ReaderConfig(thinking="between_tools", effort="high")
    svc = ReaderService(settings=cfg, course_cfg=lambda n: None, store_of=lambda c: None,
                        backend=lambda: backend)  # fmt: skip
    svc.tuned(backend)
    out = backend.call(model="m", system="S", name="weave", schema=reader.SPAN_SCHEMA,
                       turns=[("user", "u")], max_tokens=50)  # fmt: skip
    assert out == {"spans": "0|a dog|un perro|perro:m"}
    assert "tools" not in client.kw
    extra = client.kw["extra_body"]
    assert extra["thinking"] == {"type": "between_tools"}
    assert extra["output_config"]["effort"] == "high"
    assert extra["output_config"]["format"]["type"] == "json_schema"
    assert client.kw["system"][0]["cache_control"] == {"type": "ephemeral"}
    # by default the model's own thinking and effort (lower ones cost quality)
    assert reader.model_options(ReaderConfig()) == {}


# -- the service ---------------------------------------------------------------------------------


class Scripted:
    """An LLM backend that answers each call with the next reply and records the prompt."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[dict] = []
        self.usage: list[dict] = []

    def call(self, *, model, system, name, schema, turns, max_tokens):
        self.calls.append({"system": system, "user": turns[-1][1], "name": name})
        self.usage.append({"model": model, "input_tokens": 3000, "output_tokens": 500})
        return self.replies.pop(0)


USER = {"email": "alex@example.com", "courses": ["alex-es"]}
PARA = "My brother lives in a big house near the train station with his old dog."
REPLY = {
    "spans": "0|My brother|Mi hermano|hermano:m\n0|a big house|una casa grande|casa:f; grande\n"
}


def _svc(cfg, store, backend, **kw):
    settings = ReaderConfig(**{k: kw.pop(k) for k in list(kw) if k in ReaderConfig.model_fields})
    return ReaderService(
        settings=settings,
        course_cfg=lambda name: cfg,
        store_of=lambda c: store,
        backend=lambda: backend,
        **kw,
    )


def test_translate_caches_per_paragraph_and_logs_reader_spend(course):
    cfg, store = course
    backend = Scripted(REPLY)
    svc = _svc(cfg, store, backend)
    body = {
        "course": "alex-es",
        "host": "en.wikipedia.org",
        "density": 4,
        "paragraphs": [PARA, "Short."],
    }
    out = svc.translate(USER, body)
    p = out["paragraphs"][0]
    assert [s["tl"] for s in p["spans"]] == ["Mi hermano", "una casa grande"]
    assert p["spans"][0]["bucket"] == LEARNING and p["spans"][1]["bucket"] == KNOWN
    assert p["spans"][1]["start"] == PARA.index("a big house") and not p["cached"]
    # glosses and parts of speech come from the lexicon, gender from the answer
    casa = p["spans"][1]["items"][0]
    assert (casa["lemma"], casa["gloss"], casa["pos"], casa["gender"]) == (
        "casa",
        "house",
        "NOUN",
        "f",
    )
    assert out["paragraphs"][1] == {"hash": reader._sha("Short.")[:16], "spans": [], "cached": True}
    user_turn = backend.calls[0]["user"]
    assert "[0] My brother lives in a big house" in user_turn
    assert "targets: brother=hermano; big=grande" in user_turn
    # only the lexicon words that fit this text, not the whole lexicon
    assert "hermano (brother)" in user_turn and "calle (street)" not in user_turn
    assert "perro (dog)" not in backend.calls[0]["system"]  # the cached prompt: no lexicon
    assert out["model"] == "claude-sonnet-5-5"  # the default
    assert out["cost_usd"] == pytest.approx((3000 * 2.0 + 500 * 10.0) / 1e6)
    # the same paragraph again: from the cache, no model call
    again = svc.translate(USER, body)
    assert again["paragraphs"][0]["cached"] and again["paragraphs"][0]["spans"] == p["spans"]
    assert len(backend.calls) == 1 and again["cost_usd"] == 0
    # its spend is the course's, kind "reader"
    month = reader.datetime.now(reader.UTC).strftime("%Y-%m")
    k = stored_course_spend(store, "alex-es", month)
    assert k["reader"] == pytest.approx(out["cost_usd"]) and k["llm"] == 0
    spend = read_spend(store, ["alex-es"], {"alex-es": "alex@example.com"}, month)
    assert spend.account("alex@example.com") == pytest.approx(out["cost_usd"])
    # a changed lexicon is a new cache key
    store.put("courses/alex-es/reader/known.json", json.dumps({"perro": {"known": True}}).encode())
    svc._lex.clear()
    backend.replies.append(REPLY)
    assert not svc.translate(USER, body)["paragraphs"][0]["cached"]


def test_daily_cap_spend_cap_skip_list_and_access(course):
    cfg, store = course
    backend = Scripted(REPLY, REPLY)
    svc = _svc(cfg, store, backend, daily_calls=1)
    body = {"course": "alex-es", "host": "example.org", "paragraphs": [PARA]}
    svc.translate(USER, body)
    with pytest.raises(ReaderError) as e:
        svc.translate(USER, {**body, "density": 4})
    assert e.value.status == 429
    with pytest.raises(ReaderError) as e:
        svc.translate(USER, {**body, "host": "mail.google.com"})
    assert e.value.status == 403 and e.value.body["skipped"]
    with pytest.raises(ReaderError) as e:
        svc.translate({"email": "x@example.com", "courses": ["other"]}, body)
    assert e.value.status == 403
    with pytest.raises(ReaderError) as e:
        svc.translate(USER, {**body, "paragraphs": [PARA] * 17})
    assert e.value.status == 400

    class Capped:
        ok, reason = False, "monthly spending cap reached for account alex: $25.00 of $25.00"

    capped = _svc(cfg, store, Scripted(REPLY), spend_ok=lambda c: Capped())
    with pytest.raises(ReaderError) as e:
        capped.translate(USER, {**body, "density": 5})
    assert e.value.status == 402 and e.value.body["capped"]


def test_lookup_uses_the_lexicon_first_then_the_model_once(course):
    cfg, store = course
    backend = Scripted({"lemma": "gato", "pos": "NOUN", "gender": "m", "gloss": "cat",
                        "in_context": "the cats"})  # fmt: skip
    svc = _svc(cfg, store, backend)
    known = svc.lookup(USER, {"course": "alex-es", "host": "elpais.com", "word": "casa"})
    assert known["bucket"] == KNOWN and not backend.calls
    body = {"course": "alex-es", "host": "elpais.com", "word": "gatos", "sentence": "Los gatos."}
    out = svc.lookup(USER, body)
    assert (out["lemma"], out["bucket"], out["cached"]) == ("gato", NEW, False)
    assert svc.lookup(USER, body)["cached"] and len(backend.calls) == 1


def test_events_are_cleaned_and_stored(course):
    cfg, store = course
    svc = _svc(cfg, store, Scripted())
    events = [
        {"type": "shown", "at": NOW, "id": "es:word:casa", "lemma": "casa", "tl": "la casa",
         "bucket": "known", "host": "en.wikipedia.org", "hovered": False,
         "ms": 4200, "x": "dropped"},
        {"type": "hovered", "at": NOW, "lemma": "hermano", "host": "en.wikipedia.org", "ms": 900},
        {"type": "shown", "at": NOW, "lemma": "casa", "host": "www.chase.com"},  # skip list
        {"type": "keylog", "at": NOW},
    ]  # fmt: skip
    out = svc.events(USER, {"course": "alex-es", "events": events})
    assert out == {"accepted": 2, "dropped": 2}
    (key,) = store.keys("courses/alex-es/reader/events/")
    lines = [json.loads(x) for x in store.get(key).decode().splitlines()]
    assert lines[0] == {"type": "shown", "at": NOW, "id": "es:word:casa", "lemma": "casa",
                        "tl": "la casa", "bucket": "known", "host": "en.wikipedia.org",
                        "ms": 4200, "hovered": False}  # fmt: skip
    assert clean_event({"type": "shown", "at": "x"}) is None
    with pytest.raises(ReaderError):
        svc.events(USER, {"course": "alex-es", "events": [{}] * 501})


def test_known_marks_and_cards_reach_the_lexicon_and_the_review_page(course):
    from corvo.reviews import review_view

    cfg, store = course
    put = []
    svc = _svc(cfg, store, Scripted(), synth=lambda t, v, lang: b"mp3:" + t.encode(),
               put_media=lambda c, name, data: put.append((name, data)) or MEDIA)  # fmt: skip
    svc.known(USER, {"course": "alex-es", "lemma": "perro", "gloss": "dog"})
    lex = svc.lexicon(cfg, store)
    assert {e["lemma"]: e["bucket"] for e in lex["items"]}["perro"] == KNOWN
    # a word a lesson already has: not added twice
    assert not svc.add_card(USER, {"course": "alex-es", "lemma": "casa", "gloss": "house"})["added"]
    out = svc.add_card(USER, {"course": "alex-es", "lemma": "gato", "gloss": "cat", "pos": "NOUN",
                              "gender": "m", "form": "gatos", "sentence": "los gatos"})  # fmt: skip
    assert out["added"] and put and put[0][1] == b"mp3:gato"
    assert not svc.add_card(USER, {"course": "alex-es", "lemma": "gato", "gloss": "cat"})["added"]
    view = review_view(cfg, store, ["es-0001"], {"es-0001"})
    reader_cards = [c for c in view["cards"] if c["lesson"] == "reader"]
    assert [c["template"] for c in reader_cards] == ["recognition", "production"]
    assert reader_cards[0]["fields"]["meaning"] == "cat (m.)"
    assert reader_cards[0]["fields"]["form"] == "gatos"
    assert reader_cards[0]["audio"].startswith("https://x/media/reader_")
    lex = svc.lexicon(cfg, store)
    gato = {e["lemma"]: e for e in lex["items"]}["gato"]
    assert (gato["bucket"], gato["source"]) == (LEARNING, "reader")


def test_audio_is_cached_and_capped(course):
    cfg, store = course
    made = []
    svc = _svc(cfg, store, Scripted(), daily_audio=1,
               synth=lambda t, v, lang: made.append((t, v)) or b"mp3")  # fmt: skip
    assert svc.audio(USER, "alex-es", "la casa") == b"mp3"
    assert svc.audio(USER, "alex-es", "la casa") == b"mp3" and len(made) == 1
    assert made[0][1] == "Mia"
    with pytest.raises(ReaderError) as e:
        svc.audio(USER, "alex-es", "el perro")
    assert e.value.status == 429
    month = reader.datetime.now(reader.UTC).strftime("%Y-%m")
    assert stored_course_spend(store, "alex-es", month)["reader"] == pytest.approx(7 * 30 / 1e6)


# -- tokens --------------------------------------------------------------------------------------


def test_reader_tokens():
    t = make_token("k", "alex@example.com", days=30, now=1000)
    claims = read_token("k", t, now=2000)
    assert claims["e"] == "alex@example.com" and claims["exp"] == 1000 + 30 * 86400
    assert read_token("other-key", t, now=2000) is None
    assert read_token("k", t, now=1000 + 30 * 86400) is None  # expired
    assert read_token("k", t[:-1] + ("0" if t[-1] != "0" else "1"), now=2000) is None
    assert read_token("k", "cv1." + t[4:], now=2000) is None  # a session token isn't one
    assert token_user(claims, {"email": "alex@example.com"})
    assert not token_user(claims, None)
    assert not token_user(claims, {"reader_revoked_before": 1500})
    assert token_user(claims, {"reader_revoked_before": 500})


# -- privacy: server and extension agree -------------------------------------------------


HOSTS = ["en.wikipedia.org", "www.nytimes.com", "mail.google.com", "www.chase.com",
         "secure.chase.com", "online.mybank.co.uk", "webmail.example.org", "accounts.google.com",
         "www.paypal.com", "checkout.shop.example", "heycorvo.com", "bankrate.com",
         "citizensbanking.com", "elpais.com", "paypal.com.evil.example", "dashboard.stripe.com",
         "app.robinhood.com", "www.studio.heycorvo.com", "notpaypal.com"]  # fmt: skip


def test_skip_list_blocks_mail_banking_payment_and_corvo():
    assert host_blocked("en.wikipedia.org") is None
    assert host_blocked("elpais.com") is None
    for h in ("mail.google.com", "www.chase.com", "online.mybank.co.uk", "www.paypal.com",
              "accounts.google.com", "heycorvo.com", ""):  # fmt: skip
        assert host_blocked(h), h


def test_a_listed_domain_covers_its_subdomains_and_nothing_else():
    """Hosts only the domain rule catches (no listed prefix or word in them): any
    subdomain of a listed domain is skipped; a lookalike name or suffix is not."""
    subdomains = [
        ("dashboard.stripe.com", "stripe.com"),
        ("app.robinhood.com", "robinhood.com"),
        ("www.studio.heycorvo.com", "heycorvo.com"),
        ("a.b.venmo.com", "venmo.com"),
    ]
    for h, d in subdomains:
        assert host_blocked(h) == f"skip list: {d}", h
    for h in ("notpaypal.com", "paypal.com.evil.example", "stripe.community"):
        assert host_blocked(h) is None, h


def test_the_extension_ships_the_same_skip_list():
    a = json.loads((ROOT / "src/corvo/data/reader_skip.json").read_text())
    b = json.loads((ROOT / "extension/privacy.json").read_text())
    assert a == b


@needs_node
def test_extension_logic_in_node_and_its_host_check_matches_the_servers(tmp_path):
    out = tmp_path / "hosts.json"
    env = {**os.environ, "CORVO_HOSTS": ",".join(HOSTS), "CORVO_HOSTS_OUT": str(out)}
    proc = subprocess.run(
        ["node", "--test", str(ROOT / "tests/reader_ext.test.js")],
        capture_output=True, text=True, env=env, check=False,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-2000:]
    js = json.loads(out.read_text())
    assert {h: bool(v) for h, v in js.items()} == {h: bool(host_blocked(h)) for h in HOSTS}


def test_manifest_never_runs_in_incognito_or_on_corvo_itself():
    m = json.loads((ROOT / "extension/manifest.json").read_text())
    assert m["incognito"] == "not_allowed" and m["manifest_version"] == 3
    page = m["content_scripts"][0]
    assert page["matches"] == ["http://*/*", "https://*/*"]
    assert "https://heycorvo.com/*" in page["exclude_matches"]
    assert set(m["permissions"]) == {"storage", "contextMenus"}  # no tabs, history, cookies


# -- the API routes ------------------------------------------------------------------------------


@pytest.fixture
def rsite(site, monkeypatch):  # noqa: F811
    from corvo import aws_lambda

    req, mail, acc, store = site
    monkeypatch.setattr(aws_lambda, "_reader", None)
    backend = Scripted()
    monkeypatch.setattr(aws_lambda, "reader_backend", lambda llm: backend)
    monkeypatch.setattr(aws_lambda, "_polly_mp3", lambda t, v, lang: b"mp3")
    req("POST", "/auth/start", {"email": "alex@example.com"})
    status, body, cookies = req("POST", "/auth/link", {"t": token_of(mail.sent[-1]["link"])})
    cookie = cookies[0].split(";")[0]
    return req, cookie, backend, acc


def test_connect_page_token_and_bearer_routes(rsite):
    req, cookie, backend, acc = rsite
    status, page, _ = req("GET", "/reader/connect")
    assert status == 200 and "/reader/connect.js" in page
    assert req("GET", "/reader/connect.js")[0] == 200
    assert req("POST", "/reader/token")[0] == 401
    assert req("POST", "/reader/token", {}, cookie=cookie, origin="https://evil.example")[0] == 403
    status, body, _ = req("POST", "/reader/token", {}, cookie=cookie, origin=SITE)
    assert status == 200 and body["token"].startswith("cr1.") and body["courses"] == ["alex-es"]
    token = body["token"]
    # reader routes take the reader token only
    assert req("GET", "/reader/lexicon?course=alex-es", cookie=cookie)[0] == 401
    status, lex, _ = req("GET", "/reader/lexicon?course=alex-es", bearer=token)
    assert status == 200 and lex["course"] == "alex-es" and "function_words" in lex
    assert req("GET", "/reader/lexicon?course=learner-es", bearer=token)[0] == 403
    assert req("GET", "/reader/courses", bearer=token)[1]["courses"] == ["alex-es"]
    # and the reader token opens nothing else
    assert req("GET", "/me", bearer=token)[0] == 401
    assert req("GET", "/courses/alex-es/lessons", bearer=token)[0] == 401
    status, out, _ = req(
        "POST",
        "/reader/events",
        {
            "course": "alex-es",
            "events": [{"type": "hovered", "at": NOW, "lemma": "casa", "host": "en.wikipedia.org"}],
        },
        bearer=token,
    )
    assert status == 200 and out["accepted"] == 1
    status, *_ = req("POST", "/reader/translate", {"course": "alex-es", "host": "mail.google.com",
                                                   "paragraphs": [PARA]}, bearer=token)  # fmt: skip
    assert status == 403
    status, audio, _ = req("GET", "/reader/audio?course=alex-es&text=casa", bearer=token)
    assert status == 200
    # revoked: every token issued before the mark stops working
    acc.table.update_item(
        Key={"pk": "USER#alex@example.com", "sk": "USER"},
        UpdateExpression="SET reader_revoked_before = :t",
        ExpressionAttributeValues={":t": 4_000_000_000},
    )
    from corvo import aws_lambda

    aws_lambda._memo.clear()
    assert req("GET", "/reader/courses", bearer=token)[0] == 401
