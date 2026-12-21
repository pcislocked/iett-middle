"""Tests for app.* stdout logging configuration."""

from __future__ import annotations

import io
import logging
import sys

from app.main import (
    _AppStdoutHandler,
    _configure_app_stdout_logging,
    _is_console_stream_handler,
)


class _CustomConsoleStreamHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """Simulates a third-party StreamHandler subclass (e.g. colored console handler)."""


def test_configure_app_stdout_logging_attaches_once_and_emits_info() -> None:
    app_logger = logging.getLogger("app")
    root_logger = logging.getLogger()
    orig_app_handlers = list(app_logger.handlers)
    orig_root_handlers = list(root_logger.handlers)
    orig_app_level = app_logger.level
    try:
        app_logger.handlers.clear()
        root_logger.handlers = [
            h for h in root_logger.handlers if not _is_console_stream_handler(h)
        ]
        app_logger.setLevel(logging.NOTSET)

        _configure_app_stdout_logging()
        _configure_app_stdout_logging()

        stdout_handlers = [h for h in app_logger.handlers if isinstance(h, _AppStdoutHandler)]
        assert len(stdout_handlers) == 1
        assert app_logger.level == logging.INFO
        assert app_logger.propagate is True

        buf = io.StringIO()
        stdout_handlers[0].setStream(buf)
        logging.getLogger("app.routers.home").info('{"event":"home_bundle_complete"}')
        output = buf.getvalue()
        assert "home_bundle_complete" in output
        assert "app.routers.home" in output
    finally:
        app_logger.handlers = orig_app_handlers
        root_logger.handlers = orig_root_handlers
        app_logger.setLevel(orig_app_level)


def test_configure_app_stdout_logging_skips_when_root_has_console_stream_subclass() -> None:
    app_logger = logging.getLogger("app")
    root_logger = logging.getLogger()
    orig_app_handlers = list(app_logger.handlers)
    orig_root_handlers = list(root_logger.handlers)
    orig_app_level = app_logger.level
    try:
        app_logger.handlers.clear()
        root_stream = _CustomConsoleStreamHandler(sys.stdout)
        root_logger.handlers = [root_stream]
        app_logger.setLevel(logging.WARNING)

        _configure_app_stdout_logging()

        assert app_logger.level == logging.INFO
        assert not any(isinstance(h, _AppStdoutHandler) for h in app_logger.handlers)
    finally:
        app_logger.handlers = orig_app_handlers
        root_logger.handlers = orig_root_handlers
        app_logger.setLevel(orig_app_level)


def test_configure_app_stdout_logging_ignores_non_console_stringio_handler() -> None:
    """In-memory StreamHandler subclasses (like pytest caplog) must not suppress stdout."""
    app_logger = logging.getLogger("app")
    root_logger = logging.getLogger()
    orig_app_handlers = list(app_logger.handlers)
    orig_root_handlers = list(root_logger.handlers)
    orig_app_level = app_logger.level
    try:
        app_logger.handlers.clear()
        memory_capture = _CustomConsoleStreamHandler(io.StringIO())
        root_logger.handlers = [memory_capture]
        app_logger.setLevel(logging.NOTSET)

        _configure_app_stdout_logging()

        assert len([h for h in app_logger.handlers if isinstance(h, _AppStdoutHandler)]) == 1
    finally:
        app_logger.handlers = orig_app_handlers
        root_logger.handlers = orig_root_handlers
        app_logger.setLevel(orig_app_level)
