"""GRCh38 SCREEN cCRE regulatory track get, check and remove helpers."""

import logging

from wgsextract_cli.api._runtime import cancel_event
from wgsextract_cli.api._specs.data import (
    DataCheckParams,
    DataGetParams,
    DataRemoveParams,
)
from wgsextract_cli.core import regulatory_data
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.ref_library import removal as library_removal
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import WGSExtractError


def remove_regulatory(params: DataRemoveParams) -> None:
    table = regulatory_data.path(str(params.library()))
    paths = [table, regulatory_data.index(table), regulatory_data.marker(table)]
    if library_removal.remove(paths):
        human_output(f"Deleted {regulatory_data.LABEL}.")
    else:
        human_output(f"No {regulatory_data.LABEL} installed; nothing to delete.")


def check_regulatory(params: DataCheckParams) -> None:
    table = regulatory_data.path(str(params.library()))
    source = regulatory_data.provenance(table, verify=True)
    if source is None:
        raise WGSExtractError(regulatory_data.missing(table))
    logging.info("%s: %s (%s)", regulatory_data.LABEL, table, source["origin"])
    result = current_result()
    result.set_details({"regulatory_source": source})
    result.add_input(table, "regulatory_track")
    result.add_input(regulatory_data.index(table), "regulatory_track_index")
    result.add_input(regulatory_data.marker(table), "regulatory_provenance")


def run_regulatory(params: DataGetParams) -> None:
    table = regulatory_data.path(str(params.library()))
    bed = params.bed
    source = regulatory_data.provenance(table, verify=True)
    publish = bed is not None or (not source or source["origin"] != "upstream")
    if publish:
        verify_dependencies(["bgzip", "tabix"])
        regulatory_data.install(table, bed, cancel=cancel_event())
        source = regulatory_data.provenance(table)
    if source is None:
        raise WGSExtractError(regulatory_data.missing(table))

    logging.info("%s: %s (%s)", regulatory_data.LABEL, table, source["origin"])
    result = current_result()
    result.set_details({"regulatory_source": source})
    record = result.add_output if publish else result.add_input
    record(table, "regulatory_track")
    record(regulatory_data.index(table), "regulatory_track_index")
    record(regulatory_data.marker(table), "regulatory_provenance")
