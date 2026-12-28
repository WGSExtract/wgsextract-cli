"""Keep PR pytest on macOS for platform-specific inputs; nightly stays full."""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

# Include platform branches even when their other side is Windows or Linux:
# changes to a fallback can break macOS without spelling Darwin in that branch.
PLATFORM_CODE = re.compile(
    r"\b(?:sys\.platform|os\.name|platform\.(?:system|machine)|"
    r"runtime\.GOOS|__APPLE__|TARGET_OS_MAC|_WIN32|__linux__|uname|(?-i:APPLE|WIN32)|CMAKE_OSX_\w+)\b|"
    r"go:build|cfg\([^)]*target_os|(?<!\w)-framework\b|"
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
MACOS_TEST = re.compile(r"darwin|exfat_(?:volume|mount)|mps", re.IGNORECASE)
MACOS_GUARD = re.compile(
    r"(?:sys\.platform|platform\.system\(\)).{0,100}(?:darwin|Darwin)|"
    r"\b(?:torch\.)?backends\.mps\.(?:is_available|is_built)\s*\("
)
EXFAT_FIXTURES = {"exfat_volume", "exfat_mount"}


def macos_only_test(source: str, *, platform_guards: bool = False) -> bool:
    """Recognise native skip guards and fixture use, not compatibility-table text."""
    if not MACOS_TEST.search(source) and not (
        platform_guards and PLATFORM_CODE.search(source)
    ):
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return True
    bindings = {
        target.id: node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }

    def guard(expression: ast.AST, seen: frozenset[str] = frozenset()) -> bool:
        pattern = PLATFORM_CODE if platform_guards else MACOS_GUARD
        if pattern.search(ast.unparse(expression)):
            return True
        return any(
            guard(bindings[node.id], seen | {node.id})
            for node in ast.walk(expression)
            if isinstance(node, ast.Name)
            and node.id in bindings
            and node.id not in seen
        )

    def native_fixture(name: str) -> bool:
        return name in EXFAT_FIXTURES or (
            platform_guards
            and bool(re.search(r"(?:^|_)mps(?:_|$)", name, re.IGNORECASE))
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.arg) and native_fixture(node.arg):
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if (
                node.func.attr in {"skipif", "skipIf", "skipUnless"}
                and node.args
                and guard(node.args[0])
            ):
                return True
            if node.func.attr in {"getfixturevalue", "usefixtures"} and any(
                isinstance(arg, ast.Constant)
                and isinstance(arg.value, str)
                and native_fixture(arg.value)
                for arg in node.args
            ):
                return True
        if (
            isinstance(node, ast.If)
            and guard(node.test)
            and (
                platform_guards
                or any(
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "skip"
                    for statement in node.body
                    for call in ast.walk(statement)
                )
            )
        ):
            return True
    return False


NATIVE_MACOS_CODE = re.compile(r"metal|objc", re.IGNORECASE)


def platform_code_relevant(path: str, source: str) -> bool:
    return bool(PLATFORM_CODE.search(source)) or (
        path.startswith("native/") and bool(NATIVE_MACOS_CODE.search(source))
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
        if platform_code_relevant(path, source):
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
            if macos_only_test(source):
                return True
    return False


def macos_diff_relevant(base: str, head: str, *, repository: Path) -> bool:
    """Retain deleted platform branches, even when the new file is portable."""
    command = [
        "git",
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--unified=0",
        f"{base}...{head}",
        "--",
    ]
    try:
        for paths, pattern in (
            ([":(exclude)*.md"], PLATFORM_CODE),
            (["native/", ":(exclude)*.md"], NATIVE_MACOS_CODE),
        ):
            diff = subprocess.check_output(
                [*command, *paths],
                cwd=repository,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if pattern.search(diff):
                return True
    except (OSError, subprocess.SubprocessError):
        return True
    return False


def macos_diff_sources(
    base: str, head: str, paths: list[str], *, repository: Path
) -> list[str]:
    """Attribute removed platform branches; unreadable diff structure retains all inputs."""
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
            ],
            cwd=repository,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return paths
    relevant: set[str] = set()
    for block in re.split(r"(?m)^diff --git ", diff)[1:]:
        names = []
        for line in block.splitlines():
            if line.startswith("@@"):
                break
            if line.startswith(("--- ", "+++ ")):
                name = line[4:]
                if name == "/dev/null":
                    continue
                if not name.startswith(("a/", "b/")):
                    return paths
                names.append(name[2:])
        if not names:
            # Binary/rename-only patches have no source body to classify.
            return paths
        for name in names:
            if not name.endswith(".md") and platform_code_relevant(name, block):
                relevant.add(name)
    return sorted(relevant)
