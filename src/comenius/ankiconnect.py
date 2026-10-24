"""Push rendered lesson decks into Anki desktop through the AnkiConnect add-on.

AnkiConnect (add-on 2055492159) serves a local HTTP API while Anki is open. Each
lesson's .apkg is imported; note GUIDs are stable, so importing a lesson again updates
its cards instead of duplicating them. A final sync sends the cards to AnkiWeb, from
which AnkiMobile and AnkiDroid pick them up.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

API_VERSION = 6


class AnkiConnectError(RuntimeError):
    pass


class AnkiConnect:
    def __init__(self, url: str) -> None:
        self.url = url

    def invoke(self, action: str, **params: Any) -> Any:
        try:
            r = httpx.post(
                self.url,
                json={"action": action, "version": API_VERSION, "params": params},
                timeout=300,
            )
        except httpx.ConnectError:
            raise AnkiConnectError(
                f"AnkiConnect isn't answering at {self.url}. Is Anki open with the add-on?"
            ) from None
        body = r.json()
        if body["error"]:
            raise AnkiConnectError(f"{action}: {body['error']}")
        return body["result"]


def push_decks(out_dir: Path, anki: AnkiConnect, *, sync: bool = True) -> list[Path]:
    """Import every rendered lesson deck under `out_dir`, then sync to AnkiWeb."""
    if anki.invoke("version") < API_VERSION:
        raise AnkiConnectError(f"AnkiConnect API version {API_VERSION}+ is needed; update it.")
    decks = sorted(out_dir.glob("*/lesson.apkg"))
    for deck in decks:
        # AnkiConnect resolves the path against Anki's media folder; an absolute path wins.
        anki.invoke("importPackage", path=str(deck.resolve()))
    if sync:
        anki.invoke("sync")
    return decks


# -- review history ------------------------------------------------------------------

SKIPPED_TYPES = {4}  # revlog type 4: manual reschedule, not a review (also 0-ease rows)


def history_entries(anki: AnkiConnect, lang: str) -> tuple[list[dict], int]:
    """Review-log entries (reviews.py) for every Comenius card of `lang` in Anki, from
    its revlog, and how many cards they cover.

    Cards are matched by recomputing the note GUID from the note's fields, exactly as
    anki.py made it, plus the template's ord, so the ids are the page's card ids.
    """
    import genanki

    from .anki import deck_name
    from .cards import card_id

    ids = anki.invoke("findCards", query=f'"deck:{deck_name(lang)}"')
    if not ids:
        return [], 0
    info = anki.invoke("cardsInfo", cards=ids)
    ours: dict[int, str] = {}
    for c in info:
        fields = {k: v["value"] for k, v in c["fields"].items()}
        model = c.get("modelName", "")
        if model.startswith("Comenius Vocab") and fields.get("Word"):
            guid = genanki.guid_for("comenius", lang, "vocab", fields["Word"].lower())
        elif model.startswith("Comenius Sentence") and fields.get("Text"):
            guid = genanki.guid_for("comenius", lang, "sentence", fields["Text"])
        else:
            continue
        ours[c["cardId"]] = card_id(guid, c["ord"])
    revlog = anki.invoke("getReviewsOfCards", cards=[str(i) for i in ours])
    entries = []
    for cid, reviews in revlog.items():
        card = ours.get(int(cid))
        if card is None:
            continue
        for r in reviews:
            if r.get("type") in SKIPPED_TYPES or not 1 <= int(r.get("ease", 0)) <= 4:
                continue
            entries.append(
                {
                    "id": f"anki-{r['id']}",
                    "card": card,
                    "grade": int(r["ease"]),
                    "at": int(r["id"]),  # revlog ids are the review's epoch ms
                    "elapsed_ms": int(r.get("time") or 0),
                    "client": "anki",
                }
            )
    return sorted(entries, key=lambda e: e["at"]), len({e["card"] for e in entries})
