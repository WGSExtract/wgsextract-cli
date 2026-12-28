"""Whole genome or exome: tag an alignment that is shallow across the genome
but deep over the exome regions as WES, so it isn't reported as low coverage."""

from typing import Any

from wgsextract_cli.commands.inspect.metrics import LONG_READ_MIN_LEN
from wgsextract_cli.core.alignment.samtools_commands import alignment_index
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.wes_regions import (
    SEQUENCING_WES,
    SEQUENCING_WGS,
    WES_SCREEN_MAX_DEPTH,
    screen_wes,
)


def is_wes(data: dict[str, Any]) -> bool:
    return data.get("sequencing_type") == SEQUENCING_WES


def screen_sequencing(
    data: dict[str, Any],
    input_file: str,
    header: str,
    reference: str | None,
    scratch: str,
) -> bool:
    """Set ``data["sequencing_type"]`` (WGS or WES) and, when measured, the
    depth over the exome regions (``metrics["ard_wes"]``). Only an alignment
    shallower than `WES_SCREEN_MAX_DEPTH` is measured, through its index;
    deeper ones are whole genomes. True when ``data`` changed."""
    metrics = data.get("metrics") or {}
    depth = metrics.get("ard_mapped")
    if depth is None or data.get("sequencing_type"):
        return False
    if depth >= WES_SCREEN_MAX_DEPTH:
        data["sequencing_type"] = SEQUENCING_WGS
        return True
    # Long reads aren't exome-captured; an unindexed file can't be sampled
    # cheaply, so it is left untagged until it is indexed.
    if data.get("avg_read_len", 0) > LONG_READ_MIN_LEN:
        return False
    if alignment_index(input_file) is None:
        return False
    screen = screen_wes(
        input_file, sequence_lengths(header), float(depth), scratch, reference
    )
    if screen is None:
        return False
    metrics["ard_wes"] = round(screen.target_depth, 2)
    data["metrics"] = metrics
    data["sequencing_type"] = SEQUENCING_WES if screen.is_wes else SEQUENCING_WGS
    data["wes_regions"] = screen.bed
    return True
