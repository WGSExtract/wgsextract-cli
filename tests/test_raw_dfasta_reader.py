"""Tests for Stage 1 of #2324: dFASTA recognition, provenance, library readiness, and indexed reader."""

from __future__ import annotations

import gzip
import os
from pathlib import Path

import pytest

from tests.htslib_helpers import bgzip_index, needs_htslib
from tests.library_scan_helpers import _files, _scan, _scan_server
from tests.vep_pgs_helpers import bgzf_block
from wgsextract_cli import api
from wgsextract_cli.api._specs.info import InfoParams
from wgsextract_cli.api._specs.raw import ConsensusDfastaParams
from wgsextract_cli.cli.parser import build_parser, parse_args
from wgsextract_cli.core.input_kinds import input_kind
from wgsextract_cli.core.mygenomes.facts import file_facts
from wgsextract_cli.core.mygenomes.files import classify
from wgsextract_cli.core.raw._io import peek_dfna_header
from wgsextract_cli.core.raw.reader import (
    DiploidFastaReader,
    is_dfasta_file,
    is_dfasta_path,
)
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.server.library import scan_library
from wgsextract_cli.server.library_readiness import add_readiness
from wgsextract_cli.server.library_variant_facts import VariantVerdicts
from wgsextract_cli.server.operations import PathGuard


def _write_ref(path: Path, contigs: dict[str, str]) -> Path:
    path.write_text(
        "".join(f">{name}\n{seq}\n" for name, seq in contigs.items()),
        encoding="ascii",
        newline="\n",
    )
    run_command(["samtools", "faidx", str(path)], capture_output=True)
    return path


def _write_gvcf(
    path: Path,
    body: str,
    contigs: dict[str, int],
    *,
    extra_header: str = "",
) -> Path:
    header = (
        "##fileformat=VCFv4.2\n"
        "##GVCFBlock0-99=minGQ=0(inclusive),maxGQ=99(exclusive)\n"
        + extra_header
        + "".join(f"##contig=<ID={c},length={n}>\n" for c, n in contigs.items())
        + '##FILTER=<ID=FAIL,Description="Failed QC">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
        '##ALT=<ID=NON_REF,Description="Any non-reference allele">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Min block depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tNA12878\n"
    )
    plain = path.with_suffix("")
    plain.write_text(header + body, encoding="utf-8", newline="\n")
    return Path(bgzip_index(plain, path))


def _samtools_faidx(fasta: Path, region: str) -> str:
    proc = run_command(["samtools", "faidx", str(fasta), region], capture_output=True)
    return "".join(line.strip() for line in proc.stdout.splitlines()[1:])


# gzip stamps the current time into its header, and those bytes land in the
# test ids below. Without a fixed mtime, two xdist workers that import this
# module in different seconds collect differently named tests and the whole
# run dies with "Different tests were collected between gw2 and gw1".
@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        ("sample.dfna", b">chr1\nACGT\n", "dfasta"),
        ("sample.dfna.gz", gzip.compress(b">chr1\nACGT\n", mtime=0), "dfasta"),
        ("sample.dfna.bgz", gzip.compress(b">chr1\nACGT\n", mtime=0), "dfasta"),
        (
            "consensus.txt",
            b">chr1 [LN=4] [format=wgse-diploid-fasta/1]\nACGT\n",
            "dfasta",
        ),
        (
            "consensus.gz",
            gzip.compress(b">chr1 [LN=4] [assembly_type=diploid]\nACGT\n", mtime=0),
            "dfasta",
        ),
        ("ref.fa", b">chr1\nACGT\n", "fasta"),
    ],
    # Name the cases explicitly: xdist workers must collect identical IDs.
    ids=lambda value: value if isinstance(value, str) else "bytes",
)
def test_input_kind_recognizes_dfasta(
    tmp_path: Path, name: str, content: bytes, expected: str
) -> None:
    path = tmp_path / name
    path.write_bytes(content)
    assert input_kind(path) == expected
    assert is_dfasta_file(path) == (expected == "dfasta")
    assert is_dfasta_path(path) == name.endswith((".dfna", ".dfna.gz", ".dfna.bgz"))


def test_info_routing_handles_dfasta_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dfna = tmp_path / "sample.dfna.gz"
    dfna.write_bytes(
        gzip.compress(b">chr1 [LN=4] [format=wgse-diploid-fasta/1]\nACGT\n")
    )
    parser, base_parser = build_parser()
    args, _ = parse_args(parser, base_parser, ["info", "--input", str(dfna)])
    assert args._command == "raw info"
    args_det, _ = parse_args(
        parser, base_parser, ["info", "--input", str(dfna), "--detailed"]
    )
    assert args_det._command == "raw info" and args_det.detailed

    with pytest.raises(SystemExit) as exc:
        parse_args(parser, base_parser, ["info", "--input", str(dfna), "--csv"])
    assert exc.value.code == 2
    assert "raw info" in capsys.readouterr().err

    result = api.info.info(InfoParams(input=dfna), check=False)
    assert result.exit_code == 2
    assert result.error is not None
    assert "raw info" in result.error.message


def test_mygenomes_classify_and_facts_for_dfasta(tmp_path: Path) -> None:
    header = (
        ">chr1 [LN=248956422] [name=Alice] [reference=hs38] "
        "[assembly_type=diploid] [format=wgse-diploid-fasta/1]\n"
        "ACGT\n"
    )
    for name, payload in (
        ("alice.dfna", header.encode("utf-8")),
        ("alice.dfna.gz", gzip.compress(header.encode("utf-8"))),
        ("alice.dfna.bgz", gzip.compress(header.encode("utf-8"))),
    ):
        path = tmp_path / name
        path.write_bytes(payload)
        role, archive = classify(path)
        assert role == "fasta"
        assert archive is False
        facts = file_facts(path, role, archive)
        assert facts["build"] == "hg38"
        assert facts["samples"] == ["Alice"]
        assert facts["reference"] == "hs38"


def test_server_library_scan_and_readiness_for_dfasta(tmp_path: Path) -> None:
    person_dir = tmp_path / "Alice"
    person_dir.mkdir()
    plain = person_dir / "alice.dfna"
    plain.write_text(
        ">chr1 [LN=248956422] [name=Alice] [reference=hs38] "
        "[caller=deepvariant] [assembly_type=diploid] [format=wgse-diploid-fasta/1]\n"
        "ACGTACGT\n",
        encoding="utf-8",
        newline="\n",
    )
    guard = PathGuard([tmp_path])
    scan = scan_library(guard)
    assert len(scan.people) == 1
    files = scan.people[0]["files"]
    assert len(files) == 1
    entry = files[0]
    assert entry["kind"] == "dFASTA"
    assert entry["name"] == "alice.dfna"

    verdicts = VariantVerdicts(tmp_path / "verdicts.json")
    add_readiness(
        entry,
        plain,
        scan.stamps[entry["id"]],
        guard,
        guard,
        variant_verdicts=verdicts,
    )
    assert entry["build"] == "hg38"
    assert entry["ref"] == "hs38"
    assert entry["caller"] == "DeepVariant"
    assert entry["readiness"]["index"] == "missing"

    # Add an up-to-date .fai index and re-check readiness.
    fai = Path(f"{plain}.fai")
    fai.write_text("chr1\t8\t120\t8\t9\n", encoding="utf-8")
    stat = plain.stat()
    os.utime(fai, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    entry2 = entry.copy()
    entry2.pop("readiness", None)
    add_readiness(
        entry2,
        plain,
        scan.stamps[entry["id"]],
        guard,
        guard,
        variant_verdicts=verdicts,
    )
    assert entry2["readiness"]["index"] == "present"


@needs_htslib
def test_raw_to_fasta_records_provenance_and_reader_matches_faidx(
    tmp_path: Path,
) -> None:
    # Build a multi-contig reference large enough (>150 KB) to span multiple BGZF blocks.
    rng_pattern = ("ACGTACGTAGTC" * 15_000)[:160_000]
    ref = _write_ref(
        tmp_path / "hs38_mini.fa",
        {
            "chr1": rng_pattern,
            "chrM": "GATCACAGGTCTATCACCCTATTAACCACTCACGGGAGCTCTCCATGCAT",
        },
    )
    body = (
        f"chr1\t1\t.\t{rng_pattern[0]}\t<NON_REF>\t50\tPASS\tEND=100\tGT:MIN_DP:GQ\t0/0:25:40\n"
        f"chr1\t10\t.\t{rng_pattern[9]}\tA\t50\tPASS\t.\tGT:DP:GQ\t0/1:30:50\n"
        f"chr1\t20\t.\t{rng_pattern[19:22]}\t{rng_pattern[19]}\t50\tPASS\t.\tGT:DP:GQ\t0/1:30:50\n"
        f"chr1\t30\t.\t{rng_pattern[29]}\t{rng_pattern[29]}TT,{rng_pattern[29]}G\t50\tPASS\t.\tGT:DP:GQ\t1/2:30:50\n"
        f"chr1\t150000\t.\t{rng_pattern[149999]}\t<NON_REF>\t50\tPASS\tEND=150050\tGT:MIN_DP:GQ\t0/0:25:40\n"
        f"chr1\t150020\t.\t{rng_pattern[150019]}\tT\t50\tPASS\t.\tGT:DP:GQ\t1/1:30:50\n"
        "chrM\t1\t.\tG\t<NON_REF>\t50\tPASS\tEND=50\tGT:MIN_DP:GQ\t0/0:40:60\n"
        "chrM\t5\t.\tA\tG\t50\tPASS\t.\tGT:DP:GQ\t1/1:40:60\n"
    )
    gvcf = _write_gvcf(
        tmp_path / "sample.g.vcf.gz",
        body,
        {"chr1": len(rng_pattern), "chrM": 50},
        extra_header="##DeepVariant_version=1.6.1\n",
    )

    for compress in (True, False):
        outdir = tmp_path / ("gz" if compress else "plain")
        res = api.consensus.dfasta(
            ConsensusDfastaParams(
                input=gvcf,
                ref=ref,
                outdir=outdir,
                compress=compress,
                min_dp=10,
                min_gq=20,
            )
        )
        assert res.exit_code == 0
        assert res.metrics["vcf_multisample"] is False
        dfna = outdir / ("sample.dfna.gz" if compress else "sample.dfna")
        assert dfna.is_file()

        header = peek_dfna_header(dfna)
        assert header is not None
        assert header.modifiers["caller"] == "deepvariant"
        assert header.modifiers["uncalled"] == "n"
        assert header.modifiers["min_dp"] == "10"
        assert header.modifiers["min_gq"] == "20"

        with DiploidFastaReader(dfna) as reader:
            assert reader.indexed is True
            assert reader.sample == "NA12878"
            assert reader.reference_code == "hs38_mini"
            assert reader.resolve_contig("1") == "chr1"
            assert reader.resolve_contig("MT") == "chrM"
            assert ("chr1", 30) in reader.insertion_index

            # Verify exact byte-for-byte parity with samtools faidx across line wraps and BGZF blocks.
            for region_spec, chrom, s1, e1 in (
                ("chr1:1-120", "chr1", 1, 120),
                ("chr1:75-165", "chr1", 75, 165),
                ("chr1:149990-150060", "chr1", 149990, 150060),
                ("chrM:1-50", "MT", 1, 50),
            ):
                expected_seq = _samtools_faidx(dfna, region_spec)
                fetched = reader.fetch_region(chrom, s1, e1)
                assert fetched.sequence == expected_seq

            # Check decoded site calls: het SNV, het del, compound het insertion, far BGZF block, unread N.
            snv = reader.site_call("1", 10)
            assert snv.is_het
            assert set(snv.alleles) == {rng_pattern[9], "A"}

            hdel = reader.site_call("chr1", 21)
            assert hdel.is_het_del
            assert "-" in hdel.alleles

            ins_site = reader.site_call("chr1", 30)
            assert ins_site.has_insertion
            assert ins_site.insertion is not None
            assert ins_site.insertion.alleles == ("TT", "G")

            unread = reader.site_call("chr1", 500)
            assert unread.is_unread

            far = reader.site_call("chr1", 150020)
            assert far.alleles == ("T", "T")

            # Batch site lookup across contigs, aliases, and out-of-bounds omission.
            batch = reader.fetch_sites(
                [
                    ("1", 10),
                    ("1", 30),
                    ("1", 150020),
                    ("MT", 5),
                    ("chrUn", 1),
                    ("chr1", 999_999),
                ]
            )
            assert set(batch) == {("1", 10), ("1", 30), ("1", 150020), ("MT", 5)}
            assert batch[("1", 30)].insertion is not None
            assert batch[("1", 30)].insertion.alleles == ("TT", "G")
            assert batch[("MT", 5)].alleles == ("G", "G")


@needs_htslib
def test_reader_unindexed_streaming_and_random_access_error(tmp_path: Path) -> None:
    dfna = tmp_path / "unindexed.dfna.gz"
    content = (
        ">chr1 [LN=10] [name=Bob] [reference=hs38] [format=wgse-diploid-fasta/1]\n"
        "ACgTACGTNN\n"
        ">chr1_3 [LN=2] [anchor=chr1:3]\n"
        "TT\n"
    )
    dfna.write_bytes(gzip.compress(content.encode("utf-8")))

    with DiploidFastaReader(dfna) as reader:
        assert reader.indexed is False
        assert reader.sample == "Bob"
        assert reader.build == "hg38"
        with pytest.raises(WGSExtractError, match="not indexed"):
            reader.fetch_region("chr1", 1, 5)
        contigs = list(reader.iter_contigs())
        assert len(contigs) == 1
        hdr, seq, ins = contigs[0]
        assert hdr.name == "chr1"
        assert seq == "ACgTACGTNN"
        assert 3 in ins and ins[3].seq == "TT"


def test_folder_scan_and_stream_facts_handle_dfasta_and_corrupt_gz(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core.mygenomes.facts import file_facts_from_stream
    from wgsextract_cli.server.index_access import index_access_problem

    intake = tmp_path / "intake"
    folder = intake / "Alice"
    folder.mkdir(parents=True)
    good = folder / "alice.dfna.gz"
    good.write_bytes(
        gzip.compress(
            b">chr1 [LN=248956422] [name=Alice] [reference=hs38] [format=wgse-diploid-fasta/1]\n"
            b"ACGTACGT\n"
        )
    )
    # Valid gzip magic followed by corrupt deflate bytes must not raise zlib.error.
    corrupt = folder / "corrupt.dfna.gz"
    corrupt.write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff\xff\xff\xff\xff")
    assert peek_dfna_header(corrupt) is None

    with good.open("rb") as stream:
        facts = file_facts_from_stream(stream, good.name, "fasta")
    assert facts["build"] == "hg38"
    assert facts["samples"] == ["Alice"]
    assert facts["reference"] == "hs38"

    with _scan_server(tmp_path, intake) as client:
        status, result = _scan(client, intake)
        assert status == 200, result
        files = _files(result)
        assert set(files) == {good.name, corrupt.name}
        assert all(file["role"] == "fasta" for file in files.values())

    # Unrelated sibling alice.dfna.fai (with_suffix) must not block indexing alice.dfna.gz.
    guard = PathGuard([intake])
    unrelated = folder / "alice.dfna.fai"
    unrelated.mkdir()
    assert index_access_problem(good, "dfasta", guard) is None


def test_long_insertion_header_and_truncated_bgzf_raise_cleanly(tmp_path: Path) -> None:
    long_ins_a = "A" * 5000
    long_ins_b = "C" * 5000
    dfna = tmp_path / "long_ins.dfna"
    header1 = ">chr1 [LN=10] [name=S1] [reference=hs38] [format=wgse-diploid-fasta/1]\n"
    seq1 = "ACgTACGTAA\n"
    header2 = f">chr1_3 [LN=5000] [anchor=chr1:3] [alleles={long_ins_a},{long_ins_b}]\n"
    seq2 = ("M" * 5000) + "\n"
    dfna.write_text(header1 + seq1 + header2 + seq2, encoding="utf-8", newline="\n")
    off1 = len(header1.encode("utf-8"))
    off2 = off1 + len(seq1.encode("utf-8")) + len(header2.encode("utf-8"))
    Path(f"{dfna}.fai").write_text(
        f"chr1\t10\t{off1}\t10\t11\nchr1_3\t5000\t{off2}\t5000\t5001\n",
        encoding="utf-8",
        newline="\n",
    )
    with DiploidFastaReader(dfna) as reader:
        ins = reader.fetch_insertion("chr1", 3)
        assert ins is not None
        assert ins.alleles == (long_ins_a, long_ins_b)

    # Truncated BGZF block must raise WGSExtractError instead of returning partial bytes.
    raw_block = bgzf_block(b">chr1\n" + b"ACGT" * 2000)
    truncated = tmp_path / "trunc.dfna.gz"
    truncated.write_bytes(raw_block[:-10])
    Path(f"{truncated}.fai").write_text(
        "chr1\t8000\t6\t8000\t8000\n", encoding="utf-8", newline="\n"
    )
    Path(f"{truncated}.gzi").write_bytes(b"\x00" * 8)
    with DiploidFastaReader(truncated) as reader:
        with pytest.raises(WGSExtractError, match="Truncated BGZF"):
            reader.fetch_region("chr1", 1, 10)
