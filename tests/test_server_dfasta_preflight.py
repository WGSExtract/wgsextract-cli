"""Server preflight readiness tests for diploid consensus FASTA (.dfna) inputs."""

from __future__ import annotations

import gzip
import os
from pathlib import Path

from tests.htslib_helpers import needs_tools, write_fasta
from tests.server_helpers import _serve
from tests.test_server_contracts import validate
from wgsextract_cli.core.utils import run_command


def _write_plain_dfna(
    path: Path,
    *,
    chrom: str = "chr1",
    seq: str = "ACGTACGTAC",
    reference: str = "GRCh38",
    sample: str = "S1",
    make_fai: bool = True,
) -> Path:
    header = (
        f">{chrom} [name={sample}] [reference={reference}] [LN={len(seq)}]\n{seq}\n"
    )
    path.write_text(header, encoding="utf-8")
    if make_fai:
        offset = len(header.splitlines(keepends=True)[0].encode("utf-8"))
        Path(f"{path}.fai").write_text(
            f"{chrom}\t{len(seq)}\t{offset}\t{len(seq)}\t{len(seq) + 1}\n",
            encoding="utf-8",
        )
    return path


def test_dfasta_preflight_ready_and_missing_index_warns(tmp_path: Path) -> None:
    indexed = _write_plain_dfna(tmp_path / "indexed.dfna", make_fai=True)
    unindexed = _write_plain_dfna(tmp_path / "unindexed.dfna", make_fai=False)
    broken = tmp_path / "broken.dfna"
    broken.write_text("not a fasta header\nACGT\n", encoding="utf-8")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(indexed)}},
        )
        assert status == 200 and report["ready"], report
        validate(report, "Estimate")
        assert report["diagnostics"] == []

        # Missing .fai warns (sequential fallback), does not block.
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(unindexed)}},
        )
        assert status == 200 and report["ready"], report
        codes = {item["code"]: item["severity"] for item in report["diagnostics"]}
        assert codes.get("index_missing") == "warning"

        # Unreadable header blocks with dfasta_header_unreadable.
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(broken)}},
        )
        assert status == 200 and not report["ready"], report
        codes = {item["code"]: item["severity"] for item in report["diagnostics"]}
        assert codes.get("dfasta_header_unreadable") == "error"


def test_dfasta_preflight_stale_index_and_plain_gzip(tmp_path: Path) -> None:
    stale = _write_plain_dfna(tmp_path / "stale.dfna", make_fai=True)
    fai = Path(f"{stale}.fai")
    now = stale.stat().st_mtime
    os.utime(fai, (now - 120, now - 120))

    plain_gz = tmp_path / "plain.dfna.gz"
    with gzip.open(plain_gz, "wt", encoding="utf-8") as stream:
        stream.write(">chr1 [name=S1] [reference=GRCh38] [LN=8]\nACGTACGT\n")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(stale)}},
        )
        assert status == 200 and report["ready"], report
        assert any(
            item["code"] == "index_stale" and item["severity"] == "warning"
            for item in report["diagnostics"]
        )

        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(plain_gz)}},
        )
        assert status == 200 and report["ready"], report
        assert any(
            item["code"] == "dfasta_not_bgzf" and item["severity"] == "warning"
            for item in report["diagnostics"]
        )


def test_dfasta_preflight_build_mismatch_compare_and_phase(tmp_path: Path) -> None:
    hg38_a = _write_plain_dfna(tmp_path / "child_38.dfna", reference="GRCh38")
    hg38_b = _write_plain_dfna(tmp_path / "mom_38.dfna", reference="GRCh38")
    hg19_b = _write_plain_dfna(tmp_path / "other_19.dfna", reference="GRCh37")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, ok_cmp = client.request(
            "POST",
            "/estimate",
            {
                "op": "raw/compare",
                "params": {"input": str(hg38_a), "input2": str(hg38_b)},
            },
        )
        assert status == 200 and ok_cmp["ready"], ok_cmp

        status, bad_cmp = client.request(
            "POST",
            "/estimate",
            {
                "op": "raw/compare",
                "params": {"input": str(hg38_a), "input2": str(hg19_b)},
            },
        )
        assert status == 200 and not bad_cmp["ready"], bad_cmp
        assert any(
            item["code"] == "assembly_mismatch" and item["severity"] == "error"
            for item in bad_cmp["diagnostics"]
        )

        status, ok_phase = client.request(
            "POST",
            "/estimate",
            {
                "op": "raw/phase",
                "params": {"input": str(hg38_a), "mother": str(hg38_b)},
            },
        )
        assert status == 200 and ok_phase["ready"], ok_phase

        status, bad_phase = client.request(
            "POST",
            "/estimate",
            {
                "op": "raw/phase",
                "params": {"input": str(hg38_a), "mother": str(hg19_b)},
            },
        )
        assert status == 200 and not bad_phase["ready"], bad_phase
        assert any(
            item["code"] == "assembly_mismatch" and item["severity"] == "error"
            for item in bad_phase["diagnostics"]
        )


def test_dfasta_preflight_microarray_no_ref_and_relate_pair(tmp_path: Path) -> None:
    s1 = _write_plain_dfna(tmp_path / "s1.dfna", reference="GRCh38", sample="S1")
    s2 = _write_plain_dfna(tmp_path / "s2.dfna", reference="GRCh38", sample="S2")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # Microarray export from dFASTA should not require a reference FASTA.
        status, micro = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {"input": str(s1), "formats": "combined_v5"},
            },
        )
        assert status == 200, micro
        assert not any(
            item["code"] == "reference_unconfirmed" for item in micro["diagnostics"]
        ), micro

        # Relatedness pair check accepts two dFASTA files.
        status, relate = client.request(
            "POST",
            "/estimate",
            {
                "op": "ancestry/relate",
                "params": {
                    "inputs": [str(s1), str(s2)],
                    "require_pair": True,
                },
            },
        )
        assert status == 200 and relate["ready"], relate
        assert not any(
            item["code"] == "relatedness_needs_pair" for item in relate["diagnostics"]
        )

        # Single dFASTA triggers relatedness_needs_pair when require_pair is set.
        status, relate_one = client.request(
            "POST",
            "/estimate",
            {
                "op": "ancestry/relate",
                "params": {
                    "inputs": [str(s1)],
                    "require_pair": True,
                },
            },
        )
        assert status == 200 and not relate_one["ready"], relate_one
        assert any(
            item["code"] == "relatedness_needs_pair"
            for item in relate_one["diagnostics"]
        )


@needs_tools("bgzip", "samtools")
def test_dfasta_preflight_bgzf_indexed_ready(tmp_path: Path) -> None:
    plain = _write_plain_dfna(tmp_path / "sample.dfna", make_fai=False)
    run_command(["bgzip", str(plain)])
    bgz = tmp_path / "sample.dfna.gz"
    run_command(["samtools", "faidx", str(bgz)])

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(bgz)}},
        )
        assert status == 200 and report["ready"], report
        assert report["diagnostics"] == []


def test_dfasta_preflight_corrupt_gz_reports_unreadable_header(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.dfna.gz"
    # Valid gzip magic header followed by corrupt DEFLATE stream bytes -> zlib.error.
    corrupt.write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff\xff\xff\x00\x00")
    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(corrupt)}},
        )
        assert status == 200 and not report["ready"], report
        assert any(
            item["code"] == "dfasta_header_unreadable" and item["severity"] == "error"
            for item in report["diagnostics"]
        ), report


@needs_tools("samtools")
def test_dfasta_preflight_selects_matching_header_reference_from_library(
    tmp_path: Path,
) -> None:
    # Put a wrong-build FASTA first alphabetically so naive default selection mismatches.
    write_fasta(tmp_path / "first.fa", {"chr1": "A" * 100}, assembly="GRCh37")
    write_fasta(tmp_path / "second.fa", {"chr1": "A" * 100}, assembly="CHM13v2.0")
    source = tmp_path / "sample.dfna"
    seq = "A" * 100
    header = f">chr1 [name=S1] [reference=second] [LN={len(seq)}]\n{seq}\n"
    source.write_text(header, encoding="utf-8")
    offset = len(header.splitlines(keepends=True)[0].encode("utf-8"))
    Path(f"{source}.fai").write_text(
        f"chr1\t{len(seq)}\t{offset}\t{len(seq)}\t{len(seq) + 1}\n",
        encoding="utf-8",
    )

    with _serve(tmp_path, [tmp_path], network="off") as client:
        for op, extra in (
            ("consensus/to-gvcf", {}),
            ("raw/info", {"verify_md5": True}),
        ):
            status, report = client.request(
                "POST",
                "/estimate",
                {
                    "op": op,
                    "params": {"input": str(source), "ref": str(tmp_path), **extra},
                },
            )
            assert status == 200 and report["ready"], (op, report)
            assert not any(
                item["code"] == "assembly_mismatch" for item in report["diagnostics"]
            ), (op, report)
