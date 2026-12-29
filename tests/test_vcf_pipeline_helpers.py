"""Unit tests for ``tests/vcf_pipeline_helpers.py`` guardrails and parity."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

import pytest

from tests import vcf_pipeline_helpers
from tests.cli_helpers import run_cli
from tests.vcf_pipeline_helpers import (
    _deliver_stream,
    _is_wgsextract_cli_command,
    _try_query_vcf_colon_format,
    fast_bgzip_index_text,
    install_in_process_cli_children,
    prepared_multi_tool_files,
    query_vcf_colon_format,
    read_vcf_ids,
    run_cli_in_process,
)
from wgsextract_cli import main as cli_main
from wgsextract_cli.core import stop
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.process_registry import proc_registry
from wgsextract_cli.core.results import stdout_reserved
from wgsextract_cli.core.utils import ToolExecutionError, run_command


def _has_bgzip_index_backend() -> bool:
    return vcf_pipeline_helpers._pysam is not None or all(
        get_tool_path(tool) for tool in ("bgzip", "tabix", "bcftools")
    )


def test_in_process_cli_matches_subprocess_full_output() -> None:
    argv = ["call", "all", "--input", "x.bam", "--types", "snp,snv"]
    sub_rc, sub_out, sub_err = run_cli(argv)
    in_rc, in_out, in_err = run_cli_in_process(argv)
    assert (in_rc, in_out, in_err) == (sub_rc, sub_out, sub_err)


def test_in_process_cli_captures_fd_writes_inherited_children_and_stdout_reserved(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    observed_fds: tuple[int, int] | None = None

    def fake_main(
        argv: Sequence[str] | None = None, *, admitted_by: str | None = None
    ) -> None:
        nonlocal observed_fds
        del argv, admitted_by
        observed_fds = (sys.stdout.fileno(), sys.stderr.fileno())
        os.write(1, b"direct-fd1\n")
        os.write(2, b"direct-fd2\n")
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('child-out\\n'); "
                "sys.stderr.write('child-err\\n')",
            ],
            check=True,
        )
        with stdout_reserved() as real:
            real.write('{"reserved": true}\n')
            os.write(1, b"reserved-fd1\n")
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.stdout.write('reserved-child-out\\n')",
                ],
                check=True,
            )

    monkeypatch.setattr(cli_main, "main", fake_main)
    capfd.readouterr()

    rc, stdout, stderr = run_cli_in_process(["--version"])

    assert rc == 0
    assert observed_fds == (1, 2)
    assert "direct-fd1\n" in stdout
    assert "child-out\n" in stdout
    assert '{"reserved": true}\n' in stdout
    assert "reserved-fd1" not in stdout
    assert "reserved-child-out" not in stdout
    assert "direct-fd2" not in stdout
    assert "child-err" not in stdout

    assert "direct-fd2\n" in stderr
    assert "child-err\n" in stderr
    assert "reserved-fd1\n" in stderr
    assert "reserved-child-out\n" in stderr

    leaked = capfd.readouterr()
    assert (leaked.out, leaked.err) == ("", "")

    os.write(1, b"after-out\n")
    os.write(2, b"after-err\n")
    restored = capfd.readouterr()
    assert restored.out == "after-out\n"
    assert restored.err == "after-err\n"


def test_in_process_cli_preserves_complete_stop_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_in_process_cli_children(monkeypatch)

    with stop.signal_handlers():
        assert stop.checkpoints_enabled()

        rc, _out, _err = run_cli_in_process(["config", "--json"])
        assert rc == 0
        assert stop.signum is None
        assert stop._delivered is False
        assert stop._installed is True
        assert stop.checkpoints_enabled()

        proc = proc_registry.spawn(
            "child-config",
            [sys.executable, "-m", "wgsextract_cli", "config", "--json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.wait() == 0
        assert stop.signum is None
        assert stop._delivered is False
        assert stop._installed is True
        assert stop.checkpoints_enabled()

        stop.signum = signal.SIGINT
        with pytest.raises(KeyboardInterrupt):
            stop.checkpoint()
        assert stop._delivered is True
        assert not stop.checkpoints_enabled()

        rc2, _out2, _err2 = run_cli_in_process(["config", "--json"])
        assert rc2 == 0
        assert stop.signum == signal.SIGINT
        assert stop._delivered is True
        assert stop._installed is True
        assert not stop.checkpoints_enabled()
        stop.checkpoint()  # Already delivered: must not raise again.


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

    content = f"unique-recovery-{uuid.uuid4().hex}".encode()
    ready: Path | None = None
    try:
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
    finally:
        if ready is not None:
            shutil.rmtree(ready, ignore_errors=True)
            for suffix in (".lock", ".lock.guard"):
                Path(f"{ready}{suffix}").unlink(missing_ok=True)


@pytest.mark.skipif(
    not _has_bgzip_index_backend(),
    reason="requires pysam or bgzip/tabix/bcftools",
)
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


@pytest.mark.skipif(
    not get_tool_path("bcftools"),
    reason="requires bcftools",
)
def test_query_vcf_colon_format_multisample_matches_bcftools(tmp_path: Path) -> None:
    bcftools = get_tool_path("bcftools")
    assert bcftools is not None

    def real_bcftools(path: Path, fmt: str) -> list[str]:
        return run_command(
            [bcftools, "query", "-f", fmt, str(path)], capture_output=True
        ).stdout.split()

    multi_vcf = tmp_path / "multi.vcf"
    multi_vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=1000>\n"
        '##INFO=<ID=TAG,Number=1,Type=String,Description="text, with comma">\n'
        '##INFO=<ID=FLT,Number=1,Type=Float,Description="score">\n'
        '##INFO=<ID=FLG,Number=0,Type=Flag,Description="flag">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="depth">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\tS3\n"
        "chr1\t100\tv1\tA\tG\t50.0\tPASS\tTAG=yes;FLT=0.75;FLG\tGT:DP\t0/1:10\t1/1:20\t./.:.\n"
        "chr1\t200\tv2\tC\tT\t.\tPASS\tTAG=no\tGT\t.\t0|1\t0\n"
        "chr1\t300\tv3\tG\tA\t30\tLowQual\t.\tDP\t10\t20\t30\n",
        encoding="utf-8",
    )

    for fmt in (
        "%ID:%TAG:[%GT]\n",
        "%ID:%FLT:%FLG:[%GT]\n",
        "%CHROM:%POS:%ID:%REF:%ALT:%FILTER:[%GT]\n",
    ):
        expected = real_bcftools(multi_vcf, fmt)
        assert _try_query_vcf_colon_format(multi_vcf, fmt) == expected
        if fmt != "%ID:%TAG:[%GT]\n":
            assert query_vcf_colon_format(multi_vcf, fmt) == expected
    assert query_vcf_colon_format(multi_vcf, "%ID:%TAG:[%GT]\n") == [
        "v1:yes:0/11/1./.",
        "v2:no:.0|10",
        "v3:.:...",
    ]

    # Site-only VCF (0 samples): [%GT] produces an empty string, not '.'.
    site_only = tmp_path / "sites.vcf"
    site_only.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=1000>\n"
        '##INFO=<ID=TAG,Number=1,Type=String,Description="text">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\tv1\tA\tG\t50\tPASS\tTAG=yes\n",
        encoding="utf-8",
    )
    expected_site = real_bcftools(site_only, "%ID:%TAG:[%GT]\n")
    assert _try_query_vcf_colon_format(site_only, "%ID:%TAG:[%GT]\n") == expected_site
    assert query_vcf_colon_format(site_only, "%ID:%TAG:[%GT]\n") == ["v1:yes:"]

    # Non-emulated formats and non-canonical float text fall back cleanly to bcftools.
    non_canonical = tmp_path / "noncanonical.vcf"
    non_canonical.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=1000>\n"
        '##INFO=<ID=FLT,Number=1,Type=Float,Description="score">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\n"
        "chr1\t100\tv1\tA\tG\t50.0\tPASS\tFLT=0.50\tGT\t0/1\t1/1\n",
        encoding="utf-8",
    )
    assert _try_query_vcf_colon_format(non_canonical, "%ID:%FLT:[%GT]\n") is None
    assert query_vcf_colon_format(non_canonical, "%ID:%FLT:[%GT]\n") == real_bcftools(
        non_canonical, "%ID:%FLT:[%GT]\n"
    )
    assert _try_query_vcf_colon_format(multi_vcf, "%ID:%QUAL:[%GT]\n") is None
    assert query_vcf_colon_format(multi_vcf, "%ID:%QUAL:[%GT]\n") == real_bcftools(
        multi_vcf, "%ID:%QUAL:[%GT]\n"
    )


def test_in_process_cli_children_large_pipe_payload_no_deadlock(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    install_in_process_cli_children(monkeypatch)

    # Exceed default OS pipe capacity (64 KiB Linux, 16-64 KiB macOS, 4 KiB Windows).
    line = "E" * 120 + "\n"
    large_err = "".join(f"err-{idx:04d}-{line}" for idx in range(2_400))
    large_out = "".join(f"out-{idx:04d}-{line}" for idx in range(2_400))
    assert len(large_err.encode("utf-8")) > 256 * 1024
    assert len(large_out.encode("utf-8")) > 256 * 1024

    intercepted = 0

    def fake_main(
        argv: Sequence[str] | None = None, *, admitted_by: str | None = None
    ) -> None:
        nonlocal intercepted
        del admitted_by
        intercepted += 1
        sys.stdout.write(large_out)
        sys.stderr.write(large_err)
        if argv and "fail" in argv:
            raise SystemExit(1)

    monkeypatch.setattr(cli_main, "main", fake_main)
    capsys.readouterr()

    # run_command(check=True, capture_output=False) passes an unread os.pipe() fd
    # for stderr and starts _tee_stderr only after spawn() returns.
    run_command(
        [sys.executable, "-m", "wgsextract_cli", "ok"],
        stdout=subprocess.DEVNULL,
        check=True,
    )
    assert intercepted == 1
    captured = capsys.readouterr()
    assert captured.err == large_err

    # Failing child with >pipe-capacity stderr still surfaces the tail in ToolExecutionError.
    with pytest.raises(ToolExecutionError) as exc_info:
        run_command(
            [sys.executable, "-m", "wgsextract_cli", "fail"],
            stdout=subprocess.DEVNULL,
            check=True,
        )
    assert intercepted == 2
    assert "err-2399-" in (exc_info.value.stderr or "")
    capsys.readouterr()

    # Direct spawn() with unread stdout/stderr os.pipe() fds and pipe-backed file object.
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()
    try:
        err_file = os.fdopen(err_w, "wb")
        try:
            proc = proc_registry.spawn(
                "large-pipes",
                [sys.executable, "-m", "wgsextract_cli", "ok"],
                stdout=out_w,
                stderr=err_file,
                text=True,
            )
            assert proc.wait() == 0
        finally:
            os.close(out_w)
            err_file.close()
        with os.fdopen(out_r, "rb") as out_stream:
            received_out = out_stream.read().decode("utf-8")
        out_r = -1
        with os.fdopen(err_r, "rb") as err_stream:
            received_err = err_stream.read().decode("utf-8")
        err_r = -1
    finally:
        for fd in (out_r, err_r):
            if fd >= 0:
                os.close(fd)
    assert intercepted == 3
    assert received_out == large_out
    assert received_err == large_err

    # Small payload (> shrunk pipe capacity, < old 32 KiB threshold) on a pipe fd.
    small_r, small_w = os.pipe()
    try:
        try:
            import fcntl

            if hasattr(fcntl, "F_SETPIPE_SZ"):
                fcntl.fcntl(small_w, fcntl.F_SETPIPE_SZ, 4096)
        except (ImportError, OSError):
            pass
        small_payload = "p" * 16_384
        _deliver_stream(small_w, small_payload, text=True, fallback_stream=None)
        os.close(small_w)
        small_w = -1
        with os.fdopen(small_r, "rb") as small_stream:
            assert small_stream.read().decode("utf-8") == small_payload
        small_r = -1
    finally:
        for fd in (small_r, small_w):
            if fd >= 0:
                os.close(fd)

    # Regular file fd and file object still write synchronously before returning.
    reg_fd_path = tmp_path / "reg_fd.txt"
    reg_fd = os.open(reg_fd_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        _deliver_stream(reg_fd, "sync-fd\n", text=True, fallback_stream=None)
    finally:
        os.close(reg_fd)
    assert reg_fd_path.read_text(encoding="utf-8") == "sync-fd\n"

    reg_file_path = tmp_path / "reg_file.txt"
    with reg_file_path.open("wb") as handle:
        _deliver_stream(handle, "sync-file\n", text=True, fallback_stream=None)
    assert reg_file_path.read_text(encoding="utf-8") == "sync-file\n"


def test_cached_lazy_parser_isolates_monkeypatched_command_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wgsextract_cli.api import AnnotateChainParams
    from wgsextract_cli.cli.parser import parse_args

    vcf_pipeline_helpers._cached_parser_for.cache_clear()
    with monkeypatch.context() as legacy:
        legacy.setattr(AnnotateChainParams, "COMMAND", "vcf annotate-chain-placeholder")
        parse_args(
            *vcf_pipeline_helpers.cached_lazy_parser(),
            ["annotate", "clinvar", "--input", "x.vcf.gz", "--outdir", "out"],
        )

    args, _ = parse_args(
        *vcf_pipeline_helpers.cached_lazy_parser(),
        [
            "annotate",
            "chain",
            "--input",
            "x.vcf.gz",
            "--outdir",
            "out",
            "--annotations",
            "clinvar",
        ],
    )
    assert args.annotate_cmd == "chain"


def test_cached_build_parser_reuses_across_state_dir_and_tracks_parser_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wgsextract_cli.cli import parser as cli_parser
    from wgsextract_cli.core.config import settings

    vcf_pipeline_helpers._cached_parser_for.cache_clear()
    vcf_pipeline_helpers.install_cached_build_parser(monkeypatch)

    monkeypatch.setitem(settings, "state_directory", "/tmp/state-a")
    first = cli_parser.build_parser(lazy=True)
    monkeypatch.setitem(settings, "state_directory", "/tmp/state-b")
    second = cli_parser.build_parser(lazy=True)
    assert second is first

    monkeypatch.setitem(settings, "cpu_threads", 6)
    third = cli_parser.build_parser(lazy=True)
    assert third is not first
    threads_args, _ = cli_parser.parse_args(*third, ["tools", "list"])
    assert threads_args.threads == 6

    monkeypatch.setitem(settings, "vep_cache_directory", "/tmp/custom-vep-cache")
    fourth = cli_parser.build_parser(lazy=True)
    assert fourth is not third
    vep_args, _ = cli_parser.parse_args(*fourth, ["data", "check", "vep"])
    assert str(vep_args.vep_cache) == "/tmp/custom-vep-cache"
