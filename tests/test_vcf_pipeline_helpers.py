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
from tests.smoke_utils import run_cli
from tests.vcf_pipeline_helpers import (
    _is_wgsextract_cli_command,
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


def _has_bgzip_index_backend() -> bool:
    return vcf_pipeline_helpers._pysam is not None or all(
        get_tool_path(tool) for tool in ("bgzip", "tabix", "bcftools")
    )


def test_in_process_cli_matches_subprocess_full_output() -> None:
    argv = ["vcf", "call", "--input", "x.bam", "--types", "snp,snv"]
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
