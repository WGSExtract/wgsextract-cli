"""Recognize a default pytest worker count that came with a resource lease."""

from __future__ import annotations

from collections.abc import Mapping


def leased_test_memory(environment: Mapping[str, str]) -> int | None:
    """Memory reserved with the cores that set the default worker count, if any.

    The resource coordinator exports its core count as xdist's default as well as
    the memory reserved with it, which not every system enforces or reports. A
    different count was chosen by a person or a workflow, and stays as it is.
    ``ci_certify_remote.BOOTSTRAP`` repeats this test: it runs without the checkout.
    """
    cores = environment.get("COMPUTE_LEASE_CORES")
    if not cores or cores != environment.get("PYTEST_XDIST_AUTO_NUM_WORKERS"):
        return None
    try:
        return int(environment["COMPUTE_LEASE_MEM"]) * 1024**2
    except (KeyError, ValueError):
        return None
