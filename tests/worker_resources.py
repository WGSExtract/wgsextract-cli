"""One memory budget for local, selected and certification pytest workers."""

from __future__ import annotations

from collections.abc import Mapping

from wgsextract_cli.core.alignment.memory import available_memory

GIB = 1024**3
# A full two-worker run on 16 GiB peaked at 3.6 GiB, including file cache.
# Budget 1.25 GiB per worker plus 1 GiB for shared imports, the controller and
# transient children (summed RSS double-counts shared pages). Node counterpart:
# gui/app/scripts/test-workers.mjs.
WORKER_BYTES = 5 * GIB // 4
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
