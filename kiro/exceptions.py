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
Exception handlers for Kiro Gateway.

Contains functions for handling validation errors and other exceptions
in a JSON-serialization compatible format.
"""

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from loguru import logger

from kiro.platform.active import get_active_runtime
from kiro.platform.labels import route_label

# Paths of the platform JSON APIs, which use the {"error", "message"} shape.
PLATFORM_API_PREFIX = "/api/"

# Longest field path echoed in a platform validation message; extra field
# names come from the caller.
_MAX_FIELD_PATH_LENGTH = 64

# Named instead of an extra (forbidden) key: the key came from the caller and
# is echoed neither in the response nor in the log.
_UNKNOWN_FIELD = "(unknown field)"

# Fixed reasons for platform validation errors, by pydantic error type.
# Pydantic's own msg is never shown: for value_error, union_tag_invalid and
# similar types it quotes the submitted value.
_FIXED_REASONS: Dict[str, str] = {
    "missing": "Required",
    "extra_forbidden": "Not allowed",
    "finite_number": "Must be a finite number",
    "int_from_float": "Wrong type",
    "string_too_short": "Too short",
    "string_too_long": "Too long",
    "too_short": "Too few items",
    "too_long": "Too many items",
    "greater_than": "Too small",
    "greater_than_equal": "Too small",
    "less_than": "Too large",
    "less_than_equal": "Too large",
}

# Reasons that state a schema limit, by error type: (template, ctx key). The
# limit comes from the route's model, never from the input, and is used only
# when it is a plain number.
_LIMIT_REASONS: Dict[str, Tuple[str, str]] = {
    "string_too_short": ("At least {} characters", "min_length"),
    "string_too_long": ("At most {} characters", "max_length"),
    "too_short": ("At least {} items", "min_length"),
    "too_long": ("At most {} items", "max_length"),
    "greater_than": ("Must be greater than {}", "gt"),
    "greater_than_equal": ("Must be at least {}", "ge"),
    "less_than": ("Must be less than {}", "lt"),
    "less_than_equal": ("Must be at most {}", "le"),
}

_WRONG_TYPE_REASON = "Wrong type"
_GENERIC_REASON = "Invalid value"


def sanitize_validation_errors(errors: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Converts validation errors to JSON-serializable format.
    
    Pydantic may include bytes objects in the 'input' field, which
    are not JSON-serializable. This function converts them to strings.
    
    Args:
        errors: List of validation errors from Pydantic
    
    Returns:
        List of errors with bytes converted to strings
    """
    sanitized = []
    for error in errors:
        sanitized_error = {}
        for key, value in error.items():
            if isinstance(value, bytes):
                # Convert bytes to string
                sanitized_error[key] = value.decode("utf-8", errors="replace")
            elif isinstance(value, (list, tuple)):
                # Recursively process lists
                sanitized_error[key] = [
                    v.decode("utf-8", errors="replace") if isinstance(v, bytes) else v
                    for v in value
                ]
            else:
                sanitized_error[key] = value
        sanitized.append(sanitized_error)
    return sanitized


def _field_path(loc: Sequence[Any]) -> str:
    """
    Name the field of a validation error without the "body" prefix.

    Args:
        loc: The error's location, e.g. ("body", "secret").

    Returns:
        Dotted field path such as "secret", or "body" for the body itself,
        cut to _MAX_FIELD_PATH_LENGTH characters.
    """
    parts = [str(part) for part in loc]
    if parts and parts[0] == "body":
        parts = parts[1:]
    return (".".join(parts) or "body")[:_MAX_FIELD_PATH_LENGTH]


def _error_field(error: Dict[str, Any]) -> str:
    """
    Name the field of one validation error for the response and the log.

    Args:
        error: One entry of RequestValidationError.errors().

    Returns:
        The field path (_field_path); for extra_forbidden its last part, the
        caller's own key, is replaced by _UNKNOWN_FIELD.
    """
    loc = list(error.get("loc", ()))
    if error.get("type") == "extra_forbidden" and loc:
        loc[-1] = _UNKNOWN_FIELD
    return _field_path(loc)


def _limit_text(value: Any) -> Optional[str]:
    """
    Render a schema limit from a validation error's ctx.

    Args:
        value: The ctx value, e.g. the max_length of a field.

    Returns:
        The number as text, or None when the value is not a finite plain number.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        if value.is_integer():
            return str(int(value))
    return str(value)


def _fixed_reason(error: Dict[str, Any]) -> str:
    """
    Pick the gateway's fixed reason for one pydantic validation error.

    Args:
        error: One entry of RequestValidationError.errors().

    Returns:
        A reason chosen by the error type alone (plus a numeric schema limit
        for length and bound errors); never pydantic's msg or any input.
    """
    error_type = str(error.get("type", ""))
    limit = _LIMIT_REASONS.get(error_type)
    if limit is not None:
        ctx = error.get("ctx")
        text = _limit_text(ctx.get(limit[1])) if isinstance(ctx, dict) else None
        if text is not None:
            return limit[0].format(text)
    if error_type in _FIXED_REASONS:
        return _FIXED_REASONS[error_type]
    if error_type.endswith(("_type", "_parsing")):
        return _WRONG_TYPE_REASON
    return _GENERIC_REASON


def _platform_validation_response(request: Request, exc: RequestValidationError) -> JSONResponse:
    """
    Answer a validation error on a platform API without echoing input.

    The body and the submitted values appear neither in the response nor in
    the log (a mistyped admin secret must not reach the log), and the debug
    log is not flushed. With the platform off the route is a plain 404.

    Args:
        request: The request.
        exc: The validation error.

    Returns:
        400 {"error": "invalid_input", "message": "<field>: <reason>"} for the
        first error, with a fixed reason per error type (_fixed_reason) and
        "(unknown field)" for an extra key (_error_field), or 404 not_found
        when the platform is off.
    """
    if get_active_runtime() is None:
        return JSONResponse({"error": "not_found", "message": "Not found."}, status_code=404)
    errors = exc.errors()
    summary = ", ".join(
        f"{_error_field(error)} ({error.get('type', 'unknown')})" for error in errors
    )
    logger.warning(f"Invalid input to {route_label(request)}: {summary or 'no details'}")
    if not errors:
        message = "body: Invalid request"
    elif errors[0].get("type") == "json_invalid":
        message = "body: Invalid JSON"
    else:
        first = errors[0]
        message = f"{_error_field(first)}: {_fixed_reason(first)}"
    return JSONResponse({"error": "invalid_input", "message": message}, status_code=400)


async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """
    Pydantic validation error handler.
    
    Logs error details and returns an informative response.
    Correctly handles bytes objects in errors by converting them to strings.
    Also flushes debug logs for validation errors when DEBUG_MODE is enabled.
    Platform API paths (PLATFORM_API_PREFIX) get a 400 in the platform error
    shape instead, without the body or any submitted value.
    
    Args:
        request: FastAPI Request object
        exc: Validation exception from Pydantic
    
    Returns:
        JSONResponse with error details and status 422, or the platform
        response for platform API paths
    """
    if str(request.url.path).startswith(PLATFORM_API_PREFIX):
        return _platform_validation_response(request, exc)
    body = await request.body()
    body_str = body.decode("utf-8", errors="replace")
    
    # Sanitize errors for JSON serialization
    sanitized_errors = sanitize_validation_errors(exc.errors())
    
    logger.error(f"Validation error (422): {sanitized_errors}")
    # Log body at DEBUG level to avoid cluttering console with potentially large payloads
    # logger.debug(f"Request body: {body_str[:500]}...")
    
    # Flush debug logs for validation errors
    # This is called AFTER middleware has initialized debug logging,
    # so all app logs during request processing will be captured
    try:
        from kiro.debug_logger import debug_logger
        if debug_logger:
            error_message = f"Validation error: {sanitized_errors}"
            debug_logger.flush_on_error(422, error_message)
    except ImportError:
        pass  # debug_logger not available
    
    return JSONResponse(
        status_code=422,
        content={"detail": sanitized_errors, "body": body_str[:500]},
    )