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
Debug logging module for requests.

Supports three modes (DEBUG_MODE):
- off: logging disabled
- errors: logs are saved only on errors (4xx, 5xx)
- all: logs are overwritten on each request

In "errors" mode, data is buffered in memory and flushed to files
only when flush_on_error() is called.

Also captures application logs (loguru) for each request and saves
them to app_logs.txt file for debugging convenience.
"""

import io
import json
import shutil
from pathlib import Path
from typing import Any, Dict, Optional
from loguru import logger

from kiro.config import DEBUG_MODE, DEBUG_DIR
from kiro.platform.team_mode import effective_debug_mode


def _mode() -> str:
    """
    The debug mode that applies now.

    With the team platform running, its runtime switch decides (Settings
    page); otherwise this module's DEBUG_MODE does.

    Returns:
        "off", "errors" or "all".
    """
    return effective_debug_mode(DEBUG_MODE)


class DebugLogger:
    """
    Singleton for managing debug request logs.
    
    Operating modes:
    - off: does nothing
    - errors: buffers data, flushes to files only on errors
    - all: writes data immediately to files (as before)
    """
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(DebugLogger, cls).__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self.debug_dir = Path(DEBUG_DIR)
        self._initialized = True
        
        # Buffers for "errors" mode
        self._request_body_buffer: Optional[bytes] = None
        self._kiro_request_body_buffer: Optional[bytes] = None
        self._raw_chunks_buffer: bytearray = bytearray()
        self._modified_chunks_buffer: bytearray = bytearray()
        
        # Buffer for application logs (loguru)
        self._app_logs_buffer: io.StringIO = io.StringIO()
        self._loguru_sink_id: Optional[int] = None

        # Forced-flush request state.
        # Set via request_flush() when a non-HTTP-error condition (most
        # importantly Kiro tool-call truncation on an otherwise HTTP 200
        # response) wants its buffered artifacts persisted instead of
        # discarded. Consumed by discard_buffers() at request finalization.
        self._flush_requested: bool = False
        self._flush_status: int = 200
        self._flush_reason: str = ""
    
    def _is_enabled(self) -> bool:
        """Checks if logging is enabled."""
        return _mode() in ("errors", "all")
    
    def _is_immediate_write(self) -> bool:
        """Checks if immediate file writing is needed (all mode)."""
        return _mode() == "all"
    
    def _clear_buffers(self):
        """Clears all buffers."""
        self._request_body_buffer = None
        self._kiro_request_body_buffer = None
        self._raw_chunks_buffer.clear()
        self._modified_chunks_buffer.clear()
        self._clear_app_logs_buffer()
        self._reset_flush_request()
    
    def _reset_flush_request(self):
        """Resets the forced-flush request flag to its default state."""
        self._flush_requested = False
        self._flush_status = 200
        self._flush_reason = ""
    
    def _clear_app_logs_buffer(self):
        """Clears the application logs buffer and removes sink."""
        # Forget the sink id first, so it is reset even if removal fails
        sink_id, self._loguru_sink_id = self._loguru_sink_id, None
        if sink_id is not None:
            try:
                logger.remove(sink_id)
            except ValueError:
                # Sink already removed (for example by logger.remove() elsewhere)
                pass
        
        # Clear buffer
        self._app_logs_buffer = io.StringIO()

    def _has_capture(self) -> bool:
        """
        Returns:
            True when a capture sink, buffered data or a flush request exists.
        """
        return bool(
            self._loguru_sink_id is not None
            or self._request_body_buffer
            or self._kiro_request_body_buffer
            or self._raw_chunks_buffer
            or self._modified_chunks_buffer
            or self._app_logs_buffer.tell()
            or self._flush_requested
        )

    def _drop_capture(self) -> None:
        """
        End a request while debug logging is off: remove the capture sink and
        empty every buffer, writing nothing.

        Debug logging can be switched off at runtime (the platform's Settings
        page) while a request that started with it on is still running.
        """
        if not self._has_capture():
            return
        self._clear_buffers()
        logger.debug("[DebugLogger] Debug logging is off; dropped this request's capture")

    def _capture_filter(self, record: Dict[str, Any]) -> bool:
        """
        Loguru filter of the capture sink: keep records only while debug
        logging is on, so nothing logged while it is switched off is captured.

        Args:
            record: The loguru record.

        Returns:
            Whether the record goes into the buffer.
        """
        return self._is_enabled()
    
    def _setup_app_logs_capture(self):
        """
        Sets up application log capture to buffer.
        
        Adds a temporary sink to loguru that writes to StringIO buffer.
        Captures ALL logs without filtering, as sink is active only
        during processing of a specific request.
        """
        # Remove previous sink if exists
        self._clear_app_logs_buffer()
        
        # Add new sink to capture ALL logs
        # Format: time | level | module:function:line | message
        # diagnose=False: tracebacks keep their frames but never print variable
        # values, which can hold tokens, keys or cookies (Ruling R33).
        self._loguru_sink_id = logger.add(
            self._app_logs_buffer,
            format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name}:{function}:{line} | {message}",
            level="DEBUG",  # Capture all levels from DEBUG and above
            colorize=False,  # No ANSI colors in file
            diagnose=False,
            # Every module is captured, but only while debug logging is on
            filter=self._capture_filter,
        )

    def prepare_new_request(self):
        """
        Prepares the logger for a new request.
        
        In "all" mode: clears the logs folder.
        In "errors" mode: clears buffers.
        In both modes: sets up application log capture.
        """
        if not self._is_enabled():
            return
        
        # Clear buffers in any case
        self._clear_buffers()
        
        # Set up application log capture
        self._setup_app_logs_capture()

        if self._is_immediate_write():
            # "all" mode - clear folder and recreate
            try:
                if self.debug_dir.exists():
                    shutil.rmtree(self.debug_dir)
                self.debug_dir.mkdir(parents=True, exist_ok=True)
                logger.debug(f"[DebugLogger] Directory {self.debug_dir} cleared for new request.")
            except Exception as e:
                logger.error(f"[DebugLogger] Error preparing directory: {e}")

    def log_request_body(self, body: bytes):
        """
        Saves the request body (from client, OpenAI format).
        
        In "all" mode: writes immediately to file.
        In "errors" mode: buffers.
        """
        if not self._is_enabled():
            return

        if self._is_immediate_write():
            self._write_request_body_to_file(body)
        else:
            # "errors" mode - buffer
            self._request_body_buffer = body

    def log_kiro_request_body(self, body: bytes):
        """
        Saves the modified request body (to Kiro API).
        
        In "all" mode: writes immediately to file.
        In "errors" mode: buffers.
        """
        if not self._is_enabled():
            return

        if self._is_immediate_write():
            self._write_kiro_request_body_to_file(body)
        else:
            # "errors" mode - buffer
            self._kiro_request_body_buffer = body

    def log_raw_chunk(self, chunk: bytes):
        """
        Appends raw response chunk (from provider).
        
        In "all" mode: writes immediately to file.
        In "errors" mode: buffers.
        """
        if not self._is_enabled():
            return

        if self._is_immediate_write():
            self._append_raw_chunk_to_file(chunk)
        else:
            # "errors" mode - buffer
            self._raw_chunks_buffer.extend(chunk)

    def log_modified_chunk(self, chunk: bytes):
        """
        Appends modified chunk (to client).
        
        In "all" mode: writes immediately to file.
        In "errors" mode: buffers.
        """
        if not self._is_enabled():
            return

        if self._is_immediate_write():
            self._append_modified_chunk_to_file(chunk)
        else:
            # "errors" mode - buffer
            self._modified_chunks_buffer.extend(chunk)
    
    def log_error_info(self, status_code: int, error_message: str = ""):
        """
        Writes error information to file.
        
        Works in both modes (errors and all).
        In "all" mode writes immediately to file.
        In "errors" mode called from flush_on_error().
        
        Args:
            status_code: HTTP error status code
            error_message: Error message (optional)
        """
        if not self._is_enabled():
            return
        
        try:
            # Ensure directory exists
            self.debug_dir.mkdir(parents=True, exist_ok=True)
            
            error_info = {
                "status_code": status_code,
                "error_message": error_message
            }
            error_file = self.debug_dir / "error_info.json"
            with open(error_file, "w", encoding="utf-8") as f:
                json.dump(error_info, f, indent=2, ensure_ascii=False)
            
            logger.debug(f"[DebugLogger] Error info saved (status={status_code})")
        except Exception as e:
            logger.error(f"[DebugLogger] Error writing error_info: {e}")

    def flush_on_error(self, status_code: int, error_message: str = ""):
        """
        Flushes buffers to files on error.
        
        In "errors" mode: flushes buffers and saves error_info.
        In "all" mode: only saves error_info (data already written).
        
        Args:
            status_code: HTTP error status code
            error_message: Error message (optional)
        """
        if not self._is_enabled():
            # Switched off during the request: drop the capture, write nothing
            self._drop_capture()
            return
        
        # In "all" mode data is already written, add error_info and app logs
        if self._is_immediate_write():
            self.log_error_info(status_code, error_message)
            self._write_app_logs_to_file()
            self._clear_app_logs_buffer()
            return
        
        # Check if there's anything to flush
        if not any([
            self._request_body_buffer,
            self._kiro_request_body_buffer,
            self._raw_chunks_buffer,
            self._modified_chunks_buffer
        ]):
            return
        
        try:
            # Create directory if not exists
            if self.debug_dir.exists():
                shutil.rmtree(self.debug_dir)
            self.debug_dir.mkdir(parents=True, exist_ok=True)
            
            # Flush buffers to files
            if self._request_body_buffer:
                self._write_request_body_to_file(self._request_body_buffer)
            
            if self._kiro_request_body_buffer:
                self._write_kiro_request_body_to_file(self._kiro_request_body_buffer)
            
            if self._raw_chunks_buffer:
                file_path = self.debug_dir / "response_stream_raw.txt"
                with open(file_path, "wb") as f:
                    f.write(self._raw_chunks_buffer)
            
            if self._modified_chunks_buffer:
                file_path = self.debug_dir / "response_stream_modified.txt"
                with open(file_path, "wb") as f:
                    f.write(self._modified_chunks_buffer)
            
            # Save error information
            self.log_error_info(status_code, error_message)
            
            # Save application logs
            self._write_app_logs_to_file()
            
            logger.info(f"[DebugLogger] Error logs flushed to {self.debug_dir} (status={status_code})")
            
        except Exception as e:
            logger.error(f"[DebugLogger] Error flushing buffers: {e}")
        finally:
            # Clear buffers after flush
            self._clear_buffers()
    
    def request_flush(self, reason: str, status_code: int = 200) -> None:
        """
        Request that buffered debug artifacts be persisted even though the
        request will complete with a non-error HTTP status.

        This hook exists for fault conditions that are invisible to the HTTP
        envelope but are nonetheless worth capturing for diagnosis - most
        importantly Kiro API tool-call truncation, which is detected mid-stream
        yet still returns HTTP 200 to the client. Without it, DEBUG_MODE="errors"
        would discard the raw stream on success and the truncation could never
        be inspected after the fact.

        The flag is consumed by discard_buffers() at request finalization, which
        flushes instead of discarding. It is idempotent: the first reason wins so
        the earliest detected cause is preserved across multiple truncated tools
        in one response. It is a no-op when logging is disabled (DEBUG_MODE=off).

        Args:
            reason: Human-readable explanation stored in error_info.json.
            status_code: Status code recorded alongside the reason (default 200,
                signalling the client envelope was not itself an HTTP error).
        """
        if not self._is_enabled():
            return
        if self._flush_requested:
            # Preserve the first detected cause; ignore later requests.
            return
        self._flush_requested = True
        self._flush_status = status_code
        self._flush_reason = reason
        logger.debug(f"[DebugLogger] Forced flush requested (status={status_code}): {reason}")

    def discard_buffers(self):
        """
        Clears buffers without writing to files.
        
        Called when request completed successfully in "errors" mode.
        Also called in "all" mode to save logs of successful request.
        
        Exception: if request_flush() was called during this request (e.g. a
        Kiro tool-call truncation was detected on an otherwise HTTP 200
        response), the buffered artifacts are flushed to disk instead of being
        discarded, so the raw stream remains available for diagnosis.
        """
        if not self._is_enabled():
            # Switched off during the request: drop the capture, write nothing
            self._drop_capture()
            return

        # A forced-flush request overrides the normal discard-on-success path.
        # flush_on_error performs exactly the right file operations in both
        # "errors" (flush buffers) and "all" (write error_info + app logs) modes.
        if self._flush_requested:
            self.flush_on_error(self._flush_status, self._flush_reason)
            self._reset_flush_request()
            return

        mode = _mode()
        if mode == "errors":
            self._clear_buffers()
        elif mode == "all":
            # In "all" mode save logs even for successful requests
            self._write_app_logs_to_file()
            self._clear_app_logs_buffer()
    
    # ==================== Private file writing methods ====================
    
    def _write_request_body_to_file(self, body: bytes):
        """Writes request body to file."""
        try:
            file_path = self.debug_dir / "request_body.json"
            try:
                json_obj = json.loads(body)
                with open(file_path, "w", encoding="utf-8") as f:
                    json.dump(json_obj, f, indent=2, ensure_ascii=False)
            except json.JSONDecodeError:
                with open(file_path, "wb") as f:
                    f.write(body)
        except Exception as e:
            logger.error(f"[DebugLogger] Error writing request_body: {e}")
    
    def _write_kiro_request_body_to_file(self, body: bytes):
        """Writes Kiro request body to file."""
        try:
            file_path = self.debug_dir / "kiro_request_body.json"
            try:
                json_obj = json.loads(body)
                with open(file_path, "w", encoding="utf-8") as f:
                    json.dump(json_obj, f, indent=2, ensure_ascii=False)
            except json.JSONDecodeError:
                with open(file_path, "wb") as f:
                    f.write(body)
        except Exception as e:
            logger.error(f"[DebugLogger] Error writing kiro_request_body: {e}")
    
    def _append_raw_chunk_to_file(self, chunk: bytes):
        """Appends raw chunk to file."""
        try:
            file_path = self.debug_dir / "response_stream_raw.txt"
            with open(file_path, "ab") as f:
                f.write(chunk)
        except Exception:
            pass
    
    def _append_modified_chunk_to_file(self, chunk: bytes):
        """Appends modified chunk to file."""
        try:
            file_path = self.debug_dir / "response_stream_modified.txt"
            with open(file_path, "ab") as f:
                f.write(chunk)
        except Exception:
            pass
    
    def _write_app_logs_to_file(self):
        """Writes captured application logs to file."""
        try:
            # Get buffer contents
            logs_content = self._app_logs_buffer.getvalue()
            
            if not logs_content.strip():
                return
            
            # Ensure directory exists
            self.debug_dir.mkdir(parents=True, exist_ok=True)
            
            file_path = self.debug_dir / "app_logs.txt"
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(logs_content)
            
            logger.debug(f"[DebugLogger] App logs saved to {file_path}")
        except Exception as e:
            # Don't log error via logger to avoid recursion
            pass


# Global instance
debug_logger = DebugLogger()