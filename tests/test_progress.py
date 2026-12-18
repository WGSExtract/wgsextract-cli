import logging
import subprocess
import sys
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from wgsextract_cli.api._runtime import ProgressEvent
from wgsextract_cli.core import execution_context, progress, utils
from wgsextract_cli.core.progress import Heartbeat
from wgsextract_cli.core.results import CommandResult, collecting


def _wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    """Poll until condition() is true; the heartbeat thread's timing is not guaranteed."""
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.005)


def test_pipeline_heartbeat_preserves_binary_data_and_counts_stderr(
    tmp_path, caplog, monkeypatch
):
    stop = tmp_path / "stop"

    class _SignalingHeartbeat(Heartbeat):
        def report(self) -> None:
            super().report()
            if "2/4 reads (50.0%)" in caplog.text:
                stop.touch()

    monkeypatch.setattr(
        utils, "Heartbeat", lambda *a, **k: _SignalingHeartbeat(*a, interval=0.01, **k)
    )
    caplog.set_level(logging.INFO)
    events: list[ProgressEvent] = []
    for enabled in (False, True):
        wait_code = (
            f"\np=pathlib.Path({str(stop)!r});d=time.monotonic()+5\n"
            "while not p.exists() and time.monotonic()<d: time.sleep(.005)"
            if enabled
            else ""
        )
        stages = [
            [
                sys.executable,
                "-c",
                "import pathlib,sys,time;sys.stderr.write('Processed 2 reads in 1s\\n');"
                f"sys.stderr.flush();sys.stdout.buffer.write(b'\\x00data\\xff'){wait_code}",
                "bwa",
            ]
        ]
        with (
            (tmp_path / str(enabled)).open("wb") as stream,
            execution_context.bound(progress=events.append),
        ):
            utils.run_pipeline(
                stages, stdout=stream, heartbeat=enabled, expected_reads=4
            )
    assert (
        (tmp_path / "False").read_bytes()
        == (tmp_path / "True").read_bytes()
        == b"\x00data\xff"
    )
    assert "2/4 reads (50.0%)" in caplog.text
    assert "estimated" in caplog.text
    # #2001: the count belongs to bwa, not to the executable that wraps it.
    assert {event.step for event in events if event.fraction == 0.5} == {"tool:bwa"}


def test_heartbeat_reports_while_no_shards_complete_and_stops(caplog):
    caplog.set_level(logging.INFO)
    with Heartbeat("GATK scatter", 2, "shards", interval=0.01) as progress:
        # The entry report plus at least one report from the background thread.
        _wait_until(lambda: caplog.text.count("0/2 shards") >= 2)
        progress.advance()
        progress.report()
    assert caplog.text.count("0/2 shards") >= 2
    assert "1/2 shards" in caplog.text
    assert not progress._thread.is_alive()


def test_progress_scan_error_cannot_fail_the_data_pipeline(caplog):
    def unavailable():
        raise OSError("monitor unavailable")

    caplog.set_level(logging.INFO)
    with Heartbeat("Extraction", 10, scan=unavailable, interval=0.01):
        # Exit also scans, so wait for the background thread to hit the error first.
        _wait_until(lambda: "Progress scan unavailable" in caplog.text)
        background_scan_failed = "Progress scan unavailable" in caplog.text
    assert background_scan_failed


@pytest.mark.parametrize("with_aligner", [False, True])
def test_pipeline_counts_aligner_only_or_fastq_as_fallback(
    tmp_path, caplog, with_aligner
):
    caplog.set_level(logging.INFO)
    stages = [
        [
            sys.executable,
            "-c",
            "import sys;sys.stderr.write('[M::bam2fq_mainloop] processed 2 reads\\n');"
            "sys.stdout.buffer.write(b'paired-data')",
            "samtools",
            "fastq",
        ]
    ]
    if with_aligner:
        stages.append(
            [
                sys.executable,
                "-c",
                "import sys;sys.stderr.write('Processed 2 reads in 1s\\n');"
                "sys.stdout.buffer.write(sys.stdin.buffer.read())",
                "bwa",
            ]
        )
    with (tmp_path / "data").open("wb") as output:
        utils.run_pipeline(stages, stdout=output, heartbeat=True, expected_reads=2)
    assert (tmp_path / "data").read_bytes() == b"paired-data"
    assert "2/2 reads (100.0%)" in caplog.text
    assert "4/2 reads" not in caplog.text


def test_heartbeat_sends_its_count_and_fraction_to_api_callers():
    events: list[ProgressEvent] = []
    with execution_context.bound(progress=events.append):
        with Heartbeat("Alignment", 4, interval=60) as heartbeat:
            heartbeat.advance(3)
    assert events == [
        ProgressEvent("heartbeat", "0/4 reads", 0.0),
        ProgressEvent("heartbeat", "3/4 reads", 0.75),
    ]


def test_extraction_heartbeat_moves_before_samtools_reports_its_count(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #549: a 35x FASTQ extraction showed "0/835M reads (0.0%)" for 23
    # minutes, because samtools fastq prints its count only when it finishes.
    # Issue #1535: advance on observed heartbeats, not on timed rewrites of
    # a file the estimator might try to read at the same time.
    monkeypatch.setattr(utils, "Heartbeat", partial(Heartbeat, interval=0.01))
    reported = tmp_path / "progress-reported"
    stage = [
        sys.executable,
        "-c",
        "import pathlib,sys,time\n"
        "reported = pathlib.Path(sys.argv[1])\n"
        "deadline = time.monotonic() + 15\n"
        "while not reported.exists():\n"
        "    if time.monotonic() >= deadline:\n"
        "        sys.exit('Extraction heartbeat did not report all phases')\n"
        "    time.sleep(.01)\n"
        "sys.stderr.write('[M::bam2fq_mainloop] processed 4 reads\\n')",
        str(reported),
        "samtools",
        "fastq",
    ]
    phases = (
        ((0.5, 0.0), "50% of the input read"),
        ((1.0, 0.0), "100% of the input read, collating pairs"),
        ((1.0, 0.5), "~2/4 reads written (50.0%)"),
    )

    def estimate() -> tuple[float, float]:
        messages = caplog.text
        for shares, message in phases:
            if message not in messages:
                return shares
        reported.touch()
        return phases[-1][0]

    caplog.set_level(logging.INFO)
    utils.run_pipeline(
        [stage],
        stdout=subprocess.DEVNULL,
        stderr_dir=tmp_path,
        heartbeat=True,
        expected_reads=4,
        estimate=estimate,
    )
    assert "4/4 reads (100.0%)" in caplog.text


def test_write_time_left_comes_from_progress_since_writing_was_seen(
    caplog, monkeypatch
):
    # #564 review: a first sample with output already written claimed "about
    # 0s left to write" while half the output was still to come.
    clock = iter([0.0, 60.0, 60.0, 120.0, 120.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    caplog.set_level(logging.INFO)
    heartbeat = Heartbeat("Extraction", 100)
    heartbeat.estimate(1, 0.4)
    heartbeat.report()
    assert "(40.0%), elapsed" in caplog.text
    assert "left to write" not in caplog.text
    heartbeat.estimate(1, 0.7)
    heartbeat.report()
    assert "(70.0%), about 60s left to write" in caplog.text


def test_failing_estimate_keeps_the_tools_own_count(tmp_path, caplog, monkeypatch):
    # #564 review: an estimator error disabled the whole scan, so samtools's
    # final count was never read.
    original = utils.Heartbeat
    monkeypatch.setattr(
        utils, "Heartbeat", lambda *a, **k: original(*a, interval=0.01, **k)
    )
    failed = tmp_path / "estimate-failed"
    stage = [
        sys.executable,
        "-c",
        "import pathlib,sys,time\n"
        f"p=pathlib.Path({str(failed)!r});d=time.monotonic()+5\n"
        "while not p.exists() and time.monotonic()<d: time.sleep(.005)\n"
        "sys.stderr.write('[M::bam2fq_mainloop] processed 4 reads\\n')",
        "samtools",
        "fastq",
    ]

    def estimate() -> tuple[float, float]:
        failed.touch()
        raise OSError("bucket vanished")

    caplog.set_level(logging.INFO)
    utils.run_pipeline(
        [stage], stdout=subprocess.DEVNULL, heartbeat=True, expected_reads=4,
        estimate=estimate,
    )  # fmt: skip
    assert "4/4 reads (100.0%)" in caplog.text
    assert "Progress scan unavailable" not in caplog.text


def _spin_until(stop_file: Path) -> str:
    return (
        f"import pathlib,time\np=pathlib.Path({str(stop_file)!r})\n"
        "d=time.monotonic()+5.0\n"
        "while not p.exists() and time.monotonic()<d:\n"
        "    for _ in range(4096): pass\n"
    )


def _sleep_until(stop_file: Path) -> str:
    return (
        f"import pathlib,time\np=pathlib.Path({str(stop_file)!r})\n"
        "d=time.monotonic()+5.0\n"
        "while not p.exists() and time.monotonic()<d:\n"
        "    time.sleep(0.08)\n"
    )


@pytest.mark.parametrize(
    ("work", "state"),
    [
        ("spin", "busy"),
        ("sleep", "stalled"),
    ],
)
def test_quiet_aligner_heartbeat_tells_slow_batch_from_stall(
    tmp_path, caplog, monkeypatch, work, state
):
    """#431: minimap2 spent hours on a batch of chr4 satellite ONT reads while
    the heartbeat repeated the same read count, which looked like a hang."""
    stop = tmp_path / "stop"
    expected_log = f"{Path(sys.executable).stem} {state}: no progress for"
    ticks_in_state = 0

    class _SignalingHeartbeat(Heartbeat):
        def report(self) -> None:
            nonlocal ticks_in_state
            before = len(caplog.records)
            super().report()
            if (
                any(expected_log in rec.getMessage() for rec in caplog.records[before:])
                and self.worker is not None
                and self.worker.running()
            ):
                ticks_in_state += 1
                if ticks_in_state >= 2:
                    stop.touch()

    monkeypatch.setattr(
        utils,
        "Heartbeat",
        lambda *a, **k: _SignalingHeartbeat(*a, interval=0.025, stall_after=0.15, **k),
    )
    body = _spin_until(stop) if work == "spin" else _sleep_until(stop)
    stage = [
        sys.executable,
        "-c",
        "import sys\nsys.stderr.write('[M::worker_pipeline] mapped 2 sequences\\n')\n"
        f"sys.stderr.flush()\n{body}",
        "minimap2",
    ]
    caplog.set_level(logging.INFO)
    with collecting(result := CommandResult(command="align")):
        with (tmp_path / "out").open("wb") as output:
            utils.run_pipeline([stage], stdout=output, heartbeat=True)
    assert expected_log in caplog.text
    assert ticks_in_state >= 2
    stalls = [w.code for w in result.warnings if w.code == "aligner_stalled"]
    assert stalls == (["aligner_stalled"] if state == "stalled" else [])


def test_aligner_waiting_on_busy_upstream_stage_is_not_stalled(tmp_path, monkeypatch):
    """PR #576 review: samtools collate reads a whole 30x input before bwa gets
    a read; bwa idling on its empty stdin meanwhile is no stall."""
    stop = tmp_path / "stop"
    ticks_past_stall = 0

    class _SignalingHeartbeat(Heartbeat):
        def report(self) -> None:
            nonlocal ticks_past_stall
            super().report()
            if time.monotonic() - self.started >= 0.20:
                ticks_past_stall += 1
                if ticks_past_stall >= 2:
                    stop.touch()

    monkeypatch.setattr(
        utils,
        "Heartbeat",
        lambda *a, **k: _SignalingHeartbeat(*a, interval=0.025, stall_after=0.15, **k),
    )
    collate = [
        sys.executable,
        "-c",
        f"{_spin_until(stop)}print('r')",
    ]
    aligner = [
        sys.executable,
        "-c",
        "import sys\nsys.stdin.read()\n"
        "sys.stderr.write('[M::process] Processed 1 reads\\n')",
        "bwa",
    ]
    with collecting(result := CommandResult(command="realign")):
        with (tmp_path / "out").open("wb") as output:
            utils.run_pipeline([collate, aligner], stdout=output, heartbeat=True)
    assert [w.code for w in result.warnings] == []


def test_sorting_after_the_aligner_exits_is_not_a_slow_batch(
    tmp_path, caplog, monkeypatch
):
    """PR #576 review: samtools sort's final merge runs for many minutes after
    bwa has exited; that is neither a slow aligner batch nor a stall."""
    stop = tmp_path / "stop"
    ticks_past_stall = 0
    now = 0.0
    # Scheduler delays during Python startup are not the sorting phase under test.
    # Advance only the heartbeat's clock, and only after the aligner has exited.
    monkeypatch.setattr(progress, "time", SimpleNamespace(monotonic=lambda: now))

    class _SignalingHeartbeat(Heartbeat):
        def report(self) -> None:
            nonlocal now, ticks_past_stall
            exited = self.worker is not None and not self.worker.running()
            if exited:
                now += self.stall_after
            super().report()
            if exited and now - self._progressed >= self.stall_after:
                ticks_past_stall += 1
                if ticks_past_stall >= 2:
                    stop.touch()

    monkeypatch.setattr(
        utils, "Heartbeat", partial(_SignalingHeartbeat, interval=0.025)
    )
    aligner = [
        sys.executable,
        "-c",
        "import sys\nsys.stderr.write('[M::process] Processed 1 reads\\n')\nprint('r')",
        "bwa",
    ]
    sort = [
        sys.executable,
        "-c",
        f"import sys\nsys.stdin.read()\n{_spin_until(stop)}",
    ]
    caplog.set_level(logging.INFO)
    with collecting(result := CommandResult(command="realign")):
        with (tmp_path / "out").open("wb") as output:
            utils.run_pipeline([aligner, sort], stdout=output, heartbeat=True)
    assert "no progress for" not in caplog.text
    assert [w.code for w in result.warnings] == []
    assert ticks_past_stall >= 2
