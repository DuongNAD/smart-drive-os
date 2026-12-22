"""tests/test_mcp_status_compact.py - ssd_status answers with the repositories that need attention.

On a drive with 289 repositories the answer was 59,374 characters, nearly all of them clean repositories.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from typing import Any, Dict, List
from unittest.mock import patch

from smart_drive.core import sentinel
from smart_drive.mcp.server import SmartDriveMCPServer


class TestSsdStatusIsCompact(unittest.TestCase):
    @staticmethod
    def entry(path: str, **over: Any) -> Dict[str, Any]:
        return {"path": path, "branch": "main", "is_dirty": False, "uncommitted_count": 0, "ahead": 0, "behind": 0, **over}

    def git_status(self) -> Dict[str, Any]:
        details: List[Dict[str, Any]] = [self.entry(f"clean{i}") for i in range(200)]
        details += [self.entry(f"broken{i}", error="no HEAD") for i in range(30)]
        details += [self.entry("ahead", ahead=2), self.entry("dirty", is_dirty=True)]
        return {"repos_checked": len(details), "clean_repos": 200, "details": details}

    def test_only_what_needs_attention_most_urgent_first(self) -> None:
        res = SmartDriveMCPServer._compact_git_status(self.git_status())
        self.assertEqual([d["path"] for d in res["details"]][:3], ["dirty", "ahead", "broken0"])
        self.assertEqual((len(res["details"]), res["details_omitted"]), (20, 12))
        self.assertEqual((res["repos_checked"], res["clean_repos"]), (232, 200))

    def test_compact_false_lists_every_repository(self) -> None:
        root = tempfile.mkdtemp(prefix="sd_status_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        server = SmartDriveMCPServer(root)
        with patch.object(sentinel, "check_git_repositories", side_effect=lambda *_a, **_k: self.git_status()):
            self.assertEqual(len(server.dispatch_tool("ssd_status", {"compact": False})["git_status"]["details"]), 232)
            self.assertEqual(len(server.dispatch_tool("ssd_status", {})["git_status"]["details"]), 20)


if __name__ == "__main__":
    unittest.main()
