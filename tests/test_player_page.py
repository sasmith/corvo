"""The in-app lesson player (player.js with app.js), run in node with a stub DOM.

- Auto-Listened: a lesson is marked Listened (POST .../heard, as the button does) once
  80% of it has been *played*; seeking or skipping ahead doesn't count. A toast offers
  Undo, which unmarks it, and it isn't marked again automatically.
- Resume: a lesson starts where it was left, from this device's localStorage or from
  the server (another device), and positions are sent to POST .../positions.
- The feedback form's "At about" comes from the player's <audio data-lesson>.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests.test_signin_page import WEB, needs_node

HARNESS = (Path(__file__).parent / "player_harness.js").read_text()

LESSONS = {
    "course": "learner-es",
    "title": "Spanish",
    "feed": "https://heycorvo.com/feeds/x/feed.xml",
    "can_edit": False,
    "lessons": [
        {"id": "es-0002", "title": "At the market", "date": "2026-11-10", "duration_s": 100,
         "audio": "https://heycorvo.com/feeds/x/es-0002.mp3", "pdf": None, "heard": False},
        {"id": "es-0001", "title": "At the bike shop", "date": "2026-11-09", "duration_s": 100,
         "audio": "https://heycorvo.com/feeds/x/es-0001.mp3", "pdf": None, "heard": False},
    ],
}  # fmt: skip


def run(scenario: str, storage: dict | None = None, positions: dict | None = None) -> dict:
    replies = {
        "/courses/learner-es/lessons": [200, LESSONS],
        "/courses/learner-es/review": [200, {"cards": [], "settings": {}}],
        "/courses/learner-es/positions GET": [200, {"positions": positions or {}}],
    }
    proc = subprocess.run(
        [
            "node",
            "-e",
            HARNESS,
            str(WEB),
            "https://heycorvo.com/c/learner-es",
            json.dumps(replies),
            json.dumps(storage or {}),
            scenario,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def position_posts(out: dict) -> list:
    return [c for c in out["calls"] if c["path"].endswith("/positions") and c["method"] == "POST"]


def heard_posts(out: dict) -> list:
    return [c["body"] for c in out["calls"] if c["path"].endswith("/heard")]


# -- the rules (Player.logic) ------------------------------------------------------------

LOGIC = r"""
const L = Player.logic;
const t = new L.Tracker();
const ranges = [];
const feed = (pos, wallS, rate) => {
  const r = t.sample(pos, wallS * 1000, rate);
  if (r) ranges.push(r);
};
feed(0, 0, 1); feed(1, 1, 1); feed(2, 2, 1);          // playing: 2 s
feed(60, 3, 1);                                        // a jump (seek/skip): nothing
feed(61, 4, 1);                                        // playing on from there: 1 s
feed(241, 124, 1.2);                                   // JS asleep 120 s, audio on at 1.2x: 180 s
feed(200, 125, 1);                                     // backwards: nothing
out.ranges = L.mergeRanges(ranges);
out.played = L.playedSeconds(out.ranges);
out.reached79 = L.reached([[0, 79]], 100);
out.reached80 = L.reached([[0, 40], [50, 90]], 100);
out.overlap = L.playedSeconds(L.addRange(L.addRange([[0, 50]], 10, 60), 55, 70));
out.combined = L.combine({ pos: 10, played: [[0, 10]], at: 1 },
                         { pos: 40, played: [[30, 40]], at: 2, no_auto: true });
out.resumeDone = L.resumeAt({ pos: 98 }, 100);
out.resumeMid = L.resumeAt({ pos: 42 }, 100);
const ls = [{ id: "c", heard: false, audio: "c.mp3" }, { id: "b", heard: false, audio: "b.mp3" },
            { id: "a", heard: true, audio: "a.mp3" }, { id: "z", heard: false, audio: "z.mp3" }];
out.next = L.nextUnheard(ls, "z").id;
out.keep = L.keepList(ls, "a");
"""


@needs_node
def test_played_seconds_count_listening_not_seeking():
    out = run(LOGIC)
    assert out["ranges"] == [[0, 2], [60, 241]]
    assert out["played"] == pytest.approx(183)
    assert not out["reached79"] and out["reached80"]
    assert out["overlap"] == 70  # replaying a part doesn't count twice
    assert out["combined"] == {"pos": 40, "played": [[0, 10], [30, 40]], "at": 2, "no_auto": True}
    assert out["resumeDone"] == 0 and out["resumeMid"] == 42  # a finished lesson starts over
    assert out["next"] == "b"  # the earliest not Listened, newest-first list
    assert out["keep"] == ["a.mp3", "z.mp3", "b.mp3"]  # the one playing + the next two


# -- the page ------------------------------------------------------------------------------


@needs_node
def test_80_percent_played_marks_listened_once_with_undo():
    out = run(
        r"""
        Player.toggle("es-0001");
        audio.meta(100);
        audio.tick(79);
        await settle();
        out.at79 = calls.filter((c) => c.path.endsWith("/heard")).length;
        audio.tick(1);
        await settle();
        out.toastAt80 = { hidden: els.toast.hidden, text: els["toast-text"].textContent };
        await els["toast-undo"].onclick();
        await settle();
        audio.tick(20);  // to the end: not marked again
        await settle();
        out.state = Player._state();
        """
    )
    posts = heard_posts(out)
    assert out["at79"] == 0
    assert posts == [{"lesson": "es-0001", "heard": True}, {"lesson": "es-0001", "heard": False}]
    assert out["toastAt80"] == {"hidden": False, "text": "Marked “At the bike shop” Listened"}
    assert out["toast"]["hidden"] is True  # Undo closed it
    assert out["state"]["entry"]["no_auto"] is True
    saved = position_posts(out)
    assert saved and saved[-1]["body"]["positions"]["es-0001"]["no_auto"] is True


@needs_node
def test_seeking_ahead_does_not_count():
    out = run(
        r"""
        Player.toggle("es-0001");
        audio.meta(100);
        audio.tick(10);
        for (let i = 0; i < 5; i++) els["pl-fwd"].onclick();   // +75 s by skipping
        audio.tick(14);                                         // 10 + 14 played = 24%
        els["pl-seek"].value = "990"; els["pl-seek"].onchange(); // drag to the end
        audio.tick(1);
        await settle();
        out.state = Player._state();
        """
    )
    assert heard_posts(out) == []
    played = out["state"]["entry"]["played"]
    assert sum(b - a for a, b in played) == pytest.approx(25, abs=1)


@needs_node
def test_resume_from_this_device_then_from_the_server():
    local = {"es-0001": {"pos": 42.5, "played": [[0, 42.5]], "at": 1794860000000, "dur": 100}}
    out = run(
        r"""
        Player.toggle("es-0001");
        audio.meta(100);
        out.seeks = audio.seeks.slice();
        out.plays = audio.plays;
        """,
        storage={"corvo-positions:learner-es": json.dumps(local)},
    )
    assert out["seeks"] == [42.5] and out["plays"] == 1

    # Another device got further, later: the server's position wins, plays are merged.
    remote = {"es-0001": {"pos": 70, "played": [[50, 70]], "at": 1794869000000, "dur": 100}}
    out = run(
        r"""
        Player.toggle("es-0001");
        audio.meta(100);
        out.seeks = audio.seeks.slice();
        out.state = Player._state();
        """,
        storage={"corvo-positions:learner-es": json.dumps(local)},
        positions=remote,
    )
    assert out["seeks"] == [70]
    assert out["state"]["entry"]["played"] == [[0, 42.5], [50, 70]]


@needs_node
def test_position_is_saved_on_pause_and_restored_after_a_reload():
    out = run(
        r"""
        Player.toggle("es-0002");
        audio.meta(100);
        audio.tick(30);
        audio.pause();
        await settle();
        """
    )
    posts = position_posts(out)
    sent = posts[-1]["body"]["positions"]["es-0002"]
    assert sent["pos"] == 30 and sent["played"] == [[0, 30]]
    storage = out["storage"]
    assert storage["corvo-player:learner-es"] == "es-0002"

    # Opened again: the player comes back on that lesson, paused, at 0:30.
    out = run(
        r"""
        out.loaded = Player.current();
        audio.meta(100);
        out.seeks = audio.seeks.slice();
        out.plays = audio.plays;
        out.title = els["pl-title"].textContent;
        """,
        storage=storage,
    )
    assert out["loaded"] == "es-0002" and out["seeks"] == [30] and out["plays"] == 0
    assert out["title"] == "At the market"


@needs_node
def test_feedback_form_takes_the_position_from_the_player():
    out = run(
        r"""
        Player.toggle("es-0001");
        audio.meta(100);
        audio.tick(95);
        openFeedback({ lesson: { id: "es-0001", title: "At the bike shop" } });
        out.pos = els["fb-pos"].value;
        openFeedback({ lesson: { id: "es-0002", title: "At the market" } });
        out.other = els["fb-pos"].value;
        """
    )
    assert out["pos"] == "1:35" and out["other"] == ""


@needs_node
def test_auto_play_next_moves_to_the_earliest_unheard_lesson():
    out = run(
        r"""
        els["pl-autonext"].checked = true; els["pl-autonext"].onchange();
        Player.toggle("es-0002");
        audio.meta(100);
        out.loop = audio.loop;  // so iOS never sees a natural end (see player.js)
        audio.tick(100);
        await settle();
        audio._t = 0; audio.fire("seeking");  // the loop wraps round: the end
        out.after = Player.current();
        out.plays = audio.plays;
        """
    )
    assert out["loop"] is True
    assert out["after"] == "es-0001" and out["plays"] == 2
    assert heard_posts(out) == [{"lesson": "es-0002", "heard": True}]
    saved = json.loads(out["storage"]["corvo-positions:learner-es"])
    assert saved["es-0002"]["pos"] >= 95  # finished, though the audio has wrapped to 0:00
