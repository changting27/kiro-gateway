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
Account error classification for failover logic.

Classifies Kiro API errors into two categories:
- FATAL: Error in the request itself → return to client immediately
- RECOVERABLE: Error with the account → try next account

This enables intelligent failover that doesn't waste time retrying
requests that will fail on all accounts.
"""

import re
from enum import Enum
from typing import Optional

import httpx

from kiro.kiro_errors import QUOTA_EXCEEDED_REASONS, UPSTREAM_INTERMEDIARY_REASON


class ErrorType(Enum):
    """
    Type of error for failover decision.
    
    FATAL: Error in the request itself (bad payload, context overflow, etc.)
           Should be returned to client immediately without trying other accounts.
    
    RECOVERABLE: Error with the account (expired token, rate limit, quota exceeded)
                Should try next available account.
    """
    FATAL = "fatal"
    RECOVERABLE = "recoverable"


# Reason recorded when an account's credentials cannot produce an access token
# (e.g. the refresh token was revoked: AWS SSO OIDC ``invalid_grant``).
ACCOUNT_AUTH_FAILURE_REASON: str = "ACCOUNT_AUTH_FAILED"

# Status recorded for that failure (no upstream response exists): the account's
# credentials are rejected, like an upstream 401.
ACCOUNT_AUTH_FAILURE_STATUS: int = 401

# Status returned to the client when no account can authenticate: the gateway
# cannot serve the request until credentials are renewed.
ACCOUNT_AUTH_FAILURE_CLIENT_STATUS: int = 503


# Shape of an OIDC error code (RFC 6749 section 5.2), e.g. "invalid_grant"
_OIDC_ERROR_CODE_RE = re.compile(r"^[a-z_]{1,64}$")


class AccountAuthError(ValueError):
    """
    Raised when an account's credentials cannot produce a usable access token.

    The failure belongs to the account, not to the request, so callers with
    several accounts fail over to the next one. Subclasses ValueError, which
    the auth layer raised for these failures before, so existing handlers keep
    working.

    Attributes:
        error_code: The OIDC ``error`` field of the rejected refresh (for
            example ``invalid_grant``), or None when unknown.
    """

    def __init__(self, message: str, error_code: Optional[str] = None) -> None:
        """
        Args:
            message: Safe, user-facing description of the failure.
            error_code: OIDC error code of the rejected refresh, if known.
        """
        super().__init__(message)
        self.error_code = error_code


def oidc_error_code(exc: BaseException) -> Optional[str]:
    """
    Read the OIDC error code of a rejected token refresh.

    Looks at ``exc`` and then ``exc.__cause__`` and takes the first
    ``httpx.HTTPStatusError``. Never raises.

    Args:
        exc: The error raised while obtaining or refreshing a token.

    Returns:
        The response body's ``"error"`` value when it matches ``^[a-z_]{1,64}$``,
        otherwise None.
    """
    for candidate in (exc, exc.__cause__):
        if isinstance(candidate, httpx.HTTPStatusError):
            try:
                body = candidate.response.json()
            except (ValueError, httpx.ResponseNotRead):
                # ValueError covers json.JSONDecodeError and UnicodeDecodeError
                return None
            code = body.get("error") if isinstance(body, dict) else None
            if isinstance(code, str) and _OIDC_ERROR_CODE_RE.match(code):
                return code
            return None
    return None


def classify_error(
    status_code: int,
    reason: Optional[str],
    is_quota_exceeded: bool = False,
) -> ErrorType:
    """
    Classify Kiro API error for failover decision.
    
    Determines whether an error is account-specific (RECOVERABLE) or
    request-specific (FATAL) based on HTTP status code and error reason.

    Rules are checked in this order: the intermediary rule, then the quota
    rule, then the status-code rules below.
    
    RECOVERABLE errors (try next account):
    - Any status + quota exhausted: is_quota_exceeded is True or the reason is
      in QUOTA_EXCEEDED_REASONS (e.g. 400 + OVERAGE_REQUEST_LIMIT_EXCEEDED)
    - 400 + INVALID_MODEL_ID: Could be invalid model or insufficient subscription
    - 402: Payment required (monthly quota exceeded, billing issues)
    - 403: Token expired/invalid
    - 429: Rate limit exceeded
    
    FATAL errors (return to client immediately):
    - Any status + UPSTREAM_INTERMEDIARY: a network intermediary, not Kiro,
      rejected the request; every account shares that network path
    - 400 + CONTENT_LENGTH_EXCEEDS_THRESHOLD: Context overflow
    - 400 + other/null reason: Malformed request
    - 422: Validation error
    - 5xx: Kiro API server error
    
    Args:
        status_code: HTTP status code from Kiro API
        reason: Error reason from Kiro API response (may be None)
        is_quota_exceeded: True when the parsed error marks the account's quota
            as exhausted (see KiroErrorInfo.is_quota_exceeded)
    
    Returns:
        ErrorType.RECOVERABLE if should try next account
        ErrorType.FATAL if should return error to client
    
    Examples:
        >>> classify_error(400, "OVERAGE_REQUEST_LIMIT_EXCEEDED")
        ErrorType.RECOVERABLE
        >>> classify_error(400, "UNKNOWN", is_quota_exceeded=True)
        ErrorType.RECOVERABLE
        >>> classify_error(400, "INVALID_MODEL_ID")
        ErrorType.RECOVERABLE
        >>> classify_error(402, "MONTHLY_REQUEST_COUNT")
        ErrorType.RECOVERABLE
        >>> classify_error(403, None)
        ErrorType.RECOVERABLE
        >>> classify_error(429, None)
        ErrorType.RECOVERABLE
        >>> classify_error(400, "CONTENT_LENGTH_EXCEEDS_THRESHOLD")
        ErrorType.FATAL
        >>> classify_error(400, None)
        ErrorType.FATAL
        >>> classify_error(400, "UPSTREAM_INTERMEDIARY", is_quota_exceeded=True)
        ErrorType.FATAL
        >>> classify_error(422, None)
        ErrorType.FATAL
        >>> classify_error(500, None)
        ErrorType.FATAL
    """
    # FATAL: A network intermediary (not Kiro) produced this response. All
    # accounts share the same network path, so failover cannot help, and the
    # account is healthy, so it must not be penalized by the circuit breaker.
    if reason == UPSTREAM_INTERMEDIARY_REASON:
        return ErrorType.FATAL

    # RECOVERABLE: This account's quota is exhausted. Kiro returns 400 +
    # OVERAGE_REQUEST_LIMIT_EXCEEDED, which would otherwise hit the generic 400
    # FATAL branch below; other accounts may still have quota left.
    # isinstance guard: a malformed non-string reason must not raise TypeError.
    if is_quota_exceeded or (isinstance(reason, str) and reason in QUOTA_EXCEEDED_REASONS):
        return ErrorType.RECOVERABLE

    # RECOVERABLE: Payment required (quota/billing issues)
    # Kiro API returns 402 for MONTHLY_REQUEST_COUNT
    if status_code == 402:
        return ErrorType.RECOVERABLE
    
    # RECOVERABLE: Token expired/invalid
    if status_code == 403:
        return ErrorType.RECOVERABLE
    
    # RECOVERABLE: Rate limit exceeded
    if status_code == 429:
        return ErrorType.RECOVERABLE
    
    # 400 errors - depends on reason
    if status_code == 400:
        
        # RECOVERABLE: Model not available on this account (subscription level)
        # Different accounts may have different model access based on their subscription
        if reason == "INVALID_MODEL_ID":
            return ErrorType.RECOVERABLE
        
        # FATAL: Context overflow - will fail on all accounts
        if reason == "CONTENT_LENGTH_EXCEEDS_THRESHOLD":
            return ErrorType.FATAL
        
        # FATAL: Generic bad request (malformed payload, validation error)
        # This includes "Improperly formed request" with null/missing reason
        return ErrorType.FATAL
    
    # FATAL: Validation error (malformed request)
    if status_code == 422:
        return ErrorType.FATAL
    
    # FATAL: Server errors (5xx)
    # Note: 503 could be temporary, but we classify as FATAL for simplicity
    # Retrying on different accounts won't help if Kiro API is down
    if 500 <= status_code < 600:
        return ErrorType.FATAL
    
    # Default: treat unknown errors as FATAL to avoid wasting retries
    return ErrorType.FATAL
