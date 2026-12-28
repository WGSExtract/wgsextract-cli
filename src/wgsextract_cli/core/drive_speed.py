"""Best-effort speed classification of the volume that holds an existing path."""

import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Literal
from xml.parsers.expat import ExpatError

from wgsextract_cli.core.process_registry import launch_program
from wgsextract_cli.core.runtime_discovery import find_runtime
from wgsextract_cli.core.storage_placement import StorageInspector

DriveSpeed = Literal["fast", "slow", "unknown"]
_ZFS_AUX_SECTIONS = frozenset({"logs", "cache", "spares"})
_ZFS_PAYLOAD_SECTIONS = frozenset({"special", "dedup"})
_ZFS_VDEV_GROUP = re.compile(
    r"^(?:mirror|raidz[1-3]?|draid[1-3]?(?::\S+)?|replacing|spare|indirect|missing)"
    r"(?:-\d+)?$"
)


def _zpool_binary() -> str:
    if found := shutil.which("zpool"):
        return found
    for candidate in ("/usr/sbin/zpool", "/sbin/zpool"):
        if Path(candidate).is_file():
            return candidate
    return "zpool"


def _zfs_data_devices(status: str, pool: str = "") -> list[str]:
    """Return leaf vdev entries of a ZFS pool's payload-holding sections.

    Non-payload auxiliary sections (``logs``, ``cache``, ``spares``) are skipped
    so an SSD pool with an HDD spare or an HDD pool with an SSD cache/log vdev
    is classified by its payload vdevs. ``special`` (and ``dedup``) sections can
    hold payload blocks (e.g. ``special_small_blocks``) and are inspected.
    Non-``/dev/`` leaf entries (such as file-backed vdevs) are preserved so the
    caller treats them as unclassified (``"unknown"``) rather than silently
    dropping them.
    """
    devices: list[str] = []
    in_config = False
    in_aux = False
    for line in status.splitlines():
        stripped = line.strip()
        if not in_config:
            if stripped == "config:":
                in_config = True
            continue
        if not stripped:
            continue
        if stripped.startswith("errors:"):
            break
        first = stripped.split(None, 1)[0]
        if first == "NAME" or (pool and first == pool):
            continue
        if first in _ZFS_AUX_SECTIONS:
            in_aux = True
            continue
        if first in _ZFS_PAYLOAD_SECTIONS:
            in_aux = False
            continue
        if in_aux or _ZFS_VDEV_GROUP.fullmatch(first):
            continue
        devices.append(first)
    return devices


def command_bytes(*argv: str) -> bytes:
    """Bounded, local OS storage query."""
    try:
        result: subprocess.CompletedProcess[bytes] = launch_program(
            subprocess.run,
            argv,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return result.stdout
    except (OSError, subprocess.SubprocessError):
        return b""


def existing_ancestor(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def linux_block_rotational(block: Path) -> bool | None:
    try:
        raw = (block / "queue/rotational").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return raw == "1" if raw in {"0", "1"} else None


def _linux_speed(path: Path) -> DriveSpeed:
    source = command_bytes("findmnt", "-n", "-o", "SOURCE,FSTYPE", "-T", str(path))
    fields = source.decode(errors="replace").strip().split()
    if len(fields) != 2:
        return "unknown"
    device, filesystem = fields
    if filesystem == "zfs":
        pool = device.split("/", 1)[0]
        status = command_bytes(_zpool_binary(), "status", "-LP", pool).decode(
            errors="replace"
        )
        devices = _zfs_data_devices(status, pool)
    else:
        devices = [device.split("[", 1)[0]] if device.startswith("/dev/") else []
    speeds: list[DriveSpeed] = []
    for disk in devices:
        if not disk.startswith("/dev/"):
            speeds.append("unknown")
            continue
        topology = command_bytes("lsblk", "-srn", "-o", "TYPE,ROTA,RM,TRAN", disk)
        try:
            text = topology.decode()
        except UnicodeDecodeError:
            speeds.append("unknown")
            continue
        rows = [line.split() for line in text.splitlines() if line.strip()]
        if any(len(row) >= 3 and ("1" in row[1:3] or "usb" in row[3:]) for row in rows):
            speeds.append("slow")
        elif any(row[0] == "disk" for row in rows) and all(
            row[1:3] == ["0", "0"] for row in rows
        ):
            speeds.append("fast")
        else:
            speeds.append("unknown")
    if "slow" in speeds:
        return "slow"
    return "fast" if speeds and all(speed == "fast" for speed in speeds) else "unknown"


def _mac_speed(path: Path) -> DriveSpeed:
    mount = path
    while mount != mount.parent and not os.path.ismount(mount):
        mount = mount.parent
    raw = command_bytes("/usr/sbin/diskutil", "info", "-plist", str(mount))
    if not raw:
        return "unknown"
    try:
        info = plistlib.loads(raw)
    except (plistlib.InvalidFileException, ValueError, TypeError, ExpatError, OSError):
        return "unknown"
    if not isinstance(info, dict):
        return "unknown"
    protocol = str(info.get("BusProtocol", "")).casefold()
    if (
        protocol == "usb"
        or info.get("RemovableMedia") is True
        or info.get("Removable") is True
        or info.get("SolidState") is False
    ):
        return "slow"
    return "fast" if info.get("SolidState") is True else "unknown"


def _windows_speed(path: Path) -> DriveSpeed:
    drive = path.drive.rstrip(":")
    if not re.fullmatch(r"[a-zA-Z]", drive):
        return "unknown"
    query = (
        f"$d = Get-Partition -DriveLetter '{drive}' | Get-Disk; "
        "$p = @(Get-PhysicalDisk | Where-Object { "
        "($d.UniqueId -and $_.UniqueId -eq $d.UniqueId) -or "
        "($d.SerialNumber -and $_.SerialNumber -eq $d.SerialNumber) }); "
        "@{bus=[string]$d.BusType; media=if ($p.Count -eq 1) "
        "{[string]$p[0].MediaType} else {''}} | ConvertTo-Json -Compress"
    )
    shell = find_runtime("powershell", "pwsh")
    if shell is None:
        return "unknown"
    raw = command_bytes(shell, "-NoProfile", "-NonInteractive", "-Command", query)
    if not raw:
        return "unknown"
    try:
        info = json.loads(raw)
    except (ValueError, UnicodeError, TypeError, OSError):
        return "unknown"
    if not isinstance(info, dict):
        return "unknown"
    if info.get("bus") in {"USB", "SD", "MMC", "iSCSI"} or info.get("media") == "HDD":
        return "slow"
    return (
        "fast" if info.get("media") == "SSD" or info.get("bus") == "NVMe" else "unknown"
    )


def drive_speed(path: Path) -> DriveSpeed:
    path = existing_ancestor(path)
    placement = StorageInspector().classify(path)
    if placement == "network":
        return "slow"
    if placement == "cloud":
        return "unknown"
    if sys.platform == "linux":
        return _linux_speed(path)
    if sys.platform == "darwin":
        return _mac_speed(path)
    if sys.platform == "win32":
        return _windows_speed(path)
    return "unknown"
