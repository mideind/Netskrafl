"""

    Tests for the Limited Login branch of the /oauth_fb route (auth.py)
    Copyright © 2026 Miðeind ehf.

    The iOS apps log in via Facebook with a Limited Login token, a JWT
    signed with one of Facebook's keys. Facebook replaces its signing key
    regularly, so these tests verify that the key is chosen by the id in
    the token's header, and that a key which appears after the key set
    was read is found.

    Facebook's key set and the user lookup are stubbed, so these tests
    touch neither the network nor the database.

"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import io
import json
import time
import urllib.request

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from werkzeug.test import TestResponse

import auth
from skrafluser import UserLoginDict
from utils import CustomClient

APP_ID = "1234567890"
NONCE = "a-nonce"
FB_USER = "10203040506070809"

ULD: UserLoginDict = {
    "user_id": "test-user-id-42",
    "nickname": "player",
    "account": "fb:" + FB_USER,
    "locale": "is_IS",
    "new": False,
    "token": "session-token",
    "expires": None,
    "firebase_api_key": "",
}


class SigningKey:
    """A signing key as Facebook would have it: the private key,
    its id and its public half in JWK form"""

    def __init__(self, kid: str) -> None:
        self.kid = kid
        self.private_key = rsa.generate_private_key(
            public_exponent=65537, key_size=2048
        )
        jwk: Dict[str, Any] = json.loads(
            RSAAlgorithm.to_jwk(self.private_key.public_key())
        )
        self.jwk: Dict[str, Any] = dict(jwk, kid=kid, alg="RS256", use="sig")

    def token(
        self,
        *,
        sub: str = FB_USER,
        nonce: str = NONCE,
        aud: str = APP_ID,
        expires_in: int = 3600,
    ) -> str:
        """Return a Limited Login token signed with this key"""
        now = int(time.time())
        claims: Dict[str, Any] = dict(
            iss="https://www.facebook.com",
            aud=aud,
            sub=sub,
            nonce=nonce,
            iat=now - 10,
            exp=now + expires_in,
        )
        return jwt.encode(
            claims, self.private_key, algorithm="RS256", headers={"kid": self.kid}
        )


class FakeKeySet:
    """Facebook's key set, held in memory and served in place of
    the real one; counts how often it is read"""

    def __init__(self, keys: List[SigningKey]) -> None:
        self.keys = keys
        self.fetches = 0

    def urlopen(self, request: urllib.request.Request, **kwargs: Any) -> io.BytesIO:
        assert request.full_url == auth.FACEBOOK_JWT_ENDPOINT
        self.fetches += 1
        jwk_set: Dict[str, Any] = {"keys": [key.jwk for key in self.keys]}
        return io.BytesIO(json.dumps(jwk_set).encode("utf-8"))


@pytest.fixture(scope="module")
def keys() -> List[SigningKey]:
    """Three signing keys, generated once (key generation is slow)"""
    return [SigningKey(f"key-{i}") for i in range(3)]


@pytest.fixture
def key_set(monkeypatch: pytest.MonkeyPatch, keys: List[SigningKey]) -> FakeKeySet:
    """Facebook's key set as [key-0, key-1] behind a key client that has
    not read it yet, with the app settings and the user lookup stubbed"""
    fake = FakeKeySet(keys[0:2])
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
    monkeypatch.setattr(
        auth,
        "facebook_key_client",
        jwt.PyJWKClient(auth.FACEBOOK_JWT_ENDPOINT, lifespan=3600),
    )
    monkeypatch.setattr(auth, "FACEBOOK_APP_ID", {"mideind": APP_ID})
    monkeypatch.setattr(auth, "FACEBOOK_APP_SECRET", {"mideind": "not-used"})
    monkeypatch.setattr(auth, "FACEBOOK_NONCE", NONCE)
    monkeypatch.setattr(
        auth.User, "login_by_account", lambda *args, **kwargs: dict(ULD)
    )
    return fake


def post_login(
    client: CustomClient, token: str, user_id: Optional[str] = FB_USER
) -> TestResponse:
    return client.post(
        "/oauth_fb",
        json=dict(
            user=dict(
                id=user_id,
                email="player@example.com",
                full_name="Player",
                image="",
                token=token,
            ),
            clientType="ios",
            locale="is_IS",
            provider="mideind",
            isLimitedLogin=True,
        ),
    )


def assert_accepted(resp: TestResponse) -> None:
    assert resp.status_code == 200
    assert resp.json is not None
    assert resp.json["status"] == "success"
    assert resp.json["method"] == "Facebook"


def assert_refused(resp: TestResponse, msg: str) -> None:
    assert resp.status_code == 401
    assert resp.json is not None
    assert resp.json["status"] == "invalid"
    assert resp.json["msg"] == msg


def test_token_signed_with_any_published_key_is_accepted(
    client: CustomClient, key_set: FakeKeySet, keys: List[SigningKey]
) -> None:
    # The key is chosen by its id, not by its place in the key set
    assert_accepted(post_login(client, keys[1].token()))
    assert_accepted(post_login(client, keys[0].token()))
    # The key set was read once and then kept
    assert key_set.fetches == 1


def test_key_published_after_the_key_set_was_read_is_found(
    client: CustomClient, key_set: FakeKeySet, keys: List[SigningKey]
) -> None:
    assert_accepted(post_login(client, keys[0].token()))
    assert key_set.fetches == 1
    # Facebook changes keys: the new one comes first, the oldest one goes
    key_set.keys = [keys[2], keys[0]]
    assert_accepted(post_login(client, keys[2].token()))
    assert key_set.fetches == 2
    # A token signed with the previous key is still good
    assert_accepted(post_login(client, keys[0].token()))
    assert key_set.fetches == 2


def test_token_signed_with_a_withdrawn_key_is_refused(
    client: CustomClient,
    key_set: FakeKeySet,
    keys: List[SigningKey],
    caplog: pytest.LogCaptureFixture,
) -> None:
    resp = post_login(client, keys[2].token())
    assert_refused(resp, "Unable to obtain Facebook signing key")
    # The refusal is noted in the log, as a warning
    assert any(
        "Unable to obtain Facebook signing key" in r.getMessage()
        and r.levelname == "WARNING"
        for r in caplog.records
    )


def test_token_with_a_forged_signature_is_refused(
    client: CustomClient, key_set: FakeKeySet, keys: List[SigningKey]
) -> None:
    # Signed with another key than the one whose id the token carries
    forged = jwt.encode(
        dict(aud=APP_ID, sub=FB_USER, nonce=NONCE, exp=int(time.time()) + 3600),
        keys[2].private_key,
        algorithm="RS256",
        headers={"kid": keys[0].kid},
    )
    assert_refused(post_login(client, forged), "Invalid Facebook token")


def test_claims_are_still_checked(
    client: CustomClient, key_set: FakeKeySet, keys: List[SigningKey]
) -> None:
    key = keys[0]
    assert_refused(
        post_login(client, key.token(aud="another-app")), "Invalid Facebook token"
    )
    assert_refused(
        post_login(client, key.token(nonce="another-nonce")),
        "Invalid Facebook nonce in token",
    )
    assert_refused(
        post_login(client, key.token(sub="another-user")),
        "Wrong user id in Facebook token",
    )
    assert_refused(post_login(client, key.token(expires_in=-60)), "Token has expired")
    assert_refused(post_login(client, "not-a-token"), "Invalid Facebook token")

