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
  goes through the same admission and settle;
- with the account registry attached, the per-account rules (pause, share
  cap, overage disallowed, re-authorization needed) decide which pool account
  serves a request, an empty or fully ineligible pool answers 503, and settle
  writes per-account usage;
- a pool whose accounts are all quota-limited or failed answers the
  pool-exhausted 429 and the member is not charged.
"""

import asyncio
import functools
import math
import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Coroutine, Dict, List, Optional, Tuple, Type
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.responses import JSONResponse

import kiro.config
from kiro.platform.accounts import AccountRecord
from kiro.platform.periods import next_reset_at, period_of
from kiro.platform.ticket import current_ticket
from kiro.usage_limits import UsageSnapshot

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

    from kiro.account_manager import AccountManager
    from kiro.platform.members import Member
    from kiro.platform.runtime import PlatformRuntime

# The run_sync fixture: runs a coroutine to completion and returns its result
RunSync = Callable[[Coroutine[Any, Any, Any]], Any]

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
    runtime: "PlatformRuntime",
    run_sync: RunSync,
    *,
    allowance: Optional[float] = 10.0,
    concurrency: int = 3,
) -> Tuple["Member", str]:
    """
    Create a member named Alice and issue its key.

    Args:
        runtime: The active runtime.
        run_sync: The run_sync fixture.
        allowance: Monthly allowance, or None for unlimited.
        concurrency: Concurrency limit.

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
    platform_rows,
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
        """Send the request once against the scripted upstream."""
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
    assert platform_rows("SELECT member_id, used_credits FROM ledger") == [
        (member.id, 1.5)
    ]
    assert platform_rows(
        "SELECT member_id, account_id, api, model, stream, status, outcome, credits FROM usage",
    ) == [
        (member.id, None, _API_LABELS[endpoint], "claude-sonnet-4-5", int(body["stream"]),
         200, "completed", 1.5)
    ]
    request_ids = platform_rows("SELECT request_id FROM usage")
    assert request_ids[0][0] == response.headers["x-kiro-gateway-request-id"]
    assert platform_rows("SELECT last_used_at FROM member_keys WHERE revoked_at IS NULL "
                         f"AND member_id = {member.id}")[0][0] is not None
    assert platform_runtime.limiter.in_flight(member.id) == 0


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_exhausted_member_gets_member_429(
    test_client,
    platform_runtime,
    platform_rows,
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
    assert platform_rows("SELECT id FROM usage") == []
    assert platform_runtime.limiter.in_flight(member.id) == 0


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_concurrency_limit_returns_429(
    test_client,
    platform_runtime,
    platform_rows,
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
        """Hold the only slot, get the 429, free the slot, then succeed."""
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
    assert len(platform_rows("SELECT id FROM usage")) == 2
    assert platform_runtime.limiter.in_flight(member.id) == 0


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_cancelled_stream_debits_metered_credits_and_releases_slot(
    test_client,
    platform_runtime,
    platform_rows,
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
        """Wait for the metered stall, then disconnect the client."""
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
    assert platform_rows("SELECT used_credits FROM ledger") == [(2.0,)]
    assert platform_rows("SELECT status, outcome, credits FROM usage") == [
        (expected_status, "client_disconnected", 2.0)
    ]
    assert platform_runtime.limiter.in_flight(member.id) == 0


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_platform_off_has_no_admission(
    test_client,
    platform_runtime,
    platform_rows,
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
        assert platform_rows(f"SELECT * FROM {table}") == []
    for member in platform_runtime.members.list_members():
        assert platform_runtime.limiter.in_flight(member.id) == 0


def test_non_generation_endpoints_skip_admission(
    test_client, platform_runtime, platform_rows, run_sync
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
    assert platform_rows("SELECT id FROM usage") == []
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
    test_client, platform_runtime, platform_rows, run_sync, stream: bool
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
            manager, "get_first_eligible_account", wraps=manager.get_first_eligible_account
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
    assert platform_rows("SELECT id FROM usage") == []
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
        platform_runtime.limiter.release(member.id, member.name)

    assert response.status_code == 429, response.text
    assert response.headers["Retry-After"] == "1"
    assert response.json()["error"]["type"] == "rate_limit_error"
    handler.assert_not_awaited()


@pytest.mark.parametrize("stream", [False, True], ids=["nonstreaming", "streaming"])
def test_native_web_search_member_request_is_recorded(
    test_client, platform_runtime, platform_rows, run_sync, stream: bool
) -> None:
    """What it does: an allowed member sends a native web search request.

    Purpose: Ruling R11: the request holds a slot and a ticket while the MCP
    call runs, writes one usage row when it ends and frees the slot.
    """
    member, key = _member_key(platform_runtime, run_sync)
    seen: List[Tuple[int, bool]] = []

    async def handle(*args: Any, **kwargs: Any) -> JSONResponse:
        """Record the slot count and ticket the MCP call runs with."""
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
    assert platform_rows(
        "SELECT member_id, api, model, stream, status, outcome, credits FROM usage",
    ) == [(member.id, "messages", "claude-sonnet-4-5", int(stream), 200, "completed", 0.0)]
    assert platform_runtime.limiter.in_flight(member.id) == 0


def test_native_web_search_stream_holds_the_slot_until_the_body_ends(
    test_client, platform_runtime, platform_rows, run_sync, asgi_call
) -> None:
    """What it does: a native web search stream whose patched handler returns a real
    streamed body (an SSE StreamingResponse) that pauses after its first event.

    Purpose: Path A's member slot stays held, and nothing is settled, while the
    body is still streaming; the slot is freed and one usage row written only
    once the last chunk was sent, so a long search stream counts against the
    member's concurrency for its whole length.
    """
    from fastapi.responses import StreamingResponse

    member, key = _member_key(platform_runtime, run_sync, concurrency=1)
    first_event = b'event: message_start\ndata: {"type": "message_start"}\n\n'
    last_event = b'event: message_stop\ndata: {"type": "message_stop"}\n\n'
    finish_body = asyncio.Event()

    async def body() -> Any:
        """Send the first event, wait for the test, then send the last one."""
        yield first_event
        await finish_body.wait()
        yield last_event

    async def handle(*args: Any, **kwargs: Any) -> StreamingResponse:
        """Answer like handle_native_web_search does for a streaming request."""
        return StreamingResponse(body(), media_type="text/event-stream")

    call = asgi_call("/v1/messages", _native_web_search_body(True), key)
    app = test_client.app
    mid_stream: Dict[str, Any] = {}

    async def scenario() -> None:
        """Read the slot and usage rows mid-body, then let the body end."""
        app_task = asyncio.ensure_future(app(call.scope, call.receive, call.send))
        await asyncio.wait_for(call.body_received.wait(), TEST_TIMEOUT_SECONDS)
        mid_stream["in_flight"] = platform_runtime.limiter.in_flight(member.id)
        mid_stream["usage"] = platform_rows("SELECT id FROM usage")
        finish_body.set()
        await asyncio.wait_for(app_task, TEST_TIMEOUT_SECONDS)

    handler = AsyncMock(side_effect=handle)
    with patch("kiro.routes_anthropic.handle_native_web_search", new=handler):
        test_client.portal.call(scenario)

    assert call.status == 200, call.text
    assert call.text == (first_event + last_event).decode("utf-8")
    handler.assert_awaited_once()
    assert mid_stream["in_flight"] == 1
    assert mid_stream["usage"] == []
    assert platform_rows(
        "SELECT member_id, api, model, stream, status, outcome, credits FROM usage",
    ) == [(member.id, "messages", "claude-sonnet-4-5", 1, 200, "completed", 0.0)]
    assert platform_runtime.limiter.in_flight(member.id) == 0


# =============================================================================
# Account registry and the pool selection policy (Task 5)
# =============================================================================


def _attach(
    test_client: "TestClient", runtime: "PlatformRuntime", manager: "AccountManager"
) -> List[AccountRecord]:
    """
    Attach the registry on the app's event loop, as the lifespan does.

    Args:
        test_client: The running TestClient.
        runtime: The active runtime.
        manager: The two-account pool.

    Returns:
        The imported records in pool order (A, B).
    """
    test_client.portal.call(runtime.attach_pool, manager)
    records = runtime.registry.list_records()
    assert [r.pool_id for r in records] == list(manager._accounts)
    return records


def _call(
    test_client: "TestClient",
    method: Callable[..., Coroutine[Any, Any, Any]],
    *args: Any,
    **kwargs: Any,
) -> Any:
    """
    Run a registry coroutine method on the app's event loop.

    Args:
        test_client: The running TestClient.
        method: The coroutine function to run.
        *args: Its positional arguments.
        **kwargs: Its keyword arguments.

    Returns:
        What the coroutine returned.
    """
    return test_client.portal.call(functools.partial(method, *args, **kwargs))


def _usage_snapshot(overage_enabled: bool) -> UsageSnapshot:
    """
    Args:
        overage_enabled: Kiro-side overage flag.

    Returns:
        A usage snapshot with headroom and the given overage flag.
    """
    return UsageSnapshot(
        current_usage=10.0, usage_limit=1000.0, overage_cap=500.0,
        overage_enabled=overage_enabled, next_reset_at=time.time() + 10 * 86400,
        user_id_hash=None, fetched_at=time.time(),
    )


def _served_by(manager: "AccountManager", account_ids: List[str]) -> List[int]:
    """
    Args:
        manager: The pool.
        account_ids: Account ids in pool order.

    Returns:
        Successful request counts of the accounts, in that order.
    """
    return [manager._accounts[a].stats.successful_requests for a in account_ids]


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_paused_account_is_skipped(
    test_client, platform_runtime, run_sync, two_account_pool, kiro_upstream,
    mock_kiro_transport, tmp_path: Path, endpoint: str, body: Dict[str, Any],
) -> None:
    """What it does: account A (first in order) is paused.

    Purpose: the selection policy skips it: one upstream send, served by B.
    """
    _, key = _member_key(platform_runtime, run_sync)
    with two_account_pool(test_client.app, tmp_path) as (manager, account_ids):
        a, _ = _attach(test_client, platform_runtime, manager)
        _call(test_client, platform_runtime.registry.set_paused, a.id, True, actor="admin")
        with mock_kiro_transport(kiro_upstream([b'{"content":"Hello"}'])) as transport:
            response = test_client.post(endpoint, headers=_headers(key), json=body)

        assert response.status_code == 200, response.text
        assert transport.send.await_count == 1
        assert _served_by(manager, account_ids) == [0, 1]


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_overage_disallowed_with_kiro_overage_on_uses_other_account(
    test_client, platform_runtime, run_sync, two_account_pool, kiro_upstream,
    mock_kiro_transport, tmp_path: Path, endpoint: str, body: Dict[str, Any],
) -> None:
    """What it does: the admin disallows overage on A; Kiro says A's overage is on.

    Purpose: the hard guarantee: A is not used at all; B serves the request.
    """
    _, key = _member_key(platform_runtime, run_sync)
    fetch = AsyncMock(return_value=_usage_snapshot(overage_enabled=True))
    with two_account_pool(test_client.app, tmp_path) as (manager, account_ids):
        a, _ = _attach(test_client, platform_runtime, manager)
        with patch("kiro.account_manager.fetch_usage_limits", fetch):
            _call(test_client, platform_runtime.registry.set_overage_allowed, a.id, False,
                  actor="admin")
        with mock_kiro_transport(kiro_upstream([b'{"content":"Hello"}'])) as transport:
            response = test_client.post(endpoint, headers=_headers(key), json=body)

        assert response.status_code == 200, response.text
        assert fetch.await_count == 1
        assert manager._accounts[account_ids[0]].usage_snapshot.overage_enabled is True
        assert transport.send.await_count == 1
        assert _served_by(manager, account_ids) == [0, 1]


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_share_cap_reached_skips_account_for_non_owner(
    test_client, platform_runtime, run_sync, two_account_pool, kiro_upstream,
    mock_kiro_transport, tmp_path: Path, endpoint: str, body: Dict[str, Any],
) -> None:
    """What it does: A's share cap of 10 credits is used up this month by other members.

    Purpose: a non-owner's request skips A and is served by B.
    """
    member, key = _member_key(platform_runtime, run_sync)
    with two_account_pool(test_client.app, tmp_path) as (manager, account_ids):
        a, _ = _attach(test_client, platform_runtime, manager)
        _call(test_client, platform_runtime.registry.set_share_cap, a.id, 10.0, actor="admin")
        platform_runtime.registry.apply_usage(a.pool_id, period_of(time.time()), member.id, 10.0)
        with mock_kiro_transport(kiro_upstream([b'{"content":"Hello"}'])) as transport:
            response = test_client.post(endpoint, headers=_headers(key), json=body)

        assert response.status_code == 200, response.text
        assert transport.send.await_count == 1
        assert _served_by(manager, account_ids) == [0, 1]


def test_share_cap_does_not_limit_owner(
    test_client, platform_runtime, run_sync, two_account_pool, kiro_upstream,
    mock_kiro_transport, tmp_path: Path,
) -> None:
    """What it does: A's share cap is used up, and A's owner sends a request.

    Purpose: the cap only limits other members; the owner is served by A.
    """
    endpoint, body = _SURFACES[0]
    owner, key = _member_key(platform_runtime, run_sync)
    other = run_sync(platform_runtime.members.create_member(
        "Bob", allowance_credits=None, concurrency=3, actor="admin"
    ))
    with two_account_pool(test_client.app, tmp_path) as (manager, account_ids):
        a, _ = _attach(test_client, platform_runtime, manager)
        conn = sqlite3.connect(str(platform_runtime.store.db_path))
        conn.execute("UPDATE accounts SET owner_member_id = ?, share_cap_credits = 10 WHERE id = ?",
                     (owner.id, a.id))
        conn.commit()
        conn.close()
        _attach(test_client, platform_runtime, manager)  # reload the registry from the store
        platform_runtime.registry.apply_usage(a.pool_id, period_of(time.time()), other.id, 10.0)
        with mock_kiro_transport(kiro_upstream([b'{"content":"Hello"}'])) as transport:
            response = test_client.post(endpoint, headers=_headers(key), json=body)

        assert response.status_code == 200, response.text
        assert transport.send.await_count == 1
        assert _served_by(manager, account_ids) == [1, 0]


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_all_accounts_ineligible_returns_503(
    test_client, platform_runtime, platform_rows, run_sync, two_account_pool, mock_kiro_transport,
    tmp_path: Path, endpoint: str, body: Dict[str, Any],
) -> None:
    """What it does: both pool accounts are paused.

    Purpose: 503 in the surface's envelope and nothing is sent to Kiro; it is
    not the quota 429, and the member's slot is released.
    """
    member, key = _member_key(platform_runtime, run_sync)
    with two_account_pool(test_client.app, tmp_path) as (manager, _):
        for record in _attach(test_client, platform_runtime, manager):
            _call(test_client, platform_runtime.registry.set_paused, record.id, True, actor="admin")
        with mock_kiro_transport() as transport:
            response = test_client.post(endpoint, headers=_headers(key), json=body)

    assert response.status_code == 503, response.text
    assert transport.send.await_count == 0
    assert "No available accounts for this model." in _message(endpoint, response.json())
    assert platform_rows("SELECT status, credits FROM usage") == [(503, 0.0)]
    assert platform_runtime.limiter.in_flight(member.id) == 0


@pytest.mark.parametrize(
    ("endpoint", "body"),
    [_SURFACES[0], _SURFACES[3], _SURFACES[4]],
    ids=["openai-chat-nonstreaming", "openai-responses-streaming", "anthropic-messages-nonstreaming"],
)
def test_empty_pool_returns_503_with_admin_hint(
    test_client, platform_runtime, run_sync, two_account_pool, mock_kiro_transport,
    tmp_path: Path, endpoint: str, body: Dict[str, Any],
) -> None:
    """What it does: the admin removed every account (the platform allows an empty pool).

    Purpose: 503 in the surface's envelope naming the Accounts page; nothing sent.
    """
    _, key = _member_key(platform_runtime, run_sync)
    with two_account_pool(test_client.app, tmp_path) as (manager, _):
        for record in _attach(test_client, platform_runtime, manager):
            _call(test_client, platform_runtime.registry.remove, record.id, actor="admin")
        assert manager._accounts == {}
        with mock_kiro_transport() as transport:
            response = test_client.post(endpoint, headers=_headers(key), json=body)

    assert response.status_code == 503, response.text
    assert transport.send.await_count == 0
    assert _message(endpoint, response.json()) == (
        "No Kiro accounts are in the pool. An admin can add one on the Accounts page."
    )


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_settle_writes_account_usage(
    test_client, platform_runtime, platform_rows, run_sync, two_account_pool, kiro_upstream,
    mock_kiro_transport, tmp_path: Path, endpoint: str, body: Dict[str, Any],
) -> None:
    """What it does: B serves a request whose upstream meters 1.5 credits.

    Purpose: one account_usage row for B's registry row, the usage row names B,
    and the registry's in-memory per-account usage is updated after the commit.
    """
    member, key = _member_key(platform_runtime, run_sync)
    with two_account_pool(test_client.app, tmp_path) as (manager, _):
        a, b = _attach(test_client, platform_runtime, manager)
        _call(test_client, platform_runtime.registry.set_paused, a.id, True, actor="admin")
        upstream = kiro_upstream([b'{"content":"Hello"}', b'{"usage":1.5}'])
        with mock_kiro_transport(upstream):
            response = test_client.post(endpoint, headers=_headers(key), json=body)

    assert response.status_code == 200, response.text
    period = period_of(time.time())
    assert platform_rows("SELECT account_id, period, member_id, credits FROM account_usage") == [
        (b.id, period, member.id, 1.5)
    ]
    assert platform_rows("SELECT account_id, credits FROM usage") == [(b.id, 1.5)]
    assert platform_runtime.registry.shared_credits(b.pool_id, period) == 1.5
    assert platform_runtime.registry.shared_credits(a.pool_id, period) == 0.0


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_invalid_grant_marks_account_and_fails_over(
    test_client, platform_runtime, run_sync, two_account_pool, kiro_upstream,
    mock_kiro_transport, tmp_path: Path, endpoint: str, body: Dict[str, Any],
) -> None:
    """What it does: A's token refresh is rejected with invalid_grant mid-request.

    Purpose: the request fails over to B, A is flagged "re-authorization
    needed", and the next request does not try A at all.
    """
    _, key = _member_key(platform_runtime, run_sync)
    rejected = httpx.HTTPStatusError(
        "refresh rejected",
        request=httpx.Request("POST", "https://oidc.us-east-1.amazonaws.com/token"),
        response=httpx.Response(400, json={"error": "invalid_grant"}),
    )

    async def drain() -> None:
        """Wait until the auth-failure listener's tasks finished."""
        while platform_runtime.pending_auth_tasks():
            await asyncio.sleep(0)

    with two_account_pool(test_client.app, tmp_path) as (manager, account_ids):
        a, _ = _attach(test_client, platform_runtime, manager)
        account_a = manager._accounts[account_ids[0]]
        account_a.auth_manager.get_access_token = AsyncMock(side_effect=rejected)
        upstreams = [kiro_upstream([b'{"content":"Hello"}']) for _ in range(2)]
        with mock_kiro_transport(*upstreams) as transport:
            first = test_client.post(endpoint, headers=_headers(key), json=body)
            test_client.portal.call(asyncio.wait_for, drain(), TEST_TIMEOUT_SECONDS)
            second = test_client.post(endpoint, headers=_headers(key), json=body)

        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert platform_runtime.registry.get(a.id).reauth_needed is True
        assert account_a.auth_manager.get_access_token.await_count == 1
        assert transport.send.await_count == 2
        assert _served_by(manager, account_ids) == [0, 2]


@pytest.mark.parametrize("stream", [False, True], ids=["nonstreaming", "streaming"])
def test_native_web_search_skips_paused_first_account(
    test_client, platform_runtime, run_sync, two_account_pool, tmp_path: Path, stream: bool
) -> None:
    """What it does: Ruling R12: native web search (Path A) while A is paused.

    Purpose: Path A picks the first account the selection policy accepts (B);
    with every account paused it keeps its 503 body.
    """
    _, key = _member_key(platform_runtime, run_sync)
    handler = AsyncMock(return_value=JSONResponse({"ok": True}))
    with two_account_pool(test_client.app, tmp_path) as (manager, account_ids):
        a, b = _attach(test_client, platform_runtime, manager)
        _call(test_client, platform_runtime.registry.set_paused, a.id, True, actor="admin")
        with patch("kiro.routes_anthropic.handle_native_web_search", new=handler):
            served = test_client.post(
                "/v1/messages", headers=_headers(key), json=_native_web_search_body(stream)
            )
            _call(test_client, platform_runtime.registry.set_paused, b.id, True, actor="admin")
            none_left = test_client.post(
                "/v1/messages", headers=_headers(key), json=_native_web_search_body(stream)
            )

        assert served.status_code == 200, served.text
        handler.assert_awaited_once()
        assert handler.await_args.args[2] is manager._accounts[account_ids[1]].auth_manager
        assert none_left.status_code == 503, none_left.text
        assert none_left.json() == {
            "type": "error",
            "error": {"type": "api_error", "message": "No initialized accounts available"},
        }


def test_failed_usage_poll_keeps_overage_restricted_account_out(
    test_client, platform_runtime, run_sync, two_account_pool, kiro_upstream,
    mock_kiro_transport, tmp_path: Path,
) -> None:
    """What it does: Ruling R19: overage disallowed on A, a fresh "off" snapshot, then a
    usage poll whose queries fail.

    Purpose: the old "off" snapshot no longer keeps A in: B serves the request.
    A's snapshot is kept for scheduling, and B (overage allowed) is unaffected.
    """
    from kiro.usage_limits import UsageLimitsError

    endpoint, body = _SURFACES[0]
    _, key = _member_key(platform_runtime, run_sync)
    with two_account_pool(test_client.app, tmp_path) as (manager, account_ids):
        a, _ = _attach(test_client, platform_runtime, manager)
        account_a = manager._accounts[account_ids[0]]
        with patch("kiro.account_manager.fetch_usage_limits",
                   AsyncMock(return_value=_usage_snapshot(overage_enabled=False))):
            _call(test_client, platform_runtime.registry.set_overage_allowed, a.id, False,
                  actor="admin")
        assert platform_runtime.registry.is_eligible(account_a) is True
        failing = AsyncMock(side_effect=UsageLimitsError("HTTP 503"))
        with patch("kiro.account_manager.fetch_usage_limits", failing), \
                patch("kiro.account_manager._usage_poll_account_pause", return_value=0.0):
            test_client.portal.call(manager._poll_usage_once, set())
        with mock_kiro_transport(kiro_upstream([b'{"content":"Hello"}'])) as transport:
            response = test_client.post(endpoint, headers=_headers(key), json=body)

        assert response.status_code == 200, response.text
        assert failing.await_count == 2
        assert account_a.usage_snapshot is not None and account_a.usage_query_failed is True
        assert platform_runtime.registry.status(platform_runtime.registry.get(a.id)) == "overage_unknown"
        assert transport.send.await_count == 1
        assert _served_by(manager, account_ids) == [0, 1]


# Kiro's quota error body (as in test_quota_failover_flow.py)
_QUOTA_BODY = (
    b'{"__type":"com.amazon.kiro.runtimeservice#ServiceQuotaExceededException",'
    b'"message":"You have reached the limit for overages.",'
    b'"reason":"OVERAGE_REQUEST_LIMIT_EXCEEDED"}'
)
_QUOTA_RESET_IN_SECONDS = 7 * 86400


def _quota_upstream(kiro_upstream: Type[Any]) -> Any:
    """
    Args:
        kiro_upstream: The kiro_upstream fixture (the scripted response class).

    Returns:
        A scripted Kiro answer with the quota 400.
    """
    upstream = kiro_upstream([])
    upstream.response.status_code = 400
    upstream.response.headers = {"content-type": "application/json"}
    upstream.response.aread = AsyncMock(return_value=_QUOTA_BODY)
    return upstream


def _exhausted_snapshot() -> UsageSnapshot:
    """A usage snapshot at the cap that resets in seven days (inside the 45-day horizon)."""
    now = time.time()
    return UsageSnapshot(
        current_usage=700.0, usage_limit=700.0, overage_cap=0.0, overage_enabled=False,
        next_reset_at=now + _QUOTA_RESET_IN_SECONDS, user_id_hash=None, fetched_at=now,
    )


@pytest.mark.parametrize("cause", ["all-quota", "quota-and-failed"])
@pytest.mark.parametrize(
    ("endpoint", "body"),
    [_SURFACES[0], _SURFACES[3], _SURFACES[5]],
    ids=["openai-chat-nonstreaming", "openai-responses-streaming", "anthropic-messages-streaming"],
)
def test_pool_exhausted_429_does_not_charge_the_member(
    test_client, platform_runtime, platform_rows, run_sync, two_account_pool, kiro_upstream,
    mock_kiro_transport, tmp_path: Path, endpoint: str, body: Dict[str, Any], cause: str,
) -> None:
    """What it does: a member with 2 credits already used this month sends a request
    while every account is quota-limited (both answer the quota 400), or while A is
    quota-limited and B is out after failures (circuit breaker open).

    Purpose: end to end with the registry attached, the member gets the pool-exhausted
    429 (Retry-After, "Earliest recovery") in the surface's envelope, not a member 429;
    the member is not charged (ledger unchanged in memory and in platform.db), one usage
    row records status 429 with 0 credits, and the slot is released.
    """
    member, key = _member_key(platform_runtime, run_sync, allowance=10.0)
    period = period_of(time.time())
    run_sync(platform_runtime.store.run(
        lambda conn: conn.execute(
            "INSERT INTO ledger (member_id, period, used_credits) VALUES (?, ?, 2.0)",
            (member.id, period),
        )
    ))
    platform_runtime.ledger.apply_debit(member.id, period, 2.0)
    fetch = AsyncMock(side_effect=lambda _auth: _exhausted_snapshot())
    with two_account_pool(test_client.app, tmp_path) as (manager, account_ids):
        _attach(test_client, platform_runtime, manager)
        account_b = manager._accounts[account_ids[1]]
        upstreams = [_quota_upstream(kiro_upstream)]
        if cause == "all-quota":
            upstreams.append(_quota_upstream(kiro_upstream))
        else:
            account_b.failures = 3
            account_b.last_failure_time = time.time()
        with mock_kiro_transport(*upstreams) as transport, \
                patch("kiro.account_manager.fetch_usage_limits", fetch), \
                patch("kiro.account_manager.random.random", return_value=1.0):
            response = test_client.post(endpoint, headers=_headers(key), json=body)

        assert response.status_code == 429, response.text
        assert transport.send.await_count == len(upstreams)
        assert account_b.auth_manager.get_access_token.await_count == (
            1 if cause == "all-quota" else 0
        )

    retry_after = response.headers.get("Retry-After")
    assert retry_after is not None and retry_after.isdigit()
    assert int(retry_after) >= _QUOTA_RESET_IN_SECONDS - 60
    message = _message(endpoint, response.json())
    assert "Earliest recovery" in message
    assert "Monthly credit allowance" not in message
    assert "Too many concurrent requests" not in message
    assert platform_runtime.ledger.balance(member).used == 2.0
    assert platform_rows("SELECT member_id, period, used_credits FROM ledger") == [
        (member.id, period, 2.0)
    ]
    assert platform_rows("SELECT member_id, status, credits FROM usage") == [
        (member.id, 429, 0.0)
    ]
    assert platform_rows("SELECT credits FROM account_usage") == []
    assert platform_runtime.limiter.in_flight(member.id) == 0
