"""Each tool's state for ``tools list``, and installing or removing an optional
tool for ``tools get`` and ``tools remove``.

An optional tool packaged in a Pixi environment of its own (gatk in ``gatk``,
pbmm2, pbsv and sniffles in ``pacbio``) is installed with
``pixi install --locked -e <env>`` and removed with ``pixi clean -e <env>``,
which removes every tool that environment provides. Tools in the ``default``
environment come with the CLI itself and can't be installed or removed on
their own. A Java tool (discvrseq) installs as one verified JAR, and a tool
whose environment has no build for this platform may install from its pinned,
verified official release (``managed_binaries``: plink2 on Windows, and dorado
once its research-only licence is accepted), both under ``managed_jar_dir()``.
Other tools without an environment are the user's to install
(``INSTALL_HINTS``), as are tools whose environment has no build for this
platform but that ship a native release (fastvep, wgse-deepvariant).
"""

from __future__ import annotations

import argparse
import logging
import os
import shlex
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core import managed_binaries, runtime
from wgsextract_cli.core.managed_binaries import license_fields, managed_binary
from wgsextract_cli.core.native_support import (
    tool_install_unsupported_reason,
    tool_unsupported_reason,
)
from wgsextract_cli.core.pixi_lock import locked_environment_download_bytes
from wgsextract_cli.core.pixi_tools import (
    can_manage_environments,
    is_pixi_tool_command,
    locked_for_platform,
    pixi_env_prefix,
    pixi_environment_argv,
)
from wgsextract_cli.core.tool_catalog import (
    INSTALL_HINTS,
    MANDATORY_TOOLS,
    OPTIONAL_TOOLS,
    PIXI_SETUP_HINTS,
    PIXI_TOOL_ENVS,
    RGATK_EXPERIMENTAL,
    host_label,
    platform_unavailable_tools,
    unavailable_message,
)
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
)
from wgsextract_cli.core.windows_arm64 import unsupported_windows_arm64_tool

INSTALLED = "installed"
MISSING = "missing"
UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class ManagedJarTool:
    """An optional Java tool installed by downloading a single verified JAR."""

    version: str
    filename: str
    url: str
    sha256: str
    size_label: str


MANAGED_JAR_TOOLS: dict[str, ManagedJarTool] = {
    "discvrseq": ManagedJarTool(
        version="1.3.92",
        filename="DISCVRSeq-1.3.92.jar",
        url=(
            "https://github.com/BimberLab/DISCVRSeq/releases/download/"
            "1.3.92/DISCVRSeq-1.3.92.jar"
        ),
        sha256="9e135781c445af5a08fb370f513a2e64555bab33273e539ca1aa134ee833e323",
        size_label="~419 MB",
    ),
}


def own_environment(tool: str) -> str | None:
    """The Pixi environment of its own that provides ``tool``, if any."""
    env = PIXI_TOOL_ENVS.get(tool)
    return env if env and env != "default" else None


def install_environment(tool: str) -> str | None:
    """The catalog group for an optional install, not a promise it can run."""
    if tool in MANAGED_JAR_TOOLS or managed_binary(tool):
        return "jartools"
    return own_environment(tool)


def environment_tools(env: str) -> list[str]:
    """The optional tools the Pixi environment ``env`` provides."""
    return [tool for tool in OPTIONAL_TOOLS if PIXI_TOOL_ENVS.get(tool) == env]


def _managed_jar_path(tool: str) -> Path | None:
    """Path to a CLI-managed JAR in ``managed_jar_dir()``, or None if not managed."""
    if tool not in MANAGED_JAR_TOOLS:
        return None
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.dependencies import (
        _which_tool,
        find_discvrseq_jar,
        managed_jar_dir,
    )

    if _which_tool(tool):
        return None
    jar = find_discvrseq_jar() if tool == "discvrseq" else None
    if not jar:
        return None
    jar_path = Path(jar)
    explicit = settings.get("discvrseq_jar") if tool == "discvrseq" else None
    if isinstance(explicit, str) and explicit.strip():
        if not _same_or_inside(jar_path, managed_jar_dir()):
            return None
    return jar_path if _same_or_inside(jar_path, managed_jar_dir()) else None


def installable(tool: str) -> bool:
    """Whether ``tools get`` can install ``tool``: either a managed JAR tool
    or a tool with a Pixi environment of its own that this installation can
    manage and whose lockfile doesn't rule this platform out."""
    if tool in MANAGED_JAR_TOOLS or managed_binary(tool):
        return unavailable_reason(tool) is None
    return (
        own_environment(tool) is not None
        and can_manage_environments()
        and locked_for_platform(tool) is not False
    )


def unavailable_reason(tool: str) -> str | None:
    """Why ``tool`` can't be had on this computer, or None when it can, from
    its environment or from a release the user installs."""
    if tool in platform_unavailable_tools():
        return unavailable_message(tool)
    reason = unsupported_windows_arm64_tool(tool) or tool_install_unsupported_reason(
        tool
    )
    if reason:
        return reason
    no_build = PIXI_TOOL_ENVS.get(tool) and locked_for_platform(tool) is False
    if no_build and tool not in INSTALL_HINTS:
        return unavailable_message(tool)
    return None


def _same_or_inside(path: Path, folder: Path) -> bool:
    try:
        return path.resolve().is_relative_to(folder.resolve())
    except (OSError, RuntimeError):
        return False


def _preinstalled(path: str) -> bool:
    """Whether the tool at ``path`` ships in the CLI's own environment, so it
    comes with WGS Extract and goes only with it. A tool on PATH or in an
    environment of its own is not."""
    if is_pixi_tool_command(path):
        return False
    try:
        argv = _tool_command_parts(path)
    except ValueError:
        return False
    return bool(argv) and _same_or_inside(Path(argv[0]), Path(sys.prefix))


def _runs_cli(env: str) -> bool:
    """Whether the CLI itself runs in ``env``: removing it would remove the
    CLI. Unless Pixi names the environment, the running Python's prefix is
    compared with the environment's."""
    if os.environ.get("PIXI_ENVIRONMENT_NAME") == env:
        return True
    prefix = pixi_env_prefix(env)
    return prefix is not None and _same_or_inside(Path(sys.prefix), prefix)


def _from_environment(path: str, env: str) -> bool:
    """Whether the tool found at ``path`` comes from the Pixi environment
    ``env``: a ``pixi run -e env`` launcher, or a file inside that prefix.
    A tool on PATH, or in another environment (``dev``), is not that
    environment's to remove."""
    if is_pixi_tool_command(path):
        try:
            argv = shlex.split(path, posix=not runtime.is_windows_host())
        except ValueError:
            return False
        return any(a == "-e" and b == env for a, b in zip(argv, argv[1:], strict=False))
    prefix = pixi_env_prefix(env)
    return prefix is not None and _same_or_inside(Path(path), prefix)


def _format_download_size(size_bytes: int) -> str:
    """Format a download byte count like '~583 MB' or '~1.9 GB'."""
    if size_bytes >= 1_000_000_000:
        return f"~{size_bytes / 1_000_000_000:.1f} GB"
    if size_bytes >= 10_000_000:
        return f"~{round(size_bytes / 1_000_000)} MB"
    if size_bytes >= 1_000_000:
        return f"~{size_bytes / 1_000_000:.1f} MB"
    if size_bytes >= 1_000:
        return f"~{round(size_bytes / 1_000)} KB"
    return f"~{size_bytes} B"


def _pixi_host_platform() -> str | None:
    """Native host Pixi platform for lockfile download-size lookups."""
    if sys.platform == "win32":
        from wgsextract_cli.core.windows_arm64 import (
            IMAGE_FILE_MACHINE_ARM64,
            windows_native_machine,
        )

        if windows_native_machine() == IMAGE_FILE_MACHINE_ARM64:
            return "win-arm64"
        return "win-64"
    return managed_binaries.host_platform()


# Approximate fallback download sizes for Pixi environments whose packages are
# direct-URL .conda releases (which lack `size:` metadata in pixi.lock on some
# platforms) or platform-specific environments.
_FALLBACK_ENV_DOWNLOAD_BYTES: dict[str, int] = {
    "vep-rs": 5_000_000,
    "fastvep": 2_000_000,
    "deepvariant": 1_880_000_000,
}


def _download_size_for_pixi_env(env: str | None) -> str | None:
    if not env:
        return None
    host_plat = _pixi_host_platform()
    size_bytes = locked_environment_download_bytes(env, host_plat)
    if not size_bytes and host_plat != "win-arm64":
        for plat in ("linux-64", "linux-64-cuda", "linux-aarch64", "win-64", "osx-64"):
            size_bytes = locked_environment_download_bytes(env, plat)
            if size_bytes:
                break
    if not size_bytes:
        size_bytes = _FALLBACK_ENV_DOWNLOAD_BYTES.get(env)
    return _format_download_size(size_bytes) if size_bytes else None


def tool_row(row: dict[str, Any], group: str) -> dict[str, Any]:
    """A ``check_all_dependencies`` row with what ``tools list`` adds: the
    tool's ``group``, ``status``, Pixi ``environment`` (or ``jartools`` for
    managed JARs), whether ``tools get`` / ``tools remove`` can act on it,
    and a ``note`` saying how to get it otherwise or why it can't be had."""
    tool = str(row["name"])
    jar_spec = MANAGED_JAR_TOOLS.get(tool) if group == "optional" else None
    env = own_environment(tool) if group == "optional" else None
    path = row.get("path")
    unavailable = None if path or group != "optional" else unavailable_reason(tool)
    status = INSTALLED if path else UNAVAILABLE if unavailable else MISSING
    if jar_spec is not None:
        managed_jar = _managed_jar_path(tool) if path else None
        can_install = status == MISSING and installable(tool)
        can_uninstall = bool(path and managed_jar is not None)
        jar_env = "jartools" if (can_install or can_uninstall) else None
        note = unavailable
        if can_install:
            note = (
                f"Downloads {jar_spec.filename} ({jar_spec.size_label}); "
                "requires Java 17 (java17)."
            )
        elif status == MISSING:
            note = INSTALL_HINTS.get(tool)
        return row | {
            "group": group,
            "status": status,
            "environment": jar_env,
            "environment_tools": [tool] if jar_env else [],
            "can_install": can_install,
            "can_uninstall": can_uninstall,
            "preinstalled": False,
            "download_size": (
                jar_spec.size_label
                if status != UNAVAILABLE and (can_install or can_uninstall)
                else None
            ),
            "note": note,
        }
    binary = managed_binary(tool) if group == "optional" else None
    if binary is not None:
        can_install = status == MISSING and installable(tool)
        can_uninstall = managed_binaries.is_managed(tool)
        managed_env = "jartools" if (can_install or can_uninstall) else None
        note = unavailable
        if can_install:
            note = managed_binaries.describe(tool, binary)
        elif status == MISSING:
            note = INSTALL_HINTS.get(tool)
        if tool == "rgatk" and (can_install or status == INSTALLED):
            note = f"{RGATK_EXPERIMENTAL} {note}" if note else RGATK_EXPERIMENTAL
        return row | {
            "group": group,
            "status": status,
            "environment": managed_env,
            "environment_tools": [tool] if managed_env else [],
            "can_install": can_install,
            "can_uninstall": can_uninstall,
            "preinstalled": False,
            "download_size": (
                binary.size_label
                if status != UNAVAILABLE and (can_install or can_uninstall)
                else None
            ),
            "note": note,
            "license_acceptance_required": can_install and binary.license is not None,
            **license_fields(binary),
        }
    can_install = status == MISSING and env is not None and installable(tool)
    note = unavailable
    if status == MISSING and not can_install:
        note = INSTALL_HINTS.get(tool)
    elif can_install:
        note = PIXI_SETUP_HINTS.get(tool)
    can_uninstall = bool(
        path and env and _from_environment(str(path), env) and not _runs_cli(env)
    )
    preinstalled = bool(
        group == "optional" and path and env is None and _preinstalled(str(path))
    )
    size_env: str | None = None
    if status != UNAVAILABLE:
        if env:
            size_env = env
        elif (
            row.get("runtime") == "pixi"
            or preinstalled
            or (
                not path
                and (group == "mandatory" or PIXI_TOOL_ENVS.get(tool) == "default")
            )
        ):
            size_env = "default"
    download_size = (
        "Included" if size_env == "default" else _download_size_for_pixi_env(size_env)
    )
    return row | {
        "group": group,
        "status": status,
        "environment": env,
        "environment_tools": environment_tools(env) if env else [],
        "can_install": can_install,
        "can_uninstall": can_uninstall,
        "preinstalled": preinstalled,
        "download_size": download_size,
        "note": note,
    }


def unavailable_row(tool: str) -> dict[str, Any]:
    """The ``tools list`` row of an optional tool not built for this platform."""
    return {
        "name": tool,
        "path": None,
        "runtime": None,
        "version": None,
        "alt_env": None,
        "group": "optional",
        "status": UNAVAILABLE,
        "environment": own_environment(tool),
        "environment_tools": [],
        "can_install": False,
        "can_uninstall": False,
        "preinstalled": False,
        "download_size": None,
        "note": unavailable_message(tool),
    }


def _environment_for(tool: str) -> str:
    """The Pixi environment ``tools get`` / ``tools remove`` act on for
    ``tool``; a clear error when there is none."""
    if tool in MANDATORY_TOOLS:
        raise UsageError(
            f"{tool} is a mandatory tool that comes with the WGS Extract CLI; "
            "reinstall the CLI to repair it."
        )
    if tool not in OPTIONAL_TOOLS:
        raise UsageError(
            f"Unknown tool {tool!r}. 'wgsextract tools list' lists the tools."
        )
    if tool in platform_unavailable_tools():
        raise WGSExtractError(unavailable_message(tool))
    env = PIXI_TOOL_ENVS.get(tool)
    if env is None:
        raise WGSExtractError(
            INSTALL_HINTS.get(tool)
            or f"{tool} isn't installed by WGS Extract: install it yourself and "
            "put it on PATH."
        )
    if env == "default":
        raise WGSExtractError(
            f"{tool} comes with the WGS Extract CLI itself (its default Pixi "
            "environment); reinstall the CLI to repair it."
        )
    return env


def _run_pixi(action: str, env: str) -> None:
    from wgsextract_cli.core.network_policy import require_network
    from wgsextract_cli.core.utils import run_command

    if action == "install":
        require_network(f"Install Pixi environment {env}")
    argv = pixi_environment_argv(action, env)
    if argv is None:
        raise MissingDependencyError(
            "This installation has no Pixi, or no Pixi workspace of its own "
            "(pixi.toml), so the CLI can't manage its environments. Reinstall "
            "WGS Extract, or install the tool yourself."
        )
    run_command(argv)


def _install_managed_jar(tool: str, spec: ManagedJarTool) -> dict[str, Any]:
    from wgsextract_cli.core.dependencies import (
        clear_tool_caches,
        get_tool_path,
        managed_jar_dir,
    )
    from wgsextract_cli.core.ref_library.downloads import download_file

    java = get_tool_path("java17") or get_tool_path("java")
    if not java:
        raise MissingDependencyError(
            f"Java is required to run {tool}. Install java17 and retry."
        )
    dest_dir = managed_jar_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / spec.filename
    logging.info(f"Downloading {spec.filename} ({spec.size_label}) to {dest}...")
    ok = download_file(
        spec.url,
        str(dest),
        expected_sha256=spec.sha256,
        use_mirrors=False,
        resolve_release_digest=False,
    )
    if not ok or not dest.is_file():
        raise WGSExtractError(f"Failed to download {spec.filename} from {spec.url}.")

    clear_tool_caches()
    path = get_tool_path(tool)
    if not path:
        raise MissingDependencyError(
            f"Downloaded {dest}, but {tool} still isn't found."
        )
    return {
        "tool": tool,
        "environment": "jartools",
        "tools": [tool],
        "path": path,
        "jar_path": str(dest),
    }


def _uninstall_managed_jar(tool: str) -> dict[str, Any]:
    from wgsextract_cli.core.dependencies import clear_tool_caches

    jar_path = _managed_jar_path(tool)
    if jar_path is None:
        raise WGSExtractError(
            f"No WGS Extract-managed {tool} JAR is installed to remove."
        )
    logging.info(f"Removing {tool} JAR at {jar_path}...")
    jar_path.unlink()
    clear_tool_caches()
    return {
        "tool": tool,
        "environment": "jartools",
        "tools": [tool],
        "path": str(jar_path),
        "jar_path": str(jar_path),
    }


def install(tool: str, *, accept_license: bool = False) -> dict[str, Any]:
    """Download and install the optional tool (managed JAR, managed release or
    Pixi environment). A release under a restrictive licence needs
    ``accept_license``."""
    from wgsextract_cli.policy import require_allowed_tool

    require_allowed_tool(tool)
    if spec := MANAGED_JAR_TOOLS.get(tool):
        if reason := unavailable_reason(tool):
            raise WGSExtractError(reason)
        return _install_managed_jar(tool, spec)
    if binary := managed_binary(tool):
        if reason := unavailable_reason(tool):
            raise WGSExtractError(reason)
        return managed_binaries.install(tool, binary, accept_license=accept_license)
    env = _environment_for(tool)
    if reason := unavailable_reason(tool):
        raise WGSExtractError(reason)
    if locked_for_platform(tool) is False:
        raise WGSExtractError(
            f"No Pixi package for {tool} is available for {host_label()}. "
            f"{INSTALL_HINTS[tool]}"
        )
    tools = environment_tools(env)
    logging.info(
        f"Installing the Pixi environment '{env}' (provides {', '.join(tools)})..."
    )
    _run_pixi("install", env)

    from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path

    clear_tool_caches()
    path = get_tool_path(tool)
    if not path:
        raise MissingDependencyError(
            f"Installed the Pixi environment '{env}', but {tool} still isn't found."
        )
    if reason := tool_unsupported_reason(tool, path):
        if _from_environment(path, env):
            raise WGSExtractError(reason)
        raise WGSExtractError(
            f"Installed the Pixi environment '{env}', but {path} is found first and "
            f"can't be used. {reason} To use the installed {tool}, delete that copy "
            "or take its folder off PATH."
        )
    if hint := PIXI_SETUP_HINTS.get(tool):
        logging.info(f"{tool} is installed; {hint}")
    return {"tool": tool, "environment": env, "tools": tools, "path": path}


def uninstall(tool: str) -> dict[str, Any]:
    """Remove a managed JAR or the Pixi environment that provides ``tool``."""
    if tool in MANAGED_JAR_TOOLS:
        return _uninstall_managed_jar(tool)
    if binary := managed_binary(tool):
        return managed_binaries.uninstall(tool, binary)
    env = _environment_for(tool)
    if _runs_cli(env):
        raise WGSExtractError(
            f"The WGS Extract CLI runs in the Pixi environment '{env}'; it "
            f"can't remove {tool} from it."
        )
    if pixi_env_prefix(env) is None:
        raise WGSExtractError(
            f"The Pixi environment '{env}' that provides {tool} isn't installed."
        )
    tools = environment_tools(env)
    logging.info(
        f"Removing the Pixi environment '{env}' (provides {', '.join(tools)})..."
    )
    _run_pixi("clean", env)

    from wgsextract_cli.core.dependencies import clear_tool_caches

    clear_tool_caches()
    return {"tool": tool, "environment": env, "tools": tools}


# Options whose value names the tool a run uses (--caller sniffles,
# --phaser longphase, --aligner minimap2). Other values, such as paths, never
# select a tool, whatever they are called.
TOOL_OPTIONS = ("caller", "phaser", "aligner")

# A tool COMMAND_NEEDS names differently from the catalog.
TOOL_ALIASES = {"pharmcat": "pharmcat_python"}

# Tools whose executable the user may name (an option, or its config.toml
# setting); the command checks that executable itself.
EXECUTABLE_OVERRIDES = {
    "dorado": ("dorado_path", "dorado_executable"),
    "haplogrep3": ("haplogrep_path", "haplogrep_executable"),
    "java17": (None, "java17_executable"),
    "discvrseq": ("discvrseq_jar", "discvrseq_jar"),
    "granite": ("granite_path", "granite_executable"),
    "rgatk": (None, "rgatk_executable"),
}


def _vep_tools(args: argparse.Namespace, *, download: bool) -> list[str]:
    """The engine's tools when ``--engine`` or config ``vep_engine`` names
    one; otherwise ``vep`` picks it from the caches it finds, and reports
    a missing tool itself."""
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.vep_engines import ENGINES

    engine = ENGINES.get(
        str(getattr(args, "engine", None) or settings.get("vep_engine") or "")
    )
    tools = (
        list(engine.cache_tools)
        if download and engine
        else [engine.tool]
        if engine
        else []
    )
    if not download and getattr(args, "add_chr", False):
        tools.append("bgzip")
    return tools


def _phase_tools(args: argparse.Namespace) -> list[str]:
    """Without --phaser, WhatsHap unless a usable LongPhase is installed (which
    it uses for long reads): as ``call phase`` chooses."""
    from wgsextract_cli.core.dependencies import get_tool_path

    if getattr(args, "phaser", None):
        return []
    if get_tool_path("longphase") and not tool_unsupported_reason("longphase"):
        return []
    return ["whatshap"]


def _impute_tools(args: argparse.Namespace) -> list[str]:
    """Imputing from reads (--input) phases and ligates with GLIMPSE2."""
    if getattr(args, "input", None):
        return ["GLIMPSE2_phase", "GLIMPSE2_ligate"]
    return []


def _small_call_tools(args: argparse.Namespace) -> list[str]:
    caller = getattr(args, "caller", None) or "bcftools"
    if caller == "bcftools":
        return ["bcftools"]
    tools = ["bgzip"]
    if (
        caller in {"freebayes", "clair3"}
        or getattr(args, "reference_evidence", None) == "gvcf"
    ):
        tools.append("bcftools")
    if caller == "gatk" and not getattr(args, "gpu", False):
        from wgsextract_cli.core.gatk_engines import resolve_gatk_tool

        require_java = (
            getattr(args, "pair_hmm_neon", None) is not None
            or getattr(args, "pair_hmm_cuda", None) is not None
        )
        tool, _ = resolve_gatk_tool(require_java_gatk=require_java)
        tools.append(tool)
    return tools


def _y_mt_extract_tools(args: argparse.Namespace) -> list[str]:
    """T2T YFull extraction realigns non-T2T alignments with bwa or minimap2,
    while cFASTA inputs extract Y+MT variants using bcftools and tabix."""
    if getattr(args, "region", None) != "ymt":
        return []
    raw_input = getattr(args, "input", None)
    if not raw_input:
        return []
    from wgsextract_cli.core.raw.reader import is_cfasta_path

    if is_cfasta_path(os.fspath(raw_input)):
        return ["bcftools", "tabix"]
    if getattr(args, "t2t", False) is not True:
        return []
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.yfull_realign import yfull_realign_mappers

    path = Path(os.path.expanduser(os.fspath(raw_input)))
    if not read_scope.may_follow(path) or not path.is_file():
        return []
    return list(yfull_realign_mappers(path, ref=getattr(args, "ref", None)))


def _qc_multiqc_tools(args: argparse.Namespace) -> list[str]:
    return [] if getattr(args, "metrics_only", False) is True else ["multiqc"]


def _qc_vcf_tools(args: argparse.Namespace) -> list[str]:
    if getattr(args, "engine", None) == "variantqc":
        return ["java17", "discvrseq", "bcftools", "tabix", "bgzip"]
    if getattr(args, "engine", None) == "granite":
        return ["granite"]
    return []


def _ftdna_repair_tools(args: argparse.Namespace) -> list[str]:
    from wgsextract_cli.core.vcf_input import select_vcf_input
    from wgsextract_cli.core.vcf_repair import ftdna_pipe_mode

    if ftdna_pipe_mode(args):
        return []
    path = select_vcf_input(args)
    return ["bcftools"] if path and path.lower().endswith(".bcf") else []


def _ancestry_admixture_tools(args: argparse.Namespace) -> list[str]:
    """BAM/CRAM inputs route through ``consensus cfasta``, needing bcftools,
    bgzip, and tabix in addition to samtools."""
    raw_input = getattr(args, "input", None)
    if not raw_input:
        return []
    from wgsextract_cli.core.input_kinds import input_kind

    if input_kind(os.fspath(raw_input)) == "alignment":
        return ["bcftools", "bgzip", "tabix"]
    return []


def _data_get_tools(args: argparse.Namespace) -> list[str]:
    ds = getattr(args, "dataset", None)
    if ds == "vep":
        return _vep_tools(args, download=True)
    if ds == "acmg-data":
        return (
            []
            if getattr(args, "dry_run", False)
            else ["bcftools", "bgzip", "fastvep", "tabix"]
        )
    if ds == "gnomad-sv":
        return ["bcftools", "bgzip", "tabix"]
    if ds == "imputation":
        return [
            "bcftools",
            "GLIMPSE2_chunk",
            "GLIMPSE2_phase",
            "GLIMPSE2_split_reference",
            "tabix",
        ]
    if ds == "ybrowse":
        return (
            ["bgzip", "tabix", "bcftools", "samtools"]
            if getattr(args, "grch37", False)
            else ["bgzip", "tabix"]
        )
    if ds == "regulatory":
        return ["bgzip", "tabix"]
    if ds == "gnomad" and getattr(args, "release", None) in (None, "2.1.1"):
        return ["tabix"]
    return []


def _effective_cnv_tools(
    args: argparse.Namespace, *, caller_attr: str = "caller"
) -> list[str]:
    """Resolve the CNV caller tools (including mosdepth for Spectre) matching
    ``_cnv_caller`` while respecting ``read_scope``."""
    caller = getattr(args, caller_attr, None)
    if caller == "spectre":
        return ["spectre", "mosdepth"]
    if caller in ("delly", "cnvpytor"):
        return [caller]
    if (
        getattr(args, "ont", False)
        or getattr(args, "pacbio", False)
        or getattr(args, "long_read", False)
    ):
        return ["spectre", "mosdepth"]
    raw_input = getattr(args, "input", None)
    if raw_input:
        from wgsextract_cli.core import read_scope
        from wgsextract_cli.core.alignment.sequencing import input_platform

        path = Path(os.path.expanduser(os.fspath(raw_input)))
        if read_scope.may_follow(path) and path.is_file():
            raw_ref = getattr(args, "ref", None)
            ref_path = (
                str(Path(os.path.expanduser(os.fspath(raw_ref))))
                if raw_ref
                and read_scope.may_follow(Path(os.path.expanduser(os.fspath(raw_ref))))
                and Path(os.path.expanduser(os.fspath(raw_ref))).is_file()
                else None
            )
            if input_platform(str(path), ref_path) in ("ont", "pacbio", "clr"):
                return ["spectre", "mosdepth"]
    return ["delly"]


def _cnv_call_tools(args: argparse.Namespace) -> list[str]:
    return _effective_cnv_tools(args, caller_attr="caller")


def _call_all_tools(args: argparse.Namespace) -> list[str]:
    raw_types = getattr(args, "types", None) or "snp,indel"
    selected = {
        part.strip().lower() for part in str(raw_types).split(",") if part.strip()
    }
    tools: list[str] = []
    if "cnv" in selected:
        tools.extend(_effective_cnv_tools(args, caller_attr="cnv_caller"))
    return tools


# Tools a command needs beyond COMMAND_NEEDS, chosen as the command chooses.
_COMMAND_TOOLS: dict[str, Callable[[argparse.Namespace], list[str]]] = {
    "ancestry admixture": _ancestry_admixture_tools,
    "reads extract": _y_mt_extract_tools,
    "annotate vep": lambda args: _vep_tools(args, download=False),
    "data get": _data_get_tools,
    "call phase": _phase_tools,
    "call impute": _impute_tools,
    "call small": _small_call_tools,
    "call cnv": _cnv_call_tools,
    "call all": _call_all_tools,
    "qc multiqc": _qc_multiqc_tools,
    "qc vcf": _qc_vcf_tools,
}
_VEP_TOOLS = frozenset({"vep", "vep-rs", "vep-cache-builder"})


def _chosen(args: argparse.Namespace, optional: Iterable[str]) -> list[str]:
    """The optional tools the command line selects: a tool option's value
    (case aside: --caller expansionhunter is ExpansionHunter), or a flag
    named after the tool (--multiqc, --plink2-check)."""
    by_name = {tool.lower(): tool for tool in optional}
    chosen = []
    for name, value in vars(args).items():
        if name in TOOL_OPTIONS and isinstance(value, str):
            chosen.append(by_name.get(value.lower()))
        elif value is True:
            tool_name = "bgzip" if name == "add_chr" else name.split("_")[0].lower()
            chosen.append(by_name.get(tool_name))
    return [tool for tool in chosen if tool]


def executable_override(tool: str, args: argparse.Namespace) -> str | None:
    """The executable the user named for ``tool`` (its option, or its
    config.toml setting), which the command checks itself; None when unnamed."""
    from wgsextract_cli.core.config import settings

    option, setting = EXECUTABLE_OVERRIDES.get(tool, (None, None))
    named = (option and getattr(args, option, None)) or (
        setting and settings.get(setting)
    )
    return str(named) if named else None


def _inspect_tools(args: argparse.Namespace) -> list[str]:
    from wgsextract_cli.core.input_kinds import detect_input_kind

    source = getattr(args, "input", None)
    kind = detect_input_kind(source) if source else None
    if kind in ("fastq", "cfasta", "hfasta"):
        return []
    if kind == "vcf":
        return ["bcftools"]
    return ["samtools"]


def command_tools(
    command: str,
    args: argparse.Namespace,
    tools: Iterable[str],
    optional: Iterable[str],
) -> list[str]:
    """The external tools the parsed command line ``args`` runs, by catalog
    name: those every run of the command needs (``COMMAND_NEEDS``), those an
    option selects (``--caller sniffles``, ``--plink2-check``), and those the
    command picks by its own rules (``call phase``'s default phaser, ``vep
    run``'s engine)."""
    if getattr(args, "delete", False) is True or command == "data remove":
        return []  # Removal commands remove files; they run no external tools.
    if command == "inspect":
        return _inspect_tools(args)
    wanted = [*tools, *_chosen(args, optional)]
    if command == "call small" and getattr(args, "caller", None) == "gatk":
        wanted = [tool for tool in wanted if tool != "gatk"]
    if command == "annotate vep" or (
        command == "data get" and getattr(args, "dataset", None) == "vep"
    ):
        wanted = [tool for tool in wanted if tool not in _VEP_TOOLS]
    if command == "vcf repair" and getattr(args, "source", None) == "ftdna":
        return _ftdna_repair_tools(args)
    if command == "ref get" and getattr(args, "url", None):
        return []
    if command == "ref check" and getattr(args, "count_ns", False) is True:
        return []
    if command == "ref index" and getattr(args, "dense_sa", False) is True:
        return []
    if resolver := _COMMAND_TOOLS.get(command):
        wanted += resolver(args)
    return list(dict.fromkeys(TOOL_ALIASES.get(t, t) for t in wanted))


def missing_tools(
    args: argparse.Namespace, tools: Iterable[str], *, fresh: bool = False
) -> list[str]:
    """The optional tools of ``command_tools`` that aren't installed. Tools
    this platform can't have, and tools whose executable the user named, are
    left to the command."""
    from wgsextract_cli.core.dependencies import get_tool_path

    unavailable = set(platform_unavailable_tools())
    return [
        tool
        for tool in tools
        if tool in OPTIONAL_TOOLS
        and tool not in unavailable
        and not executable_override(tool, args)
        and not get_tool_path(tool, fresh=fresh)
        and not unavailable_reason(tool)
    ]
