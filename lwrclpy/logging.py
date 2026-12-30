import logging
import os
import sys
import threading
import time
from enum import IntEnum
from functools import partialmethod
from typing import Optional

from .utils import env_int


class LoggingSeverity(IntEnum):
    """Logging severity levels matching rclpy."""

    UNSET = 0
    DEBUG = 10
    INFO = 20
    WARN = 30
    ERROR = 40
    FATAL = 50


_LOGGER_STATE_MAX = env_int("LWRCLPY_LOGGER_STATE_MAX", 4096, minimum=1)
_config_lock = threading.RLock()
_ros_handler: Optional[logging.Handler] = None
# Isolate ROS levels and handlers from the host application's logging tree.
_manager = logging.Manager(logging.RootLogger(logging.INFO))


class _RosFormatter(logging.Formatter):
    def format(self, record):
        # Python calls these levels WARNING and CRITICAL. Keep the record
        # unchanged for any additional handlers installed by the application.
        level = LoggingSeverity(record.levelno).name
        return f"[{level}] [{record.name}]: {super().format(record)}"


def _ensure_ros_handler() -> logging.Handler:
    global _ros_handler
    with _config_lock:
        if _ros_handler is None:
            _ros_handler = logging.StreamHandler(sys.stderr)
            _ros_handler.setFormatter(_RosFormatter())
        return _ros_handler


class RcutilsLogger:
    """ROS-style logger with per-call-site filtering."""

    def __init__(self, name: str):
        self._name = name
        self._filter_lock = threading.Lock()
        self._filters = {}
        with _config_lock:
            self._logger = _manager.getLogger(name)
            if not _manager.root.handlers:
                _manager.root.addHandler(_ensure_ros_handler())

    @property
    def name(self) -> str:
        return self._name

    def set_level(self, level: LoggingSeverity):
        if isinstance(level, str):
            level = logging.getLevelName(level.upper())
        self._logger.setLevel(int(LoggingSeverity(level)))

    def get_effective_level(self) -> LoggingSeverity:
        return LoggingSeverity(self._logger.getEffectiveLevel())

    def is_enabled_for(self, severity: LoggingSeverity) -> bool:
        return self._logger.isEnabledFor(int(LoggingSeverity(severity)))

    def get_child(self, name: str = None, *, suffix: str = None) -> "RcutilsLogger":
        if suffix is not None:
            if name is not None:
                raise TypeError("Specify only one of name and suffix")
            name = suffix
        if not name:
            raise ValueError("Child logger name must not be empty")
        return get_logger(f"{self._name}.{name}" if self._name else name)

    def _should_log(self, name, level, once, skip_first, period, clock):
        # Values in formatted messages often change on every callback. A
        # source location stays stable and does not retain the caller frame.
        frame = sys._getframe(1)
        while frame.f_globals is globals():
            frame = frame.f_back
        key = (frame.f_code, frame.f_lasti, name, level)
        now = None
        if period is not None:
            now = time.monotonic_ns() if clock is None else clock.now().nanoseconds
        with self._filter_lock:
            if key not in self._filters and len(self._filters) >= _LOGGER_STATE_MAX:
                del self._filters[next(iter(self._filters))]
            state = self._filters.setdefault(key, {})
            if period is not None:
                last = state.get("last")
                if last is not None and 0 <= now - last < period * 1e9:
                    return False
                state["last"] = now
            if skip_first and not state.get("skipped"):
                state["skipped"] = True
                return False
            if once:
                if state.get("logged"):
                    return False
                state["logged"] = True
            return True

    def log(self, message, severity=None, *args, name=None, once=False, skip_first=False,
            throttle_duration_sec=None, throttle_time_source_type=None, **kwargs) -> bool:
        # Preserve the original Python logging-style positional order, too.
        if severity is None:
            severity = kwargs.pop("level", None)
        if isinstance(message, int) and isinstance(severity, str):
            message, severity = severity, message
        level = int(LoggingSeverity(severity))
        target = self if name is None or name == self.name else get_logger(name)
        if not target._logger.isEnabledFor(level):
            return False
        if once or skip_first or throttle_duration_sec is not None:
            if not self._should_log(target.name, level, once, skip_first,
                                    throttle_duration_sec, throttle_time_source_type):
                return False
        target._logger.log(level, message, *args, **kwargs)
        return True

    def _throttle(self, severity, period, message, *args, **kwargs):
        return self.log(message, severity, *args, throttle_duration_sec=period, **kwargs)

    def debug(self, message, *args, **kwargs):
        return self.log(message, LoggingSeverity.DEBUG, *args, **kwargs)

    debug_once = partialmethod(debug, once=True)
    debug_skipfirst = partialmethod(debug, skip_first=True)
    debug_throttle = partialmethod(_throttle, LoggingSeverity.DEBUG)

    def info(self, message, *args, **kwargs):
        return self.log(message, LoggingSeverity.INFO, *args, **kwargs)

    info_once = partialmethod(info, once=True)
    info_skipfirst = partialmethod(info, skip_first=True)
    info_throttle = partialmethod(_throttle, LoggingSeverity.INFO)

    def warning(self, message, *args, **kwargs):
        return self.log(message, LoggingSeverity.WARN, *args, **kwargs)

    warning_once = partialmethod(warning, once=True)
    warning_skipfirst = partialmethod(warning, skip_first=True)
    warning_throttle = partialmethod(_throttle, LoggingSeverity.WARN)

    def error(self, message, *args, **kwargs):
        return self.log(message, LoggingSeverity.ERROR, *args, **kwargs)

    error_once = partialmethod(error, once=True)
    error_skipfirst = partialmethod(error, skip_first=True)
    error_throttle = partialmethod(_throttle, LoggingSeverity.ERROR)

    def fatal(self, message, *args, **kwargs):
        return self.log(message, LoggingSeverity.FATAL, *args, **kwargs)

    fatal_once = partialmethod(fatal, once=True)
    fatal_skipfirst = partialmethod(fatal, skip_first=True)
    fatal_throttle = partialmethod(_throttle, LoggingSeverity.FATAL)

    warn = warning
    warn_once = warning_once
    warn_skipfirst = warning_skipfirst
    warn_throttle = warning_throttle
    critical = fatal


def get_logger(name: str) -> RcutilsLogger:
    if not name:
        raise ValueError("Logger name must not be empty")
    return RcutilsLogger(name)


def set_logger_level(name: str, level: LoggingSeverity):
    get_logger(name).set_level(level)


def get_logger_level(name: str) -> LoggingSeverity:
    return LoggingSeverity(get_logger(name)._logger.level)


def get_logger_effective_level(name: str) -> LoggingSeverity:
    return get_logger(name).get_effective_level()


def get_logging_directory() -> str:
    return os.environ.get("ROS_LOG_DIR") or os.environ.get("RCUTILS_LOGGING_DIRECTORY") or os.getcwd()


def initialize():
    with _config_lock:
        _manager.root.addHandler(_ensure_ros_handler())


def shutdown():
    global _ros_handler
    with _config_lock:
        if _ros_handler is None:
            return
        _manager.root.removeHandler(_ros_handler)
        _ros_handler.close()
        _ros_handler = None


__all__ = [
    "LoggingSeverity",
    "RcutilsLogger",
    "get_logger",
    "get_logger_level",
    "get_logger_effective_level",
    "get_logging_directory",
    "initialize",
    "set_logger_level",
    "shutdown",
]
