"""CLI invocation helpers for tests that exercise parser/command dispatch."""

from __future__ import annotations


def run_wgsextract(*argv: str) -> None:
    """Parse a command line as `wgsextract` does and run the command, letting
    its WGSExtractError propagate instead of exiting."""
    from wgsextract_cli.cli.parser import build_parser, parse_args

    args, _ = parse_args(*build_parser(lazy=True), list(argv))
    args.func(args)
