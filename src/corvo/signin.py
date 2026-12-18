"""Email sign-in for the lesson page: one email with a link and a 6-digit code.

    POST /auth/start  {email, invite?, turnstile?, next?}
         → if the address may sign in (an account, or a good invite for it), one email
           with a link (for whichever browser opens it) and a code (for the home-screen
           app, whose storage is separate from Safari's). The reply doesn't say whether
           the address has an account.
    POST /auth/link   {t}            the link's token → a session cookie
    POST /auth/verify {email, code}  → a session cookie, and a bearer token for the app
    POST /auth/signout

The page at GET /auth/link?t=… posts the token back itself, so a mail scanner that
fetches links doesn't use up the sign-in.

Sessions last 30 days from last use (accounts.py). The cookie is `__Host-corvo`
(HttpOnly, Secure, SameSite=Lax, Path=/), holding the session token and an HMAC of it
under the stack's session key; the bearer token is the same with a `cv1.` prefix.

Abuse limits: at most 5 sign-in emails per address and 20 per IP an hour, a daily cap
on all sign-in mail (our own abuse cap, far under SES's quota), Cloudflare Turnstile on
the form (when its keys are in the secret), no mail to addresses that bounced or
complained, and the same reply whether or not an address has an account.

SES has production access (granted 2026-11, docs/DOMAIN.md), so sign-in mail goes to any
address. The sandbox path stays in case access is ever taken away; it keys off
`ProductionAccessEnabled` (sesv2 GetAccount). In the sandbox, mail reaches only verified
addresses, so an invitee's address is made an SES identity (AWS emails them a link to
click), and until it's verified the page asks them to click it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .accounts import Accounts, Consumed, normalize_email
from .config import AccountsConfig

log = logging.getLogger("corvo")

COOKIE = "__Host-corvo"
BEARER_PREFIX = "cv1."
HOUR = 3600
DAY = 24 * HOUR
TURNSTILE_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"

SENT = "If that address can sign in, we've emailed it a sign-in link and code."
SANDBOX_HINT = (
    "First time? Look for an email from Amazon Web Services and click its link, "
    "then ask for the sign-in email again."
)
VERIFY_FIRST = (
    "One more step first: check your inbox for an email from Amazon Web Services "
    "(no-reply-aws@amazon.com) and click the link in it. Then come back here and press "
    "Send again."
)


# -- redirects -------------------------------------------------------------------------

_SAFE_PATH = re.compile(r"^/(?:[A-Za-z0-9_\-]+(?:/[A-Za-z0-9_\-]+)*/?)?$")


def safe_next(value: Any) -> str:
    """A same-site path to go to after sign-in: "/" unless `value` is a plain absolute
    path on this site (no scheme, host, "//", backslashes, dots, query or fragment)."""
    if not isinstance(value, str) or len(value) > 200:
        return "/"
    return value if _SAFE_PATH.match(value) and not value.startswith("//") else "/"


# -- cookies and bearer tokens -------------------------------------------------------------


def _sig(key: str, token: str) -> str:
    return hmac.new(key.encode(), token.encode(), hashlib.sha256).hexdigest()[:32]


def sign(key: str, token: str) -> str:
    return f"{token}.{_sig(key, token)}"


def unsign(key: str, value: str) -> str | None:
    """The session token in a signed value, if the signature is good."""
    token, dot, sig = (value or "").rpartition(".")
    if not dot or not token or not key:
        return None
    return token if hmac.compare_digest(sig.encode(), _sig(key, token).encode()) else None


def bearer(key: str, token: str) -> str:
    return BEARER_PREFIX + sign(key, token)


def from_bearer(key: str, value: str) -> str | None:
    if not value.startswith(BEARER_PREFIX):
        return None
    return unsign(key, value[len(BEARER_PREFIX) :])


def from_cookie(key: str, header: str | None) -> str | None:
    for part in (header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE:
            return unsign(key, value)
    return None


def set_cookie(key: str, token: str, max_age: int = 30 * DAY) -> str:
    return f"{COOKIE}={sign(key, token)}; Max-Age={max_age}; Path=/; Secure; HttpOnly; SameSite=Lax"


def clear_cookie() -> str:
    return f"{COOKIE}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Lax"


# -- mail --------------------------------------------------------------------------------


@dataclass
class Mailer:
    """SES (v2) for sign-in mail, and the checks used only if SES is in the sandbox."""

    sender: str
    site: str  # https://heycorvo.com
    configuration_set: str | None = None
    client: Any = None
    region: str | None = None
    _production: tuple[float, bool] | None = field(default=None, repr=False)
    _verified: dict[str, float] = field(default_factory=dict, repr=False)

    def ses(self) -> Any:
        if self.client is None:
            import boto3

            self.client = boto3.client("sesv2", region_name=self.region)
        return self.client

    def production(self) -> bool:
        """Whether SES may send to any address (cached ten minutes)."""
        if self._production and time.monotonic() - self._production[0] < 600:
            return self._production[1]
        try:
            value = bool(self.ses().get_account().get("ProductionAccessEnabled"))
        except Exception:
            log.exception("sesv2 GetAccount failed; assuming the sandbox")
            value = False
        self._production = (time.monotonic(), value)
        return value

    def identity_status(self, email: str) -> str:
        """ "verified", "pending", "failed" or "missing": the address as an SES identity."""
        if email in self._verified:
            return "verified"
        try:
            got = self.ses().get_email_identity(EmailIdentity=email)
        except Exception as e:
            if getattr(e, "response", {}).get("Error", {}).get("Code") == "NotFoundException":
                return "missing"
            raise
        if got.get("VerifiedForSendingStatus"):
            self._verified[email] = time.monotonic()
            return "verified"
        return "failed" if got.get("VerificationStatus") == "FAILED" else "pending"

    def can_send(self, email: str) -> bool:
        return self.production() or self.identity_status(email) == "verified"

    def request_verification(self, email: str) -> str:
        """Ask SES to email `email` its verification link (sandbox only). Returns the status
        before: an expired (failed) request is made again."""
        status = self.identity_status(email)
        if status == "failed":
            self.ses().delete_email_identity(EmailIdentity=email)
            status = "missing"
        if status == "missing":
            self.ses().create_email_identity(EmailIdentity=email)
        return status

    def send_sign_in(self, email: str, link: str, code: str) -> str:
        subject, text, html = sign_in_message(self.site, link, code)
        kwargs: dict[str, Any] = {
            "FromEmailAddress": f"Corvo <{self.sender}>",
            "Destination": {"ToAddresses": [email]},
            "Content": {
                "Simple": {
                    "Subject": {"Data": subject, "Charset": "UTF-8"},
                    "Body": {
                        "Text": {"Data": text, "Charset": "UTF-8"},
                        "Html": {"Data": html, "Charset": "UTF-8"},
                    },
                }
            },
        }
        if self.configuration_set:
            kwargs["ConfigurationSetName"] = self.configuration_set
        return self.ses().send_email(**kwargs).get("MessageId", "")

    def send_plain(self, to: str, subject: str, text: str) -> None:
        kwargs: dict[str, Any] = {
            "FromEmailAddress": f"Corvo <{self.sender}>",
            "Destination": {"ToAddresses": [to]},
            "Content": {
                "Simple": {
                    "Subject": {"Data": subject, "Charset": "UTF-8"},
                    "Body": {"Text": {"Data": text, "Charset": "UTF-8"}},
                }
            },
        }
        if self.configuration_set:
            kwargs["ConfigurationSetName"] = self.configuration_set
        self.ses().send_email(**kwargs)

    def send_feedback(
        self, to: str, subject: str, text: str, html: str, reply_to: str | None = None
    ) -> str:
        """A feedback item to Alex (feedback.render_email), from `sender`; Reply goes to
        the learner."""
        kwargs: dict[str, Any] = {
            "FromEmailAddress": f"Corvo feedback <{self.sender}>",
            "Destination": {"ToAddresses": [to]},
            "Content": {
                "Simple": {
                    "Subject": {"Data": subject[:200], "Charset": "UTF-8"},
                    "Body": {
                        "Text": {"Data": text, "Charset": "UTF-8"},
                        "Html": {"Data": html, "Charset": "UTF-8"},
                    },
                }
            },
        }
        if reply_to:
            kwargs["ReplyToAddresses"] = [reply_to]
        if self.configuration_set:
            kwargs["ConfigurationSetName"] = self.configuration_set
        return self.ses().send_email(**kwargs).get("MessageId", "")


def sign_in_message(site: str, link: str, code: str) -> tuple[str, str, str]:
    from html import escape

    host = site.removeprefix("https://")
    subject = f"Corvo sign-in code: {code}"
    text = (
        f"Sign in to Corvo by opening this link:\n\n{link}\n\n"
        f"Or, in the Corvo app on your home screen, enter this code:\n\n    {code}\n\n"
        "The link and the code work once, for 15 minutes. If you didn't ask to sign in, "
        f"you can ignore this email.\n\n{host}\n"
    )
    html = (
        '<div style="font-family:-apple-system,Helvetica,Arial,sans-serif;font-size:16px;'
        'line-height:1.5;color:#1d1d1f;max-width:480px">'
        "<p>Sign in to Corvo:</p>"
        f'<p><a href="{escape(link)}" style="display:inline-block;background:#2f7d4f;'
        "color:#fff;text-decoration:none;font-weight:600;padding:12px 22px;"
        'border-radius:10px">Sign in</a></p>'
        "<p>Or, in the Corvo app on your home screen, enter this code:</p>"
        f'<p style="font-size:30px;font-weight:700;letter-spacing:6px">{escape(code)}</p>'
        '<p style="color:#6e6e73;font-size:14px">The link and the code work once, for 15 '
        "minutes. If you didn't ask to sign in, you can ignore this email.</p>"
        f'<p style="color:#6e6e73;font-size:14px">{escape(host)}</p></div>'
    )
    return subject, text, html


# -- Turnstile ---------------------------------------------------------------------------


def _post_form(url: str, data: dict[str, str]) -> dict[str, Any]:
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method="POST")  # noqa: S310 (fixed URL)
    with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
        return json.loads(r.read())


def turnstile_ok(
    secret: str | None,
    token: Any,
    ip: str | None,
    post: Callable[[str, dict[str, str]], dict[str, Any]] = _post_form,
) -> bool:
    """Cloudflare's verdict on the form's Turnstile token. No secret: not checked."""
    if not secret:
        return True
    if not isinstance(token, str) or not token or len(token) > 2048:
        return False
    data = {"secret": secret, "response": token}
    if ip:
        data["remoteip"] = ip
    try:
        return bool(post(TURNSTILE_URL, data).get("success"))
    except Exception:
        log.exception("Turnstile siteverify failed")
        return False


# -- the flow ----------------------------------------------------------------------------


@dataclass
class Reply:
    status: int
    body: dict[str, Any]
    cookie: str | None = None


@dataclass
class SignIn:
    accounts: Accounts
    mailer: Mailer
    key: str  # session-signing key
    config: AccountsConfig = field(default_factory=AccountsConfig)
    turnstile_secret: str | None = None
    turnstile_post: Callable[[str, dict[str, str]], dict[str, Any]] = _post_form

    def link_url(self, token: str) -> str:
        return f"{self.mailer.site}/auth/link?t={token}"

    def start(self, body: Any, ip: str) -> Reply:
        if not isinstance(body, dict):
            return Reply(400, {"error": "expected a JSON object"})
        try:
            email = normalize_email(str(body.get("email", "")))
        except ValueError:
            return Reply(400, {"error": "That doesn't look like an email address."})
        if not turnstile_ok(self.turnstile_secret, body.get("turnstile"), ip, self.turnstile_post):
            return Reply(
                400,
                {"error": "Please complete the check above the button.", "retry_turnstile": True},
            )
        next_path = safe_next(body.get("next"))
        cfg, acc = self.config, self.accounts
        # Counted before anything about the address is looked up, so the limits and the
        # replies are the same whether or not it has an account.
        if acc.hit("ip", ip or "unknown", HOUR) > cfg.per_ip_per_hour:
            return Reply(429, {"error": "Too many sign-in emails from here. Try again in an hour."})
        if acc.hit("email", email, HOUR) > cfg.per_email_per_hour:
            return Reply(
                429, {"error": "Too many sign-in emails to that address. Try again in an hour."}
            )
        sandbox = not self.mailer.production()
        generic = Reply(
            200, {"sent": True, "message": SENT, **({"hint": SANDBOX_HINT} if sandbox else {})}
        )

        invite = None
        code = body.get("invite")
        if code:
            invite = acc.invite_for_code(str(code))
            if invite is None:
                return Reply(
                    400,
                    {"error": "This invite link has expired or been used up. Ask for a new one."},
                )
            if invite.get("email") and invite["email"] != email:
                return Reply(400, {"error": "This invite is for a different email address."})
        user = acc.user(email)
        if user and user.get("disabled"):
            user = None
        if user is None and invite is None:
            log.info("sign-in asked for an address with no account")
            return generic
        if acc.suppressed(email):
            log.info("sign-in for a suppressed address (bounced or complained)")
            return generic
        if sandbox and self.mailer.identity_status(email) != "verified":
            if invite is None:  # an account whose address isn't verified (yet)
                log.info("sign-in for an unverified address in the SES sandbox")
                return generic
            uses_left = invite["uses"] - invite["used"]
            if not acc.note_pending(invite["id"], email, uses_left * cfg.pending_per_invite_use):
                return Reply(
                    429,
                    {
                        "error": "This invite has been tried with too many "
                        "addresses. Ask for a new one."
                    },
                )
            self.mailer.request_verification(email)
            return Reply(200, {"verify_email": True, "message": VERIFY_FIRST})
        if acc.hit("send", "all", DAY) > cfg.sends_per_day:
            log.error("daily sign-in email cap (%d) reached", cfg.sends_per_day)
            return Reply(429, {"error": "Sign-in is busy today. Please try again tomorrow."})
        login = acc.start_login(email, invite=invite["id"] if invite else None, next_path=next_path)
        message_id = self.mailer.send_sign_in(email, self.link_url(login.token), login.code)
        log.info("sign-in email sent (%s)", message_id)
        if invite is not None:  # an invitee knows the address is welcome
            return Reply(
                200, {"sent": True, "message": "Check your email for a sign-in link and code."}
            )
        return generic

    def _finish(self, used: Consumed | None, kind: str, agent: str) -> Reply:
        if used is None:
            return Reply(
                400, {"error": "That code or link didn't work, or has expired. Ask for a new one."}
            )
        acc = self.accounts
        if acc.user(used.email) is None:
            if not used.invite:
                return Reply(403, {"error": "There's no account for this address."})
            # An invite makes the account, once per use (atomic: a race makes only one).
            if not acc.use_invite(used.invite, used.email):
                return Reply(400, {"error": "This invite has been used up. Ask for a new one."})
            if (
                acc.put_user(used.email, [], invite=used.invite, can_create=True, only_new=True)
                is None
            ):
                log.info("account appeared while signing in; using it")
        token = acc.create_session(used.email, kind, agent)
        return Reply(
            200,
            {"email": used.email, "next": safe_next(used.next), "token": bearer(self.key, token)},
            cookie=set_cookie(self.key, token),
        )

    def link(self, body: Any, agent: str = "") -> Reply:
        token = body.get("t") if isinstance(body, dict) else None
        reply = self._finish(self.accounts.consume_link(str(token or "")), "link", agent)
        reply.body.pop("token", None)  # the browser that opened the link has the cookie
        return reply

    def verify(self, body: Any, ip: str, agent: str = "") -> Reply:
        if not isinstance(body, dict):
            return Reply(400, {"error": "expected a JSON object"})
        if (
            self.accounts.hit("verify-ip", ip or "unknown", HOUR)
            > self.config.verifies_per_ip_per_hour
        ):
            return Reply(429, {"error": "Too many tries. Wait an hour, then ask for a new code."})
        used = self.accounts.consume_code(str(body.get("email", "")), str(body.get("code", "")))
        return self._finish(used, "code", agent)

    def session_for(
        self, cookie_header: str | None, authorization: str
    ) -> tuple[dict | None, str | None]:
        """(the live session, its token) from a bearer token or the cookie."""
        token = from_bearer(self.key, authorization) if authorization else None
        if token is None:
            token = from_cookie(self.key, cookie_header)
        if token is None:
            return None, None
        session = self.accounts.session(token)
        return (session, token) if session else (None, None)

    def sign_out(self, cookie_header: str | None, authorization: str) -> Reply:
        for token in (
            from_bearer(self.key, authorization or ""),
            from_cookie(self.key, cookie_header),
        ):
            if token:
                self.accounts.end_session(token)
        return Reply(200, {"signed_out": True}, cookie=clear_cookie())


def client_ip(event: dict[str, Any], headers: dict[str, str], via_cdn: bool) -> str:
    """The viewer's IP. Through CloudFront (`via_cdn`: the origin header matched), the
    function URL's source IP is CloudFront's edge, and CloudFront appends the viewer's
    address to X-Forwarded-For (anything the viewer sent comes before it), so the last
    entry that isn't the edge is the viewer. A direct request's X-Forwarded-For is the
    caller's to write, so then only the source IP counts."""
    source = event.get("requestContext", {}).get("http", {}).get("sourceIp") or ""
    if not via_cdn:
        return source or "unknown"
    hops = [h.strip() for h in headers.get("x-forwarded-for", "").split(",") if h.strip()]
    for hop in reversed(hops):
        if hop != source:
            return hop
    return source or "unknown"
