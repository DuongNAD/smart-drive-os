"""smart_drive.cli.main - Unified CLI Dispatcher for SmartDrive-OS.

Autonomous drive management and high-speed search suite for Kingston XS2000 SSD.
Provides subcommands:
- init: Initialize workspace with preset profile, taxonomies, shields, and manifests.
- status: Inspect SSD mount, geometry, shields, and taxonomies.
- audit: Storage breakdown and cluster slack metrics at the drive's real cluster size.
- clean: Detect and safely purge system junk (mandatory dry-run safeguard).
- search: Sub-10ms multi-criteria search and query parsing.
- organize: Autonomous drive auto-zoning, cleaning & rebalancing.
- sentinel: 1-touch SSD self-healing and Git repository status (alias: agent-check).
- mcp: Zero-dependency JSON-RPC 2.0 stdio MCP server.
- mcp-config: Multi-IDE MCP configuration registrar.
- setup: One command that fetches the MCP ecosystem and registers it with your coding agents.
- dup: 3-phase SHA-256 duplicate file detection.
- index: Full SQLite FTS5 search index creation.
- update: Fast incremental search index synchronization.
- snapshot: Point-in-time snapshot creation, listing, and SHA-256 verification.
- backup: Safe incremental backup to target directory or drive.
- repos: Duplicate git clones in one place, and sync state of portable-SSD mirrors (read-only).
- relink: Rewrite project and MCP server paths remembered by coding agents after folders move.
- doctor: Read-only, offline environment report for bug reports (--report prints Markdown to paste into an issue).
- projects: Inspect and organize projects in 03_Development_Projects across lifecycle zones.
- stage: Transition a project to a new lifecycle stage (active, incubator, mcp, hackathon, archive).
- move: Move or rename one file or folder with everything that points at it (dry-run default, --apply).
- bloat: Scan dev-artifact bloat (Cargo target, node_modules, vendor, .venv, web caches, toolchain docs) and reclaim safely.
- shield: Audit and configure persistent NTFS build-cache redirection to prevent large-cluster exFAT bloat.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from typing import Any, Dict, List, Optional

# Configure UTF-8 encoding on Windows consoles
if sys.platform == "win32":
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

from smart_drive.cli.cmd_audit import cmd_audit
from smart_drive.cli.cmd_backup import cmd_backup
from smart_drive.cli.cmd_bloat import cmd_bloat
from smart_drive.cli.cmd_checkup import cmd_checkup
from smart_drive.cli.cmd_classify import cmd_classify
from smart_drive.cli.cmd_clean import cmd_clean
from smart_drive.cli.cmd_doctor import cmd_doctor
from smart_drive.cli.cmd_gitignore import cmd_gitignore
from smart_drive.cli.cmd_health import cmd_health
from smart_drive.cli.cmd_init import cmd_init
from smart_drive.cli.cmd_mcp import cmd_mcp
from smart_drive.cli.cmd_mcp_config import cmd_mcp_config
from smart_drive.cli.cmd_offload import cmd_offload
from smart_drive.cli.cmd_move import cmd_move
from smart_drive.cli.cmd_organize import cmd_organize
from smart_drive.cli.cmd_path_check import cmd_path_check
from smart_drive.cli.cmd_paths import cmd_paths
from smart_drive.cli.cmd_projects import cmd_projects, cmd_stage
from smart_drive.cli.cmd_relink import cmd_relink
from smart_drive.cli.cmd_repos import cmd_repos
from smart_drive.cli.cmd_search import cmd_search
from smart_drive.cli.cmd_sentinel import cmd_sentinel
from smart_drive.cli.cmd_setup import cmd_setup
from smart_drive.cli.cmd_shield import cmd_shield
from smart_drive.cli.cmd_snapshot import cmd_snapshot
from smart_drive.cli.cmd_status import cmd_status
from smart_drive.cli.cmd_undo import cmd_undo
from smart_drive.core.duplicates import DuplicateDetector
from smart_drive.core.fsinfo import cluster_size_text, detect_filesystem, slack_cluster
from smart_drive.core.root import DriveRootNotFound, resolve_drive_root
from smart_drive.indexer.db import DatabaseManager
from smart_drive.indexer.excludes import ExcludeRuleError, change_rules
from smart_drive.indexer.manager import IndexManager
from smart_drive.mcp.proxy import SmartDriveProxy


def get_default_db_path(root: str) -> str:
    """Default location for the SQLite search database."""
    new_path = os.path.join(root, ".smart_drive", "index.db")
    if os.path.exists(new_path):
        return new_path
    legacy_path = os.path.join(root, ".smart_drive_manager", "index.db")
    if os.path.exists(legacy_path):
        return legacy_path
    return new_path


def _print_dup_progress(info: Dict[str, Any]) -> None:
    """One progress line on stderr (the detector sends one every ~2 s); stdout stays the report, JSON with --json."""
    if info["phase"] == "scan":
        text = (
            f"scanning: {info['files_scanned']:,} files in {info['folders_scanned']:,} folders, "
            f"{info['size_candidate_files']:,} share their size with another file"
        )
    elif info["phase"] == "partial":
        done = info["files_partially_hashed"]
        text = f"comparing the start and end of same-size files: {done:,} of {info['hash_total']:,}"
    else:
        text = f"hashing the files that still match: {info['files_fully_hashed']:,} of {info['hash_total']:,}"
    print(f"dup: {text}", file=sys.stderr, flush=True)


def cmd_dup(args: argparse.Namespace) -> int:
    """Handles the `dup` subcommand."""
    try:
        resolved = resolve_drive_root(getattr(args, "root", None))
        root = resolved.path
    except DriveRootNotFound as e:
        sys.stderr.write(f"{e}\n")
        return 2

    # Slack is modelled at the volume's real allocation unit (as `audit` does), 512 KB exFAT when it cannot be read
    real_cluster, cluster_size_source = slack_cluster(detect_filesystem(root))
    detector = DuplicateDetector(
        root, cluster_size=real_cluster, min_size=getattr(args, "min_size", 0) or 0, progress=_print_dup_progress
    )
    plan = detector.generate_reclamation_plan()
    plan["cluster_size_source"] = cluster_size_source

    if getattr(args, "json", False):
        print(json.dumps(plan, indent=2, ensure_ascii=False))
        return 0

    groups = plan.get("duplicate_groups", [])
    print(f"\nDuplicate File Analysis for: {root}")
    print(f"Found {plan.get('duplicate_group_count', 0)} duplicate groups ({plan.get('duplicate_file_count', 0)} files)")
    print(f"Reclaimable Logical Space: {plan.get('total_reclaimable_bytes', 0) / (1024*1024):.2f} MB")
    cluster = plan.get("cluster_size", real_cluster)
    slack_mb = plan.get("total_reclaimable_slack", 0) / (1024 * 1024)
    print(f"Reclaimable Cluster Slack: {slack_mb:.2f} MB (at {cluster_size_text(cluster)} clusters)")
    print(
        f"Scanned {plan.get('files_scanned', 0):,} files in {plan.get('folders_scanned', 0):,} folders "
        f"in {plan.get('elapsed_seconds', 0):.1f} s; not entered: {plan.get('skipped_dependency_dirs', 0):,} "
        f"dependency/cache folders, {plan.get('skipped_protected_dirs', 0):,} folders used by Windows or installed apps"
    )
    print("-" * 70)

    for i, g in enumerate(groups[:15], 1):
        sz = g["size"]
        print(f"Group #{i} ({sz:,} B each, {len(g['files'])} copies, SHA: {g['hash'][:12]}...):")
        for f in g["files"]:
            print(f"  - {os.path.relpath(f, root)}")
        print()

    if len(groups) > 15:
        print(f"... and {len(groups) - 15} more duplicate groups.")

    return 0


def cmd_index(args: argparse.Namespace) -> int:
    """Handles the `index` subcommand."""
    try:
        resolved = resolve_drive_root(getattr(args, "root", None))
        root = resolved.path
    except DriveRootNotFound as e:
        sys.stderr.write(f"{e}\n")
        return 2

    db_path = getattr(args, "db", None) or get_default_db_path(root)
    db_path = os.path.abspath(db_path)

    if not _keep_exclude_options(root, args):
        return 1

    print(f"Building FTS5 search index for: {root}")
    print(f"Database target: {db_path}")

    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    db = DatabaseManager(db_path)
    try:
        db.initialize_schema()
        mgr = IndexManager(db, root)
        stats = mgr.full_index(batch_size=getattr(args, "batch", 500) or 500)
    finally:
        db.close()
    _print_exclude_rules(mgr)
    print(f"✓ Indexed {stats.indexed_files:,} files in {stats.elapsed_seconds:.2f}s ({stats.throughput_fps:,.1f} files/sec).")
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    """Handles the `update` subcommand."""
    try:
        resolved = resolve_drive_root(getattr(args, "root", None))
        root = resolved.path
    except DriveRootNotFound as e:
        sys.stderr.write(f"{e}\n")
        return 2

    target_dir: Optional[str] = getattr(args, "path", None)
    if target_dir and (getattr(args, "exclude", None) or getattr(args, "include", None)):
        sys.stderr.write("Error: --exclude and --include change the whole index; run them without a path\n")
        return 2
    if target_dir:
        if os.path.isabs(target_dir):
            target_full = os.path.abspath(target_dir)
        else:
            target_full = os.path.abspath(os.path.join(root, target_dir))

        real_root = os.path.realpath(root)
        real_target = os.path.realpath(target_full)
        try:
            if os.path.commonpath([real_root, real_target]) != real_root:
                sys.stderr.write(f"Error: Path '{target_dir}' escapes drive root '{root}'\n")
                return 1
        except ValueError:
            sys.stderr.write(f"Error: Path '{target_dir}' escapes drive root '{root}'\n")
            return 1
    else:
        target_full = None

    db_path = getattr(args, "db", None) or get_default_db_path(root)
    db_path = os.path.abspath(db_path)

    if not os.path.exists(db_path):
        sys.stderr.write(f"Error: Database file not found at '{db_path}'. Please run 'index' first.\n")
        return 1

    if not _keep_exclude_options(root, args):
        return 1

    db = DatabaseManager(db_path)
    try:
        mgr = IndexManager(db, root)
        inc = mgr.incremental_update(directory=target_full)
        left_out = mgr.why_left_out(target_full) if target_full else None
    finally:
        db.close()

    if getattr(args, "quiet", False):
        return 0
    if left_out is not None:
        sys.stderr.write(
            f"Note: '{target_dir}' is left out of the index by '{left_out}'; "
            f"`smart-drive update --include \"{left_out}\"` changes that.\n"
        )

    if getattr(args, "json", False):
        print(json.dumps(dataclasses.asdict(inc), indent=2))
        return 0

    print(f"✓ Incremental sync completed in {inc.elapsed_seconds:.2f}s:")
    print(f"  + Added:     {inc.added:,}")
    print(f"  ~ Modified:  {inc.modified:,}")
    print(f"  - Deleted:   {inc.deleted:,}")
    print(f"  = Unchanged: {inc.unchanged:,}")
    _print_exclude_rules(mgr)
    return 0


def _print_exclude_rules(mgr: IndexManager) -> None:
    """Says which folders this drive leaves out of the index besides the defaults."""
    if mgr.excludes.rules:
        print(f"  Left out besides the defaults (! = indexed after all): {', '.join(mgr.excludes.rules)}")


def _add_exclude_options(parser: argparse.ArgumentParser) -> None:
    """The options of `index` and `update` that choose which folders the index leaves out."""
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="FOLDER",
        help="Leave a folder out of the index, now and in later runs: a name (node_modules), a pattern (*-wt) or a path "
             "from the drive root. Repeatable",
    )
    parser.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="FOLDER",
        help="Index a folder that --exclude or a default (such as Downloads) leaves out. Repeatable",
    )


def _keep_exclude_options(root: str, args: argparse.Namespace) -> bool:
    """Remembers --exclude and --include for the drive. False, with the reason on stderr, when that failed."""
    exclude, include = getattr(args, "exclude", None) or [], getattr(args, "include", None) or []
    if not exclude and not include:
        return True
    try:
        change_rules(root, exclude=exclude, include=include)
    except (ExcludeRuleError, OSError) as err:
        sys.stderr.write(f"Error: the folders to leave out were not changed: {err}\n")
        return False
    return True


def build_parser() -> argparse.ArgumentParser:
    """Constructs the top-level argument parser and subparsers."""
    parser = argparse.ArgumentParser(
        prog="smart-drive",
        description="SmartDrive-OS: Unified Autonomous Drive Management Suite (exFAT 512KB).",
    )
    subparsers = parser.add_subparsers(dest="subcommand", help="Available subcommands")

    # 1. init
    p_init = subparsers.add_parser("init", help="Initialize SSD workspace with taxonomies, shields, and manifests")
    p_init.add_argument("path", nargs="?", default=None, help="Target directory to initialize")
    p_init.add_argument("--root", help="Alias for target directory")
    p_init.add_argument(
        "--profile",
        default="general-workspace",
        choices=["general-workspace", "ai-developer", "data-science", "internal-developer-vault", "workstation-hybrid"],
        help="Preset profile configuration",
    )
    p_init.add_argument("--force", action="store_true", help="Force overwrite existing manifests")
    p_init.add_argument("--json", action="store_true", help="Output initialization report in JSON")

    # 2. status
    p_status = subparsers.add_parser("status", help="Inspect SSD mount status, geometry, and taxonomies")
    p_status.add_argument("--root", help="Root directory of the SSD")
    p_status.add_argument("--json", action="store_true", help="Output status in JSON format")

    # 3. audit
    p_audit = subparsers.add_parser("audit", help="Storage breakdown & cluster slack audit at the volume's real cluster size")
    p_audit.add_argument("--root", help="Root directory of the SSD")
    p_audit.add_argument("--json", action="store_true", help="Output audit report in JSON format")
    p_audit.add_argument("--markdown", action="store_true", help="Output audit report in Markdown format")
    p_audit.add_argument(
        "--html",
        nargs="?",
        const=True,
        default=None,
        metavar="FILE",
        help="Export a self-contained HTML treemap report (default: <root>/.smart_drive/reports/audit.html)",
    )
    p_audit.add_argument("--export", help="Save output to specified file path")

    # 4. clean
    p_clean = subparsers.add_parser("clean", help="Detect and safely purge system junk")
    p_clean.add_argument("--root", help="Root directory of the SSD")
    p_clean.add_argument("--dry-run", action="store_true", default=True, help="Simulate cleaning without deleting (default)")
    p_clean.add_argument("--apply", action="store_true", help="Execute deletion/quarantine of detected junk")
    p_clean.add_argument("--no-quarantine", action="store_true", help="Permanently delete items instead of moving to quarantine")
    p_clean.add_argument("--list-quarantine", action="store_true", help="List quarantine batches in .smart_drive/quarantine")
    p_clean.add_argument("--restore", metavar="BATCH", help="Restore a quarantine batch by ID or 'latest' without overwriting")
    p_clean.add_argument("--purge-quarantine", action="store_true", help="Preview (or with --apply permanently delete) quarantine batches older than --older-than days (default 30)")
    p_clean.add_argument("--older-than", type=float, default=None, metavar="DAYS", help="With --purge-quarantine: only batches older than DAYS days (default: 30; 0 purges every batch)")
    p_clean_tier = p_clean.add_mutually_exclusive_group()
    p_clean_tier.add_argument("--tier", type=int, default=1, choices=[1, 2, 3], help="Junk tier severity (1=Safe, 2=Caches, 3=Dumps)")
    p_clean_tier.add_argument("--only-tier", type=int, default=None, choices=[1, 2, 3], help="Only this junk tier (e.g. --only-tier 3 quarantines temp files and dumps without deleting Tier 1-2 junk)")
    p_clean.add_argument("--log", help="Path to export JSON audit log")
    p_clean.add_argument("--json", action="store_true", help="Output junk report in JSON format")

    # 5. search
    p_search = subparsers.add_parser("search", help="Instant sub-10ms multi-criteria search")
    p_search.add_argument("query", nargs="?", default="", help="Query keyword or syntax (e.g. ext:pdf size:>10MB)")
    p_search.add_argument("--db", help="Path to SQLite index database file")
    p_search.add_argument("--root", help="Drive root directory")
    p_search.add_argument("--ext", help="Filter by file extension(s), comma-separated")
    p_search.add_argument("--size", help="Filter by size expression (e.g. >10MB, <1KB, 0)")
    p_search.add_argument("--category", help="Filter by category (Code, AI Models, Books/Learning, Docs, Media, Archives)")
    p_search.add_argument("--kind", choices=["slide", "lesson", "fact", "source", "module", "capture", "outline", "research", "error", "learning"], help="Filter by learning chunk kind")
    p_search.add_argument("--content", action="store_true", help="Search content chunks of indexed learning files")
    p_search.add_argument("--dir", help="Filter by directory substring")
    p_search.add_argument("--limit", type=int, default=100, help="Maximum number of results to display")
    p_search.add_argument("--json", action="store_true", help="Output matches in JSON format")
    p_search.add_argument("--csv", action="store_true", help="Output matches in CSV format")

    # 6. organize
    p_org = subparsers.add_parser("organize", help="Autonomous drive auto-zoning, cleaning & rebalancing")
    p_org.add_argument("--root", help="Root directory of the SSD")
    p_org.add_argument("--dry-run", action="store_true", help="Simulate organization without moving files (default)")
    p_org.add_argument("--apply", action="store_true", help="Execute file relocation and index update")
    p_org.add_argument("--clean", action="store_true", help="Also scan and purge Tier 1 safe system junk")
    p_org.add_argument("--json", action="store_true", help="Output zoning plan or result in JSON format")

    # 7. sentinel & agent-check
    for cmd_name in ["sentinel", "agent-check"]:
        p_check = subparsers.add_parser(
            cmd_name,
            aliases=["agent_check"] if cmd_name == "agent-check" else [],
            help="1-touch SSD self-healing & health verification for AI agents",
        )
        p_check.add_argument("--drive-root", "--root", dest="root", default=None, help="Root directory of the SSD")
        p_check.add_argument("--json", action="store_true", help="Output health report in structured JSON format")
        p_check.add_argument("--auto-heal", action="store_true", default=True, help="Auto-heal missing anti-indexing shields (default)")
        p_check.add_argument("--no-heal", action="store_false", dest="auto_heal", help="Disable automatic shield healing")

    # 8. mcp
    p_mcp = subparsers.add_parser("mcp", help="Run JSON-RPC 2.0 stdio MCP server for AI Coding Agents")
    p_mcp.add_argument(
        "action",
        nargs="?",
        default="serve",
        choices=["serve", "register"],
        help="Action: 'serve' to run MCP stdio server (default), 'register' to register in AI IDE configs",
    )
    p_mcp.add_argument("--root", help="Root directory of the SSD")
    p_mcp.add_argument("--auth-token", help="Shared secret authentication token for MCP server")
    p_mcp.add_argument(
        "--require-auth",
        action="store_true",
        default=None,
        help="Explicitly require authentication for MCP server",
    )
    p_mcp.add_argument(
        "--no-require-auth",
        action="store_false",
        dest="require_auth",
        help="Explicitly disable authentication requirement for MCP server",
    )
    p_mcp.add_argument("--target-dir", help="Target project directory to write local .mcp.json")
    p_mcp.add_argument("--antigravity", action="store_true", help="Register only for Antigravity")
    p_mcp.add_argument("--claude", action="store_true", help="Register only for Claude Desktop")
    p_mcp.add_argument("--cursor", action="store_true", help="Register only for Cursor")
    p_mcp.add_argument("--codex", action="store_true", help="Register only for OpenAI Codex / Cursor")
    p_mcp.add_argument("--windsurf", action="store_true", help="Register only for Windsurf")
    p_mcp.add_argument("--workspace", action="store_true", help="Register local workspace .mcp.json")
    p_mcp.add_argument("--all", action="store_true", help="Register for all supported AI agents")
    p_mcp.add_argument("--json", action="store_true", help="Output registration results in JSON")

    # 9. mcp-config
    p_mcp_cfg = subparsers.add_parser("mcp-config", help="Register SmartDrive MCP server in AI IDE configurations")
    p_mcp_cfg.add_argument("--target-dir", help="Target project directory to write local .mcp.json")
    p_mcp_cfg.add_argument("--antigravity", action="store_true", help="Register only for Antigravity")
    p_mcp_cfg.add_argument("--claude", action="store_true", help="Register only for Claude Desktop")
    p_mcp_cfg.add_argument("--cursor", action="store_true", help="Register only for Cursor")
    p_mcp_cfg.add_argument("--codex", action="store_true", help="Register only for OpenAI Codex / Cursor")
    p_mcp_cfg.add_argument("--windsurf", action="store_true", help="Register only for Windsurf")
    p_mcp_cfg.add_argument("--workspace", action="store_true", help="Register local workspace .mcp.json")
    p_mcp_cfg.add_argument("--all", action="store_true", help="Register for all supported AI agents")
    p_mcp_cfg.add_argument("--json", action="store_true", help="Output registration results in JSON")

    # 10. dup
    p_dup = subparsers.add_parser("dup", help="3-Phase SHA-256 duplicate detection")
    p_dup.add_argument("--root", help="Root directory of the SSD")
    p_dup.add_argument("--json", action="store_true", help="Output duplicate groups in JSON format")
    p_dup.add_argument(
        "--min-size",
        type=int,
        default=0,
        metavar="BYTES",
        help="Ignore files smaller than BYTES (default 0: every file, empty ones included)",
    )

    # 11. index
    p_idx = subparsers.add_parser("index", help="Build SQLite FTS5 search index")
    p_idx.add_argument("--root", help="Root directory of the SSD")
    p_idx.add_argument("--db", help="Path to SQLite index database file")
    p_idx.add_argument("--batch", type=int, default=500, help="Batch commit size (default: 500)")
    _add_exclude_options(p_idx)

    # 12. update
    p_upd = subparsers.add_parser("update", help="Incremental mtime/size search index synchronization")
    p_upd.add_argument("path", nargs="?", default=None, help="Optional directory path within drive root to sync")
    p_upd.add_argument("--root", help="Root directory of the SSD")
    p_upd.add_argument("--db", help="Path to SQLite index database file")
    _add_exclude_options(p_upd)
    p_upd.add_argument("--quiet", "-q", action="store_true", help="Suppress output on success (exit 0)")
    p_upd.add_argument("--json", action="store_true", help="Output update stats in JSON format")

    # 13. snapshot
    p_snap = subparsers.add_parser(
        "snapshot",
        help="Point-in-time snapshot creation, listing, and SHA-256 verification",
    )
    p_snap.add_argument("--root", help="Root directory of the SSD")
    p_snap.add_argument("--json", action="store_true", help="Output results in JSON format")

    snap_sub = p_snap.add_subparsers(dest="action", help="Snapshot action (create, list, verify)")

    # --root and --json work both before and after the action. The action parsers repeat them with
    # default=SUPPRESS: otherwise argparse overwrites the value given before the action with the
    # default, and `snapshot --root /Volumes/X create` silently worked on whatever drive it found.

    # snapshot create
    p_sc = snap_sub.add_parser("create", help="Create a point-in-time snapshot with streaming SHA-256")
    p_sc.add_argument("name", nargs="?", default=None, help="Snapshot identifier name (optional)")
    p_sc.add_argument("--root", default=argparse.SUPPRESS, help="Root directory of the SSD")
    p_sc.add_argument("--partitions", help="Comma-separated list of partitions to snapshot")
    p_sc.add_argument(
        "--include-hidden",
        action="store_true",
        help="Also snapshot hidden folders such as .git and .github (left out by default)",
    )
    p_sc.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output manifest in JSON format")

    # snapshot list
    p_sl = snap_sub.add_parser("list", help="List all stored snapshots")
    p_sl.add_argument("--root", default=argparse.SUPPRESS, help="Root directory of the SSD")
    p_sl.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output snapshot list in JSON format")

    # snapshot verify
    p_sv = snap_sub.add_parser("verify", help="Verify data integrity of files against snapshot manifest")
    p_sv.add_argument("name", help="Snapshot identifier name to verify")
    p_sv.add_argument("--root", default=argparse.SUPPRESS, help="Root directory of the SSD")
    p_sv.add_argument("--no-untracked", action="store_true", help="Do not check for untracked files")
    p_sv.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output verification report in JSON format")

    # 14. backup
    p_bak = subparsers.add_parser(
        "backup",
        help="Safe incremental backup to target directory or drive",
    )
    p_bak.add_argument("--target", required=True, help="Destination directory path for backup")
    p_bak.add_argument("--root", help="Root directory of the SSD")
    p_bak.add_argument("--partitions", help="Comma-separated list of partitions to backup")
    p_bak.add_argument("--dry-run", action="store_true", help="Simulate backup without copying files")
    p_bak.add_argument("--no-skip-junk", action="store_true", help="Include junk files in backup")
    p_bak.add_argument("--hash", action="store_true", help="Use SHA-256 checksum comparison instead of size/mtime")
    p_bak.add_argument(
        "--include-hidden",
        action="store_true",
        help="Also back up hidden folders such as .git and .github (left out by default)",
    )
    p_bak.add_argument("--json", action="store_true", help="Output backup report in JSON format")

    # 15. classify
    p_cls = subparsers.add_parser(
        "classify",
        help="Deep file format recognition, taxonomy auto-tagging, and safe relocation of the loose files in a folder",
    )
    p_cls.add_argument(
        "path",
        nargs="?",
        default=None,
        help=(
            "Target file or directory to inspect/classify. Nothing is sorted in or around an app, library or project "
            "folder (or one the system uses), however it is named here; only the drive root itself is exempt"
        ),
    )
    p_cls.add_argument("--root", help="Root directory of the SSD / workspace")
    p_cls.add_argument("--suggest", action="store_true", help="Display classification recommendations (default)")
    p_cls.add_argument("--dry-run", action="store_true", help="Simulate relocation and collision handling without moving files")
    p_cls.add_argument("--apply", action="store_true", help="Safely move files into recommended taxonomy directories")
    p_cls.add_argument("--json", action="store_true", help="Output classification report in JSON format")
    p_cls_scope = p_cls.add_mutually_exclusive_group()
    p_cls_scope.add_argument(
        "--recursive",
        action="store_true",
        help=(
            "Also look inside subfolders (default: only the files directly in the scanned folder). "
            "App, library and project folders (programs, launcher scripts, manifests, .git) and the folders "
            "holding a program folder are kept whole and listed as skipped_bundles, so a document tree "
            "with an installer subfolder is skipped"
        ),
    )
    p_cls_scope.add_argument(
        "--no-recursive",
        action="store_true",
        help="Only the files directly in the scanned folder; this is the default, kept for older scripts",
    )

    # 16. offload
    p_off = subparsers.add_parser(
        "offload",
        help="C-Drive developer cache discovery and transactional NTFS junction offloading",
    )
    p_off.add_argument("--scan", "-s", action="store_true", help="Scan C-drive for known heavy developer and AI caches")
    p_off.add_argument("--move", "-m", help="Name of cache to offload to secondary drive (e.g. huggingface, uv, ollama)")
    p_off.add_argument("--target", "-t", help="Target secondary drive or directory (e.g. 'D:', 'D:\\', or path)")
    p_off.add_argument("--revert", "-r", help="Name of cache to revert back to native C-drive directory")
    p_off.add_argument("--dry-run", action="store_true", help="Simulate offload/revert operation without moving files")
    p_off.add_argument("--force", "-f", action="store_true", help="Force offload even if warnings or running processes exist")
    p_off.add_argument(
        "--wait",
        nargs="?",
        const=30.0,
        default=None,
        type=float,
        metavar="MINUTES",
        help="Wait up to MINUTES (default: 30) for blocking cache applications to close before offloading",
    )
    p_off.add_argument("--json", action="store_true", help="Output results in JSON format")

    # 17. health
    p_health = subparsers.add_parser(
        "health",
        help="SSD health, TRIM verification, partition geometry, and storage utilization monitor",
    )
    p_health.add_argument("drive", nargs="?", default=None, help="Target drive letter (e.g. 'D:', 'D:\\', or path)")
    p_health.add_argument("--root", help="Alias for target drive root")
    p_health.add_argument("--json", action="store_true", help="Output health report in structured JSON format")

    # 18. repos
    p_repos = subparsers.add_parser(
        "repos",
        help="Find duplicate git clones and check portable-SSD mirrors (read-only)",
    )
    p_repos.add_argument(
        "paths",
        nargs="*",
        help="Folders to scan (default: the SSD, your home folder and every other non-system drive)",
    )
    p_repos.add_argument("--root", help="Root directory of the portable SSD")
    p_repos.add_argument(
        "--portable",
        action="append",
        default=[],
        metavar="PATH",
        help="Also count clones under PATH as being on the portable SSD (repeatable)",
    )
    p_repos.add_argument("--max-depth", type=int, default=12, help="How deep to look for clones (default: 12)")
    p_repos.add_argument("--json", action="store_true", help="Output the full report in JSON format")

    # 19. gitignore
    p_gi = subparsers.add_parser(
        "gitignore",
        help="Audit and apply SmartDrive-managed .gitignore blocks per repo stack",
    )
    p_gi.add_argument("--root", help="Drive root directory")
    p_gi.add_argument("--all", action="store_true", help="Include all repositories in audit report")
    p_gi.add_argument("--owner", help="Configured git owner for repository classification")
    p_gi.add_argument(
        "--keep",
        action="append",
        default=[],
        help="Pattern of intentional files to keep (repeatable)",
    )
    p_gi.add_argument("--json", action="store_true", help="Output in JSON format")

    gi_sub = p_gi.add_subparsers(dest="action", help="Gitignore action (audit, apply)")

    # gitignore audit
    p_ga = gi_sub.add_parser("audit", help="Audit .gitignore compliance and tracked junk/personal data")
    p_ga.add_argument("repo", nargs="?", default=None, help="Target repository path (optional; defaults to all repositories on drive)")
    p_ga.add_argument("--root", default=argparse.SUPPRESS, help="Drive root directory")
    p_ga.add_argument("--all", action="store_true", help="Include all repositories (including third-party clones) in detailed report")
    p_ga.add_argument("--owner", help="Configured git owner for repository classification (overrides env SMART_DRIVE_GIT_OWNER)")
    p_ga.add_argument(
        "--keep",
        action="append",
        default=argparse.SUPPRESS,
        help="Pattern of intentional files to keep (repeatable)",
    )
    p_ga.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output audit report in JSON format")

    # gitignore apply
    p_gap = gi_sub.add_parser("apply", help="Apply SmartDrive-managed .gitignore block")
    p_gap.add_argument("repo", help="Target repository path")
    p_gap.add_argument("--yes", "-y", action="store_true", help="Write changes to disk (default is dry-run)")
    p_gap.add_argument("--untrack", action="store_true", help="Untrack files matching managed patterns from git index")
    p_gap.add_argument(
        "--keep",
        action="append",
        default=argparse.SUPPRESS,
        help="Pattern of intentional files to keep (repeatable)",
    )
    p_gap.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output apply result in JSON format")

    # 20. setup
    p_setup = subparsers.add_parser(
        "setup",
        help="One command: fetch the MCP ecosystem (Constellation, Polaris, Aurora Slides, Vega, Orion, Sirius, Mira) and register it with your coding agents",
        epilog="Asks which servers to install before it downloads or registers anything. Exit codes: 0 done, "
        "1 something failed, 2 a prerequisite (Node, git) is missing, 3 --check found setup still needed, "
        "4 the user must approve the servers first (nothing was installed).",
    )
    p_setup.add_argument("--check", action="store_true", help="Read-only; exit code 3 means setup is still needed")
    p_setup.add_argument("--dry-run", action="store_true", help="Show what would be cloned and registered; change nothing")
    p_setup.add_argument("--agents", help="Comma-separated agents to register in: claude,antigravity,cursor,codex (default: every detected one)")
    p_setup.add_argument("--only", help="Comma-separated servers to set up (default: all)")
    p_setup.add_argument("--dest", help="Directory to clone the servers into (default: ~/.smart-drive/mcp)")
    p_setup.add_argument("--no-clone", action="store_true", help="Never run git clone (offline or air-gapped machines)")
    p_setup.add_argument("--no-health", action="store_true", help="Skip the final stdio health check")
    p_setup.add_argument("--repair", action="store_true", help="Replace manifest entries whose files no longer exist")
    p_setup.add_argument("--yes", "-y", action="store_true", help="Install without asking. Coding agents: pass it only after the user approved the servers.")
    p_setup.add_argument("--json", action="store_true", help="Output the report in JSON format")

    # 21. relink
    p_relink = subparsers.add_parser(
        "relink",
        help="Rewrite project and MCP server paths remembered by coding agents after folders move",
    )
    p_relink.add_argument("old", nargs="?", default=None, help="Old folder path (when relinking a manual move)")
    p_relink.add_argument("new", nargs="?", default=None, help="New folder path (when relinking a manual move)")
    p_relink.add_argument("--find", action="store_true", help="Find where missing folders remembered by coding agents went")
    p_relink.add_argument("--apply", action="store_true", help="Relink every sure match found by --find")
    p_relink.add_argument(
        "--ask",
        action="store_true",
        help="With --find --apply: also ask whether to relink each ? match (only when stdin is a terminal)",
    )
    p_relink.add_argument(
        "--wait",
        nargs="?",
        const=30.0,
        default=None,
        type=float,
        metavar="MINUTES",
        help="Wait up to MINUTES (default: 30) for open coding agents to close before relinking",
    )
    p_relink.add_argument("--root", help="Root directory of the SSD")
    p_relink.add_argument("--dry-run", action="store_true", help="Preview path updates without modifying any files")
    p_relink.add_argument("--json", action="store_true", help="Output relink report in JSON format")

    # 22. undo
    p_undo = subparsers.add_parser(
        "undo",
        help="Reverse the most recent organize or classify move batch (dry-run preview by default)",
    )
    p_undo.add_argument("--root", help="Root directory of the SSD")
    p_undo.add_argument("--apply", action="store_true", help="Execute the undo and restore items to their original paths")
    p_undo.add_argument("--dry-run", action="store_true", help="Preview items to restore without moving anything (default)")
    p_undo.add_argument("--json", action="store_true", help="Output undo report in JSON format")

    # 23. paths
    p_paths = subparsers.add_parser(
        "paths",
        help="Find and fix stale shortcuts, IDE entries, PATH directories, and coding agent paths",
    )
    p_paths.add_argument("--broken", action="store_true", default=True, help="List broken shortcuts, IDE entries, PATH and agent paths (default)")
    p_paths.add_argument("--fix", action="store_true", help="Automatically relink all sure matches")
    p_paths.add_argument("--dry-run", action="store_true", help="Preview path fixes without modifying any files")
    p_paths.add_argument("--root", help="Root directory of the SSD")
    p_paths.add_argument("--json", action="store_true", help="Output broken paths report in JSON format")

    # 24. checkup
    checkup_help = (
        "0-100 drive health score with top 3 recommended next steps. Changes nothing on the drive but its own "
        "last report, .smart_drive/checkup.json, kept to show how the score moved"
    )
    p_checkup = subparsers.add_parser("checkup", help=checkup_help, description=checkup_help)
    p_checkup.add_argument("--root", help="Root directory of the SSD")
    p_checkup.add_argument("--dup", action="store_true", help="Include SHA-256 duplicate file scan in checkup")
    p_checkup.add_argument("--lang", choices=["vi", "en"], help="Output language ('vi' or 'en')")
    p_checkup.add_argument("--json", action="store_true", help="Output checkup report in JSON format")

    # 25. doctor
    p_doctor = subparsers.add_parser(
        "doctor",
        help=(
            "Read-only, offline environment report for bug reports: version, install method, Python, OS, the drive's "
            "filesystem, coding agents and their MCP entries; --report prints Markdown to paste into an issue"
        ),
    )
    p_doctor.add_argument("--root", help="Root directory of the SSD (a root that cannot be found is part of the report)")
    p_doctor.add_argument("--report", action="store_true", help="Print a Markdown report to paste into a GitHub issue")
    p_doctor.add_argument("--json", action="store_true", help="Print the same data as JSON (wins over --report)")

    # self-path-check subcommand
    p_path_check = subparsers.add_parser(
        "self-path-check",
        aliases=["path-check", "self_path_check"],
        help="Verify Python CLI script paths on system PATH",
    )

    # 26. projects
    projects_help = (
        "Inspect and organize development projects in 03_Development_Projects across lifecycle zones"
    )
    p_projects = subparsers.add_parser("projects", help=projects_help, description=projects_help)
    p_projects.add_argument("--root", help="Root directory of the SSD")
    p_projects.add_argument("--json", action="store_true", help="Output project report in JSON format")
    p_projects.add_argument("--organize", action="store_true", help="Organize projects into canonical lifecycle zones")
    p_projects.add_argument("--dry-run", action="store_true", help="Preview planned relocations without moving files (default)")
    p_projects.add_argument("--apply", action="store_true", help="Execute project relocation and relink coding agents")
    p_projects.add_argument(
        "--wait",
        nargs="?",
        const=30.0,
        default=None,
        type=float,
        metavar="MINUTES",
        help="Wait up to MINUTES (default: 30) for open coding agents to close before relinking",
    )

    # 27. stage
    stage_help = (
        "Transition a project to a new lifecycle stage (active, incubator, mcp, hackathon, archive)"
    )
    p_stage = subparsers.add_parser("stage", help=stage_help, description=stage_help)
    p_stage.add_argument("project_name", help="Name of the project directory to stage")
    p_stage.add_argument("stage", help="Target lifecycle stage (active, incubator, mcp, hackathon, archive)")
    p_stage.add_argument("--root", help="Root directory of the SSD")
    p_stage.add_argument("--apply", action="store_true", help="Execute folder move to target lifecycle zone and relink agents")
    p_stage.add_argument("--dry-run", action="store_true", help="Preview staging action without modifying any files")
    p_stage.add_argument(
        "--wait",
        nargs="?",
        const=30.0,
        default=None,
        type=float,
        metavar="MINUTES",
        help="Wait up to MINUTES (default: 30) for open coding agents to close before relinking",
    )
    p_stage.add_argument("--json", action="store_true", help="Output staging report in JSON format")

    # 28. move
    move_help = "Move or rename one file or folder; coding agents, IDEs, worktrees, venvs and the index follow (preview by default)"
    p_move = subparsers.add_parser("move", help=move_help, description=move_help)
    p_move.add_argument("old", help="The file or folder to move, from the current folder or else from the drive root")
    p_move.add_argument("new", help="Its whole new path, name included")
    p_move.add_argument("--root", help="Root directory of the SSD")
    p_move.add_argument("--apply", action="store_true", help="Move it")
    p_move.add_argument("--dry-run", action="store_true", help="Preview what would follow without moving anything (default)")
    p_move.add_argument("--json", action="store_true", help="Output the result in JSON format")

    # 29. bloat
    p_bloat = subparsers.add_parser(
        "bloat",
        help="Scan dev-artifact bloat (Cargo target, node_modules, vendor, .venv, web caches, toolchain docs) and reclaim safely",
    )
    p_bloat.add_argument("path", nargs="?", default=None, help="Look only below this folder of the drive")
    p_bloat.add_argument("--root", help="Root directory of the SSD")
    p_bloat.add_argument(
        "--older-than",
        type=float,
        default=None,
        metavar="DAYS",
        help="Keep items whose project was worked on in the last DAYS days (default: 0, keep none for that reason; "
        "7 with --compress)",
    )
    p_bloat.add_argument(
        "--kind",
        default=None,
        help="Comma-separated kinds filter (rust-target,node-modules,composer-vendor,python-venv,web-build,toolchain-docs)",
    )
    p_bloat.add_argument(
        "--min-mb",
        type=float,
        default=0.0,
        help="Minimum physical allocated size in MB (default: 0)",
    )
    p_bloat.add_argument("--clean", action="store_true", help="Preview (or with --apply delete) reclaimable bloat items")
    p_bloat.add_argument(
        "--compress",
        action="store_true",
        help="Preview (or with --apply do) shrinking idle Rust target folders in place; cargo rebuilds nothing (macOS on APFS, Windows on NTFS)",
    )
    p_bloat.add_argument(
        "--apply", action="store_true", help="With --clean: permanently delete reclaimable items; with --compress: compress"
    )
    p_bloat.add_argument("--json", action="store_true", help="Output bloat report in JSON format")

    # 30. shield
    p_shield = subparsers.add_parser(
        "shield",
        help="Audit and configure persistent NTFS build-cache redirection to prevent large-cluster exFAT bloat",
    )
    p_shield.add_argument("--root", help="Root directory of the SSD")
    p_shield.add_argument("--cache-dir", default=None, help="Target NTFS/local directory for redirected dev caches")
    p_shield.add_argument("--apply", action="store_true", help="Apply persistent user environment redirection (dry-run by default)")
    p_shield.add_argument("--revert", action="store_true", help="Restore environment variables from shield_manifest.json")
    p_shield.add_argument("--force", action="store_true", help="Also override env vars currently pointing to exFAT")
    p_shield.add_argument("--json", action="store_true", help="Output shield report in JSON format")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """Main CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.subcommand:
        parser.print_help()
        return 0

    dispatch = {
        "init": cmd_init,
        "status": cmd_status,
        "audit": cmd_audit,
        "clean": cmd_clean,
        "search": cmd_search,
        "organize": cmd_organize,
        "sentinel": cmd_sentinel,
        "agent-check": cmd_sentinel,
        "agent_check": cmd_sentinel,
        "mcp": cmd_mcp,
        "mcp-config": cmd_mcp_config,
        "dup": cmd_dup,
        "index": cmd_index,
        "update": cmd_update,
        "snapshot": cmd_snapshot,
        "backup": cmd_backup,
        "classify": cmd_classify,
        "offload": cmd_offload,
        "health": cmd_health,
        "repos": cmd_repos,
        "gitignore": cmd_gitignore,
        "setup": cmd_setup,
        "relink": cmd_relink,
        "undo": cmd_undo,
        "paths": cmd_paths,
        "checkup": cmd_checkup,
        "doctor": cmd_doctor,
        "self-path-check": cmd_path_check,
        "path-check": cmd_path_check,
        "self_path_check": cmd_path_check,
        "projects": cmd_projects,
        "stage": cmd_stage,
        "move": cmd_move,
        "bloat": cmd_bloat,
        "shield": cmd_shield,
    }

    handler = dispatch.get(args.subcommand)
    if handler:
        return handler(args)

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
