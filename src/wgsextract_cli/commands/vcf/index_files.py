"""``vcf index``, ``vcf unindex`` and ``vcf gvcf-to-vcf``: a VCF's index, and a
regular VCF of a gVCF's variant calls."""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from wgsextract_cli.api.vcf import VcfGvcfToVcfParams, VcfIndexParams, VcfUnindexParams
from wgsextract_cli.commands.qc._relate_vcf import is_gvcf
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.output_location import single_output_path
from wgsextract_cli.core.paths import append_suffix
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.reference_evidence_records import HEADER_KEY
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.temp_directory import scratch_directory
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_files import publish_indexed_vcf, verify_paths_exist

from .basic import require_vcf_input, vcf_input_handler
from .prepare import input_compression

_INDEX_SUFFIXES = (".tbi", ".csi")


def _index_files(vcf: Path) -> list[Path]:
    """Every index name htslib looks for: s.vcf.gz.tbi, s.vcf.tbi, and .csi."""
    return [
        *(append_suffix(vcf, ext) for ext in _INDEX_SUFFIXES),
        *(vcf.with_suffix(ext) for ext in _INDEX_SUFFIXES),
    ]


def _input(params: VcfIndexParams | VcfUnindexParams | VcfGvcfToVcfParams) -> Path:
    vcf = require_vcf_input(params)
    verify_paths_exist({"--vcf-input": vcf})
    return Path(vcf)


def run_vcf_index(params: VcfIndexParams) -> None:
    verify_dependencies(["bcftools"])
    vcf = _input(params)
    compression = input_compression(str(vcf))
    if compression in ("plain", "gzip"):
        kind = "uncompressed" if compression == "plain" else "gzip, not BGZF"
        raise UsageError(
            f"{vcf.name} is {kind}, so it can't be indexed: 'wgsextract vcf "
            "prepare' recompresses and indexes it."
        )
    # A tabix index can't hold a contig over 512 Mb; a CSI can, and is a
    # BCF's only kind.
    kinds = ["-c"] if compression == "bcf" else ["-t", "-c"]
    error = ""
    for kind in kinds:
        done = run_command(
            ["bcftools", "index", "-f", kind, str(vcf)],
            capture_output=True,
            check=False,
        )
        if done.returncode == 0:
            break
        error = (done.stderr or done.stdout or "").strip()
    else:
        raise WGSExtractError(f"Indexing {vcf.name} failed: {error}")
    index = append_suffix(vcf, ".tbi" if kind == "-t" else ".csi")
    # A reader could pick up the other kind, left from an older index.
    for stale in _index_files(vcf):
        if stale != index and stale.suffix != index.suffix:
            stale.unlink(missing_ok=True)
    current_result().add_output(index, "vcf_index")
    human_output(f"Indexed {vcf.name}: {index.name}")


def run_vcf_unindex(params: VcfUnindexParams) -> None:
    vcf = _input(params)
    removed = 0
    for index in _index_files(vcf):
        if index.is_file():
            index.unlink()
            removed += 1
            logging.info(f"Deleted {index.name}")
    current_result().add_metrics(removed_indexes=removed)
    human_output(
        f"Deleted {removed} index file{'s' if removed != 1 else ''} of {vcf.name}."
    )


# gVCF suffixes whose plain-VCF name drops the "g".
_GVCF_SUFFIXES = (".g.vcf.gz", ".g.vcf.bgz", ".gvcf.gz", ".g.vcf", ".gvcf", ".g.bcf")


def _default_name(vcf: Path) -> str:
    """sample.g.vcf.gz gives sample.vcf.gz; other names <stem>_variants.vcf.gz."""
    for suffix in _GVCF_SUFFIXES:
        if vcf.name.lower().endswith(suffix):
            return vcf.name[: -len(suffix)] + ".vcf.gz"
    return f"{input_stem(str(vcf))}_variants.vcf.gz"


def _is_gvcf_header_line(line: str) -> bool:
    """Header lines that describe reference blocks, which the VCF no longer has."""
    return line.startswith(
        (
            "##GVCFBlock",
            f"##{HEADER_KEY}=",
            "##ALT=<ID=NON_REF,",
            "##ALT=<ID=*,",
            "##ALT=<ID=X,",
            "##INFO=<ID=END,",
        )
    )


def run_gvcf_to_vcf(params: VcfGvcfToVcfParams) -> None:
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
        scratch_directory(final.parent, ".wgse_gvcf_to_vcf_") as work_dir,
        tempfile.TemporaryDirectory(
            dir=final.parent, prefix=".wgse_publish_"
        ) as staging,
    ):
        work = Path(work_dir)
        trimmed = work / "trimmed.vcf.gz"
        logging.info(f"Writing the variant calls of {vcf.name}...")
        run_pipeline(
            [
                # Alleles no genotype carries go: <NON_REF>, <*>, and the ALT
                # of a reference block or a no-call, leaving it ".".
                ["bcftools", "view", "--no-version", "-a", "-Ou", str(vcf)],
                ["bcftools", "view", "--no-version", "-e", 'ALT="."', "-Ou", "-"],
                ["bcftools", "annotate", "--no-version", "-x", "INFO/END"]
                + ["-Oz", "-o", str(trimmed), "-"],
            ],
            description="gVCF to VCF",
        )
        lines = run_command(
            ["bcftools", "view", "-h", "--no-version", str(trimmed)],
            capture_output=True,
        ).stdout.splitlines()
        new_header = work / "header.vcf"
        new_header.write_text(
            "\n".join(line for line in lines if not _is_gvcf_header_line(line)) + "\n",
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
cmd_gvcf_to_vcf = vcf_input_handler(VcfGvcfToVcfParams, run_gvcf_to_vcf)
