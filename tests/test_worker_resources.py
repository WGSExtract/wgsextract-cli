"""Load- and memory-aware pytest concurrency without changing explicit counts."""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import NamedTuple

import pytest

from tests import worker_resources
from tests.worker_resources import (
    GIB,
    busy_cpus,
    load_worker_limit,
    memory_worker_limit,
)


@pytest.mark.parametrize(
    ("available", "expected"),
    [(0, 1), (2 * GIB, 1), (4 * GIB, 3), (6 * GIB, 5), (10 * GIB, 9)],
)
def test_memory_worker_limit_reserves_controller_and_child_headroom(
    available: int, expected: int
) -> None:
    assert memory_worker_limit(available) == expected


def test_memory_worker_limit_does_not_cap_large_machines() -> None:
    assert memory_worker_limit(128 * GIB) >= 64


@pytest.mark.parametrize(
    ("workers", "busy", "load", "expected"),
    [
        (10, 0.4, 0.0, 10),
        (10, 0.4, 60.0, 10),
        (10, 3.0, 12.0, 7),
        (4, 3.0, 12.0, 4),
        (10, 10.0, 0.0, 5),
        (10, 10.0, 23.0, 3),
        (10, 10.0, 277.0, 2),
        (1, 10.0, 277.0, 1),
    ],
    ids=[
        "idle",
        "work-just-ended",
        "free-cpus",
        "still-fits",
        "work-just-started",
        "shared",
        "overloaded",
        "already-one",
    ],
)
def test_3112_automatic_count_leaves_busy_cpus_alone(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    workers: int,
    busy: float,
    load: float,
    expected: int,
) -> None:
    monkeypatch.setattr(worker_resources.psutil, "cpu_count", lambda: 10)
    monkeypatch.setattr(worker_resources.psutil, "getloadavg", lambda: (load, 0, 0))
    monkeypatch.setattr(worker_resources, "busy_cpus", lambda cpus: busy)
    assert load_worker_limit(workers, {}) == expected
    message = f"reduced from {workers} to {expected}: about {busy} of 10 CPUs"
    assert (message in capsys.readouterr().err) == (expected < workers)


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ({"COMPUTE_LEASE_CORES": "4"}, 4),
        ({"COMPUTE_LEASE_CORES": "64"}, 10),
        ({"GITHUB_ACTIONS": "true"}, 10),
    ],
)
def test_3112_leases_and_hosted_ci_do_not_measure_load(
    monkeypatch: pytest.MonkeyPatch, environment: dict[str, str], expected: int
) -> None:
    def unexpected(cpus: int) -> float:
        raise AssertionError("must not measure")

    monkeypatch.setattr(worker_resources, "busy_cpus", unexpected)
    assert load_worker_limit(10, environment) == expected


class _Times(NamedTuple):
    user: float
    idle: float
    guest: float = 0.0
    iowait: float = 0.0


@pytest.mark.parametrize(
    ("readings", "load", "expected"),
    [
        ([_Times(100, 100), _Times(175, 125)], 0.0, 6.0),
        ([_Times(100, 100), _Times(100, 200)], 40.0, 0.0),
        ([_Times(100, 100), _Times(150, 100, 50, 50)], 0.0, 4.0),
        ([_Times(100, 100), _Times(100, 100), _Times(150, 150)], 0.0, 4.0),
        ([_Times(100, 100)] * 4, 1.5, 1.5),
        ([_Times(100, 100)] * 4, 40.0, 8.0),
    ],
    ids=[
        "new-work-before-load-rises",
        "finished-work-before-load-falls",
        "linux-guest-and-iowait",
        "macos-repeated-reading",
        "load-fallback",
        "load-above-cpus",
    ],
)
def test_3112_busy_cpus_are_measured_with_load_average_as_fallback(
    monkeypatch: pytest.MonkeyPatch,
    readings: list[_Times],
    load: float,
    expected: float,
) -> None:
    remaining: Iterator[_Times] = iter(readings)
    fake = SimpleNamespace(
        cpu_times=lambda: next(remaining), getloadavg=lambda: (load, 0.0, 0.0)
    )
    monkeypatch.setattr(worker_resources, "psutil", fake)
    monkeypatch.setattr(worker_resources.time, "sleep", lambda seconds: None)
    assert busy_cpus(8) == pytest.approx(expected)
