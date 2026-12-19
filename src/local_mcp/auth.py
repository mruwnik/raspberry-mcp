"""htpasswd-based OAuth authentication for local-mcp."""

import html
import logging
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from string import Template
from urllib.parse import urlsplit

from fastmcp.server.auth import AccessToken, OAuthProvider
from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import REGISTRATION_PATH, build_metadata, cors_middleware
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from passlib.apache import HtpasswdFile
from pydantic import AnyUrl
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from local_mcp.settings import HTPASSWD_PATH, SERVER_BASE_URL
from local_mcp.token_db import (
    Client,
    PendingAuth,
    StoredAuthCode,
    StoredToken,
    TokenDB,
    redirect_uri_allowed,
)

logger = logging.getLogger(__name__)

AS_METADATA_PATH = "/.well-known/oauth-authorization-server"

# Only these clients may stream from the files host; other clients' tokens
# (e.g. the Claude.ai connector, held off-box) must not grant media access.
FILES_CLIENTS = {"anime-watch-cli"}
FILES_SCOPE = "files"

def registration_error(description: str) -> JSONResponse:
    return JSONResponse(
        {"error": "invalid_client_metadata", "error_description": description},
        status_code=400,
    )


class RegistrationGuard:
    """Refuses oversized /register bodies before the SDK handler stores them.

    An ASGI app rather than a request handler, because the wrapped route is one.
    """

    def __init__(self, app: ASGIApp, max_bytes: int):
        self._app = app
        self._max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["method"] != "POST":
            return await self._app(scope, receive, send)
        body = await Request(scope, receive).body()
        if len(body) > self._max_bytes:
            return await registration_error("Client metadata too large")(scope, receive, send)

        replayed = iter([{"type": "http.request", "body": body, "more_body": False}])

        async def replay() -> Message:
            return next(replayed, None) or await receive()

        await self._app(scope, replay, send)


class IssOnClientRedirects:
    """Adds RFC 9207 `iss` to the redirects /authorize sends back to a client."""

    def __init__(self, app: ASGIApp, issuer: str, login_url: str):
        self._app = app
        self._issuer = issuer
        self._login_url = login_url

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_iss(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                location = headers.get("location")
                # The success path hands off to our login page; only redirects
                # back to the client (errors) are authorization responses here.
                if location and not location.startswith(self._login_url):
                    headers["location"] = construct_redirect_uri(
                        location, iss=self._issuer
                    )
            await send(message)

        await self._app(scope, receive, send_with_iss)


class PinnedClient(Client):
    """First-party client: one of its own registered redirect_uris.

    These are fixed in code, so they bypass the allowlist meant for DCR clients.
    """

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        return self.registered_redirect_uri(redirect_uri)


# First-party public clients that can't store a DCR secret. They send Basic
# "<id>:" at /token; InjectClientIdMiddleware turns that into a client_id.
PRECONFIGURED_CLIENTS = {
    client.client_id: client
    for client in (
        PinnedClient(
            client_id="anime-watch-cli",
            redirect_uris=[AnyUrl("http://localhost:8976/callback")],
        ),
        PinnedClient(
            client_id="learn-web",
            redirect_uris=[
                AnyUrl("https://media.ahiru.pl/learn.html"),
                AnyUrl("http://localhost:8765/learn.html"),
            ],
        ),
    )
}

DAY = 24 * 3600

LOGIN_TEMPLATE = Template(
    (Path(__file__).parent / "templates" / "login.html").read_text()
)


def client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "-"
    # Proxy headers are only honest when nginx on this host set them.
    if peer != "127.0.0.1":
        return peer
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return request.headers.get("x-real-ip") or forwarded or peer


def log_auth_failure(kind: str, request: Request, user: str = "-") -> None:
    # Stable format parsed by CrowdSec on ahiru. Whitespace and control chars are
    # stripped so an attacker-chosen username can't forge fields or lines.
    user = "".join(c for c in user if c.isprintable() and not c.isspace())[:64]
    logger.warning(f"auth failure: {kind} user={user or '-'} ip={client_ip(request)}")


class HtpasswdAuth(OAuthProvider):
    """OAuth provider using htpasswd file for authentication.

    Set htpasswd file path via LOCAL_MCP_HTPASSWD env var (default: .htpasswd).
    Create with: htpasswd -c .htpasswd username
    """

    ACCESS_TOKEN_LIFETIME = DAY
    # Must outlive the access token, or an expired client can never refresh.
    # A year so rarely used clients survive long idle spells; each refresh
    # rotates the token, so a leaked one is only good until the next refresh.
    REFRESH_TOKEN_LIFETIME = 365 * DAY
    AUTH_CODE_LIFETIME = 600  # 10 minutes
    PENDING_AUTH_LIFETIME = 600  # 10 minutes
    # /register is unauthenticated and clients never expire, so both the
    # number of clients and the size of each are capped.
    MAX_CLIENTS = 50
    MAX_REGISTRATION_BYTES = 8 * 1024
    # A new client is not evicted before it has had time to start a login.
    CLIENT_GRACE = 600

    def __init__(self, db: TokenDB):
        super().__init__(
            base_url=SERVER_BASE_URL,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        )
        self._db = db
        self._issuer = str(self.base_url)
        self._login_url = f"{self._issuer.rstrip('/')}/login"

    # --- Helpers ---

    def _generate_token(self, prefix: str = "") -> str:
        return f"{prefix}{secrets.token_urlsafe(32)}"

    def _verify_credentials(self, username: str, password: str) -> bool:
        if not HTPASSWD_PATH.exists():
            return False
        htpasswd = HtpasswdFile(str(HTPASSWD_PATH))
        return htpasswd.check_password(username, password) is True

    def _create_tokens(
        self, user: str, client_id: str, scopes: list[str]
    ) -> tuple[str, str]:
        """Create and store access + refresh tokens. Returns (access_token, refresh_token)."""
        now = time.time()
        scopes = [s for s in scopes if s != FILES_SCOPE]
        if client_id in FILES_CLIENTS:
            scopes = [*scopes, FILES_SCOPE]
        access_token = self._generate_token("at_")
        refresh_token = self._generate_token("rt_")

        self._db.set_token(
            access_token,
            StoredToken(
                user=user,
                scopes=scopes,
                expires_at=now + self.ACCESS_TOKEN_LIFETIME,
                client_id=client_id,
            ),
        )
        self._db.set_refresh_token(
            refresh_token,
            StoredToken(
                user=user,
                scopes=scopes,
                expires_at=now + self.REFRESH_TOKEN_LIFETIME,
                client_id=client_id,
            ),
        )
        return access_token, refresh_token

    def _make_oauth_token(
        self, access_token: str, refresh_token: str, scopes: list[str]
    ) -> OAuthToken:
        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=self.ACCESS_TOKEN_LIFETIME,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh_token,
        )

    # --- Login Routes ---

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        routes = [self._with_rfc9207(route) for route in super().get_routes(mcp_path)]
        routes.append(
            Route("/login", endpoint=self._handle_login, methods=["GET", "POST"])
        )
        routes.append(Route("/files-auth", endpoint=self.handle_files_auth))
        return routes

    def _with_rfc9207(self, route: Route) -> Route:
        """RFC 9207: put `iss` on every authorization response, and say so.

        Guards clients against mix-up attacks; ChatGPT also requires it for its
        stable connector callback.
        """
        if route.path == "/authorize":
            return Route(
                route.path,
                endpoint=IssOnClientRedirects(route.endpoint, self._issuer, self._login_url),
                methods=route.methods,
            )
        if route.path == AS_METADATA_PATH:
            return Route(
                route.path,
                endpoint=cors_middleware(self._handle_metadata, ["GET", "OPTIONS"]),
                methods=["GET", "OPTIONS"],
            )
        if route.path == REGISTRATION_PATH:
            return Route(
                route.path,
                endpoint=RegistrationGuard(route.endpoint, self.MAX_REGISTRATION_BYTES),
                methods=route.methods,
            )
        return route

    async def _handle_metadata(self, request: Request) -> Response:
        metadata = build_metadata(
            self.base_url,
            self.service_documentation_url,
            self.client_registration_options,
            self.revocation_options,
        )
        return JSONResponse(
            {
                **metadata.model_dump(mode="json", exclude_none=True),
                "token_endpoint_auth_methods_supported": [
                    *(metadata.token_endpoint_auth_methods_supported or []),
                    "none",
                ],
                "authorization_response_iss_parameter_supported": True,
            },
            headers={"Cache-Control": "public, max-age=3600"},
        )

    def bearer(self, request: Request, kind: str) -> StoredToken | None:
        """The request's unexpired bearer token, for routes outside the MCP endpoint.

        Reads the token db directly: load_access_token's cleanup rewrites the db file,
        and the files host hits this on every range request.
        """
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        stored = self._db.get_token(token) if scheme == "Bearer" else None
        if stored and stored.expires_at > time.time():
            return stored
        if token:
            log_auth_failure(kind, request)
        return None

    async def handle_files_auth(self, request: Request) -> Response:
        """nginx auth_request target for the files host."""
        stored = self.bearer(request, "files")
        if stored and FILES_SCOPE in stored.scopes:
            return Response(status_code=204)
        if stored:
            log_auth_failure("files", request)
        return Response(status_code=401)

    async def _handle_login(self, request: Request):
        pending_id = request.query_params.get("pending", "")

        if request.method == "GET":
            return self._login_page(pending_id)

        form = await request.form()
        username = str(form.get("username", ""))
        password = str(form.get("password", ""))
        pending_id = str(form.get("pending", pending_id))

        if not self._verify_credentials(username, password):
            log_auth_failure("login", request, username)
            return self._login_page(pending_id, "Invalid username or password")

        pending = self._db.pop_pending_auth(pending_id) if pending_id else None
        if not pending:
            return HTMLResponse("Session expired. Please try again.", status_code=400)

        code = self._generate_token("code_")
        self._db.set_auth_code(
            code,
            StoredAuthCode(
                code=code,
                client_id=pending.client_id,
                redirect_uri=pending.redirect_uri,
                scopes=pending.scopes,
                code_challenge=pending.code_challenge,
                expires_at=time.time() + self.AUTH_CODE_LIFETIME,
                user=username,
                redirect_uri_provided_explicitly=pending.redirect_uri_provided_explicitly,
            ),
        )

        return RedirectResponse(
            construct_redirect_uri(
                pending.redirect_uri,
                code=code,
                state=pending.state or None,
                iss=self._issuer,
            ),
            status_code=302,
        )

    def _login_page(self, pending_id: str, error: str | None = None) -> HTMLResponse:
        error_html = f'<div class="error">{html.escape(error)}</div>' if error else ""
        pending_field = (
            f'<input type="hidden" name="pending" value="{html.escape(pending_id)}">'
            if pending_id
            else ""
        )
        return HTMLResponse(
            LOGIN_TEMPLATE.substitute(
                error_html=error_html,
                pending_field=pending_field,
                client_html=self._client_html(pending_id),
            )
        )

    def _client_html(self, pending_id: str) -> str:
        """Who gets access: a self-registered client can borrow any allowed callback."""
        pending = self._db.get_pending_auth(pending_id) if pending_id else None
        client = self._find_client(pending.client_id) if pending else None
        if not pending or not client:
            return ""
        if client.client_id in PRECONFIGURED_CLIENTS:
            origin = "preconfigured"
        elif client.client_id_issued_at:
            issued = datetime.fromtimestamp(client.client_id_issued_at, UTC)
            origin = f"self-registered {issued:%Y-%m-%d}"
        else:
            origin = "self-registered, date unknown"
        name = html.escape(client.client_name or client.client_id or "")
        host = html.escape(urlsplit(pending.redirect_uri).hostname or "")
        return (
            f'<div class="client">Granting access to <b>{name}</b> ({origin}),'
            f" returning to <b>{host}</b></div>"
        )

    # --- OAuth Provider Interface ---

    async def get_client(self, client_id: str) -> Client | None:
        return self._find_client(client_id)

    def _find_client(self, client_id: str) -> Client | None:
        return PRECONFIGURED_CLIENTS.get(client_id) or self._db.get_client(client_id)

    async def register_client(
        self, client_info: OAuthClientInformationFull
    ) -> OAuthClientInformationFull:
        bad_uris = [
            str(uri)
            for uri in client_info.redirect_uris or []
            if not redirect_uri_allowed(uri)
        ]
        if bad_uris or not client_info.redirect_uris:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description=f"redirect_uris not allowed: {bad_uris}",
            )
        self._db.cleanup_expired()
        while self._db.client_count() >= self.MAX_CLIENTS:
            if not self._db.evict_unused_client(time.time() - self.CLIENT_GRACE):
                raise RegistrationError(
                    error="invalid_client_metadata",
                    error_description="Client limit reached; try again later",
                )
        client_id = client_info.client_id
        # Public clients (browser extensions, PKCE only) can't keep a secret.
        if client_info.token_endpoint_auth_method == "none":
            client_secret, auth_method = None, "none"
        else:
            client_secret = client_info.client_secret or self._generate_token("secret_")
            auth_method = "client_secret_basic"

        client_info.client_id = client_id
        client_info.client_secret = client_secret
        client_info.token_endpoint_auth_method = auth_method

        self._db.set_client(
            client_id,
            Client(
                client_id=client_id,
                client_secret=client_secret,
                redirect_uris=client_info.redirect_uris,
                client_name=client_info.client_name,
                scope=client_info.scope,
                client_id_issued_at=client_info.client_id_issued_at,
                token_endpoint_auth_method=auth_method,
            ),
        )
        return client_info

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        pending_id = self._generate_token("pending_")
        self._db.set_pending_auth(
            pending_id,
            PendingAuth(
                client_id=client.client_id or "",
                redirect_uri=str(params.redirect_uri),
                scopes=params.scopes or [],
                state=params.state,
                code_challenge=params.code_challenge or "",
                expires_at=time.time() + self.PENDING_AUTH_LIFETIME,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            ),
        )
        return f"{str(self.base_url).rstrip('/')}/login?pending={pending_id}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, code: str
    ) -> AuthorizationCode | None:
        self._db.cleanup_expired()
        stored = self._db.get_auth_code(code)
        if not stored:
            return None
        return AuthorizationCode(
            code=stored.code,
            client_id=stored.client_id,
            redirect_uri=AnyUrl(stored.redirect_uri),
            scopes=stored.scopes,
            code_challenge=stored.code_challenge or "",
            expires_at=stored.expires_at,
            redirect_uri_provided_explicitly=stored.redirect_uri_provided_explicitly,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, auth_code: AuthorizationCode
    ) -> OAuthToken:
        stored = self._db.pop_auth_code(auth_code.code)
        if not stored:
            raise ValueError("Invalid authorization code")
        access, refresh = self._create_tokens(
            stored.user, auth_code.client_id, auth_code.scopes
        )
        return self._make_oauth_token(access, refresh, auth_code.scopes)

    async def load_access_token(self, token: str) -> AccessToken | None:
        self._db.cleanup_expired()
        stored = self._db.get_token(token)
        if not stored:
            return None
        return AccessToken(
            token=token,
            client_id=stored.client_id,
            scopes=stored.scopes,
            expires_at=int(stored.expires_at),
            claims={"user": stored.user, "sub": stored.user},
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, token: str
    ) -> RefreshToken | None:
        self._db.cleanup_expired()
        stored = self._db.get_refresh_token(token)
        if not stored:
            return None
        return RefreshToken(
            token=token,
            client_id=stored.client_id,
            scopes=stored.scopes,
            expires_at=int(stored.expires_at),
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        stored = self._db.pop_refresh_token(refresh_token.token)
        if not stored:
            raise ValueError("Invalid refresh token")
        token_scopes = scopes or refresh_token.scopes
        access, refresh = self._create_tokens(
            stored.user, refresh_token.client_id, token_scopes
        )
        return self._make_oauth_token(access, refresh, token_scopes)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self._db.delete_token(token.token)
        self._db.delete_refresh_token(token.token)
