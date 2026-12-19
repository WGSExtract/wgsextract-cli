"""Export one microarray RAW file as a reference-checked SNP VCF and audit."""

from __future__ import annotations

import tempfile
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.microarray import MicroarrayToVcfParams
from wgsextract_cli.commands.microarray_compare import _template_roots
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.microarray.raw_parse import raw_stem
from wgsextract_cli.core.microarray.raw_vcf_export import export_raw_vcf
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.variant_files import (
    indexed_vcf_publication,
    verify_paths_exist,
)


def run_microarray_to_vcf(params: MicroarrayToVcfParams) -> None:
    verify_dependencies(["bcftools", "bgzip"])
    source = params.input.expanduser().absolute()
    verify_paths_exist({"--input": str(source)})
    result = current_result()
    result.add_input(source, "raw_file")
    folder = params.output_folder().expanduser().absolute()
    folder.mkdir(parents=True, exist_ok=True)
    stem = raw_stem(source) + "_microarray"
    with tempfile.TemporaryDirectory(dir=folder, prefix=".wgse_to_vcf_") as work:
        output = Path(work, stem + ".vcf.gz")
        audit = Path(work, stem + "_sites.tsv")
        details = export_raw_vcf(
            source,
            output,
            audit,
            source_build=params.source_build,
            target=params.target,
            ref=str(params.ref) if params.ref else None,
            template_roots=_template_roots(str(params.ref) if params.ref else None),
        )
        indexed, obsolete = indexed_vcf_publication(output, folder / output.name)
        files = {audit: folder / audit.name, **indexed}
        publish_output_set(files, retire=obsolete)
    result.set_manifest_stem(folder / stem)
    for path in files.values():
        result.add_output(
            path,
            "microarray_vcf"
            if path.name.endswith(".vcf.gz")
            else "microarray_sites"
            if path.suffix == ".tsv"
            else "vcf_index",
            kind="tsv"
            if path.suffix == ".tsv"
            else "vcf"
            if path.name.endswith(".vcf.gz")
            else "index",
        )
    result.set_details(details)
    human_output(
        f"Microarray SNP VCF: {folder / output.name}\nSite audit: {folder / audit.name}\nAbsent sites remain unknown, not reference calls."
    )


run = cli_handler(MicroarrayToVcfParams, run_microarray_to_vcf)
