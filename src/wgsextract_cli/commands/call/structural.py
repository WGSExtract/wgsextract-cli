import dataclasses
import gzip
import io
import logging
import subprocess
import tempfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.call_variants import CallCnvParams, CallSvParams
from wgsextract_cli.commands.call.setup import (
    plain_reference,
    record_variants,
    setup_caller,
)
from wgsextract_cli.core.alignment.cram_staging import stage_bam
from wgsextract_cli.core.alignment.metadata import get_bam_header, read_group_samples
from wgsextract_cli.core.alignment.samtools_commands import (
    SAMTOOLS_SORT_DEFAULT_MEMORY,
    regular_files_bytes,
    samtools_sort_options,
)
from wgsextract_cli.core.alignment.sequencing import (
    input_platform,
    pacbio_platform,
    refuse_mixed_platforms,
)
from wgsextract_cli.core.artifact_checks import require_consumable
from wgsextract_cli.core.command_messages.vcf import LOG_MESSAGES
from wgsextract_cli.core.dependencies import PIXI_TOOL_ENVS, get_tool_path
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.output_checks import vcf_record_count, warn_if_no_variants
from wgsextract_cli.core.pixi_tools import (
    is_pixi_tool_command,
    pixi_env_prefix,
    pixi_install_command,
)
from wgsextract_cli.core.ref_library.resolver import (
    ReferenceLibrary,
    header_contig_lengths,
)
from wgsextract_cli.core.region_selection import (
    Intervals,
    alignment_intervals,
    comma_region_items,
    is_bed_selection,
    normalized_region,
    write_bed_intervals,
)
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
    popen,
    run_command,
)
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    verify_paths_exist,
)
from wgsextract_cli.core.vcf_output import publish_called_vcf


def _cram_args(input_path: str, ref: str) -> list[str]:
    return ["-T", ref] if input_path.lower().endswith(".cram") else []


@contextmanager
def _region_input_bam(
    input_file: str, region: Intervals | None, outdir: str, ref: str, failure_label: str
) -> Iterator[str]:
    """Yield input_file, or a temporary indexed BAM of region removed on exit."""
    if region is None:
        yield input_file
        return

    with tempfile.TemporaryDirectory(
        dir=scratch_parent(outdir), prefix=".wgse_region_"
    ) as tmp:
        temp_bam = str(Path(tmp, "region.bam"))
        logging.info("Extracting selected regions to temporary BAM...")
        try:
            _extract_region_bam_with_reference_header(input_file, region, ref, temp_bam)
            run_command(["samtools", "index", temp_bam], capture_output=True)
        except UsageError:
            raise
        except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
            raise WGSExtractError(
                f"{failure_label} region extraction failed: {e}"
            ) from e
        yield temp_bam


def _reference_contigs(ref: str) -> list[tuple[str, int]]:
    fai_path = ref + ".fai"
    if not Path(fai_path).is_file():
        from wgsextract_cli.core.fasta_index import build_fasta_indexes

        build_fasta_indexes(ref)

    contigs = []
    with open(fai_path, encoding="utf-8") as fai:
        for line in fai:
            fields = line.rstrip("\n").split("\t")
            if len(fields) >= 2:
                contigs.append((fields[0], int(fields[1])))
    if not contigs:
        raise WGSExtractError(f"Reference index has no contigs: {fai_path}")
    return contigs


def _validated_intervals(
    region: str, reference: dict[str, int], alignment: dict[str, int]
) -> Intervals:
    try:
        return alignment_intervals(region, reference, alignment)
    except (EOFError, ValueError, OSError, zlib.error) as error:
        raise UsageError(f"Invalid region (--region): {error}") from error


def _calling_intervals(input_file: str, ref: str, region: str) -> Intervals:
    return _validated_intervals(
        region,
        dict(_reference_contigs(ref)),
        header_contig_lengths(get_bam_header(input_file, ref)),
    )


def validate_pbsv_region(region: str | None) -> None:
    if region is None:
        return
    if region.lower().endswith((".bedpe", ".bedpe.gz")):
        raise UsageError("BEDPE is not supported; use a single text region with pbsv.")
    try:
        if (
            not is_bed_selection(region)
            and len(comma_region_items(region, strict=True)) == 1
        ):
            return
    except ValueError as error:
        raise UsageError(f"Invalid region (--region): {error}") from error
    raise UsageError(
        "pbsv supports one region only; use --caller sniffles for lists or BED."
    )


def mixed_call_region(input_file: str, ref: str | None, region: str) -> str:
    """Validate a structural selection before small-variant output is written."""
    if is_bed_selection(region):
        raise UsageError(
            "SNP/indel calling does not accept a BED --region; use text regions."
        )
    header = get_bam_header(input_file)
    resolved = ReferenceLibrary(
        ref,
        calculate_bam_md5(input_file, header=header),
        input_path=input_file,
        header=header,
    ).fasta
    if not resolved or not Path(resolved).is_file():
        from wgsextract_cli.core.ref_library.needs import missing_reference_error

        raise missing_reference_error(
            "variant calling",
            input_path=input_file,
            header=header,
            ref=ref,
        )
    intervals = _calling_intervals(input_file, resolved, region)
    # bcftools treats every comma as a region separator, including digit grouping.
    return ",".join(
        f"{chrom}:{start + 1}-{end}"
        for chrom, ranges in intervals.items()
        for start, end in ranges
    )


def _write_reference_header(
    sink: IO[str], non_sq_header_lines: list[str], reference_sq_lines: list[str]
) -> None:
    hd_lines = [line for line in non_sq_header_lines if line.startswith("@HD")]
    other_header_lines = [
        line for line in non_sq_header_lines if not line.startswith("@HD")
    ]
    for line in hd_lines:
        sink.write(line)
    for line in reference_sq_lines:
        sink.write(line)
    for line in other_header_lines:
        sink.write(line)


def _stderr_tail(stream: IO[bytes], max_lines: int = 20) -> str:
    stream.seek(0)
    lines = stream.read().decode(errors="replace").strip().splitlines()
    return "\n".join(lines[-max_lines:])


def _extract_region_bam_with_reference_header(
    input_file: str, intervals: Intervals, ref: str, temp_bam: str
) -> None:
    """
    Write region of input_file as BAM whose @SQ lines are exactly the reference's contigs.

    Delly rejects BAMs listing contigs the reference lacks (e.g. an hs38DH CRAM
    called against hg38). Records are passed as SAM text so contigs are remapped
    by name; Python only writes the header and never touches the records.
    """
    cram_args = _cram_args(input_file, ref)
    header = run_command(
        ["samtools", "view", "-H", "--no-PG", *cram_args, input_file],
        capture_output=True,
    ).stdout
    reference = dict(_reference_contigs(ref))
    alignment = header_contig_lengths(header)
    bed = Path(temp_bam).with_suffix(".bed")
    write_bed_intervals(bed, intervals)
    # The iterator emits reads in input-header order. Rewriting @SQ can change it.
    needs_sort = [c for c in reference if c in intervals] != [
        c for c in alignment if c in intervals
    ]
    extracted = str(bed.with_suffix(".unsorted.bam")) if needs_sort else temp_bam
    non_sq = [
        line + "\n"
        for line in header.splitlines()
        if line and not line.startswith("@SQ")
    ]
    new_header = io.StringIO()
    _write_reference_header(
        new_header, non_sq, [f"@SQ\tSN:{c}\tLN:{n}\n" for c, n in reference.items()]
    )

    with (
        tempfile.TemporaryFile(dir=bed.parent) as source_err,
        tempfile.TemporaryFile(dir=bed.parent) as sink_err,
    ):
        sink = popen(
            ["samtools", "view", "-b", "-o", extracted, "-"],
            stdin=subprocess.PIPE,
            stderr=sink_err,
        )
        source = None
        assert sink.stdin is not None
        try:
            try:
                sink.stdin.write(new_header.getvalue().encode())
                sink.stdin.flush()
                # Records only (no -h): they follow our header in the same pipe.
                source = popen(
                    [
                        "samtools",
                        "view",
                        "-M",
                        "-L",
                        str(bed),
                        *cram_args,
                        "--",
                        input_file,
                    ],
                    stdout=sink.stdin,
                    stderr=source_err,
                )
            finally:
                sink.stdin.close()
            assert source is not None
            source_rc = source.wait()
            sink_rc = sink.wait()
        finally:
            for proc in (source, sink):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait()

        if source_rc != 0:
            raise WGSExtractError(
                f"samtools view failed (exit {source_rc}): {_stderr_tail(source_err)}"
            )
        if diagnostics := _stderr_tail(source_err):
            logging.warning("samtools view: %s", diagnostics)
        if sink_rc != 0:
            raise WGSExtractError(
                f"samtools BAM write failed (exit {sink_rc}): {_stderr_tail(sink_err)}"
            )
    if needs_sort:
        sort_opts = samtools_sort_options(
            "1",
            SAMTOOLS_SORT_DEFAULT_MEMORY,
            input_bytes=regular_files_bytes([extracted]),
        )
        run_command(
            [
                "samtools",
                "sort",
                *sort_opts,
                "-T",
                str(bed.with_suffix(".sort")),
                "-o",
                temp_bam,
                extracted,
            ],
            capture_output=True,
        )


_DELLY_RDCN_INT_HEADER = "##FORMAT=<ID=RDCN,Number=1,Type=Integer,"
_DELLY_RDCN_FLOAT_HEADER = "##FORMAT=<ID=RDCN,Number=1,Type=Float,"


def _write_indexed_vcf_from_bcf(out_bcf: str, out_vcf: str) -> None:
    # Delly 2 can declare FORMAT/RDCN as Type=Integer while writing float values;
    # repair the header in-place on the BCF before converting to VCF so downstream
    # bcftools concat/merge never aborts on decimal RDCN values.
    header = run_command(
        ["bcftools", "view", "-h", "--no-version", out_bcf], capture_output=True
    ).stdout
    if _DELLY_RDCN_INT_HEADER in header:
        with tempfile.TemporaryDirectory(prefix="wgse_delly_hdr_") as tmp:
            hdr_file = Path(tmp, "fixed.hdr")
            hdr_file.write_text(
                header.replace(_DELLY_RDCN_INT_HEADER, _DELLY_RDCN_FLOAT_HEADER),
                encoding="utf-8",
                newline="\n",
            )
            fixed_bcf = str(Path(tmp, "fixed.bcf"))
            run_command(
                ["bcftools", "reheader", "-h", str(hdr_file), "-o", fixed_bcf, out_bcf]
            )
            publish_called_vcf(
                out_vcf, stages=(["bcftools", "view", "-Ov", fixed_bcf],)
            )
    else:
        publish_called_vcf(out_vcf, stages=(["bcftools", "view", "-Ov", out_bcf],))
    for path in (out_bcf, out_bcf + ".csi"):
        if Path(path).exists():
            Path(path).unlink()


def _record_calls(out_vcf: str, role: str, ref: str, region: str | None) -> None:
    # A small region can have none; a whole genome can't.
    count = vcf_record_count(out_vcf) if region else warn_if_no_variants(out_vcf, ref)
    record_variants(out_vcf, role, count)


@contextmanager
def _delly_safe_paths(
    ref: str, input_file: str, bcf_name: str
) -> Iterator[tuple[str, str, str]]:
    """Stage space-free paths for Delly (Boost program_options rejects spaces in path options).

    Writes ``bcf_name`` inside a space-free temporary directory and symlinks ``ref``
    or ``input_file`` (plus their companion indexes) if either path contains whitespace.
    """
    with tempfile.TemporaryDirectory(prefix="wgse_delly_") as tmp:
        tmp_dir = Path(tmp)
        safe_bcf = str(tmp_dir / bcf_name)

        def _link_if_whitespace(src_str: str, companions: list[str]) -> str:
            if not any(ch.isspace() for ch in src_str):
                return src_str
            src = Path(src_str).absolute()
            safe_name = src.name.replace(" ", "_")
            dst = tmp_dir / safe_name
            dst.symlink_to(src)
            for comp_str in companions:
                comp = Path(comp_str).absolute()
                if comp.is_file():
                    suffix = (
                        comp.name[len(src.name) :]
                        if comp.name.startswith(src.name)
                        else comp.suffix
                    )
                    comp_dst = tmp_dir / (
                        f"{safe_name}{suffix}"
                        if comp.name.startswith(src.name)
                        else f"{dst.stem}{suffix}"
                    )
                    if not comp_dst.exists():
                        comp_dst.symlink_to(comp)
            return str(dst)

        safe_ref = _link_if_whitespace(ref, [f"{ref}.fai", f"{ref}.gzi"])
        stem = str(Path(input_file).with_suffix(""))
        safe_input = _link_if_whitespace(
            input_file,
            [
                f"{input_file}.bai",
                f"{stem}.bai",
                f"{input_file}.csi",
                f"{input_file}.crai",
                f"{stem}.crai",
            ],
        )
        yield safe_ref, safe_input, safe_bcf


DEFAULT_CNVPYTOR_BIN_SIZE = 10_000
_CNVPYTOR_OFFLINE_SHIM = (
    "import os, sys, cnvpytor.genome as g, cnvpytor.__main__ as m; "
    "g.Genome.check_resources = classmethod(lambda cls: True); "
    "[spec.pop(k, None) for spec in g.Genome.reference_genomes.values() "
    "for k in ('gc_file', 'mask_file') "
    "if k in spec and not os.path.exists(str(spec[k]))]; "
    "sys.argv = ['cnvpytor', *sys.argv[1:]]; "
    "m.main()"
)
_SAFE_INTERNAL_SAMPLE = "sample"


def _sample_id_for_alignment(input_file: str, ref: str) -> str:
    """Single read-group SM from the alignment header, else input stem."""
    from wgsextract_cli.commands.vcf._naming import vcf_source_base

    header = get_bam_header(input_file, ref)
    samples = set(read_group_samples(header))
    if len(samples) == 1:
        return samples.pop()
    return vcf_source_base(input_file)


def _cnvpytor_command(args: list[str]) -> list[str]:
    """Build a cnvpytor command, bypassing its startup resource check and
    missing built-in GC/mask files when running from its Pixi environment so
    offline ``-gc <fasta>`` runs work on recognized human builds too."""
    tool_cmd = get_tool_path("cnvpytor")
    if tool_cmd and is_pixi_tool_command(tool_cmd):
        import shlex

        parts = shlex.split(tool_cmd)
        if parts and parts[-1] == "cnvpytor":
            return [*parts[:-1], "python", "-c", _CNVPYTOR_OFFLINE_SHIM, *args]
    if tool_cmd:
        env_prefix = pixi_env_prefix("cnvpytor")
        tool_path = Path(tool_cmd)
        sibling_python = tool_path.parent / "python"
        if (
            env_prefix is not None
            and sibling_python.is_file()
            and tool_path.resolve().is_relative_to(env_prefix.resolve())
        ):
            return [str(sibling_python), "-c", _CNVPYTOR_OFFLINE_SHIM, *args]
    return ["cnvpytor", *args]


def _validate_cnvpytor_bin_size(bin_size: int | None) -> int:
    resolved = DEFAULT_CNVPYTOR_BIN_SIZE if bin_size is None else bin_size
    if resolved <= 0 or resolved % 100 != 0:
        raise UsageError(
            f"--bin-size must be a positive multiple of 100 for CNVpytor (got {resolved})."
        )
    return resolved


def _prepare_aux_snv_vcf(
    vcf_path: str,
    input_file: str,
    ref: str,
    work: str,
    *,
    single_sample_copy: bool,
) -> tuple[str, str]:
    """Validate an auxiliary SNV VCF against ``input_file`` and ``ref``,
    resolve the matching sample, and optionally write a single-sample indexed
    working copy for callers that reject cohort VCFs."""
    verify_paths_exist({"--vcf-input": vcf_path})
    listed = run_command(["bcftools", "query", "-l", vcf_path], capture_output=True)
    vcf_samples = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
    if not vcf_samples:
        raise UsageError(f"Auxiliary SNV VCF has no sample columns: {vcf_path}")
    aln_samples = set(read_group_samples(get_bam_header(input_file, ref)))
    if len(vcf_samples) == 1:
        selected = vcf_samples[0]
    else:
        aln_sample = next(iter(aln_samples)) if len(aln_samples) == 1 else None
        if aln_sample is not None and aln_sample in vcf_samples:
            selected = aln_sample
        else:
            raise UsageError(
                f"Auxiliary SNV VCF {vcf_path} has {len(vcf_samples)} samples "
                "and does not unambiguously match the alignment read-group "
                "sample; subset it to one sample first."
            )
    require_consumable(
        [("input", input_file), ("vcf_input", vcf_path)],
        reference=ref,
        same_sample=True,
        selected_samples={vcf_path: selected},
    )
    if single_sample_copy and len(vcf_samples) > 1:
        subset = str(Path(work, "aux_snv.vcf.gz"))
        run_command(["bcftools", "view", "-s", selected, "-Oz", "-o", subset, vcf_path])
        run_command(["tabix", "-f", "-p", "vcf", subset])
        return subset, selected
    return vcf_path, selected


def _normalize_cnv_vcf(
    source: Path,
    dest: Path,
    *,
    sample_id: str,
    contigs: list[tuple[str, int]],
    intervals: Intervals | None,
    work: Path,
) -> Path:
    """Decompress if gzipped, drop blank lines, ensure contig headers and a
    single ``sample_id`` sample column, and optionally filter to ``intervals``."""
    opener = gzip.open if source.suffix.lower() == ".gz" else open
    clean_sample = sample_id.replace("\t", "_").replace("\n", "_").replace("\r", "_")
    has_contigs = False
    has_format_gt = False
    raw_lines: list[str] = []
    with opener(source, "rt", encoding="utf-8") as reader:
        for line in reader:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("##contig="):
                has_contigs = True
            elif stripped.startswith("##FORMAT=<ID=GT,"):
                has_format_gt = True
            raw_lines.append(stripped)

    plain = work / "normalized.vcf"
    with plain.open("w", encoding="utf-8", newline="\n") as writer:
        for line in raw_lines:
            if line.startswith("#CHROM"):
                if not has_format_gt:
                    writer.write(
                        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
                    )
                if not has_contigs:
                    for name, length in contigs:
                        writer.write(f"##contig=<ID={name},length={length}>\n")
                cols = line.split("\t")
                if len(cols) <= 8:
                    cols = [*cols[:8], "FORMAT", clean_sample]
                elif len(cols) == 9:
                    cols.append(clean_sample)
                else:
                    cols[9] = clean_sample
                writer.write("\t".join(cols) + "\n")
            else:
                writer.write(line + "\n")

    if intervals is None:
        if plain != dest:
            plain.replace(dest)
        return dest

    bed = work / "filter.bed"
    write_bed_intervals(bed, intervals)
    bgz = work / "normalized.vcf.gz"
    with bgz.open("wb") as bgz_out:
        run_command(["bgzip", "-c", str(plain)], stdout=bgz_out)
    run_command(["tabix", "-f", "-p", "vcf", str(bgz)])
    run_command(["bcftools", "view", "-R", str(bed), "-Ov", "-o", str(dest), str(bgz)])
    return dest


def _cnv_caller(params: CallCnvParams) -> tuple[str, str]:
    """(caller, why): explicit flags win, then the detected platform
    (Spectre for ONT or PacBio), else Delly."""
    caller = params.caller
    pacbio, ont, long_read = params.pacbio, params.ont, params.long_read
    if pacbio and ont:
        raise UsageError("--pacbio and --ont cannot be combined.")
    if (pacbio or ont or long_read) and caller in ("delly", "cnvpytor"):
        flag = "--pacbio" if pacbio else "--ont" if ont else "--long-read"
        raise UsageError(
            f"{flag} selects the long-read CNV caller (spectre) and cannot "
            f"be combined with --caller {caller}."
        )
    detected = None
    if not (ont or pacbio or long_read) and (
        caller in ("delly", "cnvpytor") or not caller
    ):
        detected = _detected_platform(
            params, None if caller else "--caller (or --ont/--pacbio/--long-read)"
        )
    if caller:
        if caller in ("delly", "cnvpytor") and detected in ("ont", "pacbio", "clr"):
            name = "ONT" if detected == "ont" else "PacBio"
            label = "Delly" if caller == "delly" else "CNVpytor"
            warn(
                "short_read_cnv_caller",
                f"{label} is a short-read CNV caller and is not validated for "
                f"{name} reads; drop --caller {caller} for the long-read default.",
                platform=name,
            )
        return caller, "--caller"
    if ont or pacbio or long_read:
        flag = "--ont" if ont else "--pacbio" if pacbio else "--long-read"
        return "spectre", flag
    if detected in ("ont", "pacbio", "clr"):
        kind = (
            "ONT"
            if detected == "ont"
            else "PacBio HiFi"
            if detected == "pacbio"
            else "PacBio CLR"
        )
        logging.info(f"Detected {kind} reads: calling CNVs with Spectre.")
        return "spectre", f"detected {kind} reads"
    return "delly", "short-read default"


def _select_cnv_caller(params: CallCnvParams) -> CallCnvParams:
    """``params`` with the caller chosen, recording caller and reason on the
    result manifest."""
    caller, reason = _cnv_caller(params)
    current_result().add_metrics(caller=caller, caller_reason=reason)
    return dataclasses.replace(params, caller=caller)


def run_cnv_cnvpytor(params: CallCnvParams) -> None:
    """``call cnv --caller cnvpytor`` into ``cnv.cnvpytor.vcf.gz``."""
    bin_size = _validate_cnvpytor_bin_size(params.bin_size)
    verify_dependencies(["cnvpytor", "bcftools", "bgzip", "tabix", "samtools"])
    log_dependency_info(["cnvpytor", "bcftools", "bgzip", "tabix", "samtools"])
    setup = setup_caller(
        params, allow_reference_subset=True, resolve_regions=_calling_intervals
    )
    threads, outdir, ref = setup.threads, setup.outdir, setup.ref

    from wgsextract_cli.commands.vcf._naming import vcf_output_name

    input_file = str(Path(params.input).resolve())
    ref_abs = str(Path(ref).resolve())
    out_vcf = str(Path(outdir, vcf_output_name(params.input, "cnv", caller="cnvpytor")))
    logging.info(
        LOG_MESSAGES["vcf_calling_cnv"].format(caller="cnvpytor", output=out_vcf)
    )
    sample_id = _sample_id_for_alignment(input_file, ref_abs)
    contigs = _reference_contigs(ref_abs)

    with tempfile.TemporaryDirectory(
        dir=scratch_parent(outdir), prefix=".wgse_cnvpytor_"
    ) as work:
        work_path = Path(work)
        pytor_name = f"{_SAFE_INTERNAL_SAMPLE}.pytor"
        raw_vcf_name = "cnvpytor.vcf"
        raw_vcf = work_path / raw_vcf_name
        aux_vcf: str | None = None
        aux_sample: str | None = None
        if params.vcf_input is not None:
            aux_vcf, aux_sample = _prepare_aux_snv_vcf(
                str(Path(params.vcf_input).resolve()),
                input_file,
                ref_abs,
                work,
                single_sample_copy=False,
            )

        base = ["-root", pytor_name, "-j", str(threads)]
        chrom_args = (
            ["-chrom", *setup.intervals.keys()] if setup.intervals is not None else []
        )
        rd_args = [*base, *chrom_args, "-rd", input_file]
        if input_file.lower().endswith(".cram"):
            rd_args.extend(["-T", ref_abs])
        steps: list[list[str]] = [
            rd_args,
            [*base, *chrom_args, "-gc", ref_abs],
            [*base, *chrom_args, "-his", str(bin_size)],
            [*base, *chrom_args, "-partition", str(bin_size)],
        ]
        if aux_vcf is not None:
            vcf_step = [*base, *chrom_args, "-vcf", aux_vcf]
            if aux_sample is not None:
                vcf_step.extend(["-sample", aux_sample])
            steps.extend(
                [
                    vcf_step,
                    [*base, *chrom_args, "-baf", str(bin_size)],
                    [*base, *chrom_args, "-call", "combined", str(bin_size)],
                ]
            )
        else:
            steps.append([*base, *chrom_args, "-call", str(bin_size)])
        try:
            for step_args in steps:
                run_command(_cnvpytor_command(step_args), cwd=work)
            view_script = work_path / "export.txt"
            lines = []
            if aux_vcf is not None:
                lines.append("set callers combined_mosaic")
            lines.extend(
                [
                    f"set print_filename {raw_vcf_name}",
                    "print calls",
                    "quit",
                ]
            )
            with view_script.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(lines) + "\n")
            with view_script.open("r", encoding="utf-8") as stdin_file:
                run_command(
                    _cnvpytor_command([*base, "-view", str(bin_size)]),
                    stdin=stdin_file,
                    cwd=work,
                )
        except subprocess.CalledProcessError as e:
            raise WGSExtractError(
                f"CNVpytor CNV calling failed with exit code {e.returncode}"
            ) from e
        if not raw_vcf.is_file():
            raise WGSExtractError(
                f"CNVpytor did not write the expected VCF output: {raw_vcf}"
            )
        final_plain = _normalize_cnv_vcf(
            raw_vcf,
            work_path / "final.vcf",
            sample_id=sample_id,
            contigs=contigs,
            intervals=setup.intervals,
            work=work_path,
        )
        publish_called_vcf(out_vcf, source=str(final_plain))
    _record_calls(out_vcf, "copy_number_variants", ref, params.region)


def _spectre_vcf_path(spectre_out: Path, sample_id: str) -> Path:
    preferred = spectre_out / f"{sample_id}_cnv.vcf.gz"
    if preferred.is_file():
        return preferred
    for pattern in ("*.vcf.gz", "*.vcf"):
        matches = sorted(spectre_out.glob(pattern))
        if matches:
            return matches[0]
    raise WGSExtractError(
        f"Spectre did not write a VCF in {spectre_out} for sample {sample_id}."
    )


def run_cnv_spectre(params: CallCnvParams) -> None:
    """``call cnv --caller spectre`` into ``cnv.spectre.vcf.gz``."""
    verify_dependencies(
        ["spectre", "mosdepth", "bcftools", "bgzip", "tabix", "samtools"]
    )
    log_dependency_info(
        ["spectre", "mosdepth", "bcftools", "bgzip", "tabix", "samtools"]
    )
    setup = setup_caller(
        params, allow_reference_subset=True, resolve_regions=_calling_intervals
    )
    threads, outdir, ref = setup.threads, setup.outdir, setup.ref

    from wgsextract_cli.commands.vcf._naming import vcf_output_name

    input_file = str(Path(params.input).resolve())
    ref_abs = str(Path(ref).resolve())
    out_vcf = str(Path(outdir, vcf_output_name(params.input, "cnv", caller="spectre")))
    logging.info(
        LOG_MESSAGES["vcf_calling_cnv"].format(caller="spectre", output=out_vcf)
    )
    sample_id = _sample_id_for_alignment(input_file, ref_abs)
    contigs = _reference_contigs(ref_abs)

    with tempfile.TemporaryDirectory(
        dir=scratch_parent(outdir), prefix=".wgse_spectre_"
    ) as work:
        work_path = Path(work)
        aux_vcf: str | None = None
        if params.vcf_input is not None:
            aux_vcf, _ = _prepare_aux_snv_vcf(
                str(Path(params.vcf_input).resolve()),
                input_file,
                ref_abs,
                work,
                single_sample_copy=True,
            )
        mosdepth_prefix = str(work_path / "mosdepth")
        spectre_out = work_path / "spectre_out"
        spectre_out.mkdir(parents=True, exist_ok=True)
        mosdepth_cmd = [
            "mosdepth",
            "-t",
            str(threads),
            "-x",
            "-n",
            "-b",
            "1000",
            "-Q",
            "20",
            "-f",
            ref_abs,
            mosdepth_prefix,
            input_file,
        ]
        coverage_bed = f"{mosdepth_prefix}.regions.bed.gz"
        spectre_cmd = [
            "spectre",
            "CNVCaller",
            "--coverage",
            coverage_bed,
            "--sample-id",
            _SAFE_INTERNAL_SAMPLE,
            "--output-dir",
            str(spectre_out),
            "--reference",
            ref_abs,
            "--threads",
            str(threads),
        ]
        if params.ploidy is not None:
            spectre_cmd.extend(["--ploidy", str(params.ploidy)])
        if aux_vcf is not None:
            spectre_cmd.extend(["--snv", aux_vcf])
        if setup.intervals is not None:
            spectre_cmd.extend(["--only-chr", ",".join(setup.intervals.keys())])
        try:
            run_command(mosdepth_cmd)
            run_command(spectre_cmd)
        except subprocess.CalledProcessError as e:
            raise WGSExtractError(
                f"Spectre CNV calling failed with exit code {e.returncode}"
            ) from e
        raw_vcf = _spectre_vcf_path(spectre_out, _SAFE_INTERNAL_SAMPLE)
        final_plain = _normalize_cnv_vcf(
            raw_vcf,
            work_path / "final.vcf",
            sample_id=sample_id,
            contigs=contigs,
            intervals=setup.intervals,
            work=work_path,
        )
        publish_called_vcf(out_vcf, source=str(final_plain))
    _record_calls(out_vcf, "copy_number_variants", ref, params.region)


def run_cnv(params: CallCnvParams) -> None:
    """``call cnv``: delly, CNVpytor or Spectre, as ``_select_cnv_caller`` picks."""
    params = _select_cnv_caller(params)
    if params.caller == "cnvpytor":
        run_cnv_cnvpytor(params)
        return
    if params.caller == "spectre":
        run_cnv_spectre(params)
        return

    verify_dependencies(["delly", "bcftools", "bgzip", "tabix", "samtools"])
    setup = setup_caller(
        params, allow_reference_subset=True, resolve_regions=_calling_intervals
    )
    outdir, ref = setup.outdir, setup.ref

    from wgsextract_cli.commands.vcf._naming import vcf_output_name

    out_vcf = str(Path(outdir, vcf_output_name(params.input, "cnv")))
    logging.info(LOG_MESSAGES["vcf_calling_cnv"].format(caller="delly", output=out_vcf))

    if params.map:
        logging.warning(
            "Ignoring --map: Delly 2 estimates mappability from the reads and no "
            "longer takes a mappability map."
        )
    ploidy_args = ["-y", str(params.ploidy)] if params.ploidy is not None else []

    with (
        _region_input_bam(
            str(params.input), setup.intervals, outdir, ref, "CNV"
        ) as input_file,
        _delly_safe_paths(ref, input_file, "cnv.bcf") as (
            safe_ref,
            safe_input,
            safe_bcf,
        ),
    ):
        try:
            run_command(
                [
                    "delly",
                    "cnv",
                    "-g",
                    safe_ref,
                    "-o",
                    safe_bcf,
                    *ploidy_args,
                    safe_input,
                ]
            )
        except subprocess.CalledProcessError as e:
            raise WGSExtractError(
                f"CNV calling failed with exit code {e.returncode}"
            ) from e
        _write_indexed_vcf_from_bcf(safe_bcf, out_vcf)
    _record_calls(out_vcf, "copy_number_variants", ref, params.region)


cmd_cnv = cli_handler(CallCnvParams, run_cnv)


def _tandem_repeats(params: CallSvParams) -> str | None:
    return str(params.tandem_repeats) if params.tandem_repeats else None


def run_sv_pbsv(params: CallSvParams) -> None:
    """``call sv`` with pbsv into ``pbsv.vcf.gz``."""
    validate_pbsv_region(params.region)
    verify_dependencies(["pbsv", "bgzip", "tabix", "samtools"])
    log_dependency_info(["pbsv", "bgzip", "tabix", "samtools"])
    setup = setup_caller(params)
    threads, outdir, ref = setup.threads, setup.outdir, setup.ref

    from wgsextract_cli.commands.vcf._naming import vcf_output_name

    out_vcf = str(Path(outdir, vcf_output_name(params.input, "sv", caller="pbsv")))
    region = params.region
    tandem_repeats = _tandem_repeats(params)
    if tandem_repeats:
        verify_paths_exist({"--tandem-repeats": tandem_repeats})

    logging.info(LOG_MESSAGES["vcf_calling_sv"].format(caller="pbsv", output=out_vcf))
    with (
        tempfile.TemporaryDirectory(
            dir=scratch_parent(outdir), prefix=".wgse_pbsv_"
        ) as work,
        # pbsv call does not accept .fa.gz input.
        plain_reference(ref, outdir) as pbsv_ref,
    ):
        svsig = str(Path(work, "pbsv.svsig.gz"))
        raw_vcf = str(Path(work, "pbsv.vcf"))
        discover_cmd = ["pbsv", "discover"]
        if region:
            lengths = dict(_reference_contigs(pbsv_ref))
            _validated_intervals(
                region,
                lengths,
                header_contig_lengths(get_bam_header(str(params.input), ref)),
            )
            (item,) = comma_region_items(region, strict=True)
            region = normalized_region(item, lengths)
            discover_cmd.extend(["--region", region])
        if tandem_repeats:
            discover_cmd.extend(["--tandem-repeats", tandem_repeats])
        if params.ccs:
            discover_cmd.append("--hifi")
        reads = stage_bam(str(params.input), ref, work, threads, region, tool="pbsv")
        discover_cmd.extend([reads, svsig])

        call_cmd = ["pbsv", "call", "-j", threads]
        if region:
            call_cmd.extend(["--region", region])
        if params.ccs:
            call_cmd.append("--ccs")
        call_cmd.extend([pbsv_ref, svsig, raw_vcf])
        try:
            run_command(discover_cmd)
            if region:
                # pbsv call --region reads the signatures through a tabix index.
                run_command(
                    ["tabix", "-c", "#", "-s", "3", "-b", "4", "-e", "4", svsig]
                )
            run_command(call_cmd)
        except subprocess.CalledProcessError as e:
            raise WGSExtractError(
                f"PacBio SV calling failed with exit code {e.returncode}"
            ) from e
        publish_called_vcf(out_vcf, source=raw_vcf)
    _record_calls(out_vcf, "structural_variants", ref, region)


def run_sv_sniffles(params: CallSvParams) -> None:
    """``call sv`` with Sniffles into ``sniffles.vcf.gz``."""
    verify_dependencies(["sniffles", "bgzip", "tabix", "samtools"])
    log_dependency_info(["sniffles", "bgzip", "tabix", "samtools"])
    setup = setup_caller(params, resolve_regions=_calling_intervals)
    threads, outdir, ref = setup.threads, setup.outdir, setup.ref

    from wgsextract_cli.commands.vcf._naming import vcf_output_name

    out_vcf = str(Path(outdir, vcf_output_name(params.input, "sv", caller="sniffles")))
    region = params.region
    tandem_repeats = _tandem_repeats(params)
    if tandem_repeats:
        verify_paths_exist({"--tandem-repeats": tandem_repeats})

    logging.info(
        LOG_MESSAGES["vcf_calling_sv"].format(caller="sniffles", output=out_vcf)
    )
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(outdir), prefix=".wgse_sniffles_"
    ) as work:
        raw_vcf = str(Path(work, "sniffles.vcf"))
        # --reference is needed to decode CRAM and to emit deletion sequences.
        input_file = str(params.input)
        cmd = ["sniffles", "--input", input_file, "--vcf", raw_vcf]
        cmd += ["--reference", ref, "--threads", threads]
        if tandem_repeats:
            cmd += ["--tandem-repeats", tandem_repeats]
        # Sniffles names the sample "SAMPLE" unless told; match the other callers.
        header = get_bam_header(input_file, ref)
        samples = set(read_group_samples(header))
        if len(samples) == 1:
            cmd += ["--sample-id", samples.pop()]
        if setup.intervals is not None:
            bed_path = Path(work, "region.bed")
            write_bed_intervals(bed_path, setup.intervals)
            cmd.extend(["--regions", str(bed_path)])
        try:
            run_command(cmd)
        except subprocess.CalledProcessError as e:
            raise WGSExtractError(
                f"Sniffles SV calling failed with exit code {e.returncode}"
            ) from e
        publish_called_vcf(out_vcf, source=raw_vcf)
    _record_calls(out_vcf, "structural_variants", ref, region)


def _detected_platform(
    params: CallSvParams | CallCnvParams, choice: str | None = None
) -> str | None:
    """Platform of the input alignment ("clr" for PacBio subreads), decoding
    CRAM with the resolved --ref; with ``choice`` (the option that picks a
    caller), mixed platforms refuse."""
    input_file = str(params.input)
    if not Path(input_file).is_file():
        return None
    header = get_bam_header(input_file)
    lib = ReferenceLibrary(
        str(params.ref) if params.ref else None,
        calculate_bam_md5(input_file, header=header),
        input_path=input_file,
        header=header,
    )
    platform = input_platform(input_file, lib.fasta)
    if platform is None and choice:
        refuse_mixed_platforms(input_file, lib.fasta, choice)
    if platform == "pacbio":
        return pacbio_platform(get_bam_header(input_file, lib.fasta))
    return platform


def _select_sv_caller(params: CallSvParams) -> CallSvParams:
    """``params`` with the caller chosen (and ``ccs`` set for HiFi), recording
    the caller and why on the result manifest."""
    caller, reason, hifi = _sv_caller(params)
    current_result().add_metrics(caller=caller, caller_reason=reason)
    return dataclasses.replace(params, caller=caller, ccs=params.ccs or hifi)


def _pacbio_caller(source: str) -> tuple[str, str]:
    """pbsv when installed, else Sniffles, for PacBio reads (``source`` says how
    they were identified); refuses when neither is installed."""
    if get_tool_path("pbsv") is not None:
        return "pbsv", source
    if get_tool_path("sniffles") is not None:
        return "sniffles", f"{source}; pbsv not installed"
    setup = (
        f"The {PIXI_TOOL_ENVS['sniffles']} Pixi environment provides Sniffles on Linux "
        "and macOS, and pbsv on Linux x64 only. "
    )
    if install := pixi_install_command("sniffles"):
        setup += f"Install it with: {install}. "
    raise MissingDependencyError(
        "PacBio reads need a long-read SV caller, but neither pbsv nor Sniffles "
        f"is installed. {setup}Once installed, this command uses pbsv if present, "
        "otherwise Sniffles. Pass --caller delly without long-read flags to use "
        "the short-read caller instead."
    )


def _sv_caller(params: CallSvParams) -> tuple[str, str, bool]:
    """(caller, why, HiFi thresholds): explicit flags win, then the detected
    platform (Sniffles for ONT, pbsv or Sniffles for PacBio), else Delly."""
    caller = params.caller
    pacbio, ont, long_read = params.pacbio, params.ont, params.long_read
    if pacbio and ont:
        raise UsageError("--pacbio and --ont cannot be combined.")
    if (pacbio or ont or long_read) and caller == "delly":
        flag = "--pacbio" if pacbio else "--ont" if ont else "--long-read"
        raise UsageError(
            f"{flag} selects a long-read SV caller (pbsv or sniffles) and cannot "
            "be combined with --caller delly."
        )
    pbsv_ont_error = WGSExtractError(
        "pbsv is PacBio-only and does not support Nanopore (ONT) reads; "
        "use --caller sniffles (the ONT default)."
    )
    if pacbio:
        if caller:
            chosen, reason = caller, "--caller"
        else:
            chosen, reason = _pacbio_caller("--pacbio")
        if chosen == "pbsv" and _detected_platform(params) == "ont":
            raise pbsv_ont_error
        return chosen, reason, True
    detected = None
    if not ont and (caller in ("pbsv", "delly") or (not caller and not long_read)):
        detected = _detected_platform(
            params, None if caller else "--caller (or --ont/--pacbio)"
        )
    if caller == "pbsv" and (ont or detected == "ont"):
        raise pbsv_ont_error
    if caller:
        if caller == "delly" and detected in ("ont", "pacbio", "clr"):
            name = "ONT" if detected == "ont" else "PacBio"
            warn(
                "short_read_sv_caller",
                f"Delly is a short-read SV caller and is not validated for {name} "
                "reads; drop --caller delly for the long-read default.",
                platform=name,
            )
        return caller, "--caller", False
    if ont or long_read:
        return "sniffles", "--ont" if ont else "--long-read", False
    if detected == "ont":
        logging.info("Detected ONT reads: calling structural variants with Sniffles.")
        return "sniffles", "detected ONT reads", False
    if detected in ("pacbio", "clr"):
        kind = "PacBio HiFi" if detected == "pacbio" else "PacBio CLR"
        chosen, reason = _pacbio_caller(f"detected {kind} reads")
        logging.info(
            f"Detected {kind} reads: calling structural variants with {chosen}."
        )
        return chosen, reason, detected == "pacbio"
    return "delly", "short-read default", False


def run_sv(params: CallSvParams) -> None:
    """``call sv``: delly, pbsv or Sniffles, as ``_select_sv_caller`` picks."""
    params = _select_sv_caller(params)
    if params.caller == "pbsv":
        run_sv_pbsv(params)
        return
    if params.caller == "sniffles":
        run_sv_sniffles(params)
        return

    verify_dependencies(["delly", "bcftools", "bgzip", "tabix", "samtools"])
    setup = setup_caller(
        params, allow_reference_subset=True, resolve_regions=_calling_intervals
    )
    threads, outdir, ref = setup.threads, setup.outdir, setup.ref

    from wgsextract_cli.commands.vcf._naming import vcf_output_name

    out_vcf = str(Path(outdir, vcf_output_name(params.input, "sv")))
    logging.info(LOG_MESSAGES["vcf_calling_sv"].format(caller="delly", output=out_vcf))

    with (
        _region_input_bam(
            str(params.input), setup.intervals, outdir, ref, "SV"
        ) as input_file,
        _delly_safe_paths(ref, input_file, "sv.bcf") as (
            safe_ref,
            safe_input,
            safe_bcf,
        ),
    ):
        try:
            # Delly 2 short-read SV discovery; note `-h` is its thread count.
            run_command(
                ["delly", "sr", "-g", safe_ref, "-h", str(threads), "-o", safe_bcf]
                + [safe_input]
            )
        except subprocess.CalledProcessError as e:
            raise WGSExtractError(
                f"SV calling failed with exit code {e.returncode}"
            ) from e
        _write_indexed_vcf_from_bcf(safe_bcf, out_vcf)
    _record_calls(out_vcf, "structural_variants", ref, params.region)


cmd_sv = cli_handler(CallSvParams, run_sv)
