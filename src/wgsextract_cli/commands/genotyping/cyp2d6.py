"""`typing cyp2d6`: CYP2D6 star alleles with Cyrius.

Cyrius (Illumina) calls CYP2D6
diplotypes, including copy-number and CYP2D6/CYP2D7 hybrid alleles, from the
depth and reads at the CYP2D6 locus of a 30x WGS BAM/CRAM. The pinned PyPI
package (cyrius 1.1.1) declares the PolyForm Strict License: use for
noncommercial purposes only, and no distribution or modification. WGS Extract
doesn't bundle it; `pixi install -e cyrius` fetches it from PyPI.

GRCh38 references with ALT contigs (hs38DH, GRCh38 full analysis set) carry
copies of CYP2D6 on chr22 ALTs: an aligner that isn't ALT-aware (bwa-mem2
without the .alt file) splits the locus's reads between chr22 and the ALTs,
leaving both copies at MAPQ 0 and about half depth, and Cyrius no-calls. The
locus and all chr22 ALT reads are then realigned to primary chr22 only, and
Cyrius runs on those plus its normalization regions as they were.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.genotyping import TypingCyp2d6Params
from wgsextract_cli.core.alignment.samtools_commands import (
    SAMTOOLS_SORT_DEFAULT_MEMORY,
    check_samtools_merge_fds,
    samtools_sort_options,
)
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.temp_directory import move_file, scratch_parent
from wgsextract_cli.core.utils import WGSExtractError, run_command, run_pipeline

from .common import (
    Alignment,
    env_tool,
    illumina_genome,
    open_alignment,
    write_bed,
    write_outside_calls,
)

LICENSE_NOTE = (
    " (Cyrius's PolyForm Strict license allows noncommercial use only, "
    "and no distribution or modification)"
)
# CYP2D6 through CYP2D7 (GRCh38 chr22:42123192-42145745) with 40 kb either side,
# so reads pair up within it. No Cyrius normalization region is within 0.1 Mb.
RESCUE_WINDOW = (42_080_000, 42_180_000)
# Cyrius's Call_info when its called variants fit one diplotype of main star
# alleles. It says pick_common_allele when it dropped rare alternatives
# (*34, *39, *4.009, *139) and more_than_one_match when several fit; such a
# call stays unresolved even under a PASS filter.
UNIQUE_CALL_INFO = ("unique_match", "unique_star")


@dataclass(frozen=True)
class CyriusCall:
    genotype: str | None
    filter: str | None
    # Total_CN is CYP2D6 and CYP2D7 together (normally 4), not CYP2D6 alone.
    total_cn: int | None
    total_cn_raw: float | None
    median_depth: float | None
    call_info: str | None = None
    raw_star_alleles: tuple[str, ...] = ()
    cnv_group: str | None = None

    @property
    def resolved(self) -> bool:
        """Cyrius stands behind one diplotype: a PASS filter on a unique match.
        Its LowQ_high_CN filter (about 6 or more CYP2D6 copies) isn't enough."""
        return bool(
            self.genotype
            and self.filter == "PASS"
            and self.call_info in UNIQUE_CALL_INFO
            and "/" in self.genotype
            and ";" not in self.genotype
        )

    @property
    def status(self) -> str:
        if not self.genotype:
            return "no_call"
        return "resolved" if self.resolved else "unresolved"

    @property
    def outside_call(self) -> str | None:
        """The genotype to give PharmCAT: only a resolved one."""
        if self.genotype and self.resolved:
            return pharmcat_copy_numbers(self.genotype)
        return None


# PharmCAT (after CPIC) bins 3 or more copies of these alleles as x≥3; others,
# such as *41x3, keep their count.
_BINNED_AT_3 = ("*1", "*2", "*4")


def pharmcat_copy_numbers(genotype: str) -> str:
    """Cyrius's *1/*2x3 as PharmCAT names it: *1/*2x≥3."""

    def name(match: re.Match[str]) -> str:
        allele, copies = match.group(1), int(match.group(2))
        return f"{allele}x≥3" if allele in _BINNED_AT_3 and copies >= 3 else match[0]

    return re.sub(r"(\*\d+)x(\d+)", name, genotype)


def _text(value: object) -> str | None:
    return str(value) if value not in (None, "", "None") else None


def _present(*parts: str | None) -> str:
    return "; ".join(p for p in parts if p) or "no details"


def parse_cyrius(json_path: str) -> CyriusCall:
    with open(json_path) as f:
        result = next(iter(json.load(f).values()))
    raw = result.get("Raw_star_allele")
    # A list of candidate haplotype sets ("*1_*4"); a plain string for the
    # deletion/hybrid groups Cyrius names directly ("*5/*5").
    raw_alleles = [raw] if isinstance(raw, str) else raw or []
    return CyriusCall(
        genotype=_text(result.get("Genotype")),
        filter=_text(result.get("Filter")),
        total_cn=result.get("Total_CN"),
        total_cn_raw=result.get("Total_CN_raw"),
        median_depth=result.get("Median_depth"),
        call_info=_text(result.get("Call_info")),
        raw_star_alleles=tuple(a for a in map(_text, raw_alleles) if a),
        cnv_group=_text(result.get("CNV_group")),
    )


def cyrius_genome(aln: Alignment) -> str:
    """Cyrius's -g: 38, or 19/37 for GRCh37 with/without "chr" names."""
    return illumina_genome(aln, "Cyrius")


def _region_bed(genome: str) -> str:
    python = env_tool("cyrius_python", "cyrius", LICENSE_NOTE)
    locate = (
        "import sys, cyrius; from pathlib import Path; "
        "print(Path(cyrius.__file__).parent / 'data' / "
        "f'CYP2D6_region_{sys.argv[1]}.bed')"
    )
    result = run_command([*python, "-c", locate, genome], capture_output=True)
    path = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
    if not Path(path).is_file():
        raise WGSExtractError(f"Cyrius's region file {path or '(none)'} is missing.")
    return path


def rescue_alt_reads(
    aln: Alignment, region_bed: str, alts: list[str], work: str
) -> str:
    """A BAM of Cyrius's normalization regions as aligned plus the CYP2D6 locus
    realigned, with its chr22 ALT reads, to primary chr22."""
    reference = aln.require_reference()
    verify_dependencies(["samtools", "minimap2"])
    chrom = aln.contig("22")
    start, end = RESCUE_WINDOW
    threads = aln.threads
    check_samtools_merge_fds(2)
    sort_opts = samtools_sort_options(
        threads, SAMTOOLS_SORT_DEFAULT_MEMORY, input_bytes=None
    )

    with open(region_bed) as f:
        norm = [
            (fields[0], int(fields[1]), int(fields[2]))
            for fields in (line.split("\t") for line in f)
            if len(fields) > 4 and fields[4] == "norm"
        ]
    norm_bam = str(Path(work, "norm.bam"))
    run_command(
        ["samtools", "view", "-@", threads, "-b", "-M", "-L",
         write_bed(str(Path(work, "norm.bed")), norm), *aln.ref_opt,
         "-o", norm_bam, aln.path]
    )  # fmt: skip

    chrom_fasta = str(Path(work, f"{chrom}.fa"))
    run_command(["samtools", "faidx", "-o", chrom_fasta, reference, chrom])
    window_bed = write_bed(str(Path(work, "window.bed")), [(chrom, start, end)])
    locus_bam = str(Path(work, "locus.bam"))
    logging.info(
        f"Realigning the CYP2D6 locus and {len(alts)} {chrom} ALT contigs' reads "
        f"to primary {chrom} (the input has ALT contigs)..."
    )
    run_pipeline(
        [
            [
                "samtools",
                "view",
                "-u",
                "-F",
                "0x900",
                *aln.ref_opt,
                aln.path,
                f"{chrom}:{start + 1}-{end}",
                *alts,
            ],
            [
                "samtools",
                "collate",
                "-u",
                "-O",
                "-@",
                threads,
                "-",
                str(Path(work, "collate")),
            ],
            # Interleaved, so minimap2 pairs mates and maps orphans single-ended.
            ["samtools", "fastq", "-n", "-"],
            ["minimap2", "-t", threads, "-ax", "sr", chrom_fasta, "-"],
            ["samtools", "fixmate", "-u", "-m", "-", "-"],
            [
                "samtools",
                "sort",
                "-u",
                *sort_opts,
                "-T",
                str(Path(work, "sort")),
                "-",
            ],
            ["samtools", "markdup", "-u", "-", "-"],
            # Reads realigned outside the locus (other chr22 ALT genes) are dropped.
            ["samtools", "view", "-b", "-L", window_bed, "-o", locus_bam, "-"],
        ],  # fmt: skip
        description="CYP2D6 ALT rescue",
    )
    mini_bam = str(Path(work, "cyp2d6.bam"))
    run_command(["samtools", "merge", "-f", "-@", threads, "-o", mini_bam,
                 norm_bam, locus_bam])  # fmt: skip
    run_command(["samtools", "index", mini_bam])
    return mini_bam


def run_cyp2d6(params: TypingCyp2d6Params) -> None:
    aln = open_alignment(params)
    genome = cyrius_genome(aln)
    cyrius = env_tool("cyrius", "cyrius", LICENSE_NOTE)
    region_bed = _region_bed(genome)
    alts = aln.alt_contigs("22")
    if alts:
        aln.require_reference()

    prefix = f"{aln.stem}.cyrius"
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(aln.outdir), prefix=".wgse_cyp2d6_"
    ) as work:
        reads = rescue_alt_reads(aln, region_bed, alts, work) if alts else aln.path
        manifest = str(Path(work, "manifest.txt"))
        with open(manifest, "w", newline="\n") as f:
            f.write(str(absolute_path(reads)) + "\n")
        command = [*cyrius, "-m", manifest, "-g", genome, "-o", work, "-p", prefix]
        if reads.lower().endswith(".cram"):
            command += ["-r", aln.require_reference()]
        logging.info("Calling CYP2D6 with Cyrius...")
        try:
            run_command(command)
        except subprocess.CalledProcessError as e:
            raise WGSExtractError(f"Cyrius failed (exit {e.returncode}).") from e
        for suffix in (".tsv", ".json"):
            if not Path(work, prefix + suffix).is_file():
                raise WGSExtractError(
                    f"Cyrius finished without writing {prefix}{suffix}."
                )
            move_file(
                str(Path(work, prefix + suffix)),
                str(Path(aln.outdir, prefix + suffix)),
            )

    call = parse_cyrius(str(Path(aln.outdir, f"{prefix}.json")))
    depth = f"{call.median_depth:g}x" if call.median_depth is not None else "unknown"
    alternatives = ";".join(call.raw_star_alleles) or None
    result = current_result()
    result.set_reference(aln.reference)
    result.add_output(Path(aln.outdir, prefix + ".tsv"), "cyp2d6_calls")
    result.add_output(Path(aln.outdir, prefix + ".json"), "cyrius_report")
    result.add_metrics(
        cyp2d6_genotype=call.genotype,
        cyp2d6_filter=call.filter,
        cyp2d6_call_status=call.status,
        cyp2d6_call_info=call.call_info,
        cyp2d6_raw_star_alleles=alternatives,
        cyp2d6_cnv_group=call.cnv_group,
        cyp2d6_cyp2d7_copy_number=call.total_cn,
        median_depth=call.median_depth,
    )
    cn = call.total_cn if call.total_cn is not None else "?"
    facts = _present(
        f"filter {call.filter}" if call.filter else "",
        f"Cyrius {call.call_info}" if call.call_info else "",
        f"candidates {alternatives}" if alternatives else "",
        f"CNV group {call.cnv_group}" if call.cnv_group else "",
        f"CYP2D6+CYP2D7 copy number {cn}, raw {call.total_cn_raw}",
        f"median depth {depth}",
    )
    logging.info(
        f"CYP2D6: {call.genotype or 'no call'}, {call.status.replace('_', ' ')} "
        f"({facts})"
    )
    if call.filter == "LowQ_high_CN":
        warn(
            "high_copy_number",
            "Cyrius flagged a high copy number (about 6 or more CYP2D6 copies; "
            f"CYP2D6+CYP2D7 copy number {call.total_cn}), so the call is low "
            "confidence; no PharmCAT outside call was written.",
            gene="CYP2D6",
            cyp2d6_cyp2d7_copies=call.total_cn,
        )
    elif call.genotype and not call.resolved:
        warn(
            "genotype_ambiguous",
            "Cyrius couldn't settle on one genotype "
            f"({_present(call.filter, call.call_info, alternatives)}); no "
            "PharmCAT outside call was written.",
            gene="CYP2D6",
            filter=call.filter,
            call_info=call.call_info,
            candidates=alternatives,
        )
    elif not call.genotype:
        warn(
            "no_call",
            "Cyrius made no call. It needs about 30x whole-genome data; check the "
            f"median depth ({depth}) and that the input is WGS, not exome.",
            gene="CYP2D6",
        )
    write_outside_calls(
        str(Path(aln.outdir, f"{aln.stem}.cyp2d6.pharmcat.tsv")),
        [("CYP2D6", call.outside_call)] if call.outside_call else [],
    )
    logging.info(f"Cyrius results: {str(Path(aln.outdir, prefix + '.tsv'))}")


cmd_cyp2d6 = cli_handler(TypingCyp2d6Params, run_cyp2d6)
