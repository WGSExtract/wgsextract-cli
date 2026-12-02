"""Stage a single subject's callset for comprehensive annotation."""

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from wgsextract_cli.core.variant_sample import indexed_vcf_copy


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
