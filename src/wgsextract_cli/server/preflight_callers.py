"""Local compatibility and dependency checks for the caller matrix."""

import os
import sys
from argparse import Namespace
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs.call_variants import (
    CallCnvParams,
    CallSmallParams,
    CallSvParams,
    VcfClair3Params,
    VcfDeepvariantParams,
    VcfGatkParams,
)
from wgsextract_cli.commands._readiness_tools import command_tools
from wgsextract_cli.core import dependencies, read_scope
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.alignment.sequencing import read_group_platforms
from wgsextract_cli.core.artifact_facts import read_header
from wgsextract_cli.core.native_support import tool_unsupported_reason
from wgsextract_cli.core.optional_tools import (
    executable_override,
    install_environment,
)
from wgsextract_cli.core.readiness.model import MISSING, UNSUPPORTED, Item
from wgsextract_cli.core.tool_catalog import platform_unavailable_tools
from wgsextract_cli.core.utils import MissingDependencyError, WGSExtractError

from .reference_probe import local_reference
from .transport import Diagnostic

if TYPE_CHECKING:
    from .path_guard import PathGuard

CALLER_OPERATIONS = frozenset(
    {
        "call/small",
        "call/sv",
        "call/cnv",
    }
)


def _issue(code: str, field: str, message: str, tool: str | None = None) -> Diagnostic:
    result = Diagnostic(code=code, field=field, message=message, severity="error")
    if tool:
        result["tool"] = tool
        if environment := install_environment(tool):
            result["environment"] = environment
    return result


def _tool_diagnostics(tools: list[str], options: Namespace) -> list[Diagnostic]:
    issues = []
    unsupported = set(platform_unavailable_tools())
    for tool in tools:
        reason = tool_unsupported_reason(tool)
        if reason:
            issues.append(_issue("caller_unsupported_platform", "platform", reason))
        elif (
            (override := executable_override(tool, options))
            and Path(os.path.expanduser(override)).is_file()
        ) or dependencies.get_tool_path(tool, fresh=True):
            continue
        elif tool in unsupported:
            issues.append(
                _issue(
                    "caller_unsupported_platform",
                    "platform",
                    f"{tool} is not supported on this host.",
                )
            )
        else:
            issues.append(
                _issue("tool_missing", "tool", f"{tool} is not installed.", tool)
            )
    return issues


def _family_issues(items: list[Item], missing_backend: str) -> list[Diagnostic]:
    result = []
    for item in items:
        if not item.blocking:
            continue
        detail = item.detail or item.fix_text or item.status
        message = f"{item.name}: {detail}"
        if item.fix_text and item.fix_text not in detail:
            message = f"{message} {item.fix_text}"
        missing_tool = (
            item.name
            if item.kind == "tool" or item.name == "run_deepvariant"
            else missing_backend
        )
        if (
            item.status == MISSING
            and item.kind in {"tool", "backend"}
            and not dependencies.get_tool_path(missing_tool)
        ):
            result.append(_issue("tool_missing", "tool", message, missing_tool))
        else:
            code = (
                "caller_unsupported_platform"
                if item.kind == "platform"
                else "caller_backend_incompatible"
                if item.status == UNSUPPORTED
                else "caller_requirement_unmet"
            )
            result.append(_issue(code, item.kind, message))
    return result


def caller_diagnostics(
    params: Params, checked: dict[str, list[Path]], guard: "PathGuard"
) -> list[Diagnostic]:
    """Use the CLI's caller/backend probes without launching a variant call."""
    options = Namespace(**params.to_dict(), _command=params.COMMAND)
    if isinstance(params, CallSmallParams):
        params = params.backend_params()
    reads = next(iter(checked.get("input", ())), None)
    issues = []
    with read_scope.limited_to(guard.allows):
        tools = command_tools(options)
        if isinstance(params, VcfGatkParams) and params.gpu:
            from wgsextract_cli.core.parabricks import verify_parabricks

            tools = [tool for tool in tools if tool not in {"gatk", "rgatk"}]
            try:
                verify_parabricks()
            except MissingDependencyError as error:
                issues.extend(
                    _family_issues(
                        [Item("backend", "Parabricks", MISSING, detail=str(error))],
                        "docker",
                    )
                )
            except WGSExtractError as error:
                issues.append(_issue("caller_backend_incompatible", "gpu", str(error)))
        elif isinstance(params, VcfClair3Params):
            from wgsextract_cli.commands.call.clair3_readiness import clair3_items

            issues.extend(
                _family_issues(
                    clair3_items(params, str(reads) if reads else None),
                    "wgse-clair3"
                    if params.gpu and sys.platform == "darwin"
                    else "docker",
                )
            )
        elif isinstance(params, VcfDeepvariantParams):
            from wgsextract_cli.commands.call.deepvariant_readiness import (
                deepvariant_items,
            )

            ref = (
                local_reference(
                    params.ref,
                    reads,
                    _alignment_header(reads),
                    guard,
                    operation="call/small",
                ).fasta
                if reads
                else None
            )
            issues.extend(
                _family_issues(
                    deepvariant_items(params, str(ref) if ref else None),
                    "docker",
                )
            )
        elif isinstance(params, CallSvParams):
            platforms = read_group_platforms(_alignment_header(reads))
            if params.caller == "pbsv" and (params.ont or "ont" in platforms):
                issues.append(
                    _issue(
                        "caller_input_incompatible",
                        "input",
                        "pbsv is PacBio-only and does not support Nanopore reads. Use Sniffles instead.",
                    )
                )
            if not params.caller:
                if params.pacbio:
                    tools.append(
                        "pbsv" if dependencies.get_tool_path("pbsv") else "sniffles"
                    )
                elif params.ont or params.long_read or "ont" in platforms:
                    tools.append("sniffles")
                elif params.pacbio or "pacbio" in platforms:
                    tools.append(
                        "pbsv" if dependencies.get_tool_path("pbsv") else "sniffles"
                    )
                else:
                    tools.append("delly")
        elif isinstance(params, CallCnvParams):
            from wgsextract_cli.commands.call.structural import (
                _validate_cnvpytor_bin_size,
            )
            from wgsextract_cli.core.utils import UsageError

            if params.pacbio and params.ont:
                issues.append(
                    _issue(
                        "caller_input_incompatible",
                        "input",
                        "--pacbio and --ont cannot be combined.",
                    )
                )
            elif (
                params.pacbio or params.ont or params.long_read
            ) and params.caller in ("delly", "cnvpytor"):
                flag = (
                    "--pacbio"
                    if params.pacbio
                    else "--ont"
                    if params.ont
                    else "--long-read"
                )
                issues.append(
                    _issue(
                        "caller_input_incompatible",
                        "caller",
                        f"{flag} selects the long-read CNV caller (spectre) "
                        f"and cannot be combined with --caller {params.caller}.",
                    )
                )
            if params.caller == "cnvpytor" and params.bin_size is not None:
                try:
                    _validate_cnvpytor_bin_size(params.bin_size)
                except UsageError as error:
                    issues.append(
                        _issue("caller_input_incompatible", "bin_size", str(error))
                    )
    return issues + _tool_diagnostics(tools, options)


def _alignment_header(path: Path | None) -> str:
    if path is None:
        return ""
    if path.suffix.lower() == ".cram":
        return read_cram_header(path) or ""
    return read_header(path, "bam") or ""
