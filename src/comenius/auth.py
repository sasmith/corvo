"""Email sign-in for the lesson page: Cognito tokens, and which courses each person opens.

The stack's Cognito user pool (infra/stack.py) holds one user per learner, made by
`comenius cloud user add`; nobody can sign up. The page signs in with an emailed
6-digit code and sends the resulting ID token as `Authorization: Bearer <jwt>`.
The Web Lambda checks the token here, against the pool's published signing keys
(JWKS), issuer, client id, and expiry, then looks the person up in storage:

- `users/<email>.json`   {"email": ..., "sub": ..., "courses": ["alex-es", "alex-zh"]}

A valid token for someone with no file (or without the course) gets nothing. Course
token links (`/c/<course>#t=<token>`, listened.py) keep working alongside.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .storage import Storage

USERS = "users"
LEEWAY_S = 30  # clock skew allowed on exp / iat
JWKS_RETRY_S = 300  # an unknown key id refetches the keys at most this often


class AuthError(Exception):
    """The token isn't acceptable (bad signature, expired, wrong pool or client, ...)."""


def looks_like_jwt(value: str) -> bool:
    return value.startswith("eyJ") and value.count(".") == 2


def issuer(region: str, pool_id: str) -> str:
    return f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"


def _fetch_jwks(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=5) as r:  # noqa: S310 (fixed https URL)
        return json.loads(r.read())


@dataclass
class CognitoVerifier:
    """Checks Cognito ID and access tokens for one user pool and app client."""

    region: str
    pool_id: str
    client_id: str
    fetch: Callable[[str], dict[str, Any]] = _fetch_jwks
    now: Callable[[], float] = time.time
    _keys: dict[str, Any] = field(default_factory=dict, repr=False)
    _fetched_at: float = field(default=0.0, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def issuer(self) -> str:
        return issuer(self.region, self.pool_id)

    def _key(self, kid: str) -> Any:
        import jwt

        with self._lock:
            stale = self.now() - self._fetched_at > JWKS_RETRY_S
            if kid not in self._keys and (stale or not self._fetched_at):
                jwks = self.fetch(f"{self.issuer}/.well-known/jwks.json")
                self._keys = {
                    k["kid"]: jwt.PyJWK(k, algorithm="RS256").key
                    for k in jwks.get("keys", [])
                    if k.get("kty") == "RSA" and "kid" in k
                }
                self._fetched_at = self.now()
            if kid not in self._keys:
                raise AuthError("token signed with an unknown key")
            return self._keys[kid]

    def verify(self, token: str) -> dict[str, Any]:
        """The token's claims, if Cognito signed it for this pool and client and it's live."""
        import jwt

        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as e:
            raise AuthError(f"not a token: {e}") from None
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise AuthError("unexpected token algorithm")
        key = self._key(header["kid"])
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=self.issuer,
                leeway=LEEWAY_S,
                # aud is only in ID tokens; it's checked below with client_id.
                options={"require": ["exp", "iat", "iss", "sub", "token_use"], "verify_aud": False},
            )
        except jwt.ExpiredSignatureError:
            raise AuthError("token expired") from None
        except jwt.PyJWTError as e:
            raise AuthError(f"bad token: {e}") from None
        use = claims.get("token_use")
        client = claims.get("aud") if use == "id" else claims.get("client_id")
        if use not in ("id", "access"):
            raise AuthError(f"unexpected token_use {use!r}")
        if client != self.client_id:
            raise AuthError("token is for another app client")
        return claims


# -- who may open which course ------------------------------------------------------


def normalize_email(email: str) -> str:
    email = email.strip().lower()
    if "@" not in email or "/" in email or email.startswith(".") or len(email) > 254:
        raise ValueError(f"not an email address: {email!r}")
    return email


def user_key(email: str) -> str:
    return f"{USERS}/{normalize_email(email)}.json"


def read_user(store: Storage, email: str) -> dict[str, Any] | None:
    data = store.get(user_key(email))
    return json.loads(data) if data else None


def write_user(store: Storage, email: str, courses: list[str], sub: str | None = None) -> dict:
    record = {"email": normalize_email(email), "courses": sorted(set(courses))}
    if sub:
        record["sub"] = sub
    store.put(user_key(email), json.dumps(record, indent=2).encode())
    return record


def delete_user(store: Storage, email: str) -> None:
    store.delete(user_key(email))


def list_users(store: Storage) -> list[dict[str, Any]]:
    out = []
    for key in store.keys(f"{USERS}/"):
        if key.endswith(".json") and (data := store.get(key)):
            out.append(json.loads(data))
    return sorted(out, key=lambda u: u["email"])


def user_for(store: Storage, claims: dict[str, Any]) -> dict[str, Any] | None:
    """The user record for verified claims: by email (ID tokens), else by sub (access)."""
    if claims.get("token_use") == "id":
        if str(claims.get("email_verified")).lower() != "true" or not claims.get("email"):
            return None
        try:
            user = read_user(store, claims["email"])
        except ValueError:
            return None
        # A recreated pool user (new sub) is the same person only via the CLI.
        if user and user.get("sub") and user["sub"] != claims["sub"]:
            return None
        return user
    for user in list_users(store):  # access tokens carry no email; there are few users
        if user.get("sub") == claims.get("sub"):
            return user
    return None


def courses_for(store: Storage, claims: dict[str, Any]) -> list[str]:
    user = user_for(store, claims)
    return list(user["courses"]) if user else []
