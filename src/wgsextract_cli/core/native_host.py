"""Native host detection independent of tool discovery and package support."""

import platform
import shutil
import subprocess
import sys

from wgsextract_cli.core.process_registry import run_captured


def is_linux_arm64() -> bool:
    return sys.platform.startswith("linux") and platform.machine().lower() in {
        "aarch64",
        "arm64",
    }


def is_arm64_docker_host() -> bool:
    """Linux ARM64, or an Apple Silicon Mac: Docker Desktop's Linux VM there
    is aarch64 too, so x86-64 images run only under emulation."""
    return is_linux_arm64() or (sys.platform == "darwin" and _apple_silicon())


def _apple_silicon() -> bool:
    """The Mac's CPU, not this process's: x86-64 Python under Rosetta reports
    x86_64 on Apple Silicon too."""
    if platform.machine().lower() in {"arm64", "aarch64"}:
        return True
    sysctl = shutil.which("sysctl") or "/usr/sbin/sysctl"
    try:
        found = run_captured(
            [sysctl, "-n", "hw.optional.arm64"],
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return found.returncode == 0 and found.stdout.strip() == "1"
