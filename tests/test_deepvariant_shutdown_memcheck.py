"""Reject shutdown use-after-free, partial logs and signal termination."""

import runpy
from pathlib import Path

import pytest

CHECKER = (
    Path(__file__).resolve().parents[1]
    / "native/deepvariant/tests/check_onnx_shutdown_memcheck.py"
)
CHECK = runpy.run_path(str(CHECKER))["check_report"]
COMPLETE = (
    "==42== Memcheck, a memory error detector\n"
    "Predictions and scoped destruction complete; returning normally\n"
    "==42== ERROR SUMMARY: 1 errors from 1 contexts\n"
)


def test_shutdown_checker_accepts_driver_mapping_report(tmp_path):
    report = tmp_path / "driver.log"
    report.write_text(
        COMPLETE + "==42== Invalid read of size 4\n"
        "==42== at 0x123: driver (in libcuda.so)\n"
        "==42== Address 0x123 is not stack'd, malloc'd or (recently) free'd\n"
    )
    CHECK(report)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (
            COMPLETE + "==42== Invalid read of size 8\n"
            "==42== at 0x123: onnxruntime::CUDA_Provider::Shutdown()\n"
            "==42== Address 0x123 is 8 bytes inside a block of size 64 free'd\n",
            "accessed freed KernelRegistry",
        ),
        ("==42== Memcheck, a memory error detector\n", "incomplete"),
        (
            COMPLETE.replace("Predictions and scoped destruction complete", "stopped"),
            "did not finish",
        ),
        (
            COMPLETE + "Process terminating with default action of signal 6",
            "terminated on a signal",
        ),
    ],
)
def test_shutdown_checker_rejects_failed_or_incomplete_run(tmp_path, text, reason):
    report = tmp_path / "failed.log"
    report.write_text(text)
    with pytest.raises(AssertionError, match=reason):
        CHECK(report)
