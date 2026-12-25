"""One memory budget for local, selected and certification pytest workers."""

from __future__ import annotations

from scripts.ci_worker_lease import leased_test_memory as leased_test_memory
from wgsextract_cli.core.alignment.memory import available_memory, windows_commit_limits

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
    """Use reclaimable RAM, capped by Linux cgroups or shared Windows commit."""
    commit = windows_commit_limits()
    caps = (limit for limit in (commit.system, commit.job) if limit is not None)
    return min([available_memory(), *caps])
