"""Stateless tools/call over streamable HTTP with a bearer token."""

import base64
import json
import sys
import time

import pytest
from starlette.testclient import TestClient


def _purge_local_mcp_modules():
    """Drop cached local_mcp modules so settings re-read the environment."""
    for name in [m for m in sys.modules if m.startswith("local_mcp")]:
        del sys.modules[name]


@pytest.fixture
def client_and_token(temp_dir, monkeypatch):
    """Server app in stateless mode, backed by a temp token DB with one token."""
    monkeypatch.setenv("ANIME_BASE_PATH", str(temp_dir))
    monkeypatch.setenv("LOCAL_MCP_TOKEN_DB", str(temp_dir / ".token_db.json"))
    monkeypatch.setenv("LOCAL_MCP_HTPASSWD", str(temp_dir / ".htpasswd"))
    monkeypatch.setenv("LEARN_DB", str(temp_dir / "learn.db"))

    # Dirs/files the anime tools expect under ANIME_BASE_PATH
    (temp_dir / "stalled").mkdir()
    (temp_dir / ".watch" / "start").mkdir(parents=True)
    (temp_dir / ".anime_history").touch()

    from local_mcp.token_db import StoredToken, TokenDB

    db = TokenDB(temp_dir / ".token_db.json")
    db.set_token(
        "test-token",
        StoredToken(
            user="tester",
            scopes=["user"],
            expires_at=time.time() + 3600,
            client_id="test",
        ),
    )
    db.set_token(
        "files-token",
        StoredToken(user="tester", scopes=["files"], expires_at=time.time() + 3600, client_id="anime-watch-cli"),
    )

    # Rebuild the server stack against the patched environment
    _purge_local_mcp_modules()
    import local_mcp.server as server

    app = server.mcp.http_app(
        transport="streamable-http",
        path="/mcp",
        middleware=server.custom_middleware,
        stateless_http=True,
    )
    with TestClient(app) as tc:
        yield tc, "test-token"

    # Don't leak modules built against the temp env into later tests
    _purge_local_mcp_modules()


def _parse_sse(text: str) -> dict:
    for line in text.splitlines():
        if line.startswith("data: "):
            return json.loads(line[len("data: "):])
    raise AssertionError(f"No data line in: {text!r}")


def test_sessionless_tools_call_with_bearer(client_and_token):
    tc, token = client_and_token
    resp = tc.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "anime_library", "arguments": {}}},
    )
    assert resp.status_code == 200
    body = _parse_sse(resp.text)
    assert body["id"] == 1
    assert "result" in body


def test_sessionless_call_without_token_rejected(client_and_token):
    tc, _ = client_and_token
    resp = tc.post(
        "/mcp",
        headers={"Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "anime_library", "arguments": {}}},
    )
    assert resp.status_code in (401, 403)


def basic(credentials: bytes) -> dict:
    return {"Authorization": "Basic " + base64.b64encode(credentials).decode()}


TOKEN_FORM = b"grant_type=authorization_code&code=bogus&code_verifier=" + b"x" * 43


def test_token_endpoint_takes_client_id_from_basic_auth(client_and_token):
    tc, _ = client_and_token
    resp = tc.post(
        "/token",
        headers={"Content-Type": "application/x-www-form-urlencoded", **basic(b"anime-watch-cli:")},
        content=TOKEN_FORM,
    )

    # Got past client authentication: only the code is wrong.
    assert resp.json()["error"] == "invalid_grant"


@pytest.mark.parametrize("path,headers,body,status", [
    ("/token", {"Authorization": "Basic abc"}, TOKEN_FORM, 400),
    ("/token", basic(b"\xff\xfe:"), TOKEN_FORM, 400),
    ("/token", basic(b"anime-watch-cli:"), b"\xff\xfe", 400),
    ("/x/token", {"Authorization": "Basic abc"}, TOKEN_FORM, 404),
    ("/tokens", {"Authorization": "Basic abc"}, TOKEN_FORM, 404),
])
def test_malformed_token_requests_are_client_errors(client_and_token, path, headers, body, status):
    tc, _ = client_and_token
    resp = tc.post(
        path,
        headers={"Content-Type": "application/x-www-form-urlencoded", **headers},
        content=body,
    )

    assert resp.status_code == status


@pytest.mark.parametrize("path", ["/token", "/mcp", "/learn/sync"])
def test_cross_origin_preflight_is_answered(client_and_token, path):
    """learn.html runs on media.ahiru.pl and calls both endpoints from a browser."""
    tc, _ = client_and_token
    resp = tc.options(
        path,
        headers={
            "Origin": "https://media.ahiru.pl",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )

    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == "*"
    assert resp.headers["access-control-allow-headers"] == "authorization,content-type"


def test_learn_sync_with_bearer(client_and_token):
    tc, token = client_and_token
    event = {"item": "食べる", "event": "good", "id": "e1", "ts": "2026-11-05T12:00:00+09:00"}
    resp = tc.post(
        "/learn/sync",
        headers={"Authorization": f"Bearer {token}"},
        json={"deck": "ja", "device": "laptop", "cursor": 0, "events": [event]},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert [i["item"] for i in body["items"]] == ["食べる"]
    assert body["cursor"] >= body["items"][0]["seq"]
    assert body["rejected"] == []
    assert body["config"]["fsrs"]["algorithm"] == "FSRS-6"


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic x"}])
def test_learn_sync_requires_a_valid_bearer(client_and_token, headers):
    tc, _ = client_and_token
    resp = tc.post("/learn/sync", headers=headers, json={"deck": "ja"})
    assert resp.status_code == 401


@pytest.mark.parametrize("body", [
    b"not json", b"[]", b'{"cursor": 0}', b'{"deck": "ja", "cursor": "x"}',
    b'{"deck": "ja", "events": {}}', b'{"deck": "ja", "device": 3}',
])
def test_learn_sync_rejects_malformed_bodies(client_and_token, body):
    tc, token = client_and_token
    resp = tc.post("/learn/sync", headers={"Authorization": f"Bearer {token}"}, content=body)
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_request"


def test_files_only_token_is_treated_alike_by_mcp_and_learn_sync(client_and_token):
    tc, _ = client_and_token
    headers = {"Authorization": "Bearer files-token"}
    mcp = tc.post(
        "/mcp",
        headers={**headers, "Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    sync = tc.post("/learn/sync", headers=headers, json={"deck": "ja"})
    assert (mcp.status_code == 200) == (sync.status_code == 200), (mcp.status_code, sync.status_code)
