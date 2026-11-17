"""Language requests (langreq.py, langgen.py, langs/catalog.py) through the page's API
(aws_lambda /langs) with moto, a scripted model, fake voice services and speech-to-text:
tier classification, a Tier 1 build that passes every gate (beta for the requester, Alex
emailed), builds that fail a gate (queued for Alex with the report), Tier 2 requests, the
caps and limits, and the picker."""

from __future__ import annotations

import io
import json
import math
import random
import shutil
import struct
import wave

import pytest

from corvo import langgen, langreq
from corvo.langs import catalog
from corvo.langs.catalog import TIER1, TIER2, classify
from tests.test_accounts import KEY, SITE, site, table  # noqa: F401 (fixtures)
from tests.test_listened import BUCKET, aws, web  # noqa: F401 (fixtures)

PAT = "pat.smith@example.com"
SAM = "sam@example.com"

needs_espeak = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("espeak-ng")), reason="needs ffmpeg, espeak-ng"
)


# -- tier classification --------------------------------------------------------------------


def test_tier_classification():
    fr = classify("French", "European")
    assert (fr.tier, fr.code, fr.locale, fr.iso3) == (TIER1, "fr", "fr-FR", "fra")
    assert fr.label == "French (European)" and not fr.accent_tag
    qc = classify("french", "Québécois")
    assert (qc.tier, qc.locale, qc.accent_tag) == (TIER1, "fr-CA", "[Quebecois accent]")
    assert classify("Français", "").locale == "fr-FR"  # alias, first dialect by default
    assert classify("Portuguese", "Brazilian").locale == "pt-BR"
    assert classify("Portuguese", "European Portuguese").locale == "pt-PT"
    assert classify("Italian", "").locale == "it-IT"
    assert classify("Spanish", "Argentine").accent_check == "seseo"

    ja = classify("Japanese", "")
    assert ja.tier == TIER2 and set(ja.needs) == {"tokenizer", "romanizer", "fonts"}
    assert "word splitter" in ja.reason
    assert classify("Arabic", "").needs[0] == "rtl"
    assert classify("Russian", "").tier == TIER2  # another script
    assert classify("Vietnamese", "").tier == TIER2  # Latin, but a tokenizer
    unknown = classify("Klingon", "")
    assert unknown.tier == TIER2 and unknown.code == "" and "knows" in unknown.reason
    odd = classify("French", "Cajun")
    assert odd.tier == TIER2 and odd.code == "fr" and "no voices" in odd.reason
    # Every Tier 1 entry is Latin with spaces and needs nothing; codes are unique.
    codes = [lang.code for lang in catalog.CATALOG]
    assert len(codes) == len(set(codes))
    for lang in catalog.CATALOG:
        assert (lang.tier == TIER1) == (lang.script == "latin" and lang.spaces and not lang.needs)


# -- the scripted model, voices and speech-to-text ------------------------------------------

FR_DRAFT = {
    "articles": ["le", "la", "les", "un", "une", "des", "l'"],
    "bound": ["me", "te", "se", "le", "la", "les", "un", "une", "ne", "mon", "ma", "mes"],
    "conjunctions": ["et", "ou", "mais", "donc", "car", "ni"],
    "prepositions": ["à", "de", "en", "dans", "sur", "sous", "avec", "pour", "par", "chez"],
    "tens": ["trente", "quarante", "cinquante", "soixante"],
    "fixed_starts": ["de rien", "à bientôt", "en effet"],
    "number_words": ["un", "deux", "trois", "quatre", "cinq", "cent", "mille"],
    "number_joiner": "et",
    "function_words": ["le", "la", "les", "un", "une", "et", "je", "tu", "il", "elle", "est"],
    "has_grammatical_gender": True,
    "gender_cue_pool": ["le problème", "la plage", "le musée", "la voiture"],
    "english_homographs": ["hotel", "menu", "taxi", "Radio"],
    "short_clip_context": [
        "Très bien. Maintenant, quelques mots en français. Le mot suivant est :",
        "Très bien. Maintenant, le mot suivant en français.",
    ],
    "non_english_marks": "çœ«»",
    "prompts": {
        "new_words": '- The new words: give the lemma ("aller", form "va").\n',
        "drills": "- Substitution drills (French examples).\n",
        "english_only": "- English fields are English only.\n",
        "names": "- Names are pronounced natively.\n",
        "review_checks": "agreement, tu vs vous, liaison. ",
    },
    "accent_tag": "",
    "test_sentence": "Bonjour, je voudrais un café et un croissant, s'il vous plaît, "
    "avant de prendre le train pour Lyon.",
    "notes": "Scripted.",
}


def fr_syllabus(n_a1=33, n_a2=21, n_b1=6, bad_id=False):
    points, prev = [], None
    for level, n in (("A1", n_a1), ("A2", n_a2), ("B1", n_b1)):
        for i in range(n):
            pid = f"fr.{level.lower()}.point_{i}"
            if bad_id and not points:
                pid = "es.a1.wrong"
            p = {
                "id": pid,
                "level": level,
                "title": f"Point {level} {i}",
                "description": "Say something useful.",
                "examples": ["Bonjour.", "Je m'appelle Ana."],
            }
            if prev:
                p["requires"] = [prev]
            points.append(p)
            prev = pid
    return {"points": points, "header": "French syllabus, European French."}


class DraftModel:
    """Stands in for the LLM: the French pack draft, then a syllabus (first one invalid
    when `bad_syllabus_first`)."""

    def __init__(self, bad_syllabus_first=False, bad_pack=False):
        self.usage: list[dict] = []
        self.calls: list[tuple[str, int]] = []
        self.bad_syllabus_first = bad_syllabus_first
        self.bad_pack = bad_pack

    def call(self, *, model, system, name, schema, turns, max_tokens):
        self.calls.append((name, len(turns)))
        self.usage.append({"model": model, "input_tokens": 20000, "output_tokens": 8000})
        if name == "language_pack":
            if self.bad_pack:
                return {**FR_DRAFT, "test_sentence": ""}
            return dict(FR_DRAFT)
        assert name == "syllabus"
        return fr_syllabus(bad_id=self.bad_syllabus_first and len(turns) == 1)


def _wav(seconds=1.0, rate=24000, amp=3000, seed=0) -> bytes:
    rnd = random.Random(seed)
    n = int(seconds * rate)
    frames = struct.pack(f"<{n}h", *(int(rnd.gauss(0, amp)) for _ in range(n)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return buf.getvalue()


def _azure(name: str, gender: str) -> dict:
    return {"ShortName": name, "Gender": gender, "Locale": name[:5], "VoiceType": "Neural"}


AZURE_LIST = [
    _azure("fr-FR-DeniseNeural", "Female"),
    _azure("fr-FR-HenriNeural", "Male"),
    _azure("fr-FR-VivienneMultilingualNeural", "Female"),
    _azure("fr-FR-Remy:DragonHDLatestNeural", "Male"),
    _azure("fr-CA-SylvieNeural", "Female"),
]


class FakeVoices:
    """Azure's list, ElevenLabs' voices, synthesis and speech-to-text, scripted.
    `heard`: what speech-to-text says per voice ref (default: French, every word)."""

    def __init__(self):
        from corvo.voices import ElevenLabsVoice

        self.eleven = [
            ElevenLabsVoice(
                voice_id="sarah", name="Sarah", labels={"gender": "female"},
                verified_languages=[{"language": "fr", "locale": "fr-FR"}],
            ),
            ElevenLabsVoice(
                voice_id="roger", name="Roger", labels={"gender": "male"},
                verified_languages=[{"language": "fr", "locale": "fr-CA"}],
            ),
            ElevenLabsVoice(
                voice_id="noFrench", name="Pat", labels={"gender": "male"},
                verified_languages=[{"language": "de"}],
            ),
            ElevenLabsVoice(
                voice_id="chen", name="Chen Mandarin", labels={"gender": "female",
                "language": "zh"}, verified_languages=[{"language": "fr", "locale": "fr-FR"}],
            ),
        ]  # fmt: skip
        self.heard: dict[str, dict] = {}
        self.fail_synth: set[str] = set()
        self.synthesized: list[tuple] = []

    def voices(self) -> langreq.Voices:
        def synth(provider, voice, lang, text, tag):
            self.synthesized.append((provider, voice, lang, tag))
            if f"{provider}:{voice}" in self.fail_synth:
                raise RuntimeError("voice not found")
            return _wav(), len(text)

        def stt(wav, locale):
            assert locale == "fr-FR"
            ref = self.synthesized[len(self._stt_seen)]
            self._stt_seen.append(ref)
            default = {"language": "fra", "probability": 0.99, "text": FR_DRAFT["test_sentence"]}
            return self.heard.get(f"{ref[0]}:{ref[1]}", default)

        self._stt_seen: list = []
        return langreq.Voices(
            azure_list=lambda locale: AZURE_LIST,
            eleven_list=lambda code: self.eleven,
            synth=synth,
            synth_aligned=lambda voice, lang, text, tag: (_wav(), [0.0] * len(text), len(text)),
            stt=stt,
            preferred={"roger": {"stability": 0.3}},
        )


class FakeMailer:
    def __init__(self):
        self.sent: list[dict] = []

    def send_feedback(self, to, subject, text, html, reply_to=None):
        self.sent.append({"to": to, "subject": subject, "text": text, "reply_to": reply_to})
        return "m"


@pytest.fixture
def langs(site, monkeypatch):  # noqa: F811
    """The page's API with a scripted model, fake voices, a fake test lesson (unless a test
    uses the real one) and the build run in-process when it's started."""
    from corvo import aws_lambda, signin

    req, mail, acc, store = site
    models: list[DraftModel] = []
    fake = FakeVoices()
    mailer = FakeMailer()
    started: list[str] = []
    opts = {"bad_syllabus_first": False, "bad_pack": False}

    def backend(llm):
        models.append(DraftModel(**opts))
        return models[-1]

    monkeypatch.setattr(aws_lambda, "langreq_backend", backend)
    monkeypatch.setattr(aws_lambda, "langreq_voices", lambda data: fake.voices())
    monkeypatch.setattr(aws_lambda, "_invoke_langbuild", started.append)
    monkeypatch.setattr(aws_lambda, "_invoke_triage", lambda fid: None)
    monkeypatch.setattr(aws_lambda, "feedback_mailer", lambda: mailer)
    monkeypatch.setattr(langgen, "to_mp3", lambda wav: b"ID3" + wav[:10])
    acc.put_user(PAT, [], can_create=True)
    acc.put_user(SAM, [], can_create=True)

    def login(email):
        return signin.bearer(KEY, acc.create_session(email, "code"))

    return {
        "req": req, "acc": acc, "store": store, "pat": login(PAT), "sam": login(SAM),
        "login": login, "models": models, "voices": fake, "mailer": mailer,
        "started": started, "opts": opts,
    }  # fmt: skip


@pytest.fixture
def fake_lesson(monkeypatch):
    """The test lesson without a model or voices: generated and rendered, 9 minutes."""
    state = {"accepted": True, "validate_errors": [], "duration": 540.0}

    def generate(cfg, backend):
        from corvo.planner import plan_next
        from corvo.state import LearnerState

        cfg.state.path.parent.mkdir(parents=True, exist_ok=True)
        spec = plan_next(LearnerState(cfg.state.path), cfg.state, lang=cfg.lang)
        out = langgen.LessonOutcome(
            lesson_id=spec.id, title="Au café", accepted=state["accepted"],
            validate_errors=list(state["validate_errors"]),
            usage=[{"model": "claude-opus-5-5", "input_tokens": 30000, "output_tokens": 12000}],
        )  # fmt: skip
        from corvo.schema import LessonScript
        from tests.conftest import FIXTURE

        script = LessonScript.model_validate_json(FIXTURE.read_text())
        return script.model_copy(update={"id": spec.id, "lang": "fr"}), spec, out

    def render(script, cfg, out, work):
        out.duration_s = state["duration"]
        out.voices = {"narrator": "polly:Ruth", "female_1": "azure:fr-FR-DeniseNeural"}
        out.tts = {"azure": 3000, "polly": 2000}
        out.files = {"lesson.mp3": b"ID3lesson", "lesson.pdf": b"%PDF", "transcript.txt": b"t"}
        return out

    monkeypatch.setattr(langgen, "generate_test_lesson", generate)
    monkeypatch.setattr(langgen, "render_test_lesson", render)
    return state


def build(env, request_id, remaining=900.0):
    from corvo import aws_lambda

    class Ctx:
        def get_remaining_time_in_millis(self):
            return int(remaining * 1000)

    return aws_lambda.lang_build({"id": request_id}, Ctx())["status"]


def run_all(env, request_id):
    """Run the build, following its hand-offs, until it ends."""
    for _ in range(20):
        status = build(env, request_id)
        if status not in ("continued",):
            return status
    raise AssertionError("the build never ended")


# -- a Tier 1 build that passes -------------------------------------------------------------


def test_french_passes_the_gates_and_is_beta_for_its_requester(langs, fake_lesson, monkeypatch):
    from corvo.langs import pack

    req, acc, store = langs["req"], langs["acc"], langs["store"]
    status, body, _ = req("GET", "/langs", bearer=langs["pat"])
    assert status == 200 and any(c["name"] == "French" for c in body["catalog"])
    assert body["limits"] == {"per_month": 3, "this_month": 0, "building": False}

    status, view, _ = req(
        "POST", "/langs/request", {"name": "French", "dialect": "European"}, bearer=langs["pat"]
    )
    assert status == 200, view
    assert view["status"] == "building" and view["tier"] == 1 and view["step"] == 1
    assert "usually about 10 minutes" in view["message"] and "French (European)" in view["message"]
    rid = view["id"]
    assert langs["started"] == [rid]  # the build was started asynchronously

    assert run_all(langs, rid) == "beta"
    status, view, _ = req("GET", f"/langs/request/{rid}", bearer=langs["pat"])
    assert view["status"] == "beta" and view["lang"] == "fr"
    assert [p["stage"] for p in view["progress"]] == list(langreq.STAGES[:-1])
    assert all(p["ok"] for p in view["progress"])

    # The pack and syllabus are in storage, beta for Pat, with the voices that passed.
    fr = pack.parse_pack(store.get("langs/fr.json"), "fr")
    assert (fr.status, fr.requester, fr.dialect) == ("beta", PAT, "fr-FR")
    assert fr.picker_name == "French (European)"  # French has several dialects
    refs = [f"{v.provider}:{v.voice}" for v in fr.voices.pool]
    assert refs == [
        "azure:fr-FR-DeniseNeural",
        "azure:fr-FR-VivienneMultilingualNeural",
        "azure:fr-FR-HenriNeural",
        "elevenlabs:sarah",
        "elevenlabs:roger",
    ]  # fmt: skip  (plain voices first; no HD preview, no fr-CA Azure voice, no German Eleven)
    assert fr.voices.pool[-1].settings == {"stability": 0.3}  # Roger keeps his settings
    assert fr.voices.defaults["azure"]["female_1"] == "fr-FR-DeniseNeural"
    homograph = {"male": "fr-FR-HenriNeural", "female": "fr-FR-DeniseNeural"}
    assert fr.voices.short_homograph == homograph
    assert fr.noun_cue is not None and fr.words(fr.buildup.bound_words) >= {"me", "à"}
    assert fr.prompts.review_checks == "agreement, tu vs vous, liaison. "
    assert store.get("syllabus/fr.yaml").startswith(b"# French syllabus")

    # The report: every gate passed; the costs count against Pat.
    report = json.loads(store.get(f"langreqs/{rid}/report.json"))
    assert report["passed"] and {g["gate"] for g in report["gates"]} == {
        "schema", "synthesizes", "language", "accent", "lesson"
    }  # fmt: skip
    accent = next(g for g in report["gates"] if g["gate"] == "accent")
    assert "n/a" in accent["detail"]  # European French has no acoustic check
    item = acc.langreq(rid)
    assert item["cost_usd"] == pytest.approx(report["cost_usd"]) and item["cost_usd"] > 0.5
    month = langreq.month_of(item["created"])
    assert acc.intake_spend(month)[PAT] == pytest.approx(item["cost_usd"])

    # Alex is told (not asked), with the gate report and links to listen.
    mail = langs["mailer"].sent
    assert len(mail) == 1 and "French (European) is in beta for" in mail[0]["subject"]
    assert f"/langs/request/{rid}/file/lesson.mp3" in mail[0]["text"]
    assert "Nothing to approve" in mail[0]["text"] and mail[0]["reply_to"] == PAT
    assert not acc.feedback_items()  # nothing queued for Alex

    # Pat's picker offers it, marked beta, and an intake can start in it; Sam's doesn't.
    status, body, _ = req("GET", "/intake", bearer=langs["pat"])
    assert {"lang": "fr", "name": "French (European) (beta)"} in body["languages"]
    status, body, _ = req("GET", "/intake", bearer=langs["sam"])
    assert "fr" not in [lang["lang"] for lang in body["languages"]]
    assert req("POST", "/intake", {"lang": "fr"}, bearer=langs["sam"])[0] == 400
    from corvo import aws_lambda
    from tests.test_intake import ScriptedModel
    from tests.test_intake_web import FakeClips

    monkeypatch.setattr(aws_lambda, "intake_backend", lambda llm: ScriptedModel())
    monkeypatch.setattr(aws_lambda, "intake_audio", lambda data, store, lang: FakeClips())
    status, intake, _ = req("POST", "/intake", {"lang": "fr"}, bearer=langs["pat"])
    assert status == 200, intake
    assert intake["lang"] == "fr" and intake["language"] == "French (European)"
    assert intake["messages"][0]["role"] == "agent"

    # The test lesson and the report are Pat's to fetch (and Alex's), not Sam's.
    status, data, _ = req("GET", f"/langs/request/{rid}/file/lesson.mp3", bearer=langs["pat"])
    assert status == 302  # a presigned S3 link: an MP3 is bigger than a Lambda reply may be
    status, data, _ = req("GET", f"/langs/request/{rid}/file/lesson.pdf", bearer=langs["pat"])
    assert status == 200 and data
    status, data, _ = req("GET", f"/langs/request/{rid}/file/voice-0.mp3", bearer=langs["pat"])
    assert status == 200 and data
    assert req("GET", f"/langs/request/{rid}/file/lesson.mp3", bearer=langs["sam"])[0] == 404
    assert req("GET", f"/langs/request/{rid}/file/nope.txt", bearer=langs["pat"])[0] == 404

    # Asking again for the same language: it's already Pat's.
    status, body, _ = req("POST", "/langs/request", {"name": "French"}, bearer=langs["pat"])
    assert status == 409 and body["lang"] == "fr"


def test_a_build_carries_on_in_a_new_invocation(langs, fake_lesson):
    req = langs["req"]
    _, view, _ = req("POST", "/langs/request", {"name": "French"}, bearer=langs["pat"])
    rid = view["id"]
    assert build(langs, rid, remaining=265) == "continued"  # draft_pack fits, the next doesn't
    assert langs["started"] == [rid, rid]
    item = langs["acc"].langreq(rid)
    assert item["stage"] == "draft_syllabus" and item["busy_until"] == 0
    assert run_all(langs, rid) == "beta"
    assert langs["acc"].langreq(rid)["class"]["locale"] == "fr-FR"


def test_a_bad_syllabus_is_sent_back_once(langs, fake_lesson):
    langs["opts"]["bad_syllabus_first"] = True
    _, view, _ = langs["req"]("POST", "/langs/request", {"name": "French"}, bearer=langs["pat"])
    assert run_all(langs, view["id"]) == "beta"
    calls = [c for m in langs["models"] for c in m.calls]
    assert ("syllabus", 1) in calls and ("syllabus", 3) in calls  # tried, told, fixed


# -- builds that fail a gate ----------------------------------------------------------------


def _fail_case(langs, expect_gate):
    req, acc, store = langs["req"], langs["acc"], langs["store"]
    _, view, _ = req("POST", "/langs/request", {"name": "French"}, bearer=langs["pat"])
    rid = view["id"]
    assert run_all(langs, rid) == "failed"
    status, view, _ = req("GET", f"/langs/request/{rid}", bearer=langs["pat"])
    assert view["status"] == "failed" and "Alex will look at it" in view["message"]
    assert store.get("langs/fr.json") is None  # nothing offered
    report = json.loads(store.get(f"langreqs/{rid}/report.json"))
    failed = [g["gate"] for g in report["gates"] if not g["ok"]]
    assert expect_gate in failed
    # Queued for Alex: a feedback item with the gate report, emailed by F1's triage.
    item = acc.langreq(rid)
    fb = acc.feedback(item["feedback"])
    assert fb["status"] == "for_alex" and fb["langreq"] == rid
    p = fb["proposals"][0]
    assert p["kind"] == "content" and p["status"] == "for_alex"
    assert f"FAIL] {expect_gate}" in p["details"] and "lesson.mp3" in p["details"]
    assert not langs["mailer"].sent  # no "in beta" notice
    return report


def test_a_voice_that_speaks_the_wrong_language_fails_the_language_gate(langs, fake_lesson):
    v = langs["voices"]
    wrong = {"language": "eng", "probability": 0.95, "text": "Bonjour I would like a coffee"}
    for ref in ("azure:fr-FR-HenriNeural", "elevenlabs:roger"):
        v.heard[ref] = wrong  # the only male voices
    report = _fail_case(langs, "language")
    assert "female" in next(g["detail"] for g in report["gates"] if g["gate"] == "language")
    assert all(g["ok"] for g in report["gates"] if g["gate"] in ("schema", "synthesizes"))
    assert "lesson" not in {g["gate"] for g in report["gates"]}  # never got that far


def test_voices_that_dont_synthesize_are_reported(langs, fake_lesson):
    v = langs["voices"]
    v.fail_synth = {"azure:fr-FR-HenriNeural", "elevenlabs:roger"}
    report = _fail_case(langs, "language")
    synth = next(g for g in report["gates"] if g["gate"] == "synthesizes")
    assert synth["ok"] and "3 of 5" in synth["detail"] and "voice not found" in synth["detail"]


def test_a_test_lesson_that_fails_validation_fails_the_lesson_gate(langs, fake_lesson):
    fake_lesson["validate_errors"] = ["[error] dialog[2]: too many new words"]
    report = _fail_case(langs, "lesson")
    assert "too many new words" in next(
        g["detail"] for g in report["gates"] if g["gate"] == "lesson"
    )


def test_a_pack_that_never_validates_fails_the_schema_gate(langs, fake_lesson):
    langs["opts"]["bad_pack"] = True
    _fail_case(langs, "schema")
    assert [c for c in langs["models"][-1].calls] == [("language_pack", 5)]  # 3 tries


def test_a_build_over_budget_stops(langs, fake_lesson, monkeypatch):
    monkeypatch.setattr(langgen, "MAX_BUILD_USD", 0.5)
    _fail_case(langs, "budget")


# -- Tier 2, caps and limits ----------------------------------------------------------------


def test_tier2_goes_to_alex_as_a_feature_request(langs):
    req, acc = langs["req"], langs["acc"]
    status, view, _ = req("POST", "/langs/request", {"name": "Thai"}, bearer=langs["pat"])
    assert status == 200 and view["status"] == "queued" and view["tier"] == 2
    assert "Alex has it on his list" in view["message"] and "word splitter" in view["message"]
    assert not langs["started"] and not langs["models"]  # no build, no cost
    fb = acc.feedback(acc.langreq(view["id"])["feedback"])
    assert fb["proposals"][0]["kind"] == "feature" and fb["status"] == "for_alex"
    assert "Thai" in fb["text"] and "Tier 2" in fb["text"]
    # Japanese has its hooks and a pack now, in beta for Alex: anyone else's request is
    # for Alex too (one pack per language), at no cost.
    _, view, _ = req("POST", "/langs/request", {"name": "Japanese"}, bearer=langs["pat"])
    assert view["status"] == "queued" and "beta Japanese pack" in view["message"]
    # Unknown languages and dialects go the same way.
    _, view, _ = req("POST", "/langs/request", {"name": "Klingon"}, bearer=langs["pat"])
    assert view["status"] == "queued"


def test_a_second_dialect_of_an_offered_language_goes_to_alex(langs):
    req = langs["req"]
    status, body, _ = req("POST", "/langs/request", {"name": "Spanish"}, bearer=langs["pat"])
    assert status == 409 and body["lang"] == "es"  # Mexican Spanish: already offered
    status, view, _ = req(
        "POST", "/langs/request", {"name": "Spanish", "dialect": "European"}, bearer=langs["pat"]
    )
    assert (
        status == 200 and view["status"] == "queued" and "one pack per language" in view["message"]
    )


def test_limits_one_build_at_a_time_and_three_a_month(langs):
    req = langs["req"]
    assert req("POST", "/langs/request", {"name": "French"}, bearer=langs["pat"])[0] == 200
    status, body, _ = req("POST", "/langs/request", {"name": "Italian"}, bearer=langs["pat"])
    assert status == 409 and "already being built" in body["error"]
    assert req("POST", "/langs/request", {"name": "Japanese"}, bearer=langs["sam"])[0] == 200
    assert req("POST", "/langs/request", {"name": "Korean"}, bearer=langs["sam"])[0] == 200
    assert req("POST", "/langs/request", {"name": "Arabic"}, bearer=langs["sam"])[0] == 200
    status, body, _ = req("POST", "/langs/request", {"name": "Hindi"}, bearer=langs["sam"])
    assert status == 429 and "3 language requests this month" in body["error"]
    assert req("GET", "/langs", bearer=langs["sam"])[1]["limits"]["this_month"] == 3


def test_the_cap_refuses_a_build_that_would_go_past_it(langs):
    req, acc = langs["req"], langs["acc"]
    acc.set_user_field(PAT, "cap_usd", 3.0)  # under the ~$4 a build costs
    status, body, _ = req("POST", "/langs/request", {"name": "French"}, bearer=langs["pat"])
    assert status == 402 and "spending limit" in body["error"]
    assert not acc.langreqs(PAT) and not langs["started"]
    assert req("POST", "/langs/request", {"name": "Japanese"}, bearer=langs["pat"])[0] == 200
    acc.set_user_field(PAT, "cap_usd", 20.0)
    assert req("POST", "/langs/request", {"name": "French"}, bearer=langs["pat"])[0] == 200


def test_bad_input_and_access(langs):
    req = langs["req"]
    assert req("GET", "/langs")[0] == 401
    assert req("POST", "/langs/request", {"name": ""}, bearer=langs["pat"])[0] == 400
    assert req("POST", "/langs/request", {"name": "x" * 61}, bearer=langs["pat"])[0] == 400
    alex = langs["login"]("alex@example.com")  # can't create courses
    assert req("POST", "/langs/request", {"name": "French"}, bearer=alex)[0] == 403
    assert req("GET", "/langs/request/20261106-abcdefgh", bearer=langs["pat"])[0] == 404


def test_a_stalled_build_is_restarted_then_given_up(langs, fake_lesson):
    from corvo import aws_lambda

    req, acc = langs["req"], langs["acc"]
    _, view, _ = req("POST", "/langs/request", {"name": "French"}, bearer=langs["pat"])
    rid = view["id"]
    svc = aws_lambda.langreq_service()
    later = acc.langreq(rid)["updated"] + langreq.STALLED_SECONDS + 1
    svc.now = lambda: later
    for _ in range(langreq.MAX_RESTARTS):
        assert svc.sweep() == {rid: "restarted"}
        acc.table.update_item(
            Key={"pk": f"LANGREQ#{rid}", "sk": "LANGREQ"},
            UpdateExpression="SET #u = :u",
            ExpressionAttributeNames={"#u": "updated"},
            ExpressionAttributeValues={":u": 0},
        )
    assert svc.sweep() == {rid: "restarted"}
    assert acc.langreq(rid)["stage"] == "finish"
    assert build(langs, rid) == "failed"


# -- the real test lesson (planner, generator, validate, render with espeak) ----------------


@needs_espeak
def test_the_real_lesson_gate_plans_generates_validates_and_renders(langs, monkeypatch):
    """No fake lesson: the drafted syllabus is planned from, the generator (its model
    call faked with the fixture lesson) and `validate` run, and espeak renders it."""
    from corvo.generate import GenerationReport, Generator
    from corvo.schema import LessonScript
    from tests.conftest import FIXTURE, every_drill

    fixture = every_drill(LessonScript.model_validate_json(FIXTURE.read_text()))
    specs = []

    def generate(self, spec, *, use_cache=True, review=True):
        specs.append(spec)
        usage = [{"model": "claude-opus-5-5", "input_tokens": 9000, "output_tokens": 4000}]
        script = fixture.model_copy(update={"id": spec.id, "lang": "fr", "dialect": "fr-FR"})
        return script, GenerationReport(attempts=1, accepted=True, usage=usage)

    monkeypatch.setattr(Generator, "__init__", lambda self, cfg, backend=None, exemplars=None: None)
    monkeypatch.setattr(Generator, "generate", generate)
    req, store = langs["req"], langs["store"]
    _, view, _ = req("POST", "/langs/request", {"name": "French"}, bearer=langs["pat"])
    rid = view["id"]
    status = run_all(langs, rid)
    report = json.loads(store.get(f"langreqs/{rid}/report.json"))
    lesson = next(g for g in report["gates"] if g["gate"] == "lesson")
    assert specs and specs[0].id == "fr-0001" and specs[0].grammar_points == ["fr.a1.point_0"]
    assert specs[0].dialect == "fr-FR"
    assert lesson["ok"], lesson
    assert status == "beta"
    assert store.get(f"langreqs/{rid}/lesson/lesson.mp3")[:3] in (b"ID3", b"\xff\xfb")
    assert store.get(f"langreqs/{rid}/lesson/lesson.pdf").startswith(b"%PDF")


# -- the accent check -----------------------------------------------------------------------


def _two_part_wav(loud_s: float, quiet_s: float) -> bytes:
    """White noise (an /s/) then a quieter, smoother stretch (a /θ/-like hiss)."""
    rnd = random.Random(1)
    rate = 24000
    loud = [int(rnd.gauss(0, 6000)) for _ in range(int(loud_s * rate))]
    quiet, last = [], 0.0
    for _ in range(int(quiet_s * rate)):
        last = 0.9 * last + 0.1 * rnd.gauss(0, 2500)  # low-passed and weaker
        quiet.append(int(last))
    frames = struct.pack(f"<{len(loud) + len(quiet)}h", *(loud + quiet))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return buf.getvalue()


def test_seseo_ratio_tells_s_from_th():
    text = "sz"  # an s, then a z
    wav = _two_part_wav(0.2, 0.2)
    th = langgen.seseo_ratio(wav, text, [0.0, 0.2])
    assert th < langgen.SESEO_MIN_RATIO  # the z is far weaker: said like "th"
    same = _two_part_wav(0.2, 0.0) + b""
    s_s = langgen.seseo_ratio(_wav(0.4, amp=6000), text, [0.0, 0.2])
    assert 0.8 < s_s < 1.25  # both hiss alike: seseo
    assert math.isnan(langgen.seseo_ratio(same, "ab", [0.0, 0.1]))
    check = langgen.ACCENT_CHECKS["seseo"]
    assert check.passes(s_s) and not check.passes(th)
    w = langgen.letter_windows("Cecilia sopa", [0.1 * i for i in range(12)], 1.2)
    assert len(w["cz"]) == 2 and len(w["s"]) == 1  # C(e), c(i); s


def test_listen_judging():
    c = classify("Italian", "")
    sentence = "Buongiorno, vorrei un caffè e una brioche, per favore."
    heard = "Buongiorno vorrei un caffe e una brioche per favore"
    ok, why = langgen.judge_listen(
        {"language": "ita", "probability": 0.97, "text": heard}, sentence, c
    )
    assert ok and "100%" in why
    assert not langgen.judge_listen({"language": "spa", "probability": 0.9, "text": sentence},
                                    sentence, c)[0]  # fmt: skip
    assert not langgen.judge_listen({"language": "it", "probability": 0.5, "text": sentence},
                                    sentence, c)[0]  # fmt: skip
    assert not langgen.judge_listen({"language": "it", "probability": 0.99, "text": "ciao"},
                                    sentence, c)[0]  # fmt: skip
