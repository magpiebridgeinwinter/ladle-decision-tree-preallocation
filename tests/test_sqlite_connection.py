"""Contract tests for ``ClosingConnection``: same transactions, plus closing."""

from __future__ import annotations

import os
import sqlite3

import pytest

from ladle_preallocation.sqlite_connection import ClosingConnection


def _connect(path) -> sqlite3.Connection:
    return sqlite3.connect(path, factory=ClosingConnection)


def test_clean_exit_commits_and_closes(tmp_path):
    database = tmp_path / "a.sqlite3"
    with _connect(database) as connection:
        connection.execute("CREATE TABLE t (x INTEGER)")
        connection.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")
    with _connect(database) as reader:
        assert reader.execute("SELECT x FROM t").fetchall() == [(1,)]


def test_exception_rolls_back_closes_and_propagates(tmp_path):
    database = tmp_path / "b.sqlite3"
    with _connect(database) as connection:
        connection.execute("CREATE TABLE t (x INTEGER)")
    with pytest.raises(RuntimeError, match="boom"):
        with _connect(database) as connection:
            connection.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("boom")
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")
    with _connect(database) as reader:
        assert reader.execute("SELECT COUNT(*) FROM t").fetchone() == (0,)


def test_rows_stay_readable_after_the_block(tmp_path):
    database = tmp_path / "c.sqlite3"
    with _connect(database) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("CREATE TABLE t (name TEXT)")
        connection.execute("INSERT INTO t VALUES ('ST22')")
        row = connection.execute("SELECT name FROM t").fetchone()
    assert row["name"] == "ST22"


def test_file_is_released_for_atomic_replace(tmp_path):
    """The reason the class exists: on Windows an open handle blocks os.replace."""
    temporary, final = tmp_path / "db.tmp", tmp_path / "db.sqlite3"
    with _connect(final) as connection:
        connection.execute("CREATE TABLE old (x INTEGER)")
    with _connect(temporary) as connection:
        connection.execute("CREATE TABLE new (x INTEGER)")
    os.replace(temporary, final)
    with _connect(final) as reader:
        tables = {row[0] for row in reader.execute("SELECT name FROM sqlite_master")}
    assert tables == {"new"}
    os.remove(final)
    assert not final.exists()
