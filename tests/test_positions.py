"""Where a learner is in each lesson (positions.py; GET/POST /courses/<c>/positions)."""

from __future__ import annotations

import pytest

from corvo.positions import clean, combine, merge_ranges, played_seconds
from tests.test_listened import aws, web  # noqa: F401  (the API fixtures)


def test_ranges_merge_and_count_once():
    assert merge_ranges([[10, 20], [0, 5], [19, 30], [5.2, 6]]) == [[0, 6], [10, 30]]
    assert played_seconds(merge_ranges([[0, 50], [10, 60]])) == 60


def test_combine_keeps_everything_played_and_the_newest_position():
    a = {"pos": 40, "played": [[0, 40]], "at": 1}
    b = {"pos": 12, "played": [[60, 70]], "at": 2, "dur": 100, "no_auto": True}
    assert combine(a, b) == {"pos": 12, "played": [[0, 40], [60, 70]], "at": 2, "dur": 100,
                             "no_auto": True}  # fmt: skip
    assert combine(b, a)["pos"] == 12  # order doesn't matter: `at` decides


@pytest.mark.parametrize(
    "bad",
    [{"pos": -1}, {"pos": "x"}, {"pos": float("inf")}, {"pos": 1, "played": [[0]]}, "nope"],
)
def test_bad_entries_are_refused(bad):
    with pytest.raises((ValueError, TypeError, IndexError)):
        clean(bad)


def test_positions_api_merges_across_devices(web):  # noqa: F811
    call, tokens, _, _ = web
    tok = tokens["learner-es"]
    assert call("GET", "/courses/learner-es/positions", tok) == (200, {"positions": {}})

    phone = {"pos": 30, "played": [[0, 30]], "at": 1000, "dur": 100}
    status, body = call(
        "POST", "/courses/learner-es/positions", tok, {"positions": {"es-0001": phone}}
    )
    assert status == 200 and body["positions"]["es-0001"]["pos"] == 30

    # The laptop played a later part, later: positions merge, the newer one wins.
    laptop = {"pos": 80, "played": [[50, 80]], "at": 2000}
    body = call("POST", "/courses/learner-es/positions", tok, {"positions": {"es-0001": laptop}})[1]
    assert body["positions"]["es-0001"] == {"pos": 80, "played": [[0, 30], [50, 80]], "at": 2000,
                                            "dur": 100}  # fmt: skip
    # An older report from the phone doesn't move the position back.
    stale = {"pos": 31, "played": [[30, 31]], "at": 1500}
    call("POST", "/courses/learner-es/positions", tok, {"positions": {"es-0001": stale}})
    got = call("GET", "/courses/learner-es/positions", tok)[1]["positions"]["es-0001"]
    assert got["pos"] == 80 and got["played"] == [[0, 31], [50, 80]]

    # Each course its own; unknown lessons, bad bodies and strangers are refused.
    assert call("GET", "/courses/alex-es/positions", tokens["alex-es"])[1] == {"positions": {}}
    bad = call("POST", "/courses/learner-es/positions", tok, {"positions": {"es-0099": phone}})
    assert bad[0] == 400
    assert call("POST", "/courses/learner-es/positions", tok, {"positions": []})[0] == 400
    assert call("POST", "/courses/learner-es/positions", tok, {"nope": 1})[0] == 400
    assert call("GET", "/courses/learner-es/positions", tokens["alex-es"])[0] == 401
    assert call("POST", "/courses/learner-es/positions", None, {"positions": {}})[0] == 401
