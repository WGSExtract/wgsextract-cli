"""Use the existing Somalier scientific contract for a private comparison."""

import math
from pathlib import Path

from wgsextract_cli.core.network_policy import network_options
from wgsextract_cli.core.ref_library import somalier as somalier_resources
from wgsextract_cli.core.ref_library.resolver import (
    library_roots,
    resolve_reference_library,
)

from .relate import (
    MIN_SHARED_SITES,
    _extract,
    _float,
    _read_inputs,
    _relate,
    _sites_for,
    relationship,
    require_supported_platform,
)


def compare_single_sample_vcfs(
    source: Path, candidate: Path, work: Path
) -> tuple[int, float, bool] | None:
    """Return shared sites, relatedness and same-person status, or no evidence.

    Only VCFs are accepted here: an alignment can require an index or CRAM
    reference, and the preview never prepares either next to a user's file.
    """
    require_supported_platform()
    with network_options("off", False):
        source_item, candidate_item = _read_inputs([str(source), str(candidate)])
        items = (source_item, candidate_item)
        if any(item.kind != "vcf" or len(item.names) != 1 for item in items):
            return None
        root = library_roots(None)
        library = resolve_reference_library(root.resource_root(somalier_resources.FOLDER))
        sketches = []
        for item in items:
            sites = _sites_for(item, library)
            [sketch] = _extract(item, str(sites), None, work)
            if any(call.variants_only and not call.filled for call in item.coverage):
                return None
            sketches.append((item.prefix + item.names[0], item, sketch))
        panel = somalier_resources.require(library, somalier_resources.SITES["hg38", True])
        _, pairs = _relate(sketches, str(panel), None, work)
    if len(pairs) != 1:
        return None
    pair = pairs[0]
    score, ibs0, shared = (_float(pair, key) for key in ("relatedness", "ibs0", "n"))
    if not all(map(math.isfinite, (score, ibs0, shared))) or shared < MIN_SHARED_SITES:
        return None
    return int(shared), score, relationship(score, int(ibs0), int(shared)) == "same person"
