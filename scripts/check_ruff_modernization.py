"""Check Ruff modernization counts against the per-file baseline."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "pyproject.toml"
BASELINE = "scripts/ruff_modernization_baseline.json"


def check_modernization(root: Path, files: Sequence[str] = ()) -> list[str]:
    files = [Path(path).as_posix() for path in files]
    scoped = bool(files) and not {PROJECT, BASELINE}.intersection(files)
    config = tomllib.loads((root / PROJECT).read_text(encoding="utf-8"))["tool"]["ruff"]
    if "target-version" in config or "per-file-target-version" in config:
        return ["Let Ruff infer its Python target from project.requires-python."]
    baseline: dict[str, dict[str, int]] = json.loads(
        (root / BASELINE).read_text(encoding="utf-8")
    )
    codes = {code for counts in baseline.values() for code in counts}
    exemptions = {
        path: sorted(set(ignored) & codes)
        for path, ignored in config["lint"]["per-file-ignores"].items()
        if set(ignored) & codes
    }
    if exemptions != {path: sorted(counts) for path, counts in baseline.items()}:
        return [f"Match Ruff's per-file modernization exemptions to {BASELINE}."]

    ruff = shutil.which("ruff")
    if not ruff:
        return ["Run the Ruff modernization check in the locked Pixi environment."]
    result = subprocess.run(
        [
            ruff,
            "check",
            "--force-exclude",
            "--select",
            ",".join(sorted(codes)),
            "--config",
            "lint.per-file-ignores = {}",
            "--output-format",
            "json",
            "--",
            *(files if scoped else ["."]),
        ],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode not in (0, 1):
        return [f"Ruff could not check modernization counts:\n{result.stderr.rstrip()}"]
    actual = Counter(
        (Path(item["filename"]).relative_to(root).as_posix(), item["code"])
        for item in json.loads(result.stdout)
    )
    selected = set(files)
    expected = Counter(
        {
            (path, code): count
            for path, counts in baseline.items()
            if not scoped or path in selected
            for code, count in counts.items()
        }
    )
    if actual == expected:
        return []
    return [
        "Do not grow modernization debt; remove stale exemptions and counts when fixing files.",
        *(
            f"{path}: {code}: expected {expected[path, code]}, found {actual[path, code]}"
            for path, code in sorted(actual.keys() | expected.keys())
            if expected[path, code] != actual[path, code]
        ),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "files", nargs="*", help="limit diagnostic counts to these files"
    )
    args = parser.parse_args(argv)
    errors = check_modernization(ROOT, args.files)
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
