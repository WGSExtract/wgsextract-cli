import gzip
import logging
import os
import subprocess
from pathlib import Path

from wgsextract_cli.api._specs.annotate import AnnotateCustomParams
from wgsextract_cli.commands.annotate.annotation_helpers import _staged_output
from wgsextract_cli.commands.annotate.gtex import protect_output
from wgsextract_cli.commands.call.setup import record_variants
from wgsextract_cli.commands.vcf.inputs import require_vcf_input, vcf_input_handler
from wgsextract_cli.core.command_messages.vcf import LOG_MESSAGES
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.output_checks import vcf_record_count
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.ref_library.annotation_resolver import (
    require_annotation_access,
)
from wgsextract_cli.core.reference_resolver import (
    ReferenceLibrary,
)
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import (
    WGSExtractError,
    run_command,
)
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    ensure_vcf_prepared,
    is_vcf_path,
    verify_paths_exist,
)


def _annotation_columns(ann_vcf: str) -> str:
    """Infer bcftools annotate -c columns from a tab file header or VCF header."""
    if ann_vcf.lower().endswith(
        (".tab", ".tab.gz", ".txt", ".txt.gz", ".csv", ".csv.gz")
    ):
        col_map = {
            "CHROM": "CHROM",
            "CHR": "CHROM",
            "POS": "POS",
            "ID": "ID",
            "HG": "INFO/HG",
            "RSID": "ID",
        }
        try:
            open_func = gzip.open if ann_vcf.lower().endswith(".gz") else open
            with open_func(ann_vcf, "rt", encoding="utf-8") as f:
                header = f.readline().strip().lstrip("#")
            found_cols = [
                col_map.get(col.upper().lstrip("#"), "-") for col in header.split()
            ]
            if "CHROM" in found_cols and "POS" in found_cols:
                cols = ",".join(found_cols)
                logging.info(f"Auto-resolved columns from header: {cols}")
                return cols
        except (OSError, UnicodeError, ValueError):
            logging.debug("Failed to parse tab header.", exc_info=True)

    if is_vcf_path(ann_vcf):
        try:
            res = run_command(["bcftools", "view", "-h", ann_vcf], capture_output=True)
            cols = "ID,INFO/HG" if "ID=HG," in res.stdout else "ID"
            logging.info(f"Auto-resolved VCF columns: {cols}")
            return cols
        except (OSError, subprocess.SubprocessError):
            logging.debug(
                "Failed to inspect VCF header for annotation columns.", exc_info=True
            )

    logging.info("Using default annotation column: ID")
    return "ID"


def run_annotate(params: AnnotateCustomParams) -> None:
    verify_dependencies(["bcftools", "tabix"])
    log_dependency_info(["bcftools", "tabix"])
    input_file = require_vcf_input(params)
    logging.debug(f"Input file: {str(absolute_path(input_file))}")

    outdir = params.outdir or absolute_path(input_file).parent
    logging.debug(f"Output directory: {str(absolute_path(outdir))}")
    out_vcf = str(Path(outdir, "annotated.vcf.gz"))

    ann_vcf = os.fspath(params.ann_vcf) if params.ann_vcf else None
    if not ann_vcf:
        md5_sig = (
            calculate_bam_md5(input_file, None)
            if input_file.lower().endswith((".bam", ".cram"))
            else None
        )
        lib = ReferenceLibrary(params.ref, md5_sig, input_path=input_file)
        if not lib.ref_vcf_tab:
            raise WGSExtractError(
                "--ann-vcf is required and could not be auto-resolved."
            )
        ann_vcf = lib.ref_vcf_tab
        logging.info(f"Auto-resolved annotation file: {ann_vcf}")

    require_annotation_access(ann_vcf)
    verify_paths_exist({"--input": input_file, "--ann-vcf": ann_vcf})
    protect_output(Path(out_vcf), input_file, ann_vcf)
    with reference_read(ann_vcf):
        cols = params.cols or _annotation_columns(ann_vcf)
    current_result().add_input(ann_vcf, "annotation")

    input_vcf = ensure_vcf_prepared(input_file)
    with reference_read(ann_vcf):
        ann_vcf = ensure_vcf_prepared(ann_vcf)

    logging.info(LOG_MESSAGES["vcf_annotating"].format(input=input_vcf, output=out_vcf))
    try:
        with _staged_output(out_vcf) as staged:
            run_command(
                [
                    "bcftools",
                    "annotate",
                    "-a",
                    ann_vcf,
                    "-c",
                    cols,
                    "-Oz",
                    "-o",
                    staged,
                    input_vcf,
                ]
            )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"Annotation failed: {e}") from e
    record_variants(out_vcf, "annotated", vcf_record_count(out_vcf))


cmd_annotate = vcf_input_handler(AnnotateCustomParams, run_annotate)
