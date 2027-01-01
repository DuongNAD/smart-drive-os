"""tests/test_workspace_sync.py - Unit & Integration Tests for Workspace Sync & Health/MCP.

Milestone M4 Verification Suite:
1. Test `sync_workspaces` with relative and absolute paths in `*.code-workspace`.
2. Test `.bak.smart-drive` backup creation.
3. Test `sync_roadmap_kanban` updating markdown table and link paths.
4. Test `projects --organize --apply` triggering workspace sync.
5. Test `smart-drive checkup` WIP overload and unorganized projects detection.
6. Test MCP `ssd_auto_organize` with `subzone_projects=True` and `subzone_projects=False`.
7. Test that AppleDouble `._*.code-workspace` sidecars and unreadable files do not stop the sync, and that
   `stage` / `projects --organize` say so when something was not updated.

100% Python Standard Library unittest.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch

from smart_drive.cli.cmd_checkup import run_checkup
from smart_drive.cli.main import main as cli_main
from smart_drive.core.health import (
    SSDHealthReport,
    check_drive_health,
    evaluate_health_warnings,
    inspect_dev_projects_health,
)
from smart_drive.core.system_refs import RegistryReader, SystemRefIndex
from smart_drive.core.workspace_sync import WorkspaceSynchronizer
from smart_drive.indexer.db import DatabaseManager
from smart_drive.indexer.manager import IndexManager
from smart_drive.mcp.server import SmartDriveMCPServer
import smart_drive.core.relink as relink_module
from tests.helpers import SmartDriveTestCase

# The first bytes of the sidecar macOS writes beside a file on exFAT. The 0xb0 of the first entry's length is not UTF-8.
APPLE_DOUBLE_BYTES = (
    b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        "
    b"\x00\x02\x00\x00\x00\x09\x00\x00\x00\x32\x00\x00\x0e\xb0\x00\x00\x00\x02\x00\x00\x0e\xe2\x00\x00\x01\x1e"
)


class TestWorkspaceSyncUnit(SmartDriveTestCase):
    """Unit tests for WorkspaceSynchronizer (code-workspace & ROADMAP_KANBAN.md)."""

    def setUp(self) -> None:
        super().setUp()
        self.root = self.test_dir / "mock_drive"
        self.root.mkdir()
        self.dev_dir = self.root / "03_Development_Projects"
        self.dev_dir.mkdir()

    def test_sync_workspaces_relative_path(self) -> None:
        """Updates relative paths inside *.code-workspace when projects move."""
        ws_file = self.dev_dir / "Wave1_Focus.code-workspace"
        orig_data = {
            "folders": [
                {"path": "reflex_bench"},
                {"path": "./plasmid_relay"},
                {"path": "unrelated_other"},
            ],
            "settings": {},
        }
        ws_file.write_text(json.dumps(orig_data, indent=2), encoding="utf-8")

        sync = WorkspaceSynchronizer(str(self.root))
        moves = [
            (
                str(self.dev_dir / "reflex_bench"),
                str(self.dev_dir / "01_Active_Focus" / "reflex_bench"),
            ),
            (
                str(self.dev_dir / "plasmid_relay"),
                str(self.dev_dir / "02_Wave_Incubator" / "plasmid_relay"),
            ),
        ]
        res = sync.sync_workspaces(moves)

        self.assertEqual(res["updated_count"], 1)
        self.assertIn(str(ws_file), res["updated_workspaces"])

        # Check backup was created
        backup_file = Path(str(ws_file) + ".bak.smart-drive")
        self.assertTrue(backup_file.is_file())
        self.assertEqual(backup_file.read_text(encoding="utf-8"), json.dumps(orig_data, indent=2))

        # Check updated content
        updated_data = json.loads(ws_file.read_text(encoding="utf-8"))
        paths = [f["path"] for f in updated_data["folders"]]
        self.assertEqual(paths[0], "01_Active_Focus/reflex_bench")
        self.assertEqual(paths[1], "./02_Wave_Incubator/plasmid_relay")
        self.assertEqual(paths[2], "unrelated_other")

    def test_sync_workspaces_submodule_relative_path(self) -> None:
        """Updates relative paths pointing to subdirectories of a moved project."""
        ws_file = self.dev_dir / "Project.code-workspace"
        orig_data = {
            "folders": [
                {"path": "reflex_bench/core"},
                {"path": "./reflex_bench/frontend"},
            ]
        }
        ws_file.write_text(json.dumps(orig_data, indent=2), encoding="utf-8")

        sync = WorkspaceSynchronizer(str(self.root))
        moves = [
            (
                str(self.dev_dir / "reflex_bench"),
                str(self.dev_dir / "01_Active_Focus" / "reflex_bench"),
            ),
        ]
        sync.sync_workspaces(moves)

        updated_data = json.loads(ws_file.read_text(encoding="utf-8"))
        paths = [f["path"] for f in updated_data["folders"]]
        self.assertEqual(paths[0], "01_Active_Focus/reflex_bench/core")
        self.assertEqual(paths[1], "./01_Active_Focus/reflex_bench/frontend")

    def test_sync_workspaces_absolute_path_forward_and_back_slash(self) -> None:
        """Preserves forward slash vs backslash formatting for absolute paths."""
        ws_file = self.dev_dir / "Absolute.code-workspace"

        old_p1 = str(self.dev_dir / "proj_fwd").replace("\\", "/")
        old_p2 = str(self.dev_dir / "proj_back").replace("/", "\\")

        orig_data = {
            "folders": [
                {"path": old_p1},
                {"path": old_p2},
            ]
        }
        ws_file.write_text(json.dumps(orig_data, indent=4), encoding="utf-8")

        new_p1 = str(self.dev_dir / "01_Active_Focus" / "proj_fwd")
        new_p2 = str(self.dev_dir / "04_Hackathons_Pitch" / "proj_back")

        sync = WorkspaceSynchronizer(str(self.root))
        moves = [
            (str(self.dev_dir / "proj_fwd"), new_p1),
            (str(self.dev_dir / "proj_back"), new_p2),
        ]
        res = sync.sync_workspaces(moves)
        self.assertEqual(res["updated_count"], 1)

        updated_data = json.loads(ws_file.read_text(encoding="utf-8"))
        updated_paths = [f["path"] for f in updated_data["folders"]]

        self.assertEqual(updated_paths[0], new_p1.replace("\\", "/"))
        self.assertEqual(updated_paths[1], new_p2.replace("/", "\\"))

    def test_sync_workspaces_relative_backslash_paths(self) -> None:
        """Preserves backslash formatting for relative paths across all OS platforms."""
        ws_file = self.dev_dir / "RelativeBackslash.code-workspace"
        orig_data = {
            "folders": [
                {"path": ".\\plasmid_relay"},
                {"path": "reflex_bench\\core"},
            ]
        }
        ws_file.write_text(json.dumps(orig_data, indent=2), encoding="utf-8")

        sync = WorkspaceSynchronizer(str(self.root))
        moves = [
            (
                str(self.dev_dir / "plasmid_relay"),
                str(self.dev_dir / "02_Wave_Incubator" / "plasmid_relay"),
            ),
            (
                str(self.dev_dir / "reflex_bench"),
                str(self.dev_dir / "01_Active_Focus" / "reflex_bench"),
            ),
        ]
        res = sync.sync_workspaces(moves)
        self.assertEqual(res["updated_count"], 1)

        updated_data = json.loads(ws_file.read_text(encoding="utf-8"))
        updated_paths = [f["path"] for f in updated_data["folders"]]
        self.assertEqual(updated_paths[0], ".\\02_Wave_Incubator\\plasmid_relay")
        self.assertEqual(updated_paths[1], "01_Active_Focus\\reflex_bench\\core")

    def test_no_changes_creates_no_backup(self) -> None:
        """When workspace does not reference moved folders, no write or backup occurs."""
        ws_file = self.dev_dir / "Unrelated.code-workspace"
        orig_content = json.dumps({"folders": [{"path": "other_proj"}]}, indent=2)
        ws_file.write_text(orig_content, encoding="utf-8")

        sync = WorkspaceSynchronizer(str(self.root))
        moves = [(str(self.dev_dir / "nonexistent"), str(self.dev_dir / "somewhere"))]
        res = sync.sync_workspaces(moves)

        self.assertEqual(res["updated_count"], 0)
        self.assertEqual(res["updated_workspaces"], [])
        backup_file = Path(str(ws_file) + ".bak.smart-drive")
        self.assertFalse(backup_file.exists())
        self.assertEqual(ws_file.read_text(encoding="utf-8"), orig_content)


class TestWorkspaceSyncUnreadableFiles(SmartDriveTestCase):
    """One file the sync cannot read never keeps the other workspace files and the roadmap from being updated."""

    def setUp(self) -> None:
        super().setUp()
        self.root = self.test_dir / "mock_drive"
        self.dev_dir = self.root / "03_Development_Projects"
        self.dev_dir.mkdir(parents=True)
        self.moves = [(str(self.dev_dir / "my_app"), str(self.dev_dir / "01_Active_Focus" / "my_app"))]
        self.ws_file = self.dev_dir / "Main.code-workspace"
        self.ws_file.write_text(json.dumps({"folders": [{"path": "my_app"}]}), encoding="utf-8")
        self.kanban = self.dev_dir / "ROADMAP_KANBAN.md"
        self.kanban.write_text("- [my_app](my_app)\n", encoding="utf-8")

    def _folder_path(self, ws_file: Path) -> str:
        return json.loads(ws_file.read_text(encoding="utf-8"))["folders"][0]["path"]

    def test_apple_double_sidecars_are_not_workspace_files(self) -> None:
        """The `._*.code-workspace` files macOS writes on exFAT are ignored, at the root and below."""
        root_ws = self.root / "Drive.code-workspace"
        root_ws.write_text(json.dumps({"folders": [{"path": "03_Development_Projects/my_app"}]}), encoding="utf-8")
        sidecars = [self.root / "._Drive.code-workspace", self.dev_dir / "._Main.code-workspace"]
        for sidecar in sidecars:
            sidecar.write_bytes(APPLE_DOUBLE_BYTES)

        res = WorkspaceSynchronizer(str(self.root)).sync_all(self.moves)

        self.assertEqual(sorted(res["updated_workspaces"]), sorted([str(root_ws), str(self.ws_file)]))
        self.assertEqual(self._folder_path(root_ws), "03_Development_Projects/01_Active_Focus/my_app")
        self.assertEqual(self._folder_path(self.ws_file), "01_Active_Focus/my_app")
        self.assertTrue(res["kanban_updated"])
        self.assertEqual(self.kanban.read_text(encoding="utf-8"), "- [my_app](01_Active_Focus/my_app)\n")
        self.assertEqual(res["errors"], [])
        for sidecar in sidecars:
            self.assertEqual(sidecar.read_bytes(), APPLE_DOUBLE_BYTES)

    def test_unreadable_workspace_files_are_skipped_and_reported(self) -> None:
        """A file that is not UTF-8 and one that is not JSON are left as they are; the rest is updated."""
        # Both sort before Main.code-workspace, so the sync meets them first
        not_utf8 = self.dev_dir / "A_Latin1.code-workspace"
        not_utf8.write_bytes('{"folders": [{"path": "my_app", "name": "D\u1ef1 \u00e1n"}]}'.encode("utf-16"))
        not_json = self.dev_dir / "B_Broken.code-workspace"
        not_json.write_text('{"folders": [{"path": "my_app"}', encoding="utf-8")
        before = (not_utf8.read_bytes(), not_json.read_bytes())

        res = WorkspaceSynchronizer(str(self.root)).sync_all(self.moves)

        self.assertEqual(res["updated_workspaces"], [str(self.ws_file)])
        self.assertEqual(self._folder_path(self.ws_file), "01_Active_Focus/my_app")
        self.assertTrue(res["kanban_updated"])
        self.assertEqual([e["path"] for e in res["errors"]], [str(not_utf8), str(not_json)])
        self.assertTrue(all(e["error"] for e in res["errors"]))
        self.assertEqual((not_utf8.read_bytes(), not_json.read_bytes()), before)

    def test_unreadable_roadmap_keeps_the_workspace_result(self) -> None:
        """A ROADMAP_KANBAN.md that is not UTF-8 is reported; the workspace files are still updated and counted."""
        self.kanban.write_bytes(b"- [my_app](my_app) \xb0\n")

        res = WorkspaceSynchronizer(str(self.root)).sync_all(self.moves)

        self.assertEqual(res["updated_workspaces"], [str(self.ws_file)])
        self.assertFalse(res["kanban_updated"])
        self.assertEqual([e["path"] for e in res["errors"]], [str(self.kanban)])
        self.assertEqual(self.kanban.read_bytes(), b"- [my_app](my_app) \xb0\n")


class TestRoadmapKanbanSync(SmartDriveTestCase):
    """Unit tests for ROADMAP_KANBAN.md link and table path rewriting."""

    def setUp(self) -> None:
        super().setUp()
        self.root = self.test_dir / "mock_drive"
        self.root.mkdir()
        self.dev_dir = self.root / "03_Development_Projects"
        self.dev_dir.mkdir()

    def test_sync_roadmap_kanban_links_and_tables(self) -> None:
        """Rewrites markdown links, subpath links, table cells, and backticks in ROADMAP_KANBAN.md."""
        kanban = self.dev_dir / "ROADMAP_KANBAN.md"
        orig_text = (
            "# Project Roadmap & Kanban\n\n"
            "## Active Focus\n"
            "- [Reflex Bench](reflex_bench): Primary focus project.\n"
            "- [Reflex Docs](./reflex_bench/docs/README.md): Architecture docs.\n\n"
            "## Tracking Table\n"
            "| Project | Stage | Path | Notes |\n"
            "|---|---|---|---|\n"
            "| Reflex Bench | Active | reflex_bench | Primary benchmark |\n"
            "| Plasmid Relay | Incubator | `plasmid_relay` | Design phase |\n"
            "| Codon Lint | Dormant | `codon_lint/src` | Library |\n"
        )
        kanban.write_text(orig_text, encoding="utf-8")

        sync = WorkspaceSynchronizer(str(self.root))
        moves = [
            (
                str(self.dev_dir / "reflex_bench"),
                str(self.dev_dir / "01_Active_Focus" / "reflex_bench"),
            ),
            (
                str(self.dev_dir / "plasmid_relay"),
                str(self.dev_dir / "02_Wave_Incubator" / "plasmid_relay"),
            ),
            (
                str(self.dev_dir / "codon_lint"),
                str(self.dev_dir / "99_Archive_Dormant" / "codon_lint"),
            ),
        ]

        updated = sync.sync_roadmap_kanban(moves)
        self.assertTrue(updated)

        # Check backup file created
        backup = Path(str(kanban) + ".bak.smart-drive")
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_text(encoding="utf-8"), orig_text)

        # Verify new content
        new_text = kanban.read_text(encoding="utf-8")
        self.assertIn("[Reflex Bench](01_Active_Focus/reflex_bench)", new_text)
        self.assertIn("[Reflex Docs](./01_Active_Focus/reflex_bench/docs/README.md)", new_text)
        self.assertIn("| Reflex Bench | Active | 01_Active_Focus/reflex_bench |", new_text)
        self.assertIn("`02_Wave_Incubator/plasmid_relay`", new_text)
        self.assertIn("`99_Archive_Dormant/codon_lint/src`", new_text)

    def test_sync_roadmap_kanban_nonexistent_returns_false(self) -> None:
        """Returns False safely when ROADMAP_KANBAN.md does not exist."""
        sync = WorkspaceSynchronizer(str(self.root))
        moves = [(str(self.dev_dir / "a"), str(self.dev_dir / "b"))]
        self.assertFalse(sync.sync_roadmap_kanban(moves))


class TestCliIntegrationWorkspaceSync(SmartDriveTestCase):
    """Integration tests verifying CLI commands invoke WorkspaceSynchronizer."""

    def setUp(self) -> None:
        super().setUp()
        self.fake_home = self.test_dir / "fake_home"
        self.fake_appdata = self.fake_home / "AppData" / "Roaming"
        self.fake_appdata.mkdir(parents=True)

        self.drive_root = self.test_dir / "mock_ssd"
        self.drive_root.mkdir()
        (self.drive_root / "AGENTS.md").write_text("# Manifest\n", encoding="utf-8")
        (self.drive_root / "GEMINI.md").write_text("# Manifest\n", encoding="utf-8")
        (self.drive_root / ".metadata_never_index").write_text("", encoding="utf-8")

        self.dev_dir = self.drive_root / "03_Development_Projects"
        self.dev_dir.mkdir()

        # Patch running processes and locations
        self._patchers = [
            patch.object(relink_module, "_running_processes", return_value=set()),
            patch.object(
                relink_module,
                "_resolve_locations",
                return_value=(self.fake_home, self.fake_appdata, False),
            ),
            patch.object(SystemRefIndex, "collect", return_value=SystemRefIndex([])),
            patch("smart_drive.cli.cmd_projects.busy_apps_of", return_value=([], False)),
            patch.dict(os.environ, {"SMART_DRIVE_ROOT": str(self.drive_root)}),
        ]
        for p in self._patchers:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patchers):
            p.stop()
        super().tearDown()

    def _seed_git_repo(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        git_dir = path / ".git"
        git_dir.mkdir()
        (path / "README.md").write_text("# Project\n", encoding="utf-8")
        (path / "main.py").write_text("print('hello')\n", encoding="utf-8")
        (path / "utils.py").write_text("def f(): pass\n", encoding="utf-8")
        (path / "core.py").write_text("class C: pass\n", encoding="utf-8")

    def test_projects_organize_apply_triggers_workspace_sync(self) -> None:
        """`smart-drive projects --organize --apply` relocates project and updates workspace file."""
        proj = self.dev_dir / "daily_app"
        self._seed_git_repo(proj)

        # Create workspace file referencing daily_app
        ws_file = self.dev_dir / "Active.code-workspace"
        ws_file.write_text(json.dumps({"folders": [{"path": "daily_app"}]}), encoding="utf-8")

        # Create ROADMAP_KANBAN.md
        kanban = self.dev_dir / "ROADMAP_KANBAN.md"
        kanban.write_text("- [daily_app](daily_app)\n", encoding="utf-8")

        # Run projects --organize --apply
        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            ret = cli_main(["projects", "--root", str(self.drive_root), "--organize", "--apply"])
        self.assertEqual(ret, 0)

        # Confirm relocated to 01_Active_Focus
        target_path = self.dev_dir / "01_Active_Focus" / "daily_app"
        self.assertTrue(target_path.is_dir())
        self.assertFalse(proj.exists())

        # Confirm workspace file updated
        ws_data = json.loads(ws_file.read_text(encoding="utf-8"))
        self.assertEqual(ws_data["folders"][0]["path"], "01_Active_Focus/daily_app")

        # Confirm ROADMAP_KANBAN.md updated
        self.assertIn("[daily_app](01_Active_Focus/daily_app)", kanban.read_text(encoding="utf-8"))

    def test_stage_apply_triggers_workspace_sync(self) -> None:
        """`smart-drive stage <project> <stage> --apply` updates workspace file."""
        proj = self.dev_dir / "scaffold_tool"
        self._seed_git_repo(proj)

        ws_file = self.dev_dir / "Incubator.code-workspace"
        ws_file.write_text(json.dumps({"folders": [{"path": "scaffold_tool"}]}), encoding="utf-8")

        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            ret = cli_main(["stage", "scaffold_tool", "incubator", "--root", str(self.drive_root), "--apply"])
        self.assertEqual(ret, 0)

        target_path = self.dev_dir / "02_Wave_Incubator" / "scaffold_tool"
        self.assertTrue(target_path.is_dir())

        ws_data = json.loads(ws_file.read_text(encoding="utf-8"))
        self.assertEqual(ws_data["folders"][0]["path"], "02_Wave_Incubator/scaffold_tool")

    def _run_cli(self, *args: str) -> "tuple[int, str, str]":
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            ret = cli_main([*args, "--root", str(self.drive_root)])
        return ret, out.getvalue(), err.getvalue()

    def test_stage_twice_with_a_sidecar_written_in_between(self) -> None:
        """macOS writes `._X.code-workspace` after the first stage rewrote X: the second stage still updates X."""
        for name in ("first_app", "second_app"):
            self._seed_git_repo(self.dev_dir / name)
        ws_file = self.dev_dir / "All.code-workspace"
        ws_file.write_text(
            json.dumps({"folders": [{"path": "first_app"}, {"path": "second_app"}]}), encoding="utf-8"
        )
        kanban = self.dev_dir / "ROADMAP_KANBAN.md"
        kanban.write_text("- [first_app](first_app)\n- [second_app](second_app)\n", encoding="utf-8")

        self.assertEqual(self._run_cli("stage", "first_app", "incubator", "--apply")[0], 0)
        (self.dev_dir / "._All.code-workspace").write_bytes(APPLE_DOUBLE_BYTES)
        ret, out, err = self._run_cli("stage", "second_app", "incubator", "--apply")

        self.assertEqual(ret, 0)
        folders = json.loads(ws_file.read_text(encoding="utf-8"))["folders"]
        self.assertEqual(
            [f["path"] for f in folders], ["02_Wave_Incubator/first_app", "02_Wave_Incubator/second_app"]
        )
        self.assertEqual(
            kanban.read_text(encoding="utf-8"),
            "- [first_app](02_Wave_Incubator/first_app)\n- [second_app](02_Wave_Incubator/second_app)\n",
        )
        self.assertIn("Workspaces updated: 1", out)
        self.assertNotIn("Warning", err)

    def test_stage_and_organize_warn_when_the_sync_fails(self) -> None:
        """The folder has moved, so the command succeeds, but it says that the references were not updated."""
        commands = {
            "stage_app": ("stage", "stage_app", "incubator", "--apply"),
            "organize_app": ("projects", "--organize", "--apply"),
        }
        for name, args in commands.items():
            for extra in ((), ("--json",)):
                project = name + "_json" * len(extra)
                with self.subTest(command=args[0], json=bool(extra)):
                    self._seed_git_repo(self.dev_dir / project)
                    argv = [project if a == name else a for a in args]
                    with patch.object(WorkspaceSynchronizer, "sync_all", side_effect=RuntimeError("disk went away")):
                        ret, out, err = self._run_cli(*argv, *extra)

                    self.assertEqual(ret, 0)
                    self.assertFalse((self.dev_dir / project).exists())
                    self.assertIn("Warning:", err)
                    self.assertIn("ROADMAP_KANBAN.md", err)
                    self.assertIn("disk went away", err)
                    if extra:
                        self.assertIsNone(json.loads(out)["workspace_sync"])

    def test_stage_and_organize_warn_when_the_index_fails(self) -> None:
        """The folder moved but the index still lists the old place: the command succeeds and says so."""
        ret, _, err = self._run_cli("index")
        self.assertEqual(ret, 0, err)
        commands = {
            "stage_app": ("stage", "stage_app", "incubator", "--apply", "--json"),
            "organize_app": ("projects", "--organize", "--apply", "--json"),
        }
        for project, args in commands.items():
            with self.subTest(command=args[0]):
                self._seed_git_repo(self.dev_dir / project)
                with patch.object(IndexManager, "update_after_moves", side_effect=RuntimeError("database is locked")):
                    ret, out, err = self._run_cli(*args)
                self.assertEqual(ret, 0)
                self.assertFalse((self.dev_dir / project).exists())
                self.assertIn("database is locked", err)
                self.assertIn("smart-drive update", err)
                self.assertIsNone(json.loads(out)["index_update"])
                self.assertIn("database is locked", json.loads(out)["index_error"])

    def test_stage_updates_the_index_for_what_it_changed(self) -> None:
        """The index follows the project and the workspace file that was rewritten, and nothing else is read."""
        self._seed_git_repo(self.dev_dir / "app")
        workspace = self.dev_dir / "Team.code-workspace"
        workspace.write_text(json.dumps({"folders": [{"path": "app"}]}), encoding="utf-8")
        elsewhere = self.drive_root / "05_Dev_Toolbox"
        elsewhere.mkdir()
        self.assertEqual(self._run_cli("index")[0], 0)
        (elsewhere / "new.py").write_text("# made after the index\n", encoding="utf-8")

        ret, out, err = self._run_cli("stage", "app", "incubator", "--apply", "--json")
        self.assertEqual(ret, 0, err)
        self.assertNotIn("index_error", json.loads(out))
        self.assertGreater(json.loads(out)["index_update"]["added"], 0)

        with DatabaseManager(str(self.drive_root / ".smart_drive" / "index.db")) as db:
            rows = dict(db.get_connection().execute("SELECT path, size FROM files;").fetchall())
        zone = "03_Development_Projects/02_Wave_Incubator/app"
        self.assertIn(f"{zone}/main.py", rows)
        self.assertNotIn("03_Development_Projects/app/main.py", rows)
        self.assertEqual(rows["03_Development_Projects/Team.code-workspace"], workspace.stat().st_size)
        self.assertNotIn("05_Dev_Toolbox/new.py", rows)

    def test_stage_and_organize_name_the_files_they_skipped(self) -> None:
        """A workspace file that cannot be read is named in a warning; --json keeps stdout pure JSON and lists it."""
        bad = self.dev_dir / "Bad.code-workspace"
        bad.write_bytes(b'{"folders": [{"path": "caf\xe9"}]}')
        commands = {
            "stage_app": ("stage", "stage_app", "incubator", "--apply", "--json"),
            "organize_app": ("projects", "--organize", "--apply", "--json"),
        }
        for project, args in commands.items():
            with self.subTest(command=args[0]):
                self._seed_git_repo(self.dev_dir / project)
                ret, out, err = self._run_cli(*args)

                self.assertEqual(ret, 0)
                self.assertIn(f"Warning: {bad} was not updated", err)
                self.assertEqual([e["path"] for e in json.loads(out)["workspace_sync"]["errors"]], [str(bad)])


class TestCheckupHealthWipAndUnorganized(SmartDriveTestCase):
    """Tests health checkup detection for WIP overload and loose unorganized development projects."""

    def setUp(self) -> None:
        super().setUp()
        self.fake_home = self.test_dir / "fake_home"
        self.fake_appdata = self.fake_home / "AppData" / "Roaming"
        self.fake_home.mkdir(parents=True)
        self.fake_appdata.mkdir(parents=True)

        self.drive_root = self.test_dir / "mock_drive"
        self.drive_root.mkdir()
        (self.drive_root / "AGENTS.md").write_text("# Manifest\n", encoding="utf-8")
        (self.drive_root / "GEMINI.md").write_text("# Manifest\n", encoding="utf-8")
        (self.drive_root / ".metadata_never_index").write_text("", encoding="utf-8")

        self.dev_dir = self.drive_root / "03_Development_Projects"
        self.dev_dir.mkdir()

    def test_inspect_dev_projects_health_function(self) -> None:
        """Direct verification of inspect_dev_projects_health helper."""
        # Clean state
        unorg, wip = inspect_dev_projects_health(str(self.drive_root))
        self.assertEqual(unorg, 0)
        self.assertFalse(wip)

        # Seed 6 unorganized projects directly under 03_Development_Projects
        for i in range(1, 7):
            (self.dev_dir / f"loose_project_{i}").mkdir()

        # Seed 4 active projects under 01_Active_Focus
        active_dir = self.dev_dir / "01_Active_Focus"
        active_dir.mkdir()
        for i in range(1, 5):
            (active_dir / f"active_proj_{i}").mkdir()

        unorg, wip = inspect_dev_projects_health(str(self.drive_root))
        self.assertEqual(unorg, 6)
        self.assertTrue(wip)

    def test_checkup_reports_wip_overload_and_recommends_actions(self) -> None:
        """run_checkup detects WIP overload (> 3 active) and loose projects (> 5), recommending commands."""
        # Seed 6 unorganized projects
        for i in range(1, 7):
            p = self.dev_dir / f"proj_loose_{i}"
            p.mkdir()
            (p / "main.py").write_text("x = 1\n", encoding="utf-8")

        # Seed 4 active focus projects (> 3 WIP overload)
        active_dir = self.dev_dir / "01_Active_Focus"
        active_dir.mkdir()
        for i in range(1, 5):
            p = active_dir / f"proj_active_{i}"
            p.mkdir()
            (p / "app.py").write_text("y = 2\n", encoding="utf-8")

        reader = RegistryReader(tree={})
        report = run_checkup(
            root=str(self.drive_root),
            lang="en",
            home=self.fake_home,
            app_data=self.fake_appdata,
            reader=reader,
            scan_c_caches=False,
        )

        self.assertEqual(report["unorganized_dev_projects"], 6)
        self.assertTrue(report["wip_overload"])
        self.assertEqual(report["health"]["unorganized_dev_projects"], 6)
        self.assertTrue(report["health"]["wip_overload"])

        # Check candidate steps include recommendations
        commands = [s["command"] for s in report["next_steps"]]
        self.assertTrue(
            any("smart-drive stage" in cmd for cmd in commands),
            f"Expected smart-drive stage in next_steps, got {commands}",
        )
        self.assertTrue(
            any("smart-drive projects --organize" in cmd for cmd in commands),
            f"Expected smart-drive projects --organize in next_steps, got {commands}",
        )

    def test_evaluate_health_warnings_includes_dev_projects(self) -> None:
        """evaluate_health_warnings appends warnings for WIP overload and unorganized dev projects."""
        warnings = evaluate_health_warnings(
            free_percent=80.0,
            free_bytes=500 * (1024 ** 3),
            total_bytes=1000 * (1024 ** 3),
            trim_enabled=True,
            filesystem="NTFS",
            cluster_size_bytes=4096,
            unorganized_dev_projects=7,
            wip_overload=True,
        )
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any("WIP overload" in w for w in warnings))
        self.assertTrue(any("unorganized development projects" in w for w in warnings))


class TestMcpAutoOrganizeSubzoneProjects(SmartDriveTestCase):
    """Tests MCP tool `ssd_auto_organize` with subzone_projects=True and False."""

    def setUp(self) -> None:
        super().setUp()
        self.drive_root = self.test_dir / "mcp_drive"
        self.drive_root.mkdir()
        (self.drive_root / "AGENTS.md").write_text("# Manifest\n", encoding="utf-8")
        (self.drive_root / "GEMINI.md").write_text("# Manifest\n", encoding="utf-8")
        (self.drive_root / ".metadata_never_index").write_text("", encoding="utf-8")

        self.dev_dir = self.drive_root / "03_Development_Projects"
        self.dev_dir.mkdir()

        self.server = SmartDriveMCPServer(root=str(self.drive_root), rate_limit_enabled=False)

    def _seed_project(self, name: str, files: int = 4) -> Path:
        proj = self.dev_dir / name
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "README.md").write_text("# Project\n", encoding="utf-8")
        for i in range(files):
            (proj / f"mod_{i}.py").write_text(f"# module {i}\n", encoding="utf-8")
        return proj

    def test_mcp_auto_organize_default_false_preserves_behavior(self) -> None:
        """When subzone_projects is False (default), return dict does not have subzone_projects key."""
        self._seed_project("my_project")
        res = self.server.dispatch_tool("ssd_auto_organize", {"apply": False})
        self.assertEqual(res["status"], "dry_run")
        self.assertNotIn("subzone_projects", res)

    def test_mcp_auto_organize_subzone_projects_dry_run(self) -> None:
        """When subzone_projects=True and apply=False, returns simulated subzone move plan."""
        self._seed_project("hackathon_solver")
        res = self.server.dispatch_tool(
            "ssd_auto_organize",
            {"apply": False, "subzone_projects": True},
        )
        self.assertEqual(res["status"], "dry_run")
        self.assertIn("subzone_projects", res)
        sub_info = res["subzone_projects"]
        self.assertEqual(sub_info["status"], "dry_run")
        self.assertEqual(sub_info["planned_count"], 1)
        self.assertEqual(sub_info["planned_moves"][0]["project"], "hackathon_solver")
        self.assertEqual(sub_info["planned_moves"][0]["target_zone"], "04_Hackathons_Pitch")

    def test_mcp_auto_organize_subzone_projects_apply(self) -> None:
        """When subzone_projects=True and apply=True, moves projects and updates workspaces."""
        proj = self._seed_project("hackathon_solver")
        ws_file = self.dev_dir / "Team.code-workspace"
        ws_file.write_text(json.dumps({"folders": [{"path": "hackathon_solver"}]}), encoding="utf-8")

        res = self.server.dispatch_tool(
            "ssd_auto_organize",
            {"apply": True, "subzone_projects": True},
        )
        self.assertEqual(res["status"], "applied")
        self.assertIn("subzone_projects", res)
        sub_info = res["subzone_projects"]
        self.assertEqual(sub_info["status"], "applied")
        self.assertEqual(sub_info["moved_count"], 1)

        # Confirm directory moved
        target = self.dev_dir / "04_Hackathons_Pitch" / "hackathon_solver"
        self.assertTrue(target.is_dir())
        self.assertFalse(proj.exists())

        # Confirm workspace updated
        ws_data = json.loads(ws_file.read_text(encoding="utf-8"))
        self.assertEqual(ws_data["folders"][0]["path"], "04_Hackathons_Pitch/hackathon_solver")
        self.assertNotIn("warnings", res)

    def test_mcp_auto_organize_says_which_step_failed(self) -> None:
        """A step that fails after the move is in `warnings`: the answer stays 'applied', but not silently."""
        steps = {
            "the .code-workspace files": (WorkspaceSynchronizer, "sync_all"),
            "call ssd_update_index": (IndexManager, "update_after_moves"),
        }
        for number, (expected, (owner, method)) in enumerate(steps.items()):
            with self.subTest(step=method):
                project = self._seed_project(f"hackathon_{number}")
                with patch.object(owner, method, side_effect=RuntimeError("disk went away")):
                    res = self.server.dispatch_tool("ssd_auto_organize", {"apply": True, "subzone_projects": True})
                self.assertEqual(res["status"], "applied")
                self.assertEqual(res["subzone_projects"]["moved_count"], 1)
                self.assertFalse(project.exists())
                self.assertEqual(len(res["warnings"]), 1, res["warnings"])
                self.assertIn(expected, res["warnings"][0])
                self.assertIn("disk went away", res["warnings"][0])

    def test_mcp_auto_organize_names_the_files_it_skipped(self) -> None:
        self._seed_project("hackathon_solver")
        bad = self.dev_dir / "Bad.code-workspace"
        bad.write_bytes(b'{"folders": [{"path": "caf\xe9"}]}')
        res = self.server.dispatch_tool("ssd_auto_organize", {"apply": True, "subzone_projects": True})
        self.assertEqual(len(res["warnings"]), 1, res["warnings"])
        self.assertIn(str(bad), res["warnings"][0])

    def test_mcp_auto_organize_says_when_the_plan_is_not_complete(self) -> None:
        """A dry run that could not look at the projects must not read as 'nothing to do'."""
        with patch(
            "smart_drive.core.project_classifier.ProjectClassifier.scan_all_projects", side_effect=OSError("I/O error")
        ):
            res = self.server.dispatch_tool("ssd_auto_organize", {"apply": False, "subzone_projects": True})
        self.assertEqual(res["status"], "dry_run")
        self.assertIn("I/O error", res["warnings"][0])


if __name__ == "__main__":
    unittest.main()
