"""tests/test_mcp_clean_breakdown.py - ssd_clean's dry run groups junk by the rule it matched, with the space each frees.

Regression: `breakdown_by_type` was keyed by each item's file name. Eleven AppleDouble sidecars in a course's `code/`
folder (`._m1_examples.py`, `._data`, ...) came out as eleven types of one item each, and nothing said how much drive
space the sidecars took together. Now every sidecar counts under `._*` (every bytecode file under `*.pyc`, and so on),
and `slack_bytes_by_type` gives the drive space each type frees; the types add up to `slack_bytes_reclaimed`.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict
from unittest.mock import patch

from smart_drive.core.config import APPLE_DOUBLE_MAGIC
from smart_drive.core.learning_units import clear_unit_cache
from smart_drive.core.system_refs import SystemRefIndex
from smart_drive.mcp.server import SmartDriveMCPServer

SIDECAR = APPLE_DOUBLE_MAGIC + bytes(4092)
CODE = "02_Learning_Knowledge/DS/05_Slides/ds-course/code"


class TestCleanBreakdown(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="sd_mcp_breakdown_")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        clear_unit_cache()
        self.addCleanup(clear_unit_cache)
        collect = patch.object(SystemRefIndex, "collect", return_value=SystemRefIndex([]))
        collect.start()
        self.addCleanup(collect.stop)
        self.write("02_Learning_Knowledge/DS/05_Slides/ds-course/course.json", b"{}")
        for name in ("m1_examples.py", "m1_exercises.py", "m2_examples.py"):
            self.write(f"{CODE}/{name}", b"print(1)\n")
            self.write(f"{CODE}/._{name}", SIDECAR)
        self.write(f"{CODE}/._data", SIDECAR)
        self.write(f"{CODE}/._notes.md", b"a real file\n")  # no header: not junk
        self.write("proj/.DS_Store", b"\x00\x00\x00\x01Bud1")
        self.write("proj/a.pyc", bytes(10))
        self.write("proj/b.pyc", bytes(20))
        self.server = SmartDriveMCPServer(root=str(self.root), rate_limit_enabled=False)

    def write(self, rel: str, data: bytes) -> Path:
        path = self.root.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def clean(self, **args: Any) -> Dict[str, Any]:
        return self.server.handle_ssd_clean({"dry_run": True, "tier": 1, **args})

    def test_sidecars_are_one_type_with_the_space_they_free(self) -> None:
        res = self.clean()

        self.assertEqual(res["breakdown_by_type"], {"._*": 4, ".DS_Store": 1, "*.pyc": 2})
        self.assertEqual(set(res["slack_bytes_by_type"]), set(res["breakdown_by_type"]))
        self.assertEqual(res["slack_bytes_by_type"]["._*"], 4 * res["cluster_size"])
        self.assertEqual(sum(res["slack_bytes_by_type"].values()), res["slack_bytes_reclaimed"])
        self.assertEqual(res["kept"]["by_reason"], {"not_apple_double": 1})

    def test_a_sub_dir_inside_the_course_lists_its_sidecars(self) -> None:
        res = self.clean(sub_dir=CODE)

        self.assertEqual(res["detected_count"], 4)
        self.assertEqual(res["breakdown_by_type"], {"._*": 4})
        self.assertTrue(all(Path(p).name.startswith("._") for p in res["sample_preview"]))
        self.assertTrue((self.root / CODE / "._data").exists())  # a dry run deletes nothing


if __name__ == "__main__":
    unittest.main()
