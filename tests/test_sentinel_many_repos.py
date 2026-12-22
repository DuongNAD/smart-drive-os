"""tests/test_sentinel_many_repos.py - the git check on a drive with hundreds of repositories.

Found on a 2 TB exFAT drive with 289 repositories:
- 59 leftovers of interrupted clones had the branch "error", but no count or warning mentioned them, and a drive with
  nothing else to report was called "All clean and synchronized!";
- git ran once per repository, one after another (18 s).
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from smart_drive.cli.cmd_sentinel import format_ansi_report
from smart_drive.core import sentinel
from smart_drive.core.sentinel import SentinelEngine, check_git_repositories


class TempDriveCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="sd_large_")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def leftover(self, name: str) -> None:
        (self.root / name / ".git" / "objects").mkdir(parents=True)

    def fake_repo(self, name: str) -> None:
        (self.root / name / ".git").mkdir(parents=True)
        (self.root / name / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


class TestUnreadableRepositories(TempDriveCase):
    def test_a_leftover_git_folder_is_counted_with_its_reason(self) -> None:
        self.leftover("tmp/clone1")
        res = check_git_repositories(str(self.root))
        self.assertEqual((res["repos_checked"], res["unreadable_repos"], res["clean_repos"]), (1, 1, 0))
        self.assertEqual(res["details"][0]["branch"], "error")
        self.assertIn("no HEAD", res["details"][0]["error"])

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_a_leftover_inside_a_repository_does_not_report_its_parent(self) -> None:
        subprocess.run(["git", "init", "-q", str(self.root / "outer")], check=True, capture_output=True)
        self.leftover("outer/inner")
        (self.root / "outer" / "new.txt").write_text("x", encoding="utf-8")
        by_path = {d["path"]: d for d in check_git_repositories(str(self.root))["details"]}
        self.assertTrue(by_path["outer"]["is_dirty"])
        self.assertFalse(by_path["outer/inner"]["is_dirty"])
        self.assertIn("error", by_path["outer/inner"])

    def test_the_first_line_git_prints_is_the_reason(self) -> None:
        self.fake_repo("r")
        failed = subprocess.CompletedProcess([], 128, "", "fatal: detected dubious ownership in repository at 'r'\nmore\n")
        with patch.object(sentinel.subprocess, "run", return_value=failed):
            res = check_git_repositories(str(self.root))
        self.assertEqual(res["details"][0]["error"], "fatal: detected dubious ownership in repository at 'r'")

    def test_a_timeout_is_a_reason_too(self) -> None:
        self.fake_repo("r")
        with patch.object(sentinel.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            res = check_git_repositories(str(self.root))
        self.assertIn("took longer", res["details"][0]["error"])

    def test_the_report_warns_and_is_not_called_all_clean(self) -> None:
        for i in range(8):
            self.leftover(f"tmp/clone{i}")
        report = SentinelEngine(str(self.root)).run_health_check(auto_heal=False)
        self.assertTrue(any("8 of 8 repositories could not be read" in w for w in report["warnings"]))
        text = format_ansi_report(report, color=False)
        self.assertNotIn("All clean", text)
        self.assertIn("Unreadable: 8", text)
        self.assertEqual(text.count("could not be read ("), 5)
        self.assertIn("and 3 more", text)


class TestGitRunsSideBySide(TempDriveCase):
    def test_repositories_are_read_in_parallel_and_stay_in_order(self) -> None:
        names = [f"r{i}" for i in range(4)]
        for name in names:
            self.fake_repo(name)
        meeting = threading.Barrier(4, timeout=20)  # breaks unless four git calls are open at once

        def run(*_args: Any, **_kwargs: Any) -> "subprocess.CompletedProcess[str]":
            meeting.wait()
            return subprocess.CompletedProcess([], 0, "## main\n", "")

        with patch.object(sentinel.subprocess, "run", side_effect=run):
            res = check_git_repositories(str(self.root))
        self.assertEqual(res["clean_repos"], 4)
        self.assertEqual(sorted(names), sorted(d["path"] for d in res["details"]))


if __name__ == "__main__":
    unittest.main()
