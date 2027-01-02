"""Pet Analysis command for aligning and calling variants in non-human species."""

import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from wgsextract_cli.api._specs.reads import ReadsAlignParams
from wgsextract_cli.commands._extract_helpers import cleanup_files
from wgsextract_cli.commands._messages.pet import LOG_MESSAGES
from wgsextract_cli.commands.alignment.destination import (
    AlignmentDestination,
    alignment_destination,
)
from wgsextract_cli.commands.reads.align import (
    BWA_BATCH_BASES,
    AlignJob,
    add_read_inputs,
    duplicate_marker,
    ensure_bwa_index,
    read_group,
    reads_stem,
    record_alignment,
    run_streamed_alignment,
    short_read_aligner,
    short_read_sort_memory,
)
from wgsextract_cli.core.alignment.memory import check_mapping_memory
from wgsextract_cli.core.alignment.read_counts import fastq_input_reads
from wgsextract_cli.core.alignment.samtools_commands import (
    regular_files_bytes,
    sort_memory,
)
from wgsextract_cli.core.atomic_output import atomic_output_mode
from wgsextract_cli.core.certification import CertificationLevel
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.genome_library import _legacy_pair_stem, pair_stem
from wgsextract_cli.core.messages import LOG_MESSAGES as SHARED_LOG_MESSAGES
from wgsextract_cli.core.output_checks import warn_if_no_variants
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.ref_library.assets import is_fasta_path, reference_genomes_dir
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.step_hygiene import remove_partials
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    get_resource_defaults,
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_files import verify_paths_exist
from wgsextract_cli.core.vcf_output import uppercase_vcf
from wgsextract_cli.core.warnings import warn_alignment_sort_space

_SPECIES_REFERENCES = {
    "dog": "GCF_011100685.1_UU_Cfam_GSD_1.0_genomic.fna.gz",
    "cat": "GCF_018350175.1_F.catus_Fca126_mat1.0_genomic.fna.gz",
}


@dataclass(kw_only=True)
class PetJob(AlignJob):
    """A pet alignment: an alignment of one species' reads, then calling."""

    r1: str = field()  # resets AlignJob.r1's None default
    species: str


def run_pet(
    params: ReadsAlignParams,
    *,
    explicit_read_pair: bool = False,
    saved_read_pair: bool = False,
) -> None:
    """The ``reads align --species dog|cat`` path (``api.reads.align``)."""
    current_result().certification = CertificationLevel.TESTED.value
    add_read_inputs(params.r1, params.r2)
    job = PetJob.of(params)
    job.explicit_read_pair = explicit_read_pair
    job.saved_read_pair = saved_read_pair
    for field_name in ("r1", "r2"):
        path = getattr(job, field_name)
        if path:
            setattr(job, field_name, str(Path(path).expanduser()))
    if not job.format:
        job.format = "BAM"
    run(job)


def run(job: PetJob) -> None:
    verify_paths_exist({"--r1": job.r1, **({"--r2": job.r2} if job.r2 else {})})
    if not job.ref:
        raise UsageError(SHARED_LOG_MESSAGES["ref_required"])
    if is_fasta_path(job.ref):
        ref_file = job.ref
        hint = ""
    else:
        ref_file = str(
            Path(reference_genomes_dir(job.ref), _SPECIES_REFERENCES[job.species])
        )
        hint = " Download it with `wgsextract ref get`."
    if not Path(ref_file).is_file():
        raise WGSExtractError(
            f"Reference genome for {job.species} not found at {ref_file}.{hint}"
        )
    outdir = job.outdir or str(absolute_path(job.r1).parent)
    stem = reads_stem(job.r1)
    if job.r2:
        stem = pair_stem(
            stem,
            job.r1,
            job.r2,
            explicit_read_pair=job.explicit_read_pair,
            saved_read_pair=job.saved_read_pair,
        )
    ext = ".cram" if job.format == "CRAM" else ".bam"
    out_bam = str(Path(outdir, f"{stem}_{job.species}{ext}"))
    Path(outdir).mkdir(parents=True, exist_ok=True)
    with alignment_destination(
        out_bam,
        {"fastq_r1": job.r1, "fastq_r2": job.r2, "reference": ref_file},
    ) as destination:
        destination.check()
        _run(job, destination, ref_file)


def _run(job: PetJob, destination: AlignmentDestination, ref_file: str) -> None:
    verify_dependencies(["bwa", "samtools", "bcftools"])
    log_dependency_info(["bwa", "samtools", "bcftools"])

    paths_to_check = {"--r1": job.r1}
    if job.r2:
        paths_to_check["--r2"] = job.r2
    verify_paths_exist(paths_to_check)

    threads, memory = get_resource_defaults(job.threads, job.memory)
    memory = sort_memory(
        threads, memory, input_bytes=regular_files_bytes(paths_to_check.values())
    )

    logging.debug(f"Resolved reference: {ref_file}")
    # bwa-mem2 when the reference has its index (`ref index --aligner bwa-mem2`).
    # Upstream bwa-mem2 only (native_aligners stays off): pet runs the upstream
    # binary, which loads the .0123 file, never an Apple Silicon build.
    samblaster = duplicate_marker(paired=bool(job.r2)) == "samblaster"
    reads = fastq_input_reads(job.r1, job.r2)
    aligner = short_read_aligner(
        "auto",
        ref_file,
        threads=threads,
        memory=memory,
        samblaster=samblaster,
        reads=reads,
    )
    memory = short_read_sort_memory(aligner, memory)
    check_mapping_memory(
        ref_file,
        aligner,
        threads=threads,
        memory=memory,
        samblaster=samblaster,
        reads=reads,
    )
    if aligner == "bwa":
        ensure_bwa_index(ref_file)

    outdir = str(destination.output.parent)
    warn_alignment_sort_space(outdir, reads)
    logging.debug(f"Output directory: {outdir}")
    stem = reads_stem(job.r1)
    header_stem = _legacy_pair_stem(stem) if job.r2 else stem
    out_bam = str(destination.output)
    out_vcf = str(destination.output.with_suffix(".vcf.gz"))

    logging.info(LOG_MESSAGES["pet_aligning"].format(species=job.species))
    align_cmd = [
        aligner, "mem", "-K", BWA_BATCH_BASES, "-t", threads,
        "-R", read_group(header_stem),
    ]  # fmt: skip
    align_cmd += [ref_file, job.r1]
    try:
        destination.warn_replacement()
        remove_partials(out_bam)
        with atomic_output_mode(True):
            run_streamed_alignment(
                align_cmd + ([job.r2] if job.r2 else []),
                out_bam,
                threads=threads,
                memory=memory,
                fmt=job.format,
                ref=ref_file,
                duplicates=duplicate_marker(paired=bool(job.r2)),
                input_bytes=regular_files_bytes(paths_to_check.values()),
                before_replace=destination.before_replace,
                finalize=destination.finalize,
            )
        if not destination.ownership_verified:
            destination.warn_unverified_publication()
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Alignment error: {e}") from e
    record_alignment(out_bam, aligner, ref_file)

    logging.info(LOG_MESSAGES["pet_calling"])
    try:
        with cleanup_files(on_failure=[out_vcf, out_vcf + ".csi"]):
            run_pipeline(
                [
                    ["bcftools", "mpileup", "--threads", threads, "-Ou", "-f", ref_file]
                    + [out_bam],
                    *uppercase_vcf(
                        ["bcftools", "call", "--threads", threads, "-mv"],
                        out_vcf,
                        threads=threads,
                    ),
                ],
                description="Variant calling",
            )
            logging.info("Indexing VCF...")
            run_command(["bcftools", "index", "-f", out_vcf])
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Variant calling error: {e}") from e
    count = warn_if_no_variants(out_vcf, ref_file)
    current_result().add_output(out_vcf, "variants", metrics={"variants": count})
    current_result().add_metrics(species=job.species, variants=count)

    logging.info(LOG_MESSAGES["pet_complete"])
    logging.info(LOG_MESSAGES["pet_results"].format(bam=out_bam, vcf=out_vcf))
