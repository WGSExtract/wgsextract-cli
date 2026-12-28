"""Keep PR pytest on macOS for platform-specific inputs; nightly stays full."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

# Include platform branches even when their other side is Windows or Linux:
# changes to a fallback can break macOS without spelling Darwin in that branch.
PLATFORM_CODE = re.compile(
    r"\b(?:sys\.platform|os\.name|platform\.(?:system|machine)|"
    r"runtime\.GOOS|__APPLE__|TARGET_OS_MAC|_WIN32|__linux__|uname|APPLE|WIN32|CMAKE_OSX_\w+)\b|"
    r"go:build|cfg\([^)]*target_os|-framework\b|"
    r"\b(?:darwin|macos|osx|apple-darwin|(?:verify_)?mps|exfat_(?:volume|mount)|apple[ _-]+silicon)\b",
    re.IGNORECASE,
)
MACOS_PATH = re.compile(r"(?:^|[/_.-])(?:macos|darwin|osx)(?:$|[/_.-])", re.I)
SOURCE_SUFFIXES = {
    ".py",
    ".go",
    ".rs",
    ".c",
    ".h",
    ".cpp",
    ".cc",
    ".cmake",
    ".patch",
    ".sh",
    ".toml",
    ".yml",
    ".yaml",
}
MACOS_TEST = re.compile(
    r"(?:sys\.platform|platform\.system\(\)).{0,100}(?:darwin|Darwin)|"
    r"\b(?:exfat_(?:volume|mount)|(?:verify_)?mps|Apple Silicon)\b"
)


def macos_platform_relevant(
    paths: list[str], selection: list[str] | str, *, repository: Path
) -> bool:
    """Route changed platform code and selected tests with native Mac guards."""
    for path in paths:
        if path.endswith(".md"):
            continue
        if (
            MACOS_PATH.search(path)
            or Path(path).suffix in {".mm", ".metal", ".swift"}
            or (path.startswith("native/") and path.endswith("_source.h.in"))
        ):
            return True
        if (
            Path(path).suffix not in SOURCE_SUFFIXES
            and Path(path).name != "CMakeLists.txt"
        ):
            continue
        try:
            source = (repository / path).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            # Deleted/unreadable source cannot prove the absence of a platform branch.
            return True
        if PLATFORM_CODE.search(source):
            return True
    # An all-tests fallback for shared inputs must not itself select macOS.
    # Explicit dependency selections can still reach a native-only regression.
    if isinstance(selection, list):
        for target in selection:
            path = target.split("::", 1)[0]
            if MACOS_PATH.search(path):
                return True
            try:
                source = (repository / path).read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            if MACOS_TEST.search(source):
                return True
    return False


def macos_diff_relevant(base: str, head: str, *, repository: Path) -> bool:
    """Retain deleted platform branches, even when the new file is portable."""
    try:
        diff = subprocess.check_output(
            [
                "git",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--unified=0",
                f"{base}...{head}",
                "--",
                ":(exclude)*.md",
            ],
            cwd=repository,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return True
    return bool(PLATFORM_CODE.search(diff))
