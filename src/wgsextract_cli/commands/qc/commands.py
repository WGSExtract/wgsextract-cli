import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from os import fspath
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.qc import (
    FastpParams,
    FastqcParams,
    MultiqcParams,
    QcVcfParams,
)
from wgsextract_cli.commands._messages.qc import LOG_MESSAGES
from wgsextract_cli.commands.qc.fastp_publication import FastpPublication
from wgsextract_cli.commands.qc.vcf_tools import run_granite_qc, run_variantqc
from wgsextract_cli.commands.reads.align import reads_stem
from wgsextract_cli.commands.vcf.inputs import vcf_input_handler
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.dependency_checks import (
    _optional_pixi_env,
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.genome_library import pair_stem
from wgsextract_cli.core.imputed_vcf import describe, imputation_info
from wgsextract_cli.core.paths import absolute_path, java_local_path
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.pixi_tools import pixi_run_install_stamp
from wgsextract_cli.core.process_registry import launch_program
from wgsextract_cli.core.read_pair_inputs import validate_read_pair_inputs
from wgsextract_cli.core.results import Scalar, current_result, warn
from wgsextract_cli.core.temp_directory import (
    link_new_file,
    move_file,
    scratch_parent,
)
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import (
    WGSExtractError,
    get_resource_threads,
    run_command,
)

from .._extract_helpers import cleanup_files

# The MultiQC modules `qc multiqc` runs: FastQC reports, `bcftools stats` from
# `qc vcf`, and custom content (the WGS Extract metrics).
MULTIQC_MODULES = ("fastqc", "bcftools", "custom_content")
_OPTIONAL_MULTIQC_FLAGS = ("--no-version-check", "--no-ai")
_MULTIQC_FLAGS_CACHE: dict[
    tuple[str, ...], tuple[tuple[object, ...], tuple[str, ...]]
] = {}


def _multiqc_fingerprint(parts: list[str]) -> tuple[object, ...] | None:
    executable = Path(shutil.which(parts[0]) or parts[0])
    optional_env = _optional_pixi_env(parts)
    install_stamp = None
    if optional_env:
        install_stamp = pixi_run_install_stamp(parts, optional_env)
        if install_stamp is None:
            return None
    return (
        executable,
        file_stamp(executable),
        install_stamp,
        *((arg, file_stamp(Path(arg))) for arg in parts[1:] if Path(arg).is_absolute()),
    )


def _supported_multiqc_flags(tool_cmd: str | None) -> tuple[str, ...]:
    """Return optional offline flags accepted by the resolved MultiQC binary.

    Older MultiQC versions (for example v1.15) do not recognize
    ``--no-version-check`` or ``--no-ai`` even though they honor
    ``no_version_check: true`` via ``--cl-config``. When no concrete binary can
    be probed (for example in stubbed unit tests), keep all optional flags.
    """
    if not tool_cmd:
        return _OPTIONAL_MULTIQC_FLAGS
    parts = _tool_command_parts(tool_cmd)
    key = tuple(parts)
    fingerprint = _multiqc_fingerprint(parts)
    if fingerprint is not None:
        cached = _MULTIQC_FLAGS_CACHE.get(key)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
    try:
        res = launch_program(
            subprocess.run,
            [*parts, "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return _OPTIONAL_MULTIQC_FLAGS
    combined = f"{res.stdout}\n{res.stderr}"
    if res.returncode != 0 or "--no-megaqc-upload" not in combined:
        return _OPTIONAL_MULTIQC_FLAGS
    supported = tuple(flag for flag in _OPTIONAL_MULTIQC_FLAGS if flag in combined)
    if fingerprint is not None:
        _MULTIQC_FLAGS_CACHE[key] = (fingerprint, supported)
    return supported


def run_fastp(
    params: FastpParams,
    *,
    explicit_read_pair: bool = False,
    saved_read_pair: bool = False,
    publication: FastpPublication | None = None,
) -> None:
    validate_read_pair_inputs(params.COMMAND, params.r1, params.r2)
    assert params.r1  # FastpParams requires it
    r1 = fspath(params.r1)
    r2 = fspath(params.r2) if params.r2 else None

    from wgsextract_cli.core.variant_files import verify_paths_exist

    paths = {"--r1": r1}
    if r2:
        paths["--r2"] = r2
    verify_paths_exist(paths)
    current_result().add_input(r1, "fastq_r1")
    current_result().add_input(r2, "fastq_r2")

    verify_dependencies(["fastp"])
    log_dependency_info(["fastp"])

    threads = get_resource_threads(params.threads)
    outdir = fspath(params.outdir) if params.outdir else str(absolute_path(r1).parent)

    logging.debug(f"Input file (R1): {str(absolute_path(r1))}")
    if r2:
        logging.debug(f"Input file (R2): {str(absolute_path(r2))}")
    from wgsextract_cli.core.output_location import reports_dir_for

    logging.debug(f"Output directory: {str(absolute_path(outdir))}")
    outdir_path = Path(outdir)
    outdir_existed = outdir_path.exists()
    report_dir = reports_dir_for(outdir)
    report_dir_existed = report_dir.exists()
    outdir_path.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)

    base_name = fastp_stem(
        r1, r2, explicit_read_pair=explicit_read_pair, saved_read_pair=saved_read_pair
    )
    out_r1 = str(Path(outdir, f"{base_name}_fp_1.fastq.gz"))
    out_json = str(report_dir / f"{base_name}_fastp.json")
    out_html = str(report_dir / f"{base_name}_fastp.html")

    outputs = {"-o": out_r1, "-j": out_json, "-h": out_html}
    if r2:
        out_r2 = str(Path(outdir, f"{base_name}_fp_2.fastq.gz"))
        outputs["-O"] = out_r2

    logging.info(LOG_MESSAGES["running_fastp"].format(input=r1))
    try:
        workspace = (
            contextlib.nullcontext(
                publication.prepare(outdir, [r1, *([r2] if r2 else [])])
            )
            if publication is not None
            else tempfile.TemporaryDirectory(
                prefix="wgse_fastp_", dir=scratch_parent(outdir)
            )
        )
        with workspace as work:
            cmd = ["fastp", "--thread", threads, "-i", r1]
            if r2:
                cmd.extend(["-I", r2])
            staged = {
                flag: Path(work, Path(path).name) for flag, path in outputs.items()
            }
            for flag, path in staged.items():
                cmd.extend([flag, str(path)])
            run_command(cmd)
            # fastp exits 0 on a file that isn't FASTQ, reporting no reads.
            summary = _fastp_summary(str(staged["-j"]))
            if not summary:
                raise WGSExtractError("fastp did not report a valid read count.")
            if summary["reads_before_filtering"] == 0:
                raise WGSExtractError(
                    f"fastp found no reads in {r1}: is it a FASTQ file?"
                )
            for flag, path in staged.items():
                needs_content = (
                    flag in {"-j", "-h"} or summary["reads_after_filtering"] > 0
                )
                if not path.is_file() or (needs_content and not path.stat().st_size):
                    raise WGSExtractError(f"fastp produced no output for {path.name}.")
            if publication is not None:
                # R1 is the shared lock key for paired and single-ended calls.
                publication.files = {
                    staged[flag]: Path(outputs[flag])
                    for flag in (*[flag for flag in staged if flag != "-o"], "-o")
                }
            else:
                for flag, path in staged.items():
                    move_file(path, outputs[flag])
    except BaseException as e:
        if not report_dir_existed:
            with contextlib.suppress(OSError):
                report_dir.rmdir()
        if not outdir_existed:
            with contextlib.suppress(OSError):
                outdir_path.rmdir()
        if isinstance(e, (OSError, subprocess.SubprocessError)):
            raise WGSExtractError(f"fastp failed: {e}") from e
        raise
    result = current_result()
    result.add_output(out_r1, "trimmed_fastq_r1")
    if r2:
        result.add_output(out_r2, "trimmed_fastq_r2")
    result.add_output(out_json, "fastp_report_json")
    result.add_output(out_html, "fastp_report_html")
    result.set_manifest_stem(Path(outdir, f"{base_name}_fastp"))
    result.add_metrics(**summary)


def fastp_stem(
    r1: str,
    r2: str | None,
    *,
    explicit_read_pair: bool = False,
    saved_read_pair: bool = False,
) -> str:
    """The name qc fastp gives its outputs: the reads' stem, without the mate
    marker when both mates' outputs share it."""
    return (
        pair_stem(
            reads_stem(r1),
            r1,
            r2,
            explicit_read_pair=explicit_read_pair,
            saved_read_pair=saved_read_pair,
        )
        if r2
        else reads_stem(r1)
    )


def _fastp_summary(report: str) -> dict[str, int | float]:
    """Read counts and rates from a fastp JSON report; empty if unreadable."""
    try:
        text = Path(report).read_text(encoding="utf-8", errors="surrogateescape")
        try:
            document = json.loads(text)
            # A byte filename may parse as a surrogate but must be escaped on disk.
            text.encode("utf-8")
        except (json.JSONDecodeError, UnicodeEncodeError):
            # Unpatched fastp writes the final command field without JSON escaping.
            # Repair only that complete field, then validate the whole document again.
            command = re.search(r'(?m)^\t"command": "(.*)"\r?\n\}\s*$', text, re.DOTALL)
            if command is None:
                return {}
            text = (
                text[: command.start(1)]
                + json.dumps(command[1])[1:-1]
                + text[command.end(1) :]
            )
            document = json.loads(text)
            Path(report).write_text(text, encoding="utf-8", newline="\n")
        before = document["summary"]["before_filtering"]
        after = document["summary"]["after_filtering"]
        count = before["total_reads"]
        if type(count) is not int or count < 0:
            return {}
        summary: dict[str, int | float] = {
            "reads_before_filtering": count,
            "reads_after_filtering": int(after["total_reads"]),
            "q30_rate_after_filtering": float(after["q30_rate"]),
        }
        duplication = document.get("duplication", {}).get("rate")
        if duplication is not None:
            summary["duplication_rate"] = float(duplication)
        return summary
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return {}


def _check_fastqc_report_collisions(input_paths: list[str], outdir: str) -> None:
    seen_reports: dict[str, str] = {}
    for path in input_paths:
        stem = fastqc_stem(path)
        for name in (stem + ".html", stem + ".zip"):
            key = name.casefold()
            if key in seen_reports:
                raise WGSExtractError(
                    f"FastQC inputs {seen_reports[key]} and {path} would both write "
                    f"{name} in {outdir}; rename one input or run FastQC separately."
                )
            seen_reports[key] = path


def run_fastqc(params: FastqcParams) -> None:
    input_path = fspath(params.input)
    r2 = fspath(params.r2) if params.r2 else None

    from wgsextract_cli.core.variant_files import verify_paths_exist

    verify_paths_exist({"--input": input_path, **({"--r2": r2} if r2 else {})})
    from wgsextract_cli.core.output_location import reports_dir_for

    outdir = (
        fspath(params.outdir)
        if params.outdir
        else str(absolute_path(input_path).parent)
    )
    report_dir = reports_dir_for(outdir)
    inputs = [input_path, r2] if r2 else [input_path]
    _check_fastqc_report_collisions(inputs, str(report_dir))
    multiqc = bool(r2 and params.multiqc)
    tools = ["fastqc", *(["multiqc"] if multiqc else [])]
    verify_dependencies(tools)
    log_dependency_info(tools)

    threads = get_resource_threads(params.threads)

    logging.debug(f"Input file: {str(absolute_path(input_path))}")
    logging.debug(f"Output directory: {str(absolute_path(report_dir))}")
    outdir_path = Path(outdir)
    outdir_existed = outdir_path.exists()
    report_dir_existed = report_dir.exists()
    report_dir.mkdir(parents=True, exist_ok=True)

    if r2:
        current_result().add_input(r2, "fastq_r2")
    try:
        summaries = _fastqc_reports(inputs, str(report_dir), threads)
    except BaseException:
        if not report_dir_existed:
            with contextlib.suppress(OSError):
                report_dir.rmdir()
        if not outdir_existed:
            with contextlib.suppress(OSError):
                outdir_path.rmdir()
        raise
    current_result().add_metrics(**summaries[0])
    if r2:
        current_result().add_metrics(**{f"r2_{k}": v for k, v in summaries[1].items()})
    if multiqc:
        _multiqc_report(MultiqcParams(input=report_dir, outdir=report_dir, force=True))


def _fastqc_reports(
    input_paths: list[str], outdir: str, threads: str
) -> list[dict[str, int]]:
    """Run FastQC on one or more files in a single JVM into outdir."""
    _check_fastqc_report_collisions(input_paths, outdir)
    for path in input_paths:
        logging.info(LOG_MESSAGES["running_fastqc"].format(input=path))
    expected = [
        (path, (fastqc_stem(path) + ".html", fastqc_stem(path) + ".zip"))
        for path in input_paths
    ]
    # Staged so a run that writes nothing can't pass with a previous run's reports.
    with tempfile.TemporaryDirectory(
        prefix=".fastqc_", dir=scratch_parent(outdir)
    ) as work:
        try:
            run_command(
                [
                    "fastqc",
                    "-t",
                    threads,
                    "--outdir",
                    java_local_path(work),
                    *(java_local_path(path) for path in input_paths),
                ]
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise WGSExtractError(f"FastQC failed: {e}") from e
        for path, names in expected:
            if not all(Path(work, name).is_file() for name in names):
                raise WGSExtractError(f"FastQC wrote no report for {path}.")
        for _path, names in expected:
            for name in names:
                move_file(Path(work, name), Path(outdir, name))
    result = current_result()
    summaries: list[dict[str, int]] = []
    for path, names in expected:
        report_html, report_zip = (Path(outdir, name) for name in names)
        result.add_output(report_html, "fastqc_report_html")
        result.add_output(report_zip, "fastqc_report_zip")
        summary = _fastqc_summary(report_zip)
        if summary.get("total_sequences") == 0:
            warn(
                "no_reads",
                f"{path} has no reads, so the FastQC report is empty.",
                path=path,
            )
        summaries.append(summary)
    return summaries


def fastqc_stem(path: str) -> str:
    """FastQC's report name for an input: its name minus the extensions FastQC
    strips, plus ``_fastqc``."""
    name = Path(path).name
    for ext in (".gz", ".bz2", ".txt", ".fastq", ".fq", ".csfastq", ".sam", ".bam"):
        name = name.removesuffix(ext)
    return name + "_fastqc"


def _fastqc_summary(report_zip: Path) -> dict[str, int]:
    """Module PASS/WARN/FAIL counts and total sequences from a FastQC zip."""
    import zipfile

    try:
        with zipfile.ZipFile(report_zip) as archive:
            folder = report_zip.stem
            summary = archive.read(f"{folder}/summary.txt").decode()
            data = archive.read(f"{folder}/fastqc_data.txt").decode()
    except (OSError, KeyError, zipfile.BadZipFile):
        return {}
    statuses = [line.split("\t", 1)[0] for line in summary.splitlines() if line]
    metrics = {
        f"modules_{status.lower()}": statuses.count(status)
        for status in ("PASS", "WARN", "FAIL")
    }
    for line in data.splitlines():
        if line.startswith("Total Sequences\t"):
            metrics["total_sequences"] = int(line.split("\t")[1])
            break
    return metrics


def _multiqc_metrics(params: MultiqcParams) -> None:
    """Write MultiQC custom-content files from result manifests (no MultiQC
    needed)."""
    from wgsextract_cli.core import multiqc
    from wgsextract_cli.core.results import human_output

    source = absolute_path(params.input)
    if not source.is_file() and not source.is_dir():
        raise WGSExtractError(
            f"--input must be an existing file or directory: {source}."
        )
    from wgsextract_cli.core.output_location import reports_dir_for

    outdir = reports_dir_for(
        absolute_path(params.outdir)
        if params.outdir
        else (source if source.is_dir() else source.parent)
    )
    found = multiqc.find_documents(source)
    if not found:
        raise WGSExtractError(
            f"No WGS Extract result manifests (*.manifest.json or saved --json "
            f"output) found in {source}."
        )
    files = multiqc.custom_content(document for _path, document in found)
    if not files:
        raise WGSExtractError(
            f"None of the {len(found)} result manifests in {source} has metrics "
            "MultiQC can show (info, lineage, microarray or variant calling)."
        )
    try:
        written = multiqc.write_custom_content(files, outdir)
    except OSError as e:
        raise WGSExtractError(f"Could not write MultiQC metrics: {e}") from e

    result = current_result()
    result.set_manifest_stem(outdir / "wgsextract_mqc")
    for path, _document in found:
        result.add_input(path, "result_manifest")
    for path in written:
        result.add_output(path, "multiqc_custom_content")
    samples = {
        sample for content in files.values() for sample in content.get("data", {})
    }
    result.add_metrics(manifests=len(found), samples=len(samples), files=len(written))
    for path in written:
        human_output(path)
    logging.info(
        f"Wrote {len(written)} MultiQC custom-content files for {len(samples)} "
        f"samples from {len(found)} result manifests."
    )


def run_multiqc(params: MultiqcParams) -> None:
    if params.metrics_only:
        # --metrics-only always refreshes wgsextract_*_mqc.json; --force is a no-op.
        _multiqc_metrics(params)
        return
    current_result().add_metrics(manifests=_multiqc_report(params))


def _multiqc_report(params: MultiqcParams) -> int:
    """Write the report (output role ``multiqc_report``); the number of result
    manifests it shows."""
    source = absolute_path(params.input)
    if not source.is_file() and not source.is_dir():
        raise WGSExtractError(
            f"--input must be an existing file or directory: {source}."
        )
    from wgsextract_cli.core.output_location import reports_dir_for

    outdir = reports_dir_for(
        absolute_path(params.outdir)
        if params.outdir
        else (source if source.is_dir() else source.parent)
    )
    report = outdir / "multiqc_report.html"
    exists = report.exists() or report.is_symlink()
    if exists and not params.force:
        raise WGSExtractError(
            f"Report already exists: {report}. Choose another --outdir or use --force."
        )
    if exists and not report.is_file():
        raise WGSExtractError(f"Report path is not a file: {report}.")

    verify_dependencies(["multiqc"])
    log_dependency_info(["multiqc"])
    from wgsextract_cli.core import multiqc

    documents = [document for _path, document in multiqc.find_documents(source)]
    try:
        outdir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=".multiqc_", dir=scratch_parent(outdir)
        ) as work:
            metrics = Path(work, "wgsextract_metrics")
            multiqc.write_custom_content(multiqc.custom_content(documents), metrics)
            # Home-directory MultiQC configuration can otherwise enable version
            # checks or AI uploads; setting no_version_check here also keeps
            # older MultiQC releases (e.g. v1.15) offline without CLI flags.
            config = json.dumps(
                {
                    "ai_summary": False,
                    "ai_summary_full": False,
                    "no_version_check": True,
                    "output_fn_name": report.name,
                }
            )
            multiqc_cmd = get_tool_path("multiqc")
            extra_flags = _supported_multiqc_flags(multiqc_cmd)
            multiqc_argv = (
                _tool_command_parts(multiqc_cmd) if multiqc_cmd else ["multiqc"]
            )
            run_command(
                [
                    *multiqc_argv,
                    *(
                        arg
                        for module in MULTIQC_MODULES
                        for arg in ("--module", module)
                    ),
                    "--no-data-dir",
                    "--no-megaqc-upload",
                    *extra_flags,
                    "--cl-config",
                    config,
                    "--filename",
                    report.name,
                    "--outdir",
                    work,
                    str(source),
                    str(metrics),
                ],
                cwd=work,
                env={**os.environ, "TMPDIR": work},
            )
            staged = Path(work, report.name)
            if not staged.is_file() or staged.stat().st_size == 0:
                raise WGSExtractError(
                    f"MultiQC failed: it produced no report, finding no FastQC "
                    f"reports, bcftools stats or WGS Extract result manifests in "
                    f"{source}."
                )
            if params.force:
                move_file(staged, report, locked=True)
            else:
                try:
                    link_new_file(staged, report)
                except FileExistsError as e:
                    raise WGSExtractError(
                        f"Report already exists: {report}. Choose another --outdir or use --force."
                    ) from e
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"MultiQC failed: {e}") from e
    current_result().add_output(report, "multiqc_report")
    logging.info("MultiQC report: %s", report)
    return len(documents)


def run_vcf_qc(params: QcVcfParams) -> None:
    if params.engine == "variantqc":
        return run_variantqc(params)
    if params.engine == "granite":
        return run_granite_qc(params)
    return _run_bcftools_stats(params)


def _run_bcftools_stats(params: QcVcfParams) -> None:
    selected = params.vcf_input or params.input
    assert selected  # QcVcfParams requires one
    input_file = fspath(selected)

    from wgsextract_cli.core.variant_files import verify_paths_exist

    verify_paths_exist({"--input": input_file})
    current_result().add_input(input_file, "vcf_input" if params.vcf_input else "input")

    verify_dependencies(["bcftools"])
    log_dependency_info(["bcftools"])

    logging.debug(f"Input file: {str(absolute_path(input_file))}")

    outdir = (
        fspath(params.outdir)
        if params.outdir
        else str(absolute_path(input_file).parent)
    )
    logging.debug(f"Output directory: {str(absolute_path(outdir))}")
    Path(outdir).mkdir(parents=True, exist_ok=True)
    base_name = Path(input_file).name
    out_stats = str(Path(outdir, f"{base_name}.vcfstats.txt"))

    logging.info(LOG_MESSAGES["vcf_stats"].format(input=input_file, output=out_stats))
    try:
        with (
            cleanup_files(on_failure=[out_stats]),
            open(out_stats, "w", encoding="utf-8", newline="\n") as f,
        ):
            run_command(["bcftools", "stats", input_file], stdout=f)
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"VCF stats failed: {e}") from e
    stats: dict[str, Scalar] = dict(bcftools_stats_summary(out_stats))
    header = run_command(["bcftools", "view", "-h", input_file], capture_output=True)
    imputed = imputation_info(header.stdout.splitlines())
    if imputed is not None:
        stats["imputed_by"] = imputed.get("Tool", "unknown")
        warn(
            "imputed_vcf",
            f"{Path(input_file).name} is {describe(imputed)}: its genotypes are "
            "predicted from a reference panel, not read from this sample's DNA, "
            "and rare variants in it are unreliable.",
            tool=imputed.get("Tool"),
            panel=imputed.get("Panel"),
        )
    current_result().add_output(out_stats, "vcf_stats", metrics=stats)
    current_result().add_metrics(**stats)


# bcftools stats "SN" keys -> metric names.
_STATS_KEYS = {
    "number of samples:": "samples",
    "number of records:": "records",
    "number of SNPs:": "snps",
    "number of MNPs:": "mnps",
    "number of indels:": "indels",
    "number of multiallelic sites:": "multiallelic_sites",
}


def bcftools_stats_summary(path: str) -> dict[str, int | float]:
    """Counts and Ts/Tv for all records (id 0) from a bcftools stats file."""
    metrics: dict[str, int | float] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            fields = line.rstrip("\n").split("\t")
            if fields[0] == "SN" and len(fields) >= 4 and fields[1] == "0":
                if key := _STATS_KEYS.get(fields[2]):
                    metrics[key] = int(fields[3])
            elif fields[0] == "TSTV" and len(fields) >= 5 and fields[1] == "0":
                metrics["ts_tv"] = float(fields[4])
    return metrics


cmd_fastp = cli_handler(
    FastpParams,
    run_fastp,
    explicit_read_pair="_explicit_read_pair",
    saved_read_pair="_saved_read_pair",
)
cmd_fastqc = cli_handler(FastqcParams, run_fastqc)
cmd_multiqc = cli_handler(MultiqcParams, run_multiqc)
cmd_vcf_qc = vcf_input_handler(QcVcfParams, run_vcf_qc)
