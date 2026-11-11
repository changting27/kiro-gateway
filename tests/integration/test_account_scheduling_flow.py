# -*- coding: utf-8 -*-

"""Cross-surface integration tests for balanced account scheduling inputs.

Balanced scheduling needs two things from every request, on every API surface and
in both streaming and non-streaming modes:

* a stable conversation key, passed to ``get_next_account`` and ``report_success``;
* the credits Kiro meters for the response, credited to the account that served it.

These tests drive the full app through a mocked two-account pool
(``post_through_account_pool``). The upstream stream contains a meteringEvent of
1.0 credit. No real network or credentials are used.
"""

import json

import pytest


_META = {"user_id": json.dumps({"device_id": "d", "account_uuid": "", "session_id": "sess-1"})}


def _body(endpoint: str, stream: bool, first_user: str) -> dict:
    if endpoint == "/v1/chat/completions":
        return {"model": "claude-sonnet-4-5", "stream": stream,
                "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": first_user}]}
    if endpoint == "/v1/responses":
        return {"model": "claude-sonnet-4-5", "stream": stream, "instructions": "sys", "input": first_user}
    return {"model": "claude-sonnet-4-5", "max_tokens": 32, "stream": stream, "system": "sys",
            "messages": [{"role": "user", "content": first_user}]}


_SURFACES = [
    ("/v1/chat/completions", False), ("/v1/chat/completions", True),
    ("/v1/responses", False), ("/v1/responses", True),
    ("/v1/messages", False), ("/v1/messages", True),
]
_IDS = ["chat-nonstreaming", "chat-streaming", "responses-nonstreaming", "responses-streaming",
        "messages-nonstreaming", "messages-streaming"]


@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_IDS)
def test_session_key_and_credits_reach_account_manager(
    post_through_account_pool, valid_proxy_api_key, endpoint, stream
):
    """What it does: the same conversation key is used for selection and binding, and credits are metered."""
    headers = {"Authorization": f"Bearer {valid_proxy_api_key}"}
    response, manager, _ = post_through_account_pool(
        endpoint, headers, _body(endpoint, stream, "Fix the parser"), [(200, b"")]
    )
    assert response.status_code == 200, response.text
    _ = response.text  # drain streaming body

    key = manager.get_next_account.await_args.kwargs["session_key"]
    assert isinstance(key, str) and key.startswith("h:")
    assert manager.report_success.await_args.kwargs["session_key"] == key
    manager.record_credits.assert_called_with("acc-a", 1.0)

    again, manager2, _ = post_through_account_pool(
        endpoint, headers, _body(endpoint, stream, "Fix the parser"), [(200, b"")]
    )
    _ = again.text
    assert manager2.get_next_account.await_args.kwargs["session_key"] == key

    other, manager3, _ = post_through_account_pool(
        endpoint, headers, _body(endpoint, stream, "Another task"), [(200, b"")]
    )
    _ = other.text
    assert manager3.get_next_account.await_args.kwargs["session_key"] != key


@pytest.mark.parametrize("stream", [False, True], ids=["nonstreaming", "streaming"])
def test_claude_code_session_id_is_used(post_through_account_pool, valid_proxy_api_key, stream):
    """What it does: Anthropic metadata.user_id session_id yields an 's:' key independent of content."""
    headers = {"Authorization": f"Bearer {valid_proxy_api_key}"}
    body = _body("/v1/messages", stream, "anything")
    body["metadata"] = _META
    response, manager, _ = post_through_account_pool("/v1/messages", headers, body, [(200, b"")])
    _ = response.text

    assert manager.get_next_account.await_args.kwargs["session_key"].startswith("s:")


def test_failover_meters_the_account_that_served(post_through_account_pool, valid_proxy_api_key):
    """What it does: after a quota failover, credits go to the second account, not the first."""
    quota = json.dumps({"message": "quota", "reason": "MONTHLY_REQUEST_COUNT"}).encode()
    response, manager, _ = post_through_account_pool(
        "/v1/messages", {"Authorization": f"Bearer {valid_proxy_api_key}"},
        _body("/v1/messages", False, "q"), [(402, quota), (200, b"")],
    )
    assert response.status_code == 200, response.text
    accounts = [call.args[0] for call in manager.record_credits.call_args_list]
    assert accounts == ["acc-b"]
