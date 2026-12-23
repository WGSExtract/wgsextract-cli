"""Memory allowance wording must not change the central admission decision."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from wgsextract_cli.core.alignment import memory as alignment_memory
from wgsextract_cli.core.resource_estimates import (
    GIB,
    HostRequirement,
    check_host_requirement,
)
from wgsextract_cli.core.results import CommandResult, collecting
from wgsextract_cli.core.utils import WGSExtractError


def memory_probes(monkeypatch, *, physical, cap, platform="linux"):
    """Simulate OS reports, not the diagnostic's capacity calculation."""
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(
        alignment_memory.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=physical, available=physical),
    )
    read_text = Path.read_text
    files = {
        "/proc/self/cgroup": "0::/\n",
        "/proc/self/mountinfo": "",
        "/sys/fs/cgroup/memory.max": "max" if cap is None else str(cap),
        "/sys/fs/cgroup/memory.current": "0",
        "/sys/fs/cgroup/memory.stat": "inactive_file 0\n",
    }

    def read_os_file(path, *args, **kwargs):
        name = path.as_posix()
        if name in files:
            if platform != "linux":
                raise FileNotFoundError(name)
            return files[name]
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_os_file)


@pytest.mark.parametrize(
    ("operation", "advice"),
    [
        ("realign", "Lower --threads or --memory."),
        ("DeepVariant", "Lower --batch-size or --threads."),
        ("Clair3", "Lower --threads."),
    ],
)
@pytest.mark.parametrize("cap", [None, 2 * GIB, 15 * GIB, 20 * GIB])
@pytest.mark.parametrize("floor_offset", [-1, 0, 1, None])
@pytest.mark.parametrize("enforce", [False, True])
def test_host_requirement_memory_allowance_and_admission(
    monkeypatch, operation, advice, cap, floor_offset, enforce
):
    memory_probes(monkeypatch, physical=15 * GIB, cap=cap)
    capacity = min(15 * GIB, cap) if cap is not None else 15 * GIB
    floor = None if floor_offset is None else capacity + floor_offset
    requirement = HostRequirement(operation, (), 16 * GIB, 1, None, memory_floor=floor)
    result = CommandResult(command=operation)
    floor_short = floor_offset == 1
    capped = cap == 2 * GIB
    has = (
        "the process or container memory allowance is 2.0 GiB"
        if capped
        else "this computer has 15.0 GiB"
    )
    subject = "The process or container memory allowance" if capped else "This computer"
    if floor_short:
        needed = "~2.1 GiB" if capped else "~16 GiB"
        shortfall = f"at least {needed} RAM, but {has}"
        message = f"{subject} can't meet this {operation} run's requirement: it needs {shortfall}."
        fit = (
            "Increase the process or container memory allowance for this run."
            if capped
            else "Use a computer with more memory for this run."
        )
        expected = (
            f"{message} {fit} Rerun with --no-preflight to override (not recommended)."
            if enforce
            else f"{message} Running anyway (--no-preflight)."
        )
    else:
        shortfall = f"~16 GiB RAM at these settings, but {has}"
        expected = f"This {operation} run needs {shortfall}; it may swap or be killed. {advice}"
    with collecting(result):
        if floor_short and enforce:
            with pytest.raises(WGSExtractError) as error:
                check_host_requirement(
                    requirement, enforce=enforce, memory_advice=advice
                )
            assert str(error.value) == expected
        else:
            check_host_requirement(requirement, enforce=enforce, memory_advice=advice)
            assert result.warnings[0].message == expected
    assert len(result.warnings) == 1
    assert result.details["host_requirement"] == {
        "operation": operation,
        "line": f"this {operation} run needs no disk, ~16 GiB RAM, on 1 thread (time not estimated)",
        "disk": [],
        "memory_bytes": 16 * GIB,
        "memory_floor_bytes": floor,
        "memory_capacity_bytes": capacity,
        "threads": 1,
        "approximate_hours": None,
        "shortfalls": [shortfall],
        "enforced": enforce,
    }


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
@pytest.mark.parametrize("memory", [2 * GIB - 1, 2 * GIB, 2 * GIB + 1])
def test_host_requirement_uncapped_platforms_keep_admission(
    monkeypatch, platform, memory
):
    memory_probes(monkeypatch, physical=2 * GIB, cap=None, platform=platform)
    result = CommandResult(command="realign")
    requirement = HostRequirement("realign", (), memory, 1, None, memory_floor=GIB)
    with collecting(result):
        check_host_requirement(
            requirement, enforce=True, memory_advice="Lower --threads or --memory."
        )
    assert [warning.message for warning in result.warnings] == (
        [
            "This realign run needs ~2.1 GiB RAM at these settings, but this computer has 2.0 GiB; "
            "it may swap or be killed. Lower --threads or --memory."
        ]
        if memory > 2 * GIB
        else []
    )


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_host_requirement_uncapped_floor_advice(monkeypatch, platform):
    memory_probes(monkeypatch, physical=2 * GIB, cap=None, platform=platform)
    with collecting(CommandResult(command="realign")):
        with pytest.raises(WGSExtractError) as error:
            check_host_requirement(
                HostRequirement("realign", (), 4 * GIB, 1, None, memory_floor=3 * GIB),
                enforce=True,
                memory_advice="Lower --threads or --memory.",
            )
    assert str(error.value) == (
        "This computer can't meet this realign run's requirement: it needs at least ~3 GiB RAM, "
        "but this computer has 2.0 GiB. Use a computer with more memory for this run. "
        "Rerun with --no-preflight to override (not recommended)."
    )


@pytest.mark.parametrize("cap", [None, 2 * GIB])
@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize("enforce", [False, True])
def test_host_requirement_floor_admission_is_unchanged(
    monkeypatch, cap, offset, enforce
):
    memory_probes(monkeypatch, physical=15 * GIB, cap=cap)
    capacity = cap or 15 * GIB
    requirement = HostRequirement(
        "realign", (), 20 * GIB, 1, None, memory_floor=capacity + offset
    )
    refused = False
    with collecting(CommandResult(command="realign")):
        try:
            check_host_requirement(requirement, enforce=enforce)
        except WGSExtractError:
            refused = True
    assert refused == (enforce and offset > 0)
    assert alignment_memory.total_memory() == capacity
