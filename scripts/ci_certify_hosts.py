"""Registered SSH destinations for remote writer certification."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from scripts.ci_certifications import PLATFORMS

_MEMORY_LEASE_RE = re.compile(r"[1-9]\d{0,3}[GM]")
_DEFAULT_LEASE_MEMORY = "8G"
_MACOS_ARM64_LEASE_MEMORY = "14G"


@dataclass(frozen=True)
class RemoteHost:
    alias: str
    platform: str
    memory: str | None = None
    checkout: str = "src/wgsextract-cli"

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*", self.checkout):
            raise ValueError(
                "Certification checkout must be a home-relative directory path"
            )

    @property
    def windows(self) -> bool:
        return self.platform == "windows-x64"

    @property
    def lease_memory(self) -> str:
        if self.memory is not None:
            return self.memory
        if self.platform == "macos-arm64":
            return _MACOS_ARM64_LEASE_MEMORY
        return _DEFAULT_LEASE_MEMORY


def hosts_for(target: str, config: Path) -> list[RemoteHost]:
    hosts: list[RemoteHost] = []
    if config.exists():
        try:
            with config.open("rb") as stream:
                data = tomllib.load(stream)
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise ValueError(
                f"Cannot read certification configuration {config}: {error}"
            ) from error
        section = data.get("certification", {})
        entries = section.get("hosts", []) if isinstance(section, dict) else None
        if not isinstance(entries, list):
            raise ValueError(f"{config}: expected [[certification.hosts]] entries")
        aliases: set[str] = set()
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or not {"alias", "platform"}.issubset(entry)
                or not set(entry).issubset({"alias", "platform", "mem", "checkout"})
            ):
                raise ValueError(
                    f"{config}: each certification host needs alias and platform"
                )
            alias, platform = entry["alias"], entry["platform"]
            memory = entry.get("mem")
            if (
                not isinstance(alias, str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", alias)
                or alias in aliases
                or alias in PLATFORMS
                or platform not in PLATFORMS
            ):
                raise ValueError(
                    f"{config}: invalid or duplicate certification SSH alias/platform"
                )
            if memory is not None and (
                not isinstance(memory, str) or not _MEMORY_LEASE_RE.fullmatch(memory)
            ):
                raise ValueError(
                    f"{config}: invalid certification host mem lease {memory!r}"
                )
            checkout = entry.get("checkout", "src/wgsextract-cli")
            if not isinstance(checkout, str):
                raise ValueError(f"{config}: certification checkout must be a string")
            hosts.append(RemoteHost(alias, platform, memory=memory, checkout=checkout))
            aliases.add(alias)
    matches = [host for host in hosts if target in (host.alias, host.platform)]
    if not matches:
        raise ValueError(
            f"No registered certification host for {target!r} in {config}. "
            "Add a [[certification.hosts]] entry with an SSH alias and platform "
            "or point --remote-config at a host registry."
        )
    return matches
