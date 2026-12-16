# -*- coding: utf-8 -*-

"""Shared fixtures for the integration tests.

Helpers are exposed as fixtures (never imported from this module), so there is
only ever one copy of each conftest module in a test session.

- ``two_account_pool``: installs a real two-account ``AccountManager`` with
  mocked, pre-initialized auth on the app for one test.
- ``kiro_upstream`` and ``mock_kiro_transport``: scripted Kiro 200 responses
  (optionally stalling at a chosen point) served by a mocked transport.
- ``asgi_call``: drives one HTTP request against the full ASGI app with a
  controllable client disconnect.
"""

import asyncio
import json
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable, ContextManager, Dict, Iterator, List
from typing import Optional, Tuple, Type
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import FastAPI

from kiro.account_manager import AccountManager
from kiro.http_client import KiroHttpClient


# =============================================================================
# Two-account pool
# =============================================================================


def _mock_auth_manager(name: str) -> Mock:
    """Build a pre-initialized auth manager double for one pool account.

    Args:
        name: Short account label used in the fingerprint.

    Returns:
        Mock exposing the attributes the request path reads.
    """
    auth_manager = Mock()
    auth_manager.profile_arn = f"arn:aws:codewhisperer:us-east-1:123456789:profile/{name}"
    auth_manager.api_host = "https://q.us-east-1.amazonaws.com"
    auth_manager.fingerprint = f"fingerprint-{name}"
    auth_manager.get_access_token = AsyncMock(return_value=f"token-{name}")
    auth_manager.force_refresh = AsyncMock()
    return auth_manager


@contextmanager
def _two_account_pool(app: FastAPI, tmp_path: Path) -> Iterator[Tuple[AccountManager, List[str]]]:
    """Install a real two-account AccountManager on the app for one test.

    Credentials and state live under ``tmp_path``. Each account gets mocked
    auth and the app's existing model cache and resolver, so no account
    initialization or network call runs. The previous ``app.state`` values
    are restored on exit.

    Args:
        app: FastAPI application under test.
        tmp_path: Per-test temporary directory.

    Yields:
        Tuple of the manager and the account IDs in selection order (A, B).
    """
    creds_file = tmp_path / "credentials.json"
    state_file = tmp_path / "state.json"
    creds_file.write_text(
        json.dumps(
            [
                {"type": "refresh_token", "refresh_token": "quota-test-refresh-a"},
                {"type": "refresh_token", "refresh_token": "quota-test-refresh-b"},
            ]
        )
    )
    manager = AccountManager(credentials_file=str(creds_file), state_file=str(state_file))

    previous_manager = app.state.account_manager
    previous_account_system = app.state.account_system
    template = next(iter(previous_manager._accounts.values()))
    try:
        asyncio.run(manager.load_credentials())
        account_ids = list(manager._accounts.keys())
        assert len(account_ids) == 2
        for account_id, name in zip(account_ids, ("a", "b")):
            account = manager._accounts[account_id]
            account.auth_manager = _mock_auth_manager(name)
            account.model_cache = template.model_cache
            account.model_resolver = template.model_resolver
            account.models_cached_at = time.time()

        app.state.account_manager = manager
        app.state.account_system = True
        yield manager, account_ids
    finally:
        app.state.account_manager = previous_manager
        app.state.account_system = previous_account_system


@pytest.fixture
def two_account_pool() -> Callable[..., ContextManager[Tuple[AccountManager, List[str]]]]:
    """Expose the two-account pool installer.

    Usage: ``with two_account_pool(test_client.app, tmp_path) as (manager, ids):``.

    Returns:
        The context-manager factory ``(app, tmp_path)``.
    """
    return _two_account_pool


# =============================================================================
# Scripted Kiro upstream
# =============================================================================


class KiroUpstream:
    """Mock Kiro 200 response: scripted event-stream chunks with an optional stall.

    Attributes:
        response: The ``httpx.Response`` double handed to the gateway.
        stalled: Set when the stream reaches the stall point.
        resume: Set it to let a stalled stream continue.
    """

    def __init__(self, chunks: List[bytes], stall_after: Optional[int] = None) -> None:
        """
        Args:
            chunks: Raw Kiro event-stream payloads, yielded in order.
            stall_after: Stall once this many chunks were consumed, until
                ``resume`` is set; None never stalls. Because the stall happens
                when the gateway asks for the next chunk, every earlier chunk
                (a metering event, say) has been processed by then.
        """
        self.chunks = chunks
        self.stall_after = stall_after
        self.stalled = asyncio.Event()
        self.resume = asyncio.Event()
        self.response = AsyncMock(spec=httpx.Response)
        self.response.status_code = 200
        self.response.aiter_bytes = self._iter_bytes
        self.response.aclose = AsyncMock()

    async def _iter_bytes(self) -> AsyncIterator[bytes]:
        """Yield the scripted chunks, stalling where configured."""
        for index in range(len(self.chunks) + 1):
            if index == self.stall_after:
                self.stalled.set()
                await self.resume.wait()
            if index < len(self.chunks):
                yield self.chunks[index]


@pytest.fixture
def kiro_upstream() -> Type[KiroUpstream]:
    """Expose the scripted upstream class.

    Returns:
        ``KiroUpstream``.
    """
    return KiroUpstream


@contextmanager
def _mock_kiro_transport(*upstreams: KiroUpstream) -> Iterator[AsyncMock]:
    """Serve the given upstream responses, one per Kiro send, in order.

    Args:
        *upstreams: Scripted responses; a send beyond them fails the test.

    Yields:
        The fake transport client (inspect ``send.await_count``).
    """
    transport = AsyncMock(spec=httpx.AsyncClient)
    transport.is_closed = False
    transport.build_request = Mock(side_effect=lambda *args, **kwargs: Mock())
    transport.send = AsyncMock(side_effect=[u.response for u in upstreams])
    with patch.object(KiroHttpClient, "_get_client", new=AsyncMock(return_value=transport)):
        yield transport


@pytest.fixture
def mock_kiro_transport() -> Callable[..., ContextManager[AsyncMock]]:
    """Expose the scripted Kiro transport installer.

    Usage: ``with mock_kiro_transport(upstream_a, upstream_b) as transport:``.

    Returns:
        The context-manager factory.
    """
    return _mock_kiro_transport


# =============================================================================
# ASGI driver
# =============================================================================


class AsgiCall:
    """One HTTP request driven against the ASGI app with a controllable disconnect."""

    def __init__(self, path: str, body: Dict[str, Any], api_key: str) -> None:
        """
        Args:
            path: Request path.
            body: JSON request body.
            api_key: Key sent as a Bearer token.
        """
        raw = json.dumps(body).encode("utf-8")
        self.scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"test"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(raw)).encode("ascii")),
                (b"authorization", f"Bearer {api_key}".encode("ascii")),
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        }
        self._body = raw
        self._body_sent = False
        self.disconnect = asyncio.Event()
        self.messages: List[Dict[str, Any]] = []
        self.body_received = asyncio.Event()

    async def receive(self) -> Dict[str, Any]:
        """Deliver the body once, then block until disconnect is requested."""
        if not self._body_sent:
            self._body_sent = True
            return {"type": "http.request", "body": self._body, "more_body": False}
        await self.disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: Dict[str, Any]) -> None:
        """Record response messages."""
        self.messages.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            self.body_received.set()

    @property
    def status(self) -> Optional[int]:
        """Response status, if a response was started."""
        for message in self.messages:
            if message["type"] == "http.response.start":
                return message["status"]
        return None

    @property
    def headers(self) -> Dict[str, str]:
        """Response headers (lower-case names), if a response was started."""
        for message in self.messages:
            if message["type"] == "http.response.start":
                return {
                    name.decode("latin-1").lower(): value.decode("latin-1")
                    for name, value in message.get("headers", [])
                }
        return {}

    @property
    def text(self) -> str:
        """Concatenated response body."""
        return b"".join(
            m.get("body", b"") for m in self.messages if m["type"] == "http.response.body"
        ).decode("utf-8")


@pytest.fixture
def asgi_call() -> Type[AsgiCall]:
    """Expose the ASGI request driver class.

    Run scenarios on the TestClient's loop with ``test_client.portal.call``.

    Returns:
        ``AsgiCall``.
    """
    return AsgiCall
