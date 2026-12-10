"""Unit tests for ``tests/vcf_pipeline_helpers.py`` guardrails and parity."""

from __future__ import annotations

import sys
from pathlib import Path

from tests.smoke_utils import run_cli
from tests.vcf_pipeline_helpers import (
    _is_wgsextract_cli_command,
    fast_bgzip_index_text,
    prepared_multi_tool_files,
    query_vcf_colon_format,
    read_vcf_ids,
    run_cli_in_process,
)


def test_in_process_cli_matches_subprocess_full_output() -> None:
    argv = ["vcf", "call", "--input", "x.bam", "--types", "snp,snv"]
    sub_rc, sub_out, sub_err = run_cli(argv)
    in_rc, in_out, in_err = run_cli_in_process(argv)
    assert (in_rc, in_out, in_err) == (sub_rc, sub_out, sub_err)


def test_in_process_cli_dispatch_rejects_basename_only_python() -> None:
    assert _is_wgsextract_cli_command(
        [sys.executable, "-m", "wgsextract_cli", "--version"]
    )
    assert _is_wgsextract_cli_command(
        [sys.executable, "-m", "wgsextract_cli.main", "--version"]
    )
    assert not _is_wgsextract_cli_command(
        ["python", "-m", "wgsextract_cli", "--version"]
    )
    assert not _is_wgsextract_cli_command(["python3", "-m", "wgsextract_cli.main"])
    assert not _is_wgsextract_cli_command([sys.executable, "-m", "other_pkg"])


def test_prepared_multi_tool_files_refuses_wrappers_and_recovers_interrupted_build(
    tmp_path: Path,
) -> None:
    tool_a = tmp_path / "tool_a"
    tool_b = tmp_path / "tool_b"
    tool_a.write_bytes(b"binary-a")
    tool_b.write_bytes(b"binary-b")

    assert (
        prepared_multi_tool_files(
            b"payload",
            [str(tool_a), "pixi run -e dev tool_b"],
            ("out.txt",),
            lambda root: (root / "out.txt").write_text("ok", encoding="utf-8"),
        )
        is None
    )

    calls = 0

    def flaky_build(root: Path) -> None:
        nonlocal calls
        calls += 1
        (root / "out.txt").write_text("partial", encoding="utf-8")
        if calls == 1:
            raise RuntimeError("simulated interruption")
        (root / "out.txt").write_text("complete-data", encoding="utf-8")

    content = f"unique-recovery-{tmp_path}".encode()
    try:
        prepared_multi_tool_files(
            content, [str(tool_a), str(tool_b)], ("out.txt",), flaky_build
        )
    except RuntimeError as exc:
        assert "simulated interruption" in str(exc)
    else:
        raise AssertionError("expected simulated interruption")

    ready = prepared_multi_tool_files(
        content, [str(tool_a), str(tool_b)], ("out.txt",), flaky_build
    )
    assert ready is not None
    assert (ready / "out.txt").read_text(encoding="utf-8") == "complete-data"
    assert calls == 2

    # Second call with identical inputs hits cache without rebuilding.
    again = prepared_multi_tool_files(
        content, [str(tool_a), str(tool_b)], ("out.txt",), flaky_build
    )
    assert again == ready
    assert calls == 2


def test_fast_bgzip_index_and_region_query(tmp_path: Path) -> None:
    vcf = tmp_path / "tiny.vcf.gz"
    text = (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=1000>\n"
        '##INFO=<ID=TAG,Number=1,Type=String,Description="t">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chr1\t100\tv1\tA\tG\t50\tPASS\tTAG=yes\tGT\t0/1\n"
        "chr1\t500\tv2\tC\tT\t50\tPASS\t.\tGT\t1/1\n"
    )
    fast_bgzip_index_text(vcf, text)
    assert Path(f"{vcf}.tbi").is_file()
    assert read_vcf_ids(vcf) == ["v1", "v2"]
    assert read_vcf_ids(vcf, region="chr1:1-200") == ["v1"]
    assert read_vcf_ids(vcf, region="chr2:1-200") == []
    assert query_vcf_colon_format(vcf, "%ID:%TAG:[%GT]\n") == [
        "v1:yes:0/1",
        "v2:.:1/1",
    ]
