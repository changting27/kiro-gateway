# -*- coding: utf-8 -*-

"""Cross-surface integration tests for quota-aware account failover.

These tests run a real two-account ``AccountManager`` and the real shared
account-system executor and ``KiroHttpClient.request_with_retry`` loop, while
mocking only the HTTP transport and ``fetch_usage_limits``. They prove that a
quota error fails over to the next account, and that a fully quota-limited
pool returns 429 with ``Retry-After``, on OpenAI Chat, OpenAI Responses and
Anthropic Messages in client streaming and non-streaming modes.
"""

import json
import time
from contextlib import contextmanager
from pathlib import Path
from typing import AsyncIterator, Iterator, List, Tuple
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from kiro.account_manager import QUOTA_EXHAUSTED, QUOTA_HEALTHY
from kiro.config import ACCOUNT_QUOTA_RESET_GRACE
from kiro.http_client import KiroHttpClient
from kiro.usage_limits import UsageSnapshot


_CONTENT_CHUNKS = [
    b'{"content":"Recovered"}',
    b'{"usage":1.0}',
]

# Body Kiro returned in the 2026-10-30 manual probe of an exhausted account
_QUOTA_BODY = json.dumps(
    {
        "__type": "com.amazon.kiro.runtimeservice#ServiceQuotaExceededException",
        "message": "You have reached the limit for overages.",
        "reason": "OVERAGE_REQUEST_LIMIT_EXCEEDED",
    }
).encode("utf-8")

_RESET_IN_SECONDS = 7 * 86400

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


def _headers(api_key: str) -> dict[str, str]:
    """Build an authorization header for every compatible API surface.

    Args:
        api_key: Test gateway API key.

    Returns:
        Bearer authorization headers accepted by all gateway routes.
    """
    return {"Authorization": f"Bearer {api_key}"}


def _exhausted_snapshot() -> UsageSnapshot:
    """Build an exhausted usage snapshot that resets in seven days.

    The reset time is relative to the real clock so it stays inside the
    manager's 45-day reset horizon; a fixed timestamp would yield ``blocked``.

    Returns:
        UsageSnapshot with usage at the cap and a reset seven days from now.
    """
    now = time.time()
    return UsageSnapshot(
        current_usage=700.0,
        usage_limit=700.0,
        overage_cap=0.0,
        overage_enabled=False,
        next_reset_at=now + _RESET_IN_SECONDS,
        user_id_hash=None,
        fetched_at=now,
    )


@contextmanager
def _scripted_transport(
    statuses: List[int],
) -> Iterator[Tuple[AsyncMock, List[AsyncMock], AsyncMock, AsyncMock]]:
    """Mock the Kiro transport with one scripted response per send.

    A 400 answers with the real quota body; a 200 answers with a minimal
    healthy Kiro event stream. ``fetch_usage_limits`` returns an exhausted
    snapshot that resets in seven days.

    Args:
        statuses: HTTP status of each upstream response, in send order.

    Yields:
        Tuple of the fake transport client, the upstream responses, the
        patched ``asyncio.sleep`` and the patched ``fetch_usage_limits``.
    """
    responses: List[AsyncMock] = []
    for status in statuses:
        upstream = AsyncMock(spec=httpx.Response)
        upstream.status_code = status
        upstream.headers = {"content-type": "application/json"}
        upstream.aread = AsyncMock(return_value=_QUOTA_BODY if status != 200 else b"")

        async def iter_success_bytes() -> AsyncIterator[bytes]:
            """Yield a minimal successful Kiro event stream."""
            for chunk in _CONTENT_CHUNKS:
                yield chunk

        upstream.aiter_bytes = iter_success_bytes
        upstream.aclose = AsyncMock()
        responses.append(upstream)

    transport = AsyncMock(spec=httpx.AsyncClient)
    transport.is_closed = False
    transport.build_request = Mock(side_effect=lambda *args, **kwargs: Mock())
    transport.send = AsyncMock(side_effect=responses)

    with patch.object(
        KiroHttpClient,
        "_get_client",
        new=AsyncMock(return_value=transport),
    ):
        with patch("kiro.http_client.random.uniform", return_value=0.0):
            with patch(
                "kiro.http_client.asyncio.sleep", new_callable=AsyncMock
            ) as sleep:
                with patch(
                    "kiro.account_manager.fetch_usage_limits",
                    new=AsyncMock(side_effect=lambda _auth: _exhausted_snapshot()),
                ) as fetch:
                    yield transport, responses, sleep, fetch


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_quota_error_fails_over_on_every_surface(
    test_client,
    two_account_pool,
    valid_proxy_api_key: str,
    tmp_path: Path,
    endpoint: str,
    body: dict,
) -> None:
    """What it does: fails over from a quota-exhausted account to a healthy one.

    Purpose: Prove every API/mode pair uses the shared executor, which parks
    account A as exhausted after its quota 400 and serves the request from B.
    """
    with two_account_pool(test_client.app, tmp_path) as (manager, account_ids):
        account_a = manager._accounts[account_ids[0]]
        account_b = manager._accounts[account_ids[1]]
        with _scripted_transport([400, 200]) as (transport, responses, sleep, fetch):
            with test_client.stream(
                "POST", endpoint, headers=_headers(valid_proxy_api_key), json=body
            ) as response:
                assert response.status_code == 200
                response.read()

    assert response.status_code == 200, response.text
    assert transport.send.await_count == 2
    sleep.assert_not_awaited()
    responses[0].aread.assert_awaited()

    # A answered the quota error once, was queried, and is parked until reset.
    account_a.auth_manager.get_access_token.assert_awaited_once()
    fetch.assert_awaited_once_with(account_a.auth_manager)
    assert account_a.quota_state == QUOTA_EXHAUSTED
    expected_until = account_a.usage_snapshot.next_reset_at + ACCOUNT_QUOTA_RESET_GRACE
    assert account_a.quota_until == pytest.approx(expected_until)
    assert account_a.quota_until > time.time() + _RESET_IN_SECONDS - 60
    assert account_a.failures == 0
    assert account_a.stats.failed_requests == 1

    # B served the request and became the sticky account.
    account_b.auth_manager.get_access_token.assert_awaited_once()
    assert account_b.quota_state == QUOTA_HEALTHY
    assert account_b.stats.successful_requests == 1
    assert manager._current_account_index == 1


@pytest.mark.parametrize(("endpoint", "body"), _SURFACES, ids=_SURFACE_IDS)
def test_pool_exhausted_returns_429_on_every_surface(
    test_client,
    two_account_pool,
    valid_proxy_api_key: str,
    tmp_path: Path,
    endpoint: str,
    body: dict,
) -> None:
    """What it does: returns 429 with Retry-After when both accounts are exhausted.

    Purpose: Prove every API/mode pair reports a fully quota-limited pool as
    a rate limit with a recovery time instead of a generic 503 or a raw 400.
    """
    with two_account_pool(test_client.app, tmp_path) as (manager, account_ids):
        accounts = [manager._accounts[account_id] for account_id in account_ids]
        with _scripted_transport([400, 400]) as (transport, _responses, sleep, fetch):
            with test_client.stream(
                "POST", endpoint, headers=_headers(valid_proxy_api_key), json=body
            ) as response:
                assert response.status_code == 429
                response.read()

    assert response.status_code == 429, response.text

    # Quota errors are not retried: exactly one send per account.
    assert transport.send.await_count == 2
    sleep.assert_not_awaited()
    for account in accounts:
        account.auth_manager.get_access_token.assert_awaited_once()
        assert account.quota_state == QUOTA_EXHAUSTED
    assert fetch.await_count == 2

    retry_after = response.headers.get("Retry-After")
    assert retry_after is not None
    assert retry_after.isdigit()
    assert _RESET_IN_SECONDS - 60 <= int(retry_after) <= (
        _RESET_IN_SECONDS + ACCOUNT_QUOTA_RESET_GRACE + 60
    )

    payload = response.json()
    if endpoint == "/v1/messages":
        assert payload["type"] == "error"
        assert payload["error"]["type"] == "api_error"
        message = payload["error"]["message"]
    else:
        assert set(payload) == {"detail"}
        message = payload["detail"]
    assert isinstance(message, str)
    assert "Earliest recovery" in message
