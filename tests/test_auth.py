"""Email sign-in (auth.py, aws_lambda.api, `corvo cloud user`): JWTs checked against a
mocked JWKS, the email → courses map, and the CLI against moto's Cognito."""

import json
import time

import boto3
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from moto import mock_aws
from typer.testing import CliRunner

from corvo import auth
from corvo.storage import LocalStorage
from tests.test_listened import BUCKET, REGION, aws, web  # noqa: F401 (fixtures)

POOL = "us-east-2_TestPool1"
CLIENT = "page-client-id"
ISSUER = f"https://cognito-idp.us-east-2.amazonaws.com/{POOL}"
KID = "key-1"


def _key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING = _key()
OTHER = _key()


def _jwks(*pairs):
    keys = []
    for kid, private in pairs:
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
        keys.append({**jwk, "kid": kid, "alg": "RS256", "use": "sig"})
    return {"keys": keys}


def _token(key=SIGNING, kid=KID, use="id", **overrides):
    now = int(time.time())
    claims = {
        "sub": "sub-alex",
        "iss": ISSUER,
        "iat": now,
        "exp": now + 3600,
        "token_use": use,
        "auth_time": now,
    }
    if use == "id":
        claims |= {"aud": CLIENT, "email": "admin@example.com", "email_verified": True}
    else:
        claims |= {"client_id": CLIENT, "username": "sub-alex", "scope": "aws.cognito.signin"}
    claims |= overrides
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


@pytest.fixture
def verifier():
    fetched = []

    def fetch(url):
        fetched.append(url)
        return _jwks((KID, SIGNING))

    v = auth.CognitoVerifier("us-east-2", POOL, CLIENT, fetch=fetch)
    v.fetched = fetched  # type: ignore[attr-defined]
    return v


# -- token checks ------------------------------------------------------------------


def test_accepts_id_and_access_tokens_and_caches_the_keys(verifier):
    claims = verifier.verify(_token())
    assert claims["email"] == "admin@example.com" and claims["token_use"] == "id"
    assert verifier.verify(_token(use="access"))["client_id"] == CLIENT
    assert verifier.fetched == [f"{ISSUER}/.well-known/jwks.json"]  # once


@pytest.mark.parametrize(
    "token, why",
    [
        (_token(exp=int(time.time()) - 120), "expired"),
        (_token(aud="someone-elses-client"), "another app client"),
        (_token(use="access", client_id="someone-elses-client"), "another app client"),
        (_token(iss="https://cognito-idp.us-east-2.amazonaws.com/us-east-2_Other"), "bad token"),
        (_token(key=OTHER), "bad token"),  # right kid, wrong key
        (_token(kid="key-2"), "unknown key"),
        (_token(use="refresh"), "token_use"),
        (_token(token_use=None), "bad token"),  # required claim missing
        ("not.a.jwt", "not a token"),
    ],
)
def test_rejects(verifier, token, why):
    with pytest.raises(auth.AuthError, match=why):
        verifier.verify(token)


def test_rejects_unsigned_and_symmetric_tokens(verifier):
    claims = jwt.decode(_token(), options={"verify_signature": False})
    unsigned = jwt.encode(claims, None, algorithm="none", headers={"kid": KID})
    # HS256 "signed" with the public key, the classic algorithm-confusion attack.
    hs = jwt.api_jws.PyJWS(algorithms=["HS256"]).encode(
        json.dumps(claims).encode(), b"s" * 32, algorithm="HS256", headers={"kid": KID}
    )
    for token in (unsigned, hs):
        with pytest.raises(auth.AuthError, match="algorithm"):
            verifier.verify(token)


def test_unknown_key_refetches_at_most_every_few_minutes():
    clock = [1000.0]
    calls = []

    def fetch(url):
        calls.append(clock[0])
        return _jwks((KID, SIGNING)) if len(calls) == 1 else _jwks((KID, SIGNING), ("k2", OTHER))

    v = auth.CognitoVerifier("us-east-2", POOL, CLIENT, fetch=fetch, now=lambda: clock[0])
    v.verify(_token())
    with pytest.raises(auth.AuthError, match="unknown key"):
        v.verify(_token(key=OTHER, kid="k2"))
    assert len(calls) == 1  # just fetched; a made-up kid can't make us hammer the JWKS
    clock[0] += auth.JWKS_RETRY_S + 1
    assert v.verify(_token(key=OTHER, kid="k2"))["sub"] == "sub-alex"  # key rotation
    assert len(calls) == 2


# -- the email → courses map -------------------------------------------------------


def test_courses_follow_the_users_file(tmp_path):
    store = LocalStorage(tmp_path)
    claims = jwt.decode(_token(), options={"verify_signature": False})
    access = jwt.decode(_token(use="access"), options={"verify_signature": False})
    assert auth.courses_for(store, claims) == []  # unmapped

    auth.write_user(store, "admin@example.com ", ["alex-zh", "alex-es"], sub="sub-alex")
    assert store.exists("users/admin@example.com.json")
    assert auth.courses_for(store, claims) == ["alex-es", "alex-zh"]
    assert auth.courses_for(store, access) == ["alex-es", "alex-zh"]  # by sub

    assert auth.courses_for(store, {**claims, "email_verified": False}) == []
    assert auth.courses_for(store, {**claims, "email_verified": "true"}) == ["alex-es", "alex-zh"]
    assert auth.courses_for(store, {**claims, "sub": "a-recreated-user"}) == []
    assert auth.courses_for(store, {**access, "sub": "someone-else"}) == []
    assert auth.courses_for(store, {**claims, "email": "../users/x"}) == []

    assert [u["email"] for u in auth.list_users(store)] == ["admin@example.com"]
    auth.delete_user(store, "admin@example.com")
    assert auth.courses_for(store, claims) == []
    with pytest.raises(ValueError):
        auth.normalize_email("no-at-sign")


# -- the API Lambda ----------------------------------------------------------------


@pytest.fixture
def signed_in(web, monkeypatch):  # noqa: F811
    from corvo import aws_lambda

    call, tokens, queued, store = web
    monkeypatch.setenv("COMENIUS_USER_POOL_ID", POOL)
    monkeypatch.setenv("COMENIUS_CLIENT_ID", CLIENT)
    v = auth.CognitoVerifier("us-east-2", POOL, CLIENT, fetch=lambda url: _jwks((KID, SIGNING)))
    monkeypatch.setattr(aws_lambda, "_verifier", v)
    auth.write_user(store, "admin@example.com", ["alex-es", "alex-zh"], sub="sub-alex")
    return call, tokens, queued, store


def test_page_carries_the_sign_in_settings(signed_in):
    call, *_ = signed_in
    for path in ("/", "/c/alex-es"):
        status, body = call("GET", path)
        assert status == 200 and 'autocomplete="one-time-code"' in body
        assert f'"clientId": "{CLIENT}"' in body and "/*AUTH*/null" not in body


def test_me_lists_the_courses_a_sign_in_opens(signed_in):
    call, tokens, *_ = signed_in
    status, body = call("GET", "/me", _token())
    # alex-zh is in the map but not deployed in this bundle, so it's left out.
    assert status == 200
    assert body == {
        "email": "admin@example.com",
        "courses": [{"course": "alex-es", "title": "Corvo"}],
        "can_create": False,
        "via": "cognito",
    }

    assert call("GET", "/me")[0] == 401
    assert call("GET", "/me", tokens["alex-es"])[0] == 401  # course tokens don't name a person
    assert call("GET", "/me", _token(exp=int(time.time()) - 120))[0] == 401
    assert call("GET", "/me", _token(aud="other"))[0] == 401
    unmapped = _token(email="stranger@example.com", sub="sub-stranger")
    assert call("GET", "/me", unmapped) == (403, {"error": "no courses for this sign-in"})


def test_signed_in_lessons_and_listened_marks_only_for_mapped_courses(signed_in):
    call, tokens, queued, store = signed_in
    status, body = call("GET", "/courses/alex-es/lessons", _token())
    assert status == 200 and [x["id"] for x in body["lessons"]] == ["es-0001"]
    status, body = call("POST", "/courses/alex-es/heard", _token(), {"lesson": "es-0001"})
    assert status == 200 and body["heard"] is True
    assert call("GET", "/courses/alex-es/lessons", _token())[1]["lessons"][0]["heard"] is True

    # learner-es exists but isn't Alex's; expired, wrong-client, and unmapped tokens get nothing.
    assert call("GET", "/courses/learner-es/lessons", _token())[0] == 403
    assert call("GET", "/courses/alex-es/lessons", _token(exp=int(time.time()) - 120))[0] == 401
    assert call("GET", "/courses/alex-es/lessons", _token(aud="other"))[0] == 401
    stranger = _token(email="stranger@example.com", sub="sub-stranger")
    assert call("GET", "/courses/alex-es/lessons", stranger)[0] == 403
    assert call("POST", "/courses/learner-es/heard", _token(), {"lesson": "es-0001"})[0] == 403

    # The private links keep working alongside.
    assert call("GET", "/courses/learner-es/lessons", tokens["learner-es"])[0] == 200
    assert call("GET", "/courses/learner-es/lessons", tokens["alex-es"])[0] == 401


def test_without_a_user_pool_only_links_work(web, monkeypatch):  # noqa: F811
    from corvo import aws_lambda

    call, tokens, *_ = web
    monkeypatch.delenv("COMENIUS_USER_POOL_ID", raising=False)
    monkeypatch.setattr(aws_lambda, "_verifier", None)
    assert "const AUTH = null;" in call("GET", "/")[1]
    assert call("GET", "/me", _token())[0] == 403
    assert call("GET", "/courses/alex-es/lessons", tokens["alex-es"])[0] == 200


# -- `corvo cloud user` -----------------------------------------------------------


@pytest.fixture
def cli(tmp_path, monkeypatch):
    from corvo import cli as cli_mod

    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    for name in ("alex-es", "alex-zh"):
        (tmp_path / "courses" / name).mkdir(parents=True)
        (tmp_path / "courses" / name / "course.toml").write_text('lang = "es"\n')
    (tmp_path / "corvo.toml").write_text(
        f'default_course = "alex-es"\n[storage]\nurl = "{tmp_path / "data"}"\n'
    )
    monkeypatch.chdir(tmp_path)
    with mock_aws():
        idp = boto3.client("cognito-idp", region_name="us-east-2")
        pool = idp.create_user_pool(PoolName="learners", UsernameAttributes=["email"])
        pool_id = pool["UserPool"]["Id"]

        def run(*args):
            result = CliRunner().invoke(cli_mod.app, ["cloud", "user", *args])
            return result.exit_code, result.output

        yield run, idp, pool_id, LocalStorage(tmp_path / "data")


def test_user_add_list_remove(cli):
    run, idp, pool_id, store = cli
    code, out = run("add", "admin@example.com", "--course", "alex-es", "--pool-id", pool_id)
    assert code == 0, out
    assert "Added admin@example.com: alex-es" in out
    user = idp.admin_get_user(UserPoolId=pool_id, Username="admin@example.com")
    attrs = {a["Name"]: a["Value"] for a in user["UserAttributes"]}
    assert user["UserStatus"] == "CONFIRMED" and attrs["email_verified"] == "true"
    record = auth.read_user(store, "admin@example.com")
    assert record == {"email": "admin@example.com", "courses": ["alex-es"], "sub": attrs["sub"]}

    # Adding again adds courses (the pool id is remembered now).
    code, out = run("add", "admin@example.com", "--course", "alex-zh")
    assert code == 0 and "Updated admin@example.com: alex-es, alex-zh" in out
    assert run("add", "x@example.com", "--course", "nope", "--pool-id", pool_id)[0] != 0

    assert run("list")[1].strip() == "admin@example.com: alex-es, alex-zh"
    assert run("remove", "admin@example.com", "--course", "alex-zh")[1].strip() == (
        "admin@example.com: alex-es"
    )
    code, out = run("remove", "admin@example.com")
    assert code == 0 and "Removed admin@example.com." in out
    assert auth.read_user(store, "admin@example.com") is None
    with pytest.raises(idp.exceptions.UserNotFoundException):
        idp.admin_get_user(UserPoolId=pool_id, Username="admin@example.com")
    assert "No users yet" in run("list")[1]


def test_sign_in_email_trigger_words_the_code():
    """infra/stack.py's inline Cognito trigger (kept runnable without CDK installed)."""
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent / "infra" / "stack.py").read_text()
    tree = ast.parse(source)
    code = next(
        n.value.value
        for n in tree.body
        if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "SIGN_IN_EMAIL"
    )
    scope: dict = {}
    exec(code, scope)
    event = {
        "triggerSource": "CustomMessage_ForgotPassword",
        "request": {"codeParameter": "{####}"},
        "response": {},
    }
    out = scope["handler"](event, None)["response"]
    assert "{####}" in out["emailMessage"] and "sign-in code" in out["emailSubject"]
    other = {"triggerSource": "CustomMessage_AdminCreateUser", "request": {}, "response": {}}
    assert scope["handler"](other, None)["response"] == {}
