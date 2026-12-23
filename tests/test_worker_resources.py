"""Memory-aware pytest concurrency without changing explicit worker counts."""

import pytest

from tests.worker_resources import GIB, memory_worker_limit


@pytest.mark.parametrize(
    ("available", "expected"),
    [(0, 1), (2 * GIB, 1), (4 * GIB, 2), (6 * GIB, 4), (10 * GIB, 7)],
)
def test_memory_worker_limit_reserves_controller_and_child_headroom(
    available: int, expected: int
) -> None:
    assert memory_worker_limit(available) == expected


def test_memory_worker_limit_does_not_cap_large_machines() -> None:
    assert memory_worker_limit(128 * GIB) >= 64
