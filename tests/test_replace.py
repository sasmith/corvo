"""Replacing a published lesson with a new version of it (replace.py; feedback
20261110-013730-f04783: "an option to regenerate or reject a lesson ... a replacement
lesson after those changes are incorporated").

The new version comes from the lesson's own spec, written fresh (no generation cache)
with today's prompts and rendered with today's settings; it keeps the lesson's id and
number, is published under new file names and a new episode GUID, takes the old one's
place in the learner state and the flashcards, and a failed attempt leaves the old one.
"""

import json
from datetime import UTC, datetime, timedelta

import pytest

from corvo import cloud, listened, manifest, replace
from corvo.config import FeedConfig
from corvo.feed import feed_xml
from corvo.generate import GenerationReport, Generator
from corvo.schema import DialogLine, NewWord, ReviewItem
from corvo.state import LearnerState, item_id
from tests.test_cloud import (  # noqa: F401  (fixtures)
    BUCKET,
    NOW,
    _cfg,
    _store,
    aws,
    fake_generate,
    lambda_env,
)
from tests.test_listened import web  # noqa: F401  (fixture)


def _line(script, text, translation):
    return DialogLine(**{**script.dialog[0].model_dump(), "text": text, "translation": translation})


def _new_version(script, lid="es-0001"):
    """The fixture lesson rewritten: a new title, two lines and a word swapped."""
    dialog = [d for d in script.dialog if d.text not in ("¿Qué le pasa?", "Son cien pesos.")]
    dialog.append(_line(script, "Cuesta cien pesos.", "It costs a hundred pesos."))
    words = [w for w in script.new_words if w.lemma != "ayudar"]
    words.append(NewWord(**{**script.new_words[0].model_dump(), "lemma": "taller",
                               "gloss": "workshop"}))  # fmt: skip
    return script.model_copy(
        update={"id": lid, "title": "At the repair shop", "dialog": dialog, "new_words": words}
    )


# -- the learner state ---------------------------------------------------------------


def test_replacing_a_recorded_lesson_swaps_what_it_introduced(tmp_path, script):
    state = LearnerState(tmp_path / "state.db")
    state.record_lesson(script)
    # Lesson 2 uses one of lesson 1's lines again and reviews another.
    later = script.model_copy(
        update={
            "id": "es-0002",
            "dialog": [script.dialog[6]],  # "Son cien pesos."
            "new_words": [],
            "review": [ReviewItem(prompt_en="x", answer=script.dialog[0].text)],
        }
    )
    state.record_lesson(later)
    phrase = lambda t: item_id("es", "phrase", t)  # noqa: E731
    reviewed = {i.id: i for i in state.items("es", "phrase")}[phrase(script.dialog[0].text)]
    assert reviewed.stage == 1

    assert state.replace_lesson(_new_version(script)) == 1
    phrases = {i.id: i for i in state.items("es", "phrase")}
    words = {i.answer: i for i in state.items("es", "word")}
    # Only the old version had it, and nothing later used it: forgotten.
    assert phrase("¿Qué le pasa?") not in phrases and "ayudar" not in words
    # Only the old version had it, but lesson 2 used it: it's from lesson 2 now.
    assert phrases[phrase("Son cien pesos.")].first_seq == 2
    # New in the new version: introduced at lesson 1.
    assert phrases[phrase("Cuesta cien pesos.")].first_seq == 1
    assert words["taller"].first_seq == 1 and words["taller"].stage == 0
    # In both versions: kept as it was, review history included.
    kept = phrases[phrase(script.dialog[0].text)]
    assert (kept.first_seq, kept.stage, kept.due_seq) == (1, 1, reviewed.due_seq)
    assert [(lsn.id, lsn.title) for lsn in state.lessons("es")] == [
        ("es-0001", "At the repair shop"),
        ("es-0002", script.title),
    ]
    assert state.next_seq("es") == 3
    assert "Cuesta cien pesos." in state.dialogs("es")[0]

    # Replacing the reviewing lesson keeps the review it made.
    state.replace_lesson(later.model_copy(update={"title": "Again", "dialog": [script.dialog[7]]}))
    again = {i.id: i for i in state.items("es", "phrase")}
    assert again[phrase(script.dialog[0].text)].stage == 1
    assert phrase("Son cien pesos.") not in again  # lesson 2 no longer uses it
    with pytest.raises(ValueError, match="isn't recorded"):
        state.replace_lesson(script.model_copy(update={"id": "es-0009"}))


# -- file names and the feed ---------------------------------------------------------


def test_a_replaced_lesson_has_new_file_names_and_a_new_guid():
    assert manifest.file_stem({"id": "es-0023"}) == "es-0023"
    assert manifest.file_stem({"id": "es-0023", "version": 2}) == "es-0023-v2"
    entry = {"id": "es-0023", "version": 2, "title": "T", "duration_s": 60,
             "rendered_at": "2026-11-09T00:00:00+00:00",
             "files": {"lesson.mp3": 10, "lesson.pdf": 5}}  # fmt: skip
    cfg = FeedConfig(guid_prefix="comenius-es")
    xml = feed_xml([entry], cfg, "https://x/feeds/p")
    assert '<guid isPermaLink="false">comenius-es-es-0023-v2</guid>' in xml
    assert 'url="https://x/feeds/p/es-0023-v2.mp3"' in xml
    assert "https://x/feeds/p/es-0023-v2.pdf" in xml
    assert "<title>es-0023: T</title>" in xml  # same lesson, same place in the list


# -- the whole run, against moto -------------------------------------------------------


@pytest.fixture
def rewrite(monkeypatch, script):
    """Generation returns `versions[spec.id]` if set (else the fixture lesson)."""
    calls, versions, accepted = [], {}, {"ok": True}

    def generate(self, spec, *, use_cache=True, review=True):
        calls.append((spec, use_cache))
        out = versions.get(spec.id) or script.model_copy(update={"id": spec.id})
        usage = [{"model": "m", "input_tokens": 10, "output_tokens": 5}]
        report = GenerationReport(attempts=1, accepted=accepted["ok"], usage=usage)
        if not accepted["ok"]:
            report.issues = ["[review] dialog[3]: not a real scene"]
        return out, report

    monkeypatch.setattr(Generator, "__init__", lambda self, cfg, backend=None, exemplars=None: None)
    monkeypatch.setattr(Generator, "generate", generate)
    return calls, versions, accepted


def _two_lessons(aws, tmp_path):  # noqa: F811
    for run in ("run1", "run2"):
        assert cloud.run_course(_cfg(tmp_path, run), s3_client=aws, now=NOW).status == cloud.OK
    cfg = _cfg(tmp_path, "run3")
    store = _store(aws)
    listened.set_heard(cfg, store, ["es-0001"], True)
    return cfg, store


def _feed(aws):  # noqa: F811
    return aws.get_object(Bucket=BUCKET, Key="feeds/secret/feed.xml")["Body"].read().decode()


def test_a_new_version_takes_the_old_ones_place(aws, tmp_path, script, rewrite):  # noqa: F811
    calls, versions, _ = rewrite
    cfg, store = _two_lessons(aws, tmp_path)
    old_cards = store.get("courses/learner-es/out/es-0001/cards.json")
    versions["es-0001"] = _new_version(script)

    replace.request(cfg, store, "es-0001", "learner@example.com")
    result = replace.replace_lesson(cfg, "es-0001", store=store, s3_client=aws)
    assert result.status == cloud.OK, result.message

    # Written fresh from the lesson's own spec, asking for another scene.
    spec, use_cache = calls[-1]
    assert use_cache is False and spec.id == "es-0001"
    assert '"At the bike shop"' in spec.situation and "different scene" in spec.situation

    # The feed: the new episode in the old one's place, under new names.
    feed = _feed(aws)
    assert "comenius-es-0001-v2</guid>" in feed and "comenius-es-0001</guid>" not in feed
    assert "comenius-es-0002</guid>" in feed and feed.count("<item>") == 2
    assert "es-0001: At the repair shop" in feed
    keys = {o["Key"] for o in aws.list_objects_v2(Bucket=BUCKET, Prefix="feeds/")["Contents"]}
    assert {"feeds/secret/es-0001-v2.mp3", "feeds/secret/es-0001-v2.pdf"} <= keys
    assert "feeds/secret/es-0001.mp3" in keys  # the old audio stays where it was

    # The manifest, the page's list (new links, not Listened) and the outcome.
    entry = {e["id"]: e for e in cloud.remote_entries(cfg, store)}["es-0001"]
    assert entry["version"] == 2 and entry["title"] == "At the repair shop"
    index = listened.read_index(cfg, store)
    row = {x["id"]: x for x in index["lessons"]}["es-0001"]
    assert row["audio"].endswith("/es-0001-v2.mp3") and row["version"] == 2
    assert row["heard"] is False
    assert index["replace"]["status"] == replace.DONE and index["replace"]["version"] == 2
    view = replace.page_view({"current": index["replace"]})
    assert view == {"lesson": "es-0001", "status": "done", "at": view["at"], "version": 2}

    # The old version is kept; the new script is the lesson's script.
    archived = json.loads(store.get("courses/learner-es/replaced/es-0001/v1/script.json"))
    assert archived["title"] == "At the bike shop"
    assert store.get("courses/learner-es/replaced/es-0001/v1/cards.json") == old_cards
    assert store.exists("courses/learner-es/replaced/es-0001/v2/spec.yaml")
    current = json.loads(store.get("courses/learner-es/lessons/es-0001.json"))
    assert current["title"] == "At the repair shop"
    assert b"Cuesta cien pesos." in store.get("courses/learner-es/out/es-0001/cards.json")

    # The learner state: same number, the new version's lines.
    with_state = _cfg(tmp_path, "run4")
    from corvo.courses import course_state

    with course_state(with_state) as state:
        assert [x.id for x in state.lessons("es")] == ["es-0001", "es-0002"]
        assert state.lessons("es")[0].title == "At the repair shop"
        phrases = {i.answer: i for i in state.items("es", "phrase")}
        assert phrases["Cuesta cien pesos."].first_seq == 1
        assert phrases["¿Qué le pasa?"].first_seq == 2  # es-0002 has it too: it's from there
    # The cost is the course's, like any lesson's.
    costs = [json.loads(x) for x in store.get("courses/learner-es/cost.jsonl").splitlines()]
    assert sum(1 for c in costs if c.get("lesson") == "es-0001" and c["kind"] == "llm") == 2

    # A second replacement: version 3, the v2 files kept under replaced/.
    versions["es-0001"] = _new_version(script).model_copy(update={"title": "Third"})
    assert replace.replace_lesson(cfg, "es-0001", store=store, s3_client=aws).status == "ok"
    assert "comenius-es-0001-v3</guid>" in _feed(aws)
    assert store.exists("courses/learner-es/replaced/es-0001/v2/script.json")
    assert cloud.read_status(cfg, store)["status"] == cloud.OK  # the course carries on


def test_a_new_version_that_fails_its_checks_leaves_the_old_one(aws, tmp_path, script, rewrite):  # noqa: F811
    _, versions, accepted = rewrite
    cfg, store = _two_lessons(aws, tmp_path)
    versions["es-0001"] = _new_version(script)
    accepted["ok"] = False
    result = replace.replace_lesson(cfg, "es-0001", store=store, s3_client=aws)
    assert result.status == replace.FAILED and "old one stays" in result.message
    assert "comenius-es-0001</guid>" in _feed(aws)
    assert manifest.version({e["id"]: e for e in cloud.remote_entries(cfg, store)}["es-0001"]) == 1
    assert store.exists("courses/learner-es/review/es-0001-v2/es-0001.report.json")
    assert json.loads(store.get("courses/learner-es/lessons/es-0001.json"))["title"] == script.title
    assert cloud.read_status(cfg, store)["status"] == cloud.OK  # not paused
    assert listened.read_index(cfg, store)["replace"]["status"] == replace.FAILED
    assert "es-0001" in listened.read_listened(cfg, store)  # still Listened

    # A spending cap stops it before the model is called.
    class No:
        ok = False

    calls_before = len(rewrite[0])
    capped = replace.replace_lesson(cfg, "es-0001", store=store, guard=lambda: No())
    assert capped.status == replace.FAILED and "spending cap" in capped.message
    assert len(rewrite[0]) == calls_before


def test_requests_are_checked_and_limited(aws, tmp_path, script, fake_generate):  # noqa: F811
    cfg, store = _two_lessons(aws, tmp_path)
    t = datetime(2026, 11, 9, 12, tzinfo=UTC)
    with pytest.raises(replace.ReplaceRefused) as e:
        replace.request(cfg, store, "es-0009", "a", now=t)
    assert e.value.status == 404
    store.delete("courses/learner-es/specs/es-0002.yaml")
    with pytest.raises(replace.ReplaceRefused, match="too old"):
        replace.request(cfg, store, "es-0002", "a", now=t)

    first = replace.request(cfg, store, "es-0001", "a", now=t)
    assert first["status"] == replace.QUEUED and first["by"] == "a"
    assert listened.read_index(cfg, store)["replace"]["status"] == replace.QUEUED
    with pytest.raises(replace.ReplaceRefused, match="being made"):
        replace.request(cfg, store, "es-0001", "a", now=t + timedelta(minutes=5))
    # One that never finished doesn't block for good, and the page says so.
    late = t + replace.STALE + timedelta(minutes=1)
    assert replace.page_view(replace.read(cfg, store), late)["status"] == replace.FAILED
    replace.request(cfg, store, "es-0001", "a", now=late)
    replace.set_status(cfg, store, "es-0001", replace.DONE, now=late, version=2)
    replace.request(cfg, store, "es-0001", "a", now=late + timedelta(minutes=1))
    replace.set_status(cfg, store, "es-0001", replace.DONE, now=late, version=3)
    with pytest.raises(replace.ReplaceRefused) as e:  # the fourth in a day
        replace.request(cfg, store, "es-0001", "a", now=late + timedelta(minutes=2))
    assert e.value.status == 429
    replace.request(cfg, store, "es-0001", "a", now=t + timedelta(days=1, minutes=1))
    # A finished one shows for a few days, then not at all.
    replace.set_status(cfg, store, "es-0001", replace.DONE, now=t, version=4)
    assert replace.page_view(replace.read(cfg, store), t + timedelta(days=1))["version"] == 4
    assert replace.page_view(replace.read(cfg, store), t + timedelta(days=4)) is None


def test_pull_outputs_fetches_a_replaced_lesson_again(aws, tmp_path, script, rewrite):  # noqa: F811
    cfg, store = _two_lessons(aws, tmp_path)
    laptop = _cfg(tmp_path, "laptop")
    assert len(cloud.pull_outputs(laptop, store)) == 6
    rewrite[1]["es-0001"] = _new_version(script)
    replace.replace_lesson(cfg, "es-0001", store=store, s3_client=aws)
    again = cloud.pull_outputs(laptop, store)
    assert sorted(p.parent.name + "/" + p.name for p in again) == [
        "es-0001/lesson.apkg", "es-0001/lesson.pdf", "es-0001/meta.json"
    ]  # fmt: skip
    assert cloud.pull_outputs(laptop, store) == []


# -- the API and the worker ------------------------------------------------------------


def test_the_owner_asks_and_the_worker_makes_it(web, monkeypatch, script, rewrite):  # noqa: F811
    from corvo import aws_lambda

    call, tokens, queued, store = web
    cfg = aws_lambda.course_cfg("learner-es")
    store.put(cfg.storage_key("specs", "es-0001.yaml"), b"id: es-0001\nlang: es\ntopic: bikes\n")
    tok = tokens["learner-es"]
    url = "/courses/learner-es/replace"
    # The course's private link alone may not (only its owner or the admin).
    status, out = call("POST", url, tok, {"lesson": "es-0001"})
    assert status == 403 and "owner" in out["error"]
    assert queued() == []

    monkeypatch.setattr(aws_lambda, "_can_edit", lambda user, name: True)
    assert call("POST", url, tok, {})[0] == 400
    assert call("POST", url, tok, {"lesson": "es-0009"})[0] == 404
    status, out = call("POST", url, tok, {"lesson": "es-0001"})
    assert status == 202 and out["replace"]["status"] == "queued"
    assert call("POST", url, tok, {"lesson": "es-0001"})[0] == 409  # one at a time
    lessons = call("GET", "/courses/learner-es/lessons", tok)[1]
    assert lessons["replace"]["lesson"] == "es-0001" and lessons["replace"]["status"] == "queued"
    (message,) = queued()
    assert message == {"course": "learner-es", "replace": "es-0001"}


def test_the_worker_runs_a_queued_replacement(lambda_env, monkeypatch, script, rewrite):  # noqa: F811
    aws_lambda, sqs, queue = lambda_env
    sent = []
    monkeypatch.setattr(aws_lambda, "alert", lambda subject, msg: sent.append(subject))
    for _ in range(2):
        aws_lambda.work(
            {"Records": [{"body": json.dumps({"course": "learner-es", "force": True})}]}
        )
    rewrite[1]["es-0001"] = _new_version(script)
    out = aws_lambda.work({"Records": [{"body": json.dumps({"course": "learner-es",
                                                            "replace": "es-0001"})}]})  # fmt: skip
    assert out["learner-es"]["status"] == "ok", out
    cfg = aws_lambda.course_cfg("learner-es")
    entries = {e["id"]: e for e in cloud.remote_entries(cfg, cloud._store(cfg))}
    assert entries["es-0001"]["version"] == 2 and manifest.version(entries["es-0002"]) == 1
    assert sent == []

    # It fails: Alex hears, nothing is re-raised (a retry would spend again).
    rewrite[2]["ok"] = False
    out = aws_lambda.work({"Records": [{"body": json.dumps({"course": "learner-es",
                                                            "replace": "es-0002"})}]})  # fmt: skip
    assert out["learner-es"]["status"] == "failed"
    assert sent == ["Corvo: learner-es es-0002 replacement failed"]

    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr("corvo.replace.replace_lesson", boom)
    out = aws_lambda.work({"Records": [{"body": json.dumps({"course": "learner-es",
                                                            "replace": "es-0002"})}]})  # fmt: skip
    assert out["learner-es"]["status"] == "failed" and len(sent) == 2
    assert replace.read(cfg, cloud._store(cfg))["current"]["status"] == replace.FAILED
