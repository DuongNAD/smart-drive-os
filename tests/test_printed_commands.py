"""tests/test_printed_commands.py - A command SmartDrive prints works on the drive it was printed for.

With two drives attached, a command without --root runs on whichever drive the shell or SMART_DRIVE_ROOT points at:
`undo --apply` then takes back the latest move of the other drive.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

from smart_drive.cli import cmd_checkup, cmd_sentinel
from smart_drive.cli.cmd_checkup import run_checkup
from smart_drive.cli.main import main
from smart_drive.core import sentinel
from smart_drive.core.system_refs import RegistryReader
from smart_drive.mcp.server import SmartDriveMCPServer
from tests.helpers import SmartDriveTestCase


def _arguments(text: str) -> List[str]:
    """The arguments of the command in `text`, as a shell splits them."""
    return shlex.split(text[text.index("smart-drive "):])[1:]


class _TwoDrives(SmartDriveTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.home = self.test_dir / "home"
        self.home.mkdir()
        self.drive = self._drive("drive one")
        self.other = self._drive("drive two")
        home = str(self.home)
        for target in (
            patch.dict(os.environ, {
                "HOME": home, "USERPROFILE": home, "APPDATA": home, "LOCALAPPDATA": home, "XDG_CONFIG_HOME": home,
                "SMART_DRIVE_ROOT": str(self.other),  # where a command without --root goes
            }),
            patch("smart_drive.core.relink._running_processes", return_value=set()),
            # relink ignores folders below the real temporary folder, where these drives are
            patch("smart_drive.core.relink.tempfile.gettempdir", return_value=str(self.test_dir / "tmp")),
        ):
            target.start()
            self.addCleanup(target.stop)

    def _drive(self, name: str) -> Path:
        drive = self.test_dir / name
        (drive / "03_Development_Projects" / "app").mkdir(parents=True)
        (drive / "03_Development_Projects" / "app" / "notes.txt").write_text("x", encoding="utf-8")
        (drive / ".smart_drive").mkdir()
        return drive

    def _run(self, *args: str) -> Tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main(list(args))
        return code, out.getvalue()

    def _rename(self, drive: Path) -> str:
        code, out = self._run("move", str(drive / "03_Development_Projects" / "app"),
                              str(drive / "03_Development_Projects" / "renamed"), "--root", str(drive), "--apply")
        self.assertEqual(code, 0, out)
        return out

    def _names(self, drive: Path) -> List[str]:
        return sorted(p.name for p in (drive / "03_Development_Projects").iterdir() if p.is_dir())


class TestUndoCommand(_TwoDrives):
    def test_move_prints_the_undo_of_the_drive_it_moved_on(self) -> None:
        self._rename(self.other)
        out = self._rename(self.drive)
        line = next(line for line in out.splitlines() if "Take it back with" in line)
        self.assertEqual(self._run(*_arguments(line))[0], 0)
        self.assertEqual(self._names(self.drive), ["app"])
        self.assertEqual(self._names(self.other), ["renamed"], "the move on the other drive was taken back")

    def test_an_undo_that_failed_names_its_drive_for_the_next_try(self) -> None:
        self._rename(self.drive)
        with patch("smart_drive.cli.cmd_undo._move", side_effect=PermissionError("denied")):
            code, out = self._run("undo", "--apply", "--root", str(self.drive))
        self.assertEqual(code, 1, out)
        command = re.search(r"run `(smart-drive undo [^`]*)`", out)
        self.assertIsNotNone(command, out)
        self.assertEqual(_arguments(command.group(1)), ["undo", "--apply", "--root", str(self.drive)])

    def test_the_move_tool_names_the_drive_for_the_agent(self) -> None:
        folder = self.drive / "03_Development_Projects"
        server = SmartDriveMCPServer(root=str(self.drive), rate_limit_enabled=False)
        result = server.dispatch_tool(
            "ssd_move", {"source": str(folder / "app"), "destination": str(folder / "renamed"), "apply": True}
        )
        command = re.search(r"`(smart-drive undo [^`]*)`", result["next_step"])
        self.assertIsNotNone(command, result)
        self.assertEqual(Path(_arguments(command.group(1))[-1]).resolve(), self.drive.resolve())


class TestRepairCommands(_TwoDrives):
    def _forget(self) -> None:
        """Claude Code remembers a folder of the first drive, and a folder in it, at the place they had before."""
        (self.drive / "03_Development_Projects" / "app" / "src").mkdir()
        old = self.drive / "app"
        (self.home / ".claude.json").write_text(
            json.dumps({"projects": {str(old): {}, str(old / "src"): {}}}), encoding="utf-8"
        )

    def _expect(self, out: str, pattern: str, arguments: List[str]) -> None:
        command = re.search(pattern, out)
        self.assertIsNotNone(command, out)
        self.assertEqual(_arguments(command.group(1)), [*arguments, "--root", str(self.drive)])

    def test_relink_find(self) -> None:
        self._forget()
        out = self._run("relink", "--find", "--root", str(self.drive))[1]
        self._expect(out, r"Run `(smart-drive relink [^`]*)`", ["relink", "--find", "--apply"])

    def test_paths_broken(self) -> None:
        self._forget()
        out = self._run("paths", "--broken", "--root", str(self.drive))[1]
        self._expect(out, r"Run `(smart-drive paths [^`]*)`", ["paths", "--broken", "--fix"])

    def test_sentinel(self) -> None:
        text = cmd_sentinel.format_ansi_report(
            {"drive_root": str(self.drive), "exfat_shield": {"is_large_cluster": True, "needs_attention": True}}, color=False
        )
        self._expect(text, r"run '(smart-drive shield [^']*)'", ["shield", "--apply"])
        audit: Dict[str, Any] = {
            "is_large_cluster": True,
            "summary": {"needs_attention": True, "protected_count": 0, "unprotected_count": 8, "risk_on_exfat_count": 0},
            "recommended_cache_base": {"path": "/cache"},
        }
        with patch.object(sentinel, "audit_exfat_shield", return_value=audit):
            report = sentinel.SentinelEngine(str(self.drive)).run_health_check(auto_heal=False)
        advice = next(w for w in report["warnings"] if "shield --apply" in w)
        self._expect(advice, r"run '(smart-drive shield [^']*)'", ["shield", "--apply"])


class TestCheckupCommands(_TwoDrives):
    def test_every_step_names_the_drive_that_was_checked(self) -> None:
        caches = {"discovered_count": 2, "total_reclaimable_bytes": 5 * 1024 ** 3}
        (self.drive / "loose folder").mkdir()
        (self.drive / "loose folder" / "a.txt").write_text("x", encoding="utf-8")
        steps: List[Dict[str, Any]] = []
        for lang in ("en", "vi"):
            with patch.object(cmd_checkup, "get_scan_summary", return_value=caches):
                report = run_checkup(
                    root=str(self.drive), lang=lang, home=self.home, app_data=self.home,
                    reader=RegistryReader(tree={}), scan_c_caches=True,
                )
            steps += report["next_steps"]
        commands = [step[key] for step in steps for key in ("command", "apply_command") if key in step]
        self.assertGreaterEqual(len(commands), 6)
        for command in commands:
            with self.subTest(command=command):
                if command.startswith("smart-drive offload"):  # the caches of the computer: it takes no --root
                    self.assertNotIn("--root", command)
                else:
                    self.assertEqual(_arguments(command)[-2:], ["--root", str(self.drive)])
        self.assertTrue(any(command.startswith("smart-drive offload") for command in commands), commands)


if __name__ == "__main__":
    unittest.main()
