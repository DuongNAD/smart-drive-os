"""smart_drive.core.target_compress - Shrinks idle Rust target folders in place, without a rebuild.

macOS on APFS and Windows on NTFS can keep a file compressed: every program reads it as before and only the space it
takes changes. A Rust target is mostly symbols and debug data and shrinks to less than half (10.8 GB to 4.3 GB on a real
one), and cargo accepts it as it is, because names, sizes and dates stay the same.

`compress_targets` takes the report of `BloatScanner`: what the scanner keeps (a running program, files git tracks, a
project worked on lately) stays as it is. On macOS each folder is copied beside itself, compared, and exchanged with the
copy in one step; on Windows `compact` changes one file after the other in place. Either way a stop at any moment leaves
a whole target behind, and cargo's own locks are held meanwhile.

Files written later are not compressed, so this suits projects that rest. exFAT has no such compression.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
import os
import shutil
import stat
import subprocess
import sys
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

from smart_drive.core.fsinfo import FilesystemInfo
from smart_drive.core.ntfs_sizes import compressed_size

DEFAULT_IDLE_DAYS = 7.0
COPY_SUFFIX = ".smart-drive-compress"

_UF_COMPRESSED = 0x20  # st_flags of a file macOS keeps compressed
_RENAME_SWAP = 0x2
_SPARE_BYTES = 256 * 1024 * 1024
# Less than this share left to compress is not worth a copy
_WORTH_IT = 0.10
_CLUSTER = 4096
_LOCK_NAMES = frozenset({".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock"})

Inventory = Dict[str, Tuple[int, int, int, int]]


class _Skip(Exception):
    """Why a folder is left as it is: a short reason and a sentence."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def unsupported_reason(fs_info: FilesystemInfo) -> Optional[str]:
    """Why folders on this volume cannot be compressed, None when they can."""
    needed = {"darwin": "apfs", "win32": "ntfs"}.get(sys.platform)
    if needed is None:
        return "Compressing a target folder works on macOS and Windows only"
    if fs_info.fs_type != needed:
        return f"{fs_info.display_name} cannot keep files compressed here; it takes an {needed.upper()} disk, such as the system disk"
    return None


def disk_usage_of(path: str) -> Tuple[int, int, int]:
    """(bytes taken on the disk, bytes of the files, bytes of the files not compressed yet). Hard links count once."""
    taken = total = plain = 0
    seen = set()
    for full, info in _walk(path):
        if not stat.S_ISREG(info.st_mode):
            continue
        if info.st_nlink > 1:
            if info.st_ino in seen:
                continue
            seen.add(info.st_ino)
        total += info.st_size
        if sys.platform == "win32":
            kept = compressed_size(full, info.st_size)
            taken += -(-kept // _CLUSTER) * _CLUSTER
            # A file of one cluster has nothing to give back
            compressed = kept < info.st_size or info.st_size <= _CLUSTER
        else:
            taken += info.st_blocks * 512
            compressed = bool(getattr(info, "st_flags", 0) & _UF_COMPRESSED)
        if not compressed:
            plain += info.st_size
    return taken, total, plain


def compress_targets(report: Dict[str, Any], fs_info: FilesystemInfo, dry_run: bool = True) -> Dict[str, Any]:
    """Compresses the Rust target folders of a `BloatScanner` report that are reclaimable; a preview by default."""
    unsupported = unsupported_reason(fs_info)
    items: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for finding in report.get("findings", []):
        if finding.get("kind") != "rust-target":
            continue
        entry = {"path": finding["path"], "rel_path": finding["rel_path"], "idle_days": finding.get("idle_days")}
        if not finding.get("reclaimable"):
            skipped.append({**entry, "reason": finding.get("blocked_reason"), "detail": finding.get("detail", "")})
            continue
        taken, total, plain = disk_usage_of(finding["path"])
        entry["before_bytes"] = taken
        if plain <= total * _WORTH_IT:
            skipped.append({**entry, "reason": "compressed", "detail": "Compressed already"})
        else:
            items.append(entry)

    result: Dict[str, Any] = {
        "dry_run": dry_run,
        "supported": unsupported is None,
        "unsupported_reason": unsupported,
        "planned_count": len(items),
        "planned_bytes": sum(item["before_bytes"] for item in items),
        "items": items,
        "skipped": skipped,
    }
    if dry_run or unsupported is not None:
        return result

    for item in items:
        started = time.monotonic()
        try:
            after = compress_tree(item["path"])
            item.update(status="COMPRESSED", after_bytes=after, saved_bytes=max(0, item["before_bytes"] - after))
        except _Skip as exc:
            item.update(status="SKIPPED", reason=exc.reason, detail=exc.detail, saved_bytes=0)
        except (OSError, subprocess.SubprocessError) as exc:
            item.update(status="FAILED", reason="error", detail=str(exc), saved_bytes=0)
        item["seconds"] = round(time.monotonic() - started, 1)
    result.update(
        compressed_count=sum(1 for item in items if item["status"] == "COMPRESSED"),
        failed_count=sum(1 for item in items if item["status"] == "FAILED"),
        saved_bytes=sum(item["saved_bytes"] for item in items),
    )
    return result


def compress_tree(path: str) -> int:
    """Compresses the files of a folder. Returns the bytes it takes on the disk then.

    Raises _Skip when the folder is in use, changed meanwhile, or would gain nothing, and OSError when it failed; every
    file is then as it was.
    """
    return _compress_in_place(path) if sys.platform == "win32" else _compress_by_copy(path)


def _compress_in_place(path: str) -> int:
    with _cargo_kept_out(path):
        before = _inventory(path)
        taken = disk_usage_of(path)[0]
        _run_compact(path)
        if _inventory(path) != before:
            raise OSError("Names, sizes or dates of some files changed; cargo may build them again")
        after = disk_usage_of(path)[0]
    if after > taken * (1 - _WORTH_IT):
        raise _Skip("no_gain", "Compressing it saves next to nothing")
    return after


def _compress_by_copy(path: str) -> int:
    """Exchanges the folder with a compressed copy of itself."""
    copy = path + COPY_SUFFIX
    with _cargo_kept_out(path):
        # What an interrupted run left: a copy that was never used, or the folder that its copy replaced
        _remove(copy)
        before = _inventory(path)
        taken = disk_usage_of(path)[0]
        free = shutil.disk_usage(os.path.dirname(path)).free
        if free < taken + _SPARE_BYTES:
            raise _Skip("no_space", f"The copy needs up to {taken >> 20} MB free for a moment; {free >> 20} MB are")
        try:
            _copy_compressed(path, copy)
            if _inventory(copy) != before:
                raise OSError("The compressed copy differs from the folder; nothing was changed")
            after = disk_usage_of(copy)[0]
            if after > taken * (1 - _WORTH_IT):
                raise _Skip("no_gain", "Compressing it saves next to nothing")
            if _inventory(path) != before:
                raise _Skip("in_use", "Files were written while it was copied")
            _exchange(path, copy)
        finally:
            _remove(copy)
    return after


def _walk(path: str) -> Iterator[Tuple[str, os.stat_result]]:
    """Every entry below `path` and its own stat. An unreadable folder raises: a copy must not miss it in silence."""
    stack = [path]
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                # What a listing says on Windows leaves out the hard links, and can be behind on size and date
                info = os.lstat(entry.path) if sys.platform == "win32" else entry.stat(follow_symlinks=False)
                yield entry.path, info
                if stat.S_ISDIR(info.st_mode):
                    stack.append(entry.path)


def _inventory(path: str) -> Inventory:
    """What cargo and the linker look at, by relative path: mode, size, date and hard links."""
    found: Inventory = {}
    for full, info in _walk(path):
        is_dir = stat.S_ISDIR(info.st_mode)
        found[os.path.relpath(full, path)] = (
            info.st_mode, 0 if is_dir else info.st_size, info.st_mtime_ns, 0 if is_dir else info.st_nlink,
        )
    return found


@contextmanager
def _cargo_kept_out(path: str) -> Iterator[None]:
    """Holds the locks a build takes, in the folder itself and in <profile>/ and <triple>/<profile>/ below it."""
    handles: List[int] = []
    try:
        for base, dirs, files in os.walk(path):
            if os.path.relpath(base, path).count(os.sep) >= 1:
                dirs[:] = []
            for name in _LOCK_NAMES.intersection(files):
                handle = os.open(os.path.join(base, name), os.O_RDONLY)
                handles.append(handle)
                if not _lock(handle):
                    raise _Skip("in_use", "Cargo is building in it right now")
        yield
    finally:
        for handle in handles:
            os.close(handle)


def _lock(handle: int) -> bool:
    """Takes the lock cargo takes on the file, until the handle is closed. False when cargo has it."""
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _run_compact(path: str) -> None:
    """Windows 10 and later. /I goes on after a file that is open; the inventory and the sizes tell what came of it."""
    program = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "compact.exe")
    done = subprocess.run(
        [program, "/C", "/S", "/A", "/I", "/Q", "/EXE:LZX", "*"], cwd=path,
        stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", check=False,
    )
    if done.returncode != 0:
        raise OSError(f"compact failed: {(done.stderr or done.stdout).strip()[-300:] or done.returncode}")


def _copy_compressed(source: str, target: str) -> None:
    done = subprocess.run(
        ["/usr/bin/ditto", "--noclone", "--hfsCompression", source, target],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", check=False,
    )
    if done.returncode != 0:
        raise OSError(f"ditto failed: {done.stderr.strip()[-300:] or done.returncode}")


def _exchange(one: str, other: str) -> None:
    """Swaps two folders in one step: there is no moment without a target folder."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renamex_np(os.fsencode(one), os.fsencode(other), _RENAME_SWAP) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), one)


def _remove(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)


__all__ = ["COPY_SUFFIX", "DEFAULT_IDLE_DAYS", "compress_targets", "compress_tree", "disk_usage_of", "unsupported_reason"]
