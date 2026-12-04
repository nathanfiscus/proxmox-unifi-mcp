import json
import os
import re
import tempfile
import time
from urllib.parse import parse_qs, urlsplit
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import oauth_gateway


class OAuthGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "oauth.sqlite3")
        self.forwarded_headers = None

        backend = web.Application()

        async def backend_mcp(request):
            self.forwarded_headers = dict(request.headers)
            body = await request.read()
            return web.Response(
                status=202,
                body=body,
                headers={"Mcp-Session-Id": "session-1"},
            )

        backend.router.add_route("*", "/mcp", backend_mcp)
        self.backend = TestServer(backend)
        await self.backend.start_server()

        os.environ.update(
            {
                "OAUTH_ISSUER": "https://mcp.example.test:3443",
                "MCP_BACKEND_URL": str(self.backend.make_url("/mcp")),
                "MCP_AUTH_TOKEN": "backend-token",
                "OAUTH_ADMIN_USERNAME": "admin",
                "OAUTH_ADMIN_PASSWORD_HASH": oauth_gateway.hash_password("correct horse"),
                "OAUTH_DATABASE_PATH": self.db_path,
                "OAUTH_GATEWAY_PORT": "3443",
            }
        )
        self.config = oauth_gateway.GatewayConfig()
        self.client = TestClient(TestServer(oauth_gateway.create_app(self.config)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.backend.close()
        for key in (
            "OAUTH_ISSUER",
            "MCP_BACKEND_URL",
            "MCP_AUTH_TOKEN",
            "OAUTH_ADMIN_USERNAME",
            "OAUTH_ADMIN_PASSWORD_HASH",
            "OAUTH_DATABASE_PATH",
            "OAUTH_GATEWAY_PORT",
        ):
            os.environ.pop(key, None)
        self.temp_dir.cleanup()

    async def test_oauth_discovery_and_dynamic_client_registration(self):
        response = await self.client.get("/.well-known/oauth-authorization-server")
        metadata = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(metadata["authorization_endpoint"], f"{self.config.issuer}/authorize")
        self.assertEqual(metadata["code_challenge_methods_supported"], ["S256"])

        resource = await self.client.get(
            "/.well-known/oauth-protected-resource/mcp"
        )
        resource_metadata = await resource.json()
        self.assertEqual(resource_metadata["resource"], self.config.resource)

        rejected = await self.client.post(
            "/register",
            json={"redirect_uris": ["http://attacker.example/callback"]},
        )
        self.assertEqual(rejected.status, 400)

        registered = await self.client.post(
            "/register",
            json={
                "client_name": "Test MCP client",
                "redirect_uris": ["http://127.0.0.1:9123/callback"],
            },
        )
        self.assertEqual(registered.status, 201)
        body = await registered.json()
        self.assertTrue(body["client_id"])
        self.assertEqual(body["redirect_uris"], ["http://127.0.0.1:9123/callback"])

    async def test_pkce_token_exchange_and_backend_token_injection(self):
        verifier = "v" * 43
        challenge = oauth_gateway._pkce_challenge(verifier)
        client_id = "test-client"
        redirect_uri = "http://localhost:9123/callback"
        code = "one-time-authorization-code"
        with oauth_gateway.database(self.db_path) as connection:
            connection.execute(
                "INSERT INTO oauth_clients VALUES (?, ?, ?, ?)",
                (client_id, "Test client", json.dumps([redirect_uri]), int(time.time())),
            )
            connection.execute(
                "INSERT INTO oauth_codes VALUES (?, ?, ?, ?, ?, ?)",
                (
                    oauth_gateway._hash_token(code),
                    client_id,
                    redirect_uri,
                    self.config.resource,
                    challenge,
                    int(time.time()) + oauth_gateway.AUTH_CODE_LIFETIME,
                ),
            )

        response = await self.client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "resource": self.config.resource,
                "code_verifier": verifier,
            },
        )
        self.assertEqual(response.status, 200)
        token_response = await response.json()
        access_token = token_response["access_token"]
        refresh_token = token_response["refresh_token"]

        proxy_response = await self.client.post(
            "/mcp",
            data='{"jsonrpc":"2.0","method":"initialize","id":1}',
            headers={"Authorization": f"Bearer {access_token}"},
        )
        self.assertEqual(proxy_response.status, 202)
        self.assertEqual(proxy_response.headers["Mcp-Session-Id"], "session-1")
        self.assertIn("backend-token", self.forwarded_headers["Authorization"])

        refreshed = await self.client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "resource": self.config.resource,
            },
        )
        self.assertEqual(refreshed.status, 200)
        rotated_refresh_token = (await refreshed.json())["refresh_token"]
        self.assertNotEqual(refresh_token, rotated_refresh_token)

        replayed_refresh = await self.client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "resource": self.config.resource,
            },
        )
        self.assertEqual(replayed_refresh.status, 400)

        replay = await self.client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "resource": self.config.resource,
                "code_verifier": verifier,
            },
        )
        self.assertEqual(replay.status, 400)

    async def test_mcp_requires_a_valid_oauth_token(self):
        response = await self.client.get("/mcp")
        self.assertEqual(response.status, 401)
        self.assertIn("resource_metadata=", response.headers["WWW-Authenticate"])

        response = await self.client.get(
            "/mcp", headers={"Authorization": "Bearer not-a-token"}
        )
        self.assertEqual(response.status, 401)

    async def test_authenticated_user_must_approve_each_client(self):
        client_id = "consent-client"
        redirect_uri = "http://127.0.0.1:9123/return"
        session_id = "authenticated-session"
        with oauth_gateway.database(self.db_path) as connection:
            connection.execute(
                "INSERT INTO oauth_clients VALUES (?, ?, ?, ?)",
                (
                    client_id,
                    "Visible MCP app",
                    json.dumps([redirect_uri]),
                    int(time.time()),
                ),
            )
            connection.execute(
                """
                INSERT INTO oauth_sessions
                    (session_id, csrf_token, authenticated, expires_at)
                VALUES (?, ?, 1, ?)
                """,
                (session_id, "old-csrf", int(time.time()) + 600),
            )

        query = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "resource": self.config.resource,
            "code_challenge": oauth_gateway._pkce_challenge("x" * 43),
            "code_challenge_method": "S256",
            "state": "expected-state",
        }
        response = await self.client.get(
            "/authorize", params=query, headers={"Cookie": f"unifi_mcp_oauth={session_id}"}
        )
        self.assertEqual(response.status, 200)
        consent_html = await response.text()
        self.assertIn("Visible MCP app", consent_html)
        csrf = re.search(r'name="csrf" value="([^"]+)"', consent_html).group(1)

        denied = await self.client.post(
            "/consent",
            data={"csrf": csrf, "decision": "deny"},
            headers={"Cookie": f"unifi_mcp_oauth={session_id}"},
            allow_redirects=False,
        )
        self.assertEqual(denied.status, 302)
        redirect = parse_qs(urlsplit(denied.headers["Location"]).query)
        self.assertEqual(redirect["error"], ["access_denied"])
        self.assertEqual(redirect["state"], ["expected-state"])

        response = await self.client.get(
            "/authorize", params=query, headers={"Cookie": f"unifi_mcp_oauth={session_id}"}
        )
        consent_html = await response.text()
        csrf = re.search(r'name="csrf" value="([^"]+)"', consent_html).group(1)
        approved = await self.client.post(
            "/consent",
            data={"csrf": csrf, "decision": "approve"},
            headers={"Cookie": f"unifi_mcp_oauth={session_id}"},
            allow_redirects=False,
        )
        self.assertEqual(approved.status, 302)
        approved_query = parse_qs(urlsplit(approved.headers["Location"]).query)
        self.assertTrue(approved_query["code"][0])
        self.assertEqual(approved_query["state"], ["expected-state"])

    async def test_password_hash_and_redirect_uri_validation(self):
        self.assertTrue(
            oauth_gateway.verify_password(
                "correct horse", self.config.admin_password_hash
            )
        )
        self.assertFalse(
            oauth_gateway.verify_password(
                "wrong password", self.config.admin_password_hash
            )
        )
        self.assertTrue(oauth_gateway._valid_redirect_uri("com.example:/oauth"))
        self.assertFalse(
            oauth_gateway._valid_redirect_uri("http://attacker.example/callback")
        )


if __name__ == "__main__":
    unittest.main()
