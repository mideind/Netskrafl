"""
API tests for what an account deletion removes, on the PostgreSQL backend.

A deleted user's record is kept, marked inactive, so that the user's games
remain visible to the opponents; the nickname and the account id stay. The
personal data in the record goes: the full name, the e-mail address (the
column and the preference), the address of the picture, an uploaded picture
and its thumbnail. These tests delete an account through the API and look
at the record, at what an opponent is shown afterwards, and at a deleted
user who signs in again.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import base64
import uuid

import pytest
from flask.testing import FlaskClient

from tests.api_e2e.conftest import AuthHelper, DatabaseVerifier
from tests.api_e2e.test_user_picture import MINIMAL_JPEG_BYTES


def _unique() -> str:
    return uuid.uuid4().hex[:8]


def _upload_picture(client: FlaskClient) -> None:
    """Upload a picture for the logged-in user; this also stores a thumbnail"""
    response = client.post(
        "/image",
        data=base64.b64encode(MINIMAL_JPEG_BYTES),
        content_type="image/jpeg; charset=utf-8",
    )
    assert response.status_code == 200


def _delete_account(client: FlaskClient) -> None:
    """Delete the account of the logged-in user"""
    response = client.post("/delete_account", json={})
    assert response.status_code == 200
    data = response.get_json()
    assert data is not None and data.get("ok") is True


def _userstats(client: FlaskClient, user_id: str) -> Dict[str, Any]:
    response = client.post("/userstats", json={"user": user_id})
    assert response.status_code == 200
    data = response.get_json()
    assert data is not None and data.get("result") == 0
    return data


def _game_with(client: FlaskClient, game_id: str) -> Dict[str, Any]:
    """Return the entry of the given game in the logged-in user's game list"""
    response = client.post("/gamelist", json={})
    assert response.status_code == 200
    data = response.get_json()
    assert data is not None
    games: List[Dict[str, Any]] = data.get("gamelist") or []
    found = [g for g in games if g.get("uuid") == game_id]
    assert len(found) == 1, f"Game {game_id} is not in the game list"
    return found[0]


@pytest.mark.api_e2e
class TestAccountDeletion:
    """What is left of a user after /delete_account"""

    def _two_users_in_a_game(
        self, client: FlaskClient, auth: AuthHelper
    ) -> Tuple[Dict[str, str], Dict[str, str], str]:
        """Create two users and a game between them. Returns the sign-in
        data of each (sub, name, email, user_id) and the game's id; nobody
        is logged in afterwards."""
        unique = _unique()
        users: List[Dict[str, str]] = []
        for name in ("Leaver", "Stayer"):
            who = dict(
                sub=f"deletion-{name.lower()}-{unique}",
                name=f"{name} {unique}",
                email=f"{name.lower()}-{unique}@example.com",
            )
            login = auth.login_user(
                sub=who["sub"], name=who["name"], email=who["email"]
            )
            users.append(dict(who, user_id=login["user_id"]))
            auth.logout()
        leaver, stayer = users
        # The one who will leave challenges the one who stays, who accepts
        auth.login_user(sub=leaver["sub"], name=leaver["name"], email=leaver["email"])
        response = client.post(
            "/challenge", json={"destuser": stayer["user_id"], "action": "issue"}
        )
        assert response.status_code == 200
        auth.logout()
        auth.login_user(sub=stayer["sub"], name=stayer["name"], email=stayer["email"])
        response = client.post("/initgame", json={"opp": leaver["user_id"]})
        assert response.status_code == 200
        data = response.get_json()
        assert data is not None and data.get("ok") is True
        game_id: str = data["uuid"]
        auth.logout()
        return leaver, stayer, game_id

    def test_record_keeps_no_email_or_picture(
        self, client: FlaskClient, auth: AuthHelper, db: DatabaseVerifier
    ) -> None:
        """After deletion the record has no e-mail address, neither in its
        column nor in the preferences, no picture and no thumbnail; the
        nickname and the account id are kept."""
        unique = _unique()
        sub = f"deletion-record-{unique}"
        email = f"record-{unique}@example.com"
        login = auth.login_user(sub=sub, name=f"Record {unique}", email=email)
        user_id = login["user_id"]
        _upload_picture(client)

        db.refresh()
        user = db.get_user(user_id)
        assert user is not None
        nickname = user.nickname
        # Before: the record has all of it
        assert user.email == email
        assert user.prefs.get("email") == email
        assert user.has_image_blob
        assert db.get_thumbnail(user_id) is not None

        _delete_account(client)

        db.refresh()
        user = db.get_user(user_id)
        assert user is not None
        assert user.inactive
        assert user.email in ("", None)
        assert not user.prefs.get("email")
        assert not user.prefs.get("full_name")
        assert not user.image
        assert not user.has_image_blob
        assert db.get_picture(user_id) is None
        assert db.get_thumbnail(user_id) is None
        # Kept: the user's games show the nickname, and a sign-in with the
        # same provider account finds the record by the account id
        assert user.nickname == nickname
        assert user.account == sub

    def test_record_keeps_no_picture_address(
        self, client: FlaskClient, auth: AuthHelper, db: DatabaseVerifier
    ) -> None:
        """A user whose picture is an address (as it comes from the sign-in
        provider) has none after deletion."""
        unique = _unique()
        login = auth.login_user(
            sub=f"deletion-address-{unique}",
            name=f"Address {unique}",
            email=f"address-{unique}@example.com",
        )
        user_id = login["user_id"]
        db.refresh()
        user = db.get_user(user_id)
        assert user is not None
        assert user.image.startswith("https://")

        _delete_account(client)

        db.refresh()
        user = db.get_user(user_id)
        assert user is not None
        assert not user.image
        assert not user.has_image_blob

    def test_opponent_is_not_shown_the_picture(
        self, client: FlaskClient, auth: AuthHelper
    ) -> None:
        """An opponent of a deleted user gets no picture of that user: not
        in the user's statistics, not in the game list, and not from the
        picture and thumbnail routes."""
        leaver, stayer, game_id = self._two_users_in_a_game(client, auth)
        leaver_id = leaver["user_id"]

        auth.login_user(sub=leaver["sub"], name=leaver["name"], email=leaver["email"])
        _upload_picture(client)
        auth.logout()

        # Before: the opponent is shown the picture
        auth.login_user(sub=stayer["sub"], name=stayer["name"], email=stayer["email"])
        assert _userstats(client, leaver_id)["image"]
        assert _game_with(client, game_id)["image"]
        assert client.get(f"/thumbnail?uid={leaver_id}").status_code == 200
        auth.logout()

        auth.login_user(sub=leaver["sub"], name=leaver["name"], email=leaver["email"])
        _delete_account(client)
        auth.logout()

        # After: the game is still there, without a picture of the opponent
        auth.login_user(sub=stayer["sub"], name=stayer["name"], email=stayer["email"])
        stats = _userstats(client, leaver_id)
        assert stats["inactive"] is True
        assert stats["image"] == ""
        assert stats["fullname"] == ""
        game = _game_with(client, game_id)
        assert game["oppid"] == leaver_id
        assert game["image"] == ""
        assert client.get(f"/image?uid={leaver_id}").status_code == 404
        assert client.get(f"/thumbnail?uid={leaver_id}").status_code == 404
        auth.logout()

    def test_opponent_is_not_shown_a_picture_address(
        self, client: FlaskClient, auth: AuthHelper
    ) -> None:
        """The same for a user whose picture is the address that came with
        the sign-in."""
        leaver, stayer, game_id = self._two_users_in_a_game(client, auth)
        leaver_id = leaver["user_id"]

        auth.login_user(sub=stayer["sub"], name=stayer["name"], email=stayer["email"])
        assert _userstats(client, leaver_id)["image"].startswith("https://")
        assert _game_with(client, game_id)["image"].startswith("https://")
        auth.logout()

        auth.login_user(sub=leaver["sub"], name=leaver["name"], email=leaver["email"])
        _delete_account(client)
        auth.logout()

        auth.login_user(sub=stayer["sub"], name=stayer["name"], email=stayer["email"])
        assert _userstats(client, leaver_id)["image"] == ""
        assert _game_with(client, game_id)["image"] == ""
        auth.logout()

    def test_deleted_user_who_signs_in_again_is_reactivated(
        self, client: FlaskClient, auth: AuthHelper, db: DatabaseVerifier
    ) -> None:
        """A deleted user who signs in again with the same provider account
        gets the same user record back, active, with the e-mail address and
        the picture address that the provider gives."""
        unique = _unique()
        sub = f"deletion-return-{unique}"
        name = f"Return {unique}"
        email = f"return-{unique}@example.com"
        user_id = auth.login_user(sub=sub, name=name, email=email)["user_id"]
        _upload_picture(client)
        _delete_account(client)

        # The session ended with the deletion
        response = client.post("/gamelist", json={})
        assert response.status_code == 401

        login = auth.login_user(sub=sub, name=name, email=email)
        assert login["user_id"] == user_id
        assert login.get("status") == "success"
        db.refresh()
        user = db.get_user(user_id)
        assert user is not None
        assert not user.inactive
        assert user.email == email
        assert user.image.startswith("https://")
        # The uploaded picture does not come back
        assert not user.has_image_blob
        assert db.get_thumbnail(user_id) is None
        response = client.post("/gamelist", json={})
        assert response.status_code == 200
        auth.logout()

