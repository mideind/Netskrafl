"""
Pytest configuration and fixtures for API end-to-end tests.

This module provides fixtures for testing the Netskrafl API endpoints with a
Flask test client, deterministic mocking, authentication helpers, and database
verification.

These tests use PostgreSQL only.

Usage:
    # Run all API e2e tests
    pytest tests/api_e2e/ -v

    # Run specific test file
    pytest tests/api_e2e/test_game_vs_robot.py -v
"""

from __future__ import annotations

# IMPORTANT: Set environment variables BEFORE any app imports happen
# This must be done at module load time because main.py initializes
# the database session manager on import.
import os

# Import the test database URL constant early (src/db/config.py has no side effects)
from src.db.config import DEFAULT_TEST_DATABASE_URL

# Set database backend to PostgreSQL for API e2e tests
os.environ["DATABASE_BACKEND"] = "postgresql"
# Set default test database URL if not already set in environment
os.environ.setdefault("DATABASE_URL", DEFAULT_TEST_DATABASE_URL)

import random
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import (
    Any,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Tuple,
    TYPE_CHECKING,
)

import pytest
from flask import Flask
from flask.testing import FlaskClient

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker
    from src.db.protocols import DatabaseBackendProtocol

# UTC timezone constant
UTC = timezone.utc


# =============================================================================
# Pytest Configuration
# =============================================================================


def pytest_configure(config: pytest.Config) -> None:
    """Register custom markers for API tests."""
    config.addinivalue_line(
        "markers",
        "api_e2e: end-to-end API test",
    )


# =============================================================================
# Database Fixtures
# =============================================================================


@pytest.fixture(scope="session")
def _reset_postgresql_tables() -> Iterator[None]:
    """Session-scoped fixture that resets PostgreSQL tables once per test session.

    This fixture drops and recreates all tables to ensure a clean state.
    Set E2E_KEEP_TABLES=1 to skip the reset and run against a database
    with pre-existing data - e.g. one populated by a real Datastore
    migration (scripts/migrate_to_postgres.py), where the point is to
    exercise the app against migrated rows. Only ever point the suite
    at an expendable copy: the tests still create and modify entities.
    """
    from src.db.config import get_config, DEFAULT_TEST_DATABASE_URL
    from src.db.postgresql import PostgreSQLBackend

    url = get_config().get_database_url(DEFAULT_TEST_DATABASE_URL)

    if os.environ.get("E2E_KEEP_TABLES", "").lower() not in ("1", "true"):
        # Reset tables at session start
        db = PostgreSQLBackend(database_url=url)
        db.drop_tables()
        db.create_tables()
        db.close()

    yield


@pytest.fixture(scope="session")
def pg_session_factory(_reset_postgresql_tables: None) -> Iterator["sessionmaker[Session]"]:
    """Session-scoped factory of database sessions on the test database,
    with an engine and a connection pool of its own (not the app's)."""
    from sqlalchemy.orm import sessionmaker
    from src.db.config import get_config, DEFAULT_TEST_DATABASE_URL
    from src.db.postgresql.connection import create_db_engine

    url = get_config().get_database_url(DEFAULT_TEST_DATABASE_URL)
    engine = create_db_engine(url)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture(scope="session")
def pg_backend(
    pg_session_factory: "sessionmaker[Session]",
) -> Iterator["DatabaseBackendProtocol"]:
    """Session-scoped PostgreSQL backend, for tests that write to the
    database directly. It has one database session for the whole test run,
    so a test that writes through it must commit before it calls the API.
    To check what the database holds, use the db fixture instead: this
    backend returns an entity it has read before as it was then."""
    from src.db.postgresql import PostgreSQLBackend

    db = PostgreSQLBackend(session_factory=pg_session_factory)
    yield db
    db.close()


# =============================================================================
# Flask App Fixture
# =============================================================================


@pytest.fixture(scope="session")
def app(_reset_postgresql_tables: None) -> Iterator[Flask]:
    """Create Flask test app with PostgreSQL backend.

    This fixture configures the Flask app for testing mode with:
    - TESTING=True (enables test authentication bypass)
    - PostgreSQL database backend
    - Session-scoped WSGI middleware

    Note: Environment variables (DATABASE_BACKEND, DATABASE_URL) are set at
    module load time above, before any imports that might trigger main.py.
    """
    # Import the Flask app - environment is already configured at module level
    from src.main import app as flask_app
    from src.db import db_wsgi_middleware

    # Configure for testing
    flask_app.config["TESTING"] = True
    flask_app.config["WTF_CSRF_ENABLED"] = False

    # Wrap with database middleware if not already wrapped
    # (main.py may have already done this)
    if not hasattr(flask_app, "_test_middleware_applied"):
        flask_app.wsgi_app = db_wsgi_middleware(flask_app.wsgi_app)  # type: ignore
        flask_app._test_middleware_applied = True  # type: ignore

    yield flask_app


@pytest.fixture
def client(app: Flask) -> FlaskClient:
    """Flask test client with session support."""
    return app.test_client()


# =============================================================================
# Authentication Helper
# =============================================================================


def set_user_paid(user_id: str, paid: bool = True) -> None:
    """Set the has_paid and friend status of a test user via the User model.
    Premium status is needed e.g. to play against the stronger (premium)
    robots and to create more than MAX_FREE_GAMES concurrent games."""
    from skrafluser import User

    user = User.load_if_exists(user_id)
    assert user is not None, f"User {user_id} not found"
    user.set_has_paid(paid)
    user.set_friend(paid)
    user.update()


@dataclass
class AuthHelper:
    """Helper for simulating user authentication in tests.

    This helper provides methods to simulate OAuth login, anonymous login,
    and logout operations. It works because Flask's TESTING=True triggers
    test mode in auth.py, which bypasses actual OAuth verification.
    """

    client: FlaskClient
    _current_user_id: Optional[str] = None

    def login_user(
        self,
        sub: str,
        name: str,
        email: str,
        *,
        client_type: str = "web",
        paid: bool = False,
    ) -> Dict[str, Any]:
        """Simulate OAuth login via POST to /oauth2callback with form data.

        In test mode (TESTING=True), auth.py accepts form data directly
        instead of validating a real OAuth token.

        Args:
            sub: Google account ID (becomes the user account identifier)
            name: User's display name
            email: User's email address
            client_type: Client type ('web', 'ios', 'android')
            paid: If True, mark the user as a paying (premium) user,
                allowing games against premium robots and more than
                MAX_FREE_GAMES concurrent games

        Returns:
            JSON response dict with user data
        """
        response = self.client.post(
            "/oauth2callback",
            data={
                "sub": sub,
                "name": name,
                "email": email,
                "clientType": client_type,
            },
        )
        assert response.status_code == 200, f"Login failed: {response.data}"
        data = response.get_json()
        if data and data.get("user_id"):
            self._current_user_id = data["user_id"]
            if paid:
                set_user_paid(data["user_id"], True)
        return data or {}

    def login_anonymous(self, device_id: str) -> Dict[str, Any]:
        """Simulate anonymous login via /oauth_anon.

        Args:
            device_id: Device identifier for anonymous user

        Returns:
            JSON response dict with user data
        """
        # Get the AUTH_SECRET from config
        from config import AUTH_SECRET

        response = self.client.post(
            "/oauth_anon",
            json={"sub": device_id},  # The field is called "sub", not "id"
            headers={"Authorization": f"Bearer {AUTH_SECRET}"},
        )
        assert response.status_code == 200, f"Anonymous login failed: {response.data}"
        data = response.get_json()
        if data and data.get("user_id"):
            self._current_user_id = data["user_id"]
        return data or {}

    def logout(self) -> None:
        """Clear session via /logout."""
        self.client.post("/logout")
        self._current_user_id = None

    @property
    def current_user_id(self) -> Optional[str]:
        """Return the current logged-in user ID."""
        return self._current_user_id

    @contextmanager
    def as_user(
        self, sub: str, name: str, email: str
    ) -> Iterator[Dict[str, Any]]:
        """Context manager for temporary user session.

        Args:
            sub: Google account ID
            name: User's display name
            email: User's email address

        Yields:
            Login response data
        """
        data = self.login_user(sub, name, email)
        try:
            yield data
        finally:
            self.logout()


@pytest.fixture
def auth(client: FlaskClient) -> AuthHelper:
    """Helper for simulating user authentication."""
    return AuthHelper(client)


# =============================================================================
# Deterministic Game Context
# =============================================================================


@dataclass
class DeterministicGameContext:
    """Context for controlling all random elements in game creation/play.

    This class provides methods to patch various random sources to make
    game behavior deterministic and reproducible.
    """

    monkeypatch: pytest.MonkeyPatch
    _game_ids: List[str] = field(default_factory=list)
    _game_id_index: int = 0
    _tile_sequence: str = ""
    _tile_index: int = 0
    _player0_first: Optional[bool] = None
    _robot_choices: List[Any] = field(default_factory=list)
    _robot_choice_index: int = 0
    _patches_applied: bool = False

    def set_game_id(self, game_id: str) -> None:
        """Set a specific game ID to be returned by Unique.id().

        Args:
            game_id: The game ID to return
        """
        self._game_ids = [game_id]
        self._game_id_index = 0
        self._apply_game_id_patch()

    def set_game_ids(self, game_ids: List[str]) -> None:
        """Set multiple game IDs to be returned by Unique.id() in sequence.

        Args:
            game_ids: List of game IDs to return in order
        """
        self._game_ids = game_ids
        self._game_id_index = 0
        self._apply_game_id_patch()

    def _apply_game_id_patch(self) -> None:
        """Apply the game ID patch to Unique.id()."""

        def mock_unique_id() -> str:
            if self._game_id_index < len(self._game_ids):
                result = self._game_ids[self._game_id_index]
                self._game_id_index += 1
                return result
            # Fall back to UUID if we run out of predefined IDs
            import uuid
            return str(uuid.uuid1())

        # Patch both NDB and PG implementations
        self.monkeypatch.setattr("skrafldb.Unique.id", staticmethod(mock_unique_id))

    def set_tile_sequence(self, tiles: str) -> None:
        """Set the sequence of tiles to be drawn from the bag.

        The tiles string should contain all tiles in the order they will be drawn.
        For a standard game, this includes:
        - Player 0's initial rack (7 tiles)
        - Player 1's initial rack (7 tiles)
        - Subsequent draws after each move

        Args:
            tiles: String of tiles in draw order
        """
        self._tile_sequence = tiles
        self._tile_index = 0
        self._apply_tile_patch()

    def _apply_tile_patch(self) -> None:
        """Apply the tile draw patch to Bag.RNG."""

        class DeterministicRNG:
            """A fake RNG that returns predetermined indices."""

            def __init__(self, ctx: DeterministicGameContext):
                self._ctx = ctx

            def randint(self, a: int, b: int) -> int:
                """Return index 0 to always pick the first available tile.

                Since we're controlling the bag contents via the tile sequence,
                we need to ensure tiles are drawn in order. By always returning 0,
                we pick the first tile in the remaining bag.
                """
                return 0

        # Store context reference for the RNG class
        deterministic_rng = DeterministicRNG(self)
        self.monkeypatch.setattr(
            "src.skraflmechanics.Bag.RNG", deterministic_rng
        )

    def set_player_order(self, player0_first: bool) -> None:
        """Control which player goes first.

        Args:
            player0_first: If True, player 0 moves first; if False, player 1
        """
        self._player0_first = player0_first
        self._apply_player_order_patch()

    def _apply_player_order_patch(self) -> None:
        """Apply the player order patch to randint."""

        def mock_randint(a: int, b: int) -> int:
            if self._player0_first is not None:
                return 0 if self._player0_first else 1
            return random.randint(a, b)

        self.monkeypatch.setattr("src.skraflgame.randint", mock_randint)

    def set_robot_choices(self, choices: List[Any]) -> None:
        """Set predetermined choices for robot move selection.

        Args:
            choices: List of values to return from random.choice calls
        """
        self._robot_choices = choices
        self._robot_choice_index = 0
        self._apply_robot_patch()

    def set_robot_seed(self, seed: int) -> None:
        """Seed the robot's random number generator for reproducible moves.

        Args:
            seed: Random seed value
        """
        rng = random.Random(seed)
        self.monkeypatch.setattr("src.skraflplayer.random", rng)

    def _apply_robot_patch(self) -> None:
        """Apply the robot choice patch."""

        original_choice = random.choice

        def mock_choice(seq: Any) -> Any:
            if self._robot_choice_index < len(self._robot_choices):
                result = self._robot_choices[self._robot_choice_index]
                self._robot_choice_index += 1
                return result
            return original_choice(seq)

        self.monkeypatch.setattr("src.skraflplayer.random.choice", mock_choice)


@pytest.fixture
def deterministic_game(monkeypatch: pytest.MonkeyPatch) -> DeterministicGameContext:
    """Control all random elements in game creation/play."""
    return DeterministicGameContext(monkeypatch)


# =============================================================================
# Firebase Mock
# =============================================================================


@dataclass
class FirebaseMock:
    """Mock Firebase to capture notifications without external calls.

    This mock captures all Firebase send_message and push_to_user calls
    for verification in tests.
    """

    messages: List[Dict[str, Any]] = field(default_factory=list)
    push_notifications: List[Dict[str, Any]] = field(default_factory=list)
    _monkeypatch: pytest.MonkeyPatch = field(default=None)  # type: ignore

    def __post_init__(self) -> None:
        """Apply patches after initialization."""
        if self._monkeypatch:
            self._apply_patches()

    def _apply_patches(self) -> None:
        """Apply Firebase patches."""

        def mock_send_message(
            message: Optional[Mapping[str, Any]], *args: str
        ) -> bool:
            self.messages.append({
                "message": dict(message) if message else None,
                "args": args,
                "timestamp": datetime.now(UTC).isoformat(),
            })
            return True

        def mock_push_to_user(
            user_id: str, message: Any, data: Optional[Any]
        ) -> bool:
            self.push_notifications.append({
                "user_id": user_id,
                "message": message,
                "data": data,
                "timestamp": datetime.now(UTC).isoformat(),
            })
            return True

        self._monkeypatch.setattr("firebase.send_message", mock_send_message)
        self._monkeypatch.setattr("firebase.push_to_user", mock_push_to_user)
        # The fire-and-forget variants start a thread in the real module.
        # Here they record the call right away, so that a test can look at
        # the captured notifications as soon as the request has returned.
        self._monkeypatch.setattr(
            "firebase.send_message_in_background", mock_send_message
        )
        self._monkeypatch.setattr(
            "firebase.push_to_user_in_background", mock_push_to_user
        )

    def clear(self) -> None:
        """Clear all captured messages."""
        self.messages.clear()
        self.push_notifications.clear()

    def assert_message_sent(self, path_contains: str) -> Dict[str, Any]:
        """Assert a message was sent containing the given path.

        Args:
            path_contains: Substring to search for in message paths

        Returns:
            The matching message

        Raises:
            AssertionError: If no matching message found
        """
        for msg in self.messages:
            if msg["message"]:
                for key in msg["message"].keys():
                    if path_contains in key:
                        return msg
        raise AssertionError(
            f"No message found containing path '{path_contains}'. "
            f"Messages: {self.messages}"
        )

    def assert_move_notified(self, game_id: str, user_id: str) -> None:
        """Assert a move notification was sent for the given game and user.

        Args:
            game_id: Game UUID
            user_id: User ID to check for notification
        """
        for msg in self.messages:
            if msg["message"]:
                move_key = f"user/{user_id}/move"
                if move_key in msg["message"]:
                    move_data = msg["message"][move_key]
                    if move_data.get("game") == game_id:
                        return
        raise AssertionError(
            f"No move notification found for game {game_id}, user {user_id}. "
            f"Messages: {self.messages}"
        )

    def assert_challenge_notified(self, user_id: str) -> None:
        """Assert a challenge notification was sent to the user.

        Args:
            user_id: User ID to check for notification
        """
        for msg in self.messages:
            if msg["message"]:
                challenge_key = f"user/{user_id}/challenge"
                if challenge_key in msg["message"]:
                    return
        raise AssertionError(
            f"No challenge notification found for user {user_id}. "
            f"Messages: {self.messages}"
        )

    def assert_push_sent_to(self, user_id: str) -> Dict[str, Any]:
        """Assert a push notification was sent to the user.

        Args:
            user_id: User ID to check

        Returns:
            The matching push notification

        Raises:
            AssertionError: If no matching notification found
        """
        for notification in self.push_notifications:
            if notification["user_id"] == user_id:
                return notification
        raise AssertionError(
            f"No push notification found for user {user_id}. "
            f"Notifications: {self.push_notifications}"
        )


@pytest.fixture
def mock_firebase(monkeypatch: pytest.MonkeyPatch) -> FirebaseMock:
    """Mock Firebase to capture notifications without external calls."""
    mock = FirebaseMock(_monkeypatch=monkeypatch)
    return mock


# =============================================================================
# Database Verifier
# =============================================================================


class DatabaseVerifier:
    """Direct database access for state verification.

    This class provides methods to verify database state after API operations.
    It uses the PostgreSQL backend directly for queries.

    Every read is made in a database session of its own, opened for that read
    and closed after it. A read therefore gives the committed state of the
    database at that moment, and it cannot disturb anything else: the
    session-wide backend that tests may write through (pg_backend) is not
    involved, so nothing that a test has written there is rolled back or
    expired, and no session is left open between reads.

    The entities returned are detached from their session: the columns that
    were loaded can be read, but a column that is loaded on demand (the
    user's picture) or a related entity cannot, and nothing can be written
    through them. Read such values with a method of this class.
    """

    def __init__(self, session_factory: "sessionmaker[Session]"):
        self._session_factory = session_factory

    @contextmanager
    def _reader(self) -> Iterator["DatabaseBackendProtocol"]:
        """A backend with a new session of its own, for one read"""
        from src.db.postgresql import PostgreSQLBackend

        reader = PostgreSQLBackend(session_factory=self._session_factory)
        try:
            yield reader
        finally:
            # Ends the reader's own (read-only) transaction and returns
            # its connection to the pool
            reader.close()

    def get_user(self, user_id: str) -> Any:
        """Get a user entity for custom assertions, as it is in the
        database now.

        Args:
            user_id: User ID

        Returns:
            User entity (detached) or None
        """
        with self._reader() as reader:
            return reader.users.get_by_id(user_id)

    def get_game(self, game_id: str) -> Any:
        """Get a game entity for custom assertions, as it is in the
        database now.

        Args:
            game_id: Game UUID

        Returns:
            Game entity (detached) or None
        """
        with self._reader() as reader:
            return reader.games.get_by_id(game_id)

    def get_picture(self, user_id: str) -> Optional[bytes]:
        """Get the stored picture of a user, as it is in the database now.

        Args:
            user_id: User ID

        Returns:
            The picture (as uploaded, base64-encoded), or None
        """
        with self._reader() as reader:
            # The picture is not among the attributes of the entity
            # protocol: it is read from its column on demand, which needs
            # the session to be open
            user: Any = reader.users.get_by_id(user_id)
            return None if user is None else (user.image_blob or None)

    def get_thumbnail(self, user_id: str) -> Optional[bytes]:
        """Get the stored thumbnail of a user's picture, as it is in the
        database now.

        Args:
            user_id: User ID

        Returns:
            The thumbnail, or None
        """
        with self._reader() as reader:
            return reader.images.get_thumbnail(user_id)

    def table_digests(self) -> Dict[str, Tuple[int, str]]:
        """Return the row count and a digest of the contents of every table
        in the database, so that a test can assert that nothing at all was
        written (no row created, changed or deleted) by some operations.

        Returns:
            Dict of table name to (row count, MD5 of all rows)
        """
        from sqlalchemy import text

        result: Dict[str, Tuple[int, str]] = {}
        # A session of its own, as for the other reads of this class
        with self._session_factory() as session:
            tables = session.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
                    "ORDER BY table_name"
                )
            ).scalars().all()
            for table in tables:
                # The table names come from the database itself
                count, digest = session.execute(
                    text(
                        f"SELECT count(*), md5(coalesce(string_agg(t::text, ',' "
                        f"ORDER BY t::text), '')) FROM \"{table}\" t"
                    )
                ).one()
                result[table] = (int(count), str(digest))
        return result


@pytest.fixture
def db(pg_session_factory: "sessionmaker[Session]") -> DatabaseVerifier:
    """Direct database access for state verification."""
    return DatabaseVerifier(pg_session_factory)


# =============================================================================
# Convenience Fixtures
# =============================================================================


@pytest.fixture
def logged_in_user(
    client: FlaskClient, auth: AuthHelper
) -> Iterator[Tuple[str, Dict[str, Any]]]:
    """Create and login a test user.

    Yields:
        Tuple of (user_id, login_response)
    """
    response = auth.login_user(
        sub="test-user-001",
        name="Test User",
        email="test@example.com",
    )
    user_id = response.get("user_id", "")
    yield user_id, response
    auth.logout()


@pytest.fixture
def two_users(
    client: FlaskClient, auth: AuthHelper
) -> Iterator[Tuple[Tuple[str, str], Tuple[str, str]]]:
    """Create and login two test users.

    Yields:
        Tuple of ((alice_id, alice_sub), (bob_id, bob_sub))
    """
    # Create Alice
    alice_response = auth.login_user(
        sub="alice-sub-001",
        name="Alice",
        email="alice@example.com",
    )
    alice_id = alice_response.get("user_id", "")
    auth.logout()

    # Create Bob
    bob_response = auth.login_user(
        sub="bob-sub-001",
        name="Bob",
        email="bob@example.com",
    )
    bob_id = bob_response.get("user_id", "")
    auth.logout()

    yield (alice_id, "alice-sub-001"), (bob_id, "bob-sub-001")
