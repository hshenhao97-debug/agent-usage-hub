"""Safe, redacted, rotating runtime & crash logging for Agent Usage Hub.

Logs are stored outside the repository (default: %LOCALAPPDATA%\\AgentUsageHub\\logs
on Windows, or AGENT_USAGE_HUB_LOG_DIR override) so silent pythonw.exe crashes,
unhandled thread exceptions, fatal C-level tracebacks, and termination signals
are captured cleanly without unbounded growth or secret leakage.
"""
from __future__ import annotations

import atexit
import faulthandler
import logging
import os
import re
import signal
import sys
import threading
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, TextIO

DEFAULT_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB per active log file
DEFAULT_BACKUP_COUNT = 5

_SECRET_REDACT_RE = re.compile(
    r"""(?i)(?:authorization\s*[:=]\s*(?:bearer|basic)\s+[^\s,;\"'&}]+|"""
    r"""bearer\s+[A-Za-z0-9._\-+/=]{8,}|sk-[A-Za-z0-9_\-]{8,}|"""
    r"""eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}(?:\.[A-Za-z0-9_\-]*)?|"""
    r"""["']?(?:access_token|refresh_token|client_secret|api[_-]?key|x-api-key|x-ingest-token|x-evidence-token|"""
    r"""usage_hub_session|session_id|set-cookie|cookie|authorization|password|passwd|secret_key|token|secret)["']?"""
    r"""\s*[:=]\s*(?:"[^"]{4,}"|'[^']{4,}'|[^\s,;\"'&}]{4,}))"""
)

_LOG_FORMAT = "%(asctime)s [%(levelname)s] [%(threadName)s] %(name)s: %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"

_state_lock = threading.Lock()
_initialized = False
_log_dir: Path | None = None
_runtime_handler: RotatingFileHandler | None = None
_crash_handler: RotatingFileHandler | None = None
_fault_fh: TextIO | None = None
_runtime_logger = logging.getLogger("agent_usage_hub.runtime")
_crash_logger = logging.getLogger("agent_usage_hub.crash")
_orig_sys_excepthook = sys.excepthook
_orig_threading_excepthook = threading.excepthook
_orig_stdout = sys.stdout
_orig_stderr = sys.stderr
_orig_signal_handlers: dict[int, Any] = {}
_atexit_registered = False
_stdio_redirected = False
_max_bytes_cfg = DEFAULT_MAX_BYTES
_backup_count_cfg = DEFAULT_BACKUP_COUNT
_rotation_error_count = 0
_last_rotation_error: str | None = None


def redact_secrets(text: str) -> str:
    """Redact bearer tokens, JWTs, API keys, and credential assignments."""
    if not text:
        return ""
    return _SECRET_REDACT_RE.sub("[redacted]", str(text))


class _RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            redacted = redact_secrets(msg)
            if redacted != msg:
                record.msg = redacted
                record.args = ()
            if record.exc_info and not record.exc_text:
                formatter = logging.Formatter()
                record.exc_text = redact_secrets(formatter.formatException(record.exc_info))
            elif record.exc_text:
                record.exc_text = redact_secrets(record.exc_text)
        except Exception:
            pass
        return True


def get_log_dir() -> Path:
    """Resolve external log directory (outside repo & cloud-sync directories)."""
    override = os.environ.get("AGENT_USAGE_HUB_LOG_DIR", "").strip()
    if override:
        base = Path(override)
    elif os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            base = Path(local_app) / "AgentUsageHub" / "logs"
        else:
            base = Path.home() / "AppData" / "Local" / "AgentUsageHub" / "logs"
    else:
        base = Path.home() / ".local" / "state" / "agent-usage-hub" / "logs"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _rotate_file_if_large(path: Path, max_bytes: int, backup_count: int) -> bool:
    """Rotate a standalone file (such as faulthandler output) across startups.

    Note: faulthandler requires a persistent OS fd for async-signal-safe C crash
    dumps, so hub_fault.log is rotated across process startups rather than inline.
    """
    global _rotation_error_count, _last_rotation_error
    try:
        if not path.is_file() or path.stat().st_size < max_bytes:
            return True
        if backup_count <= 0:
            path.unlink(missing_ok=True)
            return True
        oldest = path.with_name(f"{path.name}.{backup_count}")
        if oldest.exists():
            oldest.unlink(missing_ok=True)
        for idx in range(backup_count - 1, 0, -1):
            src = path.with_name(f"{path.name}.{idx}")
            if src.exists():
                src.replace(path.with_name(f"{path.name}.{idx + 1}"))
        path.replace(path.with_name(f"{path.name}.1"))
        return True
    except OSError as exc:
        _rotation_error_count += 1
        _last_rotation_error = redact_secrets(f"{path.name}: {type(exc).__name__}: {exc}")[:160]
        return False


class _SafeRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that never writes errors back to (possibly redirected) stderr."""

    def handleError(self, record: logging.LogRecord) -> None:
        global _rotation_error_count, _last_rotation_error
        _rotation_error_count += 1
        exc = sys.exc_info()[1]
        detail = f"{type(exc).__name__}: {exc}" if exc is not None else "unknown write/rollover error"
        _last_rotation_error = redact_secrets(detail)[:160]


class _RotatingStreamWriter:
    """Line-buffered, secret-redacting stream redirecting stdout/stderr into a RotatingFileHandler.

    The buffer lock is strictly released before emitting log records so a downstream
    handler failure can never deadlock against _RotatingStreamWriter._lock.
    """

    encoding = "utf-8"

    def __init__(self, logger: logging.Logger, level: int, stream_name: str):
        self._logger = logger
        self._level = level
        self._stream_name = stream_name
        self._lock = threading.Lock()
        self._buf = ""
        self._closed = False
        self._local = threading.local()

    def write(self, data: str | bytes) -> int:
        if self._closed or not data:
            return 0
        if getattr(self._local, "in_emit", False):
            # Guard against any re-entrant write triggered during logging emission.
            return 0
        text = data.decode("utf-8", errors="replace") if isinstance(data, (bytes, bytearray)) else str(data)
        lines: list[str] = []
        with self._lock:
            self._buf += text
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                cleaned = line.rstrip("\r")
                if cleaned:
                    lines.append(cleaned)
        for line in lines:
            self._emit(line)
        return len(text)

    def _emit(self, line: str) -> None:
        self._local.in_emit = True
        try:
            self._logger.log(self._level, "%s", redact_secrets(line))
        except Exception:
            pass
        finally:
            self._local.in_emit = False

    def flush(self) -> None:
        if getattr(self._local, "in_emit", False):
            return
        pending = ""
        with self._lock:
            if self._buf:
                pending = self._buf.rstrip("\r\n")
                self._buf = ""
        if pending:
            self._emit(pending)

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def fileno(self) -> int:
        raise OSError(f"{self._stream_name} redirected to rotating logger has no OS fd")

    def close(self) -> None:
        self.flush()
        self._closed = True


def _make_handler(path: Path, max_bytes: int, backup_count: int) -> _SafeRotatingFileHandler:
    handler = _SafeRotatingFileHandler(
        str(path),
        mode="a",
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
        delay=False,
    )
    handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_LOG_DATEFMT))
    handler.addFilter(_RedactingFilter())
    return handler


def _install_hooks() -> None:
    global _atexit_registered

    def _sys_hook(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            _orig_sys_excepthook(exc_type, exc_value, exc_tb)
            return
        tb_text = redact_secrets("".join(traceback.format_exception(exc_type, exc_value, exc_tb)))
        try:
            _crash_logger.critical("Unhandled main-thread exception (pid=%s):\n%s", os.getpid(), tb_text.rstrip())
        except Exception:
            pass
        try:
            _orig_sys_excepthook(exc_type, exc_value, exc_tb)
        except Exception:
            pass

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        tname = args.thread.name if args.thread is not None else "unknown"
        tb_text = redact_secrets("".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)))
        try:
            _crash_logger.error("Unhandled thread exception thread=%s (pid=%s):\n%s", tname, os.getpid(), tb_text.rstrip())
        except Exception:
            pass

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook

    if not _atexit_registered:
        def _on_exit() -> None:
            try:
                _runtime_logger.info("Process exit hook reached (pid=%s)", os.getpid())
                if _runtime_handler is not None:
                    _runtime_handler.flush()
                if _crash_handler is not None:
                    _crash_handler.flush()
                if _fault_fh is not None and not _fault_fh.closed:
                    _fault_fh.flush()
            except Exception:
                pass

        atexit.register(_on_exit)
        _atexit_registered = True

    # Log external termination signals on main thread before chaining original handler
    if threading.current_thread() is threading.main_thread():
        for sig_name in ("SIGTERM", "SIGINT", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                prev = _orig_signal_handlers.setdefault(sig, signal.getsignal(sig))

                def _make_handler_fn(name: str, orig_handler: Any):
                    def _sig_handler(signum: int, frame: Any) -> None:
                        try:
                            _runtime_logger.warning("Received signal %s (%s) (pid=%s)", name, signum, os.getpid())
                            if _runtime_handler is not None:
                                _runtime_handler.flush()
                        except Exception:
                            pass
                        if callable(orig_handler):
                            orig_handler(signum, frame)
                        elif orig_handler == signal.SIG_DFL:
                            signal.signal(signum, signal.SIG_DFL)
                            os.kill(os.getpid(), signum)

                    return _sig_handler

                signal.signal(sig, _make_handler_fn(sig_name, prev))
            except (OSError, ValueError):
                pass


def setup_runtime_logging(
    component: str = "hub",
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
    redirect_stdio: bool = True,
    install_hooks: bool = True,
) -> dict[str, Any]:
    """Initialize rotating runtime/crash/fault logs idempotently."""
    global _initialized, _log_dir, _runtime_handler, _crash_handler, _fault_fh
    global _stdio_redirected, _max_bytes_cfg, _backup_count_cfg

    with _state_lock:
        target_dir = get_log_dir()
        if _initialized and _log_dir == target_dir:
            if redirect_stdio and (
                sys.stdout is None
                or sys.stderr is None
                or os.environ.get("AGENT_USAGE_HUB_FORCE_STDIO_REDIRECT") == "1"
            ):
                _redirect_missing_stdio()
            return get_logging_status()

        _teardown_unlocked()
        _log_dir = target_dir
        _max_bytes_cfg = max(1024, int(max_bytes))
        _backup_count_cfg = max(1, int(backup_count))

        runtime_path = target_dir / "hub_runtime.log"
        crash_path = target_dir / "hub_crash.log"
        fault_path = target_dir / "hub_fault.log"

        _runtime_handler = _make_handler(runtime_path, _max_bytes_cfg, _backup_count_cfg)
        _crash_handler = _make_handler(crash_path, _max_bytes_cfg, _backup_count_cfg)

        _runtime_logger.setLevel(logging.INFO)
        _runtime_logger.propagate = False
        _runtime_logger.handlers.clear()
        _runtime_logger.addHandler(_runtime_handler)

        _crash_logger.setLevel(logging.WARNING)
        _crash_logger.propagate = False
        _crash_logger.handlers.clear()
        _crash_logger.addHandler(_crash_handler)
        # Mirror crash records into runtime log for a single chronological timeline
        _crash_logger.addHandler(_runtime_handler)

        _rotate_file_if_large(fault_path, _max_bytes_cfg, _backup_count_cfg)
        try:
            _fault_fh = open(fault_path, "a", encoding="utf-8", buffering=1)
            faulthandler.enable(file=_fault_fh, all_threads=True)
        except Exception:
            _fault_fh = None

        if install_hooks:
            _install_hooks()

        if redirect_stdio and (
            sys.stdout is None
            or sys.stderr is None
            or os.environ.get("AGENT_USAGE_HUB_FORCE_STDIO_REDIRECT") == "1"
        ):
            _redirect_missing_stdio()

        _initialized = True
        _runtime_logger.info(
            "Logging initialized component=%s pid=%s log_dir=%s fault_enabled=%s",
            component,
            os.getpid(),
            str(target_dir),
            _fault_fh is not None,
        )
        return get_logging_status()


def _redirect_missing_stdio() -> None:
    global _stdio_redirected
    force = os.environ.get("AGENT_USAGE_HUB_FORCE_STDIO_REDIRECT") == "1"
    if sys.stdout is None or (force and not isinstance(sys.stdout, _RotatingStreamWriter)):
        sys.stdout = _RotatingStreamWriter(_runtime_logger, logging.INFO, "stdout")
        _stdio_redirected = True
    if sys.stderr is None or (force and not isinstance(sys.stderr, _RotatingStreamWriter)):
        sys.stderr = _RotatingStreamWriter(_runtime_logger, logging.WARNING, "stderr")
        _stdio_redirected = True


def _teardown_unlocked() -> None:
    global _initialized, _runtime_handler, _crash_handler, _fault_fh, _stdio_redirected
    try:
        if faulthandler.is_enabled():
            faulthandler.disable()
    except Exception:
        pass
    if _stdio_redirected:
        for stream in (sys.stdout, sys.stderr):
            if isinstance(stream, _RotatingStreamWriter):
                try:
                    stream.close()
                except Exception:
                    pass
        sys.stdout = _orig_stdout
        sys.stderr = _orig_stderr
        _stdio_redirected = False
    for logger in (_runtime_logger, _crash_logger):
        logger.handlers.clear()
    for handler in (_runtime_handler, _crash_handler):
        if handler is not None:
            try:
                handler.close()
            except Exception:
                pass
    _runtime_handler = None
    _crash_handler = None
    if _fault_fh is not None:
        try:
            _fault_fh.flush()
            _fault_fh.close()
        except Exception:
            pass
        _fault_fh = None
    _initialized = False


def close_runtime_logging() -> None:
    """Tear down rotating handlers and restore original hooks (primarily for tests)."""
    with _state_lock:
        _teardown_unlocked()
        sys.excepthook = _orig_sys_excepthook
        threading.excepthook = _orig_threading_excepthook
        for sig, prev in list(_orig_signal_handlers.items()):
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass
        _orig_signal_handlers.clear()


def log_event(message: str, level: int = logging.INFO) -> None:
    if not _initialized:
        return
    try:
        _runtime_logger.log(level, "%s", redact_secrets(message))
    except Exception:
        pass


def log_exception(context: str, exc: BaseException | None = None) -> None:
    """Record a redacted traceback to hub_crash.log (and hub_runtime.log)."""
    if exc is None:
        tb_text = redact_secrets(traceback.format_exc())
    else:
        tb_text = redact_secrets("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    msg = f"{redact_secrets(context)} (pid={os.getpid()}):\n{tb_text.rstrip()}"
    if _initialized:
        try:
            _crash_logger.error("%s", msg)
            if _crash_handler is not None:
                _crash_handler.flush()
        except Exception:
            pass
    else:
        try:
            log_dir = get_log_dir()
            crash_path = log_dir / "hub_crash.log"
            _rotate_file_if_large(crash_path, DEFAULT_MAX_BYTES, DEFAULT_BACKUP_COUNT)
            with open(crash_path, "a", encoding="utf-8") as fh:
                fh.write(msg + "\n")
        except Exception:
            pass


def get_logging_status() -> dict[str, Any]:
    return {
        "initialized": _initialized,
        "log_dir": str(_log_dir) if _log_dir is not None else None,
        "runtime_log": str(_log_dir / "hub_runtime.log") if _log_dir is not None else None,
        "crash_log": str(_log_dir / "hub_crash.log") if _log_dir is not None else None,
        "fault_log": str(_log_dir / "hub_fault.log") if _log_dir is not None else None,
        "fault_enabled": _fault_fh is not None,
        "stdio_redirected": _stdio_redirected,
        "max_bytes": _max_bytes_cfg,
        "backup_count": _backup_count_cfg,
        "rotation_error_count": _rotation_error_count,
        "last_rotation_error": _last_rotation_error,
    }


def build_uvicorn_log_config(use_colors: bool = False) -> dict[str, Any]:
    """Return a timestamped uvicorn logging config routed cleanly to stdout/stderr."""
    fmt_cls = "uvicorn.logging.DefaultFormatter"
    acc_cls = "uvicorn.logging.AccessFormatter"
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "()": fmt_cls,
                "fmt": "%(asctime)s %(levelprefix)s %(message)s",
                "datefmt": _LOG_DATEFMT,
                "use_colors": use_colors,
            },
            "access": {
                "()": acc_cls,
                "fmt": '%(asctime)s %(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
                "datefmt": _LOG_DATEFMT,
                "use_colors": use_colors,
            },
        },
        "handlers": {
            "default": {
                "formatter": "default",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stderr",
            },
            "access": {
                "formatter": "access",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
            },
        },
        "loggers": {
            "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": False},
            "uvicorn.error": {"level": "INFO"},
            "uvicorn.access": {"handlers": ["access"], "level": "INFO", "propagate": False},
        },
    }
