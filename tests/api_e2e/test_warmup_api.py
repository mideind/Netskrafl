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

from typing import Any, Dict, List, Optional

import pytest
from flask.testing import FlaskClient

import warmup
from warmup import HUMAN, WarmupGame, game_token

from tests.api_e2e.conftest import AuthHelper, FirebaseMock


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
        assert data["warmup"] == {"made": 0, "total": 5}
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
            assert reply["warmup"] == {"made": made, "total": 5}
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
        assert first["warmup"] == second["warmup"] == {"made": 1, "total": 5}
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
        assert data["warmup"] == {"made": 3, "total": 5}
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
        assert reply["warmup"] == {"made": 4, "total": 5}

    def test_other_number_of_moves(self, client: FlaskClient) -> None:
        settings = warmup.default_settings()
        token = new_token("en_GB", moves=3, robot=settings["robot"])
        replies = play_game(client, token)
        assert len(replies) == 3
        assert replies[-1]["warmup"] == {"made": 3, "total": 3}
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
            best = 0
            for mcount in (0, 2, 4):
                data = post(client, "/warmup/hint", {"token": token})
                assert data["ok"] is True
                hint = data["hint"]
                # Deterministic
                assert post(client, "/warmup/hint", {"token": token}) == data
                if hint is None:
                    reply = play_move(client, token, ["pass"], mcount)
                else:
                    assert 3 <= len(hint["word"]) <= 6
                    assert len(hint["moves"]) >= 2
                    assert all("=" in m and "?" not in m for m in hint["moves"])
                    assert hint["score"] <= max(12, 1.5 * best)
                    # The moves are accepted for the score given
                    reply = play_move(client, token, hint["moves"], mcount)
                    assert reply["newmoves"][0][1][2] == hint["score"]
                    best = max(best, hint["score"])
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

