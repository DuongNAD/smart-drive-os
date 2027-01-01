"""smart_drive.cli.cmd_bloat - CLI Handler for Dev-Artifact Bloat Scanner & Safe Clean."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

from smart_drive.core.bloat_scanner import BLOAT_KINDS, BloatScanner, purge_bloat
from smart_drive.core.fsinfo import cluster_size_text
from smart_drive.core.quoting import quoted_path
from smart_drive.core.root import DriveRootNotFound, resolve_drive_root
from smart_drive.core.target_compress import DEFAULT_IDLE_DAYS, compress_targets, unsupported_reason
from smart_drive.indexer.manager import sync_index_after_moves


def _fmt_size(num_bytes: int) -> str:
    if num_bytes >= 1024 ** 3:
        return f"{num_bytes / (1024 ** 3):.2f} GB"
    if num_bytes >= 1024 ** 2:
        return f"{num_bytes / (1024 ** 2):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def _same_scope(args: argparse.Namespace, root: str, start_dir: Optional[str]) -> str:
    """`smart-drive bloat` with the drive, the folder and the filters of this run, for the commands it prints.

    They get copied as they stand, and one of them deletes for good: whatever narrowed the preview and is missing there
    makes it delete more than the user has seen.
    """
    parts = ["smart-drive bloat"]
    if start_dir:
        parts.append(quoted_path(start_dir))
    parts.append(f"--root {quoted_path(root)}")
    if getattr(args, "kind", None):
        parts.append("--kind " + ",".join(k.strip().lower() for k in str(args.kind).split(",") if k.strip()))
    filters = {"--min-mb": getattr(args, "min_mb", None) or None, "--older-than": getattr(args, "older_than", None)}
    for option, value in filters.items():
        if value is not None:
            text = str(value)
            parts.append(f"{option} {text[:-2] if text.endswith('.0') else text}")
    return " ".join(parts)


def _print_compression(done: Dict[str, Any], command: str) -> None:
    for item in done["skipped"]:
        print(f"  kept       {item['rel_path']}: {item['detail']}")
    for item in done["items"]:
        status = item.get("status")
        if status is None:
            print(f"  would compress {_fmt_size(item['before_bytes']):>10}  {item['rel_path']}")
        elif status == "COMPRESSED":
            print(
                f"  compressed {_fmt_size(item['before_bytes'])} -> {_fmt_size(item['after_bytes'])} "
                f"in {item['seconds']:g}s  {item['rel_path']}"
            )
        else:
            print(f"  {status.lower():<10} {item['rel_path']}: {item['detail']}")
    if done["dry_run"]:
        print(f"[DRY RUN] Would compress {done['planned_count']} folder(s) that take {_fmt_size(done['planned_bytes'])}.")
        if done["planned_count"]:
            print("To compress them (nothing is deleted and cargo rebuilds nothing), run:")
            print(f"  {command} --compress --apply")
    else:
        print(f"Saved {_fmt_size(done['saved_bytes'])} in {done['compressed_count']} folder(s), failed {done['failed_count']}.")


def cmd_bloat(args: argparse.Namespace) -> int:
    """Subcommand handler for `smart-drive bloat`."""
    try:
        resolved = resolve_drive_root(getattr(args, "root", None))
        root = resolved.path
    except DriveRootNotFound as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    raw_kind = getattr(args, "kind", None)
    kinds: Optional[List[str]] = None
    if raw_kind:
        kinds = [k.strip().lower() for k in str(raw_kind).split(",") if k.strip()]
        invalid = [k for k in kinds if k not in BLOAT_KINDS]
        if invalid:
            sys.stderr.write(f"Unknown bloat kind(s): {', '.join(invalid)}. Valid: {', '.join(BLOAT_KINDS)}\n")
            return 2

    min_mb = float(getattr(args, "min_mb", 0.0) or 0.0)
    min_physical_bytes = max(0, int(min_mb * 1024 * 1024))
    want_clean = bool(getattr(args, "clean", False))
    want_compress = bool(getattr(args, "compress", False))
    apply_mode = bool(getattr(args, "apply", False))
    as_json = bool(getattr(args, "json", False))

    older_than = getattr(args, "older_than", None)
    if want_compress:
        if want_clean or (kinds is not None and kinds != ["rust-target"]):
            sys.stderr.write("--compress works on Rust target folders, without --clean\n")
            return 2
        kinds = ["rust-target"]
        older_than = DEFAULT_IDLE_DAYS if older_than is None else older_than

    start_dir: Optional[str] = getattr(args, "path", None)
    if start_dir:
        start_dir = os.path.abspath(start_dir if os.path.isabs(start_dir) else os.path.join(root, start_dir))
        if not os.path.isdir(start_dir):
            sys.stderr.write(f"No such folder: {start_dir}\n")
            return 2

    try:
        scanner = BloatScanner(
            root,
            kinds=kinds,
            min_physical_bytes=min_physical_bytes,
            min_idle_days=float(older_than or 0.0),
            start_dir=start_dir,
        )
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    if want_compress:
        unsupported = unsupported_reason(scanner.fs_info)
        if unsupported:
            sys.stderr.write(f"{unsupported}\n")
            return 2
        done = compress_targets(scanner.scan(), scanner.fs_info, dry_run=not apply_mode)
        if as_json:
            print(json.dumps(done, indent=2, ensure_ascii=False))
        else:
            _print_compression(done, _same_scope(args, root, start_dir))
        return 1 if done.get("failed_count") else 0
    report = scanner.scan()

    clean_result: Optional[Dict[str, Any]] = None
    if want_clean:
        clean_result = purge_bloat(report, root=root, dry_run=not apply_mode)
        report["clean"] = clean_result
        gone = [os.path.join(root, r["rel_path"]) for r in clean_result.get("results", []) if r["status"] == "DELETED"]
        if gone:
            _, index_error = sync_index_after_moves(root, [], removed=gone)
            if index_error:
                sys.stderr.write(
                    f"Warning: the search index still lists the deleted files ({index_error}); run `smart-drive update`\n"
                )

    if as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        if clean_result and not clean_result.get("dry_run", True):
            return 1 if clean_result.get("failed_count", 0) > 0 else 0
        return 0

    cluster_lbl = cluster_size_text(int(report["cluster_size"]))
    summary = report["summary"]
    findings = report["findings"]
    worktrees = report["linked_worktrees"]

    print(f"\nSmartDrive-OS Dev-Artifact Bloat Report: {report['scanned']}")
    print(f"Filesystem: {report['filesystem']['display_name']} (cluster {cluster_lbl})")
    print("-" * 86)

    if not findings:
        print("No matching dev-artifact bloat trees found.")
    else:
        print(f"{'Kind':<16} {'Physical':>10} {'Logical':>10} {'Slack':>7} {'Idle':>6} {'Status':<22} Path")
        print("-" * 86)
        for item in findings:
            status = "RECLAIMABLE" if item["reclaimable"] else f"BLOCKED:{item['blocked_reason']}"
            print(
                f"{item['kind']:<16} "
                f"{_fmt_size(item['total_physical_bytes']):>10} "
                f"{_fmt_size(item['nominal_bytes']):>10} "
                f"{item['slack_percentage']:>6.1f}% "
                f"{'?' if item['idle_days'] is None else str(item['idle_days']) + 'd':>6} "
                f"{status:<22} "
                f"{item['rel_path']}"
            )
        print("-" * 86)
        print(
            f"Total: {summary['total_findings']} item(s) | "
            f"Physical: {_fmt_size(summary['total_physical_bytes'])} "
            f"(Logical: {_fmt_size(summary['total_nominal_bytes'])}, "
            f"Dir clusters: {_fmt_size(summary['total_dir_allocated_bytes'])})"
        )
        print(
            f"Reclaimable: {summary['reclaimable_count']} item(s), "
            f"{_fmt_size(summary['reclaimable_physical_bytes'])} | "
            f"Blocked: {summary['blocked_count']} item(s)"
        )

    if worktrees:
        print(f"\nLinked Git Worktrees ({len(worktrees)} found, advisory only):")
        for wt in worktrees:
            dirty_tag = "not checked" if wt["is_dirty"] is None else "DIRTY" if wt["is_dirty"] else "clean"
            art_tag = " [has build artifacts]" if wt["has_build_artifacts"] else ""
            print(f"  - [{dirty_tag}] {wt['rel_path']} ({wt['branch']}){art_tag}")

    if clean_result is not None:
        if clean_result.get("dry_run", True):
            print(
                f"\n[DRY RUN] Would remove {clean_result['planned_count']} reclaimable item(s) "
                f"({_fmt_size(clean_result['reclaimable_physical_bytes'])}), "
                f"skipping {clean_result['skipped_blocked']} blocked item(s)."
            )
            if clean_result["planned_count"]:
                print("To delete them permanently, run:")
                print(f"  {_same_scope(args, root, start_dir)} --clean --apply")
        else:
            print(
                f"\nApplied: Deleted {clean_result['deleted_count']} item(s), "
                f"reclaimed {_fmt_size(clean_result['reclaimed_physical_bytes'])}, "
                f"failed {clean_result['failed_count']}, skipped {clean_result['skipped_blocked']}."
            )
            return 1 if clean_result["failed_count"] > 0 else 0
    elif summary["reclaimable_count"] > 0:
        print("\nTo preview what a cleanup would delete, run:")
        print(f"  {_same_scope(args, root, start_dir)} --clean")

    return 0


__all__ = ["cmd_bloat"]
