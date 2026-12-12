"""A Y and mtDNA BAM on T2T CHM13 v2.0, as yFull asks for, from any BAM/CRAM.

An alignment already on T2T has its chrY and chrM reads extracted. Any other
has its Y (and Y-associated) and mitochondrial reads extracted, realigned to
the reference library's T2T CHM13 v2.0 with ``reads realign``, and the chrY and chrM
reads of that alignment kept. Reads from other build's Y that map elsewhere on
T2T (the X-transposed region, for one) are left out, as they would be from a
whole-genome T2T alignment."""

import logging
import os
import subprocess
from collections.abc import Callable
from os import fspath
from pathlib import Path

from wgsextract_cli.core import execution_context, read_scope
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.builds import build_from_chr1_length
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.ref_library.assets import (
    reference_genomes_dir,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.results import CommandResult, current_result
from wgsextract_cli.core.temp_directory import scratch_directory
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.y_contigs import select_contigs

from ._extract_helpers import BaseArgs, derive_output_path

# The catalog's T2T CHM13 v2.0 (install code T2Tv20), the build yFull reads.
T2T_CODE = "T2Tv20"
T2T_FASTA = "chm13v2.0_maskedY.fa.gz"
T2T_FALLBACK_FASTAS = ("chm13v2.0.fa.gz",)
SUFFIX = "_Y_MT_T2T.bam"


def find_t2t_reference(
    ref: PathInput | None,
    *,
    allowed: Callable[[Path], bool] | None = None,
) -> Path | None:
    """Installed T2T CHM13 v2.0 FASTA in the genomes folder of the reference
    library (``ref``'s, when it names a directory), or ``None`` when absent.
    Never returns another build."""
    may_read = allowed or read_scope.may_follow
    ref_path = Path(os.path.expanduser(fspath(ref))) if ref else None
    ref_dir = (
        ref_path
        if ref_path is not None and may_read(ref_path) and ref_path.is_dir()
        else None
    )
    libraries = [resolve_reference_library()]
    if ref_dir is not None:
        libraries.insert(0, str(ref_dir))
    folders = [Path(reference_genomes_dir(lib)) for lib in libraries]
    if ref_dir is not None:
        folders.insert(0, ref_dir)
    for folder in dict.fromkeys(folders):
        for name in (T2T_FASTA, *T2T_FALLBACK_FASTAS):
            candidate = folder / name
            if may_read(candidate) and candidate.is_file():
                return candidate
    return None


def t2t_reference(ref: PathInput | None) -> str:
    """The installed T2T CHM13 v2.0 FASTA: in the genomes folder of the
    reference library (--ref's, when it names one), else a UsageError."""
    fasta = find_t2t_reference(ref)
    if fasta is not None:
        return str(fasta)
    raise UsageError(
        f"--t2t realigns to T2T CHM13 v2.0 ({T2T_FASTA}), which is not installed. "
        f"Install it from Reference Data (wgsextract ref library --install "
        f"{T2T_CODE})."
    )


def _realigned(reads: str, target: str, work: Path, threads: int | None) -> str:
    """Realign ``reads`` to ``target`` in ``work``; the aligned BAM. Its
    intermediate outputs stay out of this command's result."""
    from wgsextract_cli.api._specs.reads import ReadsRealignParams

    from .realign import run_realign

    outdir = work / "realign"
    params = ReadsRealignParams(
        input=Path(reads),
        ref=Path(target),
        outdir=outdir,
        threads=threads,
        format="BAM",
    )
    with execution_context.bound(result=CommandResult(command="reads realign")):
        run_realign(params)
    aligned = sorted(outdir.glob("*_aligned.bam"))
    if not aligned:
        raise WGSExtractError("Realignment to T2T wrote no BAM.")
    return str(aligned[0])


def y_mt_t2t(
    base: BaseArgs,
    input_path: str,
    threads: int | None,
    *,
    ref: PathInput | None = None,
) -> None:
    """Write ``<input>_Y_MT_T2T.bam``: the input's chrY and chrM reads on T2T
    CHM13 v2.0, realigned there unless the input already is."""
    from .extract import _extract_regions, y_selection

    header = get_bam_header(input_path, base.cram_opt) or ""
    out_bam = derive_output_path(input_path, base.outdir, SUFFIX)
    build = build_from_chr1_length(sequence_lengths(header))
    if build == "t2t":
        logging.info(f"{Path(input_path).name} is already on T2T: extracting.")
        selection = y_selection(input_path, base, "primary", mt=True)
        contigs = selection.contigs
        _extract_regions(
            base,
            input_path,
            out_bam,
            contigs,
            contents=f"{' or '.join(contigs)} reads",
        )
        current_result().add_output(out_bam, "y_mt_t2t_bam")
        return

    target = t2t_reference(ref if ref is not None else base.ref)
    try:
        with scratch_directory(base.outdir, prefix=".yfull_") as folder:
            work = Path(folder)
            # Every Y-like contig the source has: T2T's Y covers them all.
            selection = y_selection(input_path, base, "associated", mt=True)
            reads = str(work / "Y_MT.bam")
            logging.info(
                f"Extracting {', '.join(selection.contigs)} reads to realign to T2T..."
            )
            _extract_regions(base, input_path, reads, selection.contigs, temporary=True)
            logging.info(f"Realigning the Y and MT reads to {Path(target).name}...")
            aligned = _realigned(reads, target, work, threads)
            kept = select_contigs(
                get_bam_header(aligned) or "", "primary", mt=True, source=aligned
            ).contigs
            _extract_regions(
                base._replace(cram_opt=[]),
                aligned,
                out_bam,
                kept,
                contents=f"{' or '.join(kept)} reads",
            )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Y+MT T2T extraction failed: {e}") from e
    current_result().set_reference(target, "t2t")
    current_result().add_output(out_bam, "y_mt_t2t_bam")


def y_mt_from_dfasta(
    input_path: str,
    outdir: str,
    *,
    ref: PathInput | None = None,
    t2t: bool = False,
) -> None:
    """Extract Y and mtDNA from a diploid FASTA (``.dfna.gz``) for yFull:
    writes ``<stem>_Y_MT[_T2T].vcf.gz`` (indexed) and, when mtDNA is present,
    ``<stem>_MT.fasta``."""
    from wgsextract_cli.core.dependency_checks import verify_dependencies
    from wgsextract_cli.core.raw._io import resolve_ref_for_dfna
    from wgsextract_cli.core.raw.dfasta_evidence import (
        extract_dfasta_consensus_fasta,
        extract_dfasta_region_vcf,
    )
    from wgsextract_cli.core.raw.reader import DiploidFastaReader
    from wgsextract_cli.core.variant_files import match_chromosome_name
    from wgsextract_cli.core.y_contigs import primary_y

    verify_dependencies(["bcftools", "samtools"])
    Path(outdir).mkdir(parents=True, exist_ok=True)
    with DiploidFastaReader(input_path) as reader:
        if reader.main_contigs:
            lengths = {
                name: entry.length for name, entry in reader.main_contigs.items()
            }
        else:
            lengths = {
                header.name: len(seq) for header, seq, _ins in reader.iter_contigs()
            }
        contigs = list(lengths)
        build = build_from_chr1_length(lengths)
    y_contig = primary_y(contigs)
    mt_contig = match_chromosome_name("MT", contigs)
    y_contigs = [y_contig] if y_contig else []
    mt_contigs = [mt_contig] if mt_contig else []
    selected = [*y_contigs, *mt_contigs]
    if not selected:
        raise WGSExtractError(
            f"{input_path} has no Y or mitochondrial contigs (chrY/Y, chrM/MT)."
        )
    ref_arg = Path(os.path.expanduser(fspath(ref))) if ref is not None else None
    ref_fasta = resolve_ref_for_dfna(ref_arg, input_path)
    if not ref_fasta or not Path(ref_fasta).is_file():
        raise UsageError(
            "Extracting Y and MT variants from a dFASTA requires its matching "
            "reference genome FASTA installed in Reference Data (or passed via --ref)."
        )
    suffix = "_Y_MT_T2T.vcf.gz" if (t2t and build == "t2t") else "_Y_MT.vcf.gz"
    out_vcf = derive_output_path(input_path, outdir, suffix)
    logging.info(
        f"Extracting {', '.join(selected)} variants from dFASTA into {out_vcf}..."
    )
    extract_dfasta_region_vcf(
        input_path, Path(ref_fasta), selected, out_vcf, haploid=True, verify_md5=True
    )
    current_result().add_output(out_vcf, "y_mt_vcf")
    if mt_contigs:
        out_mt = derive_output_path(input_path, outdir, "_MT.fasta")
        extract_dfasta_consensus_fasta(input_path, mt_contigs, out_mt)
        current_result().add_output(out_mt, "mt_fasta")
