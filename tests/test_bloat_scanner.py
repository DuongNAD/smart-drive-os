"""tests/test_bloat_scanner.py - Tests for Dev-Artifact Bloat Scanner and Safe Purge."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from smart_drive.cli.main import main as cli_main
from smart_drive.core import bloat_scanner
from smart_drive.core.bloat_scanner import BloatScanner, purge_bloat
from smart_drive.core.system_refs import SystemRefIndex


class TestBloatScanner(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="sd_bloat_test_")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def _write(self, rel: str, data: bytes = b"x") -> Path:
        p = self.root.joinpath(*rel.split("/"))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def test_detects_all_six_kinds_including_custom_cargo_tag(self) -> None:
        cargo_tag = b"Signature: 8a477f597d28d172789f06886806bc55\n# Created by cargo.\n"
        self._write("rust_app/Cargo.toml", b"[package]\nname='rust_app'\n")
        self._write("rust_app/target/CACHEDIR.TAG", cargo_tag)
        self._write("rust_app/target/debug/lib.rlib", b"A" * 100)
        self._write("ox_claude/target-196/CACHEDIR.TAG", cargo_tag)
        self._write("ox_claude/target-196/debug/app.bin", b"B" * 200)
        self._write("web/package.json", b"{}")
        self._write("web/node_modules/pkg/index.js", b"C" * 50)
        self._write("web/.next/cache/chunk.js", b"D" * 50)
        self._write("php/composer.json", b"{}")
        self._write("php/vendor/autoload.php", b"E" * 50)
        self._write("py/.venv/pyvenv.cfg", b"home = /usr/bin\n")
        self._write("py/.venv/Lib/mod.py", b"F" * 50)
        self._write(".rustup/toolchains/stable/share/doc/rust/html/index.html", b"G" * 50)

        scanner = BloatScanner(
            str(self.root),
            cluster_size=524_288,
            system_refs=SystemRefIndex([]),
            mcp_paths=[],
            running_exes=[],
        )
        rep = scanner.scan()
        kinds_found = {f["kind"] for f in rep["findings"]}
        rels_found = {f["rel_path"] for f in rep["findings"]}

        self.assertEqual(
            kinds_found,
            {"rust-target", "node-modules", "composer-vendor", "python-venv", "web-build", "toolchain-docs"},
        )
        self.assertIn("rust_app/target", rels_found)
        self.assertIn("ox_claude/target-196", rels_found)
        self.assertIn("web/node_modules", rels_found)
        self.assertIn("web/.next", rels_found)
        self.assertIn("php/vendor", rels_found)
        self.assertIn("py/.venv", rels_found)
        self.assertIn(".rustup/toolchains/stable/share/doc/rust/html", rels_found)

    def test_cluster_math_includes_directory_cluster_overhead(self) -> None:
        self._write("web/package.json", b"{}")
        self._write("web/node_modules/a/b/file1.js", b"x")
        self._write("web/node_modules/a/b/file2.js", b"y")

        rep_512k = BloatScanner(
            str(self.root), cluster_size=524_288, system_refs=SystemRefIndex([]), mcp_paths=[], running_exes=[]
        ).scan()
        rep_4k = BloatScanner(
            str(self.root), cluster_size=4096, system_refs=SystemRefIndex([]), mcp_paths=[], running_exes=[]
        ).scan()

        f512 = rep_512k["findings"][0]
        f4 = rep_4k["findings"][0]
        self.assertEqual(f512["file_count"], 2)
        self.assertEqual(f512["dir_count"], 3)  # node_modules, a, b
        self.assertEqual(f512["allocated_bytes"], 2 * 524_288)
        self.assertEqual(f512["dir_allocated_bytes"], 3 * 524_288)
        self.assertEqual(f512["total_physical_bytes"], 5 * 524_288)
        self.assertEqual(f4["total_physical_bytes"], 5 * 4096)

    def test_active_process_splits_rust_target_by_profile(self) -> None:
        self._write("ox/Cargo.toml", b"[package]\nname='ox'\n")
        live_bin = self._write("ox/target/release/ox.exe", b"MZ")
        self._write("ox/target/debug/incremental/data.bin", b"Z" * 100)

        scanner = BloatScanner(
            str(self.root),
            cluster_size=4096,
            system_refs=SystemRefIndex([]),
            mcp_paths=[],
            running_exes=[str(live_bin)],
        )
        rep = scanner.scan()
        by_rel = {f["rel_path"]: f for f in rep["findings"]}

        self.assertIn("ox/target/release", by_rel)
        self.assertIn("ox/target/debug", by_rel)
        self.assertFalse(by_rel["ox/target/release"]["reclaimable"])
        self.assertEqual(by_rel["ox/target/release"]["blocked_reason"], "active_process")
        self.assertTrue(by_rel["ox/target/debug"]["reclaimable"])

        # Dry run changes nothing; apply deletes only debug and preserves running release
        dry = purge_bloat(rep, str(self.root), dry_run=True)
        self.assertEqual(dry["planned_count"], 1)
        self.assertEqual(dry["items"], ["ox/target/debug"])
        self.assertTrue((self.root / "ox/target/debug").exists())

        applied = purge_bloat(rep, str(self.root), dry_run=False)
        self.assertEqual(applied["deleted_count"], 1)
        self.assertEqual(applied["failed_count"], 0)
        self.assertFalse((self.root / "ox/target/debug").exists())
        self.assertTrue(live_bin.is_file())

    def test_mcp_and_git_tracked_items_are_blocked_and_never_deleted(self) -> None:
        mcp_nm = self._write("mcp/node_modules/pkg/index.js", b"1")
        self._write("mcp/package.json", b"{}")
        free_nm = self._write("scratch/node_modules/pkg/index.js", b"2")
        self._write("scratch/package.json", b"{}")

        repo = self.root / "php_repo"
        self._write("php_repo/composer.json", b"{}")
        self._write("php_repo/vendor/autoload.php", b"<?php")
        if shutil.which("git"):
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "add", "composer.json", "vendor/autoload.php"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        scanner = BloatScanner(
            str(self.root),
            cluster_size=4096,
            system_refs=SystemRefIndex([]),
            mcp_paths=[str(self.root / "mcp/dist/index.mjs"), str(mcp_nm)],
            running_exes=[],
        )
        rep = scanner.scan()
        by_rel = {f["rel_path"]: f for f in rep["findings"]}

        self.assertFalse(by_rel["mcp/node_modules"]["reclaimable"])
        self.assertEqual(by_rel["mcp/node_modules"]["blocked_reason"], "mcp_server")
        self.assertTrue(by_rel["scratch/node_modules"]["reclaimable"])
        if shutil.which("git"):
            self.assertFalse(by_rel["php_repo/vendor"]["reclaimable"])
            self.assertEqual(by_rel["php_repo/vendor"]["blocked_reason"], "git_tracked")

        purge_res = purge_bloat(rep, str(self.root), dry_run=False)
        self.assertFalse(free_nm.exists())
        self.assertTrue(mcp_nm.is_file())
        if shutil.which("git"):
            self.assertTrue((repo / "vendor/autoload.php").is_file())
            self.assertGreaterEqual(purge_res["skipped_blocked"], 2)

    def test_cli_bloat_kind_filter_and_json_output(self) -> None:
        self._write("app/package.json", b"{}")
        self._write("app/node_modules/a.js", b"x")
        self._write("rust/Cargo.toml", b"[package]\nname='r'\n")
        self._write("rust/target/debug/a.o", b"y")

        out = io.StringIO()
        with patch("smart_drive.core.bloat_scanner.collect_registered_mcp_paths", return_value=set()), \
                patch("smart_drive.core.bloat_scanner.running_executable_paths", return_value=set()), \
                patch.object(SystemRefIndex, "collect", return_value=SystemRefIndex([])):
            with contextlib.redirect_stdout(out):
                rc = cli_main(["bloat", "--root", str(self.root), "--kind", "node-modules", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertEqual([f["rel_path"] for f in data["findings"]], ["app/node_modules"])


def _can_link(folder: Path) -> bool:
    try:
        os.symlink(folder, folder / "probe", target_is_directory=True)
    except (OSError, NotImplementedError):
        return False
    (folder / "probe").unlink()
    return True


class TestBloatInUse(unittest.TestCase):
    """What is in use stays: a project worked on lately, and a tree that another folder reaches through a link."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="sd_bloat_use_")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def _web_app(self, rel: str, days: float) -> Path:
        """A project with a node_modules whose every file and folder was last written `days` ago."""
        app = self.root.joinpath(*rel.split("/"))
        package = app / "node_modules" / "pkg" / "index.js"
        package.parent.mkdir(parents=True)
        package.write_bytes(b"x" * 50)
        (app / "package.json").write_bytes(b"{}")
        self._age(app, days)
        return app

    @staticmethod
    def _age(folder: Path, days: float) -> None:
        when = time.time() - days * 86_400
        for path in [*folder.rglob("*"), folder]:
            if not path.is_symlink():
                os.utime(path, (when, when))

    def _scan(self, **options: object) -> dict:
        scanner = BloatScanner(
            str(self.root), cluster_size=4096, system_refs=SystemRefIndex([]), mcp_paths=[], running_exes=[], **options
        )
        return {f["rel_path"]: f for f in scanner.scan()["findings"]}

    def _git(self, folder: Path, *args: str) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(folder), *args],
            check=True, capture_output=True, env=env,
        )

    def test_a_project_worked_on_lately_is_kept_when_asked(self) -> None:
        self._web_app("old_app", days=40)
        self._web_app("new_app", days=2)
        found = self._scan()
        self.assertEqual({rel: f["idle_days"] for rel, f in found.items()},
                         {"old_app/node_modules": 40, "new_app/node_modules": 2})
        self.assertTrue(all(f["reclaimable"] for f in found.values()))

        found = self._scan(min_idle_days=14)
        self.assertTrue(found["old_app/node_modules"]["reclaimable"])
        self.assertEqual(found["new_app/node_modules"]["blocked_reason"], "recent")

    def test_old_dependencies_of_an_active_project_count_as_in_use(self) -> None:
        """node_modules was installed 90 days ago and is used every day: the manifest or the last commit says so."""
        edited = self._web_app("edited", days=90)
        os.utime(edited / "package.json")
        committed = self._web_app("committed", days=90)
        for rel in ("HEAD", "objects/x", "refs/x", "logs/HEAD"):
            path = committed / ".git" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("ref: refs/heads/main\n", encoding="utf-8")

        found = self._scan(min_idle_days=14)
        self.assertEqual(found["edited/node_modules"]["idle_days"], 0)
        self.assertEqual(found["committed/node_modules"]["idle_days"], 0)
        self.assertFalse(any(f["reclaimable"] for f in found.values()))

    def test_a_tree_another_folder_links_to_is_never_deleted(self) -> None:
        if not _can_link(self.root):
            self.skipTest("this system does not let the test make links")
        main = self._web_app("main", days=90)
        other = self.root / "other"
        other.mkdir()
        os.symlink(main / "node_modules", other / "node_modules", target_is_directory=True)

        scanner = BloatScanner(
            str(self.root), cluster_size=4096, system_refs=SystemRefIndex([]), mcp_paths=[], running_exes=[]
        )
        report = scanner.scan()
        (finding,) = report["findings"]
        self.assertEqual((finding["reclaimable"], finding["blocked_reason"]), (False, "shared"))
        self.assertIn(str(other / "node_modules"), finding["detail"])
        purge_bloat(report, root=str(self.root), dry_run=False)
        self.assertTrue((main / "node_modules" / "pkg" / "index.js").is_file())

    @unittest.skipIf(shutil.which("git") is None, "git is not installed")
    def test_a_worktree_outside_the_scanned_folder_is_asked_too(self) -> None:
        """Looking only at the main checkout must not miss the worktree that borrows its node_modules."""
        if not _can_link(self.root):
            self.skipTest("this system does not let the test make links")
        main = self._web_app("main", days=90)
        (main / ".gitignore").write_text("node_modules\n", encoding="utf-8")
        self._git(main, "init", "-q")
        self._git(main, "add", ".")
        self._git(main, "commit", "-q", "-m", "start")
        worktree = self.root / "elsewhere" / "wt"
        self._git(main, "worktree", "add", "-q", str(worktree))
        os.symlink(main / "node_modules", worktree / "node_modules", target_is_directory=True)

        found = self._scan(start_dir=str(main))
        self.assertEqual(list(found), ["main/node_modules"])
        self.assertEqual(found["main/node_modules"]["blocked_reason"], "shared")

    def test_start_dir_looks_only_below_it_and_keeps_the_protection_above(self) -> None:
        self._web_app("a/one", days=90)
        self._web_app("b/two", days=90)
        self._web_app("SteamLibrary/mod", days=90)
        self.assertEqual(list(self._scan(start_dir=str(self.root / "a"))), ["a/one/node_modules"])
        self.assertEqual(list(self._scan(start_dir=str(self.root / "a" / "one" / "node_modules"))), ["a/one/node_modules"])
        kept = self._scan(start_dir=str(self.root / "SteamLibrary" / "mod"))
        self.assertEqual(kept["SteamLibrary/mod/node_modules"]["blocked_reason"], "protected")
        # Inside a node_modules nothing is an item of its own
        inner = self.root / "a" / "one" / "node_modules" / "pkg"
        (inner / "package.json").write_bytes(b"{}")
        (inner / "node_modules").mkdir()
        self.assertEqual(self._scan(start_dir=str(inner)), {})
        with self.assertRaises(ValueError):
            self._scan(start_dir=str(self.root.parent))

    def test_a_worktree_git_cannot_read_is_not_called_clean(self) -> None:
        """A worktree made on Windows points at D:/... and git fails on a Mac; it may hold uncommitted work."""
        worktree = self.root / "wt"
        worktree.mkdir()
        (worktree / ".git").write_text("gitdir: D:/repos/app/.git/worktrees/wt\n", encoding="utf-8")
        scanner = BloatScanner(
            str(self.root), cluster_size=4096, system_refs=SystemRefIndex([]), mcp_paths=[], running_exes=[]
        )
        (info,) = scanner.scan()["linked_worktrees"]
        self.assertIsNone(info["is_dirty"])
        self.assertNotIn("worktree remove", info["hint"])
        self.assertIn("uncommitted", info["hint"])

    def test_cli_path_and_older_than(self) -> None:
        self._web_app("a/one", days=90)
        self._web_app("a/two", days=1)
        self._web_app("b/three", days=90)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli_main(["bloat", "a", "--root", str(self.root), "--older-than", "14", "--json"])
        self.assertEqual(code, 0)
        report = json.loads(out.getvalue())
        self.assertEqual({f["rel_path"]: f["reclaimable"] for f in report["findings"]},
                         {"a/one/node_modules": True, "a/two/node_modules": False})

        for wrong in ("missing", str(self.root.parent)):
            with self.subTest(path=wrong), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli_main(["bloat", wrong, "--root", str(self.root)]), 2)
                self.assertTrue(err.getvalue().strip())


class TestBloatPrintedCommand(unittest.TestCase):
    """The command a preview prints is copied as it stands, so it may touch only what that preview listed."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="sd bloat hint ")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        for target in (
            patch.object(SystemRefIndex, "collect", return_value=SystemRefIndex([])),
            patch.object(bloat_scanner, "collect_registered_mcp_paths", return_value=set()),
            patch.object(bloat_scanner, "running_executable_paths", return_value=set()),
            patch.dict(os.environ, {"SMART_DRIVE_ROOT": str(self.root)}),
        ):
            target.start()
            self.addCleanup(target.stop)
        for app in ("old work/a", "other/b"):
            self._tree(f"{app}/target", "Cargo.toml", b"Signature: 8a477f597d28d172789f06886806bc55\n# Created by cargo.\n")
            self._tree(f"{app}/node_modules", "package.json")

    def _tree(self, rel: str, manifest: str, tag: bytes = b"", size: int = 50) -> None:
        tree = self.root / rel
        (tree / "debug").mkdir(parents=True)
        (tree / "debug" / "file.bin").write_bytes(b"x" * size)
        if tag:
            (tree / "CACHEDIR.TAG").write_bytes(tag)
        (tree.parent / manifest).write_bytes(b"{}")

    def _trees(self) -> set:
        return {p.relative_to(self.root).as_posix() for name in ("target", "node_modules") for p in self.root.rglob(name)}

    def _run(self, *args: str) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli_main(["bloat", *args]), 0)
        return out.getvalue()

    def _printed(self, text: str) -> list:
        """The arguments of the one command in the output that stands on a line of its own."""
        lines = [line.strip() for line in text.splitlines() if line.strip().startswith("smart-drive bloat")]
        self.assertEqual(len(lines), 1, text)
        return shlex.split(lines[0])[2:]

    def test_the_delete_command_deletes_what_the_preview_listed(self) -> None:
        everything = self._trees()
        text = self._run("old work", "--root", str(self.root), "--kind", "rust-target", "--clean")
        self.assertEqual(self._trees(), everything)
        self.assertIn("Would remove 1 reclaimable item(s)", text)
        command = self._printed(text)
        self.assertIn("--apply", command)
        self._run(*command)
        self.assertEqual(everything - self._trees(), {"old work/a/target"})

    def test_every_filter_is_in_the_command(self) -> None:
        self._tree("old work/big/node_modules", "package.json", size=3 * 1024 * 1024)
        text = self._run("old work", "--root", str(self.root), "--min-mb", "2.5", "--older-than", "0", "--clean")
        command = self._printed(text)
        self.assertEqual(
            command,
            [str(self.root / "old work"), "--root", str(self.root), "--min-mb", "2.5", "--older-than", "0",
             "--clean", "--apply"],
        )

    def test_a_scan_points_at_a_preview_of_the_same_scope(self) -> None:
        command = self._printed(self._run("other", "--root", str(self.root), "--kind", "node-modules"))
        self.assertEqual(
            command, [str(self.root / "other"), "--root", str(self.root), "--kind", "node-modules", "--clean"]
        )

    def test_nothing_to_delete_prints_no_delete_command(self) -> None:
        text = self._run("--root", str(self.root), "--kind", "python-venv", "--clean")
        self.assertNotIn("--apply", text)

    @unittest.skipIf(os.name == "nt", "a POSIX shell reads $name inside double quotes")
    def test_a_folder_name_the_shell_would_expand_stays_one_folder(self) -> None:
        self._tree("$old/c/node_modules", "package.json")
        text = self._run("$old", "--root", str(self.root), "--clean")
        line = next(line.strip() for line in text.splitlines() if line.strip().startswith("smart-drive bloat"))
        shell = subprocess.run(
            ["/bin/sh", "-c", line.replace("smart-drive bloat", "printf '%s\\n'", 1)],
            capture_output=True, text=True, check=True, env={},
        )
        self.assertEqual(shell.stdout.splitlines()[0], str(self.root / "$old"))


if __name__ == "__main__":
    unittest.main()
