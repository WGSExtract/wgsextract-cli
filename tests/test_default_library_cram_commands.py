"""CRAM commands other than inspect find the genome `ref get` installed in the
default reference library when config.toml sets no reference_library (#2859:
those commands resolved through no library at all, so `ref get hs37` was
never used)."""

import subprocess
from pathlib import Path

from tests.hs37_default_library import hs37_cram as hs37_cram
from tests.htslib_helpers import needs_tools
from wgsextract_cli.commands.microarray.make import ReferenceLibrary
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.variant_files import calculate_bam_md5
from wgsextract_cli.main import main

pytestmark = needs_tools("samtools", "bgzip")


def _run(*argv: str) -> int:
    try:
        main(["--quiet", *argv])
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def _library_fasta(cram: Path) -> str:
    return str(cram.parent.parent / "app" / "genomes" / "hs37.fa.gz")


def test_reads_convert_decodes_a_cram_with_the_default_library_genome(
    hs37_cram, tmp_path
):
    outdir = tmp_path / "converted"

    code = _run(
        "reads", "convert", "--input", str(hs37_cram), "--to", "bam",
        "--outdir", str(outdir),
    )  # fmt: skip

    assert code == 0
    (bam,) = outdir.glob("*.bam")
    count = subprocess.run(
        [get_tool_path("samtools"), "view", "-c", str(bam)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert count.stdout.strip() == "40"


def test_microarray_make_resolves_the_default_library_genome(hs37_cram):
    # microarray make's own ReferenceLibrary call for a CRAM input.
    library = ReferenceLibrary(
        None, calculate_bam_md5(hs37_cram, None), input_path=hs37_cram
    )

    assert library.fasta == _library_fasta(hs37_cram)


def test_call_mt_decodes_a_cram_with_the_default_library_genome(hs37_cram, tmp_path):
    outdir = tmp_path / "called"

    code = _run("call", "mt", "--input", str(hs37_cram), "--outdir", str(outdir))

    assert code == 0
    assert list(outdir.rglob("*.vcf.gz"))
