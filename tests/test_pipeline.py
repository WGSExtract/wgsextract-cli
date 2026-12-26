import os
import shlex
import signal
import socket
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Event, Timer

import pytest

from tests.htslib_helpers import needs_htslib, snp_sample
from wgsextract_cli.core import pipeline_status, utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.pipeline_status import PipelineError
from wgsextract_cli.core.utils import WGSExtractError, run_pipeline
from wgsextract_cli.core.variant_files import verify_paths_exist

PY = sys.executable


def test_run_pipeline_connects_stages(tmp_path):
    out = tmp_path / "out.txt"
    with out.open("wb") as handle:
        run_pipeline(
            [
                [PY, "-c", "print('a'); print('b')"],
                [PY, "-c", "import sys; sys.stdout.write(sys.stdin.read().upper())"],
            ],
            stdout=handle,
        )
    assert out.read_text(encoding="utf-8").split() == ["A", "B"]


def test_run_pipeline_reports_failed_upstream_stage_with_stderr():
    with pytest.raises(WGSExtractError) as excinfo:
        run_pipeline(
            [
                [PY, "-c", "import sys; sys.stderr.write('bad input\\n'); sys.exit(3)"],
                [PY, "-c", "import sys; sys.stdin.read()"],
            ],
            stdout=open(os.devnull, "wb"),  # noqa: SIM115
            description="Test pipeline",
        )
    message = str(excinfo.value)
    assert message.startswith("Test pipeline failed")
    assert "exit 3" in message
    assert "bad input" in message


@needs_htslib
def test_1865_pipeline_reports_failed_producer_not_empty_stdin_cascade(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing.bcf"
    with pytest.raises(WGSExtractError) as error:
        run_pipeline(
            [
                ["bcftools", "view", "-Ou", missing],
                ["bcftools", "annotate", "-x", "INFO", "-Ou"],
                ["bcftools", "view", "-o", tmp_path / "out.vcf"],
            ]
        )
    assert "failed in bcftools view" in str(error.value)
    assert "missing.bcf" in str(error.value)
    assert "unknown file type" not in str(error.value)


def _bcftools_without_sigpipe(tmp_path: Path, *, prelude: str = "") -> Path:
    executable = get_tool_path("bcftools")
    assert executable is not None
    argv = [executable] if Path(executable).is_file() else shlex.split(executable)
    launcher = tmp_path / "bcftools"
    launcher.write_text(
        f"#!/bin/sh\ntrap '' PIPE\n{prelude}exec {shlex.join(argv)} \"$@\"\n",
        encoding="utf-8",
    )
    launcher.chmod(0o700)
    return launcher


@needs_htslib
@pytest.mark.parametrize(
    "ignore_sigpipe",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="POSIX signal handling"
            ),
        ),  # fmt: skip
    ],
)
def test_1865_call_failure_leads_instead_of_upstream_write_error(
    tmp_path: Path, ignore_sigpipe: bool
) -> None:
    sample = snp_sample(tmp_path / "input")
    producer = "bcftools"
    if ignore_sigpipe:
        # Exercise the tool's normal write-error path even on POSIX.
        producer = str(_bcftools_without_sigpipe(tmp_path))
    missing = tmp_path / "missing.ploidy"
    with pytest.raises(WGSExtractError) as error:
        run_pipeline(
            [
                [producer, "mpileup", "-Ou", "-f", sample.ref, sample.cram],
                ["bcftools", "call", "-mv", "--ploidy-file", missing],
                ["bcftools", "norm", "-m", "-any"],
            ]
        )
    assert "failed in bcftools call" in str(error.value)
    assert "missing.ploidy" in str(error.value)
    assert "unknown file type" not in str(error.value)


@needs_htslib
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal handling")
def test_1865_consumer_input_error_leads_when_producer_only_failed_writing(
    tmp_path: Path,
) -> None:
    sample = snp_sample(tmp_path / "input")
    launcher = _bcftools_without_sigpipe(
        tmp_path, prelude="printf 'invalid input\\n'\n"
    )

    with pytest.raises(WGSExtractError) as error:
        run_pipeline(
            [
                [launcher, "mpileup", "-Ov", "-f", sample.ref, sample.cram],
                ["bcftools", "view", "-Ou"],
            ]
        )

    assert "failed in bcftools view" in str(error.value)
    assert "unknown file type" in str(error.value)


@contextmanager
def _exit_gate(monkeypatch: pytest.MonkeyPatch, first_code: int) -> Iterator[str]:
    with socket.socket() as gate:
        gate.bind(("127.0.0.1", 0))
        gate.listen()
        gate.settimeout(10)
        wait_for_gate = (
            "import socket\n"
            f"with socket.create_connection({gate.getsockname()!r}, timeout=10) as gate:\n"
            "    assert gate.recv(1) == b'x'\n"
        )
        first_exited = False
        live_polls = 0
        released = False
        original_poll = subprocess.Popen.poll

        # Keep the second child alive through the first observation and its
        # confirmation poll, then let it exit without a time-based delay.
        def poll(proc: subprocess.Popen[bytes]) -> int | None:
            nonlocal first_exited, live_polls, released
            code = original_poll(proc)
            args = proc.args
            if not isinstance(args, (list, tuple)) or not args:
                return code
            if code == first_code:
                first_exited = True
            if (
                code is None
                and first_exited
                and not released
                and wait_for_gate in str(args[-1])
            ):
                live_polls += 1
                if live_polls == 2:
                    with gate.accept()[0] as child:
                        child.sendall(b"x")
                    released = True
            return code

        monkeypatch.setattr(subprocess.Popen, "poll", poll)
        yield wait_for_gate
        assert released


@pytest.mark.parametrize(
    "producer_failure", ["after_consumer", "first", "before_cleanup"]
)
def test_1955_non_signal_pipeline_failures_follow_causal_exit_order(
    producer_failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_code = 3 if producer_failure == "first" else 5
    with _exit_gate(monkeypatch, first_code) as wait_for_gate:
        if producer_failure == "after_consumer":
            producer = (
                wait_for_gate
                + """
import errno, os, sys
try:
    os.write(1, b"x")
except OSError as error:
    if error.errno not in (errno.EPIPE, errno.EINVAL):
        raise
    sys.exit(3)
sys.exit("the downstream pipe was still open")
"""
            )
            consumer = "import sys; sys.stderr.write('consumer failed\\n'); sys.exit(5)"
            expected, exit_code = "consumer failed", 5
        else:
            producer = (
                "import os,sys; print('upstream failed', file=sys.stderr, flush=True)\n"
            )
            if producer_failure == "before_cleanup":
                producer += "os.write(1, b'x'); os.close(1)\n" + wait_for_gate
                consumer = "import sys; sys.stdin.buffer.read(1); sys.exit(5)"
            else:
                consumer = (
                    "import sys; sys.stdin.buffer.read()\n"
                    + wait_for_gate
                    + "sys.exit(5)"
                )
            producer += "sys.exit(3)"
            expected, exit_code = "upstream failed", 3

        with pytest.raises(WGSExtractError) as error:
            run_pipeline([[PY, "-c", producer], [PY, "-c", consumer]])

    message = str(error.value)
    assert message.splitlines()[0].endswith(f"(exit {exit_code}):"), message
    assert message.splitlines()[1] == expected, message
    assert "(exit 3)" in message, message
    assert "(exit 5)" in message, message


@pytest.mark.parametrize("first", ["norm", "sort"])
def test_2923_fail_fast_reports_reference_mismatch_before_empty_input(
    first: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline_status, "FAILURE_GRACE_SECONDS", 30)
    with _exit_gate(monkeypatch, 3 if first == "norm" else 5) as wait_for_gate:
        norm = (
            "import os, sys\n"
            "print('Reference allele mismatch', file=sys.stderr, flush=True)\n"
            "os.close(1)\n"
        )
        sort = (
            "import sys\n"
            "assert sys.stdin.buffer.read() == b''\n"
            "print('Could not read VCF/BCF headers from -', file=sys.stderr)\n"
        )
        if first == "norm":
            sort += wait_for_gate
        else:
            norm += wait_for_gate
        with pytest.raises(PipelineError) as error:
            run_pipeline(
                [[PY, "-c", norm + "sys.exit(3)"], [PY, "-c", sort + "sys.exit(5)"]],
                description="Normalize annotation query alleles",
                fail_fast=True,
            )
        message = str(error.value)
        assert message.splitlines()[1] == "Reference allele mismatch", message
        assert "Could not read VCF/BCF headers" in message
        assert [code for _, code in error.value.failed_stages] == [3, 5]


@pytest.mark.parametrize("heartbeat", [False, True])
def test_run_pipeline_does_not_deadlock_on_chatty_stderr(heartbeat):
    # Far more stderr than a pipe buffer holds, from a stage nobody reads.
    noisy = "import sys; sys.stderr.write('x' * 2_000_000); print('done')"
    with open(os.devnull, "wb") as devnull:
        run_pipeline(
            [[PY, "-c", noisy], [PY, "-c", "import sys; sys.stdin.read()"]],
            stdout=devnull,
            heartbeat=heartbeat,
        )


@pytest.mark.skipif(sys.platform == "win32", reason="SIGPIPE is POSIX-only")
def test_run_pipeline_tolerates_sigpipe_when_consumer_succeeds():
    # `yes` is killed by SIGPIPE like a C bio tool; Python would exit 1 instead.
    with open(os.devnull, "wb") as devnull:
        run_pipeline(
            [["yes"], [PY, "-c", "import sys; sys.stdin.readline()"]],
            stdout=devnull,
        )


@pytest.mark.skipif(sys.platform == "win32", reason="SIGPIPE is POSIX-only")
def test_1746_last_stage_sigpipe_does_not_leave_upstream_alive(tmp_path):
    ready = tmp_path / "upstream.pid"
    try:
        upstream = [
            PY,
            "-c",
            "import os,sys,time; from pathlib import Path; "
            "p=Path(sys.argv[1]); q=p.with_suffix('.new'); "
            "q.write_text(str(os.getpid())); q.replace(p); time.sleep(60)",
            ready,
        ]
        downstream = [
            PY,
            "-c",
            "import os,signal,sys,time; from pathlib import Path\n"
            "while not Path(sys.argv[1]).exists(): time.sleep(.01)\n"
            "signal.signal(signal.SIGPIPE, signal.SIG_DFL)\n"
            "os.kill(os.getpid(), signal.SIGPIPE)",
            ready,
        ]
        with pytest.raises(WGSExtractError, match="failed in"):
            run_pipeline([upstream, downstream], fail_fast=True)
        with pytest.raises(ProcessLookupError):
            os.kill(int(ready.read_text(encoding="utf-8")), 0)
    finally:
        if ready.exists():
            raw = ready.read_text(encoding="utf-8").strip()
            if raw:
                with suppress(ProcessLookupError):
                    from wgsextract_cli.core.process_registry import safe_kill_pid

                    safe_kill_pid(int(raw), signal.SIGKILL)


_WRITES_TO_STDIN = (
    "import sys\n"
    "print('Tool returned:')\n"
    "with open(sys.argv[1], 'wb') as out: out.write(b'data' * 100_000)\n"
    "sys.exit(int(sys.argv[2]))"
)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no /dev/fd")
def test_1125_first_stage_data_on_stdin_excludes_its_stdout(tmp_path):
    out = tmp_path / "out"
    with out.open("wb") as handle:
        run_pipeline(
            [[PY, "-c", _WRITES_TO_STDIN, utils.STDIN_PIPE_PATH, "0"], ["cat"]],
            stdout=handle,
            first_writes_to_stdin=True,
        )
    assert out.read_bytes() == b"data" * 100_000


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no /dev/fd")
@pytest.mark.parametrize(
    ("first", "last", "failed"),
    [
        # A partial stream looks complete to the consumer, which succeeds.
        ([PY, "-c", _WRITES_TO_STDIN, utils.STDIN_PIPE_PATH, "3"], ["cat"], 3),
        # Even a closed pipe (128 + SIGPIPE), since the consumer reads everything.
        ([PY, "-c", _WRITES_TO_STDIN, utils.STDIN_PIPE_PATH, "141"], ["cat"], 141),
        # The consumer's failure stops a first stage that hasn't written yet.
        (["sleep", "60"], [PY, "-c", "raise SystemExit(4)"], 4),
    ],
)
def test_1125_first_stage_data_on_stdin_reports_every_failure(first, last, failed):
    with open(os.devnull, "wb") as devnull, pytest.raises(PipelineError) as caught:
        run_pipeline(
            [first, last], stdout=devnull, fail_fast=True, first_writes_to_stdin=True
        )
    assert [code for _, code in caught.value.failed_stages] == [failed]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no /dev/fd")
def test_1125_closed_pipe_stops_a_consumer_that_hangs():
    """The consumer closes its input, then never exits."""
    first = (
        "import signal, sys\n"
        "signal.signal(signal.SIGPIPE, signal.SIG_DFL)\n"
        "with open(sys.argv[1], 'wb') as out:\n"
        "    while True: out.write(b'data' * 100_000)"
    )
    last = "import os, time; os.close(0); time.sleep(60)"
    hung = Event()
    timer = Timer(15, hung.set)
    timer.start()
    try:
        with pytest.raises(PipelineError) as caught:
            run_pipeline(
                [[PY, "-c", first, utils.STDIN_PIPE_PATH], [PY, "-c", last]],
                cancel_event=hung,
                fail_fast=True,
                first_writes_to_stdin=True,
            )
    finally:
        timer.cancel()
    assert [code for _, code in caught.value.failed_stages] == [-signal.SIGPIPE]


def test_run_pipeline_requires_a_stage():
    with pytest.raises(ValueError):
        run_pipeline([])


@pytest.mark.skipif(sys.platform != "win32", reason="Windows waits defer Ctrl-C")
def test_1251_windows_pipeline_interrupts_before_stage_finishes(tmp_path: Path) -> None:
    script = """
import _thread
import sys
import threading
import time
from pathlib import Path
from wgsextract_cli.core.utils import run_pipeline

root = Path(sys.argv[1])
def interrupt_after_start():
    while not (root / "started").exists():
        time.sleep(0.01)
    _thread.interrupt_main()

stage = (
    "from pathlib import Path; import sys, time; root = Path(sys.argv[1]); "
    "(root / 'started').touch(); time.sleep(5); (root / 'finished').touch()"
)
threading.Thread(target=interrupt_after_start, daemon=True).start()
try:
    run_pipeline([[sys.executable, "-c", stage, str(root)]])
except KeyboardInterrupt:
    pass
"""
    subprocess.run([PY, "-c", script, str(tmp_path)], check=True, timeout=25)
    assert (tmp_path / "started").is_file()
    assert not (tmp_path / "finished").exists()


@pytest.mark.parametrize("heartbeat", [False, True])
def test_pipeline_explicit_scratch_reports_errors_and_cleans_up(
    tmp_path, monkeypatch, heartbeat
):
    scratch = tmp_path / "scratch with spaces"
    scratch.mkdir()
    monkeypatch.setattr(utils.tempfile, "tempdir", str(tmp_path / "nonexistent"))
    with pytest.raises(WGSExtractError, match="explicit scratch error"):
        run_pipeline(
            [
                [
                    PY,
                    "-c",
                    "import sys; sys.stderr.write('explicit scratch error'); sys.exit(2)",
                ]
            ],
            stderr_dir=scratch,
            heartbeat=heartbeat,
        )
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("before_start", [False, True])
def test_pipeline_cancellation_reaps_every_started_stage(monkeypatch, before_start):
    cancelled = Event()
    processes = []
    original_popen = utils.popen
    if before_start:
        cancelled.set()

    def capture(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        processes.append(process)
        if len(processes) == 2:
            cancelled.set()
        return process

    monkeypatch.setattr(utils, "popen", capture)
    with pytest.raises(WGSExtractError, match="cancelled"):
        run_pipeline(
            [[PY, "-c", "import time; time.sleep(60)"]] * 2,
            cancel_event=cancelled,
        )
    assert len(processes) == (0 if before_start else 2)
    assert all(process.poll() is not None for process in processes)


def test_verify_paths_exist_raises_with_every_problem(tmp_path):
    existing = tmp_path / "a.bam"
    existing.write_text("", encoding="utf-8")
    verify_paths_exist({"--input": str(existing)})

    with pytest.raises(WGSExtractError) as excinfo:
        verify_paths_exist(
            {
                "--input": str(tmp_path / "missing.bam"),
                "--ref": str(tmp_path),
                "--r1": None,
            }
        )
    message = str(excinfo.value)
    assert "missing.bam" in message
    assert "directory" in message
    assert "--r1" in message


@pytest.mark.parametrize(
    ("tool", "stderr_line", "expected"),
    [
        (
            "bwa-mem2",
            "[W::bseq_read_orig] the 2nd file has fewer sequences.",
            "the 2nd file has fewer sequences",
        ),
        (
            "bwa-mem3",
            "[W::bseq_read] the 1st file has fewer sequences.",
            "the 1st file has fewer sequences",
        ),
        (
            "minimap2",
            "[W::mm_bseq_read_frag2]\x1b[1;31m query files have different number of records; extra records skipped.\x1b[0m",
            "query files have different number of records",
        ),
    ],
)
def test_aligner_unequal_mate_warning_fails_even_with_exit_zero_and_long_stderr(
    tmp_path, tool, stderr_line, expected
):
    from tests.fake_tool_launchers import python_tool

    # Emit 60 lines of trailing stats after the warning (like bwa-mem2's runtime
    # profile) so detection must scan beyond the last 20 lines.
    fake = python_tool(
        tmp_path / "bin",
        tool,
        f"import sys\n"
        f"sys.stderr.write({stderr_line!r} + '\\n')\n"
        f"for i in range(60):\n"
        f"    sys.stderr.write(f'profile line {{i}}\\n')\n",
    )
    with open(os.devnull, "wb") as devnull:
        with pytest.raises(WGSExtractError) as excinfo:
            run_pipeline(
                [[str(fake), "mem"], [PY, "-c", "import sys; sys.stdin.read()"]],
                stdout=devnull,
                description="Alignment",
            )
    message = str(excinfo.value)
    assert expected in message
    assert "\x1b[" not in message
