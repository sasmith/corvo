"""Routine acts: produce one, recognize many (formulas.py; feedback
20261107-171453-0e9af3: a clerk handed over bread with "Aquí tiene" in one lesson and
"Aquí está" in another, and the review deck gave no sign which to say)."""

from __future__ import annotations

import json

import pytest

from corvo import cards, formulas, generate, reviews
from corvo.config import Config, FeedConfig, StateConfig
from corvo.langs import get_language, pack
from corvo.planner import plan_next
from corvo.schema import FormulaUse, LessonScript, TranslationDrill, TranslationItem
from corvo.state import LearnerState
from corvo.storage import LocalStorage
from corvo.validate import validate_script

from .test_cards import make_deck

HANDING = "handing something over"


def _use(act: str, unlocked: bool = True) -> FormulaUse:
    return next(
        u
        for u in (formulas.all_unlocked("es") if unlocked else formulas.plan("es", []))
        if u.act.startswith(act)
    )


def _with_lines(script: LessonScript, *lines: tuple[str, str], lid: str = "") -> LessonScript:
    dialog = [
        script.dialog[0].model_copy(update={"text": t, "translation": e, "chunks": None})
        for t, e in lines
    ]
    return script.model_copy(update={"dialog": dialog, "id": lid or script.id})


# -- the pack ------------------------------------------------------------------------


def test_spanish_groups_are_structured_pack_data():
    groups = {g.act.split(" (")[0]: g for g in get_language("es").formulas}
    assert set(groups) == {
        HANDING, "meeting someone", "thanking", "taking leave",
        "apologizing or excusing yourself",
    }  # fmt: skip
    h = groups[HANDING]
    assert h.main == ["aquí tiene", "aquí tienes"]
    assert h.variants[0].forms == ["aquí está"] and "here it is" in h.variants[0].also_means
    assert "Aquí tiene" in h.note and "aquí está" in h.note
    assert groups["meeting someone"].variants[0].forms == ["encantado", "encantada"]
    assert all(g.note and g.introduce_after == 3 for g in groups.values())
    for lang in ("zh", "ja"):
        assert get_language(lang).formulas == []


def test_formulas_is_a_pack_field_a_storage_pack_can_set():
    raw = pack.bundled_data("langs/es.json")
    base = json.loads(raw)
    base["prompts"]["formulas"] = [{"act": "thanking", "main": ["gracias"]}]
    p = pack.parse_pack(base, "es")
    assert p.prompts.formulas[0].main == ["gracias"] and p.prompts.formulas[0].introduce_after == 3
    del base["prompts"]["formulas"]
    assert pack.parse_pack(base, "es").prompts.formulas == []


def test_find_matches_whole_words_case_and_variant_spans():
    u = _use("thanking")
    assert formulas.find(u.main, u.unlocked, "Perfecto. Muchas gracias.") == (
        False,
        ["muchas gracias"],
    )
    assert formulas.find(u.main, u.unlocked, "Gracias. Usted es muy amable.") == (True, [])
    h = _use(HANDING)
    assert formulas.find(h.main, h.unlocked, "Aquí tienes tu café.") == (True, [])
    assert formulas.find(h.main, h.unlocked, "Aquí están los tomates.") == (False, [])
    assert formulas.find(h.main, h.unlocked, "Gracias. AQUÍ ESTÁ su pan.") == (False, ["aquí está"])


# -- staging -------------------------------------------------------------------------


def test_variants_unlock_after_main_form_exposures_or_known_recall():
    one = [["Aquí tiene su café."]]
    uses = {u.act: u for u in formulas.plan("es", one * 2)}
    h = next(u for a, u in uses.items() if a.startswith(HANDING))
    assert h.unlocked == [] and h.locked == ["aquí está"]  # 2 lessons < 3
    h = next(u for u in formulas.plan("es", one * 3) if u.act.startswith(HANDING))
    assert h.unlocked == ["aquí está"] and h.locked == []
    # A main-form line known on the flashcards unlocks it sooner.
    h = next(
        u for u in formulas.plan("es", one, ["Aquí tiene su café."]) if u.act.startswith(HANDING)
    )
    assert h.unlocked == ["aquí está"]
    # "gracias" inside "muchas gracias" isn't an exposure of the main form.
    t = next(u for u in formulas.plan("es", [["Muchas gracias."]] * 5) if u.act == "thanking")
    assert t.locked == ["muchas gracias"]


def test_planner_tells_the_generator_what_is_unlocked(tmp_path, script):
    state = LearnerState(tmp_path / "state.db")
    cfg = StateConfig(review_items=40)
    spec = plan_next(state, cfg, lang="es", topic="bakery")
    h = next(u for u in spec.formulas if u.act.startswith(HANDING))
    assert h.locked == ["aquí está"] and not h.unlocked
    text = generate.spec_prompt(spec)
    assert 'main form "aquí tiene" / "aquí tienes"' in text
    assert 'Not introduced yet, don\'t use: "aquí está"' in text
    assert '"aquí está" may always be used for its own meaning: here it is' in text

    for n in range(3):
        state.record_lesson(
            _with_lines(
                script,
                ("Aquí tiene su pan.", "Here's your bread."),
                ("Muchas gracias.", "Thank you very much."),
                lid=f"es-{n + 1:04d}",
            )
        )
    spec = plan_next(state, cfg, lang="es", topic="bakery")
    h = next(u for u in spec.formulas if u.act.startswith(HANDING))
    assert h.unlocked == ["aquí está"]
    assert 'Introduced variant(s), dialog only: "aquí está"' in generate.spec_prompt(spec)
    # Audio review (English -> target) only asks for main forms.
    answers = [r.answer for r in spec.review]
    assert "Aquí tiene su pan." in answers and "Muchas gracias." not in answers


def test_generator_and_review_prompts_carry_the_rule_only_with_groups():
    for planned in (False, True):
        assert formulas.RULE in generate.system_prompt("es", planned)
        assert formulas.REVIEW in generate.review_system("es", planned)
        for lang in ("zh", "ja"):
            assert formulas.RULE not in generate.system_prompt(lang, planned)
            assert formulas.REVIEW not in generate.review_system(lang, planned)
    # The pipeline fills in `formulas`; the model never writes it.
    schema = generate.lesson_tool_schema("es", True)
    assert "formulas" not in schema["properties"] and "FormulaUse" not in schema["$defs"]


# -- checks and notes ----------------------------------------------------------------


def test_check_locked_variant_in_dialog_and_variants_in_drills(script):
    locked = [_use(HANDING, unlocked=False), _use("thanking", unlocked=False)]
    s = _with_lines(script, ("Perfecto. Muchas gracias.", "Perfect. Thank you very much."))
    s = s.model_copy(update={"formulas": locked})
    codes = [i.code for i in validate_script(s) if i.severity == "error"]
    assert "formula_variant_too_early" in codes
    # "Aquí está" also means "here it is": code leaves it to the review.
    s2 = _with_lines(script, ("Sí, aquí está la estación.", "Yes, here's the station."))
    s2 = s2.model_copy(update={"formulas": locked})
    assert not [i for i in validate_script(s2) if i.code.startswith("formula_")]

    unlocked = [_use("thanking")]
    s3 = s.model_copy(update={"formulas": unlocked})
    assert not [i for i in validate_script(s3) if i.code.startswith("formula_")]
    drill = TranslationDrill(
        pattern="thanks",
        items=[TranslationItem(prompt_en="Thank you very much.", answers=["Muchas gracias."])],
    )
    s4 = s3.model_copy(update={"drills": [drill]})
    issues = [i for i in validate_script(s4) if i.code == "formula_variant_in_drill"]
    assert len(issues) == 1 and "gracias" in issues[0].message


def test_add_notes_puts_the_note_in_the_grammar_note_once(script):
    s = _with_lines(script, ("Gracias. Aquí está su pan.", "Thanks. Here's your bread."))
    s = s.model_copy(update={"formulas": [_use(HANDING)], "grammar_note": "Usted forms."})
    out = formulas.add_notes(s)
    note = _use(HANDING).note
    assert out.grammar_note == f"Usted forms.\n\nAlso: {note}"
    assert formulas.add_notes(out).grammar_note == out.grammar_note
    plain = _with_lines(script, ("Aquí tiene su pan.", "Here's your bread."))
    plain = plain.model_copy(update={"formulas": [_use(HANDING)]})
    assert formulas.add_notes(plain).grammar_note == plain.grammar_note


# -- cards ---------------------------------------------------------------------------


def test_card_annotations():
    uses = [_use(HANDING), _use("thanking"), _use("meeting")]
    a = formulas.annotate(uses, "Claro. Aquí tiene su café.")
    assert a == {"also": "aquí está", "formula_note": _use(HANDING).note}
    # An exclusive variant's line is listening only; "aquí está" keeps production.
    assert formulas.annotate(uses, "Encantada, Miguel.")["produce"] is False
    assert formulas.annotate(uses, "Encantada, Miguel.")["also"] == "mucho gusto"
    b = formulas.annotate(uses, "Gracias. Aquí está su pan.")
    assert "produce" not in b and b["also"].startswith("aquí tiene / aquí tienes")
    # Locked groups add nothing to main-form lines.
    assert formulas.annotate([_use(HANDING, unlocked=False)], "Aquí tiene.") == {}
    assert formulas.annotate(uses, "Buenas tardes.") == {}


def test_rendered_cards_carry_also_and_variant_lines_are_listening_only(script, tmp_path):
    s = _with_lines(
        script,
        ("Aquí tiene su café.", "Here's your coffee."),
        ("Encantada, Miguel.", "Pleased to meet you, Miguel."),
        ("Buenas tardes.", "Good afternoon."),
    )
    s = s.model_copy(update={"new_words": [], "formulas": [_use(HANDING), _use("meeting")]})
    apkg = make_deck(s, tmp_path)
    feed = FeedConfig(bucket="b", region="us-east-2", prefix="feeds/x")
    doc = json.loads(cards.write_cards(apkg.parent, "es", feed, s.formulas).read_text())
    by_text = {n["fields"]["text"]: n for n in doc["notes"]}
    assert by_text["Aquí tiene su café."]["fields"]["also"] == "aquí está"
    assert "produce" not in by_text["Aquí tiene su café."]
    assert by_text["Encantada, Miguel."]["produce"] is False
    assert "also" not in by_text["Buenas tardes."]["fields"]

    store = LocalStorage(tmp_path / "store")
    cfg = Config(course="learner-es", feed=feed)
    store.put(cfg.storage_key("out", s.id, cards.CARDS), json.dumps(doc).encode())
    notes = cards.notes_from_doc(doc)
    enc = next(n for n in notes if n.key == "Encantada, Miguel.")
    assert enc.card_ids() == [f"{enc.guid}/0"]
    view = reviews.review_view(cfg, store, [s.id], {s.id})
    ids = [c["id"] for c in view["cards"]]
    assert f"{enc.guid}/0" in ids and f"{enc.guid}/1" not in ids
    assert len(ids) == 2 * 3 - 1


def test_annotate_past_cards_only_variants_backup_first(script, tmp_path):
    s = _with_lines(
        script,
        ("No, pago en efectivo. Aquí está.", "No, I'm paying cash. Here you go."),
        ("Gracias. Aquí está su pan.", "Thanks. Here's your bread."),
        ("Aquí tiene su café.", "Here's your coffee."),
        ("Muchas gracias.", "Thank you very much."),
    )
    apkg = make_deck(s.model_copy(update={"new_words": []}), tmp_path)
    feed = FeedConfig(bucket="b", region="us-east-2", prefix="feeds/x")
    doc = json.loads(cards.write_cards(apkg.parent, "es", feed).read_text())
    store = LocalStorage(tmp_path / "store")
    cfg = Config(course="learner-es", feed=feed)
    key = cfg.storage_key("out", s.id, cards.CARDS)
    before = json.dumps(doc).encode()
    store.put(key, before)

    dry = cards.annotate_past(cfg, store, [s.id], act="handing")
    assert [(a.index, a.text) for a in dry] == [
        (0, "No, pago en efectivo. Aquí está."),
        (1, "Gracias. Aquí está su pan."),
    ]
    assert dry[0].added == {"also": "aquí tiene / aquí tienes", "formula_note": _use(HANDING).note}
    assert store.get(key) == before  # dry run writes nothing

    with pytest.raises(AssertionError):
        cards.annotate_past(cfg, store, [s.id], act="handing", write=True)
    backup = tmp_path / "backup"
    done = cards.annotate_past(cfg, store, [s.id], act="handing", write=True, backup=backup)
    assert len(done) == 2
    assert (backup / f"{s.id}.cards.json").read_bytes() == before
    after = json.loads(store.get(key))
    for old, new in zip(doc["notes"], after["notes"], strict=True):
        # Same notes, ids, items, audio; only the two variant lines gain the fields.
        assert {k: v for k, v in new.items() if k != "fields"} == {
            k: v for k, v in old.items() if k != "fields"
        }
        extra = {k: v for k, v in new["fields"].items() if k not in old["fields"]}
        assert set(extra) <= {"also", "formula_note"}
        assert bool(extra) == (old["fields"]["text"] in {a.text for a in dry})
    assert cards.annotate_past(cfg, store, [s.id], act="handing") == []  # idempotent

    # A forced backfill from the deck keeps them.
    store.put(cfg.storage_key("out", s.id, "lesson.apkg"), apkg.read_bytes())

    class S3:
        def put_object(self, **kw):
            pass

    cards.backfill_lesson(cfg, store, s.id, S3(), force=True)
    assert json.loads(store.get(key)) == after
