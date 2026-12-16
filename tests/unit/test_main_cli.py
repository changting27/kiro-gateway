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
from typing import Callable, List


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


class TestPrintStartupBannerPlatform:
    """The startup banner with the team platform on and with TLS."""

    def test_banner_shows_platform_urls_and_https(self, capsys):
        """
        What it does: Prints the banner with the platform on and TLS configured.
        Purpose: https:// URLs, the Admin and Member page URLs, and no API Docs line
                 (the docs are off with the platform on); the health check stays.
        """
        from main import print_startup_banner

        print_startup_banner("0.0.0.0", 8443, platform_enabled=True, tls=True)
        out = capsys.readouterr().out

        assert "https://localhost:8443" in out
        assert "http://" not in out.replace("https://github.com", "")
        assert "Admin:" in out and "https://localhost:8443/admin" in out
        assert "Member:" in out and "https://localhost:8443/me" in out
        assert "/docs" not in out and "API Docs" not in out
        assert "https://localhost:8443/health" in out

    def test_banner_platform_without_tls_uses_http(self, capsys):
        """
        What it does: Platform on, no TLS (loopback or behind a TLS proxy).
        Purpose: http:// URLs with the platform page links and no docs line.
        """
        from main import print_startup_banner

        print_startup_banner("127.0.0.1", 8000, platform_enabled=True, tls=False)
        out = capsys.readouterr().out

        assert "http://127.0.0.1:8000/admin" in out and "http://127.0.0.1:8000/me" in out
        assert "API Docs" not in out

    def test_banner_without_platform_unchanged(self, capsys):
        """
        What it does: Prints the banner with the defaults (platform off, no TLS).
        Purpose: The pre-platform banner: http URL, API Docs and Health Check lines,
                 and no Admin or Member line.
        """
        from main import print_startup_banner

        print_startup_banner("0.0.0.0", 8000)
        out = capsys.readouterr().out

        assert "http://localhost:8000" in out
        assert "API Docs:      http://localhost:8000/docs" in out
        assert "Health Check:  http://localhost:8000/health" in out
        assert "Admin:" not in out and "Member:" not in out

    def test_banner_without_platform_with_tls_shows_https_docs(self, capsys):
        """
        What it does: Platform off with SSL_CERTFILE/SSL_KEYFILE set.
        Purpose: TLS works without the platform too; the docs line stays.
        """
        from main import print_startup_banner

        print_startup_banner("0.0.0.0", 8443, tls=True)
        out = capsys.readouterr().out

        assert "API Docs:      https://localhost:8443/docs" in out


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

    @pytest.mark.parametrize(
        ("platform_enabled", "allow_plain_http", "expect_proxy_headers"),
        [(True, False, False), (True, True, True), (False, False, True), (False, True, True)],
        ids=["platform-direct", "platform-behind-proxy", "off-direct", "off-proxy-flag"],
    )
    def test_loaded_uvicorn_app_applies_forwarded_headers_as_configured(
        self, platform_enabled, allow_plain_http, expect_proxy_headers
    ):
        """
        What it does: Loads uvicorn.Config(app, **uvicorn_options(...)) and walks the
                      middleware uvicorn wrapped around the app.
        Purpose: With the platform on, uvicorn's ProxyHeadersMiddleware (which applies
                 X-Forwarded-For/-Proto) is installed only when allow_plain_http is on;
                 with the platform off uvicorn keeps its default (installed).
        """
        import uvicorn
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

        from main import uvicorn_options

        async def app(scope, receive, send):
            """A bare ASGI app."""

        options = uvicorn_options(
            "127.0.0.1", 8000,
            platform_enabled=platform_enabled, allow_plain_http=allow_plain_http,
        )
        assert "ws" not in options and "lifespan" not in options
        # ws="none" and lifespan="off" keep load() from importing websockets (which
        # warns) and probing the app; neither touches the middleware under test.
        with patch.object(uvicorn.Config, "configure_logging"):
            config = uvicorn.Config(app, **options, ws="none", lifespan="off")
        config.load()

        layers = []
        current = config.loaded_app
        while current is not None and current is not app and len(layers) < 10:
            layers.append(type(current))
            current = getattr(current, "app", None)

        assert current is app
        assert (ProxyHeadersMiddleware in layers) is expect_proxy_headers

    def test_entry_point_passes_the_platform_settings(self):
        """
        What it does: Parses main.py and finds the uvicorn.run call in the __main__ block.
        Purpose: The server is started with uvicorn_options(PLATFORM_ENABLED,
                 PLATFORM_ALLOW_PLAIN_HTTP, SSL_CERTFILE, SSL_KEYFILE), not with
                 hand-written keyword arguments.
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
            "ssl_certfile": "SSL_CERTFILE",
            "ssl_keyfile": "SSL_KEYFILE",
        }
        assert [kw.arg for kw in run_call.keywords if kw.arg is not None] == []

    def test_tls_files_passed_only_when_both_are_set(self):
        """
        What it does: Ruling R26: builds the options with both, one or neither TLS file,
                      with the platform on and off.
        Purpose: ssl_certfile/ssl_keyfile reach uvicorn only as a pair ("~" expanded);
                 a half-configured pair adds neither (check_serving names it).
        """
        import os

        from main import uvicorn_options

        for platform_enabled in (False, True):
            both = uvicorn_options(
                "0.0.0.0", 8443, platform_enabled=platform_enabled, allow_plain_http=False,
                ssl_certfile="/workspace/tls/cert.pem", ssl_keyfile="~/tls/key.pem",
            )
            cert_only = uvicorn_options(
                "0.0.0.0", 8443, platform_enabled=platform_enabled, allow_plain_http=False,
                ssl_certfile="/workspace/tls/cert.pem", ssl_keyfile="",
            )
            key_only = uvicorn_options(
                "0.0.0.0", 8443, platform_enabled=platform_enabled, allow_plain_http=False,
                ssl_certfile="", ssl_keyfile="/workspace/tls/key.pem",
            )

            assert both["ssl_certfile"] == "/workspace/tls/cert.pem"
            assert both["ssl_keyfile"] == os.path.expanduser("~/tls/key.pem")
            assert not both["ssl_keyfile"].startswith("~")
            for options in (cert_only, key_only):
                assert "ssl_certfile" not in options and "ssl_keyfile" not in options


class TestValidateServing:
    """validate_serving(): the startup serving checks in the __main__ block."""

    @staticmethod
    def _platform_config(monkeypatch, tmp_path, *, team_mode=False, allow_plain_http=False):
        """Point the platform settings at tmp_path with the given serving flags."""
        import kiro.config

        monkeypatch.setattr(kiro.config, "PLATFORM_DATA_DIR", str(tmp_path / "platform"))
        monkeypatch.setattr(kiro.config, "PLATFORM_TEAM_MODE", team_mode)
        monkeypatch.setattr(kiro.config, "PLATFORM_ALLOW_PLAIN_HTTP", allow_plain_http)
        monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)

    def test_platform_beyond_loopback_without_tls_exits(self, monkeypatch, tmp_path):
        """
        What it does: Platform on, bound to 0.0.0.0, no TLS and no declared TLS proxy.
        Purpose: Each error is logged and startup exits with status 1 before uvicorn
                 starts; the platform data directory is not created.
        """
        from loguru import logger

        from main import validate_serving

        self._platform_config(monkeypatch, tmp_path)
        messages = []
        sink_id = logger.add(lambda m: messages.append(str(m)), level="ERROR")
        try:
            with pytest.raises(SystemExit) as exit_info:
                validate_serving("0.0.0.0", platform_enabled=True, certfile="", keyfile="")
        finally:
            logger.remove(sink_id)

        assert exit_info.value.code == 1
        assert any("without TLS" in m and "PLATFORM_ALLOW_PLAIN_HTTP" in m for m in messages)
        assert not (tmp_path / "platform").exists()

    def test_platform_with_tls_or_on_loopback_starts(self, monkeypatch, tmp_path):
        """
        What it does: Platform on with real TLS files on 0.0.0.0, and plain HTTP on loopback.
        Purpose: Both pass the checks (no exit).
        """
        from main import validate_serving

        self._platform_config(monkeypatch, tmp_path)
        cert = tmp_path / "cert.pem"
        key = tmp_path / "key.pem"
        cert.write_text("EXAMPLE CERTIFICATE\n", encoding="utf-8")
        key.write_text("EXAMPLE KEY\n", encoding="utf-8")

        validate_serving("0.0.0.0", platform_enabled=True, certfile=str(cert), keyfile=str(key))
        validate_serving("127.0.0.1", platform_enabled=True, certfile="", keyfile="")

    def test_platform_off_skips_the_checks(self, monkeypatch, tmp_path):
        """
        What it does: Platform off, bound to 0.0.0.0 without TLS, FORWARDED_ALLOW_IPS=*.
        Purpose: Behaviour with the platform off is unchanged: no check, no exit.
        """
        from main import validate_serving

        self._platform_config(monkeypatch, tmp_path)
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")

        validate_serving("0.0.0.0", platform_enabled=False, certfile="cert.pem", keyfile="")

    @staticmethod
    def _warnings(run: Callable[[], None]) -> List[str]:
        """
        Run ``run`` and collect the WARNING and higher messages it logs.

        Args:
            run: The call to make.

        Returns:
            The messages.
        """
        from loguru import logger

        messages: List[str] = []
        sink_id = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
        try:
            run()
        finally:
            logger.remove(sink_id)
        return messages

    @pytest.mark.parametrize(
        ("certfile", "keyfile", "only"),
        [
            ("/workspace/tls/cert.pem", "", "SSL_CERTFILE"),
            ("", "/workspace/tls/key.pem", "SSL_KEYFILE"),
        ],
        ids=["cert-only", "key-only"],
    )
    def test_platform_off_half_tls_pair_warns_and_starts(
        self, monkeypatch, tmp_path, certfile, keyfile, only
    ):
        """
        What it does: Platform off with only one of SSL_CERTFILE / SSL_KEYFILE set.
        Purpose: Task 10 minor: startup logs one WARNING naming the setting that is set,
                 saying both are needed and that the server runs on plain HTTP; it still
                 starts (no exit), as before.
        """
        from main import validate_serving

        self._platform_config(monkeypatch, tmp_path)

        messages = self._warnings(
            lambda: validate_serving(
                "127.0.0.1", platform_enabled=False, certfile=certfile, keyfile=keyfile
            )
        )

        assert messages == [
            f"Only {only} is set. TLS needs both SSL_CERTFILE and SSL_KEYFILE, "
            f"so the server runs on plain HTTP."
        ]

    @pytest.mark.parametrize(
        ("certfile", "keyfile"),
        [("", ""), ("/workspace/tls/cert.pem", "/workspace/tls/key.pem")],
        ids=["neither", "both"],
    )
    def test_platform_off_full_or_no_tls_pair_logs_nothing(
        self, monkeypatch, tmp_path, certfile, keyfile
    ):
        """
        What it does: Platform off with neither or both TLS settings set.
        Purpose: Only a half-configured pair is worth a warning; platform off otherwise
                 starts exactly as before, without checking the files.
        """
        from main import validate_serving

        self._platform_config(monkeypatch, tmp_path)

        messages = self._warnings(
            lambda: validate_serving(
                "0.0.0.0", platform_enabled=False, certfile=certfile, keyfile=keyfile
            )
        )

        assert messages == []

    def test_platform_on_loopback_half_tls_pair_warns_and_starts(self, monkeypatch, tmp_path):
        """
        What it does: Platform on, loopback bind (not team mode), only SSL_CERTFILE set.
        Purpose: The serving checks pass (TLS is not required on loopback), so the same
                 plain-HTTP WARNING is logged; in team mode the half pair stays an error.
        """
        from main import validate_serving

        self._platform_config(monkeypatch, tmp_path)

        messages = self._warnings(
            lambda: validate_serving(
                "127.0.0.1", platform_enabled=True, certfile="/workspace/tls/cert.pem", keyfile=""
            )
        )

        assert messages == [
            "Only SSL_CERTFILE is set. TLS needs both SSL_CERTFILE and SSL_KEYFILE, "
            "so the server runs on plain HTTP."
        ]
        with pytest.raises(SystemExit):
            validate_serving(
                "0.0.0.0", platform_enabled=True, certfile="/workspace/tls/cert.pem", keyfile=""
            )

    def test_entry_point_checks_before_serving(self):
        """
        What it does: Parses the __main__ block of main.py.
        Purpose: validate_serving(final_host, PLATFORM_ENABLED, SSL_CERTFILE, SSL_KEYFILE)
                 runs before the banner and uvicorn.run, and the resolved host is handed
                 to kiro.config.SERVER_HOST (the app module that uvicorn imports reads it
                 for the team-mode decision) before uvicorn.run.
        """
        import ast
        from pathlib import Path

        import main

        tree = ast.parse(Path(main.__file__).read_text(encoding="utf-8"))
        (main_block,) = [
            node for node in tree.body
            if isinstance(node, ast.If) and "__main__" in ast.unparse(node.test)
        ]
        source = [ast.unparse(statement) for statement in main_block.body]

        def index_of(fragment: str) -> int:
            matches = [i for i, line in enumerate(source) if fragment in line]
            assert len(matches) == 1, (fragment, source)
            return matches[0]

        check = index_of("validate_serving(")
        handoff = index_of("SERVER_HOST = final_host")
        banner = index_of("print_startup_banner(")
        run = index_of("uvicorn.run(")
        assert source[check] == (
            "validate_serving(final_host, platform_enabled=PLATFORM_ENABLED, "
            "certfile=SSL_CERTFILE, keyfile=SSL_KEYFILE)"
        )
        assert index_of("resolve_server_config(") < check < banner < run
        assert check < handoff < run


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

    @pytest.mark.parametrize(
        ("name", "msg", "args", "expected"),
        [
            ("uvicorn.error", "%s", ("/invite/tok-EXAMPLE-other",), "/invite/<redacted>"),
            (
                "uvicorn.error",
                "Invalid HTTP request to %r",
                ("/api/join/tok-EXAMPLE-other/start",),
                "Invalid HTTP request to '/api/join/<redacted>/start'",
            ),
            (
                "fastapi",
                "redirect to https://gw.example.com/join/tok-EXAMPLE-other",
                (),
                "redirect to https://gw.example.com/join/<redacted>",
            ),
            ("uvicorn", "Started server process [%d]", (4242,), "Started server process [4242]"),
        ],
        ids=["uvicorn-error-arg", "repr-arg", "fastapi-literal", "no-token"],
    )
    def test_other_loggers_are_redacted(self, name, msg, args, expected):
        """
        What it does: Records of other intercepted loggers, with a token path in an
                      argument or in the message itself, and one without a token.
        Purpose: Every intercepted record's formatted message is redacted, not only
                 uvicorn.access lines; messages without a token are unchanged.
        """
        lines = self._emit(name, msg, args)

        assert lines == [expected]
        assert "tok-EXAMPLE-other" not in lines[0]


# A fictional one-time token; source lines in tracebacks show only its name
TRACEBACK_TOKEN = "tok-EXAMPLE-traceback-0123456789"


def _redeem_invite(invite_token):
    """Raise from a frame whose source line references the token variable."""
    _store_failure(invite_token)


def _store_failure(token):
    """Fail like a store error inside an invite lookup."""
    raise RuntimeError("store failed (test)")


class TestLogSinksHideTracebackValues:
    """Ruling R33: gateway log sinks print traceback frames without variable values."""

    @staticmethod
    def _capture(fn):
        """
        Run fn with two extra sinks: one built by main.add_log_sink (the stderr
        sink's configuration) and a control sink with loguru's default diagnose.

        Returns:
            (gateway sink output, control sink output).
        """
        import io

        from loguru import logger

        import main

        gateway, control = io.StringIO(), io.StringIO()
        gateway_id = main.add_log_sink(gateway, "DEBUG")
        control_id = logger.add(control, level="DEBUG", diagnose=True, colorize=False)
        try:
            fn()
        finally:
            logger.remove(gateway_id)
            logger.remove(control_id)
        return gateway.getvalue(), control.getvalue()

    def test_logger_exception_hides_local_values(self):
        """
        What it does: logger.exception() for an error raised in a frame holding a token.
        Purpose: The gateway sink shows the traceback (frames kept) without the token;
                 the control sink proves the frame would have leaked it.
        """
        from loguru import logger

        def act():
            try:
                _redeem_invite(TRACEBACK_TOKEN)
            except RuntimeError:
                logger.exception("Invite redemption failed (test)")

        gateway, control = self._capture(act)

        assert TRACEBACK_TOKEN in control
        assert "Invite redemption failed (test)" in gateway
        assert "Traceback" in gateway and "_redeem_invite" in gateway
        assert TRACEBACK_TOKEN not in gateway

    def test_intercepted_uvicorn_error_hides_local_values(self):
        """
        What it does: uvicorn's "Exception in ASGI application" record with exc_info,
                      forwarded through InterceptHandler.
        Purpose: Same as for logger.exception: frames without the token value.
        """
        import logging

        from main import InterceptHandler

        def act():
            try:
                _redeem_invite(TRACEBACK_TOKEN)
            except RuntimeError:
                record = logging.LogRecord(
                    "uvicorn.error", logging.ERROR, __file__, 1,
                    "Exception in ASGI application\n", (), sys.exc_info(),
                )
                InterceptHandler().emit(record)

        gateway, control = self._capture(act)

        assert TRACEBACK_TOKEN in control
        assert "Exception in ASGI application" in gateway and "_store_failure" in gateway
        assert TRACEBACK_TOKEN not in gateway

    @pytest.mark.parametrize("module_file", ["main.py", "kiro/debug_logger.py"])
    def test_every_sink_passes_diagnose_false(self, module_file):
        """
        What it does: Parses the module and finds every logger.add(...) call.
        Purpose: Each passes diagnose=False as a literal keyword, so no sink the
                 gateway adds prints variable values in tracebacks.
        """
        import ast
        from pathlib import Path

        source = (Path(__file__).resolve().parents[2] / module_file).read_text(encoding="utf-8")
        calls = [
            node for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "logger"
        ]

        assert calls
        for call in calls:
            diagnose = [kw.value for kw in call.keywords if kw.arg == "diagnose"]
            assert [getattr(value, "value", None) for value in diagnose] == [False], (
                ast.unparse(call)
            )
            assert not [kw for kw in call.keywords if kw.arg is None], ast.unparse(call)

    def test_no_other_module_adds_a_sink(self):
        """
        What it does: Greps kiro/ for logger.add( outside kiro/debug_logger.py.
        Purpose: A new sink elsewhere would escape the diagnose check above.
        """
        from pathlib import Path

        kiro_dir = Path(__file__).resolve().parents[2] / "kiro"
        adders = sorted(
            str(path.relative_to(kiro_dir.parent)).replace("\\", "/")
            for path in kiro_dir.rglob("*.py")
            if "logger.add(" in path.read_text(encoding="utf-8")
        )

        assert adders == ["kiro/debug_logger.py"]
