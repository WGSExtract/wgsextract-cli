"""One CPU and memory budget for local, selected and certification pytest workers."""

from __future__ import annotations

import sys
import time
from collections.abc import Mapping

import psutil

from scripts.ci_worker_lease import leased_cores
from scripts.ci_worker_lease import leased_test_memory as leased_test_memory
from wgsextract_cli.core.alignment.memory import available_memory, windows_commit_limits

GIB = 1024**3
# Full runs: a worker holds about 0.6 GiB, 0.9 GiB in its largest tests; two
# peaked at 2.4 GiB and six at 3.9 GiB with the controller and child processes,
# of which fastp takes 1 GiB for any input. Budget 1 GiB per worker plus 1 GiB.
# Node counterpart: gui/app/scripts/test-workers.mjs.
WORKER_BYTES = GIB
CONTROLLER_BYTES = GIB
# A busy machine still gets some parallelism, so a short spike costs little.
MIN_BUSY_WORKERS = 2


def memory_worker_limit(available: int) -> int:
    return max(1, (available - CONTROLLER_BYTES) // WORKER_BYTES)


def available_test_memory() -> int:
    """Use reclaimable RAM, capped by Linux cgroups or shared Windows commit."""
    commit = windows_commit_limits()
    caps = (limit for limit in (commit.system, commit.job) if limit is not None)
    return min([available_memory(), *caps])


def busy_cpus(cpus: int) -> float:
    """Measure CPUs in use now, or use the load average if the counters stand still.

    The load average trails by a minute: it misses runs that have just started and
    still counts one that has just ended. macOS sometimes repeats old counters.
    """

    def counters() -> tuple[float, float]:
        times = psutil.cpu_times()
        # Linux already counts guest time as user time.
        guest = getattr(times, "guest", 0.0) + getattr(times, "guest_nice", 0.0)
        return sum(times) - guest, times.idle + getattr(times, "iowait", 0.0)

    total, idle = counters()
    for _ in range(3):
        time.sleep(0.5)
        new_total, new_idle = counters()
        if new_total > total:
            return cpus * min(
                1.0, max(0.0, 1 - (new_idle - idle) / (new_total - total))
            )
    return min(float(cpus), psutil.getloadavg()[0])


def load_worker_limit(workers: int, environment: Mapping[str, str]) -> int:
    """Fit an automatic count to the lease, or else to the CPUs others leave.

    Take the free CPUs, or the share this run would get if it asked for them all
    alongside the work already running or queued, whichever is more.
    """
    leased = leased_cores(environment)
    if leased is not None:
        return min(workers, leased)
    # Hosted runners have no other work, and their counts match the shard planner.
    if workers <= MIN_BUSY_WORKERS or environment.get("GITHUB_ACTIONS") == "true":
        return workers
    # os.cpu_count() can report a PYTHON_CPU_COUNT setting instead of the machine.
    cpus = psutil.cpu_count() or workers
    busy = busy_cpus(cpus)
    demand = max(busy, psutil.getloadavg()[0])
    share = cpus * cpus / (cpus + demand)
    limit = min(workers, max(MIN_BUSY_WORKERS, round(max(cpus - busy, share))))
    if limit < workers:
        print(
            f"pytest workers reduced from {workers} to {limit}: about {busy:.1f} of "
            f"{cpus} CPUs are in use, load {demand:.1f}. Use -n N to choose a count.",
            file=sys.stderr,
        )
    return limit
