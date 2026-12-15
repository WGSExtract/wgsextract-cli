"""native/bench/power.py: energy of a command from powermetrics samples (#547)."""

from __future__ import annotations

import shlex
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the aligner benchmarks run on macOS"
)

POWER = Path(__file__).resolve().parents[1] / "native" / "bench" / "power.py"

# Stands in for powermetrics, which needs root: emits `-f plist` samples every
# `-i` ms whose CPU power is 3 W while the marker file exists, and 1 W otherwise,
# with a constant 0.5 W GPU. Options before powermetrics' own: "stop=N" exits
# after N samples, "nogpu" leaves out the GPU fields, "ack=PATH" atomically
# records "<idle_s> <post_first_active_s> <active_n>" after each active sample.
FAKE_POWERMETRICS = textwrap.dedent(
    """
    import plistlib, sys, time, os
    marker = sys.argv[1]
    options = sys.argv[2:sys.argv.index("--samplers")]
    stop = [int(o[5:]) for o in options if o.startswith("stop=")]
    ack = [o[4:] for o in options if o.startswith("ack=")]
    ack_path = ack[0] if ack else None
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
        active = os.path.exists(marker)
        cpu_mw = 3000 if active else 1000
        processor = {"cpu_energy": round(cpu_mw * seconds), "ane_energy": 0}
        if "nogpu" not in options:
            processor["gpu_energy"] = round(500 * seconds)
        sample = {"elapsed_ns": int(seconds * 1e9), "processor": processor}
        sys.stdout.buffer.write(plistlib.dumps(sample) + b"\\0")
        sys.stdout.flush()
        if active:
            active_n += 1
            if active_n > 1:
                post_first_active_s += seconds
            if ack_path:
                tmp = ack_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as ack_file:
                    ack_file.write(
                        f"{idle_s:.6f} {post_first_active_s:.6f} {active_n}\\n"
                    )
                os.replace(tmp, ack_path)
        else:
            idle_s += seconds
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


def test_run_reports_energy_above_the_idle_baseline(tmp_path: Path) -> None:
    ack = tmp_path / "ack"
    observed = tmp_path / "observed"
    cmd, marker = fake_powermetrics(tmp_path, f"ack={ack}")
    # Touch the marker immediately and wait until fake_powermetrics has emitted
    # enough active (3 W) samples strictly inside the command window to dominate
    # any startup delay before printing and failing with exit code 3. Keep the
    # marker present through exit so the trailing sample covering `ended` is
    # also recorded as active rather than idle.
    workload = tmp_path / "workload.py"
    workload.write_text(
        textwrap.dedent(
            """
            import os, sys, time

            marker, ack_path, observed_path = sys.argv[1:4]
            open(marker, "w", encoding="utf-8").close()
            deadline = time.monotonic() + 30.0
            while True:
                if os.path.exists(ack_path):
                    with open(ack_path, encoding="utf-8") as ack_file:
                        parts = ack_file.read().split()
                    if len(parts) == 3:
                        idle_s, active_s, active_n = (
                            float(parts[0]),
                            float(parts[1]),
                            int(parts[2]),
                        )
                        if active_n >= 3 and active_s >= max(0.9, 2.0 * idle_s):
                            with open(observed_path, "w", encoding="utf-8") as out:
                                out.write(f"{active_s:.6f}\\n")
                            break
                if time.monotonic() > deadline:
                    raise SystemExit("timed out waiting for active power samples")
                time.sleep(0.01)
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
        + [sys.executable, "-S", str(workload), str(marker), str(ack), str(observed)],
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
    observed_active_s = float(observed.read_text(encoding="utf-8").strip())
    # Gross energy is everything drawn during the run, net only the 2 W extra.
    gross_package_w = float(report["package_wh"]) * 3600 / run_s
    assert gross_package_w > 2.5
    net_cpu_ws = float(report["net_cpu_wh"]) * 3600
    assert (
        2.0 * observed_active_s * 0.9 - 0.05 <= net_cpu_ws <= 2.0 * run_s * 1.05 + 0.05
    )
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
