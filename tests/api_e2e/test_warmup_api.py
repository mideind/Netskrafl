"""
End-to-end tests of the warm-up game endpoints (/warmup/...), through the
Flask test client.

The warm-up game is held by the client as a signed token; no call uses a
session, and none writes to the database. These tests play complete games
through the endpoints, check the refusals, the word check and the
suggested word, and compare the JSON of a warm-up game with that of a
normal robot game created through the existing API, so that a change to
the shape of the normal game fails a test here.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest
from flask.testing import FlaskClient

import warmup
from warmup import HUMAN, WarmupGame, game_token

from tests.api_e2e.conftest import AuthHelper, DatabaseVerifier, FirebaseMock

ConfigSetter = Callable[..., Dict[str, Any]]


def new_token(lc: str = "en_US", **settings: Any) -> str:
    """Return the token of a new warm-up game, started in-process"""
    s = warmup.default_settings()
    s.update(settings)  # type: ignore[typeddict-item]
    return game_token(WarmupGame.start(lc, s))


def post(client: FlaskClient, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """POST a JSON body to a warm-up endpoint and return the JSON reply"""
    response = client.post(path, json=body)
    assert response.status_code == 200, response.data
    data = response.get_json()
    assert isinstance(data, dict)
    return data


def human_moves(client: FlaskClient, token: str) -> List[str]:
    """The move strings of the suggested word, or a pass"""
    hint = post(client, "/warmup/hint", {"token": token})["hint"]
    return hint["moves"] if hint else ["pass"]


def play_move(
    client: FlaskClient, token: str, moves: List[str], mcount: int
) -> Dict[str, Any]:
    """Make a move that must be accepted; return the reply"""
    reply = post(
        client, "/warmup/move", {"token": token, "moves": moves, "mcount": mcount}
    )
    assert reply["ok"] is True
    assert reply["result"] in (0, 99), reply
    assert reply["token"]
    return reply


def play_game(client: FlaskClient, token: str) -> List[Dict[str, Any]]:
    """Play a warm-up game to the end through the endpoints"""
    replies: List[Dict[str, Any]] = []
    mcount = 0
    while True:
        reply = play_move(client, token, human_moves(client, token), mcount)
        replies.append(reply)
        token = reply["token"]
        mcount = reply["num_moves"]
        if reply["result"] == 99:
            return replies


def shape(value: Any) -> Any:
    """A structural signature of a JSON value: the keys of objects, the
    shape of the first element of lists and the types of scalars"""
    if isinstance(value, dict):
        return {k: shape(v) for k, v in value.items()}  # type: ignore[union-attr]
    if isinstance(value, list):
        return ["list"] + ([shape(value[0])] if value else [])  # type: ignore[index]
    if value is None:
        return "null"
    return type(value).__name__


def assert_same_shape(a: Any, b: Any, path: str = "") -> None:
    """Assert that two JSON values have the same structure. Empty lists
    match any list."""
    if isinstance(a, dict) or isinstance(b, dict):
        assert isinstance(a, dict) and isinstance(b, dict), path
        assert set(a) == set(b), f"{path}: {sorted(set(a) ^ set(b))}"
        for k in a:
            assert_same_shape(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, list) or isinstance(b, list):
        assert isinstance(a, list) and isinstance(b, list), path
        if a and b:
            assert_same_shape(a[0], b[0], f"{path}[0]")
    else:
        assert shape(a) == shape(b), f"{path}: {a!r} against {b!r}"


@pytest.mark.api_e2e
class TestState:
    def test_state(self, client: FlaskClient) -> None:
        token = new_token("is_IS")
        data = post(client, "/warmup/state", {"token": token})
        assert data["ok"] is True
        assert data["warmup"] == {"made": 0, "total": 5, "robot_level": 20}
        assert data["token"]
        game = data["game"]
        assert game["locale"] == "is_IS"
        assert game["board_type"] == "explo"
        assert game["player"] == HUMAN
        assert game["result"] == 0
        assert game["autoplayer"] == [False, True]
        assert game["userid"] == ["", None]
        assert game["nickname"][0] == "" and game["nickname"][1]
        assert game["fullname"][0] == "" and game["fullname"][1]
        assert len(game["rack"]) == 7
        assert game["num_moves"] == 0
        assert "elo_delta" not in game and "elo_now" not in game

    @pytest.mark.parametrize(
        "token,err",
        [
            (None, "invalid"),
            ("", "invalid"),
            ("garbage", "invalid"),
            ("w9.e30.AAAA", "version"),
        ],
    )
    def test_bad_token(self, client: FlaskClient, token: Optional[str], err: str) -> None:
        for path in ("/warmup/state", "/warmup/move", "/warmup/hint", "/warmup/wordcheck"):
            body = {"token": token, "moves": ["pass"], "mcount": 0, "words": ["a"]}
            assert post(client, path, body) == {"ok": False, "err": err}

    def test_expired_token(self, client: FlaskClient) -> None:
        from datetime import UTC, datetime, timedelta

        game = WarmupGame.start("en_US", warmup.default_settings())
        token = warmup.encode_token(game.data(), now=datetime.now(UTC) - timedelta(days=31))
        assert post(client, "/warmup/state", {"token": token}) == {
            "ok": False,
            "err": "expired",
        }

    def test_get_not_allowed(self, client: FlaskClient) -> None:
        assert client.get("/warmup/state").status_code == 405


@pytest.mark.api_e2e
class TestMove:
    def test_complete_game(self, client: FlaskClient, mock_firebase: FirebaseMock) -> None:
        token = new_token("en_US")
        mcount = 0
        made = 0
        replies: List[Dict[str, Any]] = []
        while True:
            reply = play_move(client, token, human_moves(client, token), mcount)
            made += 1
            assert reply["warmup"] == {"made": made, "total": 5, "robot_level": 20}
            assert reply["player"] == HUMAN
            replies.append(reply)
            token, mcount = reply["token"], reply["num_moves"]
            if reply["result"] == 99:
                break
            # The robot answered
            assert [p for p, _ in reply["newmoves"]] == [0, 1]
            assert mcount == 2 * made
        assert made == 5
        last = replies[-1]
        assert last["num_moves"] == 9
        # The human's last move, then the OVER entry, with no adjustments
        assert len(last["newmoves"]) == 2
        assert last["newmoves"][0][0] == 0
        assert last["newmoves"][1] == [1, ["", "OVER", 0]]
        # The scores are the sums of the move scores
        state = post(client, "/warmup/state", {"token": token})
        game = state["game"]
        assert game["result"] == 99
        entries = game["moves"] + game["newmoves"]
        for player in (0, 1):
            assert game["scores"][player] == sum(
                e[1][2] for e in entries if e[0] == player
            )
        assert game["racks"] and len(game["racks"]) == 2 + 9
        # A move in a finished game is refused, as by /submitmove
        reply = post(
            client, "/warmup/move", {"token": token, "moves": ["pass"], "mcount": 9}
        )
        assert reply == {"ok": True, "result": 16}
        # Nothing was sent through Firebase
        assert mock_firebase.messages == []
        assert mock_firebase.push_notifications == []

    def test_refused_move(self, client: FlaskClient) -> None:
        token = new_token("en_US")
        state = post(client, "/warmup/state", {"token": token})["game"]
        rack = [t for t, _ in state["rack"]]
        # Tiles not through the start square, and not a word
        reply = post(
            client,
            "/warmup/move",
            {"token": token, "moves": [f"A1={rack[0]}", f"B1={rack[1]}"], "mcount": 0},
        )
        assert reply["ok"] is True
        assert reply["result"] in (2, 7)
        assert "token" not in reply and "warmup" not in reply
        # Wrong move count
        reply = post(
            client, "/warmup/move", {"token": token, "moves": ["pass"], "mcount": 3}
        )
        assert reply == {"ok": True, "result": 13}
        # Resignation is not offered
        reply = post(
            client, "/warmup/move", {"token": token, "moves": ["rsgn"], "mcount": 0}
        )
        assert reply == {"ok": True, "result": 1, "msg": ""}
        # The token still works
        play_move(client, token, ["pass"], 0)

    def test_replayed_request(self, client: FlaskClient) -> None:
        token = new_token("is_IS")
        moves = human_moves(client, token)
        first = play_move(client, token, moves, 0)
        second = play_move(client, token, moves, 0)
        # Both are valid replies for the same position: the same human move,
        # and a robot answer (which may differ)
        assert first["newmoves"][0] == second["newmoves"][0]
        assert first["num_moves"] == second["num_moves"] == 2
        assert first["warmup"] == second["warmup"] == {"made": 1, "total": 5, "robot_level": 20}
        # The game goes on from either reply
        for reply in (first, second):
            play_move(client, reply["token"], ["pass"], 2)

    def test_state_after_moves(self, client: FlaskClient) -> None:
        token = new_token("pl_PL")
        replies: List[Dict[str, Any]] = []
        for mcount in (0, 2, 4):
            reply = play_move(client, token, human_moves(client, token), mcount)
            replies.append(reply)
            token = reply["token"]
        data = post(client, "/warmup/state", {"token": token})
        assert data["ok"] is True
        assert data["warmup"] == {"made": 3, "total": 5, "robot_level": 20}
        game = data["game"]
        last = replies[-1]
        assert game["num_moves"] == 6
        for key in ("scores", "rack", "bag", "progress", "result", "xchg"):
            assert game[key] == last[key], key
        # The full move list is the moves of all replies
        entries = game["moves"] + game["newmoves"]
        assert entries == [m for r in replies for m in r["newmoves"]]
        # A rebuilt game has no robot 'last move', as after loading a stored game
        assert "lastmove" not in game
        # The token from /warmup/state continues the same game
        reply = play_move(client, data["token"], ["pass"], 6)
        assert reply["warmup"] == {"made": 4, "total": 5, "robot_level": 20}

    def test_other_number_of_moves(self, client: FlaskClient) -> None:
        settings = warmup.default_settings()
        token = new_token("en_GB", moves=3, robot=settings["robot"])
        replies = play_game(client, token)
        assert len(replies) == 3
        assert replies[-1]["warmup"] == {"made": 3, "total": 3, "robot_level": 20}
        assert replies[-1]["num_moves"] == 5


@pytest.mark.api_e2e
class TestWordcheck:
    def test_words_in_the_game_language(self, client: FlaskClient) -> None:
        token = new_token("is_IS")
        data = post(
            client,
            "/warmup/wordcheck",
            {"token": token, "word": "hestur", "words": ["hestur", "köttur"]},
        )
        assert data == {
            "word": "hestur",
            "ok": True,
            "valid": [["hestur", True], ["köttur", True]],
        }
        data = post(
            client,
            "/warmup/wordcheck",
            {"token": token, "word": "horse", "words": ["horse", "hestur"]},
        )
        assert data == {
            "word": "horse",
            "ok": False,
            "valid": [["horse", False], ["hestur", True]],
        }
        # The same word in an English game
        data = post(
            client,
            "/warmup/wordcheck",
            {"token": new_token("en_US"), "word": "horse", "words": ["horse"]},
        )
        assert data["ok"] is True

    def test_bad_word_list(self, client: FlaskClient) -> None:
        token = new_token("en_US")
        for words in ([], ["a"] * 17, ["a" * 16], [42]):
            data = post(
                client, "/warmup/wordcheck", {"token": token, "word": "", "words": words}
            )
            # As /wordcheck answers it; no 'err', which marks a token error
            assert data == {"ok": False}


@pytest.mark.api_e2e
class TestHint:
    def test_hint(self, client: FlaskClient) -> None:
        for lc in ("is_IS", "en_US", "nb_NO"):
            token = new_token(lc)
            for mcount in (0, 2, 4):
                data = post(client, "/warmup/hint", {"token": token})
                assert data["ok"] is True
                hint = data["hint"]
                # Deterministic
                assert post(client, "/warmup/hint", {"token": token}) == data
                # The endpoint gives the hint of the game in the token. How
                # the word is chosen, with its limit on the score and the
                # exception to it, is tested in test_warmup_engine.py
                assert hint == warmup.find_hint(warmup.game_from_token(token))
                if hint is None:
                    reply = play_move(client, token, ["pass"], mcount)
                else:
                    assert 3 <= len(hint["word"]) <= 6
                    assert len(hint["moves"]) >= 2
                    assert all("=" in m and "?" not in m for m in hint["moves"])
                    # The moves are accepted for the score given
                    reply = play_move(client, token, hint["moves"], mcount)
                    assert reply["newmoves"][0][1][2] == hint["score"]
                token = reply["token"]

    def test_no_hint_when_over(self, client: FlaskClient) -> None:
        settings = warmup.default_settings()
        token = new_token("en_US", moves=1, robot=settings["robot"])
        reply = play_move(client, token, ["pass"], 0)
        assert reply["result"] == 99
        assert post(client, "/warmup/hint", {"token": reply["token"]}) == {
            "ok": True,
            "hint": None,
        }


@pytest.mark.api_e2e
class TestTokensAndLogins:
    def test_login_token_refused(self, client: FlaskClient, auth: AuthHelper) -> None:
        uld = auth.login_anonymous("warmup-test-device-login-token")
        auth.logout()
        assert uld["token"]
        for path in ("/warmup/state", "/warmup/move", "/warmup/hint"):
            assert post(client, path, {"token": uld["token"]}) == {
                "ok": False,
                "err": "invalid",
            }

    def test_warmup_token_is_not_a_login(self, client: FlaskClient) -> None:
        token = new_token("en_US")
        response = client.post(
            "/inituser", json={}, headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 401
        response = client.post(
            "/initgame",
            json={"opp": "robot-20"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 401

    def test_no_session_cookie(self, client: FlaskClient) -> None:
        token = new_token("en_US")
        response = client.post("/warmup/state", json={"token": token})
        assert response.status_code == 200
        assert "Set-Cookie" not in response.headers


@pytest.mark.api_e2e
class TestSameJsonAsNormalGame:
    """The game object and the move reply have the same fields, in the same
    shapes, as /gamestate and /submitmove give for a normal robot game"""

    def test_same_shape(
        self,
        client: FlaskClient,
        auth: AuthHelper,
        monkeypatch: pytest.MonkeyPatch,
        mock_firebase: FirebaseMock,
    ) -> None:
        # A normal game against the level-20 robot, in which the human
        # is player 0 and moves first
        monkeypatch.setattr("skraflgame.randint", lambda a, b: 0)
        auth.login_anonymous("warmup-test-device-shape")
        created = client.post("/initgame", json={"opp": "robot-20"}).get_json()
        assert created["ok"] is True
        uuid = created["uuid"]
        normal_start = client.post("/gamestate", json={"game": uuid}).get_json()["game"]
        assert normal_start["player"] == 0 and normal_start["num_moves"] == 0
        normal_move = client.post(
            "/submitmove", json={"uuid": uuid, "mcount": 0, "moves": ["pass"]}
        ).get_json()
        assert normal_move["result"] == 0
        normal_after = client.post("/gamestate", json={"game": uuid}).get_json()["game"]
        auth.logout()

        # A warm-up game, also in en_US, played the same way
        token = new_token(normal_start["locale"])
        warmup_start = post(client, "/warmup/state", {"token": token})["game"]
        warmup_move = play_move(client, token, ["pass"], 0)
        warmup_after = post(client, "/warmup/state", {"token": warmup_move["token"]})[
            "game"
        ]

        # The full game state, as /gamestate gives it (deep)
        assert set(warmup_start) == set(normal_start)
        assert_same_shape(warmup_start, normal_start)
        assert set(warmup_after) == set(normal_after)
        assert_same_shape(warmup_after, normal_after)
        # The short game state of a move reply, as /submitmove gives it,
        # plus ok, token and warmup
        assert set(warmup_move) - {"ok", "token", "warmup"} == set(normal_move)
        assert_same_shape(
            {k: v for k, v in warmup_move.items() if k not in ("ok", "token", "warmup")},
            normal_move,
        )
        # Same order of fields too
        assert [k for k in warmup_after] == [k for k in normal_after]
        assert [k for k in warmup_move if k in normal_move] == list(normal_move)



def start(
    client: FlaskClient, device: Optional[str], **body: Any
) -> Tuple[int, Dict[str, Any]]:
    """Call /warmup/start with the shared secret of anonymous sign-in"""
    from config import AUTH_SECRET

    if device is not None:
        body["device"] = device
    response = client.post(
        "/warmup/start", json=body, headers={"Authorization": f"Bearer {AUTH_SECRET}"}
    )
    return response.status_code, response.get_json() or {}


def flow_of(client: FlaskClient, device: str, **body: Any) -> Tuple[str, str]:
    status, data = start(client, device, **body)
    assert status == 200 and data["ok"] is True, data
    return data["flow"], data["reason"]


@pytest.fixture
def configure(client: FlaskClient) -> Iterator[ConfigSetter]:
    """Set the warm-up configuration document; it is removed afterwards"""

    def set_config(**doc: Any) -> Dict[str, Any]:
        response = client.post("/warmup/config", json=doc)
        assert response.status_code == 200, response.data
        return response.get_json()

    yield set_config
    client.post("/warmup/config", json={"delete": True})


@pytest.mark.api_e2e
class TestConfig:
    def test_defaults(self, client: FlaskClient) -> None:
        client.post("/warmup/config", json={"delete": True})
        data = client.get("/warmup/config").get_json()
        assert data["ok"] is True
        assert data["config"] is None
        effective = data["effective"]
        assert effective == {
            "enabled": False,
            "percent": 0,
            "locales": None,
            "experiment": "warmup-1",
            "variant": "w1",
            "moves": 5,
            "robot": dict(warmup.default_settings()["robot"]),
            "force": [],
        }

    def test_update(self, client: FlaskClient, configure: ConfigSetter) -> None:
        data = configure(enabled=True, percent=25, robot={"pick_from": 20})
        assert data["config"] == {"enabled": True, "percent": 25, "robot": {"pick_from": 20}}
        effective = data["effective"]
        assert effective["enabled"] is True and effective["percent"] == 25
        assert effective["robot"] == {
            **warmup.default_settings()["robot"],
            "pick_from": 20,
        }
        # A POST replaces the document in full
        data = configure(locales=["is_IS"])
        assert data["config"] == {"locales": ["is_IS"]}
        assert data["effective"]["enabled"] is False
        # Read back from the database, not the cache
        from cache import memcache

        memcache.delete("warmup", namespace="appversion")
        assert client.get("/warmup/config").get_json()["config"] == {"locales": ["is_IS"]}

    @pytest.mark.parametrize(
        "doc",
        [
            {"enabled": "yes"},
            {"percent": 101},
            {"percent": True},
            {"locales": ["de_DE"]},
            {"locales": "is_IS"},
            {"experiment": ""},
            {"variant": "x" * 33},
            {"moves": 0},
            {"moves": 11},
            {"robot": {"max_score": -1}},
            {"robot": {"vocab": "otcwl2014"}},
            {"robot": 14},
            {"force": "device"},
            {"force": [""]},
            {"unknown": 1},
        ],
    )
    def test_invalid(self, client: FlaskClient, configure: ConfigSetter, doc: Dict[str, Any]) -> None:
        configure(enabled=True)
        response = client.post("/warmup/config", json=doc)
        assert response.status_code == 400
        assert response.get_json()["ok"] is False
        # The stored document is unchanged
        assert client.get("/warmup/config").get_json()["config"] == {"enabled": True}

    def test_invalid_stored_document_fails_closed(self, client: FlaskClient) -> None:
        from skrafldb import ConfigModel
        from cache import memcache

        ConfigModel.set_doc(warmup.WARMUP_CONFIG_ID, {"enabled": True, "percent": "all"})
        memcache.delete("warmup", namespace="appversion")
        try:
            assert warmup.load_config()["enabled"] is False
        finally:
            warmup.delete_config()

    def test_restricted(self, client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("warmup.is_cron_request", lambda: False)
        assert client.get("/warmup/config").status_code == 403
        assert client.post("/warmup/config", json={"enabled": True}).status_code == 403


@pytest.mark.api_e2e
class TestStart:
    def test_credential(self, client: FlaskClient, configure: ConfigSetter) -> None:
        configure(enabled=True, percent=100)
        body = {"device": "warmup-test-device-cred"}
        assert client.post("/warmup/start", json=body).status_code == 401
        response = client.post(
            "/warmup/start", json=body, headers={"Authorization": "Bearer wrong"}
        )
        assert response.status_code == 401
        assert response.get_json() == {"ok": False, "err": "unauthorized"}

    def test_missing_device(self, client: FlaskClient, configure: ConfigSetter) -> None:
        configure(enabled=True, percent=100)
        for device in (None, "", "x" * 257):
            status, data = start(client, device, locale="en_US")
            assert (status, data) == (200, {"ok": False, "err": "device"})

    def test_off(self, client: FlaskClient) -> None:
        client.post("/warmup/config", json={"delete": True})
        status, data = start(client, "warmup-test-device-off", locale="is_IS")
        assert (status, data) == (200, {"ok": True, "flow": "classic", "reason": "off"})
        # Not even a replay when the feature is off
        assert flow_of(client, "warmup-test-device-off", replay=True) == ("classic", "off")

    def test_off_explicitly(self, client: FlaskClient, configure: ConfigSetter) -> None:
        configure(enabled=False, percent=100, force=["warmup-test-device-off2"])
        assert flow_of(client, "warmup-test-device-off2") == ("classic", "off")

    def test_assigned(self, client: FlaskClient, configure: ConfigSetter) -> None:
        configure(enabled=True, percent=100, variant="w-x")
        status, data = start(
            client,
            "warmup-test-device-assigned",
            locale="is-IS",
            clientType="android",
            clientVersion="1.6.0",
        )
        assert status == 200
        assert data["ok"] is True
        assert (data["flow"], data["reason"], data["variant"]) == ("warmup", "assigned", "w-x")
        assert data["warmup"] == {"made": 0, "total": 5, "robot_level": 20}
        game = data["game"]
        assert game["locale"] == "is_IS"
        assert game["player"] == 0 and game["num_moves"] == 0
        # The game is the one in the token
        state = post(client, "/warmup/state", {"token": data["token"]})
        assert state["game"] == game
        assert list(data) == ["ok", "flow", "reason", "variant", "warmup", "token", "game"]

    def test_not_selected(self, client: FlaskClient, configure: ConfigSetter) -> None:
        configure(enabled=True, percent=0)
        status, data = start(client, "warmup-test-device-ns", locale="en_US")
        assert data == {"ok": True, "flow": "classic", "reason": "not_selected"}

    def test_replay(self, client: FlaskClient, auth: AuthHelper, configure: ConfigSetter) -> None:
        device = "warmup-test-device-replay"
        auth.login_anonymous(device)
        auth.logout()
        configure(enabled=True, percent=0, locales=["pl_PL"])
        # Neither the percentage, the language list nor the account check apply
        assert flow_of(client, device, locale="en_US", replay=True) == ("warmup", "replay")
        assert flow_of(client, device, locale="en_US") == ("classic", "has_account")

    def test_forced(self, client: FlaskClient, auth: AuthHelper, configure: ConfigSetter) -> None:
        device = "warmup-test-device-forced"
        auth.login_anonymous(device)
        auth.logout()
        configure(enabled=True, percent=0, locales=["pl_PL"], force=[device])
        assert flow_of(client, device, locale="en_US") == ("warmup", "forced")
        assert flow_of(client, "warmup-test-device-unforced", locale="pl_PL") == (
            "classic",
            "not_selected",
        )

    def test_has_account(self, client: FlaskClient, auth: AuthHelper, configure: ConfigSetter) -> None:
        device = "warmup-test-device-account"
        configure(enabled=True, percent=100)
        # No user for this device yet
        assert flow_of(client, device) == ("warmup", "assigned")
        auth.login_anonymous(device)
        auth.logout()
        assert flow_of(client, device) == ("classic", "has_account")
        # The user's session plays no part: a fresh client without one
        # gets the same answer
        assert flow_of(client.application.test_client(), device) == ("classic", "has_account")

    def test_has_account_after_guest_signs_in_with_provider(
        self, client: FlaskClient, auth: AuthHelper, configure: ConfigSetter
    ) -> None:
        """A guest who has signed in with a provider keeps the user id of
        the device but gets another account: the device still has a user"""
        device = "warmup-test-device-upgraded"
        configure(enabled=True, percent=100)
        guest = auth.login_anonymous(device)
        # Signing in with a provider in the guest's session upgrades the guest
        upgraded = auth.login_user(
            sub="warmup-test-provider-account",
            name="Warmup Tester",
            email="warmup-tester@example.com",
        )
        assert upgraded["user_id"] == guest["user_id"]
        assert upgraded["account"] != guest["account"]
        auth.logout()
        assert flow_of(client, device) == ("classic", "has_account")

    def test_locale(self, client: FlaskClient, configure: ConfigSetter) -> None:
        configure(enabled=True, percent=100, locales=["is_IS", "nb_NO"])
        device = "warmup-test-device-locale"
        assert flow_of(client, device, locale="en_US") == ("classic", "locale")
        assert flow_of(client, device, locale="de-DE") == ("classic", "locale")
        assert flow_of(client, device) == ("classic", "locale")
        assert flow_of(client, device, locale="is") == ("warmup", "assigned")
        assert flow_of(client, device, locale="no_NO") == ("warmup", "assigned")
        _, data = start(client, device, locale="nb-NO")
        assert data["game"]["locale"] == "nb_NO"

    def test_unknown_locale_is_english(self, client: FlaskClient, configure: ConfigSetter) -> None:
        configure(enabled=True, percent=100)
        _, data = start(client, "warmup-test-device-de", locale="de_DE")
        assert data["game"]["locale"] == "en_US"

    def test_stable_assignment(self, client: FlaskClient, configure: ConfigSetter) -> None:
        configure(enabled=True, percent=50, experiment="warmup-test")
        devices = [f"warmup-test-device-stable-{n}" for n in range(40)]
        first = {d: flow_of(client, d) for d in devices}
        assert {first[d] for d in devices} == {
            ("warmup", "assigned"),
            ("classic", "not_selected"),
        }
        for d in devices:
            assert flow_of(client, d) == first[d]
            expected = "warmup" if warmup.bucket("warmup-test", d) < 50 else "classic"
            assert first[d][0] == expected
        # Raising the percentage only adds devices
        configure(enabled=True, percent=80, experiment="warmup-test")
        for d in devices:
            if first[d][0] == "warmup":
                assert flow_of(client, d)[0] == "warmup"
        # Another experiment name reshuffles
        configure(enabled=True, percent=50, experiment="warmup-test-2")
        assert {d: flow_of(client, d) for d in devices} != first

    def test_settings_from_config(self, client: FlaskClient, configure: ConfigSetter) -> None:
        # Catching up is turned off: it raises the ceiling when the human
        # is far ahead, and the ceiling is what is checked below
        configure(
            enabled=True,
            percent=100,
            moves=3,
            robot={"max_score": 9, "catchup_share": 0},
        )
        _, data = start(client, "warmup-test-device-settings", locale="en_GB")
        assert data["warmup"] == {"made": 0, "total": 3, "robot_level": 20}
        token = data["token"]
        # The settings are fixed in the token when the game starts
        configure(enabled=True, percent=100, moves=5)
        replies = play_game(client, token)
        assert len(replies) == 3
        game = post(client, "/warmup/state", {"token": replies[-1]["token"]})["game"]
        robot = [e[1][2] for e in game["moves"] + game["newmoves"] if e[0] == 1]
        assert all(s <= 9 for s in robot)

    def test_log_entry(
        self, client: FlaskClient, configure: ConfigSetter, caplog: pytest.LogCaptureFixture
    ) -> None:
        device = "warmup-test-device-log-5f3a"
        configure(enabled=True, percent=100, variant="w-log")
        with caplog.at_level(logging.INFO):
            _, data = start(
                client, device, locale="pl-PL", clientType="ios", clientVersion="1.6.0"
            )
            start(client, device, locale="pl-PL", clientType="ios", clientVersion="<script>")
        entries = [
            getattr(r, "json_fields") for r in caplog.records
            if (getattr(r, "json_fields", None) or {}).get("event") == "warmup_start"
        ]
        assert entries[0] == {
            "event": "warmup_start",
            "flow": "warmup",
            "reason": "assigned",
            "variant": "w-log",
            "locale": "pl_PL",
            "client_type": "ios",
            "client_version": "1.6.0",
        }
        assert entries[1]["client_version"] == "other"
        assert len(entries) == 2
        # Neither the device id nor the token is logged, anywhere
        for record in caplog.records:
            text = record.getMessage() + repr(getattr(record, "json_fields", ""))
            assert device not in text
            assert data["token"] not in text


@pytest.mark.api_e2e
class TestNothingWritten:
    def test_complete_warmup_writes_nothing(
        self,
        client: FlaskClient,
        auth: AuthHelper,
        db: DatabaseVerifier,
        configure: ConfigSetter,
        mock_firebase: FirebaseMock,
    ) -> None:
        device = "warmup-test-device-nothing-written"
        configure(enabled=True, percent=100)
        before = db.table_digests()
        assert "games" in before and "elo_ratings" in before and "stats" in before

        # A complete warm-up game, with every call
        _, data = start(client, device, locale="en_US", clientType="android")
        assert data["flow"] == "warmup"
        token = data["token"]
        post(client, "/warmup/state", {"token": token})
        post(client, "/warmup/wordcheck", {"token": token, "word": "cat", "words": ["cat"]})
        replies = play_game(client, token)
        assert replies[-1]["result"] == 99
        post(client, "/warmup/state", {"token": replies[-1]["token"]})
        # A replay of the game
        assert flow_of(client, device, replay=True) == ("warmup", "replay")

        after = db.table_digests()
        assert after == before
        assert mock_firebase.messages == [] and mock_firebase.push_notifications == []

        # The same device, after an anonymous sign-in, can start three normal
        # games, and the limit on unfinished games applies as usual
        uld = auth.login_anonymous(device)
        assert uld["new"] is True
        # (The digests do see what the app writes: the sign-in created a user)
        signed_in = db.table_digests()
        assert signed_in["users"][0] == after["users"][0] + 1
        for _ in range(3):
            created = client.post("/initgame", json={"opp": "robot-15"}).get_json()
            assert created["ok"] is True, created
        created = client.post("/initgame", json={"opp": "robot-15"}).get_json()
        assert created == {"ok": False, "err": "game_limit_reached"}
        auth.logout()
        assert flow_of(client, device) == ("classic", "has_account")
