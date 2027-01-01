"""smart_drive.indexer.excludes - Which folders the search index leaves out of a drive.

The defaults (system, game and the tool's own folders) come from core/config.py. A drive can add its own rules, kept in
`<root>/.smart_drive/config.json` under `index_exclude`, so every command and the MCP server follow them, and not only
the run they were given to. Rules are read in order and the last one that matches decides, as in a .gitignore:

    node_modules        any folder of that name, whatever its case
    *-wt                any folder whose name matches
    work/big-data       that one folder, by its path from the drive root; `*` stands for part of one name
    /Backup             only the folder of that name at the drive root
    !Downloads          index it after all, although a default or an earlier rule leaves it out

As in a .gitignore, nothing below a folder that is left out is looked at, so `!work/keep` has no effect under `work`.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from smart_drive.core.config import DEFAULT_EXCLUDE_DIRS

logger = logging.getLogger("smart_drive.indexer.excludes")

CONFIG_KEY = "index_exclude"

# The tool's own state. Indexing the index makes every `update` find changes, so no rule brings these back.
ALWAYS_LEFT_OUT = frozenset({".smart_drive", ".smart_drive_manager"})


class ExcludeRuleError(ValueError):
    """A rule that cannot be used, or a settings file it cannot be kept in."""


def settings_path(root: str) -> str:
    """The drive's own settings file."""
    return os.path.join(root, ".smart_drive", "config.json")


def _read_settings(root: str) -> Dict[str, Any]:
    """The drive's settings, {} when it has none. Raises ExcludeRuleError when the file is there but unusable."""
    path = settings_path(root)
    try:
        with open(path, encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as err:
        raise ExcludeRuleError(f"{path} cannot be read ({err})") from err
    if not isinstance(data, dict):
        raise ExcludeRuleError(f"{path} does not hold a JSON object")
    return data


def normalize_rule(rule: str) -> str:
    """A rule as it is kept: forward slashes, '!' first, '/' in front only to mean the drive root.

    Raises ExcludeRuleError when nothing usable is left.
    """
    text = str(rule).strip()
    keep = text.startswith("!")
    if keep:
        text = text[1:].strip()
    text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    at_root = text.startswith("/")
    text = re.sub("/{2,}", "/", text).strip("/")
    if not text or {".", ".."} & set(text.split("/")) or ":" in text:
        raise ExcludeRuleError(f"'{rule}' is not a folder name, a pattern or a path from the drive root")
    if at_root and "/" not in text:
        text = f"/{text}"
    return f"!{text}" if keep else text


def _rule_for(root: str, folder: str) -> str:
    """The rule for what a person typed: a full path on this drive becomes its path from the root."""
    text = str(folder).strip()
    if os.path.isabs(text):
        full, top = os.path.realpath(text), os.path.realpath(root)
        rel = os.path.relpath(full, top) if os.path.splitdrive(full)[0] == os.path.splitdrive(top)[0] else ".."
        if not rel.startswith(".."):
            return normalize_rule(f"/{rel}")
        # `/media` is the folder at the drive root, also on a system that has a /media of its own
        if os.path.exists(text) and not re.fullmatch(r"/[^/\\]+/?", text):
            raise ExcludeRuleError(f"'{folder}' is not on this drive ({root})")
    return normalize_rule(text)


def _places(rule: str) -> List[str]:
    """Paths that stand for all a rule covers: a name counts at the drive root and below any folder."""
    return [rule.strip("/")] if "/" in rule else [rule, f"\0/{rule}"]


def load_rules(root: str) -> List[str]:
    """The drive's own rules. A file that cannot be used is logged and counts as having none."""
    try:
        raw = _read_settings(root).get(CONFIG_KEY, [])
    except ExcludeRuleError as err:
        logger.warning("The folders to leave out of the index were not read: %s", err)
        return []
    rules: List[str] = []
    for item in [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []:
        try:
            rules.append(normalize_rule(item))
        except ExcludeRuleError as err:
            logger.warning("%s: %s", CONFIG_KEY, err)
    return rules


def change_rules(root: str, exclude: Iterable[str] = (), include: Iterable[str] = ()) -> List[str]:
    """Adds folders to leave out (`exclude`) and to index after all (`include`), keeps them, and returns the rules.

    Asking for the opposite of a rule takes that rule away. `!name` is only added when something else, a default or a
    pattern, would still leave the folder out.
    """
    settings = _read_settings(root)
    rules = load_rules(root)
    for raw in exclude:
        rule = _rule_for(root, raw)
        if rule.startswith("!"):
            raise ExcludeRuleError(f"'{raw}' starts with '!': use the option that includes a folder")
        rules = [r for r in rules if r.lower() not in (rule.lower(), f"!{rule}".lower())]
        if not all(map(FolderExcludes(rules=rules).why_rule, _places(rule))):
            rules.append(rule)
    for raw in include:
        rule = _rule_for(root, raw).lstrip("!")
        if rule.rsplit("/", 1)[-1].lower() in ALWAYS_LEFT_OUT:
            raise ExcludeRuleError(f"'{raw}' holds the index itself and is never indexed")
        rules = [r for r in rules if r.lower() not in (rule.lower(), f"!{rule}".lower())]
        if any(map(FolderExcludes(rules=rules).why_rule, _places(rule))):
            rules.append(f"!{rule}")
        above = FolderExcludes(rules=rules).why(rule.strip("/"))
        if above is not None:
            raise ExcludeRuleError(f"'{raw}' stays out because '{above}' leaves out a folder above it; include that one")

    settings[CONFIG_KEY] = rules
    path = settings_path(root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(settings, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    os.replace(temporary, path)
    return rules


def _name_matches(pattern: str, name: str) -> bool:
    """Whether a folder name fits a pattern. `app [old]` is also its own name, which as a pattern it would not fit."""
    return pattern == name or fnmatch.fnmatchcase(name, pattern)


class FolderExcludes:
    """Answers whether the index enters a folder."""

    def __init__(self, names: Optional[Iterable[str]] = None, rules: Sequence[str] = ()) -> None:
        """`names` are the folder names left out when no rule says otherwise; None for the defaults."""
        self.always = ALWAYS_LEFT_OUT if names is None else frozenset()
        self.names = frozenset(n.lower() for n in (DEFAULT_EXCLUDE_DIRS if names is None else names))
        self.rules = list(rules)
        # (rule, its parts, whether it is for the whole path and not the name, whether it leaves out), last rule first
        self._parsed: List[Tuple[str, List[str], bool, bool]] = []
        for rule in reversed(self.rules):
            leaves_out = not rule.startswith("!")
            text = (rule if leaves_out else rule[1:]).lower()
            self._parsed.append((rule, text.strip("/").split("/"), "/" in text, leaves_out))

    def why_rule(self, rel_path: str) -> Optional[str]:
        """The rule or default that leaves out the folder itself, without looking at the folders above it."""
        parts = rel_path.lower().split("/")
        name = parts[-1]
        if name in self.always:
            return name
        for rule, patterns, by_path, leaves_out in self._parsed:
            if by_path:
                fits = len(parts) == len(patterns) and all(map(_name_matches, patterns, parts))
            else:
                fits = _name_matches(patterns[0], name)
            if fits:
                return rule if leaves_out else None
        return name if name in self.names else None

    def why(self, rel_path: str) -> Optional[str]:
        """What keeps this folder (its path from the root, with '/') out of the index, itself or one above it.

        None when it is indexed.
        """
        parts = [part for part in rel_path.split("/") if part]
        for end in range(1, len(parts) + 1):
            reason = self.why_rule("/".join(parts[:end]))
            if reason is not None:
                return reason
        return None


__all__ = [
    "CONFIG_KEY",
    "ExcludeRuleError",
    "FolderExcludes",
    "change_rules",
    "load_rules",
    "normalize_rule",
    "settings_path",
]
