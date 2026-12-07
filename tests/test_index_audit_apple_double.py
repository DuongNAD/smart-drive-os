"""tests/test_index_audit_apple_double.py - the search index and the audit judge `._*` files as `clean` does.

Regression: `clean` now takes a `._*` file for an AppleDouble sidecar only when its first 4 bytes are 00 05 16 07. The
index and the audit still went by the name, so a real file named `._notes.md` could not be found by `search` and was
counted as System Junk by `audit`. Now all three agree: a sidecar is left out of the index (like .DS_Store) and counted
as System Junk; any other `._*` file is indexed and classified by its extension.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Dict

from smart_drive.core.auditor import StorageAuditor
from smart_drive.core.config import APPLE_DOUBLE_MAGIC, classify_file_entry
from smart_drive.indexer.db import DatabaseManager
from smart_drive.indexer.manager import IndexManager

SIDECAR = APPLE_DOUBLE_MAGIC + bytes(4092)


class AppleDoubleTree(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="sd_index_apple_double_")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.sidecar = self.write("course/code/._m1_examples.py", SIDECAR)
        self.write("course/code/m1_examples.py", b"print(1)\n")
        self.real = self.write("course/code/._notes.md", b"# real notes\n")
        self.write("course/code/.DS_Store", b"\x00\x00\x00\x01Bud1")

    def write(self, rel: str, data: bytes) -> Path:
        path = self.root.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path


class TestIndex(AppleDoubleTree):
    def indexed(self) -> Dict[str, str]:
        db_file = Path(tempfile.mkdtemp(prefix="sd_index_db_")) / "index.db"
        self.addCleanup(shutil.rmtree, db_file.parent, ignore_errors=True)
        with DatabaseManager(str(db_file)) as db:
            db.initialize_schema()
            IndexManager(db, str(self.root)).full_index()
            rows = db.get_connection().execute("SELECT path, category FROM files;").fetchall()
        return {path: category for path, category in rows}

    def test_sidecars_stay_out_and_real_dot_underscore_files_are_searchable(self) -> None:
        self.assertEqual(
            self.indexed(), {"course/code/m1_examples.py": "Code", "course/code/._notes.md": "Docs"}
        )

    def test_an_update_of_one_file_judges_it_the_same_way(self) -> None:
        db_file = Path(tempfile.mkdtemp(prefix="sd_index_db_")) / "index.db"
        self.addCleanup(shutil.rmtree, db_file.parent, ignore_errors=True)
        with DatabaseManager(str(db_file)) as db:
            db.initialize_schema()
            manager = IndexManager(db, str(self.root))
            self.assertEqual(list(manager._scan_disk_files(str(self.sidecar))), [])
            self.assertEqual([row[0] for row in manager._scan_disk_files(str(self.real))], ["course/code/._notes.md"])


class TestAudit(AppleDoubleTree):
    def test_only_sidecars_count_as_system_junk(self) -> None:
        report = StorageAuditor(str(self.root), cluster_size=4096).run_audit()
        categories = report["categories"]

        self.assertEqual(categories["System Junk"]["file_count"], 2)  # the sidecar and .DS_Store
        self.assertEqual(categories["Docs"]["file_count"], 1)  # ._notes.md
        self.assertEqual(categories["Code"]["file_count"], 1)

    def test_without_a_path_the_name_still_decides(self) -> None:
        self.assertEqual(classify_file_entry("._notes.md", ".md"), "System Junk")
        self.assertEqual(classify_file_entry("._notes.md", ".md", path=str(self.real)), "Docs")
        self.assertEqual(classify_file_entry("._m1_examples.py", ".py", path=str(self.sidecar)), "System Junk")


if __name__ == "__main__":
    unittest.main()
