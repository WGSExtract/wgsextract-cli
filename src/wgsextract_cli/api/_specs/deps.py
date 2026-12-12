"""Parameter declarations for the deps API and command runners."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .._params import Params, param


@dataclass(frozen=True, kw_only=True)
class DepsCheckParams(Params):
    """Check the installed tools, or one ``tool``."""

    COMMAND = "deps check"

    tool: str | None = param(
        None,
        help="Check for a specific tool; exit code 3 if it is missing.",
        doc="The one tool to check (e.g. samtools); fails if it is missing.",
        may_name_file=True,
    )


@dataclass(frozen=True, kw_only=True)
class DepsListParams(Params):
    """List every tool, its status and whether it can be installed or removed."""

    COMMAND = "deps list"


@dataclass(frozen=True, kw_only=True)
class DepsReadyParams(Params):
    """Report whether a command line can run here without the network."""

    COMMAND = "deps ready"
    LOCAL_ONLY = True
    CLI_INPUT_SCHEMA = False

    command_line: tuple[str, ...] = param(
        help="The wgsextract command line to check, after --.",
        doc="The command line to check: its arguments after ``wgsextract``.",
        remainder=True,
        metavar="-- COMMAND ...",
        may_name_file=True,
    )


def _tool_param() -> Any:
    return param(
        help="The optional tool, as 'deps list' names it (e.g. gatk).",
        doc="The optional tool, as list names it (e.g. gatk).",
        positional=True,
        metavar="TOOL",
    )


@dataclass(frozen=True, kw_only=True)
class DepsInstallParams(Params):
    """Download and install an optional tool."""

    COMMAND = "deps install"
    LOCAL_ONLY = True

    tool: str = _tool_param()
    accept_license: bool = param(
        False,
        help="Accept the tool's licence (dorado: research use only).",
        action="store_true",
    )


@dataclass(frozen=True, kw_only=True)
class DepsUninstallParams(Params):
    """Remove the Pixi environment providing an optional tool."""

    COMMAND = "deps uninstall"
    LOCAL_ONLY = True
    DELETES = True

    tool: str = _tool_param()
