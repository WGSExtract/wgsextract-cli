"""``vcf index``, ``vcf unindex``, ``vcf compress``, ``vcf sort`` and ``vcf convert``:
a VCF's index, compression and sort order, and converting a gVCF's variant calls to VCF."""

from __future__ import annotations

import logging
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

from wgsextract_cli.api._runtime import cancel_event
from wgsextract_cli.api.vcf_specs.files import (
    VcfCompressParams,
    VcfConvertParams,
    VcfIndexParams,
    VcfSortParams,
    VcfUnindexParams,
)
from wgsextract_cli.commands.vcf.inputs import require_vcf_input, vcf_input_handler
from wgsextract_cli.core.atomic_output import (
    publication_lock,
    publish_new_output_set,
    publish_output_set,
)
from wgsextract_cli.core.dependency_checks import (
    bcftools_sort_threads,
    verify_dependencies,
)
from wgsextract_cli.core.operation_signals import checkpoint, report
from wgsextract_cli.core.output_location import single_output_path
from wgsextract_cli.core.paths import append_suffix, file_generation
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.reference_evidence_records import HEADER_KEY
from wgsextract_cli.core.resource_policy import get_resource_threads
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.sidecar_permissions import apply_source_read_mode
from wgsextract_cli.core.temp_directory import move_file, scratch_directory
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
    popen,
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_files import (
    ensure_vcf_indexed,
    indexed_vcf_publication,
    is_tabix_order_error,
    publish_indexed_vcf,
    verify_paths_exist,
)
from wgsextract_cli.core.variant_index_paths import (
    short_index_sibling,
    variant_index_candidates,
)
from wgsextract_cli.core.variant_integrity import variant_end_problem
from wgsextract_cli.core.vcf_input import is_gvcf
from wgsextract_cli.core.vcf_repair import (
    UNSORTED_VCF,
    copy_conflict,
    copy_destination,
    sort_conflict,
    sort_destination,
    vcf_sort_memory,
)
from wgsextract_cli.core.windows_tool_directory import (
    tool_cannot_open,
    tool_directory,
)

from .prepare_header import plan_header, scan_records
from .repair import input_compression

_INDEX_SUFFIXES = (".tbi", ".csi")


def _index_files(vcf: Path) -> list[Path]:
    """Every index name htslib looks for: s.vcf.gz.tbi, s.vcf.tbi, and .csi."""
    return list(variant_index_candidates(vcf))


def _owned_index_files(vcf: Path) -> list[Path]:
    """``_index_files`` that belong to ``vcf`` alone; refuses where an existing
    short name (s.vcf.csi) is one another compressed VCF beside it would read
    too, before anything changes."""
    for ext in _INDEX_SUFFIXES:
        short = vcf.with_suffix(ext)
        if short.is_file() and (sibling := short_index_sibling(vcf, short)):
            raise WGSExtractError(
                f"{vcf.name} and {sibling.name} share the index name {short.name}. "
                "Copy the intended VCF without its indexes to a separate folder "
                "and retry."
            )
    return _index_files(vcf)


def _input(
    params: (
        VcfIndexParams
        | VcfUnindexParams
        | VcfCompressParams
        | VcfSortParams
        | VcfConvertParams
    ),
) -> Path:
    vcf = require_vcf_input(params)
    verify_paths_exist({"--vcf-input": vcf})
    return Path(vcf)


def run_vcf_index(params: VcfIndexParams) -> None:
    verify_dependencies(["bcftools"])
    vcf = _input(params)
    generation = file_generation(vcf)
    compression = input_compression(str(vcf))
    if params.verify:
        from wgsextract_cli.core.verify_index import verify_variant_index

        outcome = verify_variant_index(vcf, compression=compression, touch=params.touch)
        metrics: dict[str, str | int | float | bool | None] = {
            "index_valid": outcome.valid,
            "inconclusive": outcome.inconclusive,
            "contigs_sampled": outcome.contigs_sampled,
            "timestamp_refreshed": outcome.timestamp_refreshed,
        }
        if outcome.index_path is not None:
            metrics["index_path"] = str(outcome.index_path)
        if outcome.reason:
            metrics["reason"] = outcome.reason
        current_result().add_metrics(**metrics)
        if outcome.inconclusive or outcome.valid is None:
            raise WGSExtractError(
                f"Index verification was inconclusive for {vcf.name}: {outcome.reason}"
            )
        if not outcome.valid:
            raise WGSExtractError(
                f"Index verification failed for {vcf.name}: {outcome.reason}"
            )
        assert outcome.index_path is not None
        if outcome.timestamp_refreshed:
            human_output(
                f"Verified {vcf.name} ({outcome.index_path.name}; "
                f"{outcome.contigs_sampled} contigs sampled): index is valid and "
                "timestamp refreshed."
            )
        elif outcome.reason:
            human_output(
                f"Verified {vcf.name} ({outcome.index_path.name}; "
                f"{outcome.contigs_sampled} contigs sampled): {outcome.reason}"
            )
        else:
            human_output(
                f"Verified {vcf.name} ({outcome.index_path.name}; "
                f"{outcome.contigs_sampled} contigs sampled): index is valid."
            )
        return
    if compression in ("plain", "gzip"):
        kind = "uncompressed" if compression == "plain" else "gzip, not BGZF"
        raise UsageError(
            f"{vcf.name} is {kind}, so it can't be indexed: 'wgsextract vcf "
            "compress' recompresses it as BGZF and indexes it."
        )
    if problem := variant_end_problem(vcf, vcf=compression != "bcf"):
        raise UsageError(problem.message)
    owned = _owned_index_files(vcf)
    # A tabix index can't hold a contig over 512 Mb; a CSI can, and is a
    # BCF's only kind.
    kinds = ["-c"] if compression == "bcf" else ["-t", "-c"]
    error = ""
    with tempfile.TemporaryDirectory(dir=vcf.parent, prefix=".wgse_index_") as folder:
        for kind in kinds:
            index = append_suffix(vcf, ".tbi" if kind == "-t" else ".csi")
            staged = Path(folder, index.name)
            done = run_command(
                ["bcftools", "index", "-f", kind, "-o", str(staged), str(vcf)],
                capture_output=True,
                check=False,
            )
            if done.returncode == 0:
                break
            error = (done.stderr or done.stdout or "").strip()
        else:
            order_hint = (
                " Run 'wgsextract vcf sort' to write a sorted, indexed copy."
                if is_tabix_order_error(error)
                else ""
            )
            raise WGSExtractError(f"Indexing {vcf.name} failed: {error}{order_hint}")

        def check_source() -> None:
            try:
                if file_generation(vcf) == generation:
                    return
            except FileNotFoundError:
                pass
            raise WGSExtractError(f"VCF changed while indexing {vcf}; retry.")

        with publication_lock(vcf, checkpoint=checkpoint):
            check_source()
            apply_source_read_mode(staged, vcf)
            # A reader could pick up the other kind, left from an older index.
            publish_output_set(
                {staged: index},
                retire=[old for old in owned if old.suffix != index.suffix],
                checkpoint=checkpoint,
                finalize=check_source,
            )
    current_result().add_output(index, "vcf_index")
    human_output(f"Indexed {vcf.name}: {index.name}")


def run_vcf_unindex(params: VcfUnindexParams) -> None:
    vcf = _input(params)
    removed = 0
    for index in _owned_index_files(vcf):
        if index.is_file():
            index.unlink()
            removed += 1
            logging.info(f"Deleted {index.name}")
    current_result().add_metrics(removed_indexes=removed)
    human_output(
        f"Deleted {removed} index file{'s' if removed != 1 else ''} of {vcf.name}."
    )


def _bgzf_output(vcf: Path, params: VcfCompressParams) -> Path:
    """The input's name (plus .gz when uncompressed) in the output folder; where
    that is the input itself, <stem>_bgzf.vcf.gz beside it."""
    if params.new_copy:
        return copy_destination(vcf)
    lower = vcf.name.lower()
    name = vcf.name if lower.endswith((".gz", ".bgz")) else f"{vcf.name}.gz"
    if params.output is None:
        folder = Path(params.outdir) if params.outdir else vcf.parent
        if (folder / name).resolve() == vcf.resolve():
            name = f"{input_stem(str(vcf))}_bgzf.vcf.gz"
    return Path(single_output_path(vcf, params.output, params.outdir, name))


def _bgzf_index_problem(error: Exception) -> str:
    cause = error.__cause__ or error
    if isinstance(cause, subprocess.CalledProcessError) and is_tabix_order_error(
        cause.stderr
    ):
        return UNSORTED_VCF
    if isinstance(error, MissingDependencyError):
        return "Tabix is required to index the compressed copy."
    return "Could not create an index for the compressed copy."


def run_vcf_bgzf(params: VcfCompressParams) -> None:
    verify_dependencies(["bgzip", "bcftools"])
    vcf = _input(params)
    generation = file_generation(vcf)
    params.preflight()
    compression = input_compression(str(vcf))
    if compression == "bgzf":
        raise UsageError(f"{vcf.name} is BGZF already.")
    if compression == "bcf":
        raise UsageError(f"{vcf.name} is a BCF, which is BGZF already.")
    final = _bgzf_output(vcf, params)
    final.parent.mkdir(parents=True, exist_ok=True)
    result = current_result()
    result.expect_output(str(final))

    with tempfile.TemporaryDirectory(
        dir=final.parent, prefix=".wgse_publish_"
    ) as staging:
        staged = Path(staging, "bgzf.vcf.gz")
        logging.info(f"Recompressing {vcf.name} as BGZF...")
        # bgzip keeps every byte of the VCF; only the compression changes.
        report(
            "step", "Compress variants", step="Compress variants", step_status="running"
        )
        with staged.open("wb") as out:
            if compression == "gzip":
                run_pipeline(
                    [["bgzip", "-dc", str(vcf)], ["bgzip", "-c"]],
                    stdout=out,
                    description="Recompress as BGZF",
                )
            else:
                run_command(["bgzip", "-c", str(vcf)], stdout=out)
        report(
            "step",
            "Compress variants",
            step="Compress variants",
            step_status="succeeded",
        )
        apply_source_read_mode(staged, vcf)
        if params.new_copy:
            if problem := copy_conflict(final):
                raise UsageError(problem)
            try:
                report(
                    "step",
                    "Index variants",
                    step="Index variants",
                    step_status="running",
                )
                ensure_vcf_indexed(staged, display_name=vcf.name)
                report(
                    "step",
                    "Index variants",
                    step="Index variants",
                    step_status="succeeded",
                )
            except (OSError, subprocess.SubprocessError, WGSExtractError) as error:
                raise WGSExtractError(
                    f"{_bgzf_index_problem(error)} No copy was published."
                ) from None
            if file_generation(vcf) != generation:
                raise WGSExtractError("The VCF changed while the copy was being made.")
            outputs, _ = indexed_vcf_publication(staged, final)
            try:
                publish_new_output_set(outputs)
            except FileExistsError as error:
                raise UsageError(
                    "The compressed copy or its index already exists and wasn't replaced."
                ) from error
            result.add_output(final, "bgzf_vcf", sources=[vcf], no_overwrite=True)
            result.add_output(next(iter(outputs.values())), "bgzf_vcf_index")
            human_output(f"Wrote {final} (BGZF, indexed).")
            return
        # A shared short index name is refused here, not downgraded below.
        stale = _owned_index_files(final)
        try:
            ensure_vcf_indexed(staged, display_name=vcf.name)
            failure = None
        except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
            failure = e
        index: Path | None = None
        if failure is None:
            index = publish_indexed_vcf(staged, final)
        else:
            # Still BGZF, but unsorted (say). An index left from an earlier
            # output would describe other offsets.
            for old in stale:
                old.unlink(missing_ok=True)
            move_file(staged, final)
            warn(
                "vcf_bgzf_unindexed",
                f"{final.name} is BGZF but has no index. {_bgzf_index_problem(failure)}",
            )

    result.add_output(final, "bgzf_vcf")
    if index is not None:
        result.add_output(index, "bgzf_vcf_index")
    human_output(f"Wrote {final} (BGZF{', indexed' if index is not None else ''}).")


_SORT_OUTPUT_EXTS = (".vcf.gz", ".vcf.bgz", ".gvcf.gz", ".gvcf.bgz")


def _sort_output(vcf: Path, params: VcfSortParams) -> Path:
    default = sort_destination(vcf)
    if params.new_copy:
        return default
    target = Path(single_output_path(vcf, params.output, params.outdir, default.name))
    if not target.name.lower().endswith(_SORT_OUTPUT_EXTS):
        raise UsageError(
            f"--output {target} must end in .vcf.gz (or .gvcf.gz): it is BGZF VCF."
        )
    return target


def _vcf_record_count(indexed: Path) -> int:
    with tool_directory(indexed.parent) as cwd:
        records = run_command(
            ["bcftools", "index", "-n", indexed.name if cwd else str(indexed)],
            capture_output=True,
            cwd=cwd,
        ).stdout
    return int(records.strip() or 0)


def _is_missing_header_error(detail: str) -> bool:
    return (
        "is not defined in the header" in detail
        or "Could not add dummy header for" in detail
    )


@contextmanager
def _sort_input(vcf: Path, cwd: str | None) -> Iterator[tuple[str, IO[bytes] | None]]:
    """The input argument and stdin: with ``cwd``, bcftools reads an open file
    because it may be unable to open the VCF by name."""
    if cwd is None:
        yield str(vcf), None
    else:
        with vcf.open("rb") as stream:
            yield "-", stream


@contextmanager
def _sort_target(
    staged: Path, cwd: str | None
) -> Iterator[tuple[list[str], IO[bytes] | None]]:
    """The output arguments and stdout, for the same reason."""
    if cwd is None:
        yield ["-o", str(staged)], None
    else:
        with staged.open("wb") as stream:
            yield [], stream


def _sort_with_declared_header(
    vcf: Path,
    staged: Path,
    work: Path,
    sort_mem: str,
    threads: list[str],
    cwd: str | None,
) -> bool:
    """Declare missing contigs/tags using ``vcf repair``'s header planner and
    stream the reheadered VCF through ``bcftools sort``."""
    with _sort_input(vcf, cwd) as (name, stdin):
        header = run_command(
            ["bcftools", "view", "-h", "--no-version", name],
            capture_output=True,
            stdin=stdin,
        ).stdout
    with _sort_input(vcf, cwd) as (_, stdin):
        scan = scan_records(str(vcf), work, stdin=stdin)
    plan = plan_header(header, scan, None, declared_by="vcf sort")
    if not plan.changed:
        return False
    staged.unlink(missing_ok=True)
    header_file = work / "header.vcf"
    header_file.write_text(plan.text, encoding="utf-8", newline="\n")
    logging.info(
        "Declaring missing VCF header entries for %s before sorting...", vcf.name
    )
    with (
        _sort_input(vcf, cwd) as (name, stdin),
        _sort_target(staged, cwd) as (output, stdout),
    ):
        run_pipeline(
            [
                ["bcftools", "view", "--no-version", "-Ov", name],
                [
                    "bcftools",
                    "reheader",
                    "-h",
                    header_file.name if cwd else str(header_file),
                    "-",
                ],
                [
                    "bcftools",
                    "sort",
                    "-m",
                    sort_mem,
                    *threads,
                    "-T",
                    "sort_repaired" if cwd else str(work / "sort_repaired"),
                    "-Oz",
                    *output,
                    "-",
                ],
            ],
            stdin=stdin,
            stdout=stdout,
            cwd=cwd,
            description=f"Sorting {vcf.name} with declared header lines",
            cancel_event=cancel_event(),
            stderr_dir=work,
        )
    if plan.declared_contigs:
        warn(
            "vcf_sort_contigs_declared",
            f"Declared {len(plan.declared_contigs)} contig(s) the records use but "
            "the header did not.",
            contigs=len(plan.declared_contigs),
        )
    if plan.declared_tags:
        warn(
            "vcf_sort_ids_declared",
            f"Declared {len(plan.declared_tags)} ID(s) the records use without a "
            "header line.",
            ids=len(plan.declared_tags),
        )
    return True


def run_vcf_sort(params: VcfSortParams) -> None:
    verify_dependencies(["bcftools", "tabix"])
    vcf = _input(params)
    generation = file_generation(vcf)
    params.preflight()
    compression = input_compression(str(vcf))
    if compression in ("bgzf", "bcf") and (
        problem := variant_end_problem(vcf, vcf=compression != "bcf")
    ):
        raise UsageError(problem.message)
    final = _sort_output(vcf, params)
    sort_mem = vcf_sort_memory(params.memory)
    threads = bcftools_sort_threads(
        ["--threads", get_resource_threads(params.threads, stage="sort")]
    )
    final.parent.mkdir(parents=True, exist_ok=True)
    result = current_result()
    result.expect_output(str(final))

    with (
        scratch_directory(final.parent, ".wgse_vcf_sort_") as work_dir,
        tempfile.TemporaryDirectory(
            dir=final.parent, prefix=".wgse_publish_"
        ) as staging,
        tool_directory(
            Path(work_dir),
            always=tool_cannot_open(vcf)
            or tool_cannot_open(Path(staging, "sorted.vcf.gz")),
        ) as cwd,
    ):
        staged = Path(staging, "sorted.vcf.gz")
        temp_prefix = Path(work_dir, "sort")
        logging.info(f"Sorting {vcf.name} by coordinate position...")
        report("step", "Sort variants", step="Sort variants", step_status="running")
        try:
            with (
                _sort_input(vcf, cwd) as (name, stdin),
                _sort_target(staged, cwd) as (output, stdout),
            ):
                run_command(
                    [
                        "bcftools",
                        "sort",
                        "-m",
                        sort_mem,
                        *threads,
                        "-T",
                        temp_prefix.name if cwd else str(temp_prefix),
                        "-Oz",
                        *output,
                        name,
                    ],
                    capture_output=True,
                    stdin=stdin,
                    stdout=stdout,
                    cwd=cwd,
                )
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or error.stdout or "").strip()
            if not (
                _is_missing_header_error(detail)
                and _sort_with_declared_header(
                    vcf, staged, Path(work_dir), sort_mem, threads, cwd
                )
            ):
                raise WGSExtractError(
                    f"Sorting {vcf.name} failed{f': {detail}' if detail else '.'}"
                ) from None
        report("step", "Sort variants", step="Sort variants", step_status="succeeded")
        apply_source_read_mode(staged, vcf)

        if params.new_copy:
            if conflict := sort_conflict(final):
                raise UsageError(conflict)
            report(
                "step", "Index variants", step="Index variants", step_status="running"
            )
            ensure_vcf_indexed(staged, display_name=vcf.name)
            records = _vcf_record_count(staged)
            report(
                "step",
                "Index variants",
                step="Index variants",
                step_status="succeeded",
            )
            if file_generation(vcf) != generation:
                raise WGSExtractError(
                    "The VCF changed while the sorted copy was being made."
                )
            outputs, _ = indexed_vcf_publication(staged, final)
            try:
                publish_new_output_set(outputs)
            except FileExistsError as error:
                raise UsageError(
                    "The sorted copy or its index already exists and wasn't replaced."
                ) from error
            index_path = next(iter(outputs.values()))
            result.add_output(
                final,
                "sorted_vcf",
                sources=[vcf],
                no_overwrite=True,
                metrics={"records": records},
            )
            result.add_output(index_path, "sorted_vcf_index")
            human_output(
                f"Wrote {final} (sorted, BGZF, indexed; {records:,} variant records)."
            )
            return

        counted: list[int] = []

        def count(indexed: Path) -> None:
            counted.append(_vcf_record_count(indexed))

        report("step", "Index variants", step="Index variants", step_status="running")
        final_index = publish_indexed_vcf(staged, final, count)
        report("step", "Index variants", step="Index variants", step_status="succeeded")

    result.add_output(final, "sorted_vcf", metrics={"records": counted[0]})
    result.add_output(final_index, "sorted_vcf_index")
    human_output(
        f"Wrote {final} (sorted, BGZF, indexed; {counted[0]:,} variant records)."
    )


# gVCF suffixes whose plain-VCF name drops the "g".
_GVCF_SUFFIXES = (".g.vcf.gz", ".g.vcf.bgz", ".gvcf.gz", ".g.vcf", ".gvcf", ".g.bcf")


def _default_name(vcf: Path) -> str:
    """sample.g.vcf.gz gives sample.vcf.gz; other names <stem>_variants.vcf.gz."""
    for suffix in _GVCF_SUFFIXES:
        if vcf.name.lower().endswith(suffix):
            return vcf.name[: -len(suffix)] + ".vcf.gz"
    return f"{input_stem(str(vcf))}_variants.vcf.gz"


def _is_gvcf_header_line(line: str, keep_end: bool) -> bool:
    """Header lines that describe reference blocks, which the VCF no longer
    has; END's definition stays while symbolic calls still use it."""
    if line.startswith("##INFO=<ID=END,"):
        return not keep_end
    return line.startswith(
        (
            "##GVCFBlock",
            f"##{HEADER_KEY}=",
            "##ALT=<ID=NON_REF,",
            "##ALT=<ID=*,",
            "##ALT=<ID=X,",
        )
    )


def _has_symbolic_call(vcf: Path) -> bool:
    """Whether any record still has a symbolic ALT (<DEL>, <DUP>, ...), whose
    END gives its span."""
    proc = popen(
        ["bcftools", "view", "-H", "-i", 'ALT~"<"', str(vcf)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert proc.stdout is not None
    try:
        return bool(proc.stdout.readline())
    finally:
        proc.kill()
        proc.wait()


def run_vcf_convert(params: VcfConvertParams) -> None:
    if params.to != "vcf":
        raise UsageError(f"Unsupported --to format: {params.to}")
    verify_dependencies(["bcftools", "tabix"])
    vcf = _input(params)
    header = run_command(
        ["bcftools", "view", "-h", "--no-version", str(vcf)], capture_output=True
    ).stdout
    if not is_gvcf(str(vcf), header):
        raise UsageError(
            f"{vcf.name} is not a gVCF: it has no reference blocks to drop."
        )
    output = single_output_path(vcf, params.output, params.outdir, _default_name(vcf))
    if not output.lower().endswith((".vcf.gz", ".vcf.bgz")):
        raise UsageError(f"--output {output} must end in .vcf.gz: it is BGZF VCF.")
    final = Path(output)
    final.parent.mkdir(parents=True, exist_ok=True)
    result = current_result()
    result.expect_output(output)

    with (
        scratch_directory(final.parent, ".wgse_vcf_convert_") as work_dir,
        tempfile.TemporaryDirectory(
            dir=final.parent, prefix=".wgse_publish_"
        ) as staging,
    ):
        work = Path(work_dir)
        calls = work / "calls.bcf"
        trimmed = work / "trimmed.vcf.gz"
        logging.info(f"Writing the variant calls of {vcf.name}...")
        run_pipeline(
            [
                # Alleles no genotype carries go: <NON_REF>, <*>, and the ALT
                # of a reference block or a no-call, leaving it ".".
                ["bcftools", "view", "--no-version", "-a", "-Ou", str(vcf)],
                ["bcftools", "view", "--no-version", "-e", 'ALT="."']
                + ["-Ob", "-o", str(calls), "-"],
            ],
            description="gVCF to VCF",
        )
        # END marked the blocks' spans; a symbolic call's span needs it still.
        keep_end = _has_symbolic_call(calls)
        drop_end = [] if keep_end else ["annotate", "-x", "INFO/END"]
        run_command(
            ["bcftools", *(drop_end or ["view"]), "--no-version"]
            + ["-Oz", "-o", str(trimmed), str(calls)]
        )
        lines = run_command(
            ["bcftools", "view", "-h", "--no-version", str(trimmed)],
            capture_output=True,
        ).stdout.splitlines()
        new_header = work / "header.vcf"
        new_header.write_text(
            "\n".join(
                line for line in lines if not _is_gvcf_header_line(line, keep_end)
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        staged = Path(staging, "variants.vcf.gz")
        run_command(
            ["bcftools", "reheader", "-h", str(new_header)]
            + ["-o", str(staged), str(trimmed)]
        )
        counted: list[int] = []

        def count(indexed: Path) -> None:
            records = run_command(
                ["bcftools", "index", "-n", str(indexed)], capture_output=True
            ).stdout
            counted.append(int(records.strip() or 0))

        final_index = publish_indexed_vcf(staged, final, count)

    result.add_output(final, "variant_vcf", metrics={"records": counted[0]})
    result.add_output(final_index, "variant_vcf_index")
    human_output(f"Wrote {final}: {counted[0]:,} variant records.")


cmd_vcf_index = vcf_input_handler(VcfIndexParams, run_vcf_index)
cmd_vcf_unindex = vcf_input_handler(VcfUnindexParams, run_vcf_unindex)
cmd_vcf_bgzf = vcf_input_handler(VcfCompressParams, run_vcf_bgzf)
cmd_vcf_sort = vcf_input_handler(VcfSortParams, run_vcf_sort)
cmd_vcf_convert = vcf_input_handler(VcfConvertParams, run_vcf_convert)
