import logging
import os
import sys
from pathlib import Path

APP_DIR = str(Path(__file__).resolve().parent)
os.chdir(APP_DIR)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from backend.runtime_logging import log_event, log_exception, setup_runtime_logging


def _run() -> None:
    import socket

    # Skip opening rotating log files when an instance is already listening (avoids Windows file contention).
    try:
        from backend.config import load_config

        srv = (load_config().get("server") or {})
        host = str(srv.get("host") or "127.0.0.1")
        port = int(srv.get("port") or 8787)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            if s.connect_ex((host, port)) == 0:
                return
    except Exception:
        # Proceed to initialize logging so startup config errors are captured below.
        pass

    setup_runtime_logging(component="run_hub_silent", redirect_stdio=True)
    try:
        from backend.app import main

        main()
    except SystemExit as exc:
        if exc.code not in (None, 0):
            log_event(f"run_hub_silent exited with code={exc.code}", level=logging.WARNING)
        raise
    except KeyboardInterrupt:
        log_event("run_hub_silent interrupted by KeyboardInterrupt", level=logging.INFO)
        raise
    except BaseException as exc:
        log_exception("Fatal error in run_hub_silent.pyw", exc)
        raise


if __name__ == "__main__":
    _run()
