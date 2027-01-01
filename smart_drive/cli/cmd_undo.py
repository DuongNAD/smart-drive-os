"""smart_drive.cli.cmd_undo - Reverse the latest un-undone organize/classify move batch."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Tuple

from smart_drive.cli.cmd_organize import BUSY_APPS_UNKNOWN_NOTE, busy_apps_of, sync_index
from smart_drive.cli.cmd_projects import _sync_workspaces
from smart_drive.cli.cmd_relink import print_relink
from smart_drive.core.auto_zoner import _move
from smart_drive.core.git_locks import watching_repositories
from smart_drive.core.move_hint import inspect_refused_move
from smart_drive.core.quoting import drive_command
from smart_drive.core.relink import after_moves, last_undoable_moves, record_moves, relink
from smart_drive.core.root import DriveRootNotFound, resolve_drive_root


def _taken(place: str, by: str) -> bool:
    """Whether something else is at `place`. `App` and `app` are one folder on a drive that ignores case."""
    if not os.path.lexists(place):
        return False
    try:
        return not os.path.samefile(place, by)
    except OSError:
        return True


def cmd_undo(args: argparse.Namespace) -> int:
    """Handles the `undo` subcommand."""
    try:
        resolved = resolve_drive_root(getattr(args, "root", None))
        root = resolved.path
    except DriveRootNotFound as e:
        sys.stderr.write(f"{e}\n")
        return 2

    apply_mode = bool(getattr(args, "apply", False)) and not bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))

    batch = last_undoable_moves(root)
    if batch is None:
        if as_json:
            busy_apps, busy_apps_unknown = busy_apps_of(None)
            print(json.dumps({
                "status": "nothing_to_undo",
                "dry_run": not apply_mode,
                "root": root,
                "batch": None,
                "moves": [],
                "restored_count": 0,
                "conflicts": [],
                "conflict_count": 0,
                "busy_apps": busy_apps,
                "busy_apps_unknown": busy_apps_unknown,
            }, indent=2, ensure_ascii=False))
            return 0
        print("No organize or classify batch left to undo.")
        return 0

    batch_time = batch.get("time", "")
    batch_tool = batch.get("tool", "unknown")
    raw_moves: List[Tuple[str, str]] = list(batch.get("moves") or [])

    valid_pairs: List[Tuple[str, str]] = []
    conflicts: List[Dict[str, str]] = []

    for old_path, new_path in raw_moves:
        if not os.path.lexists(new_path):
            conflicts.append({
                "src": new_path,
                "dest": old_path,
                "reason": "Moved item no longer exists at destination",
            })
        elif _taken(old_path, by=new_path):
            conflicts.append({
                "src": new_path,
                "dest": old_path,
                "reason": "Original location already exists",
            })
        else:
            valid_pairs.append((new_path, old_path))

    if not apply_mode:
        preview = relink(valid_pairs, root=root, dry_run=True) if valid_pairs else None
        busy_apps, busy_apps_unknown = busy_apps_of(preview)
        # Only looks (`git fsmonitor--daemon status`); --apply stops these daemons right before it moves their folders
        fsmonitor_to_stop = watching_repositories([src for src, _dest in valid_pairs]) if valid_pairs else []
        if as_json:
            print(json.dumps({
                "status": "dry_run",
                "dry_run": True,
                "root": root,
                "batch_time": batch_time,
                "batch_tool": batch_tool,
                "moves": [{"src": src, "dest": dest} for src, dest in valid_pairs],
                "planned_count": len(valid_pairs),
                "restored_count": 0,
                "conflicts": conflicts,
                "conflict_count": len(conflicts),
                "busy_apps": busy_apps,
                "busy_apps_unknown": busy_apps_unknown,
                "fsmonitor_to_stop": fsmonitor_to_stop,
                "relink_preview": preview.to_dict() if preview else None,
                "note": "Use --apply to execute undo.",
            }, indent=2, ensure_ascii=False))
            return 0

        print("=== Undo Plan (Dry-Run Preview) ===")
        print(f"Root: {root}")
        print(f"Target batch: {batch_tool} ({batch_time})")
        if valid_pairs:
            for src, dest in valid_pairs:
                print(f"  -> {src} -> {dest}")
            print(f"\nTotal items to restore: {len(valid_pairs)}")
        else:
            print("  No items can be restored from this batch.")
        for c in conflicts:
            print(f"  ! Conflict skipped: {c['src']} -> {c['dest']} ({c['reason']})")
        if preview and (preview.changed or preview.warnings or preview.errors or preview.busy_apps):
            print("Coding agents that will follow these moves:")
            print_relink(preview)
        if valid_pairs and busy_apps_unknown:
            print(BUSY_APPS_UNKNOWN_NOTE)
        if fsmonitor_to_stop:
            print("Git fsmonitor daemons that will be stopped first (each would keep its folder from being moved):")
            for repo in fsmonitor_to_stop:
                print(f"  {repo}")
        if valid_pairs:
            print("Run with --apply to execute the undo.")
        return 0

    executed_moves: List[Tuple[str, str]] = []
    errors: List[Dict[str, Any]] = []
    fsmonitor_stopped: List[str] = []
    retry = drive_command("undo --apply", root)
    for src, dest in valid_pairs:
        if not os.path.lexists(src):
            conflicts.append({
                "src": src,
                "dest": dest,
                "reason": "Moved item no longer exists at destination",
            })
            continue
        if _taken(dest, by=src):
            conflicts.append({
                "src": src,
                "dest": dest,
                "reason": "Original location already exists",
            })
            continue
        try:
            parent_dir = os.path.dirname(dest)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            fsmonitor_stopped.extend(_move(src, dest) or [])
            executed_moves.append((src, dest))
        except OSError as err:
            refused = inspect_refused_move(err, src, retry)
            errors.append({
                "src": src,
                "dest": dest,
                "error": refused.explained(),
                "in_use": refused.in_use,  # what is open below the folder (Windows), [] when unknown
            })

    relinked = after_moves(root, executed_moves, "undo") if executed_moves else None
    if executed_moves and errors:
        # The journal now treats the whole batch as undone; keep the items that could not
        # be moved back undoable as a batch of their own so a retry (or the next undo) finds them.
        try:
            record_moves(root, [(e["dest"], e["src"]) for e in errors], batch_tool)
        except OSError as err:
            sys.stderr.write(f"  ! Could not journal the items left to undo: {err}\n")

    ws_sync = _sync_workspaces(root, executed_moves) if executed_moves else None
    inc_res, index_error = sync_index(root, executed_moves, relinked, ws_sync) if executed_moves else (None, None)
    workspaces_changed = bool(ws_sync and ws_sync["written_files"])

    exit_code = 1 if errors else 0

    if as_json:
        print(json.dumps({
            "status": "applied" if not errors else ("partial_failure" if executed_moves else "failed"),
            "dry_run": False,
            "root": root,
            "undoes": batch_time,
            "batch_time": batch_time,
            "batch_tool": batch_tool,
            "moves": [{"src": src, "dest": dest} for src, dest in executed_moves],
            "restored_count": len(executed_moves),
            "moved_count": len(executed_moves),
            "conflicts": conflicts,
            "conflict_count": len(conflicts),
            "errors": errors,
            "failed_count": len(errors),
            "fsmonitor_stopped": fsmonitor_stopped,
            "relink": relinked.to_dict() if relinked else None,
            "index_update": inc_res,
            **({"workspace_sync": ws_sync} if workspaces_changed else {}),
            **({"index_error": index_error} if index_error else {}),
        }, indent=2, ensure_ascii=False))
        return exit_code

    if not errors:
        print(f"✓ Undo applied ({batch_tool} @ {batch_time}):")
    elif executed_moves:
        print(f"! Undo only partly applied ({batch_tool} @ {batch_time}): {len(errors)} item(s) could not be restored.")
        print(f"  They stay undoable: fix the cause (for example close the app using them) and run `{retry}` again.")
    else:
        print(f"✗ Undo failed ({batch_tool} @ {batch_time}): nothing was restored.")
        print(f"  Fix the cause (for example close the app using the items) and run `{retry}` again.")
    print(f"  - Restored items: {len(executed_moves)}")
    for src, dest in executed_moves:
        print(f"    {src} -> {dest}")
    for repo in fsmonitor_stopped:
        print(f"  - Stopped the git fsmonitor daemon in {repo} (it would have kept its folder from being moved)")
    for c in conflicts:
        print(f"  ! Conflict skipped: {c['src']} -> {c['dest']} ({c['reason']})")
    for e in errors:
        sys.stderr.write(f"  ! Failed to restore: {e['src']} -> {e['dest']} ({e['error']})\n")
    if ws_sync and workspaces_changed:
        names = [f"{ws_sync['updated_count']} workspace file(s)"] if ws_sync["updated_count"] else []
        names += ["ROADMAP_KANBAN.md"] if ws_sync["roadmap_kanban"] else []
        print(f"  - Updated: {' and '.join(names)}")
    if inc_res:
        print(f"  - Index updated: +{inc_res['added']} ~{inc_res['modified']} -{inc_res['deleted']}")
    if relinked and (relinked.changed or relinked.warnings or relinked.errors):
        print("Coding agents updated:")
        print_relink(relinked)
    return exit_code
