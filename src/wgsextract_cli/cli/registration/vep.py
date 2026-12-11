from __future__ import annotations

import argparse

from wgsextract_cli.api._arguments import add_arguments
from wgsextract_cli.api._specs.vep import (
    VepDeleteParams,
    VepDownloadParams,
    VepRunParams,
    VepVerifyParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._certification import REPO, experimental, tested
from wgsextract_cli.commands._command_needs import (
    DOWNLOAD,
    MINUTES,
    SECONDS,
    _n,
)
from wgsextract_cli.commands._messages.vep import CLI_HELP

_REVIEWED = "2026-11-25"
CERTIFICATION = {
    "vep download": experimental(
        _REVIEWED,
        "Fixture resource acquisition does not qualify all upstream downloads.",
        f"{REPO}/blob/main/tests/test_vep_resources.py",
    ),
    "vep verify": tested(
        _REVIEWED,
        "test_vep_resources.py",
        "Local cache and resource checks on fixtures.",
    ),
    "vep delete": tested(
        _REVIEWED, "test_vep_resources.py", "Local cache deletion checked on fixtures."
    ),
    "vep run": tested(
        _REVIEWED,
        "test_vep_rs.py",
        "Fixture annotation output checked; not all engines and options are qualified.",
    ),
}

NEEDS = {
    # Minutes with vep-rs, the default; hours with Ensembl VEP.
    "vep run": _n(MINUTES, "bcftools", "tabix", "vep-rs", optional="samtools vep"),
    "vep download": _n(DOWNLOAD, "samtools", "vep-cache-builder", optional="tar"),
    "vep verify": _n(SECONDS, scale=""),
    "vep delete": _n(SECONDS, scale=""),
}


cli_vep_delete = command_handler("wgsextract_cli.commands.vep", "cli_vep_delete")
cli_vep_download = command_handler("wgsextract_cli.commands.vep", "cli_vep_download")
cli_vep_run = command_handler("wgsextract_cli.commands.vep", "cli_vep_run")
cli_vep_verify = command_handler("wgsextract_cli.commands.vep", "cli_vep_verify")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("vep", help=CLI_HELP["cmd_vep"])
    vep_subs = parser.add_subparsers(dest="vep_cmd", required=True)
    dl_parser = vep_subs.add_parser(
        "download", parents=[base_parser], help=CLI_HELP["cmd_vep-download"]
    )
    add_arguments(dl_parser, VepDownloadParams, config_defaults=True)
    dl_parser.set_defaults(func=cli_vep_download)
    verify_parser = vep_subs.add_parser(
        "verify", parents=[base_parser], help=CLI_HELP["cmd_vep-verify"]
    )
    add_arguments(verify_parser, VepVerifyParams, config_defaults=True)
    verify_parser.set_defaults(func=cli_vep_verify)
    delete_parser = vep_subs.add_parser(
        "delete", parents=[base_parser], help=CLI_HELP["cmd_vep-delete"]
    )
    add_arguments(delete_parser, VepDeleteParams, config_defaults=True)
    delete_parser.set_defaults(func=cli_vep_delete)
    run_parser = vep_subs.add_parser(
        "run", parents=[base_parser], help=CLI_HELP["cmd_vep-run"]
    )
    add_arguments(run_parser, VepRunParams, config_defaults=True)
    run_parser.set_defaults(func=cli_vep_run)
