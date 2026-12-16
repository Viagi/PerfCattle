# -*- encoding: utf-8 -*-
"""Runtime logging configuration for PerfCattle."""
from __future__ import annotations

import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler


DEFAULT_LOG_DIR = "logs"
DEFAULT_LOG_FILE = "perfcattle.log"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s:%(lineno)d %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
MAX_LOG_BYTES = 10 * 1024 * 1024
BACKUP_COUNT = 5
CONSOLE_LOG_LEVEL = logging.ERROR
STARTUP_LOG_LEVEL = logging.INFO
STARTUP_LOG_ATTR = "perfcattle_startup"
ROLLOVER_RETRY_SECONDS = 60.0


def _open_log_append(path, buffering=1):
    """Open a log file for appending without blocking rotation on Windows.

    Python's ``open()`` does not share delete access, so an open handle (the
    stdout tee, another PerfCattle process) makes ``os.rename`` fail during
    log rollover with WinError 32. Requesting FILE_SHARE_DELETE lets the
    rename go through while existing writers keep appending to the rotated
    file.
    """
    if os.name != "nt":
        return open(path, "a", encoding="utf-8", buffering=buffering)

    import ctypes
    import msvcrt
    from ctypes import wintypes

    generic_write = 0x40000000
    share_all = 0x1 | 0x2 | 0x4  # READ | WRITE | DELETE
    open_always = 4
    file_attribute_normal = 0x80

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    handle = kernel32.CreateFileW(
        path,
        generic_write,
        share_all,
        None,
        open_always,
        file_attribute_normal,
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_APPEND | os.O_WRONLY)
    except Exception:
        kernel32.CloseHandle(handle)
        raise
    return os.fdopen(fd, "a", encoding="utf-8", buffering=buffering)


class SafeRotatingFileHandler(RotatingFileHandler):
    """Rotating file handler that survives a locked log file on Windows."""

    def __init__(self, *args, **kwargs):
        self._rollover_retry_at = 0.0
        super().__init__(*args, **kwargs)

    def _open(self):
        return _open_log_append(
            self.baseFilename,
            buffering=1 if self.encoding is not None else -1,
        )

    def shouldRollover(self, record):
        if time.monotonic() < self._rollover_retry_at:
            return False
        return super().shouldRollover(record)

    def doRollover(self):
        try:
            super().doRollover()
        except OSError as exc:
            # Retry later instead of failing every record in the meantime.
            self._rollover_retry_at = time.monotonic() + ROLLOVER_RETRY_SECONDS
            if self.stream is None:
                try:
                    self.stream = self._open()
                except OSError:
                    pass
            try:
                print(
                    "PerfCattle log rotation delayed: {}".format(exc),
                    file=sys.__stderr__,
                )
            except Exception:
                pass
        else:
            self._rollover_retry_at = 0.0


class ConsoleLogFilter(logging.Filter):
    """Allow errors and explicitly-marked startup logs on the console."""

    def __init__(self, level=CONSOLE_LOG_LEVEL):
        super().__init__()
        self.level = level

    def filter(self, record):
        if record.levelno >= self.level:
            return True
        return bool(getattr(record, STARTUP_LOG_ATTR, False))


class TeeStdout:
    """Write stdout to a log file, optionally echoing to the original stream."""

    def __init__(self, stream, log_path, echo=False):
        self.stream = stream
        self.log_path = log_path
        self.echo = echo
        self._file = _open_log_append(log_path)

    def write(self, data):
        if self.echo:
            self.stream.write(data)
        self._file.write(data)

    def flush(self):
        if self.echo:
            self.stream.flush()
        self._file.flush()

    def isatty(self):
        return getattr(self.stream, "isatty", lambda: False)()

    def fileno(self):
        return self.stream.fileno()

    @property
    def encoding(self):
        return getattr(self.stream, "encoding", "utf-8")


def default_log_path():
    return os.path.join(os.getcwd(), DEFAULT_LOG_DIR, DEFAULT_LOG_FILE)


def _ensure_log_dir(log_path):
    log_dir = os.path.dirname(os.path.abspath(log_path))
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)


def _has_file_handler(logger, log_path):
    abs_path = os.path.abspath(log_path)
    for handler in logger.handlers:
        if getattr(handler, "_perfcattle_log_path", None) == abs_path:
            return True
    return False


def _add_file_handler(logger, log_path, level=logging.INFO):
    if _has_file_handler(logger, log_path):
        return

    handler = SafeRotatingFileHandler(
        log_path,
        maxBytes=MAX_LOG_BYTES,
        backupCount=BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(LOG_FORMAT, DATE_FORMAT))
    handler._perfcattle_log_path = os.path.abspath(log_path)
    logger.addHandler(handler)
    logger.setLevel(min(logger.level or level, level))


def _set_console_level(logger, level=CONSOLE_LOG_LEVEL):
    has_console_handler = False
    for handler in logger.handlers:
        if getattr(handler, "_perfcattle_log_path", None):
            continue
        if isinstance(handler, logging.StreamHandler):
            handler.setLevel(min(level, STARTUP_LOG_LEVEL))
            console_filter = getattr(handler, "_perfcattle_console_filter", None)
            if isinstance(console_filter, ConsoleLogFilter):
                console_filter.level = level
            else:
                console_filter = ConsoleLogFilter(level)
                handler.addFilter(console_filter)
                handler._perfcattle_console_filter = console_filter
            has_console_handler = True

    if not has_console_handler and logger is logging.getLogger():
        handler = logging.StreamHandler()
        handler.setLevel(min(level, STARTUP_LOG_LEVEL))
        console_filter = ConsoleLogFilter(level)
        handler.addFilter(console_filter)
        handler._perfcattle_console_filter = console_filter
        handler.setFormatter(logging.Formatter(LOG_FORMAT, DATE_FORMAT))
        logger.addHandler(handler)


def _tee_stdout(log_path, echo=False):
    if getattr(sys.stdout, "_perfcattle_log_path", None) == os.path.abspath(log_path):
        return
    tee = TeeStdout(sys.stdout, log_path, echo=echo)
    tee._perfcattle_log_path = os.path.abspath(log_path)
    sys.stdout = tee


def setup_runtime_logging(log_file=None, tee_stdout=True, stdout_to_console=False):
    """Configure PerfCattle runtime logs.

    Args:
        log_file: Output file path. Defaults to ``./logs/perfcattle.log``.
        tee_stdout: Copy ``print`` output to the same log file.
        stdout_to_console: Echo captured stdout back to the console.

    Returns:
        str: Absolute path of the configured log file.
    """
    log_path = os.path.abspath(log_file or default_log_path())
    _ensure_log_dir(log_path)

    root_logger = logging.getLogger()
    _add_file_handler(root_logger, log_path)
    _set_console_level(root_logger)
    _set_console_level(logging.getLogger("werkzeug"))
    _set_console_level(logging.getLogger("flask.app"))

    try:
        from logzero import logger as logzero_logger

        _add_file_handler(logzero_logger, log_path)
        _set_console_level(logzero_logger)
    except Exception:
        pass

    if tee_stdout:
        _tee_stdout(log_path, echo=stdout_to_console)

    return log_path
