"""smart_drive.core.secret_scan - Finds passwords, tokens and private keys written inside a repository's files.

A file name says little: a signing key in `application.properties` looks like any other setting. This reads the files
git tracks or would add, with `git grep`, and says in which file and line something looks like a secret. It never
returns the value.
"""

from __future__ import annotations

import os
import re
import subprocess
from typing import Dict, List, Optional, Sequence, Tuple

from smart_drive.core.git_locks import NO_FSMONITOR

SCAN_TIMEOUT = 30
MAX_FINDINGS = 50

# What is known by its form, wherever it stands: (what it is, pattern that git grep -E and Python read alike)
_KNOWN_FORMS: Tuple[Tuple[str, str], ...] = (
    ("private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ("AWS access key", r"AKIA[0-9A-Z]{16}"),
    ("GitHub token", r"gh[pousr]_[A-Za-z0-9]{36}"),
    ("GitHub token", r"github_pat_[A-Za-z0-9_]{50,}"),
    ("GitLab token", r"glpat-[A-Za-z0-9_-]{20,}"),
    ("Anthropic API key", r"sk-ant-[A-Za-z0-9_-]{20,}"),
    ("OpenAI API key", r"sk-(proj-)?[A-Za-z0-9_-]{32,}"),
    ("Google API key", r"AIza[0-9A-Za-z_-]{35}"),
    ("Slack token", r"xox[abprs]-[0-9A-Za-z-]{10,}"),
    ("npm token", r"npm_[A-Za-z0-9]{36}"),
    ("Hugging Face token", r"hf_[A-Za-z]{30,}"),
)
_FORMS = [(kind, re.compile(r"(?<![A-Za-z0-9_-])" + pattern)) for kind, pattern in _KNOWN_FORMS]
# These are drawn from all three kinds of character; `sk-proj-my-own-test-key` is not
_MIXED = frozenset({"GitHub token", "Anthropic API key", "OpenAI API key", "Google API key", "npm token"})
# A key itself: the header alone on its line, or with the key behind it in one string. Code and prose only name it.
_WHOLE_KEY = re.compile(r"^-----BEGIN [A-Z ]*PRIVATE KEY-----$|PRIVATE KEY-----(\\r)?\\n[A-Za-z0-9+/=]{20,}")

# Settings files, where a name such as `jwt.secret` tells what the value is
_SETTINGS_FILES = (
    "*.properties", "*.yml", "*.yaml", "*.toml", "*.ini", "*.cfg", "*.conf", "*.json",
    ".npmrc", "**/.npmrc", ".pypirc", "**/.pypirc", ".envrc", "**/.envrc", ".netrc", "**/.netrc",
)  # fmt: skip
_SECRET_NAME = (
    r"(secret|secret[_.-]?key|password|passwd|pwd|token|api[_.-]?key|private[_.-]?key|access[_.-]?key|_auth)"
)
_SETTING = re.compile(
    r"(?P<name>[A-Za-z0-9_.\-/:]*" + _SECRET_NAME + r")[\"']?\s*[:=]\s*(?P<quote>[\"']?)(?P<value>.*)$", re.IGNORECASE
)
_PLACEHOLDER = re.compile(
    r"^[$%<{@#&*!|>\[]|\$\{|\{\{|your|change|example|placeholder|dummy|sample|redacted|xxxx|\*\*\*|todo|process\.env|"
    r"^(null|none|true|false|undefined)$",
    re.IGNORECASE,
)
_TEST_FOLDERS = frozenset({"test", "tests", "__tests__", "testdata", "fixtures", "spec", "specs", "mocks", "__mocks__"})
_LEFT_OUT = (
    ":(exclude,glob)**/node_modules/**",
    ":(exclude,glob)**/site-packages/**",
    ":(exclude)*.min.js",
    ":(exclude)*.map",
    ":(exclude)*package-lock.json",
)


def _grep(repo: str, *args: str) -> Optional[List[Tuple[str, int, str]]]:
    """(file, line number, line) for each match in the files git tracks or would add. None when git could not look."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    command = ["git", *NO_FSMONITOR, "-C", repo, "grep", "--untracked", "-I", "-n", "-z", "--no-color", *args]
    try:
        res = subprocess.run(command, capture_output=True, timeout=SCAN_TIMEOUT, env=env, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode not in (0, 1):  # 1: nothing found
        return None
    found: List[Tuple[str, int, str]] = []
    for raw in res.stdout.decode("utf-8", errors="replace").split("\n"):
        path, _, rest = raw.partition("\0")
        match = re.match(r"(\d+)[\0:](.*)", rest, re.DOTALL)  # git before 2.20 wrote a colon after the number
        if match:
            found.append((path, int(match.group(1)), match.group(2)))
    return found


def _known_form(line: str) -> Optional[str]:
    for kind, pattern in _FORMS:
        for match in pattern.finditer(line):
            if kind == "private key":
                if _WHOLE_KEY.search(line.strip()):
                    return kind
            elif not _made_up(match.group(0), mixed=kind in _MIXED):
                return kind
    return None


def _made_up(token: str, mixed: bool) -> bool:
    """Whether a token is the sample of a manual or of a test: a word, a count (`123456`, `abcdef`), or xxxxxxxx."""
    body = token[8:]
    if len(set(body)) < 7 or re.search(r"example|fake|dummy|test", body, re.IGNORECASE):
        return True
    if mixed and not all(re.search(kind, body) for kind in ("[a-z]", "[A-Z]", "[0-9]")):
        return True
    run = 1
    for before, after in zip(body, body[1:]):
        run = run + 1 if ord(after) - ord(before) == 1 or before + after == "90" else 1
        if run >= 6:
            return True
    return False


def _named_setting(line: str) -> Optional[str]:
    """The name of a setting whose value reads like a real secret."""
    if line.lstrip().startswith(("#", "//", ";")):
        return None
    match = _SETTING.search(line)
    if not match:
        return None
    value = match.group("value").strip()
    if match.group("quote"):
        value = value.split(match.group("quote"), 1)[0]
    else:
        value = re.split(r"\s+[#;]", value, maxsplit=1)[0].rstrip(", ")
    if len(value) < 8 or re.search(r"\s", value) or _PLACEHOLDER.search(value) or "://" in value:
        return None
    if len(value) < 20 and value.rstrip(":?!.*").isalpha():  # a word: the label of a form, `postgres`
        return None
    name = match.group("name").strip(".-/:")
    return name if name and "public" not in name.lower() else None


def find_secrets_in_files(repo: str, skip: Sequence[str] = ()) -> Optional[List[Dict[str, object]]]:
    """Files and lines of a repository that look like they hold a secret: [{path, line, what}], never the value.

    `skip` holds paths reported elsewhere. None means that git could not search the repository.
    """
    known = _grep(repo, "-E", *(part for _, pattern in _KNOWN_FORMS for part in ("-e", pattern)), "--", ".", *_LEFT_OUT)
    named = _grep(repo, "-i", "-E", "-e", _SECRET_NAME + "[\"']?[[:space:]]*[:=]", "--", *_SETTINGS_FILES, *_LEFT_OUT)
    if known is None or named is None:
        return None
    left_out = set(skip)
    found: Dict[Tuple[str, int], str] = {}
    for path, number, line in known:
        kind = _known_form(line)
        if kind and not (kind == "private key" and _in_tests(path)):
            found[(path, number)] = kind
    for path, number, line in named:
        if (path, number) in found or _in_tests(path) or _is_sample(path):
            continue
        name = _named_setting(line)
        if name:
            found[(path, number)] = f"value of {name}"
    return [
        {"path": path, "line": number, "what": what}
        for (path, number), what in sorted(found.items())
        if path not in left_out
    ][:MAX_FINDINGS]


def _in_tests(path: str) -> bool:
    return not _TEST_FOLDERS.isdisjoint(path.lower().split("/")[:-1])


def _is_sample(path: str) -> bool:
    """A file that shows the form without the values (`application-example.yml`)."""
    name = path.rsplit("/", 1)[-1].lower()
    return re.search(r"(^|[._-])(example|sample|template|dist|defaults?|schema)([._-]|$)", name) is not None


__all__ = ["find_secrets_in_files"]
