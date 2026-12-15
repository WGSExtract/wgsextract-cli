"""native/bench/power.py: energy of a command from powermetrics samples (#547)."""

from __future__ import annotations

import importlib.util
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


# Stands in for powermetrics, which needs root: emits `-f plist` samples every
# `-i` ms whose CPU power is 3 W while the marker file exists, and 1 W otherwise,
# with a constant 0.5 W GPU. Options before powermetrics' own: "stop=N" exits
# after N samples, "nogpu" leaves out the GPU fields, "ready=PATH" creates PATH
# once after enough active samples have been flushed to dominate pre-active idle.
FAKE_POWERMETRICS = textwrap.dedent(
    """
    import plistlib, sys, time, os
    marker = sys.argv[1]
    options = sys.argv[2:sys.argv.index("--samplers")]
    stop = [int(o[5:]) for o in options if o.startswith("stop=")]
    ready = [o[6:] for o in options if o.startswith("ready=")]
    ready_path = ready[0] if ready else None
    ready_written = False
    interval = int(sys.argv[sys.argv.index("-i") + 1]) / 1000
    count = int(sys.argv[sys.argv.index("-n") + 1]) if "-n" in sys.argv else None
    last = time.monotonic()
    idle_s = 0.0
    post_first_active_s = 0.0
    active_n = 0
    if stop:
        count = stop[0]
    while count is None or count > 0:
        time.sleep(interval)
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
                and post_first_active_s >= max(1.0, 2.5 * idle_s)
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
    cmd, marker = fake_powermetrics(tmp_path, f"ready={ready}")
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
            time.sleep(0.2)
            print("alignments")
            raise SystemExit(3)
            """
        ),
        encoding="utf-8",
    )
    out = tmp_path / "run"
    result = subprocess.run(
        [sys.executable, str(POWER), "run", "--cmd", cmd, "--interval", "100"]
        + ["--idle", "0.5", "--out", str(out), "--"]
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
    cmd, _ = fake_powermetrics(tmp_path)
    working = subprocess.run(
        [sys.executable, str(POWER), "check", "--cmd", cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    failing = subprocess.run(
        [
            sys.executable,
            str(POWER),
            "check",
            "--cmd",
            shlex.join([sys.executable, "-c", "exit(1)"]),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )

    assert working.returncode == 0
    assert "CPU 1.00 W" in working.stdout
    assert failing.returncode == 1
    assert "cannot sample power" in failing.stderr


def test_sampler_that_stops_while_waiting_for_quiet_does_not_hold_up_the_run(
    tmp_path: Path,
) -> None:
    # PR #565 review: an exited sampler made the quiet wait spin for 30 minutes.
    cmd, _ = fake_powermetrics(tmp_path, "stop=5")
    out = tmp_path / "run"
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, str(POWER), "run", "--cmd", cmd, "--interval", "100"]
        + ["--idle", "0.2", "--quiet", "0", "--out", str(out), "--"]
        + [sys.executable, "-c", "print('alignments')"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )

    assert time.monotonic() - started < 30
    assert result.returncode == 0
    assert result.stdout == "alignments\n"
    assert "running without power data" in result.stderr
    report = read_report(out / "power.txt")
    assert report["status"] == "failed"
    assert "stopped" in report["error"]
    assert "package_wh" not in report


def test_check_rejects_a_sampler_without_gpu_power(tmp_path: Path) -> None:
    cmd, _ = fake_powermetrics(tmp_path, "nogpu")
    result = subprocess.run(
        [sys.executable, str(POWER), "check", "--cmd", cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )

    assert result.returncode == 1
    assert "no GPU energy" in result.stderr
