"""smart_drive.core.quoting - The commands smart-drive prints for the user to copy, and the paths in them."""

from __future__ import annotations

import os
import shlex
from typing import Optional


def quoted_path(path: str) -> str:
    """The path in double quotes, except one that ends in a backslash or that a POSIX shell would change inside them.

    A Windows program reads the end of `"S:\\"` as a quote inside the path and takes the options behind it for a part of
    it. Only a drive root ends that way, and that has no space. A POSIX shell reads `"/disk/$old"` as `/disk/`, a wider
    place than the one meant, so a path with such a character gets single quotes there.
    """
    if os.name != "nt" and any(char in path for char in '"$`!'):
        return shlex.quote(path)
    return path if path.endswith("\\") and " " not in path else f'"{path}"'


def drive_command(arguments: str, root: Optional[str]) -> str:
    """`smart-drive <arguments>` for the drive at `root`, for the user or an agent to copy.

    Without --root a command runs on the drive of the current folder or of SMART_DRIVE_ROOT. With two drives attached
    that can be the other one, where `undo --apply` takes back a move nobody asked about.
    """
    return f"smart-drive {arguments}" + (f" --root {quoted_path(root)}" if root else "")


__all__ = ["drive_command", "quoted_path"]
