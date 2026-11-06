"""The intake in the web app: the API behind /intake (aws_lambda.api routes here).

A signed-in learner starts an intake, chats (one request per reply, so each is one
Lambda call), gets a proposal as a form, adjusts it, and presses Start, which makes
the course. Nothing here is Lambda-specific: `IntakeService` gets the accounts table,
storage, an LLM backend and the rest from its caller, so tests drive it with moto and
a scripted model.

Where things live:

- DynamoDB `INTAKE#<id>` (accounts.py): who, status, turns, probes, cost, the course
  it made; the account's `intake` names its active one (one at a time).
- Storage `intakes/<id>/session.json`: the conversation (`IntakeSession.to_dict()`),
  plus every LLM call's usage and the TTS characters so far; `intakes/<id>/P<n>.mp3`:
  each listen/respond probe's clip.
- On Start: the course's course.toml in storage (`courses/<name>/course.toml`; the
  Lambdas read it from there, aws_lambda.course_cfg), its state and cost log, and the
  transcript as `courses/<name>/intake/<stamp>.json` (setup.apply_setup); the account
  owns the course (COURSE# item with source "app") and can open it.

Money: before every model call the account's monthly cap is checked (spend.py); an
intake's cost counts toward its account until it becomes a course, after which the
same usage is in the course's cost log.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from ..config import AccountsConfig
from ..langs import get_language
from ..syllabus import load_syllabus
from .engine import IntakeSession, Limits, Probe

log = logging.getLogger("corvo")


def languages(email: str | None = None, admin: bool = False) -> dict[str, str]:
    """The picker: code -> name of every enabled language pack (langs/pack.py), plus
    the beta packs `email` asked for (langreq.py), or every beta pack for the admin."""
    from ..langs.pack import all_packs

    out = {}
    for p in all_packs():
        mine = p.status == "beta" and (admin or (email is not None and p.requester == email))
        if p.status == "enabled" or mine:
            out[p.code] = p.label + (" (beta)" if p.status == "beta" else "")
    return out


BUSY_SECONDS = 150  # a request's hold on an intake; longer than the Web Lambda's timeout
MAX_TEXT = 1000  # characters in one reply
ID = re.compile(r"^[A-Za-z0-9_-]{8,32}$")
CHATTING, PROPOSING, PROPOSED = "chatting", "proposing", "proposed"
ACCEPTED, ABANDONED = "accepted", "abandoned"


class IntakeHTTPError(Exception):
    def __init__(self, status: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.body = {"error": message, **extra}


def session_key(intake_id: str) -> str:
    return f"intakes/{intake_id}/session.json"


def audio_key(intake_id: str, n: int) -> str:
    return f"intakes/{intake_id}/P{n}.mp3"


def usage_usd(usage: list[dict[str, Any]], tts: dict[str, int]) -> float:
    from ..spend import entry_usd

    llm = sum(entry_usd({"kind": "llm", **u}) for u in usage)
    voices = sum(entry_usd({"kind": "tts", "provider": p, "characters": c}) for p, c in tts.items())
    return round(llm + voices, 4)


def course_slug(email: str) -> str:
    local = email.split("@")[0].lower()
    slug = re.sub(r"[^a-z0-9]+", "-", local).strip("-")[:20].strip("-")
    return slug if slug and slug[0].isalnum() else "learner"


def new_course_name(email: str, lang: str, taken: Callable[[str], bool]) -> str:
    base = f"{course_slug(email)}-{lang}"
    name, n = base, 1
    while taken(name):
        n += 1
        name = f"{base}-{n}"
    return name


def syllabus_steps(lang: str) -> list[dict[str, Any]]:
    """The syllabus as the proposal form shows it: one step per point."""
    out = []
    for p in load_syllabus(lang).points:
        desc = " ".join(p.description.split())
        out.append(
            {
                "id": p.id,
                "level": p.band or p.level,
                "title": p.title,
                "description": desc if len(desc) <= 220 else desc[:217].rsplit(" ", 1)[0] + "…",
                "example": p.examples[0] if p.examples else "",
            }
        )
    return out


@dataclass
class IntakeService:
    """The /intake API for one deployment (see module doc)."""

    accounts: Any  # accounts.Accounts
    store: Any  # storage.Storage: the shared data/ prefix
    shared: dict[str, Any]  # corvo.toml settings, with storage and feed bucket filled in
    backend: Callable[[], Any]  # a fresh llm.Backend (its .usage is this request's)
    model: str
    audio: Callable[[str], Any] | None = None  # lang -> ClipAudio (raises if no voice)
    queue_run: Callable[[str, str], None] = lambda name, reason: None
    spend_ok: Callable[[str], Any] = lambda email: None  # -> spend.Verdict; None: no caps
    taken: Callable[[str], bool] = lambda name: False  # a course name in use?
    public_url: str | None = None
    feed_bucket: str | None = None
    region: str | None = None
    limits: Limits = field(default_factory=Limits)
    now: Callable[[], float] = time.time

    @property
    def settings(self) -> AccountsConfig:
        return AccountsConfig.model_validate(self.shared.get("accounts", {}))

    # -- loading and saving ----------------------------------------------------------

    def _item(self, user: dict[str, Any], intake_id: str) -> dict[str, Any]:
        item = self.accounts.intake(intake_id) if ID.match(intake_id or "") else None
        if item is None or item["email"] != user["email"]:
            raise IntakeHTTPError(404, "no such intake")
        return item

    def _record(self, intake_id: str) -> dict[str, Any]:
        data = self.store.get(session_key(intake_id))
        if not data:
            raise IntakeHTTPError(404, "no such intake")
        return json.loads(data)

    def _save(self, intake_id: str, record: dict[str, Any]) -> None:
        body = json.dumps(record, ensure_ascii=False, indent=1).encode()
        self.store.put(session_key(intake_id), body)

    def _session(self, record: dict[str, Any], backend: Any) -> IntakeSession:
        s = IntakeSession.from_dict(record, backend)
        s.auto_propose = False
        return s

    def _status(self, item: dict[str, Any], record: dict[str, Any]) -> str:
        if item.get("status") in (ACCEPTED, ABANDONED):
            return item["status"]
        if record.get("proposal"):
            return PROPOSED
        return PROPOSING if record.get("done") else CHATTING

    def _check_caps(self, email: str) -> None:
        v = self.spend_ok(email)
        if v is not None and not v.ok:
            log.warning("intake for %s refused: %s", email, v.reason)
            raise IntakeHTTPError(
                402,
                "This account has reached its spending limit for the month, so setting up "
                "a course has to wait until next month. Alex has been told.",
            )

    def _course_limit(self, user: dict[str, Any]) -> int | None:
        """Courses this account may own; None: no limit (the admin)."""
        record = self.accounts.user(user["email"]) or {}
        if record.get("admin") or user["email"] == self.settings.admin_email:
            return None
        own = record.get("max_courses")
        return int(own) if own is not None else self.settings.max_courses

    def _check_course_limit(self, user: dict[str, Any]) -> None:
        limit = self._course_limit(user)
        if limit is not None and len(self.accounts.owned(user["email"])) >= limit:
            raise IntakeHTTPError(
                403,
                f"This account already has {limit} course{'s' if limit != 1 else ''}, the "
                "most it can have. Ask Alex if you'd like another.",
            )

    def _offered(self, user: dict[str, Any]) -> dict[str, str]:
        """The languages this account may start an intake in."""
        email = user["email"]
        admin = email == self.settings.admin_email or bool(
            (self.accounts.user(email) or {}).get("admin")
        )
        return languages(email, admin)

    def can_start(self, user: dict[str, Any]) -> bool:
        if not user.get("can_create"):
            return False
        limit = self._course_limit(user)
        return limit is None or len(self.accounts.owned(user["email"])) < limit

    # -- what the page shows -----------------------------------------------------------

    def _probe_view(self, intake_id: str, record: dict[str, Any], p: Probe) -> dict[str, Any]:
        has_audio = p.n in record.get("audio", [])
        out: dict[str, Any] = {"n": p.n, "kind": p.kind, "audio": None, "text": None}
        if p.kind == "say_it":
            out["english"] = p.english
        elif has_audio:
            out["audio"] = f"/intake/{intake_id}/audio/{p.n}"
        if p.kind != "say_it" and (p.revealed or not has_audio):
            out["text"] = p.text
        return out

    def view(self, user: dict[str, Any], intake_id: str) -> dict[str, Any]:
        item = self._item(user, intake_id)
        record = self._record(intake_id)
        return self._view(item, record)

    def _view(self, item: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
        intake_id = item["id"]
        s = IntakeSession.from_dict(record, backend=None)  # type: ignore[arg-type]
        status = self._status(item, record)
        pending = s.pending if status == CHATTING else None
        out: dict[str, Any] = {
            "id": intake_id,
            "lang": s.lang,
            "language": get_language(s.lang).pack.label,
            "status": status,
            "busy": float(item.get("busy_until") or 0) > self.now(),
            "messages": [
                {"role": m.role, "text": m.text, "probe": m.probe}
                for m in s.messages
                if m.role in ("agent", "learner")
            ],
            "probe": self._probe_view(intake_id, record, pending) if pending else None,
            "progress": {
                "turns": s.turns_used,
                "max_turns": s.limits.max_turns,
                "probes": len(s.probes),
                "max_probes": s.limits.max_probes,
                "listens": s.listens_answered,
                "min_listen": s.min_listen,
            },
            "proposal": record.get("proposal"),
            "course": item.get("course"),
            "error": item.get("error"),
        }
        if record.get("proposal"):
            out["syllabus"] = syllabus_steps(s.lang)
            out["suggested"] = (record.get("proposals") or [record["proposal"]])[-1]
        return out

    def active(self, user: dict[str, Any]) -> dict[str, Any]:
        """GET /intake: the account's active intake, if any, and whether it may start one."""
        intake_id = self.accounts.active_intake(user["email"])
        current = None
        if intake_id:
            item = self.accounts.intake(intake_id)
            if item and item.get("status") not in (ACCEPTED, ABANDONED):
                current = self._view(item, self._record(intake_id))
        return {
            "intake": current,
            "can_start": self.can_start(user),
            "languages": [{"lang": k, "name": v} for k, v in self._offered(user).items()],
        }

    # -- the conversation --------------------------------------------------------------

    def start(self, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        if not user.get("can_create"):
            raise IntakeHTTPError(403, "this account can't make courses")
        lang = str(body.get("lang") or "")
        if lang not in (offered := self._offered(user)):
            raise IntakeHTTPError(400, f"lang must be one of {sorted(offered)}")
        name = " ".join(str(body.get("name") or "").split())[:40]
        self._check_course_limit(user)
        self._check_caps(user["email"])
        intake_id = secrets.token_urlsafe(9)
        stale = int(self.settings.intake_idle_hours * 3600)
        fields = {"lang": lang, "learner": name}
        existing = self.accounts.start_intake(user["email"], intake_id, fields, stale)
        if existing is not None:
            raise IntakeHTTPError(
                409, "You're already setting up a course; carry on with that one.", intake=existing
            )
        session = IntakeSession(
            lang=lang,
            backend=None,  # type: ignore[arg-type]
            model=self.model,
            learner=name or "the learner",
            limits=self.limits.model_copy(),
            background="a new course: nothing recorded yet.",
            app=True,
        )
        record = {**session.to_dict(), "email": user["email"], "usage": [], "tts": {}}
        self._save(intake_id, record)
        log.info("intake %s started by %s (%s)", intake_id, user["email"], lang)
        return self._step(user, intake_id, lambda s: s.start())

    def turn(self, user: dict[str, Any], intake_id: str, body: dict[str, Any]) -> dict[str, Any]:
        text = str(body.get("text") or "").strip()
        if not text:
            raise IntakeHTTPError(400, "say something first")
        if len(text) > MAX_TEXT:
            raise IntakeHTTPError(400, f"keep it under {MAX_TEXT} characters")

        def act(s: IntakeSession) -> Any:
            if s.done:
                raise IntakeHTTPError(409, "the conversation is over")
            return s.reply(text)

        return self._step(user, intake_id, act)

    def retry(self, user: dict[str, Any], intake_id: str) -> dict[str, Any]:
        """The opening message failed (an LLM error): ask for it again."""

        def act(s: IntakeSession) -> Any:
            if s.messages:
                raise IntakeHTTPError(409, "already started")
            return s.start()

        return self._step(user, intake_id, act)

    def propose(self, user: dict[str, Any], intake_id: str) -> dict[str, Any]:
        """Make the proposal: once the talk is over, or now (the learner pressed Finish)."""

        def act(s: IntakeSession) -> Any:
            if s.proposal is not None:
                return None
            if not s.done and s.listens_answered < s.min_listen and s._room() > 0:
                raise IntakeHTTPError(
                    409,
                    "Just a couple of quick listening questions first: they're how Corvo "
                    "finds where your lessons should start.",
                    listens=s.listens_answered,
                    min_listen=s.min_listen,
                )
            return s.propose() if s.done else s.finish()

        return self._step(user, intake_id, act)

    def reveal(self, user: dict[str, Any], intake_id: str) -> dict[str, Any]:
        """Show the pending listen/respond probe's text (logged, as in the terminal)."""
        item = self._item(user, intake_id)
        record = self._record(intake_id)
        s = self._session(record, None)
        if s.reveal() is not None:
            record = {**record, "probes": [p.model_dump() for p in s.probes]}
            self._save(intake_id, record)
        return self._view(item, record)

    def _step(self, user: dict[str, Any], intake_id: str, act: Callable) -> dict[str, Any]:
        """Run one model step on the saved session, under the intake's claim."""
        item = self._item(user, intake_id)
        if item.get("status") in (ACCEPTED, ABANDONED):
            raise IntakeHTTPError(409, f"this intake is {item['status']}")
        self._check_caps(user["email"])
        if not self.accounts.claim_intake(intake_id, BUSY_SECONDS):
            raise IntakeHTTPError(409, "still working on the last answer", busy=True)
        record = self._record(intake_id)
        backend = self.backend()
        error = None
        try:
            session = self._session(record, backend)
            turn = act(session)
            if turn is not None and getattr(turn, "probe", None) is not None:
                self._probe_audio(intake_id, record, session, turn.probe)
        except IntakeHTTPError:
            self.accounts.update_intake(intake_id, busy_until=0)
            raise
        except Exception as e:  # the model (or its API) failed: keep what we had
            log.exception("intake %s: step failed", intake_id)
            error = f"{type(e).__name__}: {e}"[:500]
            session = None
        usage = [*record.get("usage", []), *list(getattr(backend, "usage", []))]
        tts = record.get("tts", {})
        cost = usage_usd(usage, tts)
        if session is None:
            record = {**record, "usage": usage}
            self._save(intake_id, record)
            self.accounts.update_intake(intake_id, busy_until=0, cost_usd=cost, error=error)
            raise IntakeHTTPError(
                502, "Something went wrong on our side. Please try that again.", retry=True
            )
        record = {
            **session.to_dict(),
            "email": record.get("email", user["email"]),
            "usage": usage,
            "tts": tts,
            "audio": record.get("audio", []),
        }
        self._save(intake_id, record)
        status = self._status(item, record)
        self.accounts.update_intake(
            intake_id,
            busy_until=0,
            status=status,
            turns=session.turns_used,
            probes=len(session.probes),
            cost_usd=cost,
            error=None,
        )
        self.accounts.touch_active(user["email"], intake_id)
        item = {**item, "status": status, "busy_until": 0, "error": None}
        return self._view(item, record)

    def _probe_audio(
        self, intake_id: str, record: dict[str, Any], session: IntakeSession, probe: Probe
    ) -> None:
        """Speak a listen/respond probe into intakes/<id>/P<n>.mp3; if that fails, the
        page shows its text instead (logged as revealed)."""
        if probe.kind == "say_it":
            return
        try:
            if self.audio is None:
                raise RuntimeError("no probe audio here")
            maker = self.audio(session.lang)
            try:
                data = maker.mp3(probe.text)
            finally:
                tts = record.setdefault("tts", {})
                for provider, chars in maker.characters.items():
                    tts[provider] = tts.get(provider, 0) + chars
            self.store.put(audio_key(intake_id, probe.n), data)
            record.setdefault("audio", []).append(probe.n)
            probe.audio = True
        except Exception:
            log.exception("intake %s: probe audio failed; showing the text", intake_id)
            probe.revealed = True
            probe.audio = False

    def audio_clip(self, user: dict[str, Any], intake_id: str, n: int) -> bytes:
        self._item(user, intake_id)
        data = self.store.get(audio_key(intake_id, n))
        if data is None:
            raise IntakeHTTPError(404, "no such clip")
        return data

    def abandon(self, user: dict[str, Any], intake_id: str) -> dict[str, Any]:
        item = self._item(user, intake_id)
        if item.get("status") == ACCEPTED:
            raise IntakeHTTPError(409, "this intake already made a course")
        self.accounts.update_intake(intake_id, status=ABANDONED, busy_until=0)
        self.accounts.end_intake(user["email"], intake_id)
        log.info("intake %s abandoned by %s", intake_id, user["email"])
        return {"abandoned": intake_id}

    # -- Start: the course -------------------------------------------------------------

    def course_template(self, name: str, lang: str, title: str) -> str:
        """A new course.toml: a private feed under feeds/ (served at <site>/feeds/...),
        on the schedule, paced by the learner's Listened marks."""
        from ..courses import course_toml
        from .setup import set_keys

        prefix = "feeds/" + secrets.token_urlsafe(16)
        text = course_toml(lang, title, prefix)
        feed: dict[str, Any] = {}
        if self.feed_bucket:
            feed["bucket"] = self.feed_bucket
        if self.region:
            feed["region"] = self.region
        if self.public_url:
            feed["base_url"] = f"{self.public_url.rstrip('/')}/{prefix}"
        if feed:
            text = set_keys(text, "feed", feed)
        text = set_keys(text, "schedule", {"enabled": True})
        return text

    def accept(self, user: dict[str, Any], intake_id: str, body: dict[str, Any]) -> dict[str, Any]:
        from ..config import COURSE_FILE
        from .setup import apply_setup, plan_setup

        item = self._item(user, intake_id)
        if item.get("status") == ACCEPTED:
            return {"course": item["course"], "already": True}
        if item.get("status") == ABANDONED:
            raise IntakeHTTPError(409, "this intake was dropped; start a new one")
        self._check_course_limit(user)
        if not self.accounts.claim_intake(intake_id, BUSY_SECONDS):
            raise IntakeHTTPError(409, "still working on it", busy=True)
        try:
            record = self._record(intake_id)
            session = self._session(record, None)
            if session.proposal is None:
                raise IntakeHTTPError(409, "there's no proposal yet")
            edited = body.get("proposal")
            if edited is not None and edited != session.proposal.model_dump():
                try:
                    session.edit(edited)
                except ValidationError as e:
                    raise IntakeHTTPError(400, f"that setup isn't valid: {e}") from None
            lang = session.lang
            name = new_course_name(user["email"], lang, self.taken)
            title = f"Corvo: {get_language(lang).name}"
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.now()))
            plan = plan_setup(
                self.shared,
                name,
                lang,
                session.proposal,
                stamp=stamp,
                template=self.course_template(name, lang, title),
            )
            record = {
                **session.to_dict(),
                "email": user["email"],
                "intake_id": intake_id,
                "usage": record.get("usage", []),
                "tts": record.get("tts", {}),
                "audio": record.get("audio", []),
            }
            # course.toml first: every Lambda finds the course by it (aws_lambda.course_cfg).
            self.store.put(f"courses/{name}/{COURSE_FILE}", plan.new_text.encode("utf-8"))
            applied = apply_setup(self.shared, plan, record, record["tts"])
            self.accounts.set_owner(name, user["email"], source="app")
            self.accounts.add_course(user["email"], name)
            record = {**record, "course": name, "transcript": applied.log_key}
            self._save(intake_id, record)
        except BaseException:
            self.accounts.update_intake(intake_id, busy_until=0)
            raise
        self.accounts.update_intake(
            intake_id,
            busy_until=0,
            status=ACCEPTED,
            course=name,
            cost_usd=usage_usd(record["usage"], record["tts"]),
        )
        self.accounts.end_intake(user["email"], intake_id)
        try:
            self.queue_run(name, "intake")
        except Exception:
            log.exception("%s: queueing the first lesson failed", name)
        log.info("intake %s made course %s for %s", intake_id, name, user["email"])
        from ..config import course_config
        from ..listened import feed_url

        cfg = course_config(self.shared, name)
        return {"course": name, "title": cfg.feed.title, "feed": feed_url(cfg)}
