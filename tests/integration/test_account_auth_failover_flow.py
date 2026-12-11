# -*- coding: utf-8 -*-

"""Cross-surface integration tests for accounts whose credentials fail.

A revoked refresh token makes ``get_access_token()`` fail before any upstream
request is sent. The gateway used to surface that as HTTP 500 without trying
another account. These tests run a real two-account ``AccountManager``, the
real shared executor and ``KiroHttpClient.request_with_retry``, mocking only
the auth managers and the HTTP transport, on OpenAI Chat, OpenAI Responses and
Anthropic Messages in streaming and non-streaming modes.
"""

import asyncio
import json
import time
from contextlib import contextmanager
from pathlib import Path
from typing import AsyncIterator, Iterator, List, Tuple
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from kiro.account_errors import ACCOUNT_AUTH_FAILURE_REASON
from kiro.account_manager import AccountManager
from kiro.http_client import KiroHttpClient

_SURFACES = [
    ("/v1/chat/completions", {"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "Hello"}]}),
    ("/v1/responses", {"model": "claude-sonnet-4-5", "input": "Hello"}),
    (
        "/v1/messages",
        {"model": "claude-sonnet-4-5", "max_tokens": 16, "messages": [{"role": "user", "content": "Hello"}]},
    ),
]
_CASES = [(path, {**body, "stream": stream}) for path, body in _SURFACES for stream in (False, True)]
_CASE_IDS = [
    f"{name}-{'streaming' if stream else 'nonstreaming'}"
    for name in ("openai-chat", "openai-responses", "anthropic-messages")
    for stream in (False, True)
]

# Message auth.py raises when a SQLite account's refresh token is rejected.
_REVOKED = ValueError(
    "Token expired and refresh failed. Please run 'kiro-cli login' to refresh your credentials."
)


def _headers(api_key: str) -> dict:
    """Authorization header accepted by every surface."""
    return {"Authorization": f"Bearer {api_key}"}


def _auth_manager(name: str, token_error: Exception = None) -> Mock:
    """Auth manager double; ``token_error`` makes get_access_token fail."""
    auth_manager = Mock()
    auth_manager.profile_arn = f"arn:aws:codewhisperer:us-east-1:123456789:profile/{name}"
    auth_manager.api_host = "https://q.us-east-1.amazonaws.com"
    auth_manager.fingerprint = f"fingerprint-{name}"
    if token_error is None:
        auth_manager.get_access_token = AsyncMock(return_value=f"token-{name}")
    else:
        auth_manager.get_access_token = AsyncMock(side_effect=token_error)
    auth_manager.force_refresh = AsyncMock()
    return auth_manager


@contextmanager
def _pool(app, tmp_path: Path, errors: List[Exception]) -> Iterator[Tuple[AccountManager, List[str]]]:
    """Install a real AccountManager with one account per entry of ``errors``."""
    creds_file = tmp_path / "credentials.json"
    creds_file.write_text(
        json.dumps([{"type": "refresh_token", "refresh_token": f"auth-test-{i}"} for i in range(len(errors))])
    )
    manager = AccountManager(credentials_file=str(creds_file), state_file=str(tmp_path / "state.json"))
    previous_manager = app.state.account_manager
    previous_account_system = app.state.account_system
    template = next(iter(previous_manager._accounts.values()))
    try:
        asyncio.run(manager.load_credentials())
        account_ids = list(manager._accounts.keys())
        for index, (account_id, error) in enumerate(zip(account_ids, errors)):
            account = manager._accounts[account_id]
            account.auth_manager = _auth_manager(str(index), error)
            account.model_cache = template.model_cache
            account.model_resolver = template.model_resolver
            account.models_cached_at = time.time()
        app.state.account_manager = manager
        app.state.account_system = True
        yield manager, account_ids
    finally:
        app.state.account_manager = previous_manager
        app.state.account_system = previous_account_system


@contextmanager
def _healthy_transport() -> Iterator[AsyncMock]:
    """Mock the Kiro transport with healthy event streams."""

    def make_response(*_args, **_kwargs) -> AsyncMock:
        upstream = AsyncMock(spec=httpx.Response)
        upstream.status_code = 200
        upstream.headers = {}

        async def iter_bytes() -> AsyncIterator[bytes]:
            yield b'{"content":"Recovered"}'
            yield b'{"usage":1.0}'

        upstream.aiter_bytes = iter_bytes
        upstream.aclose = AsyncMock()
        return upstream

    transport = AsyncMock(spec=httpx.AsyncClient)
    transport.is_closed = False
    transport.build_request = Mock(side_effect=lambda *args, **kwargs: Mock())
    transport.send = AsyncMock(side_effect=make_response)
    with patch.object(KiroHttpClient, "_get_client", new=AsyncMock(return_value=transport)):
        yield transport


def _post(test_client, api_key: str, path: str, body: dict):
    """POST and read the whole (possibly streamed) response."""
    with test_client.stream("POST", path, headers=_headers(api_key), json=body) as response:
        response.read()
    return response


@pytest.mark.parametrize(("path", "body"), _CASES, ids=_CASE_IDS)
def test_revoked_credentials_fail_over_to_next_account(
    test_client, valid_proxy_api_key: str, tmp_path: Path, path: str, body: dict
) -> None:
    """What it does: an account that cannot get a token is skipped for the next one.

    Purpose: a revoked refresh token on the account balanced scheduling ranks
    first turned every new conversation into HTTP 500.
    """
    with _pool(test_client.app, tmp_path, [_REVOKED, None]) as (manager, ids):
        broken, healthy = (manager._accounts[i] for i in ids)
        with _healthy_transport() as transport:
            response = _post(test_client, valid_proxy_api_key, path, body)

    assert response.status_code == 200, response.text
    assert "Recovered" in response.text
    assert transport.send.await_count == 1
    broken.auth_manager.get_access_token.assert_awaited()
    assert broken.failures == 1
    assert broken.stats.failed_requests == 1
    assert healthy.stats.successful_requests == 1


@pytest.mark.parametrize(
    "error",
    [
        _REVOKED,
        httpx.HTTPStatusError(
            "rejected",
            request=httpx.Request("POST", "https://oidc.us-east-1.amazonaws.com/token"),
            response=httpx.Response(400, text='{"error":"invalid_grant","refresh_token":"secret-value"}'),
        ),
    ],
    ids=["sqlite-refresh-failed", "oidc-http-400"],
)
@pytest.mark.parametrize(("path", "body"), _CASES, ids=_CASE_IDS)
def test_all_accounts_failing_auth_returns_actionable_503(
    test_client, valid_proxy_api_key: str, tmp_path: Path, path: str, body: dict, error: Exception
) -> None:
    """What it does: when no account can authenticate, the client gets a 503 naming the cause.

    Purpose: replaces the misleading 'Internal Server Error'; the refresh
    response body (which may echo credentials) must never reach the client.
    """
    with _pool(test_client.app, tmp_path, [error, error]) as (manager, ids):
        with _healthy_transport() as transport:
            response = _post(test_client, valid_proxy_api_key, path, body)
        failures = [manager._accounts[i].failures for i in ids]

    assert response.status_code == 503, response.text
    assert "could not authenticate" in response.text
    assert "Internal Server Error" not in response.text
    assert "secret-value" not in response.text
    transport.send.assert_not_awaited()
    assert failures == [1, 1]


def test_auth_failure_is_recorded_with_auth_reason(
    test_client, valid_proxy_api_key: str, tmp_path: Path
) -> None:
    """What it does: the Circuit Breaker is fed the dedicated auth-failure reason.

    Purpose: the account must enter cooldown like any other account failure.
    """
    path, body = _CASES[0]
    with _pool(test_client.app, tmp_path, [_REVOKED, None]) as (manager, ids):
        with _healthy_transport():
            with patch.object(manager, "report_failure", wraps=manager.report_failure) as spy:
                response = _post(test_client, valid_proxy_api_key, path, body)

    assert response.status_code == 200
    reasons = [call.args[4] for call in spy.await_args_list]
    assert reasons == [ACCOUNT_AUTH_FAILURE_REASON]


@pytest.mark.parametrize(("path", "body"), _CASES, ids=_CASE_IDS)
def test_legacy_mode_auth_failure_returns_503(
    test_client, valid_proxy_api_key: str, path: str, body: dict
) -> None:
    """What it does: single-account (legacy) mode reports a credential failure as 503.

    Purpose: same actionable error without the Account System.
    """
    app = test_client.app
    account = app.state.account_manager.get_first_account()
    previous_auth = account.auth_manager
    previous_mode = app.state.account_system
    account.auth_manager = _auth_manager("legacy", _REVOKED)
    app.state.account_system = False
    try:
        with _healthy_transport() as transport:
            response = _post(test_client, valid_proxy_api_key, path, body)
    finally:
        account.auth_manager = previous_auth
        app.state.account_system = previous_mode

    assert response.status_code == 503, response.text
    assert "kiro-cli login" in response.text
    transport.send.assert_not_awaited()
