"""
Tests of the warm-up game token (src/warmup.py): the round trip, and the
refusal of tokens that are malformed, changed, expired, of an unknown
version, or login tokens; and the refusal of a warm-up token as a login
token. No database and no HTTP are involved.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from typing import Any, Dict

import pytest

import warmup
from warmup import (
    TOKEN_EXPIRED,
    TOKEN_INVALID,
    TOKEN_VERSION_ERR,
    TokenError,
    WarmupGame,
    decode_token,
    encode_token,
    find_hint,
    game_from_token,
    game_token,
    process_move,
)
from config import TOKEN_SECRET
import skrafluser


def b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign(signed: str, key: bytes) -> str:
    return b64(hmac.new(key, signed.encode("ascii"), hashlib.sha256).digest())


def payload_of(token: str) -> Dict[str, Any]:
    return json.loads(unb64(token.split(".")[1]).decode("utf-8"))


def with_payload(token: str, payload: Dict[str, Any]) -> str:
    """Return the token with another payload but the original signature"""
    version, _, sig = token.split(".")
    body = b64(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    return f"{version}.{body}.{sig}"


def refused(token: Any) -> str:
    """Return the error code with which the token is refused"""
    with pytest.raises(TokenError) as e:
        decode_token(token)
    return e.value.code


@pytest.fixture
def game() -> WarmupGame:
    g = WarmupGame.start("is_IS", warmup.default_settings())
    for _ in range(2):
        hint = find_hint(g)
        process_move(g, hint["moves"] if hint else ["pass"], g.num_moves())
    return g


class TestRoundTrip:
    def test_round_trip(self, game: WarmupGame) -> None:
        token = game_token(game)
        assert token.startswith("w1.")
        assert decode_token(token) == game.data()
        rebuilt = game_from_token(token)
        game.last_move = None
        assert rebuilt.human_state() == game.human_state()

    def test_unicode_racks(self, game: WarmupGame) -> None:
        payload = payload_of(game_token(game))
        # Icelandic letters are kept as they are in the JSON
        assert payload["lc"] == "is_IS"
        assert payload["ir"] == [game.initial_racks[0], game.initial_racks[1]]

    def test_contents(self, game: WarmupGame) -> None:
        payload = payload_of(game_token(game))
        assert set(payload) == {"lc", "set", "ir", "mv", "exp"}
        assert payload["set"] == game.settings
        assert len(payload["mv"]) == 4
        for (coord, tiles, rack), mt in zip(payload["mv"], game.moves):
            assert game.state is not None
            assert (coord, tiles) == mt.move.summary(game.state)[0:2]
            assert rack == mt.rack

    def test_size_of_a_finished_game(self) -> None:
        g = WarmupGame.start("pl_PL", warmup.default_settings())
        while not g.is_over():
            hint = find_hint(g)
            process_move(g, hint["moves"] if hint else ["pass"], g.num_moves())
        token = game_token(g)
        assert len(token) < warmup.MAX_TOKEN_LENGTH // 2
        assert game_from_token(token).is_over()


class TestRefused:
    def test_malformed(self, game: WarmupGame) -> None:
        token = game_token(game)
        version, body, sig = token.split(".")
        for bad in (
            None,
            42,
            "",
            "w1",
            f"{version}.{body}",
            f"{token}.x",
            f"{version}.{body}.",
            f"{version}.{body}.!!!",
            f"{version}.***.{sig}",
            "x" * (warmup.MAX_TOKEN_LENGTH + 1),
        ):
            assert refused(bad) == TOKEN_INVALID, bad

    def test_too_long(self, game: WarmupGame) -> None:
        token = game_token(game)
        padded = token + "A" * (warmup.MAX_TOKEN_LENGTH + 1 - len(token))
        assert refused(padded) == TOKEN_INVALID

    def test_tampered_payload(self, game: WarmupGame) -> None:
        token = game_token(game)
        payload = payload_of(token)
        # A better rack for the human
        payload["ir"][0] = "??eeaas"
        assert refused(with_payload(token, payload)) == TOKEN_INVALID
        # A later expiry
        payload = payload_of(token)
        payload["exp"] += 1
        assert refused(with_payload(token, payload)) == TOKEN_INVALID
        # A weaker robot
        payload = payload_of(token)
        payload["set"]["robot"]["max_score"] = 0
        assert refused(with_payload(token, payload)) == TOKEN_INVALID

    def test_tampered_signature(self, game: WarmupGame) -> None:
        token = game_token(game)
        version, body, sig = token.split(".")
        flipped = sig[:-2] + ("A" if sig[-2] != "A" else "B") + sig[-1]
        assert refused(f"{version}.{body}.{flipped}") == TOKEN_INVALID

    def test_signed_with_the_login_key(self, game: WarmupGame) -> None:
        """A token signed with the login-token key instead is refused"""
        version, body, _ = game_token(game).split(".")
        signed = f"{version}.{body}"
        forged = f"{signed}.{sign(signed, TOKEN_SECRET.encode('utf-8'))}"
        assert refused(forged) == TOKEN_INVALID

    def test_expired(self, game: WarmupGame) -> None:
        now = datetime.now(UTC)
        old = encode_token(game.data(), now=now - timedelta(days=30, seconds=1))
        assert refused(old) == TOKEN_EXPIRED
        recent = encode_token(game.data(), now=now - timedelta(days=29, hours=23))
        assert decode_token(recent) == game.data()
        # Valid for 30 days after it was issued
        token = encode_token(game.data(), now=now)
        decode_token(token, now=now + timedelta(days=29, hours=23))
        with pytest.raises(TokenError) as e:
            decode_token(token, now=now + timedelta(days=30))
        assert e.value.code == TOKEN_EXPIRED

    def test_unknown_version(self, game: WarmupGame) -> None:
        _, body, sig = game_token(game).split(".")
        # A version of the warm-up token format that this server does not know,
        # whether or not it is signed with the current key
        assert refused(f"w2.{body}.{sig}") == TOKEN_VERSION_ERR
        assert refused(f"w2.{body}.{sign('w2.' + body, warmup._TOKEN_KEY)}") == (
            TOKEN_VERSION_ERR
        )
        # Not a warm-up token version at all
        assert refused(f"v1.{body}.{sig}") == TOKEN_INVALID

    def test_valid_signature_bad_contents(self) -> None:
        """A signed payload that is not a game is refused as invalid"""
        for payload in (
            [],
            {"lc": "is_IS"},
            {"lc": "de_DE", "set": {}, "ir": ["", ""], "mv": [], "exp": 2**40},
        ):
            body = b64(json.dumps(payload).encode("utf-8"))
            token = f"w1.{body}.{sign('w1.' + body, warmup._TOKEN_KEY)}"
            assert refused(token) == TOKEN_INVALID


class TestNotALoginToken:
    def login_token(self) -> str:
        uld = skrafluser.make_login_dict(
            user_id="warmup-token-test-user",
            nickname="Tester",
            account="anon:warmup-token-test-device",
            locale="en_US",
            new=False,
        )
        return uld["token"]

    def test_login_token_refused_as_warmup_token(self) -> None:
        token = self.login_token()
        # The login token itself is good
        assert skrafluser.verify_token(token) is not None
        assert refused(token) == TOKEN_INVALID

    def test_warmup_token_refused_as_login_token(self, game: WarmupGame) -> None:
        token = game_token(game)
        assert skrafluser.verify_token(token) is None

