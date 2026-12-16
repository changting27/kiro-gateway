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
AWS SSO OIDC client for a device-code login.

``OidcClient`` makes the three AWS SSO OIDC calls (RegisterClient,
StartDeviceAuthorization, CreateToken) and turns their answers into the
``ClientRegistration``, ``DeviceAuthorization`` and ``TokenSet`` dataclasses.
A failed call raises ``DeviceAuthError``; CreateToken also raises
``AuthorizationPending`` or ``SlowDown`` while the user is still signing in.

No log line, exception message or repr in this module contains a user code,
device code, token, client id or client secret.
"""

import asyncio
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Optional

import httpx

from kiro import config as kiro_config

OIDC_SCOPES = (
    "codewhisperer:completions",
    "codewhisperer:analysis",
    "codewhisperer:conversations",
)
CLIENT_NAME = "kiro-gateway"
DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"

# DeviceAuthError.code values set by OidcClient (besides OIDC error codes)
CODE_NETWORK = "network"
CODE_SERVER_ERROR = "server_error"
CODE_INVALID_RESPONSE = "invalid_response"
CODE_ACCESS_DENIED = "access_denied"
CODE_EXPIRED_TOKEN = "expired_token"
CODE_INVALID_GRANT = "invalid_grant"
_CODE_PENDING = "authorization_pending"
_CODE_SLOW_DOWN = "slow_down"

DEFAULT_POLL_INTERVAL = 5
_HTTP_TIMEOUT_SECONDS = 30
# Shortest time limit of a CreateToken call close to (or past) the code's expiry: per HTTP
# phase and for the whole call
_MIN_TOKEN_TIMEOUT_SECONDS = 1
# An OIDC error code is copied into messages and flow state only in this shape
_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
# 9999-12-31T23:59:59Z: the last moment the database timestamp format can hold
_MAX_TIMESTAMP = 253402300799.0


class DeviceAuthError(RuntimeError):
    """
    An AWS sign-in call failed.

    The message names the operation and the code only; it never contains a
    secret, a device code or a token.

    Attributes:
        code: "access_denied", "expired_token", "network", "server_error",
            "invalid_response", or another OIDC ``error`` value.
    """

    def __init__(self, code: str, message: str) -> None:
        """
        Args:
            code: Error code (see the class attributes).
            message: Safe, user-facing description.
        """
        super().__init__(message)
        self.code = code


class AuthorizationPending(Exception):
    """CreateToken: the user has not finished signing in yet."""


class SlowDown(Exception):
    """CreateToken: polling too fast; wait longer between calls."""


@dataclass(frozen=True)
class ClientRegistration:
    """
    An OIDC client registered for one login.

    Attributes:
        client_id: Client id (hidden from repr).
        client_secret: Client secret (hidden from repr).
        expires_at: Unix time when the registration expires.
    """

    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    expires_at: float


@dataclass(frozen=True)
class DeviceAuthorization:
    """
    A started device authorization.

    Attributes:
        device_code: Code the gateway polls with (hidden from repr).
        user_code: Code the user confirms in the browser (hidden from repr).
        verification_uri: Page where the user signs in.
        verification_uri_complete: That page with the user code filled in, or None.
        expires_at: Unix time when the device code expires.
        interval: Seconds between CreateToken calls.
    """

    device_code: str = field(repr=False)
    user_code: str = field(repr=False)
    verification_uri: str
    verification_uri_complete: Optional[str] = field(repr=False)
    expires_at: float
    interval: int


@dataclass(frozen=True)
class TokenSet:
    """
    Tokens of a finished login.

    Attributes:
        access_token: Access token (hidden from repr).
        refresh_token: Refresh token (hidden from repr).
        expires_at: Unix time when the access token expires.
    """

    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float


# Sends a JSON POST: (url, body, timeout in seconds) -> response
PostJson = Callable[[str, Dict[str, Any], float], Awaitable[httpx.Response]]


async def _default_post(url: str, body: Dict[str, Any], timeout: float) -> httpx.Response:
    """
    POST a JSON body with a new client, the same way the token refresh does.

    Args:
        url: Endpoint URL.
        body: JSON body (contains secrets; never logged).
        timeout: HTTP timeout in seconds.

    Returns:
        The HTTP response.

    Raises:
        httpx.RequestError: When no usable response arrived.
    """
    async with httpx.AsyncClient(
        timeout=timeout,
        verify=kiro_config.SSL_VERIFY,  # process-scoped extra CA trust (see config.get_ssl_verify)
    ) as client:
        return await client.post(url, json=body, headers={"Content-Type": "application/json"})


def _invalid(operation: str, problem: str) -> DeviceAuthError:
    """
    Args:
        operation: AWS call name, e.g. "CreateToken".
        problem: What was wrong (no response values).

    Returns:
        An invalid_response error.
    """
    return DeviceAuthError(
        CODE_INVALID_RESPONSE, f"AWS {operation} returned an unexpected answer ({problem})"
    )


def _json_object(response: httpx.Response, operation: str) -> Dict[str, Any]:
    """
    Args:
        response: HTTP response.
        operation: AWS call name.

    Returns:
        The body as a JSON object.

    Raises:
        DeviceAuthError: invalid_response when the body is not a JSON object.
    """
    try:
        data = response.json()
    except (ValueError, UnicodeDecodeError):
        raise _invalid(operation, "not JSON") from None
    if not isinstance(data, dict):
        raise _invalid(operation, "not a JSON object")
    return data


def _text(data: Dict[str, Any], key: str, operation: str) -> str:
    """
    Args:
        data: Response object.
        key: Field name.
        operation: AWS call name.

    Returns:
        The field's non-empty text.

    Raises:
        DeviceAuthError: invalid_response when missing, empty or not text.
    """
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise _invalid(operation, f"missing {key}")
    return value


def _seconds(data: Dict[str, Any], key: str, operation: str) -> float:
    """
    Args:
        data: Response object.
        key: Field name of a time value in seconds.
        operation: AWS call name.

    Returns:
        The value (an int or float, not a bool), finite and not negative.

    Raises:
        DeviceAuthError: invalid_response otherwise.
    """
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid(operation, f"missing {key}")
    if not math.isfinite(value) or value < 0:
        raise _invalid(operation, f"{key} out of range")
    return float(value)


def _timestamp(value: float, key: str, operation: str) -> float:
    """
    Args:
        value: Unix time computed from a response.
        key: Field it came from.
        operation: AWS call name.

    Returns:
        The value, when the database timestamp format can hold it.

    Raises:
        DeviceAuthError: invalid_response otherwise.
    """
    if value > _MAX_TIMESTAMP:
        raise _invalid(operation, f"{key} out of range")
    return value


def _https_url(value: object) -> Optional[str]:
    """
    Args:
        value: Candidate URL from a response.

    Returns:
        The URL if it is an https URL with a host, else None.
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = httpx.URL(value)
    except (httpx.InvalidURL, TypeError, ValueError):
        return None
    return value if parsed.scheme == "https" and parsed.host else None


def _register_body() -> Dict[str, Any]:
    """
    Returns:
        The RegisterClient body (a public client with the device-code scopes).
    """
    return {"clientName": CLIENT_NAME, "clientType": "public", "scopes": list(OIDC_SCOPES)}


def _device_authorization_body(registration: ClientRegistration, start_url: str) -> Dict[str, Any]:
    """
    Args:
        registration: The login's client.
        start_url: IAM Identity Center start URL.

    Returns:
        The StartDeviceAuthorization body.
    """
    return {
        "clientId": registration.client_id,
        "clientSecret": registration.client_secret,
        "startUrl": start_url,
    }


def _device_token_body(registration: ClientRegistration, device_code: str) -> Dict[str, Any]:
    """
    Args:
        registration: The login's client.
        device_code: Device code from StartDeviceAuthorization.

    Returns:
        The CreateToken body for the device-code grant.
    """
    return {
        "clientId": registration.client_id,
        "clientSecret": registration.client_secret,
        "grantType": DEVICE_GRANT_TYPE,
        "deviceCode": device_code,
    }


class OidcClient:
    """Client for the three AWS SSO OIDC calls of a device-code login."""

    def __init__(
        self,
        region: str,
        *,
        post: Optional[PostJson] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """
        Args:
            region: IAM Identity Center region.
            post: Sends a JSON POST; the default opens one httpx client per call.
            clock: Time source for expiry times.
        """
        self._base_url = f"https://oidc.{region}.amazonaws.com"
        self._post = post or _default_post
        self._clock = clock

    async def _call(
        self,
        path: str,
        body: Dict[str, Any],
        operation: str,
        timeout: float = _HTTP_TIMEOUT_SECONDS,
    ) -> Dict[str, Any]:
        """
        POST to one endpoint and return a successful answer.

        Args:
            path: Endpoint path, e.g. "/token".
            body: JSON body.
            operation: AWS call name for messages.
            timeout: HTTP timeout in seconds.

        Returns:
            The JSON object of a 2xx answer.

        Raises:
            DeviceAuthError: network (any httpx.RequestError), server_error (5xx),
                the OIDC ``error`` of a 4xx, or invalid_response.
        """
        try:
            response = await self._post(f"{self._base_url}{path}", body, timeout)
        except httpx.RequestError as e:
            # Every failure to get an answer (transport, decoding, redirects) is network
            raise DeviceAuthError(
                CODE_NETWORK, f"AWS {operation} could not be reached ({type(e).__name__})"
            ) from None
        status = response.status_code
        if status >= 500:
            raise DeviceAuthError(CODE_SERVER_ERROR, f"AWS {operation} failed (HTTP {status})")
        if 400 <= status < 500:
            code = _json_object(response, operation).get("error")
            if not isinstance(code, str) or not _ERROR_CODE_RE.match(code):
                raise _invalid(operation, f"HTTP {status} without an error code")
            raise DeviceAuthError(code, f"AWS {operation} was refused ({code})")
        if not 200 <= status < 300:
            raise _invalid(operation, f"HTTP {status}")
        return _json_object(response, operation)

    async def register_client(self) -> ClientRegistration:
        """
        Register a public client for one login (RegisterClient).

        Returns:
            The registration.

        Raises:
            DeviceAuthError: When the call fails or the answer is unusable.
        """
        operation = "RegisterClient"
        data = await self._call("/client/register", _register_body(), operation)
        expires_at = _timestamp(
            _seconds(data, "clientSecretExpiresAt", operation), "clientSecretExpiresAt", operation
        )
        return ClientRegistration(
            client_id=_text(data, "clientId", operation),
            client_secret=_text(data, "clientSecret", operation),
            expires_at=expires_at,
        )

    async def start_device_authorization(
        self, registration: ClientRegistration, start_url: str
    ) -> DeviceAuthorization:
        """
        Start a device authorization (StartDeviceAuthorization).

        Args:
            registration: The login's client.
            start_url: IAM Identity Center start URL.

        Returns:
            The device and user codes and where the user signs in.

        Raises:
            DeviceAuthError: When the call fails or the answer is unusable
                (including a verificationUri that is not https).
        """
        operation = "StartDeviceAuthorization"
        data = await self._call(
            "/device_authorization", _device_authorization_body(registration, start_url), operation
        )
        verification_uri = _https_url(data.get("verificationUri"))
        if verification_uri is None:
            raise _invalid(operation, "verificationUri is not an https URL")
        interval = data.get("interval", DEFAULT_POLL_INTERVAL)
        if isinstance(interval, bool) or not isinstance(interval, int) or interval < 1:
            raise _invalid(operation, "interval out of range")
        expires_in = _seconds(data, "expiresIn", operation)
        return DeviceAuthorization(
            device_code=_text(data, "deviceCode", operation),
            user_code=_text(data, "userCode", operation),
            verification_uri=verification_uri,
            verification_uri_complete=_https_url(data.get("verificationUriComplete")),
            expires_at=_timestamp(self._clock() + expires_in, "expiresIn", operation),
            interval=interval,
        )

    async def create_token(
        self,
        registration: ClientRegistration,
        device_code: str,
        *,
        expires_at: Optional[float] = None,
    ) -> TokenSet:
        """
        Ask for the login's tokens (CreateToken with the device-code grant).

        With ``expires_at`` the HTTP timeout is ``min(30, max(1, expires_at -
        now))`` seconds; without it, 30 seconds. httpx applies the timeout per
        phase (connect, write, each read, pool wait). With ``expires_at`` the
        whole call is also bounded: it is cancelled after ``max(1, expires_at -
        now)`` seconds, so it ends at most about a second after the device
        code's expiry, and that cut-off raises the same ``network``
        DeviceAuthError as a failed connection.

        Args:
            registration: The login's client.
            device_code: Device code from StartDeviceAuthorization.
            expires_at: Unix time when the device code expires, or None.

        Returns:
            The tokens.

        Raises:
            AuthorizationPending: The user has not finished signing in.
            SlowDown: Poll less often.
            DeviceAuthError: Any other failure.
        """
        operation = "CreateToken"
        timeout: float = _HTTP_TIMEOUT_SECONDS
        bound: Optional[float] = None
        if expires_at is not None:
            bound = max(_MIN_TOKEN_TIMEOUT_SECONDS, expires_at - self._clock())
            timeout = min(_HTTP_TIMEOUT_SECONDS, bound)
        try:
            request = self._call(
                "/token", _device_token_body(registration, device_code), operation, timeout
            )
            if bound is None:
                data = await request
            else:
                try:
                    data = await asyncio.wait_for(request, bound)
                except asyncio.TimeoutError:
                    raise DeviceAuthError(
                        CODE_NETWORK, f"AWS {operation} did not answer before the device code expired"
                    ) from None
        except DeviceAuthError as e:
            if e.code == _CODE_PENDING:
                raise AuthorizationPending("Sign-in not finished yet") from None
            if e.code == _CODE_SLOW_DOWN:
                raise SlowDown("Polling too fast") from None
            raise
        expires_in = _seconds(data, "expiresIn", operation)
        return TokenSet(
            access_token=_text(data, "accessToken", operation),
            refresh_token=_text(data, "refreshToken", operation),
            expires_at=_timestamp(self._clock() + expires_in, "expiresIn", operation),
        )
