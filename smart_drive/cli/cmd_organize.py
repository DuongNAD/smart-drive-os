"""smart_drive.cli.cmd_organize - Autonomous drive auto-zoning and rebalancing."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from smart_drive.cli.cmd_relink import print_relink
from smart_drive.core.auto_zoner import AutoZoner
from smart_drive.core.config import JunkTier, verify_anti_indexing_markers
from smart_drive.core.git_locks import watching_repositories
from smart_drive.core.junk_detector import JunkDetector
from smart_drive.core.purge_engine import PurgeEngine, SecurityGuard
from smart_drive.core.relink import RelinkReport, after_moves, relink
import smart_drive.core.relink as relink_core
from smart_drive.core.root import DriveRootNotFound, resolve_drive_root
from smart_drive.indexer.manager import files_rewritten, sync_index_after_moves

BUSY_APPS_UNKNOWN_NOTE = (
    "  ! Could not read the list of running programs, so open coding agents and IDEs cannot be detected: "
    "quit them before --apply."
)


def sync_index(
    root: str,
    moves: Sequence[Tuple[str, str]],
    relinked: Optional[RelinkReport],
    workspace_sync: Optional[Dict[str, Any]] = None,
    removed: Iterable[str] = (),
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Updates the search index for what just moved, and says on stderr when it could not.

    Returns what `sync_index_after_moves` does: (stats, error).
    """
    stats, error = sync_index_after_moves(
        root, moves, touched=files_rewritten(root, relinked, workspace_sync), removed=removed
    )
    if error:
        sys.stderr.write(
            "Warning: the search index was not updated and may still list the old places "
            f"({error}); run `smart-drive update`\n"
        )
    return stats, error


def _move_key(src: str, dest: str) -> tuple:
    return (os.path.normcase(os.path.abspath(src)), os.path.normcase(os.path.abspath(dest)))


def busy_apps_of(report: Optional[RelinkReport]) -> Tuple[List[str], bool]:
    """Returns (open coding agents and IDEs, whether the list of running programs could not be read).

    Takes them from a relink `report`, or looks at the running programs itself when there is none.
    """
    if report is not None:
        return list(report.busy_apps), bool(getattr(report, "_unreadable_processes", False))
    labels = relink_core._running_agent_labels()
    return sorted(labels or ()), labels is None


def cmd_organize(args: argparse.Namespace) -> int:
    """Handles the `organize` subcommand."""
    try:
        resolved = resolve_drive_root(getattr(args, "root", None))
        root = resolved.path
    except DriveRootNotFound as e:
        sys.stderr.write(f"{e}\n")
        return 2
    zoner = AutoZoner(root)
    apply_mode = bool(getattr(args, "apply", False))

    # 1. Anti-indexing shields: only --apply writes them, a dry run promises to change nothing and only looks
    shields = zoner.ensure_anti_indexing_shields() if apply_mode else verify_anti_indexing_markers(root)

    # 2. Safe Tier 1 Clean only if explicitly requested (--clean)
    clean_summary = None
    cleaned: List[str] = []
    if getattr(args, "clean", False):
        # reclaimed_slack_bytes is worked out at the cluster size this command's plan reports (`cluster_size`)
        detector = JunkDetector(root, max_tier=JunkTier.TIER_1_SAFE, cluster_size=zoner.cluster_size)
        junk_list = detector.find_junk()
        if junk_list:
            guard = SecurityGuard(drive_root=root)
            engine = PurgeEngine(guard, cluster_size=zoner.cluster_size)
            dry_run = not apply_mode
            res = engine.purge_batch(junk_list, dry_run=dry_run)
            cleaned = [item.path for item in junk_list]
            clean_summary = {
                "dry_run": dry_run,
                "purged_count": res.total_succeeded,
                "reclaimed_nominal_bytes": res.nominal_bytes_reclaimed,
                "reclaimed_slack_bytes": res.allocated_bytes_reclaimed,
            }

    # 3. Auto-Zoning Plan
    plan = zoner.generate_plan()
    only_moves = getattr(args, "only_moves", None)
    if only_moves is not None:
        # Callers that showed the user a plan (Smart_Organize) apply exactly that plan: items that
        # appeared, or whose destination changed, since the preview are left where they are.
        confirmed = {_move_key(src, dest) for src, dest in only_moves}
        plan = [a for a in plan if _move_key(a.src_path, a.dest_path) in confirmed]

    if apply_mode:
        apply_res = zoner.apply_plan(plan)
        moves = [(m["src"], m["dest"]) for m in apply_res["moved"]]
        relinked = after_moves(root, moves, "organize")
        inc_res, index_error = sync_index(root, moves, relinked, removed=cleaned)

        busy_apps, busy_apps_unknown = busy_apps_of(relinked)
        if getattr(args, "json", False):
            print(json.dumps({
                "status": "applied",
                "cluster_size": zoner.cluster_size,
                "cluster_size_source": zoner.cluster_size_source,
                "clean": clean_summary,
                "zoning": apply_res,
                "protected_by_system": zoner.protected_by_system,
                "busy_apps": busy_apps,
                "busy_apps_unknown": busy_apps_unknown,
                "relink": relinked.to_dict() if relinked else None,
                "index_update": inc_res,
                **({"index_error": index_error} if index_error else {}),
                "anti_indexing_shields": shields,
            }, indent=2, ensure_ascii=False))
            return 0

        print("✓ Auto-Zoning applied successfully:")
        print(f"  - Moved items: {apply_res['moved_count']}")
        print(f"  - Total bytes relocated: {apply_res['total_bytes_moved']:,} bytes")
        print(f"  - Slack rebalanced: {apply_res['total_slack_rebalanced']:,} bytes")
        for repo in apply_res.get("fsmonitor_stopped", []):
            print(f"  - Stopped the git fsmonitor daemon in {repo} (it would have kept its folder from being moved)")
        if clean_summary:
            print(f"  - Safe Tier 1 cleaned: {clean_summary['purged_count']} files")
        if inc_res:
            print(f"  - Index updated: +{inc_res['added']} ~{inc_res['modified']} -{inc_res['deleted']}")
        for item in zoner.protected_by_system:
            p = item["path"]
            print(f"  Skipped {p} — used by {zoner.describe_protected_by_system(p)}")
        for err_entry in apply_res.get("errors", []):
            print(f"  ✗ Could not move {os.path.basename(err_entry['src'])}: {err_entry['error']}")
        if relinked and (relinked.changed or relinked.warnings or relinked.errors):
            print("Coding agents updated:")
            print_relink(relinked)
        return 0

    # Dry-run mode
    preview = relink([(a.src_path, a.dest_path) for a in plan], root=root, dry_run=True) if plan else None
    busy_apps, busy_apps_unknown = busy_apps_of(preview)
    # Only looks (`git fsmonitor--daemon status`); --apply stops these daemons right before it moves their folders
    fsmonitor_to_stop = watching_repositories([a.src_path for a in plan if a.is_dir]) if plan else []
    # `shields` says what is on the drive now; --apply writes the markers that are not
    shields_to_create = [marker for marker, present in shields.items() if not present]
    if getattr(args, "json", False):
        print(json.dumps({
            "status": "dry_run",
            "cluster_size": zoner.cluster_size,
            "cluster_size_source": zoner.cluster_size_source,
            "clean_preview": clean_summary,
            "planned_actions": [a.to_dict() for a in plan],
            "protected_by_system": zoner.protected_by_system,
            "busy_apps": busy_apps,
            "busy_apps_unknown": busy_apps_unknown,
            "fsmonitor_to_stop": fsmonitor_to_stop,
            "relink_preview": preview.to_dict() if preview else None,
            "anti_indexing_shields": shields,
            "anti_indexing_shields_to_create": shields_to_create,
            "note": "Use --apply to execute relocation."
        }, indent=2, ensure_ascii=False))
        return 0

    print("=== Auto-Zoning Plan (Dry-Run Preview) ===")
    print(f"Root: {root}")
    for item in zoner.protected_by_system:
        p = item["path"]
        print(f"  Skipped {p} — used by {zoner.describe_protected_by_system(p)}")
    if plan:
        for action in plan:
            item_type = "[DIR]" if action.is_dir else "[FILE]"
            print(f"  -> {item_type} {os.path.basename(action.src_path)}")
            print(f"     Taxonomy: {action.target_taxonomy} ({action.reason})")
            print(f"     Destination: {action.dest_path}")
        print(f"\nTotal planned relocations: {len(plan)} items.")
        if preview and (preview.changed or preview.warnings or preview.errors or preview.busy_apps):
            print("Coding agents that will follow these moves:")
            print_relink(preview)
        if busy_apps_unknown:
            print(BUSY_APPS_UNKNOWN_NOTE)
        if fsmonitor_to_stop:
            print("Git fsmonitor daemons that will be stopped first (each would keep its folder from being moved):")
            for repo in fsmonitor_to_stop:
                print(f"  {repo}")
        if shields_to_create:
            print(f"Anti-indexing markers that --apply will create: {', '.join(shields_to_create)}")
        print("Run with --apply to execute the relocation safely.")
    else:
        print("  ✓ No loose or unorganized items detected. SSD taxonomy is already well-organized!")
        if shields_to_create:
            print(f"Anti-indexing markers that --apply will create: {', '.join(shields_to_create)}")
    return 0
