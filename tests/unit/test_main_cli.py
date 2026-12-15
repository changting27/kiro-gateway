# -*- coding: utf-8 -*-

"""
Unit tests for main.py CLI functions.
Tests for parse_cli_args(), resolve_server_config(), and print_startup_banner().
"""

import pytest
import argparse
import io
import sys
from unittest.mock import patch, MagicMock
from io import StringIO


class TestParseCliArgs:
    """Tests for parse_cli_args() function."""
    
    def test_default_values_are_none(self):
        """
        What it does: Verifies that default values for host and port are None.
        Purpose: Ensure that None indicates "use env or default" in priority resolution.
        """
        print("Setup: Importing parse_cli_args...")
        from main import parse_cli_args
        
        print("Action: Calling parse_cli_args with no arguments...")
        with patch.object(sys, 'argv', ['main.py']):
            args = parse_cli_args()
        
        print(f"args.host: {args.host}")
        print(f"args.port: {args.port}")
        print(f"Comparing: Expected host=None, port=None")
        assert args.host is None
        assert args.port is None
    
    def test_port_argument_long_form(self):
        """
        What it does: Verifies that --port argument is parsed correctly.
        Purpose: Ensure long form --port works.
        """
        print("Setup: Importing parse_cli_args...")
        from main import parse_cli_args
        
        print("Action: Calling parse_cli_args with --port 9000...")
        with patch.object(sys, 'argv', ['main.py', '--port', '9000']):
            args = parse_cli_args()
        
        print(f"args.port: {args.port}")
        print(f"Comparing: Expected 9000, Got {args.port}")
        assert args.port == 9000
    
    def test_port_argument_short_form(self):
        """
        What it does: Verifies that -p argument is parsed correctly.
        Purpose: Ensure short form -p works.
        """
        print("Setup: Importing parse_cli_args...")
        from main import parse_cli_args
        
        print("Action: Calling parse_cli_args with -p 8080...")
        with patch.object(sys, 'argv', ['main.py', '-p', '8080']):
            args = parse_cli_args()
        
        print(f"args.port: {args.port}")
        print(f"Comparing: Expected 8080, Got {args.port}")
        assert args.port == 8080
    
    def test_host_argument_long_form(self):
        """
        What it does: Verifies that --host argument is parsed correctly.
        Purpose: Ensure long form --host works.
        """
        print("Setup: Importing parse_cli_args...")
        from main import parse_cli_args
        
        print("Action: Calling parse_cli_args with --host 127.0.0.1...")
        with patch.object(sys, 'argv', ['main.py', '--host', '127.0.0.1']):
            args = parse_cli_args()
        
        print(f"args.host: {args.host}")
        print(f"Comparing: Expected '127.0.0.1', Got '{args.host}'")
        assert args.host == "127.0.0.1"
    
    def test_host_argument_short_form(self):
        """
        What it does: Verifies that -H argument is parsed correctly.
        Purpose: Ensure short form -H works.
        """
        print("Setup: Importing parse_cli_args...")
        from main import parse_cli_args
        
        print("Action: Calling parse_cli_args with -H 192.168.1.1...")
        with patch.object(sys, 'argv', ['main.py', '-H', '192.168.1.1']):
            args = parse_cli_args()
        
        print(f"args.host: {args.host}")
        print(f"Comparing: Expected '192.168.1.1', Got '{args.host}'")
        assert args.host == "192.168.1.1"
    
    def test_both_arguments_together(self):
        """
        What it does: Verifies that both --host and --port can be used together.
        Purpose: Ensure both arguments work simultaneously.
        """
        print("Setup: Importing parse_cli_args...")
        from main import parse_cli_args
        
        print("Action: Calling parse_cli_args with --host 0.0.0.0 --port 3000...")
        with patch.object(sys, 'argv', ['main.py', '--host', '0.0.0.0', '--port', '3000']):
            args = parse_cli_args()
        
        print(f"args.host: {args.host}")
        print(f"args.port: {args.port}")
        assert args.host == "0.0.0.0"
        assert args.port == 3000
    
    def test_short_forms_together(self):
        """
        What it does: Verifies that both -H and -p can be used together.
        Purpose: Ensure short forms work simultaneously.
        """
        print("Setup: Importing parse_cli_args...")
        from main import parse_cli_args
        
        print("Action: Calling parse_cli_args with -H 127.0.0.1 -p 5000...")
        with patch.object(sys, 'argv', ['main.py', '-H', '127.0.0.1', '-p', '5000']):
            args = parse_cli_args()
        
        print(f"args.host: {args.host}")
        print(f"args.port: {args.port}")
        assert args.host == "127.0.0.1"
        assert args.port == 5000


class TestResolveServerConfig:
    """Tests for resolve_server_config() function - priority hierarchy."""
    
    def test_cli_args_take_priority_over_env(self):
        """
        What it does: Verifies that CLI arguments have highest priority.
        Purpose: Ensure CLI args override environment variables.
        """
        print("Setup: Importing resolve_server_config...")
        from main import resolve_server_config
        
        print("Setup: Creating args with host=127.0.0.1, port=9000...")
        args = argparse.Namespace(host="127.0.0.1", port=9000)
        
        print("Action: Calling resolve_server_config with CLI args...")
        # Even if env vars are set, CLI should win
        with patch('main.SERVER_HOST', '0.0.0.0'), \
             patch('main.SERVER_PORT', 8000), \
             patch('main.DEFAULT_SERVER_HOST', '0.0.0.0'), \
             patch('main.DEFAULT_SERVER_PORT', 8000):
            host, port = resolve_server_config(args)
        
        print(f"Resolved host: {host}")
        print(f"Resolved port: {port}")
        print(f"Comparing: Expected ('127.0.0.1', 9000)")
        assert host == "127.0.0.1"
        assert port == 9000
    
    def test_env_vars_take_priority_over_defaults(self):
        """
        What it does: Verifies that env vars have priority over defaults.
        Purpose: Ensure env vars are used when CLI args are not provided.
        """
        print("Setup: Importing resolve_server_config...")
        from main import resolve_server_config
        
        print("Setup: Creating args with host=None, port=None (no CLI args)...")
        args = argparse.Namespace(host=None, port=None)
        
        print("Action: Calling resolve_server_config with env vars set...")
        # SERVER_HOST and SERVER_PORT are different from defaults
        with patch('main.SERVER_HOST', '192.168.1.100'), \
             patch('main.SERVER_PORT', 3000), \
             patch('main.DEFAULT_SERVER_HOST', '0.0.0.0'), \
             patch('main.DEFAULT_SERVER_PORT', 8000):
            host, port = resolve_server_config(args)
        
        print(f"Resolved host: {host}")
        print(f"Resolved port: {port}")
        print(f"Comparing: Expected ('192.168.1.100', 3000)")
        assert host == "192.168.1.100"
        assert port == 3000
    
    def test_defaults_used_when_nothing_set(self):
        """
        What it does: Verifies that defaults are used when nothing else is set.
        Purpose: Ensure default values work correctly.
        """
        print("Setup: Importing resolve_server_config...")
        from main import resolve_server_config
        
        print("Setup: Creating args with host=None, port=None...")
        args = argparse.Namespace(host=None, port=None)
        
        print("Action: Calling resolve_server_config with defaults...")
        # SERVER_HOST and SERVER_PORT equal to defaults (no env override)
        with patch('main.SERVER_HOST', '0.0.0.0'), \
             patch('main.SERVER_PORT', 8000), \
             patch('main.DEFAULT_SERVER_HOST', '0.0.0.0'), \
             patch('main.DEFAULT_SERVER_PORT', 8000):
            host, port = resolve_server_config(args)
        
        print(f"Resolved host: {host}")
        print(f"Resolved port: {port}")
        print(f"Comparing: Expected ('0.0.0.0', 8000)")
        assert host == "0.0.0.0"
        assert port == 8000
    
    def test_cli_host_only_env_port(self):
        """
        What it does: Verifies mixed priority - CLI host with env port.
        Purpose: Ensure each argument is resolved independently.
        """
        print("Setup: Importing resolve_server_config...")
        from main import resolve_server_config
        
        print("Setup: Creating args with host='127.0.0.1', port=None...")
        args = argparse.Namespace(host="127.0.0.1", port=None)
        
        print("Action: Calling resolve_server_config...")
        with patch('main.SERVER_HOST', '0.0.0.0'), \
             patch('main.SERVER_PORT', 9000), \
             patch('main.DEFAULT_SERVER_HOST', '0.0.0.0'), \
             patch('main.DEFAULT_SERVER_PORT', 8000):
            host, port = resolve_server_config(args)
        
        print(f"Resolved host: {host}")
        print(f"Resolved port: {port}")
        print(f"Comparing: Expected ('127.0.0.1', 9000)")
        assert host == "127.0.0.1"  # From CLI
        assert port == 9000  # From env (different from default)
    
    def test_cli_port_only_env_host(self):
        """
        What it does: Verifies mixed priority - CLI port with env host.
        Purpose: Ensure each argument is resolved independently.
        """
        print("Setup: Importing resolve_server_config...")
        from main import resolve_server_config
        
        print("Setup: Creating args with host=None, port=5000...")
        args = argparse.Namespace(host=None, port=5000)
        
        print("Action: Calling resolve_server_config...")
        with patch('main.SERVER_HOST', '192.168.1.1'), \
             patch('main.SERVER_PORT', 8000), \
             patch('main.DEFAULT_SERVER_HOST', '0.0.0.0'), \
             patch('main.DEFAULT_SERVER_PORT', 8000):
            host, port = resolve_server_config(args)
        
        print(f"Resolved host: {host}")
        print(f"Resolved port: {port}")
        print(f"Comparing: Expected ('192.168.1.1', 5000)")
        assert host == "192.168.1.1"  # From env (different from default)
        assert port == 5000  # From CLI


class TestPrintStartupBanner:
    """Tests for print_startup_banner() function."""
    
    def test_banner_contains_url(self, capsys):
        """
        What it does: Verifies that banner contains the server URL.
        Purpose: Ensure URL is displayed to user.
        """
        print("Setup: Importing print_startup_banner...")
        from main import print_startup_banner
        
        print("Action: Calling print_startup_banner('0.0.0.0', 8000)...")
        print_startup_banner("0.0.0.0", 8000)
        
        captured = capsys.readouterr()
        print(f"Captured output length: {len(captured.out)}")
        
        # When host is 0.0.0.0, display should show localhost
        assert "localhost:8000" in captured.out or "8000" in captured.out
    
    def test_banner_contains_custom_port(self, capsys):
        """
        What it does: Verifies that banner shows custom port.
        Purpose: Ensure custom port is displayed correctly.
        """
        print("Setup: Importing print_startup_banner...")
        from main import print_startup_banner
        
        print("Action: Calling print_startup_banner('127.0.0.1', 9000)...")
        print_startup_banner("127.0.0.1", 9000)
        
        captured = capsys.readouterr()
        print(f"Captured output contains '9000': {'9000' in captured.out}")
        
        assert "9000" in captured.out
    
    def test_banner_contains_docs_url(self, capsys):
        """
        What it does: Verifies that banner contains API docs URL.
        Purpose: Ensure /docs endpoint is mentioned.
        """
        print("Setup: Importing print_startup_banner...")
        from main import print_startup_banner
        
        print("Action: Calling print_startup_banner('0.0.0.0', 8000)...")
        print_startup_banner("0.0.0.0", 8000)
        
        captured = capsys.readouterr()
        print(f"Captured output contains '/docs': {'/docs' in captured.out}")
        
        assert "/docs" in captured.out
    
    def test_banner_contains_health_url(self, capsys):
        """
        What it does: Verifies that banner contains health check URL.
        Purpose: Ensure /health endpoint is mentioned.
        """
        print("Setup: Importing print_startup_banner...")
        from main import print_startup_banner
        
        print("Action: Calling print_startup_banner('0.0.0.0', 8000)...")
        print_startup_banner("0.0.0.0", 8000)
        
        captured = capsys.readouterr()
        print(f"Captured output contains '/health': {'/health' in captured.out}")
        
        assert "/health" in captured.out


class TestPrintStartupBannerEncoding:
    """Tests that the startup banner never crashes on a non-UTF-8 output stream.

    The banner used to abort startup with UnicodeEncodeError on Windows consoles
    running a legacy codepage (e.g. cp936 on Chinese Windows), because its
    decorative glyphs cannot be represented there. The server has to start
    regardless of what the terminal can render.
    """

    @staticmethod
    def _stream(encoding: str) -> io.TextIOWrapper:
        """Build a real text stream that encodes exactly like the given codepage."""
        return io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict")

    @staticmethod
    def _read(stream: io.TextIOWrapper, encoding: str) -> str:
        """Flush and decode everything written to the stream."""
        stream.flush()
        return stream.buffer.getvalue().decode(encoding)

    def test_banner_skips_output_when_stdout_is_unavailable(self) -> None:
        """Skip the cosmetic banner when pythonw.exe provides no stdout."""
        from main import print_startup_banner

        with patch("sys.stdout", None), patch("builtins.print") as print_mock:
            print_startup_banner("127.0.0.1", 8000)

        print_mock.assert_not_called()

    def test_banner_does_not_raise_on_legacy_codepage(self):
        """
        What it does: Verifies the banner prints on a cp936 stream without raising.
        Purpose: This exact stream encoding used to crash startup before uvicorn ran.
        """
        from main import print_startup_banner

        print("Setup: cp936 (GBK) output stream...")
        stream = self._stream("cp936")

        with patch("sys.stdout", stream):
            print_startup_banner("127.0.0.1", 8000)

        output = self._read(stream, "cp936")
        print(f"Captured {len(output)} chars")
        assert "127.0.0.1:8000" in output

        print("Verification: output is pure ASCII (no unencodable glyphs)...")
        output.encode("ascii")

    def test_banner_uses_unicode_glyphs_on_utf8_stream(self):
        """
        What it does: Verifies the decorative glyphs are kept when UTF-8 is available.
        Purpose: The ASCII fallback must not degrade normal terminals.
        """
        from main import print_startup_banner, BANNER_GLYPHS_UNICODE

        print("Setup: UTF-8 output stream...")
        stream = self._stream("utf-8")

        with patch("sys.stdout", stream):
            print_startup_banner("0.0.0.0", 9000)

        output = self._read(stream, "utf-8")
        print(f"Contains logo glyph: {BANNER_GLYPHS_UNICODE['logo'] in output}")
        assert BANNER_GLYPHS_UNICODE["logo"] in output
        assert BANNER_GLYPHS_UNICODE["arrow"] in output
        assert "localhost:9000" in output

    def test_banner_survives_stream_that_misreports_encoding(self):
        """
        What it does: Verifies a stream claiming UTF-8 but rejecting non-ASCII still works.
        Purpose: Second layer of defense for streams wrapped by external tooling.
        """
        from main import print_startup_banner

        class LyingStream:
            """Claims UTF-8 but rejects anything non-ASCII on write."""

            encoding = "utf-8"

            def __init__(self) -> None:
                self.chunks = []

            def write(self, text: str) -> int:
                text.encode("ascii")  # raises UnicodeEncodeError like a cp936 console
                self.chunks.append(text)
                return len(text)

            def flush(self) -> None:
                return None

        print("Setup: stream that lies about its encoding...")
        stream = LyingStream()

        with patch("sys.stdout", stream):
            print_startup_banner("127.0.0.1", 8123)

        output = "".join(stream.chunks)
        print(f"Captured {len(output)} chars after fallback")
        assert "127.0.0.1:8123" in output
        output.encode("ascii")

    def test_glyphs_fall_back_when_encoding_is_unknown(self):
        """
        What it does: Verifies an unknown codec name selects the ASCII glyphs.
        Purpose: A bogus encoding must not raise LookupError during startup.
        """
        from main import _select_banner_glyphs, BANNER_GLYPHS_ASCII

        class UnknownEncodingStream:
            encoding = "definitely-not-a-codec"

        glyphs = _select_banner_glyphs(UnknownEncodingStream())
        print(f"Selected glyphs: {glyphs}")
        assert glyphs == BANNER_GLYPHS_ASCII

    def test_glyphs_fall_back_when_encoding_is_missing(self):
        """
        What it does: Verifies a stream without an encoding attribute selects ASCII.
        Purpose: Assume the most restrictive case when the stream does not declare one.
        """
        from main import _select_banner_glyphs, BANNER_GLYPHS_ASCII

        class NoEncodingStream:
            pass

        glyphs = _select_banner_glyphs(NoEncodingStream())
        print(f"Selected glyphs: {glyphs}")
        assert glyphs == BANNER_GLYPHS_ASCII

    def test_glyph_tables_cover_the_same_names(self):
        """
        What it does: Verifies the ASCII table defines every glyph the banner uses.
        Purpose: A missing fallback key would raise KeyError instead of degrading.
        """
        from main import BANNER_GLYPHS_ASCII, BANNER_GLYPHS_UNICODE

        print(f"unicode keys: {sorted(BANNER_GLYPHS_UNICODE)}")
        print(f"ascii keys  : {sorted(BANNER_GLYPHS_ASCII)}")
        assert set(BANNER_GLYPHS_ASCII) == set(BANNER_GLYPHS_UNICODE)

        print("Verification: every fallback glyph is ASCII-encodable...")
        "".join(BANNER_GLYPHS_ASCII.values()).encode("ascii")


class TestCliHelp:
    """Tests for CLI help output."""
    
    def test_help_shows_port_option(self):
        """
        What it does: Verifies that --help shows port option.
        Purpose: Ensure help is informative.
        """
        print("Setup: Importing parse_cli_args...")
        from main import parse_cli_args
        
        print("Action: Calling parse_cli_args with --help...")
        with patch.object(sys, 'argv', ['main.py', '--help']):
            with pytest.raises(SystemExit) as exc_info:
                parse_cli_args()
        
        print(f"Exit code: {exc_info.value.code}")
        # --help exits with code 0
        assert exc_info.value.code == 0
    
    def test_help_shows_host_option(self, capsys):
        """
        What it does: Verifies that --help output contains host option.
        Purpose: Ensure host option is documented.
        """
        print("Setup: Importing parse_cli_args...")
        from main import parse_cli_args
        
        print("Action: Calling parse_cli_args with --help...")
        with patch.object(sys, 'argv', ['main.py', '--help']):
            with pytest.raises(SystemExit):
                parse_cli_args()
        
        captured = capsys.readouterr()
        print(f"Help output contains '--host': {'--host' in captured.out}")
        print(f"Help output contains '-H': {'-H' in captured.out}")
        
        assert "--host" in captured.out
        assert "-H" in captured.out


class TestCliVersion:
    """Tests for CLI version output."""
    
    def test_version_flag_exits_with_zero(self):
        """
        What it does: Verifies that --version exits with code 0.
        Purpose: Ensure version flag works correctly.
        """
        print("Setup: Importing parse_cli_args...")
        from main import parse_cli_args
        
        print("Action: Calling parse_cli_args with --version...")
        with patch.object(sys, 'argv', ['main.py', '--version']):
            with pytest.raises(SystemExit) as exc_info:
                parse_cli_args()
        
        print(f"Exit code: {exc_info.value.code}")
        assert exc_info.value.code == 0
    
    def test_version_shows_app_version(self, capsys):
        """
        What it does: Verifies that --version shows application version.
        Purpose: Ensure version is displayed.
        """
        print("Setup: Importing parse_cli_args and APP_VERSION...")
        from main import parse_cli_args
        from kiro.config import APP_VERSION
        
        print("Action: Calling parse_cli_args with --version...")
        with patch.object(sys, 'argv', ['main.py', '--version']):
            with pytest.raises(SystemExit):
                parse_cli_args()
        
        captured = capsys.readouterr()
        print(f"Version output: {captured.out}")
        print(f"APP_VERSION: {APP_VERSION}")
        
        assert APP_VERSION in captured.out

class TestUvicornOptions:
    """Tests for uvicorn_options(): forwarding headers with the team platform."""

    def test_platform_off_keeps_uvicorn_defaults(self):
        """
        What it does: Builds the options with the platform off.
        Purpose: proxy_headers is not set at all, so uvicorn behaves as before the platform.
        """
        from main import UVICORN_LOG_CONFIG, uvicorn_options

        for allow_plain_http in (False, True):
            options = uvicorn_options(
                "127.0.0.1", 8000, platform_enabled=False, allow_plain_http=allow_plain_http
            )
            assert options == {
                "host": "127.0.0.1",
                "port": 8000,
                "log_config": UVICORN_LOG_CONFIG,
            }
            assert "proxy_headers" not in options

    def test_platform_on_without_proxy_disables_proxy_headers(self):
        """
        What it does: Builds the options with the platform on and allow_plain_http off.
        Purpose: uvicorn ignores X-Forwarded-For/-Proto, so a local page cannot forge them.
        """
        from main import uvicorn_options

        options = uvicorn_options("0.0.0.0", 9000, platform_enabled=True, allow_plain_http=False)

        assert options["proxy_headers"] is False
        assert options["host"] == "0.0.0.0" and options["port"] == 9000

    def test_platform_on_behind_tls_proxy_enables_proxy_headers(self):
        """
        What it does: Builds the options with the platform on and allow_plain_http on.
        Purpose: uvicorn applies the trusted proxy's X-Forwarded-For/-Proto.
        """
        from main import uvicorn_options

        options = uvicorn_options("127.0.0.1", 8000, platform_enabled=True, allow_plain_http=True)

        assert options["proxy_headers"] is True

    def test_entry_point_passes_the_platform_settings(self):
        """
        What it does: Parses main.py and finds the uvicorn.run call in the __main__ block.
        Purpose: The server is started with uvicorn_options(PLATFORM_ENABLED,
                 PLATFORM_ALLOW_PLAIN_HTTP), not with hand-written keyword arguments.
        """
        import ast
        from pathlib import Path

        import main

        tree = ast.parse(Path(main.__file__).read_text(encoding="utf-8"))
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "run"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "uvicorn"
        ]

        assert len(calls) == 1
        (run_call,) = calls
        spread = [kw.value for kw in run_call.keywords if kw.arg is None]
        assert len(spread) == 1 and isinstance(spread[0], ast.Call)
        assert getattr(spread[0].func, "id", None) == "uvicorn_options"
        named = {kw.arg: getattr(kw.value, "id", None) for kw in spread[0].keywords}
        assert named == {
            "platform_enabled": "PLATFORM_ENABLED",
            "allow_plain_http": "PLATFORM_ALLOW_PLAIN_HTTP",
        }
        assert [kw.arg for kw in run_call.keywords if kw.arg is not None] == []


class TestInterceptHandlerRedaction:
    """InterceptHandler keeps one-time tokens out of the uvicorn access log (Ruling R29)."""

    @staticmethod
    def _emit(name: str, msg: str, args: tuple) -> list:
        """
        Feed one stdlib record through InterceptHandler and capture loguru's output.

        Args:
            name: Logger name of the record.
            msg: %-format string.
            args: Format arguments.

        Returns:
            The captured messages.
        """
        import logging

        from loguru import logger

        from main import InterceptHandler

        record = logging.LogRecord(name, logging.INFO, __file__, 1, msg, args, None)
        lines = []
        sink_id = logger.add(lambda m: lines.append(m.record["message"]), level="INFO")
        try:
            InterceptHandler().emit(record)
        finally:
            logger.remove(sink_id)
        return lines

    @pytest.mark.parametrize(
        ("path", "expected"),
        [("/invite/tok-EXAMPLE-secret", "/invite/<redacted>"),
         ("/api/join/tok-EXAMPLE-secret/flows/abc?x=1", "/api/join/<redacted>/flows/abc?x=1")],
    )
    def test_access_record_token_is_redacted(self, path, expected):
        """
        What it does: A record shaped like uvicorn's access line for a token path.
        Purpose: The logged line carries the redacted path and never the token.
        """
        args = ("127.0.0.1:51234", "GET", path, "1.1", 200)

        lines = self._emit("uvicorn.access", '%s - "%s %s HTTP/%s" %d', args)

        assert lines == [f'127.0.0.1:51234 - "GET {expected} HTTP/1.1" 200']
        assert "tok-EXAMPLE-secret" not in lines[0]

    def test_access_record_for_other_paths_is_unchanged(self):
        """
        What it does: An access record for an API path.
        Purpose: Ordinary access lines are logged exactly as uvicorn formats them.
        """
        args = ("127.0.0.1:51234", "POST", "/v1/messages", "1.1", 200)

        lines = self._emit("uvicorn.access", '%s - "%s %s HTTP/%s" %d', args)

        assert lines == ['127.0.0.1:51234 - "POST /v1/messages HTTP/1.1" 200']

    @pytest.mark.parametrize(
        "args", [(), ("only-one",), ("127.0.0.1:1", "GET", 42, "1.1", 200)],
        ids=["no-args", "short", "non-str-path"],
    )
    def test_unexpected_access_record_shapes_do_not_raise(self, args):
        """
        What it does: uvicorn.access records whose args are not the access-line tuple.
        Purpose: The handler logs them as before instead of raising.
        """
        msg = " ".join(["%s"] * len(args)) or "plain message"
        if len(args) == 5:
            msg = '%s - "%s %s HTTP/%s" %d'

        lines = self._emit("uvicorn.access", msg, args)

        assert len(lines) == 1

    def test_other_loggers_are_untouched(self):
        """
        What it does: A uvicorn.error record whose arguments include a token path.
        Purpose: Only uvicorn.access records are rewritten (the ruling's scope).
        """
        lines = self._emit("uvicorn.error", "%s", ("/invite/tok-EXAMPLE-other",))

        assert lines == ["/invite/tok-EXAMPLE-other"]
