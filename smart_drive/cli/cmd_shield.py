"""smart_drive.cli.cmd_shield - Audit and configure NTFS cache redirection to prevent exFAT drive bloat."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from typing import Optional

from smart_drive.core.exfat_shield import (
    _POSIX_ENV_SCRIPT,
    apply_exfat_shield,
    audit_exfat_shield,
    recommend_cache_base,
    revert_exfat_shield,
)
from smart_drive.core.fsinfo import detect_filesystem
from smart_drive.cli.quoting import quoted_path
from smart_drive.core.root import DriveRootNotFound, resolve_drive_root


def _profile_command(script: str) -> str:
    """Adds the script to the profile of the user's shell: zsh, the default on macOS, never reads ~/.bashrc."""
    shell = os.path.basename(os.environ.get("SHELL", ""))
    zsh = shell == "zsh" or (not shell and sys.platform == "darwin")
    line = "source " + shlex.quote(script)
    return f"echo {shlex.quote(line)} >> {'~/.zshrc' if zsh else '~/.bashrc'}"


def cmd_shield(args: argparse.Namespace) -> int:
    """Subcommand handler for `smart-drive shield`."""
    as_json = bool(getattr(args, "json", False))
    cache_dir: Optional[str] = getattr(args, "cache_dir", None)
    apply_mode = bool(getattr(args, "apply", False))
    revert_mode = bool(getattr(args, "revert", False))
    force = bool(getattr(args, "force", False))

    if revert_mode:
        target_dir = cache_dir
        if not target_dir:
            try:
                resolved = resolve_drive_root(getattr(args, "root", None))
                root_fs = detect_filesystem(resolved.path)
            except DriveRootNotFound:
                root_fs = detect_filesystem(".")
            target_dir = recommend_cache_base(root_fs)["path"]

        try:
            res = revert_exfat_shield(target_dir, dry_run=not apply_mode)
        except FileNotFoundError as exc:
            if as_json:
                print(json.dumps({"status": "error", "error": str(exc)}, indent=2, ensure_ascii=False))
            else:
                sys.stderr.write(f"Error: {exc}\n")
            return 1

        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if res["status"] == "dry_run":
            print(f"[DRY RUN] Would revert {len(res['planned_restore'])} env var(s) from '{res['cache_base']}'.")
            print("Re-run with '--revert --apply' to restore registry/environment state.")
        else:
            print(f"✓ Reverted {len(res['restored_vars'])} shield env var(s) recorded at '{res['cache_base']}'.")
        return 0

    try:
        resolved = resolve_drive_root(getattr(args, "root", None))
        root = resolved.path
    except DriveRootNotFound as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    if apply_mode:
        try:
            res = apply_exfat_shield(root=root, cache_dir=cache_dir, dry_run=False, force=force)
        except ValueError as exc:
            if as_json:
                print(json.dumps({"status": "error", "error": str(exc)}, indent=2, ensure_ascii=False))
            else:
                sys.stderr.write(f"Error: {exc}\n")
            return 1

        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        print(f"\n✓ exFAT Cache Shield Applied -> {res['cache_base']} ({res['target_filesystem']['summary']})")
        for var, val in res["applied_vars"].items():
            print(f"  + {var} = {val}")
        for var in res["removed_vars"]:
            print(f"  - {var} (one folder for all Rust projects) taken back")
        if res["old_cargo_target"]:
            print(f"    Nothing builds in {res['old_cargo_target']} any more; delete it to get its space back.")
        for warning in res["warnings"]:
            print(f"  ! {warning}")
        if res["preserved_vars"]:
            print(f"  = Preserved existing safe vars: {', '.join(res['preserved_vars'])}")
        if res["skipped_risk_vars"]:
            print(f"  ! Skipped exFAT vars (pass --force to override): {', '.join(res['skipped_risk_vars'])}")
        print(f"  Manifest: {res['manifest_path']}")
        if res.get("posix_script"):
            print("  Load it in every new terminal by adding this line to your shell profile:")
            print(f"    {_profile_command(res['posix_script'])}")
        else:
            print("  Open a new terminal/IDE window for updated user environment variables to take effect.")
        return 0

    audit = audit_exfat_shield(root=root, cache_dir=cache_dir)
    if as_json:
        print(json.dumps(audit, indent=2, ensure_ascii=False))
        return 0

    rec = audit["recommended_cache_base"]
    print(f"\nSmartDrive-OS exFAT Bloat Prevention Shield: {root}")
    print(f"Volume: {audit['filesystem']['summary']} | Large-cluster sensitive: {audit['is_large_cluster']}")
    print(f"Recommended NTFS/local cache host: {audit['target_cache_base']} ({rec['reason']})")
    print("-" * 92)
    print(f"{'Variable':<22} {'Status':<16} {'Current / Target'}")
    print("-" * 92)
    for item in audit["variables"]:
        cur = item["current_value"] or f"(unset -> would set {item['recommended_value']})"
        print(f"{item['var']:<22} {item['status']:<16} {cur}")

    script = os.path.join(audit["target_cache_base"], _POSIX_ENV_SCRIPT)
    if sys.platform != "win32" and audit["summary"]["unprotected_count"] and os.path.isfile(script):
        print("\nThe shield was applied, but this terminal has not loaded it. Run once, then open a new terminal:")
        print(f"  {_profile_command(script)}")

    if audit["advisory_risks"]:
        print("\nAdvisory Warnings:")
        for adv in audit["advisory_risks"]:
            print(f"  ! {adv['message']}")

    if audit["warnings"]:
        print("\nRust builds:")
        for warning in audit["warnings"]:
            print(f"  ! {warning}")

    print("\nNotes:")
    for note in audit["notes"]:
        print(f"  - {note}")

    if audit["needs_attention"]:
        print(f"\n[DRY RUN] Run 'smart-drive shield --root {quoted_path(root)} --apply' to configure persistent NTFS cache redirection.")
    else:
        print("\n✓ Shield status: no unprotected cache variables on large-cluster exFAT.")
    return 0


__all__ = ["cmd_shield"]
