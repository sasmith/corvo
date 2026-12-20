"""Invite-only accounts and email sign-in (accounts.py, signin.py, aws_lambda.api's
/auth routes, `corvo invite`), against moto's DynamoDB with SES faked out."""

import json
import time

import boto3
import pytest
from moto import mock_aws

from corvo import accounts as accounts_mod
from corvo import signin as signin_mod
from corvo.accounts import CODE_ATTEMPTS, LOGIN_SECONDS, SESSION_SECONDS, Accounts
from corvo.config import AccountsConfig
from corvo.signin import Mailer, SignIn, safe_next
from tests.test_listened import BUCKET, REGION, aws, web  # noqa: F401 (fixtures)

TABLE = "Corvo-AccountsTest"
KEY = "test-session-key"
SITE = "https://heycorvo.com"


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t


class FakeMail(Mailer):
    """SES as a list: sent messages, the sandbox switch, and verified addresses."""

    def __init__(self, production=False, verified=()):
        super().__init__("login@heycorvo.com", SITE)
        self.prod = production
        self.verified = set(verified)
        self.sent: list[dict] = []
        self.asked: list[str] = []

    def production(self):
        return self.prod

    def identity_status(self, email):
        if email in self.verified:
            return "verified"
        return "pending" if email in self.asked else "missing"

    def request_verification(self, email):
        before = self.identity_status(email)
        self.asked.append(email)
        return before

    def send_sign_in(self, email, link, code):
        self.sent.append({"to": email, "link": link, "code": code})
        return f"msg-{len(self.sent)}"


@pytest.fixture
def table(aws):  # noqa: F811
    db = boto3.resource("dynamodb", region_name=REGION)
    db.create_table(**accounts_mod.table_definition(TABLE))
    return db.Table(TABLE)


@pytest.fixture
def acc(table):
    return Accounts(table, now=Clock())


def flow(acc, mail=None, **cfg):
    return SignIn(
        acc,
        mail or FakeMail(verified={"alex@example.com", "new@example.com"}),
        KEY,
        AccountsConfig(**cfg),
    )


def token_of(link: str) -> str:
    return link.split("t=", 1)[1]


# -- links and codes -----------------------------------------------------------------


def test_a_link_signs_in_once(acc):
    acc.put_user("alex@example.com", ["alex-es"])
    login = acc.start_login("alex@example.com")
    used = acc.consume_link(login.token)
    assert used and used.email == "alex@example.com"
    assert acc.consume_link(login.token) is None  # single use
    assert acc.consume_code("alex@example.com", login.code) is None  # its code went too


def test_a_code_signs_in_once_and_then_the_link_is_gone(acc):
    login = acc.start_login("alex@example.com")
    assert acc.consume_code("Alex@Example.com ", login.code).email == "alex@example.com"
    assert acc.consume_code("alex@example.com", login.code) is None
    assert acc.consume_link(login.token) is None


def test_links_and_codes_expire_after_15_minutes(acc):
    """Literal numbers, not accounts.LOGIN_SECONDS: changing the lifetime must fail here."""
    fifteen_minutes = 15 * 60
    assert LOGIN_SECONDS == fifteen_minutes
    login = acc.start_login("alex@example.com")
    acc.now.t += fifteen_minutes - 1
    assert acc.consume_link(login.token) is not None  # still good just before
    login = acc.start_login("alex@example.com")
    acc.now.t += fifteen_minutes + 1
    assert acc.consume_link(login.token) is None
    login = acc.start_login("alex@example.com")
    acc.now.t += fifteen_minutes - 1
    assert acc.consume_code("alex@example.com", login.code) is not None
    login = acc.start_login("alex@example.com")
    acc.now.t += fifteen_minutes + 1
    assert acc.consume_code("alex@example.com", login.code) is None


def test_a_code_allows_five_tries(acc):
    """Five tries in all, right or wrong (literal 5, not accounts.CODE_ATTEMPTS)."""
    assert CODE_ATTEMPTS == 5
    login = acc.start_login("alex@example.com")
    wrong = f"{(int(login.code) + 1) % 10**6:06d}"
    for _ in range(4):
        assert acc.consume_code("alex@example.com", wrong) is None
    assert acc.consume_code("alex@example.com", login.code) is not None  # the fifth try
    login = acc.start_login("alex@example.com")
    wrong = f"{(int(login.code) + 1) % 10**6:06d}"
    for _ in range(5):
        assert acc.consume_code("alex@example.com", wrong) is None
    assert acc.consume_code("alex@example.com", login.code) is None  # spent by the guesses


def test_a_newer_code_replaces_the_older(acc):
    first = acc.start_login("alex@example.com")
    second = acc.start_login("alex@example.com")
    if first.code != second.code:
        assert acc.consume_code("alex@example.com", first.code) is None
    assert acc.consume_code("alex@example.com", second.code) is not None


def test_only_hashes_are_stored(acc, table):
    login = acc.start_login("alex@example.com")
    dump = json.dumps(table.scan()["Items"], default=str)
    assert login.token not in dump and login.code not in dump


def test_tokens_and_codes_are_compared_in_constant_time(acc, monkeypatch):
    calls = []
    real = accounts_mod.hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(accounts_mod.hmac, "compare_digest", spy)
    monkeypatch.setattr(signin_mod.hmac, "compare_digest", spy)
    login = acc.start_login("alex@example.com")
    acc.consume_code("alex@example.com", login.code)
    assert calls, "the code check goes through hmac.compare_digest"
    calls.clear()
    code, _ = acc.create_invite()
    acc.invite_for_code(code)
    assert calls, "the invite check goes through hmac.compare_digest"
    calls.clear()
    signin_mod.unsign(KEY, signin_mod.sign(KEY, "tok"))
    assert calls, "the cookie signature check goes through hmac.compare_digest"


# -- sessions -----------------------------------------------------------------------------


def test_sessions_roll_forward_and_can_be_revoked(acc):
    acc.put_user("alex@example.com", ["alex-es"])
    token = acc.create_session("alex@example.com", "link")
    acc.now.t += SESSION_SECONDS - 60
    assert acc.session(token)  # used just before it lapses: 30 more days
    acc.now.t += SESSION_SECONDS - 60
    assert acc.session(token)
    acc.now.t += SESSION_SECONDS + 1  # unused for 30 days
    assert acc.session(token) is None
    token = acc.create_session("alex@example.com", "code")
    acc.now.t += 1
    acc.revoke_sessions("alex@example.com")
    assert acc.session(token) is None
    token = acc.create_session("alex@example.com", "code")
    acc.end_session(token)
    assert acc.session(token) is None


def test_a_deleted_account_has_no_sessions(acc):
    acc.put_user("alex@example.com", [])
    token = acc.create_session("alex@example.com", "link")
    acc.delete_user("alex@example.com")
    assert acc.session(token) is None


def test_cookie_signatures():
    value = signin_mod.sign(KEY, "abc")
    assert signin_mod.unsign(KEY, value) == "abc"
    assert signin_mod.unsign(KEY, value[:-1] + ("0" if value[-1] != "0" else "1")) is None
    assert signin_mod.unsign("other key", value) is None
    assert signin_mod.from_cookie(KEY, f"x=1; {signin_mod.COOKIE}={value}") == "abc"
    cookie = signin_mod.set_cookie(KEY, "abc")
    assert all(f in cookie for f in ("HttpOnly", "Secure", "SameSite=Lax", "Path=/"))
    assert signin_mod.from_bearer(KEY, signin_mod.bearer(KEY, "abc")) == "abc"


# -- redirects ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "given",
    [
        "https://evil.example/",
        "//evil.example",
        "/\\evil.example",
        "\\\\evil.example",
        "/c/../../evil",
        "javascript:alert(1)",
        "/c/alex-es?next=https://evil.example",
        "/c/alex-es#x",
        "evil.example",
        "/%2F%2Fevil.example",
        " /c/alex-es",
        None,
        42,
        "/" + "a" * 300,
    ],
)
def test_redirects_stay_on_the_site(given):
    assert safe_next(given) == "/"


@pytest.mark.parametrize("given", ["/", "/c/alex-es", "/c/alex-es/"])
def test_redirects_to_the_sites_own_pages(given):
    assert safe_next(given) == given


# -- the flow -----------------------------------------------------------------------------


def test_one_email_holds_a_link_and_a_code(acc):
    acc.put_user("alex@example.com", ["alex-es"])
    si = flow(acc)
    r = si.start({"email": "Alex@Example.com"}, "1.2.3.4")
    assert r.status == 200 and r.body["sent"]
    (mail,) = si.mailer.sent
    assert mail["to"] == "alex@example.com"
    assert mail["link"].startswith(f"{SITE}/auth/link?t=") and len(mail["code"]) == 6
    subject, text, html = signin_mod.sign_in_message(SITE, mail["link"], mail["code"])
    assert mail["code"] in subject and mail["link"] in text and mail["code"] in html


def test_the_reply_is_the_same_with_or_without_an_account(acc):
    acc.put_user("alex@example.com", ["alex-es"])
    si = flow(acc)
    known = si.start({"email": "alex@example.com"}, "1.2.3.4")
    unknown = si.start({"email": "nobody@example.com"}, "1.2.3.5")
    assert (known.status, known.body) == (unknown.status, unknown.body)
    assert [m["to"] for m in si.mailer.sent] == ["alex@example.com"]


def test_link_and_code_both_make_a_session(acc):
    acc.put_user("alex@example.com", ["alex-es"])
    si = flow(acc)
    si.start({"email": "alex@example.com", "next": "/c/alex-es"}, "1.2.3.4")
    mail = si.mailer.sent[-1]
    r = si.link({"t": token_of(mail["link"])})
    assert r.status == 200 and r.cookie and r.body["next"] == "/c/alex-es"
    assert "token" not in r.body  # the link's browser uses the cookie
    token = signin_mod.from_cookie(KEY, r.cookie.split(";")[0])
    assert acc.session(token)["email"] == "alex@example.com"

    si.start({"email": "alex@example.com"}, "1.2.3.4")
    r = si.verify({"email": "alex@example.com", "code": si.mailer.sent[-1]["code"]}, "1.2.3.4")
    assert r.status == 200 and r.body["token"].startswith("cv1.")
    session, _ = si.session_for(None, r.body["token"])
    assert session["email"] == "alex@example.com"


def test_an_off_site_next_is_dropped(acc):
    acc.put_user("alex@example.com", [])
    si = flow(acc)
    si.start({"email": "alex@example.com", "next": "https://evil.example/"}, "1.2.3.4")
    r = si.link({"t": token_of(si.mailer.sent[-1]["link"])})
    assert r.body["next"] == "/"


def test_no_open_sign_up(acc):
    si = flow(acc)
    si.start({"email": "new@example.com"}, "1.2.3.4")
    assert si.mailer.sent == []
    # Even a sign-in made by hand doesn't make an account without an invite.
    login = acc.start_login("new@example.com")
    assert si.link({"t": login.token}).status == 403
    assert acc.user("new@example.com") is None


def test_an_invite_makes_one_account_marked_with_it(acc):
    code, inv = acc.create_invite(uses=1, note="Sam")
    si = flow(acc)
    r = si.start({"email": "new@example.com", "invite": code}, "1.2.3.4")
    assert r.status == 200 and r.body["sent"]
    r = si.link({"t": token_of(si.mailer.sent[-1]["link"])})
    assert r.status == 200
    user = acc.user("new@example.com")
    assert user["invite"] == inv["id"] and user["can_create"] and user["courses"] == []
    assert acc.invite(inv["id"])["accounts"] == ["new@example.com"]
    # Used up: a second person can't use it.
    r = si.start({"email": "other@example.com", "invite": code}, "1.2.3.5")
    assert r.status == 400 and "used up" in r.body["error"]


def test_an_invite_for_one_address(acc):
    code, _ = acc.create_invite(email="new@example.com")
    si = flow(acc)
    assert si.start({"email": "x@example.com", "invite": code}, "1.2.3.4").status == 400
    assert si.start({"email": "new@example.com", "invite": code}, "1.2.3.4").status == 200


def test_revoked_and_expired_invites(acc):
    code, inv = acc.create_invite(uses=5)
    acc.revoke_invite(inv["id"])
    si = flow(acc)
    assert si.start({"email": "new@example.com", "invite": code}, "1.2.3.4").status == 400
    code, _ = acc.create_invite(expires_in=60)
    acc.now.t += 61
    assert si.start({"email": "new@example.com", "invite": code}, "1.2.3.4").status == 400
    assert si.start({"email": "new@example.com", "invite": "made-up-code"}, "1.2.3.4").status == 400


def test_two_racing_sign_ins_on_a_one_use_invite_make_one_account(acc):
    code, inv = acc.create_invite(uses=1)
    si = flow(acc, FakeMail(verified={"a@example.com", "b@example.com"}))
    si.start({"email": "a@example.com", "invite": code}, "1.2.3.4")
    si.start({"email": "b@example.com", "invite": code}, "1.2.3.4")
    a, b = si.mailer.sent
    assert si.link({"t": token_of(a["link"])}).status == 200
    assert si.link({"t": token_of(b["link"])}).status == 400
    assert acc.user("b@example.com") is None


def test_sandbox_asks_the_invitee_to_verify_with_aws_first(acc):
    code, inv = acc.create_invite()
    mail = FakeMail(production=False)
    si = flow(acc, mail)
    r = si.start({"email": "new@example.com", "invite": code}, "1.2.3.4")
    assert r.body.get("verify_email") and "Amazon Web Services" in r.body["message"]
    assert mail.asked == ["new@example.com"] and mail.sent == []
    assert acc.invite(inv["id"])["pending"] == ["new@example.com"]
    mail.verified.add("new@example.com")  # they clicked AWS's link
    r = si.start({"email": "new@example.com", "invite": code}, "1.2.3.4")
    assert r.body.get("sent") and len(mail.sent) == 1


def test_production_access_skips_the_aws_verification(acc):
    code, _ = acc.create_invite()
    mail = FakeMail(production=True)
    si = flow(acc, mail)
    r = si.start({"email": "anyone@example.com", "invite": code}, "1.2.3.4")
    assert r.body.get("sent") and mail.asked == [] and len(mail.sent) == 1


def test_one_invite_cant_verify_many_addresses(acc):
    code, _ = acc.create_invite(uses=1)
    si = flow(acc, FakeMail(), pending_per_invite_use=2)
    for i in range(2):
        assert si.start({"email": f"p{i}@example.com", "invite": code}, f"1.2.3.{i}").status == 200
    assert si.start({"email": "p9@example.com", "invite": code}, "1.2.3.9").status == 429


def test_suppressed_addresses_get_no_mail(acc):
    acc.put_user("alex@example.com", [])
    acc.suppress("alex@example.com", "bounce: General")
    si = flow(acc)
    r = si.start({"email": "alex@example.com"}, "1.2.3.4")
    assert r.status == 200 and si.mailer.sent == []


# -- abuse limits -----------------------------------------------------------------------------


def test_five_emails_an_hour_per_address(acc):
    acc.put_user("alex@example.com", [])
    si = flow(acc)
    for i in range(5):
        assert si.start({"email": "alex@example.com"}, f"10.0.0.{i}").status == 200
    assert si.start({"email": "alex@example.com"}, "10.0.0.9").status == 429
    acc.now.t += 3600
    assert si.start({"email": "alex@example.com"}, "10.0.0.9").status == 200


def test_twenty_an_hour_per_ip_for_any_address(acc):
    si = flow(acc)
    for i in range(20):
        assert si.start({"email": f"n{i}@example.com"}, "9.9.9.9").status == 200
    assert si.start({"email": "n99@example.com"}, "9.9.9.9").status == 429
    assert si.start({"email": "n99@example.com"}, "9.9.9.8").status == 200


def test_a_daily_cap_on_all_sign_in_mail(acc):
    acc.put_user("alex@example.com", [])
    si = flow(acc, sends_per_day=2, per_email_per_hour=10)
    assert si.start({"email": "alex@example.com"}, "1.1.1.1").status == 200
    assert si.start({"email": "alex@example.com"}, "1.1.1.2").status == 200
    assert si.start({"email": "alex@example.com"}, "1.1.1.3").status == 429
    assert len(si.mailer.sent) == 2


def test_code_guessing_is_limited_per_ip(acc):
    si = flow(acc, verifies_per_ip_per_hour=3)
    for _ in range(3):
        assert si.verify({"email": "alex@example.com", "code": "000000"}, "5.5.5.5").status == 400
    assert si.verify({"email": "alex@example.com", "code": "000000"}, "5.5.5.5").status == 429


def test_turnstile(acc):
    acc.put_user("alex@example.com", [])
    seen = []

    def post(url, data):
        seen.append(data)
        return {"success": data["response"] == "good"}

    si = flow(acc)
    si.turnstile_secret, si.turnstile_post = "secret", post
    assert si.start({"email": "alex@example.com"}, "1.1.1.1").status == 400
    assert si.start({"email": "alex@example.com", "turnstile": "bad"}, "1.1.1.1").status == 400
    assert si.start({"email": "alex@example.com", "turnstile": "good"}, "1.1.1.1").status == 200
    assert seen[-1] == {"secret": "secret", "response": "good", "remoteip": "1.1.1.1"}


def test_client_ip_trusts_forwarded_for_only_through_cloudfront():
    event = {"requestContext": {"http": {"sourceIp": "130.176.0.1"}}}
    headers = {"x-forwarded-for": "6.6.6.6, 203.0.113.9"}
    assert signin_mod.client_ip(event, headers, via_cdn=True) == "203.0.113.9"
    headers = {"x-forwarded-for": "6.6.6.6, 203.0.113.9, 130.176.0.1"}
    assert signin_mod.client_ip(event, headers, via_cdn=True) == "203.0.113.9"
    assert signin_mod.client_ip(event, headers, via_cdn=False) == "130.176.0.1"


# -- through the page's API (aws_lambda.api) ---------------------------------------------------


@pytest.fixture
def site(web, table, monkeypatch):  # noqa: F811
    from corvo import aws_lambda

    call, tokens, queued, store = web
    for k, v in {
        "COMENIUS_ACCOUNTS_TABLE": TABLE,
        "COMENIUS_SESSION_KEY": KEY,
        "COMENIUS_MAIL_FROM": "login@heycorvo.com",
        "COMENIUS_PUBLIC_URL": SITE,
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(aws_lambda, "_accounts", None)
    monkeypatch.setattr(aws_lambda, "_signin", None)
    mail = FakeMail(verified={"alex@example.com", "learner@example.com"})
    si = aws_lambda.signin()
    si.mailer = mail
    acc = si.accounts
    acc.put_user("alex@example.com", ["alex-es"])

    def req(method, path, body=None, cookie=None, bearer=None, origin=None):
        headers = {}
        if bearer:
            headers["authorization"] = f"Bearer {bearer}"
        if origin:
            headers["origin"] = origin
        event = {
            "rawPath": path.split("?")[0],
            "rawQueryString": path.partition("?")[2],
            "requestContext": {"http": {"method": method, "path": path, "sourceIp": "1.2.3.4"}},
            "headers": headers,
        }
        if cookie:
            event["cookies"] = [cookie]
        if body is not None:
            event["body"] = json.dumps(body)
        out = aws_lambda.api(event)
        ctype = out["headers"]["content-type"]
        data = json.loads(out["body"]) if "json" in ctype else out["body"]
        return out["statusCode"], data, out.get("cookies", [])

    return req, mail, acc, store


def test_sign_in_by_link_then_by_cookie(site):
    req, mail, acc, _ = site
    assert req("GET", "/me")[0] == 401
    status, body, _ = req("POST", "/auth/start", {"email": "alex@example.com"})
    assert status == 200 and body["sent"]
    token = token_of(mail.sent[-1]["link"])
    status, page, _ = req("GET", f"/auth/link?t={token}")
    assert status == 200 and "<title>Corvo</title>" in page  # the page posts it back
    assert acc.consume_link  # nothing used up by the GET:
    status, body, cookies = req("POST", "/auth/link", {"t": token})
    assert status == 200 and cookies and cookies[0].startswith("__Host-corvo=")
    cookie = cookies[0].split(";")[0]
    status, me, _ = req("GET", "/me", cookie=cookie)
    assert status == 200 and me["email"] == "alex@example.com"
    assert [c["course"] for c in me["courses"]] == ["alex-es"]
    assert req("GET", "/courses/alex-es/lessons", cookie=cookie)[0] == 200
    assert req("GET", "/courses/learner-es/lessons", cookie=cookie)[0] == 403
    assert req("POST", "/auth/link", {"t": token})[0] == 400  # used
    # A cookie POST from another site's page is refused.
    status, *_ = req(
        "POST",
        "/courses/alex-es/heard",
        {"lesson": "es-0001"},
        cookie=cookie,
        origin="https://evil.example",
    )
    assert status == 403
    status, *_ = req(
        "POST", "/courses/alex-es/heard", {"lesson": "es-0001"}, cookie=cookie, origin=SITE
    )
    assert status == 200
    # Signing out ends the session.
    req("POST", "/auth/signout", {}, cookie=cookie)
    assert req("GET", "/me", cookie=cookie)[0] == 401


def test_sign_in_by_code_gives_the_app_a_bearer_token(site):
    req, mail, *_ = site
    req("POST", "/auth/start", {"email": "alex@example.com"})
    status, body, cookies = req(
        "POST", "/auth/verify", {"email": "alex@example.com", "code": mail.sent[-1]["code"]}
    )
    assert status == 200 and body["token"].startswith("cv1.")
    status, me, _ = req("GET", "/me", bearer=body["token"])
    assert status == 200 and me["email"] == "alex@example.com"
    assert req("GET", "/me", bearer=body["token"][:-2] + "xx")[0] == 401


def test_join_page_and_invite_sign_up_through_the_api(site):
    req, mail, acc, _ = site
    code, inv = acc.create_invite(note="Sam")
    status, page, _ = req("GET", f"/join/{code}")
    assert status == 200 and "<title>Corvo</title>" in page
    status, body, _ = req("POST", "/auth/start", {"email": "learner@example.com", "invite": code})
    assert body["sent"]
    _, body, cookies = req("POST", "/auth/link", {"t": token_of(mail.sent[-1]["link"])})
    _, me, _ = req("GET", "/me", cookie=cookies[0].split(";")[0])
    assert me == {
        "email": "learner@example.com",
        "courses": [],
        "can_create": True,
        "via": "cookie",
        "can_start": True,
        "intake": None,
    }
    # Course creation is on for invited accounts: through the in-app intake (/intake).
    status, body, _ = req("GET", "/intake", cookie=cookies[0].split(";")[0])
    assert status == 200 and body["can_start"] and body["intake"] is None


def test_page_settings_name_the_sign_in(site, monkeypatch):
    req, *_ = site
    monkeypatch.setenv("TURNSTILE_SITE_KEY", "0x4AAA-site")
    _, page, _ = req("GET", "/")
    settings = json.loads(page.split("const AUTH = ")[1].split(";")[0])
    assert settings["signin"] is True and settings["turnstile"] == "0x4AAA-site"


def test_an_old_cognito_token_signs_nobody_in(site):
    """The Cognito pool is gone: an ID token from it (a JWT) is just a bad bearer."""
    req, *_ = site
    jwt_like = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2ln"
    assert req("GET", "/me", bearer=jwt_like)[0] == 401
    assert req("GET", "/courses/alex-es/lessons", bearer=jwt_like)[0] == 401
    _, page, _ = req("GET", "/")
    settings = json.loads(page.split("const AUTH = ")[1].split(";")[0])
    assert set(settings) == {"signin", "turnstile"}  # no pool, no client id


def test_without_sign_in_only_course_links_work(web, monkeypatch):  # noqa: F811
    from corvo import aws_lambda

    call, tokens, *_ = web
    monkeypatch.delenv("COMENIUS_ACCOUNTS_TABLE", raising=False)
    monkeypatch.setattr(aws_lambda, "_signin", None)
    assert "const AUTH = null;" in call("GET", "/")[1]
    assert call("GET", "/me")[0] == 401
    assert call("GET", "/courses/alex-es/lessons", tokens["alex-es"])[0] == 200


def test_course_link_tokens_still_work(site, web):  # noqa: F811
    req, *_ = site
    _, tokens, *_ = web
    assert req("GET", "/courses/learner-es/lessons", bearer=tokens["learner-es"])[0] == 200


def test_bounces_and_complaints_are_suppressed(site):
    from corvo import aws_lambda

    _, _, acc, _ = site

    def sns(message):
        return {"Records": [{"Sns": {"Message": json.dumps(message)}}]}

    out = aws_lambda.mail_events(
        sns(
            {
                "eventType": "Bounce",
                "bounce": {
                    "bounceType": "Permanent",
                    "bounceSubType": "General",
                    "bouncedRecipients": [{"emailAddress": "gone@example.com"}],
                },
            }
        )
    )
    assert out["suppressed"] == ["gone@example.com"] and acc.suppressed("gone@example.com")
    out = aws_lambda.mail_events(
        sns(
            {
                "eventType": "Bounce",
                "bounce": {
                    "bounceType": "Transient",
                    "bouncedRecipients": [{"emailAddress": "full@example.com"}],
                },
            }
        )
    )
    assert out["suppressed"] == [] and not acc.suppressed("full@example.com")
    out = aws_lambda.mail_events(
        sns(
            {
                "eventType": "Complaint",
                "complaint": {"complainedRecipients": [{"emailAddress": "angry@example.com"}]},
            }
        )
    )
    assert out["suppressed"] == ["angry@example.com"]


# -- the CLI ----------------------------------------------------------------------------------


def test_invite_cli(table, tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from corvo.cli import app
    from corvo.storage import S3Storage

    monkeypatch.chdir(tmp_path)
    (tmp_path / "corvo.toml").write_text(
        f'[storage]\nurl = "s3://{BUCKET}/data"\nregion = "{REGION}"\n'
    )
    store = S3Storage(BUCKET, "data", client=boto3.client("s3", region_name=REGION))
    store.put("web/url", SITE.encode())
    run = CliRunner().invoke
    out = run(
        app, ["invite", "create", "--email", "learner@example.com", "--note", "Sam", "--table", TABLE]
    )
    assert out.exit_code == 0, out.output
    assert f"{SITE}/join/" in out.output
    assert "Amazon Web Services" in out.output  # the sandbox note for Alex
    ses = boto3.client("sesv2", region_name=REGION)
    assert ses.get_email_identity(EmailIdentity="learner@example.com")
    out = run(app, ["invite", "list", "--table", TABLE])
    assert out.exit_code == 0, out.output
    assert "learner@example.com" in out.output and "waiting for email verification" in out.output
    invite = out.output.split()[0]
    out = run(app, ["invite", "revoke", invite, "--table", TABLE])
    assert out.exit_code == 0 and "Revoked" in out.output
    assert "No open invites" in run(app, ["invite", "list", "--table", TABLE]).output


def test_migrate_maps_existing_courses_to_alex(table, tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from corvo.cli import app
    from corvo.storage import S3Storage

    monkeypatch.chdir(tmp_path)
    (tmp_path / "corvo.toml").write_text(
        f'[storage]\nurl = "s3://{BUCKET}/data"\nregion = "{REGION}"\n'
    )
    for name in ("alex-es", "learner-es"):
        (tmp_path / "courses" / name).mkdir(parents=True)
        (tmp_path / "courses" / name / "course.toml").write_text('lang = "es"\n')
    store = S3Storage(BUCKET, "data", client=boto3.client("s3", region_name=REGION))
    store.put(
        "users/admin@example.com.json",
        json.dumps({"email": "admin@example.com", "courses": ["alex-es", "alex-zh"]}).encode(),
    )
    out = CliRunner().invoke(app, ["accounts", "migrate", "--table", TABLE])
    assert out.exit_code == 0, out.output
    acc = Accounts(table)
    user = acc.user("admin@example.com")
    assert user["courses"] == ["alex-es", "alex-zh"] and user["admin"]
    assert acc.owners() == {"alex-es": "admin@example.com", "learner-es": "admin@example.com"}


def test_mailer_sandbox_checks_with_moto():
    with mock_aws():
        m = Mailer("login@heycorvo.com", SITE, region=REGION)
        assert m.identity_status("x@example.com") == "missing"
        m.request_verification("x@example.com")
        assert m.identity_status("x@example.com") in ("pending", "verified")
        assert isinstance(m.production(), bool)


def test_time_is_real_by_default(table):
    acc = Accounts(table)
    login = acc.start_login("alex@example.com")
    assert login.expires > time.time()


class _FakeSes:
    """sesv2 for `corvo invite create`: the account's mode and the identities made."""

    class exceptions:  # noqa: N801 (boto3's shape)
        class NotFoundException(Exception):
            pass

    def __init__(self, production: bool):
        self.production, self.created, self.deleted = production, [], []

    def get_account(self):
        return {"ProductionAccessEnabled": self.production}

    def get_email_identity(self, EmailIdentity):  # noqa: N803
        raise self.exceptions.NotFoundException(EmailIdentity)

    def create_email_identity(self, EmailIdentity):  # noqa: N803
        self.created.append(EmailIdentity)

    def delete_email_identity(self, EmailIdentity):  # noqa: N803
        self.deleted.append(EmailIdentity)


@pytest.mark.parametrize("production", [True, False])
def test_invite_create_makes_an_ses_identity_only_in_the_sandbox(
    acc, monkeypatch, capsys, production
):
    from corvo import cli_accounts

    ses = _FakeSes(production)
    monkeypatch.setattr(cli_accounts, "_accounts", lambda c, t: (_cli_cfg(), None, acc))
    monkeypatch.setattr(cli_accounts, "_ses", lambda region: ses)
    monkeypatch.setattr(cli_accounts, "_web_url", lambda store, url, region=None: SITE)
    cli_accounts.invite_create(email="New@Example.com", uses=1, expires="14d", note="")
    out = capsys.readouterr().out
    assert f"{SITE}/join/" in out
    if production:
        assert ses.created == [] and "Amazon Web Services" not in out
    else:
        assert ses.created == ["new@example.com"] and "Amazon Web Services" in out


def _cli_cfg():  # noqa: N802
    """A CorvoConfig-like object: invite_create reads only cfg.storage.region."""
    from types import SimpleNamespace

    return SimpleNamespace(storage=SimpleNamespace(region=REGION))
