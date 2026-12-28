"""``consensus hfasta``: single-contig guaranteed-haploid consensus FASTA (.cfa) for chrM and chrY."""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._runtime import checkpoint
from wgsextract_cli.api._specs.consensus import ConsensusHfastaParams
from wgsextract_cli.commands.consensus.apply import _reference_lengths
from wgsextract_cli.commands.consensus.cfasta import (
    _bgzip_text_writer,
    _infer_reference_code,
    _prepare_variant_input,
    _strip_raw_suffixes,
)
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.alignment.samtools_commands import alignment_index_candidates
from wgsextract_cli.core.artifact_facts import header_samples
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.command_messages.consensus import (
    LOG_MESSAGES as CONSENSUS_LOG,
)
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.input_kinds import input_kind
from wgsextract_cli.core.output_location import single_output_path
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.quick_sex import file_sex, screen_vcf_sex
from wgsextract_cli.core.raw._io import resolve_ref_for_cfa
from wgsextract_cli.core.raw.gvcf_to_hfasta import (
    GvcfToHfastaStats,
    canonical_haploid_target,
    cfasta_to_haploid_fasta,
    gvcf_to_haploid_fasta,
    resolve_haploid_target_contig,
    target_display_name,
)
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.ref_library.needs import missing_reference_error
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.resource_policy import (
    bcftools_thread_args,
    split_pipeline_threads,
)
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    get_resource_threads,
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_confidence_header import detect_caller
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    check_vcf_build,
    verify_paths_exist,
)
from wgsextract_cli.core.variant_sample import indexed_vcf_copy
from wgsextract_cli.core.vcf_input import is_gvcf
from wgsextract_cli.core.vcf_samples import (
    list_samples,
    sample_file_args,
    vcf_sample_index,
)
from wgsextract_cli.policy import y_dna_sex_gate_policy


def _warn_female_chry(
    input_path: str,
    kind: str,
    outdir: str,
    ref: str | None,
    *,
    multisample_selected: bool = False,
    display_label: str | None = None,
) -> None:
    """Warn cleanly when targeting chrY on a sample that appears female."""
    if kind == "alignment":
        from wgsextract_cli.commands._extract_common import _warn_if_female

        _warn_if_female(input_path, outdir, reference=ref)
        return

    try:
        if multisample_selected:
            evidence = screen_vcf_sex(input_path)
        else:
            evidence, _ = file_sex(
                Path(input_path),
                ref=Path(ref) if ref else None,
                record=False,
            )
    except (OSError, WGSExtractError):
        return
    if evidence.value == "Female":
        sex_gate = y_dna_sex_gate_policy()
        label = display_label or input_path
        warn(
            sex_gate.extract_female_warning_code,
            f"{label} appears female ({evidence.method}), so chrY calls "
            "are absent or mismapped: this output holds no Y-DNA.",
        )


def _protected_input_assets(
    input_path: str, ref: str | None, mask: str | None
) -> list[tuple[str, Path]]:
    """Collect input, mask, and reference FASTA/sidecar paths that outputs must never overwrite."""
    assets: list[tuple[str, Path]] = [("input", Path(input_path))]
    for suffix in (".fai", ".gzi", ".tbi"):
        assets.append((f"input {suffix} index", Path(f"{input_path}{suffix}")))
    for index_path in alignment_index_candidates(input_path):
        assets.append((f"input {index_path.suffix} index", index_path))
    if mask:
        assets.append(("mask BED", Path(mask)))
    if ref:
        ref_path = Path(ref)
        assets.append(("reference FASTA", ref_path))
        assets.append(("reference .fai index", Path(f"{ref_path}.fai")))
        assets.append(("reference .gzi index", Path(f"{ref_path}.gzi")))
        assets.append(("reference .dict", Path(f"{ref_path}.dict")))
        assets.append(("reference .dict", ref_path.with_suffix(".dict")))
        if ref_path.name.lower().endswith((".gz", ".bgz")):
            uncompressed = ref_path.with_suffix("")
            assets.append(("reference .dict", Path(f"{uncompressed}.dict")))
            assets.append(("reference .dict", uncompressed.with_suffix(".dict")))
    return assets


def _paths_collide(left: Path, right: Path) -> bool:
    """Return True if ``left`` and ``right`` refer to the same filesystem path."""
    try:
        if os.path.samefile(left, right):
            return True
    except OSError:
        pass
    try:
        return os.path.normcase(str(left.resolve())) == os.path.normcase(
            str(right.resolve())
        )
    except OSError:
        return os.path.normcase(str(absolute_path(left))) == os.path.normcase(
            str(absolute_path(right))
        )


def _reject_output_input_collisions(
    out_path: Path,
    *,
    compress: bool,
    protected: Sequence[tuple[str, Path]],
) -> None:
    """Refuse any output FASTA or sidecar index path colliding with an input or reference asset."""
    planned = [out_path, Path(f"{out_path}.fai")]
    if compress:
        planned.append(Path(f"{out_path}.gzi"))
    for dst in planned:
        for label, src in protected:
            if _paths_collide(dst, src):
                raise WGSExtractError(f"Output {dst} would overwrite {label} ({src}).")


def _hfasta_publication_outputs(
    staged_fasta: Path, out_path: Path, *, compress: bool
) -> dict[Path, Path]:
    """Return atomic publication map with sidecars first and primary FASTA last."""
    outputs: dict[Path, Path] = {
        Path(f"{staged_fasta}.fai"): Path(f"{out_path}.fai"),
    }
    if compress:
        outputs[Path(f"{staged_fasta}.gzi")] = Path(f"{out_path}.gzi")
    outputs[staged_fasta] = out_path
    return outputs


def _call_single_contig_haploid_gvcf(
    alignment_path: str,
    ref: str,
    contig: str,
    staging_dir: Path,
    threads: str,
    *,
    selected_sample: str | None = None,
) -> str:
    """Call a single-contig haploid gVCF (SNVs, indels, and ref blocks) via bcftools."""
    mp_t, call_t = split_pipeline_threads(threads, (1, 1))
    staged_gvcf = staging_dir / f"{contig}_haploid.g.vcf.gz"
    logging.info(
        CONSENSUS_LOG["consensus_hfasta_calling_gvcf"].format(
            contig=contig, input=alignment_path
        )
    )
    sample_args = (
        sample_file_args(staging_dir, selected_sample) if selected_sample else []
    )
    run_pipeline(
        [
            [
                "bcftools",
                "mpileup",
                "-Ou",
                *bcftools_thread_args(mp_t),
                *sample_args,
                "-a",
                "FORMAT/DP,FORMAT/AD",
                "-f",
                ref,
                "-r",
                contig,
                alignment_path,
            ],
            [
                "bcftools",
                "call",
                *bcftools_thread_args(call_t),
                *sample_args,
                "--ploidy",
                "1",
                "-m",
                "-g",
                "1",
                "-f",
                "GQ",
                "-Oz",
                "-o",
                str(staged_gvcf),
                "-",
            ],
        ],
        description=f"Haploid gVCF calling ({contig})",
    )
    run_command(["tabix", "-p", "vcf", str(staged_gvcf)], capture_output=True)
    return str(staged_gvcf)


def _alignment_sample_label(alignment_path: str, vcf_path: str) -> str:
    samples = list_samples(vcf_path)
    if samples and samples[0] != alignment_path:
        return samples[0]
    return "_".join(input_stem(alignment_path).split()) or "sample"


def run_hfasta(params: ConsensusHfastaParams) -> None:
    """Run ``consensus hfasta`` for chrM (mt) or chrY (y)."""
    canon_target = canonical_haploid_target(params.target)
    target_label = target_display_name(canon_target)

    input_path = os.fspath(params.input)
    verify_paths_exist({"--input": input_path})
    mask = os.fspath(params.mask) if params.mask else None
    if mask:
        verify_paths_exist({"--mask": mask})

    kind = input_kind(input_path)
    if kind not in ("alignment", "vcf", "cfasta"):
        raise UsageError(
            "consensus hfasta accepts a BAM/CRAM alignment, gVCF/VCF/BCF, or "
            f"cFASTA (.cfa) file; got {Path(input_path).name} ({kind})."
        )

    tools = (
        ["samtools", "bgzip"]
        if kind == "cfasta"
        else [
            "bcftools",
            "samtools",
            "bgzip",
            "tabix",
        ]
    )
    verify_dependencies(tools)
    log_dependency_info(tools)

    threads = get_resource_threads(params.threads)
    outdir = os.fspath(params.outdir or absolute_path(input_path).parent)

    ref: str | None = None
    input_header: str | None = None
    if kind == "cfasta":
        ref = resolve_ref_for_cfa(params.ref, input_path)
        if params.ref is not None and (not ref or not Path(ref).is_file()):
            raise missing_reference_error(
                "haploid consensus FASTA generation",
                input_path=input_path,
                ref=params.ref,
            )
    else:
        input_header = get_bam_header(input_path) if kind == "alignment" else None
        input_md5 = (
            calculate_bam_md5(input_path, header=input_header)
            if input_header is not None
            else None
        )
        ref = ReferenceLibrary(
            params.ref, input_md5, input_path=input_path, header=input_header
        ).fasta
        if not ref or not Path(ref).is_file():
            raise missing_reference_error(
                "haploid consensus FASTA generation",
                input_path=input_path,
                header=input_header,
                signature=input_md5,
                ref=params.ref,
            )
        verify_paths_exist({"--ref": ref})

    stem = _strip_raw_suffixes(input_path)
    compress = params.compress
    if params.output is not None:
        out_name = os.fspath(params.output).lower()
        if out_name.endswith((".gz", ".bgz")):
            compress = True
        elif out_name.endswith((".cfa", ".hfna", ".fa", ".fna", ".fasta")):
            compress = False
    default_name = (
        f"{stem}_{target_label}.cfa.gz" if compress else f"{stem}_{target_label}.cfa"
    )
    out_path = Path(single_output_path(input_path, params.output, outdir, default_name))
    _reject_output_input_collisions(
        out_path,
        compress=compress,
        protected=_protected_input_assets(input_path, ref, mask),
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if canon_target == "y" and kind != "vcf":
        _warn_female_chry(input_path, kind, outdir, ref)

    used_sample = ""
    ref_code: str | None = None
    uncalled = params.uncalled
    stats: GvcfToHfastaStats
    multisample_vcf = False

    try:
        with tempfile.TemporaryDirectory(
            dir=out_path.parent, prefix=".wgse_hfasta_", ignore_cleanup_errors=True
        ) as staging:
            staging_dir = Path(staging)
            staged_fasta = staging_dir / out_path.name

            if kind == "cfasta":
                ref_code = (
                    _infer_reference_code(ref, params.reference_code)
                    if ref
                    else params.reference_code
                )
                logging.info(
                    CONSENSUS_LOG["consensus_hfasta_writing"].format(
                        target=target_label, output=out_path
                    )
                )
                if compress:
                    with _bgzip_text_writer(staged_fasta, threads) as text_out:
                        stats = cfasta_to_haploid_fasta(
                            input_path,
                            text_out,
                            target=canon_target,
                            ref_path=ref,
                            sample_label=params.sample,
                            reference_code=ref_code,
                            het_policy=params.het_policy,
                            mask_bed=mask,
                        )
                else:
                    with staged_fasta.open(
                        "w", encoding="utf-8", newline="\n"
                    ) as text_out:
                        stats = cfasta_to_haploid_fasta(
                            input_path,
                            text_out,
                            target=canon_target,
                            ref_path=ref,
                            sample_label=params.sample,
                            reference_code=ref_code,
                            het_policy=params.het_policy,
                            mask_bed=mask,
                        )
                used_sample = params.sample or stem
            else:
                assert ref is not None
                lengths = _reference_lengths(ref)
                ref_contig = resolve_haploid_target_contig(canon_target, lengths)
                if ref_contig is None:
                    raise WGSExtractError(
                        f"Target contig {target_label} was not found in "
                        f"reference FASTA {Path(ref).name}."
                    )
                query_sample: str | None = None
                if kind == "alignment":
                    aln_samples = header_samples(input_header or "", "bam")
                    selected_aln_sample: str | None = None
                    if len(aln_samples) > 1:
                        selected_aln_sample = aln_samples[
                            vcf_sample_index(
                                aln_samples, params.sample, path=input_path
                            )
                        ]
                    aln_contigs = sequence_lengths(input_header or "")
                    aln_contig = (
                        resolve_haploid_target_contig(canon_target, aln_contigs)
                        or ref_contig
                    )
                    prepared_vcf = _call_single_contig_haploid_gvcf(
                        input_path,
                        ref,
                        aln_contig,
                        staging_dir,
                        threads,
                        selected_sample=selected_aln_sample,
                    )
                    called_samples = list_samples(prepared_vcf)
                    if len(called_samples) > 1:
                        selected_aln_sample = called_samples[
                            vcf_sample_index(
                                called_samples, params.sample, path=input_path
                            )
                        ]
                        work = staging_dir / "selected"
                        work.mkdir()
                        prepared_vcf = indexed_vcf_copy(
                            prepared_vcf, work, selected_aln_sample
                        )
                        query_sample = selected_aln_sample
                        used_sample = selected_aln_sample
                    else:
                        query_sample = called_samples[0] if called_samples else None
                        used_sample = (
                            selected_aln_sample
                            or params.sample
                            or _alignment_sample_label(input_path, prepared_vcf)
                        )
                    detected_caller = "bcftools"
                    if uncalled == "auto":
                        uncalled = "n"
                else:
                    prepared_vcf = _prepare_variant_input(
                        input_path, staging_dir, threads
                    )
                    samples = list_samples(prepared_vcf)
                    multisample_vcf = len(samples) > 1
                    used_sample = samples[
                        vcf_sample_index(samples, params.sample, path=input_path)
                    ]
                    if multisample_vcf:
                        work = staging_dir / "selected"
                        work.mkdir()
                        prepared_vcf = indexed_vcf_copy(prepared_vcf, work, used_sample)
                    query_sample = used_sample
                    if canon_target == "y":
                        label = (
                            f"{input_path} (sample {used_sample})"
                            if multisample_vcf
                            else input_path
                        )
                        _warn_female_chry(
                            prepared_vcf,
                            kind,
                            outdir,
                            ref,
                            multisample_selected=multisample_vcf,
                            display_label=label,
                        )
                    if uncalled == "auto":
                        uncalled = "n" if is_gvcf(prepared_vcf) else "ref"
                    check_vcf_build(prepared_vcf, lengths, "--ref")
                    vcf_header = run_command(
                        ["bcftools", "view", "-h", prepared_vcf], capture_output=True
                    ).stdout
                    detected_caller = detect_caller(vcf_header.splitlines())

                ref_code = _infer_reference_code(ref, params.reference_code)
                provenance_meta: dict[str, str] = {"uncalled": uncalled}
                if detected_caller and detected_caller != "unknown":
                    provenance_meta["caller"] = detected_caller
                if params.min_dp > 0:
                    provenance_meta["min_dp"] = str(params.min_dp)
                if params.min_gq > 0:
                    provenance_meta["min_gq"] = str(params.min_gq)
                if params.include_filtered:
                    provenance_meta["include_filtered"] = "true"

                logging.info(
                    CONSENSUS_LOG["consensus_hfasta_writing"].format(
                        target=target_label, output=out_path
                    )
                )
                if compress:
                    with _bgzip_text_writer(staged_fasta, threads) as text_out:
                        stats = gvcf_to_haploid_fasta(
                            prepared_vcf,
                            ref,
                            text_out,
                            target=canon_target,
                            sample=query_sample,
                            sample_label=used_sample,
                            reference_code=ref_code,
                            uncalled=uncalled,
                            include_filtered=params.include_filtered,
                            min_dp=params.min_dp,
                            min_gq=params.min_gq,
                            het_policy=params.het_policy,
                            mask_bed=mask,
                            metadata=provenance_meta,
                        )
                else:
                    with staged_fasta.open(
                        "w", encoding="utf-8", newline="\n"
                    ) as text_out:
                        stats = gvcf_to_haploid_fasta(
                            prepared_vcf,
                            ref,
                            text_out,
                            target=canon_target,
                            sample=query_sample,
                            sample_label=used_sample,
                            reference_code=ref_code,
                            uncalled=uncalled,
                            include_filtered=params.include_filtered,
                            min_dp=params.min_dp,
                            min_gq=params.min_gq,
                            het_policy=params.het_policy,
                            mask_bed=mask,
                            metadata=provenance_meta,
                        )

            run_command(["samtools", "faidx", str(staged_fasta)], capture_output=True)
            publish_output_set(
                _hfasta_publication_outputs(staged_fasta, out_path, compress=compress),
                checkpoint=checkpoint,
            )
    except UsageError:
        raise
    except (OSError, subprocess.SubprocessError, WGSExtractError) as exc:
        raise WGSExtractError(
            f"Haploid consensus FASTA generation failed: {exc}"
        ) from exc

    if canon_target == "y" and stats.called_bases == 0:
        warn(
            "chry_no_called_bases",
            f"No called bases were found on {stats.contig}; this is expected "
            "for female samples or inputs without chrY coverage.",
        )

    result = current_result()
    if ref:
        result.set_reference(ref)
    result.add_output(out_path, "haploid_consensus_fasta")
    if kind == "vcf":
        result.add_metrics(vcf_multisample=multisample_vcf)
    result.add_metrics(
        sample=used_sample,
        reference_code=ref_code,
        uncalled=uncalled,
        het_policy=params.het_policy,
        compressed=compress,
        **stats.to_metrics(),
    )
    called_pct = (
        (100.0 * stats.called_bases / stats.total_ref_bases)
        if stats.total_ref_bases > 0
        else 0.0
    )
    human_output(
        f"Haploid consensus FASTA ({stats.contig}) written: {out_path}\n"
        f"  Contigs: 1 reference ({stats.total_ref_bases:,} bp), "
        f"{stats.insertion_contigs:,} insertion\n"
        f"  Bases: {stats.called_bases:,} called ({called_pct:.2f}%) | "
        f"{stats.called_ref_bases:,} ref | "
        f"{stats.called_alt_snvs:,} alt SNV | "
        f"{stats.called_del_bases:,} del | "
        f"{stats.unread_bases:,} unread (N)\n"
    )


cmd_hfasta = cli_handler(ConsensusHfastaParams, run_hfasta)
