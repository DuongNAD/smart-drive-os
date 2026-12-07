"""tests/test_junk_apple_double.py - AppleDouble `._*` sidecars: told apart by their header, cleaned inside learning units.

Regression: a Mac writes a `._<name>` sidecar (4 KB, one whole 512 KB cluster each) beside every file it writes on the
exFAT drive. `ssd_clean` tier 1 found none of the 11 in an Aurora course's `code/` folder: everything inside a learning
unit was inviolable, the sidecars included. And the name alone made a file junk, so a real file someone named
`._notes.md` would have been deleted. Now a `._*` file is junk only when its first 4 bytes are the AppleDouble magic
00 05 16 07, and then inside a learning unit as well; the unit's own files stay protected.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Dict

from smart_drive.core.config import APPLE_DOUBLE_MAGIC, JunkTier, is_apple_double
from smart_drive.core.junk_detector import KEPT_NOT_APPLE_DOUBLE, JunkDetector
from smart_drive.core.learning_units import clear_unit_cache
from smart_drive.core.purge_engine import PurgeEngine, SecurityGuard
from smart_drive.core.system_refs import SystemRefIndex

SIDECAR = APPLE_DOUBLE_MAGIC + b"\x00\x02\x00\x00Mac OS X        " + bytes(4096 - 24)


class AppleDoubleCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="sd_apple_double_")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        clear_unit_cache()
        self.addCleanup(clear_unit_cache)

    def write(self, rel: str, data: bytes = b"x") -> Path:
        path = self.root.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def detect(self, sub: str = "") -> Dict[str, str]:
        self.detector = JunkDetector(
            str(self.root), max_tier=JunkTier.TIER_1_SAFE, system_refs=SystemRefIndex([]), mcp_paths=[], running_exes=[]
        )
        items = self.detector.find_junk(str(self.root / sub) if sub else None)
        self.items = items
        return {item.rel_path: item.description for item in items}

    def make_course(self) -> str:
        """An Aurora course like the one on the drive: course.json at its root, a `code/` folder with its sidecars."""
        course = "02_Learning_Knowledge/Data_Science/05_Slides/ds-course"
        self.write(f"{course}/course.json", b"{}")
        self.write(f"{course}/code/m1_examples.py", b"print(1)\n")
        self.write(f"{course}/code/._m1_examples.py", SIDECAR)
        self.write(f"{course}/code/data/sales.csv", b"a,b\n")
        self.write(f"{course}/code/._data", SIDECAR)  # the sidecar of a folder is a file too
        return course


class TestHeader(AppleDoubleCase):
    def test_only_a_file_with_the_magic_is_a_sidecar(self) -> None:
        self.assertTrue(is_apple_double(self.write("._a.py", SIDECAR)))
        self.assertFalse(is_apple_double(self.write("._notes.md", b"# my notes\n")))
        self.assertFalse(is_apple_double(self.write("._empty", b"")))
        self.assertFalse(is_apple_double(self.write("._short", APPLE_DOUBLE_MAGIC[:3])))
        self.assertFalse(is_apple_double(self.write("._single", b"\x00\x05\x16\x00rest")))  # AppleSingle, not Double
        self.assertFalse(is_apple_double(self.write("plain.bin", SIDECAR)))  # the header without the name
        (self.root / "._folder").mkdir()
        self.assertFalse(is_apple_double(self.root / "._folder"))
        self.assertFalse(is_apple_double(self.root / "._missing"))


class TestDetection(AppleDoubleCase):
    def test_sidecars_inside_a_learning_unit_are_junk_and_its_files_are_not(self) -> None:
        course = self.make_course()
        self.write(f"{course}/.DS_Store", b"\x00\x00\x00\x01Bud1")  # unit data rule unchanged for everything else

        found = self.detect()

        self.assertEqual(
            found,
            {
                f"{course}/code/._m1_examples.py": "AppleDouble resource fork",
                f"{course}/code/._data": "AppleDouble resource fork",
            },
        )
        self.assertTrue(all(item.tier == JunkTier.TIER_1_SAFE for item in self.items))

    def test_a_sub_dir_scan_finds_them_too(self) -> None:
        course = self.make_course()
        self.assertEqual(len(self.detect(f"{course}/code")), 2)
        self.assertEqual(len(self.detect("02_Learning_Knowledge/Data_Science")), 2)

    def test_a_real_file_named_dot_underscore_is_kept_and_counted(self) -> None:
        course = self.make_course()
        self.write(f"{course}/code/._notes.md", b"# real notes\n")
        self.write("Projects/._config.yml", b"key: value\n")
        self.write("Projects/._x.pyc", b"not a sidecar")

        found = self.detect()

        self.assertNotIn(f"{course}/code/._notes.md", found)
        self.assertNotIn("Projects/._config.yml", found)
        self.assertNotIn("Projects/._x.pyc", found)
        self.assertEqual(self.detector.kept.get(KEPT_NOT_APPLE_DOUBLE), 3)

    def test_sidecars_outside_units_are_still_found(self) -> None:
        self.write("Projects/app/._main.py", SIDECAR)
        self.write("Projects/app/main.py", b"pass\n")
        self.assertEqual(set(self.detect()), {"Projects/app/._main.py"})


class TestPurge(AppleDoubleCase):
    def test_apply_deletes_the_sidecars_and_nothing_else_of_the_unit(self) -> None:
        course = self.make_course()
        self.write(f"{course}/code/._notes.md", b"# real notes\n")
        self.detect()

        engine = PurgeEngine(SecurityGuard(drive_root=str(self.root)), dry_run=False)
        summary = engine.purge_batch(self.items, dry_run=False)

        self.assertEqual(summary.total_succeeded, 2)
        code = self.root.joinpath(*course.split("/"), "code")
        self.assertFalse((code / "._m1_examples.py").exists())
        self.assertFalse((code / "._data").exists())
        for kept in ("m1_examples.py", "data/sales.csv", "._notes.md", "../course.json"):
            self.assertTrue((code / kept).exists(), kept)

    def test_the_guard_still_blocks_unit_files_and_fake_sidecars(self) -> None:
        course = self.make_course()
        fake = self.write(f"{course}/code/._notes.md", b"# real notes\n")
        guard = SecurityGuard(drive_root=str(self.root))
        code = self.root.joinpath(*course.split("/"), "code")

        self.assertFalse(guard.is_protected(str(code / "._m1_examples.py"))[0])
        self.assertTrue(guard.is_protected(str(code / "m1_examples.py"))[0])
        self.assertTrue(guard.is_protected(str(fake))[0])


if __name__ == "__main__":
    unittest.main()
