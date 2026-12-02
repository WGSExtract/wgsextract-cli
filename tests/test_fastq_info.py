"""fastq info, and `info --input` describing any kind of sample file through
that kind's own command (fastq info, vcf info, info chip)."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from wgsextract_cli import api
from wgsextract_cli.api import FastqInfoParams, InfoParams
from wgsextract_cli.cli.parser import build_parser, parse_args
from wgsextract_cli.commands.fastq_info import compression, interleaved
from wgsextract_cli.core.input_kinds import input_kind

SEQ, QUAL = "ACGTACGTACGTACGTACGT", "IIIIIIIIIIIIIIIIIIII"


def _read(lane: int, n: int, mate: int, flowcell: str = "HFLOWCELL") -> str:
    return f"@A00123:8:{flowcell}:{lane}:1101:{1000 + n}:2000 {mate}:N:0:ACGT\n{SEQ}\n+\n{QUAL}\n"


def _fastq(path: Path, reads: list[str]) -> Path:
    path.write_bytes(gzip.compress("".join(reads).encode()))
    return path


def _lane_pairs(folder: Path, lanes=(1, 2), reads: int = 5) -> None:
    for lane in lanes:
        for mate in (1, 2):
            _fastq(
                folder / f"s_S1_L{lane:03d}_R{mate}_001.fastq.gz",
                [_read(lane, n, mate) for n in range(reads)],
            )


def test_describes_a_per_lane_pair_set_from_any_one_file(tmp_path):
    _lane_pairs(tmp_path)
    result = api.fastq.info(
        FastqInfoParams(input=tmp_path / "s_S1_L002_R2_001.fastq.gz")
    )
    details = result.details
    assert details["sample"] == "s_S1"
    assert details["layout"] == "paired (R1 and R2 files)"
    assert details["reads"] == 20 and not details["estimated"]
    assert details["bases"] == 20 * len(SEQ)
    assert [(f["mate"], f["lane"], f["reads"]) for f in details["files"]] == [
        (1, 1, 5),
        (2, 1, 5),
        (1, 2, 5),
        (2, 2, 5),
    ]
    assert {f["run"] for f in details["files"]} == {"HFLOWCELL"}
    assert details["median_read_length"] == len(SEQ)
    assert len([i for i in result.inputs if i.role == "fastq"]) == 4
    assert not result.outputs  # it only reads


def test_declares_every_sibling_it_reads(tmp_path):
    # A server checks only declared paths; info reads the whole set.
    _lane_pairs(tmp_path, lanes=(1,))
    params = FastqInfoParams(input=tmp_path / "s_S1_L001_R1_001.fastq.gz")
    assert {path.name for _, path in params.implied_paths()} == {
        "s_S1_L001_R1_001.fastq.gz",
        "s_S1_L001_R2_001.fastq.gz",
    }


def test_recognizes_interleaved_and_single_end_files(tmp_path):
    pairs = [_read(1, n, mate) for n in range(3) for mate in (1, 2)]
    mixed = _fastq(tmp_path / "a_interleaved.fastq.gz", pairs)
    single = _fastq(tmp_path / "b.fastq.gz", [_read(1, n, 1) for n in range(3)])
    assert interleaved(mixed) and not interleaved(single)
    assert api.fastq.info(FastqInfoParams(input=mixed)).details["layout"] == (
        "interleaved pairs"
    )
    assert api.fastq.info(FastqInfoParams(input=single)).details["layout"] == (
        "single-end"
    )


def test_tells_plain_gzip_and_bgzf_apart(tmp_path):
    plain = tmp_path / "p.fastq"
    plain.write_text(_read(1, 0, 1))
    gz = _fastq(tmp_path / "g.fastq.gz", [_read(1, 0, 1)])
    # A BGZF member: gzip with FEXTRA whose first subfield is BC.
    bgzf = tmp_path / "b.fastq.gz"
    bgzf.write_bytes(
        b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00\x1b\x00"
        + b"\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    )
    assert (compression(plain), compression(gz), compression(bgzf)) == (
        "plain",
        "gzip",
        "bgzf",
    )


@pytest.mark.parametrize(
    ("name", "content", "kind"),
    [
        ("x.bam", b"", "alignment"),
        ("x.CRAM", b"", "alignment"),
        ("x_R1.fq.gz", b"", "fastq"),
        ("x.vcf.gz", b"", "vcf"),
        ("x.bcf", b"", "vcf"),
        ("x.fa.gz", b"", "fasta"),
        ("genome_v5.txt", b"# rsid\tchromosome\n", "microarray"),
        ("raw.zip", b"PK\x03\x04", "microarray"),
        # Named by none of the suffixes: decided by content.
        ("reads.txt", b"@r1\nACGT\n+\nIIII\n", "fastq"),
        ("calls.txt", b"##fileformat=VCFv4.2\n", "vcf"),
        ("seq.txt", b">chrM\nACGT\n", "fasta"),
        ("aln.dat", b"CRAM\x03\x00", "alignment"),
    ],
)
def test_input_kind(tmp_path, name, content, kind):
    path = tmp_path / name
    path.write_bytes(content)
    assert input_kind(path) == kind


def test_input_kind_reads_gzipped_content(tmp_path):
    path = tmp_path / "calls.gz"
    path.write_bytes(gzip.compress(b"##fileformat=VCFv4.2\n"))
    assert input_kind(path) == "vcf"


def _parse(*argv: str):
    parser, base_parser = build_parser()
    return parse_args(parser, base_parser, list(argv))[0]


@pytest.mark.parametrize(
    ("name", "command"),
    [
        ("s_R1.fastq.gz", "fastq info"),
        ("calls.vcf.gz", "vcf info"),
        ("genome_v5.txt", "info chip"),
        ("sample.cram", "info"),
    ],
)
def test_info_runs_the_command_for_its_input_kind(tmp_path, name, command):
    path = tmp_path / name
    path.write_bytes(b"")
    args = _parse("info", "--input", str(path))
    assert args._command == command


def test_info_keeps_its_own_subcommands_and_genome_runs(tmp_path):
    vcf = tmp_path / "calls.vcf.gz"
    vcf.write_bytes(b"")
    assert _parse("info", "--input", str(vcf), "coverage-sample")._command == (
        "info coverage-sample"
    )
    # No --input: --genome's BAM/CRAM, decided later, as before.
    assert _parse("info")._command == "info"


def test_info_routed_vcf_reads_input_as_its_one_vcf(tmp_path):
    vcf = tmp_path / "calls.vcf.gz"
    vcf.write_bytes(b"")
    args = _parse("info", "--input", str(vcf))
    assert args.vcf_input is None and args._one_vcf_input


def test_info_keeps_detailed_for_a_chip_file(tmp_path):
    raw = tmp_path / "genome_v5.txt"
    raw.write_text("# rsid\tchromosome\tposition\tgenotype\n")
    args = _parse("info", "--input", str(raw), "--detailed")
    assert args._command == "info chip" and args.detailed


@pytest.mark.parametrize(
    ("name", "option", "message"),
    [
        ("calls.vcf", "--detailed", "--detailed is for a BAM/CRAM; calls.vcf is a VCF"),
        ("s.fastq", "--csv", "--csv is for a BAM/CRAM; s.fastq is a FASTQ"),
        ("genome_v5.txt", "--format=tsv", "--format is for a BAM/CRAM"),
        ("genome_v5.txt", "--no-cache", "--cache/--no-cache is for a BAM/CRAM"),
        ("cons.fa", None, "cons.fa is a FASTA"),
    ],
)
def test_info_refuses_what_the_input_kind_does_not_take(
    tmp_path, capsys, name, option, message
):
    path = tmp_path / name
    path.write_text("# rsid\n" if name.endswith(".txt") else "")
    with pytest.raises(SystemExit) as exc:
        _parse("info", "--input", str(path), *([option] if option else []))
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_api_info_names_the_command_for_another_kind(tmp_path):
    vcf = tmp_path / "calls.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n")
    result = api.info.info(InfoParams(input=vcf), check=False)
    assert result.exit_code == 2
    assert "describe it with 'vcf info'" in result.error.message
