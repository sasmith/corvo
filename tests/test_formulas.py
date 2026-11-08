"""One routine act, one formula (feedback 20261107-171453-0e9af3): the generator and
the review are told, for every language, to keep the standard formula for an act like
handing something over the same in every lesson; a pack adds its own formulas
(prompts.formulas), Spanish's being aquí tiene (handing over) vs aquí está (here it is)."""

from __future__ import annotations

import json

import pytest

from corvo import generate
from corvo.langs import get_language, pack


@pytest.mark.parametrize("lang", ["es", "zh", "ja", "xx"])
@pytest.mark.parametrize("planned", [False, True])
def test_every_language_gets_the_formula_rule(lang, planned):
    system = generate.system_prompt(lang, planned)
    review = generate.review_system(lang, planned)
    assert generate._FORMULAS in system
    assert "the same one in every lesson" in system
    assert "grammar note says in one sentence when each is used" in system
    assert generate._FORMULAS_REVIEW in review


def test_spanish_formulas_in_generation_and_review():
    es = get_language("es")
    assert "Aquí tiene" in es.prompt_formulas and "Aquí tienes" in es.prompt_formulas
    assert '"Aquí está" is "here it is"' in es.prompt_formulas
    for planned in (False, True):
        system = generate.system_prompt("es", planned)
        review = generate.review_system("es", planned)
        # The language's formulas come right after the shared rule.
        assert generate._FORMULAS + es.prompt_formulas in system
        assert "This language's formulas:\n" + es.prompt_formulas in review


def test_languages_without_formulas_add_nothing():
    for lang in ("zh", "ja", "xx"):
        assert get_language(lang).prompt_formulas == ""
        assert "This language's formulas" not in generate.review_system(lang)


def test_formulas_is_a_pack_prompt_field_merged_over_default():
    # A storage pack can set or override it like any other prompt snippet.
    raw = pack.bundled_data("langs/es.json")
    assert raw is not None
    base = json.loads(raw)
    base["prompts"]["formulas"] = "- Spanish: x.\n"
    p = pack.parse_pack(base, "es")
    assert p.prompts.formulas == "- Spanish: x.\n"
    assert p.prompts.fsi_drills  # the rest of prompts kept
    del base["prompts"]["formulas"]
    assert pack.parse_pack(base, "es").prompts.formulas == ""
