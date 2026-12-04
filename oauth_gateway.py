#!/usr/bin/env python3
"""Self-hosted OAuth authorization server and Streamable HTTP gateway."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import ssl
import time
from contextlib import contextmanager
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, web


LOG = logging.getLogger("unifi_mcp_oauth")
SESSION_COOKIE = "unifi_mcp_oauth"
SESSION_LIFETIME = 12 * 60 * 60
AUTH_CODE_LIFETIME = 60
ACCESS_TOKEN_LIFETIME = 15 * 60
LOGIN_WINDOW = 15 * 60
LOGIN_MAX_ATTEMPTS = 10
REGISTRATION_WINDOW = 60 * 60
REGISTRATION_MAX_ATTEMPTS = 20
MAX_REQUEST_SIZE = 8 * 1024 * 1024
HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        try:
            return bool(super().__exit__(exc_type, exc, traceback))
        finally:
            self.close()


@contextmanager
def database(path: str) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(path, timeout=5, factory=ClosingConnection)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt$16384$8$1${_b64url(salt)}${_b64url(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, n, r, p, salt_text, expected_text = encoded.split("$")
        if algorithm != "scrypt":
            return False
        salt = base64.urlsafe_b64decode(salt_text + "=" * (-len(salt_text) % 4))
        expected = base64.urlsafe_b64decode(
            expected_text + "=" * (-len(expected_text) % 4)
        )
        actual = hashlib.scrypt(
            password.encode(), salt=salt, n=int(n), r=int(r), p=int(p)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _secure_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _valid_redirect_uri(uri: str) -> bool:
    if not uri or len(uri) > 2048 or any(ord(char) < 0x20 for char in uri):
        return False
    try:
        parsed = urlsplit(uri)
        if not parsed.scheme or parsed.fragment or parsed.username or parsed.password:
            return False
        if parsed.scheme == "https":
            return bool(parsed.hostname)
        if parsed.scheme == "http":
            host = parsed.hostname or ""
            if host.lower() == "localhost":
                return True
            try:
                return ipaddress.ip_address(host).is_loopback
            except ValueError:
                return False
        return parsed.scheme not in {"javascript", "data", "file"}
    except ValueError:
        return False


def _pkce_challenge(verifier: str) -> str:
    return _b64url(hashlib.sha256(verifier.encode("ascii")).digest())


def _redirect_with_params(uri: str, values: dict[str, str]) -> str:
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query.extend(values.items())
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )


def _json_response(data: dict[str, Any], status: int = 200) -> web.Response:
    return web.json_response(
        data,
        status=status,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _form_value(form: Any, key: str) -> str:
    if hasattr(form, "getall") and len(form.getall(key, [])) > 1:
        return ""
    value = form.get(key, "")
    return value if isinstance(value, str) else ""


def _login_page(csrf: str, error: str = "") -> web.Response:
    error_html = f'<p role="alert">{html.escape(error)}</p>' if error else ""
    body = f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>UniFi MCP sign in</title></head>
<body>
<main>
<h1>Sign in to UniFi MCP</h1>
{error_html}
<form method="post" action="/login">
<input type="hidden" name="csrf" value="{html.escape(csrf, quote=True)}">
<label>Username <input name="username" autocomplete="username" required></label>
<label>Password <input type="password" name="password" autocomplete="current-password" required></label>
<button type="submit">Authorize and sign in</button>
</form>
</main>
</body>
</html>"""
    return web.Response(
        text=body,
        content_type="text/html",
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        },
    )


def _consent_page(client_name: str, redirect_uri: str, csrf: str) -> web.Response:
    body = f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Authorize MCP client</title></head>
<body>
<main>
<h1>Authorize MCP client</h1>
<p><strong>{html.escape(client_name)}</strong> requests access to the UniFi MCP server.</p>
<p>Permission level: the server's configured MCP role.</p>
<p>Redirect URI: <code>{html.escape(redirect_uri)}</code></p>
<form method="post" action="/consent">
<input type="hidden" name="csrf" value="{html.escape(csrf, quote=True)}">
<button type="submit" name="decision" value="approve">Approve</button>
<button type="submit" name="decision" value="deny">Deny</button>
</form>
</main>
</body>
</html>"""
    return web.Response(
        text=body,
        content_type="text/html",
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        },
    )


class GatewayConfig:
    def __init__(self) -> None:
        self.issuer = os.environ.get("OAUTH_ISSUER", "").rstrip("/")
        if not self.issuer.startswith("https://"):
            raise ValueError("OAUTH_ISSUER must be an https URL")
        issuer_url = urlsplit(self.issuer)
        if (
            not issuer_url.hostname
            or issuer_url.path
            or issuer_url.query
            or issuer_url.fragment
            or issuer_url.username
            or issuer_url.password
        ):
            raise ValueError("OAUTH_ISSUER must be an https origin with no path")
        self.resource = f"{self.issuer}/mcp"
        self.backend_url = os.environ.get(
            "MCP_BACKEND_URL",
            f"http://127.0.0.1:{os.environ.get('MCP_SERVER_PORT', '3000')}/mcp",
        )
        if urlsplit(self.backend_url).scheme != "http":
            raise ValueError("MCP_BACKEND_URL must use private HTTP")
        self.backend_token = os.environ.get("MCP_AUTH_TOKEN", "")
        self.admin_username = os.environ.get("OAUTH_ADMIN_USERNAME", "")
        self.admin_password_hash = os.environ.get("OAUTH_ADMIN_PASSWORD_HASH", "")
        self.database_path = os.environ.get(
            "OAUTH_DATABASE_PATH", "/var/lib/unifi-mcp-gateway/oauth.sqlite3"
        )
        self.bind_host = os.environ.get("OAUTH_GATEWAY_HOST", "0.0.0.0")
        self.port = int(os.environ.get("OAUTH_GATEWAY_PORT", "3443"))
        self.certificate_path = os.environ.get(
            "OAUTH_TLS_CERT", "/etc/unifi-mcp-gateway/tls.crt"
        )
        self.private_key_path = os.environ.get(
            "OAUTH_TLS_KEY", "/etc/unifi-mcp-gateway/tls.key"
        )
        if not self.backend_token:
            raise ValueError("MCP_AUTH_TOKEN is required")
        if not self.admin_username or not self.admin_password_hash:
            raise ValueError("OAuth administrator credentials are required")
        if not 1 <= self.port <= 65535:
            raise ValueError("OAUTH_GATEWAY_PORT must be between 1 and 65535")


def create_app(config: GatewayConfig) -> web.Application:
    os.makedirs(os.path.dirname(config.database_path), mode=0o700, exist_ok=True)
    with database(config.database_path) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS oauth_clients (
                client_id TEXT PRIMARY KEY,
                client_name TEXT NOT NULL,
                redirect_uris TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS oauth_sessions (
                session_id TEXT PRIMARY KEY,
                csrf_token TEXT NOT NULL,
                auth_request TEXT,
                authenticated INTEGER NOT NULL DEFAULT 0,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS oauth_codes (
                code_hash TEXT PRIMARY KEY,
                client_id TEXT NOT NULL,
                redirect_uri TEXT NOT NULL,
                resource TEXT NOT NULL,
                code_challenge TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS oauth_tokens (
                token_hash TEXT PRIMARY KEY,
                resource TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
                token_hash TEXT PRIMARY KEY,
                client_id TEXT NOT NULL,
                resource TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS login_attempts (
                remote_address TEXT PRIMARY KEY,
                window_started INTEGER NOT NULL,
                attempt_count INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS registration_attempts (
                remote_address TEXT PRIMARY KEY,
                window_started INTEGER NOT NULL,
                attempt_count INTEGER NOT NULL
            );
            """
        )
    os.chmod(config.database_path, 0o600)

    app = web.Application(client_max_size=MAX_REQUEST_SIZE)
    app["config"] = config

    async def client_session_context(application: web.Application):
        timeout = ClientTimeout(
            total=None, connect=15, sock_connect=15, sock_read=None
        )
        application["http_session"] = ClientSession(
            timeout=timeout, auto_decompress=False
        )
        yield
        await application["http_session"].close()

    app.cleanup_ctx.append(client_session_context)

    def session_row(session_id: str) -> sqlite3.Row | None:
        now = int(time.time())
        with database(config.database_path) as connection:
            connection.execute(
                "DELETE FROM oauth_sessions WHERE expires_at <= ?", (now,)
            )
            return connection.execute(
                "SELECT * FROM oauth_sessions WHERE session_id = ? AND expires_at > ?",
                (session_id, now),
            ).fetchone()

    def create_session(
        auth_request: dict[str, str] | None = None, authenticated: bool = False
    ) -> tuple[str, str]:
        session_id = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        with database(config.database_path) as connection:
            connection.execute(
                """
                INSERT INTO oauth_sessions
                    (session_id, csrf_token, auth_request, authenticated, expires_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    csrf,
                    json.dumps(auth_request) if auth_request else None,
                    int(authenticated),
                    int(time.time()) + SESSION_LIFETIME,
                ),
            )
        return session_id, csrf

    def issue_code(auth_request: dict[str, str]) -> str:
        code = secrets.token_urlsafe(32)
        with database(config.database_path) as connection:
            connection.execute(
                "INSERT INTO oauth_codes VALUES (?, ?, ?, ?, ?, ?)",
                (
                    _hash_token(code),
                    auth_request["client_id"],
                    auth_request["redirect_uri"],
                    auth_request["resource"],
                    auth_request["code_challenge"],
                    int(time.time()) + AUTH_CODE_LIFETIME,
                ),
            )
        return code

    async def metadata(_: web.Request) -> web.Response:
        return _json_response(
            {
                "issuer": config.issuer,
                "authorization_endpoint": f"{config.issuer}/authorize",
                "token_endpoint": f"{config.issuer}/token",
                "registration_endpoint": f"{config.issuer}/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_methods_supported": ["none"],
                "code_challenge_methods_supported": ["S256"],
                "scopes_supported": ["mcp"],
                "resource_parameter_supported": True,
            }
        )

    async def resource_metadata(_: web.Request) -> web.Response:
        return _json_response(
            {
                "resource": config.resource,
                "authorization_servers": [config.issuer],
                "scopes_supported": ["mcp"],
                "bearer_methods_supported": ["header"],
            }
        )

    async def register(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, web.HTTPBadRequest):
            return _json_response({"error": "invalid_client_metadata"}, 400)
        if not isinstance(body, dict):
            return _json_response({"error": "invalid_client_metadata"}, 400)
        redirect_uris = body.get("redirect_uris")
        if (
            not isinstance(redirect_uris, list)
            or not redirect_uris
            or len(redirect_uris) > 20
            or any(
                not isinstance(uri, str) or not _valid_redirect_uri(uri)
                for uri in redirect_uris
            )
            or len(set(redirect_uris)) != len(redirect_uris)
        ):
            return _json_response({"error": "invalid_redirect_uri"}, 400)
        client_name = body.get("client_name", "MCP client")
        if (
            not isinstance(client_name, str)
            or not client_name.strip()
            or len(client_name) > 128
        ):
            return _json_response({"error": "invalid_client_metadata"}, 400)

        remote_address = request.remote or "unknown"
        now = int(time.time())
        with database(config.database_path) as connection:
            connection.execute(
                "DELETE FROM registration_attempts WHERE window_started < ?",
                (now - REGISTRATION_WINDOW,),
            )
            attempts = connection.execute(
                "SELECT * FROM registration_attempts WHERE remote_address = ?",
                (remote_address,),
            ).fetchone()
            if attempts and attempts["attempt_count"] >= REGISTRATION_MAX_ATTEMPTS:
                return _json_response({"error": "rate_limited"}, 429)
            if attempts:
                connection.execute(
                    "UPDATE registration_attempts SET attempt_count = attempt_count + 1 WHERE remote_address = ?",
                    (remote_address,),
                )
            else:
                connection.execute(
                    "INSERT INTO registration_attempts VALUES (?, ?, 1)",
                    (remote_address, now),
                )
        client_id = secrets.token_urlsafe(24)
        with database(config.database_path) as connection:
            connection.execute(
                "INSERT INTO oauth_clients VALUES (?, ?, ?, ?)",
                (
                    client_id,
                    client_name.strip(),
                    json.dumps(redirect_uris),
                    int(time.time()),
                ),
            )
        return _json_response(
            {
                "client_id": client_id,
                "client_id_issued_at": int(time.time()),
                "client_name": client_name.strip(),
                "redirect_uris": redirect_uris,
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
            201,
        )

    def valid_authorization_request(
        request: web.Request,
    ) -> tuple[dict[str, str] | None, str]:
        params = request.query
        for key in (
            "response_type",
            "client_id",
            "redirect_uri",
            "resource",
            "code_challenge",
            "code_challenge_method",
            "state",
        ):
            if len(params.getall(key, [])) != 1:
                return None, "invalid_request"
        if len(params.getall("scope", [])) > 1:
            return None, "invalid_request"
        values = {
            "client_id": params.get("client_id", ""),
            "redirect_uri": params.get("redirect_uri", ""),
            "resource": params.get("resource", ""),
            "code_challenge": params.get("code_challenge", ""),
            "state": params.get("state", ""),
        }
        if (
            params.get("response_type") != "code"
            or not all(values.values())
            or params.get("code_challenge_method") != "S256"
            or params.get("scope", "mcp") not in {"mcp", ""}
            or values["resource"] != config.resource
        ):
            return None, "invalid_request"
        with database(config.database_path) as connection:
            client = connection.execute(
                "SELECT redirect_uris FROM oauth_clients WHERE client_id = ?",
                (values["client_id"],),
            ).fetchone()
        if not client:
            return None, "unauthorized_client"
        if values["redirect_uri"] not in json.loads(client["redirect_uris"]):
            return None, "invalid_request"
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{43}", values["code_challenge"])
            or len(values["state"]) > 1024
        ):
            return None, "invalid_request"
        return values, ""

    def set_session_cookie(response: web.StreamResponse, session_id: str) -> None:
        response.set_cookie(
            SESSION_COOKIE,
            session_id,
            max_age=SESSION_LIFETIME,
            httponly=True,
            secure=True,
            samesite="Lax",
            path="/",
        )

    async def authorize(request: web.Request) -> web.StreamResponse:
        auth_request, error = valid_authorization_request(request)
        if auth_request is None:
            return _json_response({"error": error}, 400)

        old_session_id = request.cookies.get(SESSION_COOKIE, "")
        session = session_row(old_session_id) if old_session_id else None
        if session and session["authenticated"]:
            csrf = secrets.token_urlsafe(32)
            with database(config.database_path) as connection:
                connection.execute(
                    """
                    UPDATE oauth_sessions
                    SET csrf_token = ?, auth_request = ?, expires_at = ?
                    WHERE session_id = ?
                    """,
                    (
                        csrf,
                        json.dumps(auth_request),
                        int(time.time()) + SESSION_LIFETIME,
                        old_session_id,
                    ),
                )
                client = connection.execute(
                    "SELECT client_name FROM oauth_clients WHERE client_id = ?",
                    (auth_request["client_id"],),
                ).fetchone()
            return _consent_page(
                client["client_name"], auth_request["redirect_uri"], csrf
            )

        session_id, csrf = create_session(auth_request)
        response = _login_page(csrf)
        set_session_cookie(response, session_id)
        return response

    def login_allowed(remote_address: str) -> bool:
        now = int(time.time())
        with database(config.database_path) as connection:
            connection.execute(
                "DELETE FROM login_attempts WHERE window_started < ?",
                (now - LOGIN_WINDOW,),
            )
            row = connection.execute(
                "SELECT * FROM login_attempts WHERE remote_address = ?",
                (remote_address,),
            ).fetchone()
            return not row or row["attempt_count"] < LOGIN_MAX_ATTEMPTS

    def record_login_failure(remote_address: str) -> None:
        now = int(time.time())
        with database(config.database_path) as connection:
            row = connection.execute(
                "SELECT * FROM login_attempts WHERE remote_address = ?",
                (remote_address,),
            ).fetchone()
            if row and row["window_started"] >= now - LOGIN_WINDOW:
                connection.execute(
                    "UPDATE login_attempts SET attempt_count = attempt_count + 1 WHERE remote_address = ?",
                    (remote_address,),
                )
            else:
                connection.execute(
                    "INSERT OR REPLACE INTO login_attempts VALUES (?, ?, 1)",
                    (remote_address, now),
                )

    async def login(request: web.Request) -> web.StreamResponse:
        old_session_id = request.cookies.get(SESSION_COOKIE, "")
        session = session_row(old_session_id) if old_session_id else None
        if not session or not session["auth_request"]:
            return web.Response(status=400, text="Authorization request expired")
        try:
            form = await request.post()
        except (ValueError, web.HTTPBadRequest):
            return web.Response(status=400, text="Invalid form")
        csrf = _form_value(form, "csrf")
        if not _secure_equal(csrf, session["csrf_token"]):
            return web.Response(status=400, text="Invalid login session")

        remote_address = request.remote or "unknown"
        if not login_allowed(remote_address):
            return web.Response(status=429, text="Too many login attempts")
        username = _form_value(form, "username")
        password = _form_value(form, "password")
        valid = (
            _secure_equal(username, config.admin_username)
            and verify_password(password, config.admin_password_hash)
        )
        if not valid:
            record_login_failure(remote_address)
            return _login_page(session["csrf_token"], "Invalid username or password")

        auth_request = json.loads(session["auth_request"])
        with database(config.database_path) as connection:
            connection.execute(
                "DELETE FROM oauth_sessions WHERE session_id = ?", (old_session_id,)
            )
        new_session_id, csrf = create_session(auth_request, authenticated=True)
        with database(config.database_path) as connection:
            client = connection.execute(
                "SELECT client_name FROM oauth_clients WHERE client_id = ?",
                (auth_request["client_id"],),
            ).fetchone()
        response = _consent_page(
            client["client_name"], auth_request["redirect_uri"], csrf
        )
        set_session_cookie(response, new_session_id)
        with database(config.database_path) as connection:
            connection.execute(
                "DELETE FROM login_attempts WHERE remote_address = ?",
                (remote_address,),
            )
        return response

    async def consent(request: web.Request) -> web.StreamResponse:
        session_id = request.cookies.get(SESSION_COOKIE, "")
        session = session_row(session_id) if session_id else None
        if not session or not session["authenticated"] or not session["auth_request"]:
            return web.Response(status=400, text="Authorization request expired")
        try:
            form = await request.post()
        except (ValueError, web.HTTPBadRequest):
            return web.Response(status=400, text="Invalid form")
        csrf = _form_value(form, "csrf")
        if not _secure_equal(csrf, session["csrf_token"]):
            return web.Response(status=400, text="Invalid authorization session")
        auth_request = json.loads(session["auth_request"])
        if _form_value(form, "decision") == "approve":
            redirect_values = {
                "code": issue_code(auth_request),
                "state": auth_request["state"],
            }
        else:
            redirect_values = {
                "error": "access_denied",
                "state": auth_request["state"],
            }
        with database(config.database_path) as connection:
            connection.execute(
                "UPDATE oauth_sessions SET auth_request = NULL WHERE session_id = ?",
                (session_id,),
            )
        return web.HTTPFound(
            location=_redirect_with_params(
                auth_request["redirect_uri"], redirect_values
            )
        )

    async def token(request: web.Request) -> web.Response:
        try:
            form = await request.post()
        except (ValueError, web.HTTPBadRequest):
            return _json_response({"error": "invalid_request"}, 400)
        grant_type = _form_value(form, "grant_type")
        if grant_type == "refresh_token":
            refresh_token = _form_value(form, "refresh_token")
            client_id = _form_value(form, "client_id")
            resource = _form_value(form, "resource")
            if not all((refresh_token, client_id)):
                return _json_response({"error": "invalid_request"}, 400)
            with database(config.database_path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                stored = connection.execute(
                    """
                    SELECT * FROM oauth_refresh_tokens
                    WHERE token_hash = ? AND expires_at > ?
                    """,
                    (_hash_token(refresh_token), int(time.time())),
                ).fetchone()
                if (
                    not stored
                    or stored["client_id"] != client_id
                    or stored["resource"] != config.resource
                    or (resource and resource != config.resource)
                ):
                    return _json_response({"error": "invalid_grant"}, 400)
                connection.execute(
                    "DELETE FROM oauth_refresh_tokens WHERE token_hash = ?",
                    (_hash_token(refresh_token),),
                )
                replacement = secrets.token_urlsafe(32)
                access_token = secrets.token_urlsafe(32)
                expires_in = ACCESS_TOKEN_LIFETIME
                connection.execute(
                    "INSERT INTO oauth_refresh_tokens VALUES (?, ?, ?, ?)",
                    (
                        _hash_token(replacement),
                        client_id,
                        config.resource,
                        int(time.time()) + 30 * 24 * 60 * 60,
                    ),
                )
                connection.execute(
                    "INSERT INTO oauth_tokens VALUES (?, ?, ?)",
                    (
                        _hash_token(access_token),
                        config.resource,
                        int(time.time()) + expires_in,
                    ),
                )
            return _json_response(
                {
                    "access_token": access_token,
                    "token_type": "Bearer",
                    "expires_in": expires_in,
                    "refresh_token": replacement,
                    "scope": "mcp",
                }
            )
        if grant_type != "authorization_code":
            return _json_response({"error": "unsupported_grant_type"}, 400)
        code_value = _form_value(form, "code")
        client_id = _form_value(form, "client_id")
        redirect_uri = _form_value(form, "redirect_uri")
        verifier = _form_value(form, "code_verifier")
        resource = _form_value(form, "resource")
        if not all((code_value, client_id, redirect_uri, verifier)):
            return _json_response({"error": "invalid_request"}, 400)
        if resource != config.resource:
            return _json_response({"error": "invalid_target"}, 400)
        if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
            return _json_response({"error": "invalid_grant"}, 400)

        with database(config.database_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            code = connection.execute(
                "SELECT * FROM oauth_codes WHERE code_hash = ? AND expires_at > ?",
                (_hash_token(code_value), int(time.time())),
            ).fetchone()
            if code:
                connection.execute(
                    "DELETE FROM oauth_codes WHERE code_hash = ?",
                    (_hash_token(code_value),),
                )
        if (
            not code
            or code["client_id"] != client_id
            or code["redirect_uri"] != redirect_uri
            or code["resource"] != resource
            or not _secure_equal(
                code["code_challenge"], _pkce_challenge(verifier)
            )
        ):
            return _json_response({"error": "invalid_grant"}, 400)

        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        expires_in = ACCESS_TOKEN_LIFETIME
        with database(config.database_path) as connection:
            connection.execute(
                "DELETE FROM oauth_tokens WHERE expires_at <= ?",
                (int(time.time()),),
            )
            connection.execute(
                "INSERT INTO oauth_tokens VALUES (?, ?, ?)",
                (
                    _hash_token(access_token),
                    config.resource,
                    int(time.time()) + expires_in,
                ),
            )
            connection.execute(
                "INSERT INTO oauth_refresh_tokens VALUES (?, ?, ?, ?)",
                (
                    _hash_token(refresh_token),
                    client_id,
                    config.resource,
                    int(time.time()) + 30 * 24 * 60 * 60,
                ),
            )
        return _json_response(
            {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": expires_in,
                "refresh_token": refresh_token,
                "scope": "mcp",
            }
        )

    def unauthorized(invalid: bool = False) -> web.Response:
        challenge = (
            f'Bearer resource_metadata="{config.issuer}/.well-known/'
            "oauth-protected-resource/mcp\""
        )
        if invalid:
            challenge += ', error="invalid_token"'
        response = _json_response({"error": "unauthorized"}, 401)
        response.headers["WWW-Authenticate"] = challenge
        return response

    async def proxy(request: web.Request) -> web.StreamResponse:
        authorization = request.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            return unauthorized()
        access_token = authorization[7:].strip()
        with database(config.database_path) as connection:
            row = connection.execute(
                """
                SELECT 1 FROM oauth_tokens
                WHERE token_hash = ? AND resource = ? AND expires_at > ?
                """,
                (_hash_token(access_token), config.resource, int(time.time())),
            ).fetchone()
        if not row:
            return unauthorized(invalid=True)

        connection_headers = {
            header.strip().lower()
            for value in request.headers.getall("Connection", [])
            for header in value.split(",")
        }
        request_headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower() not in HOP_BY_HOP_HEADERS | connection_headers
            and key.lower() not in {"authorization", "cookie", "host"}
        }
        request_headers["Authorization"] = f"Bearer {config.backend_token}"
        body = await request.read() if request.can_read_body else None
        try:
            async with request.app["http_session"].request(
                request.method,
                config.backend_url,
                params=request.query_string and request.query or None,
                headers=request_headers,
                data=body,
                allow_redirects=False,
            ) as upstream:
                response_connection_headers = {
                    header.strip().lower()
                    for value in upstream.headers.getall("Connection", [])
                    for header in value.split(",")
                }
                response_headers = {
                    key: value
                    for key, value in upstream.headers.items()
                    if key.lower()
                    not in HOP_BY_HOP_HEADERS | response_connection_headers
                }
                response = web.StreamResponse(
                    status=upstream.status, headers=response_headers
                )
                await response.prepare(request)
                async for chunk in upstream.content.iter_chunked(65536):
                    await response.write(chunk)
                await response.write_eof()
                return response
        except (ClientError, asyncio.TimeoutError):
            LOG.exception("MCP backend request failed")
            return _json_response({"error": "mcp_backend_unavailable"}, 502)

    async def health(_: web.Request) -> web.Response:
        return web.Response(text="ok\n", content_type="text/plain")

    app.router.add_get("/.well-known/oauth-authorization-server", metadata)
    app.router.add_get("/.well-known/oauth-protected-resource", resource_metadata)
    app.router.add_get(
        "/.well-known/oauth-protected-resource/mcp", resource_metadata
    )
    app.router.add_post("/register", register)
    app.router.add_get("/authorize", authorize)
    app.router.add_post("/login", login)
    app.router.add_post("/consent", consent)
    app.router.add_post("/token", token)
    app.router.add_get("/healthz", health)
    app.router.add_route("*", "/mcp", proxy)
    return app


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    config = GatewayConfig()
    ssl_context = None
    if os.environ.get("OAUTH_TLS_CERT"):
        ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
        ssl_context.load_cert_chain(
            config.certificate_path, config.private_key_path
        )
    web.run_app(
        create_app(config),
        host=config.bind_host,
        port=config.port,
        ssl_context=ssl_context,
        print=None,
        access_log=None,
    )


if __name__ == "__main__":
    main()
