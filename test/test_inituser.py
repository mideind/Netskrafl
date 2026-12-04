"""

    Tests for the /inituser and /appversion API endpoints
    Copyright © 2026 Miðeind ehf.

    This module tests the app_version, endpoints and guest_host fields
    returned by /inituser, and the /appversion configuration endpoint.

"""

from typing import Any, Dict, Iterator

import pytest

from utils import (
    CustomClient,
    client,
    create_user,
    login_user,
    u1,
)
from skrafldb import Client
import appversion
import basics

# Re-export fixtures so that pytest finds them
__all__ = ["client", "create_user", "u1"]

CRON_SECRET = "test-cron-secret"

# A full set of guest host settings (see src/guesthost.py)
GUEST_HOST: Dict[str, Any] = {
    "label": "doors-2",
    "wins_to_move_up": 3,
    "paid_dare_every_visits": 4,
    "doors_every_visits": 2,
    "doors_later_after_games": 8,
    "doors_every_visits_later": 1,
    "sign_in_abandons_for_rare": 3,
    "doors_every_visits_rare": 12,
    "long_absence_days": 7,
    "heavy_loss_margin": 120,
}


def _set_config(**kwargs: Any) -> None:
    with Client.get_context():
        config, err = appversion.validate_config(kwargs)
        assert config is not None, err
        appversion.save_config(config)


def _clear_config() -> None:
    with Client.get_context():
        appversion.delete_config()


@pytest.fixture(autouse=True)
def clean_config() -> Iterator[None]:
    """Ensure that no app version record exists before and after each test"""
    _clear_config()
    yield
    _clear_config()


def _inituser(client: CustomClient, client_type: str = "ios") -> Dict[str, Any]:
    client.set_authorization(True)
    resp = login_user(client, 1, client_type=client_type)
    assert resp.status_code == 200
    resp = client.post("/inituser")
    assert resp.status_code == 200
    assert resp.json is not None
    assert resp.json.get("ok") is True
    return resp.json


def test_inituser_no_app_version(client: CustomClient, u1: str) -> None:
    """With no record configured, app_version and endpoints are null"""
    j = _inituser(client)
    assert "userprefs" in j
    assert "userstats" in j
    assert "firebase_token" in j
    assert j.get("app_version") is None
    assert j.get("endpoints") is None
    assert j.get("guest_host") is None


def test_inituser_with_app_version(client: CustomClient, u1: str) -> None:
    """A configured record is reported, including the update message"""
    _set_config(
        min_supported_version="1.2.0",
        latest_version="1.5.0",
        update_message="Please update for new features!",
    )
    j = _inituser(client)
    app_version = j.get("app_version")
    assert app_version == {
        "min_supported_version": "1.2.0",
        "latest_version": "1.5.0",
        "update_message": "Please update for new features!",
    }
    assert j.get("endpoints") is None
    assert j.get("guest_host") is None


def test_inituser_app_version_no_message(client: CustomClient, u1: str) -> None:
    """update_message is omitted when not set"""
    _set_config(min_supported_version="2.0.0", latest_version="2.1.0")
    j = _inituser(client)
    app_version = j.get("app_version")
    assert app_version == {
        "min_supported_version": "2.0.0",
        "latest_version": "2.1.0",
    }


def test_inituser_platform_override(client: CustomClient, u1: str) -> None:
    """Per-platform overrides apply to the matching client type only"""
    _set_config(
        min_supported_version="1.0.0",
        latest_version="1.5.0",
        ios_min_supported_version="1.3.0",
        android_latest_version="1.6.0",
    )
    j = _inituser(client, client_type="ios")
    assert j["app_version"] == {
        "min_supported_version": "1.3.0",
        "latest_version": "1.5.0",
    }
    j = _inituser(client, client_type="android")
    assert j["app_version"] == {
        "min_supported_version": "1.0.0",
        "latest_version": "1.6.0",
    }
    j = _inituser(client, client_type="web")
    assert j["app_version"] == {
        "min_supported_version": "1.0.0",
        "latest_version": "1.5.0",
    }


def test_inituser_endpoints(client: CustomClient, u1: str) -> None:
    """Endpoint overrides are reported when configured"""
    _set_config(
        min_supported_version="1.0.0",
        latest_version="1.0.0",
        api_url="https://api.example.com",
    )
    j = _inituser(client)
    assert j["endpoints"] == {"api_url": "https://api.example.com"}


def test_inituser_guest_host(client: CustomClient, u1: str) -> None:
    """The guest host's settings are reported as they were configured"""
    _set_config(
        min_supported_version="1.0.0",
        latest_version="1.0.0",
        guest_host=GUEST_HOST,
    )
    j = _inituser(client)
    assert j["guest_host"] == GUEST_HOST
    # The second reply is served from the cache
    j = _inituser(client, client_type="android")
    assert j["guest_host"] == GUEST_HOST
    assert j["app_version"] == {
        "min_supported_version": "1.0.0",
        "latest_version": "1.0.0",
    }
    assert j.get("endpoints") is None


def test_inituser_guest_host_partial(client: CustomClient, u1: str) -> None:
    """A set with some of the numbers is reported with those only, and
    an empty set is the same as none"""
    some = {"label": "wins-3", "wins_to_move_up": 3}
    _set_config(
        min_supported_version="1.0.0", latest_version="1.0.0", guest_host=some
    )
    assert _inituser(client)["guest_host"] == some
    _set_config(min_supported_version="1.0.0", latest_version="1.0.0", guest_host={})
    assert _inituser(client).get("guest_host") is None


def test_guest_host_validation() -> None:
    """Guest host settings that are not well formed are refused"""
    base = {"min_supported_version": "1.0.0", "latest_version": "1.0.0"}

    def check(guest_host: Any) -> str:
        config, err = appversion.validate_config({**base, "guest_host": guest_host})
        assert (config is None) == bool(err)
        return err

    # Valid: the full set, a label alone, the limits themselves
    assert check(GUEST_HOST) == ""
    assert check({"label": "a"}) == ""
    assert check({"label": "x" * 24, "heavy_loss_margin": 20}) == ""
    assert check({"label": "v1.2_b-c", "heavy_loss_margin": 500}) == ""
    # Not an object
    for val in ("wins_to_move_up=3", 3, ["label"], True):
        assert "must be an object" in check(val), val
    # Unknown fields
    assert "Unknown field: guest_host.wins" in check({"label": "a", "wins": 3})
    # Numbers that are not whole numbers within the limits
    for val in (0, 11, -1, 2.0, 2.5, "3", True, None, [3]):
        err = check({"label": "a", "wins_to_move_up": val})
        assert "guest_host.wins_to_move_up must be a whole number" in err, val
    assert "from 20 to 500" in check({"label": "a", "heavy_loss_margin": 19})
    assert "from 20 to 500" in check({"label": "a", "heavy_loss_margin": 501})
    # Numbers need a label, and the app's own labels are not available
    assert "label is required" in check({"wins_to_move_up": 3})
    for val in ("default", "remote"):
        assert "may not be" in check({"label": val, "wins_to_move_up": 3}), val
    for val in ("", "x" * 25, "two words", "a\n", "já", 7, None):
        assert "guest_host.label must be" in check({"label": val}), val


def test_appversion_endpoint(
    client: CustomClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The /appversion endpoint reads, validates, updates and deletes the record"""
    monkeypatch.setattr(basics, "CRON_SECRET", CRON_SECRET)
    # Local development allows all scheduler requests; disable that
    # shortcut so that the secret is actually checked
    monkeypatch.setattr(basics, "running_local", False)
    headers = {"X-Cron-Secret": CRON_SECRET}

    # Unauthorized
    resp = client.get("/appversion")
    assert resp.status_code == 403
    resp = client.post("/appversion", json={"min_supported_version": "1.0.0"})
    assert resp.status_code == 403

    # Nothing configured
    resp = client.get("/appversion", headers=headers)
    assert resp.status_code == 200
    assert resp.json == {"ok": True, "config": None}

    # Validation failures
    for body in (
        {"latest_version": "1.0.0"},  # missing min_supported_version
        {"min_supported_version": "1.0", "latest_version": "one"},
        {"min_supported_version": "1.0", "latest_version": "1.1", "foo": "x"},
        {
            "min_supported_version": "1.0",
            "latest_version": "1.1",
            "api_url": "http://insecure.example.com",
        },
    ):
        resp = client.post("/appversion", json=body, headers=headers)
        assert resp.status_code == 400, body
        assert resp.json is not None and resp.json["ok"] is False

    # Successful update
    body = {
        "min_supported_version": "1.4.0",
        "latest_version": "1.6.0",
        "android_min_supported_version": "1.5.0",
        "moves_url": "https://moves.example.com/",
        "update_message": "",  # empty means not set
    }
    resp = client.post("/appversion", json=body, headers=headers)
    assert resp.status_code == 200
    assert resp.json is not None and resp.json["ok"] is True
    config = resp.json["config"]
    assert config["min_supported_version"] == "1.4.0"
    assert config["latest_version"] == "1.6.0"
    assert config["android_min_supported_version"] == "1.5.0"
    assert config["moves_url"] == "https://moves.example.com/"
    assert config.get("update_message") is None
    assert config.get("ios_min_supported_version") is None

    # Reading it back
    resp = client.get("/appversion", headers=headers)
    assert resp.status_code == 200
    assert resp.json is not None and resp.json["config"] == config

    # The guest host's settings are an object, and are refused as a whole
    # if any part of them is wrong
    resp = client.post(
        "/appversion",
        json={**body, "guest_host": {**GUEST_HOST, "long_absence_days": 0}},
        headers=headers,
    )
    assert resp.status_code == 400
    assert resp.json is not None
    assert "guest_host.long_absence_days" in resp.json["err"]
    resp = client.get("/appversion", headers=headers)
    assert resp.json is not None and resp.json["config"] == config
    resp = client.post(
        "/appversion", json={**body, "guest_host": GUEST_HOST}, headers=headers
    )
    assert resp.status_code == 200
    assert resp.json is not None
    assert resp.json["config"] == {**config, "guest_host": GUEST_HOST}
    # An update replaces the whole record: settings that are left out are gone
    resp = client.post("/appversion", json=body, headers=headers)
    assert resp.status_code == 200
    assert resp.json is not None and resp.json["config"] == config

    # Deletion
    resp = client.post("/appversion", json={"delete": True}, headers=headers)
    assert resp.status_code == 200
    assert resp.json == {"ok": True, "config": None}
    resp = client.get("/appversion", headers=headers)
    assert resp.json == {"ok": True, "config": None}

