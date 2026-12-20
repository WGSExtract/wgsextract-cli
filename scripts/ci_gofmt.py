#!/usr/bin/env python3
"""Reject Go sources listed by gofmt without modifying them."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def main() -> int:
    files = sys.argv[1:] or [
        str(path) for path in sorted(Path("daemon").rglob("*.go")) if path.is_file()
    ]
    # Explicit paths include hidden files that gofmt's directory walk skips.
    if not files:
        return 0
    result = subprocess.run(
        ["gofmt", "-l", *files],
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    sys.stdout.write(result.stdout)
    # gofmt -l exits successfully even when it lists unformatted files.
    return result.returncode or int(bool(result.stdout.strip()))


if __name__ == "__main__":
    raise SystemExit(main())
