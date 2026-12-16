"""Resolve CLI tool needs using command metadata and parsed options."""

import argparse

from wgsextract_cli.core import optional_tools

from ._command_needs import COMMAND_NEEDS


def command_tools(args: argparse.Namespace) -> list[str]:
    command = str(getattr(args, "_command", "") or "")
    needs = COMMAND_NEEDS.get(command)
    if needs is None or command.split()[0] in {"tools", "help", "serve"}:
        return []
    return optional_tools.command_tools(command, args, needs.tools, needs.optional)
