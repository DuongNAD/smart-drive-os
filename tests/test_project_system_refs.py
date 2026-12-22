"""tests/test_project_system_refs.py - ProjectClassifier looks for shortcuts in the user's home, not on the drive."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from smart_drive.core.project_classifier import ProjectClassifier
from smart_drive.core.system_refs import SystemRefIndex


class TestProjectsAskAboutTheRealHome(unittest.TestCase):
    def test_the_drive_is_not_taken_for_the_home_folder(self) -> None:
        with patch.object(SystemRefIndex, "collect", return_value=SystemRefIndex()) as collect:
            ProjectClassifier("/drive", mcp_paths=set())
        self.assertEqual(collect.call_args.args, ())
        self.assertNotIn("home", collect.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
