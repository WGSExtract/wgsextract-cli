"""The config-backed compression thread budget, for core.bgzf and core.resource_policy."""

from __future__ import annotations

from wgsextract_cli.core._resource_budget import get_resource_threads
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.thread_count import parse_thread_count


def configured_compression_threads(threads: int | str | None = None) -> str:
    """Resolve the compression thread budget from an override, active context,
    or ``settings['cpu_threads']`` without bypassing ``stage_thread_plan``."""
    if threads is None:
        threads = current().compression_threads
    if threads is None:
        from wgsextract_cli.core.config import settings

        try:
            threads = parse_thread_count(settings.get("cpu_threads"))
        except ValueError:
            pass  # An invalid config default falls back to auto, as in the CLI.
    return get_resource_threads(threads, stage="compression")
