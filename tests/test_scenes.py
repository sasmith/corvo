"""The scene library (data/scenes.yaml) and how it reaches the generator and reviewer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from corvo import scenes
from corvo.config import LLMConfig
from corvo.generate import _spec_hash, review_system, spec_prompt, system_prompt
from corvo.schema import LessonSpec
from corvo.topics import load_topics

# The twelve calibration scenes (topic, situation) -> the entry they should get.
CALIBRATION = [
    ("Buying a phone charger at a small electronics shop",
     "Your phone charger stopped working this morning. You go into a small electronics shop "
     "near home and ask the shop assistant for one that fits your phone.", "shop"),
    ("Seeing a doctor about a sore throat",
     "A patient has had a sore throat and a slight fever for three days and sees a general "
     "practitioner at a neighbourhood clinic.", "doctor"),
    ("Viewing a flat for rent",
     "Someone who has just moved to the city for a new job visits a one-bedroom flat with its "
     "owner and asks about it.", "rental"),
    ("Asking how to get to the metro",
     "A visitor coming out of a museum asks a woman waiting at a bus stop how to get to the "
     "nearest metro station.", "directions"),
    ("Ordering the set lunch at a small restaurant",
     "On a weekday, a customer orders the comida corrida at a small family restaurant and asks "
     "the waiter about today's options.", "restaurant"),
    ("Calling to move a dentist appointment",
     "A patient phones the dentist's office to move Thursday's appointment because of work.",
     "phone-appointment"),
    ("Chatting with a neighbour at the building entrance",
     "Two neighbours run into each other at the entrance of their building on a Saturday "
     "morning; one is coming back from the market with bags.", "neighbour"),
    ("Asking a coworker for help before a client meeting",
     "An office worker asks a coworker for help getting things ready for a client meeting "
     "this afternoon.", "workplace"),
    ("Complaining about the shower in a hotel room",
     "A hotel guest goes down to reception because the shower in their room has no hot water.",
     "hotel-problem"),
    ("Making plans for Sunday with a friend",
     "Two friends talk on Friday evening about what to do together on Sunday.", "making-plans"),
    ("Talking about the family lunch with your mother",
     "An adult son helps his mother in her kitchen, and they talk about the family lunch on "
     "Sunday and who is coming.", "family"),
    ("Missing a bus at the bus station",
     "A traveller reaches the bus station a few minutes late, the bus to Puebla has already "
     "left, and they go to the ticket counter.", "missed-transport"),
]  # fmt: skip


@pytest.mark.parametrize("topic,situation,want", CALIBRATION)
def test_calibration_scenes_match(topic, situation, want):
    scene = scenes.scene_for(topic, situation)
    assert scene is not None and scene.id == want


def test_library_loads_and_topics_exist():
    lib = scenes.load_scenes()
    assert len(lib.scenes) >= 12
    topic_ids = {t.id for t in load_topics().topics}
    for s in lib.scenes:
        assert s.beats, s.id
        assert set(s.topics) <= topic_ids, (s.id, set(s.topics) - topic_ids)


def test_no_match_gives_no_notes():
    assert scenes.scene_for("Quantum chromodynamics", "Two physicists argue about gluons.") is None
    assert scenes.generator_text(None, "es") == ""


# Held-out scenes of the calibration re-run: one stray word ("office" in a post office,
# "shop" in a repair shop, "station" at lost and found) must not pull in another
# scene's notes.
@pytest.mark.parametrize("topic,situation", [
    ("Sending a package at the post office",
     "A customer brings a small box to the post office counter to send it to her sister "
     "in another city."),
    ("Taking a bike in for repair",
     "A cyclist takes his bike to a small repair shop because the back brake doesn't work."),
    ("Reporting a lost bag at the station's lost and found",
     "A traveller left a black backpack on the train and goes to the station's lost and "
     "found office."),
    ("Asking a pharmacist for something for a cold",
     "Someone with a cold and a stuffy nose asks the pharmacist at a small pharmacy what to take."),
])  # fmt: skip
def test_one_stray_word_is_not_a_match(topic, situation):
    assert scenes.scene_for(topic, situation) is None


def test_default_topics_map_by_id():
    by_id = {t.id: t for t in load_topics().topics}
    assert scenes.scene_for(by_id["hotel-problem"].situation).id == "hotel-problem"
    assert scenes.scene_for(by_id["rent-apartment"].situation).id == "rental"
    assert scenes.scene_for(by_id["meet-neighbor"].situation + ".").id == "neighbour"


def test_examples_are_clean_dialogs():
    for s in scenes.load_scenes().scenes:
        for ex in s.example.values():
            if ex is None:
                continue
            assert len(ex.dialog) >= 6
            assert all(who and text and en for who, text, en in ex.dialog)


def test_texts_drop_calibration_ids():
    doc = scenes.load_scenes().get("directions")
    text = scenes.generator_text(doc, "es")
    assert "(s04" not in text
    assert "taquilla" in text  # the es realism note
    assert "taquilla" not in scenes.generator_text(doc, "zh")  # realism is per language
    assert "Usual steps" in scenes.generator_text(doc, "zh")  # beats aren't


def _spec(topic: str, situation: str) -> LessonSpec:
    return LessonSpec(id="t-1", lang="es", dialect="es-MX", level="A1", topic=topic,
                      situation=situation)  # fmt: skip


def test_spec_prompt_and_hash_carry_the_scene():
    topic, situation, _ = CALIBRATION[4]
    spec = _spec(topic, situation)
    prompt = spec_prompt(spec)
    assert "Scene notes (ordering at a restaurant)" in prompt
    assert "Don Ramón" in prompt  # the rated example
    # the notes go after the situation, before the grammar and words
    assert prompt.index("Situation:") < prompt.index("Scene notes")
    plain = _spec("Quantum chromodynamics", "Two physicists argue about gluons.")
    assert "Scene notes" not in spec_prompt(plain)


def test_hash_follows_the_scene_notes(monkeypatch):
    topic, situation, _ = CALIBRATION[4]
    spec = _spec(topic, situation)
    before = _spec_hash(spec, LLMConfig())
    monkeypatch.setattr(scenes, "generator_text", lambda scene, lang: "edited notes")
    assert _spec_hash(spec, LLMConfig()) != before


def test_prompts_carry_the_calibration_rules():
    gen, rev = system_prompt("es", planned=True), review_system("es", planned=True)
    assert "Today's grammar serves the scene" in gen
    assert "asked, not announced" in gen
    assert "grammar fit" in rev and "asking and announcing" in rev and "procedures" in rev


def test_review_prompt_gets_no_scene_notes():
    """The notes guide the generator only: the reviewer treated them as requirements."""
    from corvo.generate import Generator

    seen = {}

    class Fake:
        usage: list = []

        def call(self, *, model, system, name, schema, turns, max_tokens):
            seen["prompt"] = turns[0][1]
            return {"issues": []}

    topic, situation, _ = CALIBRATION[8]
    spec = _spec(topic, situation)
    fixture = sorted(
        (Path(__file__).resolve().parent.parent / "fixtures" / "lessons").glob("*.json")
    )
    from corvo.schema import LessonScript

    script = LessonScript.model_validate(json.loads(fixture[0].read_text()))
    Generator(LLMConfig(), backend=Fake()).review(script, spec)
    assert "Lesson JSON" in seen["prompt"]
    assert "Scene notes" not in seen["prompt"] and "regadera" not in seen["prompt"]
