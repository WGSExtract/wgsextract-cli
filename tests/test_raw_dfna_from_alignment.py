"""``consensus dfasta`` from a BAM/CRAM: it calls the sample's gVCF, then
converts it to a diploid consensus FASTA (.dfna), in one run."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib, snp_sample
from wgsextract_cli import api
from wgsextract_cli.api import ConsensusDfastaParams
from wgsextract_cli.commands.consensus.apply import is_gvcf

pytestmark = needs_htslib


def test_to_fasta_from_a_bam_calls_its_gvcf_first(tmp_path: Path) -> None:
    # A BAM/CRAM runs the gVCF call and the conversion in one command.
    sample = snp_sample(tmp_path, assembly="GRCh38")
    result = api.consensus.dfasta(
        ConsensusDfastaParams(
            input=Path(sample.bam), ref=Path(sample.ref), outdir=tmp_path / "o"
        )
    )
    roles = {o.role: Path(o.path) for o in result.outputs}
    gvcf_path = roles.get("merged_variants") or roles["reference_evidence"]
    assert gvcf_path.name in ("s_snp.indel.cnv.g.vcf.gz", "s_snp.indel.g.vcf.gz")
    assert is_gvcf(str(gvcf_path))
    dfna = roles["diploid_consensus_fasta"]
    assert dfna.name == "s.dfna.gz"
    text = gzip.decompress(dfna.read_bytes()).decode()
    sequence = "".join(text.split(">chr1", 1)[1].splitlines()[1:]).split(">")[0]
    ref = "".join(Path(sample.ref).read_text(encoding="utf-8").splitlines()[1:])
    for _chrom, pos, ref_base, alt, _gt in sample.calls:
        assert ref[int(pos) - 1] == ref_base
        assert sequence[int(pos) - 1] == alt  # homozygous ALT
    assert sequence[1500 - 1] == ref[1500 - 1]  # covered reference
    assert sequence[100 - 1] == "N"  # no reads there: unread ('N')


def test_to_fasta_refuses_to_write_over_its_bam_before_calling(tmp_path: Path) -> None:
    # PR #1937 review: --output naming the BAM itself is refused up front,
    # not checked only against the gVCF it calls.
    sample = snp_sample(tmp_path, assembly="GRCh38")
    before = Path(sample.bam).read_bytes()
    result = api.consensus.dfasta(
        ConsensusDfastaParams(
            input=Path(sample.bam),
            ref=Path(sample.ref),
            outdir=tmp_path / "o",
            output=Path(sample.bam),
        ),
        check=False,
    )
    assert result.exit_code and "would overwrite the input" in result.error.message
    assert Path(sample.bam).read_bytes() == before
    assert not (tmp_path / "o" / "s_snp.indel.g.vcf.gz").exists()
    assert not (tmp_path / "o" / "s_snp.indel.cnv.g.vcf.gz").exists()


def test_1969_cli_uncalled_n_accepted_and_removed_flags_rejected(
    tmp_path: Path,
) -> None:
    """#1969: CLI accepts --uncalled n and rejects removed --mask-ref-n / --uncalled dot."""
    from wgsextract_cli.cli.parser import build_parser

    parser, _ = build_parser()
    parsed = parser.parse_args(
        [
            "consensus",
            "dfasta",
            "--input",
            str(tmp_path / "in.g.vcf.gz"),
            "--ref",
            str(tmp_path / "ref.fa"),
            "--uncalled",
            "n",
        ]
    )
    assert parsed.uncalled == "n"
    for bad_args in (
        [
            "consensus",
            "dfasta",
            "--input",
            "in.g.vcf.gz",
            "--ref",
            "ref.fa",
            "--mask-ref-n",
        ],
        [
            "consensus",
            "dfasta",
            "--input",
            "in.g.vcf.gz",
            "--ref",
            "ref.fa",
            "--uncalled",
            "dot",
        ],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(bad_args)
