"""smart_drive.core.mover - Moves or renames one file or folder of the drive, with everything that points at it.

`organize` and `stage` choose the place themselves. This is for "put this folder there" and "rename this folder":
coding agents, IDEs, virtualenvs, git worktrees, workspace files and the search index follow, and the move goes in the
journal, so `smart-drive undo` takes it back.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from smart_drive.core.auto_zoner import AutoZoner, _move
from smart_drive.core.config import is_protected_root_dir, is_protected_root_file
from smart_drive.core.exfat_compat import audit_forbidden_characters
from smart_drive.core.learning_units import find_unit_root
from smart_drive.core.move_hint import inspect_refused_move
from smart_drive.core.relink import RelinkReport, after_moves, relink
from smart_drive.core.workspace_sync import WorkspaceSynchronizer
from smart_drive.indexer.manager import files_rewritten, sync_index_after_moves

# Folders whose inside belongs to a program: a piece moved out of them breaks it
_CLOSED_FOLDERS = frozenset({".git", ".smart_drive", ".smart_drive_manager"})


class MoveRefused(ValueError):
    """The move was not made; the message says why and what to do instead."""


@dataclass
class MoveOutcome:
    """What a move did, or would do when `dry_run`."""

    src: str
    dest: str
    dry_run: bool
    relinked: Optional[RelinkReport] = None
    workspace_sync: Optional[Dict[str, Any]] = None
    index_update: Optional[Dict[str, Any]] = None
    # What did not follow although the move itself went through
    warnings: List[str] = field(default_factory=list)

    def summary(self) -> Dict[str, Any]:
        """The outcome in few words: what followed, which open programs need a restart, and what did not work."""
        report = self.relinked or RelinkReport()
        followed: Dict[str, int] = dict(report.agents)
        for label, items in (
            ("Claude Code history", report.history),
            ("git worktrees", report.worktrees),
            ("Python venv", report.venvs),
        ):
            if items:
                followed[label] = max(followed.get(label, 0), len(items))
        workspaces = (self.workspace_sync or {}).get("updated_count", 0)
        if workspaces:
            followed["workspace files"] = workspaces
        data: Dict[str, Any] = {
            "status": "dry_run" if self.dry_run else "moved",
            "from": self.src,
            "to": self.dest,
            "followed": followed,
            "restart": sorted(set(report.agents) & set(report.busy_apps)),
        }
        warnings = [*self.warnings, *report.warnings, *(f"{e.get('file')}: {e.get('error')}" for e in report.errors)]
        if warnings:
            data["warnings"] = warnings
        return data


def _inside(path: str, folder: str) -> bool:
    """True when `path` is `folder` or below it."""
    path, folder = os.path.normcase(path), os.path.normcase(folder)
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def _same_place(first: str, second: str) -> bool:
    """True when both names lead to one file, as `App` and `app` do on a drive that ignores case."""
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def check_move(root: str, src: str, dest: str) -> Tuple[str, str]:
    """Judges a move between two full paths. Returns them cleaned up, or raises MoveRefused."""
    root = os.path.realpath(root)
    # The last part as it is: a link is not followed, and a name keeps the case that was asked for
    src, dest = (
        os.path.join(os.path.realpath(os.path.dirname(os.path.abspath(p))), os.path.basename(os.path.abspath(p)))
        for p in (src, dest)
    )
    if _inside(root, src):
        raise MoveRefused("The drive root, or a folder above it, cannot be moved.")
    for path in (src, dest):
        if not _inside(path, root):
            raise MoveRefused(f"'{path}' is outside the drive ({root}). Only moves within the drive are made.")
    if not os.path.lexists(src):
        raise MoveRefused(f"'{src}' does not exist. Find it with ssd_search or `smart-drive search`.")
    if os.path.islink(src):
        raise MoveRefused(f"'{src}' is a link. Move the folder it points at.")

    rel_src, rel_dest = (os.path.relpath(path, root).replace(os.sep, "/") for path in (src, dest))
    for rel in (rel_src, rel_dest):
        closed = next((part for part in rel.split("/") if part.lower() in _CLOSED_FOLDERS), None)
        if closed:
            raise MoveRefused(f"'{rel}' is in {closed}, which git or smart-drive manages. Nothing there is moved.")
    if is_protected_root_dir(rel_src) or ("/" not in rel_src and is_protected_root_file(rel_src)):
        raise MoveRefused(f"'{rel_src}' is a protected part of the drive and stays where it is.")
    unit = find_unit_root(src, root)
    if unit is not None and not _same_place(str(unit), src):
        raise MoveRefused(f"'{rel_src}' is part of the lesson or course '{unit}', which works only whole. Move that.")
    program = str(Path(__file__).resolve().parents[1])
    if _inside(program, src) or _inside(src, program):
        raise MoveRefused(f"'{rel_src}' holds the smart-drive program that is running.")
    zoner = AutoZoner(root)
    if zoner._is_protected_by_system(src, is_file=not os.path.isdir(src)):
        raise MoveRefused(
            f"The system or an installed program depends on '{rel_src}' ({zoner.describe_protected_by_system(src)})."
        )

    if src == dest:
        raise MoveRefused("The old and the new place are the same.")
    if os.path.normcase(src) != os.path.normcase(dest) and _inside(dest, src) and not _same_place(src, dest):
        raise MoveRefused(f"'{rel_dest}' is inside '{rel_src}'. A folder cannot be moved into itself.")
    if os.path.lexists(dest) and not _same_place(src, dest):
        hint = f" To put it inside, give the full new path: '{rel_dest}/{os.path.basename(src)}'." if os.path.isdir(dest) else ""
        raise MoveRefused(f"'{rel_dest}' already exists, and nothing is overwritten.{hint}")
    for part in rel_dest.split("/"):
        bad = audit_forbidden_characters(part)
        if bad:
            raise MoveRefused(f"'{part}' is not a name every system can read ({', '.join(map(str, bad))}).")
    above = os.path.dirname(dest)
    while not os.path.lexists(above):
        above = os.path.dirname(above)
    if not os.path.isdir(above):
        raise MoveRefused(f"'{above}' is a file, so nothing can be put inside it.")
    return src, dest


def _working_folder() -> Optional[str]:
    try:
        return os.path.realpath(os.getcwd())
    except OSError:
        return None


def move_item(root: str, src: str, dest: str, dry_run: bool = True) -> MoveOutcome:
    """Moves one file or folder to the full new path `dest` and repairs what points at it.

    Raises MoveRefused when nothing was moved. Once the item has moved nothing raises: what did not follow is in
    `warnings`.
    """
    src, dest = check_move(root, src, dest)
    outcome = MoveOutcome(src=src, dest=dest, dry_run=dry_run)
    here = _working_folder()
    in_use_here = here is not None and _inside(here, src)
    if dry_run:
        outcome.relinked = relink([(src, dest)], root=root, dry_run=True)
        if in_use_here:
            outcome.warnings.append(
                "This program is running inside the folder, so it will refuse to move it. Run it from another folder, "
                f'for example: smart-drive move "{src}" "{dest}" --apply'
            )
        return outcome
    if in_use_here:
        raise MoveRefused(
            "This program is running inside the folder, and moving it would leave the session without a working "
            f'folder. Close it and run from another folder: smart-drive move "{src}" "{dest}" --apply'
        )

    made: List[str] = []
    parent = os.path.dirname(dest)
    while not os.path.isdir(parent):
        made.append(parent)
        parent = os.path.dirname(parent)
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        _move(src, dest)
    except Exception as err:
        for folder in made:  # the deepest first, and only while empty
            try:
                os.rmdir(folder)
            except OSError:
                break
        raise MoveRefused(f"Nothing was moved. {inspect_refused_move(err, src, 'move').explained(always=True)}") from err

    moves = [(src, dest)]
    outcome.relinked = after_moves(root, moves, tool="move")
    try:
        outcome.workspace_sync = WorkspaceSynchronizer(root).sync_all(moves)
        outcome.warnings.extend(
            f"{item['path']} was not updated and may still hold the old path ({item['error']})."
            for item in outcome.workspace_sync["errors"]
        )
    except Exception as err:
        outcome.warnings.append(
            "The .code-workspace files and ROADMAP_KANBAN.md may still hold the old path "
            f"({type(err).__name__}: {err}). Do not move the folder again; check them."
        )
    outcome.index_update, index_error = sync_index_after_moves(
        root, moves, touched=files_rewritten(root, outcome.relinked, outcome.workspace_sync)
    )
    if index_error:
        outcome.warnings.append(f"The search index still lists the old place ({index_error}); update it.")
    return outcome


__all__ = ["MoveOutcome", "MoveRefused", "check_move", "move_item"]
