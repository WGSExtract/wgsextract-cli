"""Conservative SNP read evidence, never inferred caller genotypes."""

from __future__ import annotations

import gzip
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core.alignment_evidence import AlignmentReads
from wgsextract_cli.core.utils import UsageError, run_command

MIN_DEPTH = 10
MAX_DEPTH = 10_000
POLICY = {
    "min_depth": MIN_DEPTH,
    "min_mapping_quality": 20,
    "min_base_quality": 20,
    "max_raw_depth": MAX_DEPTH,
    "baq": False,
    "overlapping_mates": "count_once",
    "excluded_reads": "unmapped,secondary,supplementary,duplicate,QC-failed,orphan,unavailable_quality",
    "reference_support": "autosomal SNP; both REF strands; zero non-REF; no indel/skip/ambiguous evidence",
    "genotypes_inferred": False,
}


@dataclass(frozen=True)
class Site:
    chrom: str
    pos: int
    ref: str | None = None
    alt: str | None = None

    @property
    def supported(self) -> bool:
        return (
            (self.ref is None or self.ref in "ACGT" and len(self.ref) == 1)
            and (
                self.ref is None
                or self.alt is None
                or self.ref not in self.alt.split(",")
            )
            and (
                self.alt is None
                or all(len(a) == 1 and a in "ACGT" for a in self.alt.split(","))
            )
        )


def read_sites(path: Path) -> list[Site]:
    """Single-base BED, 1-based TSV (chrom pos [ref alt]), or VCF."""
    opener = gzip.open if path.suffix.lower() == ".gz" else open
    name = path.name.lower().removesuffix(".gz")
    vcf, bed = name.endswith(".vcf"), name.endswith(".bed")
    sites = []
    with opener(path, "rt", encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip() or line.startswith("#"):
                continue
            fields = line.rstrip().split("\t")
            if fields[0].lower() == "chrom":
                continue
            try:
                pos = int(fields[1]) + int(bed)
                if bed and int(fields[2]) != pos:
                    raise ValueError("BED intervals must be one base")
                ref = (
                    fields[3]
                    if vcf
                    else fields[2]
                    if not bed and len(fields) > 2
                    else None
                )
                alt = (
                    fields[4]
                    if vcf
                    else fields[3]
                    if not bed and len(fields) > 3
                    else None
                )
                if pos < 1 or not fields[0] or ":" in fields[0]:
                    raise ValueError("invalid coordinate")
                sites.append(
                    Site(
                        fields[0],
                        pos,
                        ref.upper() if ref not in (None, ".") else None,
                        alt.upper() if alt not in (None, ".") else None,
                    )
                )
            except (ValueError, IndexError) as exc:
                raise UsageError(f"Invalid site at {path}:{number}: {exc}.") from exc
    if not sites:
        raise UsageError("No sites were supplied.")
    return sites


def empty_row(site: Site, reason: str) -> dict[str, Any]:
    return {
        "chrom": site.chrom,
        "pos": site.pos,
        "ref": site.ref,
        "alt": site.alt,
        "source": "alignment",
        "state": "not_assessed",
        "reason": reason,
        "callable": False,
        "depth": None,
        "ref_count": None,
        "alt_count": None,
        "non_ref_fraction": None,
        "alt_fraction": None,
        **{f"{b}_{strand}": None for b in "ACGT" for strand in ("forward", "reverse")},
    }


def pileup_counts(bases: str, ref: str) -> tuple[dict[str, int], bool]:
    """Parse samtools bases, including indel payloads and spanning deletions."""
    counts = {f"{b}_{s}": 0 for b in "ACGT" for s in ("forward", "reverse")}
    blocked = False
    i = 0
    while i < len(bases):
        base = bases[i]
        i += 1
        if base == "^":
            i += 1
        elif base == "$":
            continue
        elif base in "+-":
            blocked = True
            end = i
            while end < len(bases) and bases[end].isdigit():
                end += 1
            if end == i:
                raise UsageError("Malformed samtools pileup indel.")
            i = end + int(bases[i:end])
        elif base in ".,ACGTacgt":
            nucleotide = ref if base in ".," else base.upper()
            strand = "reverse" if base == "," or base.islower() else "forward"
            if nucleotide in "ACGT":
                counts[f"{nucleotide}_{strand}"] += 1
            else:
                blocked = True
        else:
            blocked = True
    return counts, blocked


def classify(
    site: Site, ref: str, bases: str, *, saturated: bool = False
) -> dict[str, Any]:
    if not Site(site.chrom, site.pos, ref, site.alt).supported:
        return empty_row(site, "unsupported_allele")
    row = empty_row(site, "zero_depth")
    counts, blocked = pileup_counts(bases, ref)
    depth = sum(counts.values())
    ref_count = (
        sum(counts[f"{ref}_{s}"] for s in ("forward", "reverse"))
        if ref in "ACGT"
        else 0
    )
    alt_count = (
        sum(
            counts[f"{a}_{s}"]
            for a in set(site.alt.split(","))
            for s in ("forward", "reverse")
        )
        if site.alt
        else None
    )
    row.update(
        ref=ref,
        depth=depth,
        ref_count=ref_count,
        alt_count=alt_count,
        non_ref_fraction=(depth - ref_count) / depth if depth else None,
        alt_fraction=alt_count / depth if depth and alt_count is not None else None,
        **counts,
    )
    if saturated:
        row.update(reason="depth_saturated")
    elif depth > ref_count:
        row.update(state="non_reference_reads", reason="non_reference_reads")
    elif blocked:
        row.update(reason="indel_skip_or_ambiguous")
    elif depth < MIN_DEPTH:
        row.update(reason="low_depth" if depth else "zero_depth")
    elif not counts[f"{ref}_forward"] or not counts[f"{ref}_reverse"]:
        row.update(reason="single_strand")
    else:
        row.update(
            state="reference_supported", reason="reference_supported", callable=True
        )
    return row


def collect(
    alignment: AlignmentReads, sites: Sequence[Site], work: Path
) -> list[dict[str, Any]]:
    rows = [
        empty_row(
            site, "unsupported_allele" if not site.supported else "unsupported_ploidy"
        )
        for site in sites
    ]
    wanted: dict[tuple[str, int], list[int]] = {}
    for i, site in enumerate(sites):
        if not site.supported:
            continue
        if site.chrom not in alignment.lengths:
            rows[i]["reason"] = "contig_missing"
            continue
        chrom = site.chrom.removeprefix("chr")
        if not chrom.isdecimal() or not 1 <= int(chrom) <= 22:
            continue
        if site.pos > alignment.lengths[site.chrom]:
            rows[i]["reason"] = "position_out_of_range"
        else:
            wanted.setdefault((site.chrom, site.pos), []).append(i)
    if not wanted:
        return rows
    regions = work / "sites.bed"
    regions.write_text(
        "".join(f"{c}\t{p - 1}\t{p}\n" for c, p in sorted(wanted)),
        encoding="utf-8",
        newline="\n",
    )
    positions = work / "sites.regions"
    positions.write_text(
        "".join(f"{c}:{p}-{p}\n" for c, p in sorted(wanted)),
        encoding="utf-8",
        newline="\n",
    )
    fasta = run_command(
        ["samtools", "faidx", "-r", str(positions), alignment.reference],
        capture_output=True,
    ).stdout
    reference = {}
    key = None
    for line in fasta.splitlines():
        if line.startswith(">"):
            c, interval = line[1:].rsplit(":", 1)
            key = (c, int(interval.split("-")[0]))
        elif key is not None:
            reference[key] = line.upper()
    for key, indices in wanted.items():
        ref = reference.get(key)
        if ref not in ("A", "C", "G", "T"):
            raise UsageError(f"No unambiguous FASTA base at {key[0]}:{key[1]}.")
        for i in indices:
            if sites[i].ref is not None and sites[i].ref != ref:
                raise UsageError(
                    f"REF mismatch at {key[0]}:{key[1]} against the alignment FASTA."
                )
    reads = alignment.read_subset(regions, work)
    raw = run_command(
        ["samtools", "depth", "-J", "-b", str(regions), reads], capture_output=True
    ).stdout
    saturated = {
        (f[0], int(f[1]))
        for line in raw.splitlines()
        if int((f := line.split("\t"))[2]) >= MAX_DEPTH
    }
    for key in saturated:
        for i in wanted.pop(key, []):
            rows[i] = empty_row(sites[i], "depth_saturated")
            rows[i]["ref"] = reference[key]
    if not wanted:
        return rows
    regions.write_text(
        "".join(f"{c}\t{p - 1}\t{p}\n" for c, p in sorted(wanted)),
        encoding="utf-8",
        newline="\n",
    )
    text = run_command(
        [
            "samtools",
            "mpileup",
            "-B",
            "-q",
            "20",
            "-Q",
            "20",
            "-d",
            "0",
            "--ff",
            "0xF04",
            "-f",
            alignment.reference,
            "-l",
            str(regions),
            reads,
        ],
        capture_output=True,
    ).stdout
    bases = {}
    for line in text.splitlines():
        f = line.split("\t")
        bases[f[0], int(f[1])] = f[4] if int(f[3]) else ""
    for key, indices in wanted.items():
        for i in indices:
            rows[i] = classify(
                sites[i], reference[key], bases.get(key, ""), saturated=False
            )
    return rows
