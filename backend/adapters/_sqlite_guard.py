"""Read-only WAL transaction snapshot guard for live external SQLite databases.

Frozen contract (AUH-V200-W1B):
- Open ``file:<uri>?mode=ro`` with ``uri=True``; NEVER the immutable flag on a
  live database (immutable lies about concurrent writers and can tear reads).
- ``PRAGMA query_only = ON`` + ``PRAGMA busy_timeout = 2000`` + an explicit
  ``BEGIN`` pin a single-connection WAL read snapshot; ``ROLLBACK`` + close after.
- locked/busy ``OperationalError`` -> back off ``retry_delay_s`` and retry once;
  still failing -> ``(None, "unstable", reason)``.
- ``DatabaseError`` (malformed image / not a database) -> ``(None, "corrupted", reason)``.
- Normal WAL appends by concurrent writers are NOT instability: the reader keeps
  a stable snapshot. ``sqlite_file_signature`` is only a dirty/file-replacement
  marker and must never be turned into an ``unstable`` verdict by itself.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Callable, TypeVar

T = TypeVar("T")

_BUSY_MARKERS = ("locked", "busy")


def _readonly_uri(db_path: Path) -> str:
    """Percent-encoded ``file:`` URI with ``mode=ro`` (never the immutable flag)."""
    return db_path.resolve().as_uri() + "?mode=ro"


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _BUSY_MARKERS)


def read_sqlite_snapshot(
    db_path: Path,
    reader_fn: Callable[[sqlite3.Connection], T],
    *,
    timeout_s: float = 2.0,
    retry_delay_s: float = 0.05,
) -> tuple[T | None, str, str | None]:
    """Read a live SQLite DB inside one read-only WAL transaction snapshot.

    Returns ``(result, evidence_state, reason)``:
      * success -> ``(result, "stable", None)``
      * locked/busy after one backoff retry -> ``(None, "unstable", reason)``
      * structural damage -> ``(None, "corrupted", reason)``
      * other open/OS errors -> ``(None, "unstable", reason)``

    The connection is always rolled back and closed, including on failure.
    """
    uri = _readonly_uri(db_path)
    last_reason: str | None = None
    for attempt in range(2):  # initial attempt + exactly one backoff retry
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=timeout_s, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("PRAGMA busy_timeout = 2000;")
            # Explicit BEGIN pins one WAL read snapshot for the whole callback.
            conn.execute("BEGIN")
            result = reader_fn(conn)
            conn.execute("ROLLBACK")
            return result, "stable", None
        except sqlite3.OperationalError as exc:
            last_reason = f"{type(exc).__name__}: {exc}"
            if _is_busy_error(exc) and attempt == 0:
                time.sleep(retry_delay_s)
                continue
            return None, "unstable", last_reason
        except sqlite3.DatabaseError as exc:
            # malformed disk image / file is not a database / structural damage
            return None, "corrupted", f"{type(exc).__name__}: {exc}"
        except Exception as exc:
            # Defensive: reader-side or OS errors degrade to unstable, never crash the collector.
            return None, "unstable", f"{type(exc).__name__}: {exc}"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return None, "unstable", last_reason


def sqlite_file_signature(db_path: Path) -> tuple[int, int, int, int]:
    """Return ``(main_size, main_mtime_ns, wal_size, wal_mtime_ns)``.

    Dirty marker / file-replacement detection ONLY. A growing ``-wal`` file is
    normal writer activity and must never be judged ``unstable`` on its own.
    Missing files contribute ``(0, 0)``.
    """

    def _pair(p: Path) -> tuple[int, int]:
        try:
            st = p.stat()
            return (int(st.st_size), int(st.st_mtime_ns))
        except OSError:
            return (0, 0)

    main = _pair(db_path)
    wal = _pair(Path(str(db_path) + "-wal"))
    return (main[0], main[1], wal[0], wal[1])
