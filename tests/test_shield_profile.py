"""tests/test_shield_profile.py - `shield` names the profile file that the user's shell reads."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from smart_drive.cli import cmd_shield


class TestShieldNamesTheRightProfile(unittest.TestCase):
    def command(self, shell: str, platform: str = "darwin") -> str:
        with patch.dict(os.environ, {"SHELL": shell}), patch.object(cmd_shield.sys, "platform", platform):
            return cmd_shield._profile_command("/Users/me/my cache/exfat-shield.sh")

    def test_zsh_is_the_default_on_macos_and_bash_elsewhere(self) -> None:
        self.assertTrue(self.command("/bin/zsh").endswith(">> ~/.zshrc"))
        self.assertTrue(self.command("").endswith(">> ~/.zshrc"))
        self.assertTrue(self.command("/bin/bash").endswith(">> ~/.bashrc"))
        self.assertTrue(self.command("", "linux").endswith(">> ~/.bashrc"))


if __name__ == "__main__":
    unittest.main()
