"""One input that mixes naming styles turns accession names off for the run."""

import gzip
import struct
from argparse import Namespace
from pathlib import Path

import pytest

from wgsextract_cli.commands.vcf import caller_ploidy
from wgsextract_cli.core import chromosomes as c
from wgsextract_cli.core import execution_context
from wgsextract_cli.core.accession_scope import accession_scope, contig_names
from wgsextract_cli.core.variant_files import check_header_build

GRCH38 = ["NC_000001.11", "NC_000023.11", "NC_012920.1"]


@pytest.mark.parametrize(
    ("names", "usable"),
    [
        (GRCH38, True),
        (["CM000663.2", "J01415.2", "KI270706.1", "chr1_KI270706v1_random"], True),
        (["NC_000015.10"], True),
        (["NC_000001.10", "NC_001807.4"], True),
        (["NC_060925.1", "CP068254.1"], True),
        (["chr1", "chrM"], True),  # no accession to misread
        (["chr1", "NC_012920.1"], False),
        (["1", "NC_000002.12"], False),
        (["CHRX", "NC_000002.12"], False),
        (["NC_000001.10", "NC_000002.12"], False),
        (["NC_000001.11", "NC_000002.99"], False),
        (["NC_000001.9", "NC_012920.1"], False),
        (["NC_060925.1", "NC_012920.1"], False),
        (["NC_000001.11", "NC_001807.4"], False),
        (["NC_000001.11", "CP068254.1"], False),
        (["NC_012920.1"], False),
    ],
)
def test_a_file_uses_accessions_throughout_or_not_at_all(names, usable):
    assert c.accession_names_usable(names) is usable


def _vcf(path: Path, names: list[str]) -> Path:
    contigs = "".join(f"##contig=<ID={name}>\n" for name in names)
    path.write_text(
        f"##fileformat=VCFv4.2\n{contigs}#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def _fasta(path: Path, names: list[str]) -> Path:
    path.write_text("", encoding="utf-8")
    Path(f"{path}.fai").write_text(
        "".join(f"{name}\t4\t9\t4\t5\n" for name in names), encoding="utf-8"
    )
    return path


def test_an_unusable_input_turns_accession_names_off(tmp_path):
    vcf = _vcf(tmp_path / "a.vcf", GRCH38)
    mixed = _fasta(tmp_path / "ref.fa", ["chr1", "NC_012920.1"])
    assert list(contig_names(vcf)) == GRCH38
    with accession_scope({"input": vcf, "ref": None}):
        assert c.accession_chromosome("NC_000001.11") == "1"
        # A step of the run can turn them off, not on again.
        with accession_scope({"input": str(vcf), "ref": mixed}):
            with accession_scope({"input": vcf}):
                assert not c.accession_names_enabled()
        assert c.accession_names_enabled()
    with accession_scope({"inputs": [vcf, mixed]}):
        assert not c.accession_names_enabled()
    with accession_scope({"callset": [f"a={vcf}", f"b={mixed}"]}):
        assert not c.accession_names_enabled()
    with accession_scope({"output": mixed, "input": vcf}):
        assert c.accession_names_enabled()


def test_accessions_are_plain_names_when_off():
    with execution_context.bound(accession_names=False):
        assert c.accession_chromosome("NC_000001.11") is None
        assert c.accession_length("NC_000001.11") is None
        assert c.accession_builds(GRCH38) == set()
        assert c.chromosome_accessions("1") == ()
        assert c.strip_chr_prefix("NC_000001.11") == "NC_000001.11"
        assert c.match_chromosome_name("chr1", GRCH38) is None
        assert c.match_chromosome_name("NC_000001.11", ["chr1"]) is None
        assert c.match_chromosome_name(GRCH38[0], GRCH38) == GRCH38[0]
        assert c.chromosome_rename_mapping(GRCH38, ["chr1", "chrX", "chrM"]) == []
        assert not c.different_assemblies("NC_000001.10", "NC_000001.11")
        header = "##contig=<ID=NC_012920.1>\n"
        check_header_build(header, {"chr1": 248387328, "chrM": 16569}, "--ref")
    assert c.accession_chromosome("NC_000001.11") == "1"


def test_both_entry_points_apply_the_rule(tmp_path):
    from wgsextract_cli.api._runtime import _run
    from wgsextract_cli.api._specs.consensus import ConsensusHfastaParams
    from wgsextract_cli.cli.dispatch import _run_handler

    uniform = _vcf(tmp_path / "a.vcf", GRCH38)
    mixed = _vcf(tmp_path / "b.vcf", ["chr1", "NC_012920.1"])
    for path, expected in ((uniform, True), (mixed, False)):
        seen: list[bool] = []

        def body(_params, seen=seen):
            thread = execution_context.context_thread(
                target=lambda: seen.append(c.accession_names_enabled())
            )
            thread.start()
            thread.join()

        _run_handler(Namespace(func=body, input=str(path), command="info"))
        error = _run(
            ConsensusHfastaParams(
                target="y", input=str(path), outdir=str(tmp_path / "o")
            ),
            body,
            None,
            None,
            True,
        )[1]
        assert (error, seen) == (None, [expected, expected])


def test_names_are_read_from_alignments_and_consensus_files(tmp_path):
    names = ["chr1", "NC_012920.1"]
    header = "".join(f"@SQ\tSN:{name}\tLN:100\n" for name in names).encode()
    references = b"".join(
        struct.pack("<i", len(name) + 1)
        + name.encode()
        + b"\0"
        + struct.pack("<i", 100)
        for name in names
    )
    bam = tmp_path / "a.bam"
    bam.write_bytes(
        gzip.compress(
            b"BAM\1"
            + struct.pack("<i", len(header))
            + header
            + struct.pack("<i", len(names))
            + references
        )
    )
    consensus = tmp_path / "a.cfa"
    consensus.write_text(
        "".join(f">{name}\nACGT\n" for name in names), encoding="utf-8", newline="\n"
    )
    Path(f"{consensus}.fai").write_text(
        "chr1\t4\t6\t4\t5\nNC_012920.1\t4\t24\t4\t5\n", encoding="utf-8"
    )
    assert list(contig_names(bam)) == names
    assert list(contig_names(consensus)) == names
    assert not list(contig_names(tmp_path / "missing.bam"))


def test_callers_give_a_genbank_y_no_sex_when_off():
    assert caller_ploidy._sex_contig("CM000686.2") == "Y"
    with execution_context.bound(accession_names=False):
        assert caller_ploidy._sex_contig("CM000686.2") is None
        assert caller_ploidy._sex_contig("NC_000024.10") == "Y"
