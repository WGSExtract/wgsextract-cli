"""Regression tests for ``tests/lineage_test_helpers.py``."""

from __future__ import annotations

import io
import json
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

import pytest

from tests import lineage_test_helpers
from tests.htslib_helpers import needs_htslib
from tests.lineage_test_helpers import (
    prepared_called_snps,
    prepared_clinvar_vcf,
    run_cli_in_process,
)
from wgsextract_cli import main as cli_main
from wgsextract_cli.core.config import get_config_path, scoped_config, settings

if TYPE_CHECKING:
    _StreamHandlerBase = logging.StreamHandler[TextIO]
else:
    _StreamHandlerBase = logging.StreamHandler


def test_run_cli_in_process_isolates_config_and_returns_exit_codes(
    tmp_path: Path,
) -> None:
    before = dict(settings)
    before_path = get_config_path()
    custom = tmp_path / "custom.toml"
    custom.write_text('network_mode = "off"\n', encoding="utf-8")
    outer = tmp_path / "outer.toml"
    outer.write_text('network_mode = "low"\n', encoding="utf-8")

    rc_ok, stdout_ok, _stderr_ok = run_cli_in_process(["--version"], stdin_str="")
    assert rc_ok == 0 and stdout_ok.strip()

    rc_err, stdout_err, _stderr_err = run_cli_in_process(
        ["--config", str(custom), "inspect", "--json"], stdin_str=""
    )
    assert rc_err == 2
    assert json.loads(stdout_err)["error"]["kind"] == "usage"
    assert dict(settings) == before
    assert get_config_path() == before_path

    with scoped_config(outer):
        assert get_config_path() == outer.resolve()
        assert settings["network_mode"] == "low"
        rc_nested, stdout_nested, _ = run_cli_in_process(
            ["--config", str(custom), "inspect", "--json"], stdin_str=""
        )
        assert rc_nested == 2
        assert json.loads(stdout_nested)["error"]["kind"] == "usage"
        assert get_config_path() == outer.resolve()
        assert settings["network_mode"] == "low"

    assert dict(settings) == before
    assert get_config_path() == before_path


def test_run_cli_in_process_restores_logging_and_real_handler_receives_messages(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _TrackingHandler(_StreamHandlerBase):
        def __init__(self, stream: TextIO) -> None:
            super().__init__(stream)
            self.was_closed = False

        def close(self) -> None:
            self.was_closed = True
            super().close()

    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    original_filters = list(root.filters)
    original_disabled = root.disabled
    original_propagate = root.propagate
    original_manager_disable = root.manager.disable

    captured = io.StringIO()
    real_handler = _TrackingHandler(captured)
    real_handler.setLevel(logging.DEBUG)
    marker_filter = logging.Filter()

    root.addHandler(real_handler)
    root.addFilter(marker_filter)
    root.setLevel(logging.WARNING)
    before_handlers = list(root.handlers)
    before_filters = list(root.filters)

    try:
        for flag in ("--debug", "--quiet"):
            rc, stdout, _stderr = run_cli_in_process(
                [flag, "inspect", "--json"], stdin_str=""
            )
            assert rc == 2
            assert json.loads(stdout)["error"]["kind"] == "usage"
            assert not real_handler.was_closed
            assert root.handlers == before_handlers
            assert root.level == logging.WARNING
            assert root.filters == before_filters
            assert root.disabled == original_disabled
            assert root.propagate == original_propagate
            assert root.manager.disable == original_manager_disable

        child = logging.getLogger("wgsextract_cli.test.logging_isolation")
        child.debug("should-be-filtered-at-warning-level")
        child.warning("after-in-process-call-child")
        logging.warning("after-in-process-call-root")

        output = captured.getvalue()
        assert "after-in-process-call-child" in output
        assert "after-in-process-call-root" in output
        assert "should-be-filtered-at-warning-level" not in output
        assert "after-in-process-call-child" in caplog.text
        assert "after-in-process-call-root" in caplog.text
    finally:
        root.removeHandler(real_handler)
        root.removeFilter(marker_filter)
        real_handler.close()
        captured.close()
        root.handlers[:] = original_handlers
        root.filters[:] = original_filters
        root.disabled = original_disabled
        root.propagate = original_propagate
        logging.disable(original_manager_disable)
        root.setLevel(original_level)


def test_run_cli_in_process_restores_stdio_fds_objects_environ_and_closes_buffers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WGSE_TEST_KEEP", "original")
    monkeypatch.setenv("WGSE_TEST_DELETE", "present")
    monkeypatch.delenv("WGSE_TEST_LEAK", raising=False)

    inner_streams: list[tuple[TextIO, TextIO, list[logging.Handler]]] = []

    def fake_main(argv: list[str]) -> None:
        # Redirect OS fds 1 and 2 to devnull, clobber sys stdio objects,
        # mutate environment and root logging, then either exit or fail.
        out_buf = sys.stdout
        err_buf = sys.stderr
        logging.basicConfig(level=logging.ERROR, stream=err_buf, force=True)
        logging.disable(logging.CRITICAL)
        inner_streams.append((out_buf, err_buf, list(logging.getLogger().handlers)))

        os.environ["WGSE_TEST_LEAK"] = "leaked"
        os.environ["WGSE_TEST_KEEP"] = "mutated"
        os.environ.pop("WGSE_TEST_DELETE", None)

        if argv != ["boom"]:
            out_buf.write("captured-out")
            err_buf.write("captured-err")
            out_buf.flush()
            err_buf.flush()

        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, 1)
            os.dup2(devnull, 2)
        finally:
            os.close(devnull)

        sys.stdout = io.StringIO()
        sys.stderr = io.StringIO()
        sys.stdin = io.StringIO("mutated")

        if argv == ["boom"]:
            raise RuntimeError("boom")
        raise SystemExit(0)

    monkeypatch.setattr(cli_main, "main", fake_main)

    fd1_file = tmp_path / "fd1.bin"
    fd2_file = tmp_path / "fd2.bin"
    saved_fd1 = os.dup(1)
    saved_fd2 = os.dup(2)
    try:
        with fd1_file.open("w+b") as f1, fd2_file.open("w+b") as f2:
            os.dup2(f1.fileno(), 1)
            os.dup2(f2.fileno(), 2)
            before_stdin, before_stdout, before_stderr = (
                sys.stdin,
                sys.stdout,
                sys.stderr,
            )
            before_disable = logging.getLogger().manager.disable

            rc, out, err = run_cli_in_process(["ok"], stdin_str="input")
            assert (rc, out, err) == (0, "captured-out", "captured-err")

            with pytest.raises(RuntimeError, match="boom"):
                run_cli_in_process(["boom"], stdin_str="input")

            assert sys.stdin is before_stdin
            assert sys.stdout is before_stdout
            assert sys.stderr is before_stderr
            assert logging.getLogger().manager.disable == before_disable
            assert "WGSE_TEST_LEAK" not in os.environ
            assert os.environ["WGSE_TEST_KEEP"] == "original"
            assert os.environ["WGSE_TEST_DELETE"] == "present"

            os.write(1, b"after-fd1")
            os.write(2, b"after-fd2")
    finally:
        os.dup2(saved_fd1, 1)
        os.dup2(saved_fd2, 2)
        os.close(saved_fd1)
        os.close(saved_fd2)

    assert fd1_file.read_bytes() == b"after-fd1"
    assert fd2_file.read_bytes() == b"after-fd2"
    assert len(inner_streams) == 2
    for out_buf, err_buf, handlers in inner_streams:
        assert out_buf.closed
        assert err_buf.closed
        assert handlers and all(h not in logging.getLogger().handlers for h in handlers)


@needs_htslib
def test_prepared_called_snps_produces_independent_rebased_copies(
    tmp_path: Path,
) -> None:
    one_sample, one_calls = prepared_called_snps(tmp_path / "one")
    two_sample, two_calls = prepared_called_snps(tmp_path / "two")

    one_manifest = json.loads(
        (one_calls / "manifests" / "s_snp.vcf.manifest.json").read_text(
            encoding="utf-8"
        )
    )
    two_manifest = json.loads(
        (two_calls / "manifests" / "s_snp.vcf.manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert one_manifest["inputs"][0]["path"] == one_sample.bam
    assert two_manifest["inputs"][0]["path"] == two_sample.bam
    assert one_manifest["outputs"][0]["path"] == str(one_calls / "s_snp.vcf.gz")
    assert two_manifest["outputs"][0]["path"] == str(two_calls / "s_snp.vcf.gz")

    # Mutating one copy does not affect the other.
    (one_calls / "s_snp.vcf.gz.tbi").unlink()
    assert (two_calls / "s_snp.vcf.gz.tbi").is_file()


@needs_htslib
def test_prepared_clinvar_vcf_falls_back_when_tool_is_a_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reject_cache(*_args: object, **_kwargs: object) -> Path:
        raise AssertionError("wrapper tools must not use prepared_files")

    monkeypatch.setattr(lineage_test_helpers, "cacheable_tool", lambda _tool: False)
    monkeypatch.setattr(lineage_test_helpers, "prepared_files", reject_cache)

    out = Path(prepared_clinvar_vcf(tmp_path, [("chr1", "1000", "A", "C", "1/1")]))
    assert out.is_file() and Path(f"{out}.tbi").is_file()
