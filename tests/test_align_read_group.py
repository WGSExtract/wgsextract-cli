"""Short-read alignment writes a read group with the sample's own name."""

from __future__ import annotations

import random
from pathlib import Path

import pytest


def _rg(
    stem: str,
    sample: str | None = None,
    platform: str | None = None,
    description: str = "",
) -> str:
    from wgsextract_cli.commands.alignment.read_groups import read_group

    return read_group(stem, sample=sample, platform=platform, description=description)


def _bam_header(bam: Path) -> str:
    try:
        import pysam
    except ImportError:
        pysam = None
    if pysam is not None:
        try:
            with pysam.AlignmentFile(str(bam), "rb") as alignment:
                return str(alignment.header)
        except (OSError, ValueError, pysam.SamtoolsError):
            pass
    from wgsextract_cli.core.dependencies import get_tool_path
    from wgsextract_cli.core.utils import run_command

    samtools = get_tool_path("samtools")
    assert samtools is not None
    return run_command([samtools, "view", "-H", str(bam)], capture_output=True).stdout


def test_read_group_uses_the_sample_or_the_reads_name():
    # The aligners expand the literal \t themselves.
    assert _rg("HG002_R1", sample=None, platform="illumina") == (
        r"@RG\tID:HG002_R1\tSM:HG002\tLB:HG002\tPL:ILLUMINA"
    )
    assert "SM:Byron" in _rg("reads", sample="Byron", platform="illumina")
    # Without --sample or --platform.
    assert _rg("x").endswith(r"SM:x\tLB:x\tPL:ILLUMINA")


def test_different_people_keep_different_sample_names():
    # Dots in a name are meaningful: only the mate marker goes.
    mother = _rg("family.mother_R1", sample=None, platform="illumina")
    father = _rg("family.father_R1", sample=None, platform="illumina")
    assert "SM:family.mother" in mother and "SM:family.father" in father


def test_read_group_platform_follows_platform():
    assert _rg("r", sample=None, platform="ont").endswith("PL:ONT")
    assert _rg("r", sample=None, platform="hifi").endswith("PL:PACBIO")


@pytest.mark.parametrize("sample", ["sample\tname", "sample\nname", "sample\\name"])
def test_1924_api_rejects_unsafe_sample(sample, tmp_path):
    from wgsextract_cli import api
    from wgsextract_cli.core.utils import UsageError

    with pytest.raises(UsageError, match="--sample") as error:
        api.ReadsAlignParams(r1=tmp_path / "reads.fq", sample=sample)
    assert repr(sample) in str(error.value)
    with pytest.raises(UsageError, match="--sample"):
        _rg("reads", sample=sample)


def test_1924_api_and_read_group_reject_unsafe_file_stem(tmp_path):
    from wgsextract_cli import api
    from wgsextract_cli.core.utils import UsageError

    stem = "reads\tname"
    with pytest.raises(UsageError, match="--r1"):
        api.ReadsAlignParams(r1=tmp_path / f"{stem}.fq")
    with pytest.raises(UsageError, match="file stem"):
        _rg(stem)


def test_1924_realign_only_checks_the_path_used_for_the_read_group(tmp_path):
    from wgsextract_cli import api
    from wgsextract_cli.core.utils import UsageError

    bam = tmp_path / "input\tname.bam"
    with pytest.raises(UsageError, match="--input"):
        api.ReadsRealignParams(input=bam)
    api.ReadsRealignParams(input=bam, r1=tmp_path / "reads.fq")


def test_1924_cli_rejects_sample_with_tab_without_writing_bam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from wgsextract_cli.core.dependencies import get_tool_path

    missing = [tool for tool in ("bwa", "samtools") if not get_tool_path(tool)]
    if missing:
        pytest.skip(f"{'/'.join(missing)} missing")

    from tests.cli_helpers import run_wgsextract
    from tests.htslib_helpers import write_read_pairs
    from tests.tool_version_cache import install_tool_version_cache
    from wgsextract_cli.commands.align import read_group
    from wgsextract_cli.commands.alignment.read_groups import (
        read_group as canonical_read_group,
    )
    from wgsextract_cli.core.utils import UsageError

    assert read_group is canonical_read_group
    install_tool_version_cache(monkeypatch)
    rng = random.Random(1924)
    genome = "".join(rng.choices("ACGT", k=2_000))
    ref = tmp_path / "ref.fa"
    ref.write_bytes(f">chr1\n{genome}\n".encode("ascii"))
    Path(f"{ref}.fai").write_bytes(
        f"chr1\t{len(genome)}\t6\t{len(genome)}\t{len(genome) + 1}\n".encode("ascii")
    )
    r1, r2 = tmp_path / "reads_R1.fq", tmp_path / "reads_R2.fq"
    write_read_pairs(genome, r1, r2, range(0, 1000, 50))
    argv = (
        "reads", "align", "--r1", str(r1), "--r2", str(r2), "--ref", str(ref),
        "--outdir", str(tmp_path), "--aligner", "bwa", "--native-aligners", "off",
        "--threads", "1",
    )  # fmt: skip
    with pytest.raises(UsageError, match="--sample"):
        run_wgsextract(*argv, "--sample", "sample\tname")
    assert not list(tmp_path.glob("*.bam"))

    run_wgsextract(*argv, "--sample", "sample name")
    (bam,) = tmp_path.glob("*_aligned.bam")
    header = _bam_header(bam)
    (rg,) = [line for line in header.splitlines() if line.startswith("@RG\t")]
    assert set(rg.split("\t")[1:]) == {
        "ID:reads",
        "SM:sample name",
        "LB:sample name",
        "PL:ILLUMINA",
    }
