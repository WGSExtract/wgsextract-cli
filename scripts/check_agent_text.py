"""Keep agent instructions aliased and linked to existing docs."""

from __future__ import annotations

import argparse
import os
import posixpath
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING or __package__:
    from scripts.build_docs_html import github_slug
else:
    from build_docs_html import github_slug

ROOT = Path(__file__).resolve().parents[1]
INSTRUCTION_FILES = ("AGENTS.md", "gui/AGENTS.md")
ALIASES = {
    "CLAUDE.md": "AGENTS.md",
    ".github/copilot-instructions.md": "../AGENTS.md",
    "gui/CLAUDE.md": "AGENTS.md",
}
SKILLS = ".agents/skills"
LINK = re.compile(
    r"""(?<!!)\[[^\]]*\]\(\s*([^)\s]+)(?:\s+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^)\\])*\)))?\s*\)"""
)
FENCE = re.compile(r"^\s*(`{3,}(?!.*`)|~{3,})(.*)$")


class Finding(NamedTuple):
    path: str
    message: str


def required_instruction_files() -> tuple[str, ...]:
    seen: dict[str, None] = dict.fromkeys(INSTRUCTION_FILES)
    for alias, target in ALIASES.items():
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(alias), target))
        seen.setdefault(resolved, None)
    return tuple(seen)


def agent_text(root: Path) -> list[str]:
    paths = [path for path in required_instruction_files() if (root / path).is_file()]
    skills = root / SKILLS
    if skills.is_dir():
        paths += sorted(
            path.relative_to(root).as_posix() for path in skills.glob("*/SKILL.md")
        )
    return paths


def anchors(markdown: str) -> set[str]:
    counts: dict[str, int] = {}
    found = set()
    fenced = ""
    for line in markdown.splitlines():
        if match := FENCE.match(line):
            delimiter, suffix = match.groups()
            if not fenced:
                fenced = delimiter
            elif (
                delimiter[0] == fenced[0]
                and len(delimiter) >= len(fenced)
                and not suffix.strip()
            ):
                fenced = ""
        elif not fenced and (heading := re.match(r"#{1,6}\s+(.+?)\s*#*\s*$", line)):
            found.add(github_slug(heading[1], counts))
    return found


def link_findings(root: Path, path: str) -> list[Finding]:
    findings = []
    source = root / path
    markdown = source.read_text(encoding="utf-8")
    fenced = ""
    for number, line in enumerate(markdown.splitlines(), 1):
        if match := FENCE.match(line):
            delimiter, suffix = match.groups()
            if not fenced:
                fenced = delimiter
            elif (
                delimiter[0] == fenced[0]
                and len(delimiter) >= len(fenced)
                and not suffix.strip()
            ):
                fenced = ""
            continue
        if fenced:
            continue
        for target in LINK.findall(line):
            if re.match(r"[a-z][a-z0-9+.-]*:", target, re.I):
                continue
            file, _, anchor = target.partition("#")
            resolved = (source.parent / file).resolve() if file else source
            where = f"{path}:{number}"
            if not resolved.exists():
                findings.append(Finding(where, f"link target {target} does not exist"))
            elif anchor and resolved.suffix == ".md":
                text = resolved.read_text(encoding="utf-8")
                if anchor not in anchors(text):
                    findings.append(
                        Finding(where, f"link anchor {target} matches no heading")
                    )
    return findings


def normalize_symlink_target(target: str, *, sep: str = os.sep) -> str:
    return target.replace(sep, "/") if sep != "/" else target


def is_git_symlink(root: Path, alias: str) -> bool:
    alias_posix = alias.replace("\\", "/")
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-s", "--", alias_posix],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except OSError:
        return False
    if result.returncode != 0:
        return False
    lines = result.stdout.splitlines()
    if len(lines) != 1:
        return False
    meta, sep, recorded_path = lines[0].partition("\t")
    if not sep:
        return False
    parts = meta.split()
    return (
        len(parts) == 3
        and parts[0] == "120000"
        and parts[2] == "0"
        and recorded_path == alias_posix
    )


def is_alias(root: Path, alias: str, target: str, *, symlink_sep: str = os.sep) -> bool:
    path = root / alias
    if path.is_symlink():
        return normalize_symlink_target(os.readlink(path), sep=symlink_sep) == target
    # Checkouts without symlink support (core.symlinks=false) hold the target
    # text; accept that fallback only when Git records the path as a symlink.
    try:
        if not path.is_file():
            return False
        raw = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        return False
    is_target_text = raw.removesuffix("\n").removesuffix("\r") == target
    return is_target_text and is_git_symlink(root, alias)


def findings(root: Path) -> list[Finding]:
    problems = []
    for path in required_instruction_files():
        if not (root / path).is_file():
            problems.append(Finding(path, "required instruction file is missing"))
    for alias, target in ALIASES.items():
        alias_path = root / alias
        if not is_alias(root, alias, target):
            problems.append(Finding(alias, f"must be a symlink to {target}"))
        elif not (alias_path.parent / target).is_file():
            problems.append(Finding(alias, f"symlink target {target} does not exist"))
    for path in agent_text(root):
        problems += link_findings(root, path)
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    problems = findings(args.root)
    for problem in problems:
        print(f"{PurePosixPath(problem.path)}: {problem.message}", file=sys.stderr)
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
