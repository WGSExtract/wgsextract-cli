"""CPU thread and RAM resource budgeting, re-exported from its config-free and config-backed parts."""

from __future__ import annotations

from wgsextract_cli.core._compression_threads import (
    configured_compression_threads as configured_compression_threads,
)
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
from wgsextract_cli.core.runtime import (
    ThreadTuningProfile as ThreadTuningProfile,
)
from wgsextract_cli.core.runtime import (
    default_thread_tuning_profile as default_thread_tuning_profile,
)
