"""tests/test_macos_exfat_drive.py - the commands on a real exFAT volume mounted by macOS (macOS only).

A disk image is formatted exFAT with 512 KB clusters, like a large external SSD, and mounted under /Volumes with a
space in its name. No other test touches a real exFAT drive, and there macOS does things a temp folder never shows:
it writes an AppleDouble `._name` beside a file that has extended attributes, keeps `.fseventsd` and Spotlight data in
the root, and refuses to eject the drive while a program still has something open on it.
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict

REPO = Path(__file__).resolve().parent.parent
CLUSTER = 512 * 1024


@unittest.skipUnless(sys.platform == "darwin", "needs macOS")
class TestRealExfatDrive(unittest.TestCase):
    work: Path
    drive: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls.work = Path(tempfile.mkdtemp(prefix="sd_exfat_")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.work, ignore_errors=True)
        (cls.work / "home").mkdir()
        image = cls.work / "drive.dmg"
        subprocess.run(["hdiutil", "create", "-size", "400m", "-fs", "ExFAT", "-fsargs", f"-b {CLUSTER}",
                        "-volname", "SD Test", str(image)], check=True, capture_output=True, timeout=120)
        attached = subprocess.run(["hdiutil", "attach", "-plist", str(image)], check=True, capture_output=True, timeout=120)
        mounts = [e["mount-point"] for e in plistlib.loads(attached.stdout)["system-entities"] if e.get("mount-point")]
        cls.drive = Path(mounts[0])
        cls.addClassCleanup(subprocess.run, ["hdiutil", "detach", "-force", str(cls.drive)], capture_output=True)
        lesson = cls.drive / "02_Learning_Knowledge" / "notes.md"
        lesson.parent.mkdir()
        lesson.write_text("# Zebra crossing\n", encoding="utf-8")

    def cli(self, *args: str, ok: int = 0) -> str:
        env = dict(os.environ, HOME=str(self.work / "home"), PYTHONPATH=str(REPO), PYTHONUTF8="1",
                   PYTHONDONTWRITEBYTECODE="1", SMART_DRIVE_NO_PROBE="1")
        env.pop("SMART_DRIVE_ROOT", None)
        done = subprocess.run([sys.executable, "-m", "smart_drive", *args, "--root", str(self.drive)], env=env,
                              cwd=str(self.work), capture_output=True, encoding="utf-8", timeout=180)
        self.assertEqual(done.returncode, ok, f"{args}\n{done.stdout[-3000:]}\n{done.stderr[-3000:]}")
        return done.stdout

    def data(self, *args: str) -> Dict[str, Any]:
        return json.loads(self.cli(*args, "--json"))

    def test_1_health_sees_exfat_and_its_clusters(self) -> None:
        report = self.data("health")
        self.assertEqual(report["filesystem"], "exFAT")
        self.assertEqual(report["cluster_size_bytes"], CLUSTER)
        self.assertEqual(report["drive_letter"], str(self.drive))
        self.assertIn("macOS", report["trim_status_message"])

    def test_2_init_index_and_search(self) -> None:
        self.cli("init")
        self.assertTrue((self.drive / ".metadata_never_index").exists())
        self.cli("index")
        self.assertIn("notes.md", self.cli("search", "notes"))

    def test_3_clean_removes_only_the_sidecars_macos_wrote(self) -> None:
        document = self.drive / "02_Learning_Knowledge" / "tagged.txt"
        document.write_text("keep me", encoding="utf-8")
        subprocess.run(["xattr", "-w", "com.example.tag", "blue", str(document)], check=True)
        sidecar = document.with_name("._tagged.txt")
        self.assertTrue(sidecar.exists(), "macOS keeps extended attributes on exFAT in a ._ file")
        mine = document.with_name("._mine.txt")
        mine.write_text("a real file", encoding="utf-8")
        self.cli("clean", "--tier", "1", "--apply")
        self.assertFalse(sidecar.exists())
        self.assertEqual(document.read_text(encoding="utf-8"), "keep me")
        self.assertEqual(mine.read_text(encoding="utf-8"), "a real file")

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_4_a_repository_on_the_drive_is_readable(self) -> None:
        repo = self.drive / "03_Development_Projects" / "app"
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        (repo / "main.py").write_text("print(1)\n", encoding="utf-8")
        report = self.data("sentinel", "--no-heal")
        git = report["git_status"]
        self.assertEqual((git["repos_checked"], git["unreadable_repos"], git["dirty_repos"]), (1, 0, 1), git)

    def test_5_a_folder_used_by_a_launch_agent_stays_where_it_is(self) -> None:
        used, free = self.drive / "sync tool", self.drive / "other tool"
        for folder in (used, free):
            folder.mkdir()
            (folder / "run.py").write_text("print(1)\n", encoding="utf-8")
        agents = self.work / "home" / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        (agents / "me.sync.plist").write_bytes(plistlib.dumps({"Label": "me.sync", "Program": str(used / "run.py")}))
        self.cli("organize", "--apply")
        self.assertTrue(used.exists(), "launchd starts a program in this folder")
        self.assertFalse(free.exists(), "the same kind of folder is organized when nothing uses it")

    def test_6_checkup_and_shield_run(self) -> None:
        self.assertIsInstance(self.data("checkup")["score"], int)
        self.assertTrue(self.data("shield")["is_large_cluster"])

    def test_7_nothing_keeps_the_drive_from_being_ejected(self) -> None:
        done = subprocess.run(["hdiutil", "detach", str(self.drive)], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
