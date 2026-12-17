"""CPU thread and RAM resource budgeting, including config-backed compression threads."""

from __future__ import annotations

from wgsextract_cli.core._resource_budget import (
    StageThreadPlan as StageThreadPlan,
)
from wgsextract_cli.core._resource_budget import (
    bcftools_thread_args as bcftools_thread_args,
)
from wgsextract_cli.core._resource_budget import (
    get_resource_defaults as get_resource_defaults,
)
from wgsextract_cli.core._resource_budget import (
    get_resource_threads as get_resource_threads,
)
from wgsextract_cli.core._resource_budget import (
    samtools_thread_args as samtools_thread_args,
)
from wgsextract_cli.core._resource_budget import (
    split_pipeline_threads as split_pipeline_threads,
)
from wgsextract_cli.core._resource_budget import (
    stage_thread_plan as stage_thread_plan,
)
from wgsextract_cli.core.errors import WGSExtractError as WGSExtractError
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.runtime import (
    ThreadTuningProfile as ThreadTuningProfile,
)
from wgsextract_cli.core.runtime import (
    default_thread_tuning_profile as default_thread_tuning_profile,
)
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
