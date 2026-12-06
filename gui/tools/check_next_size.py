"""Warn about large Next UI files and cap the growth of existing large files."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import NoReturn

NEXT_ROOT = Path(__file__).resolve().parents[1] / "next"
BASELINE = Path(__file__).with_name("next_size_baseline.json")
WARNING_LIMIT = 600
HARD_LIMIT = 800
IGNORED = {"dev-mock", "dist", "node_modules", "out", "coverage", "tmp"}


def read_baseline(baseline: Path) -> dict[str, int]:
    data = json.loads(baseline.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object mapping file paths to integer ceilings")
    ceilings: dict[str, int] = {}
    for name, limit in data.items():
        if not isinstance(name, str) or type(limit) is not int:
            raise ValueError(f"Invalid baseline entry: {name!r}")
        ceilings[name] = limit
    return ceilings


def tighten_baseline(
    baseline: Path, sizes: dict[str, int], ceilings: dict[str, int]
) -> dict[str, int]:
    tightened: dict[str, int] = {}
    for name, limit in sorted(ceilings.items()):
        reduced = min(limit, sizes.get(name, 0))
        if reduced > HARD_LIMIT:
            tightened[name] = reduced
    if tightened != ceilings:
        staged = baseline.with_name(f".{baseline.name}.{os.getpid()}.new")
        created = False
        try:
            with staged.open("x", encoding="utf-8", newline="\n") as output:
                created = True
                output.write(json.dumps(tightened, indent=2) + "\n")
            staged.replace(baseline)
        finally:
            if created:
                staged.unlink(missing_ok=True)
    return tightened


def walk_error(error: OSError) -> NoReturn:
    raise error


def source_sizes(root: Path) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for directory, children, names in os.walk(root, onerror=walk_error):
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


def check_sizes(root: Path, baseline: Path, *, tighten: bool = False) -> int:
    try:
        sizes = source_sizes(root)
    except OSError as error:
        print(f"next_size_unreadable_source: {error}", file=sys.stderr)
        return 2
    if not sizes:
        print(f"next_size_empty: no Next UI sources in {root}")
        return 1
    try:
        ceilings = read_baseline(baseline)
    except (OSError, ValueError) as error:
        print(f"next_size_invalid_baseline: {error}", file=sys.stderr)
        return 2
    exceeded = any(
        count > max(HARD_LIMIT, ceilings.get(name, 0)) for name, count in sizes.items()
    )
    if tighten and not exceeded:
        ceilings = tighten_baseline(baseline, sizes, ceilings)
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
            print(
                f"{name}: next_size_stale_baseline: {action} "
                "(warning; run `python3 gui/tools/check_next_size.py --tighten`)"
            )
    if not failed:
        print(
            f"Next UI size check passed ({len(sizes)} files; default ceiling {HARD_LIMIT})."
        )
    return int(failed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=NEXT_ROOT)
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument(
        "--tighten",
        action="store_true",
        help=(
            "Lower stale ceilings to current sizes and remove entries at or "
            "below the hard limit; never add or raise a ceiling"
        ),
    )
    args = parser.parse_args(argv)
    return check_sizes(args.root, args.baseline, tighten=args.tighten)


if __name__ == "__main__":
    raise SystemExit(main())
