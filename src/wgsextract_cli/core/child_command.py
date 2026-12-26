"""Run another wgsextract command in a child process."""

import subprocess
import sys
from collections.abc import Sequence

from wgsextract_cli.core import online_only
from wgsextract_cli.core.config import config_args
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.core.workspace_activity import forward_workspace_admission


def run_child_command(
    group: str, args: Sequence[str], *, keep_awake: bool | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``wgsextract GROUP ARGS`` with this process's settings, capturing output.

    The command line is built and run here, so ``args`` can't change which
    command group runs. Name the group literally: test selection reads it
    (scripts/_ci_select_verifiers.py checks this module's exact source).
    """
    return run_command(
        forward_workspace_admission(
            [
                sys.executable,
                "-m",
                "wgsextract_cli.main",
                *config_args(keep_awake=keep_awake),
                group,
                *args,
                *online_only.child_args(),
            ]
        ),
        capture_output=True,
    )
