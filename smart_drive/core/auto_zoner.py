"""smart_drive.core.auto_zoner - Autonomous Drive Auto-Zoning, Organization & Anti-Slack Packaging Engine.

Provides automated intelligence for:
1. Detecting loose/unorganized files or directories in root or unclassified locations.
2. Classifying items into the 6 standard taxonomies (01_AI_Models .. 06_Archives_Storage).
3. Two-phase execution: generating safe dry-run ZoningPlan and applying with conflict resolution.
4. Ensuring anti-indexing shields (.metadata_never_index, .fseventsd/no_log, .noindex) are active.
5. Inviolable whitelist security (never moves root setup scripts, manifests, or existing taxonomies).

Zero external dependencies (Python 3.9+ standard library only).
"""

from __future__ import annotations

import dataclasses
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

from smart_drive.core.config import (
    calculate_allocated_bytes,
    calculate_slack_bytes,
    is_protected_root_dir,
    is_protected_root_file,
)
from smart_drive.core.academic_classifier import AcademicClassifier
from smart_drive.core.exfat_compat import ExFatEngine
from smart_drive.core.fsinfo import detect_filesystem, slack_cluster
from smart_drive.core.git_locks import release_git_locks
from smart_drive.core.learning_units import find_unit_root
from smart_drive.core.move_hint import inspect_refused_move
from smart_drive.core.scanner import measure_tree
from smart_drive.core.system_refs import (
    SystemRefIndex,
    format_protected_by_system_entry,
    summarize_system_refs,
)

# Inviolable execution root self-defense anchors
_CURRENT_FILE = Path(__file__).resolve()
_SMART_DRIVE_CORE_DIR = _CURRENT_FILE.parent              # smart_drive/core
_SMART_DRIVE_PKG_DIR = _CURRENT_FILE.parents[1]           # smart_drive
_SMART_DRIVE_REPO_DIR = _CURRENT_FILE.parents[2]          # smart-drive-os (repository root)


def _is_relative_to(path: Path, base: Path) -> bool:
    """Safe check if path is relative to base on every supported Python version."""
    try:
        path.relative_to(base)
        return True
    except (ValueError, RuntimeError):
        return False


def _rename(src: str, dest: str) -> None:
    """os.rename that also changes only the case of a name on every drive.

    Windows answers `App` -> `app` on exFAT with success and keeps `App`, so the name is then changed by way of another.
    """
    respelled = os.path.lexists(dest) and os.path.samefile(src, dest)
    os.rename(src, dest)
    if not respelled or os.path.basename(dest) in os.listdir(os.path.dirname(dest)):
        return
    between = f"{dest}.{os.getpid()}.renaming"
    os.rename(src, between)
    try:
        os.rename(between, dest)
    except OSError:
        os.rename(between, src)
        raise


def _move(src: str, dest: str) -> List[str]:
    """Moves src to dest with a single atomic os.rename when on the same device.

    A folder first loses the git fsmonitor daemons running inside it, because Windows refuses to rename a folder
    one of them watches. Returns the repositories whose daemon was stopped.
    """
    stopped = release_git_locks(src)
    same_dev = True
    try:
        same_dev = os.stat(src).st_dev == os.stat(os.path.dirname(dest)).st_dev
    except OSError:
        same_dev = True
    if same_dev:
        _rename(src, dest)
    else:
        shutil.move(src, dest)
    return stopped


@dataclasses.dataclass(frozen=True)
class ZoningAction:
    """Represents a planned or executed file/directory relocation."""
    src_path: str
    dest_path: str
    target_taxonomy: str
    reason: str
    is_dir: bool
    nominal_size: int
    slack_bytes: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "src_path": self.src_path,
            "dest_path": self.dest_path,
            "target_taxonomy": self.target_taxonomy,
            "reason": self.reason,
            "is_dir": self.is_dir,
            "nominal_size": self.nominal_size,
            "slack_bytes": self.slack_bytes,
        }


class AutoZoner:
    """Intelligent autonomous drive organization and anti-slack rebalancing engine.

    ``cluster_size`` is the allocation unit the plan's slack figures are worked out at. Given none, the zoner asks
    ``fsinfo.slack_cluster`` for the volume's own and keeps where it came from as ``cluster_size_source``
    (CLUSTER_SIZE_DETECTED or CLUSTER_SIZE_ASSUMED), which ``organize --json`` and ``ssd_auto_organize`` report. Given
    one, ``cluster_size_source`` is None: the caller looked the size up and reports where it came from itself, as
    ``checkup`` does.
    """

    # 6 Standard Taxonomies on SSD
    TAXONOMIES = {
        "01_AI_Models": "01_AI_Models",
        "02_Learning_Knowledge": "02_Learning_Knowledge",
        "03_Development_Projects": "03_Development_Projects",
        "04_System_Workspaces": "04_System_Workspaces",
        "05_Dev_Toolbox": "05_Dev_Toolbox",
        "06_Archives_Storage": "06_Archives_Storage",
    }

    AI_MODEL_EXTENSIONS = frozenset({
        ".gguf", ".safetensors", ".pt", ".pth", ".bin", ".onnx", ".tflite", ".ckpt"
    })

    LEARNING_EXTENSIONS = frozenset({
        ".pdf", ".epub", ".mobi", ".djvu", ".azw3", ".ipynb"
    })

    ARCHIVE_EXTENSIONS = frozenset({
        ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".iso", ".dmg"
    })

    TOOLBOX_EXTENSIONS = frozenset({
        ".sh", ".bash", ".zsh", ".ps1"
    })

    PROJECT_INDICATORS = frozenset({
        ".git", "package.json", "pyproject.toml", "cargo.toml", "go.mod", "pom.xml", "cmakelists.txt"
    })

    AI_MODEL_FOLDER_TOKENS: FrozenSet[str] = frozenset({
        "model", "models", "weights", "checkpoint", "checkpoints", "gguf",
    })

    LEARNING_FOLDER_TOKENS: FrozenSet[str] = frozenset({
        "learn", "learning", "course", "courses", "book", "books", "note", "notes", "tutorial", "tutorials",
    })

    TOOLBOX_FOLDER_TOKENS: FrozenSet[str] = frozenset({
        "tool", "tools", "utility", "utilities", "script", "scripts",
    })

    ARCHIVE_FOLDER_TOKENS: FrozenSet[str] = frozenset({
        "archive", "archives", "backup", "backups", "dump", "dumps", "old",
    })

    def __init__(
        self,
        root: str,
        cluster_size: Optional[int] = None,
        system_refs: Optional[SystemRefIndex] = None,
    ) -> None:
        self.root = os.path.abspath(root)
        self.compat = ExFatEngine()
        # None when the caller gives the cluster size: it looked the size up and reports where it came from itself
        self.cluster_size_source: Optional[str] = None
        if cluster_size is None:
            cluster_size, self.cluster_size_source = slack_cluster(detect_filesystem(self.root))
        self.cluster_size = cluster_size

        self._system_refs: Optional[SystemRefIndex] = system_refs
        self.protected_by_system: List[Dict[str, Any]] = []
        self._protected_by_system_keys: Set[str] = set()
        self._protected_summaries: Dict[str, str] = {}

        # Inviolable execution root self-defense anchors
        self._self_ancestors: Set[Path] = set(_CURRENT_FILE.parents)
        self._self_protected_paths: Set[Path] = {
            _CURRENT_FILE,
            _SMART_DRIVE_CORE_DIR,
            _SMART_DRIVE_PKG_DIR,
            _SMART_DRIVE_REPO_DIR,
        }
        self._self_protected_names: Set[str] = {
            "smart-drive-os",
            "smart_drive_os",
            "smart_drive",
            "smart_drive_manager",
            _SMART_DRIVE_REPO_DIR.name.lower(),
            _SMART_DRIVE_PKG_DIR.name.lower(),
        }

    @property
    def system_refs(self) -> SystemRefIndex:
        """Lazily collects OS/application references once per AutoZoner instance."""
        if self._system_refs is None:
            self._system_refs = SystemRefIndex.collect(shortcut_roots=[self.root])
        return self._system_refs

    def _is_protected_by_system(self, item_path: str, is_file: Optional[bool] = None) -> bool:
        """Checks if an item (directory or file) is referenced by Windows/system, lies directly on PATH, or contains an uninstaller."""
        refs = self.system_refs.check_folder(item_path, is_file=is_file)
        if not refs:
            return False
        norm_key = os.path.normcase(os.path.abspath(item_path))
        if norm_key not in self._protected_by_system_keys:
            self._protected_by_system_keys.add(norm_key)
            self.protected_by_system.append(format_protected_by_system_entry(item_path, refs))
            self._protected_summaries[norm_key] = summarize_system_refs(refs)
        return True

    def describe_protected_by_system(self, item_path: str) -> str:
        """Returns the human-readable summary of why `item_path` is protected by the system."""
        norm_key = os.path.normcase(os.path.abspath(item_path))
        if norm_key in self._protected_summaries:
            return self._protected_summaries[norm_key]
        refs = self.system_refs.check_folder(item_path)
        return summarize_system_refs(refs)

    def ensure_taxonomies_exist(self) -> List[str]:
        """Ensures the 6 core taxonomy directories exist on disk."""
        created = []
        for tax in self.TAXONOMIES.values():
            tax_path = os.path.join(self.root, tax)
            if not os.path.exists(tax_path):
                os.makedirs(tax_path, exist_ok=True)
                created.append(tax)
        return created

    def ensure_anti_indexing_shields(self) -> Dict[str, bool]:
        """Ensures essential Spotlight and FSEvents anti-indexing markers exist in root."""
        results = {}
        # 1. Root .metadata_never_index
        marker_file = os.path.join(self.root, ".metadata_never_index")
        if not os.path.exists(marker_file):
            try:
                with open(marker_file, "w", encoding="utf-8") as f:
                    f.write("# Spotlight indexing disabled for Kingston SSD performance\n")
                results[".metadata_never_index"] = True
            except OSError:
                results[".metadata_never_index"] = False
        else:
            results[".metadata_never_index"] = True

        # 2. .fseventsd/no_log
        fsevents_dir = os.path.join(self.root, ".fseventsd")
        fsevents_file = os.path.join(fsevents_dir, "no_log")
        try:
            os.makedirs(fsevents_dir, exist_ok=True)
            if not os.path.exists(fsevents_file):
                with open(fsevents_file, "w", encoding="utf-8") as f:
                    f.write("")
            results[".fseventsd/no_log"] = True
        except OSError:
            results[".fseventsd/no_log"] = False

        return results

    @staticmethod
    def _is_link_or_junction(entry: os.DirEntry) -> bool:
        """Returns True if `entry` is a symlink or NTFS reparse point / junction."""
        try:
            if entry.is_symlink():
                return True
            st = entry.stat(follow_symlinks=False)
            if getattr(st, "st_file_attributes", 0) & 0x400:
                return True
        except OSError:
            return True
        return False

    def _count_child_projects(self, item_path: str, max_subdirs: int = 200) -> int:
        """Counts first-level subdirectories (up to `max_subdirs`, skipping links/junctions) that contain a project indicator."""
        try:
            with os.scandir(item_path) as it:
                children = sorted(list(it), key=lambda e: e.name.lower())
        except (OSError, PermissionError):
            return 0

        checked_dirs = 0
        project_count = 0
        for child in children:
            if self._is_link_or_junction(child):
                continue
            try:
                if not child.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue

            checked_dirs += 1
            if checked_dirs > max_subdirs:
                break

            try:
                with os.scandir(child.path) as sub_it:
                    if any(sub.name.lower() in self.PROJECT_INDICATORS for sub in sub_it):
                        project_count += 1
            except (OSError, PermissionError):
                continue

        return project_count

    @staticmethod
    def _folder_name_tokens(name: str) -> Set[str]:
        """Splits a folder name into lowercase whole-word tokens across non-alphanumeric separators and camelCase."""
        cleaned = re.sub(r"(?i)dumpstack", " ", name)
        camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", cleaned)
        camel_split = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", camel_split)
        return {tok.lower() for tok in re.findall(r"[a-z0-9]+", camel_split, flags=re.IGNORECASE)}

    def classify_item(self, item_path: str) -> Optional[Tuple[str, str, str]]:
        """Classifies a loose item into (target_taxonomy, target_subpath, reason).

        Returns None if item should not be relocated.
        """
        base_name = os.path.basename(item_path)
        base_name_lower = base_name.lower()
        is_dir = os.path.isdir(item_path)

        # 0. INVIOLABLE SELF-DEFENSE: Never relocate running SmartDrive-OS code, repo root, or ancestors
        if base_name_lower in self._self_protected_names:
            return None

        try:
            resolved_item = Path(item_path).resolve()
            if (
                resolved_item in self._self_protected_paths
                or resolved_item in self._self_ancestors
                or _is_relative_to(_CURRENT_FILE, resolved_item)
                or _is_relative_to(resolved_item, _SMART_DRIVE_REPO_DIR)
                or any(part.lower() in self._self_protected_names for part in resolved_item.parts)
            ):
                return None
        except (ValueError, OSError, RuntimeError):
            pass

        # 1. Whitelist guard: Never move protected items or learning units
        if find_unit_root(item_path, self.root) is not None:
            return None

        if is_dir:
            if is_protected_root_dir(base_name) or is_protected_root_dir(item_path):
                return None
        else:
            if is_protected_root_file(base_name):
                return None

        # Hidden items at root (e.g. .DS_Store, .git)
        if base_name.startswith("."):
            return None

        # 1b. System reference guard: Never move folders or files that OS services, PATH, installed apps, or shortcuts depend on
        if self._is_protected_by_system(item_path, is_file=not is_dir):
            return None

        # 2. Directory Classification
        if is_dir:
            academic_res = AcademicClassifier.classify_folder(base_name)
            if academic_res:
                return academic_res

            try:
                entries = {e.name.lower() for e in os.scandir(item_path)}
            except (OSError, PermissionError):
                entries = set()

            if any(ind in entries for ind in self.PROJECT_INDICATORS):
                return ("03_Development_Projects", os.path.join("03_Development_Projects", base_name), "Detected development project indicator")

            tokens = self._folder_name_tokens(base_name)
            if tokens & self.AI_MODEL_FOLDER_TOKENS:
                return ("01_AI_Models", os.path.join("01_AI_Models", base_name), "Detected AI model folder naming")

            if tokens & self.LEARNING_FOLDER_TOKENS:
                return ("02_Learning_Knowledge", os.path.join("02_Learning_Knowledge", base_name), "Detected educational/course folder naming")

            if tokens & self.TOOLBOX_FOLDER_TOKENS:
                return ("05_Dev_Toolbox", os.path.join("05_Dev_Toolbox", base_name), "Detected tool/utility folder naming")

            if tokens & self.ARCHIVE_FOLDER_TOKENS:
                return ("06_Archives_Storage", os.path.join("06_Archives_Storage", base_name), "Detected archive/backup folder naming")

            child_projects = self._count_child_projects(item_path)
            if child_projects >= 2:
                return (
                    "03_Development_Projects",
                    os.path.join("03_Development_Projects", base_name),
                    f"Folder of {child_projects} development projects",
                )

            return None

        # 3. File Classification
        ext = os.path.splitext(base_name)[1].lower()

        if ext in self.AI_MODEL_EXTENSIONS:
            return ("01_AI_Models", os.path.join("01_AI_Models", "weights", base_name), f"AI model weight file ({ext})")

        if ext in self.LEARNING_EXTENSIONS:
            return ("02_Learning_Knowledge", os.path.join("02_Learning_Knowledge", "inbox", base_name), f"Document/Learning material ({ext})")

        if ext in self.ARCHIVE_EXTENSIONS:
            return ("06_Archives_Storage", os.path.join("06_Archives_Storage", base_name), f"Archive package ({ext})")

        if ext in self.TOOLBOX_EXTENSIONS:
            return ("05_Dev_Toolbox", os.path.join("05_Dev_Toolbox", "scripts", base_name), f"Developer script ({ext})")

        return None

    def _get_item_size(self, path: str) -> Tuple[int, int]:
        """Calculates total nominal bytes and cluster slack bytes for file or directory."""
        if os.path.isfile(path) or os.path.islink(path):
            try:
                nom = os.path.getsize(path)
                slack = calculate_slack_bytes(nom, self.cluster_size)
                return nom, slack
            except OSError:
                return 0, 0

        # One listing per folder with the sizes the listing already carries (os.walk + getsize cost a stat per file)
        total_nom, total_alloc = measure_tree(path, self.cluster_size)
        return total_nom, total_alloc - total_nom

    def generate_plan(self, scan_dir: Optional[str] = None) -> List[ZoningAction]:
        """Scans the specified directory (defaults to drive root) and generates a ZoningPlan."""
        target_dir = os.path.abspath(scan_dir or self.root)
        plan: List[ZoningAction] = []
        self.protected_by_system = []
        self._protected_by_system_keys = set()
        self._protected_summaries = {}

        try:
            with os.scandir(target_dir) as it:
                for entry in it:
                    classified = self.classify_item(entry.path)
                    if not classified:
                        continue

                    tax, rel_dest, reason = classified
                    dest_path = os.path.join(self.root, rel_dest)

                    if os.path.abspath(entry.path) == os.path.abspath(dest_path):
                        continue

                    nom_size, slack_size = self._get_item_size(entry.path)
                    action = ZoningAction(
                        src_path=entry.path,
                        dest_path=dest_path,
                        target_taxonomy=tax,
                        reason=reason,
                        is_dir=entry.is_dir(),
                        nominal_size=nom_size,
                        slack_bytes=slack_size,
                    )
                    plan.append(action)
        except (OSError, PermissionError):
            pass

        return plan

    def resolve_destination_conflict(self, dest_path: str) -> str:
        """Appends suffix to filename if destination already exists to prevent data overwriting."""
        if not os.path.exists(dest_path):
            return dest_path

        base_dir = os.path.dirname(dest_path)
        base_name = os.path.basename(dest_path)
        stem, ext = os.path.splitext(base_name)

        counter = 1
        while True:
            candidate = os.path.join(base_dir, f"{stem}_{counter}{ext}")
            if not os.path.exists(candidate):
                return candidate
            counter += 1

    def apply_plan(self, plan: List[ZoningAction]) -> Dict[str, Any]:
        """Applies a ZoningPlan safely: creates destination folders, avoids overwrites, moves items."""
        self.ensure_taxonomies_exist()
        moved: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        fsmonitor_stopped: List[str] = []
        total_nominal_moved = 0
        total_slack_rebalanced = 0

        for action in plan:
            base_name = os.path.basename(action.src_path)
            base_lower = base_name.lower()

            # Inviolable self-defense check: never relocate running SmartDrive-OS code, repo root, or ancestors
            if base_lower in self._self_protected_names:
                continue
            try:
                resolved_src = Path(action.src_path).resolve()
                if (
                    resolved_src in self._self_protected_paths
                    or resolved_src in self._self_ancestors
                    or _is_relative_to(_CURRENT_FILE, resolved_src)
                    or _is_relative_to(resolved_src, _SMART_DRIVE_REPO_DIR)
                    or any(part.lower() in self._self_protected_names for part in resolved_src.parts)
                ):
                    continue
            except (ValueError, OSError, RuntimeError):
                pass

            if action.is_dir and (is_protected_root_dir(base_name) or is_protected_root_dir(action.src_path)):
                continue
            if not action.is_dir and is_protected_root_file(base_name):
                continue
            if find_unit_root(action.src_path, self.root) is not None:
                continue
            if self._is_protected_by_system(
                action.src_path,
                is_file=(not action.is_dir and not os.path.isdir(action.src_path)),
            ):
                continue

            if not os.path.exists(action.src_path):
                continue

            dest = self.resolve_destination_conflict(action.dest_path)
            os.makedirs(os.path.dirname(dest), exist_ok=True)

            try:
                fsmonitor_stopped.extend(_move(action.src_path, dest) or [])
                moved.append({
                    "src": action.src_path,
                    "dest": dest,
                    "taxonomy": action.target_taxonomy,
                    "reason": action.reason,
                    "size_bytes": action.nominal_size,
                })
                total_nominal_moved += action.nominal_size
                total_slack_rebalanced += action.slack_bytes
            except Exception as err:
                refused = inspect_refused_move(err, action.src_path, "organize")
                errors.append({
                    "src": action.src_path,
                    "error": refused.explained(always=True),
                    "in_use": refused.in_use,  # what is open below the folder (Windows), [] when unknown
                })

        return {
            "success": len(errors) == 0,
            "moved_count": len(moved),
            "error_count": len(errors),
            "total_bytes_moved": total_nominal_moved,
            "total_slack_rebalanced": total_slack_rebalanced,
            "moved": moved,
            "errors": errors,
            "fsmonitor_stopped": fsmonitor_stopped,
            "protected_by_system": list(self.protected_by_system),
        }


__all__ = [
    "ZoningAction",
    "AutoZoner",
]
