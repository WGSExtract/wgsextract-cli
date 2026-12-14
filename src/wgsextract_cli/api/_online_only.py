"""CLI admission for online-only reference files."""

from __future__ import annotations

from wgsextract_cli.api._params import Params
from wgsextract_cli.core.online_only import local_reads_only, refuse_cli_reference_reads
from wgsextract_cli.core.paths import cloud_placeholders_supported


def check_reference_inputs(params: Params) -> None:
    if not cloud_placeholders_supported() or getattr(params, "status", False):
        return
    if (
        params.COMMAND == "ref status"
        and getattr(params, "inventory_only", False)
        and not getattr(params, "verify_resource", None)
    ):
        return
    from wgsextract_cli.server.online_only_inputs import online_only_input_entries

    with local_reads_only():
        files = online_only_input_entries(
            params.COMMAND.replace(" ", "/"),
            params,
            params.to_dict(),
            None,
            references_only=True,
        )
    # The CLI approves paths, never an unconfirmed library selection. The
    # read guard still applies if execution discovers another online-only file.
    refuse_cli_reference_reads(path for _, path in files.entries)
