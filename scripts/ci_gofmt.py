#!/usr/bin/env python3
"""Reject Go sources listed by gofmt without modifying them."""

from __future__ import annotations

import subprocess
import sys


def main() -> int:
    result = subprocess.run(
        ["gofmt", "-l", *(sys.argv[1:] or ["daemon"])],
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    sys.stdout.write(result.stdout)
    # gofmt -l exits successfully even when it lists unformatted files.
    return result.returncode or int(bool(result.stdout.strip()))


if __name__ == "__main__":
    raise SystemExit(main())
