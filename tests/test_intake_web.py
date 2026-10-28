"""The in-app intake (intake/web.py) through the page's API (aws_lambda.api /intake),
with a scripted model in place of the LLM, moto's S3/DynamoDB/SQS, and fake clips."""

import json
import tomllib

import pytest

from corvo import signin as signin_mod
from tests.test_accounts import KEY, SITE, site, table  # noqa: F401 (fixtures)
from tests.test_cloud import fake_generate  # noqa: F401 (fixture)
from tests.test_intake import ORDER, ScriptedModel
from tests.test_listened import BUCKET, aws, web  # noqa: F401 (fixtures)

PAT = "pat.smith@example.com"


class FakeClips:
    """Stands in for intake.audio.ClipAudio: an 'MP3' per text, billed like Polly."""

    made: list[str] = []

    def __init__(self) -> None:
        self.characters: dict[str, int] = {}

    def mp3(self, text: str) -> bytes:
        FakeClips.made.append(text)
        self.characters["polly"] = self.characters.get("polly", 0) + len(text)
        return b"ID3" + text.encode()


@pytest.fixture
def app(site, monkeypatch):  # noqa: F811
    from corvo import aws_lambda

    req, mail, acc, store = site
    models: list[ScriptedModel] = []

    def backend(llm):
        models.append(ScriptedModel(listen=True))
        return models[-1]

    monkeypatch.setattr(aws_lambda, "intake_backend", backend)
    monkeypatch.setattr(aws_lambda, "intake_audio", lambda data, store, lang: FakeClips())
    FakeClips.made = []
    acc.put_user(PAT, [], can_create=True)

    def login(email):
        return signin_mod.bearer(KEY, acc.create_session(email, "code"))

    return req, acc, store, login(PAT), login, models


def _chat(req, bearer, view, answers=("I'd like to travel to Mexico", "A little, years ago")):
    """Answer until the talk is over: English answers first, then each probe."""
    seen_audio = []
    n = 0
    while view["status"] == "chatting":
        probe = view["probe"]
        if probe:
            assert probe["kind"] == "listen" and probe["text"] is None  # heard, not read
            status, clip, _ = req("GET", probe["audio"], bearer=bearer)
            assert status == 200
            seen_audio.append(probe["n"])
            text = "something about a car"
        else:
            text = answers[min(n, len(answers) - 1)]
        n += 1
        status, view, _ = req("POST", f"/intake/{view['id']}/turn", {"text": text}, bearer=bearer)
        assert status == 200, view
    return view, seen_audio


def _listen_twice(req, bearer, view):
    """Chat until two listen probes are answered (the least before Finish now)."""
    while view["progress"]["listens"] < 2:
        text = "something about a car" if view["probe"] else "travel"
        status, view, _ = req("POST", f"/intake/{view['id']}/turn", {"text": text}, bearer=bearer)
        assert status == 200, view
    return view


def test_a_full_intake_through_the_api_makes_a_course(app, fake_generate):  # noqa: F811
    from corvo import aws_lambda

    req, acc, store, pat, login, models = app
    status, body, _ = req("GET", "/intake", bearer=pat)
    assert status == 200 and body == {
        "intake": None,
        "can_start": True,
        "languages": [
            {"lang": "es", "name": "Spanish"},
            {"lang": "zh", "name": "Chinese (Mandarin)"},
        ],
    }
    status, view, _ = req("POST", "/intake", {"lang": "es", "name": "Pat"}, bearer=pat)
    assert status == 200, view
    assert view["status"] == "chatting" and view["messages"][0]["role"] == "agent"
    assert view["progress"] == {
        "turns": 0,
        "max_turns": 20,
        "probes": 0,
        "max_probes": 10,
        "listens": 0,
        "min_listen": 2,
    }
    iid = view["id"]
    # One active intake per account.
    status, body, _ = req("POST", "/intake", {"lang": "zh"}, bearer=pat)
    assert status == 409 and body["intake"] == iid
    assert req("GET", "/intake", bearer=pat)[1]["intake"]["id"] == iid
    # Nobody else sees it.
    other = login("alex@example.com")
    assert req("GET", f"/intake/{iid}", bearer=other)[0] == 404

    view, heard = _chat(req, pat, view)
    assert heard and FakeClips.made  # the listen probes were spoken, and fetched
    assert store.exists(f"intakes/{iid}/P{heard[0]}.mp3")
    assert view["status"] == "proposing" and view["proposal"] is None
    status, view, _ = req("POST", f"/intake/{iid}/propose", bearer=pat)
    assert status == 200 and view["status"] == "proposed"
    proposal = view["proposal"]
    assert [s["id"] for s in view["syllabus"]] == ORDER
    assert view["suggested"] == proposal

    # Cost so far is on the intake, and counts against Pat's account.
    item = acc.intake(iid)
    assert item["status"] == "proposed" and item["cost_usd"] > 0
    assert item["probes"] == len(heard)
    assert acc.intake_spend(__import__("corvo.spend").spend.month_of())[PAT] == item["cost_usd"]

    # Pat edits the form: a lower level, other topics, fewer cards, cards before listening.
    edited = {
        **proposal,
        "known_grammar": ORDER[:3],
        "queue": [{"situation": "Ordering tacos", "lessons": 2}],
        "review": {"new_per_day": 5, "new_cards_from": "published"},
    }
    bad = {**edited, "known_grammar": ["es.a1.nope"]}
    assert req("POST", f"/intake/{iid}/accept", {"proposal": bad}, bearer=pat)[0] == 400
    status, made, _ = req("POST", f"/intake/{iid}/accept", {"proposal": edited}, bearer=pat)
    assert status == 200, made
    name = made["course"]
    assert name == "pat-smith-es" and made["title"] == "Corvo: Spanish"
    assert made["feed"].startswith(f"{SITE}/feeds/") and made["feed"].endswith("/feed.xml")

    # The course: course.toml in storage, on the schedule, with a private feed prefix.
    toml = tomllib.loads(store.get(f"courses/{name}/course.toml").decode())
    assert toml["lang"] == "es" and toml["schedule"]["enabled"] is True
    assert toml["schedule"]["pacing"] == proposal["schedule"]["pacing"]
    assert toml["feed"]["prefix"].startswith("feeds/") and len(toml["feed"]["prefix"]) > 20
    assert toml["feed"]["base_url"] == f"{SITE}/{toml['feed']['prefix']}"
    assert toml["review"] == {"new_per_day": 5, "new_cards_from": "published"}
    # Its transcript, the cost of the intake, and the owner.
    logs = [k for k in store.keys(f"courses/{name}/intake/") if k.endswith(".json")]
    assert len(logs) == 1
    transcript = json.loads(store.get(logs[0]))
    assert transcript["intake_id"] == iid and transcript["edits"] and transcript["messages"]
    costs = [json.loads(x) for x in store.get(f"courses/{name}/cost.jsonl").splitlines()]
    assert {c["kind"] for c in costs} == {"llm", "tts"} and {c["lesson"] for c in costs} == {
        "intake"
    }
    assert acc.owners()[name] == PAT and acc.app_courses() == [name]
    assert acc.intake(iid)["status"] == "accepted" and acc.intake(iid)["course"] == name
    assert PAT not in acc.intake_spend(
        __import__("corvo.spend").spend.month_of()
    )  # now the course's
    status, me, _ = req("GET", "/me", bearer=pat)
    assert [c["course"] for c in me["courses"]] == [name] and me["intake"] is None
    assert me["courses"][0]["title"] == "Spanish"  # the feed's "Corvo: " prefix dropped
    assert req("GET", "/intake", bearer=pat)[1]["intake"] is None
    # Accepting again is harmless.
    assert req("POST", f"/intake/{iid}/accept", {"proposal": edited}, bearer=pat)[1]["already"]

    # The first lesson was queued; a fresh worker container finds the course in storage,
    # makes the lesson, and it's in the course's feed and on its page.
    sqs = __import__("boto3").client("sqs", region_name="us-east-1")
    queue = __import__("os").environ["COMENIUS_QUEUE_URL"]
    msgs = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10).get("Messages", [])
    bodies = [json.loads(m["Body"]) for m in msgs]
    assert {"course": name, "reason": "intake"} in bodies
    import shutil

    shutil.rmtree(aws_lambda.WORK / "courses" / name)
    aws_lambda._memo.clear()
    assert name in aws_lambda.scheduled_courses()
    out = aws_lambda.work({"Records": [{"body": json.dumps({"course": name, "reason": "intake"})}]})
    assert out[name]["status"] == "ok", out
    s3 = __import__("boto3").client("s3", region_name="us-east-1")
    feed = s3.get_object(Bucket=BUCKET, Key=f"{toml['feed']['prefix']}/feed.xml")["Body"].read()
    assert f"comenius-{name}-es-0001".encode() in feed
    status, page, _ = req("GET", f"/courses/{name}/lessons", bearer=pat)
    assert status == 200 and [x["id"] for x in page["lessons"]] == ["es-0001"]
    assert page["feed"] == made["feed"]
    # The plan used what the intake set up: the queue topic and the known grammar.
    spec = fake_generate[1][0]
    assert spec.grammar_points == [ORDER[3]] and spec.topic == "Ordering tacos"


def test_alex_lists_intakes_and_deletes_a_test_course(app, tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from corvo.cli import app as cli
    from tests.test_accounts import TABLE
    from tests.test_listened import REGION

    req, acc, store, pat, login, models = app
    status, view, _ = req("POST", "/intake", {"lang": "es"}, bearer=pat)
    iid = view["id"]
    _listen_twice(req, pat, view)
    req("POST", f"/intake/{iid}/propose", bearer=pat)
    name = req("POST", f"/intake/{iid}/accept", {}, bearer=pat)[1]["course"]
    prefix = tomllib.loads(store.get(f"courses/{name}/course.toml").decode())["feed"]["prefix"]
    s3 = __import__("boto3").client("s3", region_name=REGION)
    s3.put_object(Bucket=BUCKET, Key=f"{prefix}/feed.xml", Body=b"<rss/>")

    here = tmp_path / "cli"
    here.mkdir()
    monkeypatch.chdir(here)
    (here / "corvo.toml").write_text(
        f'[storage]\nurl = "s3://{BUCKET}/data"\nregion = "{REGION}"\n'
    )
    run = CliRunner().invoke
    out = run(cli, ["cloud", "intakes", "--table", TABLE])
    assert out.exit_code == 0, out.output
    assert iid in out.output and PAT in out.output and f"accepted -> {name}" in out.output
    assert "$" in out.output and "1 intake(s)" in out.output
    out = run(cli, ["cloud", "intakes", "--show", iid, "--table", TABLE])
    assert out.exit_code == 0 and "Corvo: Question 1?" in out.output
    assert "LLM: " in out.output and "cache read" in out.output

    assert run(cli, ["cloud", "delete-course", "learner-es", "--table", TABLE]).exit_code == 1
    out = run(cli, ["cloud", "delete-course", name, "--table", TABLE])
    assert "Nothing deleted" in out.output and store.exists(f"courses/{name}/course.toml")
    out = run(cli, ["cloud", "delete-course", name, "--yes", "--table", TABLE])
    assert out.exit_code == 0, out.output
    assert not store.keys(f"courses/{name}/")
    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET, Prefix=prefix + "/")
    assert name not in acc.owners() and name not in acc.user(PAT)["courses"]
    assert "(deleted)" in run(cli, ["cloud", "intakes", "--table", TABLE]).output
    out = run(cli, ["cloud", "intakes", "--delete", iid, "--table", TABLE])
    assert out.exit_code == 0 and acc.intake(iid) is None and not store.keys(f"intakes/{iid}/")


def test_finish_early_abandon_and_limits(app):
    req, acc, store, pat, login, models = app
    status, view, _ = req("POST", "/intake", {"lang": "es"}, bearer=pat)
    iid = view["id"]
    # Not before two listening questions: they place the learner, and show the app speaks.
    status, body, _ = req("POST", f"/intake/{iid}/propose", bearer=pat)
    assert status == 409 and "listening" in body["error"] and body["min_listen"] == 2
    view = _listen_twice(req, pat, view)
    # Finish now: the proposal comes from what's known so far.
    status, view, _ = req("POST", f"/intake/{iid}/propose", bearer=pat)
    assert status == 200 and view["status"] == "proposed"
    assert req("POST", f"/intake/{iid}/turn", {"text": "more"}, bearer=pat)[0] == 409
    # Drop it: a new one may start.
    assert req("POST", f"/intake/{iid}/abandon", bearer=pat)[0] == 200
    assert acc.intake(iid)["status"] == "abandoned"
    assert req("POST", f"/intake/{iid}/accept", {}, bearer=pat)[0] == 409

    # At most max_courses (2) courses an account.
    for n in range(2):
        status, view, _ = req("POST", "/intake", {"lang": "es"}, bearer=pat)
        assert status == 200, view
        _listen_twice(req, pat, view)
        req("POST", f"/intake/{view['id']}/propose", bearer=pat)
        status, made, _ = req("POST", f"/intake/{view['id']}/accept", {}, bearer=pat)
        assert status == 200 and made["course"] == ["pat-smith-es", "pat-smith-es-2"][n]
    status, body, _ = req("POST", "/intake", {"lang": "es"}, bearer=pat)
    assert status == 403 and "2 courses" in body["error"]
    assert req("GET", "/me", bearer=pat)[1]["can_start"] is False
    # An account's own max_courses overrides it.
    acc.set_user_field(PAT, "max_courses", 3)
    assert req("GET", "/intake", bearer=pat)[1]["can_start"] is True


def test_the_spending_cap_stops_an_intake(app):
    req, acc, store, pat, login, models = app
    status, view, _ = req("POST", "/intake", {"lang": "es"}, bearer=pat)
    iid = view["id"]
    acc.set_user_field(PAT, "cap_usd", 0.0001)  # the opening message already cost more
    status, body, _ = req("POST", f"/intake/{iid}/turn", {"text": "hi"}, bearer=pat)
    assert status == 402 and "spending limit" in body["error"]
    assert len(models) == 1  # no model call was made for the refused turn


def test_accounts_that_cant_create_and_bad_input(app):
    req, acc, store, pat, login, models = app
    alex = login("alex@example.com")  # an account without course creation
    assert req("POST", "/intake", {"lang": "es"}, bearer=alex)[0] == 403
    assert req("POST", "/intake", {"lang": "xx"}, bearer=pat)[0] == 400
    assert req("GET", "/intake")[0] == 401
    status, view, _ = req("POST", "/intake", {"lang": "es"}, bearer=pat)
    assert req("POST", f"/intake/{view['id']}/turn", {"text": "  "}, bearer=pat)[0] == 400
    assert req("POST", f"/intake/{view['id']}/turn", {"text": "x" * 2000}, bearer=pat)[0] == 400


def test_a_failed_model_call_keeps_the_conversation(app, monkeypatch):
    from corvo import aws_lambda

    req, acc, store, pat, login, models = app
    status, view, _ = req("POST", "/intake", {"lang": "es"}, bearer=pat)
    iid = view["id"]

    class Down:
        usage: list = []

        def call(self, **kw):
            raise RuntimeError("overloaded")

    monkeypatch.setattr(aws_lambda, "intake_backend", lambda llm: Down())
    status, body, _ = req("POST", f"/intake/{iid}/turn", {"text": "hello"}, bearer=pat)
    assert status == 502 and body["retry"]
    view = req("GET", f"/intake/{iid}", bearer=pat)[1]
    assert [m["role"] for m in view["messages"]] == ["agent"] and not view["busy"]
    assert "overloaded" in acc.intake(iid)["error"]


def test_a_probe_without_audio_shows_its_text(app, monkeypatch):
    from corvo import aws_lambda

    def no_voice(data, store, lang):
        raise RuntimeError("no voice")

    monkeypatch.setattr(aws_lambda, "intake_audio", no_voice)
    req, acc, store, pat, login, models = app
    status, view, _ = req("POST", "/intake", {"lang": "es"}, bearer=pat)
    for text in ("travel", "a bit"):
        status, view, _ = req("POST", f"/intake/{view['id']}/turn", {"text": text}, bearer=pat)
    assert view["probe"]["kind"] == "listen"
    assert view["probe"]["audio"] is None and view["probe"]["text"]


def test_a_model_that_avoids_audio_still_gives_two_listen_probes(app, monkeypatch):
    """The scripted model only asks say-it probes and tries to propose early, and it
    ignores every "fix this": the engine adds the listen probes itself, and the talk
    can't end without them."""
    from corvo import aws_lambda

    req, acc, store, pat, login, models = app

    class NoAudio(ScriptedModel):
        def call(self, **kw):
            out = super().call(**{**kw, "turns": kw["turns"][:1]})
            if out.get("action") == "probe" or "Probes:" in kw["turns"][0][1]:
                return {**out, "action": "propose", "probe": None}
            return out

    monkeypatch.setattr(
        aws_lambda, "intake_backend", lambda llm: models.append(NoAudio()) or models[-1]
    )
    status, view, _ = req("POST", "/intake", {"lang": "es"}, bearer=pat)
    view, heard = _chat(req, pat, view)
    record = json.loads(store.get(f"intakes/{view['id']}/session.json"))
    listens = [p for p in record["probes"] if p["kind"] == "listen"]
    assert len(listens) >= 2 and all(p["injected"] and p["audio"] for p in listens)
    assert len(heard) >= 2 and view["status"] == "proposing"
    # The engine's own framing tells the learner where the sound is.
    msgs = [m["text"] for m in view["messages"] if m["role"] == "agent"]
    assert any("Play" in t for t in msgs)


def test_the_model_is_told_the_app_plays_audio_and_when_a_clip_failed(app, monkeypatch):
    from corvo import aws_lambda
    from corvo.intake.engine import system_prompt

    assert "\u25b6\ufe0e Play" in system_prompt("es", "Pat", app=True)
    req, acc, store, pat, login, models = app
    calls = {"n": 0}

    def flaky(data, store, lang):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("polly down")
        return FakeClips()

    monkeypatch.setattr(aws_lambda, "intake_audio", flaky)
    status, view, _ = req("POST", "/intake", {"lang": "es"}, bearer=pat)
    for text in ("travel", "a bit"):
        status, view, _ = req("POST", f"/intake/{view['id']}/turn", {"text": text}, bearer=pat)
    assert view["probe"]["audio"] is None and view["probe"]["text"]  # the failed clip
    status, view, _ = req("POST", f"/intake/{view['id']}/turn", {"text": "a car"}, bearer=pat)
    prompt = models[-1].calls[-1][1]
    assert "P1" in prompt and "no sound: the clip failed" in prompt
    assert "Listen probes heard so far: 0 of the 2" in prompt  # the failed one doesn't count
    assert view["probe"]["audio"]  # the next one has sound


def test_clip_audio_falls_back_to_the_next_voice(monkeypatch, tmp_path):
    from corvo.config import Config
    from corvo.intake import audio as audio_mod

    class Cache:
        def __init__(self, tts, cast, remote=None):
            self.voice = cast["female_1"]
            self.characters = {}

        def clip(self, role, lang, text, rate):
            self.characters[self.voice.provider] = len(text)
            if self.voice.voice == "zh-CN-XiaoxiaoNeural":
                raise RuntimeError("This voice does not support the selected engine")
            out = tmp_path / f"{self.voice.voice}.wav"
            out.write_bytes(b"RIFF")
            return out

    monkeypatch.setattr(audio_mod, "ClipCache", Cache)
    monkeypatch.setattr(
        audio_mod, "pool_providers", lambda tts: ({"polly", "azure", "elevenlabs"}, {})
    )
    monkeypatch.setattr(
        "corvo.audio.clip_to_mp3",
        lambda wav, out, bitrate: out.write_bytes(b"ID3" + wav.read_bytes()),
    )
    cfg = Config.model_validate({"lang": "zh", "tts": {"provider": "pool"}})
    clips = audio_mod.ClipAudio(cfg)
    clips.voices.sort(key=lambda v: v.voice != "zh-CN-XiaoxiaoNeural")  # the failing voice first
    clips.voice = clips.voices[0]
    assert clips.mp3("你好") == b"ID3RIFF"
    assert clips.voice.voice != "zh-CN-XiaoxiaoNeural"
    assert clips.failures[0].startswith("azure:zh-CN-XiaoxiaoNeural")
    assert clips.characters["azure"] == 4  # the failed try's cost is counted with the good one
