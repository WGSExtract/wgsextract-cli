"""native/bench/power.py: energy of a command from powermetrics samples (#547)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import plistlib
import shlex
import subprocess
import sys
import textwrap
import time
from functools import cache
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the aligner benchmarks run on macOS"
)

POWER = Path(__file__).resolve().parents[1] / "native" / "bench" / "power.py"


@cache
def _power_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_wgse_native_bench_power", POWER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _run_power_in_process(*argv: str) -> subprocess.CompletedProcess[str]:
    module = _power_module()
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        rc = module.main(list(argv))
    return subprocess.CompletedProcess(
        [str(POWER), *argv], rc, stdout.getvalue(), stderr.getvalue()
    )


# Stands in for powermetrics, which needs root: emits `-f plist` samples every
# `-i` ms whose CPU power is 3 W while the marker file exists, and 1 W otherwise,
# with a constant 0.5 W GPU. Options before powermetrics' own: "stop=N" exits
# after N samples, "nogpu" leaves out the GPU fields, "pace=MS" paces wall-clock
# sampling at MS ms while recording actual elapsed time, "fast" emits `-n`
# one-shot check samples without sleeping, and "ready=PATH" creates PATH once
# after enough active samples have been flushed to dominate pre-active idle.
FAKE_POWERMETRICS = textwrap.dedent(
    """
    import plistlib, sys, time, os
    marker = sys.argv[1]
    options = sys.argv[2:sys.argv.index("--samplers")]
    stop = [int(o[5:]) for o in options if o.startswith("stop=")]
    pace = [int(o[5:]) / 1000 for o in options if o.startswith("pace=")]
    ready = [o[6:] for o in options if o.startswith("ready=")]
    ready_path = ready[0] if ready else None
    ready_written = False
    interval = int(sys.argv[sys.argv.index("-i") + 1]) / 1000
    step = pace[0] if pace else interval
    count = int(sys.argv[sys.argv.index("-n") + 1]) if "-n" in sys.argv else None
    fast_oneshot = "fast" in options and count is not None and not stop
    last = time.monotonic()
    idle_s = 0.0
    post_first_active_s = 0.0
    active_n = 0
    if stop:
        count = stop[0]
    while count is None or count > 0:
        if fast_oneshot:
            seconds = interval
        else:
            time.sleep(step)
            now = time.monotonic()
            seconds, last = now - last, now
        elapsed_ns = int(seconds * 1e9)
        elapsed_s = elapsed_ns / 1e9
        active = os.path.exists(marker)
        cpu_mw = 3000.0 if active else 1000.0
        processor = {"cpu_energy": cpu_mw * elapsed_s, "ane_energy": 0.0}
        if "nogpu" not in options:
            processor["gpu_energy"] = 500.0 * elapsed_s
        sample = {"elapsed_ns": elapsed_ns, "processor": processor}
        sys.stdout.buffer.write(plistlib.dumps(sample) + b"\\0")
        sys.stdout.flush()
        if active:
            active_n += 1
            if active_n > 1:
                post_first_active_s += elapsed_s
            if (
                ready_path
                and not ready_written
                and active_n >= 4
                and post_first_active_s >= max(0.3, 2.5 * idle_s)
            ):
                open(ready_path, "w", encoding="utf-8").close()
                ready_written = True
        else:
            idle_s += elapsed_s
        count = None if count is None else count - 1
    """
)


def fake_powermetrics(tmp_path: Path, *options: str) -> tuple[str, Path]:
    script = tmp_path / "fake_powermetrics.py"
    script.write_text(FAKE_POWERMETRICS, encoding="utf-8")
    marker = tmp_path / "busy"
    return shlex.join([sys.executable, str(script), str(marker), *options]), marker


def read_report(path: Path) -> dict[str, str]:
    return dict(
        line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines()
    )


def test_integrate_and_report_compute_exact_gross_and_net_energy() -> None:
    module = _power_module()
    raw_samples = [
        # Idle baseline over [0.0, 1.0]: 1.0 W CPU, 0.5 W GPU.
        (0.5, 0.5, 1000.0, 500.0),
        # Straddles started=1.0 ([0.5, 1.5]): 0.5 s idle inside the run window.
        (1.5, 1.0, 1000.0, 500.0),
        # Long active interior ([1.5, 13.5]): 12.0 s at 3.0 W CPU, 0.5 W GPU.
        (13.5, 12.0, 3000.0, 500.0),
        # Straddles ended=15.0 ([13.5, 15.5]): 1.5 s active inside the run window.
        (15.5, 2.0, 3000.0, 500.0),
    ]
    stream = module.PlistStream()
    samples = []
    for end, seconds, cpu_mw, gpu_mw in raw_samples:
        elapsed_ns = int(seconds * 1e9)
        elapsed_s = elapsed_ns / 1e9
        plist_bytes = (
            plistlib.dumps(
                {
                    "elapsed_ns": elapsed_ns,
                    "processor": {
                        "cpu_energy": cpu_mw * elapsed_s,
                        "gpu_energy": gpu_mw * elapsed_s,
                        "ane_energy": 0.0,
                    },
                }
            )
            + b"\0"
        )
        plists = stream.feed(plist_bytes)
        assert len(plists) == 1
        samples.append(module.to_sample(plists[0], end))

    idle = module.integrate(samples, 0.0, 1.0)
    run_energy = module.integrate(samples, 1.0, 15.0)
    fields = module.report(run_energy, 14.0, idle)

    assert float(fields["coverage"]) == pytest.approx(1.0, abs=1e-4)
    assert float(fields["idle_cpu_w"]) == pytest.approx(1.0, abs=1e-3)
    assert float(fields["idle_package_w"]) == pytest.approx(1.5, abs=1e-3)
    assert float(fields["mean_package_w"]) == pytest.approx(48.0 / 14.0, abs=1e-3)
    # 13.5 s of +2 W CPU above idle = 27.0 W*s; constant 0.5 W GPU nets to 0.0.
    assert float(fields["net_cpu_wh"]) * 3600 == pytest.approx(27.0, abs=0.05)
    assert float(fields["net_gpu_wh"]) * 3600 == pytest.approx(0.0, abs=1e-4)

    # Uncovered gap [1.0, 1.5] scales active samples to full 14.0 s at mean power.
    partial_energy = module.integrate(samples[2:], 1.0, 15.0)
    partial_fields = module.report(partial_energy, 14.0, idle)
    assert float(partial_fields["coverage"]) == pytest.approx(13.5 / 14.0, abs=1e-4)
    assert float(partial_fields["net_cpu_wh"]) * 3600 == pytest.approx(28.0, abs=0.05)
    assert float(partial_fields["net_gpu_wh"]) * 3600 == pytest.approx(0.0, abs=1e-4)


def test_run_reports_energy_above_the_idle_baseline(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    cmd, marker = fake_powermetrics(tmp_path, "pace=20", f"ready={ready}")
    # Touch the marker immediately and wait until fake_powermetrics publishes
    # the one-shot ready marker once active (3 W) samples dominate any startup
    # idle delay, then hold active briefly so power.py's pipe reader drains the
    # active window before exit. Leave the marker present through exit so the
    # trailing sample covering `ended` also stays active.
    workload = tmp_path / "workload.py"
    workload.write_text(
        textwrap.dedent(
            """
            import os, sys, time

            marker, ready_path = sys.argv[1:3]
            open(marker, "w", encoding="utf-8").close()
            deadline = time.monotonic() + 30.0
            while not os.path.exists(ready_path):
                if time.monotonic() > deadline:
                    raise SystemExit("timed out waiting for active power samples")
                time.sleep(0.01)
            time.sleep(0.1)
            print("alignments")
            raise SystemExit(3)
            """
        ),
        encoding="utf-8",
    )
    out = tmp_path / "run"
    result = subprocess.run(
        [sys.executable, str(POWER), "run", "--cmd", cmd, "--interval", "100"]
        + ["--idle", "0.12", "--out", str(out), "--"]
        + [sys.executable, "-S", str(workload), str(marker), str(ready)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )

    assert result.returncode == 3
    assert result.stdout == "alignments\n"
    report = read_report(out / "power.txt")
    assert report["status"] == "ok"
    assert float(report["idle_cpu_w"]) == pytest.approx(1.0, rel=0.05)
    assert float(report["idle_package_w"]) == pytest.approx(1.5, rel=0.05)
    run_s = float(report["run_s"])
    # Gross energy is everything drawn during the run, net only the 2 W extra.
    gross_package_w = float(report["package_wh"]) * 3600 / run_s
    assert gross_package_w > 2.5
    net_cpu_ws = float(report["net_cpu_wh"]) * 3600
    assert run_s < net_cpu_ws <= 2.0 * run_s * 1.05 + 0.05
    assert float(report["net_gpu_wh"]) * 3600 == pytest.approx(0.0, abs=0.05)


def test_check_reports_a_sampler_that_cannot_run(tmp_path: Path) -> None:
    cmd, _ = fake_powermetrics(tmp_path, "fast")
    working = _run_power_in_process("check", "--cmd", cmd)
    failing = _run_power_in_process(
        "check",
        "--cmd",
        shlex.join([sys.executable, "-c", "exit(1)"]),
    )

    assert working.returncode == 0
    assert "CPU 1.00 W" in working.stdout
    assert failing.returncode == 1
    assert "cannot sample power" in failing.stderr


def test_sampler_that_stops_while_waiting_for_quiet_does_not_hold_up_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    # PR #565 review: an exited sampler made the quiet wait spin for 30 minutes.
    module = _power_module()
    Sample = module.Sample

    class _StoppedInQuietWaitSampler:
        """Scripted sampler whose timestamps span the idle window and stops on wait_for_next."""

        def __init__(self, command: object, interval_ms: int, log: object) -> None:
            self.samples = [
                Sample(10.0, 0.1, 100.0, 50.0, 0.0),
                Sample(10.5, 0.5, 500.0, 250.0, 0.0),
            ]
            self.error: str | None = None
            self.stopped = False
            self.wait_for_next_calls = 0

        def wait_for(self, done: object, timeout: float) -> bool:
            assert callable(done)
            return bool(done(self.samples))

        def wait_for_next(self, timeout: float) -> bool:
            self.wait_for_next_calls += 1
            self.stopped = True
            return False

        def stop(self) -> None:
            self.stopped = True

    created: list[_StoppedInQuietWaitSampler] = []

    def _make_sampler(
        command: object, interval_ms: int, log: object
    ) -> _StoppedInQuietWaitSampler:
        instance = _StoppedInQuietWaitSampler(command, interval_ms, log)
        created.append(instance)
        return instance

    monkeypatch.setattr(module, "Sampler", _make_sampler)
    cmd = shlex.join([sys.executable, "-c", "pass"])
    out = tmp_path / "run"
    started = time.monotonic()
    rc = module.main(
        ["run", "--cmd", cmd, "--interval", "100", "--idle", "0.2", "--quiet", "0"]
        + ["--out", str(out), "--", sys.executable, "-c", "print('alignments')"]
    )
    captured = capfd.readouterr()

    assert time.monotonic() - started < 30
    assert len(created) == 1 and created[0].wait_for_next_calls == 1
    assert rc == 0
    assert captured.out == "alignments\n"
    assert "running without power data" in captured.err
    assert "stopped while waiting for a quiet window" in captured.err
    report = read_report(out / "power.txt")
    assert report["status"] == "failed"
    assert "stopped while waiting for a quiet window" in report["error"]
    assert "package_wh" not in report


def test_check_rejects_a_sampler_without_gpu_power(tmp_path: Path) -> None:
    cmd, _ = fake_powermetrics(tmp_path, "nogpu", "fast")
    result = _run_power_in_process("check", "--cmd", cmd)

    assert result.returncode == 1
    assert "no GPU energy" in result.stderr


def test_3161_sampler_exec_format_failure_runs_command(tmp_path):
    sampler = tmp_path / "invalid-sampler"
    sampler.write_text("not an executable format\n")
    sampler.chmod(0o755)
    marker = tmp_path / "command-ran"
    out = tmp_path / "out"
    result = _run_power_in_process(
        "run",
        "--cmd",
        str(sampler),
        "--out",
        str(out),
        "--",
        sys.executable,
        "-c",
        f"from pathlib import Path; Path({str(marker)!r}).touch()",
    )
    assert result.returncode == 0
    assert marker.is_file()
    assert "status=failed" in (out / "power.txt").read_text()


def test_3161_batched_samples_have_consecutive_intervals(tmp_path):
    import os
    import threading
    from types import SimpleNamespace

    module = _power_module()
    payload = b"".join(
        plistlib.dumps(
            {
                "elapsed_ns": 1_000_000_000,
                "processor": {"cpu_energy": energy, "gpu_energy": 0},
            }
        )
        + b"\0"
        for energy in (1000, 3000)
    )
    read_fd, write_fd = os.pipe()
    os.write(write_fd, payload)
    os.close(write_fd)
    sampler = module.Sampler.__new__(module.Sampler)
    sampler.samples = []
    sampler.error = None
    sampler._changed = threading.Condition()
    sampler._stopping = threading.Event()
    sampler._process = SimpleNamespace(stdout=os.fdopen(read_fd, "rb"))
    sampler._read()
    first, second = sampler.samples
    assert first.end == pytest.approx(second.start, rel=0, abs=1e-6)
    assert module.integrate(
        sampler.samples, second.start, second.end
    ).cpu_mj == pytest.approx(3000)
