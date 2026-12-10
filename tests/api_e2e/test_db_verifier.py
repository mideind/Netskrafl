"""

    Tests of the database verifier of the end-to-end tests

    Copyright © 2026 Miðeind ehf.

    The db fixture (DatabaseVerifier in conftest.py) is what the tests use
    to check what the database holds after API calls. These tests pin down
    what it promises: it reads the committed state of the database as it
    is at that moment, and a read never disturbs the backend that tests
    write through (pg_backend), whatever that backend has pending.

"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.api_e2e.conftest import AuthHelper, DatabaseVerifier

if TYPE_CHECKING:
    from src.db.protocols import DatabaseBackendProtocol


@pytest.mark.api_e2e
class TestDatabaseVerifier:
    def test_reads_follow_committed_changes(
        self,
        auth: AuthHelper,
        db: DatabaseVerifier,
        pg_backend: "DatabaseBackendProtocol",
    ) -> None:
        """A second read of the same record shows what was committed in
        between, not the record as it was read the first time"""
        r = auth.login_user(
            sub="verifier-fresh-001", name="Verifier One", email="fresh@example.com"
        )
        uid = r["user_id"]
        before = db.get_user(uid)
        assert before is not None and before.email == "fresh@example.com"
        digests = db.table_digests()
        assert db.table_digests() == digests

        user = pg_backend.users.get_by_id(uid)
        assert user is not None
        pg_backend.users.update(user, email="changed@example.com")
        pg_backend.commit()

        after = db.get_user(uid)
        assert after is not None and after.email == "changed@example.com"
        # Only the table that was written to has another digest
        changed = db.table_digests()
        assert {name for name in digests if changed[name] != digests[name]} == {"users"}
        # The entity read first is a copy that nothing updates
        assert before.email == "fresh@example.com"

    def test_reads_leave_pending_writes_alone(
        self,
        auth: AuthHelper,
        db: DatabaseVerifier,
        pg_backend: "DatabaseBackendProtocol",
    ) -> None:
        """A write that a test has made through pg_backend and not yet
        committed is neither seen nor discarded by the verifier's reads"""
        r = auth.login_user(
            sub="verifier-pending-001", name="Verifier Two", email="pending@example.com"
        )
        uid = r["user_id"]
        user = pg_backend.users.get_by_id(uid)
        assert user is not None
        pg_backend.users.update(user, email="uncommitted@example.com")
        try:
            # Every kind of read, while the write is pending
            seen = db.get_user(uid)
            assert seen is not None and seen.email == "pending@example.com"
            assert db.get_picture(uid) is None
            assert db.get_thumbnail(uid) is None
            digests = db.table_digests()
            assert db.get_game("00000000-0000-0000-0000-000000000000") is None
            # The pending write is still there, and can be committed
            assert user.email == "uncommitted@example.com"
            pg_backend.commit()
        finally:
            # Leave no open transaction in the shared backend if this failed
            pg_backend.rollback()
        seen = db.get_user(uid)
        assert seen is not None and seen.email == "uncommitted@example.com"
        assert db.table_digests()["users"] != digests["users"]

