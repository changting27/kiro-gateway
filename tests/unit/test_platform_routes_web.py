# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.routes_web: the session endpoints, CSRF and
Origin checks, login throttling, UI security headers, the platform JSON
error shape, and the web pages and static files.
"""

import ast
import contextlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from loguru import logger

import kiro.platform
from kiro.platform.sessions import (
    CSRF_HEADER,
    LOGIN_FAILURE_LIMIT,
    PLAIN_COOKIE_NAME,
    SECURE_COOKIE_NAME,
    THROTTLE_ADMIN,
    THROTTLE_MEMBER,
)

_SECURITY_HEADER_NAMES = (
    "content-security-policy",
    "x-content-type-options",
    "referrer-policy",
    "cache-control",
)
_EXPECTED_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


@contextlib.contextmanager
def _capture_logs() -> Iterator[List[Tuple[str, str]]]:
    """
    Capture loguru records as (level, message) tuples.

    Yields:
        List receiving (level name, message) for every record at DEBUG or above.
    """
    records: List[Tuple[str, str]] = []
    sink_id = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG"
    )
    try:
        yield records
    finally:
        logger.remove(sink_id)


def _log_text(records: List[Tuple[str, str]]) -> str:
    """Every captured message, one per line."""
    return "\n".join(message for _, message in records)


def _admin_login(client: TestClient, runtime: Any, **kwargs: Any) -> Any:
    """POST the right admin secret."""
    return client.post(
        "/api/login/admin", json={"secret": runtime.settings.admin_secret}, **kwargs
    )


def _member_with_key(run_sync: Any, runtime: Any, name: str = "Alice") -> Tuple[Any, str]:
    """Create a member and issue its key."""

    async def go() -> Tuple[Any, str]:
        member = await runtime.members.create_member(
            name, allowance_credits=10.0, concurrency=2, actor="admin"
        )
        return member, await runtime.members.issue_key(member.id, actor="admin")

    return run_sync(go())


@contextlib.contextmanager
def _proxied_client(app: Any) -> Iterator[TestClient]:
    """
    A client behind a trusted loopback proxy: uvicorn's ProxyHeadersMiddleware
    wraps the app the way uvicorn.run(proxy_headers=True) does, and every
    request comes from 127.0.0.1.

    Args:
        app: The ASGI app.

    Yields:
        The TestClient.
    """
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    wrapped = ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1")
    with TestClient(wrapped, client=("127.0.0.1", 50000)) as client:
        yield client


def _wrong_admin_attempt(client: TestClient, endpoint: str, headers: Dict[str, str]) -> Any:
    """
    One wrong admin secret, through the login page or the /metrics bearer.

    Args:
        client: The client.
        endpoint: "login" or "metrics".
        headers: Extra request headers.

    Returns:
        The response.
    """
    if endpoint == "login":
        return client.post(
            "/api/login/admin", json={"secret": "wrong-secret-0001"}, headers=headers
        )
    return client.get(
        "/metrics", headers={**headers, "Authorization": "Bearer wrong-secret-0001"}
    )


def _assert_error(response: Any, status: int, code: str) -> None:
    """The response is the platform error shape with this status and code."""
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error", "message"}
    assert body["error"] == code
    assert isinstance(body["message"], str) and body["message"]


class TestLoginSuccess:
    """Admin and member sign-in."""

    def test_admin_login_sets_plain_cookie_on_http(self, test_client, platform_runtime) -> None:
        """
        What it does: Signs in as the admin over plain http, then reads the session.
        Purpose: kg_session cookie without Secure; the session reports the admin role.
        """
        response = _admin_login(test_client, platform_runtime)

        assert response.status_code == 200
        body = response.json()
        assert body["role"] == "admin" and body["csrf_token"]
        cookie = response.headers["set-cookie"]
        assert cookie.startswith(f"{PLAIN_COOKIE_NAME}=")
        assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/" in cookie
        assert "Max-Age=604800" in cookie
        assert "Secure" not in cookie
        session = test_client.get("/api/session")
        assert session.status_code == 200
        assert session.json() == {"role": "admin", "member": None, "csrf_token": body["csrf_token"]}

    def test_admin_login_sets_host_cookie_on_https(self, clean_app, platform_runtime) -> None:
        """
        What it does: Signs in as the admin over https.
        Purpose: __Host-kg_session cookie with Secure, used by the next request.
        """
        with TestClient(clean_app, base_url="https://testserver") as client:
            response = _admin_login(client, platform_runtime)
            cookie = response.headers["set-cookie"]
            session = client.get("/api/session")

        assert response.status_code == 200
        assert cookie.startswith(f"{SECURE_COOKIE_NAME}=")
        assert "Secure" in cookie and "HttpOnly" in cookie
        assert "SameSite=Strict" in cookie and "Path=/" in cookie
        assert "Domain" not in cookie
        assert session.json()["role"] == "admin"

    def test_proxy_forwarded_https_uses_host_cookie(self, clean_app, platform_runtime) -> None:
        """
        What it does: Signs in over http from a trusted loopback proxy that sends
                      X-Forwarded-Proto: https, with uvicorn's ProxyHeadersMiddleware in front
                      (the proxy_headers=True deployment).
        Purpose: Secure cookie; the https Origin the browser sends is accepted.
        """
        with _proxied_client(clean_app) as client:
            response = _admin_login(
                client,
                platform_runtime,
                headers={"X-Forwarded-Proto": "https", "Origin": "https://testserver"},
            )

        assert response.status_code == 200
        cookie = response.headers["set-cookie"]
        assert cookie.startswith(f"{SECURE_COOKIE_NAME}=") and "Secure" in cookie

    def test_forged_forwarded_proto_is_ignored(self, clean_app, platform_runtime) -> None:
        """
        What it does: Sends X-Forwarded-Proto: https from loopback without the proxy
                      middleware (the proxy_headers=False deployment).
        Purpose: The request stays plain http: kg_session cookie, and an https Origin
                 is cross-origin.
        """
        forged = {"X-Forwarded-Proto": "https"}
        with TestClient(clean_app, client=("127.0.0.1", 50000)) as client:
            response = _admin_login(client, platform_runtime, headers=forged)
            origin = _admin_login(
                client, platform_runtime, headers={**forged, "Origin": "https://testserver"}
            )

        assert response.status_code == 200
        assert response.headers["set-cookie"].startswith(f"{PLAIN_COOKIE_NAME}=")
        _assert_error(origin, 403, "bad_origin")

    def test_member_login_and_revoked_key(self, test_client, platform_runtime, run_sync) -> None:
        """
        What it does: Signs in with a member key, reads the session, revokes the key,
                      signs in again.
        Purpose: The member gets a member session; a revoked key gets 401.
        """
        member, key = _member_with_key(run_sync, platform_runtime)

        response = test_client.post("/api/login/member", json={"key": key})
        assert response.status_code == 200
        body = response.json()
        assert body == {
            "role": "member",
            "member": {"id": member.id, "name": "Alice"},
            "csrf_token": body["csrf_token"],
        }
        session = test_client.get("/api/session").json()
        assert session == {
            "role": "member",
            "member": {"id": member.id, "name": "Alice", "is_owner": False},
            "csrf_token": body["csrf_token"],
        }

        run_sync(platform_runtime.members.revoke_keys(member.id, actor="admin"))
        test_client.cookies.clear()
        _assert_error(
            test_client.post("/api/login/member", json={"key": key}), 401, "invalid_credentials"
        )

    def test_session_reports_account_owner(
        self, test_client, platform_runtime, run_sync, monkeypatch
    ) -> None:
        """
        What it does: Reads the session of a member who owns a pool account.
        Purpose: is_owner comes from the account registry.
        """
        member, key = _member_with_key(run_sync, platform_runtime)

        class _Registry:
            """A registry stand-in whose only account belongs to this member."""

            def owned_by(self, member_id: int) -> List[str]:
                """
                Args:
                    member_id: Member id.

                Returns:
                    One account name for this member, none for others.
                """
                return ["account"] if member_id == member.id else []

        monkeypatch.setattr(platform_runtime, "registry", _Registry())
        test_client.post("/api/login/member", json={"key": key})

        assert test_client.get("/api/session").json()["member"]["is_owner"] is True

    def test_disabled_member_is_signed_out(self, test_client, platform_runtime, run_sync) -> None:
        """
        What it does: Disables a signed-in member.
        Purpose: The next session read is 401.
        """
        member, key = _member_with_key(run_sync, platform_runtime)
        test_client.post("/api/login/member", json={"key": key})

        run_sync(platform_runtime.members.set_disabled(member.id, True, actor="admin"))

        _assert_error(test_client.get("/api/session"), 401, "login_required")

    def test_login_logs_contain_no_secret(self, test_client, platform_runtime, run_sync) -> None:
        """
        What it does: Signs in as the admin and as a member while capturing logs.
        Purpose: Neither the admin secret nor the key reaches a log line.
        """
        _, key = _member_with_key(run_sync, platform_runtime)
        with _capture_logs() as records:
            assert _admin_login(test_client, platform_runtime).status_code == 200
            assert test_client.post("/api/login/member", json={"key": key}).status_code == 200

        text = _log_text(records)
        assert platform_runtime.settings.admin_secret not in text
        assert key not in text


class TestLoginErrors:
    """Wrong credentials, throttling and the Origin check."""

    def test_wrong_secret_then_throttled(self, test_client, platform_runtime) -> None:
        """
        What it does: Sends five wrong admin secrets, then the right one.
        Purpose: Five 401s, then 429 with Retry-After; the logs hold only the IP.
        """
        wrong = ["wrong-secret-alpha-0001", "wrong-secret-bravo-0002"]
        with _capture_logs() as records:
            for attempt in range(LOGIN_FAILURE_LIMIT):
                response = test_client.post(
                    "/api/login/admin", json={"secret": wrong[attempt % 2]}
                )
                _assert_error(response, 401, "invalid_credentials")
                assert "set-cookie" not in response.headers
            throttled = _admin_login(test_client, platform_runtime)

        _assert_error(throttled, 429, "too_many_attempts")
        assert int(throttled.headers["retry-after"]) >= 1
        assert "set-cookie" not in throttled.headers
        text = _log_text(records)
        assert not any(secret in text for secret in wrong)
        assert platform_runtime.settings.admin_secret not in text
        warnings = [m for level, m in records if level == "WARNING" and "login" in m.lower()]
        assert len(warnings) >= LOGIN_FAILURE_LIMIT
        assert all("testclient" in m for m in warnings)

    def test_member_key_failures_share_the_throttle(
        self, test_client, platform_runtime, run_sync
    ) -> None:
        """
        What it does: Fails five member logins with unknown keys, then uses a valid key.
        Purpose: Member logins are throttled too; the unknown keys are not logged.
        """
        _, key = _member_with_key(run_sync, platform_runtime)
        with _capture_logs() as records:
            for attempt in range(LOGIN_FAILURE_LIMIT):
                response = test_client.post(
                    "/api/login/member", json={"key": f"sk-kg-unknown-key-{attempt}"}
                )
                _assert_error(response, 401, "invalid_credentials")
            throttled = test_client.post("/api/login/member", json={"key": key})

        _assert_error(throttled, 429, "too_many_attempts")
        text = _log_text(records)
        assert "sk-kg-unknown-key" not in text and key not in text

    def test_success_resets_failures(self, test_client, platform_runtime) -> None:
        """
        What it does: Fails four times, succeeds, then fails four more times.
        Purpose: A successful login clears the IP's failures.
        """
        for _ in range(LOGIN_FAILURE_LIMIT - 1):
            test_client.post("/api/login/admin", json={"secret": "wrong-secret-0001"})
        assert _admin_login(test_client, platform_runtime).status_code == 200
        for _ in range(LOGIN_FAILURE_LIMIT - 1):
            test_client.post("/api/login/admin", json={"secret": "wrong-secret-0001"})

        assert _admin_login(test_client, platform_runtime).status_code == 200

    @pytest.mark.parametrize(
        "origin",
        ["https://evil.example.com", "null", "https://testserver", "http://testserver:8000"],
    )
    def test_mismatched_origin_rejected(self, test_client, platform_runtime, origin) -> None:
        """
        What it does: Signs in over http with a foreign, null, wrong-scheme or wrong-port Origin.
        Purpose: 403 bad_origin before the secret is checked; no cookie, no throttle count.
        """
        response = _admin_login(test_client, platform_runtime, headers={"Origin": origin})

        _assert_error(response, 403, "bad_origin")
        assert "set-cookie" not in response.headers
        assert platform_runtime.throttle.retry_after("testclient", THROTTLE_ADMIN) is None

    @pytest.mark.parametrize("origin", [None, "http://testserver", "HTTP://TestServer"])
    def test_same_or_missing_origin_accepted(self, test_client, platform_runtime, origin) -> None:
        """
        What it does: Signs in with the page's own Origin, in any case, or none.
        Purpose: Same-origin browsers and non-browser clients can sign in.
        """
        headers = {"Origin": origin} if origin else {}
        assert _admin_login(test_client, platform_runtime, headers=headers).status_code == 200


class TestLogout:
    """POST /api/logout."""

    def test_logout_requires_csrf(self, test_client, platform_runtime) -> None:
        """
        What it does: Logs out without, with a wrong and with the right CSRF token.
        Purpose: 403 bad_csrf until the token matches; then 204, cookie cleared, session gone.
        """
        token = _admin_login(test_client, platform_runtime).json()["csrf_token"]
        raw = test_client.cookies[PLAIN_COOKIE_NAME]

        _assert_error(test_client.post("/api/logout"), 403, "bad_csrf")
        _assert_error(
            test_client.post("/api/logout", headers={CSRF_HEADER: token + "x"}), 403, "bad_csrf"
        )
        assert test_client.get("/api/session").status_code == 200

        response = test_client.post("/api/logout", headers={CSRF_HEADER: token})

        assert response.status_code == 204
        cleared = response.headers["set-cookie"]
        assert cleared.startswith(f"{PLAIN_COOKIE_NAME}=") and "Max-Age=0" in cleared
        _assert_error(test_client.get("/api/session"), 401, "login_required")
        replay = test_client.get("/api/session", headers={"Cookie": f"{PLAIN_COOKIE_NAME}={raw}"})
        _assert_error(replay, 401, "login_required")

    def test_logout_checks_origin_and_session(self, test_client, platform_runtime) -> None:
        """
        What it does: Logs out signed out, and signed in with a foreign Origin.
        Purpose: 401 login_required, then 403 bad_origin even with the right token.
        """
        _assert_error(test_client.post("/api/logout"), 401, "login_required")
        token = _admin_login(test_client, platform_runtime).json()["csrf_token"]

        response = test_client.post(
            "/api/logout", headers={CSRF_HEADER: token, "Origin": "https://evil.example.com"}
        )

        _assert_error(response, 403, "bad_origin")
        assert test_client.get("/api/session").status_code == 200

    def test_session_resolved_once_per_request(
        self, test_client, platform_runtime, monkeypatch
    ) -> None:
        """
        What it does: Counts SessionService.resolve calls during one logout.
        Purpose: The dependencies share one resolved session per request.
        """
        token = _admin_login(test_client, platform_runtime).json()["csrf_token"]
        calls: List[Any] = []
        real = platform_runtime.sessions.resolve

        async def counting(raw: Any) -> Any:
            calls.append(raw)
            return await real(raw)

        monkeypatch.setattr(platform_runtime.sessions, "resolve", counting)

        assert test_client.post("/api/logout", headers={CSRF_HEADER: token}).status_code == 204
        assert len(calls) == 1


class TestSessionCookie:
    """Which cookie counts as signed in."""

    def test_cookie_of_the_other_scheme_is_not_signed_in(
        self, clean_app, platform_runtime, run_sync
    ) -> None:
        """
        What it does: Sends a valid session id under the plain name over https, and the reverse.
        Purpose: Only the cookie named for the request's security is read.
        """
        raw, _ = run_sync(platform_runtime.sessions.create(member_id=None, is_admin=True))
        with TestClient(clean_app, base_url="https://testserver") as client:
            wrong_name = client.get(
                "/api/session", headers={"Cookie": f"{PLAIN_COOKIE_NAME}={raw}"}
            )
            right_name = client.get(
                "/api/session", headers={"Cookie": f"{SECURE_COOKIE_NAME}={raw}"}
            )
        with TestClient(clean_app) as client:
            plain = client.get("/api/session", headers={"Cookie": f"{SECURE_COOKIE_NAME}={raw}"})

        _assert_error(wrong_name, 401, "login_required")
        assert right_name.status_code == 200
        _assert_error(plain, 401, "login_required")

    @pytest.mark.parametrize(
        "raw", ["garbage", "x" * 4000, "%FF%FE"], ids=["unknown", "oversized", "escaped"]
    )
    def test_garbage_cookie_is_not_signed_in(self, test_client, platform_runtime, raw) -> None:
        """
        What it does: Sends unknown, oversized and odd session cookies.
        Purpose: 401 login_required, never 500.
        """
        response = test_client.get("/api/session", headers={"Cookie": f"{PLAIN_COOKIE_NAME}={raw}"})
        _assert_error(response, 401, "login_required")

    def test_new_login_ends_the_previous_session(self, test_client, platform_runtime) -> None:
        """
        What it does: Signs in twice from one browser.
        Purpose: The first session id stops working; only one row remains.
        """
        _admin_login(test_client, platform_runtime)
        first = test_client.cookies[PLAIN_COOKIE_NAME]

        _admin_login(test_client, platform_runtime)

        assert test_client.cookies[PLAIN_COOKIE_NAME] != first
        replay = test_client.get("/api/session", headers={"Cookie": f"{PLAIN_COOKIE_NAME}={first}"})
        _assert_error(replay, 401, "login_required")


class TestPlatformOff:
    """Platform routes with no active runtime."""

    def test_platform_routes_404_when_platform_off(self, test_client) -> None:
        """
        What it does: Calls every session endpoint, including a malformed body,
                      with the platform off.
        Purpose: Plain 404 not_found without security headers; nothing hints at the platform.
        """
        responses = [
            test_client.get("/api/session"),
            test_client.post("/api/login/admin", json={"secret": "anything-at-all-0001"}),
            test_client.post("/api/login/member", json={"key": "sk-kg-anything"}),
            test_client.post("/api/login/admin", json={"secret": 5}),
            test_client.post(
                "/api/login/admin",
                content=b"{not json",
                headers={"Content-Type": "application/json"},
            ),
            test_client.post("/api/logout"),
        ]

        for response in responses:
            _assert_error(response, 404, "not_found")
            assert "content-security-policy" not in response.headers
            assert "set-cookie" not in response.headers


class TestSecurityHeaders:
    """Security headers on UI responses."""

    def test_security_headers_on_ui_paths_only(self, test_client, platform_runtime) -> None:
        """
        What it does: Reads /api/session (401 and 200) and /v1/models with the platform on.
        Purpose: UI responses carry the headers once each; API responses carry none.
        """
        signed_out = test_client.get("/api/session")
        login = _admin_login(test_client, platform_runtime)
        api = test_client.get(
            "/v1/models",
            headers={"Authorization": f"Bearer {platform_runtime.settings.proxy_api_key}"},
        )

        for response in (signed_out, login):
            assert response.headers["content-security-policy"] == _EXPECTED_CSP
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["referrer-policy"] == "no-referrer"
            assert response.headers["cache-control"] == "no-store"
            names = [name.lower() for name, _ in response.headers.multi_items()]
            for header in _SECURITY_HEADER_NAMES:
                assert names.count(header) == 1
        assert api.status_code == 200
        for header in _SECURITY_HEADER_NAMES:
            assert header not in api.headers


    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "path, expect_headers",
        [
            ("/static/app.css", True),
            ("/admin", True),
            ("/admin/", True),
            ("/me", True),
            ("/login", True),
            ("/invite/abc", True),
            ("/join/abc", True),
            ("/api/admin/members", True),
            ("/v1/models", False),
            ("/v1/admin", False),
            ("/health", False),
            ("/metrics", False),
            ("/memberz", False),
            ("/administrator", False),
            ("/loginx", False),
            ("/invites", False),
            ("/joined/abc", False),
            ("/api", False),
            ("/staticfile", False),
        ],
    )
    async def test_middleware_replaces_app_set_headers(
        self, platform_runtime, path, expect_headers
    ) -> None:
        """
        What it does: Runs PlatformMiddleware over an app that sets its own Cache-Control.
        Purpose: UI paths end with exactly one of each security header (the platform's);
                 other paths keep the app's headers untouched.
        """
        from kiro.platform.ticket import PlatformMiddleware

        app_headers = [(b"cache-control", b"max-age=60"), (b"content-type", b"text/css")]

        async def app(scope: Any, receive: Any, send: Any) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": app_headers})
            await send({"type": "http.response.body", "body": b""})

        async def receive() -> dict:
            return {"type": "http.request", "body": b"", "more_body": False}

        sent: List[dict] = []

        async def send(message: dict) -> None:
            sent.append(message)

        scope = {"type": "http", "method": "GET", "path": path, "headers": []}
        await PlatformMiddleware(app)(scope, receive, send)

        headers = sent[0]["headers"]
        names = [name for name, _ in headers]
        assert (b"content-type", b"text/css") in headers
        if expect_headers:
            assert dict(headers)[b"cache-control"] == b"no-store"
            for name in _SECURITY_HEADER_NAMES:
                assert names.count(name.encode()) == 1
        else:
            assert headers == app_headers
        assert app_headers == [(b"cache-control", b"max-age=60"), (b"content-type", b"text/css")]


_LOOPBACK_ALLOWED = frozenset({"localhost", "127.0.0.1", "[::1]"})


class TestHostAllowList:
    """PlatformMiddleware's Host check on web UI paths and /metrics (DNS rebinding)."""

    @staticmethod
    def _get(client: TestClient, path: str, host: str, **kwargs: Any) -> Any:
        """GET a path with an explicit Host header."""
        headers = {"Host": host, **kwargs.pop("headers", {})}
        return client.get(path, headers=headers, **kwargs)

    @pytest.mark.parametrize(
        "path", ["/api/session", "/admin", "/login", "/invite/tok-EXAMPLE", "/static/app.css",
                 "/metrics", "/api/login/admin"],
    )
    def test_dns_rebinding_request_is_refused(
        self, test_client, platform_runtime, monkeypatch, path
    ) -> None:
        """
        What it does: On a loopback deployment, sends UI and /metrics requests whose Host is
                      a hostile domain that resolved to the gateway (DNS rebinding).
        Purpose: 421 bad_host in the platform error shape, with the security headers on UI
                 paths; the request never reaches the route.
        """
        monkeypatch.setattr(platform_runtime, "allowed_hosts", _LOOPBACK_ALLOWED)

        with _capture_logs() as records:
            response = self._get(test_client, path, "attacker.example")

        _assert_error(response, 421, "bad_host")
        assert "set-cookie" not in response.headers
        assert ("content-security-policy" in response.headers) is (path != "/metrics")
        assert any("attacker.example" in m and level == "WARNING" for level, m in records)

    def test_rebinding_cannot_use_a_session_or_reach_its_lookup(
        self, test_client, platform_runtime, monkeypatch
    ) -> None:
        """
        What it does: Signs in as the admin on localhost, then replays the cookie with a
                      hostile Host; session lookup is watched.
        Purpose: 421 before any session lookup, so a rebinding page can neither read nor
                 use the signed-in session.
        """
        from unittest.mock import patch

        monkeypatch.setattr(platform_runtime, "allowed_hosts", _LOOPBACK_ALLOWED)
        test_client.headers["Host"] = "localhost"
        login = _admin_login(test_client, platform_runtime)
        assert login.status_code == 200, login.text

        with patch.object(
            platform_runtime.sessions, "resolve", wraps=platform_runtime.sessions.resolve
        ) as resolve:
            refused = self._get(test_client, "/api/session", "attacker.example:8000")
            allowed = self._get(test_client, "/api/session", "localhost:8000")

        _assert_error(refused, 421, "bad_host")
        assert allowed.status_code == 200
        assert resolve.call_count == 1

    @pytest.mark.parametrize(
        "host",
        ["localhost", "LOCALHOST:8000", "127.0.0.1", "127.0.0.1:8000", "[::1]", "[::1]:8000",
         "Gw.Example.com", "gw.example.com:443"],
    )
    def test_allowed_names_pass_with_any_case_and_port(
        self, test_client, platform_runtime, monkeypatch, host
    ) -> None:
        """
        What it does: Sends /api/session with loopback names, IPv6 and a configured name,
                      in mixed case and with ports.
        Purpose: The hostname is compared without its port and case-insensitively.
        """
        monkeypatch.setattr(
            platform_runtime, "allowed_hosts", _LOOPBACK_ALLOWED | {"gw.example.com"}
        )

        response = self._get(test_client, "/api/session", host)

        _assert_error(response, 401, "login_required")

    def test_loopback_deployment_honours_the_configured_names(
        self, test_client, platform_runtime, monkeypatch
    ) -> None:
        """
        What it does: Builds the allow-list as startup does for a loopback deployment
                      outside team mode (SERVER_HOST=127.0.0.1) with
                      PLATFORM_ALLOWED_HOSTS=gw.example.test, then sends /api/session with
                      that name, a loopback name and a hostile name.
        Purpose: The configured name is accepted outside team mode too (the 421 text
                 recommends the setting); a name that is not listed still gets 421.
        """
        import dataclasses

        from kiro.platform.team_mode import allowed_hosts

        configured = dataclasses.replace(platform_runtime.settings, allowed_hosts=("gw.example.test",))
        monkeypatch.setattr(
            platform_runtime, "allowed_hosts", allowed_hosts(configured, "127.0.0.1", False)
        )

        named = self._get(test_client, "/api/session", "gw.example.test")
        loopback = self._get(test_client, "/api/session", "127.0.0.1:8000")
        hostile = self._get(test_client, "/api/session", "attacker.example")

        _assert_error(named, 401, "login_required")
        _assert_error(loopback, 401, "login_required")
        _assert_error(hostile, 421, "bad_host")
        assert "PLATFORM_ALLOWED_HOSTS" in hostile.json()["message"]

    @pytest.mark.parametrize(
        "host", ["127.0.0.2", "[::2]:8000", "localhost.attacker.example", "gw.example.com.evil",
                 "", "gw.example.com:notaport", "[::1", "localhost.", "localhost.:8000",
                 "gw.example.com."],
    )
    def test_other_and_malformed_hosts_are_refused(
        self, test_client, platform_runtime, monkeypatch, host
    ) -> None:
        """
        What it does: Sends /api/session with lookalike, other loopback, empty and
                      malformed Host values.
        Purpose: Only exact allowed names pass; everything else is 421.
        """
        monkeypatch.setattr(
            platform_runtime, "allowed_hosts", _LOOPBACK_ALLOWED | {"gw.example.com"}
        )

        _assert_error(self._get(test_client, "/api/session", host), 421, "bad_host")

    @pytest.mark.parametrize(
        "header", ["X-Forwarded-Host", "Forwarded", "X-Original-Host", "X-Host"],
    )
    def test_forwarding_headers_are_ignored(
        self, test_client, platform_runtime, monkeypatch, header
    ) -> None:
        """
        What it does: Sends a hostile Host with an allowed name in a forwarding header,
                      and an allowed Host with a hostile name in that header.
        Purpose: Only the Host header counts: the first is 421, the second passes, so a
                 rebinding page cannot name an allowed host in a header it controls.
        """
        monkeypatch.setattr(platform_runtime, "allowed_hosts", _LOOPBACK_ALLOWED)
        value = {"Forwarded": "host=localhost"}.get(header, "localhost")
        hostile = {"Forwarded": "host=attacker.example"}.get(header, "attacker.example")

        refused = self._get(test_client, "/api/session", "attacker.example",
                            headers={header: value})
        allowed = self._get(test_client, "/api/session", "localhost",
                            headers={header: hostile})

        _assert_error(refused, 421, "bad_host")
        _assert_error(allowed, 401, "login_required")

    @pytest.mark.parametrize("path", ["/v1/models", "/health", "/memberz", "/"])
    def test_api_and_health_are_never_checked(
        self, test_client, platform_runtime, monkeypatch, path
    ) -> None:
        """
        What it does: Sends /v1/models, /health and other non-UI paths with a hostile Host.
        Purpose: No 421: API clients and health checks keep working under any Host.
        """
        monkeypatch.setattr(platform_runtime, "allowed_hosts", _LOOPBACK_ALLOWED)
        key = platform_runtime.settings.proxy_api_key

        response = self._get(
            test_client, path, "attacker.example", headers={"Authorization": f"Bearer {key}"}
        )

        assert response.status_code != 421, response.text

    def test_check_off_when_allowed_hosts_is_none(self, test_client, platform_runtime) -> None:
        """
        What it does: Sends a UI request with a hostile Host while allowed_hosts is None
                      (team mode with PLATFORM_ALLOWED_HOSTS empty).
        Purpose: No Host check: the route answers as usual.
        """
        assert platform_runtime.allowed_hosts is None

        _assert_error(self._get(test_client, "/api/session", "attacker.example"), 401,
                      "login_required")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "headers",
        [
            [],
            [(b"host", b"localhost"), (b"host", b"attacker.example")],
            [(b"host", b"localhost:\xb2")],
            [(b"host", b"localhost:\xd9\xa3")],
        ],
        ids=["missing", "repeated", "latin1-superscript-port", "utf8-arabic-digit-port"],
    )
    async def test_missing_repeated_or_non_ascii_host_is_refused(
        self, platform_runtime, monkeypatch, headers
    ) -> None:
        """
        What it does: Runs PlatformMiddleware on a UI request with no Host header, with
                      two Host headers, and with a port of non-ASCII digit bytes.
        Purpose: 421 without calling the app; one header must name an allowed host with
                 an ASCII port.
        """
        from kiro.platform.ticket import PlatformMiddleware

        monkeypatch.setattr(platform_runtime, "allowed_hosts", _LOOPBACK_ALLOWED)
        called: List[str] = []

        async def app(scope: Any, receive: Any, send: Any) -> None:
            called.append(scope["path"])

        async def receive() -> dict:
            return {"type": "http.request", "body": b"", "more_body": False}

        sent: List[dict] = []

        async def send(message: dict) -> None:
            sent.append(message)

        scope = {"type": "http", "method": "GET", "path": "/admin", "headers": headers}
        await PlatformMiddleware(app)(scope, receive, send)

        assert called == []
        assert sent[0]["status"] == 421
        assert json.loads(sent[1]["body"])["error"] == "bad_host"


class TestErrorShape:
    """Every platform API error is {"error", "message"}."""

    def test_error_body_shape(self, test_client, platform_runtime) -> None:
        """
        What it does: Triggers each session-endpoint error once.
        Purpose: Every body has exactly the keys error and message.
        """
        errors = [
            (test_client.get("/api/session"), 401, "login_required"),
            (test_client.post("/api/logout"), 401, "login_required"),
            (
                test_client.post("/api/login/admin", json={"secret": "wrong-secret-0001"}),
                401,
                "invalid_credentials",
            ),
            (
                test_client.post("/api/login/member", json={"key": "sk-kg-wrong"}),
                401,
                "invalid_credentials",
            ),
            (
                _admin_login(
                    test_client, platform_runtime, headers={"Origin": "https://evil.example.com"}
                ),
                403,
                "bad_origin",
            ),
            (test_client.post("/api/login/admin", json={}), 400, "invalid_input"),
        ]
        _admin_login(test_client, platform_runtime)
        errors.append((test_client.post("/api/logout"), 403, "bad_csrf"))
        test_client.cookies.clear()
        for _ in range(LOGIN_FAILURE_LIMIT):
            test_client.post("/api/login/admin", json={"secret": "wrong-secret-0001"})
        errors.append((_admin_login(test_client, platform_runtime), 429, "too_many_attempts"))

        for response, status, code in errors:
            _assert_error(response, status, code)


_SUBMITTED = "distinctive-submitted-value-7d1f"


class TestInvalidInput:
    """Request validation errors on platform APIs."""

    @pytest.mark.parametrize(
        "path, body, field",
        [
            ("/api/login/admin", {"secret": 987654321}, "secret"),
            ("/api/login/admin", {}, "secret"),
            ("/api/login/admin", {"secret": _SUBMITTED, "extra": _SUBMITTED + "-x"},
             "(unknown field)"),
            ("/api/login/admin", {"secret": _SUBMITTED + "s" * 225}, "secret"),
            ("/api/login/member", {"key": [_SUBMITTED]}, "key"),
            ("/api/login/member", {"key": _SUBMITTED, "secret": _SUBMITTED}, "(unknown field)"),
            ("/api/login/member", [_SUBMITTED], "body"),
        ],
        ids=[
            "wrong-type", "missing", "extra-field", "too-long", "list-key", "member-extra",
            "array",
        ],
    )
    def test_invalid_login_body_returns_invalid_input(
        self, test_client, platform_runtime, path, body, field
    ) -> None:
        """
        What it does: Posts mistyped, missing, extra, oversized and non-object login bodies.
        Purpose: 400 invalid_input naming the field; the value reaches neither the
                 response nor the log.
        """
        with _capture_logs() as records:
            response = test_client.post(path, json=body)

        _assert_error(response, 400, "invalid_input")
        assert response.json()["message"].startswith(f"{field}: ")
        text = _log_text(records)
        for value in (_SUBMITTED, "987654321"):
            assert value not in response.text
            assert value not in text
        assert platform_runtime.throttle.retry_after("testclient", THROTTLE_ADMIN) is None

    def test_oversized_secret_boundary(self, test_client, platform_runtime) -> None:
        """
        What it does: Posts a 257-character and a 256-character secret.
        Purpose: 257 is invalid_input; 256 is checked (wrong secret, 401).
        """
        _assert_error(
            test_client.post("/api/login/admin", json={"secret": "s" * 257}), 400, "invalid_input"
        )
        _assert_error(
            test_client.post("/api/login/admin", json={"secret": "s" * 256}),
            401,
            "invalid_credentials",
        )

    def test_malformed_json_returns_invalid_input(self, test_client, platform_runtime) -> None:
        """
        What it does: Posts a body that is not JSON.
        Purpose: 400 invalid_input without echoing the body.
        """
        with _capture_logs() as records:
            response = test_client.post(
                "/api/login/admin",
                content=b'{"secret": "' + _SUBMITTED.encode() + b'"',
                headers={"Content-Type": "application/json"},
            )

        _assert_error(response, 400, "invalid_input")
        assert _SUBMITTED not in response.text
        assert _SUBMITTED not in _log_text(records)

    def test_v1_validation_errors_keep_their_shape(self, test_client, platform_runtime) -> None:
        """
        What it does: Posts an invalid chat completion with the platform on.
        Purpose: Non-platform paths keep the 422 {"detail", "body"} response.
        """
        response = test_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {platform_runtime.settings.proxy_api_key}"},
            json={"model": "claude-sonnet-4-5"},
        )

        assert response.status_code == 422
        assert set(response.json()) == {"detail", "body"}

    @pytest.mark.parametrize(
        "name", [_SUBMITTED + "-key", "n" * 300], ids=["short", "300-characters"]
    )
    def test_extra_field_name_is_never_echoed(self, test_client, platform_runtime, name) -> None:
        """
        What it does: Posts an extra field with a distinctive and a 300-character name.
        Purpose: The caller's key name reaches neither the response nor the WARNING
                 log, not even cut short; both name a fixed "(unknown field)".
        """
        with _capture_logs() as records:
            response = test_client.post("/api/login/admin", json={"secret": "x", name: 1})

        _assert_error(response, 400, "invalid_input")
        assert response.json()["message"] == "(unknown field): Not allowed"
        text = _log_text(records)
        assert "(unknown field) (extra_forbidden)" in text
        for fragment in (name, name[:64], name[:16]):
            assert fragment not in response.text and fragment not in text

    @pytest.mark.parametrize(
        "path, body, message",
        [
            ("/api/login/admin", {"secret": 987654321}, "secret: Wrong type"),
            ("/api/login/admin", {}, "secret: Required"),
            ("/api/login/admin", {"secret": "x", "extra": 1}, "(unknown field): Not allowed"),
            ("/api/login/admin", {"secret": "s" * 257}, "secret: At most 256 characters"),
            ("/api/login/member", [1], "body: Wrong type"),
        ],
        ids=["wrong-type", "missing", "extra-field", "too-long", "array"],
    )
    def test_validation_message_is_fixed_per_error_type(
        self, test_client, platform_runtime, path, body, message
    ) -> None:
        """
        What it does: Posts login bodies that fail with each common pydantic error type.
        Purpose: The message is the gateway's fixed text for that type, never pydantic's msg.
        """
        response = test_client.post(path, json=body)

        _assert_error(response, 400, "invalid_input")
        assert response.json()["message"] == message

    @pytest.mark.parametrize(
        "body, message",
        [
            ({"kind": "checked", "value": _SUBMITTED}, "checked.value: Invalid value"),
            ({"kind": _SUBMITTED}, "body: Invalid value"),
            ({"kind": "checked", "value": "x", "count": 0}, "checked.count: Must be at least 1"),
            ({"kind": "checked", "value": "x", "count": 1.5}, "checked.count: Wrong type"),
            (
                {"kind": "checked", "value": "x", "ratio": float("inf")},
                "checked.ratio: Must be a finite number",
            ),
        ],
        ids=["custom-value-error", "union-tag-invalid", "lower-bound", "strict-int", "infinite"],
    )
    def test_validation_message_never_echoes_input(
        self, platform_runtime, body, message
    ) -> None:
        """
        What it does: Posts to a probe route whose body has a custom validator that
                      quotes its input and a tagged union, then bounded number fields.
        Purpose: Pydantic's msg (which embeds the submitted value for these types) never
                 reaches the response or the log; the fixed text names the field instead.
        """
        app = _validation_probe_app()
        with _capture_logs() as records, TestClient(app) as client:
            response = client.post(
                "/api/probe/validated",
                content=json.dumps(body, allow_nan=True),
                headers={"Content-Type": "application/json"},
            )

        _assert_error(response, 400, "invalid_input")
        assert response.json()["message"] == message
        assert _SUBMITTED not in response.text
        assert _SUBMITTED not in _log_text(records)


def _validation_probe_app() -> Any:
    """
    A small app with one /api/ route whose body fails validation in ways that
    make pydantic's msg quote the input.

    Returns:
        The FastAPI app, with the gateway's validation handler installed.
    """
    from typing import Annotated, Literal, Optional, Union

    from fastapi import FastAPI
    from fastapi.exceptions import RequestValidationError
    from pydantic import BaseModel, ConfigDict, Field, field_validator

    from kiro.exceptions import validation_exception_handler

    class Checked(BaseModel):
        model_config = ConfigDict(extra="forbid")
        kind: Literal["checked"]
        value: str
        count: Optional[int] = Field(default=None, ge=1, strict=True)
        ratio: Optional[float] = Field(default=None, allow_inf_nan=False)

        @field_validator("value")
        @classmethod
        def _only_x(cls, value: str) -> str:
            if value != "x":
                raise ValueError(f"cannot use {value!r}")
            return value

    class Other(BaseModel):
        kind: Literal["other"]

    app = FastAPI()
    app.add_exception_handler(RequestValidationError, validation_exception_handler)

    @app.post("/api/probe/validated")
    async def validated(
        body: Annotated[Union[Checked, Other], Field(discriminator="kind")],
    ) -> dict:
        return {"ok": True}

    return app


def _probe_app() -> Any:
    """
    A small app with the session routes and one probe route per role dependency.

    Returns:
        The FastAPI app.
    """
    from fastapi import APIRouter, Depends, FastAPI

    from kiro.platform.routes_web import router as web_router
    from kiro.platform.sessions import (
        PlatformApiError,
        platform_api_error_handler,
        require_admin,
        require_admin_write,
        require_member,
        require_member_write,
        require_platform,
    )

    probes = APIRouter(dependencies=[Depends(require_platform)])

    @probes.get("/api/probe/admin")
    async def admin_read(session: Any = Depends(require_admin)) -> dict:
        return {"admin": session.is_admin}

    @probes.post("/api/probe/admin")
    async def admin_write(session: Any = Depends(require_admin_write)) -> dict:
        return {"admin": session.is_admin}

    @probes.get("/api/probe/member")
    async def member_read(found: Any = Depends(require_member)) -> dict:
        return {"member": found[1].name}

    @probes.post("/api/probe/member")
    async def member_write(found: Any = Depends(require_member_write)) -> dict:
        return {"member": found[1].name}

    app = FastAPI()
    app.add_exception_handler(PlatformApiError, platform_api_error_handler)
    app.include_router(web_router)
    app.include_router(probes)
    return app


class TestRoleDependencies:
    """require_admin, require_member and their write variants."""

    def test_admin_session_roles(self, platform_runtime) -> None:
        """
        What it does: Calls every probe as the admin, with and without the CSRF token.
        Purpose: Admin routes pass, member routes are 403 member_only, writes need the token.
        """
        with TestClient(_probe_app()) as client:
            token = _admin_login(client, platform_runtime).json()["csrf_token"]
            csrf = {CSRF_HEADER: token}

            assert client.get("/api/probe/admin").json() == {"admin": True}
            assert client.post("/api/probe/admin", headers=csrf).json() == {"admin": True}
            _assert_error(client.post("/api/probe/admin"), 403, "bad_csrf")
            _assert_error(client.get("/api/probe/member"), 403, "member_only")
            _assert_error(client.post("/api/probe/member", headers=csrf), 403, "member_only")
            _assert_error(
                client.post(
                    "/api/probe/admin",
                    headers={**csrf, "Origin": "https://evil.example.com"},
                ),
                403,
                "bad_origin",
            )

    def test_member_session_roles(self, platform_runtime, run_sync) -> None:
        """
        What it does: Calls every probe as a member, including with another session's token.
        Purpose: Member routes pass, admin routes are 403 admin_only, tokens are per session.
        """
        _, key = _member_with_key(run_sync, platform_runtime)
        _, other_token = run_sync(platform_runtime.sessions.create(member_id=None, is_admin=True))
        with TestClient(_probe_app()) as client:
            token = client.post("/api/login/member", json={"key": key}).json()["csrf_token"]
            csrf = {CSRF_HEADER: token}

            assert client.get("/api/probe/member").json() == {"member": "Alice"}
            assert client.post("/api/probe/member", headers=csrf).json() == {"member": "Alice"}
            _assert_error(
                client.post("/api/probe/member", headers={CSRF_HEADER: other_token.csrf_token}),
                403,
                "bad_csrf",
            )
            _assert_error(client.get("/api/probe/admin"), 403, "admin_only")
            _assert_error(client.post("/api/probe/admin", headers=csrf), 403, "admin_only")

    def test_signed_out_gets_login_required(self, platform_runtime) -> None:
        """
        What it does: Calls every probe without a session.
        Purpose: 401 login_required everywhere, before any CSRF complaint.
        """
        with TestClient(_probe_app()) as client:
            for method in ("get", "post"):
                for role in ("admin", "member"):
                    response = getattr(client, method)(f"/api/probe/{role}")
                    _assert_error(response, 401, "login_required")


class TestThrottleKey:
    """Forged forwarding headers cannot pick the throttle key."""

    @pytest.mark.parametrize("endpoint", ["login", "metrics"])
    def test_trusted_proxy_right_most_address_is_throttled(
        self, clean_app, platform_runtime, endpoint
    ) -> None:
        """
        What it does: Behind uvicorn's ProxyHeadersMiddleware (proxy_headers=True), sends six
                      wrong admin secrets from 127.0.0.1 with six different X-Forwarded-For
                      values whose right-most entry (added by the proxy) is the same client.
        Purpose: The forged left-hand entries are ignored; the 6th attempt gets 429.
        """
        with _proxied_client(clean_app) as client:
            responses = [
                _wrong_admin_attempt(
                    client, endpoint, {"X-Forwarded-For": f"198.51.100.{n}, 203.0.113.7"}
                )
                for n in range(LOGIN_FAILURE_LIMIT + 1)
            ]

        for response in responses[:LOGIN_FAILURE_LIMIT]:
            assert response.status_code == 401
        _assert_error(responses[-1], 429, "too_many_attempts")
        assert platform_runtime.throttle.retry_after("203.0.113.7", THROTTLE_ADMIN) is not None
        assert platform_runtime.throttle.retry_after("127.0.0.1", THROTTLE_ADMIN) is None

    @pytest.mark.parametrize("endpoint", ["login", "metrics"])
    def test_forged_forwarded_for_is_ignored_without_proxy(
        self, clean_app, platform_runtime, endpoint
    ) -> None:
        """
        What it does: Without the proxy middleware (proxy_headers=False), sends six wrong
                      admin secrets from 127.0.0.1, each with a different forged X-Forwarded-For.
        Purpose: Every attempt counts against 127.0.0.1; the 6th gets 429.
        """
        with TestClient(clean_app, client=("127.0.0.1", 50000)) as client:
            responses = [
                _wrong_admin_attempt(client, endpoint, {"X-Forwarded-For": f"198.51.100.{n}"})
                for n in range(LOGIN_FAILURE_LIMIT + 1)
            ]

        for response in responses[:LOGIN_FAILURE_LIMIT]:
            assert response.status_code == 401
        _assert_error(responses[-1], 429, "too_many_attempts")
        assert platform_runtime.throttle.retry_after("127.0.0.1", THROTTLE_ADMIN) is not None


class TestThrottleKinds:
    """Admin and member failures are counted and cleared separately."""

    def test_member_login_does_not_reset_admin_failures(
        self, test_client, platform_runtime, run_sync
    ) -> None:
        """
        What it does: Five wrong admin secrets, a valid member login, a 6th wrong admin secret.
        Purpose: The member success leaves the admin count intact: the 6th gets 429.
        """
        _, key = _member_with_key(run_sync, platform_runtime)
        for _ in range(LOGIN_FAILURE_LIMIT):
            _assert_error(
                _wrong_admin_attempt(test_client, "login", {}), 401, "invalid_credentials"
            )

        assert test_client.post("/api/login/member", json={"key": key}).status_code == 200

        _assert_error(_wrong_admin_attempt(test_client, "login", {}), 429, "too_many_attempts")
        _assert_error(_admin_login(test_client, platform_runtime), 429, "too_many_attempts")

    def test_interleaved_member_logins_cannot_extend_admin_guessing(
        self, test_client, platform_runtime, run_sync
    ) -> None:
        """
        What it does: Rounds of four wrong admin secrets, each followed by a valid member login.
        Purpose: The admin limit still applies after five guesses in total.
        """
        _, key = _member_with_key(run_sync, platform_runtime)
        statuses: List[int] = []
        for _ in range(3):
            for _ in range(4):
                statuses.append(_wrong_admin_attempt(test_client, "login", {}).status_code)
            assert test_client.post("/api/login/member", json={"key": key}).status_code == 200

        assert statuses[:LOGIN_FAILURE_LIMIT] == [401] * LOGIN_FAILURE_LIMIT
        assert set(statuses[LOGIN_FAILURE_LIMIT:]) == {429}

    def test_member_failures_do_not_count_toward_admin(
        self, test_client, platform_runtime
    ) -> None:
        """
        What it does: Five wrong member keys, then the admin secret.
        Purpose: The admin login is not throttled by member failures.
        """
        for attempt in range(LOGIN_FAILURE_LIMIT):
            response = test_client.post("/api/login/member", json={"key": f"sk-kg-wrong-{attempt}"})
            _assert_error(response, 401, "invalid_credentials")

        assert _admin_login(test_client, platform_runtime).status_code == 200
        assert platform_runtime.throttle.retry_after("testclient", THROTTLE_MEMBER) is not None

    def test_admin_limit_does_not_block_member_login(
        self, test_client, platform_runtime, run_sync
    ) -> None:
        """
        What it does: Six wrong admin secrets (the 6th refused), then a valid member key.
        Purpose: Members on a shared address can still sign in while the admin kind is limited.
        """
        _, key = _member_with_key(run_sync, platform_runtime)
        for _ in range(LOGIN_FAILURE_LIMIT + 1):
            _wrong_admin_attempt(test_client, "metrics", {})

        assert platform_runtime.throttle.retry_after("testclient", THROTTLE_ADMIN) is not None
        assert test_client.post("/api/login/member", json={"key": key}).status_code == 200


# --- Web pages and static files ---

_WEB_DIR = Path(kiro.platform.__file__).resolve().parent / "web"
_STATIC_DIR = _WEB_DIR / "static"
_PAGE_NAMES = ("admin", "me", "login", "invite", "join")
# The kinds of file the web UI is made of; routes_web serves only .css and .js
_STATIC_SUFFIXES = (".css", ".js")
_WEB_SUFFIXES = (".html",) + _STATIC_SUFFIXES
_HTML_INJECTION_APIS = (
    "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function",
)
_JOIN_FORBIDDEN_TERMS = ("共享上限", "超额", "有效期")
# createElementNS needs the SVG namespace name; it is an identifier, never fetched.
_SVG_NAMESPACE = "http://www.w3.org/2000/svg"

# Exact copy from the Member and Join sections of the plan ({...} are placeholders).
_MEMBER_COPY = (
    "我的用量",
    "我的 Key",
    "接入账号",
    "退出登录",
    "还可以用 {n} credits",
    "本月 {percent}% · {count} 次请求",
    "并发上限 {n} · 超出后返回 429",
    "{month} · {date}重置",
    "流式",
    "重置",
    "Key 只在生成时显示一次，网关只保存哈希。重置后旧 Key 立即失效。",
    "{date}接入的账号",
    "退出后网关会删除为这个账号保存的登录凭据，你本机的 kiro-cli 不受影响。",
    "这个账号需要重新授权",
    "重新授权",
)
_JOIN_COPY = (
    "先用你的成员 Key 登录",
    "这个邀请是发给其他成员的，请用受邀成员的 Key 登录。",
    "把你的账号加入团队",
    "管理员邀请你把 Kiro 账号接入团队网关。接入后，团队成员可以使用这个账号的额度。"
    "你随时可以暂停或退出。",
    "我同意把本账号的额度共享给团队。",
    "继续",
    "在 AWS 登录",
    "打开下面的链接，在 AWS 页面输入这个代码，然后完成登录和 MFA。",
    "打开 AWS 登录页",
    "等待你在 AWS 完成登录… 代码 {minutes} 分钟后失效",
    "重新开始",
    "已加入",
    "账号已进入团队账号池。你可以在“接入账号”页面查看它被谁用了多少，随时暂停或退出。",
    "打开“接入账号”",
)
_ADMIN_LOGIN_INVITE_COPY = (
    "成员",
    "管理员",
    "登录",
    "尝试次数过多，请在 {seconds} 秒后重试",
    "概览", "账号", "用量", "审计", "设置",
    "可用账号", "本月已用", "活跃成员",
    "调试日志已开启，请求内容会写入磁盘",
    "未命名账号",
    "Kiro 端已开启超额，未使用",
    "需要重新授权",
    "已暂停",
    "重命名", "暂停", "恢复", "共享上限", "允许超额", "重新检查", "移除",
    "邀请账号主人",
    "添加账号",
    "使用本机 kiro-cli 数据库",
    "用 AWS 登录",
    "链接 24 小时内有效，只能使用一次",
    "新建成员", "修改", "追加额度", "停用", "启用", "吊销 Key", "重新邀请", "不限",
    "加载更多",
    "欢迎加入 Kiro 网关",
    "生成我的 Key",
    "打开我的用量",
    "邀请链接已失效，请联系管理员重新发送。",
)


def _web_files() -> List[Path]:
    """Every page, stylesheet and script under kiro/platform/web/ (not .DS_Store and the like)."""
    return sorted(
        path for path in _WEB_DIR.rglob("*") if path.is_file() and path.suffix in _WEB_SUFFIXES
    )


def _strings() -> Dict[str, Any]:
    """The S object of strings.js, parsed as the strict JSON it is written in."""
    text = (_STATIC_DIR / "strings.js").read_text(encoding="utf-8")
    start = text.index("{", text.index("export const S"))
    return json.loads(text[start:text.rindex("}") + 1])


def _leaves(value: Any) -> List[str]:
    """Every string inside a nested dict/list."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [leaf for item in value.values() for leaf in _leaves(item)]
    if isinstance(value, list):
        return [leaf for item in value for leaf in _leaves(item)]
    return []


def _platform_sources() -> str:
    """The Python sources of kiro/platform/ (to find codes the UI must name)."""
    root = _WEB_DIR.parent
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(root.glob("*.py")))


# Service errors whose sentence the web UI never shows: guards against a
# programming error (the routes never send a role, purpose, actor or invite
# kind) and sentences raised while a device flow adds its account (the flow
# then ends with a flow error code, see flow.errors).
_INTERNAL_SERVICE_MESSAGES = frozenset({
    "A device login needs an actor",
    "An owner login needs its member",
    "Invalid invite kind",
    "Re-authorization needs an account",
    "Role must be admin or member",
    "Unknown device login purpose",
    "Gateway account files must be in the gateway's accounts directory",
    "Gateway accounts come from an admin or owner login",
    "Re-authorization time must be a finite number",
    "The invite is no longer usable",
    "The written account database holds no login",
})
# Service errors whose text is an error code, not a sentence: the routes catch
# them and answer with that code (INVITE_INVALID becomes 410 invite_invalid),
# so the page shows the code's text, never an invalid_input message.
_CODE_SERVICE_MESSAGES = frozenset({"invite_invalid"})
_SERVICE_ERRORS = frozenset({
    "PlatformInputError", "AccountAlreadyInPoolError", "OwnerMissingError", "InviteUsedError",
})
_FIELD_MESSAGE_RE = re.compile(r"(\{\w+\}|[a-z_]+): ([A-Z].*)")


def _message_pattern(node: Any, module: Any) -> Optional[Tuple[str, str]]:
    """
    Turn the message argument of a service error into (regex, sample).

    Args:
        node: The AST node of the message: a string, an f-string or a constant name.
        module: The imported module, to resolve constant names and numbers.

    Returns:
        A regex that matches every message the node can produce (unknown parts
        are ".+") and one sample message ("x" for unknown parts), or None for a
        message built at run time (str(e)).
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return re.escape(node.value), node.value
    if isinstance(node, ast.Name) and isinstance(getattr(module, node.id, None), str):
        value = getattr(module, node.id)
        return re.escape(value), value
    if not isinstance(node, ast.JoinedStr):
        return None
    regex, sample = "", ""
    for part in node.values:
        if isinstance(part, ast.Constant):
            regex, sample = regex + re.escape(part.value), sample + part.value
            continue
        value = getattr(module, part.value.id, None) if isinstance(part.value, ast.Name) else None
        if isinstance(value, (int, str)) and not isinstance(value, bool):
            regex, sample = regex + re.escape(str(value)), sample + str(value)
        else:
            regex, sample = regex + ".+", sample + "x"
    return regex, sample


def _server_error_texts() -> Dict[str, Any]:
    """
    Everything the platform can name in an error body, read from its sources.

    Returns:
        {"codes": every error code, "reasons": every fixed validation reason
        (limits as "{n}"), "fields": the field names those reasons are sent
        with, "messages": {sample: regex} for each service sentence an
        invalid_input error carries (field-form messages are in reasons)}.
    """
    import importlib

    import kiro.exceptions as exceptions

    sources = _platform_sources() + (_WEB_DIR.parents[1] / "exceptions.py").read_text(
        encoding="utf-8"
    )
    reasons = set(exceptions._FIXED_REASONS.values()) | {
        template.replace("{}", "{n}") for template, _ in exceptions._LIMIT_REASONS.values()
    } | {exceptions._WRONG_TYPE_REASON, exceptions._GENERIC_REASON}
    fields = {exceptions._UNKNOWN_FIELD}
    for field, reason in re.findall(r"\"(\{\w+\}|[a-z_]+): ([A-Z][^\"]*)\"", sources):
        fields.add(field)
        reasons.add(reason)
    codes = set(re.findall(r"PlatformApiError\(\s*\d+,\s*\"([a-z_]+)\"", sources))
    codes |= set(re.findall(r"\"error\": \"([a-z_]+)\"", sources))
    messages: Dict[str, str] = {}
    for path in sorted(_WEB_DIR.parent.glob("*.py")):
        module = importlib.import_module(f"kiro.platform.{path.stem}")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", getattr(node.func, "attr", None))
            args = node.args
            if name == "PlatformApiError" and len(args) >= 3 \
                    and getattr(args[1], "value", None) == "invalid_input":
                message = args[2]
            elif name in _SERVICE_ERRORS and args:
                message = args[0]
            else:
                continue
            pattern = _message_pattern(message, module)
            if pattern is not None and not _FIELD_MESSAGE_RE.fullmatch(pattern[1]):
                messages[pattern[1]] = pattern[0]
    return {"codes": codes, "reasons": reasons, "fields": fields, "messages": messages}


def _known_message_keys(message: str) -> List[str]:
    """
    The keys errorText (common.js knownMessage) tries for a service sentence:
    the sentence, without a " (detail)" tail, and the part before ": ".
    """
    return [message, re.sub(r" \([^()]*\)$", "", message), message.split(": ")[0]]


async def _asgi_get(app: Any, raw_path: bytes) -> Tuple[int, bytes]:
    """
    GET a raw path through the ASGI app, bypassing httpx (which removes "."
    and ".." segments before a request is sent).

    Args:
        app: The ASGI app.
        raw_path: The request path exactly as a client could send it.

    Returns:
        (status code, body bytes).
    """
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "root_path": "", "query_string": b"",
        "path": unquote(raw_path.decode("ascii")), "raw_path": raw_path,
        "headers": [(b"host", b"testserver")],
        "client": ("testclient", 50000), "server": ("testserver", 80),
    }
    status = 0
    body = bytearray()

    async def receive() -> Dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Dict[str, Any]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    await app(scope, receive, send)
    return status, bytes(body)


def _sign_in_member(client: TestClient, run_sync: Any, runtime: Any, name: str = "Alice") -> Any:
    """Create a member with a key and sign the client in as it."""
    member, key = _member_with_key(run_sync, runtime, name)
    assert client.post("/api/login/member", json={"key": key}).status_code == 200
    return member


class TestPages:
    """The HTML pages, the static allow-list and the rules the assets follow."""

    def test_pages_render_without_session(self, test_client, platform_runtime) -> None:
        """
        What it does: Opens the login, invite and join pages signed out.
        Purpose: They always render as HTML that loads the shared stylesheet.
        """
        for path in ("/login", "/invite/x", "/join/x"):
            response = test_client.get(path)

            assert response.status_code == 200, path
            assert response.headers["content-type"] == "text/html; charset=utf-8"
            assert "/static/app.css" in response.text

    def test_admin_and_me_redirect_to_login(self, test_client, platform_runtime, run_sync) -> None:
        """
        What it does: Opens /admin and /me signed out, as the admin and as a member.
        Purpose: 303 to the login page with next unless the session matches the page.
        """
        for path in ("/admin", "/me"):
            response = test_client.get(path, follow_redirects=False)
            assert response.status_code == 303
            assert response.headers["location"] == f"/login?next={path}"

        _admin_login(test_client, platform_runtime)
        assert test_client.get("/admin", follow_redirects=False).status_code == 200
        as_admin = test_client.get("/me", follow_redirects=False)
        assert as_admin.status_code == 303
        assert as_admin.headers["location"] == "/login?next=/me"

        test_client.cookies.clear()
        _sign_in_member(test_client, run_sync, platform_runtime)
        me = test_client.get("/me", follow_redirects=False)
        assert me.status_code == 200
        assert me.headers["content-type"] == "text/html; charset=utf-8"
        as_member = test_client.get("/admin", follow_redirects=False)
        assert as_member.status_code == 303
        assert as_member.headers["location"] == "/login?next=/admin"

    def test_static_allow_list(self, clean_app, test_client, platform_runtime) -> None:
        """
        What it does: Fetches app.css, then sends traversal, encoded and unknown
        names as raw paths, without httpx removing the ".." segments.
        Purpose: Only allow-listed names are served. A name the route receives
                 (".." and its encoded forms included) is the route's own 404;
                 a path holding "/" after /static/ never reaches the route.
        """
        css = test_client.get("/static/app.css")
        assert css.status_code == 200
        assert css.headers["content-type"] == "text/css; charset=utf-8"
        route_not_found = {"error": "not_found", "message": "Not found."}

        for raw in (
            b"/static/..", b"/static/.%2e", b"/static/%2e%2e", b"/static/..%5cmain.py",
            b"/static/nope.js", b"/static/APP.CSS", b"/static/strings.js.map",
        ):
            status, body = test_client.portal.call(_asgi_get, clean_app, raw)
            assert status == 404, raw
            assert json.loads(body) == route_not_found, raw
        for raw in (
            b"/static/../main.py", b"/static/%2e%2e/main.py", b"/static/%2e%2e%2fmain.py",
            b"/static/..%2fmain.py", b"/static/sub/x.js",
        ):
            status, body = test_client.portal.call(_asgi_get, clean_app, raw)
            assert status == 404, raw
            assert json.loads(body) != route_not_found, raw
            assert b"import " not in body, raw

    def test_pages_have_no_external_urls_or_inline_code(self) -> None:
        """
        What it does: Scans every file under web/.
        Purpose: No external URL, inline script, style attribute or element,
                 inline event handler or javascript: URL (the CSP holds).
        """
        files = _web_files()
        assert {path.name for path in files} >= {f"{name}.html" for name in _PAGE_NAMES}

        for path in files:
            text = path.read_text(encoding="utf-8")
            unquoted = text.replace(f'"{_SVG_NAMESPACE}"', '""')
            assert "http://" not in unquoted and "https://" not in unquoted, path.name
            assert re.search(r"<script(?![^>]*\bsrc=)[^>]*>", text) is None, path.name
            assert re.search(r"\bstyle\s*=", text) is None, path.name
            assert re.search(r"<style\b", text, re.IGNORECASE) is None, path.name
            if path.suffix == ".html":
                assert re.search(r"\son[a-z]+\s*=", text, re.IGNORECASE) is None, path.name
            assert re.search(r"\bon[a-z]+\s*=\s*[\"'`]", text, re.IGNORECASE) is None, path.name
            assert re.search(r"\.on[a-z]+\s*=", text) is None, path.name
            assert "javascript:" not in text.lower(), path.name
            assert re.search(r"setAttribute\(\s*[\"'](style|on)", text) is None, path.name

    def test_scripts_avoid_html_injection_apis(self) -> None:
        """
        What it does: Scans every file under web/static/.
        Purpose: Text reaches the DOM only through textContent and setAttribute.
        """
        files = sorted(path for path in _STATIC_DIR.iterdir() if path.suffix in _STATIC_SUFFIXES)
        assert any(path.suffix == ".js" for path in files)

        for path in files:
            text = path.read_text(encoding="utf-8")
            for api in _HTML_INJECTION_APIS:
                assert api not in text, f"{path.name} uses {api}"

    def test_admin_new_member_form_uses_the_configured_default_concurrency(self) -> None:
        """
        What it does: Reads admin.js.
        Purpose: Ruling R40: the new-member form takes its concurrency from
        GET /api/admin/settings (default_concurrency) and falls back to 24, the
        PLATFORM_DEFAULT_CONCURRENCY default, only when that request fails; no other
        default is hard-coded.
        """
        text = (_STATIC_DIR / "admin.js").read_text(encoding="utf-8")

        assert re.search(r"DEFAULT_CONCURRENCY\s*=\s*3\b", text) is None
        assert re.search(r"FALLBACK_DEFAULT_CONCURRENCY\s*=\s*24;", text)
        assert re.search(r"\.default_concurrency\b", text)
        assert re.search(r"\bDEFAULT_CONCURRENCY\b", text) is None

    def test_admin_recent_usage_pages_with_the_ts_and_id_cursor(self) -> None:
        """
        What it does: Reads admin.js.
        Purpose: "Load more" on recent usage sends the last item's ts as before and
        its id as before_id, so rows sharing a ts at a page boundary are not skipped.
        """
        text = (_STATIC_DIR / "admin.js").read_text(encoding="utf-8")

        loads = re.findall(r"/api/admin/usage/recent\?[^`]*&before=[^`]*", text)
        assert loads, "admin.js has no paged recent-usage request"
        assert all(re.search(r"&before_id=\$\{", load) for load in loads), loads

    def test_strings_cover_approved_copy(self) -> None:
        """
        What it does: Parses strings.js and looks for the approved sentences.
        Purpose: Every quoted Member and Join sentence is a string of its own;
                 the Join copy lives in the join section.
        """
        strings = _strings()
        everything = set(_leaves(strings))
        join = set(_leaves(strings["join"]))

        for text in _MEMBER_COPY:
            assert text in everything, text
        for text in _JOIN_COPY:
            assert text in join, text

    def test_join_page_has_no_admin_rule_terms(self) -> None:
        """
        What it does: Reads join.html, join.js and the join section of strings.js.
        Purpose: The owner never sees sharing rules, overage or expiry terms.
        """
        texts = [
            (_WEB_DIR / "pages" / "join.html").read_text(encoding="utf-8"),
            (_STATIC_DIR / "join.js").read_text(encoding="utf-8"),
            json.dumps(_strings()["join"], ensure_ascii=False),
        ]

        for text in texts:
            for term in _JOIN_FORBIDDEN_TERMS:
                assert term not in text

    def test_pages_send_security_headers(self, test_client, platform_runtime) -> None:
        """
        What it does: Reads /admin (signed in and out), /me, /login and /static/app.css.
        Purpose: Every page and asset carries the platform CSP.
        """
        responses = [
            test_client.get("/admin", follow_redirects=False),
            test_client.get("/me", follow_redirects=False),
            test_client.get("/login"),
            test_client.get("/static/app.css"),
        ]
        _admin_login(test_client, platform_runtime)
        responses.append(test_client.get("/admin", follow_redirects=False))

        for response in responses:
            assert response.headers["content-security-policy"] == _EXPECTED_CSP
            assert response.headers["x-content-type-options"] == "nosniff"


# A small fake DOM for running the page scripts in Node.js: elements with
# attributes, children, listeners and simple selectors (tag, .class, #id),
# a fake fetch answered by globalThis.fakeApi(method, path, body) -> [status,
# data] (or a promise of it), and timers that run only when the test calls tick().
_FAKE_DOM_JS = r"""
class FakeNode {
  constructor() { this.childNodes = []; this.parentNode = null; }
  append(...items) {
    for (const item of items) {
      const node = item instanceof FakeNode ? item : new FakeText(String(item));
      if (node.parentNode) node.parentNode.removeChild(node);
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }
  removeChild(node) {
    this.childNodes = this.childNodes.filter((child) => child !== node);
    node.parentNode = null;
    return node;
  }
  replaceChildren(...items) {
    for (const child of this.childNodes) child.parentNode = null;
    this.childNodes = [];
    this.append(...items);
  }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  contains(node) {
    for (let at = node; at; at = at.parentNode) if (at === this) return true;
    return false;
  }
  get textContent() { return this.childNodes.map((child) => child.textContent).join(""); }
  set textContent(value) { this.replaceChildren(String(value)); }
}

class FakeText extends FakeNode {
  constructor(data) { super(); this.data = data; }
  get textContent() { return this.data; }
  set textContent(value) { this.data = String(value); }
}

function matches(node, selector) {
  if (!(node instanceof FakeElement)) return false;
  const parts = selector.match(/^([a-z0-9]*)((?:[.#][\w-]+)*)$/i);
  if (!parts) throw new Error(`Selector not supported: ${selector}`);
  if (parts[1] && node.tagName !== parts[1].toUpperCase()) return false;
  return (parts[2].match(/[.#][\w-]+/g) || []).every((part) => (part[0] === "#"
    ? node.getAttribute("id") === part.slice(1) : node.classList.contains(part.slice(1))));
}

class FakeElement extends FakeNode {
  constructor(tag) {
    super();
    this.tagName = tag.toUpperCase();
    this.attrs = new Map();
    this.listeners = new Map();
    this.disabled = false;
    this.checked = false;
    this.value = "";
    this.open = false;
    const names = () => (this.getAttribute("class") || "").split(/\s+/).filter(Boolean);
    const write = (list) => this.attrs.set("class", list.join(" "));
    this.classList = {
      contains: (name) => names().includes(name),
      add: (name) => { if (!names().includes(name)) write([...names(), name]); },
      remove: (name) => write(names().filter((item) => item !== name)),
      toggle: (name, on) => ((on ?? !names().includes(name))
        ? this.classList.add(name) : this.classList.remove(name)),
    };
  }
  get id() { return this.getAttribute("id") || ""; }
  setAttribute(name, value) {
    this.attrs.set(name, String(value));
    if (name === "value") this.value = String(value);
    if (name === "checked") this.checked = true;
    if (name === "disabled") this.disabled = true;
    if (name === "open") this.open = true;
  }
  getAttribute(name) { return this.attrs.has(name) ? this.attrs.get(name) : null; }
  hasAttribute(name) { return this.attrs.has(name); }
  removeAttribute(name) { this.attrs.delete(name); }
  addEventListener(type, handler) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(handler);
  }
  fire(type, extra = {}) {
    const event = { type, target: this, preventDefault() {}, ...extra };
    for (const handler of this.listeners.get(type) || []) handler(event);
  }
  click() { if (!this.disabled) this.fire("click"); }
  focus() { fakeDocument.activeElement = this; }
  select() {}
  showModal() { this.open = true; }
  close() { this.open = false; this.fire("close"); }
  querySelectorAll(selector) {
    const found = [];
    const walk = (node) => {
      for (const child of node.childNodes) {
        if (matches(child, selector)) found.push(child);
        walk(child);
      }
    };
    walk(this);
    return found;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

const documentListeners = new Map();
const fakeDocument = {
  body: new FakeElement("body"),
  activeElement: null,
  visibilityState: "visible",
  title: "",
  createElement: (tag) => new FakeElement(tag),
  createElementNS: (namespace, tag) => new FakeElement(tag),
  createTextNode: (data) => new FakeText(String(data)),
  getElementById: (id) => fakeDocument.body.querySelector(`#${id}`),
  querySelector: (selector) => fakeDocument.body.querySelector(selector),
  addEventListener(type, handler) {
    if (!documentListeners.has(type)) documentListeners.set(type, new Set());
    documentListeners.get(type).add(handler);
  },
  removeEventListener(type, handler) {
    if (documentListeners.has(type)) documentListeners.get(type).delete(handler);
  },
};

const storage = new Map();
const windowListeners = new Map();
const fakeWindow = {
  sessionStorage: {
    getItem: (key) => (storage.has(key) ? storage.get(key) : null),
    setItem: (key, value) => { storage.set(key, String(value)); },
    removeItem: (key) => { storage.delete(key); },
  },
  location: {
    hash: "", pathname: "/", search: "", origin: "http://testserver", assigned: null,
    assign(url) { this.assigned = url; },
  },
  history: {
    // Like the browser's: the address changes and no hashchange fires
    replaceState(state, title, url) { if (url.startsWith("#")) fakeWindow.location.hash = url; },
  },
  addEventListener(type, handler) {
    if (!windowListeners.has(type)) windowListeners.set(type, []);
    windowListeners.get(type).push(handler);
  },
};

let timers = [];
let nextTimer = 1;
const addTimer = (handler, repeat) => {
  timers.push({ id: nextTimer, handler, repeat });
  nextTimer += 1;
  return nextTimer - 1;
};
const dropTimer = (id) => { timers = timers.filter((timer) => timer.id !== id); };

export const apiCalls = [];
globalThis.fakeApi = () => [404, { error: "not_found", message: "Not found." }];
globalThis.fetch = async (path, init) => {
  const body = init.body === undefined ? undefined : JSON.parse(init.body);
  apiCalls.push([init.method, path, body]);
  const [status, data] = await globalThis.fakeApi(init.method, path, body);
  return {
    ok: status >= 200 && status < 300, status,
    headers: { get: () => null },
    json: async () => data,
  };
};
globalThis.document = fakeDocument;
globalThis.window = fakeWindow;
globalThis.Node = FakeNode;
globalThis.setTimeout = (handler) => addTimer(handler, false);
globalThis.setInterval = (handler) => addTimer(handler, true);
globalThis.clearTimeout = dropTimer;
globalThis.clearInterval = dropTimer;

/** Let pending promises and their follow-ups run. */
export async function settle() {
  for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setImmediate(resolve));
}

/** Run every pending timer once (as if its delay passed), then settle. */
export async function tick() {
  const due = timers;
  timers = timers.filter((timer) => timer.repeat);
  for (const timer of due) timer.handler();
  await settle();
}

/** How many device-flow pollers are live (each listens for visibilitychange). */
export function pollers() {
  return documentListeners.has("visibilitychange") ? documentListeners.get("visibilitychange").size : 0;
}

/** Go to a section of a page built by buildShell. */
export async function navigate(id) {
  fakeWindow.location.hash = `#${id}`;
  for (const handler of windowListeners.get("hashchange") || []) handler();
  await settle();
}

/** The page skeleton of admin.html and me.html (login and invite pages use only main and toast). */
export function shellPage() {
  const shell = new FakeElement("div");
  shell.setAttribute("class", "shell");
  const parts = [["button", "menu-button"], ["span", "topbar-brand"], ["nav", "sidebar"], ["main", "main"]];
  for (const [tag, id] of parts) {
    const node = new FakeElement(tag);
    node.setAttribute("id", id);
    shell.append(node);
  }
  const toastRegion = new FakeElement("div");
  toastRegion.setAttribute("id", "toast");
  fakeDocument.body.replaceChildren(shell, toastRegion);
  return fakeDocument.getElementById("main");
}
"""


_NODE = shutil.which("node")
_needs_node = pytest.mark.skipif(_NODE is None, reason="Node.js is not installed")


def _run_web_js(tmp_path: Path, body: str, tz: str = "UTC") -> Any:
    """
    Run an ES module beside copies of the static scripts and dom.js (_FAKE_DOM_JS) in Node.js.

    Args:
        tmp_path: Scratch directory for the copies and the script.
        body: Module code that imports from "./common.js" (or "./dom.js" first, then
            the page scripts) and prints one JSON value.
        tz: Time zone of the script's local dates.

    Returns:
        The JSON value the script printed.
    """
    for path in _STATIC_DIR.glob("*.js"):
        shutil.copyfile(path, tmp_path / path.name)
    (tmp_path / "dom.js").write_text(_FAKE_DOM_JS, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    script = tmp_path / "probe.js"
    script.write_text(body, encoding="utf-8")
    result = subprocess.run(
        [_NODE, str(script)], capture_output=True, encoding="utf-8", timeout=60,
        env={**os.environ, "TZ": tz}, cwd=str(tmp_path), check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


_STRING_PATH_RE = re.compile(r"\bS((?:\.[A-Za-z_][A-Za-z0-9_]*)+)")
_JOIN_PAGE_SECTIONS = ("join", "flow", "errors", "common")


def _resolve(strings: Dict[str, Any], dotted: str) -> Any:
    """Follow a dotted path such as ".join.title" into the strings object."""
    node: Any = strings
    for part in dotted.strip(".").split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


class TestPagesEdgeCases:
    """What the pages must keep doing at the edges."""

    def test_pages_and_assets_404_when_platform_off(self, test_client) -> None:
        """
        What it does: Opens every page and an asset with the platform off.
        Purpose: Plain 404 without security headers; nothing hints at the platform.
        """
        for path in ("/admin", "/me", "/login", "/invite/x", "/join/x", "/static/app.css"):
            response = test_client.get(path, follow_redirects=False)

            assert response.status_code == 404, path
            assert "content-security-policy" not in response.headers
            assert b"/static/" not in response.content

    def test_root_and_health_keep_their_json(self, test_client, platform_runtime) -> None:
        """
        What it does: Reads / and /health with the platform on.
        Purpose: They stay the OpenAI router's JSON health checks, not a page.
        """
        root = test_client.get("/")
        health = test_client.get("/health")

        assert root.json()["status"] == "ok"
        assert health.json()["status"] == "healthy"
        assert "content-security-policy" not in root.headers

    def test_every_static_file_is_served_with_its_type(self, test_client, platform_runtime) -> None:
        """
        What it does: Fetches every file in web/static/ and compares the bytes.
        Purpose: The allow-list is exactly the directory, each with the right type.
        """
        from kiro.platform.routes_web import STATIC_FILES

        names = {
            path.name for path in _STATIC_DIR.iterdir()
            if path.is_file() and path.suffix in _STATIC_SUFFIXES
        }
        assert set(STATIC_FILES) == names
        assert {"app.css", "strings.js", "common.js", "admin.js", "me.js",
                "login.js", "invite.js", "join.js"} <= names

        for name in sorted(names):
            response = test_client.get(f"/static/{name}")
            expected = "text/css" if name.endswith(".css") else "text/javascript"
            assert response.status_code == 200, name
            assert response.headers["content-type"] == f"{expected}; charset=utf-8"
            assert response.content == (_STATIC_DIR / name).read_bytes()

    def test_static_route_asks_for_revalidation(self, platform_runtime) -> None:
        """
        What it does: Serves app.css from the web router alone, without PlatformMiddleware.
        Purpose: The route itself sends Cache-Control: no-cache (the middleware
                 tightens it to no-store on the full app).
        """
        from fastapi import FastAPI

        from kiro.platform.routes_web import router as web_router

        app = FastAPI()
        app.include_router(web_router)
        with TestClient(app) as client:
            response = client.get("/static/app.css")

        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-cache"

    def test_references_resolve_to_served_files(self) -> None:
        """
        What it does: Reads every page's links and every module import.
        Purpose: Each page loads app.css once and module scripts only, and
                 every referenced asset is on the allow-list.
        """
        from kiro.platform.routes_web import STATIC_FILES

        for name in _PAGE_NAMES:
            html = (_WEB_DIR / "pages" / f"{name}.html").read_text(encoding="utf-8")
            assert html.count('<link rel="stylesheet" href="/static/app.css">') == 1, name
            assert html.count('rel="stylesheet"') == 1, name
            for link in re.findall(r"<link([^>]*)>", html):
                assert 'href="/static/app.css"' in link or 'href="data:,"' in link, (name, link)
            scripts = re.findall(r"<script([^>]*)>", html)
            assert scripts, name
            for attrs in scripts:
                assert 'type="module"' in attrs, name
            for ref in re.findall(r"/static/([^\"'?#]+)", html):
                assert ref in STATIC_FILES, (name, ref)
        for path in _STATIC_DIR.glob("*.js"):
            text = path.read_text(encoding="utf-8")
            for ref in re.findall(r"from\s+\"\./([^\"]+)\"", text):
                assert ref in STATIC_FILES, (path.name, ref)
            assert re.search(r"from\s+\"(?!\./)", text) is None, path.name

    def test_string_paths_used_by_scripts_exist(self) -> None:
        """
        What it does: Collects every S.a.b path in the scripts.
        Purpose: No page can show "undefined" for a mistyped string key.
        """
        strings = _strings()

        for path in _STATIC_DIR.glob("*.js"):
            if path.name == "strings.js":
                continue
            for dotted in _STRING_PATH_RE.findall(path.read_text(encoding="utf-8")):
                assert _resolve(strings, dotted) is not None, (path.name, dotted)

    def test_codes_from_the_server_are_translated(self) -> None:
        """
        What it does: Finds every audit action, account status and flow error
                      code in kiro/platform/ and looks each up in strings.js.
        Purpose: A new server code cannot appear untranslated in the UI.
        """
        strings = _strings()
        sources = _platform_sources()
        actions = set(re.findall(
            r"\"((?:account|allowance|invite|key|member|settings)\.[a-z_]+)\"", sources
        ))
        statuses = set(re.findall(r"^STATUS_[A-Z_]+ = \"([a-z_]+)\"", sources, re.MULTILINE))
        flow_errors = set(re.findall(
            r"^(?:ERROR|CODE)_[A-Z_]+ = \"([a-z_]+)\"", sources, re.MULTILINE
        ))
        assert len(actions) >= 20 and len(statuses) >= 8 and len(flow_errors) >= 8

        for action in actions:
            assert action in strings["audit"]["actions"], action
        for status in statuses:
            assert status in strings["admin"]["status"], status
        for code in flow_errors:
            assert code in strings["flow"]["errors"], code

    def test_every_string_is_used(self) -> None:
        """
        What it does: Lists every leaf of strings.js and looks for its use.
        Purpose: No string is left unused. A leaf counts as used when a script names
                 its path, or reads its parent object by key (statuses, actions,
                 flow errors), directly or after destructuring it. The error texts
                 are read by key too, so they must match what the server sends: an
                 error code, a validation reason or field, or a service sentence.
        """
        scripts = "\n".join(
            path.read_text(encoding="utf-8")
            for path in _STATIC_DIR.glob("*.js") if path.name != "strings.js"
        )
        used = {dotted.strip(".") for dotted in _STRING_PATH_RE.findall(scripts)}
        # Read by a computed key: S.admin.status[item.status], ...
        keyed = set(re.findall(r"\bS\.([A-Za-z_][\w.]*)\s*\[", scripts))
        # ... or destructured first: const { messages } = S.errors; messages[text]
        for names, parent in re.findall(r"\{([\w\s,]+)\}\s*=\s*S\.([\w.]+)", scripts):
            keyed |= {f"{parent}.{name.strip()}" for name in names.split(",")}
        assert {"errors", "errors.messages", "errors.reasons", "errors.fields"} <= keyed
        server = _server_error_texts()
        patterns = [re.compile(regex) for regex in server["messages"].values()]

        def error_text_used(parts: Tuple[str, ...]) -> bool:
            if len(parts) == 2:
                return parts[1] in server["codes"]
            if parts[1] == "reasons":
                return parts[2] in server["reasons"]
            if parts[1] == "fields":
                return parts[2] in server["fields"]
            forms = (parts[2], f"{parts[2]} (x)", f"{parts[2]}: x")
            return any(pattern.fullmatch(form) for pattern in patterns for form in forms)

        def leaves(node: Any, parts: Tuple[str, ...]) -> List[Tuple[str, ...]]:
            if isinstance(node, dict):
                return [leaf for key, value in node.items() for leaf in leaves(value, parts + (key,))]
            return [parts]

        unused = []
        for parts in leaves(_strings(), ()):
            if ".".join(parts) in used:
                continue
            if parts[0] == "errors":
                if not error_text_used(parts):
                    unused.append(".".join(parts))
            elif ".".join(parts[:-1]) not in keyed:
                unused.append(".".join(parts))
        assert unused == []
        assert {"admin.status", "audit.actions", "flow.errors"} <= keyed

    def test_quiet_accounts_fallback_is_one_helper(self) -> None:
        """
        What it does: Reads admin.js.
        Purpose: The accounts list that may fail quietly is fetched in one place.
        """
        text = (_STATIC_DIR / "admin.js").read_text(encoding="utf-8")

        assert text.count('api("/api/admin/accounts", { quiet: true })') == 1
        assert text.count("return { items: [] };") == 1

    def test_card_helper_is_shared(self) -> None:
        """
        What it does: Reads the invite and join scripts.
        Purpose: Both pages draw their card with common.js's card().
        """
        for name in ("invite.js", "join.js"):
            text = (_STATIC_DIR / name).read_text(encoding="utf-8")
            assert "function card(" not in text, name
            assert re.search(r"import \{[^}]*\bcard\b[^}]*\} from \"\./common\.js\"", text), name

    def test_join_page_sections_have_no_admin_rule_terms(self) -> None:
        """
        What it does: Reads every strings section the join page draws from.
        Purpose: Shared flow and error texts cannot bring rule terms onto the join page.
        """
        strings = _strings()

        for section in _JOIN_PAGE_SECTIONS:
            text = json.dumps(strings[section], ensure_ascii=False)
            for term in _JOIN_FORBIDDEN_TERMS:
                assert term not in text, (section, term)
        sections = set(re.findall(
            r"\bS\.([a-z]+)", (_STATIC_DIR / "join.js").read_text(encoding="utf-8")
        ))
        assert sections <= set(_JOIN_PAGE_SECTIONS)

    def test_other_page_copy_is_in_strings(self) -> None:
        """
        What it does: Looks up the quoted admin, login and invite copy.
        Purpose: The approved labels exist verbatim.
        """
        everything = set(_leaves(_strings()))

        for text in _ADMIN_LOGIN_INVITE_COPY:
            assert text in everything, text


# Paths a link or a redirect may use, and ones that would leave the origin:
# "//host" and "/\host" are other hosts, and browsers drop tab and newline
# from URLs, so "/\t/host" becomes "//host". The encoded "/%2F/host" and
# "/%5Chost" are accepted on purpose: browsers do not decode %2F or %5C when
# they resolve a path, so both stay on this origin, and the server builds its
# next paths from fixed strings, never from a decoded one.
_SAME_ORIGIN_PATHS = (
    "/me", "/me#accounts", "/admin?tab=1", "/join/abc",
    "/%2F/evil.example.com", "/%5Cevil.example.com",
)
_OTHER_PATHS = (
    "//evil.example.com", "/\\evil.example.com", "/\\/evil.example.com",
    "/\t/evil.example.com", "/\n/evil.example.com", "/x\u0000", "/x\u001f", "/x\u007f",
    "https://example.com/", "me", "", "data:text/html,x",
)


class TestScriptHelpers:
    """The shared helpers of common.js (run in Node.js) and what they rely on."""

    @_needs_node
    def test_one_same_origin_path_rule(self, tmp_path) -> None:
        """
        What it does: Runs samePath, safeNext and safeHref on local and foreign paths.
        Purpose: One rule decides what a same-origin path is: safeNext returns
                 only those, and safeHref links only those, fragments and https URLs.
        """
        cases = list(_SAME_ORIGIN_PATHS + _OTHER_PATHS) + ["#top"]

        results = _run_web_js(tmp_path, (
            'import { safeHref, safeNext, samePath } from "./common.js";\n'
            f"const cases = {json.dumps(cases)};\n"
            "console.log(JSON.stringify(cases.map((c) => [samePath(c), safeNext(c), safeHref(c)])));\n"
        ))

        verdicts = dict(zip(cases, results))
        for path in _SAME_ORIGIN_PATHS:
            assert verdicts[path] == [True, path, path], path
        for path in _OTHER_PATHS:
            assert verdicts[path][:2] == [False, None], repr(path)
        assert verdicts["https://example.com/"][2] == "https://example.com/"
        assert verdicts["#top"] == [False, None, "#top"]
        for path in _OTHER_PATHS:
            if path != "https://example.com/":
                assert verdicts[path][2] is None, repr(path)

    def test_join_page_uses_the_shared_rule(self) -> None:
        """
        What it does: Reads every script.
        Purpose: The join page checks the next link with safeNext, and only
                 common.js's samePath tests for "//" itself.
        """
        join = (_STATIC_DIR / "join.js").read_text(encoding="utf-8")

        assert re.search(r"safeNext\(flow\.next\)", join)
        for path in _STATIC_DIR.glob("*.js"):
            count = path.read_text(encoding="utf-8").count('startsWith("//")')
            assert count == (1 if path.name == "common.js" else 0), path.name

    @_needs_node
    def test_error_text_is_chinese(self, tmp_path) -> None:
        """
        What it does: Runs errorText on invalid_input messages the server sends
        (fixed reasons, schema limits, the extra-field placeholder, the database
        import messages, unknown ones) and on bad_host and an unknown code.
        Purpose: The UI shows Chinese text, naming the field when there is one;
                 no English reason or message reaches the page.
        """
        cases = [
            [400, "invalid_input", "secret: Required"],
            [400, "invalid_input", "secret: At most 256 characters"],
            [400, "invalid_input", "(unknown field): Not allowed"],
            [400, "invalid_input", "body: Invalid JSON"],
            [400, "invalid_input", "allowance: Some new reason"],
            [400, "invalid_input", "Cannot expand ~user in the path"],
            [400, "invalid_input", "The database file cannot be read (Permission denied)"],
            [400, "invalid_input", "Database file not found"],
            [400, "invalid_input", "The account could not be added: Account is already loaded"],
            [400, "invalid_input", "A brand new English sentence"],
            [400, "invalid_input", ""],
            [421, "bad_host", "This host name is not allowed."],
            [418, "teapot", "I'm a teapot"],
        ]

        texts = _run_web_js(tmp_path, (
            'import { errorText } from "./common.js";\n'
            f"const cases = {json.dumps(cases)};\n"
            "console.log(JSON.stringify(cases.map((c) => errorText(...c))));\n"
        ))

        strings = _strings()["errors"]
        assert texts[0] == "输入有误（secret）：必填"
        assert texts[1] == "输入有误（secret）：最多 256 个字符"
        assert texts[2] == "输入有误（未知字段）：不允许提交这个字段"
        assert texts[3] == "输入有误（请求内容）：不是有效的 JSON"
        assert texts[4] == "输入有误（allowance），请检查后重试。"
        assert texts[5] == strings["messages"]["Cannot expand ~user in the path"]
        assert texts[6] == strings["messages"]["The database file cannot be read"]
        assert texts[7] == "找不到这个数据库文件。"
        assert texts[8] == strings["messages"]["The account could not be added"]
        assert texts[9] == texts[10] == "输入有误，请检查后重试。"
        assert texts[11] == strings["bad_host"]
        assert texts[12] == "出了点问题（HTTP 418），请稍后重试。"
        for text, (_, _, message) in zip(texts, cases):
            words = set(re.findall(r"[A-Za-z]{3,}", text)) - {"secret", "allowance", "HTTP", "JSON"}
            assert not words, (message, text)

    def test_every_server_error_has_chinese_text(self) -> None:
        """
        What it does: Collects every validation reason, error code and service
        sentence the platform can send (_server_error_texts).
        Purpose: errorText finds Chinese text for each, so a new reason, code or
                 sentence cannot reach the page in English or as the generic
                 text alone; only the listed internal sentences are exempt, and a
                 service error whose text is a code must be a code the
                 server sends (so the code check gives it Chinese text).
        """
        strings = _strings()["errors"]
        server = _server_error_texts()
        assert {"Invalid JSON", "Use the format YYYY-MM", "Must not be null"} <= server["reasons"]
        assert {"bad_host", "invalid_input", "wrong_member"} <= server["codes"]
        assert {"This key is already in use", "Key must be 1 to 256 characters",
                "The database file cannot be read (x)"} <= set(server["messages"])
        assert _INTERNAL_SERVICE_MESSAGES <= set(server["messages"])
        assert _CODE_SERVICE_MESSAGES <= set(server["messages"]) & server["codes"]

        for reason in server["reasons"]:
            assert reason in strings["reasons"], reason
        for field in server["fields"] - {"body", "(unknown field)"}:
            assert re.fullmatch(r"\{\w+\}|[a-z_]+", field), field
        assert {"body", "(unknown field)"} == set(strings["fields"])
        for code in server["codes"]:
            assert isinstance(strings.get(code), str), code
        exempt = _INTERNAL_SERVICE_MESSAGES | _CODE_SERVICE_MESSAGES
        for message in set(server["messages"]) - exempt:
            keys = _known_message_keys(message)
            assert any(key in strings["messages"] for key in keys), message

    @_needs_node
    @pytest.mark.parametrize("tz", ["America/Los_Angeles", "UTC", "Asia/Shanghai"])
    def test_reset_dates_are_utc_days(self, tmp_path, tz) -> None:
        """
        What it does: Formats the start of next UTC month, the server's resets_at,
        in a time zone west of, at and east of UTC.
        Purpose: formatResetDate shows the UTC day ("M 月 1 日") everywhere; the
                 local formatDate shows the day before west of UTC.
        """
        month, reset, local = _run_web_js(tmp_path, (
            'import { formatDate, formatResetDate } from "./common.js";\n'
            "const now = new Date();\n"
            "const ts = Date.UTC(now.getUTCFullYear(), now.getUTCMonth() + 1, 1) / 1000;\n"
            "console.log(JSON.stringify([new Date(ts * 1000).getUTCMonth() + 1,"
            " formatResetDate(ts), formatDate(ts)]));\n"
        ), tz=tz)

        assert reset == f"{month} 月 1 日"
        assert (local == reset) is (tz != "America/Los_Angeles")

    def test_reset_and_period_dates_use_utc(self) -> None:
        """
        What it does: Reads admin.js and me.js.
        Purpose: Every resets_at and recovers_at goes through formatResetDate.
        """
        for name in ("admin.js", "me.js"):
            text = (_STATIC_DIR / name).read_text(encoding="utf-8")
            assert re.search(r"formatResetDate\(\w+\.resets_at\)", text), name
            assert re.search(r"formatDate\([\w.]*(?:resets_at|recovers_at)", text) is None, name


# Shared by the page-script probes: a pending device flow and a button finder.
_PROBE_PRELUDE = """
const pending = (id) => ({
  id, state: "pending", user_code: "ABCD-EFGH",
  verification_uri: "https://device.example.com/", expires_at: Date.now() / 1000 + 600,
});
const button = (root, text) => root.querySelectorAll("button").find((node) => node.textContent === text);
"""


@_needs_node
class TestPageScripts:
    """The page scripts' behaviour, run in Node.js on a fake DOM."""

    def test_one_poller_per_flow_and_none_after_a_redraw(self, tmp_path) -> None:
        """
        What it does: Starts a device flow panel in the main area, starts a second
        panel for the same flow, one outside the main area, then redraws the section.
        Purpose: The second panel takes over the flow (one poller, one poll per
                 tick); a redraw stops the pollers of the panels it replaces only.
        """
        result = _run_web_js(tmp_path, (
            'import { pollers, shellPage, tick } from "./dom.js";\n'
            'import { deviceFlowPanel, renderSection } from "./common.js";\n'
            + _PROBE_PRELUDE + """
const main = shellPage();
const polls = [];
const make = (key, id) => deviceFlowPanel({
  texts: { instructions: "i", openAws: "o", waiting: "w {minutes}", restart: "r" },
  storageKey: key, start: async () => pending(id),
  poll: async (flowId) => { polls.push(flowId); return pending(flowId); }, onDone: () => {},
});
const counts = [];
const first = make("k", "f1");
renderSection("A", false, first.node);
await first.begin();
counts.push(pollers());
const second = make("k", "f1");
main.append(second.node);
await second.begin();
counts.push(pollers());
polls.length = 0;
await tick();
counts.push(polls.length);
const sheet = make("other", "f2");
document.body.append(sheet.node);
await sheet.begin();
counts.push(pollers());
renderSection("B", false);
counts.push(pollers());
polls.length = 0;
await tick();
console.log(JSON.stringify([counts, polls]));
"""))

        assert result == [[1, 1, 1, 2, 1], ["f2"]]

    def test_admin_redraw_stops_a_reauth_and_a_second_click_resumes_one(self, tmp_path) -> None:
        """
        What it does: On the admin accounts section, starts a re-authorization,
        pauses the account (the section redraws), then presses 重新授权 twice.
        Purpose: The redraw stops the poller; each later press resumes the same
                 flow with exactly one poller.
        """
        result = _run_web_js(tmp_path, (
            'import { apiCalls, navigate, pollers, settle, shellPage } from "./dom.js";\n'
            + _PROBE_PRELUDE + """
const main = shellPage();
const account = {
  id: 1, name: "Laptop", status: "healthy", reauth_prompt: false, usage: null, owner: null,
  share_cap: null, overage_allowed: false, paused: false, source: "admin_login", shared_this_month: 0,
};
globalThis.fakeApi = (method, path) => {
  const answers = {
    "GET /api/session": { role: "admin", csrf_token: "csrf-EXAMPLE" },
    "GET /api/admin/overview": { period: "2026-12", resets_at: 1798761600, accounts_available: 1,
      accounts_total: 1, credits_this_month: 0, active_members: 0, debug_logging: false,
      device_login_configured: true },
    "GET /api/admin/settings": { team_mode: false, default_concurrency: 5 },
    "GET /api/admin/accounts": { items: [account] },
    "GET /api/admin/members": { items: [] },
    "PATCH /api/admin/accounts/1": account,
    "POST /api/admin/accounts/1/reauth": pending("f1"),
    "GET /api/admin/flows/f1": pending("f1"),
  };
  const answer = answers[`${method} ${path}`];
  return answer ? [200, answer] : [404, { error: "not_found", message: "Not found." }];
};
await import("./admin.js");
await settle();
await navigate("accounts");
const counts = [];
button(main, "重新授权").click();
await settle();
counts.push(pollers());
button(main, "暂停").click();
await settle();
counts.push(pollers());
button(main, "重新授权").click();
await settle();
counts.push(pollers());
button(main, "重新授权").click();
await settle();
counts.push(pollers());
const starts = apiCalls.filter(([method, path]) => path.endsWith("/reauth")).length;
console.log(JSON.stringify([counts, starts]));
"""))

        assert result == [[1, 0, 1, 1], 1]

    def test_member_reauth_done_redraws_the_section_the_user_is_on(self, tmp_path) -> None:
        """
        What it does: On the member accounts section, starts a re-authorization,
        moves to 我的 Key while that section is still loading, then lets the
        login succeed before the key section arrives.
        Purpose: onDone redraws the section the user moved to, not 接入账号.
        """
        result = _run_web_js(tmp_path, (
            'import { navigate, settle, shellPage, tick } from "./dom.js";\n'
            + _PROBE_PRELUDE + """
const main = shellPage();
window.location.hash = "#accounts";
let flowState = "pending";
let releaseKey = null;
const keyGate = new Promise((resolve) => { releaseKey = resolve; });
globalThis.fakeApi = (method, path) => {
  if (path === "/api/me/key") {
    return keyGate.then(() => [200, { last4: "1234", created_at: 1798761600, last_used_at: null }]);
  }
  const answers = {
    "GET /api/session": { role: "member", member: { name: "Alice", is_owner: true }, csrf_token: "c" },
    "GET /api/me/accounts": { items: [{ id: 7, joined_at: 1798761600, reauth_prompt: true,
      paused: false, total_credits: 0, by_member: [] }] },
    "POST /api/me/accounts/7/reauth": pending("f2"),
    "GET /api/me/flows/f2": { ...pending("f2"), state: flowState },
  };
  const answer = answers[`${method} ${path}`];
  return answer ? [200, answer] : [404, { error: "not_found", message: "Not found." }];
};
await import("./me.js");
await settle();
const before = main.querySelector("h1").textContent;
button(main, "重新授权").click();
await settle();
await navigate("key");
flowState = "succeeded";
await tick();
releaseKey();
await settle();
console.log(JSON.stringify([before, main.querySelector("h1").textContent]));
"""))

        assert result == ["接入账号", "我的 Key"]

    def test_key_reset_shows_the_one_time_sentence_once(self, tmp_path) -> None:
        """
        What it does: Opens 我的 Key, resets the key and confirms.
        Purpose: The new key appears with the "shown once" sentence exactly once,
                 before and after the reset.
        """
        result = _run_web_js(tmp_path, (
            'import { navigate, settle, shellPage } from "./dom.js";\n'
            + _PROBE_PRELUDE + """
const main = shellPage();
window.location.hash = "#key";
globalThis.fakeApi = (method, path) => {
  const answers = {
    "GET /api/session": { role: "member", member: { name: "Alice", is_owner: false }, csrf_token: "c" },
    "GET /api/me/key": { last4: "1234", created_at: 1798761600, last_used_at: null },
    "POST /api/me/key/reset": { key: "sk-kg-EXAMPLE-new-key" },
  };
  const answer = answers[`${method} ${path}`];
  return answer ? [200, answer] : [404, { error: "not_found", message: "Not found." }];
};
await import("./me.js");
await settle();
const { S } = await import("./strings.js");
const count = () => main.textContent.split(S.key.shownOnce).length - 1;
const before = count();
button(main, "重置").click();
button(main, "确认重置").click();
await settle();
const key = main.querySelectorAll("input").map((input) => input.value);
console.log(JSON.stringify([before, count(), key]));
"""))

        assert result == [1, 1, ["sk-kg-EXAMPLE-new-key"]]

    def test_new_member_allowance_starts_empty_and_is_required(self, tmp_path) -> None:
        """
        What it does: Opens 新建成员, submits with no allowance, then with 不限
        ticked, then with 100 credits; also opens 修改 for an unlimited member.
        Purpose: A new member's allowance starts empty and enabled and must be
                 filled in or set to 不限 on purpose; editing keeps the current value.
        """
        result = _run_web_js(tmp_path, (
            'import { apiCalls, navigate, settle, shellPage } from "./dom.js";\n'
            + _PROBE_PRELUDE + """
const main = shellPage();
const member = { id: 3, name: "Bob", role: "member", allowance: null, used: 0, extra: 0,
  concurrency: 5, key_last4: null, disabled: false };
globalThis.fakeApi = (method, path, body) => {
  if (method === "POST" && path === "/api/admin/members") {
    return [200, { member: { ...member, name: body.name }, invite_url: "/invite/EXAMPLE" }];
  }
  const answers = {
    "GET /api/session": { role: "admin", csrf_token: "c" },
    "GET /api/admin/overview": { period: "2026-12", resets_at: 1798761600, accounts_available: 0,
      accounts_total: 0, credits_this_month: 0, active_members: 0, debug_logging: false },
    "GET /api/admin/settings": { team_mode: false, default_concurrency: 5 },
    "GET /api/admin/accounts": { items: [] },
    "GET /api/admin/members": { items: [member] },
  };
  const answer = answers[`${method} ${path}`];
  return answer ? [200, answer] : [404, { error: "not_found", message: "Not found." }];
};
await import("./admin.js");
await settle();
await navigate("members");
const inputs = (root) => root.querySelectorAll("input");
const byType = (root, type) => inputs(root).filter((input) => input.getAttribute("type") === type);
const posts = () => apiCalls.filter(([method, path]) => method === "POST" && path === "/api/admin/members")
  .map(([, , body]) => body.allowance);
const states = [];
const open = () => {
  button(main, "新建成员").click();
  const dialog = document.body.querySelector("dialog");
  byType(dialog, "text")[0].value = "Carol";
  return dialog;
};
const submit = async (dialog) => { dialog.querySelector("form").fire("submit"); await settle(); };
let dialog = open();
const [amount] = byType(dialog, "number");
const [unlimited] = byType(dialog, "checkbox");
states.push([amount.value, amount.disabled, unlimited.checked, amount.getAttribute("aria-required")]);
await submit(dialog);
const error = dialog.querySelector(".form-error");
states.push([error ? error.textContent : null, posts()]);
unlimited.checked = true;
unlimited.fire("change");
await submit(dialog);
states.push(posts());
dialog.close();
dialog = open();
byType(dialog, "number")[0].value = "100";
await submit(dialog);
states.push(posts());
dialog.close();
main.querySelector("details").open = true;
button(main, "修改").click();
const [editAmount] = byType(main, "number");
const [editUnlimited] = byType(main, "checkbox");
states.push([editAmount.value, editAmount.disabled, editUnlimited.checked]);
console.log(JSON.stringify(states));
"""))

        required = _strings()["admin"]["members"]["allowanceRequired"]
        assert result == [
            ["", False, False, "true"],
            [required, []],
            [None],
            [None, 100],
            ["", True, True],
        ]

    def test_usage_marks_removed_accounts_by_the_server_flag(self, tmp_path) -> None:
        """
        What it does: Opens 用量 with three account totals: live, removed by the
        server's flag although /api/admin/accounts still lists it, and live while
        the accounts list fails to load.
        Purpose: "已移除" comes from the removed flag alone; a live account
                 without a known name reads 未命名账号, not removed.
        """
        result = _run_web_js(tmp_path, (
            'import { navigate, settle, shellPage } from "./dom.js";\n'
            + _PROBE_PRELUDE + """
const main = shellPage();
const live = { id: 1, name: "Laptop", status: "healthy", usage: null, owner: null };
const stale = { id: 2, name: "Old name", status: "healthy", usage: null, owner: null };
let accountsAnswer = [200, { items: [live, stale] }];
globalThis.fakeApi = (method, path) => {
  if (path === "/api/admin/accounts") return accountsAnswer;
  const answers = {
    "GET /api/session": { role: "admin", csrf_token: "c" },
    "GET /api/admin/overview": { period: "2026-12", resets_at: 1798761600, accounts_available: 0,
      accounts_total: 0, credits_this_month: 0, active_members: 0, debug_logging: false },
    "GET /api/admin/settings": { team_mode: false, default_concurrency: 5 },
    "GET /api/admin/usage": { period: "2026-12", members: [], daily: [["2026-12-16", 1]], accounts: [
      { id: 1, name: "Laptop", credits: 3, removed: false },
      { id: 2, name: null, credits: 2, removed: true },
      { id: 3, name: null, credits: 1, removed: false },
    ] },
    "GET /api/admin/usage/recent?limit=50": { items: [] },
  };
  const answer = answers[`${method} ${path}`];
  return answer ? [200, answer] : [404, { error: "not_found", message: "Not found." }];
};
await import("./admin.js");
await settle();
const titles = () => main.querySelectorAll(".group-section")
  .find((section) => section.textContent.startsWith("按账号"))
  .querySelectorAll(".title").map((node) => node.textContent);
await navigate("usage");
const first = titles();
accountsAnswer = [503, { error: "pool_unavailable", message: "x" }];
await navigate("overview");
await navigate("usage");
console.log(JSON.stringify([first, titles()]));
"""))

        assert result == [
            ["Laptop", "已移除的账号 #2", "未命名账号"],
            ["Laptop", "已移除的账号 #2", "未命名账号"],
        ]

    def test_login_form_has_a_hidden_username_field(self, tmp_path) -> None:
        """
        What it does: Renders the login page and switches to the admin tab.
        Purpose: Each form carries a hidden username field (autocomplete=username)
                 before its password field, so browsers stop warning and password
                 managers can tell the two logins apart.
        """
        result = _run_web_js(tmp_path, (
            'import { settle, shellPage } from "./dom.js";\n'
            + _PROBE_PRELUDE + """
const main = shellPage();
await import("./login.js");
await settle();
const fields = () => main.querySelectorAll("input").map((input) => [
  input.getAttribute("type"), input.getAttribute("autocomplete"), input.value,
  input.hasAttribute("hidden") || input.getAttribute("aria-hidden") === "true",
]);
const member = fields();
main.querySelectorAll("button").find((node) => node.getAttribute("role") === "tab"
  && node.getAttribute("aria-selected") === "false").click();
console.log(JSON.stringify([member, fields()]));
"""))

        assert result == [
            [["text", "username", "member", True], ["password", "current-password", "", False]],
            [["text", "username", "admin", True], ["password", "current-password", "", False]],
        ]

    def test_refresh_keeps_the_focus_of_a_user_started_load(self, tmp_path) -> None:
        """
        What it does: Starts a user navigation whose section is still loading,
        refreshes before it arrives, then refreshes again after it is drawn.
        Purpose: The first refresh still focuses the heading the user asked for;
                 a refresh of a section already on screen does not move focus.
        """
        result = _run_web_js(tmp_path, (
            'import { settle, shellPage } from "./dom.js";\n'
            'import { sectionRouter } from "./common.js";\n'
            + _PROBE_PRELUDE + """
const main = shellPage();
let release = null;
const router = sectionRouter({
  a: async () => {
    await new Promise((resolve) => { release = resolve; });
    return { title: "A", nodes: [] };
  },
});
const focused = () => (document.activeElement ? document.activeElement.textContent : null);
router.show("a", true);
await settle();
router.refresh();
await settle();
release();
await settle();
const first = focused();
document.activeElement = null;
router.refresh();
await settle();
release();
await settle();
console.log(JSON.stringify([first, focused(), main.querySelector("h1").textContent]));
"""))

        assert result == ["A", None, "A"]

    @pytest.mark.parametrize("other_first", [False, True], ids=["reset-first", "section-first"])
    def test_a_reset_key_stays_visible_when_the_member_switches_section(
        self, tmp_path, other_first
    ) -> None:
        """
        What it does: Confirms a key reset, clicks 我的用量 while the reset request
        is in flight, and lets the reset or the usage section arrive first.
        Purpose: The new key, shown only this once, stays on screen: a late usage
                 section is dropped, and a key that arrives later is drawn over it
                 with the sidebar and address moved back to 我的 Key, so the
                 member can still open 我的用量 afterwards.
        """
        result = _run_web_js(tmp_path, (
            'import { navigate, settle, shellPage } from "./dom.js";\n'
            + _PROBE_PRELUDE + f"const otherFirst = {json.dumps(other_first)};\n" + """
const main = shellPage();
window.location.hash = "#key";
let releaseReset = null;
let releaseUsage = null;
const resetGate = new Promise((resolve) => { releaseReset = resolve; });
const usageGate = new Promise((resolve) => { releaseUsage = resolve; });
const usage = { period: "2026-12", resets_at: 1798761600, allowance: 100, extra: 0, used: 10,
  remaining: 90, percent: 10, requests_this_month: 2, concurrency: 4, daily: [["2026-12-16", 1]], recent: [] };
globalThis.fakeApi = (method, path) => {
  if (path === "/api/me/key/reset") return resetGate.then(() => [200, { key: "sk-kg-EXAMPLE-new-key" }]);
  if (path === "/api/me/usage") return usageGate.then(() => [200, usage]);
  const answers = {
    "GET /api/session": { role: "member", member: { name: "Alice", is_owner: false }, csrf_token: "c" },
    "GET /api/me/key": { last4: "1234", created_at: 1798761600, last_used_at: null },
  };
  const answer = answers[`${method} ${path}`];
  return answer ? [200, answer] : [404, { error: "not_found", message: "Not found." }];
};
await import("./me.js");
await settle();
button(main, "重置").click();
button(main, "确认重置").click();
await settle();
await navigate("usage");
(otherFirst ? releaseUsage : releaseReset)();
await settle();
(otherFirst ? releaseReset : releaseUsage)();
await settle();
const current = document.getElementById("sidebar").querySelectorAll("a")
  .filter((link) => link.getAttribute("aria-current") === "page").map((link) => link.textContent);
const shown = [main.querySelector("h1").textContent, main.querySelectorAll("input").map((input) => input.value),
  current, window.location.hash, document.activeElement === main.querySelector("input")];
await navigate("usage");
console.log(JSON.stringify([shown, main.querySelector("h1").textContent]));
"""))

        assert result == [
            ["我的 Key", ["sk-kg-EXAMPLE-new-key"], ["我的 Key"], "#key", True],
            "我的用量",
        ]

    def test_a_reset_key_is_shown_when_the_key_facts_fail_to_load(self, tmp_path) -> None:
        """
        What it does: Resets the key while GET /api/me/key, which redraws the
        section, answers 503.
        Purpose: The new key is still shown (the old one no longer works), and
                 no error toast covers it.
        """
        result = _run_web_js(tmp_path, (
            'import { settle, shellPage } from "./dom.js";\n'
            + _PROBE_PRELUDE + """
const main = shellPage();
window.location.hash = "#key";
let keyAnswer = [200, { last4: "1234", created_at: 1798761600, last_used_at: null }];
globalThis.fakeApi = (method, path) => {
  if (path === "/api/me/key") return keyAnswer;
  if (path === "/api/me/key/reset") {
    keyAnswer = [503, { error: "pool_unavailable", message: "Not available." }];
    return [200, { key: "sk-kg-EXAMPLE-new-key" }];
  }
  if (path === "/api/session") return [200, { role: "member", member: { name: "Alice", is_owner: false }, csrf_token: "c" }];
  return [404, { error: "not_found", message: "Not found." }];
};
await import("./me.js");
await settle();
button(main, "重置").click();
button(main, "确认重置").click();
await settle();
console.log(JSON.stringify([main.querySelector("h1").textContent,
  main.querySelectorAll("input").map((input) => input.value), document.getElementById("toast").textContent]));
"""))

        assert result == ["我的 Key", ["sk-kg-EXAMPLE-new-key"], ""]
