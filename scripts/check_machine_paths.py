"""Reject hard-coded user home paths and private hostnames in tracked text."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence, Set
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST = Path("scripts/check_machine_paths_allowlist.json")
# A path must start at a token boundary, not in a relative path or an HTTP URL.
_HOME = re.compile(
    r"(?:(?<![\w./~%-])|(?<=file://)|(?<=\\[tnr]))"
    r"(?P<path>(?:(?:/mnt/[a-z](?=/Users/)|/var(?=/home/))?/(?:home|Users)/[\w][\w.-]*|"
    r"[a-z]:[/\\]+users[/\\]+[\w][\w.-]*(?:(?: [\w.-]+)+(?=[/\\\"'`)]|$))?))",
    re.IGNORECASE,
)
_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_SINGLE_HOST = rf"(?=[a-z0-9-]*[a-z]){_HOST_LABEL}"
_SHELL_HOST = rf"{_SINGLE_HOST}(?:\.local)?"
_UNC_HOST = rf"(?=[a-z0-9.-]*[a-z]){_HOST_LABEL}(?:\.{_HOST_LABEL})*"
_HOST_FLAGS = re.IGNORECASE | re.ASCII
_PLACEHOLDER_HOSTS = {
    "x",
    "h",
    "n",
    "host",
    "server",
    "example",
    "mock",
    "fake",
    "user",
    "localhost",
}
_HOST = re.compile(
    # Require context for mDNS names: `.local` is also a source attribute.
    rf"(?:^|[\"'`/@=])(?P<local>{_HOST_LABEL}\.local)\.?(?=[:/\s\"'`,;]|$)"
    rf"|(?<![\w.-])(?P<private>(?:{_HOST_LABEL}\.)+(?:lan|localdomain|internal|home\.arpa|ts\.net))"
    r"\.?(?=[:/\s\"'`,;]|$)"
    # If userinfo is present, do not retry with the username as the hostname.
    r"|\b(?:https?|ssh|smb)://(?:[^\s/@\"'`]+@|(?![^\s/@\"'`]*@))"
    rf"(?P<single>{_SINGLE_HOST})(?=[:/\s\"'`]|$)"
    rf"|\b[\w.-]+@(?P<scp>{_SHELL_HOST})(?=:[/~])"
    rf"|(?:^|[\s\"'`])(?P<sep>\\{{1,2}})(?P=sep)(?P<unc>{_UNC_HOST})(?P=sep)[\w$]",
    _HOST_FLAGS,
)
_REMOTE_COMMAND = re.compile(
    r"(?:^\s*|[;|&`$][ \t]*|\brun:[ \t]*)(ssh|scp|rsync)[ \t]+"
)
_TRANSFER_COMMAND = re.compile(r"\b(?:scp|rsync)[ \t]+")
_SSH_DESTINATION = re.compile(
    rf"(?:[\w.-]+@)?(?P<host>{_SHELL_HOST})(?=[\s\"'`]|$)", _HOST_FLAGS
)
_SSH_OPTIONS_WITH_ARGUMENT = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
_SHELL_ARGUMENT = re.compile(r"""(?:\\.|[^\s"'`;|&]+|"[^"]*"|'[^']*'|`[^`]*`)+[ \t]*""")
_REMOTE_PATH = re.compile(
    rf"(?<![\w.@/\\:=-])(?:[\w.-]+@|(?![a-z]:))(?P<host>{_SHELL_HOST})"
    r"(?=:(?!//)[^\s\"'`\\:;|&<>])",
    _HOST_FLAGS,
)


def _ssh_destination_offset(line: str, start: int) -> int:
    while line.startswith("-", start) and (
        option := _SHELL_ARGUMENT.match(line, start)
    ):
        start = option.end()
        flags = option[0].rstrip()
        if flags == "--":
            break
        for index, flag in enumerate(flags[1:], 1):
            if flag in _SSH_OPTIONS_WITH_ARGUMENT:
                if index == len(flags) - 1:
                    argument = _SHELL_ARGUMENT.match(line, start)
                    if argument is None:
                        return len(line)
                    start = argument.end()
                break
    return start


def _shell_command_end(line: str, start: int) -> int:
    """Keep quoted arguments and command substitutions across shell separators."""
    closers: list[str] = []
    offset = start
    while offset < len(line):
        char = line[offset]
        closer = closers[-1] if closers else ""
        if char == "\\" and closer != "'":
            offset += 2
            continue
        if closer in {"'", '"', "`"}:
            if char == closer:
                closers.pop()
            elif closer == '"' and line.startswith("$(", offset):
                closers.append(")")
                offset += 1
        elif char in {"'", '"', "`"}:
            closers.append(char)
        elif line.startswith("$(", offset):
            closers.append(")")
            offset += 1
        elif closer == ")":
            if char == "(":
                closers.append(")")
            elif char == ")":
                closers.pop()
        elif char in ";|&":
            return offset
        offset += 1
    return len(line)


def _host_references(line: str) -> Iterator[str]:
    hosts = {
        match.span(group): match[group]
        for match in _HOST.finditer(line)
        for group in ("local", "private", "single", "scp", "unc")
        if match[group] is not None
    }
    commands = list(_REMOTE_COMMAND.finditer(line))
    for command in commands:
        if command[1] == "ssh":
            start = _ssh_destination_offset(line, command.end())
            if match := _SSH_DESTINATION.match(line, start):
                hosts[match.span("host")] = match["host"]
    transfer = next((command for command in commands if command[1] != "ssh"), None)
    while transfer is not None:
        end = _shell_command_end(line, transfer.end())
        for match in _REMOTE_PATH.finditer(line, transfer.end(), end):
            hosts[match.span("host")] = match["host"]
        # A later transfer may be wrapped in sudo, time or a subshell.
        transfer = _TRANSFER_COMMAND.search(line, end)
    for _, host in sorted(hosts.items()):
        if host.lower() not in _PLACEHOLDER_HOSTS:
            yield host.lower()


# Skip binary payloads, but support BOM-marked UTF-16 as well as UTF-8 text.
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")


def _git_paths(root: Path, *args: str) -> Iterator[str]:
    names = subprocess.check_output(["git", *args, "-z"], cwd=root)
    return (os.fsdecode(name) for name in names.split(b"\0") if name)


def tracked_text(
    root: Path, paths: Set[str] | None = None
) -> Iterator[tuple[str, str]]:
    names = (
        dict.fromkeys(_git_paths(root, "ls-files")) if paths is None else sorted(paths)
    )
    for name in names:
        relative = Path(name)
        path = root / relative
        if relative == ALLOWLIST:
            continue
        if path.is_symlink():
            yield relative.as_posix(), os.readlink(path)
            continue
        if not path.is_file():
            continue
        content = path.read_bytes()
        if content.startswith(_UTF16_BOMS):
            yield relative.as_posix(), content.decode("utf-16", errors="replace")
        elif b"\0" not in content:
            yield relative.as_posix(), content.decode("utf-8", errors="surrogateescape")


def machine_references(text: str) -> Iterator[tuple[int, str]]:
    """Yield line numbers and normalized home roots or hostnames."""
    path_markers = ("/home/", "/users/", "\\users\\", "/users\\", "\\users/")
    host_markers = (
        ".local",
        ".lan",
        ".internal",
        ".home.arpa",
        ".ts.net",
        "://",
        "ssh ",
        "ssh\t",
        "scp ",
        "scp\t",
        "rsync ",
        "rsync\t",
        "@",
        "\\\\",
    )
    lowered = text.lower()
    scan_paths = any(marker in lowered for marker in path_markers)
    scan_hosts = any(marker in lowered for marker in host_markers)
    if not (scan_paths or scan_hosts):
        return
    for line, text_line in enumerate(text.splitlines(), 1):
        if scan_paths and ("/" in text_line or "\\" in text_line):
            for match in _HOME.finditer(text_line):
                path = match["path"].rstrip(".")
                if path[1] == ":":
                    path = re.sub(r"[/\\]+", "/", path).lower()
                yield line, path
        if scan_hosts and any(marker in text_line.lower() for marker in host_markers):
            for host in _host_references(text_line):
                yield line, host


def find_machine_references(
    root: Path,
    allowlist: Mapping[str, Mapping[str, int]],
    paths: Set[str] | None = None,
    *,
    deleted: Set[str] = frozenset(),
) -> list[str]:
    findings = []
    counts: Counter[tuple[str, str]] = Counter()
    for path, text in tracked_text(root, None if paths is None else paths - deleted):
        allowed = allowlist.get(path, {})
        for line, reference in machine_references(text):
            counts[path, reference] += 1
            if counts[path, reference] > allowed.get(reference, 0):
                findings.append(
                    f"{path}:{line}: machine-specific path or host: {reference}"
                )
    for path, references in allowlist.items():
        if paths is not None and path not in paths and path not in deleted:
            continue
        for reference, allowed_count in references.items():
            observed = counts[path, reference]
            if observed < allowed_count:
                findings.append(
                    f"{path}: stale allowance for {reference}: {observed} sites (allowed {allowed_count}); "
                    f"{'lower to ' + str(observed) if observed else 'remove the entry'}"
                )
    return findings


def main(argv: Sequence[str] = ()) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--changed",
        action="store_true",
        help="check only the supplied paths and staged deletions",
    )
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args(argv)
    if args.paths and not args.changed:
        parser.error("paths require --changed")
    paths: set[str] | None = None
    deleted: set[str] = set()
    if args.changed:
        paths = set(args.paths)
        deleted = set(
            _git_paths(
                ROOT,
                "diff",
                "--cached",
                "--name-only",
                "--no-renames",
                "--diff-filter=D",
            )
        )
        # Rules and allowance changes can affect files outside this commit.
        if (paths | deleted) & {ALLOWLIST.as_posix(), "scripts/check_machine_paths.py"}:
            paths = None
    allowlist = cast(
        dict[str, dict[str, int]],
        json.loads((ROOT / ALLOWLIST).read_text(encoding="utf-8")),
    )
    findings = find_machine_references(ROOT, allowlist, paths, deleted=deleted)
    if findings:
        print("Use portable paths and host placeholders in tracked files:")
        print(*findings, sep="\n")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
