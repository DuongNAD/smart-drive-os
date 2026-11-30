"""tests/test_sentinel.py - Comprehensive Unit Tests for SentinelEngine & Health Audit.

100% Python Standard Library unittest.
Tests Tiers 1, 2, 3:
- Anti-indexing shield detection (.metadata_never_index, .fseventsd/no_log).
- Automatic self-healing of missing shields (auto_heal=True).
- Search database connectivity and SQLite PRAGMA quick_check validation.
- exFAT safety auditing (Windows forbidden characters and symlink checks).
- SentinelEngine integrated health audit (HealthReport data structure and properties).
- Resilience to unmounted/non-existent paths.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from collections import namedtuple
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

# Add project root to sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from smart_drive.core.sentinel import (
        HealthReport,
        SentinelEngine,
        check_and_heal_shields,
        check_disk_capacity,
        check_exfat_safety,
        check_git_repositories,
        check_search_database,
        get_default_db_path,
    )
except (ImportError, ModuleNotFoundError):
    sentinel_path = PROJECT_ROOT / "smart_drive" / "core" / "sentinel.py"
    if sentinel_path.exists():
        # Direct load to bypass incomplete package __init__ during concurrent worker builds
        spec = importlib.util.spec_from_file_location("smart_drive_core_sentinel", sentinel_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["smart_drive_core_sentinel"] = mod
        spec.loader.exec_module(mod)
        HealthReport = mod.HealthReport
        SentinelEngine = mod.SentinelEngine
        check_and_heal_shields = mod.check_and_heal_shields
        check_exfat_safety = mod.check_exfat_safety
        check_git_repositories = mod.check_git_repositories
        check_search_database = mod.check_search_database
        get_default_db_path = mod.get_default_db_path
    else:
        sys.path.insert(0, r"D:\teamwork_projects\smart_drive_manager")
        from smart_drive_manager import (
            check_and_heal_shields,
            check_search_database,
            check_exfat_safety,
            check_git_repositories,
        )

from tests.helpers import SmartDriveTestCase


class TestShieldVerificationAndHealing(SmartDriveTestCase):
    """Tier 1 & Tier 2: Shield checking and automatic self-healing."""

    def test_missing_shields_auto_healed(self) -> None:
        """When shields are missing, check_and_heal_shields creates them if auto_heal=True."""
        root = self.test_dir / "shield_heal_test"
        root.mkdir()

        res = check_and_heal_shields(str(root), auto_heal=True)
        self.assertTrue(res["all_healthy"])
        self.assertTrue(res["auto_healed"])
        self.assertTrue((root / ".metadata_never_index").exists())
        self.assertTrue((root / ".fseventsd" / "no_log").exists())

    def test_missing_shields_not_healed_when_disabled(self) -> None:
        """When auto_heal=False, missing shields are reported without creation."""
        root = self.test_dir / "shield_no_heal"
        root.mkdir()

        res = check_and_heal_shields(str(root), auto_heal=False)
        self.assertFalse(res["all_healthy"])
        self.assertFalse(res["auto_healed"])
        self.assertFalse((root / ".metadata_never_index").exists())

    def test_existing_shields_remain_healthy(self) -> None:
        """When shields already exist, auto_healed is False and all_healthy is True."""
        mock_root = self.create_mock_drive()
        res = check_and_heal_shields(str(mock_root), auto_heal=True)
        self.assertTrue(res["all_healthy"])
        self.assertFalse(res["auto_healed"])


class TestDatabaseIntegrityCheck(SmartDriveTestCase):
    """Tier 1: SQLite FTS5 database existence and PRAGMA quick_check."""

    def test_database_not_found(self) -> None:
        """Reports exists=False when database file does not exist."""
        root = self.test_dir / "no_db_dir"
        root.mkdir()

        info = check_search_database(str(root))
        self.assertFalse(info["exists"])
        self.assertFalse(info["healthy"])

    def test_database_healthy(self) -> None:
        """Valid SQLite database passes PRAGMA quick_check."""
        root = self.test_dir / "with_db_dir"
        root.mkdir()
        db_file = root / ".smart_drive" / "index.db"

        # Initialize valid database
        try:
            from smart_drive.indexer.db import DatabaseManager
        except (ImportError, ModuleNotFoundError):
            sys.path.insert(0, r"D:\teamwork_projects\smart_drive_manager")
            from indexer.db import DatabaseManager

        with DatabaseManager(str(db_file)) as db:
            db.initialize_schema()

        info = check_search_database(str(root), db_path=str(db_file))
        self.assertTrue(info["exists"])
        self.assertTrue(info["healthy"])
        self.assertEqual(info["quick_check"], "ok")


class TestSentinelEngineExecution(SmartDriveTestCase):
    """Tier 1 & Tier 2: SentinelEngine health check and resilience."""

    def test_sentinel_health_check_on_mock_drive(self) -> None:
        """SentinelEngine returns healthy status on mock drive with shields and DB."""
        mock_root = self.create_mock_drive()
        db_path = mock_root / ".smart_drive" / "index.db"

        try:
            from smart_drive.indexer.db import DatabaseManager
        except (ImportError, ModuleNotFoundError):
            sys.path.insert(0, r"D:\teamwork_projects\smart_drive_manager")
            from indexer.db import DatabaseManager

        with DatabaseManager(str(db_path)) as db:
            db.initialize_schema()

        engine = SentinelEngine(str(mock_root))
        report = engine.run_health_check()

        self.assertIsInstance(report, dict)
        self.assertTrue(report.get("is_healthy", False))
        self.assertIn("anti_indexing_shields", report)
        self.assertIn("database", report)
        self.assertIn("mount", report)
        self.assertTrue(report["mount"]["is_mounted"])

    def test_sentinel_handles_nonexistent_drive_gracefully(self) -> None:
        """Checking a non-existent drive returns is_mounted=False and is_healthy=False."""
        engine = SentinelEngine(str(self.test_dir / "non_existent_mount_path"))
        report = engine.run_health_check()

        self.assertFalse(report.get("is_healthy", True))
        self.assertFalse(report.get("is_mounted", True))


class TestSentinelCapacityAndGitPruning(SmartDriveTestCase):
    """Capacity alerts and build-tree pruning during git discovery."""

    _Usage = namedtuple("usage", ["total", "used", "free"])

    def test_capacity_thresholds_and_sentinel_health(self) -> None:
        mock_root = self.create_mock_drive()
        engine = SentinelEngine(str(mock_root))

        total = 1000 * (1024 ** 3)
        # Critical (<5% free) marks Sentinel unhealthy
        with patch("smart_drive.core.sentinel.shutil.disk_usage", return_value=self._Usage(total, total - 30 * (1024 ** 3), 30 * (1024 ** 3))):
            rep = engine.run_health_check()
            self.assertEqual(rep["capacity"]["status"], "critical")
            self.assertFalse(rep.is_healthy)
            self.assertEqual(rep.status, "unhealthy")
            self.assertTrue(rep["warnings"])

        # Warning (5%-15% free) adds warning while remaining healthy
        with patch("smart_drive.core.sentinel.shutil.disk_usage", return_value=self._Usage(total, total - 100 * (1024 ** 3), 100 * (1024 ** 3))):
            rep = engine.run_health_check()
            self.assertEqual(rep["capacity"]["status"], "warning")
            self.assertTrue(rep.is_healthy)
            self.assertTrue(rep["warnings"])

        # Healthy (>=15% free) leaves warnings clear
        with patch("smart_drive.core.sentinel.shutil.disk_usage", return_value=self._Usage(total, total - 400 * (1024 ** 3), 400 * (1024 ** 3))):
            rep = engine.run_health_check()
            self.assertEqual(rep["capacity"]["status"], "ok")
            self.assertTrue(rep.is_healthy)
            self.assertEqual(rep["warnings"], [])

    def test_check_git_repositories_prunes_build_and_cachedir_tag_trees(self) -> None:
        root = self.test_dir / "git_prune_drive"
        (root / "real_repo" / ".git").mkdir(parents=True)
        (root / "target" / "nested_repo" / ".git").mkdir(parents=True)
        (root / "venv" / "pkg_repo" / ".git").mkdir(parents=True)
        (root / "build" / "sub_repo" / ".git").mkdir(parents=True)
        (root / "custom_target").mkdir(parents=True)
        (root / "custom_target" / "CACHEDIR.TAG").write_bytes(
            b"Signature: 8a477f597d28d172789f06886806bc55\n"
        )
        (root / "custom_target" / "sub_repo" / ".git").mkdir(parents=True)

        res = check_git_repositories(str(root), max_depth=4)
        paths = [d["path"] for d in res["details"]]
        self.assertEqual(paths, ["real_repo"])

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_worktree_made_on_another_system_reports_its_branch(self) -> None:
        # a worktree made on the other system records that system's absolute path in `.git` and in the back link;
        # the sentinel must read its real branch through the copy on this drive and leave both files as they were
        root = self.test_dir / "foreign_wt_drive"
        repo = root / "projects" / "main_repo"
        wt = root / "wt" / "feature-wt"
        repo.mkdir(parents=True)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main"]
        subprocess.run([*git, "init", "-q", str(repo)], check=True)
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        subprocess.run([*git, "-C", str(repo), "add", "a.txt"], check=True)
        subprocess.run([*git, "-C", str(repo), "commit", "-q", "-m", "a"], check=True)
        subprocess.run([*git, "-C", str(repo), "worktree", "add", "-q", "-b", "feat/x", str(wt)], check=True)

        foreign = "/Volumes/OTHER" if os.name == "nt" else "D:"
        dot_git = wt / ".git"
        back_link = repo / ".git" / "worktrees" / "feature-wt" / "gitdir"
        # Git for Windows marks a worktree's `.git` file hidden, and opening a hidden file with "w" fails there with
        # PermissionError; "r+b" opens the existing file, so rewrite it in place
        for path, text in (
            (dot_git, f"gitdir: {foreign}/projects/main_repo/.git/worktrees/feature-wt\n"),
            (back_link, f"{foreign}/wt/feature-wt/.git\n"),
        ):
            with open(path, "r+b") as handle:
                handle.write(text.encode())
                handle.truncate()
        before = (dot_git.read_bytes(), back_link.read_bytes())

        res = check_git_repositories(str(root), max_depth=4)
        by_path = {d["path"]: d for d in res["details"]}
        self.assertEqual(by_path["wt/feature-wt"]["branch"], "feat/x")
        self.assertFalse(by_path["wt/feature-wt"]["is_dirty"])
        self.assertEqual(by_path["projects/main_repo"]["branch"], "main")
        self.assertEqual((dot_git.read_bytes(), back_link.read_bytes()), before)

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_foreign_gitdir_of_another_worktree_is_not_borrowed(self) -> None:
        # the back link must name this folder: a `.git` file that points at another worktree's git dir stays "error"
        root = self.test_dir / "foreign_wt_mismatch"
        repo = root / "main_repo"
        repo.mkdir(parents=True)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main"]
        subprocess.run([*git, "init", "-q", str(repo)], check=True)
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        subprocess.run([*git, "-C", str(repo), "add", "a.txt"], check=True)
        subprocess.run([*git, "-C", str(repo), "commit", "-q", "-m", "a"], check=True)
        subprocess.run([*git, "-C", str(repo), "worktree", "add", "-q", "-b", "feat/y", str(root / "real-wt")], check=True)
        stray = root / "stray"
        stray.mkdir()
        (stray / ".git").write_text("gitdir: D:/main_repo/.git/worktrees/real-wt\n", encoding="utf-8")

        res = check_git_repositories(str(root), max_depth=4)
        by_path = {d["path"]: d for d in res["details"]}
        self.assertEqual(by_path["stray"]["branch"], "error")
        self.assertEqual(by_path["real-wt"]["branch"], "feat/y")

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_crlf_checkout_from_windows_is_not_counted_as_uncommitted(self) -> None:
        # a checkout made on Windows holds CRLF copies of files committed with LF; only a real edit counts, even when
        # the repository itself sets core.autocrlf=false
        root = self.test_dir / "crlf_drive"
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main"]
        for name in ("from_windows", "edited"):
            repo = root / name
            repo.mkdir(parents=True)
            subprocess.run([*git, "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "core.autocrlf", "false"], check=True)
            (repo / "notes.md").write_bytes(b"line one\nline two\n")
            subprocess.run([*git, "-C", str(repo), "add", "notes.md"], check=True)
            subprocess.run([*git, "-C", str(repo), "commit", "-q", "-m", "a"], check=True)
            # check the file out the way Git for Windows does (core.autocrlf=true): CRLF in the working file, and the
            # size and time of that CRLF file in the index
            (repo / "notes.md").unlink()
            subprocess.run(["git", "-c", "core.autocrlf=true", "-C", str(repo), "checkout", "-q", "--", "notes.md"], check=True)
            self.assertEqual((repo / "notes.md").read_bytes(), b"line one\r\nline two\r\n")
            # the drive then reaches another system: the file times no longer match the index
            os.utime(repo / "notes.md", (1_000_000_000, 1_000_000_000))
        (root / "edited" / "notes.md").write_bytes(b"line one\r\nline 2\r\n")

        res = check_git_repositories(str(root), max_depth=4)
        by_path = {d["path"]: d for d in res["details"]}
        self.assertFalse(by_path["from_windows"]["is_dirty"])
        self.assertEqual(by_path["from_windows"]["uncommitted_count"], 0)
        self.assertTrue(by_path["edited"]["is_dirty"])
        self.assertEqual(by_path["edited"]["uncommitted_count"], 1)

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_untracked_appledouble_files_are_not_uncommitted_work(self) -> None:
        # macOS leaves `._name` beside files on exFAT and Finder a .DS_Store; they are counted apart, while a real
        # untracked file, and a tracked file whose name starts with "._", still count
        root = self.test_dir / "appledouble_drive"
        repo = root / "repo"
        repo.mkdir(parents=True)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main"]
        subprocess.run([*git, "init", "-q", str(repo)], check=True)
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        (repo / "._kept").write_text("tracked\n", encoding="utf-8")
        subprocess.run([*git, "-C", str(repo), "add", "a.txt", "._kept"], check=True)
        subprocess.run([*git, "-C", str(repo), "commit", "-q", "-m", "a"], check=True)
        (repo / "sub").mkdir()
        (repo / "sub" / "b.txt").write_text("b\n", encoding="utf-8")
        subprocess.run([*git, "-C", str(repo), "add", "sub/b.txt"], check=True)
        subprocess.run([*git, "-C", str(repo), "commit", "-q", "-m", "b"], check=True)

        (repo / "._a.txt").write_bytes(b"\x00\x05\x16\x07")
        (repo / "sub" / "._b.txt").write_bytes(b"\x00\x05\x16\x07")
        (repo / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1")
        res = check_git_repositories(str(root), max_depth=4)
        detail = {d["path"]: d for d in res["details"]}["repo"]
        self.assertFalse(detail["is_dirty"])
        self.assertEqual(detail["uncommitted_count"], 0)
        self.assertEqual(detail["os_metadata_untracked"], 3)
        self.assertEqual(res["clean_repos"], 1)

        (repo / "notes.txt").write_text("real\n", encoding="utf-8")
        (repo / "._kept").write_text("edited\n", encoding="utf-8")
        detail = {d["path"]: d for d in check_git_repositories(str(root), max_depth=4)["details"]}["repo"]
        self.assertTrue(detail["is_dirty"])
        self.assertEqual(detail["uncommitted_count"], 2)
        self.assertEqual(detail["os_metadata_untracked"], 3)

    def test_status_json_includes_capacity(self) -> None:
        from smart_drive.cli.main import main as cli_main

        mock_root = self.create_mock_drive()
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli_main(["status", "--root", str(mock_root), "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertIn("capacity", data)
        self.assertGreater(data["capacity"]["total_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
