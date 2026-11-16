# -*- coding: utf-8 -*-

"""Cross-surface integration tests for model fallback on content-filter refusals.

Regression context: Kiro's content filter sometimes refuses a request for one
model (``stopReason: CONTENT_FILTERED``, no output) that another model answers.
With ``REFUSAL_FALLBACK_MODELS`` set, the gateway re-sends the request to the
next model in the list before anything reaches the client.

These tests drive the full FastAPI app (routes, shared executor, real
``KiroHttpClient.request_with_retry``, real AWS event-stream parser, and every
formatter). Only the HTTP transport is mocked. For OpenAI Chat, OpenAI
Responses and Anthropic Messages in streaming and non-streaming modes, on the
legacy and the Account System path, they assert that:

* a refused request is answered by the next model, with a normal stop signal;
* the fallback request differs from the original only in ``modelId``;
* nothing changes when the setting is empty (default);
* a refusal after output, or a fully refused chain, reaches the client as before.

No real network or credentials are used.
"""

import json
from contextlib import contextmanager
from typing import Any, AsyncIterator, Dict, Iterator, List, Tuple
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from kiro.http_client import KiroHttpClient


_PRIMARY = "claude-opus-5.5"
_CHAIN = (
    "claude-opus-5.5,claude-opus-5,claude-opus-4-8;"
    "claude-sonnet-5.5,claude-sonnet-5,claude-sonnet-4.6"
)
_ANSWER = "Answer from the fallback model."
_PARTIAL = "Partial answer before the filter."

_REFUSED = [
    b'{"usage":0.01}',
    b'{"stopDetails":{"refusal":{"category":null,"explanation":null}},"stopReason":"CONTENT_FILTERED"}',
    b'{"contextUsagePercentage":5.0}',
]
_ANSWERED = [
    json.dumps({"content": _ANSWER}).encode(),
    b'{"usage":0.5}',
    b'{"contextUsagePercentage":6.0}',
]
_REFUSED_AFTER_OUTPUT = [
    json.dumps({"content": _PARTIAL}).encode(),
    b'{"stopDetails":{"refusal":{"category":null,"explanation":null}},"stopReason":"CONTENT_FILTERED"}',
    b'{"contextUsagePercentage":5.0}',
]

_SURFACES = [
    ("/v1/chat/completions", False),
    ("/v1/chat/completions", True),
    ("/v1/responses", False),
    ("/v1/responses", True),
    ("/v1/messages", False),
    ("/v1/messages", True),
]
_SURFACE_IDS = [
    "openai-chat-nonstreaming",
    "openai-chat-streaming",
    "openai-responses-nonstreaming",
    "openai-responses-streaming",
    "anthropic-messages-nonstreaming",
    "anthropic-messages-streaming",
]


def _body(endpoint: str, stream: bool, model: str = _PRIMARY) -> Dict[str, Any]:
    """Build a minimal request body for an endpoint."""
    if endpoint == "/v1/responses":
        return {"model": model, "input": "Hello", "stream": stream}
    if endpoint == "/v1/messages":
        return {
            "model": model,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "Hello"}],
            "stream": stream,
        }
    return {"model": model, "messages": [{"role": "user", "content": "Hello"}], "stream": stream}


def _stream_response(chunks: List[bytes], status_code: int = 200, body: bytes = b"") -> AsyncMock:
    """Build a fake streaming Kiro response."""
    response = AsyncMock(spec=httpx.Response)
    response.status_code = status_code
    response.headers = httpx.Headers({})

    async def iter_bytes() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    response.aiter_bytes = iter_bytes
    response.aread = AsyncMock(return_value=body)
    response.aclose = AsyncMock()
    return response


@contextmanager
def _kiro_transport(responses: List[AsyncMock]) -> Iterator[Tuple[List[Dict[str, Any]], List[AsyncMock]]]:
    """Mock the Kiro transport, returning ``responses`` in request order.

    Yields:
        (sent_payloads, responses)
    """
    sent: List[Dict[str, Any]] = []

    def build_request(method: str, url: str, **kwargs: Any) -> Mock:
        sent.append(json.loads(kwargs["content"]))
        return Mock()

    transport = AsyncMock(spec=httpx.AsyncClient)
    transport.is_closed = False
    transport.build_request = Mock(side_effect=build_request)
    transport.send = AsyncMock(side_effect=responses)

    with patch.object(KiroHttpClient, "_get_client", new=AsyncMock(return_value=transport)):
        with patch("kiro.http_client.asyncio.sleep", new_callable=AsyncMock):
            yield sent, responses


def _model_ids(sent: List[Dict[str, Any]]) -> List[str]:
    return [p["conversationState"]["currentMessage"]["userInputMessage"]["modelId"] for p in sent]


def _sse(text: str) -> List[Dict[str, Any]]:
    events = []
    for line in text.splitlines():
        if line.startswith("data:"):
            data = line[len("data:"):].strip()
            if data and data != "[DONE]":
                events.append(json.loads(data))
    return events


def _outcome(endpoint: str, stream: bool, response: httpx.Response) -> Tuple[str, str, str]:
    """Extract (text, stop signal, model) from any surface's response.

    The stop signal is normalized: ``ok`` for a normal end, ``refused`` for a
    content-filter stop.
    """
    if endpoint == "/v1/messages":
        if stream:
            events = _sse(response.text)
            text = "".join(e["delta"].get("text", "") for e in events if e.get("type") == "content_block_delta")
            stop = [e["delta"]["stop_reason"] for e in events if e.get("type") == "message_delta"][-1]
            model = [e["message"]["model"] for e in events if e.get("type") == "message_start"][0]
        else:
            data = response.json()
            text = "".join(b.get("text", "") for b in data["content"] if b["type"] == "text")
            stop, model = data["stop_reason"], data["model"]
        return text, "refused" if stop == "refusal" else "ok", model
    if endpoint == "/v1/responses":
        if stream:
            events = _sse(response.text)
            data = [e["response"] for e in events if e.get("type") == "response.completed"][0]
        else:
            data = response.json()
        refused = data["status"] == "incomplete" and data["incomplete_details"] == {"reason": "content_filter"}
        return data.get("output_text", ""), "refused" if refused else "ok", data["model"]
    if stream:
        events = [e for e in _sse(response.text) if e.get("choices")]
        text = "".join(e["choices"][0].get("delta", {}).get("content") or "" for e in events)
        finish = [e["choices"][0]["finish_reason"] for e in events if e["choices"][0].get("finish_reason")][-1]
        model = events[0]["model"]
    else:
        data = response.json()
        text = data["choices"][0]["message"]["content"] or ""
        finish, model = data["choices"][0]["finish_reason"], data["model"]
    return text, "refused" if finish == "content_filter" else "ok", model


def _headers(api_key: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


@pytest.fixture
def fallback_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable refusal fallback with separate opus and sonnet chains."""
    monkeypatch.setattr("kiro.config.REFUSAL_FALLBACK_MODELS_RAW", _CHAIN)


@pytest.mark.parametrize("account_system", [False, True], ids=["legacy", "account-system"])
@pytest.mark.parametrize(("endpoint", "stream"), _SURFACES, ids=_SURFACE_IDS)
class TestRefusalFallbackMatrix:
    """Every API surface, mode and account path behaves the same."""

    def test_refused_request_is_answered_by_next_model(
        self, test_client, valid_proxy_api_key, fallback_enabled, endpoint, stream, account_system
    ) -> None:
        """What it does: refusal → fallback answer, normal stop, original model name kept."""
        test_client.app.state.account_system = account_system
        with _kiro_transport([_stream_response(_REFUSED), _stream_response(_ANSWERED)]) as (sent, responses):
            response = test_client.post(endpoint, headers=_headers(valid_proxy_api_key), json=_body(endpoint, stream))

        assert response.status_code == 200, response.text
        text, stop, model = _outcome(endpoint, stream, response)
        assert text == _ANSWER
        assert stop == "ok"
        assert model == _PRIMARY
        assert _model_ids(sent) == [_PRIMARY, "claude-opus-5"]
        # Fallback responses are owned (and closed) by the fallback loop. The
        # primary response keeps its pre-existing owner and lifecycle.
        assert all(r.aclose.await_count >= 1 for r in responses[1:])

        # The fallback request is the original request with another model.
        first, second = (json.loads(json.dumps(p)) for p in sent)
        first["conversationState"]["currentMessage"]["userInputMessage"].pop("modelId")
        second["conversationState"]["currentMessage"]["userInputMessage"].pop("modelId")
        first.pop("additionalModelRequestFields", None)
        second.pop("additionalModelRequestFields", None)
        assert first == second

    def test_whole_chain_refusing_passes_refusal_on(
        self, test_client, valid_proxy_api_key, fallback_enabled, endpoint, stream, account_system
    ) -> None:
        """What it does: when every model refuses, the client gets the usual refusal."""
        test_client.app.state.account_system = account_system
        upstream = [_stream_response(_REFUSED) for _ in range(3)]
        with _kiro_transport(upstream) as (sent, _):
            response = test_client.post(endpoint, headers=_headers(valid_proxy_api_key), json=_body(endpoint, stream))

        assert response.status_code == 200, response.text
        _, stop, _ = _outcome(endpoint, stream, response)
        assert stop == "refused"
        assert _model_ids(sent) == [_PRIMARY, "claude-opus-5", "claude-opus-4.8"]

    def test_disabled_by_default(
        self, test_client, valid_proxy_api_key, endpoint, stream, account_system
    ) -> None:
        """What it does: with no setting, a refusal is passed on and no model is switched."""
        test_client.app.state.account_system = account_system
        with _kiro_transport([_stream_response(_REFUSED), _stream_response(_ANSWERED)]) as (sent, _):
            response = test_client.post(endpoint, headers=_headers(valid_proxy_api_key), json=_body(endpoint, stream))

        assert response.status_code == 200, response.text
        _, stop, _ = _outcome(endpoint, stream, response)
        assert stop == "refused"
        assert _model_ids(sent) == [_PRIMARY]

    def test_refusal_after_output_is_not_retried(
        self, test_client, valid_proxy_api_key, fallback_enabled, endpoint, stream, account_system
    ) -> None:
        """What it does: once output exists, the refusal is passed on unchanged."""
        test_client.app.state.account_system = account_system
        with _kiro_transport([_stream_response(_REFUSED_AFTER_OUTPUT), _stream_response(_ANSWERED)]) as (sent, _):
            response = test_client.post(endpoint, headers=_headers(valid_proxy_api_key), json=_body(endpoint, stream))

        assert response.status_code == 200, response.text
        text, stop, _ = _outcome(endpoint, stream, response)
        assert stop == "refused"
        assert text.startswith(_PARTIAL)
        assert _model_ids(sent) == [_PRIMARY]


class TestRefusalFallbackEdgeCases:
    """Fallback interacts correctly with errors and other request features."""

    @pytest.mark.parametrize("stream", [False, True], ids=["nonstreaming", "streaming"])
    def test_failing_fallback_model_is_skipped(
        self, test_client, valid_proxy_api_key, fallback_enabled, stream
    ) -> None:
        """What it does: a fallback 400 does not end the request; the next model answers."""
        bad = _stream_response([], status_code=400, body=b'{"message":"Improperly formed request."}')
        upstream = [_stream_response(_REFUSED), bad, _stream_response(_ANSWERED)]
        with _kiro_transport(upstream) as (sent, _):
            response = test_client.post(
                "/v1/messages", headers=_headers(valid_proxy_api_key), json=_body("/v1/messages", stream)
            )

        assert response.status_code == 200, response.text
        text, stop, _ = _outcome("/v1/messages", stream, response)
        assert (text, stop) == (_ANSWER, "ok")
        assert _model_ids(sent) == [_PRIMARY, "claude-opus-5", "claude-opus-4.8"]
        assert bad.aclose.await_count >= 1

    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("claude-sonnet-5.5", ["claude-sonnet-5.5", "claude-sonnet-5", "claude-sonnet-4.6"]),
            ("claude-sonnet-5", ["claude-sonnet-5", "claude-sonnet-4.6"]),
            ("claude-opus-5", ["claude-opus-5", "claude-opus-4.8"]),
        ],
    )
    def test_each_family_uses_its_own_chain(
        self, test_client, valid_proxy_api_key, fallback_enabled, model, expected
    ) -> None:
        """What it does: sonnet falls back along sonnet, opus along opus, from its position."""
        upstream = [_stream_response(_REFUSED) for _ in range(len(expected))]
        with _kiro_transport(upstream) as (sent, _):
            response = test_client.post(
                "/v1/messages", headers=_headers(valid_proxy_api_key), json=_body("/v1/messages", True, model)
            )

        assert response.status_code == 200, response.text
        assert _model_ids(sent) == expected

    @pytest.mark.parametrize("model", ["claude-haiku-5.5", "claude-haiku-4.5", "claude-opus-4.8"])
    @pytest.mark.parametrize("stream", [False, True], ids=["nonstreaming", "streaming"])
    def test_models_without_fallback_are_unchanged(
        self, test_client, valid_proxy_api_key, fallback_enabled, model, stream
    ) -> None:
        """What it does: haiku (in no chain) and chain tails pass the refusal on, one request."""
        with _kiro_transport([_stream_response(_REFUSED), _stream_response(_ANSWERED)]) as (sent, _):
            response = test_client.post(
                "/v1/messages", headers=_headers(valid_proxy_api_key), json=_body("/v1/messages", stream, model)
            )

        assert response.status_code == 200, response.text
        _, stop, _ = _outcome("/v1/messages", stream, response)
        assert stop == "refused"
        assert _model_ids(sent) == [model]

    def test_effort_is_dropped_only_for_models_that_reject_it(
        self, test_client, valid_proxy_api_key, monkeypatch
    ) -> None:
        """What it does: a fallback to a pre-4.6 model does not send effort fields."""
        monkeypatch.setattr("kiro.config.REFUSAL_FALLBACK_MODELS_RAW", "claude-opus-5.5,claude-sonnet-4.5")
        body = _body("/v1/messages", False)
        body["output_config"] = {"effort": "high"}
        with _kiro_transport([_stream_response(_REFUSED), _stream_response(_ANSWERED)]) as (sent, _):
            response = test_client.post("/v1/messages", headers=_headers(valid_proxy_api_key), json=body)

        assert response.status_code == 200, response.text
        assert _model_ids(sent) == [_PRIMARY, "claude-sonnet-4.5"]
        assert "additionalModelRequestFields" not in sent[1]

    def test_web_search_continuation_uses_the_fallback_model(
        self, test_client, valid_proxy_api_key, fallback_enabled
    ) -> None:
        """What it does: a search continuation after fallback stays on the fallback model."""
        search_round = [
            json.dumps({"name": "web_search", "toolUseId": "tooluse_ws1",
                        "input": {"query": "q"}, "stop": True}).encode(),
            b'{"contextUsagePercentage":6.0}',
        ]
        upstream = [_stream_response(_REFUSED), _stream_response(search_round), _stream_response(_ANSWERED)]
        mcp = AsyncMock(return_value=("srvtoolu_test0001", {"results": [], "totalResults": 0, "query": "q"}))
        with _kiro_transport(upstream) as (sent, _):
            with patch("kiro.mcp_tools.call_kiro_mcp_api", mcp):
                response = test_client.post(
                    "/v1/messages", headers=_headers(valid_proxy_api_key), json=_body("/v1/messages", False)
                )

        assert response.status_code == 200, response.text
        assert _model_ids(sent) == [_PRIMARY, "claude-opus-5", "claude-opus-5"]
        text, stop, _ = _outcome("/v1/messages", False, response)
        assert (text, stop) == (_ANSWER, "ok")
