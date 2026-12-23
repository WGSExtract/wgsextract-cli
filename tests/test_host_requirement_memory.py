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
    requirement = HostRequirement(
        operation,
        (),
        16 * GIB,
        1,
        None,
        memory_floor=floor,
        memory_minimum=floor if operation == "realign" else None,
    )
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
            advice
            if operation != "realign"
            else "Increase the process or container memory allowance for this run."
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
                HostRequirement(
                    "realign",
                    (),
                    4 * GIB,
                    1,
                    None,
                    memory_floor=3 * GIB,
                    memory_minimum=3 * GIB,
                ),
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


@pytest.mark.parametrize("source", [None, "Docker"])
@pytest.mark.parametrize("physical_offset", [-1, 0, 1])
def test_host_requirement_allowance_advice_checks_physical_memory_2965(
    monkeypatch, source, physical_offset
):
    minimum = 12 * GIB
    memory_probes(monkeypatch, physical=minimum + physical_offset, cap=4 * GIB)
    requirement = HostRequirement(
        "realign",
        (),
        16 * GIB,
        1,
        None,
        memory_floor=minimum,
        memory_minimum=minimum,
        memory_capacity=4 * GIB,
        memory_capacity_source=source,
    )
    subject = "Docker" if source else "The process or container memory allowance"
    has = "Docker has" if source else "the process or container memory allowance is"
    advice = (
        "Use a computer with more memory for this run."
        if physical_offset < 0
        else "Increase the memory available to Docker for this run."
        if source
        else "Increase the process or container memory allowance for this run."
    )
    with collecting(CommandResult(command="realign")):
        with pytest.raises(WGSExtractError) as error:
            check_host_requirement(
                requirement, enforce=True, memory_advice="Lower --threads or --memory."
            )
    assert str(error.value) == (
        f"{subject} can't meet this realign run's requirement: it needs "
        f"at least ~12 GiB RAM, but {has} 4.0 GiB. {advice} "
        "Rerun with --no-preflight to override (not recommended)."
    )


@pytest.mark.parametrize("source", [None, "Docker"])
@pytest.mark.parametrize("floor_offset", [-1, 0, 1])
@pytest.mark.parametrize("disk_offset", [-1, 0, 1])
def test_host_requirement_disk_shortage_subject_2965(
    monkeypatch, tmp_path, source, floor_offset, disk_offset
):
    from tests.disk_volumes import Volumes

    memory_probes(monkeypatch, physical=15 * GIB, cap=4 * GIB)
    volumes = Volumes(monkeypatch)
    volumes.free[tmp_path] = 50
    requirement = HostRequirement(
        "realign",
        ((str(tmp_path), 50 * GIB + disk_offset),),
        8 * GIB,
        1,
        None,
        memory_floor=4 * GIB + floor_offset,
        memory_minimum=4 * GIB + floor_offset,
        memory_capacity=4 * GIB,
        memory_capacity_source=source,
    )
    memory_clause = (
        "at least ~4.1 GiB RAM" if floor_offset > 0 else "~8 GiB RAM at these settings"
    )
    has = "Docker has" if source else "the process or container memory allowance is"
    memory_clause += f", but {has} 4.0 GiB"
    advice = (
        "Increase the memory available to Docker for this run."
        if floor_offset > 0 and source
        else "Increase the process or container memory allowance for this run."
        if floor_offset > 0
        else "Lower --threads or --memory."
    )
    result = CommandResult(command="realign")
    with collecting(result):
        if disk_offset > 0 or floor_offset > 0:
            with pytest.raises(WGSExtractError) as error:
                check_host_requirement(
                    requirement,
                    enforce=True,
                    disk_advice="Free up space.",
                    memory_advice="Lower --threads or --memory.",
                )
            subject = (
                "This computer"
                if disk_offset > 0
                else "Docker"
                if source
                else "The process or container memory allowance"
            )
            disk_clause = (
                f"~51 GiB disk on {tmp_path}, but 50.0 GiB is free; "
                if disk_offset > 0
                else ""
            )
            disk_advice = " Free up space." if disk_offset > 0 else ""
            assert str(error.value) == (
                f"{subject} can't meet this realign run's requirement: it needs "
                f"{disk_clause}{memory_clause}.{disk_advice} {advice} "
                "Rerun with --no-preflight to override (not recommended)."
            )
        else:
            check_host_requirement(
                requirement,
                enforce=True,
                disk_advice="Free up space.",
                memory_advice="Lower --threads or --memory.",
            )
            assert result.warnings[0].message == (
                f"This realign run needs {memory_clause}; it may swap or be killed. {advice}"
            )


@pytest.mark.parametrize("minimum_offset", [-1, 0, 1, None])
@pytest.mark.parametrize("source", [None, "Docker"])
def test_host_requirement_caller_minimum_controls_advice_not_admission_2965(
    monkeypatch, minimum_offset, source
):
    memory_probes(monkeypatch, physical=15 * GIB, cap=4 * GIB)
    requirement = HostRequirement(
        "DeepVariant",
        (),
        17 * GIB,
        4,
        None,
        memory_floor=7 * GIB,
        memory_capacity=4 * GIB,
        memory_capacity_source=source,
        memory_minimum=None if minimum_offset is None else 4 * GIB + minimum_offset,
    )
    subject = "Docker" if source else "The process or container memory allowance"
    has = "Docker has" if source else "the process or container memory allowance is"
    advice = (
        "Increase the memory available to Docker for this run."
        if minimum_offset == 1 and source
        else "Increase the process or container memory allowance for this run."
        if minimum_offset == 1
        else "Lower --batch-size."
    )
    with collecting(CommandResult(command="DeepVariant")):
        with pytest.raises(WGSExtractError) as error:
            check_host_requirement(
                requirement,
                enforce=True,
                memory_advice="Lower --batch-size or --threads.",
                memory_floor_advice="Lower --batch-size.",
            )
    assert str(error.value) == (
        f"{subject} can't meet this DeepVariant run's requirement: it needs "
        f"at least ~7 GiB RAM, but {has} 4.0 GiB. {advice} "
        "Rerun with --no-preflight to override (not recommended)."
    )
