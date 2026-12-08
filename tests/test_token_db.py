"""Tests for TokenDB JSON persistence."""

import json
import stat
import time

import pytest

from local_mcp.token_db import (
    Client,
    PendingAuth,
    StoredAuthCode,
    StoredToken,
    TokenDB,
    token_hash,
)


@pytest.fixture
def db(temp_dir):
    """Create a TokenDB with a temp file."""
    return TokenDB(temp_dir / ".token_db.json")


def test_db_creates_file_on_write(temp_dir):
    db_path = temp_dir / ".token_db.json"
    assert not db_path.exists()

    db = TokenDB(db_path)
    db.set_token("tok", StoredToken("user", [], time.time() + 3600, "client"))

    assert db_path.exists()


def test_db_persists_tokens_across_instances(temp_dir):
    db_path = temp_dir / ".token_db.json"

    db1 = TokenDB(db_path)
    db1.set_token("tok", StoredToken("user", ["read"], time.time() + 3600, "c1"))

    db2 = TokenDB(db_path)
    token = db2.get_token("tok")

    assert token is not None
    assert token.user == "user"
    assert token.scopes == ["read"]
    assert token.client_id == "c1"


def test_db_persists_clients_across_instances(temp_dir):
    db_path = temp_dir / ".token_db.json"

    db1 = TokenDB(db_path)
    db1.set_client(
        "client1",
        Client(
            client_id="client1",
            client_secret="secret123",
            redirect_uris=["http://localhost/cb"],
            token_endpoint_auth_method="client_secret_basic",
        ),
    )

    db2 = TokenDB(db_path)
    client = db2.get_client("client1")

    assert client is not None
    assert client.client_secret == "secret123"
    assert client.token_endpoint_auth_method == "client_secret_basic"


def test_db_persists_auth_codes(temp_dir):
    db_path = temp_dir / ".token_db.json"

    db1 = TokenDB(db_path)
    db1.set_auth_code(
        "code1",
        StoredAuthCode(
            code="code1",
            client_id="c1",
            redirect_uri="http://localhost/cb",
            scopes=["read"],
            code_challenge="challenge",
            expires_at=time.time() + 600,
            user="testuser",
            redirect_uri_provided_explicitly=True,
        ),
    )

    db2 = TokenDB(db_path)
    code = db2.get_auth_code("code1")

    assert code is not None
    assert code.user == "testuser"
    assert code.code_challenge == "challenge"


def test_db_persists_pending_auths(temp_dir):
    db_path = temp_dir / ".token_db.json"

    db1 = TokenDB(db_path)
    db1.set_pending_auth(
        "pending1",
        PendingAuth(
            client_id="c1",
            redirect_uri="http://localhost/cb",
            scopes=["write"],
            state="state123",
            code_challenge="challenge",
            expires_at=time.time() + 600,
            redirect_uri_provided_explicitly=False,
        ),
    )

    db2 = TokenDB(db_path)
    pending = db2.get_pending_auth("pending1")

    assert pending is not None
    assert pending.state == "state123"
    assert pending.redirect_uri_provided_explicitly is False


def test_pop_removes_and_returns(db):
    db.set_auth_code(
        "code1",
        StoredAuthCode(
            code="code1",
            client_id="c1",
            redirect_uri="http://localhost",
            scopes=[],
            code_challenge=None,
            expires_at=time.time() + 600,
            user="user",
        ),
    )

    code = db.pop_auth_code("code1")
    assert code is not None
    assert code.code == "code1"
    assert db.get_auth_code("code1") is None


def test_cleanup_removes_expired(db):
    now = time.time()
    db.set_token("expired", StoredToken("u", [], now - 100, "c"))
    db.set_token("valid", StoredToken("u", [], now + 3600, "c"))
    db.set_refresh_token(
        "rt_expired", StoredToken("u", [], now - 100, "c")
    )
    db.set_auth_code(
        "code_expired",
        StoredAuthCode("code_expired", "c", "http://x", [], None, now - 100, "u"),
    )
    db.set_pending_auth(
        "pending_expired",
        PendingAuth("c", "http://x", [], None, None, now - 100),
    )

    db.cleanup_expired()

    assert db.get_token("expired") is None
    assert db.get_token("valid") is not None
    assert db.get_refresh_token("rt_expired") is None
    assert db.get_auth_code("code_expired") is None
    assert db.get_pending_auth("pending_expired") is None


def test_db_handles_missing_file(temp_dir):
    db_path = temp_dir / "nonexistent.json"
    db = TokenDB(db_path)
    assert db.get_token("anything") is None


def test_db_handles_corrupted_file(temp_dir):
    db_path = temp_dir / ".token_db.json"
    db_path.write_text("not valid json {{{")

    db = TokenDB(db_path)
    assert db.get_token("anything") is None  # Starts fresh


def file_mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_tokens_are_stored_hashed(temp_dir):
    db_path = temp_dir / ".token_db.json"
    db = TokenDB(db_path)
    db.set_token("at_secret", StoredToken("user", [], time.time() + 3600, "c"))
    db.set_refresh_token("rt_secret", StoredToken("user", [], time.time() + 3600, "c"))

    raw = db_path.read_text()
    assert "at_secret" not in raw
    assert "rt_secret" not in raw
    assert TokenDB(db_path).get_token("at_secret").user == "user"
    assert TokenDB(db_path).get_refresh_token("rt_secret").user == "user"


def old_format_db(now):
    """Shape of the production db before tokens were hashed."""
    token = {"user": "dan", "scopes": [], "expires_at": now + 3600, "client_id": "dcr-1"}
    files_token = {**token, "scopes": ["files"], "client_id": "anime-watch-cli"}
    return {
        "tokens": {
            "at_one": {"token": "at_one", **token},
            "at_two": {"token": "at_two", **files_token},
        },
        "auth_codes": {},
        "refresh_tokens": {"rt_one": {"token": "rt_one", **token}},
        "pending_auths": {},
        "clients": {
            "dcr-1": Client(
                client_id="dcr-1",
                client_secret="s",
                client_id_issued_at=1700000000,
                redirect_uris=["https://claude.ai/api/mcp/auth_callback"],
                client_name="Claude",
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                token_endpoint_auth_method="client_secret_basic",
            ).model_dump(mode="json"),
            "anime-watch-cli": Client(
                client_id="anime-watch-cli",
                client_secret=None,
                redirect_uris=["http://localhost/placeholder"],
                token_endpoint_auth_method="client_secret_basic",
            ).model_dump(mode="json"),
        },
    }


def test_load_migrates_plaintext_tokens_in_place(temp_dir):
    db_path = temp_dir / ".token_db.json"
    db_path.write_text(json.dumps(old_format_db(time.time())))

    db = TokenDB(db_path)

    raw = db_path.read_text()
    assert "at_one" not in raw
    assert "at_two" not in raw
    assert "rt_one" not in raw
    assert db.get_token("at_one").client_id == "dcr-1"
    assert db.get_token("at_two").scopes == ["files"]
    assert db.get_refresh_token("rt_one").user == "dan"
    assert sorted(json.loads(raw)["clients"]) == ["anime-watch-cli", "dcr-1"]


def test_migration_is_idempotent(temp_dir):
    db_path = temp_dir / ".token_db.json"
    db_path.write_text(json.dumps(old_format_db(time.time())))
    TokenDB(db_path)
    migrated = json.loads(db_path.read_text())

    db = TokenDB(db_path)

    assert json.loads(db_path.read_text()) == migrated
    assert set(migrated["tokens"]) == {token_hash("at_one"), token_hash("at_two")}
    assert db.get_token("at_one") is not None


def test_new_db_file_is_private(temp_dir):
    db_path = temp_dir / ".token_db.json"
    TokenDB(db_path).set_token("t", StoredToken("u", [], time.time() + 60, "c"))

    assert file_mode(db_path) == 0o600


def test_load_fixes_mode_of_existing_file(temp_dir):
    db_path = temp_dir / ".token_db.json"
    db_path.write_text(json.dumps(old_format_db(time.time())))
    db_path.chmod(0o644)

    TokenDB(db_path)

    assert file_mode(db_path) == 0o600


@pytest.mark.parametrize("operation", [
    lambda db: db.cleanup_expired(),
    lambda db: db.get_token("bogus"),
    lambda db: db.get_refresh_token("bogus"),
    lambda db: db.get_client("bogus"),
    lambda db: db.delete_token("bogus"),
    lambda db: db.delete_refresh_token("bogus"),
    lambda db: db.pop_refresh_token("bogus"),
    lambda db: db.pop_auth_code("bogus"),
    lambda db: db.pop_pending_auth("bogus"),
])
def test_file_is_not_rewritten_when_nothing_changes(temp_dir, operation):
    db_path = temp_dir / ".token_db.json"
    db = TokenDB(db_path)
    db.set_token("valid", StoredToken("u", [], time.time() + 3600, "c"))
    inode = db_path.stat().st_ino

    operation(db)

    # _save replaces the file, so a write shows up as a new inode.
    assert db_path.stat().st_ino == inode
    assert db.get_token("valid") is not None
