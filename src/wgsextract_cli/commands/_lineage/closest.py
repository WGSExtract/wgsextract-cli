"""``lineage mt --closest``: rank mitoLEAF Table S4 records against the sample.

The sample comes from mutserve's calls and per-position read table, kept by
``--contamination`` on an rCRS BAM/CRAM. Rules: docs/mitochondrial-comparison.md.
"""

from __future__ import annotations

import collections
import csv
from pathlib import Path

from wgsextract_cli.core import mitoleaf
from wgsextract_cli.core import mt_heteroplasmy as mt
from wgsextract_cli.core.mt_closest import (
    MtClosestInsufficientEvidenceError,
    MtDifference,
    MtSampleEventConflictError,
    rank_closest,
    require_enough_evidence,
    sample_from_evidence,
)
from wgsextract_cli.core.result_context import warn
from wgsextract_cli.core.utils import WGSExtractError

MATCHES = "closest_mitogenomes.tsv"
SKIPPED = "closest_mitogenomes_skipped.tsv"
MATCHES_ROLE = "closest_mitogenomes"
SKIPPED_ROLE = "closest_mitogenomes_skipped"


def _label(difference: MtDifference) -> str:
    """``73:G/A``: rCRS position, sample allele / published allele. An
    inserted base is named by its index, as in ``4.2:G/T`` or a gap run
    after it, ``4.1:A/-``."""
    position = (
        f"{difference.position}.{difference.index}"
        if difference.index
        else f"{difference.position}"
    )
    return f"{position}:{difference.sample}/{difference.published}"


def rank(
    outputs: list[tuple[Path, str]],
    origin: str | None,
    outdir: Path,
    top: int,
    library: Path | None,
    workers: int = 1,
) -> tuple[dict[str, object], list[tuple[Path, str]]]:
    """Rank the kept mutserve evidence; returns ``details.closest_mitogenomes``
    and the written outputs with their roles."""
    roles = {role: path for path, role in outputs}
    evidence = mt.load_evidence(
        roles.get(mt.CALLS_ROLE), roles.get(mt.SITE_EVIDENCE_ROLE)
    )
    if evidence is None or origin != mt.RCRS:
        raise WGSExtractError(
            "--closest needs mutserve's calls and read table on the rCRS; "
            "this run has none (CHM13v2.0 chrM evidence isn't supported yet)."
        )
    try:
        sample = sample_from_evidence(evidence)
    except MtSampleEventConflictError as error:
        raise WGSExtractError(f"--closest: {error}") from error
    # Refuse before resolving, downloading or reading the table.
    try:
        require_enough_evidence(sample)
    except MtClosestInsufficientEvidenceError as error:
        warn("mt_closest_insufficient_evidence", str(error))
        return {
            "refused": str(error),
            "callable_positions": error.callable_positions,
            "unmasked_positions": error.unmasked_positions,
            "records_compared": 0,
        }, []
    table = mitoleaf.ensure_table(library)
    published = mitoleaf.read_records(table)
    details: dict[str, object] = {
        "source": mitoleaf.CREDIT,
        "version": mitoleaf.VERSION,
        "sha256": mitoleaf.SHA256,
        "records_compared": len(published.records),
        "records_skipped": len(published.skipped_records),
        "skipped_reasons": dict(
            collections.Counter(s.reason for s in published.skipped_records)
        ),
    }
    written: list[tuple[Path, str]] = []
    skipped_path = outdir / SKIPPED
    with skipped_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        writer.writerow(["accession", "reason"])
        writer.writerows((s.accession, s.reason) for s in published.skipped_records)
    written.append((skipped_path, SKIPPED_ROLE))
    report = rank_closest(sample, published.records, top, workers=workers)
    matches_path = outdir / MATCHES
    with matches_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        writer.writerow(
            ["accession", "haplogroup", "distance", "compared_positions", "differences"]
        )
        for match in report.matches:
            writer.writerow(
                [
                    match.accession,
                    match.haplogroup,
                    match.distance,
                    match.compared_positions,
                    " ".join(map(_label, match.differences)),
                ]
            )
    written.append((matches_path, MATCHES_ROLE))
    details |= {
        "callable_fraction": round(report.callable_fraction, 4),
        "indels_not_compared": sorted(sample.unassessed),
        "matches": [
            {
                "accession": match.accession,
                "haplogroup": match.haplogroup,
                "distance": match.distance,
                "compared_positions": match.compared_positions,
                "differences": [_label(d) for d in match.differences],
            }
            for match in report.matches
        ],
        "mixed_sites": [
            {
                "position": site.position,
                "ref": site.ref,
                "alt": site.alt,
                "allele_fraction": site.allele_fraction,
            }
            for site in report.mixed_sites
        ],
    }
    print(f"Closest published mitogenomes (mitoLEAF Table S4, top {top}):")
    for match in report.matches:
        print(
            f"  {match.accession}\t{match.haplogroup}\tdistance {match.distance}"
            f"\t{match.compared_positions} positions compared"
        )
    if report.mixed_sites:
        print(
            "  Mixed sites left out: "
            + ", ".join(
                f"{s.position} {s.alt} {s.allele_fraction:.0%}"
                for s in report.mixed_sites
            )
        )
    if sample.unassessed:
        kinds = " and ".join(f"{kind}s" for kind in sorted(sample.unassessed))
        print(f"  Not compared, because the sample's caller skips them: {kinds}")
    print(f"  {len(published.skipped_records)} records skipped: see {SKIPPED}")
    return details, written
