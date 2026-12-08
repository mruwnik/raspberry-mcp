"""Local MCP server entry point."""

import base64
from urllib.parse import quote, unquote

import uvicorn
from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from local_mcp.auth import HtpasswdAuth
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
mcp = FastMCP(
    name="local-mcp",
    instructions="Local MCP server with music/MPD control, anime download, and spaced-repetition learning tools.",
    auth=HtpasswdAuth(db=TokenDB(TOKEN_DB_PATH)),
)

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
    uvicorn.run(http_app, host=SERVER_HOST, port=SERVER_PORT)


if __name__ == "__main__":
    main()
