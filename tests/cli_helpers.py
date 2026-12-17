"""CLI invocation and parser helpers for tests that exercise parser/command dispatch."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys


def get_cli_command() -> list[str]:
    """Return the base command for running the CLI as a subprocess."""
    return [sys.executable, "-m", "wgsextract_cli.main"]


def run_cli(
    args: list[str],
    env: dict[str, str] | None = None,
    stdin_str: str | None = None,
    timeout: float | None = None,
) -> tuple[int, str, str]:
    """Run the CLI as a subprocess and return (returncode, stdout, stderr).

    The subprocess inherits the test's environment, whose home/config dirs the
    autouse fixture in conftest.py points at an empty per-test home.
    """
    result = subprocess.run(
        get_cli_command() + args,
        input=stdin_str,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, **env} if env else None,
        timeout=timeout,
    )
    return result.returncode, result.stdout, result.stderr


def parse_wgsextract(*argv: str) -> tuple[argparse.Namespace, set[str]]:
    """Parse a command line with the lazy parser, returning (args, explicit_dests)."""
    from wgsextract_cli.cli.parser import build_parser, parse_args

    return parse_args(*build_parser(lazy=True), list(argv))


def run_wgsextract(*argv: str) -> None:
    """Parse a command line as `wgsextract` does and run the command, letting
    its WGSExtractError propagate instead of exiting."""
    from wgsextract_cli.cli.parser import build_parser, parse_args

    args, _ = parse_args(*build_parser(lazy=True), list(argv))
    args.func(args)
