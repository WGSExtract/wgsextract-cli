"""Reject hard-coded user home paths and private hostnames in tracked text."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST = Path("scripts/check_machine_paths_allowlist.json")
# A path must start at a token boundary, not in a relative path or an HTTP URL.
_HOME = re.compile(
    r"(?:(?<![\w./~%-])|(?<=file://)|(?<=\\[tnr]))"
    r"(?P<path>(?:/(?:home|Users)/[\w][\w.-]*|"
    r"[a-z]:[/\\]+users[/\\]+[\w][\w.-]*(?:(?: [\w.-]+)+(?=[/\\\"'`)]|$))?))",
    re.IGNORECASE,
)
_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_HOST = re.compile(
    # Require context for mDNS names: `.local` is also a source attribute.
    rf"(?:^|[\"'`/@=])(?P<local>{_HOST_LABEL}\.local)\.?(?=[:/\s\"'`,;]|$)"
    rf"|(?<![\w.-])(?P<private>(?:{_HOST_LABEL}\.)+(?:lan|localdomain|internal|home\.arpa|ts\.net))"
    r"\.?(?=[:/\s\"'`,;]|$)"
    r"|(?:\b(?:https?|ssh|smb)://(?:[^\s/@\"']+@)?|(?:^\s*|`)(?-i:ssh)[ \t]+(?:[\w.-]+@)?)"
    rf"(?P<single>(?=[a-z0-9-]*[a-z]){_HOST_LABEL})(?=[:/\s\"'`]|$)"
    rf"|\b[\w.-]+@(?P<scp>{_HOST_LABEL})(?=:[/~])"
    rf"|(?:^|[\s\"'`])(?P<sep>\\{{1,2}})(?P=sep)(?P<unc>(?=[a-z0-9-]*[a-z]){_HOST_LABEL})(?P=sep)[\w$]",
    re.IGNORECASE | re.ASCII,
)
# Skip binary payloads, but support BOM-marked UTF-16 as well as UTF-8 text.
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")


def tracked_text(root: Path) -> Iterator[tuple[str, str]]:
    names = subprocess.check_output(["git", "ls-files", "-z"], cwd=root)
    for name in dict.fromkeys(names.split(b"\0")):
        if not name:
            continue
        relative = Path(os.fsdecode(name))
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
            for match in _HOST.finditer(text_line):
                host = (
                    match["local"]
                    or match["private"]
                    or match["single"]
                    or match["scp"]
                    or match["unc"]
                ).lower()
                if host != "localhost":
                    yield line, host


def find_machine_references(
    root: Path, allowlist: Mapping[str, Mapping[str, int]]
) -> list[str]:
    findings = []
    for path, text in tracked_text(root):
        counts: Counter[str] = Counter()
        allowed = allowlist.get(path, {})
        for line, reference in machine_references(text):
            counts[reference] += 1
            if counts[reference] > allowed.get(reference, 0):
                findings.append(
                    f"{path}:{line}: machine-specific path or host: {reference}"
                )
    return findings


def main() -> int:
    allowlist = cast(
        dict[str, dict[str, int]],
        json.loads((ROOT / ALLOWLIST).read_text(encoding="utf-8")),
    )
    findings = find_machine_references(ROOT, allowlist)
    if findings:
        print("Use portable paths and host placeholders in tracked files:")
        print(*findings, sep="\n")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
