"""

    Tests for the renewal of login tokens at /oauth_explo
    Copyright © 2026 Miðeind ehf.

    A client that signs in with a login token that is more than a day old
    is handed a new one that lasts 30 days from then, but no token lasts
    longer than a year from the sign-in that it stems from
    (renewed_login_token() in skrafluser.py).

"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Optional, cast

from datetime import UTC, datetime, timedelta
import uuid

import jwt
import pytest

import main
import skrafluser
from skrafluser import (
    CURRENT_KID,
    DEFAULT_TOKEN_LIFETIME,
    JWT_ALGORITHM,
    JWT_AUDIENCE,
    TOKEN_RENEWAL_AGE,
    TOKEN_RENEWAL_CAP,
    JWTClaims,
    renewed_login_token,
    verify_token,
)
from config import PROJECT_ID, TOKEN_SECRET
from utils import CustomClient

USER_ID = "token-renewal-test-user"
DAY = timedelta(days=1)


def whole_seconds(t: datetime) -> datetime:
    """Token times are whole seconds"""
    return t.replace(microsecond=0)


def make_token(
    *,
    now: datetime,
    age: timedelta,
    expires_in: Optional[timedelta] = None,
    auth_age: Optional[timedelta] = None,
    user_id: str = USER_ID,
    overrides: Optional[Dict[str, Any]] = None,
    drop: Iterable[str] = (),
) -> str:
    """Create a login token as the backend issues them, as it would look
    at the given time: issued age ago and, if auth_age is given, a renewed
    token that stems from a sign-in that long ago. Without expires_in, the
    token has the full lifetime from its issue."""
    issued = now - age
    exp = issued + DEFAULT_TOKEN_LIFETIME if expires_in is None else now + expires_in
    payload: Dict[str, Any] = {
        "iss": PROJECT_ID,
        "sub": user_id,
        "exp": exp,
        "iat": issued,
        "nbf": issued,
        "jti": str(uuid.uuid4()),
        "aud": JWT_AUDIENCE,
    }
    if auth_age is not None:
        payload["auth_time"] = int((now - auth_age).timestamp())
    if overrides:
        payload.update(overrides)
    for key in drop:
        del payload[key]
    return jwt.encode(
        payload, TOKEN_SECRET, algorithm=JWT_ALGORITHM, headers={"kid": CURRENT_KID}
    )


def claims_of(token: str) -> JWTClaims:
    """The claims of a token that must be valid"""
    claims = verify_token(token)
    assert claims is not None
    return claims


@pytest.fixture
def now() -> datetime:
    return whole_seconds(datetime.now(UTC))


def test_recent_token_is_kept(now: datetime) -> None:
    for age in (timedelta(0), timedelta(hours=1), TOKEN_RENEWAL_AGE - timedelta(minutes=1)):
        claims = claims_of(make_token(now=now, age=age))
        assert renewed_login_token(claims, now) is None


def test_older_token_is_renewed_for_a_full_lifetime(now: datetime) -> None:
    old = make_token(now=now, age=2 * DAY)
    old_claims = claims_of(old)
    renewal = renewed_login_token(old_claims, now)
    assert renewal is not None
    token, expires = renewal
    assert token != old
    assert expires == now + DEFAULT_TOKEN_LIFETIME
    # The new token is a login token in its own right, for the same user
    claims = claims_of(token)
    assert claims.get("sub") == USER_ID
    assert claims.get("exp") == int(expires.timestamp())
    assert claims.get("iat") == int(now.timestamp())
    assert claims.get("jti") != old_claims.get("jti")
    assert jwt.get_unverified_header(token)["kid"] == CURRENT_KID
    # ...and it remembers when the user signed in: the issue time of
    # the token that came from the sign-in
    assert claims.get("auth_time") == int((now - 2 * DAY).timestamp())


def test_sign_in_time_travels_along_the_chain(now: datetime) -> None:
    # A token that is itself a renewal, of a sign-in 100 days ago
    claims = claims_of(make_token(now=now, age=3 * DAY, auth_age=100 * DAY))
    renewal = renewed_login_token(claims, now)
    assert renewal is not None
    token, expires = renewal
    assert expires == now + DEFAULT_TOKEN_LIFETIME
    assert claims_of(token).get("auth_time") == int((now - 100 * DAY).timestamp())


def test_renewal_stops_at_the_cap(now: datetime) -> None:
    # Ten days before the cap, a token that expires in five days
    # is renewed until the cap, not for a full lifetime
    auth_age = TOKEN_RENEWAL_CAP - 10 * DAY
    claims = claims_of(
        make_token(now=now, age=25 * DAY, auth_age=auth_age)
    )
    renewal = renewed_login_token(claims, now)
    assert renewal is not None
    token, expires = renewal
    assert expires == now + 10 * DAY
    assert expires == now - auth_age + TOKEN_RENEWAL_CAP
    assert claims_of(token).get("exp") == int(expires.timestamp())


def test_token_that_lasts_until_the_cap_is_kept(now: datetime) -> None:
    # The token already lasts until the cap: nothing to gain
    claims = claims_of(
        make_token(
            now=now,
            age=2 * DAY,
            expires_in=10 * DAY,
            auth_age=TOKEN_RENEWAL_CAP - 10 * DAY,
        )
    )
    assert renewed_login_token(claims, now) is None


def test_no_login_lasts_beyond_the_cap(now: datetime) -> None:
    """Follow a client that signs in every day: its tokens are renewed
    daily, and the last one expires exactly at the cap"""
    signed_in = now
    token = make_token(now=now, age=timedelta(0))
    expires = now + DEFAULT_TOKEN_LIFETIME
    renewals = 0
    t = now

    def claims_at(token: str) -> JWTClaims:
        # Decode without the time checks: the tokens are from the future
        payload: Dict[str, Any] = jwt.decode(
            token,
            TOKEN_SECRET,
            algorithms=[JWT_ALGORITHM],
            audience=JWT_AUDIENCE,
            options={"verify_exp": False, "verify_nbf": False, "verify_iat": False},
        )
        return cast(JWTClaims, payload)

    while t < expires:
        renewal = renewed_login_token(claims_at(token), t)
        if renewal is not None:
            token, expires = renewal
            renewals += 1
            assert expires <= signed_in + TOKEN_RENEWAL_CAP
        t += DAY
    assert expires == signed_in + TOKEN_RENEWAL_CAP
    # Renewed daily, from the day after the sign-in until
    # a full lifetime before the cap
    assert renewals == (TOKEN_RENEWAL_CAP - DEFAULT_TOKEN_LIFETIME) // DAY


def test_token_without_issue_time_is_kept(now: datetime) -> None:
    claims = claims_of(make_token(now=now, age=2 * DAY, drop=("iat",)))
    assert renewed_login_token(claims, now) is None


def test_no_renewal_on_netskrafl(now: datetime, monkeypatch: pytest.MonkeyPatch) -> None:
    claims = claims_of(make_token(now=now, age=2 * DAY))
    monkeypatch.setattr(skrafluser, "NETSKRAFL", True)
    assert renewed_login_token(claims, now) is None


def test_malformed_sign_in_time_is_refused(now: datetime) -> None:
    for bad in ("yesterday", True, [1], {"t": 1}):
        token = make_token(now=now, age=2 * DAY, overrides={"auth_time": bad})
        assert verify_token(token) is None


# The endpoint itself. In test mode /oauth_explo takes the user id straight
# from the request; these tests switch that off, to sign in with real tokens.


@pytest.fixture
def real_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(main.app.config, "TESTING", False)


def sign_in(client: CustomClient, token: str) -> Dict[str, Any]:
    resp = client.post("/oauth_explo", data={"token": token, "clientType": "web"})
    assert resp.status_code == 200
    j: Optional[Dict[str, Any]] = resp.json
    assert j is not None
    assert j.get("status") == "success"
    return j


def test_endpoint_renews_an_older_token(
    client: CustomClient, u1: str, real_tokens: None
) -> None:
    now = whole_seconds(datetime.now(UTC))
    old = make_token(now=now, age=2 * DAY, user_id=u1)
    j = sign_in(client, old)
    assert j.get("user_id") == u1
    assert j.get("method") == "Explo"
    token: str = j.get("token", "")
    assert token and token != old
    # The new token comes with its expiry time, a full lifetime from now
    expires = datetime.fromisoformat(j.get("expires") or "")
    assert abs(expires - (now + DEFAULT_TOKEN_LIFETIME)) < timedelta(minutes=1)
    claims = claims_of(token)
    assert claims.get("sub") == u1
    assert claims.get("exp") == int(expires.timestamp())
    assert claims.get("auth_time") == int((now - 2 * DAY).timestamp())
    # The session is established as with any login by token
    resp = client.post("/firebase_token")
    assert resp.status_code == 200
    # The new token signs the client in, and being recent, it is kept
    j = sign_in(client, token)
    assert j.get("user_id") == u1
    assert j.get("token") == token
    assert j.get("expires") is None
    # A client that ignores the new token carries on with the old one
    j = sign_in(client, old)
    assert j.get("user_id") == u1


def test_endpoint_keeps_a_recent_token(
    client: CustomClient, u1: str, real_tokens: None
) -> None:
    now = whole_seconds(datetime.now(UTC))
    token = make_token(now=now, age=timedelta(hours=2), user_id=u1)
    j = sign_in(client, token)
    assert j.get("user_id") == u1
    assert j.get("token") == token
    assert j.get("expires") is None


def test_endpoint_refuses_an_expired_token(
    client: CustomClient, u1: str, real_tokens: None
) -> None:
    now = whole_seconds(datetime.now(UTC))
    token = make_token(now=now, age=DEFAULT_TOKEN_LIFETIME + DAY, user_id=u1)
    resp = client.post("/oauth_explo", data={"token": token, "clientType": "web"})
    assert resp.status_code == 401

