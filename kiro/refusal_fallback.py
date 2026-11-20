# -*- coding: utf-8 -*-

# Kiro Gateway
# https://github.com/jwadow/kiro-gateway
# Copyright (C) 2025 Jwadow
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""
Opt-in model fallback when Kiro's content filter refuses a response.

Kiro ends a refused response with a ``CONTENT_FILTERED`` stop event and usually
no model output. Another model often answers the same request.
``REFUSAL_FALLBACK_MODELS`` lists ordered model chains, separated by ``;``,
models in a chain separated by ``,``. A request whose model appears in a chain
is re-sent to the models after it in that chain, but only while nothing of the
response has been passed on:

* A Kiro response is held in a peek buffer until it either produces output
  (non-empty text or thinking, a tool use, a web search) or ends. Usage and
  context-usage events are held with it, because they carry no output.
* A response that ends with a refusal and produced no output triggers the next
  model. The refused response's events are kept back.
* A response that produced output is released unchanged, even if it is refused
  later. Clients then see the refusal exactly as before.
* When no fallback model answers, the original refusal is passed on.

The swap happens below the API-specific streaming and collection code, so
OpenAI Chat, OpenAI Responses and Anthropic Messages behave the same, streaming
and non-streaming. The client-facing ``model`` field keeps the requested name;
the model actually used is logged.

Example: ``claude-opus-5.5,claude-opus-5,claude-opus-4.8;claude-sonnet-5.5,claude-sonnet-5,claude-sonnet-4.6``
gives opus and sonnet requests their own chains and leaves every other model
(haiku included) unchanged.

The feature is off by default (empty setting), which keeps native Kiro behaviour.
"""

from contextvars import ContextVar
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, List, Optional

import httpx
from fastapi import HTTPException
from loguru import logger

from kiro import client_profile
from kiro import config
from kiro.model_resolver import get_model_id_for_kiro
from kiro.observability import note_retry
from kiro.streaming_core import FirstTokenTimeoutError, UpstreamStreamError


# Kiro event types that carry no model output. They are held with the refusal
# decision instead of releasing the response.
NON_OUTPUT_EVENT_TYPES = frozenset({"usage", "context_usage", "refusal"})

# Re-issues the upstream request with ``model_id`` and returns the new response.
ModelRequester = Callable[[str], Awaitable[httpx.Response]]

# Iterates the Kiro events of one upstream response.
EventIterator = Callable[[httpx.Response], AsyncGenerator[Any, None]]


class RefusalFallbackSession:
    """
    Per-request state for refusal fallback.

    Created by the shared executor for each upstream attempt when the feature is
    enabled. Holds the model chain and the function that re-issues the request
    with another model. Every primary-model response (the first one, a
    first-token retry, or a non-streaming re-collection) starts a fresh pass
    through the chain; within a pass no model is tried twice.

    Attributes:
        primary_model: Kiro model id of the original request.
        chain: Fallback model ids in order, excluding the primary model.
        attempted: Model ids sent upstream in the current pass.
        active_model: Model id of the response currently being processed.
    """

    def __init__(self, *, primary_model: str, chain: List[str], request_with_model: ModelRequester) -> None:
        """
        Initialize the session.

        Args:
            primary_model: Kiro model id of the original request.
            chain: Fallback model ids (normalized), in order.
            request_with_model: Coroutine that sends the request with a given
                model id and returns the upstream response.
        """
        self.primary_model = primary_model
        self.chain = [model for model in chain if model != primary_model]
        self.attempted: List[str] = [primary_model]
        self.active_model = primary_model
        self._request_with_model = request_with_model

    def next_model(self) -> Optional[str]:
        """
        Return the next fallback model that has not been tried, without claiming it.

        Returns:
            A model id, or None when the chain is exhausted.
        """
        for model in self.chain:
            if model not in self.attempted:
                return model
        return None

    async def request(self, model_id: str) -> httpx.Response:
        """
        Send the request with ``model_id`` and mark the model as attempted.

        Args:
            model_id: Kiro model id to use.

        Returns:
            The upstream response (any status; the caller checks it).
        """
        self.attempted.append(model_id)
        self.active_model = model_id
        return await self._request_with_model(model_id)


_current_session: ContextVar[Optional[RefusalFallbackSession]] = ContextVar(
    "kiro_refusal_fallback_session", default=None
)


def bind_refusal_fallback(session: Optional[RefusalFallbackSession]) -> None:
    """
    Bind the refusal-fallback session for the current request context.

    The streaming body of a ``StreamingResponse`` runs in a copy of the request
    context, so a session bound by the executor reaches the event iterator.

    Args:
        session: Session to use, or None to disable fallback for this request.
    """
    _current_session.set(session)


def current_refusal_fallback() -> Optional[RefusalFallbackSession]:
    """
    Return the refusal-fallback session bound to the current request context.

    Returns:
        The session, or None when fallback is disabled for this request.
    """
    return _current_session.get()


def parse_fallback_chains(raw: Optional[str]) -> List[List[str]]:
    """
    Parse ``REFUSAL_FALLBACK_MODELS`` into ordered chains of normalized Kiro model ids.

    Chains are separated by ``;`` and models within a chain by ``,``. Entries are
    trimmed, normalized like client model names (``claude-opus-4-8`` becomes
    ``claude-opus-4.8``) and de-duplicated within a chain. Empty entries and
    chains with fewer than two models (nothing to fall back to) are ignored.

    Args:
        raw: Raw setting value, or None.

    Returns:
        Chains in order, possibly empty.
    """
    chains: List[List[str]] = []
    for chain_text in (raw or "").split(";"):
        chain: List[str] = []
        for entry in chain_text.split(","):
            name = entry.strip()
            if not name:
                continue
            model_id = get_model_id_for_kiro(name, config.HIDDEN_MODELS)
            if model_id not in chain:
                chain.append(model_id)
        if len(chain) >= 2:
            chains.append(chain)
    return chains


def fallback_models_for(model_id: str, chains: List[List[str]]) -> List[str]:
    """
    Return the fallback models for a request's model.

    The first chain that contains ``model_id`` decides: its models after
    ``model_id`` are the fallbacks, in order. A model in no chain (or last in
    its chain) has no fallback.

    Args:
        model_id: Kiro model id of the request.
        chains: Chains from :func:`parse_fallback_chains`.

    Returns:
        Fallback model ids in order, possibly empty.
    """
    for chain in chains:
        if model_id in chain:
            return chain[chain.index(model_id) + 1:]
    return []


def is_output_event(event: Any) -> bool:
    """
    Whether a Kiro event carries model output that the client would see.

    Unknown event types count as output, so the gateway never holds back
    something it does not understand.

    Args:
        event: A ``streaming_core.KiroEvent``.

    Returns:
        True for non-empty text, fake (tag-extracted) thinking, tool use, web
        search and unknown events; False for usage, context usage, refusal,
        Kiro's native reasoning and empty deltas.
    """
    if event.type in NON_OUTPUT_EVENT_TYPES:
        return False
    if event.type == "content":
        return bool(event.content)
    if event.type == "thinking":
        # Kiro's native reasoning is held with the refusal decision: a refusal
        # after it can still fall back, and the refused model's reasoning is not
        # shown when another model answers. Fake (<thinking> tag) reasoning is
        # model output.
        if getattr(event, "native", False):
            return False
        return bool(event.thinking_content)
    if event.type == "tool_use":
        return bool(event.tool_use)
    return True


def replace_model_id(payload: Dict[str, Any], model_id: str) -> Dict[str, Any]:
    """
    Return a copy of a Kiro payload that targets another model.

    Only the current message's ``modelId`` changes. History entries keep their
    original ``modelId``, as they would in a conversation where the user
    switched models. ``additionalModelRequestFields`` (reasoning effort) is kept
    only if the new model accepts it. Replayed reasoning (``reasoningContent``)
    is dropped: it is signed for the primary model.

    Args:
        payload: Original Kiro payload (not modified).
        model_id: Kiro model id for the copy.

    Returns:
        The new payload.

    Raises:
        ValueError: If the payload has no current user message.
    """
    state = payload.get("conversationState")
    current = state.get("currentMessage") if isinstance(state, dict) else None
    message = current.get("userInputMessage") if isinstance(current, dict) else None
    if not isinstance(message, dict):
        raise ValueError("Cannot switch models: payload has no current user message")

    new_payload = dict(payload)
    new_state = dict(state)
    new_message = dict(message)
    new_message["modelId"] = model_id
    new_state["currentMessage"] = {**current, "userInputMessage": new_message}
    new_payload["conversationState"] = new_state

    if "additionalModelRequestFields" in new_payload and not client_profile.model_supports_effort(model_id):
        del new_payload["additionalModelRequestFields"]

    history = state.get("history")
    if isinstance(history, list):
        new_state["history"] = [_without_reasoning(entry) for entry in history]
    return new_payload


def _without_reasoning(entry: Any) -> Any:
    """
    Return a history entry without replayed reasoning, copying only when needed.

    Args:
        entry: A Kiro history entry.

    Returns:
        The same entry, or a copy whose assistant message has no ``reasoningContent``.
    """
    message = entry.get("assistantResponseMessage") if isinstance(entry, dict) else None
    if not isinstance(message, dict) or "reasoningContent" not in message:
        return entry
    stripped = {key: value for key, value in message.items() if key != "reasoningContent"}
    return {**entry, "assistantResponseMessage": stripped}


async def _close_quietly(response: httpx.Response) -> None:
    """
    Close an upstream response, ignoring transport errors.

    Args:
        response: Response to close.
    """
    try:
        await response.aclose()
    except (httpx.HTTPError, RuntimeError) as error:
        logger.debug(f"Error closing refused response: {type(error).__name__}: {error}")


async def _read_error_text(response: httpx.Response) -> str:
    """
    Read a non-200 fallback response body defensively.

    Args:
        response: Upstream response with a non-200 status.

    Returns:
        Decoded body text, or a placeholder when it cannot be read.
    """
    try:
        return (await response.aread()).decode("utf-8", errors="replace")
    except (httpx.HTTPError, httpx.StreamError, RuntimeError) as error:
        return f"(unreadable error body: {type(error).__name__})"


async def _open_next_model(session: RefusalFallbackSession) -> Optional[httpx.Response]:
    """
    Open an HTTP 200 response from the next fallback model that answers.

    Models whose request fails (non-200, or a transport error after the client's
    own retries) are skipped and stay marked as attempted.

    Args:
        session: Fallback session for this request.

    Returns:
        An HTTP 200 streaming response, or None when no model is left.
    """
    while True:
        model_id = session.next_model()
        if model_id is None:
            return None
        logger.warning(f"Refusal fallback: retrying the request with {model_id}")
        note_retry()
        try:
            candidate = await session.request(model_id)
        except HTTPException as error:
            logger.error(f"Refusal fallback: request with {model_id} failed (HTTP {error.status_code})")
            continue
        if candidate.status_code == 200:
            return candidate
        error_text = await _read_error_text(candidate)
        await _close_quietly(candidate)
        logger.error(
            f"Refusal fallback: {model_id} returned HTTP {candidate.status_code}: {error_text[:200]}"
        )


async def iter_with_refusal_fallback(
    response: httpx.Response,
    session: RefusalFallbackSession,
    iterate: EventIterator,
) -> AsyncGenerator[Any, None]:
    """
    Yield Kiro events, switching models while a response is refused before any output.

    ``response`` always comes from the primary model: first-token retries and
    non-streaming re-collection re-send the original payload, and each of them
    starts a fresh pass through the chain.

    The primary response is passed on unchanged unless it is refused before any
    output. A fallback response is passed on only once it produces output; a
    fallback that is refused, ends empty, times out or fails before any output
    moves on to the next model. When no model answers, the primary model's
    refusal is passed on, exactly as without fallback.

    The caller owns ``response`` (the initial one). Responses opened here for
    fallback models are closed here.

    Args:
        response: Initial upstream HTTP 200 response (primary model).
        session: Fallback session for this request.
        iterate: Event iterator for one response (``iter_kiro_events`` with the
            web_search session and parser already bound). It reads
            ``session.active_model`` to know which model the response is from.

    Yields:
        Kiro events of the response that is finally passed on.

    Raises:
        FirstTokenTimeoutError: From the primary response (outer retry applies).
        UpstreamStreamError: From the primary response, or from any response
            after its output was passed on.
    """
    session.active_model = session.primary_model
    session.attempted = [session.primary_model]
    current: Optional[httpx.Response] = response
    owned: Optional[httpx.Response] = None
    primary_refusal: List[Any] = []
    try:
        while current is not None:
            is_primary = current is response
            held: List[Any] = []
            released = False
            refused = False
            events = iterate(current)
            try:
                async for event in events:
                    if released:
                        yield event
                        continue
                    held.append(event)
                    if event.type == "refusal":
                        refused = True
                    elif is_output_event(event):
                        released = True
                        for held_event in held:
                            yield held_event
                        held = []
            except (FirstTokenTimeoutError, UpstreamStreamError) as error:
                if is_primary or released:
                    raise
                logger.warning(
                    f"Refusal fallback: {session.active_model} failed before any output: "
                    f"[{type(error).__name__}] {error}"
                )
            finally:
                aclose = getattr(events, "aclose", None)
                if aclose is not None:
                    await aclose()

            if released:
                if not is_primary:
                    logger.info(
                        f"Refusal fallback: answered by {session.active_model} "
                        f"(requested {session.primary_model})"
                    )
                return
            if is_primary:
                if not refused:
                    # No output and no refusal: pass on what it produced, as before.
                    for held_event in held:
                        yield held_event
                    return
                primary_refusal = held
                logger.warning(
                    f"Refusal fallback: {session.primary_model} refused before any output"
                )
            elif refused:
                logger.warning(f"Refusal fallback: {session.active_model} also refused")
            else:
                logger.warning(f"Refusal fallback: {session.active_model} returned no output")

            if owned is not None:
                await _close_quietly(owned)
                owned = None
            current = owned = await _open_next_model(session)

        logger.warning(
            f"Refusal fallback: no model answered (tried {', '.join(session.attempted)}); "
            f"passing the refusal on"
        )
        for held_event in primary_refusal:
            yield held_event
    finally:
        if owned is not None:
            await _close_quietly(owned)
