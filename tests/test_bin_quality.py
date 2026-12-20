"""Quality-only rewrite regressions for reads bin-quality (#2904)."""

import gzip
import hashlib
import json
import subprocess
from pathlib import Path

import pysam
import pytest

from wgsextract_cli import api
from wgsextract_cli.core.quality_binning import bin_qualities, quality_table
from wgsextract_cli.main import main


@pytest.mark.parametrize(
    "scheme,bins",
    [
        (
            "illumina8",
            [
                (0, 0, 0),
                (1, 1, 1),
                (2, 9, 6),
                (10, 19, 15),
                (20, 24, 22),
                (25, 29, 27),
                (30, 34, 33),
                (35, 39, 37),
                (40, 93, 40),
            ],
        ),
        ("rta3", [(0, 2, 2), (3, 14, 12), (15, 29, 23), (30, 93, 37)]),
    ],
)
def test_quality_table_every_score_and_edges(scheme, bins):
    table = quality_table(scheme)
    assert len(table) == 256
    for low, high, output in bins:
        for score in range(low, high + 1):
            assert table[score + 33] == output + 33
    assert table[:33] == bytes(range(33))
    assert table[127:] == bytes(range(127, 256))


def test_rta3_preserves_q30_and_q15_counts():
    quality = bytes(range(33, 127)) * 3
    binned = bin_qualities(b"A" * len(quality), quality, quality_table("rta3"))
    for threshold in (15, 30):
        assert sum(q >= threshold + 33 for q in quality) == sum(
            q >= threshold + 33 for q in binned
        )


def test_n_and_lowercase_n_keep_quality():
    assert bin_qualities(b"NnA", b"~!~", quality_table("illumina8")) == b"~!I"
    # A single '*' in FASTQ is a called-base Q9, not SAM's missing QUAL.
    assert bin_qualities(b"A", b"*", quality_table("illumina8")) == b"'"


def _fastq(mate=1):
    sequence = b"ACGT" * 10 + b"Nn"
    quality = bytes(range(33, 73)) + b"~!"
    return (
        b"@same/"
        + str(mate).encode()
        + b" comment\r\n"
        + sequence
        + b"\r\n+same\r\n"
        + quality
        + b"\r\n"
    )


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("paired", [False, True])
def test_fastq_quality_only_and_manifest(tmp_path, compressed, paired):
    source = tmp_path / ("r1.fastq.gz" if compressed else "r1.fastq")
    raw = _fastq()
    source.write_bytes(gzip.compress(raw) if compressed else raw)
    mate = tmp_path / "r2.fastq"
    if paired:
        mate.write_bytes(_fastq(2))
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, input_r2=mate if paired else None)
    )
    assert result.status == "ok"
    assert len(result.outputs) == (2 if paired else 1)
    for index, output in enumerate(result.outputs, 1):
        path = Path(output.path)
        assert path.parent == tmp_path / "WGSEv6"
        original = _fastq(index).splitlines(keepends=True)
        rewritten = gzip.decompress(path.read_bytes()).splitlines(keepends=True)
        assert rewritten[:3] == original[:3]
        assert (
            rewritten[3]
            == bin_qualities(
                original[1][:-2], original[3][:-2], quality_table("illumina8")
            )
            + b"\r\n"
        )
        assert path.read_bytes()[12:14] == b"BC"  # BGZF extra field
    assert source.read_bytes() == (gzip.compress(raw) if compressed else raw)
    manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
    assert manifest["metrics"]["scheme"] == "illumina8"
    assert (
        manifest["details"]["inputs"][0]["sha256"]
        == hashlib.sha256(source.read_bytes()).hexdigest()
    )
    assert manifest["metrics"]["size_before_bytes"] == source.stat().st_size + (
        mate.stat().st_size if paired else 0
    )
    assert manifest["metrics"]["size_after_bytes"] == sum(
        Path(output.path).stat().st_size for output in result.outputs
    )


def _alignment(tmp_path, fmt, version):
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\n" + "A" * 1000 + "\n")
    pysam.faidx(str(ref))
    bam = tmp_path / "input.bam"
    header = {
        "HD": {"VN": "1.6", "SO": "unsorted"},
        "SQ": [{"SN": "chr1", "LN": 1000}],
        "RG": [{"ID": "rg", "SM": "sample"}],
        "PG": [{"ID": "wgsextract-bin-quality", "PN": "original"}],
        "CO": ["Keep this comment"],
    }
    with pysam.AlignmentFile(str(bam), "wb", header=header) as output:
        for ordinal in range(4):
            read = pysam.AlignedSegment(output.header)
            read.query_name = "duplicate"
            read.query_sequence = "A" * 40 + "NN"
            read.query_qualities = list(range(40)) + [0, 1]
            read.flag = 0
            read.reference_id = 0
            read.reference_start = ordinal * 42
            read.mapping_quality = 60
            read.cigarstring = "42M"
            read.set_tags(
                [
                    ("RG", "rg"),
                    ("NM", 2),
                    ("MD", "40A0A0"),
                    ("XX", "unchanged"),
                    ("XF", 1.25),
                ]
            )
            output.write(read)
        read.query_name = "missing-qualities"
        read.query_qualities = None
        output.write(read)
    if fmt == "bam":
        return bam, ref
    cram = tmp_path / "input.cram"
    subprocess.run(
        [
            "samtools",
            "view",
            "--no-PG",
            "-C",
            "-T",
            str(ref),
            "--output-fmt-option",
            f"version={version}",
            "--output-fmt-option",
            "store_md=1",
            "--output-fmt-option",
            "store_nm=1",
            "-o",
            str(cram),
            str(bam),
        ],
        check=True,
    )
    return cram, ref


@pytest.mark.parametrize(
    "fmt,version", [("bam", None), ("cram", "3.0"), ("cram", "3.1")]
)
@pytest.mark.parametrize("scheme", ["illumina8", "rta3"])
def test_alignment_only_qual_changes(tmp_path, fmt, version, scheme):
    source, ref = _alignment(tmp_path, fmt, version)
    original_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, ref=ref, scheme=scheme)
    )
    output = Path(result.outputs[0].path)

    def sam(path):
        options = ["--input-fmt-option", "decode_md=0"] if fmt == "cram" else []
        return subprocess.check_output(
            ["samtools", "view", "--no-PG", "-h", "-T", str(ref), *options, str(path)]
        ).splitlines()

    before, after = sam(source), sam(output)
    headers_before = [line for line in before if line.startswith(b"@")]
    headers_after = [line for line in after if line.startswith(b"@")]
    assert headers_after[:-1] == headers_before
    assert b"ID:wgsextract-bin-quality.1" in headers_after[-1]
    assert scheme.encode() in headers_after[-1]
    records_before = [line.split(b"\t") for line in before if not line.startswith(b"@")]
    records_after = [line.split(b"\t") for line in after if not line.startswith(b"@")]
    assert len(records_before) == len(records_after) == 5
    for old, new in zip(records_before, records_after, strict=True):
        assert new[:10] == old[:10]
        assert sorted(new[11:]) == sorted(old[11:])
        assert new[10] == (
            bin_qualities(old[9], old[10], quality_table(scheme))
            if old[10] != b"*"
            else b"*"
        )
    assert hashlib.sha256(source.read_bytes()).hexdigest() == original_digest
    if fmt == "cram":
        assert output.read_bytes()[:6] == source.read_bytes()[:6]


def test_refuses_already_binned_input(tmp_path):
    source = tmp_path / "binned.fastq"
    source.write_bytes(b"@read\nACGT\n+\nFFFF\n")
    result = api.reads.bin_quality(api.ReadsBinQualityParams(input=source), check=False)
    assert result.status == "failed"
    assert "already binned" in result.error.message
    assert not result.outputs


@pytest.mark.parametrize("destination", ["input", "existing", "symlink"])
def test_refuses_overwrite(tmp_path, destination):
    source = tmp_path / "input.fastq"
    source.write_bytes(_fastq())
    output = source if destination == "input" else tmp_path / "output.fastq.gz"
    if destination == "existing":
        output.write_bytes(b"do not replace")
    elif destination == "symlink":
        output.symlink_to(source)
    before = source.read_bytes()
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, output=output), check=False
    )
    assert result.status == "failed"
    assert not result.outputs
    assert source.read_bytes() == before
    if destination == "existing":
        assert output.read_bytes() == b"do not replace"


def test_refuses_mismatched_pairs_without_publishing(tmp_path):
    source, mate = tmp_path / "r1.fastq", tmp_path / "r2.fastq"
    source.write_bytes(_fastq())
    mate.write_bytes(_fastq(2).replace(b"same", b"different"))
    result = api.reads.bin_quality(
        api.ReadsBinQualityParams(input=source, input_r2=mate), check=False
    )
    assert result.status == "failed"
    assert not result.outputs


def test_bin_quality_help(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["reads", "bin-quality", "--help"])
    assert exit_info.value.code == 0
    text = capsys.readouterr().out
    assert "illumina8" in text and "rta3" in text
    assert "lossy" in text and "WGSEv6" in text
