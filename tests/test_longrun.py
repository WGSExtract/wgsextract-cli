"""Regression coverage for #1636's interrupted runs and mismatched references."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from scripts.longrun import LongRun

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    sys.platform not in {"linux", "darwin"}, reason="POSIX benchmark driver"
)


@pytest.fixture
def coord(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    stub = tmp_path / "agent-coord"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$0.calls"\n', encoding="utf-8")
    stub.chmod(0o755)
    for helper in ("caffeinate", "systemd-inhibit"):
        fake = tmp_path / helper
        fake.write_text(
            "#!/bin/sh\n"
            'while [ "${1#-}" != "$1" ]; do shift; done\n'
            f'echo "$$" > "{tmp_path / "holder.pid"}"\n'
            'exec "$@"\n',
            encoding="utf-8",
        )
        fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    return tmp_path / "agent-coord.calls"


def _run_in_process(
    root: Path, action: Callable[[LongRun], None]
) -> subprocess.CompletedProcess[str]:
    from scripts.longrun import LongRun

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    returncode = 0
    with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
        try:
            with LongRun(root, name="bench", target="supervisor") as run:
                action(run)
        except SystemExit as exc:
            if exc.code is None:
                returncode = 0
            elif isinstance(exc.code, int):
                returncode = exc.code
            else:
                stderr_buf.write(f"{exc.code}\n")
                returncode = 1
        except OSError as exc:
            stderr_buf.write(f"{exc}\n")
            returncode = 1
    return subprocess.CompletedProcess(
        ["in-process"], returncode, stdout_buf.getvalue(), stderr_buf.getvalue()
    )


def _process_state(pid: int) -> str:
    if sys.platform == "linux":
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except (FileNotFoundError, ProcessLookupError):
            return ""
        _, sep, after = stat_text.rpartition(")")
        if sep:
            parts = after.split()
            if parts:
                return parts[0]
        return ""
    return subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=2,
    ).stdout.strip()


def _driver(
    root: Path, body: str, *args: str, timeout: float = 10
) -> subprocess.CompletedProcess[str]:
    source = (
        "import sys\nfrom pathlib import Path\nfrom scripts.longrun import LongRun\n"
        "root = Path(sys.argv[1])\n"
        "with LongRun(root, name='bench', target='supervisor') as run:\n"
        f"{body}"
    )
    return subprocess.run(
        [sys.executable, "-c", source, str(root), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )


def test_1636_failed_stage_alerts_and_resume_does_not_repeat_passed_work(
    tmp_path: Path, coord: Path
) -> None:
    root = tmp_path / "run"

    def run_pipeline(exit_code: str) -> Callable[[LongRun], None]:
        def _action(run: LongRun) -> None:
            run.hold("--io")
            run.stage(
                "slice",
                ["/bin/sh", "-c", 'echo once >> "$1"', "_", str(root / "count")],
            )
            run.require_slice(root)
            run.stage(
                "full",
                ["/bin/sh", "-c", 'echo worker-log; exit "$1"', "_", exit_code],
            )

        return _action

    failed = _run_in_process(root, run_pipeline("7"))
    assert failed.returncode == 7, failed.stderr
    assert not (root / "full" / "PASS").exists()
    log = root / "full" / "stage.log"
    alerts = coord.read_text(encoding="utf-8")
    assert "--as bench send --to supervisor bench FAIL host=" in alerts
    assert f"step=full exit=7 log={log}" in alerts
    assert f"step=full log={log}" in (root / "driver.log").read_text(encoding="utf-8")
    assert "FAIL exit=7" in (root / "handoff.md").read_text(encoding="utf-8")
    assert "worker-log" in log.read_text(encoding="utf-8")

    resumed = _run_in_process(root, run_pipeline("0"))
    assert resumed.returncode == 0, resumed.stderr
    assert (root / "count").read_text(encoding="utf-8").splitlines() == ["once"]
    assert (root / "full" / "PASS").is_file()
    stats = json.loads((root / "full" / "metrics.json").read_text(encoding="utf-8"))
    assert (
        stats["exit_code"] == 0
        and stats["wall_seconds"] > 0
        and stats["peak_rss_kib"] > 0
    )
    assert "bench PASS host=" in coord.read_text(encoding="utf-8")
    assert not (root / "driver.pid").exists()


def test_1636_bad_pin_refuses_to_reuse_pass_marker(tmp_path: Path, coord: Path) -> None:
    root, source = tmp_path / "run", tmp_path / "source"
    source.write_bytes(b"original")
    pin = hashlib.sha256(source.read_bytes()).hexdigest()

    def _action(run: LongRun) -> None:
        run.check_sha256(source, pin)
        run.stage("benchmark", ["true"])

    assert _run_in_process(root, _action).returncode == 0
    source.write_bytes(b"changed!")
    refused = _run_in_process(root, _action)
    assert refused.returncode != 0
    assert "SHA-256 mismatch" in (root / "driver.log").read_text(encoding="utf-8")
    assert "step=preflight exit=65" in coord.read_text(encoding="utf-8")


@pytest.mark.skipif(not shutil.which("samtools"), reason="samtools required")
def test_1636_cram_identity_refuses_wrong_reference_before_staging(
    tmp_path: Path, coord: Path
) -> None:
    root, reference, cram = (
        tmp_path / "run",
        tmp_path / "reference.fa",
        tmp_path / "reads.cram",
    )
    reference.write_text(">chr1\nACGTACGT\n", encoding="utf-8")
    sam = "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:8\nr1\t0\tchr1\t1\t60\t8M\t*\t0\t0\tACGTACGT\tIIIIIIII\n"
    subprocess.run(
        ["samtools", "view", "-C", "-T", str(reference), "-o", str(cram), "-"],
        input=sam,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=10,
    )

    def run_check(
        ref_path: Path, *, dictionary: bool
    ) -> subprocess.CompletedProcess[str]:
        def _action(run: LongRun) -> None:
            run.check_reference(cram, ref_path, dictionary=dictionary)
            run.stage("staging", ["true"])

        return _run_in_process(root, _action)

    wrong = tmp_path / "wrong.fa"
    wrong.write_text(">chr1\nTCGTACGT\n", encoding="utf-8")
    refused = run_check(wrong, dictionary=False)
    assert refused.returncode != 0
    assert "Reference M5 mismatch for chr1" in refused.stderr
    assert not (root / "staging").exists()
    dictionary = tmp_path / "ref.dict"
    dictionary.write_bytes(
        subprocess.check_output(["samtools", "dict", str(reference)], timeout=10)
    )
    assert run_check(dictionary, dictionary=True).returncode == 0


def test_1636_duplicate_driver_cannot_replace_handoff(
    tmp_path: Path, coord: Path
) -> None:
    root = tmp_path / "run"
    nested_code = (
        "import sys; from pathlib import Path; from scripts.longrun import LongRun\n"
        "with LongRun(Path(sys.argv[1]), name='racing', target='supervisor'): pass\n"
    )
    completed = _run_in_process(
        root,
        lambda run: run.stage("nested", [sys.executable, "-c", nested_code, str(root)]),
    )
    assert completed.returncode == 73
    assert "Another driver holds the lock" in (root / "nested" / "stage.log").read_text(
        encoding="utf-8"
    )
    assert (root / "handoff.md").read_text(encoding="utf-8").startswith("# bench\n")


def test_1636_unwritable_run_path_alerts_before_any_stage(
    tmp_path: Path, coord: Path
) -> None:
    occupied = tmp_path / "not-a-directory"
    occupied.touch()
    result = _run_in_process(occupied, lambda run: run.stage("benchmark", ["true"]))
    assert result.returncode != 0
    assert "step=preflight exit=1" in coord.read_text(encoding="utf-8")


def test_1636_sigterm_stops_worker_and_leaves_stage_retryable(
    tmp_path: Path, coord: Path
) -> None:
    root = tmp_path / "run"
    interrupted = _driver(
        root,
        """\
    run.stage('benchmark', ['/bin/sh', '-c', 'echo "$$"; kill -TERM "$PPID"; exec sleep 30'])
""",
    )
    assert interrupted.returncode == 143
    assert not (root / "benchmark" / "PASS").exists()
    lines = (root / "benchmark" / "stage.log").read_text(encoding="utf-8").splitlines()
    with pytest.raises(ProcessLookupError):
        os.kill(int(lines[-1]), 0)
    assert "step=benchmark exit=143" in coord.read_text(encoding="utf-8")
    assert (
        _run_in_process(root, lambda run: run.stage("benchmark", ["true"])).returncode
        == 0
    )


def test_2142_sigterm_before_wait_stops_worker_without_waiting_for_exit(
    tmp_path: Path, coord: Path
) -> None:
    root = tmp_path / "run"
    ready = tmp_path / "ready"
    interrupted = _driver(
        root,
        """\
    import os, signal, subprocess, time
    ready = Path(sys.argv[2])
    real_popen = subprocess.Popen
    def delayed_return_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        subprocess.Popen = real_popen
        try:
            deadline = time.monotonic() + 10.0
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.001)
            assert ready.exists(), "worker did not start"
            os.kill(os.getpid(), signal.SIGTERM)
            assert run._pending_signal == signal.SIGTERM
            return proc
        except BaseException:
            # LongRun cannot own the worker until Popen returns it.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=5)
            raise
    subprocess.Popen = delayed_return_popen
    try:
        run.stage(
            'benchmark',
            [
                '/bin/sh',
                '-c',
                'echo "$$"; echo ready > "$1"; exec sleep 30',
                '_',
                str(ready),
            ],
        )
    finally:
        subprocess.Popen = real_popen
""",
        str(ready),
        # Leave time for group cleanup after the inner 10-second startup wait.
        timeout=20,
    )
    assert interrupted.returncode == 143
    assert not (root / "benchmark" / "PASS").exists()
    lines = (root / "benchmark" / "stage.log").read_text(encoding="utf-8").splitlines()
    with pytest.raises(ProcessLookupError):
        os.kill(int(lines[-1]), 0)
    assert "step=benchmark exit=143" in coord.read_text(encoding="utf-8")
    assert (
        _run_in_process(root, lambda run: run.stage("benchmark", ["true"])).returncode
        == 0
    )


def test_2142_sigterm_on_successful_reap_kills_worker_group(
    tmp_path: Path, coord: Path
) -> None:
    root = tmp_path / "run"
    ready = tmp_path / "child-ready"
    command = (
        '{ echo ready > "$1"; exec sleep 30; } &\n'
        'echo "$!"\n'
        'while [ ! -s "$1" ]; do sleep 0.002; done\n'
        "exit 0"
    )
    interrupted = _driver(
        root,
        """\
    import os, signal
    real_wait4 = os.wait4
    def sigterm_on_reap(pid, options):
        reaped, raw, usage = real_wait4(pid, options)
        if reaped == pid:
            os.wait4 = real_wait4
            os.kill(os.getpid(), signal.SIGTERM)
        return reaped, raw, usage
    os.wait4 = sigterm_on_reap
    try:
        run.stage(
            'benchmark',
            ['/bin/sh', '-c', sys.argv[2], 'leader', sys.argv[3]],
        )
    finally:
        os.wait4 = real_wait4
""",
        command,
        str(ready),
    )
    log = root / "benchmark" / "stage.log"
    pid = int(log.read_text(encoding="utf-8").splitlines()[-1])
    worker_stopped = False
    try:
        assert interrupted.returncode == 143, interrupted.stderr
        deadline = time.monotonic() + 2
        while True:
            state = _process_state(pid)
            if not state or state.startswith("Z"):
                worker_stopped = True
                break
            assert time.monotonic() < deadline, f"worker {pid} still running: {state}"
            time.sleep(0.005)
        assert not (root / "benchmark" / "PASS").exists()
        assert "step=benchmark exit=143" in coord.read_text(encoding="utf-8")
        assert (
            _run_in_process(
                root, lambda run: run.stage("benchmark", ["true"])
            ).returncode
            == 0
        )
        assert (root / "benchmark" / "PASS").is_file()
    finally:
        if not worker_stopped:
            try:
                from scripts.safe_kill import safe_kill_pid

                safe_kill_pid(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize(
    ("end_leader", "status"), [("kill -KILL $$", 137), ("exit 7", 7)]
)
def test_1638_failed_stage_leader_cannot_leave_worker_running(
    tmp_path: Path, coord: Path, end_leader: str, status: int
) -> None:
    root = tmp_path / "run"
    ready = tmp_path / "child-ready"
    command = (
        '{ echo ready > "$1"; exec sleep 30; } &\n'
        'echo "$!"\n'
        'while [ ! -s "$1" ]; do sleep 0.002; done\n'
        f"{end_leader}"
    )
    result = _driver(
        root,
        "    run.stage('benchmark', ['/bin/sh', '-c', sys.argv[2], 'leader', sys.argv[3]])\n",
        command,
        str(ready),
    )
    log = root / "benchmark" / "stage.log"
    pid = int(log.read_text(encoding="utf-8").splitlines()[-1])
    worker_stopped = False
    try:
        assert result.returncode == status
        deadline = time.monotonic() + 2
        while True:
            state = _process_state(pid)
            if not state or state.startswith("Z"):
                worker_stopped = True
                break
            assert time.monotonic() < deadline, f"worker {pid} still running: {state}"
            time.sleep(0.005)
        assert not (root / "benchmark" / "PASS").exists()
        assert f"step=benchmark exit={status}" in coord.read_text(encoding="utf-8")
    finally:
        if not worker_stopped:
            try:
                from scripts.safe_kill import safe_kill_pid

                safe_kill_pid(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_3112_driver_blocks_sleep_until_it_exits(tmp_path: Path, coord: Path) -> None:
    root = tmp_path / "run"
    holder = tmp_path / "holder.pid"
    completed = _run_in_process(
        root,
        lambda run: run.stage(
            "benchmark", ["/bin/sh", "-c", 'kill -0 "$(cat "$1")"', "_", str(holder)]
        ),
    )
    assert completed.returncode == 0, completed.stderr
    assert "keep-awake: blocking" in (root / "driver.log").read_text(encoding="utf-8")
    assert not _process_state(int(holder.read_text(encoding="utf-8")))


def test_3112_killed_driver_releases_its_sleep_block(
    tmp_path: Path, coord: Path
) -> None:
    killed = _driver(tmp_path / "run", "    import os; os.kill(os.getpid(), 9)\n")
    assert killed.returncode == -signal.SIGKILL
    pid = int((tmp_path / "holder.pid").read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while (state := _process_state(pid)) and not state.startswith("Z"):
        assert time.monotonic() < deadline, f"holder {pid} still running: {state}"
        time.sleep(0.005)


def _sized_slice(root: Path, tree_mib: int | None) -> None:
    (root / "slice").mkdir(parents=True)
    (root / "slice" / "PASS").touch()
    peak = tree_mib and tree_mib * 1024
    (root / "slice" / "metrics.json").write_text(
        json.dumps({"peak_rss_kib": 1024, "peak_tree_rss_kib": peak}), encoding="utf-8"
    )


def test_3112_oversized_lease_is_refused_before_queueing(
    tmp_path: Path, coord: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import longrun

    _sized_slice(tmp_path, 1536)
    with pytest.raises(SystemExit) as refused:
        longrun.main(["size", str(tmp_path), "--mem", "6G"])
    assert refused.value.code == 65
    output = capsys.readouterr()
    assert not output.out
    assert "Use --mem 2048M" in output.err

    scaled = ["size", str(tmp_path), "--mem", "6G", "--memory-scale", "3"]
    assert longrun.main(scaled) == 0
    assert longrun.main(["size", str(tmp_path)]) == 0
    assert capsys.readouterr().out.splitlines() == ["6144M", "2048M"]

    explicit = _run_in_process(
        tmp_path / "run", lambda run: run.require_slice(tmp_path, lease_mib=6144)
    )
    assert explicit.returncode == 65


@pytest.mark.parametrize("scale", ["0", "-1", "nan", "inf", "1e308"])
@pytest.mark.parametrize("lease", [[], ["--mem", "6G"]])
def test_3112_unusable_memory_scale_never_sizes_a_lease(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    lease: list[str],
    scale: str,
) -> None:
    from scripts import longrun

    _sized_slice(tmp_path, 1536)
    with pytest.raises(SystemExit) as refused:
        longrun.main(["size", str(tmp_path), *lease, f"--memory-scale={scale}"])
    assert refused.value.code == 64
    output = capsys.readouterr()
    assert not output.out
    assert "memory scale must be positive and finite" in output.err


def test_3112_granted_oversized_lease_alerts_without_wasting_the_wait(
    tmp_path: Path, coord: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sized_slice(tmp_path, 1536)
    monkeypatch.setenv("COMPUTE_LEASE_MEM", "6144")
    completed = _run_in_process(
        tmp_path / "run", lambda run: run.require_slice(tmp_path)
    )
    assert completed.returncode == 0, completed.stderr
    alerts = coord.read_text(encoding="utf-8")
    assert "bench ATTENTION host=" in alerts
    assert "Use --mem 2048M" in alerts


def test_3112_slice_without_a_tree_peak_does_not_guess_a_size(
    tmp_path: Path, coord: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import longrun

    _sized_slice(tmp_path, None)
    with pytest.raises(SystemExit) as refused:
        longrun.main(["size", str(tmp_path)])
    assert refused.value.code == 65
    monkeypatch.setenv("COMPUTE_LEASE_MEM", "6144")
    completed = _run_in_process(
        tmp_path / "run", lambda run: run.require_slice(tmp_path)
    )
    assert completed.returncode == 0
    assert "ATTENTION" not in coord.read_text(encoding="utf-8")


# Hold memory until the monitor has sampled it, so no result depends on timing.
_HOLD_MEMORY = """\
import sys, time
from pathlib import Path
block = b"x" * int(sys.argv[1])
Path(sys.argv[2]).touch()
deadline = time.monotonic() + 30
while not Path(sys.argv[3]).exists():
    if time.monotonic() > deadline:
        sys.exit("never sampled")
    time.sleep(0.01)
"""


def test_3112_tree_peak_adds_up_the_stage_without_the_drivers_own_memory(
    tmp_path: Path, coord: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import longrun_guards

    root = tmp_path / "run"
    ready = [tmp_path / "ready-1", tmp_path / "ready-2"]
    sampled = tmp_path / "sampled"
    process_tree = longrun_guards.process_tree

    def sample(pid: int) -> dict[int, int]:
        both_ready = all(path.exists() for path in ready)
        tree = process_tree(pid)
        if both_ready:
            sampled.touch()
        return tree

    monkeypatch.setattr(longrun_guards, "process_tree", sample)
    pipeline = (
        '"$1" -c "$2" 60000000 "$3" "$5" & first=$!\n'
        '"$1" -c "$2" 60000000 "$4" "$5" || exit\n'
        'wait "$first"'
    )
    command = ["/bin/sh", "-c", pipeline, "_", sys.executable, _HOLD_MEMORY]
    # Linux reports at least this much as the stage's ru_maxrss.
    driver_bytes = 300_000_000
    driver_memory = b"x" * driver_bytes
    completed = _run_in_process(
        root, lambda run: run.stage("slice", [*command, *map(str, [*ready, sampled])])
    )
    assert completed.returncode == 0, completed.stderr
    metrics = json.loads((root / "slice" / "metrics.json").read_text(encoding="utf-8"))
    peak = metrics["peak_tree_rss_kib"] * 1024
    del driver_memory
    assert 1.5 * 60_000_000 < peak < driver_bytes


def test_3112_tree_peak_keeps_a_spike_between_samples(
    tmp_path: Path, coord: Path
) -> None:
    root = tmp_path / "run"
    completed = _driver(
        root,
        """\
    from scripts import longrun_guards
    ready, sampled = root / 'ready', root / 'sampled'
    def sample(pid):
        if ready.exists():
            sampled.touch()
        return {pid: 1024}
    longrun_guards.process_tree = sample
    run.stage('slice', [sys.executable, '-c', sys.argv[2], '200000000', str(ready), str(sampled)])
""",
        _HOLD_MEMORY,
    )
    assert completed.returncode == 0, completed.stderr
    metrics = json.loads((root / "slice" / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["peak_tree_rss_kib"] * 1024 > 150_000_000


def test_3112_monitor_alert_reaches_the_supervisor_while_the_stage_runs(
    tmp_path: Path, coord: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import longrun_guards

    monkeypatch.setattr(
        longrun_guards.MemoryMonitor,
        "sample",
        lambda monitor, _now: monitor.report("stalled on memory"),
    )
    wait_for_alert = (
        'i=0; until grep -q "ATTENTION.*stalled on memory" "$1"; do\n'
        "i=$((i + 1)); [ $i -lt 100 ] || exit 9; sleep 0.05; done"
    )
    coord.touch()
    completed = _run_in_process(
        tmp_path / "run",
        lambda run: run.stage(
            "full", ["/bin/sh", "-c", wait_for_alert, "_", str(coord)]
        ),
    )
    assert completed.returncode == 0, completed.stderr
    assert "ATTENTION step=full stalled on memory" in (
        tmp_path / "run" / "driver.log"
    ).read_text(encoding="utf-8")


def test_3155_signal_during_final_record_is_not_pass(tmp_path, coord, monkeypatch):
    from scripts.longrun import LongRun

    original = LongRun._record

    def record(run, state):
        original(run, state)
        if state == "PASS exit=0":
            os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(LongRun, "_record", record)
    result = _run_in_process(tmp_path / "run", lambda run: None)
    assert result.returncode == 128 + signal.SIGTERM
    assert " PASS " not in coord.read_text()
    assert "FAIL" in (tmp_path / "run/handoff.md").read_text()


def test_3155_signal_during_final_alert_corrects_status(tmp_path, coord, monkeypatch):
    from scripts.longrun import LongRun

    original = LongRun._alert

    def alert(run, state, status):
        original(run, state, status)
        if state == "PASS":
            os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(LongRun, "_alert", alert)
    result = _run_in_process(tmp_path / "run", lambda run: None)
    assert result.returncode == 128 + signal.SIGTERM
    alerts = [line for line in coord.read_text().splitlines() if "send --to" in line]
    assert " FAIL " in alerts[-1]
    assert "FAIL exit=143" in (tmp_path / "run/handoff.md").read_text()


def test_3155_signal_during_keepawake_release_corrects_status(
    tmp_path, coord, monkeypatch
):
    def action(run):
        original = run._awake.release

        def release():
            os.kill(os.getpid(), signal.SIGTERM)
            original()

        monkeypatch.setattr(run._awake, "release", release)

    result = _run_in_process(tmp_path / "run", action)
    assert result.returncode == 128 + signal.SIGTERM
    alerts = [line for line in coord.read_text().splitlines() if "send --to" in line]
    assert " FAIL " in alerts[-1]
    assert "FAIL exit=143" in (tmp_path / "run/handoff.md").read_text()
