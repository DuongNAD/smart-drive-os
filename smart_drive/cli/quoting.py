"""smart_drive.cli.quoting - Paths in the commands smart-drive prints for the user to copy."""

from __future__ import annotations

import os
import shlex


def quoted_path(path: str) -> str:
    """The path in double quotes, except one that ends in a backslash or that a POSIX shell would change inside them.

    A Windows program reads the end of `"S:\\"` as a quote inside the path and takes the options behind it for a part of
    it. Only a drive root ends that way, and that has no space. A POSIX shell reads `"/disk/$old"` as `/disk/`, a wider
    place than the one meant, so a path with such a character gets single quotes there.
    """
    if os.name != "nt" and any(char in path for char in '"$`!'):
        return shlex.quote(path)
    return path if path.endswith("\\") and " " not in path else f'"{path}"'


__all__ = ["quoted_path"]
