"""One memory budget for local, selected and certification pytest workers."""

from __future__ import annotations

from collections.abc import Mapping

from wgsextract_cli.core.alignment.memory import available_memory

GIB = 1024**3
# Full runs: a worker holds about 0.6 GiB, 0.9 GiB in its largest tests; two
# peaked at 2.4 GiB and six at 3.9 GiB with the controller and child processes,
# of which fastp takes 1 GiB for any input. Budget 1 GiB per worker plus 1 GiB.
# Node counterpart: gui/app/scripts/test-workers.mjs.
WORKER_BYTES = GIB
CONTROLLER_BYTES = GIB


def memory_worker_limit(available: int) -> int:
    return max(1, (available - CONTROLLER_BYTES) // WORKER_BYTES)


def available_test_memory() -> int:
    """Use reclaimable physical RAM and any tighter Linux cgroup v2 allowance."""
    return available_memory()


def leased_test_memory(environment: Mapping[str, str]) -> int | None:
    """Memory reserved with the cores that set the default worker count, if any.

    The resource coordinator exports its core count as xdist's default as well as
    the memory reserved with it, which not every system enforces or reports. A
    different count was chosen by a person or a workflow, and stays as it is.
    """
    cores = environment.get("COMPUTE_LEASE_CORES")
    if not cores or cores != environment.get("PYTEST_XDIST_AUTO_NUM_WORKERS"):
        return None
    try:
        return int(environment["COMPUTE_LEASE_MEM"]) * 1024**2
    except (KeyError, ValueError):
        return None
