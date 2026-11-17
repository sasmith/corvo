"""Accounts, invites, sign-in tokens, sessions and abuse counters, in one DynamoDB table.

Every item has a string partition key `pk` and sort key `sk`; items that expire carry
`ttl` (epoch seconds), which DynamoDB's TTL deletes some time after it passes (reads
check expiry themselves, since TTL deletion can lag by hours).

    pk                         sk        what
    USER#<email>               USER      an account: courses, invite, cap_usd, sessions_after,
                                         intake (its active in-app intake)
    COURSE#<name>              COURSE    the course's owner (an account email); source "app"
                                         for a course the in-app intake made
    INTAKE#<id>                INTAKE    an in-app intake: who, status, cost (intake/web.py)
    INVITE#<id>                INVITE    an invite: uses, used, expires, email, note, revoked
    LINK#<sha256(token)>       LINK      a pending sign-in by link (single use, 15 minutes)
    CODE#<email>               CODE      the same sign-in's 6-digit code (latest one only)
    SESSION#<sha256(token)>    SESSION   a signed-in browser or app (30 days, rolling)
    RATE#<scope>#<key>#<slot>  RATE      a counter for rate limits (expires with its slot)
    SUPPRESS#<email>           SUPPRESS  an address that bounced or complained (SES events)
    FEEDBACK#<id>              FEEDBACK  a learner's in-app feedback and its decisions
                                         (feedback.py; never deleted)
    FBSTAT#<setting key>       FBSTAT    how often feedback auto-applied that setting
    OUTBOX#<feedback id>-<n>   OUTBOX    an approved content/bug/feature proposal, for a
                                         Kanban card (`corvo feedback outbox --json`)
    REACTION#<course>          <email>#<lesson>#<target>
                                         a learner's latest 👍/👎 on a lesson or a part of
                                         it (reactions.py)

A USER item's `lesson_prompt` (true) turns on the end-of-lesson "How was this one?".

Secrets (link tokens, session tokens, invite codes) are stored only as SHA-256 hashes;
codes as a hash salted with their sign-in's random id. Comparisons use
hmac.compare_digest.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

LOGIN_SECONDS = 15 * 60
SESSION_SECONDS = 30 * 24 * 3600
SESSION_TOUCH_SECONDS = 24 * 3600  # a session's expiry moves forward at most once a day
CODE_ATTEMPTS = 5  # wrong guesses before a code is spent
CODE_DIGITS = 6
# A USER item's hidden courses ("hidden" is a DynamoDB reserved word).
HIDDEN = "hidden_courses"


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def code_hash(login: str, code: str) -> str:
    return sha256(f"{login}:{code}")


def same(a: str, b: str) -> bool:
    """Constant-time string comparison."""
    return hmac.compare_digest(a.encode(), b.encode())


def normalize_email(email: str) -> str:
    email = (email or "").strip().lower()
    local, _, domain = email.partition("@")
    if (
        not local
        or "." not in domain
        or len(email) > 254
        or any(c.isspace() or c in "/\\<>\"'(),;:[]" for c in email)
        or email.count("@") != 1
        or domain.startswith(".")
        or domain.endswith(".")
    ):
        raise ValueError(f"not an email address: {email!r}")
    return email


def invite_id(code: str) -> str:
    """An invite's public id: the first 16 hex digits of its code's hash."""
    return sha256(code)[:16]


def _plain(value: Any) -> Any:
    """DynamoDB's Decimals as ints/floats, recursively."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list | set):
        return [_plain(v) for v in value]
    return value


def _dyn(value: Any) -> Any:
    """floats as Decimals for DynamoDB."""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _dyn(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_dyn(v) for v in value]
    return value


@dataclass
class Login:
    """What /auth/start made: the link token and code to email (never stored as is)."""

    token: str
    code: str
    expires: int


@dataclass
class Consumed:
    """A sign-in that was just used up: who, from which invite, and where to go next."""

    email: str
    invite: str | None
    next: str


class Accounts:
    """The table. `table` is a boto3 DynamoDB Table resource (moto in tests)."""

    def __init__(self, table: Any, now: Callable[[], float] = time.time) -> None:
        self.table = table
        self.now = now

    @classmethod
    def connect(cls, name: str, region: str | None = None) -> Accounts:
        import boto3

        return cls(boto3.resource("dynamodb", region_name=region).Table(name))

    def _clock(self) -> int:
        return int(self.now())

    def _get(self, pk: str, sk: str) -> dict[str, Any] | None:
        item = self.table.get_item(Key={"pk": pk, "sk": sk}, ConsistentRead=True).get("Item")
        return _plain(item) if item else None

    def _scan(self, prefix: str) -> list[dict[str, Any]]:
        from boto3.dynamodb.conditions import Attr

        items, kwargs = [], {"FilterExpression": Attr("pk").begins_with(prefix)}
        while True:
            page = self.table.scan(**kwargs)
            items += [_plain(i) for i in page.get("Items", [])]
            if "LastEvaluatedKey" not in page:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    @staticmethod
    def _failed(e: Exception) -> bool:
        code = getattr(e, "response", {}).get("Error", {}).get("Code")
        return code == "ConditionalCheckFailedException"

    # -- accounts --------------------------------------------------------------------

    def user(self, email: str) -> dict[str, Any] | None:
        try:
            return self._get(f"USER#{normalize_email(email)}", "USER")
        except ValueError:
            return None

    def users(self) -> list[dict[str, Any]]:
        return sorted(self._scan("USER#"), key=lambda u: u["email"])

    def put_user(
        self,
        email: str,
        courses: list[str] | None = None,
        *,
        invite: str | None = None,
        can_create: bool = False,
        admin: bool = False,
        only_new: bool = False,
    ) -> dict[str, Any] | None:
        """Make (or with only_new=False, replace) an account. None: it existed (only_new)."""
        email = normalize_email(email)
        old = self.user(email) or {}
        item = {
            **old,
            "pk": f"USER#{email}",
            "sk": "USER",
            "email": email,
            "courses": sorted(set(courses if courses is not None else old.get("courses", []))),
            "created": old.get("created", self._clock()),
            "can_create": bool(can_create or old.get("can_create")),
        }
        if invite:
            item["invite"] = invite
        if admin:
            item["admin"] = True
        kwargs = {"ConditionExpression": "attribute_not_exists(pk)"} if only_new else {}
        try:
            self.table.put_item(Item=_dyn(item), **kwargs)
        except Exception as e:
            if only_new and self._failed(e):
                return None
            raise
        return item

    def set_user_field(self, email: str, name: str, value: Any) -> None:
        key = {"pk": f"USER#{normalize_email(email)}", "sk": "USER"}
        if value is None:
            self.table.update_item(Key=key, UpdateExpression=f"REMOVE {name}")
        else:
            self.table.update_item(
                Key=key,
                UpdateExpression=f"SET {name} = :v",
                ConditionExpression="attribute_exists(pk)",
                ExpressionAttributeValues={":v": _dyn(value)},
            )

    def delete_user(self, email: str) -> None:
        email = normalize_email(email)
        self.table.delete_item(Key={"pk": f"USER#{email}", "sk": "USER"})
        self.revoke_sessions(email)

    # -- course owners ------------------------------------------------------------------

    def set_owner(self, course: str, email: str, source: str | None = None) -> None:
        """Record who owns a course. source="app": made by the in-app intake (its
        course.toml is in storage, not bundled in the image)."""
        item: dict[str, Any] = {
            "pk": f"COURSE#{course}",
            "sk": "COURSE",
            "course": course,
            "owner": normalize_email(email),
        }
        if source:
            item["source"] = source
            item["created"] = self._clock()
        self.table.put_item(Item=item)

    def owners(self) -> dict[str, str]:
        return {i["course"]: i["owner"] for i in self._scan("COURSE#")}

    def course_items(self) -> list[dict[str, Any]]:
        return sorted(self._scan("COURSE#"), key=lambda i: i["course"])

    def app_courses(self) -> list[str]:
        """Courses made in the app (their course.toml is in storage)."""
        return [i["course"] for i in self.course_items() if i.get("source") == "app"]

    def owned(self, email: str) -> list[str]:
        email = normalize_email(email)
        return sorted(c for c, owner in self.owners().items() if owner == email)

    def delete_course(self, course: str) -> None:
        """Forget a course: its owner item, and it in every account's list."""
        self.table.delete_item(Key={"pk": f"COURSE#{course}", "sk": "COURSE"})
        for u in self.users():
            if course in u.get("courses", []):
                self.set_user_field(u["email"], "courses", [c for c in u["courses"] if c != course])
            if course in u.get(HIDDEN, []):
                self.set_user_field(u["email"], HIDDEN, [c for c in u[HIDDEN] if c != course])

    # -- hidden courses (an account's own list; GET /me shows them apart) ------------------

    def set_hidden(self, email: str, course: str, hidden: bool) -> list[str]:
        """Hide a course from the account's list, or show it again. Returns the
        account's hidden courses (only ones it can open)."""
        user = self.user(email)
        if user is None:
            raise ValueError(f"no account {email}")
        if course not in user.get("courses", []):
            raise ValueError(f"{email} can't open {course}")
        now = set(user.get(HIDDEN, [])) & set(user["courses"])
        now = now | {course} if hidden else now - {course}
        self.set_user_field(email, HIDDEN, sorted(now) or None)
        return sorted(now)

    def unwatched(self) -> set[str]:
        """Courses that some account has in its list and every such account has hidden:
        nobody is doing them, so the schedule makes no new lessons for them."""
        listed: set[str] = set()
        shown: set[str] = set()
        for u in self.users():
            courses = set(u.get("courses", []))
            listed |= courses
            shown |= courses - set(u.get(HIDDEN, []))
        return listed - shown

    def add_course(self, email: str, course: str) -> None:
        """Let an account open `course` (its list of courses)."""
        user = self.user(email)
        if user is None:
            raise ValueError(f"no account {email}")
        courses = sorted(set(user.get("courses", [])) | {course})
        self.set_user_field(email, "courses", courses)

    # -- in-app intakes (intake/web.py) --------------------------------------------------
    #
    # INTAKE#<id> / INTAKE: email, lang, learner, status, created, updated, turns,
    # probes, cost_usd, course, busy_until, error. An account's `intake` (and
    # `intake_at`) names its active one: at most one at a time.

    def start_intake(
        self, email: str, intake_id: str, fields: dict[str, Any], stale_after: int
    ) -> str | None:
        """Make an intake the account's active one. None if done; else the id of the
        active one already there (one touched in the last `stale_after` seconds)."""
        email = normalize_email(email)
        now = self._clock()
        try:
            self.table.update_item(
                Key={"pk": f"USER#{email}", "sk": "USER"},
                UpdateExpression="SET intake = :id, intake_at = :now",
                ConditionExpression="attribute_exists(pk) AND (attribute_not_exists(intake) "
                "OR intake_at < :stale)",
                ExpressionAttributeValues={
                    ":id": intake_id,
                    ":now": now,
                    ":stale": now - stale_after,
                },
            )
        except Exception as e:
            if not self._failed(e):
                raise
            user = self.user(email) or {}
            return user.get("intake") or "?"
        self.table.put_item(
            Item=_dyn(
                {
                    "pk": f"INTAKE#{intake_id}",
                    "sk": "INTAKE",
                    "id": intake_id,
                    "email": email,
                    "created": now,
                    "updated": now,
                    "status": "chatting",
                    "turns": 0,
                    "probes": 0,
                    "cost_usd": 0.0,
                    "busy_until": 0,
                    **fields,
                }
            )
        )
        return None

    def active_intake(self, email: str) -> str | None:
        user = self.user(email) or {}
        return user.get("intake")

    def touch_active(self, email: str, intake_id: str) -> None:
        try:
            self.table.update_item(
                Key={"pk": f"USER#{normalize_email(email)}", "sk": "USER"},
                UpdateExpression="SET intake_at = :now",
                ConditionExpression="intake = :id",
                ExpressionAttributeValues={":now": self._clock(), ":id": intake_id},
            )
        except Exception as e:
            if not self._failed(e):
                raise

    def end_intake(self, email: str, intake_id: str) -> None:
        """The account has no active intake (if `intake_id` was it)."""
        try:
            self.table.update_item(
                Key={"pk": f"USER#{normalize_email(email)}", "sk": "USER"},
                UpdateExpression="REMOVE intake, intake_at",
                ConditionExpression="intake = :id",
                ExpressionAttributeValues={":id": intake_id},
            )
        except Exception as e:
            if not self._failed(e):
                raise

    def intake(self, intake_id: str) -> dict[str, Any] | None:
        return self._get(f"INTAKE#{intake_id}", "INTAKE")

    def intakes(self, email: str | None = None) -> list[dict[str, Any]]:
        found = [i for i in self._scan("INTAKE#") if email is None or i["email"] == email]
        return sorted(found, key=lambda i: i["created"], reverse=True)

    def claim_intake(self, intake_id: str, seconds: int) -> bool:
        """Mark the intake busy for up to `seconds` (one request at a time works on it).
        False if another request has it."""
        now = self._clock()
        try:
            self.table.update_item(
                Key={"pk": f"INTAKE#{intake_id}", "sk": "INTAKE"},
                UpdateExpression="SET busy_until = :until",
                ConditionExpression="attribute_exists(pk) AND busy_until < :now",
                ExpressionAttributeValues={":until": now + seconds, ":now": now},
            )
        except Exception as e:
            if self._failed(e):
                return False
            raise
        return True

    def update_intake(self, intake_id: str, **fields: Any) -> None:
        """Set fields (and `updated`); busy_until=0 releases the claim."""
        fields = {**fields, "updated": self._clock()}
        names = {f"#{k}": k for k in fields}
        values = {f":{k}": _dyn(v) for k, v in fields.items()}
        self.table.update_item(
            Key={"pk": f"INTAKE#{intake_id}", "sk": "INTAKE"},
            UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in fields),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )

    def delete_intake(self, intake_id: str) -> None:
        self.table.delete_item(Key={"pk": f"INTAKE#{intake_id}", "sk": "INTAKE"})

    def intake_spend(self, month: str) -> dict[str, float]:
        """What intakes started in `month` (YYYY-MM, UTC) and not turned into a course
        have cost, per account. An accepted intake's cost is in its course's cost log.
        Language requests (langreq.py) count here too: their cost is in no course's log."""
        from datetime import UTC, datetime

        out: dict[str, float] = {}
        for i in self._scan("INTAKE#"):
            if i.get("status") == "accepted":
                continue
            if datetime.fromtimestamp(i["created"], UTC).strftime("%Y-%m") != month:
                continue
            out[i["email"]] = out.get(i["email"], 0.0) + float(i.get("cost_usd") or 0)
        for r in self._scan("LANGREQ#"):
            if datetime.fromtimestamp(r["created"], UTC).strftime("%Y-%m") != month:
                continue
            out[r["email"]] = out.get(r["email"], 0.0) + float(r.get("cost_usd") or 0)
        return out

    # -- language requests (langreq.py) ------------------------------------------------
    #
    # LANGREQ#<id> / LANGREQ: who asked for which language and dialect, its tier, the
    # build's status and stage, what it cost, and the feedback item it became for Alex.

    def put_langreq(self, item: dict[str, Any]) -> None:
        self.table.put_item(
            Item=_dyn({**item, "pk": f"LANGREQ#{item['id']}", "sk": "LANGREQ"}),
            ConditionExpression="attribute_not_exists(pk)",
        )

    def langreq(self, request_id: str) -> dict[str, Any] | None:
        return self._get(f"LANGREQ#{request_id}", "LANGREQ")

    def langreqs(self, email: str | None = None) -> list[dict[str, Any]]:
        """Language requests (one account's, or all), newest first."""
        found = [r for r in self._scan("LANGREQ#") if email is None or r["email"] == email]
        return sorted(found, key=lambda r: r["created"], reverse=True)

    def update_langreq(
        self, request_id: str, *, expect_busy_before: int | None = None, **fields: Any
    ) -> bool:
        """Set fields (and `updated`). `expect_busy_before`: only if the build isn't
        claimed (busy_until earlier than this); False if it is."""
        fields = {**fields, "updated": self._clock()}
        names = {f"#{k}": k for k in fields}
        values = {f":{k}": _dyn(v) for k, v in fields.items()}
        cond = "attribute_exists(pk)"
        if expect_busy_before is not None:
            cond += " AND (attribute_not_exists(#busy) OR #busy < :before)"
            names["#busy"] = "busy_until"
            values[":before"] = expect_busy_before
        try:
            self.table.update_item(
                Key={"pk": f"LANGREQ#{request_id}", "sk": "LANGREQ"},
                UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in fields),
                ConditionExpression=cond,
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
        except Exception as e:
            if self._failed(e):
                return False
            raise
        return True

    def delete_langreq(self, request_id: str) -> None:
        self.table.delete_item(Key={"pk": f"LANGREQ#{request_id}", "sk": "LANGREQ"})

    # -- invites -------------------------------------------------------------------------

    def create_invite(
        self,
        *,
        email: str | None = None,
        uses: int = 1,
        expires_in: int = 14 * 24 * 3600,
        note: str = "",
        by: str = "",
    ) -> tuple[str, dict[str, Any]]:
        """(the secret code for /join/<code>, the stored invite)."""
        if uses < 1:
            raise ValueError("an invite needs at least one use")
        code = secrets.token_urlsafe(16)
        now = self._clock()
        item = {
            "pk": f"INVITE#{invite_id(code)}",
            "sk": "INVITE",
            "id": invite_id(code),
            "code_hash": sha256(code),
            "uses": uses,
            "used": 0,
            "created": now,
            "expires": now + expires_in,
            "note": note,
            "by": by,
            "revoked": False,
            "accounts": [],
            "pending": [],
        }
        if email:
            item["email"] = normalize_email(email)
        self.table.put_item(Item=item)
        return code, item

    def invite(self, invite_id_: str) -> dict[str, Any] | None:
        return self._get(f"INVITE#{invite_id_}", "INVITE")

    def invites(self) -> list[dict[str, Any]]:
        return sorted(self._scan("INVITE#"), key=lambda i: i["created"], reverse=True)

    def invite_for_code(self, code: str) -> dict[str, Any] | None:
        """The invite a /join/<code> link names, if it's still good."""
        if not code or len(code) > 64:
            return None
        item = self.invite(invite_id(code))
        if not item or not same(item.get("code_hash", ""), sha256(code)):
            return None
        return item if invite_usable(item, self._clock()) else None

    def revoke_invite(self, invite_id_: str) -> bool:
        try:
            self.table.update_item(
                Key={"pk": f"INVITE#{invite_id_}", "sk": "INVITE"},
                UpdateExpression="SET revoked = :t",
                ConditionExpression="attribute_exists(pk)",
                ExpressionAttributeValues={":t": True},
            )
        except Exception as e:
            if self._failed(e):
                return False
            raise
        return True

    def note_pending(self, invite_id_: str, email: str, limit: int) -> bool:
        """Remember an address someone typed on the invite's page. False: the invite
        already has `limit` different addresses waiting (so one link can't be used to
        send AWS verification mail to many people)."""
        item = self.invite(invite_id_) or {}
        pending = list(item.get("pending", []))
        if email in pending:
            return True
        if len(pending) >= limit:
            return False
        self.table.update_item(
            Key={"pk": f"INVITE#{invite_id_}", "sk": "INVITE"},
            UpdateExpression="SET pending = list_append(if_not_exists(pending, :e), :p)",
            ExpressionAttributeValues={":p": [email], ":e": []},
        )
        return True

    def use_invite(self, invite_id_: str, email: str) -> bool:
        """Count one use of the invite for a new account (atomically, so a 1-use invite
        makes one account even if two sign-ins race)."""
        try:
            self.table.update_item(
                Key={"pk": f"INVITE#{invite_id_}", "sk": "INVITE"},
                UpdateExpression="SET used = used + :one, accounts = list_append(accounts, :a)",
                ConditionExpression="used < uses AND revoked = :f AND expires > :now",
                ExpressionAttributeValues={
                    ":one": 1,
                    ":a": [email],
                    ":f": False,
                    ":now": self._clock(),
                },
            )
        except Exception as e:
            if self._failed(e):
                return False
            raise
        return True

    # -- sign-in tokens --------------------------------------------------------------------

    def start_login(self, email: str, *, invite: str | None = None, next_path: str = "/") -> Login:
        """A new link token and code for `email`. A newer code replaces an older one;
        older links stay good until they expire or are used."""
        email = normalize_email(email)
        token = secrets.token_urlsafe(32)
        code = f"{secrets.randbelow(10**CODE_DIGITS):0{CODE_DIGITS}d}"
        login = secrets.token_hex(16)
        expires = self._clock() + LOGIN_SECONDS
        common = {
            "email": email,
            "login": login,
            "next": next_path,
            "expires": expires,
            "ttl": expires + 3600,
        }
        if invite:
            common["invite"] = invite
        self.table.put_item(Item={"pk": f"LINK#{sha256(token)}", "sk": "LINK", **common})
        self.table.put_item(
            Item={
                "pk": f"CODE#{email}",
                "sk": "CODE",
                **common,
                "code_hash": code_hash(login, code),
                "attempts": 0,
            }
        )
        return Login(token, code, expires)

    def consume_link(self, token: str) -> Consumed | None:
        """Use up a link (it works once). None: unknown, used, or expired."""
        if not token or len(token) > 128:
            return None
        try:
            old = self.table.delete_item(
                Key={"pk": f"LINK#{sha256(token)}", "sk": "LINK"},
                ConditionExpression="attribute_exists(pk)",
                ReturnValues="ALL_OLD",
            ).get("Attributes")
        except Exception as e:
            if self._failed(e):
                return None
            raise
        item = _plain(old or {})
        if not item or item["expires"] <= self._clock():
            return None
        self._drop_code(item["email"], item["login"])  # the code from the same email
        return Consumed(item["email"], item.get("invite"), item.get("next") or "/")

    def consume_code(self, email: str, code: str) -> Consumed | None:
        """Use up the latest code sent to `email`. None: wrong, used, expired, or out of
        attempts (each try counts, right or wrong)."""
        try:
            email = normalize_email(email)
        except ValueError:
            return None
        code = "".join(c for c in (code or "") if c.isdigit())
        key = {"pk": f"CODE#{email}", "sk": "CODE"}
        try:
            item = self.table.update_item(
                Key=key,
                UpdateExpression="SET attempts = attempts + :one",
                ConditionExpression="attribute_exists(pk) AND attempts < :max AND expires > :now",
                ExpressionAttributeValues={":one": 1, ":max": CODE_ATTEMPTS, ":now": self._clock()},
                ReturnValues="ALL_NEW",
            )["Attributes"]
        except Exception as e:
            if self._failed(e):
                return None
            raise
        item = _plain(item)
        if len(code) != CODE_DIGITS or not same(item["code_hash"], code_hash(item["login"], code)):
            return None
        try:  # single use: only one caller gets past this
            self.table.delete_item(
                Key=key,
                ConditionExpression="login = :l",
                ExpressionAttributeValues={":l": item["login"]},
            )
        except Exception as e:
            if self._failed(e):
                return None
            raise
        self._drop_links(item["login"])
        return Consumed(email, item.get("invite"), item.get("next") or "/")

    def _drop_code(self, email: str, login: str) -> None:
        try:
            self.table.delete_item(
                Key={"pk": f"CODE#{email}", "sk": "CODE"},
                ConditionExpression="login = :l",
                ExpressionAttributeValues={":l": login},
            )
        except Exception as e:
            if not self._failed(e):
                raise

    def _drop_links(self, login: str) -> None:
        from boto3.dynamodb.conditions import Attr

        page = self.table.scan(
            FilterExpression=Attr("pk").begins_with("LINK#") & Attr("login").eq(login)
        )
        for item in page.get("Items", []):
            self.table.delete_item(Key={"pk": item["pk"], "sk": item["sk"]})

    # -- sessions ----------------------------------------------------------------------------

    def create_session(self, email: str, kind: str, agent: str = "") -> str:
        """A new session; returns its token (only its hash is stored)."""
        token = secrets.token_urlsafe(32)
        now = self._clock()
        self.table.put_item(
            Item={
                "pk": f"SESSION#{sha256(token)}",
                "sk": "SESSION",
                "email": normalize_email(email),
                "kind": kind,
                "agent": agent[:200],
                "created": now,
                "seen": now,
                "expires": now + SESSION_SECONDS,
                "ttl": now + SESSION_SECONDS + 3600,
            }
        )
        return token

    def session(self, token: str) -> dict[str, Any] | None:
        """The live session for a token (its expiry moved forward: rolling), else None."""
        if not token or len(token) > 128:
            return None
        key = {"pk": f"SESSION#{sha256(token)}", "sk": "SESSION"}
        item = self._get(key["pk"], key["sk"])
        now = self._clock()
        if not item or item["expires"] <= now:
            return None
        user = self.user(item["email"])
        if not user or user.get("disabled") or item["created"] < user.get("sessions_after", 0):
            return None
        if now - item["seen"] >= SESSION_TOUCH_SECONDS:
            item["seen"], item["expires"], item["touched"] = now, now + SESSION_SECONDS, True
            self.table.update_item(
                Key=key,
                UpdateExpression="SET seen = :n, expires = :e, #t = :t",
                ExpressionAttributeNames={"#t": "ttl"},
                ExpressionAttributeValues={
                    ":n": now,
                    ":e": item["expires"],
                    ":t": item["expires"] + 3600,
                },
            )
        return {**item, "user": user}

    def end_session(self, token: str) -> None:
        if token and len(token) <= 128:
            self.table.delete_item(Key={"pk": f"SESSION#{sha256(token)}", "sk": "SESSION"})

    def revoke_sessions(self, email: str) -> None:
        """Sign `email` out everywhere: sessions made before now stop working."""
        email = normalize_email(email)
        try:
            self.table.update_item(
                Key={"pk": f"USER#{email}", "sk": "USER"},
                UpdateExpression="SET sessions_after = :n",
                ConditionExpression="attribute_exists(pk)",
                ExpressionAttributeValues={":n": self._clock()},
            )
        except Exception as e:
            if not self._failed(e):
                raise
        for item in self._scan("SESSION#"):
            if item.get("email") == email:
                self.table.delete_item(Key={"pk": item["pk"], "sk": item["sk"]})

    def sessions(self, email: str | None = None) -> list[dict[str, Any]]:
        now = self._clock()
        found = [s for s in self._scan("SESSION#") if s["expires"] > now]
        return [s for s in found if email is None or s["email"] == email]

    # -- abuse limits --------------------------------------------------------------------------

    def hit(self, scope: str, key: str, window: int) -> int:
        """Count one event for (scope, key) in the current `window`-second slot; returns
        the count so far, this one included."""
        now = self._clock()
        slot = now // window
        out = self.table.update_item(
            Key={"pk": f"RATE#{scope}#{key}#{slot}", "sk": "RATE"},
            UpdateExpression="ADD n :one SET #t = :t",
            ExpressionAttributeNames={"#t": "ttl"},
            ExpressionAttributeValues={":one": 1, ":t": (slot + 1) * window + 3600},
            ReturnValues="UPDATED_NEW",
        )
        return int(out["Attributes"]["n"])

    def count(self, scope: str, key: str, window: int) -> int:
        slot = self._clock() // window
        item = self._get(f"RATE#{scope}#{key}#{slot}", "RATE")
        return int(item["n"]) if item else 0

    def suppress(self, email: str, reason: str) -> None:
        email = normalize_email(email)
        self.table.put_item(
            Item={
                "pk": f"SUPPRESS#{email}",
                "sk": "SUPPRESS",
                "email": email,
                "reason": reason[:500],
                "at": self._clock(),
            }
        )

    def suppressed(self, email: str) -> dict[str, Any] | None:
        return self._get(f"SUPPRESS#{email}", "SUPPRESS")

    def unsuppress(self, email: str) -> None:
        self.table.delete_item(Key={"pk": f"SUPPRESS#{normalize_email(email)}", "sk": "SUPPRESS"})

    # -- feedback (feedback.py) -------------------------------------------------------------
    #
    # FEEDBACK#<id> / FEEDBACK: one learner's message and everything decided about it.
    # Never deleted (no method here deletes one). FBSTAT#<key> / FBSTAT: how often
    # feedback auto-applied a setting key. OUTBOX#<id> / OUTBOX: an approved content,
    # bug or feature proposal waiting to become a Kanban card (Alex's Mac polls them).

    def put_feedback(self, item: dict[str, Any]) -> None:
        self.table.put_item(
            Item=_dyn({**item, "pk": f"FEEDBACK#{item['id']}", "sk": "FEEDBACK"}),
            ConditionExpression="attribute_not_exists(pk)",
        )

    def feedback(self, feedback_id: str) -> dict[str, Any] | None:
        return self._get(f"FEEDBACK#{feedback_id}", "FEEDBACK")

    def feedback_items(self) -> list[dict[str, Any]]:
        """Every feedback item, newest first."""
        return sorted(self._scan("FEEDBACK#"), key=lambda i: i["created"], reverse=True)

    def update_feedback(
        self,
        feedback_id: str,
        *,
        expect: dict[str, Any] | None = None,
        missing: tuple[str, ...] = (),
        **fields: Any,
    ) -> bool:
        """Set fields (None: remove) on an item that exists. `expect`: {field: value} it
        must have now, `missing`: fields it mustn't have (False if not: someone else
        changed it)."""
        sets = {k: v for k, v in fields.items() if v is not None}
        drops = [k for k, v in fields.items() if v is None]
        names = {f"#{k}": k for k in fields}
        values = {f":{k}": _dyn(v) for k, v in sets.items()}
        cond = ["attribute_exists(pk)"]
        for k, v in (expect or {}).items():
            names[f"#e_{k}"] = k
            values[f":e_{k}"] = _dyn(v)
            cond.append(f"#e_{k} = :e_{k}")
        for k in missing:
            names[f"#m_{k}"] = k
            cond.append(f"attribute_not_exists(#m_{k})")
        expr = ""
        if sets:
            expr += "SET " + ", ".join(f"#{k} = :{k}" for k in sets)
        if drops:
            expr += " REMOVE " + ", ".join(f"#{k}" for k in drops)
        kwargs: dict[str, Any] = {"ExpressionAttributeValues": values} if values else {}
        try:
            self.table.update_item(
                Key={"pk": f"FEEDBACK#{feedback_id}", "sk": "FEEDBACK"},
                UpdateExpression=expr.strip(),
                ConditionExpression=" AND ".join(cond),
                ExpressionAttributeNames=names,
                **kwargs,
            )
        except Exception as e:
            if self._failed(e):
                return False
            raise
        return True

    def count_applied(self, key: str, email: str, course: str, direction: str, n: int = 1) -> None:
        """One auto-apply (n=1) or undo (n=-1) of a setting key, for `corvo feedback stats`."""
        field = "applied" if n > 0 else "undone"
        expr = f"ADD {field} :one, learners :e, courses :c"
        values: dict[str, Any] = {":one": 1, ":e": {email or "?"}, ":c": {course or "?"}}
        if direction and n > 0:
            expr += ", #d :one"
        self.table.update_item(
            Key={"pk": f"FBSTAT#{key}", "sk": "FBSTAT"},
            UpdateExpression=expr + " SET #k = :k",
            ExpressionAttributeNames={
                "#k": "key",
                **({"#d": direction} if direction and n > 0 else {}),
            },
            ExpressionAttributeValues={**values, ":k": key},
        )

    def feedback_stats(self) -> list[dict[str, Any]]:
        return sorted(self._scan("FBSTAT#"), key=lambda i: -int(i.get("applied", 0)))

    def put_outbox(self, entry: dict[str, Any]) -> bool:
        """Queue an approved proposal (once: False if it's already there)."""
        try:
            self.table.put_item(
                Item=_dyn({**entry, "pk": f"OUTBOX#{entry['id']}", "sk": "OUTBOX"}),
                ConditionExpression="attribute_not_exists(pk)",
            )
        except Exception as e:
            if self._failed(e):
                return False
            raise
        return True

    def outbox(self) -> list[dict[str, Any]]:
        return sorted(self._scan("OUTBOX#"), key=lambda i: i["created"])

    def update_outbox(self, entry_id: str, **fields: Any) -> bool:
        try:
            self.table.update_item(
                Key={"pk": f"OUTBOX#{entry_id}", "sk": "OUTBOX"},
                UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in fields),
                ConditionExpression="attribute_exists(pk)",
                ExpressionAttributeNames={f"#{k}": k for k in fields},
                ExpressionAttributeValues={f":{k}": _dyn(v) for k, v in fields.items()},
            )
        except Exception as e:
            if self._failed(e):
                return False
            raise
        return True

    def outbox_entry(self, entry_id: str) -> dict[str, Any] | None:
        return self._get(f"OUTBOX#{entry_id}", "OUTBOX")

    def ack_outbox(self, entry_id: str, card: str, at: int) -> str:
        """Mark a queued entry as carded with `card`, exactly once: "acked"; "already"
        if it already names this card (a retried ack); "conflict" if it names another
        card; "missing" if there's no such entry."""
        try:
            self.table.update_item(
                Key={"pk": f"OUTBOX#{entry_id}", "sk": "OUTBOX"},
                UpdateExpression="SET #s = :carded, #c = :card, carded_at = :at",
                ConditionExpression="attribute_exists(pk) AND #s = :queued",
                ExpressionAttributeNames={"#s": "status", "#c": "card"},
                ExpressionAttributeValues={
                    ":carded": "carded",
                    ":card": card,
                    ":at": at,
                    ":queued": "queued",
                },
            )
        except Exception as e:
            if not self._failed(e):
                raise
            entry = self.outbox_entry(entry_id)
            if entry is None:
                return "missing"
            return "already" if entry.get("card") == card else "conflict"
        return "acked"

    # -- reactions (reactions.py) ------------------------------------------------------------
    #
    # REACTION#<course> / <email>#<lesson>#<target>: one learner's latest 👍/👎 on a lesson
    # or a part of it (value None: cleared), with its history. A course's reactions are one
    # Query; one learner's, a Query on the sort key's prefix.

    @staticmethod
    def _reaction_key(course: str, email: str, lesson: str, target: str) -> dict[str, str]:
        return {"pk": f"REACTION#{course}", "sk": f"{email}#{lesson}#{target}"}

    def put_reaction(self, item: dict[str, Any]) -> None:
        key = self._reaction_key(item["course"], item["email"], item["lesson"], item["target"])
        self.table.put_item(Item=_dyn({**{k: v for k, v in item.items() if v is not None}, **key}))

    def reaction(self, course: str, email: str, lesson: str, target: str) -> dict[str, Any] | None:
        key = self._reaction_key(course, email, lesson, target)
        return self._get(key["pk"], key["sk"])

    def reactions(
        self, course: str | None = None, email: str | None = None
    ) -> list[dict[str, Any]]:
        """A course's reactions (one learner's with `email`), or every course's."""
        from boto3.dynamodb.conditions import Key

        if course is None:
            return self._scan("REACTION#")
        cond = Key("pk").eq(f"REACTION#{course}")
        if email is not None:
            cond = cond & Key("sk").begins_with(f"{email}#")
        items, kwargs = [], {"KeyConditionExpression": cond, "ConsistentRead": True}
        while True:
            page = self.table.query(**kwargs)
            items += [_plain(i) for i in page.get("Items", [])]
            if "LastEvaluatedKey" not in page:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def invite_usable(item: dict[str, Any], now: int) -> bool:
    return not item.get("revoked") and item["used"] < item["uses"] and item["expires"] > now


def invite_state(item: dict[str, Any], now: int) -> str:
    if item.get("revoked"):
        return "revoked"
    if item["used"] >= item["uses"]:
        return "used"
    if item["expires"] <= now:
        return "expired"
    return "open"


def table_definition(name: str) -> dict[str, Any]:
    """create_table arguments for tests (the stack makes the real one)."""
    return {
        "TableName": name,
        "KeySchema": [
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        "BillingMode": "PAY_PER_REQUEST",
    }
