"""Host lease and macOS VM limit shared by the lab and certification guests.

Apple's license allows two macOS VMs at a time on a Mac. Everything that boots
one holds the same coordinator lock until the VM has stopped.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from typing import Any

LOCK = "wgsextract-macos-vms"
MACOS_VM_LIMIT = 2


def lease_command(lock: str, cores: int, mem: str, label: str) -> list[str]:
    return [
        "agent-coord",
        "run",
        "--cores",
        str(cores),
        "--mem",
        mem,
        "--lock",
        lock,
        "--label",
        label,
        "--",
        sys.executable,
        *sys.orig_argv[1:],
    ]


def holds_lock(lock: str) -> bool:
    """Whether the enclosing coordinator lease was started with this lock."""
    held = os.environ.get("AGENT_COORD_LOCK_GEN", "")
    return lock in {entry.rpartition(":")[0] for entry in held.split(",")}


def enter_lease(lock: str, cores: int, mem: str, label: str) -> None:
    """Return holding the lock, restarting this command under a lease if needed."""
    if holds_lock(lock):
        return
    coordinator = shutil.which("agent-coord")
    if not coordinator:
        raise FileNotFoundError("agent-coord is not on PATH")
    if os.environ.get("COMPUTE_LEASE_CORES"):
        # A nested lease would count this work twice; add the lock to the outer one.
        if subprocess.run([coordinator, "phase", "--exclusive-lock", lock]).returncode:
            raise SystemExit(f"The {lock} lock is busy; try again once it is free.")
        return
    sys.stdout.flush()
    os.execv(coordinator, lease_command(lock, cores, mem, label))


def tart_vms() -> list[dict[str, Any]]:
    listing = subprocess.run(
        ["tart", "list", "--source", "local", "--format", "json"],
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    vms: list[dict[str, Any]] = json.loads(listing.stdout)
    return vms


def vm_limit_problem(vms: list[dict[str, Any]]) -> str | None:
    running = [str(vm["Name"]) for vm in vms if vm.get("Running")]
    if len(running) < MACOS_VM_LIMIT:
        return None
    return (
        f"{len(running)} Tart VMs are already running ({', '.join(running)}); "
        f"a Mac may run {MACOS_VM_LIMIT} macOS VMs at a time"
    )


def reserve_lab_vm() -> None:
    """Hold the shared macOS VM lock for a whole Install Lab command."""
    try:
        enter_lease(LOCK, 4, "12G", "macOS Install Lab")
    except FileNotFoundError:
        print(
            "agent-coord is not installed: make sure no other macOS VM job runs "
            "on this Mac at the same time.",
            flush=True,
        )
    if problem := vm_limit_problem(tart_vms()):
        raise SystemExit(f"{problem}. Shut one down first.")
