"""`comenius anki import-history`: Anki revlogs become review-log entries with the
page's card ids (ankiconnect.history_entries)."""

import genanki

from comenius.ankiconnect import history_entries
from comenius.cards import card_id

T0 = 1_700_000_000_000


class FakeAnki:
    def __init__(self):
        self.calls = []

    def invoke(self, action, **params):
        self.calls.append((action, params))
        if action == "findCards":
            return [11, 12, 13, 14]
        if action == "cardsInfo":
            return [
                {
                    "cardId": 11,
                    "ord": 0,
                    "modelName": "Comenius Vocab",
                    "fields": {"Word": {"value": "Cuenta"}, "Meaning": {"value": "bill"}},
                },
                {
                    "cardId": 12,
                    "ord": 1,
                    "modelName": "Comenius Sentence",
                    "fields": {"Text": {"value": "¿Me trae la cuenta?"}},
                },
                {"cardId": 13, "ord": 0, "modelName": "Basic", "fields": {"Front": {"value": "x"}}},
                {
                    "cardId": 14,
                    "ord": 0,
                    "modelName": "Comenius Vocab",
                    "fields": {"Word": {"value": "mesa"}},
                },
            ]
        if action == "getReviewsOfCards":
            assert sorted(params["cards"]) == ["11", "12", "14"]  # not the Basic note
            return {
                "11": [
                    {"id": T0, "ease": 3, "type": 0, "time": 4000},
                    {"id": T0 + 86_400_000, "ease": 1, "type": 1, "time": 9000},
                    {"id": T0 + 90_000_000, "ease": 0, "type": 4, "time": 0},  # reschedule
                ],
                "12": [{"id": T0 + 5000, "ease": 4, "type": 0, "time": 2000}],
                "14": [],
            }
        raise AssertionError(action)


def test_history_entries_use_the_page_card_ids():
    entries, cards = history_entries(FakeAnki(), "es")
    vocab = card_id(genanki.guid_for("comenius", "es", "vocab", "cuenta"), 0)
    sentence = card_id(genanki.guid_for("comenius", "es", "sentence", "¿Me trae la cuenta?"), 1)
    assert cards == 2
    assert [(e["card"], e["grade"], e["at"]) for e in entries] == [
        (vocab, 3, T0),
        (sentence, 4, T0 + 5000),
        (vocab, 1, T0 + 86_400_000),
    ]
    assert entries[0]["id"] == f"anki-{T0}" and entries[0]["client"] == "anki"
    assert entries[0]["elapsed_ms"] == 4000
