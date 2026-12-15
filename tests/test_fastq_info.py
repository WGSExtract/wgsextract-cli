"""fastq info, and `info --input` describing any kind of sample file through
that kind's own command (fastq info, vcf info, info chip)."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from tests._vcf_cli_helpers import install_cached_build_parser
from tests.cli_helpers import parse_wgsextract
from wgsextract_cli import api
from wgsextract_cli.api import FastqInfoParams, InfoParams
from wgsextract_cli.commands.fastq_info import compression, interleaved
from wgsextract_cli.core.input_kinds import input_kind

SEQ, QUAL = "ACGTACGTACGTACGTACGT", "IIIIIIIIIIIIIIIIIIII"


@pytest.fixture(autouse=True)
def _cached_cli_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    install_cached_build_parser(monkeypatch)


def _read(lane: int, n: int, mate: int, flowcell: str = "HFLOWCELL") -> str:
    return f"@A00123:8:{flowcell}:{lane}:1101:{1000 + n}:2000 {mate}:N:0:ACGT\n{SEQ}\n+\n{QUAL}\n"


def _fastq(path: Path, reads: list[str]) -> Path:
    path.write_bytes(gzip.compress("".join(reads).encode(), compresslevel=1))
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
    plain.write_text(_read(1, 0, 1), encoding="utf-8")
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
    return parse_wgsextract(*argv)[0]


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
    raw.write_text("# rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8")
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
    path.write_text("# rsid\n" if name.endswith(".txt") else "", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        _parse("info", "--input", str(path), *([option] if option else []))
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_api_info_names_the_command_for_another_kind(tmp_path):
    vcf = tmp_path / "calls.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    result = api.info.info(InfoParams(input=vcf), check=False)
    assert result.exit_code == 2
    assert "describe it with 'vcf info'" in result.error.message


def test_base_total_is_not_rounded_through_the_mean(tmp_path):
    # PR #1937 review: 20 + 20 + 21 bases are 61, not 3 x round(20.3).
    reads = [
        f"@r{n}\n{'A' * length}\n+\n{'I' * length}\n"
        for n, length in enumerate((20, 20, 21))
    ]
    path = _fastq(tmp_path / "x.fastq.gz", reads)
    details = api.fastq.info(FastqInfoParams(input=path)).details
    assert details["bases"] == 61 and details["files"][0]["mean_read_length"] == 20.3


def test_a_highly_compressible_fastq_is_reported_as_estimated(tmp_path):
    # PR #1937 review: under 4 MiB compressed but over the 16 MiB decoded
    # sample, so its count is extrapolated.
    record = f"@r\n{'A' * 200}\n+\n{'I' * 200}\n".encode()
    path = tmp_path / "big.fastq.gz"
    path.write_bytes(gzip.compress(record * 45_000, compresslevel=1))
    assert path.stat().st_size < 4 << 20
    details = api.fastq.info(FastqInfoParams(input=path)).details
    assert details["estimated"] and details["files"][0]["estimated"]


def test_genome_with_a_configured_fastq_input_still_describes_its_bam(tmp_path):
    # PR #1937 review: an input that came from config, not typed, doesn't
    # choose the command when --genome names the sample.
    fastq = tmp_path / "s_R1.fastq.gz"
    fastq.write_bytes(b"")
    args, _ = parse_wgsextract("info", "--genome", "joe")
    args.input = str(fastq)
    args._command, args._explicit_dests = "info", {"genome"}
    import argparse

    from wgsextract_cli.cli.info_routing import route_info

    route_info(args, argparse.ArgumentParser())
    assert args._command == "info"


def test_fastq_info_is_offered_as_read_only():
    from wgsextract_cli.api._runtime import READ_ONLY_COMMANDS

    assert "fastq info" in READ_ONLY_COMMANDS
