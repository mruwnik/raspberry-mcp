"""JSON-backed token database for OAuth state persistence."""

import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, urlsplit

from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull
from pydantic import AnyUrl, model_validator

# CLI clients listen on an ephemeral port, so any port and path is fine there.
LOOPBACK_REDIRECT_HOSTS = {"localhost", "127.0.0.1"}
ALLOWED_REDIRECT_URIS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
}
# chrome.identity.launchWebAuthFlow only intercepts this origin; the host is the extension id.
CHROME_EXTENSION_REDIRECT = re.compile(r"https://[a-p]{32}\.chromiumapp\.org/")


def is_loopback(parts: SplitResult) -> bool:
    return (
        parts.scheme == "http"
        and parts.hostname in LOOPBACK_REDIRECT_HOSTS
        and "@" not in parts.netloc
    )


def redirect_uri_allowed(uri: str | AnyUrl) -> bool:
    uri = str(uri)
    return (
        uri in ALLOWED_REDIRECT_URIS
        or CHROME_EXTENSION_REDIRECT.fullmatch(uri) is not None
        or is_loopback(urlsplit(uri))
    )


def redirect_uri_matches(registered: str | AnyUrl, presented: str | AnyUrl) -> bool:
    """Exact match, except loopback ports may differ (RFC 8252 §7.3)."""
    if str(registered) == str(presented):
        return True
    reg, pres = urlsplit(str(registered)), urlsplit(str(presented))
    return (
        is_loopback(reg)
        and is_loopback(pres)
        and reg._replace(netloc=reg.hostname) == pres._replace(netloc=pres.hostname)
    )


class Client(OAuthClientInformationFull):
    """A registered redirect_uri (see redirect_uri_matches), also allowlisted.

    The allowlist check also covers clients registered before it existed.
    """

    @model_validator(mode="after")
    def secretless_is_public(self) -> "Client":
        # The SDK refuses a secret-based method without a stored secret, which
        # is how first-party and pre-DCR clients were always recorded.
        if not self.client_secret:
            self.token_endpoint_auth_method = "none"
        return self

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        # The SDK splits on single spaces, so "scope=" would request the scope "".
        return super().validate_scope(" ".join((requested_scope or "").split()) or None)

    def registered_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is None:
            return super().validate_redirect_uri(None)
        if not any(redirect_uri_matches(r, redirect_uri) for r in self.redirect_uris or []):
            raise InvalidRedirectUriError(f"Redirect URI '{redirect_uri}' not registered")
        return redirect_uri

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        validated = self.registered_redirect_uri(redirect_uri)
        if not redirect_uri_allowed(validated):
            raise InvalidRedirectUriError(f"Redirect URI '{validated}' not allowed")
        return validated


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def migrate_tokens(tokens: dict[str, dict]) -> dict[str, dict]:
    """Rekey plaintext-keyed entries (which carry a "token" field) by hash."""
    return {
        (token_hash(key) if "token" in value else key): {
            k: v for k, v in value.items() if k != "token"
        }
        for key, value in tokens.items()
    }


@dataclass
class StoredToken:
    """Stored token information. Keyed by token_hash, never the token itself."""

    user: str
    scopes: list[str]
    expires_at: float
    client_id: str


@dataclass
class StoredAuthCode:
    """Authorization code for OAuth flow."""

    code: str
    client_id: str
    redirect_uri: str
    scopes: list[str]
    code_challenge: str | None
    expires_at: float
    user: str
    redirect_uri_provided_explicitly: bool = True


@dataclass
class PendingAuth:
    """Pending authorization request waiting for login."""

    client_id: str
    redirect_uri: str
    scopes: list[str]
    state: str | None
    code_challenge: str | None
    expires_at: float
    redirect_uri_provided_explicitly: bool = True


class TokenDB:
    """JSON-backed token database."""

    def __init__(self, db_path: Path):
        self._path = db_path
        self._tokens: dict[str, StoredToken] = {}
        self._auth_codes: dict[str, StoredAuthCode] = {}
        self._refresh_tokens: dict[str, StoredToken] = {}
        self._clients: dict[str, Client] = {}
        self._pending_auths: dict[str, PendingAuth] = {}
        self._load()

    def _load(self) -> None:
        """Load state from JSON file."""
        if not self._path.exists():
            return

        self._path.chmod(0o600)
        try:
            data = json.loads(self._path.read_text())
        except json.JSONDecodeError:
            return  # Start fresh on corruption
        # Anything else raises: a schema mismatch must not wipe live sessions.
        tokens = migrate_tokens(data.get("tokens", {}))
        refresh_tokens = migrate_tokens(data.get("refresh_tokens", {}))
        self._tokens = {k: StoredToken(**v) for k, v in tokens.items()}
        self._refresh_tokens = {k: StoredToken(**v) for k, v in refresh_tokens.items()}
        self._auth_codes = {
            k: StoredAuthCode(**v) for k, v in data.get("auth_codes", {}).items()
        }
        self._pending_auths = {
            k: PendingAuth(**v) for k, v in data.get("pending_auths", {}).items()
        }
        self._clients = {
            k: Client.model_validate(v) for k, v in data.get("clients", {}).items()
        }
        if tokens != data.get("tokens", {}) or refresh_tokens != data.get(
            "refresh_tokens", {}
        ):
            self._save()

    def _save(self) -> None:
        """Persist state to JSON file."""
        data: dict[str, Any] = {
            "tokens": {k: asdict(v) for k, v in self._tokens.items()},
            "auth_codes": {k: asdict(v) for k, v in self._auth_codes.items()},
            "refresh_tokens": {k: asdict(v) for k, v in self._refresh_tokens.items()},
            "pending_auths": {k: asdict(v) for k, v in self._pending_auths.items()},
            "clients": {k: v.model_dump(mode="json") for k, v in self._clients.items()},
        }
        tmp = self._path.with_name(f"{self._path.name}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data, indent=2))
        tmp.chmod(0o600)  # O_CREAT's mode is ignored if a stale tmp exists
        os.replace(tmp, self._path)

    def cleanup_expired(self) -> None:
        """Remove expired tokens and codes."""
        now = time.time()
        stores = (
            self._tokens,
            self._auth_codes,
            self._refresh_tokens,
            self._pending_auths,
        )
        expired = [
            (store, key)
            for store in stores
            for key, value in store.items()
            if value.expires_at <= now
        ]
        if not expired:
            return
        for store, key in expired:
            del store[key]
        self._save()

    def _pop(self, store: dict[str, Any], key: str) -> Any:
        """Remove key from store. A miss must not rewrite the file: bearer
        lookups and revocations run on unauthenticated input."""
        if key not in store:
            return None
        result = store.pop(key)
        self._save()
        return result

    # Access tokens
    def get_token(self, token: str) -> StoredToken | None:
        return self._tokens.get(token_hash(token))

    def set_token(self, token: str, data: StoredToken) -> None:
        self._tokens[token_hash(token)] = data
        self._save()

    def delete_token(self, token: str) -> None:
        self._pop(self._tokens, token_hash(token))

    # Auth codes
    def get_auth_code(self, code: str) -> StoredAuthCode | None:
        return self._auth_codes.get(code)

    def set_auth_code(self, code: str, data: StoredAuthCode) -> None:
        self._auth_codes[code] = data
        self._save()

    def pop_auth_code(self, code: str) -> StoredAuthCode | None:
        return self._pop(self._auth_codes, code)

    # Refresh tokens
    def get_refresh_token(self, token: str) -> StoredToken | None:
        return self._refresh_tokens.get(token_hash(token))

    def set_refresh_token(self, token: str, data: StoredToken) -> None:
        self._refresh_tokens[token_hash(token)] = data
        self._save()

    def pop_refresh_token(self, token: str) -> StoredToken | None:
        return self._pop(self._refresh_tokens, token_hash(token))

    def delete_refresh_token(self, token: str) -> None:
        self._pop(self._refresh_tokens, token_hash(token))

    # Clients
    def get_client(self, client_id: str) -> Client | None:
        return self._clients.get(client_id)

    def set_client(self, client_id: str, client: Client) -> None:
        self._clients[client_id] = client
        self._save()

    def client_count(self) -> int:
        return len(self._clients)

    def evict_unused_client(self, issued_before: float) -> bool:
        """Forget the oldest client issued before the cutoff that has no token
        and no login under way."""
        in_use = {
            entry.client_id
            for store in (
                self._tokens,
                self._refresh_tokens,
                self._auth_codes,
                self._pending_auths,
            )
            for entry in store.values()
        }
        unused = [
            (client.client_id_issued_at or 0, client_id)
            for client_id, client in self._clients.items()
            if client_id not in in_use
        ]
        if not unused or min(unused)[0] >= issued_before:
            return False
        self._pop(self._clients, min(unused)[1])
        return True

    # Pending auths
    def get_pending_auth(self, pending_id: str) -> PendingAuth | None:
        return self._pending_auths.get(pending_id)

    def set_pending_auth(self, pending_id: str, data: PendingAuth) -> None:
        self._pending_auths[pending_id] = data
        self._save()

    def pop_pending_auth(self, pending_id: str) -> PendingAuth | None:
        return self._pop(self._pending_auths, pending_id)
