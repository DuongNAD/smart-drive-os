"""tests/test_mcp_late_root.py - The MCP server finds a drive that is mounted after the server started.

Regression: a desktop app starts its MCP servers when it opens, which may be before the external drive is mounted. The
server looked for the drive once, in its constructor, so every tool answered "Could not determine the SmartDrive root"
until the app was restarted, although the drive had been there for hours. It also answered with that one sentence when
the resolver knew better: the folder given with --root does not exist, or two drives qualify.

Now a tool call that finds no root looks again, in the same order (explicit, environment, folder above the working
directory, attached drives) and with the root the server was started with, and a failure says what the resolver said.

No test looks at the drives of this machine: the environment variables are patched, the working directory is a path that
does not exist, and the "attached drives" are temporary folders that a fake /Volumes lists.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import patch

from smart_drive.mcp.server import SmartDriveMCPServer
from tests.helpers import SmartDriveTestCase
from tests.test_mcp_stdio_revisions import Sandbox, handshake, request

GENERIC = "Could not determine the SmartDrive root"
VOLUMES = "/Volumes"
TIMEOUT = 60  # seconds for the server process: a hung server fails its test instead of stalling the run


def make_drive(folder: Path) -> Path:
    """A folder that the resolver accepts as a SmartDrive: a marker and an agent manifest."""
    (folder / ".smart_drive").mkdir(parents=True)
    (folder / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
    return folder


@contextlib.contextmanager
def surroundings(volumes: Optional[List[Path]] = None, smart_drive_root: str = "") -> Iterator[None]:
    """What the resolver sees: this SMART_DRIVE_ROOT, no working directory, and on `volumes` the attached drives.

    The resolver takes its macOS branch on every OS. `volumes` is read at each look, so a test "mounts" a drive by
    adding to the list; without it the attached drives are not probed at all.
    """
    real_isdir, real_listdir = os.path.isdir, os.listdir

    def isdir(path: Any) -> bool:
        return True if path == VOLUMES else real_isdir(path)

    def listdir(path: Any = ".") -> List[str]:
        # Joined to /Volumes, an absolute path stays what it is, so the resolver looks at the temporary folder itself
        return [str(volume) for volume in volumes or []] if path == VOLUMES else real_listdir(path)

    env = {
        "SMART_DRIVE_ROOT": smart_drive_root,
        "KINGSTON_SSD_ROOT": "",
        "SMART_DRIVE_NO_PROBE": "1" if volumes is None else "",
    }
    with patch.dict(os.environ, env), \
            patch("smart_drive.core.root.Path.cwd", return_value=Path("C:/MockNonDrive")), \
            patch("smart_drive.core.root.sys", SimpleNamespace(platform="darwin")), \
            patch("smart_drive.core.root.platform", SimpleNamespace(system=lambda: "Darwin")), \
            patch("os.path.isdir", side_effect=isdir), \
            patch("os.listdir", side_effect=listdir):
        yield


class _LateRootCase(SmartDriveTestCase):
    def call(self, server: SmartDriveMCPServer, tool: str, **arguments: Any) -> Dict[str, Any]:
        """The result of one tools/call, as a client gets it."""
        reply = server.handle_request(request(1, "tools/call", {"name": tool, "arguments": arguments}))
        assert reply is not None
        return reply["result"]

    def refusal(self, server: SmartDriveMCPServer, tool: str = "ssd_status", **arguments: Any) -> str:
        result = self.call(server, tool, **arguments)
        self.assertTrue(result.get("isError"), result)
        return result["content"][0]["text"]

    def answer(self, server: SmartDriveMCPServer, tool: str = "ssd_status", **arguments: Any) -> Dict[str, Any]:
        result = self.call(server, tool, **arguments)
        self.assertFalse(result.get("isError"), result)
        return json.loads(result["content"][0]["text"])


class TestDriveMountedAfterStart(_LateRootCase):
    def test_an_attached_drive_is_found_once_it_is_there(self) -> None:
        """The case of the desktop app: no --root, no variable, and the drive appears in /Volumes later."""
        volumes: List[Path] = []
        with surroundings(volumes):
            server = SmartDriveMCPServer()
            self.assertIsNone(server.root)
            self.assertIn(GENERIC, self.refusal(server))

            drive = make_drive(self.test_dir / "drive")
            volumes.append(drive)
            status = self.answer(server)
        self.assertEqual(status["source"], "probe")
        self.assertEqual(server.root, str(drive))

    def test_the_root_from_the_environment_is_found_once_it_is_there(self) -> None:
        drive = self.test_dir / "drive"
        with surroundings(smart_drive_root=str(drive)):
            server = SmartDriveMCPServer()
            text = self.refusal(server)
            self.assertIn("SMART_DRIVE_ROOT", text)
            self.assertIn(str(drive), text)

            drive.mkdir()
            self.assertEqual(self.answer(server)["source"], "env")
        self.assertEqual(server.root, str(drive))

    def test_every_tool_finds_it_whichever_is_called_first(self) -> None:
        """Each tool reaches the root in its own way, so each is the first call to a server of its own."""
        calls: Dict[str, Dict[str, Any]] = {
            "ssd_search": {"query": "notes", "directory": "folder"},
            "ssd_audit": {},
            "ssd_clean": {},
            "ssd_find_duplicates": {},
            "ssd_update_index": {},
            "ssd_check_safety": {"path": "folder/notes.txt"},
            "ssd_status": {},
            "ssd_auto_organize": {},
            "ssd_gitignore": {},
        }
        self.assertEqual(set(calls), set(SmartDriveMCPServer.TOOL_HANDLERS))
        for tool, arguments in calls.items():
            with self.subTest(tool=tool):
                drive = self.test_dir / tool
                with surroundings():
                    server = SmartDriveMCPServer(root=str(drive))
                    self.refusal(server, tool, **arguments)
                    self.assertFalse(drive.exists(), "a refused call created the missing root")

                    (drive / "folder").mkdir(parents=True)
                    self.answer(server, tool, **arguments)
                self.assertEqual(server.root, str(drive))


class TestExplicitRoot(_LateRootCase):
    def test_a_missing_explicit_root_is_found_once_it_is_there(self) -> None:
        """Until then nothing else stands in for it, although the environment names a drive and another is attached."""
        wanted = self.test_dir / "wanted"
        other = make_drive(self.test_dir / "other")
        with surroundings([other], smart_drive_root=str(other)):
            server = SmartDriveMCPServer(root=str(wanted))
            text = self.refusal(server)
            self.assertIn("Explicit root path", text)
            self.assertIn(str(wanted), text)
            self.assertNotIn(GENERIC, text)
            self.assertIsNone(server.root)

            wanted.mkdir()
            self.assertEqual(self.answer(server)["source"], "explicit")
        self.assertEqual(server.root, str(wanted))


class TestTwoCandidates(_LateRootCase):
    def test_the_answer_names_both_and_one_is_used_once_the_other_is_gone(self) -> None:
        first, second = make_drive(self.test_dir / "first"), make_drive(self.test_dir / "second")
        volumes = [first, second]
        with surroundings(volumes):
            server = SmartDriveMCPServer()
            text = self.refusal(server)
            self.assertIn("Multiple candidate SmartDrive roots found", text)
            self.assertIn(str(first), text)
            self.assertIn(str(second), text)
            self.assertIsNone(server.root)

            volumes.remove(first)
            self.assertEqual(self.answer(server)["source"], "probe")
        self.assertEqual(server.root, str(second))


class TestFoundRootIsKept(_LateRootCase):
    def test_a_root_found_late_does_not_change_when_another_drive_is_attached(self) -> None:
        """Paths an agent was given must keep meaning the same drive for as long as the server runs."""
        volumes: List[Path] = []
        with surroundings(volumes):
            server = SmartDriveMCPServer()
            self.refusal(server)
            drive = make_drive(self.test_dir / "drive")
            volumes.append(drive)
            self.answer(server)

            volumes.insert(0, make_drive(self.test_dir / "another"))
            self.answer(server)
        self.assertEqual(server.root, str(drive))


class TestServerProcess(SmartDriveTestCase):
    def test_a_running_server_answers_once_its_root_is_created(self) -> None:
        """`smart_drive mcp --root <folder>` as a client starts it, with the folder created while it runs."""
        sandbox = Sandbox(self.test_dir)
        root = self.test_dir / "mounted-later"
        with subprocess.Popen(
            [sys.executable, "-m", "smart_drive", "mcp", "--root", str(root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(sandbox.cwd),
            env=sandbox.env(),
            encoding="utf-8",
        ) as process:
            watchdog = threading.Timer(TIMEOUT, process.kill)
            watchdog.start()
            try:
                assert process.stdin is not None and process.stdout is not None

                def ask(message: Dict[str, Any]) -> Dict[str, Any]:
                    process.stdin.write(json.dumps(message) + "\n")
                    process.stdin.flush()
                    line = process.stdout.readline()
                    self.assertTrue(line, "the server closed its output instead of answering")
                    return json.loads(line)["result"]

                ask(handshake(1, "2025-11-25"))
                refused = ask(request(2, "tools/call", {"name": "ssd_status", "arguments": {}}))
                self.assertTrue(refused.get("isError"), refused)
                self.assertIn(str(root), refused["content"][0]["text"])

                root.mkdir()
                answered = ask(request(3, "tools/call", {"name": "ssd_status", "arguments": {}}))
                self.assertFalse(answered.get("isError"), answered)
                self.assertEqual(answered["structuredContent"]["source"], "explicit")

                _, stderr = process.communicate()
                self.assertEqual(process.returncode, 0, stderr)
                # The log is where a user looks for the reason: why there is no root, and when one was found
                self.assertIn("does not exist or is not a directory", stderr)
                self.assertIn(f"SmartDrive root found: {root}", stderr)
            finally:
                watchdog.cancel()
                if process.poll() is None:
                    process.kill()
