# -*- coding: utf-8 -*-

"""Unit tests for kiro.refusal_fallback (model fallback on content-filter refusals).

The fallback loop is driven with fake responses and a fake event iterator, so
every branch (release, refusal, exhaustion, failing fallback requests, timeouts,
empty responses, response cleanup) is exercised without the network.
"""

from typing import Any, AsyncGenerator, Dict, List, Optional
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from kiro.refusal_fallback import (
    RefusalFallbackSession,
    bind_refusal_fallback,
    current_refusal_fallback,
    is_output_event,
    fallback_models_for,
    iter_with_refusal_fallback,
    parse_fallback_chains,
    replace_model_id,
)
from kiro.streaming_core import FirstTokenTimeoutError, KiroEvent, UpstreamStreamError


_REFUSAL = {"category": None, "explanation": None}


class _FakeResponse:
    """Minimal httpx.Response stand-in carrying a script of Kiro events."""

    def __init__(
        self,
        model: str,
        events: Optional[List[KiroEvent]] = None,
        status_code: int = 200,
        error: Optional[Exception] = None,
        body: bytes = b'{"message":"bad"}',
    ) -> None:
        self.model = model
        self.events = events or []
        self.status_code = status_code
        self.error = error
        self.body = body
        self.closed = False

    async def aread(self) -> bytes:
        return self.body

    async def aclose(self) -> None:
        self.closed = True


def _iterate(response: _FakeResponse) -> AsyncGenerator[KiroEvent, None]:
    """Event iterator used by the fallback loop in these tests."""

    async def gen() -> AsyncGenerator[KiroEvent, None]:
        for event in response.events:
            yield event
        if response.error is not None:
            raise response.error

    return gen()


def _text(value: str) -> KiroEvent:
    return KiroEvent(type="content", content=value)


def _refusal() -> KiroEvent:
    return KiroEvent(type="refusal", refusal=dict(_REFUSAL))


def _usage() -> KiroEvent:
    return KiroEvent(type="usage", usage={"credits": 0.1})


def _context() -> KiroEvent:
    return KiroEvent(type="context_usage", context_usage_percentage=12.5)


def _refused_response(model: str) -> _FakeResponse:
    return _FakeResponse(model, [_usage(), _refusal(), _context()])


def _answer(model: str, text: str = "hello") -> _FakeResponse:
    return _FakeResponse(model, [_text(text), _usage(), _context()])


class _Upstream:
    """Fake upstream that returns a scripted response per fallback model."""

    def __init__(self, responses: Dict[str, Any]) -> None:
        self.responses = responses
        self.requested: List[str] = []
        self.opened: List[_FakeResponse] = []

    async def __call__(self, model_id: str) -> _FakeResponse:
        self.requested.append(model_id)
        result = self.responses[model_id]
        if isinstance(result, Exception):
            raise result
        self.opened.append(result)
        return result


def _session(upstream: _Upstream, chain: List[str], primary: str = "claude-opus-5.5") -> RefusalFallbackSession:
    return RefusalFallbackSession(primary_model=primary, chain=chain, request_with_model=upstream)


async def _collect(response: _FakeResponse, session: RefusalFallbackSession) -> List[KiroEvent]:
    return [event async for event in iter_with_refusal_fallback(response, session, _iterate)]


def _types(events: List[KiroEvent]) -> List[str]:
    return [event.type for event in events]


# ==================================================================================================
# Configuration parsing
# ==================================================================================================


_CHAINS_RAW = (
    "claude-opus-5.5,claude-opus-5,claude-opus-4.8;"
    "claude-sonnet-5.5,claude-sonnet-5,claude-sonnet-4.6"
)


class TestParseFallbackChainsSuccess:
    """parse_fallback_chains normalizes and orders the configured chains."""

    def test_two_family_chains(self) -> None:
        """What it does: ";" separates chains, "," separates models, order is kept."""
        assert parse_fallback_chains(_CHAINS_RAW) == [
            ["claude-opus-5.5", "claude-opus-5", "claude-opus-4.8"],
            ["claude-sonnet-5.5", "claude-sonnet-5", "claude-sonnet-4.6"],
        ]

    def test_normalizes_client_style_names(self) -> None:
        """What it does: dashed and date-suffixed names resolve like client requests."""
        assert parse_fallback_chains(" claude-opus-5-5 , claude-opus-4-8-20260101 ") == [
            ["claude-opus-5.5", "claude-opus-4.8"]
        ]


class TestParseFallbackChainsEdgeCases:
    """parse_fallback_chains tolerates empty and messy values."""

    @pytest.mark.parametrize("raw", [None, "", "   ", ",", ";", " ; , ;; "])
    def test_empty_values_disable_the_feature(self, raw: Optional[str]) -> None:
        """What it does: unset or blank settings yield no chains (feature off)."""
        assert parse_fallback_chains(raw) == []

    def test_single_model_chain_is_ignored(self) -> None:
        """What it does: a chain with nothing to fall back to is dropped."""
        assert parse_fallback_chains("claude-haiku-4.5;claude-opus-5,claude-opus-4.8") == [
            ["claude-opus-5", "claude-opus-4.8"]
        ]

    def test_duplicates_within_a_chain_are_removed(self) -> None:
        """What it does: two spellings of one model appear once, first position kept."""
        assert parse_fallback_chains("claude-opus-4-8,claude-opus-5,claude-opus-4.8") == [
            ["claude-opus-4.8", "claude-opus-5"]
        ]

    def test_unknown_models_pass_through(self) -> None:
        """What it does: the gateway does not gatekeep model names in a chain."""
        assert parse_fallback_chains("some-new-model,claude-opus-5") == [["some-new-model", "claude-opus-5"]]


class TestFallbackModelsFor:
    """fallback_models_for picks the request model's own chain."""

    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("claude-opus-5.5", ["claude-opus-5", "claude-opus-4.8"]),
            ("claude-opus-5", ["claude-opus-4.8"]),
            ("claude-opus-4.8", []),
            ("claude-sonnet-5.5", ["claude-sonnet-5", "claude-sonnet-4.6"]),
            ("claude-sonnet-5", ["claude-sonnet-4.6"]),
            ("claude-sonnet-4.6", []),
            ("claude-haiku-5.5", []),
            ("claude-haiku-4.5", []),
            ("claude-opus-4.7", []),
        ],
    )
    def test_chain_per_family(self, model: str, expected: List[str]) -> None:
        """What it does: opus stays on opus, sonnet on sonnet, haiku has no fallback."""
        assert fallback_models_for(model, parse_fallback_chains(_CHAINS_RAW)) == expected

    def test_first_chain_containing_the_model_wins(self) -> None:
        """What it does: a model listed in two chains uses the first one."""
        chains = parse_fallback_chains("claude-opus-5,claude-opus-4.8;claude-opus-5,claude-sonnet-5")

        assert fallback_models_for("claude-opus-5", chains) == ["claude-opus-4.8"]


# ==================================================================================================
# Payload rewriting
# ==================================================================================================


def _payload(effort: bool = True) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "conversationState": {
            "conversationId": "c1",
            "history": [{"userInputMessage": {"content": "old", "modelId": "claude-opus-5.5"}}],
            "currentMessage": {
                "userInputMessage": {
                    "content": "hi",
                    "modelId": "claude-opus-5.5",
                    "userInputMessageContext": {"tools": [{"toolSpecification": {"name": "t"}}]},
                }
            },
        },
        "profileArn": "arn:aws:codewhisperer:us-east-1:000000000000:profile/example",
    }
    if effort:
        payload["additionalModelRequestFields"] = {"output_config": {"effort": "high"}}
    return payload


class TestReplaceModelIdSuccess:
    """replace_model_id swaps only the current model."""

    def test_changes_current_model_only(self) -> None:
        """What it does: the copy targets the new model; everything else is equal."""
        original = _payload()

        result = replace_model_id(original, "claude-opus-5")

        current = result["conversationState"]["currentMessage"]["userInputMessage"]
        assert current["modelId"] == "claude-opus-5"
        assert current["content"] == "hi"
        assert current["userInputMessageContext"] == original["conversationState"]["currentMessage"][
            "userInputMessage"
        ]["userInputMessageContext"]
        assert result["conversationState"]["history"] == original["conversationState"]["history"]
        assert result["profileArn"] == original["profileArn"]

    def test_does_not_mutate_the_original(self) -> None:
        """What it does: the original payload (used for retries) keeps its model."""
        original = _payload()

        replace_model_id(original, "claude-opus-4.8")

        assert original["conversationState"]["currentMessage"]["userInputMessage"]["modelId"] == (
            "claude-opus-5.5"
        )
        assert "additionalModelRequestFields" in original

    def test_keeps_effort_for_models_that_accept_it(self) -> None:
        """What it does: reasoning effort survives a swap to an effort-capable model."""
        result = replace_model_id(_payload(), "claude-opus-4.8")

        assert result["additionalModelRequestFields"] == {"output_config": {"effort": "high"}}


class TestReplaceModelIdEdgeCases:
    """replace_model_id handles models and payloads it cannot fully keep."""

    def test_drops_effort_for_models_that_reject_it(self) -> None:
        """What it does: effort fields are removed for models Kiro rejects them on."""
        result = replace_model_id(_payload(), "claude-sonnet-4.5")

        assert "additionalModelRequestFields" not in result

    def test_payload_without_effort_stays_without_it(self) -> None:
        """What it does: no effort field is invented."""
        result = replace_model_id(_payload(effort=False), "claude-opus-5")

        assert "additionalModelRequestFields" not in result

    def test_drops_replayed_reasoning(self) -> None:
        """
        What it does: History carries reasoning replayed from the primary model.
        Purpose: Another model cannot verify it, so the fallback request has none; the
                 original payload (used for retries on the primary model) keeps it.
        """
        original = _payload()
        reasoning = {"reasoningText": {"text": "plan", "signature": "sig-real"}}
        original["conversationState"]["history"].append(
            {"assistantResponseMessage": {"content": "ok", "reasoningContent": reasoning}}
        )

        result = replace_model_id(original, "claude-opus-5")

        assert result["conversationState"]["history"][-1] == {"assistantResponseMessage": {"content": "ok"}}
        assert original["conversationState"]["history"][-1]["assistantResponseMessage"]["reasoningContent"] == reasoning


class TestReplaceModelIdErrors:
    """replace_model_id rejects payloads without a current message."""

    @pytest.mark.parametrize(
        "payload",
        [{}, {"conversationState": None}, {"conversationState": {"currentMessage": {}}}],
        ids=["no-state", "null-state", "no-user-message"],
    )
    def test_raises_value_error(self, payload: Dict[str, Any]) -> None:
        """What it does: malformed payloads fail loudly instead of sending garbage."""
        with pytest.raises(ValueError):
            replace_model_id(payload, "claude-opus-5")


# ==================================================================================================
# Output classification
# ==================================================================================================


class TestIsOutputEvent:
    """is_output_event decides when a response is passed on."""

    @pytest.mark.parametrize(
        "event",
        [
            _usage(),
            _context(),
            _refusal(),
            KiroEvent(type="content", content=""),
            KiroEvent(type="content", content=None),
            KiroEvent(type="thinking", thinking_content=""),
            KiroEvent(type="tool_use", tool_use=None),
            KiroEvent(type="thinking", thinking_content="hmm", native=True),
            KiroEvent(type="thinking", thinking_content="", native=True, signature="sig-test-0001"),
        ],
        ids=[
            "usage", "context", "refusal", "empty-text", "none-text", "empty-thinking", "empty-tool",
            "native-reasoning", "native-signature",
        ],
    )
    def test_non_output_events(self, event: KiroEvent) -> None:
        """What it does: metadata and empty deltas do not release the response."""
        assert is_output_event(event) is False

    @pytest.mark.parametrize(
        "event",
        [
            _text("x"),
            KiroEvent(type="thinking", thinking_content="hmm"),
            KiroEvent(type="tool_use", tool_use={"id": "t1"}),
            KiroEvent(type="web_search", web_search=object()),
            KiroEvent(type="something_new"),
        ],
        ids=["text", "thinking", "tool", "web-search", "unknown"],
    )
    def test_output_events(self, event: KiroEvent) -> None:
        """What it does: anything the client would see (or unknown) releases it."""
        assert is_output_event(event) is True


# ==================================================================================================
# Context binding
# ==================================================================================================


class TestBinding:
    """The session is bound per request context."""

    def test_bind_and_clear(self) -> None:
        """What it does: binding sets the current session; binding None clears it."""
        session = _session(_Upstream({}), ["claude-opus-5"])

        bind_refusal_fallback(session)
        assert current_refusal_fallback() is session
        bind_refusal_fallback(None)
        assert current_refusal_fallback() is None

    def test_primary_model_is_removed_from_chain(self) -> None:
        """What it does: a chain naming the primary model never re-sends it."""
        session = _session(_Upstream({}), ["claude-opus-5.5", "claude-opus-5"])

        assert session.chain == ["claude-opus-5"]


# ==================================================================================================
# Fallback loop
# ==================================================================================================


class TestFallbackLoopSuccess:
    """The loop switches models while nothing has been passed on."""

    @pytest.mark.asyncio
    async def test_primary_answer_is_passed_through_untouched(self) -> None:
        """What it does: with no refusal, no fallback request is made."""
        upstream = _Upstream({})
        primary = _answer("claude-opus-5.5")

        events = await _collect(primary, _session(upstream, ["claude-opus-5"]))

        assert _types(events) == ["content", "usage", "context_usage"]
        assert upstream.requested == []

    @pytest.mark.asyncio
    async def test_refused_primary_is_answered_by_first_fallback(self) -> None:
        """What it does: the refusal is dropped and the fallback answer passed on."""
        fallback = _answer("claude-opus-5", "from fallback")
        upstream = _Upstream({"claude-opus-5": fallback})

        events = await _collect(_refused_response("claude-opus-5.5"), _session(upstream, ["claude-opus-5"]))

        assert "refusal" not in _types(events)
        assert [e.content for e in events if e.type == "content"] == ["from fallback"]
        assert upstream.requested == ["claude-opus-5"]
        assert fallback.closed is True

    @pytest.mark.asyncio
    async def test_chain_is_walked_in_order(self) -> None:
        """What it does: a refused fallback moves on to the next model."""
        second = _refused_response("claude-opus-5")
        third = _answer("claude-opus-4.8", "third")
        upstream = _Upstream({"claude-opus-5": second, "claude-opus-4.8": third})

        events = await _collect(
            _refused_response("claude-opus-5.5"),
            _session(upstream, ["claude-opus-5", "claude-opus-4.8"]),
        )

        assert [e.content for e in events if e.type == "content"] == ["third"]
        assert upstream.requested == ["claude-opus-5", "claude-opus-4.8"]
        assert second.closed is True and third.closed is True

    @pytest.mark.asyncio
    async def test_usage_of_answering_model_is_kept(self) -> None:
        """What it does: metering events of the model that answered reach the client."""
        fallback = _FakeResponse("claude-opus-5", [_usage(), _text("hi"), _context()])
        upstream = _Upstream({"claude-opus-5": fallback})

        events = await _collect(_refused_response("claude-opus-5.5"), _session(upstream, ["claude-opus-5"]))

        assert _types(events) == ["usage", "content", "context_usage"]

    @pytest.mark.asyncio
    async def test_failing_fallback_is_skipped(self) -> None:
        """What it does: a non-200 or transport failure moves to the next model."""
        bad = _FakeResponse("claude-opus-5", status_code=500)
        good = _answer("claude-opus-4.8", "ok")
        upstream = _Upstream({"claude-opus-5": bad, "claude-opus-4.8": good})

        events = await _collect(
            _refused_response("claude-opus-5.5"),
            _session(upstream, ["claude-opus-5", "claude-opus-4.8"]),
        )

        assert [e.content for e in events if e.type == "content"] == ["ok"]
        assert bad.closed is True

    @pytest.mark.asyncio
    async def test_transport_error_on_fallback_is_skipped(self) -> None:
        """What it does: HTTPException from the retry layer is not fatal for the chain."""
        good = _answer("claude-opus-4.8", "ok")
        upstream = _Upstream(
            {"claude-opus-5": HTTPException(status_code=504, detail="timeout"), "claude-opus-4.8": good}
        )

        events = await _collect(
            _refused_response("claude-opus-5.5"),
            _session(upstream, ["claude-opus-5", "claude-opus-4.8"]),
        )

        assert [e.content for e in events if e.type == "content"] == ["ok"]


class TestFallbackLoopErrors:
    """When no model answers, the original refusal reaches the client."""

    @pytest.mark.asyncio
    async def test_exhausted_chain_passes_primary_refusal_on(self) -> None:
        """What it does: every model refusing ends with the primary's refusal events."""
        upstream = _Upstream(
            {
                "claude-opus-5": _refused_response("claude-opus-5"),
                "claude-opus-4.8": _refused_response("claude-opus-4.8"),
            }
        )

        events = await _collect(
            _refused_response("claude-opus-5.5"),
            _session(upstream, ["claude-opus-5", "claude-opus-4.8"]),
        )

        assert _types(events) == ["usage", "refusal", "context_usage"]
        assert all(response.closed for response in upstream.opened)

    @pytest.mark.asyncio
    async def test_all_fallbacks_failing_passes_refusal_on(self) -> None:
        """What it does: fallback HTTP errors never replace the refusal with an error."""
        upstream = _Upstream(
            {
                "claude-opus-5": _FakeResponse("claude-opus-5", status_code=400),
                "claude-opus-4.8": HTTPException(status_code=502, detail="down"),
            }
        )

        events = await _collect(
            _refused_response("claude-opus-5.5"),
            _session(upstream, ["claude-opus-5", "claude-opus-4.8"]),
        )

        assert "refusal" in _types(events)
        assert upstream.requested == ["claude-opus-5", "claude-opus-4.8"]

    @pytest.mark.asyncio
    async def test_primary_first_token_timeout_propagates(self) -> None:
        """What it does: the outer first-token retry still handles the primary model."""
        primary = _FakeResponse("claude-opus-5.5", error=FirstTokenTimeoutError("slow"))
        upstream = _Upstream({})

        with pytest.raises(FirstTokenTimeoutError):
            await _collect(primary, _session(upstream, ["claude-opus-5"]))
        assert upstream.requested == []

    @pytest.mark.asyncio
    async def test_primary_stream_error_propagates(self) -> None:
        """What it does: upstream disconnects on the primary keep their handling."""
        primary = _FakeResponse("claude-opus-5.5", error=UpstreamStreamError("gone"))

        with pytest.raises(UpstreamStreamError):
            await _collect(primary, _session(_Upstream({}), ["claude-opus-5"]))

    @pytest.mark.asyncio
    async def test_error_after_fallback_output_propagates(self) -> None:
        """What it does: once fallback output was passed on, its failure is not hidden."""
        fallback = _FakeResponse("claude-opus-5", [_text("partial")], error=UpstreamStreamError("cut"))
        upstream = _Upstream({"claude-opus-5": fallback, "claude-opus-4.8": _answer("claude-opus-4.8")})
        seen: List[KiroEvent] = []

        with pytest.raises(UpstreamStreamError):
            async for event in iter_with_refusal_fallback(
                _refused_response("claude-opus-5.5"),
                _session(upstream, ["claude-opus-5", "claude-opus-4.8"]),
                _iterate,
            ):
                seen.append(event)

        assert [e.content for e in seen if e.type == "content"] == ["partial"]
        assert upstream.requested == ["claude-opus-5"]
        assert fallback.closed is True


class TestFallbackLoopEdgeCases:
    """Boundaries of when fallback may and may not happen."""

    @pytest.mark.asyncio
    async def test_refusal_after_output_is_not_retried(self) -> None:
        """What it does: a refusal mid-answer is passed on; no model is switched."""
        upstream = _Upstream({"claude-opus-5": _answer("claude-opus-5")})
        primary = _FakeResponse("claude-opus-5.5", [_text("partial answer"), _refusal(), _context()])

        events = await _collect(primary, _session(upstream, ["claude-opus-5"]))

        assert _types(events) == ["content", "refusal", "context_usage"]
        assert upstream.requested == []

    @pytest.mark.asyncio
    async def test_empty_text_before_refusal_still_falls_back(self) -> None:
        """What it does: an empty content delta is not output the client could see."""
        upstream = _Upstream({"claude-opus-5": _answer("claude-opus-5", "ok")})
        primary = _FakeResponse("claude-opus-5.5", [KiroEvent(type="content", content=""), _refusal()])

        events = await _collect(primary, _session(upstream, ["claude-opus-5"]))

        assert [e.content for e in events if e.type == "content"] == ["ok"]

    @pytest.mark.asyncio
    async def test_empty_primary_without_refusal_is_not_retried(self) -> None:
        """What it does: only refusals trigger fallback; an empty answer is passed on."""
        upstream = _Upstream({"claude-opus-5": _answer("claude-opus-5")})
        primary = _FakeResponse("claude-opus-5.5", [_usage(), _context()])

        events = await _collect(primary, _session(upstream, ["claude-opus-5"]))

        assert _types(events) == ["usage", "context_usage"]
        assert upstream.requested == []

    @pytest.mark.asyncio
    async def test_empty_fallback_moves_to_next_model(self) -> None:
        """What it does: a fallback that says nothing is not accepted as the answer."""
        upstream = _Upstream(
            {
                "claude-opus-5": _FakeResponse("claude-opus-5", [_context()]),
                "claude-opus-4.8": _answer("claude-opus-4.8", "ok"),
            }
        )

        events = await _collect(
            _refused_response("claude-opus-5.5"),
            _session(upstream, ["claude-opus-5", "claude-opus-4.8"]),
        )

        assert [e.content for e in events if e.type == "content"] == ["ok"]

    @pytest.mark.asyncio
    async def test_fallback_timeout_moves_to_next_model(self) -> None:
        """What it does: a fallback that never starts is skipped, not retried forever."""
        slow = _FakeResponse("claude-opus-5", error=FirstTokenTimeoutError("slow"))
        upstream = _Upstream({"claude-opus-5": slow, "claude-opus-4.8": _answer("claude-opus-4.8", "ok")})

        events = await _collect(
            _refused_response("claude-opus-5.5"),
            _session(upstream, ["claude-opus-5", "claude-opus-4.8"]),
        )

        assert [e.content for e in events if e.type == "content"] == ["ok"]
        assert slow.closed is True

    @pytest.mark.asyncio
    async def test_each_primary_response_starts_a_fresh_pass(self) -> None:
        """What it does: a second primary response (retry) may use the chain again."""
        upstream = _Upstream({"claude-opus-5": _answer("claude-opus-5", "one")})
        session = _session(upstream, ["claude-opus-5"])

        await _collect(_refused_response("claude-opus-5.5"), session)
        upstream.responses["claude-opus-5"] = _answer("claude-opus-5", "two")
        events = await _collect(_refused_response("claude-opus-5.5"), session)

        assert [e.content for e in events if e.type == "content"] == ["two"]
        assert upstream.requested == ["claude-opus-5", "claude-opus-5"]

    @pytest.mark.asyncio
    async def test_active_model_follows_the_response(self) -> None:
        """What it does: the iterator can tell which model a response came from."""
        upstream = _Upstream({"claude-opus-5": _answer("claude-opus-5")})
        session = _session(upstream, ["claude-opus-5"])
        seen_models: List[str] = []

        def iterate(response: _FakeResponse) -> AsyncGenerator[KiroEvent, None]:
            seen_models.append(session.active_model)
            assert response.model == session.active_model
            return _iterate(response)

        async for _ in iter_with_refusal_fallback(_refused_response("claude-opus-5.5"), session, iterate):
            pass

        assert seen_models == ["claude-opus-5.5", "claude-opus-5"]

    @pytest.mark.asyncio
    async def test_consumer_stopping_early_closes_fallback_response(self) -> None:
        """What it does: a client disconnect does not leak the fallback connection."""
        fallback = _FakeResponse("claude-opus-5", [_text("a"), _text("b"), _text("c")])
        upstream = _Upstream({"claude-opus-5": fallback})
        stream = iter_with_refusal_fallback(
            _refused_response("claude-opus-5.5"), _session(upstream, ["claude-opus-5"]), _iterate
        )

        first = await stream.__anext__()
        await stream.aclose()

        assert first.content == "a"
        assert fallback.closed is True

    @pytest.mark.asyncio
    async def test_retry_is_counted_in_observability(self) -> None:
        """What it does: each fallback request is recorded as an upstream retry."""
        upstream = _Upstream(
            {
                "claude-opus-5": _refused_response("claude-opus-5"),
                "claude-opus-4.8": _answer("claude-opus-4.8"),
            }
        )

        with patch("kiro.refusal_fallback.note_retry") as note_retry:
            await _collect(
                _refused_response("claude-opus-5.5"),
                _session(upstream, ["claude-opus-5", "claude-opus-4.8"]),
            )

        assert note_retry.call_count == 2
