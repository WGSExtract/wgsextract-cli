from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.file_probes import optional_probe
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.region_selection import (
    comma_region_items,
    is_region_file,
    literal_region,
)


def extracted_locus(region: str, alignment: PathInput) -> str | None:
    """One extracted interval for the viewer, bounded by the alignment header."""
    if is_region_file(region) or len(comma_region_items(region)) != 1:
        return None
    header = optional_probe(get_bam_header, alignment)
    if header is None:
        return None
    lengths = sequence_lengths(header)
    try:
        chrom, start, end = literal_region(region, lengths)
    except ValueError:
        return None
    return f"{chrom}:{start + 1}-{end}"
