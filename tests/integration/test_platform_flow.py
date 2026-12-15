# -*- coding: utf-8 -*-

"""Cross-surface integration tests for member allowances, concurrency and metering.

The real app (every middleware, including PlatformMiddleware), the real shared
executor and an active platform runtime are used; only the Kiro transport is
mocked. Every behaviour is checked on OpenAI Chat, OpenAI Responses and
Anthropic Messages, streaming and non-streaming where the behaviour applies:

- a member request debits the credits Kiro metered and writes one usage row,
  on the account-system path and on the legacy path;
- a member whose allowance is used up gets a 429 before anything is sent to Kiro;
- a member at the concurrency limit gets a 429 with ``Retry-After: 1``;
- a client that leaves a stream is still charged what Kiro metered, and the
  member's slot is released (Review Focus 1);
- with the platform off nothing is admitted or written;
- Anthropic native web search (Path A, which bypasses the shared executor)
  goes through the same admission and settle.
"""

import asyncio
import math
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.responses import JSONResponse

import kiro.config
from kiro.platform.periods import next_reset_at, period_of
from kiro.platform.ticket import current_ticket

_SURFACES = [
    (
        "/v1/chat/completions",
        {
            "model": "claude-sonnet-4-5",
            "messages": [{"role": "user", "content": "Hello"}],
            "stream": False,
        },
    ),
    (
        "/v1/chat/completions",
        {
            "model": "claude-sonnet-4-5",
            "messages": [{"role": "user", "content": "Hello"}],
            "stream": True,
        },
    ),
    (
        "/v1/responses",
        {
            "model": "claude-sonnet-4-5",
            "input": "Hello",
            "stream": False,
        },
    ),
    (
        "/v1/responses",
        {
            "model": "claude-sonnet-4-5",
            "input": "Hello",
            "stream": True,
        },
    ),
    (
        "/v1/messages",
        {
            "model": "claude-sonnet-4-5",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "Hello"}],
            "stream": False,
        },
    ),
    (
        "/v1/messages",
        {
            "model": "claude-sonnet-4-5",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "Hello"}],
            "stream": True,
        },
    ),
]

_SURFACE_IDS = [
    "openai-chat-nonstreaming",
    "openai-chat-streaming",
    "openai-responses-nonstreaming",
    "openai-responses-streaming",
    "anthropic-messages-nonstreaming",
    "anthropic-messages-streaming",
]

_API_LABELS = {"/v1/chat/completions": "chat", "/v1/responses": "responses", "/v1/messages": "messages"}

TEST_TIMEOUT_SECONDS = 10.0


def _headers(api_key: str) -> Dict[str, str]:
    """
    Args:
        api_key: Key to send.

    Returns:
        Bearer authorization headers accepted by every surface.
    """
    return {"Authorization": f"Bearer {api_key}"}


def _member_key(
    runtime, run_sync, *, allowance: Optional[float] = 10.0, concurrency: int = 3
) -> Tuple[Any, str]:
    """
    Create a member and issue its key.

    Returns:
        (member, plaintext key).
    """
    member = run_sync(
        runtime.members.create_member(
            "Alice", allowance_credits=allowance, concurrency=concurrency, actor="admin"
        )
    )
    key = run_sync(runtime.members.issue_key(member.id, actor="admin"))
    return member, key


def _rows(runtime, sql: str) -> List[tuple]:
    """Read rows with a separate connection."""
    conn = sqlite3.connect(str(runtime.store.db_path))
    try:
        return [tuple(r) for r in conn.execute(sql)]
    finally:
        conn.close()


def _message(endpoint: str, payload: Dict[str, Any]) -> str:
    """Extract the error message from the surface's error envelope."""
    if endpoint == "/v1/messages":
        assert payload["type"] == "error"
        return payload["error"]["message"]
    assert set(payload) == {"detail"}
    return payload["detail"]


@pytest.mark.parametrize("account_system", [True, False], ids=["account-system", "legacy"])
@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_member_request_debits_metered_credits(
    test_client,
    platform_runtime,
    run_sync,
    two_account_pool,
    kiro_upstream,
    mock_kiro_transport,
    tmp_path: Path,
    endpoint: str,
    body: Dict[str, Any],
    account_system: bool,
) -> None:
    """What it does: a member request whose upstream meters 1.5 credits.

    Purpose: the credits reach the member's ledger and one usage row, the key's
    last use is stamped and the slot is free afterwards, on both request paths.
    """
    member, key = _member_key(platform_runtime, run_sync)
    upstream = kiro_upstream([b'{"content":"Hello"}', b'{"usage":1.5}'])

    def call() -> Any:
        with mock_kiro_transport(upstream) as transport:
            response = test_client.post(endpoint, headers=_headers(key), json=body)
        assert transport.send.await_count == 1
        return response

    if account_system:
        with two_account_pool(test_client.app, tmp_path) as (manager, account_ids):
            response = call()
            # The account pool still receives the same metered credits.
            assert manager._accounts[account_ids[0]].metered_credits == 1.5
    else:
        response = call()

    assert response.status_code == 200, response.text
    assert platform_runtime.ledger.balance(member).used == 1.5
    assert _rows(platform_runtime, "SELECT member_id, used_credits FROM ledger") == [
        (member.id, 1.5)
    ]
    assert _rows(
        platform_runtime,
        "SELECT member_id, account_id, api, model, stream, status, outcome, credits FROM usage",
    ) == [
        (member.id, None, _API_LABELS[endpoint], "claude-sonnet-4-5", int(body["stream"]),
         200, "completed", 1.5)
    ]
    request_ids = _rows(platform_runtime, "SELECT request_id FROM usage")
    assert request_ids[0][0] == response.headers["x-kiro-gateway-request-id"]
    assert _rows(platform_runtime, "SELECT last_used_at FROM member_keys WHERE revoked_at IS NULL "
                 f"AND member_id = {member.id}")[0][0] is not None
    assert platform_runtime.limiter.in_flight(member.id) == 0


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_exhausted_member_gets_member_429(
    test_client,
    platform_runtime,
    run_sync,
    two_account_pool,
    mock_kiro_transport,
    tmp_path: Path,
    endpoint: str,
    body: Dict[str, Any],
) -> None:
    """What it does: a member whose allowance is used up sends a request.

    Purpose: the gateway answers 429 with the reset time in the surface's own
    envelope before sending anything to Kiro; it is not the pool-exhausted 429.
    """
    member, key = _member_key(platform_runtime, run_sync, allowance=10.0)
    platform_runtime.ledger.apply_debit(member.id, period_of(time.time()), 10.0)

    with two_account_pool(test_client.app, tmp_path):
        with mock_kiro_transport() as transport:
            now = time.time()
            response = test_client.post(endpoint, headers=_headers(key), json=body)

    assert response.status_code == 429, response.text
    assert transport.send.await_count == 0
    retry_after = response.headers.get("Retry-After")
    assert retry_after is not None and retry_after.isdigit()
    assert abs(int(retry_after) - math.ceil(next_reset_at(now) - now)) <= 2

    payload = response.json()
    message = _message(endpoint, payload)
    if endpoint == "/v1/messages":
        assert payload["error"]["type"] == "rate_limit_error"
    assert "Monthly credit allowance used up (10/10 credits)" in message
    reset_day = time.strftime("%Y-%m-%d", time.gmtime(next_reset_at(now)))
    assert f"It resets on {reset_day} 00:00 UTC." in message
    assert "Earliest recovery" not in message
    assert _rows(platform_runtime, "SELECT id FROM usage") == []
    assert platform_runtime.limiter.in_flight(member.id) == 0


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_concurrency_limit_returns_429(
    test_client,
    platform_runtime,
    run_sync,
    two_account_pool,
    kiro_upstream,
    mock_kiro_transport,
    asgi_call,
    tmp_path: Path,
    endpoint: str,
    body: Dict[str, Any],
) -> None:
    """What it does: a second request while the member's only slot is in use.

    Purpose: the second request gets 429 with Retry-After 1; once the first
    request ends the slot is free and a third request succeeds. The brief asks
    for the streaming surfaces; non-streaming is held open the same way.
    """
    member, key = _member_key(platform_runtime, run_sync, concurrency=1)
    first = kiro_upstream([b'{"content":"Hello"}', b'{"usage":1.0}'], stall_after=1)
    third = kiro_upstream([b'{"content":"Hello"}', b'{"usage":1.0}'])
    calls = [asgi_call(endpoint, body, key) for _ in range(3)]
    app = test_client.app

    async def scenario() -> None:
        first_task = asyncio.ensure_future(app(calls[0].scope, calls[0].receive, calls[0].send))
        await asyncio.wait_for(first.stalled.wait(), TEST_TIMEOUT_SECONDS)
        await asyncio.wait_for(
            app(calls[1].scope, calls[1].receive, calls[1].send), TEST_TIMEOUT_SECONDS
        )
        assert platform_runtime.limiter.in_flight(member.id) == 1
        first.resume.set()
        await asyncio.wait_for(first_task, TEST_TIMEOUT_SECONDS)
        await asyncio.wait_for(
            app(calls[2].scope, calls[2].receive, calls[2].send), TEST_TIMEOUT_SECONDS
        )

    with two_account_pool(test_client.app, tmp_path):
        with mock_kiro_transport(first, third) as transport:
            test_client.portal.call(scenario)

    assert calls[0].status == 200, calls[0].text
    assert calls[1].status == 429, calls[1].text
    assert calls[1].headers.get("retry-after") == "1"
    assert "Too many concurrent requests for this key (limit 1)" in calls[1].text
    if endpoint == "/v1/messages":
        assert '"rate_limit_error"' in calls[1].text
    assert calls[2].status == 200, calls[2].text
    assert transport.send.await_count == 2
    assert platform_runtime.ledger.balance(member).used == 2.0
    assert len(_rows(platform_runtime, "SELECT id FROM usage")) == 2
    assert platform_runtime.limiter.in_flight(member.id) == 0


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_cancelled_stream_debits_metered_credits_and_releases_slot(
    test_client,
    platform_runtime,
    run_sync,
    two_account_pool,
    kiro_upstream,
    mock_kiro_transport,
    asgi_call,
    tmp_path: Path,
    endpoint: str,
    body: Dict[str, Any],
) -> None:
    """What it does: Kiro meters 2.0 credits, then stalls; the client leaves.

    Purpose: Review Focus 1: credits metered before the cut are still charged,
    the request is recorded as client_disconnected and the slot is released.
    A stream keeps its 200; a non-streaming request is cancelled with 499.
    """
    member, key = _member_key(platform_runtime, run_sync)
    upstream = kiro_upstream([b'{"content":"Hello"}', b'{"usage":2.0}'], stall_after=2)
    call = asgi_call(endpoint, body, key)
    app = test_client.app
    streaming = body["stream"]

    async def scenario() -> None:
        app_task = asyncio.ensure_future(app(call.scope, call.receive, call.send))
        if streaming:
            await asyncio.wait_for(call.body_received.wait(), TEST_TIMEOUT_SECONDS)
        await asyncio.wait_for(upstream.stalled.wait(), TEST_TIMEOUT_SECONDS)
        call.disconnect.set()
        await asyncio.wait_for(app_task, TEST_TIMEOUT_SECONDS)

    with two_account_pool(test_client.app, tmp_path):
        with mock_kiro_transport(upstream):
            test_client.portal.call(scenario)

    expected_status = 200 if streaming else 499
    assert call.status == expected_status
    upstream.response.aclose.assert_awaited()
    assert platform_runtime.ledger.balance(member).used == 2.0
    assert _rows(platform_runtime, "SELECT used_credits FROM ledger") == [(2.0,)]
    assert _rows(platform_runtime, "SELECT status, outcome, credits FROM usage") == [
        (expected_status, "client_disconnected", 2.0)
    ]
    assert platform_runtime.limiter.in_flight(member.id) == 0


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_platform_off_has_no_admission(
    test_client,
    platform_runtime,
    two_account_pool,
    kiro_upstream,
    mock_kiro_transport,
    valid_proxy_api_key: str,
    monkeypatch,
    tmp_path: Path,
    endpoint: str,
    body: Dict[str, Any],
) -> None:
    """What it does: the shared PROXY_API_KEY request with PLATFORM_ENABLED off.

    Purpose: platform off leaves the request path unchanged: 200, nothing
    admitted, no platform table written.
    """
    monkeypatch.setattr(kiro.config, "PLATFORM_ENABLED", False)
    upstream = kiro_upstream([b'{"content":"Hello"}', b'{"usage":1.5}'])

    with two_account_pool(test_client.app, tmp_path) as (manager, account_ids):
        with mock_kiro_transport(upstream):
            response = test_client.post(endpoint, headers=_headers(valid_proxy_api_key), json=body)
        assert manager._accounts[account_ids[0]].metered_credits == 1.5

    assert response.status_code == 200, response.text
    for table in ("usage", "ledger", "account_usage"):
        assert _rows(platform_runtime, f"SELECT * FROM {table}") == []
    for member in platform_runtime.members.list_members():
        assert platform_runtime.limiter.in_flight(member.id) == 0


def test_non_generation_endpoints_skip_admission(
    test_client, platform_runtime, run_sync
) -> None:
    """What it does: a member at no remaining allowance calls /v1/models and count_tokens.

    Purpose: admission runs only for generation requests, so listing models or
    counting tokens is never rejected, never takes a slot and writes no usage.
    """
    member, key = _member_key(platform_runtime, run_sync, allowance=0.0, concurrency=1)
    assert platform_runtime.ledger.is_exhausted(member)

    models = test_client.get("/v1/models", headers=_headers(key))
    tokens = test_client.post(
        "/v1/messages/count_tokens",
        headers=_headers(key),
        json={"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "Hello"}]},
    )

    assert models.status_code == 200, models.text
    assert tokens.status_code == 200, tokens.text
    assert _rows(platform_runtime, "SELECT id FROM usage") == []
    assert platform_runtime.limiter.in_flight(member.id) == 0


_NATIVE_WEB_SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search", "max_uses": 8}


def _native_web_search_body(stream: bool) -> Dict[str, Any]:
    """
    Args:
        stream: Whether the client asks for streaming.

    Returns:
        An Anthropic Messages body that takes native web search (Path A).
    """
    return {
        "model": "claude-sonnet-4-5",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "Search for kiro gateway"}],
        "tools": [_NATIVE_WEB_SEARCH_TOOL],
        "stream": stream,
    }


@pytest.mark.parametrize("stream", [False, True], ids=["nonstreaming", "streaming"])
def test_native_web_search_exhausted_member_gets_member_429(
    test_client, platform_runtime, run_sync, stream: bool
) -> None:
    """What it does: a member with no allowance left sends a native web search request.

    Purpose: Ruling R11: Path A is admitted like every other generation
    request: the member 429 in the Anthropic envelope, before the account
    lookup and before any MCP call.
    """
    member, key = _member_key(platform_runtime, run_sync, allowance=10.0)
    platform_runtime.ledger.apply_debit(member.id, period_of(time.time()), 10.0)
    manager = test_client.app.state.account_manager
    handler = AsyncMock(return_value=JSONResponse({"ok": True}))

    with patch("kiro.routes_anthropic.handle_native_web_search", new=handler):
        with patch.object(
            manager, "get_first_account", wraps=manager.get_first_account
        ) as first_account:
            now = time.time()
            response = test_client.post(
                "/v1/messages", headers=_headers(key), json=_native_web_search_body(stream)
            )

    assert response.status_code == 429, response.text
    handler.assert_not_awaited()
    first_account.assert_not_called()
    payload = response.json()
    assert payload["error"]["type"] == "rate_limit_error"
    assert "Monthly credit allowance used up (10/10 credits)" in _message("/v1/messages", payload)
    assert abs(int(response.headers["Retry-After"]) - math.ceil(next_reset_at(now) - now)) <= 2
    assert _rows(platform_runtime, "SELECT id FROM usage") == []
    assert platform_runtime.limiter.in_flight(member.id) == 0


def test_native_web_search_concurrency_limit_returns_429(
    test_client, platform_runtime, run_sync
) -> None:
    """What it does: a native web search request while the member's only slot is held.

    Purpose: Path A shares the concurrency check: 429 with Retry-After 1.
    """
    member, key = _member_key(platform_runtime, run_sync, concurrency=1)
    assert platform_runtime.limiter.try_acquire(member.id, 1)
    handler = AsyncMock(return_value=JSONResponse({"ok": True}))
    try:
        with patch("kiro.routes_anthropic.handle_native_web_search", new=handler):
            response = test_client.post(
                "/v1/messages", headers=_headers(key), json=_native_web_search_body(False)
            )
    finally:
        platform_runtime.limiter.release(member.id)

    assert response.status_code == 429, response.text
    assert response.headers["Retry-After"] == "1"
    assert response.json()["error"]["type"] == "rate_limit_error"
    handler.assert_not_awaited()


@pytest.mark.parametrize("stream", [False, True], ids=["nonstreaming", "streaming"])
def test_native_web_search_member_request_is_recorded(
    test_client, platform_runtime, run_sync, stream: bool
) -> None:
    """What it does: an allowed member sends a native web search request.

    Purpose: Ruling R11: the request holds a slot and a ticket while the MCP
    call runs, writes one usage row when it ends and frees the slot.
    """
    member, key = _member_key(platform_runtime, run_sync)
    seen: List[Tuple[int, bool]] = []

    async def handle(*args: Any, **kwargs: Any) -> JSONResponse:
        ticket = current_ticket()
        seen.append((platform_runtime.limiter.in_flight(member.id), ticket is not None))
        return JSONResponse({"ok": True})

    handler = AsyncMock(side_effect=handle)
    with patch("kiro.routes_anthropic.handle_native_web_search", new=handler):
        response = test_client.post(
            "/v1/messages", headers=_headers(key), json=_native_web_search_body(stream)
        )

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}
    handler.assert_awaited_once()
    assert seen == [(1, True)]
    assert _rows(
        platform_runtime,
        "SELECT member_id, api, model, stream, status, outcome, credits FROM usage",
    ) == [(member.id, "messages", "claude-sonnet-4-5", int(stream), 200, "completed", 0.0)]
    assert platform_runtime.limiter.in_flight(member.id) == 0
