"""Keep agent instructions within budget, aliased and linked to existing docs.

The root AGENTS.md is loaded into every agent session (CLAUDE.md and the
Copilot instructions are symlinks to it), so each byte costs context in every
run. The budgets only fail when a file grows past them; shrinking never
requires a baseline edit. Raise a budget only with measured evidence that the
new text earns its place (see docs/process_rules.md).
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING or __package__:
    from scripts.build_docs_html import github_slug
else:
    from build_docs_html import github_slug

ROOT = Path(__file__).resolve().parents[1]
# Bytes; one token is roughly four bytes.
ALWAYS_LOADED_BUDGETS = {"AGENTS.md": 20_000, "gui/AGENTS.md": 3_000}
ALIASES = {
    "CLAUDE.md": "AGENTS.md",
    ".github/copilot-instructions.md": "../AGENTS.md",
    "gui/CLAUDE.md": "AGENTS.md",
}
SKILLS = ".agents/skills"
LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)\)")
FENCE = re.compile(r"^\s*(```|~~~)")


class Finding(NamedTuple):
    path: str
    message: str


def agent_text(root: Path) -> list[str]:
    paths = [path for path in ALWAYS_LOADED_BUDGETS if (root / path).is_file()]
    skills = root / SKILLS
    if skills.is_dir():
        paths += sorted(
            path.relative_to(root).as_posix() for path in skills.glob("*/SKILL.md")
        )
    return paths


def anchors(markdown: str) -> set[str]:
    counts: dict[str, int] = {}
    found = set()
    fenced = False
    for line in markdown.splitlines():
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced and (heading := re.match(r"#{1,6}\s+(.+?)\s*#*\s*$", line)):
            found.add(github_slug(heading[1], counts))
    return found


def link_findings(root: Path, path: str) -> list[Finding]:
    findings = []
    source = root / path
    markdown = source.read_text(encoding="utf-8")
    fenced = False
    for number, line in enumerate(markdown.splitlines(), 1):
        if FENCE.match(line):
            fenced = not fenced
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


def is_alias(path: Path, target: str) -> bool:
    if path.is_symlink():
        return os.readlink(path) == target
    # Checkouts without symlink support (core.symlinks=false) hold the target text.
    try:
        return path.is_file() and path.read_text(encoding="utf-8") == target
    except UnicodeError:
        return False


def findings(root: Path) -> list[Finding]:
    problems = []
    for path, budget in ALWAYS_LOADED_BUDGETS.items():
        file = root / path
        if not file.is_file():
            continue
        # Count LF line endings so CRLF checkouts measure the same text.
        text = file.read_text(encoding="utf-8").replace("\r\n", "\n")
        if (size := len(text.encode("utf-8"))) > budget:
            problems.append(
                Finding(
                    path,
                    f"{size:,} bytes exceeds the {budget:,}-byte always-loaded "
                    "budget; move detail to an on-demand doc or a check",
                )
            )
    for alias, target in ALIASES.items():
        if not is_alias(root / alias, target):
            problems.append(Finding(alias, f"must be a symlink to {target}"))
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
