"""Mac aligner lookup shared by tool discovery and alignment, without config or probes."""

import shutil
from pathlib import Path

# Installing wgse-bwa-mem2 changes auto's choice of records, not just speed.
MAC_PACKAGES = ("wgse-bwa", "wgse-bwa-mem3", "wgse-minimap2")


def arm64_process(machine: str) -> bool:
    # A Rosetta process is x86-64 even on Apple silicon.
    return machine.lower() in {"arm64", "aarch64"}


def packaged_path(prefix: str, binary: str) -> Path:
    return Path(prefix) / "libexec" / "wgse-aligners" / binary


def build_path(binary: str, *, prefix: str, machine: str) -> str | None:
    """Look for a Darwin build on PATH before checking the Pixi prefix."""
    # Pixi prepends bin to PATH. Keep these packages outside bin so a user
    # build still wins, even if its capabilities check subsequently fails.
    path = shutil.which(binary)
    if path is None and binary in MAC_PACKAGES and arm64_process(machine):
        packaged = packaged_path(prefix, binary)
        if packaged.is_file():
            return str(packaged)
    return path
