"""tests/test_target_compress.py - `bloat --compress`: an idle Rust target takes less space and is otherwise the same.

What counts is that a build finds every file as it left it (name, size, date, mode, hard links), that a folder in use
or changed meanwhile stays, and that a failure at any step leaves the folder as it was. The safety tests replace only
what macOS or Windows does, so they run on Linux too; the tests for real run on both, and with cargo where it is there.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict
import unittest
from unittest.mock import patch

from smart_drive.cli.main import main
from smart_drive.core import bloat_scanner, target_compress
from smart_drive.core.bloat_scanner import BloatScanner
from smart_drive.core.fsinfo import FilesystemInfo, detect_filesystem
from smart_drive.core.system_refs import SystemRefIndex
from smart_drive.core.target_compress import COPY_SUFFIX, compress_targets, disk_usage_of, unsupported_reason
from smart_drive.mcp.server import SmartDriveMCPServer
from tests.helpers import SmartDriveTestCase

APFS = FilesystemInfo("/", "apfs", 4096, "/", "mock")
HERE = detect_filesystem(os.path.realpath(tempfile.gettempdir()))


def _lock_like_cargo(handle: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX)


def _copy(source: str, target: str) -> None:
    """Stands in for ditto: the same files, each cut short on the disk only in what `disk_usage_of` says."""
    shutil.copytree(source, target, symlinks=True)
    for base, _, files in os.walk(source):  # copytree splits hard links
        for name in files:
            full = os.path.join(base, name)
            if os.stat(full).st_nlink > 1 and name.startswith("link"):
                twin = os.path.join(target, os.path.relpath(full, source))
                os.unlink(twin)
                os.link(os.path.join(os.path.dirname(twin), "libdemo.rlib"), twin)
    for base, dirs, _ in os.walk(source):
        for folder in [base, *(os.path.join(base, name) for name in dirs)]:
            info = os.stat(folder)
            os.utime(os.path.join(target, os.path.relpath(folder, source)), ns=(info.st_atime_ns, info.st_mtime_ns))


def _exchange(one: str, other: str) -> None:
    os.rename(one, one + ".x")
    os.rename(other, one)
    os.rename(one + ".x", other)


class _RustDrive(SmartDriveTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.drive = self.create_mock_drive()
        for target in (
            patch.object(SystemRefIndex, "collect", return_value=SystemRefIndex([])),
            patch.object(bloat_scanner, "collect_registered_mcp_paths", return_value=set()),
            patch.object(bloat_scanner, "running_executable_paths", return_value=set()),
        ):
            target.start()
            self.addCleanup(target.stop)

    def crate(self, name: str, days: float = 30) -> Path:
        """A crate whose target was last written `days` ago: a library, its hard link, and cargo's lock."""
        crate = self.drive / "03_Development_Projects" / name
        deps = crate / "target" / "debug" / "deps"
        deps.mkdir(parents=True)
        (crate / "Cargo.toml").write_text("[package]\nname = 'demo'\n", encoding="utf-8")
        (deps / "libdemo.rlib").write_bytes(b"symbol table " * 80_000)
        os.link(deps / "libdemo.rlib", deps / "link.rlib")
        (crate / "target" / "debug" / ".cargo-lock").write_bytes(b"")
        when = time.time() - days * 86_400
        for path in [*crate.rglob("*"), crate]:
            os.utime(path, (when, when))
        return crate / "target"

    def scan(self, **options: Any) -> Dict[str, Any]:
        return BloatScanner(str(self.drive), kinds=["rust-target"], **options).scan()

    def content(self, folder: Path) -> Dict[str, Any]:
        return {
            str(path.relative_to(folder)): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
            for path in folder.rglob("*")
        }


@unittest.skipIf(sys.platform == "win32", "Windows compresses in place")
class TestCompressByCopy(_RustDrive):
    def setUp(self) -> None:
        super().setUp()
        sizes = target_compress.disk_usage_of
        for target in (
            patch.object(target_compress, "unsupported_reason", return_value=None),
            patch.object(target_compress, "_copy_compressed", side_effect=_copy),
            patch.object(target_compress, "_exchange", side_effect=_exchange),
            patch.object(
                target_compress, "disk_usage_of",
                side_effect=lambda path: (100, 1000, 0) if path.endswith(COPY_SUFFIX) else sizes(path),
            ),
        ):
            target.start()
            self.addCleanup(target.stop)

    def run_on(self, target: Path, **options: Any) -> Dict[str, Any]:
        done = compress_targets(self.scan(**options), APFS, dry_run=False)
        self.assertFalse(Path(f"{target}{COPY_SUFFIX}").exists(), "no copy may stay behind")
        return done

    def test_a_preview_changes_nothing(self) -> None:
        target = self.crate("app")
        inode = target.stat().st_ino
        plan = compress_targets(self.scan(), APFS)
        self.assertEqual([item["path"] for item in plan["items"]], [str(target)])
        self.assertEqual(target.stat().st_ino, inode)

    def test_the_folder_is_replaced_by_an_equal_one(self) -> None:
        target = self.crate("app")
        before, inode = self.content(target), target.stat().st_ino
        done = self.run_on(target)
        self.assertEqual((done["compressed_count"], done["failed_count"]), (1, 0))
        self.assertNotEqual(target.stat().st_ino, inode)
        self.assertEqual(self.content(target), before)
        deps = target / "debug" / "deps"
        self.assertTrue(os.path.samefile(deps / "libdemo.rlib", deps / "link.rlib"))

    def test_a_project_in_use_is_left_alone(self) -> None:
        target = self.crate("app", days=2)
        done = self.run_on(target, min_idle_days=7)
        self.assertEqual([item["reason"] for item in done["skipped"]], ["recent"])
        self.assertEqual(done["items"], [])

    def test_a_running_build_is_left_alone(self) -> None:
        target = self.crate("app")
        inode = target.stat().st_ino
        with open(target / "debug" / ".cargo-lock", "rb") as lock:
            _lock_like_cargo(lock.fileno())
            done = self.run_on(target)
        self.assertEqual((done["items"][0]["status"], done["items"][0]["reason"]), ("SKIPPED", "in_use"))
        self.assertEqual(target.stat().st_ino, inode)

    def test_files_written_during_the_copy_are_kept(self) -> None:
        target = self.crate("app")

        def copy_while_building(source: str, copy: str) -> None:
            _copy(source, copy)
            (Path(source) / "debug" / "new.o").write_bytes(b"fresh")

        with patch.object(target_compress, "_copy_compressed", side_effect=copy_while_building):
            done = self.run_on(target)
        self.assertEqual(done["items"][0]["reason"], "in_use")
        self.assertEqual((target / "debug" / "new.o").read_bytes(), b"fresh")

    def test_a_bad_copy_or_a_failed_step_changes_nothing(self) -> None:
        target = self.crate("app")
        before = self.content(target)

        def short_copy(source: str, copy: str) -> None:
            _copy(source, copy)
            os.truncate(os.path.join(copy, "debug", "deps", "libdemo.rlib"), 10)

        failures = (
            ("_copy_compressed", short_copy, "differs"),
            ("_copy_compressed", OSError("disk full"), "disk full"),
            ("_exchange", OSError("not permitted"), "not permitted"),
        )
        for name, effect, message in failures:
            with self.subTest(message), patch.object(target_compress, name, side_effect=effect):
                done = self.run_on(target)
                self.assertEqual((done["items"][0]["status"], done["failed_count"]), ("FAILED", 1))
                self.assertIn(message, done["items"][0]["detail"])
                self.assertEqual(self.content(target), before)

    def test_too_little_free_space_is_said_before_anything_is_copied(self) -> None:
        target = self.crate("app")
        tiny = shutil._ntuple_diskusage(10**9, 10**9, 0)  # type: ignore[attr-defined]
        with patch.object(target_compress.shutil, "disk_usage", return_value=tiny):
            done = self.run_on(target)
        self.assertEqual(done["items"][0]["reason"], "no_space")
        target_compress._copy_compressed.assert_not_called()  # type: ignore[attr-defined]

    def test_what_an_interrupted_run_left_is_cleared(self) -> None:
        target = self.crate("app")
        (Path(f"{target}{COPY_SUFFIX}") / "debug").mkdir(parents=True)
        report = {"findings": [f for f in self.scan()["findings"] if f["path"] == str(target)]}
        self.assertEqual(compress_targets(report, APFS, dry_run=False)["compressed_count"], 1)
        self.assertFalse(Path(f"{target}{COPY_SUFFIX}").exists())


class TestCompressInPlace(_RustDrive):
    """What Windows does, with `compact` replaced."""

    def run_with(self, compact: Any) -> Any:
        target = self.crate("app")
        with patch.object(target_compress, "_run_compact", side_effect=compact):
            return target, target_compress._compress_in_place(str(target))

    def test_a_file_that_changed_is_reported(self) -> None:
        with self.assertRaisesRegex(OSError, "changed"):
            self.run_with(lambda path: os.truncate(os.path.join(path, "debug", "deps", "libdemo.rlib"), 10))

    def test_no_gain_is_not_called_a_success(self) -> None:
        with self.assertRaises(target_compress._Skip) as caught:
            self.run_with(lambda path: None)
        self.assertEqual(caught.exception.reason, "no_gain")

    def test_a_running_build_is_left_alone(self) -> None:
        target = self.crate("app")
        with open(target / "debug" / ".cargo-lock", "rb") as lock, \
                patch.object(target_compress, "_run_compact") as compact:
            _lock_like_cargo(lock.fileno())
            with self.assertRaises(target_compress._Skip) as caught:
                target_compress._compress_in_place(str(target))
        self.assertEqual(caught.exception.reason, "in_use")
        compact.assert_not_called()


class TestCompressCommand(_RustDrive):
    def cli(self, *args: str) -> Any:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["bloat", "--root", str(self.drive), "--compress", *args])
        return code, out.getvalue(), err.getvalue()

    def test_a_volume_that_cannot_compress_is_named(self) -> None:
        self.crate("app")
        exfat = FilesystemInfo("/", "exfat", 524_288, "/", "mock")
        with patch.object(bloat_scanner, "detect_filesystem", return_value=exfat):
            code, _, err = self.cli()
            self.assertEqual(code, 2)
            self.assertIn("exFAT" if sys.platform in ("darwin", "win32") else "macOS and Windows only", err)
            server = SmartDriveMCPServer(root=str(self.drive), rate_limit_enabled=False)
            with self.assertRaises(ValueError):
                server.dispatch_tool("ssd_bloat", {"compress": True})

    def test_it_does_not_mix_with_deleting(self) -> None:
        self.assertEqual(self.cli("--clean")[0], 2)
        self.assertEqual(self.cli("--kind", "node-modules")[0], 2)

    def test_projects_of_the_last_week_are_kept_by_default(self) -> None:
        self.crate("old", days=30)
        self.crate("new", days=2)
        with patch.object(target_compress, "unsupported_reason", return_value=None), \
                patch("smart_drive.cli.cmd_bloat.unsupported_reason", return_value=None):
            plan = json.loads(self.cli("--json")[1])
            self.assertEqual([item["rel_path"].split("/")[1] for item in plan["items"]], ["old"])
            self.assertEqual(json.loads(self.cli("--json", "--older-than", "0")[1])["planned_count"], 2)

    def test_the_printed_command_keeps_the_scope(self) -> None:
        self.crate("old", days=30)
        folder = self.drive / "03_Development_Projects"
        with patch.object(target_compress, "unsupported_reason", return_value=None), \
                patch("smart_drive.cli.cmd_bloat.unsupported_reason", return_value=None):
            out = self.cli(str(folder), "--older-than", "3")[1]
        command = next(line.strip() for line in out.splitlines() if line.strip().startswith("smart-drive bloat"))
        self.assertEqual(
            command, f'smart-drive bloat "{folder}" --root "{self.drive}" --older-than 3 --compress --apply'
        )


@unittest.skipUnless(unsupported_reason(HERE) is None, "needs macOS with APFS or Windows with NTFS")
class TestCompressForReal(_RustDrive):
    def test_it_takes_less_space_and_is_not_done_twice(self) -> None:
        target = self.crate("app")
        before, taken = self.content(target), disk_usage_of(str(target))[0]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["bloat", "--root", str(self.drive), "--compress", "--apply"]), 0)
        self.assertIn("compressed", out.getvalue())
        self.assertLess(disk_usage_of(str(target))[0], taken / 2)
        self.assertEqual(self.content(target), before)
        finding = self.scan()["findings"][0]
        self.assertLess(finding["allocated_bytes"], taken / 2, "the report must not promise space that is not taken")
        again = compress_targets(self.scan(), HERE)
        self.assertEqual([item["reason"] for item in again["skipped"]], ["compressed"])
        deps = target / "debug" / "deps"
        self.assertTrue(os.path.samefile(deps / "libdemo.rlib", deps / "link.rlib"))

    @unittest.skipUnless(shutil.which("cargo"), "needs cargo")
    def test_cargo_rebuilds_nothing(self) -> None:
        crate = self.drive / "03_Development_Projects" / "real"
        (crate / "src").mkdir(parents=True)
        (crate / "Cargo.toml").write_text('[package]\nname = "real"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8")
        (crate / "src" / "main.rs").write_text('fn main() { println!("hello"); }\n', encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CARGO_TARGET", "CARGO_BUILD", "RUSTFLAGS"))}
        # The tests have a home folder of their own; rustup keeps the compiler in the real one, beside its cargo
        home = Path(str(shutil.which("cargo"))).parents[2]
        if "RUSTUP_HOME" not in env and (home / ".rustup").is_dir():
            env.update(RUSTUP_HOME=str(home / ".rustup"), CARGO_HOME=str(home / ".cargo"))

        def cargo(*args: str) -> Any:
            return subprocess.run(
                ["cargo", *args], cwd=crate, env=env, capture_output=True, text=True, errors="replace", timeout=300, check=False
            )

        built = cargo("build", "--offline")
        if built.returncode != 0:
            self.skipTest(f"cargo cannot build here: {built.stderr[-300:]}")
        done = compress_targets(self.scan(), HERE, dry_run=False)
        self.assertEqual((done["compressed_count"], done["failed_count"]), (1, 0), done)
        again = cargo("build", "--offline", "-v")
        self.assertIn("Fresh real", again.stderr)
        self.assertNotIn("Compiling", again.stderr)
        self.assertEqual(cargo("run", "--offline", "-q").stdout.strip(), "hello")

    def test_an_agent_compresses_only_what_was_agreed(self) -> None:
        agreed, other = self.crate("a"), self.crate("b")
        server = SmartDriveMCPServer(root=str(self.drive), rate_limit_enabled=False)
        call = {"compress": True, "min_mb": 0}
        plan = server.dispatch_tool("ssd_bloat", call)
        paths = [item["path"] for item in plan["compressible"]]
        self.assertEqual(sorted(paths), [f"03_Development_Projects/{name}/target" for name in "ab"])
        other_inode = other.stat().st_ino
        done = server.dispatch_tool("ssd_bloat", {**call, "apply": True, "paths": [str(agreed), "03_Development_Projects/a"]})
        self.assertEqual([item["path"] for item in done["compressed"]], ["03_Development_Projects/a/target"])
        self.assertGreater(done["saved_bytes"], 0)
        self.assertEqual([item["path"] for item in done["not_compressed"]], ["03_Development_Projects/a"])
        self.assertEqual(other.stat().st_ino, other_inode)


if __name__ == "__main__":
    unittest.main()
