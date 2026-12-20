"""GTEx v10 eQTL track get, check and remove helpers."""

import logging

from wgsextract_cli.api._runtime import cancel_event
from wgsextract_cli.api._specs.data import (
    DataCheckParams,
    DataGetParams,
    DataRemoveParams,
)
from wgsextract_cli.core import gtex_data, resource_releases
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.ref_library import removal as library_removal
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import WGSExtractError


def run_gtex(
    params: DataGetParams | DataCheckParams | DataRemoveParams,
    *,
    download: bool = False,
    delete: bool = False,
) -> None:
    pairs = params.pairs
    table = gtex_data.path(str(params.library()), pairs)
    if delete:
        paths = [table, gtex_data.receipt_path(table)]
        if library_removal.remove(paths):
            human_output(f"Deleted {gtex_data.label(pairs)}.")
        else:
            human_output(f"No {gtex_data.label(pairs)} installed; nothing to delete.")
        return
    cancel = cancel_event()
    published = False
    try:
        with gtex_data.open_track(table, pairs=pairs, verify=True, cancel=cancel) as (
            _,
            source,
        ):
            pass
    except OnlineOnlyError:
        raise
    except WGSExtractError:
        if not download or (cancel and cancel.is_set()):
            raise
        gtex_data.install(table, pairs=pairs, cancel=cancel)
        with gtex_data.open_track(table, pairs=pairs) as (_, source):
            pass
        published = True
    logging.info("%s: %s", gtex_data.label(pairs), table)
    result = current_result()
    result.set_details({"gtex_source": source})
    resource_releases.record_pinned(gtex_data.resource(pairs), gtex_data.BUILD, table)
    record = result.add_output if published else result.add_input
    record(table, "gtex_track")
    record(gtex_data.receipt_path(table), "gtex_track_provenance")
