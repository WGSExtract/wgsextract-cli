"""Stage a single subject's callset for comprehensive annotation."""

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from wgsextract_cli.core.utils import run_command, run_pipeline
from wgsextract_cli.core.variant_sample import indexed_vcf_copy
from wgsextract_cli.core.vcf_headers import vcf_header_ids
from wgsextract_cli.core.vcf_samples import (
    header_samples,
    sample_file_args,
    vcf_sample_index,
)


@contextmanager
def selected_annotation_input(vcf: str, work: Path, sample: str) -> Iterator[str]:
    """Keep the original stem: the annotation tools infer the variant type."""
    from wgsextract_cli.core.ref_library.assets import input_stem

    with tempfile.TemporaryDirectory(dir=work, prefix=".wgse_sample_") as folder:
        staged = indexed_vcf_copy(vcf, folder, sample, clean_cohort_info=True)
        named = Path(folder, f"{input_stem(vcf)}.vcf.gz")
        if named != Path(staged):
            Path(staged).replace(named)
            for extension in (".tbi", ".csi"):
                index = Path(staged + extension)
                if index.is_file():
                    index.replace(Path(str(named) + extension))
        yield str(named)


def filter_structural_discoveries(
    vcf: str, out: str, header: str, expression: str, sample: str | None
) -> None:
    """Keep called SVs and autosomal non-diploid CNV calls for the chosen person."""
    names = header_samples(header)
    if sample is not None and names:
        vcf_sample_index(names, sample, path=vcf)
        formats = vcf_header_ids(header, "FORMAT")
        carried = ['GT~"[1-9]"'] if "GT" in formats else []
        if "CN" in formats:
            autosomes = " || ".join(
                f'CHROM="{prefix}{number}"'
                for number in range(1, 23)
                for prefix in ("", "chr")
            )
            carried.append(f"(({autosomes}) && FMT/CN>=0 && FMT/CN!=2)")
        expression = f"({expression}) && ({' || '.join(carried) if carried else '0'})"
    output = ["bcftools", "view", "-i", expression, "-Oz", "-o", out]
    if sample is not None and len(names) > 1:
        with tempfile.TemporaryDirectory(
            dir=Path(out).parent, prefix=".wgse_sample_"
        ) as folder:
            run_pipeline([
                ["bcftools", "view", *sample_file_args(folder, sample), "-Ou", vcf],
                [*output, "-"],
            ], description="Selecting carried structural variants")  # fmt: skip
    else:
        run_command([*output, vcf], capture_output=True)
