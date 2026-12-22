"""tests/test_macos_health.py - `health` on a Mac: bus, SSD, SMART and TRIM from diskutil and system_profiler.

The answers of both tools are plain data here, so it runs on every system.
"""

from __future__ import annotations

import io
import os
import plistlib
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from typing import Any, Dict, List, Optional, Sequence
from unittest.mock import patch

from smart_drive.cli import cmd_health
from smart_drive.core import health
from smart_drive.core.macos import VolumeFacts, volume_facts


def runner(info: Dict[str, Any], profile: Any = None, calls: Optional[List[str]] = None) -> Any:
    def run(command: Sequence[str]) -> Optional[bytes]:
        if calls is not None:
            calls.append(os.path.basename(command[0]))
        return plistlib.dumps(info if command[0].endswith("diskutil") else profile or [])

    return run


NVME = [{"_items": [{"_name": "Apple SSD Controller", "_items": [
    {"_name": "APPLE SSD", "bsd_name": "disk0", "spnvme_trim_support": "Yes"},
    {"_name": "OTHER SSD", "bsd_name": "disk5", "spnvme_trim_support": "No"},
]}]}]


class TestVolumeFacts(unittest.TestCase):
    def test_an_apfs_volume_is_looked_up_by_its_physical_disk(self) -> None:
        info = {"BusProtocol": "Apple Fabric", "SolidState": True, "SMARTStatus": "Verified", "ParentWholeDisk": "disk3",
                "APFSPhysicalStores": [{"APFSPhysicalStore": "disk0s2"}]}
        self.assertEqual(volume_facts("/", runner(info, NVME)), VolumeFacts("Apple Fabric", True, True, "Verified"))

    def test_trim_off_is_told_apart_from_not_reported(self) -> None:
        off = volume_facts("/Volumes/X", runner({"BusProtocol": "PCI-Express", "ParentWholeDisk": "disk5"}, NVME))
        unknown = volume_facts("/Volumes/X", runner({"BusProtocol": "PCI-Express", "ParentWholeDisk": "disk9"}, NVME))
        self.assertEqual((off.trim, unknown.trim), (False, None))

    def test_a_usb_drive_is_not_profiled(self) -> None:
        calls: List[str] = []
        facts = volume_facts("/Volumes/X", runner({"BusProtocol": "USB", "SolidState": True}, NVME, calls))
        self.assertEqual(calls, ["diskutil"])
        self.assertEqual(facts.trim_message(), "macOS does not report TRIM for this USB SSD")

    def test_no_answer_or_a_damaged_one_gives_nothing(self) -> None:
        for answer in (None, b"", b"not a plist", plistlib.dumps(["a list"])):
            self.assertEqual(volume_facts("/", lambda _command, a=answer: a), VolumeFacts())


class TestHealthOnMac(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.mkdtemp(prefix="sd_mac_health_")
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    def report(self, facts: VolumeFacts) -> Any:
        with patch.object(health.sys, "platform", "darwin"), patch.object(health, "volume_facts", return_value=facts):
            return health._check_path_health(self.folder)

    def test_trim_and_a_failing_disk_are_reported(self) -> None:
        report = self.report(VolumeFacts("SATA", True, False, "Failing"))
        self.assertIs(report.trim_enabled, False)
        self.assertTrue(any("failing (SMART)" in w for w in report.warnings))
        self.assertTrue(any("trimforce" in w for w in report.warnings))
        self.assertFalse(any("fsutil" in w for w in report.warnings))

    def test_a_good_disk_adds_no_warning(self) -> None:
        report = self.report(VolumeFacts("USB", True, None, "Not Supported"))
        self.assertIsNone(report.trim_enabled)
        self.assertFalse(any("SMART" in w or "TRIM" in w for w in report.warnings))

    def test_without_a_path_health_checks_the_drive_it_finds(self) -> None:
        args = type("Args", (), {"drive": None, "root": None, "json": True})()
        found = type("Root", (), {"path": self.folder})()
        with patch.object(cmd_health.sys, "platform", "darwin"), \
                patch.object(cmd_health, "resolve_drive_root", return_value=found), \
                patch.object(cmd_health, "check_drive_health", side_effect=ValueError("stop")) as check, \
                redirect_stdout(io.StringIO()):
            cmd_health.cmd_health(args)
        check.assert_called_once_with(self.folder)


if __name__ == "__main__":
    unittest.main()
