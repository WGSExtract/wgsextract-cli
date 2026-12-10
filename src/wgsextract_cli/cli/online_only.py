"""CLI admission for online-only reference files."""

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._ref_genomes import RefDenseSaParams, RefStatusParams
from wgsextract_cli.core.online_only import local_reads_only, refuse_cli_reference_reads
from wgsextract_cli.core.paths import cloud_placeholders_supported


def check_reference_inputs(params: Params) -> None:
    if not cloud_placeholders_supported() or getattr(params, "status", False):
        return
    if isinstance(params, RefDenseSaParams) and params.delete:
        return  # Deletion only uses names and metadata.
    if (
        isinstance(params, RefStatusParams)
        and params.inventory_only
        and not params.verify_resource
    ):
        return
    from wgsextract_cli.server.job_paths import online_only_input_entries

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
