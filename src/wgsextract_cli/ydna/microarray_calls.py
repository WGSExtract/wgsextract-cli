# SPDX-License-Identifier: GPL-3.0-or-later
"""Haploid Y SNP calls from a consumer microarray file, for marker scoring.

Build and strand must be established by the file. Anything uncertain (no-calls,
heterozygous Y calls, probes that disagree, markers whose strand can't be
checked) stays unknown; it is never counted as a positive or a negative.
"""

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from wgsextract_cli.core.microarray.raw_liftover_chains import BUILD_NAMES
from wgsextract_cli.core.microarray.raw_parse import (
    COMPLEMENT,
    is_forward_strand_raw,
    parse_raw_file,
    raw_stem,
)
from wgsextract_cli.core.microarray.raw_vcf_export import (
    checked_sites,
    checked_source_build,
)
from wgsextract_cli.core.microarray.revisions import header_builds
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .yleaf_native.markers import Call, Marker
from .yleaf_native.trees import BUILDS

_UNKNOWN = {
    "no_call": "No call",
    "duplicate_conflict": "Conflicting probes",
    "heterozygous": "Heterozygous Y genotype",
    "indel_code": "Insertion/deletion code",
    "strand_unresolved": "Unresolved strand",
    "template_coordinate_conflict": "Coordinate conflicts with the chip",
    "template_chrom_conflict": "Coordinate conflicts with the chip",
}
STRAND_AMBIGUOUS = "Strand-ambiguous marker (A/T or C/G)"


@dataclass(frozen=True)
class MicroarrayYCalls:
    """One file's Y calls by position; unusable positions carry a reason."""

    sample: str
    build: str
    build_evidence: str
    format: str
    calls: dict[int, Call]
    positions: dict[str, int]

    def for_markers(self, markers: Iterable[Marker]) -> "MicroarrayYCalls":
        """Mask one tree's positions where a strand error would look like the
        other state. Other trees may read the same site unambiguously."""
        calls = dict(self.calls)
        for marker in markers:
            if (
                marker.ancestral.translate(COMPLEMENT) == marker.derived
                and (call := calls.get(marker.pos))
                and not call.description
            ):
                calls[marker.pos] = Call("NA", 0, 0, STRAND_AMBIGUOUS)
        return replace(self, calls=calls)

    @property
    def strand_ambiguous_markers(self) -> int:
        return sum(call.description == STRAND_AMBIGUOUS for call in self.calls.values())

    def record(self) -> dict[str, object]:
        return {
            "format": self.format,
            "build_evidence": self.build_evidence,
            "y_positions": self.positions,
        }


def read_microarray_y(
    path: Path, *, build: str | None = None, template_roots: Sequence[str] = ()
) -> MicroarrayYCalls:
    raw = parse_raw_file(path, template_roots=template_roots)
    try:
        source, evidence = checked_source_build(raw, build, template_roots)
    except UsageError as error:
        if len(header_builds(raw.header)) > 1:
            raise
        if build:
            raise UsageError(
                f"--build {build} conflicts with the build {raw.filename} establishes."
            ) from error
        raise UsageError(
            f"{raw.filename} does not establish its genome build. Use the file as the "
            "vendor exported it, or pass --build from the vendor's documentation."
        ) from error
    if source not in BUILDS:
        raise UsageError(
            f"{raw.filename} uses {BUILD_NAMES[source]}, which the Y trees do not "
            "cover. Convert it first with microarray liftover."
        )
    if not is_forward_strand_raw(raw):
        raise UsageError(
            f"{raw.filename} does not establish forward-strand genotypes, so its "
            "alleles cannot be compared with the Y tree."
        )
    sites, evidence = checked_sites(raw, source, evidence, template_roots)
    calls: dict[int, Call] = {}
    positions: Counter[str] = Counter()
    for site in sites:
        if site.chrom != "Y" or site.pos < 1:
            continue
        status = site.status
        if status in ("ok", "palindrome_unresolved") and len(set(site.gt)) > 1:
            status = "heterozygous"
        if status == "ok":
            positions["called"] += 1
            calls[site.pos] = Call(site.gt[0], 1, 100.0)
        else:
            positions[status] += 1
            calls[site.pos] = Call("NA", 0, 0, _UNKNOWN.get(status, "Unusable probe"))
    if not positions["called"]:
        raise WGSExtractError(
            f"{raw.filename} has no Y-chromosome markers with a usable call. Some "
            "vendors leave chrY out of their exports, and female samples have none."
        )
    return MicroarrayYCalls(
        sample=raw_stem(path),
        build=source,
        build_evidence=evidence,
        format=raw.vendor_version,
        calls=calls,
        positions={"total": sum(positions.values()), **dict(sorted(positions.items()))},
    )
