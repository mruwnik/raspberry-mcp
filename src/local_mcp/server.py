"""Local MCP server entry point."""

import base64
from urllib.parse import quote, unquote

import json

import anyio
import uvicorn
from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from local_mcp.auth import HtpasswdAuth
from local_mcp.lib import learn
from local_mcp.settings import SERVER_HOST, SERVER_PORT, TOKEN_DB_PATH
from local_mcp.token_db import TokenDB
from local_mcp.tools import anime_mcp, learn_mcp, music_mcp


def basic_client_id(credentials: str) -> str:
    """Client id from Basic credentials. Raises ValueError if malformed."""
    return unquote(base64.b64decode(credentials).decode().split(":")[0])


class InjectClientIdMiddleware(BaseHTTPMiddleware):
    """Extract client_id from Basic auth and inject into form body if missing."""

    async def dispatch(self, request: Request, call_next):
        auth = request.headers.get("authorization", "")
        if (
            request.url.path != "/token"
            or request.method != "POST"
            or not auth.startswith("Basic ")
        ):
            return await call_next(request)
        body = await request.body()
        if b"client_id=" in body:
            return await call_next(request)
        try:
            client_id = basic_client_id(auth[6:])
        except ValueError:
            return JSONResponse(
                {
                    "error": "invalid_request",
                    "error_description": "Malformed Basic authorization header",
                },
                status_code=400,
            )
        request._body = b"client_id=" + quote(client_id, safe="").encode() + b"&" + body
        return await call_next(request)


# Create the MCP server with auth always enabled
auth = HtpasswdAuth(db=TokenDB(TOKEN_DB_PATH))
mcp = FastMCP(
    name="local-mcp",
    instructions="Local MCP server with music/MPD control, anime download, and spaced-repetition learning tools.",
    auth=auth,
)


def bad_request(description: str) -> JSONResponse:
    return JSONResponse(
        {"error": "invalid_request", "error_description": description}, status_code=400
    )


@mcp.custom_route("/learn/sync", methods=["POST"])
async def learn_sync(request: Request) -> JSONResponse:
    """Bulk sync for the Language Lens extension; a plain route so it costs no model context."""
    if not auth.bearer(request, "learn-sync"):
        return JSONResponse(
            {"error": "invalid_token"},
            status_code=401,
            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
        )
    try:
        body = json.loads(await request.body())
    except (json.JSONDecodeError, UnicodeDecodeError):
        return bad_request("Body must be JSON")
    if not isinstance(body, dict) or not isinstance(body.get("deck"), str):
        return bad_request("Body must be an object with a deck")
    cursor, events, device = body.get("cursor", 0), body.get("events", []), body.get("device")
    if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0:
        return bad_request("cursor must be a non-negative integer")
    if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
        return bad_request("events must be a list of objects")
    if device is not None and not isinstance(device, str):
        return bad_request("device must be a string")
    result = await anyio.to_thread.run_sync(learn.sync, body["deck"], device, cursor, events)
    return JSONResponse(result)

# Mount tool subservers
mcp.mount(anime_mcp)
mcp.mount(learn_mcp)
mcp.mount(music_mcp)

# Custom middleware for OAuth flow
custom_middleware = [
    Middleware(InjectClientIdMiddleware),
    Middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    ),
]


def main() -> None:
    """Run the server with HTTP transport."""
    http_app = mcp.http_app(
        transport="streamable-http",
        path="/mcp",
        middleware=custom_middleware,
        stateless_http=True,
    )
    # Open SSE streams never close by themselves; without a cap uvicorn waits
    # until systemd's TimeoutStopSec (15s) SIGKILLs it.
    uvicorn.run(http_app, host=SERVER_HOST, port=SERVER_PORT, timeout_graceful_shutdown=5)


if __name__ == "__main__":
    main()
