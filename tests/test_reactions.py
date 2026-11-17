"""One-tap lesson reactions (reactions.py): storage, latest-wins and undo, what becomes
feedback (only a 👎 with text), the end-of-lesson prompt's per-account flag, the casting
weights (bounds, decay, never zero, reset), exemplar selection and the prompts that carry
them, and Alex's admin view."""

from __future__ import annotations

import json
import random

import pytest

from corvo import reactions as rx
from corvo.config import LLMConfig, PoolVoice, TTSConfig
from corvo.schema import LessonScript
from corvo.voices import cast_for
from tests.test_accounts import KEY, site, table  # noqa: F401 (fixtures)
from tests.test_cloud import fake_generate  # noqa: F401 (fixture)
from tests.test_feedback import ADMIN, META, fbapp, triage  # noqa: F401 (fixtures)
from tests.test_intake_web import PAT, app  # noqa: F401 (fixtures)
from tests.test_listened import aws, web  # noqa: F401 (fixtures)

DAY = 86400
NOW = 1_794_900_000.0
DALIA = "azure:es-MX-DaliaNeural"
JORGE = "azure:es-MX-JorgeNeural"


class Mem:
    """A dict as storage (get/put/delete)."""

    def __init__(self):
        self.d: dict[str, bytes] = {}

    def get(self, key):
        return self.d.get(key)

    def put(self, key, data):
        self.d[key] = data

    def delete(self, key):
        self.d.pop(key, None)


def r(lesson, target, value, at=NOW, **kw):
    return {"lesson": lesson, "target": target, "value": value, "at": at, **kw}


# -- casting weights -----------------------------------------------------------------------


def test_weights_move_by_half_a_doubling_and_stay_within_half_and_double():
    one_up = rx.voice_weights([r("es-0001", f"voice:{JORGE}", "up")], NOW)
    assert one_up == {JORGE: pytest.approx(2**0.5, abs=1e-3)}
    many_up = rx.voice_weights([r(f"es-{i:04d}", f"voice:{JORGE}", "up") for i in range(9)], NOW)
    assert many_up[JORGE] == rx.MAX_WEIGHT == 2.0
    many_down = rx.voice_weights(
        [r(f"es-{i:04d}", f"voice:{DALIA}", "down") for i in range(30)], NOW
    )
    assert many_down[DALIA] == rx.MIN_WEIGHT == 0.5  # never zero
    mixed = rx.voice_weights(
        [r("es-0001", f"voice:{JORGE}", "up"), r("es-0002", f"voice:{JORGE}", "down")], NOW
    )
    assert mixed[JORGE] == 1.0


def test_weights_fade_with_a_60_day_half_life_and_reset():
    old = [r("es-0001", f"voice:{JORGE}", "up", at=NOW - 60 * DAY)]
    assert rx.voice_weights(old, NOW)[JORGE] == pytest.approx(2**0.25, abs=1e-3)
    ancient = [r("es-0001", f"voice:{JORGE}", "up", at=NOW - 3 * 365 * DAY)]
    assert rx.voice_weights(ancient, NOW)[JORGE] == pytest.approx(1.0, abs=1e-3)
    assert rx.voice_weights(old, NOW, reset_at=NOW - DAY) == {}  # before the reset
    cleared = [r("es-0001", f"voice:{JORGE}", None)]
    assert rx.voice_weights(cleared, NOW) == {}  # taken back: no effect
    parts = [r("es-0001", "lesson", "down"), r("es-0001", "dialog", "down")]
    assert rx.voice_weights(parts, NOW) == {}  # only voice chips move voices


def _pool():
    return [
        PoolVoice(provider="azure", voice=v, lang="es", gender="male")
        for v in ("es-MX-JorgeNeural", "es-MX-LibertoNeural", "es-ES-AlvaroNeural")
    ] + [PoolVoice(provider="azure", voice="es-MX-DaliaNeural", lang="es", gender="female")]


def _fixture_script() -> LessonScript:
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    return LessonScript.model_validate_json(
        (root / "fixtures/lessons/es-0001.json").read_text("utf-8")
    )


@pytest.fixture
def male_script():
    s = _fixture_script()
    male = next((sp for sp in s.speakers if sp.voice_role.startswith("male")), None)
    if male is None:
        pytest.skip("fixture lesson has no male speaker")
    return s.model_copy(update={"speakers": [male]})


def _picks(script, weights, n=300):
    cfg = TTSConfig(provider="pool", pool=_pool(), narrators=["azure:en-US-AvaNeural"],
                    voice_weights=weights)  # fmt: skip
    role = script.speakers[0].voice_role
    out = []
    for i in range(n):
        s = script.model_copy(update={"id": f"es-{i:04d}"})
        out.append(str(cast_for(s, cfg, available={"azure"})[role]))
    return out


def test_casting_follows_the_weights_and_never_drops_a_voice(male_script):
    neutral = _picks(male_script, {})
    # All neutral: exactly the casts there were before weights (rng.choice).
    assert _picks(male_script, {JORGE: 1.0}) == neutral
    favoured = _picks(male_script, {JORGE: 2.0, "azure:es-MX-LibertoNeural": 0.5})
    assert favoured.count(JORGE) > neutral.count(JORGE) * 1.4
    assert favoured.count("azure:es-MX-LibertoNeural") < neutral.count("azure:es-MX-LibertoNeural")
    # A disliked voice (even a weight of 0 or less, which the bounds lift to 0.5) stays.
    floored = _picks(male_script, {JORGE: 0.0})
    assert 0 < floored.count(JORGE) < neutral.count(JORGE)
    assert rx.clamp_weight(-3) == 0.5 and rx.clamp_weight(99) == 2.0
    assert rx.clamp_weight("x") == 1.0 and rx.clamp_weight(float("nan")) == 1.0


def test_weights_view_lists_every_pool_voice_neutral_at_first():
    pool = [{"ref": JORGE, "name": "Jorge (azure)"}, {"ref": DALIA, "name": "Dalia (azure)"}]
    view = rx.weights_view(pool, {"reactions": [], "voice_reset_at": 0}, NOW)
    assert [v["weight"] for v in view] == [1.0, 1.0]
    snap = {"reactions": [r("es-0001", f"voice:{JORGE}", "up", email="a")], "voice_reset_at": 0}
    view = rx.weights_view(pool, snap, NOW)
    assert view[0]["weight"] > 1 and view[0]["up"] == 1 and view[1]["weight"] == 1.0


# -- exemplars ------------------------------------------------------------------------------


SCRIPT = {
    "id": "es-0003", "title": "At the bakery", "setting": "Ana buys bread.",
    "speakers": [{"id": "A", "name": "Ana", "voice_role": "female_1"},
                 {"id": "B", "name": "Luis", "voice_role": "male_1"}],
    "dialog": [{"speaker": "A", "text": "Buenos días.", "translation": "Good morning."},
               {"speaker": "B", "text": "¿Qué le doy?", "translation": "What can I get you?"}],
    "grammar_note": "Le doy: indirect object.",
    "drills": [{"type": "substitution", "mode": "simple", "items": [
        {"cue": "pan", "answer": "Quiero pan."}, {"cue": "café", "answer": "Quiero café."}]}],
}  # fmt: skip


def test_liked_lessons_most_recent_first_and_never_a_disliked_one():
    reactions = [
        r("es-0001", "lesson", "up", at=NOW - 5 * DAY),
        r("es-0002", "dialog", "up", at=NOW - 1 * DAY),
        r("es-0003", "lesson", "up", at=NOW - 3 * DAY),
        r("es-0004", "lesson", "up", at=NOW),
        r("es-0004", "dialog", "down", at=NOW),  # liked the lesson, not its dialog: out
        r("es-0005", "drills", "up", at=NOW),  # only the drills: not an exemplar
        r("es-0006", "lesson", None, at=NOW),  # taken back
        r("es-0007", "lesson", "down", at=NOW),
    ]
    assert rx.liked_lessons(reactions) == ["es-0002", "es-0003", "es-0001"]
    assert rx.liked_lessons(reactions, skip={"es-0002"}) == ["es-0003", "es-0001"]


def test_exemplars_keep_three_within_the_budget_and_the_liked_version():
    scripts = {f"es-000{i}": {**SCRIPT, "id": f"es-000{i}"} for i in range(1, 6)}
    reactions = [
        r(f"es-000{i}", "lesson", "up", at=NOW - i * DAY, email="pat@example.com")
        for i in range(1, 6)
    ]
    reactions.append(r("es-0001", "grammar", "up", at=NOW, text="loved this"))
    reactions[0]["text"] = "great scene"
    ex = rx.exemplars(reactions, scripts.get)
    assert ex.lessons == ["es-0001", "es-0002", "es-0003"]  # the 3 most recent
    assert (
        "Lesson es-0001: At the bakery" in ex.text
        and "Ana: Buenos días. (Good morning.)" in ex.text
    )
    assert "The learner said: great scene" in ex.text
    assert "Grammar note: Le doy" in ex.text  # liked, so it's shown
    assert "Grammar note" not in ex.text.split("Lesson es-0002")[1]  # not liked there
    assert ex.tokens == rx.estimate_tokens(rx.EXEMPLAR_INTRO) + 2 + rx.estimate_tokens(ex.text)
    # Replaced since it was liked: that version is gone, so it's left out.
    ex = rx.exemplars(reactions, scripts.get, versions={"es-0001": 2})
    assert ex.lessons == ["es-0002", "es-0003", "es-0004"]
    assert ex.skipped["es-0001"] == "replaced since it was liked"
    # A tight budget keeps what fits.
    one = rx.estimate_tokens(rx.exemplar_block(scripts["es-0002"], ["the lesson"])) + 2
    ex = rx.exemplars(reactions, scripts.get, budget=one + 1, versions={"es-0001": 2})
    assert ex.lessons == ["es-0002"] and "over the budget" in ex.skipped["es-0003"]
    assert rx.exemplars([], scripts.get).text == ""


def test_the_generator_and_reviewer_get_the_exemplars(tmp_path):
    from corvo.generate import Generator, _spec_hash
    from tests.test_generate import make_spec

    ex = rx.Exemplars(
        lessons=["es-0003"], text=rx.exemplar_block(SCRIPT, ["the lesson"]), tokens=99
    )
    seen = []

    class Backend:
        usage: list = []

        def call(self, *, model, system, name, schema, turns, max_tokens):
            seen.append((name, system, turns))
            raise RuntimeError("stop here")

    gen = Generator(LLMConfig(cache_dir=tmp_path), backend=Backend(), exemplars=ex)
    with pytest.raises(RuntimeError):
        gen.generate(make_spec())
    name, system, turns = seen[0]
    assert rx.EXEMPLAR_INTRO in turns[0][1] and "Lesson es-0003: At the bakery" in turns[0][1]
    assert "Lesson es-0003" not in system  # the cached system prompt is unchanged
    with pytest.raises(RuntimeError):
        gen.review(_fixture_script(), make_spec())
    assert rx.REVIEW_INTRO in seen[1][2][0][1] and "At the bakery" in seen[1][2][0][1]
    # No exemplars: the cache key is what it was.
    spec = make_spec()
    assert _spec_hash(spec, LLMConfig()) == _spec_hash(spec, LLMConfig(), "")
    assert _spec_hash(spec, LLMConfig()) != _spec_hash(spec, LLMConfig(), "x")
    plain = Generator(LLMConfig(cache_dir=tmp_path), backend=Backend())
    seen.clear()
    with pytest.raises(RuntimeError):
        plain.generate(make_spec())
    assert rx.EXEMPLAR_INTRO not in seen[0][2][0][1]


def test_apply_signals_sets_the_weights_and_reads_the_liked_scripts():
    from corvo.config import Config

    cfg = Config(course="pat-es")
    shared, store = Mem(), Mem()
    store.put("courses/pat-es/lessons/es-0003.json", json.dumps(SCRIPT).encode())
    rx.write_snapshot(shared, "pat-es", [
        {"lesson": "es-0003", "target": "lesson", "value": "up", "at": NOW, "email": "p"},
        {"lesson": "es-0003", "target": f"voice:{JORGE}", "value": "up", "at": NOW, "email": "p"},
        {"lesson": "es-0004", "target": "lesson", "value": None, "at": NOW, "email": "p"},
    ])  # fmt: skip
    snap = json.loads(shared.get("courses/pat-es/reactions.json"))
    assert len(snap["reactions"]) == 2  # cleared ones aren't kept
    ex = rx.apply_signals(cfg, shared, store, now=NOW)
    assert cfg.tts.voice_weights == {JORGE: pytest.approx(1.414, abs=1e-3)}
    assert ex.lessons == ["es-0003"] and ex.tokens > 0
    # Nothing yet: neutral, no exemplars.
    cfg2 = Config(course="other")
    assert rx.apply_signals(cfg2, shared, store, now=NOW).text == ""
    assert cfg2.tts.voice_weights == {}


# -- the API ------------------------------------------------------------------------------


def post(f, body, bearer=None):
    return f["req"]("POST", f"/courses/{f['course']}/reactions", body, bearer=bearer or f["pat"])


def get(f, query="", bearer=None):
    path = f"/courses/{f['course']}/reactions" + (f"?{query}" if query else "")
    return f["req"]("GET", path, bearer=bearer or f["pat"])


def test_one_tap_saves_the_latest_wins_and_undo_keeps_history(fbapp):  # noqa: F811
    f = fbapp
    status, out, _ = post(f, {"lesson": "es-0001", "target": "lesson", "value": "up"})
    assert status == 200, out
    assert out["reaction"]["value"] == "up"
    status, out, _ = get(f)
    assert out["reactions"] == {"es-0001": {"lesson": {"value": "up"}}}
    assert out["prompt"] is False  # off by default
    post(f, {"lesson": "es-0001", "target": "lesson", "value": "down"})  # changed my mind
    post(f, {"lesson": "es-0001", "target": "dialog", "value": "down", "position": 42})
    _, out, _ = get(f)
    assert out["reactions"]["es-0001"] == {"lesson": {"value": "down"}, "dialog": {"value": "down"}}
    post(f, {"lesson": "es-0001", "target": "dialog", "value": None})  # undo
    _, out, _ = get(f)
    assert out["reactions"]["es-0001"] == {"lesson": {"value": "down"}}
    item = f["acc"].reaction(f["course"], PAT, "es-0001", "lesson")
    assert [h["value"] for h in item["history"]] == ["up", "down"]
    dialog = f["acc"].reaction(f["course"], PAT, "es-0001", "dialog")
    assert "value" not in dialog and dialog["position_s"] == 42.0
    assert [h["value"] for h in dialog["history"]] == ["down", None]
    # The course's snapshot (what casting and exemplars read) has only what stands.
    snap = json.loads(f["store"].get(f"courses/{f['course']}/reactions.json"))
    assert [(x["target"], x["value"]) for x in snap["reactions"]] == [("lesson", "down")]


def test_reactions_never_become_feedback_unless_a_thumbs_down_has_words(fbapp):  # noqa: F811
    f = fbapp
    post(f, {"lesson": "es-0001", "target": "lesson", "value": "up", "text": "Loved it!"})
    post(f, {"lesson": "es-0001", "target": f"voice:{META['voices']['male_1']}", "value": "down"})
    assert f["acc"].feedback_items() == []  # no item, so no triage, no mail, no card
    triage(f)
    assert f["mail"].sent == []
    status, out, _ = post(f, {"lesson": "es-0001", "target": "lesson", "value": "down",
                              "text": "Too fast for me", "position": 30})  # fmt: skip
    assert status == 200 and out["reaction"]["feedback"]
    items = f["acc"].feedback_items()
    assert len(items) == 1
    item = items[0]
    assert item["text"] == "👎 (voice: Andres): Too fast for me"
    assert item["chip"] == "voices" and item["lesson"] == "es-0001" and item["position_s"] == 30
    assert item["status"] == "new"  # the normal flow from here (triage, Alex)
    # The same words again don't make another one; new words do.
    post(f, {"lesson": "es-0001", "target": "lesson", "value": "down", "text": "Too fast for me"})
    assert len(f["acc"].feedback_items()) == 1


def test_what_a_reaction_may_name(fbapp):  # noqa: F811
    f = fbapp
    bad = [
        ({"lesson": "nope", "value": "up"}, 400),
        ({"lesson": "es-0001", "target": "plot", "value": "up"}, 400),
        ({"lesson": "es-0001", "value": "meh"}, 400),
        ({"lesson": "es-0001", "target": "voice:polly:Nobody", "value": "up"}, 400),
        ({"lesson": "es-0001", "value": "up", "text": "x" * 2001}, 400),
    ]
    for body, code in bad:
        status, out, _ = post(f, body)
        assert status == code, (body, out)
    status, out, _ = get(f, "lesson=es-0001")
    assert {v["ref"] for v in out["voices"]} == set(META["voices"].values())
    assert {v["name"] for v in out["voices"]} >= {"Dalia", "Andres"}
    # Someone without the course, and nobody signed in.
    other = f["login"]("someone@example.com")
    f["acc"].put_user("someone@example.com", [])
    assert post(f, {"lesson": "es-0001", "value": "up"}, bearer=other)[0] == 403
    assert f["req"]("POST", f"/courses/{f['course']}/reactions", {"lesson": "es-0001"})[0] == 401


def test_the_end_of_lesson_prompt_is_a_per_account_flag(fbapp, monkeypatch, tmp_path):  # noqa: F811
    from typer.testing import CliRunner

    from corvo.cli import app as cli
    from tests.test_accounts import BUCKET, REGION, TABLE

    monkeypatch.chdir(tmp_path)
    (tmp_path / "corvo.toml").write_text(
        f'[storage]\nurl = "s3://{BUCKET}/data"\nregion = "{REGION}"\n'
    )
    f = fbapp
    assert get(f)[1]["prompt"] is False
    out = CliRunner().invoke(cli, ["accounts", "lesson-prompt", PAT, "on", "--table", TABLE])
    assert out.exit_code == 0, out.output
    assert get(f)[1]["prompt"] is True
    assert f["acc"].user(PAT)["lesson_prompt"] is True
    # Others stay off.
    f["acc"].put_user(ADMIN, [f["course"]])
    assert get(f, bearer=f["admin"])[1]["prompt"] is False
    CliRunner().invoke(cli, ["accounts", "lesson-prompt", PAT, "off", "--table", TABLE])
    assert get(f)[1]["prompt"] is False and "lesson_prompt" not in f["acc"].user(PAT)


def test_settings_show_the_weights_and_the_owner_resets_them(fbapp):  # noqa: F811
    f = fbapp
    course = f["course"]
    key = f"courses/{course}/course.toml"  # Pat's course on the voice pool
    f["store"].put(key, f["store"].get(key) + b'\n[tts]\nprovider = "pool"\n')
    _, view, _ = f["req"]("GET", f"/courses/{course}/settings", bearer=f["pat"])
    weights = {w["ref"]: w["weight"] for w in view["voice_weights"]}
    assert weights and set(weights.values()) == {1.0}  # all neutral at the start
    andres = META["voices"]["male_1"]
    assert andres in weights
    post(f, {"lesson": "es-0001", "target": f"voice:{andres}", "value": "up"})
    _, view, _ = f["req"]("GET", f"/courses/{course}/settings", bearer=f["pat"])
    assert {w["ref"]: w["weight"] for w in view["voice_weights"]}[andres] > 1
    status, out, _ = f["req"]("POST", f"/courses/{course}/weights", {}, bearer=f["pat"])
    assert status == 200 and {w["weight"] for w in out["voice_weights"]} == {1.0}
    snap = json.loads(f["store"].get(f"courses/{course}/reactions.json"))
    assert snap["voice_reset_at"] > 0
    other = f["login"]("someone@example.com")
    f["acc"].put_user("someone@example.com", [course])
    assert f["req"]("POST", f"/courses/{course}/weights", {}, bearer=other)[0] == 403


def test_admin_sees_reactions_and_a_weekly_line_per_course(fbapp):  # noqa: F811
    f = fbapp
    post(f, {"lesson": "es-0001", "target": "lesson", "value": "up"})
    post(f, {"lesson": "es-0001", "target": "dialog", "value": "up"})
    post(f, {"lesson": "es-0001", "target": "pace", "value": "down"})
    post(f, {"lesson": "es-0001", "target": f"voice:{DALIA}", "value": "up"})
    status, out, _ = f["req"]("GET", "/admin/api/feedback", bearer=f["admin"])
    assert status == 200, out
    week = out["reactions"]["week"]
    assert week == [{"course": f["course"], "line": "2 👍 1 👎; Dalia 👍×1"}]
    rows = out["reactions"]["reactions"]
    assert {(x["label"], x["value"]) for x in rows} >= {("dialog", "up"), ("voice: Dalia", "up")}
    assert f["req"]("GET", "/admin/api/feedback", bearer=f["pat"])[0] == 403


def test_the_next_lesson_run_gets_the_weights_and_the_exemplars(fbapp, fake_generate, monkeypatch):  # noqa: F811
    from corvo import aws_lambda
    from corvo.generate import Generator

    f = fbapp
    name = f["course"]
    andres = META["voices"]["male_1"]
    liked = "es-0009"  # an earlier lesson (the run makes es-0001 here)
    f["store"].put(
        f"courses/{name}/lessons/{liked}.json", json.dumps({**SCRIPT, "id": liked}).encode()
    )
    f["store"].put(f"courses/{name}/out/{liked}/meta.json", json.dumps(META).encode())
    post(f, {"lesson": liked, "target": "lesson", "value": "up", "text": "Fun scene"})
    post(f, {"lesson": liked, "target": f"voice:{andres}", "value": "up"})
    seen: dict = {}
    real = rx.apply_signals

    def spy(cfg, shared, store, **kw):
        ex = real(cfg, shared, store, **kw)
        seen["weights"] = dict(cfg.tts.voice_weights)
        return ex

    def init(self, cfg, backend=None, exemplars=None):
        seen["exemplars"] = exemplars

    monkeypatch.setattr(rx, "apply_signals", spy)
    monkeypatch.setattr(Generator, "__init__", init)
    aws_lambda._memo.clear()
    out = aws_lambda.work({"Records": [{"body": json.dumps({"course": name, "force": True})}]})
    assert out[name]["status"] == "ok", out
    assert seen["weights"] == {andres: pytest.approx(1.414, abs=1e-3)}
    ex = seen["exemplars"]
    assert ex.lessons == [liked] and "The learner said: Fun scene" in ex.text


def test_week_line_counts_only_the_last_seven_days():
    reactions = [
        r("es-0001", "lesson", "up", at=NOW),
        r("es-0002", "lesson", "up", at=NOW - 2 * DAY),
        r("es-0003", "lesson", "down", at=NOW - 8 * DAY),
        r("es-0001", f"voice:{JORGE}", "up", at=NOW),
        r("es-0002", f"voice:{JORGE}", "up", at=NOW),
        r("es-0003", f"voice:{JORGE}", "up", at=NOW),
        r("es-0003", f"voice:{DALIA}", None, at=NOW),
    ]
    assert rx.week_line(reactions, NOW) == "2 👍; Jorge 👍×3"
    assert rx.week_line([], NOW) == "no reactions"


def test_estimate_tokens_counts_cjk_as_a_token_each():
    assert rx.estimate_tokens("a" * 35) == 10
    assert rx.estimate_tokens("日本語") == 3


def test_random_is_seeded_per_lesson(male_script):
    # Weighted casts are still the same for the same lesson every time.
    w = {JORGE: 2.0}
    assert _picks(male_script, w, n=20) == _picks(male_script, w, n=20)
    random.seed(1)  # the global random doesn't matter
    assert _picks(male_script, w, n=20) == _picks(male_script, w, n=20)
