"""``tools check`` and ``tools list``: which bioinformatics tools this
installation finds, where, and in what version; ``tools ready`` and
``tools needs``: offline readiness and missing prerequisites for a command
line; ``tools install`` and ``tools remove``: add or remove an optional tool;
``tools model clair3-onnx``: export a verified Clair3 checkpoint to ONNX;
``tools model deepvariant``: convert Google's DeepVariant WGS model.

``check`` without ``tool`` lists every mandatory and optional tool. The
result's ``details`` hold ``mandatory`` and ``optional``: one
``{name, path, runtime, version, alt_env}`` per tool (``path`` is ``None`` for
a missing one). It fails with exit code 3 (error kind
``missing_dependency``) if a mandatory tool is missing. With ``tool``, it
checks that one tool: its path is ``details["path"]`` and the result's text,
and a missing tool fails the same way, naming the command that installs it
when there is one.

``list`` reports the same, plus ``details["tools"]``: every tool, those not
built for this platform included, with its ``group`` ("mandatory" or
"optional"), ``status`` ("installed", "missing" or "unavailable"), its own
Pixi ``environment`` and the ``environment_tools`` it provides,
``can_install`` and ``can_uninstall``, ``preinstalled`` (an optional tool
that ships in the CLI's own environment, so it can't be removed on its
own), a ``note`` (how to install it yourself, or why it can't be had), and
``used_by``, the commands whose runs need or may use it. A tool installed
from its official release carries its ``license`` (``name``, ``terms``,
``url``) when it has a restrictive one, and ``license_acceptance_required``
while install needs ``accept_license``. ``details["host"]`` describes this
computer: ``os``, ``architecture``, ``cpu_threads``, ``cpu_cores``,
``memory_total`` and ``memory_available`` (bytes), and ``disks``, each with
the WGS Extract folders it holds (``used_for``) and its ``free`` and
``total`` bytes. It doesn't fail on a missing tool.

``ready`` reports whether a command line (``command_line``, as its argv
after ``wgsextract``) can run on this computer without the network: each
prerequisite its run checks (platform, tools, Docker images and GPUs, model
weights and their SHA-256, the input, reference genome and indexes, and
annotation data), with a ``status`` (runnable, installed, unverified,
unsupported, missing, stale or incompatible), its evidence (version, path,
Conda package and the licence its metadata records, image identity and
labels, digests; terms are "unknown" where nothing local records them) and
the explicit step that provides it. ``details["status"]`` is "ready",
"ready_unverified" or "not_ready"; not ready fails with exit code 3 (error
kind ``missing_dependency``), with the details still set. It installs,
pulls and downloads nothing. The server doesn't offer it: the command line
names host paths its folder checks can't vet.

``needs`` reports the reference genome, annotation data or optional tools a
command line needs that aren't installed, and the command that installs each.

``install`` downloads and installs the Pixi environment that provides an
optional tool (``pixi install --locked -e <env>``); ``remove`` removes it
(``pixi clean -e <env>``), and with it the other tools in that environment.
DISCVRSeq installs as one verified JAR, and PLINK 2 on Windows and Dorado from
their pinned, verified official releases, into the managed tools folder.
Dorado's licence allows research use only: install refuses (usage error) until
``accept_license`` is given. Tools that come with the CLI itself, or that you
install yourself, are refused with how to get them.

``model_clair3_onnx`` exports a verified local Clair3 ONT checkpoint to ONNX
on Linux x64. ``model_deepvariant`` converts Google's published DeepVariant
1.10.0 WGS model, already downloaded, to the weights wgse-deepvariant calls
with; the inputs and the result are checked against pinned SHA-256 digests."""

from __future__ import annotations

from dataclasses import dataclass as dataclass
from typing import Any as Any

from wgsextract_cli.api._specs.tools_model_clair3_onnx import (
    ToolsModelClair3OnnxParams as ToolsModelClair3OnnxParams,
)
from wgsextract_cli.core.results import CommandResult

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._specs.tools import ToolsCheckParams as ToolsCheckParams
from ._specs.tools import ToolsInstallParams as ToolsInstallParams
from ._specs.tools import ToolsListParams as ToolsListParams
from ._specs.tools import ToolsModelDeepvariantParams as ToolsModelDeepvariantParams
from ._specs.tools import ToolsNeedsParams as ToolsNeedsParams
from ._specs.tools import ToolsReadyParams as ToolsReadyParams
from ._specs.tools import ToolsRemoveParams as ToolsRemoveParams
from ._specs.tools import _tool_param as _tool_param


def check(
    params: ToolsCheckParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Check the installed tools (see ``ToolsCheckParams``)."""
    from wgsextract_cli.commands.tools._status import run

    return execute(params, run, progress=progress, cancel=cancel, check=check)


def list(
    params: ToolsListParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """List every tool and its status (see ``ToolsListParams``)."""
    from wgsextract_cli.commands.tools._status import run_list

    return execute(params, run_list, progress=progress, cancel=cancel, check=check)


def ready(
    params: ToolsReadyParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Report a command line's offline readiness (see ``ToolsReadyParams``)."""
    from wgsextract_cli.commands._readiness import run_ready

    return execute(params, run_ready, progress=progress, cancel=cancel, check=check)


def needs(
    params: ToolsNeedsParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Report missing reference data and optional tools for a command line (see ``ToolsNeedsParams``)."""
    from wgsextract_cli.commands.tools.needs import run_needs

    return execute(params, run_needs, progress=progress, cancel=cancel, check=check)


def install(
    params: ToolsInstallParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Install an optional tool's Pixi environment (see ``ToolsInstallParams``)."""
    from wgsextract_cli.commands.tools._status import run_install

    return execute(params, run_install, progress=progress, cancel=cancel, check=check)


def remove(
    params: ToolsRemoveParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Remove an optional tool's Pixi environment (see ``ToolsRemoveParams``)."""
    from wgsextract_cli.commands.tools._status import run_uninstall

    return execute(params, run_uninstall, progress=progress, cancel=cancel, check=check)


def model_clair3_onnx(
    params: ToolsModelClair3OnnxParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Export a pinned local Clair3 checkpoint to ONNX on Linux x64 (see ``ToolsModelClair3OnnxParams``)."""
    from wgsextract_cli.commands.tools.model_clair3_onnx import run_export

    return execute(params, run_export, progress=progress, cancel=cancel, check=check)


def model_deepvariant(
    params: ToolsModelDeepvariantParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Convert Google's DeepVariant WGS model (see ``ToolsModelDeepvariantParams``)."""
    from wgsextract_cli.commands.tools.model_deepvariant import run_convert

    return execute(params, run_convert, progress=progress, cancel=cancel, check=check)


__all__ = [
    "ToolsCheckParams",
    "ToolsInstallParams",
    "ToolsListParams",
    "ToolsModelClair3OnnxParams",
    "ToolsModelDeepvariantParams",
    "ToolsNeedsParams",
    "ToolsReadyParams",
    "ToolsRemoveParams",
    "check",
    "install",
    "list",
    "model_clair3_onnx",
    "model_deepvariant",
    "needs",
    "ready",
    "remove",
]
