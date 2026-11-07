"""Language requests: "Don't see yours? Request it" (FEEDBACK-AND-LANGUAGES.md, L2).

A learner names a language and a dialect (POST /langs/request). `classify`
(langs/catalog.py) gives the tier:

- **Tier 1** (Latin script, spaces): a build starts in the cloud (the LangBuild Lambda,
  `run`), in stages that are saved one by one (langgen.py has what each does):
  draft_pack → draft_syllabus → voices → listen → lesson_generate → lesson_render →
  finish. The page polls GET /langs/request/<id> and shows the stage. When the gates
  pass, the pack goes to storage (`langs/<code>.json`, `syllabus/<code>.yaml`) as
  `beta` for the requester, so their picker offers it at once; Alex gets an email (a
  notice, not a question). When a gate fails, the request goes to Alex with the gate
  report (a feedback item, F1's queue, kind `content`).
- **Tier 2** (needs a tokenizer, romanizer, right-to-left text or fonts, or a language
  Corvo doesn't know): a feedback item of kind `feature` for Alex, at no cost.

Limits: one build at a time per account, three requests a month, and a build must fit
under the account's monthly cap (spend.py) with `langgen.EST_USD` to spare; what it
really costs (model calls, voices, speech-to-text) is recorded on the request and counts
against the account (Accounts.intake_spend). A build that has spent
`langgen.MAX_BUILD_USD` stops.

Where things live: DynamoDB `LANGREQ#<id>` (accounts.py); storage
`langreqs/<id>/build.json` (the stages' state), `pack.json`, `syllabus.yaml`,
`voices/<n>.mp3|.wav`, `lesson/` (the test lesson) and `report.json`.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from . import langgen
from .langs.catalog import TIER1, Classification, by_code, classify, picker_catalog

log = logging.getLogger("corvo")

PER_MONTH = 3
BUILDING, BETA, FAILED, QUEUED = "building", "beta", "failed", "queued"
STAGES = (
    "draft_pack",
    "draft_syllabus",
    "voices",
    "listen",
    "lesson_generate",
    "lesson_render",
    "finish",
)
STAGE_TEXT = {
    "draft_pack": "Writing the word lists and lesson instructions",
    "draft_syllabus": "Writing the grammar syllabus",
    "voices": "Trying voices",
    "listen": "Checking that each voice speaks the language",
    "lesson_generate": "Writing a test lesson",
    "lesson_render": "Recording the test lesson",
    "finish": "Finishing",
}
# Seconds a stage may take; a stage starts only with this much of the invocation left,
# otherwise the build carries on in a new one.
STAGE_SECONDS = {
    "draft_pack": 240,
    "draft_syllabus": 360,
    "voices": 180,
    "listen": 180,
    "lesson_generate": 600,
    "lesson_render": 600,
    "finish": 30,
}
CLAIM_SECONDS = 16 * 60  # longer than a LangBuild invocation (15 minutes)
STALLED_SECONDS = 20 * 60  # building, unclaimed and untouched this long: start it again
MAX_RESTARTS = 3  # stalls or errors a build gets through before it goes to Alex
EXPECTED = "usually about 10 minutes"
ID_ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"


class LangRequestError(Exception):
    def __init__(self, status: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.body = {"error": message, **extra}


def new_id(now: float) -> str:
    stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%d")
    return stamp + "-" + "".join(secrets.choice(ID_ALPHABET) for _ in range(8))


def month_of(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m")


def key(request_id: str, *rest: str) -> str:
    return "/".join(["langreqs", request_id, *rest])


def classification(item: dict[str, Any]) -> Classification:
    c = item["class"]
    return Classification(**{k: c[k] for k in Classification.__dataclass_fields__ if k in c})


@dataclass
class Voices:
    """How the build reaches the voice and speech services (tests pass fakes)."""

    azure_list: Callable[[str], list[dict[str, Any]]]  # locale -> Azure voices/list entries
    eleven_list: Callable[[str], list[Any]]  # code -> voices.ElevenLabsVoice
    # (provider, voice, lang, text, ElevenLabs accent tag) -> (WAV, characters billed)
    synth: Callable[[str, str, str, str, str], tuple[bytes, int]]
    # Eleven only: (voice, lang, text, tag) -> (WAV, each character's start s, billed)
    synth_aligned: Callable[[str, str, str, str], tuple[bytes, list[float], int]]
    stt: Callable[[bytes, str], dict[str, Any]]  # (WAV, locale) -> {language, probability, text}
    # ElevenLabs voices the deployment already casts: voice id -> settings (stability)
    preferred: dict[str, dict[str, float]] = field(default_factory=dict)


def real_voices(shared: dict[str, Any]) -> Voices:
    """The deployment's Azure and ElevenLabs (keys from the environment)."""
    import os

    from .config import TTSConfig
    from .tts import AzureProvider, ElevenLabsProvider, _require_env
    from .voices import elevenlabs_voices

    tts = TTSConfig.model_validate(shared.get("tts", {}))
    region = os.environ.get("AZURE_SPEECH_REGION", tts.azure_region)
    preferred = {v.voice: dict(v.settings) for v in tts.extra_voices if v.provider == "elevenlabs"}

    def eleven(lang: str, tag: str) -> ElevenLabsProvider:
        return ElevenLabsProvider(
            tts.elevenlabs_model,
            accent_tags={lang: tag} if tag else {},
            voice_settings={k: v for k, v in preferred.items() if v},
        )

    def synth(provider: str, voice: str, lang: str, text: str, tag: str) -> tuple[bytes, int]:
        if provider == "azure":
            return AzureProvider(region).synthesize(text, voice, lang, 1.0), len(text)
        if provider == "elevenlabs":
            p = eleven(lang, tag)
            return p.synthesize(text, voice, lang, 1.0), p.billed_chars(text, lang)
        raise ValueError(f"no test synthesis for {provider}")

    def aligned(voice: str, lang: str, text: str, tag: str) -> tuple[bytes, list[float], int]:
        p = eleven(lang, tag)
        wav, starts = p.synthesize_aligned(text, voice, lang, 1.0)
        return wav, starts, p.billed_chars(text, lang)

    return Voices(
        azure_list=lambda locale: langgen.azure_voice_list(
            region, _require_env("AZURE_SPEECH_KEY")
        ),
        eleven_list=elevenlabs_voices,
        synth=synth,
        synth_aligned=aligned,
        # Azure, not ElevenLabs: the deployment's ElevenLabs key may not transcribe.
        stt=lambda wav, locale: langgen.azure_stt(
            wav, locale, region, _require_env("AZURE_SPEECH_KEY")
        ),
        preferred=preferred,
    )


@dataclass
class LanguageRequests:
    accounts: Any  # accounts.Accounts
    store: Any  # storage.Storage: the shared data/ prefix
    shared: dict[str, Any]  # corvo.toml settings (the deployment's)
    backend: Callable[[], Any] | None = None  # a fresh llm.Backend
    model: str = "claude-opus-5-5"
    voices: Voices | None = None
    spend_ok: Callable[[str, float], Any] = lambda email, extra: None  # -> spend.Verdict
    start_build: Callable[[str], None] = lambda request_id: None  # async: run(request_id)
    put_feedback: Callable[[dict[str, Any]], None] | None = None  # F1's queue (+ its email)
    mailer: Any = None  # .send_feedback(to, subject, text, html, reply_to)
    admin_email: str | None = None
    public_url: str | None = None
    lesson: Callable[..., Any] | None = None  # tests: (stage, cfg, state) -> outcome
    now: Callable[[], float] = time.time

    # -- what the page shows ---------------------------------------------------------------

    def _is_admin(self, email: str) -> bool:
        if self.admin_email and email == self.admin_email:
            return True
        return bool((self.accounts.user(email) or {}).get("admin"))

    def overview(self, user: dict[str, Any]) -> dict[str, Any]:
        """GET /langs: the request form's suggestions, the account's requests, limits."""
        mine = self.accounts.langreqs(user["email"])
        month = month_of(self.now())
        return {
            "catalog": picker_catalog(),
            "requests": [self.view_of(r) for r in mine[:10]],
            "limits": {
                "per_month": PER_MONTH,
                "this_month": sum(month_of(r["created"]) == month for r in mine),
                "building": any(r["status"] == BUILDING for r in mine),
            },
            "expected": EXPECTED,
        }

    def view(self, user: dict[str, Any], request_id: str) -> dict[str, Any]:
        return self.view_of(self._mine(user, request_id))

    def _mine(self, user: dict[str, Any], request_id: str) -> dict[str, Any]:
        item = self.accounts.langreq(request_id) if request_id else None
        if item is None or (item["email"] != user["email"] and not self._is_admin(user["email"])):
            raise LangRequestError(404, "no such request")
        return item

    def view_of(self, item: dict[str, Any]) -> dict[str, Any]:
        c = classification(item)
        status = item["status"]
        stage = item.get("stage")
        if status == BUILDING:
            message = f"Building {c.label}… {EXPECTED}."
        elif status == BETA:
            message = (
                f"{c.label} is ready to try. It's new, so tell Alex (💬) if anything sounds off."
            )
        elif status == FAILED:
            message = (
                f"{c.label} didn't pass Corvo's checks yet, so Alex will look at it. "
                "Nothing more is spent on it."
            )
        else:
            message = item.get("message") or (
                f"{c.label} needs some work on Corvo itself ({c.reason}), so Alex has it "
                "on his list."
            )
        out = {
            "id": item["id"],
            "status": status,
            "language": c.label,
            "lang": c.code if status == BETA else None,
            "tier": item.get("tier"),
            "stage": stage,
            "stage_text": STAGE_TEXT.get(stage or "", "") if status == BUILDING else "",
            "step": (STAGES.index(stage) + 1) if stage in STAGES else None,
            "steps": len(STAGES),
            "progress": item.get("progress", []),
            "created": item["created"],
            "message": message,
            "cost_usd": round(float(item.get("cost_usd") or 0), 2),
        }
        if status == BETA:
            out["lesson"] = f"/langs/request/{item['id']}/file/lesson.mp3"
        return out

    # -- a request -----------------------------------------------------------------------------

    def request(self, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        """POST /langs/request {name, dialect}: classify, check limits, then either start
        a build (Tier 1) or queue it for Alex (Tier 2)."""
        from .langs.pack import load_pack

        if not isinstance(body, dict):
            raise LangRequestError(400, "expected a JSON object")
        email = user["email"]
        if not user.get("can_create") and not self._is_admin(email):
            raise LangRequestError(403, "this account can't set up courses")
        name = " ".join(str(body.get("name") or "").split())
        if not name or len(name) > 60:
            raise LangRequestError(400, "name the language (up to 60 characters)")
        c = classify(name, str(body.get("dialect") or ""))
        mine = self.accounts.langreqs(email)
        now = self.now()
        if any(r["status"] == BUILDING for r in mine):
            raise LangRequestError(
                409, "One language is already being built for you; wait for it to finish."
            )
        if sum(month_of(r["created"]) == month_of(now) for r in mine) >= PER_MONTH:
            raise LangRequestError(
                429, f"That's {PER_MONTH} language requests this month, the most there can "
                "be. Ask Alex if you need another.",
            )  # fmt: skip

        existing = load_pack(c.code) if c.code else None
        note = ""
        if existing is not None:
            if existing.status == "enabled" and existing.dialect == c.locale:
                raise LangRequestError(
                    409, f"{existing.label} is already offered: pick it above.", lang=c.code
                )
            if existing.status == "beta" and existing.requester == email:
                raise LangRequestError(
                    409, f"{existing.label} is already yours to try: pick it above.", lang=c.code
                )
            # Someone else's beta, a disabled pack, or another dialect of one Corvo has:
            # one pack per language, so that's for Alex.
            note = (
                f"Corvo already has a {existing.status} {existing.label} pack "
                f"({existing.dialect}); one pack per language, so this one needs Alex."
            )
        item: dict[str, Any] = {
            "id": new_id(now),
            "email": email,
            "created": int(now),
            "updated": int(now),
            "name": name,
            "class": {k: getattr(c, k) for k in Classification.__dataclass_fields__},
            "tier": c.tier,
            "cost_usd": 0.0,
            "progress": [],
        }
        if c.tier != TIER1 or note:
            item.update(status=QUEUED, message=note or None)
            self.accounts.put_langreq(item)
            fid = self._queue_for_alex(item, "feature", self._tier2_text(item, c, note))
            self.accounts.update_langreq(item["id"], feedback=fid)
            log.info("language request %s (%s) queued for Alex: %s", item["id"], c.label, email)
            return self.view_of({**item, "feedback": fid})

        verdict = self.spend_ok(email, langgen.EST_USD)
        if verdict is not None and not verdict.ok:
            raise LangRequestError(
                402,
                f"Building a language costs about ${langgen.EST_USD:.0f}, which would go past "
                "this account's spending limit for the month. Ask Alex if you need it sooner.",
            )
        item.update(status=BUILDING, stage=STAGES[0], busy_until=0, restarts=0)
        self.accounts.put_langreq(item)
        log.info("language request %s: building %s for %s", item["id"], c.label, email)
        try:
            self.start_build(item["id"])
        except Exception:
            log.exception("starting build %s failed; the sweep will", item["id"])
        return self.view_of(item)

    def seeded(
        self,
        email: str,
        pack: dict[str, Any],
        test_sentence: str,
        *,
        syllabus: str | None = None,
        voices_per_gender: dict[str, int] | None = None,
    ) -> str:
        """Start a build from a pack written by hand: a Tier 2 language once its code
        hooks exist (Japanese: langs/ja.py and data/langs/ja.json). The pack replaces the
        draft_pack stage; the rest runs as for Tier 1 (the syllabus drafted with the
        language's guide unless `syllabus` is given, then voices, listening, the test
        lesson) and the same gates decide. Returns the request id; `run` does the work
        (`corvo langs build` runs it on this machine)."""
        from .langs.pack import parse_pack

        code = str(pack.get("code") or "")
        lang = by_code(code)
        if lang is None:
            raise LangRequestError(400, f"{code!r} is not in the language catalog")
        c = classify(lang.name, "")
        if pack.get("dialect"):
            match = [d for d in lang.dialects if d.locale == pack["dialect"]]
            if match:
                c.dialect, c.locale = match[0].label, match[0].locale
        pack = {**pack, "status": "beta", "requester": email}
        parse_pack(pack, code)  # ValueError if it doesn't validate
        now = self.now()
        item: dict[str, Any] = {
            "id": new_id(now),
            "email": email,
            "created": int(now),
            "updated": int(now),
            "name": lang.name,
            "class": {k: getattr(c, k) for k in Classification.__dataclass_fields__},
            "tier": c.tier,
            "cost_usd": 0.0,
            "progress": [],
            "status": BUILDING,
            "stage": "voices" if syllabus else "draft_syllabus",
            "busy_until": 0,
            "restarts": 0,
            "seeded": True,
        }
        state: dict[str, Any] = {
            "pack": pack,
            "test_sentence": " ".join(test_sentence.split()),
            "seeded": True,
        }
        if voices_per_gender:
            state["per_gender"] = dict(voices_per_gender)
        self.store.put(key(item["id"], "pack.json"), _json(pack))
        if syllabus is not None:
            problems = langgen.check_syllabus(syllabus, code)
            if problems:
                raise LangRequestError(400, "the syllabus doesn't validate: " + "; ".join(problems))
            state["syllabus"] = syllabus
            self.store.put(key(item["id"], "syllabus.yaml"), syllabus.encode("utf-8"))
            self._gate(state, "schema", True, "pack and syllabus validate (given)")
        self.accounts.put_langreq(item)
        self._save_state(item["id"], state)
        log.info("language request %s: seeded build of %s for %s", item["id"], c.label, email)
        return item["id"]

    def _tier2_text(self, item: dict[str, Any], c: Classification, note: str) -> str:
        why = note or (
            f"Tier 2: {c.reason}." if c.code else f"Not in Corvo's catalog ({c.reason})."
        )
        return (
            f"{item['email']} asked for {c.label}"
            + (f" ({c.locale})" if c.locale else "")
            + f". {why} Language request {item['id']}."
        )

    def _queue_for_alex(self, item: dict[str, Any], kind: str, text: str, details: str = "") -> str:
        """A feedback item (F1's queue) for Alex: shown on /admin/feedback and emailed."""
        from .feedback import FOR_ALEX, P_ALEX
        from .feedback import new_id as feedback_id

        c = classification(item)
        now = self.now()
        fb = {
            "id": feedback_id(now),
            "created": int(now),
            "email": item["email"],
            "via": "account",
            "course": None,
            "lesson": None,
            "chip": "language",
            "text": text[:2000],
            "position_s": None,
            "page": "/new (language request)",
            "app_version": "",
            "agent": "",
            "status": FOR_ALEX,
            "summary": f"Language request: {c.label}",
            "langreq": item["id"],
            "proposals": [
                {
                    "n": 0,
                    "kind": kind,
                    "summary": (
                        f"Add {c.label} (Tier {item['tier']})"
                        if kind == "feature"
                        else f"Review the {c.label} pack that failed its gates"
                    ),
                    "rationale": "",
                    "details": (details or text)[:2000],
                    "voice_scope": "course",
                    "changes": [],
                    "applied": [],
                    "status": P_ALEX,
                }
            ],
            "history": [
                {"at": int(now), "by": item["email"], "action": "sent"},
                {"at": int(now), "by": "langreq", "action": f"language request {item['id']}"},
            ],
        }
        if self.put_feedback is not None:
            self.put_feedback(fb)
        else:
            self.accounts.put_feedback(fb)
        return fb["id"]

    # -- the build --------------------------------------------------------------------------

    def _load_state(self, request_id: str) -> dict[str, Any]:
        raw = self.store.get(key(request_id, "build.json"))
        return json.loads(raw) if raw else {}

    def _save_state(self, request_id: str, state: dict[str, Any]) -> None:
        body = json.dumps(state, ensure_ascii=False, indent=1).encode()
        self.store.put(key(request_id, "build.json"), body)

    def run(self, request_id: str, remaining_s: Callable[[], float] = lambda: 900.0) -> str:
        """Run a build's stages while the invocation has time for the next one; then hand
        on to a new invocation (start_build). Returns the request's status (or
        "continued" / "busy")."""
        item = self.accounts.langreq(request_id)
        if item is None or item["status"] != BUILDING:
            return item["status"] if item else "missing"
        now = int(self.now())
        if not self.accounts.update_langreq(
            request_id, expect_busy_before=now, busy_until=now + CLAIM_SECONDS
        ):
            return "busy"
        state = self._load_state(request_id)
        costs = langgen.Costs.from_dict(state.get("costs"))
        try:
            while True:
                item = self.accounts.langreq(request_id) or item
                stage = item.get("stage") or STAGES[0]
                if stage != "finish" and remaining_s() < STAGE_SECONDS[stage]:
                    self.accounts.update_langreq(request_id, busy_until=0)
                    self.start_build(request_id)
                    return "continued"
                if stage != "finish" and costs.usd >= langgen.MAX_BUILD_USD:
                    self._gate(state, "budget", False, f"spent ${costs.usd:.2f}, the most a "
                               f"build may (${langgen.MAX_BUILD_USD:.2f})")  # fmt: skip
                    stage = "finish"
                if stage == "finish":
                    status = self._finish(item, state, costs)
                    return status
                started = time.monotonic()
                try:
                    ok = getattr(self, f"_stage_{stage}")(item, state, costs)
                except Exception as e:
                    log.exception("language request %s: stage %s failed", request_id, stage)
                    state.setdefault("errors", []).append(
                        {"stage": stage, "error": f"{type(e).__name__}: {e}"[:500]}
                    )
                    state["costs"] = costs.to_dict()
                    self._save_state(request_id, state)
                    restarts = int(item.get("restarts") or 0) + 1
                    if restarts > MAX_RESTARTS:
                        self._gate(state, stage, False, f"{type(e).__name__}: {e}"[:300])
                        self.accounts.update_langreq(request_id, stage="finish", restarts=restarts)
                        continue
                    self.accounts.update_langreq(
                        request_id, busy_until=0, restarts=restarts, cost_usd=costs.usd
                    )
                    self.start_build(request_id)
                    return "continued"
                state["costs"] = costs.to_dict()
                self._save_state(request_id, state)
                nxt = STAGES[STAGES.index(stage) + 1] if ok else "finish"
                progress = [
                    *item.get("progress", []),
                    {
                        "stage": stage,
                        "text": STAGE_TEXT[stage],
                        "ok": ok,
                        "seconds": round(time.monotonic() - started),
                        "at": int(self.now()),
                    },
                ]
                self.accounts.update_langreq(
                    request_id, stage=nxt, progress=progress, cost_usd=costs.usd
                )
        except BaseException:
            self.accounts.update_langreq(request_id, busy_until=0, cost_usd=costs.usd)
            raise

    def sweep(self) -> dict[str, str]:
        """Builds that stalled (a lost invocation, a crash): start them again; past
        MAX_RESTARTS, finish them (to Alex)."""
        now = int(self.now())
        out = {}
        for r in self.accounts.langreqs():
            if r["status"] != BUILDING:
                continue
            busy = int(r.get("busy_until") or 0) > now
            if busy or int(r.get("updated", 0)) > now - STALLED_SECONDS:
                continue
            restarts = int(r.get("restarts") or 0) + 1
            fields: dict[str, Any] = {"restarts": restarts}
            if restarts > MAX_RESTARTS:
                fields["stage"] = "finish"
                state = self._load_state(r["id"])
                self._gate(state, r.get("stage") or "build", False, "stalled")
                self._save_state(r["id"], state)
            self.accounts.update_langreq(r["id"], **fields)
            self.start_build(r["id"])
            out[r["id"]] = "restarted"
        return out

    @staticmethod
    def _gate(state: dict[str, Any], gate: str, ok: bool, detail: str) -> None:
        gates = [g for g in state.get("gates", []) if g["gate"] != gate]
        gates.append({"gate": gate, "ok": ok, "detail": detail})
        state["gates"] = gates

    # -- stages (each returns False when a gate failed: the build goes to finish) -----------

    def _call(self, costs: langgen.Costs, **kwargs: Any) -> dict[str, Any]:
        if self.backend is None:
            raise RuntimeError("no model backend here")
        backend = self.backend()
        try:
            return backend.call(model=self.model, **kwargs)
        finally:
            costs.usage += list(getattr(backend, "usage", []))

    def _stage_draft_pack(self, item, state, costs) -> bool:
        from .langs.pack import parse_pack

        c = classification(item)
        lang = by_code(c.code)
        turns: list = [("user", langgen.pack_request(c))]
        problems: list[str] = []
        for _ in range(langgen.MAX_DRAFT_TRIES):
            draft = self._call(
                costs,
                system=langgen.PACK_SYSTEM,
                name="language_pack",
                schema=langgen.PACK_SCHEMA,
                turns=list(turns),
                max_tokens=12000,
            )
            multi = bool(lang and len(lang.dialects) > 1)
            pack = langgen.assemble_pack(c, draft, item["email"], multi)
            problems = []
            try:
                parse_pack(pack, c.code)
            except ValueError as e:
                problems.append(str(e)[:1500])
            if not str(draft.get("test_sentence") or "").strip():
                problems.append("test_sentence is empty")
            if not problems:
                state["draft"] = draft
                state["pack"] = pack
                state["test_sentence"] = " ".join(str(draft["test_sentence"]).split())
                self.store.put(key(item["id"], "pack.json"), _json(pack))
                return True
            turns += [("assistant", draft), ("user", "Please fix:\n- " + "\n- ".join(problems))]
        self._gate(state, "schema", False, "the pack didn't validate: " + "; ".join(problems))
        return False

    def _stage_draft_syllabus(self, item, state, costs) -> bool:
        c = classification(item)
        system = langgen.syllabus_system(c.code)
        turns: list = [("user", langgen.syllabus_request(c))]
        problems: list[str] = []
        for _ in range(langgen.MAX_DRAFT_TRIES):
            draft = self._call(
                costs,
                system=system,
                name="syllabus",
                schema=langgen.SYLLABUS_SCHEMA,
                turns=list(turns),
                max_tokens=20000,
            )
            text = langgen.syllabus_yaml(c, draft)
            problems = langgen.check_syllabus(text, c.code)
            if not problems:
                state["syllabus"] = text
                self.store.put(key(item["id"], "syllabus.yaml"), text.encode("utf-8"))
                n = text.count("\n  - id:") + text.count("\n- id:")
                self._gate(state, "schema", True, f"pack and syllabus validate ({n} points)")
                return True
            turns += [("assistant", draft), ("user", "Please fix:\n- " + "\n- ".join(problems))]
        self._gate(state, "schema", False, "the syllabus didn't validate: " + "; ".join(problems))
        return False

    def _stage_voices(self, item, state, costs) -> bool:
        assert self.voices is not None, "no voice services here"
        c = classification(item)
        sentence = state["test_sentence"]
        per_gender = {**langgen.MAX_PER_GENDER, **state.get("per_gender", {})}
        candidates: list[langgen.Candidate] = []
        notes = []
        try:
            candidates += langgen.pick_azure(
                self.voices.azure_list(c.locale), c.locale, per_gender["azure"]
            )
        except Exception as e:
            notes.append(f"Azure voices/list failed: {type(e).__name__}: {e}"[:200])
        try:
            candidates += langgen.pick_elevenlabs(
                self.voices.eleven_list(c.code),
                c,
                per_gender["elevenlabs"],
                self.voices.preferred,
            )
        except Exception as e:
            notes.append(f"ElevenLabs voices failed: {type(e).__name__}: {e}"[:200])
        tag = state["pack"].get("voices", {}).get("elevenlabs_accent_tag", "")
        results = []
        for n, cand in enumerate(candidates):
            r: dict[str, Any] = {
                "n": n,
                "provider": cand.provider,
                "voice": cand.voice,
                "gender": cand.gender,
                "locale": cand.accent,
                "name": cand.name,
                "settings": cand.settings,
                "ref": cand.ref,
            }
            try:
                wav, chars = self.voices.synth(cand.provider, cand.voice, c.code, sentence, tag)
                costs.add_tts({cand.provider: chars})
                self.store.put(key(item["id"], "voices", f"{n}.wav"), wav)
                self.store.put(key(item["id"], "voices", f"{n}.mp3"), langgen.to_mp3(wav))
                r.update(synth_ok=True, seconds=round(langgen.wav_seconds(wav), 1))
            except Exception as e:
                r.update(synth_ok=False, error=f"{type(e).__name__}: {e}"[:300])
            results.append(r)
        state["voices"] = results
        made = [r for r in results if r["synth_ok"]]
        detail = f"{len(made)} of {len(results)} candidate voices said the test sentence"
        if notes:
            detail += " (" + "; ".join(notes) + ")"
        failed = [f"{r['ref']}: {r.get('error')}" for r in results if not r["synth_ok"]]
        if failed:
            detail += ". Failed: " + "; ".join(failed)
        ok = bool(made)
        self._gate(state, "synthesizes", ok, detail)
        return ok

    def _stage_listen(self, item, state, costs) -> bool:
        assert self.voices is not None
        c = classification(item)
        sentence = state["test_sentence"]
        check = langgen.ACCENT_CHECKS.get(c.accent_check) if c.accent_check else None
        tag = state["pack"].get("voices", {}).get("elevenlabs_accent_tag", "")
        for r in state["voices"]:
            if not r.get("synth_ok"):
                continue
            wav = self.store.get(key(item["id"], "voices", f"{r['n']}.wav")) or b""
            try:
                heard = self.voices.stt(wav, c.locale)
                costs.stt_seconds += langgen.wav_seconds(wav)
                ok, why = langgen.judge_listen(heard, sentence, c)
                r["stt"] = {**heard, "ok": ok, "why": why}
            except Exception as e:
                r["stt"] = {"ok": False, "why": f"{type(e).__name__}: {e}"[:300]}
            if check is not None and r["provider"] == "elevenlabs" and r["stt"]["ok"]:
                try:
                    wav2, starts, chars = self.voices.synth_aligned(
                        r["voice"], c.code, check.text, tag
                    )
                    costs.add_tts({"elevenlabs": chars})
                    value = check.measure(wav2, check.text, starts)
                    r["accent_check"] = {
                        "check": c.accent_check,
                        "value": value,
                        "ok": check.passes(value),
                        "what": check.what,
                    }
                except Exception as e:
                    r["accent_check"] = {"check": c.accent_check, "ok": False,
                                         "what": f"{type(e).__name__}: {e}"[:300]}  # fmt: skip
        loan = langgen.LOANWORD_CHECKS.get(c.code)
        if loan:  # short loanwords must come out in the language, not English
            for r in state["voices"]:
                if not (r.get("synth_ok") and r.get("stt", {}).get("ok")):
                    continue
                try:
                    wav, chars = self.voices.synth(r["provider"], r["voice"], c.code, loan, tag)
                    costs.add_tts({r["provider"]: chars})
                    costs.stt_seconds += langgen.wav_seconds(wav)
                    heard = self.voices.stt(wav, c.locale)
                    share = langgen.words_heard(loan, heard.get("text", ""))
                    ok = langgen.language_matches(heard.get("language", ""), c) and share >= 0.5
                    r["loanwords"] = {"ok": ok, "heard": heard.get("language", ""),
                                      "text": heard.get("text", ""), "share": share}  # fmt: skip
                except Exception as e:
                    r["loanwords"] = {"ok": False, "why": f"{type(e).__name__}: {e}"[:300]}
        kept = [
            r for r in state["voices"]
            if r.get("synth_ok") and r.get("stt", {}).get("ok")
            and r.get("accent_check", {}).get("ok", True)
            and r.get("loanwords", {}).get("ok", True)
        ]  # fmt: skip
        heard = [
            f"{r['ref']} {r['stt']['why']}" + ("" if r["stt"]["ok"] else " ✗")
            + ("" if r.get("loanwords", {}).get("ok", True) else
               f" (loanwords heard as {r['loanwords'].get('heard') or '?'} ✗)")
            for r in state["voices"]
            if r.get("stt")
        ]  # fmt: skip
        genders = {r["gender"] for r in kept}
        ok = {"female", "male"} <= genders
        self._gate(
            state,
            "language",
            ok,
            f"{len(kept)} voice(s) kept ({', '.join(sorted(genders)) or 'none'}): "
            + "; ".join(heard),
        )
        accents = [r["accent_check"] for r in state["voices"] if r.get("accent_check")]
        if check is not None:
            passed = sum(a["ok"] for a in accents)
            values = ", ".join(str(a.get("value")) for a in accents)
            self._gate(
                state,
                "accent",
                passed > 0 or not accents,
                f"{check.what}: {passed} of {len(accents)} Eleven voice(s) pass ({values})"
                if accents
                else "no Eleven voice to check",
            )
        else:
            self._gate(state, "accent", True, "no acoustic check for this dialect (n/a)")
        state["pack"] = with_voices(state["pack"], kept)
        self.store.put(key(item["id"], "pack.json"), _json(state["pack"]))
        return ok

    def _lesson_files(self, item, state) -> dict[str, bytes]:
        c = classification(item)
        return {
            f"langs/{c.code}.json": _json(state["pack"]),
            f"syllabus/{c.code}.yaml": state["syllabus"].encode("utf-8"),
        }

    def _stage_lesson_generate(self, item, state, costs) -> bool:
        from .langs.pack import overlaid

        c = classification(item)
        work = langgen.scratch_dir()
        with overlaid(self._lesson_files(item, state)):
            cfg = langgen.lesson_config(self.shared, c.code, work)
            if self.lesson is not None:
                script, spec, out = self.lesson("generate", cfg, state)
            else:
                backend = self.backend() if self.backend else None
                script, spec, out = langgen.generate_test_lesson(cfg, backend)
        costs.usage += out.usage
        state["lesson"] = {k: v for k, v in out.__dict__.items() if k != "files"}
        if script is not None:
            self.store.put(key(item["id"], "lesson", "script.json"),
                           script.model_dump_json(indent=2).encode())  # fmt: skip
            self.store.put(key(item["id"], "lesson", "spec.json"),
                           spec.model_dump_json(indent=2).encode())  # fmt: skip
        ok = script is not None and out.accepted and not out.validate_errors
        if not ok:
            why = out.error or "; ".join((out.validate_errors or out.issues)[:6]) or "?"
            self._gate(state, "lesson", False, f"test lesson {out.lesson_id} didn't pass: {why}")
        return ok

    def _stage_lesson_render(self, item, state, costs) -> bool:
        from .langs.pack import overlaid
        from .schema import LessonScript

        c = classification(item)
        work = langgen.scratch_dir()
        raw = self.store.get(key(item["id"], "lesson", "script.json"))
        script = LessonScript.model_validate_json(raw)
        fields = langgen.LessonOutcome.__dataclass_fields__
        out = langgen.LessonOutcome(**{k: v for k, v in state["lesson"].items() if k in fields})
        with overlaid(self._lesson_files(item, state)):
            cfg = langgen.lesson_config(self.shared, c.code, work)
            if self.lesson is not None:
                out = self.lesson("render", cfg, {**state, "script": script, "outcome": out})
            else:
                out = langgen.render_test_lesson(script, cfg, out, work)
        costs.add_tts(out.tts)
        for name, data in out.files.items():
            self.store.put(key(item["id"], "lesson", name), data)
        state["lesson"] = {k: v for k, v in out.__dict__.items() if k != "files"}
        ok = "lesson.mp3" in out.files and out.duration_s >= 60
        voices = ", ".join(f"{r}={v}" for r, v in out.voices.items())
        self._gate(
            state,
            "lesson",
            ok,
            f'{out.lesson_id} "{out.title}": generated, validated and rendered, '
            f"{out.duration_s / 60:.1f} min ({voices})"
            if ok
            else f"{out.lesson_id} rendered only {out.duration_s:.0f} s",
        )
        return ok

    # -- the end ------------------------------------------------------------------------------

    def _finish(self, item: dict[str, Any], state: dict[str, Any], costs) -> str:
        c = classification(item)
        gates = state.get("gates", [])
        passed = (
            bool(gates)
            and all(g["ok"] for g in gates)
            and {g["gate"] for g in gates}
            >= {"schema", "synthesizes", "language", "accent", "lesson"}
        )
        report = {
            "request": item["id"],
            "language": c.label,
            "locale": c.locale,
            "requester": item["email"],
            "passed": passed,
            "gates": gates,
            "errors": state.get("errors", []),
            "cost_usd": costs.usd,
            "costs": costs.to_dict(),
            "voices": state.get("voices", []),
            "lesson": state.get("lesson", {}),
        }
        self.store.put(key(item["id"], "report.json"), _json(report))
        fields: dict[str, Any] = {"busy_until": 0, "cost_usd": costs.usd, "stage": None}
        if passed:
            pack = {**state["pack"], "status": "beta", "requester": item["email"]}
            self.store.put(f"langs/{c.code}.json", _json(pack))
            self.store.put(f"syllabus/{c.code}.yaml", state["syllabus"].encode("utf-8"))
            from .langs.pack import clear_cache

            clear_cache()  # this container offers it at once; others within a minute
            fields["status"] = BETA
            self.accounts.update_langreq(item["id"], **fields)
            self._notify(item, report)
            log.info("language request %s: %s is in beta for %s", item["id"], c.label,
                     item["email"])  # fmt: skip
            return BETA
        fields["status"] = FAILED
        text = (
            f"{item['email']} asked for {c.label} ({c.locale}); the drafted pack failed "
            f"Corvo's automatic gates. Language request {item['id']}."
        )
        fid = self._queue_for_alex(item, "content", text, report_text(report, self.public_url))
        fields["feedback"] = fid
        self.accounts.update_langreq(item["id"], **fields)
        log.info("language request %s: %s failed its gates; feedback %s", item["id"], c.label, fid)
        return FAILED

    def _notify(self, item: dict[str, Any], report: dict[str, Any]) -> None:
        """Tell Alex a pack went to beta (a notice: nothing to approve)."""
        if self.mailer is None or not self.admin_email:
            return
        c = classification(item)
        subject = f"Corvo: {c.label} is in beta for {item['email']} (all gates passed)"
        text = report_text(report, self.public_url)
        text += (
            "\n\nNothing to approve: the requester can use it now. To offer it to everyone: "
            f"`corvo langs set-status {c.code} enabled`; to take it back: `... disabled`."
        )
        from html import escape

        page = (
            '<div style="font:15px/1.45 -apple-system,Helvetica,sans-serif;white-space:pre-wrap">'
            f"{escape(text)}</div>"
        )
        try:
            self.mailer.send_feedback(self.admin_email, subject, text, page, item["email"])
        except Exception:
            log.exception("emailing Alex about language request %s failed", item["id"])

    # -- files for the requester and Alex ----------------------------------------------------

    FILES = {
        "lesson.mp3": ("lesson", "lesson.mp3", "audio/mpeg"),
        "lesson.pdf": ("lesson", "lesson.pdf", "application/pdf"),
        "transcript.txt": ("lesson", "transcript.txt", "text/plain; charset=utf-8"),
        "report.json": ("", "report.json", "application/json"),
        "pack.json": ("", "pack.json", "application/json"),
        "syllabus.yaml": ("", "syllabus.yaml", "text/plain; charset=utf-8"),
    }

    def file(self, user: dict[str, Any], request_id: str, name: str) -> tuple[bytes | str, str]:
        """GET /langs/request/<id>/file/<name>: the test lesson and the report (the
        requester's own request, or any for the admin); voice-<n>.mp3: a voice's clip.
        Returns (data, content type), or (a presigned URL, "redirect") for the lesson's
        MP3, which is bigger than a Lambda reply may be."""
        item = self._mine(user, request_id)
        data, ctype = None, "application/octet-stream"
        if name.startswith("voice-") and name.endswith(".mp3") and name[6:-4].isdigit():
            data = self.store.get(key(item["id"], "voices", f"{int(name[6:-4])}.mp3"))
            ctype = "audio/mpeg"
        elif name in self.FILES:
            folder, fname, ctype = self.FILES[name]
            k = key(item["id"], *([folder] if folder else []), fname)
            presign = getattr(self.store, "presigned_url", None)
            if name == "lesson.mp3" and callable(presign) and self.store.exists(k):
                return presign(k), "redirect"
            data = self.store.get(k)
        if data is None:
            raise LangRequestError(404, "no such file")
        return data, ctype


def with_voices(pack: dict[str, Any], kept: list[dict[str, Any]]) -> dict[str, Any]:
    """The pack with the voices that passed: the pool, Azure's single-provider defaults
    and the short-homograph voices."""
    pool = []
    for r in kept:
        v = {"provider": r["provider"], "voice": r["voice"], "gender": r["gender"]}
        if r.get("locale"):
            v["accent"] = r["locale"]
        if r.get("settings"):
            v["settings"] = r["settings"]
        pool.append(v)
    azure = {g: [r["voice"] for r in kept if r["provider"] == "azure" and r["gender"] == g]
             for g in ("female", "male")}  # fmt: skip
    voices = dict(pack.get("voices", {}))
    voices["pool"] = pool
    own = (voices.get("defaults") or {}).get("azure") or {}
    kept_azure = set(azure["female"]) | set(azure["male"])
    if own and all(v in kept_azure for r, v in own.items() if r != "narrator"):
        pass  # a hand-written pack's own casting, every voice of which passed: kept
    elif azure["female"] and azure["male"]:
        f, m = azure["female"], azure["male"]
        voices["defaults"] = {
            "azure": {
                "narrator": langgen.NARRATOR,
                "female_1": f[0],
                "male_1": m[0],
                "female_2": f[1 % len(f)],
                "male_2": m[1 % len(m)],
            }
        }
        voices["short_homograph"] = {"male": m[0], "female": f[0]}
    return {**pack, "voices": voices}


def report_text(report: dict[str, Any], public_url: str | None) -> str:
    """The gate report as text (Alex's email and the feedback item)."""
    site = (public_url or "").rstrip("/")
    rid = report["request"]
    lines = [
        f"{report['language']} ({report['locale']}) for {report['requester']}: "
        + ("all gates passed." if report["passed"] else "FAILED its gates."),
        "",
    ]
    for g in report["gates"]:
        lines.append(f"[{'pass' if g['ok'] else 'FAIL'}] {g['gate']}: {g['detail']}")
    for e in report.get("errors", []):
        lines.append(f"error in {e['stage']}: {e['error']}")
    lesson = report.get("lesson") or {}
    lines += ["", f"Cost: ${report['cost_usd']:.2f} (counted against {report['requester']})"]
    if lesson.get("lesson_id"):
        lines.append(f'Test lesson: {lesson["lesson_id"]} "{lesson.get("title", "")}"')
    lines += [
        "",
        f"Listen: {site}/langs/request/{rid}/file/lesson.mp3",
        f"PDF: {site}/langs/request/{rid}/file/lesson.pdf",
        f"Report: {site}/langs/request/{rid}/file/report.json",
        f"Pack: {site}/langs/request/{rid}/file/pack.json",
        f"Syllabus: {site}/langs/request/{rid}/file/syllabus.yaml",
    ]
    for r in report.get("voices", []):
        if r.get("synth_ok"):
            lines.append(f"Voice {r['ref']}: {site}/langs/request/{rid}/file/voice-{r['n']}.mp3")
    lines.append(f"(storage: langreqs/{rid}/)")
    return "\n".join(lines)


def _json(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
