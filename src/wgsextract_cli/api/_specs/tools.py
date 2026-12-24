"""Parameter declarations for the tools API and command runners."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .._params import Params, param


@dataclass(frozen=True, kw_only=True)
class ToolsCheckParams(Params):
    """Check the installed tools, or one ``tool``."""

    COMMAND = "tools check"

    tool: str | None = param(
        None,
        help="Check for a specific tool; exit code 3 if it is missing.",
        doc="The one tool to check (e.g. samtools); fails if it is missing.",
        may_name_file=True,
    )


@dataclass(frozen=True, kw_only=True)
class ToolsListParams(Params):
    """List every tool, its status and whether it can be installed or removed."""

    COMMAND = "tools list"


@dataclass(frozen=True, kw_only=True)
class ToolsReadyParams(Params):
    """Report whether a command line can run here without the network."""

    COMMAND = "tools ready"
    LOCAL_ONLY = True
    CLI_INPUT_SCHEMA = False

    command_line: tuple[str, ...] = param(
        help="The wgsextract command line to check, after --.",
        doc="The command line to check: its arguments after ``wgsextract``.",
        remainder=True,
        metavar="-- COMMAND ...",
        may_name_file=True,
    )


@dataclass(frozen=True, kw_only=True)
class ToolsNeedsParams(Params):
    """Report the reference data and optional tools a command line needs."""

    COMMAND = "tools needs"
    LOCAL_ONLY = True
    CLI_INPUT_SCHEMA = False

    report_json: bool = param(
        False,
        help='Print only {"missing": [...]} as JSON, for the desktop app.',
        action="store_true",
    )
    check: bool = param(
        False,
        help="Exit 3 if any prerequisite is missing.",
        action="store_true",
    )
    command_line: tuple[str, ...] = param(
        help="The wgsextract command line to check, after --.",
        doc="The command line to check: its arguments after ``wgsextract``.",
        remainder=True,
        metavar="-- COMMAND ...",
        may_name_file=True,
    )


def _tool_param() -> Any:
    return param(
        help="The optional tool, as 'tools list' names it (e.g. gatk).",
        doc="The optional tool, as list names it (e.g. gatk).",
        positional=True,
        metavar="TOOL",
    )


@dataclass(frozen=True, kw_only=True)
class ToolsInstallParams(Params):
    """Download and install an optional tool."""

    COMMAND = "tools install"
    LOCAL_ONLY = True

    tool: str = _tool_param()
    accept_license: bool = param(
        False,
        help="Accept the tool's licence (dorado: research use only).",
        action="store_true",
    )


@dataclass(frozen=True, kw_only=True)
class ToolsRemoveParams(Params):
    """Remove the Pixi environment providing an optional tool."""

    COMMAND = "tools remove"
    LOCAL_ONLY = True
    DELETES = True

    tool: str = _tool_param()


@dataclass(frozen=True, kw_only=True)
class ToolsModelDeepvariantParams(Params):
    """Convert Google's DeepVariant 1.10.0 WGS model for wgse-deepvariant."""

    COMMAND = "tools model deepvariant"
    LOCAL_ONLY = True

    source: Path = param(
        help="Folder with Google's variables.index, "
        "variables.data-00000-of-00001 and model.keras.",
        path="directory",
    )
    output: Path = param(
        help="New or empty folder for the converted weights.",
        path="directory",
        writes=True,
    )
