"""smart_drive.cli.quoting - Paths in the commands smart-drive prints for the user to copy."""

from __future__ import annotations


def quoted_path(path: str) -> str:
    """The path in double quotes, except one that ends in a backslash.

    A Windows program reads the end of `"S:\\"` as a quote inside the path and takes the options behind it for a part of
    it. Only a drive root ends that way, and that has no space.
    """
    return path if path.endswith("\\") and " " not in path else f'"{path}"'


__all__ = ["quoted_path"]
