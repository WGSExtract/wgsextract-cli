"""The exome (WES) target regions in the reference library, and telling an
exome alignment from low-coverage whole-genome sequencing.

WGS Extract v4 ships two exome BEDs in the reference library's root, each in
``chrN`` and numeric (``...num.bed``) spellings: Illumina's TruSeq Exome v1.2
targets for GRCh37/hg19 and IDT's xGen Exome Research Panel (plus spike-in)
for GRCh38. `wes_bed` picks the one for an alignment's build and writes it
with the alignment's own contig names, so samtools reads it whichever
spelling the alignment uses.

An exome's reads pile onto its targets: 100x or more there, a few x across
the genome. `screen_wes` measures the mean depth over the targets and calls
the alignment WES when it is both deep there and far deeper than across the
genome, so a 120x exome is not reported as 3x low-coverage WGS. Whole-genome
reads are about as deep on the targets as elsewhere."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.builds import build_from_chr1_length
from wgsextract_cli.core.chromosomes import match_chromosome_name
from wgsextract_cli.core.temp_directory import scratch_directory
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command

# The library's exome BEDs by build: (chrN spelling, numeric spelling).
WES_BEDS: dict[str, tuple[str, str]] = {
    "hg19": (
        "TruSeq_Exome_TargetedRegions_v1.2.bed",
        "TruSeq_Exome_TargetedRegions_v1.2num.bed",
    ),
    "hg38": ("xgen_plus_spikein.GRCh38.bed", "xgen_plus_spikein.GRCh38num.bed"),
}
WES_BUILD_NAMES = {"hg19": "GRCh37/hg19", "hg38": "GRCh38/hg38"}
# An alignment is WES when its targets are at least this deep ...
WES_MIN_TARGET_DEPTH = 10.0
# ... and this many times deeper than the genome as a whole. Whole-genome
# reads measure about 1-1.3x; exomes 20x and more.
WES_MIN_ENRICHMENT = 5.0
# `info` screens for an exome only below this genome-wide depth, where it
# would otherwise warn of low coverage.
WES_SCREEN_MAX_DEPTH = 10.0
SEQUENCING_WES = "WES"
SEQUENCING_WGS = "WGS"


@dataclass(frozen=True)
class WesScreen:
    """The mean depth over the exome targets, and whether that makes the
    alignment an exome."""

    target_depth: float
    genome_depth: float
    bed: str

    @property
    def enrichment(self) -> float:
        if self.genome_depth <= 0:
            return float("inf") if self.target_depth > 0 else 0.0
        return self.target_depth / self.genome_depth

    @property
    def is_wes(self) -> bool:
        return (
            self.target_depth >= WES_MIN_TARGET_DEPTH
            and self.enrichment >= WES_MIN_ENRICHMENT
        )


def wes_bed_path(build: str | None, library: str | Path) -> Path | None:
    """The library's exome BED for ``build`` (hg19 or hg38), either spelling;
    None for another build or when neither file is installed."""
    names = WES_BEDS.get(build or "")
    if not names:
        return None
    for name in names:
        path = Path(library, name)
        if path.is_file():
            return path
    return None


def _library_folders(reference: str | None) -> list[Path]:
    """Where to look for the exome BEDs: a --ref library folder, the
    configured reference library, then the folders around a reference FASTA."""
    from wgsextract_cli.core.ref_library.assets import resolve_reference_library

    given = Path(reference).expanduser() if reference else None
    folders = [given] if given and given.is_dir() else []
    folders.append(Path(resolve_reference_library()))
    if given and not given.is_dir():
        folders += [given.parent, given.parent.parent]
    return list(dict.fromkeys(folders))


def find_wes_bed(build: str | None, reference: str | None = None) -> Path:
    """The installed exome BED for ``build``, or a UsageError saying why
    there is none."""
    if build not in WES_BEDS:
        supported = " and ".join(WES_BUILD_NAMES.values())
        shown = build or "an unrecognised build"
        raise UsageError(
            f"WES regions are available for {supported} alignments only, not {shown}."
        )
    for folder in _library_folders(reference):
        found = wes_bed_path(build, folder)
        if found:
            return found
    raise UsageError(
        f"The {WES_BUILD_NAMES[build]} exome BED ({WES_BEDS[build][0]}) is not in "
        "the reference library. Install the library's support files with "
        "'wgsextract data get bootstrap'."
    )


def renamed_regions(
    bed: Path, contigs: Mapping[str, int]
) -> Iterator[tuple[str, int, int, str]]:
    """The BED's intervals and their names (empty when it has none) on the
    alignment's own contig names; intervals on contigs it lacks are left out."""
    names: dict[str, str | None] = {}
    with bed.open(encoding="utf-8") as lines:
        for line in lines:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            fields = line.split("\t")
            if len(fields) < 3:
                continue
            chrom = fields[0]
            if chrom not in names:
                names[chrom] = match_chromosome_name(chrom, contigs)
            name = names[chrom]
            if name is not None:
                label = fields[3].strip() if len(fields) > 3 else ""
                yield name, int(fields[1]), int(fields[2]), label


@contextmanager
def wes_bed(
    contigs: Mapping[str, int],
    scratch: str | Path,
    reference: str | None = None,
) -> Iterator[str]:
    """A temporary copy of the exome BED for an alignment with ``contigs``
    (name: length), on its contig names."""
    build = build_from_chr1_length(dict(contigs))
    source = find_wes_bed(build, reference)
    with scratch_directory(scratch, prefix=".wes_") as work:
        path = Path(work, "WES.bed")
        count = 0
        with path.open("w", encoding="utf-8", newline="\n") as out:
            for name, start, end, label in renamed_regions(source, contigs):
                named = f"\t{label}" if label else ""
                out.write(f"{name}\t{start}\t{end}{named}\n")
                count += 1
        if not count:
            raise WGSExtractError(
                f"None of {source.name}'s regions are on the alignment's contigs."
            )
        logging.debug(f"WES regions: {count:,} intervals from {source}")
        yield str(path)


def target_depth(
    alignment: str, bed: str, reference: str | None = None
) -> tuple[float, int]:
    """Mean depth over ``bed``'s intervals and their total length, from one
    indexed ``samtools bedcov`` pass (duplicates, secondary and QC-failed
    reads excluded)."""
    command = [
        "samtools",
        "bedcov",
        "-j",
        *(["--reference", reference] if reference else []),
        bed,
        alignment,
    ]
    text = run_command(command, capture_output=True).stdout
    depth_sum = length = 0
    for line in text.splitlines():
        row = line.split("\t")
        if len(row) >= 4:
            length += int(row[2]) - int(row[1])
            # bedcov appends the summed depth after the BED's own columns.
            depth_sum += int(row[-1])
    return (depth_sum / length if length else 0.0), length


def screen_wes(
    alignment: str,
    contigs: Mapping[str, int],
    genome_depth: float,
    scratch: str | Path,
    reference: str | None = None,
) -> WesScreen | None:
    """Measure the alignment's depth over the exome targets; None when it
    can't be (no BED for its build, no index, samtools failed)."""
    try:
        source = find_wes_bed(build_from_chr1_length(dict(contigs)), reference)
        with wes_bed(contigs, scratch, reference) as bed:
            depth, _length = target_depth(alignment, bed, reference)
    except UsageError as e:
        logging.debug(f"WES screening skipped: {e}")
        return None
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        logging.warning(f"Could not measure the depth over the exome regions: {e}")
        return None
    return WesScreen(round(depth, 2), genome_depth, source.name)
