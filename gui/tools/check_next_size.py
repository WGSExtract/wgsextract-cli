"""Warn about large Next UI files and cap the growth of existing large files."""

from __future__ import annotations

import json
import os
from pathlib import Path

NEXT_ROOT = Path(__file__).resolve().parents[1] / "next"
BASELINE = Path(__file__).with_name("next_size_baseline.json")
WARNING_LIMIT = 600
HARD_LIMIT = 800
IGNORED = {"dev-mock", "dist", "node_modules", "out", "coverage", "tmp"}


def source_sizes(root: Path) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for directory, children, names in os.walk(root):
        children[:] = [
            name
            for name in children
            if name not in IGNORED and not name.startswith(".")
        ]
        for name in names:
            path = Path(directory, name)
            if path.suffix in {".svelte", ".ts"} and not path.is_symlink():
                sizes[path.relative_to(root).as_posix()] = len(
                    path.read_bytes().splitlines()
                )
    return sizes


def check_sizes(root: Path, baseline: Path) -> int:
    sizes = source_sizes(root)
    if not sizes:
        print(f"next_size_empty: no Next UI sources in {root}")
        return 1
    ceilings: dict[str, int] = json.loads(baseline.read_text(encoding="utf-8"))
    failed = False
    for name, count in sorted(sizes.items()):
        limit = max(HARD_LIMIT, ceilings.get(name, 0))
        if count > limit:
            print(
                f"{name}: next_size_exceeded: {count} lines, ceiling {limit}; split by responsibility"
            )
            failed = True
        elif count > WARNING_LIMIT:
            print(
                f"{name}: next_size_warning: {count} lines, ceiling {limit}; review cohesion"
            )
    for name, limit in sorted(ceilings.items()):
        count = sizes.get(name, 0)
        if count <= HARD_LIMIT or count < limit:
            action = (
                "remove the entry"
                if count <= HARD_LIMIT
                else f"lower the ceiling to {count}"
            )
            print(f"{name}: next_size_stale_baseline: {action}")
            failed = True
    if not failed:
        print(
            f"Next UI size check passed ({len(sizes)} files; default ceiling {HARD_LIMIT})."
        )
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(check_sizes(NEXT_ROOT, BASELINE))
