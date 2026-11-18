"""The page's one-tap reactions (app.js with player.js, run in node with a stub DOM):
👍/👎 on a lesson row save at once and open the sheet of chips; the same thumb again
takes it back (with its chips); the player bar has the same thumbs; and the end-of-lesson
"How was this one?" opens only for an account with the prompt flag."""

from __future__ import annotations

import json
import subprocess

from tests.test_player_page import HARNESS, LESSONS
from tests.test_signin_page import WEB, needs_node

VOICES = [{"ref": "azure:es-MX-JorgeNeural", "name": "Jorge", "role": "male_1"}]


def run(scenario: str, prompt: bool = False, reactions: dict | None = None,
        status: int = 200) -> dict:  # fmt: skip
    replies = {
        "/courses/learner-es/lessons": [200, LESSONS],
        "/courses/learner-es/review": [200, {"cards": [], "settings": {}}],
        "/courses/learner-es/positions GET": [200, {"positions": {}}],
        "/courses/learner-es/reactions GET": [
            status,
            {"reactions": reactions or {}, "prompt": prompt, "voices": VOICES}
            if status == 200
            else {"error": "sign in first"},
        ],
        "/courses/learner-es/reactions POST": [200, {"reaction": {"value": "up"}}],
    }
    proc = subprocess.run(
        ["node", "-e", HARNESS, str(WEB), "https://heycorvo.com/c/learner-es", json.dumps(replies),
         "{}", scenario],
        capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def reaction_posts(out: dict) -> list:
    return [
        c["body"] for c in out["calls"]
        if c["path"].endswith("/reactions") and c["method"] == "POST"
    ]  # fmt: skip


SHEET = r"""
const sheet = () => ({ hidden: els.react.hidden, title: els["rx-title"].textContent,
  more: !els["rx-more"].hidden,
  chips: els["rx-chips"].children.map((b) => [b.dataset.target, b.getAttribute("aria-pressed")]) });
const rowThumbs = (id) => thumbViews.get(id).map(
  (b) => ({ hidden: b.hidden, on: b.classList.contains("on") }));
"""


@needs_node
def test_a_tap_saves_opens_the_chips_and_a_second_tap_takes_it_back():
    out = run(
        SHEET
        + r"""
        out.before = rowThumbs("es-0001");
        await thumbViews.get("es-0001")[0].onclick();   // 👍
        await settle();
        out.afterUp = rowThumbs("es-0001");
        out.sheet = sheet();
        // a chip: the dialog was good
        await els["rx-chips"].children.find((b) => b.dataset.target === "dialog").onclick();
        await settle();
        out.chips = sheet().chips;
        // switch to 👎: the lesson and its chip move with it
        await els["rx-down"].onclick();
        await settle();
        out.switched = sheet();
        // 👎 again: taken back, chips too
        await els["rx-down"].onclick();
        await settle();
        out.undone = { row: rowThumbs("es-0001"), sheet: sheet() };
        """
    )
    assert out["before"] == [{"hidden": False, "on": False}, {"hidden": False, "on": False}]
    assert out["afterUp"][0]["on"] and not out["afterUp"][1]["on"]
    s = out["sheet"]
    assert not s["hidden"] and s["title"] == "At the bike shop" and s["more"]
    assert [t for t, _ in s["chips"]] == ["dialog", "drills", "pace", "grammar",
                                          "voice:azure:es-MX-JorgeNeural"]  # fmt: skip
    assert ["dialog", "true"] in out["chips"]
    assert ["dialog", "true"] in out["switched"]["chips"]  # still on, now with 👎
    posts = reaction_posts(out)
    assert [(p["target"], p["value"]) for p in posts] == [
        ("lesson", "up"), ("dialog", "up"),
        ("lesson", "down"), ("dialog", "down"),
        ("lesson", None), ("dialog", None),
    ]  # fmt: skip
    assert all(p["lesson"] == "es-0001" and p["version"] == 1 for p in posts)
    assert "position" not in posts[0]  # not playing
    assert out["undone"]["row"] == [{"hidden": False, "on": False}, {"hidden": False, "on": False}]
    assert not out["undone"]["sheet"]["more"]


@needs_node
def test_text_is_optional_and_goes_with_the_thumb():
    out = run(
        SHEET
        + r"""
        await thumbViews.get("es-0002")[1].onclick();   // 👎
        await settle();
        els["rx-text"].value = "Too fast for me";
        await els["rx-send"].onclick();
        await settle();
        out.sheet = sheet();
        out.note = els.note.textContent;
        """
    )
    posts = reaction_posts(out)
    assert posts[0] == {"lesson": "es-0002", "target": "lesson", "value": "down", "version": 1}
    assert posts[1]["text"] == "Too fast for me" and posts[1]["value"] == "down"
    assert out["sheet"]["hidden"] is True  # Send closes the sheet (t_aaa92b59)
    assert out["note"] == "Thanks! Alex reads these."


@needs_node
def test_send_without_words_closes_the_sheet():
    """The thumb saved on tap; Send with nothing typed used to do nothing at all."""
    out = run(
        SHEET
        + r"""
        await thumbViews.get("es-0002")[0].onclick();   // 👍
        await settle();
        out.open = sheet().hidden;
        await els["rx-send"].onclick();
        await settle();
        out.sheet = sheet();
        """
    )
    assert out["open"] is False
    assert out["sheet"]["hidden"] is True
    assert len(reaction_posts(out)) == 1  # just the tap; Send adds nothing


@needs_node
def test_send_pressed_twice_saves_once():
    out = run(
        SHEET
        + r"""
        await thumbViews.get("es-0002")[1].onclick();   // 👎
        await settle();
        els["rx-text"].value = "Too fast for me";
        const a = els["rx-send"].onclick(), b = els["rx-send"].onclick();
        await a; await b;
        await settle();
        out.sheet = sheet();
        """
    )
    assert [p.get("text") for p in reaction_posts(out)] == [None, "Too fast for me"]
    assert out["sheet"]["hidden"] is True


@needs_node
def test_the_player_bar_thumbs_record_the_position_while_playing():
    out = run(
        SHEET
        + r"""
        Player.toggle("es-0001");
        audio.meta(100);
        audio.tick(30);
        await settle();
        out.bar = { up: els["pl-up"].hidden, down: els["pl-down"].hidden };
        await els["pl-up"].onclick();
        await settle();
        out.barOn = els["pl-up"].classList.contains("on");
        """
    )
    assert out["bar"] == {"up": False, "down": False}
    assert out["barOn"] is True
    post = reaction_posts(out)[0]
    assert post["target"] == "lesson" and post["value"] == "up" and post["position"] == 30


END = (
    SHEET
    + r"""
Player.toggle("es-0001");
audio.meta(100);
audio.tick(85);     // past 80%: auto-Listened
await settle();
out.atListened = sheet();
"""
)


@needs_node
def test_the_end_of_lesson_prompt_only_with_the_flag():
    off = run(END)
    assert off["atListened"]["hidden"] is True  # default: never asks
    on = run(END, prompt=True)
    s = on["atListened"]
    assert s["hidden"] is False and s["title"] == "How was this one?" and not s["more"]
    assert reaction_posts(on) == []  # asking saves nothing


@needs_node
def test_the_prompt_asks_once_and_not_about_a_lesson_already_rated():
    out = run(
        END
        + r"""
        closeSheet();
        audio.tick(15);   // to the end
        await settle();
        out.atEnd = sheet();
        """,
        prompt=True,
    )
    assert out["atEnd"]["hidden"] is True  # asked at 80% already
    rated = run(END, prompt=True, reactions={"es-0001": {"lesson": {"value": "up"}}})
    assert rated["atListened"]["hidden"] is True


@needs_node
def test_no_thumbs_without_an_account():
    out = run(SHEET + 'out.row = rowThumbs("es-0001"); out.bar = els["pl-up"].hidden;', status=401)
    assert out["row"] == [{"hidden": True, "on": False}, {"hidden": True, "on": False}]
