"""tests/test_index_db_journal.py - A writer leaves `index.db` alone on the drive; a reader writes nothing.

Regression: on macOS, Python links Apple's system SQLite, which keeps `index.db-wal` and `index.db-shm`
after the last connection closes. A search then opened the WAL database and wrote its read marks into
`index.db-shm`, so `ssd_search` changed a file on the drive
(`test_previews_write_nothing ... test_searching_and_checking_an_existing_index_leaves_it_and_the_drive_alone`
failed on macOS only). SQLite elsewhere deletes both files on close, which hid it. These checks look at
the journal mode and the bytes on disk, so they hold on every platform.
"""

from __future__ import annotations

import hashlib
import sqlite3
import unittest
from pathlib import Path

from smart_drive.indexer.db import DatabaseManager
from tests.helpers import SmartDriveTestCase


def _files(folder: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir())}


class TestIndexDatabaseJournal(SmartDriveTestCase):
    def _written_index(self) -> Path:
        db_path = self.test_dir / ".smart_drive" / "index.db"
        db = DatabaseManager(str(db_path))
        try:
            db.initialize_schema()
            con = db.get_connection()
            self.assertEqual(con.execute("PRAGMA journal_mode;").fetchone()[0], "wal")  # writes stay in WAL
            con.execute("INSERT INTO index_meta (key, value) VALUES ('probe', '1');")
            con.commit()
        finally:
            db.close()
        return db_path

    def test_a_closed_writer_leaves_a_rollback_journal_database_with_no_wal_file(self) -> None:
        db_path = self._written_index()
        self.assertFalse(db_path.with_name("index.db-wal").exists())
        con = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
        try:
            self.assertEqual(con.execute("PRAGMA journal_mode;").fetchone()[0], "delete")
            self.assertEqual(con.execute("SELECT value FROM index_meta WHERE key = 'probe';").fetchone()[0], "1")
        finally:
            con.close()

    def test_a_read_only_manager_reads_the_index_and_changes_no_byte_on_disk(self) -> None:
        db_path = self._written_index()
        before = _files(db_path.parent)
        reader = DatabaseManager(str(db_path), read_only=True)
        try:
            row = reader.get_connection().execute("SELECT value FROM index_meta WHERE key = 'probe';").fetchone()
            self.assertEqual(row["value"], "1")
            with self.assertRaises(sqlite3.OperationalError):  # mode=ro: a write is refused, not performed
                reader.get_connection().execute("INSERT INTO index_meta (key, value) VALUES ('x', 'y');")
        finally:
            reader.close()
        self.assertEqual(_files(db_path.parent), before)

    def test_the_next_writer_after_a_reader_still_works_in_wal_mode(self) -> None:
        db_path = self._written_index()
        DatabaseManager(str(db_path), read_only=True).close()
        db = DatabaseManager(str(db_path))
        try:
            con = db.get_connection()
            self.assertEqual(con.execute("PRAGMA journal_mode;").fetchone()[0], "wal")
            con.execute("REPLACE INTO index_meta (key, value) VALUES ('probe', '2');")
            con.commit()
        finally:
            db.close()
        con = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
        try:
            self.assertEqual(con.execute("SELECT value FROM index_meta WHERE key = 'probe';").fetchone()[0], "2")
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
