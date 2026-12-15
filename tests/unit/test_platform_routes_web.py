# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.routes_web: the session endpoints, CSRF and
Origin checks, login throttling, UI security headers and the platform JSON
error shape.
"""

import contextlib
from typing import Any, Dict, Iterator, List, Tuple

import pytest
from fastapi.testclient import TestClient
from loguru import logger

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
            def owned_by(self, member_id: int) -> List[str]:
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
            ("/api/admin/members", True),
            ("/v1/models", False),
            ("/v1/admin", False),
            ("/health", False),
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
            ("/api/login/admin", {"secret": _SUBMITTED, "extra": _SUBMITTED + "-x"}, "extra"),
            ("/api/login/admin", {"secret": _SUBMITTED + "s" * 225}, "secret"),
            ("/api/login/member", {"key": [_SUBMITTED]}, "key"),
            ("/api/login/member", {"key": _SUBMITTED, "secret": _SUBMITTED}, "secret"),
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

    def test_long_extra_field_name_is_cut(self, test_client, platform_runtime) -> None:
        """
        What it does: Posts an extra field with a 300-character name.
        Purpose: The echoed field path is bounded; the name is not repeated in full.
        """
        name = "n" * 300
        with _capture_logs() as records:
            response = test_client.post("/api/login/admin", json={"secret": "x", name: 1})

        _assert_error(response, 400, "invalid_input")
        field = response.json()["message"].split(": ", 1)[0]
        assert 0 < len(field) <= 64
        assert name not in response.text and name not in _log_text(records)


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
