"""`health hla`: HLA alleles with T1K.

T1K (MIT license) genotypes the HLA genes (class I A/B/C, class II DRB1/DQB1/
DPB1, ...) by aligning reads to every IPD-IMGT/HLA allele. Reads aligned to the
MHC, the HLA-* decoys and chromosome 6 ALT contigs (with their unmapped mates)
are extracted first, which keeps a 30x genome to under two minutes.

With --download permission, a missing allele index is built from the current
IPD-IMGT/HLA release (45 MB) into <reference library>/downloads/t1k_hla.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.health import (
    INDEX_FASTA,
    HealthHlaParams,
    index_folder,
)
from wgsextract_cli.core.hla_calls import PHARMCAT_GENES
from wgsextract_cli.core.hla_calls import HlaCall as HlaCall
from wgsextract_cli.core.hla_calls import parse_t1k as parse_t1k
from wgsextract_cli.core.hla_calls import reported_diplotype as reported_diplotype
from wgsextract_cli.core.hla_calls import two_field as two_field
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.read_scope import may_follow
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.t1k_index import build_hla_index
from wgsextract_cli.core.temp_directory import move_file, scratch_parent
from wgsextract_cli.core.utils import WGSExtractError, run_command, run_pipeline

from .common import Alignment, env_tool, open_alignment, write_bed, write_outside_calls

RELEASE_FILE = "release.txt"
# The MHC (GRCh38 chr6:28,510,120-33,480,577, GRCh37 chr6:28,477,797-33,448,354).
MHC = {"hg38": (28_510_119, 33_480_577), "hg19": (28_477_796, 33_448_354)}
_EXTRA_CONTIG = re.compile(r"^(?:HLA-|(?:chr)?6_)")
REPORTED_GENES = ("HLA-A", "HLA-B", "HLA-C", "HLA-DRB1", "HLA-DQA1", "HLA-DQB1",
                  "HLA-DPA1", "HLA-DPB1")  # fmt: skip


def _build_index(directory: str) -> None:
    from wgsextract_cli.core.network_policy import require_network

    require_network("IPD-IMGT/HLA T1K allele index")
    parent = str(Path(directory).parent)
    Path(parent).mkdir(parents=True, exist_ok=True)
    logging.info(
        "Building the T1K HLA index from the current IPD-IMGT/HLA release "
        "(downloads 45 MB, once)..."
    )
    with tempfile.TemporaryDirectory(dir=parent, prefix=".t1k_hla_") as work:
        built_fasta, release = build_hla_index(Path(work), index_fasta=INDEX_FASTA)
        index = str(Path(work, "index"))
        Path(index).mkdir(parents=True)
        shutil.move(str(built_fasta), index)
        with open(
            str(Path(index, RELEASE_FILE)), "w", encoding="utf-8", newline="\n"
        ) as f:
            f.write(f"IPD-IMGT/HLA {release}\n")
        if Path(directory).exists():  # an incomplete index being rebuilt
            shutil.rmtree(directory)
        Path(index).replace(directory)
    logging.info(f"T1K HLA index (IPD-IMGT/HLA {release}): {directory}")


def hla_index(params: HealthHlaParams) -> str:
    """``hla_index``, or the library's index (built when missing)."""
    if params.hla_index:
        index = expand_path(params.hla_index)
        if not Path(index).is_file():
            raise WGSExtractError(f"HLA index not found: {index}")
        return index
    directory = index_folder(params.ref)
    if not directory:
        raise WGSExtractError(
            "No reference library to keep the T1K HLA index in: set "
            "reference_library in config.toml, or pass --hla-index."
        )
    if not Path(directory, INDEX_FASTA).is_file():
        from wgsextract_cli.core.network_policy import require_download

        require_download("IPD-IMGT/HLA T1K allele index")
        _build_index(directory)
    return str(Path(directory, INDEX_FASTA))


def _index_release(index: str) -> str | None:
    release = Path(index).parent / RELEASE_FILE
    if not may_follow(release):
        return None
    try:
        with release.open(encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def extract_reads(aln: Alignment, work: str) -> tuple[str, str]:
    """Read pairs from the MHC, HLA-* decoys and chr6 ALTs as FASTQ."""
    if aln.build not in MHC:
        raise WGSExtractError(f"No MHC coordinates for {aln.build}.")
    start, end = MHC[aln.build]
    regions = [(aln.contig("6"), start, end)] + [
        (name, 0, length)
        for name, length in aln.lengths.items()
        if _EXTRA_CONTIG.match(name)
    ]
    bed = write_bed(str(Path(work, "mhc.bed")), regions)
    r1, r2 = str(Path(work, "r1.fq")), str(Path(work, "r2.fq"))
    logging.info(
        f"Extracting reads from the MHC and {len(regions) - 1} HLA/chr6 ALT contigs..."
    )
    run_pipeline(
        [
            [
                "samtools",
                "view",
                "-u",
                "-F",
                "0x900",
                "-M",
                "--fetch-pairs",  # mates mapped outside the regions, too
                "-L",
                bed,
                *aln.ref_opt,
                "-@",
                aln.threads,
                aln.path,
            ],
            [
                "samtools",
                "collate",
                "-u",
                "-O",
                "-@",
                aln.threads,
                "-",
                str(Path(work, "collate")),
            ],
            [
                "samtools",
                "fastq",
                "-n",
                "-1",
                r1,
                "-2",
                r2,
                "-0",
                os.devnull,
                "-s",
                os.devnull,
                "-",
            ],
        ],  # fmt: skip
        description="HLA read extraction",
    )
    return r1, r2


def _run_t1k_pipeline(
    r1: str,
    r2: str,
    index: str,
    work: str,
    threads: str,
    *,
    fastq_extractor: list[str],
    genotyper: list[str],
    analyzer: list[str],
    debug: bool = False,
) -> None:
    """Run T1K's ``hla-wgs`` pipeline via its C++ binaries directly (no Perl)."""
    prefix = str(Path(work, "t1k"))
    candidate = f"{prefix}_candidate"
    steps = [
        [
            *fastq_extractor,
            "-t",
            threads,
            "-f",
            index,
            "-o",
            candidate,
            "-s",
            "0.97",
            "-1",
            r1,
            "-2",
            r2,
        ],
        [
            *genotyper,
            "-s",
            "0.97",
            "-o",
            prefix,
            "-t",
            threads,
            "-f",
            index,
            "-1",
            f"{candidate}_1.fq",
            "-2",
            f"{candidate}_2.fq",
        ],
        [
            *analyzer,
            "-s",
            "0.97",
            "-o",
            prefix,
            "-t",
            threads,
            "-f",
            index,
            "-a",
            f"{prefix}_allele.tsv",
            "-1",
            f"{prefix}_aligned_1.fa",
            "-2",
            f"{prefix}_aligned_2.fa",
        ],
    ]
    for cmd in steps:
        try:
            run_command(cmd, capture_output=not debug)
        except subprocess.CalledProcessError as e:
            detail = (e.stderr or "").strip()[-500:]
            raise WGSExtractError(f"T1K failed (exit {e.returncode}). {detail}") from e


def run_hla(params: HealthHlaParams, *, debug: bool = False) -> None:
    aln = open_alignment(params, purpose="health hla")
    fastq_extractor = env_tool("fastq-extractor", "t1k")
    genotyper = env_tool("genotyper", "t1k")
    analyzer = env_tool("analyzer", "t1k")
    index = hla_index(params)

    outputs = {
        "t1k_genotype.tsv": "hla_genotypes",
        "t1k_allele.tsv": "hla_alleles",
        "t1k_allele.vcf": "hla_allele_vcf",
    }
    result = current_result()
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(aln.outdir), prefix=".wgse_hla_"
    ) as work:
        r1, r2 = extract_reads(aln, work)
        logging.info("Genotyping HLA genes with T1K...")
        _run_t1k_pipeline(
            r1,
            r2,
            index,
            work,
            aln.threads,
            fastq_extractor=fastq_extractor,
            genotyper=genotyper,
            analyzer=analyzer,
            debug=debug,
        )
        genotype = Path(work, "t1k_genotype.tsv")
        if not genotype.is_file():
            raise WGSExtractError("T1K finished without writing its genotype file.")
        try:
            calls = {call.gene: call for call in parse_t1k(str(genotype))}
        except (OSError, ValueError) as e:
            raise WGSExtractError(f"Invalid T1K genotype file: {e}") from e
        if not calls:
            raise WGSExtractError("The T1K genotype file has no genotype records.")
        for name, role in outputs.items():
            source = Path(work, name)
            if source.is_file():
                destination = Path(aln.outdir, f"{aln.stem}.{name}")
                move_file(source, destination)
                result.add_output(destination, role)
    release = _index_release(index)
    if release:
        result.add_metrics(ipd_imgt_hla_release=release)
    logging.info(f"HLA alleles{f' ({release})' if release else ''}:")
    for gene in REPORTED_GENES:
        # So the log and the outside call never disagree.
        diplotype = reported_diplotype(calls.get(gene))
        logging.info(f"  {gene:<9} {diplotype or 'no confident call'}")
        result.add_metrics(**{gene: diplotype})

    pharmcat = []
    for gene in PHARMCAT_GENES:
        diplotype = calls[gene].diplotype(two_field) if gene in calls else None
        if diplotype:
            pharmcat.append((gene, diplotype))
        else:
            warn(
                "no_call",
                f"No confident {gene} call; it's left out for PharmCAT.",
                gene=gene,
            )
    write_outside_calls(str(Path(aln.outdir, f"{aln.stem}.hla.pharmcat.tsv")), pharmcat)
    logging.info("T1K genotypes: %s", Path(aln.outdir, f"{aln.stem}.t1k_genotype.tsv"))


cmd_hla = cli_handler(HealthHlaParams, run_hla, debug="debug")
