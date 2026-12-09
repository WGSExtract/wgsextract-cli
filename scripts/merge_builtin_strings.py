"""Three-way merge of flat, key-sorted BuiltinStrings TOML catalogues."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import tomllib

# Keep the original assignment line, including translation provenance comments.
_ASSIGNMENT = re.compile(r'^"([^"\\]+)"\s*=.*$')


def catalogue(path: Path) -> dict[str, str]:
    source = path.read_text(encoding="utf-8")
    values = tomllib.loads(source)
    lines: dict[str, str] = {}
    for line in source.removesuffix("\n").split("\n") if source else ():
        match = _ASSIGNMENT.fullmatch(line)
        if match is None or match[1] in lines:
            raise ValueError("expected one quoted string assignment per line")
        key = match[1]
        # Parsing each line rules out multiline values and table declarations.
        if not isinstance(tomllib.loads(line).get(key), str):
            raise ValueError(f"{key}: expected a single-line string value")
        lines[key] = line
    if list(lines) != sorted(values):
        raise ValueError("expected a flat catalogue sorted by key")
    return lines


def merge(
    base: dict[str, str], ours: dict[str, str], theirs: dict[str, str]
) -> tuple[str, list[str]]:
    merged = []
    conflicts = []
    for key in sorted(base.keys() | ours.keys() | theirs.keys()):
        old, left, right = base.get(key), ours.get(key), theirs.get(key)
        if left == right or right == old:
            chosen = left
        elif left == old:
            chosen = right
        else:
            conflicts.append(key)
            merged.append("<<<<<<< ours\n")
            if left is not None:
                merged.append(left + "\n")
            merged.append("=======\n")
            if right is not None:
                merged.append(right + "\n")
            merged.append(">>>>>>> theirs\n")
            continue
        if chosen is not None:
            merged.append(chosen + "\n")
    return "".join(merged), conflicts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("ours", type=Path)
    parser.add_argument("theirs", type=Path)
    args = parser.parse_args()
    try:
        merged, conflicts = merge(
            catalogue(args.base), catalogue(args.ours), catalogue(args.theirs)
        )
        args.ours.write_text(merged, encoding="utf-8", newline="\n")
    except (OSError, ValueError) as error:
        print(f"BuiltinStrings merge refused: {error}", file=sys.stderr)
        return 1
    if conflicts:
        print(
            "BuiltinStrings merge conflicts: " + ", ".join(conflicts), file=sys.stderr
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
