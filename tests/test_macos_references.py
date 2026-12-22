"""tests/test_macos_references.py - a folder on the drive that launchd or the Dock uses is not moved or cleaned.

Plain property lists in a temporary home folder, so it runs on every system.
"""

from __future__ import annotations

import plistlib
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from smart_drive.core import system_refs
from smart_drive.core.macos import dock_references, launchd_references
from smart_drive.core.system_refs import SystemRefIndex, summarize_system_refs


class HomeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="sd_mac_"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)

    def plist(self, rel: str, data: Any) -> None:
        path = self.home / "Library" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else plistlib.dumps(data))

    def agent(self, name: str, data: Any) -> None:
        self.plist(f"LaunchAgents/{name}.plist", data)

    def dock(self) -> None:
        self.plist("Preferences/com.apple.dock.plist", {"persistent-apps": [
            {"tile-data": {"file-label": "My Tool", "file-data": {"_CFURLString": "file:///Volumes/SSD/Apps/My%20Tool.app/"}}},
            {"tile-type": "spacer-tile"},
        ]})


class TestLaunchdAndDock(HomeCase):
    def test_every_path_a_job_uses_is_found(self) -> None:
        self.agent("a", {"Label": "me.sync", "ProgramArguments": ["/bin/sh", "-c", "cd /Volumes/SSD/sync && ./run"],
                         "WorkingDirectory": "/Volumes/SSD/My Work", "WatchPaths": ["/Volumes/SSD/in"]})
        self.agent("b", {"Program": "/Volumes/SSD/tool", "ProgramArguments": ["tool", "--config=/Volumes/SSD/c.toml"]})
        self.agent("damaged", b"<plist>")
        self.agent("._a", b"\x00\x05\x16\x07")
        refs = launchd_references(self.home, system_dirs=())
        self.assertEqual({path for source, path in refs if source == "launchd job me.sync"},
                         {"/bin/sh", "/Volumes/SSD/sync", "/Volumes/SSD/My Work", "/Volumes/SSD/in"})
        self.assertEqual({path for source, path in refs if source == "launchd job b"},
                         {"/Volumes/SSD/tool", "/Volumes/SSD/c.toml"})

    def test_dock_paths_are_decoded(self) -> None:
        self.dock()
        self.assertEqual(dock_references(self.home), [("Dock item My Tool", "/Volumes/SSD/Apps/My Tool.app")])

    def test_the_index_protects_what_they_use_and_names_them(self) -> None:
        self.agent("a", {"Label": "me.sync", "Program": "/Volumes/SSD/sync/run"})
        self.dock()
        with patch.object(system_refs.sys, "platform", "darwin"):
            index = SystemRefIndex.collect(home=self.home)
        self.assertEqual(summarize_system_refs(index.refs_under("/Volumes/SSD/sync")), "launchd job me.sync")
        self.assertEqual(summarize_system_refs(index.refs_under("/Volumes/SSD/Apps")), "Dock item My Tool")
        self.assertEqual(index.refs_under("/Volumes/SSD/other"), [])


if __name__ == "__main__":
    unittest.main()
