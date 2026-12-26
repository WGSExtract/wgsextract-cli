import gzip
import hashlib
import logging
import re
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path

from wgsextract_cli.api._params import param_fields
from wgsextract_cli.api.vcf_specs.shared import _VcfFileParams
from wgsextract_cli.commands.annotate.resource_ref_check import (
    check_annotation_build_concordance,
)
from wgsextract_cli.commands.call.setup import record_variants
from wgsextract_cli.commands.vcf.inputs import require_vcf_input
from wgsextract_cli.core import resource_releases
from wgsextract_cli.core.bgzf import bgzip_command, is_bgzf
from wgsextract_cli.core.chromosomes import chromosome_rename_mapping
from wgsextract_cli.core.command_messages.vcf import LOG_MESSAGES
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.errors import PUBLIC_DATA_MISSING, CodedError
from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.file_probes import checking
from wgsextract_cli.core.output_checks import (
    vcf_record_count,
    warn_if_nothing_annotated,
)
from wgsextract_cli.core.paths import (
    absolute_path,
    append_suffix,
    expand_path,
    file_generation,
)
from wgsextract_cli.core.ref_library.annotation_resolver import (
    require_annotation_access,
)
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.temp_directory import (
    input_scratch_directory,
    move_file,
    scratch_parent,
)
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    get_resource_threads,
    popen,
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_confidence import SPLIT_TAG, Thresholds
from wgsextract_cli.core.variant_depths import ad_total_header, with_ad_totals
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    ensure_vcf_indexed,
    is_vcf_path,
    normalize_vcf_chromosomes,
    rename_vcf_chromosomes,
    vcf_chromosomes,
    vcf_index_chromosomes,
    vcf_text_path,
)
from wgsextract_cli.core.variant_table import parse_header
from wgsextract_cli.core.vcf_output import uppercase_vcf


def annotation_context(
    params: _VcfFileParams, output: str
) -> tuple[str, str, ReferenceLibrary]:
    """The input VCF, output folder and reference library of an annotator
    that writes ``output`` there; a run that fails before writing it leaves
    a failed-attempt manifest beside it."""
    input_file = require_vcf_input(params)
    outdir = expand_path(params.outdir or absolute_path(input_file).parent)
    Path(outdir).mkdir(parents=True, exist_ok=True)
    current_result().expect_output(Path(outdir, output))
    md5_sig = (
        calculate_bam_md5(input_file, None)
        if input_file.lower().endswith((".bam", ".cram"))
        else None
    )
    lib = ReferenceLibrary(getattr(params, "ref", None), md5_sig, input_path=input_file)
    return input_file, outdir, lib


def resource(params: _VcfFileParams, field: str, default: str | None) -> str | None:
    """An annotation data file: the one given by ``field``'s option (or its
    config.toml setting), which must exist, else the library's."""
    given = getattr(params, field)
    if not given:
        return require_annotation_access(default) if default else None
    path = require_annotation_access(expand_path(given))
    if not Path(path).is_file():
        spec = next(f for f in param_fields(type(params)) if f.name == field)
        key = (
            "resource_not_found"
            if params.explicitly_set(field)
            else ("resource_not_found_in_config")
        )
        raise UsageError(
            LOG_MESSAGES[key].format(
                flag=spec.flags[0], path=path, setting=spec.spec.config_key
            )
        )
    return path


def require_annotation_file(
    file_path: str | None, message_key: str, resource_id: str, *, install_args: str = ""
) -> str:
    """Return the resolved annotation resource or raise with a fix-it hint."""
    if not file_path:
        msg = LOG_MESSAGES.get(message_key, f"Missing data file for {resource_id}")
        install = " ".join(part for part in (resource_id, install_args) if part)
        raise CodedError(
            PUBLIC_DATA_MISSING,
            f"REQUIRED DATA MISSING: {msg}\nTo fix this, run: wgsextract data get {install}",
        )
    from wgsextract_cli.core.ref_library.download_manifest import (
        verify_indexed_download,
    )

    verify_indexed_download(Path(require_annotation_access(file_path)))
    resource_releases.record(resource_id, file_path)
    return str(file_path)


@contextmanager
def _staged_output(final: str) -> Iterator[str]:
    """A temporary path beside ``final``, renamed onto it (dropping its stale
    indexes) only if the block succeeds, so a failed or interrupted run never
    leaves a partial file under the final name."""
    tmp = str(Path(final).with_name(f".{Path(final).name}.partial"))
    try:
        yield tmp
        _move_into_place(tmp, final)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _move_into_place(path: str, final: str) -> None:
    """Rename path onto final, dropping final's now-stale indexes."""
    move_file(path, final)
    for index in (final + ".tbi", final + ".csi"):
        Path(index).unlink(missing_ok=True)


def _prepare_plain_annotation(source: Path, prepared: Path, label: str) -> None:
    marker = append_suffix(prepared, ".source")
    generation = file_generation(source)
    fingerprint = f"{generation}\n".encode("ascii")
    try:
        if prepared.is_file() and marker.read_bytes() == fingerprint:
            return
    except FileNotFoundError:
        pass

    logging.info("Compressing %s annotation resource: %s", label, source)
    with tempfile.TemporaryDirectory(dir=prepared.parent, prefix=".prepare-") as work:
        staged = Path(work, "table.gz")
        with staged.open("wb") as stream:
            run_command(bgzip_command("-c", str(source)), stdout=stream)
        if file_generation(source) != generation:
            raise WGSExtractError(
                f"Annotation resource changed while compressing {source}; retry."
            )
        staged_marker = Path(work, "source")
        staged_marker.write_bytes(fingerprint)
        # A stopped rebuild must not leave previous metadata or indexes on new data.
        marker.unlink(missing_ok=True)
        for suffix in (".tbi", ".csi"):
            append_suffix(prepared, suffix).unlink(missing_ok=True)
        staged.replace(prepared)
        staged_marker.replace(marker)


def prepare_tabix_annotation(
    annotation_path: str,
    label: str,
    seq_col: str = "1",
    begin_col: str = "2",
    end_col: str = "2",
) -> str:
    if is_vcf_path(annotation_path, bcf=False):
        from wgsextract_cli.core.variant_files import ensure_vcf_prepared

        return str(ensure_vcf_prepared(annotation_path))

    if annotation_path.lower().endswith((".gz", ".bgz")):
        return _index_tabix_annotation(
            annotation_path, label, seq_col, begin_col, end_col
        )

    source = Path(annotation_path).absolute()
    key = hashlib.sha256(str(source.resolve()).encode()).hexdigest()[:16]
    copies = Path(input_scratch_directory(), f"annotation-{key}")
    copies.mkdir(exist_ok=True)
    prepared = copies / f"{source.name}.gz"
    with build_lock(str(copies / ".prepare.lock")):
        _prepare_plain_annotation(source, prepared, label)
        return _index_tabix_annotation(
            str(prepared), label, seq_col, begin_col, end_col
        )


def _index_tabix_annotation(
    prepared_path: str, label: str, seq_col: str, begin_col: str, end_col: str
) -> str:
    if not is_bgzf(prepared_path):
        raise WGSExtractError(
            f"{label} resource {prepared_path} is plain gzip, not BGZF, so it cannot "
            f"be indexed. Recompress it with 'gzip -dc FILE | bgzip -c > FILE.bgz' "
            f"or re-download it with 'wgsextract data get'."
        )
    index_path = prepared_path + ".tbi"
    needs_index = not Path(index_path).exists() or (
        Path(index_path).stat().st_mtime <= Path(prepared_path).stat().st_mtime
    )
    if needs_index:
        tabix = get_tool_path("tabix")
        logging.info("Indexing %s annotation resource: %s", label, prepared_path)
        try:
            run_command(
                [tabix, "-f", "-s", seq_col, "-b", begin_col, "-e", end_col]
                + [prepared_path],
                capture_output=True,
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise WGSExtractError(f"Indexing {prepared_path} failed: {e}") from e
    return prepared_path


def annotation_chromosomes(annotation_path: str) -> list[str]:
    """Contigs in an indexed annotation resource (VCF or tabix-indexed TSV)."""
    if is_vcf_path(annotation_path, bcf=False):
        return vcf_index_chromosomes(annotation_path)
    from wgsextract_cli.core.variant_files import has_variant_index

    if not has_variant_index(annotation_path):
        return []
    with checking("indexed contigs", annotation_path):
        res = run_command(["tabix", "-l", annotation_path], capture_output=True)
    return [line for line in (res.stdout or "").splitlines() if line.strip()]


def _contigs_by_size(vcf_path: str) -> list[str]:
    """Indexed contigs that hold records, longest first (for load balancing)."""
    try:
        res = run_command(["bcftools", "index", "-s", vcf_path], capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = [line.split("\t") for line in (res.stdout or "").splitlines() if line]
    rows.sort(key=lambda r: -int(r[1]) if r[1].isdigit() else 0)
    return [r[0] for r in rows]


def _run_annotate(cmd: list[str], vcf: str, out: str, work: str, threads: int) -> None:
    """Run bcftools annotate, splitting by contig across threads when it helps."""
    contigs = _contigs_by_size(vcf) if threads > 1 else []
    if len(contigs) < 2:
        run_command([*cmd, "-Oz", "-o", out, vcf], capture_output=True)
        return
    # Each contig streams its own slice of the resource, so whole genomes scale
    # with cores; --no-version keeps the part headers identical for --naive.
    parts = {c: str(Path(work, f"part{i}.vcf.gz")) for i, c in enumerate(contigs)}
    # A regions file, as `-r` can't parse contig names with ':' (hs38DH's HLA-*).
    regions = {}
    for c, part in parts.items():
        regions[c] = part[: -len(".vcf.gz")] + ".regions.txt"
        with open(regions[c], "w", encoding="utf-8", newline="\n") as f:
            f.write(f"{c}\t1\t2147483647\n")
    with ContextThreadPoolExecutor(max_workers=threads) as pool:
        futures = [
            pool.submit(
                run_command,
                [*cmd, "--no-version", "-R", regions[c], "-Oz", "-o", part, vcf],
                capture_output=True,
            )
            for c, part in parts.items()
        ]
        for future in futures:
            future.result()
    in_order = [parts[c] for c in vcf_index_chromosomes(vcf)]
    list_file = str(Path(work, "parts.txt"))
    with open(list_file, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(p + "\n" for p in in_order)
    run_command(
        ["bcftools", "concat", "--naive", "-f", list_file, "-Oz", "-o", out],
        capture_output=True,
    )
    for path in (*in_order, *regions.values()):
        Path(path).unlink()


def _with_original_ad(vcf: str, work: str) -> str:
    """Save complete multi-ALT AD totals before the no-reference split."""
    path = vcf_text_path(vcf, Path(work, "ad-input.vcf.gz"))
    opener = gzip.open if path.lower().endswith((".gz", ".bgz")) else open
    with opener(path, "rt", encoding="utf-8") as source:
        header = []
        for line in source:
            header.append(line)
            if line.startswith("#CHROM\t"):
                break
        else:
            return vcf  # bcftools reports the invalid header
        parsed = parse_header(header)
        if not parsed.samples or "AD" not in parsed.format_number:
            return vcf
        path = str(Path(work, "with-ad-totals.vcf.gz"))
        with gzip.open(
            path, "wt", compresslevel=1, encoding="utf-8", newline="\n"
        ) as output:
            output.writelines(
                with_ad_totals(header, source, ad_total_header(parsed.format_number))
            )
    return path


_GVCF_REF_ALTS = frozenset({b".", b"*", b"<NON_REF>", b"<*>"})


def _is_unnormalized_non_snv(ref: bytes, alt: bytes) -> bool:
    """Whether a biallelic split record is a non-SNV variant (indel, MNV,
    padded allele, or real symbolic variant such as <DEL>) rather than a
    gVCF reference placeholder or simple SNV."""
    if not alt or alt.upper() in _GVCF_REF_ALTS or ref == alt:
        return False
    return len(ref) != 1 or len(alt) != 1


def _split_and_count_non_snvs(input_vcf: str, split_out: str) -> int:
    """Split multiallelic records, uppercase sequence alleles, compress to
    ``split_out``, and count unnormalized non-SNV variant records in a single
    stream pass without decompressing ``split_out`` a second time."""
    from wgsextract_cli.core.dependency_checks import get_tool_version
    from wgsextract_cli.core.vcf_alleles import allele_key

    version = get_tool_version("bcftools") or ""
    match = re.match(r"bcftools (\d+)\.(\d+)", version)
    norm_uppercases = bool(match and (int(match[1]), int(match[2])) >= (1, 25))
    norm_cmd = [
        "bcftools",
        "norm",
        "-m",
        "-any",
        "--old-rec-tag",
        SPLIT_TAG,
        *(("-c", "C") if norm_uppercases else ()),
        "-Ov",
        input_vcf,
    ]
    count = 0
    with (
        tempfile.TemporaryFile() as norm_err,
        tempfile.TemporaryFile() as bgzip_err,
        open(split_out, "wb") as sink,
        popen(norm_cmd, stdout=subprocess.PIPE, stderr=norm_err) as norm,
        popen(
            bgzip_command("-c"),
            stdin=subprocess.PIPE,
            stdout=sink,
            stderr=bgzip_err,
        ) as compressor,
    ):
        assert norm.stdout is not None and compressor.stdin is not None
        try:
            for line in norm.stdout:
                if line and line[0] != 35 and line.strip():
                    fields = line.split(b"\t", 5)
                    if len(fields) >= 5:
                        if not norm_uppercases:
                            fields[3] = fields[3].upper()
                            alt_text = fields[4].decode(
                                "utf-8", errors="surrogateescape"
                            )
                            fields[4] = ",".join(
                                map(allele_key, alt_text.split(","))
                            ).encode("utf-8", errors="surrogateescape")
                            line = b"\t".join(fields)
                        if _is_unnormalized_non_snv(fields[3], fields[4]):
                            count += 1
                compressor.stdin.write(line)
        except BaseException:
            norm.kill()
            compressor.kill()
            raise
        finally:
            with suppress(OSError):
                norm.stdout.close()
            with suppress(OSError):
                compressor.stdin.close()
            norm_rc = norm.wait()
            bgzip_rc = compressor.wait()
        if norm_rc != 0:
            norm_err.seek(0)
            detail = norm_err.read().decode("utf-8", errors="replace").strip()
            raise WGSExtractError(f"Split VCF for allele annotation failed: {detail}")
        if bgzip_rc != 0:
            bgzip_err.seek(0)
            detail = bgzip_err.read().decode("utf-8", errors="replace").strip()
            raise WGSExtractError(
                f"Compressing split VCF for allele annotation failed: {detail}"
            )
    return count


def annotate_vcf(
    input_vcf: str,
    annotation: str,
    columns: str,
    ann_out: str,
    outdir: str,
    label: str,
    header_lines: Sequence[str] = (),
    threads: int | str | None = None,
    remove: Sequence[str] = (),
    reference: str | None = None,
    compose_mnvs: bool = False,
    compose_thresholds: Thresholds | None = None,
    annotation_source: str | None = None,
    keep_existing: bool = False,
    mark_matches: str | None = None,
    *,
    pre_validated_scores: bool = False,
) -> str:
    """Refresh imported INFO fields, except when merging passes of one annotator.

    Return the matched resource path; a query-specific table subset lives only
    in the temporary work directory, but a cached ClinVar VCF can be reused.
    """
    if Path(ann_out).resolve() == Path(input_vcf).resolve():
        raise WGSExtractError(
            f"The {label} output {ann_out} would overwrite its input {input_vcf}; "
            "pass --outdir to write it to another folder."
        )
    if not pre_validated_scores:
        check_annotation_build_concordance(
            input_vcf,
            annotation,
            columns,
            label,
            reference=reference,
            resource_source=annotation_source,
        )
    col_fields = columns.split(",")
    is_allele_matching = not pre_validated_scores and (
        is_vcf_path(annotation, bcf=False)
        or ("REF" in col_fields and "ALT" in col_fields)
    )
    snv_only_no_ref = reference is None and is_allele_matching
    n_threads = int(get_resource_threads(threads))
    original_chromosomes = vcf_chromosomes(input_vcf)
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(outdir), prefix=".wgse_annotate_"
    ) as work:
        cmd = ["bcftools", "annotate", "-a", annotation, "-c", columns]
        if mark_matches:
            cmd += ["--mark-sites", f"+{mark_matches}"]
            remove = (*remove, f"INFO/{mark_matches}")
        # No resource value can apply to gVCF reference blocks, and looking up
        # every resource line under their END spans makes whole genomes ~25x
        # slower; pass those records through untouched. Without a reference
        # FASTA, indels/MNVs cannot be left-aligned, so match only SNVs.
        exclude_expr = (
            'TYPE!="snp" || strlen(REF)!=1 || strlen(ALT)!=1'
            if snv_only_no_ref
            else 'TYPE="ref"'
        )
        cmd += ["-e", exclude_expr, "-k"]
        if header_lines:
            header_path = str(Path(work, "annotation.hdr"))
            with open(header_path, "w", encoding="utf-8", newline="\n") as f:
                f.writelines(line + "\n" for line in header_lines)
            cmd += ["-h", header_path]
        annotated = str(Path(work, "annotated.vcf.gz"))
        already_normalized = False
        try:
            was_pre_normalized = False
            if reference and is_allele_matching:
                from .matching import (
                    is_query_normalized,
                    mark_query_normalized,
                    normalized_inputs,
                )

                was_pre_normalized = is_query_normalized(input_vcf, reference)
            input_vcf = _clear_annotations(
                input_vcf, work, remove, columns, keep_existing
            )
            # Biallelic records, so each ALT matches its own resource record/row
            # (bcftools transfers only one per multiallelic record). The tag
            # marks split records, whose PL/DP4 confidence labels can't judge.
            split = str(Path(work, "split.vcf.gz"))
            if reference and is_allele_matching:
                input_vcf, annotation, columns = normalized_inputs(
                    input_vcf,
                    annotation,
                    reference,
                    work,
                    compose_mnvs,
                    compose_thresholds,
                    columns,
                    header_lines,
                    label in {"CADD", "REVEL", "AlphaMissense"},
                    annotation_source,
                    prepare_table=label == "gnomAD",
                    build_checked=not pre_validated_scores,
                    pre_normalized=was_pre_normalized,
                    threads=n_threads,
                )
                cmd[cmd.index("-a") + 1] = annotation
                cmd[cmd.index("-c") + 1] = columns
                already_normalized = True
            else:
                input_vcf = _with_original_ad(input_vcf, work)
            if already_normalized:
                # normalized_inputs already split multiallelics, left-aligned,
                # uppercased alleles, sorted and indexed the query.
                split = input_vcf
            elif snv_only_no_ref:
                skipped_indels = _split_and_count_non_snvs(input_vcf, split)
                ensure_vcf_indexed(split)
                if skipped_indels:
                    current_result().add_metrics(
                        unmatched_indels_no_reference=skipped_indels
                    )
                    warn(
                        "annotation_indels_unmatched_no_reference",
                        f"Skipped {label} allele matching for {skipped_indels} "
                        "indel/non-SNV record(s) because no reference FASTA was "
                        "provided; indels cannot be left-aligned without a FASTA. "
                        "Pass --ref with the matching reference FASTA to normalize "
                        "and match indels.",
                        label=label,
                        count=skipped_indels,
                    )
            else:
                run_pipeline(
                    uppercase_vcf(
                        ["bcftools", "norm", "-m", "-any", "--old-rec-tag", SPLIT_TAG],
                        split,
                        source=input_vcf,
                    ),
                    description="Split VCF for allele annotation",
                )  # fmt: skip
                ensure_vcf_indexed(split)
            normalized = normalize_vcf_chromosomes(
                split, annotation_chromosomes(annotation), work
            )
            _run_annotate(cmd, normalized, annotated, work, n_threads)
            ensure_vcf_indexed(annotated)
            if vcf_chromosomes(annotated) != original_chromosomes:
                # Back to the input's contig names (chr1 vs 1), so a chain of
                # annotations keeps them whatever each resource uses.
                back = chromosome_rename_mapping(
                    vcf_chromosomes(annotated), original_chromosomes
                )
                annotated = rename_vcf_chromosomes(annotated, back, work)
            # Renamed into place only once complete (work is beside ann_out).
            _move_into_place(annotated, ann_out)
            ensure_vcf_indexed(ann_out)
            if already_normalized and reference:
                mark_query_normalized(ann_out, reference)
        except (OSError, subprocess.SubprocessError) as e:
            stderr = getattr(e, "stderr", None)
            detail = f"{e}\n{stderr.strip()}" if stderr else str(e)
            raise WGSExtractError(f"{label} annotation failed: {detail}") from e
    warn_if_nothing_annotated(ann_out, columns, label)
    return annotation


def _clear_annotations(
    vcf: str, work: str, remove: Sequence[str], columns: str, keep_existing: bool
) -> str:
    tags = dict.fromkeys(remove)
    if not keep_existing:
        tags.update(
            dict.fromkeys(
                col.split(":=", 1)[0]
                for col in columns.split(",")
                if col.startswith("INFO/")
            )
        )
    if not tags:
        return vcf
    header = run_command(["bcftools", "view", "-h", vcf], capture_output=True).stdout
    present = [
        tag for tag in tags if f"##INFO=<ID={tag.removeprefix('INFO/')}," in header
    ]
    if not present:
        return vcf
    # Combined transfer and removal skips reference blocks along with transfer.
    # Clear before matching so stale scores cannot survive on those blocks.
    cleared = str(Path(work, "refreshed.vcf.gz"))
    run_command(
        ["bcftools", "annotate", "-x", ",".join(present), "-Oz", "-o", cleared, vcf],
        capture_output=True,
    )
    return cleared


def record_annotated(ann_out: str) -> None:
    """Register an annotator's annotated VCF and its record count."""
    record_variants(ann_out, "annotated_vcf", vcf_record_count(ann_out))


def run_filter(ann_out: str, out_vcf: str, expr: str, label: str) -> None:
    try:
        with _staged_output(out_vcf) as tmp:
            run_command(
                ["bcftools", "filter", "-i", expr, "-Oz", "-o", tmp, ann_out],
                capture_output=True,
            )
        ensure_vcf_indexed(out_vcf)
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"{label} filtering failed: {e}") from e


def run_min_score_filter(
    ann_out: str,
    outdir: str,
    min_score: float | None,
    info_field: str,
    output_prefix: str,
    label: str,
    log_done_key: str,
) -> None:
    record_annotated(ann_out)
    if min_score is None:
        logging.info(LOG_MESSAGES[log_done_key].format(output=ann_out))
        return

    path_out = str(Path(outdir, f"{output_prefix}_gt_{min_score}.vcf.gz"))
    logging.info(
        "Filtering for variants with %s score >= %s to %s", label, min_score, path_out
    )
    run_filter(ann_out, path_out, f"{info_field} >= {min_score}", label)
    count = vcf_record_count(path_out)
    current_result().add_output(path_out, "filtered_vcf", metrics={"variants": count})
    current_result().add_metrics(filtered_variants=count)
    logging.info(LOG_MESSAGES[log_done_key].format(output=path_out))
