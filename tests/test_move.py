"""tests/test_move.py - `smart-drive move` and `ssd_move`: one folder to a place somebody chose.

`organize` and `stage` choose the place themselves, so for "rename this folder" agents used `mv`, and the coding
agents, IDEs and the search index kept the old path. The move refuses whatever would lose data or break a program,
says what to do instead, and can be undone.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

import smart_drive.core.mover as mover
import smart_drive.core.relink as relink_core
from smart_drive.cli.main import main
from smart_drive.core.mover import MoveRefused, move_item
from smart_drive.core.system_refs import SystemRefIndex
from smart_drive.indexer.db import DatabaseManager
from smart_drive.indexer.manager import IndexManager
from smart_drive.mcp.server import SmartDriveMCPServer
from tests.helpers import SmartDriveTestCase


class _Drive(SmartDriveTestCase):
    """A drive with one project that Claude Code remembers, and a home of its own."""

    def setUp(self) -> None:
        super().setUp()
        self.home = self.test_dir / "home"
        self.home.mkdir()
        for patcher in (
            patch.object(relink_core, "_running_processes", return_value=set()),
            patch.object(relink_core, "_resolve_locations", return_value=(self.home, self.home / "AppData", False)),
            patch.object(SystemRefIndex, "collect", return_value=SystemRefIndex([])),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.root = Path(os.path.realpath(self.test_dir)) / "drive"
        self.dev = self.root / "03_Development_Projects"
        self.app = self.dev / "app"
        (self.app / "src").mkdir(parents=True)
        (self.app / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
        self.agent = self.home / ".claude.json"
        self.agent.write_text(json.dumps({"projects": {str(self.app): {"allowedTools": []}}}), encoding="utf-8")
        self.db_file = self.root / ".smart_drive" / "index.db"
        self.db_file.parent.mkdir()
        with DatabaseManager(str(self.db_file)) as db:
            db.initialize_schema()
            IndexManager(db, str(self.root)).full_index()

    def remembered(self) -> List[str]:
        return list(json.loads(self.agent.read_text("utf-8"))["projects"])

    def indexed(self) -> List[str]:
        with DatabaseManager(str(self.db_file)) as db:
            rows = [row[0] for row in db.get_connection().execute("SELECT path FROM files ORDER BY path;")]
        return [row for row in rows if not row.startswith(".smart_drive")]

    def run_cli(self, *argv: str) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([*argv, "--root", str(self.root)])
        return code, out.getvalue(), err.getvalue()


class TestMove(_Drive):
    def test_everything_follows_and_undo_takes_it_back(self) -> None:
        new = self.dev / "01_Active_Focus" / "my app"
        code, out, err = self.run_cli("move", str(self.app), str(new), "--apply")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(str(new), out)
        self.assertEqual(self.remembered(), [str(new)])
        self.assertEqual(self.indexed(), ["03_Development_Projects/01_Active_Focus/my app/src/main.py"])
        self.assertFalse(self.app.exists())

        self.assertEqual(self.run_cli("undo", "--apply")[0], 0)
        self.assertEqual(self.remembered(), [str(self.app)])
        self.assertEqual(self.indexed(), ["03_Development_Projects/app/src/main.py"])

    def test_the_default_shows_what_would_follow_and_moves_nothing(self) -> None:
        code, out, _ = self.run_cli("move", "03_Development_Projects/app", "03_Development_Projects/renamed")
        self.assertEqual(code, 0)
        self.assertIn("Claude", out)
        self.assertIn("--apply", out)
        self.assertEqual(self.remembered(), [str(self.app)])
        self.assertTrue(self.app.is_dir())
        self.assertFalse((self.dev / "renamed").exists())

    def test_a_single_file_moves_too(self) -> None:
        move_item(str(self.root), str(self.app / "src" / "main.py"), str(self.app / "run.py"), dry_run=False)
        self.assertEqual(self.indexed(), ["03_Development_Projects/app/run.py"])

    def test_a_name_can_change_its_case_only(self) -> None:
        move_item(str(self.root), str(self.app), str(self.dev / "App"), dry_run=False)
        self.assertEqual([entry.name for entry in self.dev.iterdir()], ["App"])
        self.assertEqual(self.indexed(), ["03_Development_Projects/App/src/main.py"])

    def test_a_change_of_case_is_made_where_windows_only_says_so(self) -> None:
        """On exFAT, Windows answers the rename with success and keeps the old spelling."""
        folder = self.dev / "Spelling"
        (folder / "src").mkdir(parents=True)
        new = folder.with_name("spelling")
        if not new.exists():
            self.skipTest("this drive tells App from app")
        rename = os.rename

        def like_windows_on_exfat(src: Any, dest: Any) -> None:
            if str(src) != str(dest) and str(src).lower() != str(dest).lower():
                rename(src, dest)

        with patch("smart_drive.core.auto_zoner.os.rename", side_effect=like_windows_on_exfat):
            move_item(str(self.root), str(folder), str(new), dry_run=False)
        names = os.listdir(folder.parent)
        self.assertIn("spelling", names)
        self.assertEqual([name for name in names if "renaming" in name], [])
        self.assertTrue((new / "src").is_dir())

    def test_undo_takes_back_a_change_of_case_only(self) -> None:
        self.assertEqual(self.run_cli("move", str(self.app), str(self.dev / "App"), "--apply")[0], 0)
        code, out, _ = self.run_cli("undo", "--apply")
        self.assertEqual(code, 0)
        self.assertNotIn("Conflict", out)
        self.assertEqual([entry.name for entry in self.dev.iterdir()], ["app"])

    def test_workspace_files_follow_there_and_back(self) -> None:
        workspace = self.root / "app.code-workspace"
        before = json.dumps({"folders": [{"path": "03_Development_Projects/app"}]})
        workspace.write_text(before, encoding="utf-8")
        self.assertEqual(self.run_cli("move", str(self.app), str(self.dev / "b"), "--apply")[0], 0)
        self.assertIn("03_Development_Projects/b", workspace.read_text("utf-8"))
        code, out, _ = self.run_cli("undo", "--apply")
        self.assertEqual(code, 0)
        self.assertIn("1 workspace file(s)", out)
        self.assertEqual(json.loads(workspace.read_text("utf-8")), json.loads(before))

    def test_what_cannot_work_is_refused_with_the_way_out(self) -> None:
        (self.dev / "taken" / "x").mkdir(parents=True)
        (self.dev / "note.txt").write_text("x", encoding="utf-8")
        (self.app / ".git" / "refs").mkdir(parents=True)
        cases: Dict[str, Tuple[Path, Path, str]] = {
            "missing": (self.dev / "nothing", self.dev / "b", "does not exist"),
            "taken": (self.app, self.dev / "taken", "03_Development_Projects/taken/app"),
            "same": (self.app, self.app, "are the same"),
            "into itself": (self.app, self.app / "src" / "app", "into itself"),
            "the root": (self.root, self.dev / "b", "root"),
            "above the root": (self.root.parent, self.dev / "b", "root"),
            "off the drive": (self.app, self.home / "app", "outside the drive"),
            "standard folder": (self.dev, self.root / "projects", "protected"),
            "inside .git": (self.app / ".git" / "refs", self.dev / "refs", "git"),
            "into the index folder": (self.app, self.root / ".smart_drive" / "app", "manages"),
            "a name Windows cannot read": (self.app, self.dev / "a?b", "every system"),
            "below a file": (self.app, self.dev / "note.txt" / "app", "is a file"),
            "the program itself": (Path(mover.__file__).parents[1], self.dev / "b", "outside the drive"),
        }
        before = sorted(str(path) for path in self.root.rglob("*"))
        for name, (src, dest, reason) in cases.items():
            for dry_run in (True, False):
                with self.subTest(name, dry_run=dry_run), self.assertRaises(MoveRefused) as refused:
                    move_item(str(self.root), str(src), str(dest), dry_run=dry_run)
                self.assertIn(reason, str(refused.exception))
        self.assertEqual(sorted(str(path) for path in self.root.rglob("*")), before)

    def test_the_running_program_stays(self) -> None:
        package = self.app / "src"
        with patch.object(mover, "__file__", str(package / "core" / "mover.py")):
            for src in (self.app, package):
                with self.subTest(src=src.name), self.assertRaises(MoveRefused) as refused:
                    move_item(str(self.root), str(src), str(self.dev / "b"))
                self.assertIn("running", str(refused.exception))

    def test_a_folder_the_system_needs_stays(self) -> None:
        with patch.object(mover.AutoZoner, "_is_protected_by_system", return_value=True), \
                self.assertRaises(MoveRefused) as refused:
            move_item(str(self.root), str(self.app), str(self.dev / "b"))
        self.assertIn("depends on", str(refused.exception))

    def test_a_lesson_moves_whole_and_not_in_parts(self) -> None:
        with patch.object(mover, "find_unit_root", return_value=self.app):
            with self.assertRaises(MoveRefused) as refused:
                move_item(str(self.root), str(self.app / "src"), str(self.dev / "src"))
            self.assertIn(str(self.app), str(refused.exception))
            move_item(str(self.root), str(self.app), str(self.dev / "b"), dry_run=False)
        self.assertTrue((self.dev / "b" / "src").is_dir())

    def test_a_folder_this_session_works_in_is_not_pulled_away(self) -> None:
        with patch.object(mover, "_working_folder", return_value=str(self.app / "src")):
            preview = move_item(str(self.root), str(self.app), str(self.dev / "b"))
            self.assertIn("smart-drive move", preview.warnings[0])
            with self.assertRaises(MoveRefused) as refused:
                move_item(str(self.root), str(self.app), str(self.dev / "b"), dry_run=False)
        self.assertIn("from another folder", str(refused.exception))
        self.assertTrue(self.app.is_dir())

    def test_a_move_the_system_refuses_leaves_no_empty_folders(self) -> None:
        with patch.object(mover, "_move", side_effect=PermissionError(13, "Access is denied")), \
                self.assertRaises(MoveRefused) as refused:
            move_item(str(self.root), str(self.app), str(self.dev / "x" / "y" / "app"), dry_run=False)
        self.assertIn("Nothing was moved", str(refused.exception))
        self.assertFalse((self.dev / "x").exists())
        self.assertEqual(self.remembered(), [str(self.app)])

    def test_what_did_not_follow_is_a_warning_and_not_a_failure(self) -> None:
        with patch.object(mover.WorkspaceSynchronizer, "sync_all", side_effect=RuntimeError("no")), \
                patch.object(mover, "sync_index_after_moves", return_value=(None, "locked")):
            code, _, err = self.run_cli("move", str(self.app), str(self.dev / "b"), "--apply")
        self.assertEqual(code, 0)
        self.assertIn("ROADMAP_KANBAN.md", err)
        self.assertIn("search index", err)
        self.assertTrue((self.dev / "b").is_dir())

    @unittest.skipIf(sys.platform == "win32", "links need a privilege on Windows")
    def test_a_link_is_not_followed(self) -> None:
        link = self.dev / "link"
        link.symlink_to(self.app)
        server = SmartDriveMCPServer(root=str(self.root), rate_limit_enabled=False)
        with self.assertRaises(MoveRefused):
            server.dispatch_tool("ssd_move", {"source": "03_Development_Projects/link", "destination": "x", "apply": True})
        self.assertTrue(self.app.is_dir())

    def test_paths_are_read_from_the_current_folder_first(self) -> None:
        before = os.getcwd()
        os.chdir(self.dev)
        try:
            code, out, _ = self.run_cli("move", "app", "renamed", "--json")
        finally:
            os.chdir(before)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["to"], str(self.dev / "renamed"))

    def test_a_refusal_in_json(self) -> None:
        code, out, _ = self.run_cli("move", "nothing", "x", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "refused")


class TestMcpMove(_Drive):
    def call(self, **args: Any) -> Dict[str, Any]:
        server = SmartDriveMCPServer(root=str(self.root), rate_limit_enabled=False)
        return server.dispatch_tool("ssd_move", args)

    def test_preview_then_apply(self) -> None:
        args = {"source": "03_Development_Projects/app", "destination": "03_Development_Projects/b"}
        preview = self.call(**args)
        self.assertEqual(preview["status"], "dry_run")
        self.assertIn("apply=true", preview["next_step"])
        self.assertTrue(preview["followed"])
        self.assertTrue(self.app.is_dir())

        moved = self.call(**args, apply=True)
        self.assertEqual((moved["status"], moved["to"]), ("moved", str(self.dev / "b")))
        self.assertEqual(moved["followed"], preview["followed"])
        self.assertEqual(self.remembered(), [str(self.dev / "b")])
        self.assertIn("undo", moved["next_step"])
        self.assertNotIn("warnings", moved)

    def test_open_agents_are_named(self) -> None:
        with patch.object(relink_core, "_running_processes", return_value={"claude", "claude.exe"}):
            moved = self.call(source=str(self.app), destination=str(self.dev / "b"), apply=True)
        self.assertTrue(moved["restart"])
        self.assertIn("restart", moved["next_step"])

    def test_case_and_windows_separators_are_kept(self) -> None:
        moved = self.call(source="03_Development_Projects\\app\\", destination="03_Development_Projects\\App", apply=True)
        self.assertEqual(moved["to"], str(self.dev / "App"))
        self.assertEqual([entry.name for entry in self.dev.iterdir()], ["App"])

    def test_bad_arguments(self) -> None:
        for args in ({}, {"source": "03_Development_Projects/app"}, {"source": "", "destination": "x"}):
            with self.subTest(args=args):
                self.assertIn("Missing required argument", self.call(**args, apply=True)["error"])
        for args in ({"source": "../x", "destination": "x"}, {"source": "/", "destination": "x"},
                     {"source": "03_Development_Projects/app", "destination": "/x"},
                     {"source": "03_Development_Projects/app", "destination": "."}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.call(**args, apply=True)
        self.assertTrue(self.app.is_dir())


if __name__ == "__main__":
    unittest.main()
