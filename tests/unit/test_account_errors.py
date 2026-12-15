# -*- coding: utf-8 -*-

"""
Tests for kiro/account_errors.py - Error classification for failover logic.

Tests the classify_error() function that determines whether an error is:
- FATAL: Error in the request itself → return to client immediately
- RECOVERABLE: Error with the account → try next account
"""

import pytest
from kiro.account_errors import classify_error, ErrorType


class TestClassifyErrorRecoverable:
    """
    Tests for RECOVERABLE errors (account-specific issues).
    
    These errors should trigger failover to the next account.
    """
    
    def test_classify_error_402_recoverable(self):
        """
        Test that 402 (payment required) is classified as RECOVERABLE.
        
        What it does: Verifies 402 status code classification
        Purpose: Monthly quota exceeded should trigger account failover
        """
        print("\n=== Test: 402 Payment Required → RECOVERABLE ===")
        
        # Act
        result = classify_error(status_code=402, reason="MONTHLY_REQUEST_COUNT")
        
        # Assert
        print(f"Classification result: {result}")
        assert result == ErrorType.RECOVERABLE, "402 should be RECOVERABLE (quota exceeded)"
    
    def test_classify_error_402_no_reason_recoverable(self):
        """
        Test that 402 without reason is still RECOVERABLE.
        
        What it does: Verifies 402 classification regardless of reason
        Purpose: Any payment issue is account-specific
        """
        print("\n=== Test: 402 without reason → RECOVERABLE ===")
        
        # Act
        result = classify_error(status_code=402, reason=None)
        
        # Assert
        print(f"Classification result: {result}")
        assert result == ErrorType.RECOVERABLE, "402 should always be RECOVERABLE"
    
    def test_classify_error_403_recoverable(self):
        """
        Test that 403 (token expired) is classified as RECOVERABLE.
        
        What it does: Verifies 403 status code classification
        Purpose: Token expiration is account-specific, should try next account
        """
        print("\n=== Test: 403 Forbidden → RECOVERABLE ===")
        
        # Act
        result = classify_error(status_code=403, reason=None)
        
        # Assert
        print(f"Classification result: {result}")
        assert result == ErrorType.RECOVERABLE, "403 should be RECOVERABLE (token expired)"
    
    def test_classify_error_429_recoverable(self):
        """
        Test that 429 (rate limit) is classified as RECOVERABLE.
        
        What it does: Verifies 429 status code classification
        Purpose: Rate limit is account-specific, should try next account
        """
        print("\n=== Test: 429 Rate Limit → RECOVERABLE ===")
        
        # Act
        result = classify_error(status_code=429, reason=None)
        
        # Assert
        print(f"Classification result: {result}")
        assert result == ErrorType.RECOVERABLE, "429 should be RECOVERABLE (rate limit)"


class TestClassifyErrorFatal:
    """
    Tests for FATAL errors (request-specific issues).
    
    These errors should be returned to client immediately without failover.
    """
    
    def test_classify_error_400_content_length_fatal(self):
        """
        Test that 400 + CONTENT_LENGTH_EXCEEDS_THRESHOLD is FATAL.
        
        What it does: Verifies context overflow classification
        Purpose: Context overflow will fail on all accounts
        """
        print("\n=== Test: 400 + CONTENT_LENGTH_EXCEEDS_THRESHOLD → FATAL ===")
        
        # Act
        result = classify_error(
            status_code=400,
            reason="CONTENT_LENGTH_EXCEEDS_THRESHOLD"
        )
        
        # Assert
        print(f"Classification result: {result}")
        assert result == ErrorType.FATAL, "Context overflow should be FATAL"
    
    def test_classify_error_400_null_reason_fatal(self):
        """
        Test that 400 + reason=None is FATAL.
        
        What it does: Verifies generic bad request classification
        Purpose: "Improperly formed request" is request issue, not account issue
        """
        print("\n=== Test: 400 + reason=None → FATAL ===")
        
        # Act
        result = classify_error(status_code=400, reason=None)
        
        # Assert
        print(f"Classification result: {result}")
        assert result == ErrorType.FATAL, "400 with null reason should be FATAL"
    
    def test_classify_error_400_unknown_reason_fatal(self):
        """
        Test that 400 + unknown reason is FATAL.
        
        What it does: Verifies unknown 400 reason classification
        Purpose: Unknown validation errors are request issues
        """
        print("\n=== Test: 400 + unknown reason → FATAL ===")
        
        # Act
        result = classify_error(status_code=400, reason="UNKNOWN_VALIDATION_ERROR")
        
        # Assert
        print(f"Classification result: {result}")
        assert result == ErrorType.FATAL, "400 with unknown reason should be FATAL"
    
    def test_classify_error_422_fatal(self):
        """
        Test that 422 (validation error) is FATAL.
        
        What it does: Verifies 422 status code classification
        Purpose: Validation errors are request issues, not account issues
        """
        print("\n=== Test: 422 Validation Error → FATAL ===")
        
        # Act
        result = classify_error(status_code=422, reason=None)
        
        # Assert
        print(f"Classification result: {result}")
        assert result == ErrorType.FATAL, "422 should be FATAL (validation error)"
    
    def test_classify_error_500_fatal(self):
        """
        Test that 500 (server error) is FATAL.
        
        What it does: Verifies 5xx status code classification
        Purpose: Kiro API server errors won't be fixed by trying another account
        """
        print("\n=== Test: 500 Server Error → FATAL ===")
        
        # Act
        result = classify_error(status_code=500, reason=None)
        
        # Assert
        print(f"Classification result: {result}")
        assert result == ErrorType.FATAL, "500 should be FATAL (server error)"
    
    def test_classify_error_503_fatal(self):
        """
        Test that 503 (service unavailable) is FATAL.
        
        What it does: Verifies 503 status code classification
        Purpose: Service unavailable affects all accounts
        """
        print("\n=== Test: 503 Service Unavailable → FATAL ===")
        
        # Act
        result = classify_error(status_code=503, reason=None)
        
        # Assert
        print(f"Classification result: {result}")
        assert result == ErrorType.FATAL, "503 should be FATAL (service unavailable)"


class TestClassifyErrorEdgeCases:
    """
    Tests for edge cases and unknown error codes.
    """
    
    def test_classify_error_unknown_status_fatal(self):
        """
        Test that unknown status codes default to FATAL.
        
        What it does: Verifies default classification for unknown codes
        Purpose: Conservative approach - don't waste retries on unknown errors
        """
        print("\n=== Test: Unknown status code → FATAL ===")
        
        # Act
        result = classify_error(status_code=418, reason=None)  # I'm a teapot
        
        # Assert
        print(f"Classification result: {result}")
        assert result == ErrorType.FATAL, "Unknown status codes should default to FATAL"
    
    def test_classify_error_401_fatal(self):
        """
        Test that 401 (unauthorized) is FATAL.
        
        What it does: Verifies 401 classification
        Purpose: 401 is not explicitly handled, should default to FATAL
        """
        print("\n=== Test: 401 Unauthorized → FATAL ===")
        
        # Act
        result = classify_error(status_code=401, reason=None)
        
        # Assert
        print(f"Classification result: {result}")
        assert result == ErrorType.FATAL, "401 should be FATAL (not explicitly RECOVERABLE)"
    
    def test_classify_error_with_reason_string(self):
        """
        Test classification with various reason strings.
        
        What it does: Verifies reason parameter handling
        Purpose: Ensure reason strings are properly evaluated
        """
        print("\n=== Test: Various reason strings ===")
        
        # Test CONTENT_LENGTH_EXCEEDS_THRESHOLD
        result1 = classify_error(400, "CONTENT_LENGTH_EXCEEDS_THRESHOLD")
        print(f"400 + CONTENT_LENGTH: {result1}")
        assert result1 == ErrorType.FATAL
        
        # Test other reason
        result2 = classify_error(400, "SOME_OTHER_REASON")
        print(f"400 + SOME_OTHER_REASON: {result2}")
        assert result2 == ErrorType.FATAL
        
        # Test empty string (treated as truthy)
        result3 = classify_error(400, "")
        print(f"400 + empty string: {result3}")
        assert result3 == ErrorType.FATAL


class TestClassifyErrorComprehensive:
    """
    Comprehensive tests covering all documented error scenarios.
    """
    
    def test_all_recoverable_codes(self):
        """
        Test all RECOVERABLE status codes in one test.
        
        What it does: Batch verification of all RECOVERABLE codes
        Purpose: Ensure complete coverage of account-specific errors
        """
        print("\n=== Test: All RECOVERABLE codes ===")
        
        recoverable_codes = [402, 403, 429]
        
        for code in recoverable_codes:
            result = classify_error(code, None)
            print(f"Status {code}: {result}")
            assert result == ErrorType.RECOVERABLE, f"{code} should be RECOVERABLE"
    
    def test_all_fatal_5xx_codes(self):
        """
        Test that all 5xx codes are FATAL.
        
        What it does: Batch verification of server error codes
        Purpose: Ensure all server errors are classified as FATAL
        """
        print("\n=== Test: All 5xx codes → FATAL ===")
        
        server_error_codes = [500, 501, 502, 503, 504, 505]
        
        for code in server_error_codes:
            result = classify_error(code, None)
            print(f"Status {code}: {result}")
            assert result == ErrorType.FATAL, f"{code} should be FATAL"
    
    def test_400_with_different_reasons(self):
        """
        Test 400 classification with various reason codes.
        
        What it does: Comprehensive 400 reason testing
        Purpose: Verify correct classification based on reason
        """
        print("\n=== Test: 400 with different reasons ===")
        
        # FATAL reasons
        fatal_reasons = [
            "CONTENT_LENGTH_EXCEEDS_THRESHOLD",
            None,
            "UNKNOWN",
            "VALIDATION_ERROR",
            ""
        ]
        
        for reason in fatal_reasons:
            result = classify_error(400, reason)
            print(f"400 + reason={reason}: {result}")
            assert result == ErrorType.FATAL, f"400 + {reason} should be FATAL"


class TestClassifyErrorUpstreamIntermediary:
    """Errors produced by a network intermediary are never account failures."""

    @pytest.mark.parametrize("status_code", [400, 402, 403, 404, 429, 500, 503])
    def test_intermediary_reason_is_fatal_for_any_status(self, status_code):
        """What it does: UPSTREAM_INTERMEDIARY is FATAL regardless of status.

        Purpose: Every account shares the same network path, so failover cannot
        help, and RECOVERABLE would wrongly penalize a healthy account (402/403/
        429 are otherwise RECOVERABLE).
        """
        from kiro.kiro_errors import UPSTREAM_INTERMEDIARY_REASON

        assert classify_error(status_code, UPSTREAM_INTERMEDIARY_REASON) == ErrorType.FATAL

    @pytest.mark.parametrize("status_code", [402, 403, 429])
    def test_kiro_recoverable_statuses_unchanged(self, status_code):
        """What it does: regular Kiro 402/403/429 stay RECOVERABLE.

        Purpose: The intermediary rule must not change Kiro failover behavior.
        """
        assert classify_error(status_code, None) == ErrorType.RECOVERABLE


class TestClassifyErrorQuota:
    """Quota-exhausted accounts are RECOVERABLE so the request fails over."""

    def test_overage_reason_is_recoverable(self):
        """What it does: the real Kiro quota error (400 + OVERAGE_REQUEST_LIMIT_EXCEEDED).

        Purpose: Before this fix it fell into the generic 400 FATAL branch and
        never failed over to another account.
        """
        assert classify_error(400, "OVERAGE_REQUEST_LIMIT_EXCEEDED") == ErrorType.RECOVERABLE

    def test_flag_alone_is_recoverable(self):
        """What it does: a quota __type with no known reason."""
        assert classify_error(400, "UNKNOWN", is_quota_exceeded=True) == ErrorType.RECOVERABLE

    def test_monthly_request_count_402_is_recoverable(self):
        """What it does: the legacy 402 quota error stays RECOVERABLE."""
        assert classify_error(402, "MONTHLY_REQUEST_COUNT") == ErrorType.RECOVERABLE

    @pytest.mark.parametrize("status_code", [400, 500, 422])
    def test_quota_reason_recoverable_for_any_kiro_status(self, status_code):
        """What it does: the quota rule runs before the status rules."""
        assert classify_error(status_code, "MONTHLY_REQUEST_COUNT") == ErrorType.RECOVERABLE
        assert classify_error(status_code, None, is_quota_exceeded=True) == ErrorType.RECOVERABLE

    def test_intermediary_wins_over_quota_flag(self):
        """What it does: the intermediary rule runs before the quota rule.

        Purpose: All accounts share the network path; failover cannot help.
        """
        from kiro.kiro_errors import UPSTREAM_INTERMEDIARY_REASON

        assert (
            classify_error(400, UPSTREAM_INTERMEDIARY_REASON, is_quota_exceeded=True)
            == ErrorType.FATAL
        )

    def test_non_quota_400s_unchanged(self):
        """What it does: regression guard for the existing 400 FATAL branch."""
        assert classify_error(400, None) == ErrorType.FATAL
        assert classify_error(400, "CONTENT_LENGTH_EXCEEDS_THRESHOLD") == ErrorType.FATAL
        assert classify_error(400, "OVERAGE_REQUEST_LIMIT") == ErrorType.FATAL
        assert classify_error(400, "overage_request_limit_exceeded") == ErrorType.FATAL


class TestClassifyErrorNonStringReason:
    """Non-string reasons never crash classification."""

    @pytest.mark.parametrize("reason", [["X"], {"a": 1}, 7], ids=["list", "dict", "int"])
    def test_non_string_reason_400_is_fatal(self, reason):
        """What it does: classify_error(400, <non-str>) is FATAL, not TypeError."""
        assert classify_error(400, reason) == ErrorType.FATAL


def _status_error(response: "httpx.Response") -> "httpx.HTTPStatusError":
    """Build an HTTPStatusError for a refresh response."""
    import httpx

    request = httpx.Request("POST", "https://oidc.us-east-1.amazonaws.com/token")
    response.request = request
    return httpx.HTTPStatusError("refresh rejected", request=request, response=response)


class TestOidcErrorCode:
    """oidc_error_code() reads the OIDC "error" field from a refresh failure."""

    def test_oidc_error_code_from_status_error(self):
        """What it does: an HTTPStatusError with {"error": "invalid_grant"} -> "invalid_grant"."""
        import httpx
        from kiro.account_errors import oidc_error_code

        error = _status_error(httpx.Response(400, json={"error": "invalid_grant"}))

        assert oidc_error_code(error) == "invalid_grant"

    def test_oidc_error_code_from_chained_value_error(self):
        """What it does: a ValueError raised from the status error keeps its code.

        Purpose: the SQLite fallback wraps the HTTPStatusError in a ValueError.
        """
        import httpx
        from kiro.account_errors import oidc_error_code

        cause = _status_error(httpx.Response(400, json={"error": "invalid_grant"}))
        try:
            raise ValueError("Token expired and refresh failed.") from cause
        except ValueError as exc:
            error = exc

        assert oidc_error_code(error) == "invalid_grant"

    def test_oidc_error_code_from_account_auth_error_chain(self):
        """What it does: AccountAuthError <- ValueError <- HTTPStatusError is two hops.

        Purpose: only exc and exc.__cause__ are checked, so two hops give None.
        """
        import httpx
        from kiro.account_errors import AccountAuthError, oidc_error_code

        cause = _status_error(httpx.Response(400, json={"error": "invalid_grant"}))
        middle = ValueError("refresh failed")
        middle.__cause__ = cause
        outer = AccountAuthError("cannot authenticate")
        outer.__cause__ = middle

        assert oidc_error_code(middle) == "invalid_grant"
        assert oidc_error_code(outer) is None

    @pytest.mark.parametrize(
        "body",
        [
            {"json": {"error": "Invalid Grant!"}},
            {"json": {"error": 5}},
            {"json": {}},
            {"json": ["invalid_grant"]},
            {"json": {"error": "x" * 65}},
            {"json": {"error": ""}},
            {"content": b"<html>not json</html>"},
            {"content": b"\xff\xfe"},
        ],
        ids=["mixed-case", "number", "no-error", "list-body", "too-long", "empty", "html", "bad-utf8"],
    )
    def test_oidc_error_code_rejects_odd_values(self, body):
        """What it does: odd or missing "error" values give None, never an exception."""
        import httpx
        from kiro.account_errors import oidc_error_code

        assert oidc_error_code(_status_error(httpx.Response(400, **body))) is None

    def test_oidc_error_code_plain_errors_give_none(self):
        """What it does: errors without an HTTPStatusError give None."""
        from kiro.account_errors import oidc_error_code

        assert oidc_error_code(ValueError("Refresh token is not set")) is None
        assert oidc_error_code(RuntimeError("boom")) is None

    def test_oidc_error_code_unread_stream_gives_none(self):
        """What it does: a streamed response whose body was never read gives None."""
        import httpx
        from kiro.account_errors import oidc_error_code

        unread = httpx.Response(400, stream=httpx.ByteStream(b'{"error": "invalid_grant"}'))

        assert oidc_error_code(_status_error(unread)) is None

    def test_account_auth_error_carries_error_code(self):
        """What it does: AccountAuthError keeps the code; it defaults to None."""
        from kiro.account_errors import AccountAuthError

        assert AccountAuthError("m", error_code="invalid_grant").error_code == "invalid_grant"
        assert AccountAuthError("m").error_code is None
        assert str(AccountAuthError("message")) == "message"
