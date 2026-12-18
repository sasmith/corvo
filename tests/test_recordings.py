"""The speaking pilot (recordings.py): upload records, processing (transcribe → align →
score) with a scripted model, the log-only production evidence and the course view, the
report, the spend, and the page's API, the worker's message and the mic test page."""

from __future__ import annotations

import io
import json
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from corvo import align, spend
from corvo import recordings as rc
from corvo.config import Config, LLMConfig, StorageConfig
from corvo.speech import Transcript
from corvo.storage import LocalStorage
from tests.test_align import ANSWERS, learner, timeline

LESSON = "es-0099"
SCRIPT = {
    "id": LESSON, "lang": "es", "dialect": "es-MX", "title": "Weekend trains",
    "grammar_points": ["es.a1.presente_irregular"],
    "drills": [{"type": "substitution", "mode": "replacement", "model": ANSWERS[0],
                "items": [{"cue": a.split()[-1], "answer": a} for a in ANSWERS[:19]]},
               {"type": "translation",
                "items": [{"prompt_en": "Where is the station?",
                           "answers": [ANSWERS[19], "¿Dónde queda la estación?"]}]}],
}  # fmt: skip


def wav_bytes(seconds: float) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * int(seconds * 16000))
    return buf.getvalue()


@pytest.fixture
def course(tmp_path):
    cfg = Config(course="pat-es", lang="es", storage=StorageConfig(url=str(tmp_path / "store")),
                 cost_log=tmp_path / "cost.jsonl",
                 llm=LLMConfig(model="claude-opus-5-5"))  # fmt: skip
    store = LocalStorage(tmp_path / "store")
    tl = timeline()
    store.put(cfg.storage_key("out", LESSON, "timeline.json"), json.dumps(tl).encode())
    store.put(cfg.storage_key("out", LESSON, "script.json"), json.dumps(SCRIPT).encode())
    return SimpleNamespace(cfg=cfg, store=store, tl=tl, tmp=tmp_path)


def presign(key, ctype):
    return {"url": f"https://example.invalid/{key}", "headers": {"content-type": ctype}}


def uploaded(c, filename="New Recording 3.m4a", seconds=None) -> str:
    seconds = seconds or c.tl["duration_s"] + 40
    data = wav_bytes(seconds)
    out = rc.start_upload(c.cfg, c.store, LESSON, filename, len(data), "pat@example.com",
                          presign, {LESSON})  # fmt: skip
    rec = rc.read_record(c.cfg, c.store, LESSON, out["id"])
    c.store.put(rec["audio_key"], data)
    rc.finish_upload(c.cfg, c.store, LESSON, out["id"])
    return out["id"]


class ScriptedScorer:
    """The model, scripted: every heard item is `produced` unless `verdicts` says else."""

    def __init__(self, verdicts=None):
        self.verdicts = verdicts or {}
        self.usage = []
        self.extra = {}
        self.calls = []

    def call(self, *, model, system, name, schema, turns, max_tokens):
        self.calls.append({"model": model, "system": system, "turns": turns, "extra": self.extra})
        self.usage.append({"model": model, "input_tokens": 5200, "output_tokens": 3000,
                           "cache_creation_input_tokens": 0,
                           "cache_read_input_tokens": 0})  # fmt: skip
        items = []
        for line in turns[0][1].split("\n"):
            if line.startswith("item "):
                n = int(line.split()[1])
                v = {"item": n, "status": "produced", "ok": [f"word:w{n}"], "wrong": [],
                     "missing": []}  # fmt: skip
                v.update(self.verdicts.get(n, {}))
                items.append(v)
        return {"items": items}


def fake_stt(words):
    def transcribe(flac, locale, region, key, samples=None):
        assert locale == "es-MX"
        return Transcript(words, 0.0, locale)

    return transcribe


def test_upload_needs_a_published_lesson_an_audio_file_and_a_size(course):
    c = course
    bad = [(LESSON, "notes.txt", 10, 400), ("es-0500", "a.m4a", 10, 404),
           (LESSON, "a.m4a", 0, 413), (LESSON, "a.m4a", rc.MAX_BYTES + 1, 413)]  # fmt: skip
    for lesson, name, size, code in bad:
        with pytest.raises(rc.RecordingError) as e:
            rc.start_upload(c.cfg, c.store, lesson, name, size, "p", presign, {LESSON})
        assert e.value.status == code
    out = rc.start_upload(c.cfg, c.store, LESSON, "Memo.M4A", 1000, "p", presign, {LESSON})
    rec = rc.read_record(c.cfg, c.store, LESSON, out["id"])
    # raw audio lives under recordings-raw/ (the 90-day lifecycle rule), not the course
    assert rec["audio_key"] == f"recordings-raw/pat-es/{LESSON}/{out['id']}.m4a"
    assert out["upload"]["headers"] == {"content-type": "audio/mp4"}
    assert rc.read_index(c.cfg, c.store)[LESSON][0]["status"] == rc.UPLOADING
    with pytest.raises(rc.RecordingError) as e:
        rc.finish_upload(c.cfg, c.store, LESSON, out["id"])  # nothing arrived
    assert e.value.status == 409
    c.store.put(rec["audio_key"], b"x")
    assert rc.finish_upload(c.cfg, c.store, LESSON, out["id"])["status"] == rc.QUEUED
    with pytest.raises(rc.RecordingError):
        rc.finish_upload(c.cfg, c.store, LESSON, "../../etc")


def test_process_scores_logs_and_builds_the_evidence(course):
    c = course
    said = {2: "Volvemos la sábado.", 3: "", 5: "¿Dónde está la estación?"}
    words = learner(c.tl, offset=40.0, said=said)
    rid = uploaded(c)
    model = ScriptedScorer({
        2: {"status": "produced_with_errors", "heard_as": "Volvemos la sábado.",
            "errors": [{"said": "la sábado", "expected": "el sábado", "kind": "gender"}],
            "ok": ["word:volver", "form:volvemos"], "wrong": ["word:sábado"], "missing": []},
        5: {"status": "avoided_or_other", "heard_as": "¿Dónde está la estación?",
            "ok": ["word:estación"], "missing": ["word:salir", "form:salen", "word:sábado"]},
    })  # fmt: skip
    out = rc.process(c.cfg, c.store, LESSON, rid, azure_key="k", region="westus2",
                     backend=model, transcribe=fake_stt(words))  # fmt: skip
    assert out.status == rc.DONE, out.message
    rec = rc.read_record(c.cfg, c.store, LESSON, rid)
    by_item = {r["item"]: r for r in rec["items"]}
    assert by_item[3]["status"] == "silent"  # nothing heard: no model call needed for it
    assert by_item[2]["status"] == "produced_with_errors"
    assert by_item[2]["errors"][0]["said"] == "la sábado"
    assert by_item[5]["status"] == "avoided_or_other"
    assert by_item[1]["status"] == "produced" and 0.5 < by_item[1]["latency_s"] < 1.2
    assert rec["summary"]["counts"]["produced"] == len(ANSWERS) - 3
    assert rec["quality"]["pieces"][0]["offset_s"] == pytest.approx(40.0, abs=0.3)
    assert "Said 17 of 20 right, 1 with errors, 1 something else, 1 silent." == rec["message"]
    # One model call, effort set, the silent item not sent.
    [call] = model.calls
    prompt = call["turns"][0][1]
    assert "item 3 " not in prompt and "item 2 " in prompt
    assert "also accepted: ¿Dónde queda la estación?" in prompt
    assert call["extra"]["output_config"]["effort"] == rc.SCORE_EFFORT
    # Cost log: speech to text ($0) and the model call, both kind "recording".
    entries = [json.loads(x) for x in Path(c.cfg.cost_log).read_text().splitlines()]
    assert [e["kind"] for e in entries] == ["recording", "recording"]
    stt, llm = entries
    assert stt["provider"] == "azure-stt" and stt["audio_seconds"] > 60
    assert spend.entry_usd(stt) == 0.0
    assert spend.entry_usd(llm) == pytest.approx((5200 * 4 + 3000 * 20) / 1e6)
    assert rec["cost_usd"] == pytest.approx(spend.entry_usd(llm), abs=1e-4)
    month = llm["at"][:7]
    assert spend.course_spend(entries, month)["recording"] == pytest.approx(spend.entry_usd(llm))
    # The transcript is kept next to the record.
    t = json.loads(c.store.get(rc.transcript_key(c.cfg, LESSON, rid)))
    assert len(t["words"]) == len(words)
    # Production evidence: per item id, attempts and successes.
    prod = json.loads(c.store.get(rc.production_key(c.cfg)))
    items = prod["items"]
    assert items["es:word:volver"]["attempts"] == 1 and items["es:word:volver"]["successes"] == 1
    assert items["es:word:sábado"] == {**items["es:word:sábado"], "attempts": 2, "successes": 0,
                                        "errors": 1, "missing": 1}  # fmt: skip
    assert items["es:word:w1"]["latency_s"] is not None
    # Rebuilding gives the same numbers (idempotent), and reprocessing is a no-op.
    again = rc.rebuild_production(c.cfg, c.store)
    assert again["items"] == items
    assert rc.process(c.cfg, c.store, LESSON, rid, azure_key="k", region="r", backend=model,
                      transcribe=fake_stt(words)).message == "already processed"  # fmt: skip
    text = rc.report_text(rec, title="Weekend trains")
    assert "la sábado → el sábado" in text and "Silent (1):" in text
    assert "Log only" in text


def test_a_capped_course_is_not_scored(course):
    c = course
    rid = uploaded(c)
    model = ScriptedScorer()
    out = rc.process(c.cfg, c.store, LESSON, rid, azure_key="k", region="r", backend=model,
                     transcribe=fake_stt(learner(c.tl)),
                     guard=lambda: spend.Verdict(False, "account", 25.0, 25.0, "pat"))  # fmt: skip
    assert out.status == rc.FAILED and "spending cap" in out.message
    assert model.calls == []
    assert rc.read_index(c.cfg, c.store)[LESSON][0]["status"] == rc.FAILED


def test_unreadable_audio_and_a_missing_timeline_fail_cleanly(course):
    c = course
    out = rc.start_upload(c.cfg, c.store, LESSON, "a.m4a", 10, "p", presign, {LESSON})
    rec = rc.read_record(c.cfg, c.store, LESSON, out["id"])
    c.store.put(rec["audio_key"], b"not audio at all")
    rc.finish_upload(c.cfg, c.store, LESSON, out["id"])
    res = rc.process(c.cfg, c.store, LESSON, out["id"], azure_key="k", region="r",
                     backend=ScriptedScorer(), transcribe=fake_stt([]))  # fmt: skip
    assert res.status == rc.FAILED and "Couldn't read that audio" in res.message
    c.store.delete(c.cfg.storage_key("out", LESSON, "timeline.json"))
    rid = uploaded(c)
    res = rc.process(c.cfg, c.store, LESSON, rid, azure_key="k", region="r",
                     backend=ScriptedScorer(), transcribe=fake_stt([]))  # fmt: skip
    assert res.status == rc.FAILED and "timeline" in res.message


def test_nothing_lined_up_scores_nothing_and_calls_no_model(course):
    c = course
    rid = uploaded(c)
    model = ScriptedScorer()
    out = rc.process(c.cfg, c.store, LESSON, rid, azure_key="k", region="r", backend=model,
                     transcribe=fake_stt([]))  # fmt: skip
    assert out.status == rc.DONE
    assert model.calls == []
    assert out.record["summary"]["scored"] == 0
    assert "nothing scored" in out.record["message"]


def test_the_course_view_sets_flashcards_against_speaking():
    R = SimpleNamespace  # a recall.ItemRecall's fields
    recall = {
        "es:word:volver": R(reviews=5, known=True, struggling=False, min_stability=30.0),
        "es:word:sábado": R(reviews=4, known=False, struggling=False, min_stability=8.0),
        "es:word:tren": R(reviews=6, known=True, struggling=False, min_stability=40.0),
        "es:word:nuevo": R(reviews=1, known=False, struggling=False, min_stability=1.0),
        "es:phrase:Hola.": R(reviews=9, known=True, struggling=False, min_stability=60.0),
    }
    items = {
        "es:word:volver": {"attempts": 2, "successes": 2, "errors": 0, "recent": []},
        "es:word:sábado": {"attempts": 2, "successes": 0, "errors": 1,
                           "recent": [{"said": "la sábado"}]},
    }  # fmt: skip
    v = rc.production_view(items, recall)
    assert v["recognised"] == 3 and v["produced"] == 1
    assert [x["word"] for x in v["tried_not_produced"]] == ["sábado"]
    assert v["tried_not_produced"][0]["last"] == "la sábado"
    assert v["not_seen_in_recordings"] == 1 and v["not_seen_sample"][0]["word"] == "tren"


def test_drill_info_maps_answers_to_their_drill_and_alternatives():
    info = rc.drill_info(SCRIPT)
    st = info[rc._norm(ANSWERS[19])]
    assert st["drill"] == "translation" and st["accepted"] == ["¿Dónde queda la estación?"]
    assert info[rc._norm(ANSWERS[0])]["drill"] == "substitution:replacement"


def test_targets_come_from_the_ok_wrong_missing_lists():
    t = rc.targets_of({"ok": ["word:ir", " form:voy "], "wrong": ["word:ir", "word:casa"],
                       "missing": [""]})  # fmt: skip
    assert t == [{"id": "word:ir", "result": "correct"}, {"id": "form:voy", "result": "correct"},
                 {"id": "word:casa", "result": "error"}]  # fmt: skip


def test_alignment_events_cover_every_drill_item_of_the_fixture_lesson():
    evs = [e for e in align.events(timeline()) if e.kind == "attempt"]
    assert [e.expected for e in evs] == ANSWERS
