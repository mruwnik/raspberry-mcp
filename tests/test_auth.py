"""Tests for auth module."""

import base64
import hashlib
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fastmcp.server.auth import AccessToken

from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull
from passlib.apache import HtpasswdFile
from starlette.applications import Starlette
from starlette.testclient import TestClient

from local_mcp.token_db import Client, PendingAuth, StoredToken, redirect_uri_allowed

CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
CHROME_EXTENSION_REDIRECT = "https://abcdefghijklmnopabcdefghijklmnop.chromiumapp.org/"
DISALLOWED_REDIRECTS = [
    "https://attacker.example/cb",
    "http://localhost.evil.com/cb",
    "http://127.0.0.1.evil.com/cb",
    "http://127.0.0.1@evil.com/cb",
    "http://localhost:80@evil.com/cb",
    "http://evil.com\\@localhost/cb",
    "http://user@localhost:8976/cb",
    "https://localhost:8976/cb",
    "https://claude.ai.evil.com/api/mcp/auth_callback",
    "http://claude.ai/api/mcp/auth_callback",
    "https://claude.ai/api/mcp/auth_callback/",
    "https://claude.ai/api/mcp/auth_callback?x=1",
    "https://claude.ai/api/mcp/auth_callback#x",
    "https://claude.ai/api/mcp/other",
    "cursor://anysphere.cursor-mcp/oauth/callback",
    "https://media.ahiru.pl/index.html",
    "https://media.ahiru.pl/learn.html",
    "https://chatgpt.com/connector_platform_oauth_redirect/",
    "https://chatgpt.com/connector_platform_oauth_redirect?x=1",
    "http://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com.evil.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/abc123",
    "https://chatgpt.com/connector/oauth/abc?x=1",
    "https://chatgpt.com/aip/g-abc/oauth/callback",
    "https://abcdefghijklmnopabcdefghijklmno.chromiumapp.org/",
    "https://abcdefghijklmnopabcdefghijklmnoq.chromiumapp.org/",
    "https://ABCDEFGHIJKLMNOPABCDEFGHIJKLMNOP.chromiumapp.org/",
    "http://abcdefghijklmnopabcdefghijklmnop.chromiumapp.org/",
    "https://abcdefghijklmnopabcdefghijklmnop.chromiumapp.org:8443/",
    "https://x@abcdefghijklmnopabcdefghijklmnop.chromiumapp.org/",
    "https://abcdefghijklmnopabcdefghijklmnop.chromiumapp.org/?x=1",
    "https://abcdefghijklmnopabcdefghijklmnop.chromiumapp.org/#x",
    "https://abcdefghijklmnopabcdefghijklmnop.chromiumapp.org/cb",
    "https://abcdefghijklmnopabcdefghijklmnop.chromiumapp.org.evil.com/",
    "https://evil.abcdefghijklmnopabcdefghijklmnop.chromiumapp.org/",
]
ALLOWED_REDIRECTS = [
    "http://localhost:8976/callback",
    "http://localhost/callback",
    "http://127.0.0.1:3000/auth",
    "http://localhost:3118/callback?x=1",
    CLAUDE_CALLBACK,
    "https://claude.com/api/mcp/auth_callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    CHROME_EXTENSION_REDIRECT,
    "http://127.0.0.1/mozoauth2/0123456789abcdef",
]


@pytest.mark.parametrize(
    "redirect_uri, expected",
    [*((u, True) for u in ALLOWED_REDIRECTS), *((u, False) for u in DISALLOWED_REDIRECTS)],
)
def test_redirect_uri_allowed(redirect_uri, expected):
    assert redirect_uri_allowed(redirect_uri) is expected


@pytest.mark.parametrize("redirect_uri", DISALLOWED_REDIRECTS)
def test_client_rejects_disallowed_redirect_even_if_registered(redirect_uri):
    client = Client.model_construct(client_id="c", redirect_uris=[redirect_uri])

    with pytest.raises(InvalidRedirectUriError):
        client.validate_redirect_uri(redirect_uri)


# HtpasswdAuth tests


@pytest.fixture
def auth_instance(temp_dir, monkeypatch):
    """Create HtpasswdAuth with temp htpasswd file and temp token db."""
    import sys

    # Clear cached modules
    for mod in list(sys.modules.keys()):
        if mod.startswith("local_mcp"):
            del sys.modules[mod]

    htpasswd_path = temp_dir / ".htpasswd"
    token_db_path = temp_dir / ".token_db.json"
    monkeypatch.setenv("LOCAL_MCP_HTPASSWD", str(htpasswd_path))
    monkeypatch.setenv("LOCAL_MCP_TOKEN_DB", str(token_db_path))
    monkeypatch.setenv("LOCAL_MCP_BASE_URL", "http://localhost:3000")

    from local_mcp.auth import HtpasswdAuth
    from local_mcp.token_db import TokenDB

    return HtpasswdAuth(db=TokenDB(token_db_path))


@pytest.mark.parametrize(
    "prefix",
    [
        "",
        "at_",
        "rt_",
        "code_",
    ],
)
def test_generate_token_format(auth_instance, prefix):
    token = auth_instance._generate_token(prefix)
    assert token.startswith(prefix)
    assert len(token) > len(prefix) + 20  # Sufficient randomness


def test_generate_token_uniqueness(auth_instance):
    tokens = {auth_instance._generate_token() for _ in range(100)}
    assert len(tokens) == 100  # All unique


def test_verify_credentials_with_valid_credentials(temp_dir, monkeypatch):
    import sys

    for mod in list(sys.modules.keys()):
        if mod.startswith("local_mcp"):
            del sys.modules[mod]

    from passlib.apache import HtpasswdFile

    htpasswd_path = temp_dir / ".htpasswd"
    htpasswd = HtpasswdFile(str(htpasswd_path), new=True)
    htpasswd.set_password("testuser", "testpass")
    htpasswd.save()

    token_db_path = temp_dir / ".token_db.json"
    monkeypatch.setenv("LOCAL_MCP_HTPASSWD", str(htpasswd_path))
    monkeypatch.setenv("LOCAL_MCP_TOKEN_DB", str(token_db_path))
    monkeypatch.setenv("LOCAL_MCP_BASE_URL", "http://localhost:3000")

    from local_mcp.auth import HtpasswdAuth
    from local_mcp.token_db import TokenDB

    auth = HtpasswdAuth(db=TokenDB(token_db_path))

    assert auth._verify_credentials("testuser", "testpass") is True
    assert not auth._verify_credentials("testuser", "wrongpass")
    assert not auth._verify_credentials("wronguser", "testpass")


def test_cleanup_expired_removes_old_tokens(auth_instance):
    # Add some tokens with past expiration
    auth_instance._db.set_token(
        "expired",
        StoredToken(
            user="test",
            scopes=[],
            expires_at=time.time() - 3600,  # Expired 1 hour ago
            client_id="test",
        ),
    )

    auth_instance._db.set_token(
        "valid",
        StoredToken(
            user="test",
            scopes=[],
            expires_at=time.time() + 3600,  # Valid for 1 more hour
            client_id="test",
        ),
    )

    auth_instance._db.cleanup_expired()

    assert auth_instance._db.get_token("expired") is None
    assert auth_instance._db.get_token("valid") is not None


async def test_refresh_token_outlives_access_token(auth_instance, monkeypatch):
    now = time.time()
    access, refresh = auth_instance._create_tokens("test", "learn-web", [])
    monkeypatch.setattr(
        time, "time", lambda: now + auth_instance.ACCESS_TOKEN_LIFETIME + 1
    )
    client = await auth_instance.get_client("learn-web")

    assert await auth_instance.load_access_token(access) is None
    loaded = await auth_instance.load_refresh_token(client, refresh)
    assert loaded is not None

    rotated = await auth_instance.exchange_refresh_token(client, loaded, [])
    assert rotated.refresh_token != refresh
    assert await auth_instance.load_access_token(rotated.access_token) is not None
    assert await auth_instance.load_refresh_token(client, refresh) is None


# Async tests


@pytest.mark.parametrize("client_id", ["anime-watch-cli", "learn-web"])
async def test_get_client_returns_preconfigured_clients(auth_instance, client_id):
    client = await auth_instance.get_client(client_id)

    assert client.client_id == client_id
    assert client.client_secret is None


async def test_preconfigured_client_wins_over_db_entry(auth_instance):
    auth_instance._db.set_client(
        "anime-watch-cli",
        Client(client_id="anime-watch-cli", client_secret="x", redirect_uris=[CLAUDE_CALLBACK]),
    )

    client = await auth_instance.get_client("anime-watch-cli")

    assert client.client_secret is None


async def test_get_client_rejects_unknown_without_persisting(auth_instance, temp_dir):
    assert await auth_instance.get_client("new-client-id") is None
    assert not (temp_dir / ".token_db.json").exists()


async def test_register_client_stores_client_with_secret(auth_instance):
    client = await auth_instance.register_client(
        OAuthClientInformationFull(client_id="given", redirect_uris=["http://localhost/callback"])
    )
    assert client.client_secret.startswith("secret_")
    assert (await auth_instance.get_client("given")).client_secret == client.client_secret


@pytest.mark.parametrize("redirect_uri", DISALLOWED_REDIRECTS[:3])
async def test_register_client_rejects_disallowed_redirects(auth_instance, temp_dir, redirect_uri):
    info = OAuthClientInformationFull(client_id="x", redirect_uris=[CLAUDE_CALLBACK, redirect_uri])

    with pytest.raises(RegistrationError):
        await auth_instance.register_client(info)
    assert not (temp_dir / ".token_db.json").exists()


@pytest.mark.asyncio
async def test_revoke_token_removes_both_types(auth_instance):
    auth_instance._db.set_token(
        "test-token",
        StoredToken(
            user="test",
            scopes=[],
            expires_at=time.time() + 3600,
            client_id="test",
        ),
    )
    auth_instance._db.set_refresh_token(
        "test-token",
        StoredToken(
            user="test",
            scopes=[],
            expires_at=time.time() + 3600,
            client_id="test",
        ),
    )

    await auth_instance.revoke_token(
        AccessToken(token="test-token", client_id="test", scopes=[])
    )

    assert auth_instance._db.get_token("test-token") is None
    assert auth_instance._db.get_refresh_token("test-token") is None


@pytest.mark.asyncio
async def test_load_access_token_returns_none_for_missing(auth_instance):
    result = await auth_instance.load_access_token("nonexistent")
    assert result is None


@pytest.mark.asyncio
async def test_load_refresh_token_returns_none_for_missing(auth_instance):
    client = Client(client_id="test", client_secret=None, redirect_uris=["http://localhost"])
    result = await auth_instance.load_refresh_token(client, "nonexistent")
    assert result is None


@pytest.mark.parametrize(
    "client_id, requested, expected",
    [
        ("anime-watch-cli", [], ["files"]),
        ("anime-watch-cli", ["files"], ["files"]),
        ("claude-ai-client", [], []),
        ("claude-ai-client", ["files"], []),
        ("claude-ai-client", ["user", "files"], ["user"]),
    ],
)
def test_create_tokens_grants_files_scope_only_to_files_clients(
    auth_instance, client_id, requested, expected
):
    access, refresh = auth_instance._create_tokens("test", client_id, requested)

    assert auth_instance._db.get_token(access).scopes == expected
    assert auth_instance._db.get_refresh_token(refresh).scopes == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers, expected",
    [
        ([(b"authorization", b"Bearer valid-token")], 204),
        ([(b"authorization", b"Bearer mcp-only-token")], 401),
        ([(b"authorization", b"Bearer expired-token")], 401),
        ([(b"authorization", b"Bearer unknown-token")], 401),
        ([(b"authorization", b"Basic valid-token")], 401),
        ([], 401),
    ],
)
async def test_files_auth(auth_instance, headers, expected):
    from starlette.requests import Request

    for token, scopes, ttl in [
        ("valid-token", ["files"], 3600),
        ("mcp-only-token", [], 3600),
        ("expired-token", ["files"], -1),
    ]:
        auth_instance._db.set_token(
            token,
            StoredToken(
                user="test",
                scopes=scopes,
                expires_at=time.time() + ttl,
                client_id="test",
            ),
        )
    request = Request({"type": "http", "method": "GET", "headers": headers})

    response = await auth_instance.handle_files_auth(request)

    assert response.status_code == expected
    assert response.body == b""


def test_verify_credentials_accepts_bcrypt_2y(auth_instance, temp_dir):
    import bcrypt

    hashed = bcrypt.hashpw(b"testpass", bcrypt.gensalt(7, prefix=b"2b"))
    hashed = b"$2y$" + hashed[4:]
    (temp_dir / ".htpasswd").write_bytes(b"testuser:" + hashed + b"\n")

    assert auth_instance._verify_credentials("testuser", "testpass") is True
    assert not auth_instance._verify_credentials("testuser", "wrongpass")


@pytest.mark.parametrize(
    "peer, headers, expected",
    [
        ("127.0.0.1", {"x-real-ip": "1.2.3.4"}, "1.2.3.4"),
        ("127.0.0.1", {"x-forwarded-for": "1.2.3.4, 10.0.0.1"}, "1.2.3.4"),
        ("127.0.0.1", {"x-real-ip": "1.2.3.4", "x-forwarded-for": "5.6.7.8"}, "1.2.3.4"),
        ("127.0.0.1", {}, "127.0.0.1"),
        ("9.9.9.9", {"x-real-ip": "1.2.3.4"}, "9.9.9.9"),
        ("9.9.9.9", {"x-forwarded-for": "1.2.3.4"}, "9.9.9.9"),
    ],
)
def test_client_ip_trusts_proxy_headers_only_from_localhost(peer, headers, expected):
    from starlette.requests import Request

    from local_mcp.auth import client_ip

    request = Request(
        {
            "type": "http",
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
            "client": (peer, 12345),
        }
    )

    assert client_ip(request) == expected


@pytest.mark.parametrize(
    "username, expected",
    [
        ("alice", "user=alice "),
        ("evil\nauth failure: login user=x ip=6.6.6.6", "user=evilauthfailure:loginuser=xip=6.6.6.6 "),
        ("x ip=6.6.6.6", "user=xip=6.6.6.6 "),
        ("a b\tc", "user=abc "),
        ("x" * 100, f"user={'x' * 64} "),
    ],
)
@pytest.mark.asyncio
async def test_failed_login_logs_one_sanitised_line(auth_instance, caplog, username, expected):
    from urllib.parse import urlencode

    from starlette.requests import Request

    body = urlencode({"username": username, "password": "hunter2"}).encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "headers": [
                (b"content-type", b"application/x-www-form-urlencoded"),
                (b"x-real-ip", b"93.152.221.151"),
            ],
            "client": ("127.0.0.1", 12345),
            "query_string": b"",
        },
        receive,
    )

    await auth_instance._handle_login(request)

    [record] = caplog.records
    assert record.levelname == "WARNING"
    assert record.getMessage() == f"auth failure: login {expected}ip=93.152.221.151"
    assert "hunter2" not in caplog.text


@pytest.mark.parametrize(
    "headers, logged",
    [
        ([(b"authorization", b"Bearer unknown-token")], ["auth failure: files user=- ip=1.2.3.4"]),
        ([], []),
    ],
)
@pytest.mark.asyncio
async def test_files_auth_logs_only_invalid_presented_tokens(auth_instance, caplog, headers, logged):
    from starlette.requests import Request

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "headers": [*headers, (b"x-real-ip", b"1.2.3.4")],
            "client": ("127.0.0.1", 12345),
        }
    )

    await auth_instance.handle_files_auth(request)

    assert [r.getMessage() for r in caplog.records] == logged


# Full HTTP flows through the library's handlers


@pytest.fixture
def http(auth_instance, temp_dir):
    htpasswd = HtpasswdFile(str(temp_dir / ".htpasswd"), new=True)
    htpasswd.set_password("testuser", "testpass")
    htpasswd.save()
    app = Starlette(routes=auth_instance.get_routes(mcp_path="/mcp"))
    with TestClient(app, base_url="http://localhost:3000", follow_redirects=False) as tc:
        yield tc


PKCE_VERIFIER = "x" * 43
PKCE_CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(PKCE_VERIFIER.encode()).digest())
    .decode()
    .rstrip("=")
)


def query(url):
    return parse_qs(urlsplit(url).query)


def issuer(http):
    return http.get("/.well-known/oauth-authorization-server").json()["issuer"]


def authorize_params(client_id, redirect_uri):
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": PKCE_CHALLENGE,
        "code_challenge_method": "S256",
        "state": "st",
    }


@pytest.mark.parametrize("redirect_uri", DISALLOWED_REDIRECTS[:5])
def test_register_endpoint_rejects_disallowed_redirect(http, temp_dir, redirect_uri):
    response = http.post("/register", json={"redirect_uris": [redirect_uri]})

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"
    assert not (temp_dir / ".token_db.json").exists()


def test_register_endpoint_accepts_claude_callback(http):
    response = http.post("/register", json={"redirect_uris": [CLAUDE_CALLBACK]})

    assert response.status_code == 201
    assert response.json()["client_secret"]


def test_register_endpoint_rejects_oversized_metadata(http, temp_dir):
    response = http.post(
        "/register", json={"redirect_uris": [CLAUDE_CALLBACK], "client_name": "x" * 900_000}
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_client_metadata"
    assert not (temp_dir / ".token_db.json").exists()


@pytest.mark.parametrize("body", [b"", b"not json", b"\xff\xfe", b"[]", b'"text"'])
def test_register_endpoint_rejects_undecodable_body(http, temp_dir, body):
    response = http.post("/register", content=body)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_client_metadata"
    assert not (temp_dir / ".token_db.json").exists()


def fill_clients(auth_instance, monkeypatch, issued_at):
    """Fill the client table with c0 (oldest), c1, c2; return the db."""
    monkeypatch.setattr(auth_instance, "MAX_CLIENTS", 3)
    db = auth_instance._db
    for n in range(3):
        db.set_client(
            f"c{n}",
            Client(
                client_id=f"c{n}", redirect_uris=[CLAUDE_CALLBACK], client_id_issued_at=issued_at + n
            ),
        )
    return db


def test_register_at_client_limit_evicts_oldest_unused_client(http, auth_instance, monkeypatch):
    db = fill_clients(auth_instance, monkeypatch, issued_at=1_000_000)
    db.set_refresh_token("rt", StoredToken("u", [], time.time() + 3600, "c0"))
    db.set_pending_auth("p", PendingAuth("c1", CLAUDE_CALLBACK, [], None, None, time.time() + 60))

    response = http.post("/register", json={"redirect_uris": [CLAUDE_CALLBACK]})

    assert response.status_code == 201
    assert sorted(db._clients) == sorted(["c0", "c1", response.json()["client_id"]])


@pytest.mark.parametrize(
    "issued_at,token_holders",
    [
        # Still within the time a first login may take
        (time.time() - 30, []),
        # Old, but every client has a session
        (1_000_000, ["c0", "c1", "c2"]),
    ],
    ids=["fresh", "in use"],
)
def test_register_refused_when_no_client_can_be_evicted(
    http, auth_instance, monkeypatch, issued_at, token_holders
):
    db = fill_clients(auth_instance, monkeypatch, int(issued_at))
    for client_id in token_holders:
        db.set_refresh_token(f"rt_{client_id}", StoredToken("u", [], time.time() + 3600, client_id))

    response = http.post("/register", json={"redirect_uris": [CLAUDE_CALLBACK]})

    assert response.status_code == 400
    assert sorted(db._clients) == ["c0", "c1", "c2"]


def test_authorize_rejects_unknown_client_without_persisting(http, temp_dir):
    response = http.get("/authorize", params=authorize_params("phish", "http://localhost/cb"))

    assert response.status_code == 400
    assert not (temp_dir / ".token_db.json").exists()


@pytest.mark.parametrize(
    "client_id, redirect_uri",
    [
        ("anime-watch-cli", "https://attacker.example/cb"),
        ("anime-watch-cli", "http://127.0.0.1@evil.com/callback"),
        ("learn-web", "https://attacker.example/learn.html"),
        ("learn-web", "http://localhost:8976/callback"),
        ("anime-watch-cli", CLAUDE_CALLBACK),
        ("anime-watch-cli", "http://localhost:8976/other"),
        ("anime-watch-cli", "http://127.0.0.1:8976/callback"),
        ("anime-watch-cli", "http://localhost:8976/callback?x=1"),
    ],
)
def test_authorize_rejects_unregistered_redirect_for_preconfigured_client(
    http, client_id, redirect_uri
):
    response = http.get("/authorize", params=authorize_params(client_id, redirect_uri))

    assert response.status_code == 400
    assert "location" not in response.headers


@pytest.mark.parametrize(
    "redirect_uri",
    ["http://localhost:8976/callback", "http://localhost:18372/callback"],
)
def test_anime_cli_full_flow_gets_files_token(http, auth_instance, redirect_uri):
    authorized = http.get("/authorize", params=authorize_params("anime-watch-cli", redirect_uri))
    pending = authorized.headers["location"].split("pending=")[1]
    login = http.post(
        "/login", data={"username": "testuser", "password": "testpass", "pending": pending}
    )
    location = login.headers["location"]
    code = location.split("code=")[1].split("&")[0]

    token = http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": "anime-watch-cli",
            "code_verifier": PKCE_VERIFIER,
        },
        auth=("anime-watch-cli", ""),
    )

    assert location.startswith(f"{redirect_uri}?code=")
    assert query(location)["iss"] == [issuer(http)]
    assert token.status_code == 200
    assert auth_instance._db.get_token(token.json()["access_token"]).scopes == ["files"]


@pytest.mark.parametrize(
    "client_id, redirect_uri",
    [
        ("learn-web", "https://media.ahiru.pl/learn.html"),
        ("learn-web", "http://localhost:8765/learn.html"),
        ("anime-watch-cli", "http://localhost:8976/callback"),
        ("anime-watch-cli", "http://localhost:9999/callback"),
        ("anime-watch-cli", "http://localhost/callback"),
    ],
)
def test_authorize_accepts_preconfigured_client_own_redirect(http, client_id, redirect_uri):
    response = http.get("/authorize", params=authorize_params(client_id, redirect_uri))

    assert response.status_code == 302
    assert "/login?pending=" in response.headers["location"]


def test_metadata_advertises_rfc9207_iss(http):
    metadata = http.get("/.well-known/oauth-authorization-server").json()

    assert metadata["authorization_response_iss_parameter_supported"] is True
    assert metadata["issuer"] == "http://localhost:3000/"
    assert metadata["authorization_endpoint"] == "http://localhost:3000/authorize"


@pytest.mark.parametrize(
    "overrides, error",
    [({"scope": "bogus"}, "invalid_scope"), ({"response_type": "token"}, "unsupported_response_type")],
)
def test_authorize_error_redirect_carries_iss(http, overrides, error):
    params = {**authorize_params("anime-watch-cli", "http://localhost:8976/callback"), **overrides}

    response = http.get("/authorize", params=params)

    redirected = query(response.headers["location"])
    assert response.status_code == 302
    assert (redirected["error"], redirected["state"], redirected["iss"]) == (
        [error],
        ["st"],
        [issuer(http)],
    )


@pytest.mark.parametrize(
    "registered, requested",
    [("read write", "read write"), ("read write", "read"), ("read write", ""), (None, "")],
)
def test_authorize_accepts_registered_scopes(http, registered, requested):
    client_id = http.post(
        "/register",
        json={"redirect_uris": [CLAUDE_CALLBACK], **({"scope": registered} if registered else {})},
    ).json()["client_id"]
    params = {**authorize_params(client_id, CLAUDE_CALLBACK), "scope": requested}

    response = http.get("/authorize", params=params)

    assert "pending=" in response.headers["location"]


def test_authorize_success_hands_off_to_login_without_iss(http):
    response = http.get(
        "/authorize", params=authorize_params("anime-watch-cli", "http://localhost:8976/callback")
    )

    assert "iss" not in query(response.headers["location"])


@pytest.mark.parametrize(
    "registered, presented, expected",
    [
        (CLAUDE_CALLBACK, CLAUDE_CALLBACK, 302),
        (CLAUDE_CALLBACK, "https://claude.com/api/mcp/auth_callback", 400),
        (CLAUDE_CALLBACK, "http://localhost:3118/callback", 400),
        ("http://localhost:3118/callback", "http://localhost:3118/callback", 302),
        ("http://localhost:3118/callback", "http://localhost:3119/callback", 302),
        ("http://localhost:3118/callback", "http://localhost/callback", 302),
        ("http://127.0.0.1:3118/callback", "http://127.0.0.1:50000/callback", 302),
        ("http://localhost:3118/callback", "http://localhost:3118/other", 400),
        ("http://localhost:3118/callback", "http://127.0.0.1:3118/callback", 400),
        ("http://localhost:3118/callback", "http://localhost:3118/callback?x=1", 400),
        ("http://localhost:3118/callback", "http://localhost:3118@evil.com/callback", 400),
        ("https://chatgpt.com/connector_platform_oauth_redirect", "https://chatgpt.com/connector_platform_oauth_redirect", 302),
    ],
)
def test_authorize_pins_dcr_client_to_registered_redirect(http, registered, presented, expected):
    client_id = http.post("/register", json={"redirect_uris": [registered]}).json()["client_id"]

    response = http.get("/authorize", params=authorize_params(client_id, presented))

    assert response.status_code == expected


def test_secretless_stored_client_can_still_refresh(http, auth_instance):
    """Clients the server auto-created before DCR was enforced have no secret."""
    db = auth_instance._db
    db.set_client(
        "legacy",
        Client(
            client_id="legacy",
            client_secret=None,
            redirect_uris=[CLAUDE_CALLBACK],
            token_endpoint_auth_method="client_secret_basic",
        ),
    )
    db.set_refresh_token("rt_legacy", StoredToken("u", [], time.time() + 3600, "legacy"))

    response = http.post(
        "/token",
        data={"grant_type": "refresh_token", "refresh_token": "rt_legacy", "client_id": "legacy"},
        auth=("legacy", ""),
    )

    assert response.status_code == 200
    assert response.json()["refresh_token"]


def test_public_extension_client_needs_no_secret(http):
    metadata = http.get("/.well-known/oauth-authorization-server").json()
    registered = http.post(
        "/register",
        json={"redirect_uris": [CHROME_EXTENSION_REDIRECT], "token_endpoint_auth_method": "none"},
    ).json()
    client_id = registered["client_id"]
    authorized = http.get(
        "/authorize", params=authorize_params(client_id, CHROME_EXTENSION_REDIRECT)
    )
    pending = authorized.headers["location"].split("pending=")[1]
    login = http.post(
        "/login", data={"username": "testuser", "password": "testpass", "pending": pending}
    )
    token = http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": query(login.headers["location"])["code"][0],
            "redirect_uri": CHROME_EXTENSION_REDIRECT,
            "client_id": client_id,
            "code_verifier": PKCE_VERIFIER,
        },
    )
    refresh = {
        "grant_type": "refresh_token",
        "refresh_token": token.json()["refresh_token"],
        "client_id": client_id,
    }
    refreshed = http.post("/token", data=refresh)
    replayed = http.post("/token", data=refresh)

    assert "none" in metadata["token_endpoint_auth_methods_supported"]
    assert registered["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in registered
    assert token.status_code == 200
    assert refreshed.status_code == 200
    assert replayed.status_code == 401
    assert replayed.json()["error"] == "invalid_grant"


def anime_cli_tokens(http):
    redirect_uri = "http://localhost:8976/callback"
    authorized = http.get("/authorize", params=authorize_params("anime-watch-cli", redirect_uri))
    pending = authorized.headers["location"].split("pending=")[1]
    login = http.post(
        "/login", data={"username": "testuser", "password": "testpass", "pending": pending}
    )
    return http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": query(login.headers["location"])["code"][0],
            "redirect_uri": redirect_uri,
            "client_id": "anime-watch-cli",
            "code_verifier": PKCE_VERIFIER,
        },
        auth=("anime-watch-cli", ""),
    ).json()


@pytest.mark.parametrize("kind", ["access_token", "refresh_token"])
def test_revoke_endpoint_revokes_token(http, auth_instance, kind):
    tokens = anime_cli_tokens(http)

    response = http.post(
        "/revoke",
        data={"token": tokens[kind], "client_id": "anime-watch-cli", "client_secret": ""},
        auth=("anime-watch-cli", ""),
    )

    assert response.status_code == 200
    assert auth_instance._db.get_token(tokens[kind]) is None
    assert auth_instance._db.get_refresh_token(tokens[kind]) is None


def login_page_for(http, client_id, redirect_uri):
    authorized = http.get("/authorize", params=authorize_params(client_id, redirect_uri))
    return http.get(authorized.headers["location"]).text


def test_login_page_shows_self_registered_client(http, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1765065600.0)  # 2025-12-07 UTC
    client_id = http.post(
        "/register",
        json={"redirect_uris": [CLAUDE_CALLBACK], "client_name": "<b>Totally Claude</b>"},
    ).json()["client_id"]

    page = login_page_for(http, client_id, CLAUDE_CALLBACK)

    assert "&lt;b&gt;Totally Claude&lt;/b&gt;" in page
    assert "<b>Totally Claude</b>" not in page
    assert "self-registered 2025-12-07" in page
    assert "claude.ai" in page


def test_login_page_shows_preconfigured_client(http):
    page = login_page_for(http, "anime-watch-cli", "http://localhost:8976/callback")

    assert "anime-watch-cli" in page
    assert "preconfigured" in page
    assert "localhost" in page
    assert "self-registered" not in page
