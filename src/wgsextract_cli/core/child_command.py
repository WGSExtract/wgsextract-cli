"""Command lines that run a wgsextract command in a child process."""

import sys

from wgsextract_cli.core.config import config_args


def child_command(group: str, *args: str, keep_awake: bool | None = None) -> list[str]:
    """``wgsextract GROUP ARGS``, inheriting this process's settings.

    Name the command group literally: test selection reads it here to know
    which commands the caller can start (scripts/_ci_select_cli_groups.py).
    """
    return [
        sys.executable,
        "-m",
        "wgsextract_cli.main",
        *config_args(keep_awake=keep_awake),
        group,
        *args,
    ]
