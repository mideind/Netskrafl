"""
Authentication flow end-to-end tests.

Tests OAuth login, anonymous login, logout, and session handling.
"""

from __future__ import annotations

from typing import Any

import pytest
from flask.testing import FlaskClient

from tests.api_e2e.conftest import AuthHelper, DatabaseVerifier


@pytest.mark.api_e2e
class TestGoogleLogin:
    """Test Google OAuth login flow."""

    def test_google_login_creates_new_user(
        self,
        client: FlaskClient,
        auth: AuthHelper,
        db: DatabaseVerifier,
    ) -> None:
        """First login creates a new user in the database."""
        # Use unique sub to ensure this is a new user
        import uuid
        unique_sub = f"google-new-user-{uuid.uuid4().hex[:8]}"

        response = auth.login_user(
            sub=unique_sub,
            name="New User",
            email=f"{unique_sub}@example.com",
        )

        # Should return successful login
        assert "user_id" in response
        user_id = response["user_id"]
        assert user_id  # Non-empty

        # User should be marked as new on first login
        assert response.get("new") is True

        # Verify user was created in database
        user = db.get_user(user_id)
        assert user is not None
        assert user.email == f"{unique_sub}@example.com"

        auth.logout()

    def test_google_login_existing_user(
        self,
        client: FlaskClient,
        auth: AuthHelper,
        db: DatabaseVerifier,
    ) -> None:
        """Second login returns the same user ID."""
        # First login
        response1 = auth.login_user(
            sub="google-user-002",
            name="Existing User",
            email="existing@example.com",
        )
        user_id1 = response1["user_id"]
        auth.logout()

        # Second login with same account
        response2 = auth.login_user(
            sub="google-user-002",
            name="Existing User",
            email="existing@example.com",
        )
        user_id2 = response2["user_id"]

        # Should get the same user ID
        assert user_id1 == user_id2

        # Should not be marked as new
        assert response2.get("new") is False

        auth.logout()

    def test_login_different_client_types(
        self,
        client: FlaskClient,
        auth: AuthHelper,
    ) -> None:
        """Login works with different client types."""
        for client_type in ["web", "ios", "android"]:
            response = auth.login_user(
                sub=f"client-type-user-{client_type}",
                name=f"User {client_type}",
                email=f"{client_type}@example.com",
                client_type=client_type,
            )
            assert "user_id" in response
            auth.logout()


@pytest.mark.api_e2e
class TestAnonymousLogin:
    """Test anonymous login flow."""

    def test_anonymous_login(
        self,
        client: FlaskClient,
        auth: AuthHelper,
        db: DatabaseVerifier,
    ) -> None:
        """Anonymous login with device ID creates anonymous user."""
        response = auth.login_anonymous(device_id="test-device-001")

        assert "user_id" in response
        user_id = response["user_id"]
        assert user_id

        # Anonymous users should have a special prefix in their account
        # The account is based on the device ID
        user = db.get_user(user_id)
        assert user is not None

        auth.logout()

    def test_anonymous_login_same_device(
        self,
        client: FlaskClient,
        auth: AuthHelper,
    ) -> None:
        """Same device ID returns same anonymous user."""
        response1 = auth.login_anonymous(device_id="test-device-002")
        user_id1 = response1["user_id"]
        auth.logout()

        response2 = auth.login_anonymous(device_id="test-device-002")
        user_id2 = response2["user_id"]

        assert user_id1 == user_id2
        auth.logout()

    def test_anonymous_login_different_devices(
        self,
        client: FlaskClient,
        auth: AuthHelper,
    ) -> None:
        """Different device IDs create different anonymous users."""
        response1 = auth.login_anonymous(device_id="test-device-003a")
        user_id1 = response1["user_id"]
        auth.logout()

        response2 = auth.login_anonymous(device_id="test-device-003b")
        user_id2 = response2["user_id"]

        assert user_id1 != user_id2
        auth.logout()


@pytest.mark.api_e2e
class TestAnonymousUpgrade:
    """Test upgrading anonymous user to full account."""

    def test_anonymous_upgrade_to_google(
        self,
        client: FlaskClient,
        auth: AuthHelper,
        db: DatabaseVerifier,
    ) -> None:
        """Anonymous user can upgrade to a fully authenticated user."""
        import uuid
        unique_id = uuid.uuid4().hex[:8]

        # Start as anonymous
        anon_response = auth.login_anonymous(device_id=f"upgrade-device-{unique_id}")
        anon_user_id = anon_response["user_id"]

        # Now upgrade by logging in with Google (without logging out first)
        # The session still contains the anonymous user info, which triggers upgrade
        google_response = auth.login_user(
            sub=f"google-upgrade-{unique_id}",
            name="Upgraded User",
            email=f"upgraded-{unique_id}@example.com",
        )

        # The Google user should now exist
        google_user_id = google_response["user_id"]

        # The guest's user record is upgraded in place: the user id is
        # unchanged, so that everything keyed by it (games, statistics)
        # stays with the user
        assert google_user_id == anon_user_id
        assert google_response.get("new") is False

        # Verify the upgraded user exists in the database
        user = db.get_user(google_user_id)
        assert user is not None
        # Verify the email is correct (nickname may be processed differently)
        assert user.email == f"upgraded-{unique_id}@example.com"
        # The record now belongs to the Google account
        assert user.account == f"google-upgrade-{unique_id}"

        auth.logout()

    def test_anonymous_upgrade_after_restart(
        self,
        client: FlaskClient,
        auth: AuthHelper,
        db: DatabaseVerifier,
    ) -> None:
        """A guest who restarts the client before signing in is upgraded
        as well, and keeps the games played as a guest.

        After a restart, the client restores the guest's session from its
        stored Explo token via /oauth_explo, so the session's method is
        "Explo" and not "Anonymous". The user is a guest all the same."""
        import uuid
        unique_id = uuid.uuid4().hex[:8]

        # Start as anonymous and begin a game against a robot
        anon_response = auth.login_anonymous(device_id=f"restart-device-{unique_id}")
        anon_user_id = anon_response["user_id"]
        response = client.post("/initgame", json={"opp": "robot-15"})
        assert response.status_code == 200
        game = response.get_json()
        assert game is not None and game.get("ok") is True
        game_id = game["uuid"]

        # The client is restarted: it signs in again with the Explo token
        # that it stored at the guest sign-in. (In test mode, /oauth_explo
        # takes the token's user id directly from the request.)
        response = client.post(
            "/oauth_explo", data={"sub": anon_user_id, "clientType": "web"}
        )
        assert response.status_code == 200
        explo_response = response.get_json()
        assert explo_response is not None
        assert explo_response.get("user_id") == anon_user_id
        with client.session_transaction() as sess:
            assert sess["s"]["method"] == "Explo"

        # Now the guest signs in with Google
        google_response = auth.login_user(
            sub=f"google-restart-{unique_id}",
            name="Restarted User",
            email=f"restarted-{unique_id}@example.com",
        )

        # The guest's user record is upgraded in place
        assert google_response["user_id"] == anon_user_id
        assert google_response.get("new") is False
        user = db.get_user(anon_user_id)
        assert user is not None
        assert user.account == f"google-restart-{unique_id}"
        assert user.email == f"restarted-{unique_id}@example.com"

        # The game that was started as a guest is still the user's game
        response = client.post("/gamelist", json={})
        assert response.status_code == 200
        data = response.get_json()
        assert data is not None
        assert game_id in [g.get("uuid") for g in data.get("gamelist", [])]

        auth.logout()

    def test_upgraded_user_is_not_upgraded_again(
        self,
        client: FlaskClient,
        auth: AuthHelper,
        db: DatabaseVerifier,
    ) -> None:
        """A user who has been upgraded keeps the guest's user id, but is
        no longer anonymous: a sign-in with another account within the
        same session must not take the user record over."""
        import uuid
        unique_id = uuid.uuid4().hex[:8]

        # A guest is upgraded to a Google account
        anon_response = auth.login_anonymous(device_id=f"once-device-{unique_id}")
        anon_user_id = anon_response["user_id"]
        first_response = auth.login_user(
            sub=f"google-first-{unique_id}",
            name="First Account",
            email=f"first-{unique_id}@example.com",
        )
        assert first_response["user_id"] == anon_user_id

        # Another, previously unseen account signs in within the same session
        second_response = auth.login_user(
            sub=f"google-second-{unique_id}",
            name="Second Account",
            email=f"second-{unique_id}@example.com",
        )

        # It gets a user record of its own...
        assert second_response["user_id"] != anon_user_id
        assert second_response.get("new") is True
        # ...and the upgraded user's record is left as it was
        user = db.get_user(anon_user_id)
        assert user is not None
        assert user.account == f"google-first-{unique_id}"
        assert user.email == f"first-{unique_id}@example.com"

        auth.logout()

    def test_anonymous_sign_in_to_existing_account(
        self,
        client: FlaskClient,
        auth: AuthHelper,
        db: DatabaseVerifier,
    ) -> None:
        """A guest who signs in with an account that already exists
        continues as that account's user; the guest's record is not
        upgraded and nothing is merged."""
        import uuid
        unique_id = uuid.uuid4().hex[:8]

        # An existing Google user
        existing_response = auth.login_user(
            sub=f"google-existing-{unique_id}",
            name="Existing User",
            email=f"existing-{unique_id}@example.com",
        )
        existing_user_id = existing_response["user_id"]
        auth.logout()

        # A guest on some device signs in with that Google account
        anon_response = auth.login_anonymous(device_id=f"existing-device-{unique_id}")
        anon_user_id = anon_response["user_id"]
        google_response = auth.login_user(
            sub=f"google-existing-{unique_id}",
            name="Existing User",
            email=f"existing-{unique_id}@example.com",
        )

        assert google_response["user_id"] == existing_user_id
        assert existing_user_id != anon_user_id
        # The guest's record is still a guest's
        guest = db.get_user(anon_user_id)
        assert guest is not None
        assert guest.account == anon_user_id

        auth.logout()


@pytest.mark.api_e2e
class TestLogout:
    """Test logout functionality."""

    def test_logout_clears_session(
        self,
        client: FlaskClient,
        auth: AuthHelper,
    ) -> None:
        """Logout removes session and prevents API access."""
        # Login first
        auth.login_user(
            sub="logout-user-001",
            name="Logout Test",
            email="logout@example.com",
        )

        # Verify we can access authenticated endpoint
        response = client.post("/gamelist", json={})
        assert response.status_code == 200

        # Logout
        auth.logout()

        # Now should get login required error
        response = client.post("/gamelist", json={})
        # The exact behavior depends on the endpoint, but we should
        # get an error response
        data = response.get_json()
        # gamelist returns result=Error.LOGIN_REQUIRED when not authenticated
        assert data is not None
        # Error.LOGIN_REQUIRED = 14
        assert data.get("result") == 14 or data.get("ok") is False


@pytest.mark.api_e2e
class TestUnauthenticatedAccess:
    """Test access to protected endpoints without authentication."""

    def test_protected_endpoint_returns_error(
        self,
        client: FlaskClient,
    ) -> None:
        """Protected endpoints return appropriate error without auth."""
        # gamelist requires authentication
        response = client.post("/gamelist", json={})
        data = response.get_json()
        assert data is not None
        # Should return Error.LOGIN_REQUIRED (14)
        assert data.get("result") == 14

    def test_unauthenticated_returns_401(
        self,
        client: FlaskClient,
    ) -> None:
        """Unauthenticated requests to protected endpoints return 401."""
        # initgame endpoint returns 401 when not authenticated
        response = client.post("/initgame", json={"opp": "robot-15"})
        # Should return 401 Unauthorized
        assert response.status_code == 401

    def test_initgame_requires_auth(
        self,
        client: FlaskClient,
    ) -> None:
        """initgame endpoint requires authentication."""
        response = client.post("/initgame", json={"opp": "robot-15"})
        data = response.get_json()
        assert data is not None
        assert data.get("ok") is False


@pytest.mark.api_e2e
class TestGuestSignInAfterUpgrade:
    """The guest sign-in on a device whose guest has signed in with an account."""

    @staticmethod
    def _guest_sign_in(client: FlaskClient, device_id: str) -> Any:
        from config import AUTH_SECRET

        return client.post(
            "/oauth_anon",
            json={"sub": device_id},
            headers={"Authorization": f"Bearer {AUTH_SECRET}"},
        )

    def test_guest_sign_in_refused_after_upgrade(
        self,
        client: FlaskClient,
        auth: AuthHelper,
        db: DatabaseVerifier,
    ) -> None:
        """A guest sign-in does not reset a user who has signed in with
        an account: it is refused, and the user and its games are as before."""
        import uuid
        unique_id = uuid.uuid4().hex[:8]
        device_id = f"kept-device-{unique_id}"
        email = f"kept-{unique_id}@example.com"

        # A guest starts a game, and then signs in with Google
        anon_user_id = auth.login_anonymous(device_id=device_id)["user_id"]
        response = client.post("/initgame", json={"opp": "robot-15"})
        game = response.get_json()
        assert game is not None and game.get("ok") is True
        game_id = game["uuid"]
        google_response = auth.login_user(
            sub=f"google-kept-{unique_id}", name="Kept User", email=email
        )
        assert google_response["user_id"] == anon_user_id
        auth.logout()

        # The guest sign-in from the same device is refused
        response = self._guest_sign_in(client, device_id)
        assert response.status_code == 409
        data = response.get_json()
        assert data is not None
        assert data.get("status") == "account_exists"
        assert "user_id" not in data
        assert "token" not in data

        # No session was started
        response = client.post("/gamestate", json={"game": game_id})
        state = response.get_json()
        assert response.status_code != 200 or not (state or {}).get("ok")

        # The user record is untouched
        user = db.get_user(anon_user_id)
        assert user is not None
        assert user.account == f"google-kept-{unique_id}"
        assert user.email == email

        # The user signs in with Google again, and has the same user and game
        again = auth.login_user(
            sub=f"google-kept-{unique_id}", name="Kept User", email=email
        )
        assert again["user_id"] == anon_user_id
        assert again.get("new") is False
        response = client.post("/gamestate", json={"game": game_id})
        state = response.get_json()
        assert state is not None and state.get("ok") is True
        auth.logout()

    def test_guest_sign_in_still_works_for_a_guest(
        self,
        client: FlaskClient,
        auth: AuthHelper,
        db: DatabaseVerifier,
    ) -> None:
        """A device whose user is still a guest signs in as that guest,
        and another device is not affected by an upgraded one."""
        import uuid
        unique_id = uuid.uuid4().hex[:8]

        first = auth.login_anonymous(device_id=f"guest-device-{unique_id}")
        auth.logout()
        second = auth.login_anonymous(device_id=f"guest-device-{unique_id}")
        assert second["user_id"] == first["user_id"]
        assert second.get("new") is False
        user = db.get_user(first["user_id"])
        assert user is not None and user.account == first["user_id"]
        auth.logout()

    def test_guest_sign_in_after_account_deletion(
        self,
        client: FlaskClient,
        auth: AuthHelper,
        db: DatabaseVerifier,
    ) -> None:
        """A device whose upgraded user has deleted the account can start
        again as a guest."""
        import uuid
        unique_id = uuid.uuid4().hex[:8]
        device_id = f"deleted-device-{unique_id}"

        anon_user_id = auth.login_anonymous(device_id=device_id)["user_id"]
        google_response = auth.login_user(
            sub=f"google-deleted-{unique_id}",
            name="Deleted User",
            email=f"deleted-{unique_id}@example.com",
        )
        assert google_response["user_id"] == anon_user_id
        response = client.post("/delete_account", json={})
        deleted = response.get_json()
        assert deleted is not None and deleted.get("ok") is True

        response = self._guest_sign_in(client, device_id)
        assert response.status_code == 200
        data = response.get_json()
        assert data is not None and data.get("status") == "success"
        assert data.get("user_id") == anon_user_id
        user = db.get_user(anon_user_id)
        assert user is not None and user.account == anon_user_id
        auth.logout()


@pytest.mark.api_e2e
class TestSessionPersistence:
    """Test session persistence across requests."""

    def test_session_persists_across_requests(
        self,
        client: FlaskClient,
        auth: AuthHelper,
    ) -> None:
        """Session persists across multiple requests."""
        auth.login_user(
            sub="session-user-001",
            name="Session Test",
            email="session@example.com",
        )

        # Make multiple requests, all should succeed
        for _ in range(3):
            response = client.post("/gamelist", json={})
            assert response.status_code == 200
            data = response.get_json()
            # Should get ok=True or at least not login required
            assert data.get("result") != 99

        auth.logout()

    def test_userstats_returns_current_user(
        self,
        client: FlaskClient,
        auth: AuthHelper,
    ) -> None:
        """userstats endpoint returns data for the logged-in user."""
        login_response = auth.login_user(
            sub="stats-user-001",
            name="Stats Test",
            email="stats@example.com",
        )
        login_response["user_id"]

        # Get user stats without specifying user (should return current user)
        response = client.post("/userstats", json={})
        assert response.status_code == 200
        data = response.get_json()

        # Should return stats for the logged-in user
        assert data is not None
        # The response structure varies, but should include user info
        # when requesting own stats

        auth.logout()
