"""smart_drive.cli.cmd_move - Move or rename one file or folder, with everything that points at it.

Previews by default; ``--apply`` moves. ``smart-drive undo --apply`` takes the latest move back.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Tuple

from smart_drive.cli.cmd_relink import print_relink
from smart_drive.core.mover import MoveRefused, move_item
from smart_drive.core.quoting import drive_command
from smart_drive.core.root import DriveRootNotFound, resolve_drive_root


def _full_paths(root: str, src: str, dest: str) -> Tuple[str, str]:
    """Both as full paths: from the current folder when `src` is there, as `mv` reads them, else from the drive root."""
    here = os.path.abspath(src)
    base = os.getcwd() if os.path.lexists(here) else root
    return os.path.join(base, src), os.path.join(base, dest)


def cmd_move(args: argparse.Namespace) -> int:
    """Handles `smart-drive move <old> <new>`."""
    try:
        root = resolve_drive_root(getattr(args, "root", None)).path
    except DriveRootNotFound as err:
        sys.stderr.write(f"{err}\n")
        return 2
    apply_mode = bool(getattr(args, "apply", False)) and not bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))

    try:
        outcome = move_item(root, *_full_paths(root, args.old, args.new), dry_run=not apply_mode)
    except MoveRefused as err:
        if as_json:
            print(json.dumps({"status": "refused", "error": str(err)}, indent=2, ensure_ascii=False))
        else:
            sys.stderr.write(f"Error: {err}\n")
        return 1

    if as_json:
        print(json.dumps(outcome.summary(), indent=2, ensure_ascii=False))
        return 0
    print(f"{'Would move' if outcome.dry_run else '✓ Moved'}: {outcome.src}\n  -> {outcome.dest}")
    print_relink(outcome.relinked)
    if outcome.index_update:
        inc = outcome.index_update
        print(f"  ✓ Search index: +{inc['added']} ~{inc['modified']} -{inc['deleted']}")
    for warning in outcome.warnings:
        sys.stderr.write(f"Warning: {warning}\n")
    undo = drive_command("undo --apply", root)
    print("Nothing was moved yet: add --apply." if outcome.dry_run else f"Take it back with: {undo}")
    return 0
