"""

    Tests for Netskrafl / Explo Word Game
    Copyright © 2025 Miðeind ehf.

    This module tests several APIs by submitting HTTP requests
    to the Netskrafl / Explo server.

"""

import random
from typing import Iterator

import pytest

from utils import CustomClient, get_session_dict, login_anonymous_user
from skrafldb import Client, UserModel

# The tests in this module share one device, and thus one guest user
GUEST_USER_ID = "anon:device9999991"


def delete_guest() -> None:
    """Delete the user record of the guest, if there is one"""
    with Client.get_context():
        UserModel.delete(GUEST_USER_ID)


@pytest.fixture(autouse=True)
def fresh_guest() -> Iterator[None]:
    """Start each test without the guest's user record, and leave none
    behind. A guest who has signed in with an account keeps the user id,
    and the device is from then on refused as a guest (409): without this,
    the record that test_anonymous_upgrade leaves behind fails every later
    guest sign-in, in this run and in the next ones against the same
    database."""
    delete_guest()
    yield
    delete_guest()


def test_anonymous_login(client: CustomClient, u1: str) -> None:
    """Test the anonymous login functionality"""
    # Should fail if the proper authorization header was not provided
    resp = login_anonymous_user(client, 1)
    assert resp.status_code == 401  # Unauthorized
    # Try again with the proper authorization header
    client.set_authorization(True)
    resp = login_anonymous_user(client, 1, locale="en_US")
    client.set_authorization(False)
    assert resp.status_code == 200
    assert resp.json is not None
    assert "status" in resp.json
    assert resp.json["status"] == "success"
    assert "account" in resp.json
    assert resp.json.get("locale", "") == "en_US"
    assert "token" in resp.json
    assert "expires" in resp.json
    assert resp.json.get("method", "") == "Anonymous"
    # Obtain a Firebase token (this should work for anonymous users)
    resp = client.post("/firebase_token")
    assert resp.status_code == 200
    assert resp.json is not None
    assert len(resp.json.get("token", "")) > 0
    assert resp.json.get("ok", False)
    # Obtain the current user's profile
    resp = client.post("/userstats")
    assert resp.status_code == 200
    assert resp.json is not None
    assert resp.json.get("result", -1) == 0
    # Check that the Flask session cookie contains expected values
    sd = get_session_dict(client)
    assert sd.get("userid", "") == GUEST_USER_ID
    assert sd.get("method", "") == "Anonymous"
    # Attempt to challenge another user, which should fail with a 401 status (Unauthorized)
    resp = client.post("/challenge", json=dict(destuser=u1, duration=0))
    assert resp.status_code == 401  # Unauthorized
    # Attempt an online check, which should fail with a 401 status (Unauthorized)
    resp = client.post("/onlinecheck", json=dict(user=u1))
    assert resp.status_code == 401  # Unauthorized
    # Log out
    resp = client.post("/logout")
    assert resp.status_code == 200
    assert resp.json is not None
    assert resp.json.get("status", "") == "success"
    # Try again to obtain a Firebase token, which should now fail
    resp = client.post("/firebase_token")
    assert resp.status_code == 401  # Unauthorized


def test_anonymous_no_id_leak(client: CustomClient) -> None:
    """The server must never expose the raw account/user id of a
    nickless (e.g. anonymous) user as a display name; clients render
    their own localized 'Guest' placeholder for an empty name"""
    client.set_authorization(True)
    resp = login_anonymous_user(client, 1, locale="en_US")
    client.set_authorization(False)
    assert resp.status_code == 200
    assert resp.json is not None
    # No nickname is stored for a fresh anonymous account
    assert resp.json.get("nickname", "MISSING") == ""
    # The profile must not leak the account id in the name fields
    resp = client.post("/userstats")
    assert resp.status_code == 200
    assert resp.json is not None
    assert resp.json.get("result", -1) == 0
    assert resp.json.get("nickname", "MISSING") == ""
    assert resp.json.get("fullname", "MISSING") == ""
    # Log out
    resp = client.post("/logout")
    assert resp.status_code == 200


def test_anonymous_upgrade(client: CustomClient, u1: str) -> None:
    """Test upgrading of an anonymous account to a regular account"""
    # Start by logging in as an anonymous user
    client.set_authorization(True)
    resp = login_anonymous_user(client, 1, locale="en_US")
    client.set_authorization(False)
    assert resp.status_code == 200
    # Verify that the session is an anonymous session
    sd = get_session_dict(client)
    assert sd.get("userid", "") == GUEST_USER_ID
    assert sd.get("method", "") == "Anonymous"
    # Attempt an online check, which should fail (not allowed for anonymous users)
    resp = client.post("/onlinecheck", json=dict(user=u1))
    assert resp.status_code == 401
    # Upgrade the anonymous account to a regular account
    # Generate a string from a 12-digit random number as the user's 'sub' value
    sub = "".join(str(random.randint(0, 9)) for _ in range(12))
    # Do a synthetic POST to the /oauth2callback endpoint
    # (this will simulate the Google OAuth2 callback with the user's profile data)
    resp = client.post(
        "/oauth2callback",
        data=dict(sub=sub, name=f"Test user {sub}", email=f"u{sub}@explowordgame.com"),
    )
    assert resp.status_code == 200
    assert resp.json is not None
    assert resp.json.get("status") == "success"
    # Verify that the session is now a regular session
    sd = get_session_dict(client)
    assert sd.get("userid", "") == GUEST_USER_ID
    assert sd.get("method", "") == "Google"
    # Verify that the returned login dictionary is as expected
    assert resp.json.get("status", "") == "success"
    assert resp.json.get("token", "") > ""
    assert resp.json.get("expires", "") != ""
    assert resp.json.get("user_id", "") == GUEST_USER_ID
    assert resp.json.get("account", "") == sub
    assert resp.json.get("method", "") == "Google"
    assert resp.json.get("locale", "") == "en_US"
    # Attempt an online check, which should succeed since the user is now authenticated
    resp = client.post("/onlinecheck", json=dict(user=u1))
    assert resp.status_code == 200
    # Log out
    resp = client.post("/logout")
    assert resp.status_code == 200
    assert resp.json is not None
    assert resp.json.get("status", "") == "success"
