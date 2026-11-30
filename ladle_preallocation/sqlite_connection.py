"""SQLite connection that closes itself when its ``with`` block ends.

``sqlite3.Connection.__exit__`` commits or rolls back but leaves the connection
open. On Windows an open connection keeps the database file locked, so the
atomic ``os.replace`` of a freshly written database and the cleanup of temporary
directories both fail with ``PermissionError``. Every repository in this package
opens one short-lived connection per operation, so closing on exit is the
intended lifetime.
"""

from __future__ import annotations

import sqlite3
from types import TracebackType


class ClosingConnection(sqlite3.Connection):
    """``sqlite3.Connection`` whose context manager also closes it.

    Use as ``sqlite3.connect(path, factory=ClosingConnection)``. Transaction
    semantics are unchanged: a clean exit commits, an exception rolls back and
    still propagates. The connection is closed in both cases.
    """

    def __exit__(self, exc_type: type[BaseException] | None, exc_value: BaseException | None,
                 traceback: TracebackType | None) -> bool:
        try:
            return bool(super().__exit__(exc_type, exc_value, traceback))
        finally:
            self.close()
