"""FTDNA VCF repair for stdin streams and VCF/BCF files."""

import gzip
import io
import logging
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TextIO

from wgsextract_cli.api.vcf_specs.files import VcfRepairParams
from wgsextract_cli.commands._messages.repair import LOG_MESSAGES
from wgsextract_cli.commands._repair_common import (
    _record_repair,
    _refuse_json_in_pipe_mode,
    _stage_repair,
    _tail,
)
from wgsextract_cli.commands.vcf._ftdna import repair_vcf_stream
from wgsextract_cli.commands.vcf.inputs import require_vcf_input
from wgsextract_cli.core.output_location import single_output_path
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.resource_policy import (
    bcftools_thread_args,
    configured_compression_threads,
    split_pipeline_threads,
)
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import (
    WGSExtractError,
    popen,
)


def repair_ftdna_vcf_pipe() -> None:
    # Pipe mode: bcftools view in.vcf | wgsextract vcf repair --source ftdna > out.vcf
    _refuse_json_in_pipe_mode()
    logging.info(LOG_MESSAGES["repair_vcf"])
    repair_vcf_stream(sys.stdin, sys.stdout)


def repair_ftdna_vcf_file(params: VcfRepairParams) -> None:
    input_path = expand_path(require_vcf_input(params))
    if not Path(input_path).is_file():
        raise WGSExtractError(f"Input VCF/BCF does not exist: {input_path}")
    name = f"{input_stem(input_path)}_repaired.vcf"
    output_path = single_output_path(input_path, params.output, params.outdir, name)
    output_dir = Path(output_path).parent
    with _stage_repair(output_path, ".vcf") as staged:
        with io.TextIOWrapper(
            staged, encoding="utf-8", newline="\n"
        ) as repaired_output:
            counts = _repair_vcf_to(input_path, repaired_output, output_dir)
    _record_repair(output_path, "repaired_vcf", counts)
    logging.info("Repaired FTDNA VCF written to %s", output_path)


def _repair_vcf_to(
    input_path: str, repaired_output: TextIO, output_dir: Path
) -> tuple[int, int]:
    spool_dir = scratch_parent(output_dir)
    if input_path.lower().endswith(".bcf"):
        read_t, _ = split_pipeline_threads(
            configured_compression_threads(), (1, 1), caps=(None, 1)
        )
        with tempfile.TemporaryFile(dir=spool_dir) as err:
            reader = popen(
                ["bcftools", "view", *bcftools_thread_args(read_t), input_path],
                stdout=subprocess.PIPE,
                stderr=err,
            )
            assert reader.stdout is not None
            try:
                with io.TextIOWrapper(
                    reader.stdout, encoding="utf-8", errors="replace"
                ) as vcf_input:
                    counts = repair_vcf_stream(
                        vcf_input, repaired_output, spool_dir=spool_dir
                    )
            except BaseException:
                if reader.poll() is None:
                    reader.kill()
                reader.wait()
                raise
            code = reader.wait()
            if code != 0:
                raise WGSExtractError(
                    f"FTDNA VCF repair failed in bcftools view (exit {code}): {_tail(err)}"
                )
            return counts
    with _open_text_variant_input(input_path) as vcf_input:
        return repair_vcf_stream(vcf_input, repaired_output, spool_dir=spool_dir)


def _open_text_variant_input(path: str) -> TextIO:
    if path.lower().endswith((".gz", ".bgz", ".bgzf")):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")
