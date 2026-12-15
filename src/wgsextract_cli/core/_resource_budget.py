"""Config-free CPU thread and RAM budgeting shared by core.resource_policy and core.utils."""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal, TypeVar, cast

from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.runtime import (
    ThreadTuningProfile,
    default_thread_tuning_profile,
)
from wgsextract_cli.core.thread_count import parse_thread_count

_Fn = TypeVar("_Fn", bound=Callable[..., Any])


def _live_resource_policy_fn(name: str, default: _Fn) -> _Fn:
    """Delegate through live ``core.resource_policy`` patches when loaded."""
    rp_mod = sys.modules.get(f"{__package__}.resource_policy")
    patched = getattr(rp_mod, name, None) if rp_mod is not None else None
    if callable(patched) and patched is not default:
        return cast(_Fn, patched)
    return default


@dataclass(frozen=True)
class StageThreadPlan:
    alignment: int
    sort: int
    markdup: int
    compression: int
    calling: int

    def record(self) -> None:
        if (result := current().result) is not None:
            result.provenance.params["thread_plan"] = asdict(self)


def stage_thread_plan(
    threads_arg: int | str | None = None,
    *,
    metal: bool = False,
    thread_profile_factory: Callable[
        [], ThreadTuningProfile
    ] = default_thread_tuning_profile,
) -> StageThreadPlan:
    """An explicit count applies everywhere; auto follows the host's core levels."""
    count = parse_thread_count(threads_arg)
    if count is not None:
        return StageThreadPlan(count, count, count, count, count)
    profile = thread_profile_factory()
    count = profile.threads
    total = getattr(profile, "cpu_alignment_threads", None) or count
    alignment = count if metal else total
    return StageThreadPlan(alignment, count, count, total, total)


def get_resource_threads(
    threads_arg: int | str | None = None,
    thread_profile_factory: Callable[
        [], ThreadTuningProfile
    ] = default_thread_tuning_profile,
    *,
    stage: Literal["sort", "markdup", "compression", "calling"] = "sort",
) -> str:
    """Resolve and record the thread plan without budgeting sort buffers."""
    if threads_arg is not None and str(threads_arg).strip().lower() != "auto":
        threads_arg = max(1, int(threads_arg))
    plan_fn = _live_resource_policy_fn("stage_thread_plan", stage_thread_plan)
    plan = plan_fn(threads_arg, thread_profile_factory=thread_profile_factory)
    plan.record()
    return str(getattr(plan, stage))


def bcftools_thread_args(threads: int | str) -> list[str]:
    """``--threads N`` for htslib-backed bcftools commands (N additional workers)."""
    extra = max(0, int(threads) - 1)
    return ["--threads", str(extra)] if extra > 0 else []


def samtools_thread_args(threads: int | str) -> list[str]:
    """``-@ N`` for samtools commands (N additional worker threads)."""
    extra = max(0, int(threads) - 1)
    return ["-@", str(extra)] if extra > 0 else []


def split_pipeline_threads(
    total: int | str,
    weights: Sequence[int],
    *,
    caps: Sequence[int | None] | None = None,
) -> tuple[int, ...]:
    """Split a CPU thread budget across concurrent pipeline stages.

    Every stage gets at least 1 thread (its own main thread) and at most its
    optional cap. When ``total >= len(weights)``, the returned counts sum to at
    most ``total`` (exactly ``total`` unless every stage hits its cap),
    allocated proportionally to ``weights`` via largest remainders.
    """
    n = len(weights)
    if n == 0:
        return ()
    if any(w <= 0 for w in weights):
        raise ValueError("Stage thread weights must be positive.")
    if caps is not None and len(caps) != n:
        raise ValueError("Stage thread caps must match weights length.")
    stage_caps: list[int | None] = (
        [None] * n
        if caps is None
        else [None if c is None else max(1, int(c)) for c in caps]
    )
    budget = max(1, int(total))
    if budget <= n:
        return (1,) * n

    alloc = [1] * n
    remaining = budget - n
    active = [i for i, cap in enumerate(stage_caps) if cap is None or alloc[i] < cap]
    while remaining > 0 and active:
        pool = sum(alloc[i] for i in active) + remaining
        weight_sum = sum(weights[i] for i in active)
        ideals = {i: pool * weights[i] / weight_sum for i in active}
        upper_capped = [
            i for i in active if (cap := stage_caps[i]) is not None and ideals[i] >= cap
        ]
        if upper_capped:
            for i in upper_capped:
                cap = stage_caps[i]
                assert cap is not None
                remaining -= cap - alloc[i]
                alloc[i] = cap
            active = [i for i in active if i not in upper_capped]
            continue
        lower_clamped = [i for i in active if ideals[i] <= alloc[i]]
        if lower_clamped:
            active = [i for i in active if i not in lower_clamped]
            continue
        floors = {i: max(alloc[i], int(ideals[i])) for i in active}
        used = sum(floors[i] - alloc[i] for i in active)
        left = remaining - used
        order = sorted(
            active,
            key=lambda i: (ideals[i] - floors[i], weights[i], -i),
            reverse=True,
        )
        for i in order[:left]:
            floors[i] += 1
        for i in active:
            alloc[i] = floors[i]
        remaining = 0
    return tuple(alloc)


def get_resource_defaults(
    threads_arg: int | str | None = None,
    memory_arg: str | None = None,
    thread_profile_factory: Callable[
        [], ThreadTuningProfile
    ] = default_thread_tuning_profile,
    *,
    stage: Literal["sort", "markdup", "compression", "calling"] = "sort",
) -> tuple[str, str]:
    """
    Calculate default CPU threads and memory if not provided.
    Memory defaults to at most 25% of effective RAM split across threads.
    """
    threads_fn = _live_resource_policy_fn("get_resource_threads", get_resource_threads)
    threads = threads_fn(threads_arg, thread_profile_factory, stage=stage)

    if memory_arg is not None and str(memory_arg).strip().lower() != "auto":
        memory = str(memory_arg)
    else:
        from wgsextract_cli.core.alignment._host_memory import current_total_memory

        per_thread_bytes = current_total_memory() // 4 // int(threads)
        if per_thread_bytes < 1:
            raise WGSExtractError(
                "Not enough RAM for the automatic memory budget; lower --threads."
            )
        if per_thread_bytes >= 1024**3:
            memory = f"{per_thread_bytes // 1024**3}G"
        elif per_thread_bytes >= 1024**2:
            memory = f"{per_thread_bytes // 1024**2}M"
        else:
            # Collation and JVM callers use the aggregate, without samtools' floor.
            mib = f"{per_thread_bytes / 1024**2:.20f}".rstrip("0")
            memory = f"{mib}M"

    return threads, memory
