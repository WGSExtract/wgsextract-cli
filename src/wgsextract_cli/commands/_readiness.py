"""``wgsextract tools ready -- COMMAND ...``: whether a command line can run
on this computer offline, before a long run or before disconnecting.

The command line is parsed as the CLI parses it, under its own ``--config``,
and each prerequisite is checked by the resolver the command itself uses:
the platform refusals (``verify_platform_support``), the tools it runs
(``COMMAND_NEEDS`` and the options that select tools, found and probed as
``tools check`` does), its input, reference genome and annotation data as
``tools needs`` resolves them, and for ``call small --caller clair3`` and ``call small --caller deepvariant``
the backend, images, GPUs and model weights their runs verify. Nothing is
installed, pulled, downloaded or written, and no network request is made.
"""

from __future__ import annotations

import argparse
import platform
import sys
from collections.abc import Iterator
from pathlib import Path

from wgsextract_cli.api._specs.tools import ToolsReadyParams
from wgsextract_cli.core.readiness.model import (
    MISSING,
    RUNNABLE,
    UNSUPPORTED,
    UNVERIFIED,
    Item,
    Report,
)
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import MissingDependencyError, UsageError

# Commands whose run-time data tools ready checks in full: the input, its
# reference genome and, for annotation, the annotation file. Others also look
# up library data (caches, panels, catalogs, N-count tables, trees) when they
# run, which isn't checked yet: their readiness stays unverified.
DATA_CHECKED = frozenset(
    {
        "inspect build",
        "reads convert", "reads extract",
        "qc fastp", "qc fastqc", "qc vcf",
        "reads index", "reads merge", "reads sort", "reads subset",
        "reads unindex", "reads unsort",
        "annotate alphamissense", "annotate cadd", "call all", "call small", "annotate clinvar",
        "vcf filter", "annotate gerp",
        "annotate gnomad", "annotate pharmgkb", "annotate phylop", "annotate revel",
        "annotate spliceai", "vcf export",
    }
)  # fmt: skip

# Tools a caller family reports itself, as its backend.
_FAMILY_TOOLS = {
    "clair3": {"docker", "run_clair3.sh", "wgse-clair3"},
    "deepvariant": {"docker", "run_deepvariant", "wgse-deepvariant"},
}


def inspect_command(argv: list[str]) -> Report:
    """The readiness of the command line ``argv``."""
    from wgsextract_cli.cli.argv import config_path_from_argv
    from wgsextract_cli.commands.tools.needs import command_config, parse_command_line
    from wgsextract_cli.core import sample_workspace
    from wgsextract_cli.core.results import redact_argv

    if not argv:
        raise UsageError(
            "Give the command to check after --, e.g. "
            "tools ready -- call small --input sample.bam"
        )
    config = config_path_from_argv(argv)
    with command_config(config) as loaded:
        if not loaded:
            raise UsageError("The command line's --config can't be loaded.")
        args = parse_command_line(argv, persist_genome=False)
        command = str(getattr(args, "_command", "") or "")
        report = Report(
            command,
            redact_argv(argv),
            {
                "os": sys.platform,
                "machine": platform.machine(),
                "python": platform.python_version(),
            },
        )
        with sample_workspace.recording_paused():
            _check(report, command, args)
    if config:
        # Fixes act on the library and settings of the config checked.
        path = str(Path(config).expanduser().resolve())
        for item in report.items:
            if item.fix_arguments:
                item.fix_arguments = ["--config", path, *item.fix_arguments]
    return report


def _check(report: Report, command: str, args: argparse.Namespace) -> None:
    from wgsextract_cli.api._cli_args import command_params
    from wgsextract_cli.cli.platform_support import verify_platform_support
    from wgsextract_cli.commands._command_needs import COMMAND_NEEDS, DOWNLOAD
    from wgsextract_cli.commands._readiness_tools import command_tools
    from wgsextract_cli.core.optional_tools import executable_override
    from wgsextract_cli.core.readiness.components import tool_item
    from wgsextract_cli.core.readiness.data import data_items
    from wgsextract_cli.core.utils import WGSExtractError

    cls = command_params(command)
    explicit = getattr(args, "_explicit_dests", None)
    if cls is not None and explicit is not None:
        cls.prepare_cli_args(args, explicit)

    needs = COMMAND_NEEDS.get(command)
    if needs is not None and needs.runtime == DOWNLOAD:
        report.add(
            Item(
                "network",
                command,
                UNSUPPORTED,
                detail="this command downloads; run it while online",
            )
        )
    try:
        verify_platform_support(args)
    except WGSExtractError as error:
        report.add(Item("platform", command, UNSUPPORTED, detail=str(error)))
    caller = str(getattr(args, "caller", "") or "") if command == "call small" else ""
    family = _FAMILY_TOOLS.get(caller, set())
    for tool in command_tools(args):
        if tool not in family:
            report.add(tool_item(tool, override=executable_override(tool, args)))
    if (
        command == "ref index"
        and getattr(args, "dense_sa", False)
        and not getattr(args, "list", False)
        and not getattr(args, "delete", False)
    ):
        report.add(_dense_sa_build_item())
    data = data_items(command, args, _file_options(command, args))
    report.add(*data)
    data_checked = command in DATA_CHECKED or (
        command == "vcf repair" and getattr(args, "source", None) == "ftdna"
    )
    if not data_checked and needs is not None and needs.runtime != DOWNLOAD:
        report.add(
            Item(
                "coverage",
                "run-time library data",
                UNVERIFIED,
                required=False,
                detail=f"{command} also looks up reference-library data when it "
                "runs, which tools ready doesn't check yet; `wgsextract ref status` "
                "lists what is installed",
            )
        )
    if caller in _FAMILY_TOOLS:
        report.add(*_family_items(caller, args, data))


def _dense_sa_build_item() -> Item:
    from wgsextract_cli.core import dense_suffix_array
    from wgsextract_cli.core.native_aligners import NativeAlignerUnusable

    try:
        native = dense_suffix_array.build()
    except NativeAlignerUnusable as error:
        return Item("tool", "wgse-bwa", MISSING, detail=str(error))
    return Item(
        "tool",
        native.binary,
        RUNNABLE,
        path=native.path,
        version=native.version,
    )


def _family_items(
    caller: str, args: argparse.Namespace, data: list[Item]
) -> list[Item]:
    from wgsextract_cli.api._params import from_namespace

    reference = next(
        (item.path for item in data if item.kind == "reference" and item.path), None
    )
    if caller == "clair3":
        from wgsextract_cli.api._specs.call_variants import VcfClair3Params
        from wgsextract_cli.commands.call.clair3_readiness import clair3_items

        reads = next(
            (
                item.path
                for item in data
                if item.kind == "input" and item.status == RUNNABLE and item.path
            ),
            None,
        )
        return clair3_items(from_namespace(VcfClair3Params, args), reads)
    from wgsextract_cli.api._specs.call_variants import VcfDeepvariantParams
    from wgsextract_cli.commands.call.deepvariant_readiness import deepvariant_items

    return deepvariant_items(from_namespace(VcfDeepvariantParams, args), reference)


def _file_options(
    command: str, args: argparse.Namespace
) -> Iterator[tuple[str, str, object]]:
    """Translate the registered parameter schema into named path options."""
    from wgsextract_cli.api._cli_args import command_params
    from wgsextract_cli.api._params import effective_path_kind, param_fields

    cls = command_params(command)
    if cls is not None:
        for field in param_fields(cls):
            if effective_path_kind(command, field, args) in (
                "file",
                "file_or_directory",
            ):
                yield field.name, field.flags[0], getattr(args, field.dest, None)


def run_ready(params: ToolsReadyParams) -> None:
    """``tools ready``: each prerequisite of a command line and whether it
    can run here offline; fails (exit 3) when it can't."""
    import shlex

    argv = list(params.command_line)
    if argv[:1] == ["--"]:
        argv = argv[1:]
    report = inspect_command(argv)
    details = report.as_dict()
    current_result().set_details(details)
    human_output(f"Readiness: wgsextract {shlex.join(details['command_line'])}")
    host = details["host"]
    human_output(f"Host: {host['os']} {host['machine']}\n")
    from wgsextract_cli.core.dependency_checks import reported_tool_version

    for item in details["items"]:
        reported = reported_tool_version(item["version"])
        version = f" [{reported}]" if reported else ""
        note = "" if item["required"] else " (advisory)"
        human_output(
            f"{item['status']:<12} {item['kind']:<10} {item['name']}{version}{note}"
        )
        if item["detail"]:
            human_output(f"{'':<24}{item['detail']}")
        licence = (item["evidence"].get("terms") or {}).get("licence")
        if licence:
            human_output(f"{'':<24}licence: {licence}")
        if item["status"] in ("missing", "stale", "incompatible") and (
            item["fix_arguments"] or item["fix_text"]
        ):
            fix = (
                f"wgsextract {shlex.join(item['fix_arguments'])}"
                if item["fix_arguments"]
                else item["fix_text"]
            )
            human_output(f"{'':<24}fix: {fix}")
    human_output("")
    for notice in details["notices"]:
        human_output(notice)
    if details["ready"]:
        human_output(
            "Ready to run offline"
            + (
                " (some items are unverified)."
                if details["status"] == "ready_unverified"
                else "."
            )
        )
        return
    raise MissingDependencyError(
        "Not ready to run offline; blocked by: " + ", ".join(details["blocking"])
    )
