import gzip
import random
import shutil
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.htslib_helpers import needs_tools, sam_to_bam
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.core.alignment import read_counts as read_counts
from wgsextract_cli.core.errors import WGSExtractError

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_THIS_FILE = Path(__file__).resolve()


@cache
def _fastq(reads=100):
    rng = random.Random(23)
    return b"".join(
        b"@read%d\n%s\n+\n%s\n"
        % (
            i,
            "".join(rng.choices("ACGT", k=150)).encode(),
            "".join(rng.choices("ABCDEFGHI", k=150)).encode(),
        )
        for i in range(reads)
    )


@cache
def _gzip_fastq(reads: int = 100) -> bytes:
    return gzip.compress(_fastq(reads))


def _cap_decoded_sample(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    """Ensure ``_decoded_prefix`` uses ``limit`` even when its default was bound at import."""
    kwdefaults = getattr(read_counts._decoded_prefix, "__kwdefaults__", None)
    if (
        isinstance(kwdefaults, dict)
        and "decoded_limit" in kwdefaults
        and kwdefaults["decoded_limit"] is not None
    ):
        monkeypatch.setitem(kwdefaults, "decoded_limit", limit)


def _write_bam_from_sam(
    records: list[str], bam_path: Path, *, index: bool = False
) -> str:
    if _pysam is None:
        return sam_to_bam(records, bam_path)
    header_lines = [line for line in records if line.startswith("@")]
    body_lines = [line for line in records if not line.startswith("@")]
    header = _pysam.AlignmentHeader.from_text("\n".join(header_lines) + "\n")
    with _pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
        for line in body_lines:
            out.write(_pysam.AlignedSegment.fromstring(line, out.header))
    if index:
        _pysam.index(str(bam_path))
    return str(bam_path)


def _build_record_limit_bam(bam_path: Path) -> str:
    if _pysam is not None:
        header = {"HD": {"VN": "1.6", "SO": "coordinate"}}
        q4 = _pysam.qualitystring_to_array("IIII")
        q10 = _pysam.qualitystring_to_array("I" * 10)
        q1000 = _pysam.qualitystring_to_array("I" * 1000)
        with _pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
            for flag in (77 | 0x800, 77 | 0x100, 4):
                seg = _pysam.AlignedSegment(out.header)
                seg.query_name = "skip"
                seg.flag = flag
                seg.query_sequence = "AAAA"
                seg.query_qualities = q4
                out.write(seg)
            for i in range(4100):
                seg = _pysam.AlignedSegment(out.header)
                seg.query_name = f"r{i}"
                seg.flag = 77
                if i < 4096:
                    seg.query_sequence = "A" * 10
                    seg.query_qualities = q10
                else:
                    seg.query_sequence = "A" * 1000
                    seg.query_qualities = q1000
                out.write(seg)
        return str(bam_path)
    records = ["@HD\tVN:1.6\tSO:unsorted"]
    for i in range(4100):
        length = 10 if i < 4096 else 1000
        records.append(f"r{i}\t77\t*\t0\t0\t*\t*\t0\t0\t{'A' * length}\t{'I' * length}")
    for flag in (4, 77 | 0x100, 77 | 0x800):
        records.insert(1, f"skip\t{flag}\t*\t0\t0\t*\t*\t0\t0\tAAAA\tIIII")
    return sam_to_bam(records, bam_path)


def _build_unpaired_bound_bam(bam_path: Path) -> str:
    if _pysam is not None:
        header = {"HD": {"VN": "1.6", "SO": "coordinate"}}
        q1 = _pysam.qualitystring_to_array("I")
        q4 = _pysam.qualitystring_to_array("IIII")
        with _pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
            for i in range(4096):
                seg = _pysam.AlignedSegment(out.header)
                seg.query_name = f"single{i}"
                seg.flag = 4
                seg.query_sequence = "A"
                seg.query_qualities = q1
                out.write(seg)
            tail = _pysam.AlignedSegment(out.header)
            tail.query_name = "tail"
            tail.flag = 77
            tail.query_sequence = "AAAA"
            tail.query_qualities = q4
            out.write(tail)
        return str(bam_path)
    records = ["@HD\tVN:1.6\tSO:unsorted"]
    records.extend(f"single{i}\t4\t*\t0\t0\t*\t*\t0\t0\tA\tI" for i in range(4096))
    records.append("tail\t77\t*\t0\t0\t*\t*\t0\t0\tAAAA\tIIII")
    return sam_to_bam(records, bam_path)


@pytest.fixture(scope="session")
def _read_counts_bams(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    names = (
        "limit.bam",
        "largest.bam",
        "ont.bam",
        "unpaired_bound.bam",
        "tail.bam",
        "tail.bam.bai",
    )

    def build(root: Path) -> None:
        _build_record_limit_bam(root / "limit.bam")

        largest_records = [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:c\tLN:100",
            # A secondary record with a long tag: name 3+1, one CIGAR op, 10 bases
            # (5 packed + 10 qualities), XA:Z (3 + 500 + NUL), XS:i (3 + 4) and a
            # three-value B array (8 + 3 values at up to 4 bytes each).
            f"big\t256\tc\t1\t0\t10M\t*\t0\t0\tACGTACGTAC\tIIIIIIIIII\tXA:Z:{'x' * 500}"
            "\tXS:i:7\tZB:B:s,1,2,3",
            *(
                f"r{i}\t77\t*\t0\t0\t*\t*\t0\t0\t{'A' * 150}\t{'I' * 150}\tNM:i:0"
                for i in range(10)
            ),
        ]
        _write_bam_from_sam(largest_records, root / "largest.bam")

        ont_records = [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:c\tLN:100000",
            f"r0\t2048\tc\t1\t0\t9M\t*\t0\t0\t{'A' * 9}\t{'5' * 9}",
            *(
                f"r{i}\t4\t*\t0\t0\t*\t*\t0\t0\t{'A' * n}\t{'5' * n}"
                for i, n in enumerate((20_000, 40_000))
            ),
        ]
        _write_bam_from_sam(ont_records, root / "ont.bam")

        _build_unpaired_bound_bam(root / "unpaired_bound.bam")

        tail_records = ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:c\tLN:1000"]
        for i in range(5):
            tail_records += [
                f"p{i}\t99\tc\t{i + 1}\t60\t4M\t=\t{i + 101}\t104\tACGT\tIIII",
                f"p{i}\t355\tc\t{i + 1}\t0\t4M\t=\t{i + 101}\t104\tACGT\tIIII",
            ]
        tail_records += [
            f"p{i}\t147\tc\t{i + 101}\t60\t4M\t=\t{i + 1}\t-104\tACGT\tIIII"
            for i in range(5)
        ]
        tail_records += [
            "both\t205\t*\t0\t0\t*\t*\t0\t0\tACGT\tIIII",
            "se\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\tIIII",
        ]
        _write_bam_from_sam(tail_records, root / "tail.bam", index=True)

    cached = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "read-counts"),
        b"read-counts-bams-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=names,
        build=build,
    )
    return {
        "limit": cached / "limit.bam",
        "largest": cached / "largest.bam",
        "ont": cached / "ont.bam",
        "unpaired_bound": cached / "unpaired_bound.bam",
        "tail": cached / "tail.bam",
    }


@needs_tools("samtools")
def test_alignment_length_samples_only_primary_pairs_and_stops_at_record_limit(
    tmp_path, _read_counts_bams
):
    assert read_counts.alignment_read_length(_read_counts_bams["limit"]) == 10
    assert read_counts.alignment_read_length(tmp_path / "missing.bam") is None


@needs_tools("samtools")
def test_alignment_sample_reports_the_largest_bam_record_of_any_kind(_read_counts_bams):
    sample = read_counts.alignment_sample(_read_counts_bams["largest"])
    assert sample.read_length == 150
    assert sample.max_record_bytes == 4 + 4 + 15 + 504 + 7 + 20


def test_fasta_read_length_samples_wrapped_and_gzipped_reads(tmp_path):
    """#484 review: long-read FASTA inputs fell back to a 20 kb mean."""
    reads = "".join(
        f">r{i}\n" + "\n".join(["A" * 60] * (n // 60)) + "\n"
        for i, n in enumerate((60_000, 120_000))
    )
    path = tmp_path / "reads.fa.gz"
    path.write_bytes(gzip.compress(reads.encode()))
    assert read_counts.fasta_read_length(path) == 90_000


@needs_tools("samtools")
def test_single_end_sample_averages_long_reads_but_not_their_supplementaries(
    _read_counts_bams,
):
    """#475: minimap2's long-read buffers scale with the input's read length,
    which the paired-only sample never saw."""
    source = _read_counts_bams["ont"]
    assert read_counts.alignment_sample(source).read_length is None
    sample = read_counts.alignment_sample(source, single_end=True)
    assert sample.read_length == 30_000


@needs_tools("samtools")
def test_alignment_length_sampling_bounds_unpaired_input_scanning(_read_counts_bams):
    assert (
        read_counts.alignment_read_length(_read_counts_bams["unpaired_bound"]) is None
    )


@needs_tools("samtools")
@pytest.mark.parametrize("indexed", [False, True])
def test_unpaired_sample_checks_the_start_and_the_unmapped_tail(
    tmp_path, indexed, _read_counts_bams
):
    if indexed:
        bam = str(_read_counts_bams["tail"])
    else:
        unindexed = tmp_path / "x.bam"
        shutil.copy2(_read_counts_bams["tail"], unindexed)
        bam = str(unindexed)
    sample = read_counts.unpaired_sample(bam, limit=4)
    # The first four primary records are paired; only the indexed tail is seen.
    assert sample == ((6, 2, "both") if indexed else (4, 0, None))
    assert read_counts.unpaired_sample(bam, limit=100) == (12, 2, "both")


@needs_tools("samtools")
def test_unpaired_sample_does_not_count_a_failed_index_query_as_empty(
    tmp_path, _read_counts_bams
):
    bam = tmp_path / "tail.bam"
    shutil.copy2(_read_counts_bams["tail"], bam)
    (tmp_path / "tail.bam.bai").write_bytes(b"broken index")
    assert read_counts.unpaired_sample(bam, limit=100).unpaired == 2
    with pytest.raises(WGSExtractError, match="pairing"):
        read_counts.unpaired_sample(bam, limit=4)


@pytest.mark.parametrize("compressed", [False, True])
def test_small_fastqs_count_both_mates_exactly(tmp_path, compressed):
    pair = [tmp_path / f"r{i}.fq" for i in (1, 2)]
    payload = _gzip_fastq(123) if compressed else _fastq(123)
    for path in pair:
        path.write_bytes(payload)
    assert read_counts.fastq_input_reads(*pair) == 246
    assert read_counts.fastq_input_reads(pair[0]) == 123


@pytest.mark.parametrize("compressed", [False, True])
def test_sampled_length_weights_different_mate_lengths_and_read_counts(
    tmp_path, compressed
):
    pair = [tmp_path / f"r{i}.fq" for i in (1, 2)]
    for path, count, length in zip(pair, (2, 3), (100, 300), strict=True):
        data = (b"@r\n" + b"A" * length + b"\n+\n" + b"I" * length + b"\n") * count
        path.write_bytes(gzip.compress(data) if compressed else data)
    assert read_counts.fastq_input_statistics(*pair) == read_counts.FastqStatistics(
        5, 220, exact=True
    )


@pytest.mark.parametrize("compressed", [False, True])
def test_bounded_sample_extrapolates_file_size_including_gzip_members(
    tmp_path, monkeypatch, compressed
):
    data = _fastq(200)
    member = _gzip_fastq(200) if compressed else data
    monkeypatch.setattr(read_counts, "_DECODED_SAMPLE_BYTES", len(data) * 2 + 19)
    _cap_decoded_sample(monkeypatch, len(data) * 2 + 19)
    monkeypatch.setattr(read_counts, "_COMPRESSED_SAMPLE_BYTES", len(member) * 3)
    path = tmp_path / "reads.fq"
    path.write_bytes(member * 4)
    small = read_counts.fastq_statistics(path)
    assert small is not None
    assert small.reads == pytest.approx(800, rel=0.02)
    path.write_bytes(member * 40)
    large = read_counts.fastq_statistics(path)
    assert large is not None
    assert large.reads == pytest.approx(8000, rel=0.02)
    assert large.reads == pytest.approx(small.reads * 10, abs=10)


def test_sample_respects_compressed_byte_limit(tmp_path, monkeypatch):
    member = _gzip_fastq(200)
    path = tmp_path / "reads.gz"
    path.write_bytes(member * 20)
    monkeypatch.setattr(read_counts, "_COMPRESSED_SAMPLE_BYTES", len(member) * 2)
    assert read_counts.fastq_statistics(path) == read_counts.FastqStatistics(
        4000, 150, exact=False
    )


def test_gzip_read_ahead_does_not_bias_highly_compressed_reads(tmp_path, monkeypatch):
    data = b"@r\nACGT\n+\nIIII\n" * 10000
    member = gzip.compress(data)
    path = tmp_path / "repeats.gz"
    path.write_bytes(member * 40)
    monkeypatch.setattr(read_counts, "_DECODED_SAMPLE_BYTES", len(data) * 3)
    _cap_decoded_sample(monkeypatch, len(data) * 3)
    statistics = read_counts.fastq_statistics(path)
    assert statistics is not None
    assert statistics.reads == pytest.approx(400000, rel=0.02)


@pytest.mark.parametrize(
    "data",
    [b"", b"not fastq\n", b"@r\nA\n+\nII\n", _gzip_fastq()[:-5]],
    ids=["empty", "not-fastq", "bad-quality", "truncated-gzip"],
)
def test_unreadable_or_invalid_samples_do_not_omit_a_mate(tmp_path, data, caplog):
    good, bad = tmp_path / "good.fq", tmp_path / "bad.fq"
    good.write_bytes(_fastq())
    bad.write_bytes(data)
    assert read_counts.fastq_input_reads(good, bad) is None
    assert "Could not estimate input read count" in caplog.text
    assert read_counts.fastq_statistics(tmp_path / "missing.fq") is None


def test_streams_are_not_opened_or_consumed_for_sampling(tmp_path, monkeypatch):
    monkeypatch.setattr(
        read_counts.Path, "stat", lambda _: SimpleNamespace(st_mode=0, st_size=0)
    )
    monkeypatch.setattr(
        read_counts, "open", lambda *_a: pytest.fail("opened a stream"), raising=False
    )
    assert read_counts.fastq_statistics(tmp_path / "pipe") is None
