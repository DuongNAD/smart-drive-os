"""smart_drive.core.macos - What macOS knows about a volume, and what in macOS points into it.

- ``volume_facts``: bus, solid state, SMART and TRIM of the disk behind a mount point (`diskutil`, `system_profiler`).
- ``launchd_references``: the paths that launch agents and daemons run, start in or watch.
- ``dock_references``: the applications, folders and files kept in the Dock.

Reading only, best effort: a tool that is missing, slow or denied, or a property list that cannot be parsed, gives
nothing instead of an error. The parsers take plain data, so they are tested on every system.

100% Python Standard Library.
"""

from __future__ import annotations

import plistlib
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse

# command -> what it printed; None when it could not be run or did not succeed
Runner = Callable[[Sequence[str]], Optional[bytes]]
Reference = Tuple[str, str]  # (what refers, the path it refers to)

SYSTEM_LAUNCHD_DIRS = (Path("/Library/LaunchAgents"), Path("/Library/LaunchDaemons"))
_LAUNCHD_PATH_KEYS = ("Program", "WorkingDirectory", "StandardOutPath", "StandardErrorPath")
_LAUNCHD_LIST_KEYS = ("WatchPaths", "QueueDirectories")
_WHOLE_DISK = re.compile(r"^(disk\d+)")


@dataclass(frozen=True)
class VolumeFacts:
    """The disk behind a volume. ``None`` means macOS does not say."""

    bus: str = ""
    solid_state: Optional[bool] = None
    trim: Optional[bool] = None
    smart: str = ""  # "Verified", "Failing", "Not Supported"...

    def trim_message(self) -> str:
        kind = {True: "SSD", False: "hard disk", None: "drive"}[self.solid_state]
        where = f"{self.bus} {kind}" if self.bus else kind
        if self.trim is None:
            return f"macOS does not report TRIM for this {where}"
        return f"TRIM {'enabled' if self.trim else 'disabled'}, reported by macOS for this {where}"


def _run(command: Sequence[str]) -> Optional[bytes]:
    try:
        done = subprocess.run(list(command), capture_output=True, timeout=20, stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _plist(data: Optional[bytes]) -> Any:
    try:
        return plistlib.loads(data) if data else None
    except Exception:  # expat, ValueError, OverflowError...: plistlib raises many kinds for a damaged file
        return None


def _physical_disks(info: Dict[str, Any]) -> List[str]:
    """The whole disks that hold the volume: an APFS volume sits on a synthesized disk, its store on the real one."""
    names = [s.get("APFSPhysicalStore") for s in info.get("APFSPhysicalStores") or [] if isinstance(s, dict)]
    names = names or [info.get("ParentWholeDisk"), info.get("DeviceIdentifier")]
    found = [m.group(1) for m in (_WHOLE_DISK.match(n) for n in names if isinstance(n, str)) if m]
    return list(dict.fromkeys(found))


def _dicts(node: Any) -> Iterator[Dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            yield from _dicts(child)


def _reported_trim(profile: Any, disks: Sequence[str]) -> Optional[bool]:
    for item in _dicts(profile):
        if item.get("bsd_name") not in disks:
            continue
        for key, value in item.items():
            if key.endswith("trim_support") and isinstance(value, str):
                return value.strip().lower() == "yes"
    return None


def volume_facts(mount_point: str, run: Runner = _run) -> VolumeFacts:
    """What `diskutil` and `system_profiler` say about the disk behind ``mount_point``."""
    info = _plist(run(["/usr/sbin/diskutil", "info", "-plist", mount_point]))
    if not isinstance(info, dict):
        return VolumeFacts()
    bus = str(info.get("BusProtocol") or "")
    solid = info.get("SolidState")
    trim = None
    if bus.upper() != "USB":  # the profiler lists TRIM for NVMe and SATA only, and takes seconds
        profile = _plist(run(["/usr/sbin/system_profiler", "-xml", "SPNVMeDataType", "SPSerialATADataType"]))
        trim = _reported_trim(profile, _physical_disks(info))
    return VolumeFacts(bus, solid if isinstance(solid, bool) else None, trim, str(info.get("SMARTStatus") or ""))


def _absolute_paths(argument: str) -> List[str]:
    """`/a b/run`, `--config=/a/b` and `cd /a && ./run` (the script of `sh -c`) all name absolute paths."""
    if argument.startswith("/") and "\n" not in argument:
        found = [argument]
    else:
        found = []
    try:
        words = shlex.split(argument)
    except ValueError:
        words = argument.split()
    for word in words:
        value = word.partition("=")[2] if "=" in word and not word.startswith("/") else word
        if value.startswith("/"):
            found.append(value.rstrip(";"))
    return list(dict.fromkeys(found))


def launchd_references(home: Optional[Path] = None, system_dirs: Sequence[Path] = SYSTEM_LAUNCHD_DIRS) -> List[Reference]:
    """The paths used by the launch agents of the user (``home``) and of the whole computer (``system_dirs``)."""
    folders = [(home or Path.home()) / "Library" / "LaunchAgents", *system_dirs]
    found: List[Reference] = []
    for folder in folders:
        try:
            files = sorted(p for p in folder.iterdir() if p.suffix == ".plist" and not p.name.startswith("._"))
        except OSError:
            continue
        for file in files:
            try:
                job = _plist(file.read_bytes())
            except OSError:
                continue
            if not isinstance(job, dict):
                continue
            source = f"launchd job {job.get('Label') or file.stem}"
            paths = [job[key] for key in _LAUNCHD_PATH_KEYS if isinstance(job.get(key), str)]
            for key in _LAUNCHD_LIST_KEYS:
                entries = job.get(key) if isinstance(job.get(key), list) else []
                paths.extend(entry for entry in entries if isinstance(entry, str))
            arguments = job.get("ProgramArguments") if isinstance(job.get("ProgramArguments"), list) else []
            paths.extend(path for a in arguments if isinstance(a, str) for path in _absolute_paths(a))
            paths = [path for path in paths if path.startswith("/")]
            found.extend((source, path) for path in dict.fromkeys(paths))
    return found


def dock_references(home: Optional[Path] = None) -> List[Reference]:
    """The applications, folders and files the user keeps in the Dock."""
    try:
        data = ((home or Path.home()) / "Library" / "Preferences" / "com.apple.dock.plist").read_bytes()
    except OSError:
        return []
    dock = _plist(data)
    if not isinstance(dock, dict):
        return []
    found: List[Reference] = []
    for section in ("persistent-apps", "persistent-others"):
        for tile in dock.get(section) or []:
            tile_data = tile.get("tile-data") if isinstance(tile, dict) else None
            file_data = tile_data.get("file-data") if isinstance(tile_data, dict) else None
            url = file_data.get("_CFURLString") if isinstance(file_data, dict) else None
            if not isinstance(url, str):
                continue
            path = unquote(urlparse(url).path) if url.startswith("file:") else url
            if path.startswith("/"):
                found.append((f"Dock item {tile_data.get('file-label') or Path(path).stem}", path.rstrip("/") or "/"))
    return found


__all__ = ["VolumeFacts", "dock_references", "launchd_references", "volume_facts"]
