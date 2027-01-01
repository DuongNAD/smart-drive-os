"""tests/test_index_excludes.py - Choosing which folders the search index leaves out.

Git worktrees, dependencies and build output filled the index of a development machine with millions of files nobody
searches for, and the only way out was to patch the program. The rules are kept with the drive, so `index`, `update`,
the commands that move folders and the MCP server all follow them.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
from typing import List, Set, Tuple

from smart_drive.cli.main import main
from smart_drive.indexer.db import DatabaseManager
from smart_drive.indexer.excludes import ExcludeRuleError, FolderExcludes, change_rules, load_rules, settings_path
from smart_drive.indexer.manager import IndexManager, sync_index_after_moves
from smart_drive.mcp.server import SmartDriveMCPServer
from tests.helpers import SmartDriveTestCase


class TestRules(SmartDriveTestCase):
    """What a rule means, without a drive."""

    def left_out(self, rules: List[str], path: str) -> bool:
        return FolderExcludes(rules=rules).why(path) is not None

    def test_a_name_counts_anywhere_and_covers_what_is_below(self) -> None:
        for path in ("node_modules", "web/node_modules", "web/Node_Modules/pkg/lib"):
            self.assertTrue(self.left_out(["node_modules"], path), path)
        self.assertFalse(self.left_out(["node_modules"], "web/node_modules_notes"))

    def test_patterns_and_paths(self) -> None:
        for rules, path, expected in (
            (["*-wt"], "work/app-wt/src", True),
            (["*-wt"], "work/app-wtx", False),
            (["work/big"], "work/big/a", True),
            (["work/big"], "other/work/big", False),
            (["work/*"], "work/a", True),
            (["work/*"], "work", False),
            (["work/*/tmp"], "work/a/b/tmp", False),  # `*` is part of one name
            (["/Backup"], "Backup", True),
            (["/Backup"], "work/Backup", False),
            (["app [old]"], "work/app [old]", True),  # also a pattern, which would not match its own name
        ):
            with self.subTest(rules=rules, path=path):
                self.assertIs(self.left_out(rules, path), expected)

    def test_the_last_rule_that_matches_decides(self) -> None:
        self.assertTrue(self.left_out([], "Downloads"))
        self.assertFalse(self.left_out(["!Downloads"], "Downloads"))
        self.assertFalse(self.left_out([".*", "!.github"], "app/.github"))
        self.assertTrue(self.left_out([".*", "!.github"], "app/.cache"))
        self.assertTrue(self.left_out(["!.github", ".*"], "app/.github"))

    def test_the_index_never_holds_itself(self) -> None:
        for rule in ("!.smart_drive", "!*", "!.*"):
            self.assertTrue(self.left_out([rule], ".smart_drive"), rule)


class TestKeepingRules(SmartDriveTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.test_dir / "drive"
        (self.root / "work" / "big").mkdir(parents=True)
        self.settings = Path(settings_path(str(self.root)))

    def change(self, **options: List[str]) -> List[str]:
        return change_rules(str(self.root), **options)

    def test_rules_add_up_and_the_opposite_takes_one_away(self) -> None:
        self.assertEqual(self.change(exclude=["*-wt", "target/"]), ["*-wt", "target"])
        self.assertEqual(self.change(exclude=["TARGET", "work\\big"]), ["*-wt", "TARGET", "work/big"])
        self.assertEqual(self.change(include=["target"]), ["*-wt", "work/big"])
        self.assertEqual(self.change(include=["keep-wt"]), ["*-wt", "work/big", "!keep-wt"])
        self.assertEqual(self.change(exclude=["keep-wt"]), ["*-wt", "work/big"])
        self.assertEqual(load_rules(str(self.root)), ["*-wt", "work/big"])

    def test_defaults_need_no_rule_and_can_be_brought_back(self) -> None:
        self.assertEqual(self.change(exclude=["Downloads"]), [])
        self.assertEqual(self.change(include=["downloads"]), ["!downloads"])
        self.assertEqual(self.change(exclude=["Downloads"]), [])

    def test_a_name_is_wider_than_the_same_folder_at_the_root(self) -> None:
        self.assertEqual(self.change(exclude=["/media", "media"]), ["/media", "media"])
        self.assertFalse(FolderExcludes(rules=self.change(include=["media"])).why("media"))

    def test_a_folder_at_the_root_may_be_named_like_one_of_the_system(self) -> None:
        name = next(entry.name for entry in Path(self.root.anchor).iterdir() if entry.is_dir() and entry.name.isalpha())
        self.assertEqual(self.change(exclude=[f"/{name}"]), [f"/{name}"])

    def test_a_full_path_becomes_a_path_from_the_root(self) -> None:
        outside = self.test_dir / "elsewhere"
        outside.mkdir()
        self.assertEqual(self.change(exclude=[str(self.root / "work" / "big")]), ["work/big"])
        self.assertEqual(self.change(exclude=[str(self.root / "work")]), ["work/big", "/work"])
        with self.assertRaises(ExcludeRuleError):
            self.change(exclude=[str(outside)])

    def test_rules_that_cannot_work_are_refused(self) -> None:
        self.change(exclude=["work"])
        for options in (
            {"exclude": [""]}, {"exclude": ["/"]}, {"exclude": ["../x"]}, {"exclude": ["!work"]},
            {"include": [".smart_drive"]}, {"include": ["work/big"]},
        ):
            with self.subTest(**options), self.assertRaises(ExcludeRuleError):
                self.change(**options)
        self.assertEqual(load_rules(str(self.root)), ["work"])

    def test_other_settings_stay_and_a_damaged_file_is_not_overwritten(self) -> None:
        self.settings.parent.mkdir()
        self.settings.write_text('{"git_owner": "me"}', encoding="utf-8")
        self.change(exclude=["*-wt"])
        self.assertEqual(json.loads(self.settings.read_text("utf-8")), {"git_owner": "me", "index_exclude": ["*-wt"]})
        for damaged in ("{not json", "[]"):
            self.settings.write_text(damaged, encoding="utf-8")
            with self.assertRaises(ExcludeRuleError):
                self.change(exclude=["target"])
            self.assertEqual(self.settings.read_text("utf-8"), damaged)
            self.assertEqual(load_rules(str(self.root)), [])


class TestTheIndexFollowsTheRules(SmartDriveTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.create_mock_drive()
        self.keep("03_Development_Projects/app/main.py")
        self.keep("03_Development_Projects/app-wt/main.py")
        self.keep("Downloads/manual.txt")
        self.run_cli("index")

    def keep(self, rel: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")

    def run_cli(self, *argv: str) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([argv[0], "--root", str(self.root), *argv[1:]])
        return code, out.getvalue(), err.getvalue()

    def indexed(self) -> Set[str]:
        """The files of this test that the index holds."""
        with DatabaseManager(str(self.root / ".smart_drive" / "index.db")) as db:
            rows = [row[0] for row in db.get_connection().execute("SELECT path FROM files;")]
        return {row for row in rows if row.endswith(("main.py", "manual.txt"))}

    APP, WORKTREE, MANUAL = "03_Development_Projects/app/main.py", "03_Development_Projects/app-wt/main.py", "Downloads/manual.txt"

    def test_update_remembers_what_to_leave_out(self) -> None:
        self.assertEqual(self.indexed(), {self.APP, self.WORKTREE})
        code, out, _ = self.run_cli("update", "--exclude", "*-wt", "--include", "Downloads")
        self.assertEqual(code, 0)
        self.assertIn("*-wt, !Downloads", out)
        self.assertEqual(self.indexed(), {self.APP, self.MANUAL})
        for command in ("update", "index"):  # later runs, without the options
            self.assertEqual(self.run_cli(command)[0], 0)
            self.assertEqual(self.indexed(), {self.APP, self.MANUAL}, command)

    def test_updating_a_folder_left_out_takes_it_out_and_says_so(self) -> None:
        change_rules(str(self.root), exclude=["*-wt"])
        code, _, err = self.run_cli("update", "03_Development_Projects/app-wt")
        self.assertEqual(code, 0)
        self.assertIn("left out of the index by '*-wt'", err)
        self.assertEqual(self.indexed(), {self.APP})
        self.assertEqual(self.run_cli("update", "--quiet", "03_Development_Projects/app-wt"), (0, "", ""))

    def test_an_agent_is_told_why_its_folder_is_not_found(self) -> None:
        change_rules(str(self.root), exclude=["*-wt"])
        server = SmartDriveMCPServer(root=str(self.root), rate_limit_enabled=False)
        res = server.dispatch_tool("ssd_update_index", {"directory": "03_Development_Projects/app-wt"})
        self.assertIn("--include \"*-wt\"", res["note"])
        self.assertNotIn("note", server.dispatch_tool("ssd_update_index", {"directory": "03_Development_Projects/app"}))

    def test_a_folder_moved_to_a_place_left_out_leaves_the_index(self) -> None:
        change_rules(str(self.root), exclude=["99_Old"])
        old, new = self.root / "03_Development_Projects" / "app", self.root / "99_Old" / "app"
        new.parent.mkdir()
        os.rename(old, new)
        stats, error = sync_index_after_moves(str(self.root), [(str(old), str(new))])
        self.assertIsNone(error)
        self.assertEqual(stats["deleted"], 1)
        self.assertEqual(self.indexed(), {self.WORKTREE})

    def test_a_mistake_changes_nothing(self) -> None:
        for argv, expected in (
            (("update", "--exclude", "../x"), 1),
            (("update", "--exclude", "*-wt", "03_Development_Projects/app"), 2),
        ):
            with self.subTest(argv=argv):
                code, _, err = self.run_cli(*argv)
                self.assertEqual(code, expected)
                self.assertTrue(err.startswith("Error: "), err)
        self.assertEqual(load_rules(str(self.root)), [])
        self.assertEqual(self.indexed(), {self.APP, self.WORKTREE})

    def test_exclude_dirs_given_in_code_still_replaces_everything(self) -> None:
        change_rules(str(self.root), exclude=["*-wt"])
        with DatabaseManager(str(self.root / ".smart_drive" / "index.db")) as db:
            IndexManager(db, str(self.root), exclude_dirs={"App", "smart_drive_os"}).full_index()
        self.assertEqual(self.indexed(), {self.WORKTREE, self.MANUAL})
