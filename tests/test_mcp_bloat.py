"""tests/test_mcp_bloat.py - `ssd_bloat`: what an agent sees of build output and dependencies, and what it may delete.

The preview is the default, lists what is kept with the reason, and fits an agent's context. Deleting takes apply=true
and the items by name: a second scan may find more than the user was shown, and only what they agreed to may go.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict
from unittest.mock import patch

from smart_drive.core.system_refs import SystemRefIndex
from smart_drive.indexer.db import DatabaseManager
from smart_drive.indexer.manager import IndexManager
from smart_drive.mcp.server import SmartDriveMCPServer
import smart_drive.core.bloat_scanner as bloat_module
from tests.helpers import SmartDriveTestCase


class TestMcpBloat(SmartDriveTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.drive = self.create_mock_drive()
        for target, value in (
            (patch.object(SystemRefIndex, "collect", return_value=SystemRefIndex([])), None),
            (patch.object(bloat_module, "collect_registered_mcp_paths", return_value=set()), None),
            (patch.object(bloat_module, "running_executable_paths", return_value=set()), None),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.server = SmartDriveMCPServer(root=str(self.drive), rate_limit_enabled=False)

    def _web_app(self, name: str, days: float, kilobytes: int = 64) -> str:
        """A project whose node_modules was last touched `days` ago. Returns its path as the tool gives it."""
        app = self.drive / "05_Dev_Toolbox" / name
        package = app / "node_modules" / "pkg" / "index.js"
        package.parent.mkdir(parents=True)
        package.write_bytes(b"x" * 1024 * kilobytes)
        (app / "package.json").write_bytes(b"{}")
        when = time.time() - days * 86_400
        for path in [*app.rglob("*"), app]:
            os.utime(path, (when, when))
        return f"05_Dev_Toolbox/{name}/node_modules"

    def _call(self, **args: Any) -> Dict[str, Any]:
        return self.server.dispatch_tool("ssd_bloat", {"min_mb": 0, **args})

    def _on_disk(self, rel: str) -> Path:
        return self.drive.joinpath(*rel.split("/"))

    def test_the_default_is_a_preview_that_keeps_recent_projects(self) -> None:
        old, new = self._web_app("old", days=60), self._web_app("new", days=3)
        res = self._call()
        self.assertTrue(res["dry_run"])
        self.assertEqual([item["path"] for item in res["reclaimable"]], [old])
        self.assertEqual(res["reclaimable"][0]["idle_days"], 60)
        self.assertIn("npm", res["reclaimable"][0]["rebuild"])
        self.assertEqual([(item["path"], item["kept"]) for item in res["kept"]], [(new, "recent")])
        self.assertTrue(self._on_disk(old).is_dir())
        self.assertIn("apply=true", res["next_step"])

    def test_apply_deletes_only_the_items_named(self) -> None:
        agreed, other, recent = self._web_app("a", 60), self._web_app("b", 60), self._web_app("c", 3)
        res = self._call(apply=True, paths=[agreed, str(self._on_disk(recent)), "05_Dev_Toolbox/a"])
        self.assertEqual(res["deleted"], [agreed])
        self.assertGreater(res["deleted_bytes"], 0)
        self.assertFalse(self._on_disk(agreed).exists())
        self.assertTrue(self._on_disk(other).is_dir())
        self.assertTrue(self._on_disk(recent).is_dir())
        self.assertTrue((self._on_disk(agreed).parent / "package.json").is_file())
        why = {item["path"]: item["why"] for item in res["not_deleted"]}
        self.assertIn("recent", why[str(self._on_disk(recent))])
        self.assertIn("use a `path` from the preview", why["05_Dev_Toolbox/a"])

    def test_apply_without_names_deletes_nothing_and_says_what_to_do(self) -> None:
        old = self._web_app("old", days=60)
        for paths in ({}, {"paths": []}, {"paths": [" "]}):
            with self.subTest(**paths), self.assertRaises(ValueError) as refused:
                self._call(apply=True, **paths)
            self.assertIn("`paths`", str(refused.exception))
        self.assertTrue(self._on_disk(old).is_dir())

    def test_apply_refuses_paths_outside_the_drive(self) -> None:
        outside = self.test_dir / "outside" / "node_modules"
        outside.mkdir(parents=True)
        with self.assertRaises(ValueError):
            self._call(apply=True, paths=[str(outside)])
        self.assertTrue(outside.is_dir())

    def test_deleted_items_leave_the_index(self) -> None:
        old = self._web_app("old", days=60)
        db_path = self.drive / ".smart_drive" / "index.db"
        db_path.parent.mkdir(exist_ok=True)
        with DatabaseManager(str(db_path)) as db:
            db.initialize_schema()
            IndexManager(db, str(self.drive), exclude_dirs=set()).full_index()
        self._call(apply=True, paths=[old])
        with DatabaseManager(str(db_path)) as db:
            paths = [row[0] for row in db.get_connection().execute("SELECT path FROM files;")]
        self.assertIn("05_Dev_Toolbox/old/package.json", paths)
        self.assertFalse([path for path in paths if path.startswith(old)])

    def test_directory_kinds_and_size_narrow_the_preview(self) -> None:
        inside, small = self._web_app("one/app", 60, kilobytes=3000), self._web_app("two", 60, kilobytes=1)
        self.assertEqual([i["path"] for i in self._call(directory="05_Dev_Toolbox/one")["reclaimable"]], [inside])
        self.assertEqual([i["path"] for i in self._call(min_mb=2)["reclaimable"]], [inside])
        self.assertEqual(self._call(kinds=["rust-target"])["reclaimable"], [])
        self.assertEqual(len(self._call(kinds="node-modules")["reclaimable"]), 2)
        self.assertTrue(self._on_disk(small).is_dir())
        with self.assertRaises(ValueError) as wrong:
            self._call(kinds=["node_modules"])
        self.assertIn("node-modules", str(wrong.exception))
        with self.assertRaises(FileNotFoundError):
            self._call(directory="05_Dev_Toolbox/missing")

    def test_a_long_answer_is_cut_and_says_so(self) -> None:
        for number in range(30):
            self._web_app(f"app{number}", days=60, kilobytes=1)
        res = self._call(limit=5)
        self.assertEqual((res["reclaimable_count"], len(res["reclaimable"]), res["reclaimable_omitted"]), (30, 5, 25))
        self.assertLess(len(json.dumps(res)), 4000)
