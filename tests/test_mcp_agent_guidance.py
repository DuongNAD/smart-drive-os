"""tests/test_mcp_agent_guidance.py - What a coding agent knows before it has called anything, and after finding nothing.

Claude Code starts with the tool names and the server's instructions only, and cuts the instructions; Codex leans on
their first 512 characters. They opened with rules for an exFAT drive and never said when to use the server.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Dict
from unittest.mock import patch

from smart_drive.indexer.db import DatabaseManager
from smart_drive.indexer.excludes import change_rules
from smart_drive.indexer.manager import IndexManager
from smart_drive.mcp.server import SERVER_INSTRUCTIONS, TOOLS, SmartDriveMCPServer
from tests.helpers import SmartDriveTestCase


class TestInstructions(SmartDriveTestCase):
    def test_the_first_lines_say_when_to_use_which_tool(self) -> None:
        opening = SERVER_INSTRUCTIONS.split("\n\n")[0]
        self.assertLessEqual(len(opening), 512)
        for needed in ("find a file", "disk is full", "move or rename", "ssd_search", "ssd_bloat", "ssd_clean", "ssd_move"):
            self.assertIn(needed, opening)

    def test_they_survive_the_oldest_cut(self) -> None:
        self.assertLessEqual(len(SERVER_INSTRUCTIONS), 2048)

    def test_every_tool_they_name_exists(self) -> None:
        names = {tool["name"] for tool in TOOLS}
        for text in (SERVER_INSTRUCTIONS, *(tool["description"] for tool in TOOLS)):
            self.assertLessEqual(set(re.findall(r"\bssd_[a-z_]+", text)), names)

    def test_tools_that_change_files_preview_by_default(self) -> None:
        for tool in TOOLS:
            apply = tool["inputSchema"]["properties"].get("apply")
            if tool["destructiveHint"]:
                self.assertIsNotNone(apply, tool["name"])
            if apply is not None:
                self.assertIs(apply.get("default", False), False, tool["name"])


class TestNothingFound(SmartDriveTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.create_mock_drive()
        db_path = self.root / ".smart_drive" / "index.db"
        db_path.parent.mkdir(exist_ok=True)
        with DatabaseManager(str(db_path)) as db:
            db.initialize_schema()
            IndexManager(db, str(self.root)).full_index()

    def search(self, query: str, **args: Any) -> Dict[str, Any]:
        server = SmartDriveMCPServer(root=str(self.root), rate_limit_enabled=False)
        return server.dispatch_tool("ssd_search", {"query": query, **args})

    def test_no_match_says_what_the_index_does_not_know(self) -> None:
        hint = self.search("zzz_nothing")["hint"]
        self.assertIn("not the text inside files", hint)
        self.assertIn("under 2 hours ago", hint)
        self.assertIn("ssd_update_index", hint)
        later = time.time() + 5 * 86_400
        with patch("smart_drive.mcp.server.time.time", return_value=later):
            self.assertIn("5 days ago", self.search("zzz_nothing")["hint"])

    def test_no_match_names_the_folders_left_out(self) -> None:
        change_rules(str(self.root), exclude=["*-wt"])
        self.assertIn("*-wt", self.search("zzz_nothing")["hint"])
        self.assertIn("left out of the index by '*-wt'", self.search("main", directory="work/app-wt")["hint"])

    def test_a_match_needs_no_hint(self) -> None:
        found = self.search("llama")
        self.assertTrue(found["total_count"], json.dumps(found))
        self.assertNotIn("hint", found)
