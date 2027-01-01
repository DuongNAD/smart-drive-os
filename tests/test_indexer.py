"""tests/test_indexer.py - Comprehensive Unit Tests for SQLite FTS5 Database & IndexManager.

100% Python Standard Library unittest.
Tests Tiers 1, 2, 3:
- SQLite database initialization, WAL journal mode, and performance PRAGMAs.
- Normalized files table and external content FTS5 virtual table files_fts.
- Automated synchronization triggers (AFTER INSERT, UPDATE, DELETE).
- High-throughput batch ingestion of mock directory tree (full_index).
- O(1) scoped incremental change detection (additions, modifications, deletions).
- The update after a move, which reads only the folders that moved.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from typing import Set, Tuple
from unittest.mock import patch

# Add project root to sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from smart_drive.indexer.db import DatabaseManager, SCHEMA_SQL
    from smart_drive.indexer.manager import IndexManager, IndexStats, IncrementalStats, sync_index_after_moves
except ImportError:
    sys.path.insert(0, r"D:\teamwork_projects\smart_drive_manager")
    from indexer.db import DatabaseManager, SCHEMA_SQL
    from indexer.manager import IndexManager, IndexStats, IncrementalStats

from tests.helpers import SmartDriveTestCase


class TestDatabaseManagerAndTriggers(SmartDriveTestCase):
    """Tier 1: SQLite schema creation, WAL mode, and FTS5 triggers."""

    def test_database_initialization_and_tables(self) -> None:
        """DatabaseManager creates files table, indexes, and files_fts virtual table."""
        db_file = self.test_dir / "test_index.db"
        with DatabaseManager(str(db_file)) as db:
            db.initialize_schema()
            con = db.get_connection()
            cur = con.cursor()

            # Check tables
            cur.execute("SELECT name FROM sqlite_master WHERE type='table';")
            tables = {row[0] for row in cur.fetchall()}
            self.assertIn("files", tables)
            self.assertIn("files_fts", tables)
            self.assertIn("index_meta", tables)

            # Check triggers
            cur.execute("SELECT name FROM sqlite_master WHERE type='trigger';")
            triggers = {row[0] for row in cur.fetchall()}
            self.assertIn("trg_files_ai", triggers)
            self.assertIn("trg_files_ad", triggers)
            self.assertIn("trg_files_au", triggers)

    def test_triggers_maintain_fts5_synchronization(self) -> None:
        """INSERT, UPDATE, and DELETE on files table automatically sync to files_fts."""
        db_file = self.test_dir / "test_triggers.db"
        with DatabaseManager(str(db_file)) as db:
            db.initialize_schema()
            con = db.get_connection()
            cur = con.cursor()

            now = time.time()
            # 1. Insert
            cur.execute(
                "INSERT INTO files (path, filename, extension, size, mtime, category, indexed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?);",
                ("01_AI_Models/llama3.gguf", "llama3.gguf", ".gguf", 4000000, now, "AI Models", now)
            )
            con.commit()

            # Check FTS5 MATCH
            cur.execute("SELECT rowid, filename, path FROM files_fts WHERE files_fts MATCH 'llama3';")
            rows = cur.fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["filename"], "llama3.gguf")

            # 2. Update
            row_id = rows[0]["rowid"]
            cur.execute(
                "UPDATE files SET filename = ?, path = ? WHERE id = ?;",
                ("qwen2.gguf", "01_AI_Models/qwen2.gguf", row_id)
            )
            con.commit()

            # Old name should NOT match
            cur.execute("SELECT rowid FROM files_fts WHERE files_fts MATCH 'llama3';")
            self.assertEqual(len(cur.fetchall()), 0)

            # New name must match
            cur.execute("SELECT rowid, filename FROM files_fts WHERE files_fts MATCH 'qwen2';")
            updated_rows = cur.fetchall()
            self.assertEqual(len(updated_rows), 1)
            self.assertEqual(updated_rows[0]["filename"], "qwen2.gguf")

            # 3. Delete
            cur.execute("DELETE FROM files WHERE id = ?;", (row_id,))
            con.commit()

            cur.execute("SELECT rowid FROM files_fts WHERE files_fts MATCH 'qwen2';")
            self.assertEqual(len(cur.fetchall()), 0)


class TestIndexManagerBatchAndIncremental(SmartDriveTestCase):
    """Tier 1 & Tier 3: Batch ingestion and incremental synchronization."""

    def test_full_index_ingestion(self) -> None:
        """IndexManager.full_index scans directory tree and indexes files."""
        mock_root = self.create_mock_drive()
        db_file = self.test_dir / "index.db"

        with DatabaseManager(str(db_file)) as db:
            db.initialize_schema()
            manager = IndexManager(db, str(mock_root))
            stats = manager.full_index(batch_size=50)

            self.assertIsInstance(stats, IndexStats)
            self.assertGreater(stats.indexed_files, 10)
            self.assertGreater(stats.throughput_fps, 0.0)

            # Verify rows in files table
            con = db.get_connection()
            cur = con.cursor()
            cur.execute("SELECT COUNT(*) FROM files;")
            count = cur.fetchone()[0]
            self.assertEqual(count, stats.indexed_files)

    def test_incremental_sync_detects_additions_modifications_deletions(self) -> None:
        """Incremental update catches new files, modified files, and deleted files."""
        mock_root = self.create_mock_drive()
        db_file = self.test_dir / "incremental_index.db"

        with DatabaseManager(str(db_file)) as db:
            db.initialize_schema()
            manager = IndexManager(db, str(mock_root))
            manager.full_index()

            # 1. Test no changes -> 0 added, 0 modified, 0 deleted
            sync1 = manager.incremental_update()
            self.assertEqual(sync1.added, 0)
            self.assertEqual(sync1.modified, 0)
            self.assertEqual(sync1.deleted, 0)
            self.assertGreater(sync1.unchanged, 10)

            # 2. Add a new file
            new_file = mock_root / "01_AI_Models" / "new_model.bin"
            new_file.write_bytes(b"BIN_MODEL_WEIGHTS")

            sync2 = manager.incremental_update()
            self.assertEqual(sync2.added, 1)

            # 3. Modify an existing file (change size and mtime)
            time.sleep(0.05)  # Ensure mtime changes
            new_file.write_bytes(b"BIN_MODEL_WEIGHTS_MODIFIED_EXTRA")

            sync3 = manager.incremental_update()
            self.assertEqual(sync3.modified, 1)

            # 4. Delete the file
            new_file.unlink()

            sync4 = manager.incremental_update()
            self.assertEqual(sync4.deleted, 1)


class TestIndexAfterMoves(SmartDriveTestCase):
    """After a move only the folders that moved are read again, and the index says what a full run would say."""

    def setUp(self) -> None:
        super().setUp()
        self.root = self.test_dir / "drive"
        for rel in (
            "03_Development_Projects/app/main.py",
            "03_Development_Projects/app/src/util.py",
            "03_Development_Projects/app [old]/keep.py",
            "03_Development_Projects/application/other.py",
            "05_Dev_Toolbox/tool.sh",
        ):
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# {rel}\n", encoding="utf-8")
        self.db_file = self.root / ".smart_drive" / "index.db"
        self.db_file.parent.mkdir()
        self.dev = self.root / "03_Development_Projects"

    def build(self) -> None:
        with DatabaseManager(str(self.db_file)) as db:
            db.initialize_schema()
            IndexManager(db, str(self.root)).full_index()

    def paths(self) -> Set[str]:
        with DatabaseManager(str(self.db_file)) as db:
            rows = db.get_connection().execute("SELECT path FROM files;").fetchall()
        return {row[0] for row in rows if not row[0].startswith(".smart_drive/")}

    def on_disk(self) -> Set[str]:
        found = (p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file())
        return {rel for rel in found if not rel.startswith(".smart_drive/")}

    def move(self, old: Path, new: Path) -> Tuple[str, str]:
        new.parent.mkdir(parents=True, exist_ok=True)
        os.rename(old, new)
        return str(old), str(new)

    def test_only_the_moved_folder_is_read_again(self) -> None:
        self.build()
        moves = [self.move(self.dev / "app", self.dev / "01_Active_Focus" / "app")]

        with patch.object(IndexManager, "_scan_disk_files", autospec=True, side_effect=IndexManager._scan_disk_files) as scan:
            stats, error = sync_index_after_moves(str(self.root), moves)

        self.assertIsNone(error)
        self.assertEqual([call.args[1] for call in scan.call_args_list], [moves[0][1]])
        self.assertEqual((stats["added"], stats["deleted"]), (2, 2))
        self.assertEqual(self.paths(), self.on_disk())

    def test_any_order_of_moves_ends_like_the_disk(self) -> None:
        """A chain: 'app' leaves, 'application' takes its name, and a file moves on its own."""
        self.build()
        moves = [
            self.move(self.dev / "app", self.root / "06_Archives_Storage" / "app"),
            self.move(self.dev / "application", self.dev / "app"),
            self.move(self.root / "05_Dev_Toolbox" / "tool.sh", self.root / "06_Archives_Storage" / "tool.sh"),
        ]
        for order in (moves, moves[::-1]):
            with self.subTest(first=order[0][0]):
                self.build()
                _, error = sync_index_after_moves(str(self.root), order)
                self.assertIsNone(error)
                self.assertEqual(self.paths(), self.on_disk())

    def test_renaming_only_the_case_lists_each_file_once(self) -> None:
        self.build()
        _, error = sync_index_after_moves(str(self.root), [self.move(self.dev / "app", self.dev / "App")])
        self.assertIsNone(error)
        self.assertEqual(self.paths(), self.on_disk())

    def test_rewritten_and_removed_files_are_followed(self) -> None:
        self.build()
        moves = [self.move(self.dev / "app", self.dev / "02_Wave_Incubator" / "app")]
        workspace = self.dev / "Team.code-workspace"
        workspace.write_text("{}", encoding="utf-8")
        junk = self.root / "05_Dev_Toolbox" / "tool.sh"
        junk.unlink()

        stats, error = sync_index_after_moves(
            str(self.root), moves, touched=[str(workspace)], removed=[str(junk), str(self.dev / "application")]
        )
        self.assertIsNone(error)
        self.assertEqual(stats["deleted"], 3)  # the two files of app at the old place and the junk
        self.assertEqual(self.paths(), self.on_disk())  # 'application' is still there, so it stays listed

    def test_an_empty_index_gets_the_whole_drive(self) -> None:
        with DatabaseManager(str(self.db_file)) as db:
            db.initialize_schema()
        _, error = sync_index_after_moves(str(self.root), [self.move(self.dev / "app", self.dev / "zone" / "app")])
        self.assertIsNone(error)
        self.assertEqual(self.paths(), self.on_disk())

    def test_a_drive_without_an_index_is_left_without_one(self) -> None:
        moves = [self.move(self.dev / "app", self.dev / "zone" / "app")]
        self.assertEqual(sync_index_after_moves(str(self.root), moves), (None, None))
        self.assertFalse(self.db_file.exists())

        stats, error = sync_index_after_moves(str(self.root), moves, create=True)
        self.assertIsNone(error)
        self.assertEqual(stats["added"], len(self.on_disk()))

    def test_a_failure_is_returned_not_raised(self) -> None:
        self.build()
        moves = [self.move(self.dev / "app", self.dev / "zone" / "app")]
        with patch.object(IndexManager, "update_after_moves", side_effect=sqlite3.OperationalError("database is locked")):
            stats, error = sync_index_after_moves(str(self.root), moves)
        self.assertIsNone(stats)
        self.assertEqual(error, "OperationalError: database is locked")


if __name__ == "__main__":
    unittest.main()
