"""One memory budget for local, selected and certification pytest workers."""

from __future__ import annotations

from wgsextract_cli.core.alignment.memory import available_memory

GIB = 1024**3
# Full-suite workers retain imports, reference tables and test reports. Allow
# 1.25 GiB each plus 1 GiB for the controller and transient child processes.
# The Node counterpart is gui/app/scripts/test-workers.mjs.
WORKER_BYTES = 5 * GIB // 4
CONTROLLER_BYTES = GIB


def memory_worker_limit(available: int) -> int:
    return max(1, (available - CONTROLLER_BYTES) // WORKER_BYTES)


def available_test_memory() -> int:
    """Use reclaimable physical RAM and any tighter container allowance."""
    return available_memory()
