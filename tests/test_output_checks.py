"""Commands warn when they succeed with an empty result."""

import gzip
import logging
import struct
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import bgzip_index, needs_htslib
from tests.vep_pgs_helpers import BGZF_EOF, bgzf_block, bgzip_index_fast
from wgsextract_cli.core import output_checks
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import run_command

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = needs_htslib


def _vcf(path: Path, records: list[str], tags: tuple[str, ...] = ("SCORE",)) -> str:
    plain = path.with_suffix("")
    plain.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=100000>\n"
        + "".join(
            f'##INFO=<ID={t},Number=.,Type=String,Description="t">\n' for t in tags
        )
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + "".join(records),
        encoding="utf-8",
    )
    return bgzip_index_fast(plain) if _pysam is not None else bgzip_index(plain)


def _write_bam(
    path: Path, contig: str, length: int, *, with_read: bool = False
) -> Path:
    if _pysam is not None:
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": contig, "LN": length}]}
        with _pysam.AlignmentFile(str(path), "wb", header=header) as out:
            if with_read:
                rec = _pysam.AlignedSegment(out.header)
                rec.query_name = "r1"
                rec.flag = 0
                rec.reference_id = 0
                rec.reference_start = 9
                rec.mapping_quality = 60
                rec.cigar = ((0, 4),)
                rec.query_sequence = "ACGT"
                rec.query_qualities = _pysam.qualitystring_to_array("IIII")
                out.write(rec)
        return path
    sam = path.with_suffix(".sam")
    body = f"r1\t0\t{contig}\t10\t60\t4M\t*\t0\t0\tACGT\tIIII\n" if with_read else ""
    sam.write_text(f"@SQ\tSN:{contig}\tLN:{length}\n{body}", encoding="utf-8")
    subprocess.run(
        [get_tool_path("samtools"), "view", "-b", "-o", str(path), str(sam)],
        check=True,
    )
    return path


def _index_bam(path: Path) -> None:
    if _pysam is not None:
        _pysam.index(str(path))
    else:
        subprocess.run([get_tool_path("samtools"), "index", str(path)], check=True)


def _records(n: int, scored: set[int] = frozenset()) -> list[str]:
    return [
        f"chr1\t{i + 1}\t.\tA\tG\t50\tPASS\t{'SCORE=1.5' if i in scored else '.'}\n"
        for i in range(n)
    ]


def test_no_variants_warns_naming_the_reference(tmp_path, caplog):
    empty = _vcf(tmp_path / "empty.vcf.gz", [])
    some = _vcf(tmp_path / "some.vcf.gz", _records(3))
    with caplog.at_level(logging.WARNING):
        output_checks.warn_if_no_variants(some, "/ref/hg38.fa", "chrM")
        assert not caplog.records
        output_checks.warn_if_no_variants(empty, "/ref/hg38.fa", "chrM")
    assert "No variants were called in chrM" in caplog.text
    assert "/ref/hg38.fa" in caplog.text


def _htsjdk_index(vcf: str) -> str:
    """Re-index ``vcf`` like htsjdk (GATK), whose .tbi has no record counts:
    htslib's index less its per-contig pseudo-bins, so --nrecords reports 0."""
    if _pysam is not None:
        _pysam.tabix_index(vcf, preset="vcf", force=True)
    else:
        run_command([get_tool_path("tabix"), "-f", "-p", "vcf", vcf])
    data = gzip.decompress(Path(f"{vcf}.tbi").read_bytes())
    n_ref, *_, l_nm = struct.unpack_from("<8i", data, 4)
    pos = 36 + l_nm
    out = bytearray(data[:pos])
    for _ in range(n_ref):
        (n_bin,) = struct.unpack_from("<i", data, pos)
        pos += 4
        bins = []
        for _ in range(n_bin):
            bin_id, n_chunk = struct.unpack_from("<Ii", data, pos)
            end = pos + 8 + 16 * n_chunk
            if bin_id != 37450:  # the pseudo-bin holding the counts
                bins.append(data[pos:end])
            pos = end
        out += struct.pack("<i", len(bins)) + b"".join(bins)
        (n_intv,) = struct.unpack_from("<i", data, pos)
        out += data[pos : pos + 4 + 8 * n_intv]
        pos += 4 + 8 * n_intv
    Path(f"{vcf}.tbi").write_bytes(gzip.compress(bytes(out + data[pos:])))
    return vcf


def test_gatk_style_zero_index_does_not_warn_for_real_records(tmp_path, caplog):
    vcf = _htsjdk_index(_vcf(tmp_path / "gatk.vcf.gz", _records(3)))
    with caplog.at_level(logging.WARNING):
        output_checks.warn_if_no_variants(vcf, "/ref/hg38.fa", "chr1")
    assert not caplog.records


def test_record_count_comes_from_the_index_or_the_records(tmp_path):
    counted = _vcf(tmp_path / "counted.vcf.gz", _records(3))
    assert output_checks.vcf_record_count(counted) == 3
    # A zero from an index without counts is confirmed from the records.
    uncounted = _htsjdk_index(_vcf(tmp_path / "uncounted.vcf.gz", _records(3)))
    assert output_checks.vcf_record_count(uncounted) is None
    empty = _htsjdk_index(_vcf(tmp_path / "empty.vcf.gz", []))
    assert output_checks.vcf_record_count(empty) == 0
    Path(empty).write_bytes(b"not a VCF")
    assert output_checks.vcf_record_count(empty) is None


def test_a_zero_count_is_confirmed_from_the_first_record_alone(tmp_path):
    """Confirming an htsjdk zero must not decode the whole VCF: this one holds
    40 million records in a few MB (one BGZF block repeated)."""
    vcf = Path(_htsjdk_index(_vcf(tmp_path / "big.vcf.gz", _records(1))))
    body = bgzf_block("".join(_records(2000)).encode("utf-8"))
    prefix = vcf.read_bytes().removesuffix(BGZF_EOF)
    chunk = body * 200
    with vcf.open("wb") as stream:
        stream.write(prefix)
        for _ in range(100):
            stream.write(chunk)
        stream.write(BGZF_EOF)

    start = time.monotonic()
    assert output_checks.vcf_record_count(vcf) is None
    assert time.monotonic() - start < 10


def test_a_counted_index_is_trusted_without_reading_records(tmp_path):
    vcf = _vcf(tmp_path / "counted.vcf.gz", _records(3))
    plain = tmp_path / "corrupt.vcf"
    plain.write_text(
        gzip.decompress(Path(vcf).read_bytes()).decode().replace("\t2\t", "\tx\t"),
        encoding="utf-8",
    )
    if _pysam is not None:
        _pysam.tabix_compress(str(plain), str(vcf), force=True)
    else:
        run_command([get_tool_path("bgzip"), "-f", "-o", vcf, str(plain)])
    assert output_checks.vcf_record_count(vcf) == 3


def test_unreadable_vcf_does_not_warn(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        output_checks.warn_if_no_variants(tmp_path / "gone.vcf.gz")
    assert not caplog.records


def test_no_reads_warns(tmp_path, caplog):
    bam = _write_bam(tmp_path / "x.bam", "chrY", 1000, with_read=False)
    with caplog.at_level(logging.WARNING):
        output_checks.warn_if_no_reads(bam, "chrY reads", "a female sample has none")
    assert "has no reads" in caplog.text and "female" in caplog.text


@pytest.mark.parametrize(
    ("n", "scored", "warns"),
    [
        (1000, set(), True),  # a whole sample's worth, none scored: wrong build
        (1000, {999}, False),  # one scored, even the last record
        (10, set(), False),  # a small VCF can miss every annotation
    ],
)
def test_nothing_annotated_warns_only_for_a_large_vcf(
    tmp_path, caplog, n, scored, warns
):
    vcf = _vcf(tmp_path / "a.vcf.gz", _records(n, scored))
    with caplog.at_level(logging.WARNING):
        output_checks.warn_if_nothing_annotated(vcf, "CHROM,POS,INFO/SCORE", "Test")
    assert ("got a Test value" in caplog.text) == warns


@pytest.mark.parametrize(
    ("columns", "tag"),
    [("CLNSIG,CLNDN", "CLNSIG"), ("INFO/GNOMAD_AF:=INFO/AF", "GNOMAD_AF")],
)
def test_nothing_annotated_reads_each_callers_column_form(
    tmp_path, caplog, columns, tag
):
    # ClinVar names bare INFO tags; gnomAD's VCF path renames AF into GNOMAD_AF.
    records = [r.replace("SCORE=1.5", f"{tag}=x") for r in _records(1000)]
    vcf = _vcf(tmp_path / "a.vcf.gz", records, tags=(tag,))
    with caplog.at_level(logging.WARNING):
        output_checks.warn_if_nothing_annotated(vcf, columns, "Test")
    assert "got a Test value" in caplog.text


def test_read_presence_uses_the_index_or_stops_at_the_first_read(tmp_path):
    full = _write_bam(tmp_path / "full.bam", "chr1", 1000, with_read=True)
    empty = _write_bam(tmp_path / "empty.bam", "chr1", 1000, with_read=False)
    # Unindexed: the first-read probe.
    assert output_checks.bam_has_reads(full) is True
    assert output_checks.bam_has_reads(empty) is False
    # Indexed: idxstats, where zero reads is a valid answer.
    for bam in (full, empty):
        _index_bam(bam)
    assert output_checks.bam_has_reads(full) is True
    assert output_checks.bam_has_reads(empty) is False


def test_3157_first_line_probe_has_deadline(monkeypatch):
    import subprocess
    import sys
    import threading

    from wgsextract_cli.core import output_checks

    monkeypatch.setattr(output_checks, "PROBE_TIMEOUT", 0.05, raising=False)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(1)"],
        stdout=subprocess.PIPE,
        text=True,
    )
    guard = threading.Timer(3, proc.kill)
    guard.start()
    try:
        assert output_checks._first_line_or_none(proc) is None
        assert proc.returncode is not None
        assert proc.stdout.closed
    finally:
        guard.cancel()
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_3157_first_line_decode_error_reaps_child():
    import subprocess
    import sys

    from wgsextract_cli.core.output_checks import _first_line_or_none

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os,time; os.write(1, b'\\xff\\n'); time.sleep(30)",
        ],
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert _first_line_or_none(proc) is None
        assert proc.returncode is not None
        assert proc.stdout.closed
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


@pytest.mark.parametrize("expires", [False, True])
def test_3157_annotation_scan_has_separate_deadline(monkeypatch, caplog, expires):
    import sys

    children = []

    def slow_scan(*args, **kwargs):
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(0.3)"],
            stdout=subprocess.PIPE,
            text=True,
        )
        children.append(child)
        return child

    monkeypatch.setattr(output_checks, "popen", slow_scan)
    monkeypatch.setattr(output_checks, "PROBE_TIMEOUT", 0.01)
    monkeypatch.setattr(
        output_checks, "ANNOTATION_SCAN_TIMEOUT", 0.05 if expires else 10, raising=False
    )
    with caplog.at_level(logging.WARNING):
        assert output_checks.vcf_has_info("sample.vcf.gz", "SCORE") is (
            None if expires else False
        )
    assert ("timed out" in caplog.text) is expires
    assert children[0].returncode is not None
    assert children[0].stdout.closed
