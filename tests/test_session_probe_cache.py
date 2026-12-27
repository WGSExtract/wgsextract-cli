"""Unit tests for ``tests.session_probe_cache`` runtime-override bypass guards."""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_tools
from tests.session_probe_cache import install_session_probe_cache
from wgsextract_cli.core import dependency_checks, process_registry
from wgsextract_cli.core.dependencies import clear_tool_caches


def _spawn_fake_banner(
    orig_popen: type[subprocess.Popen[str]], banner: str
) -> subprocess.Popen[str]:
    """Launch a tiny real Python child so Windows pipe probes get genuine OS pipes."""
    return orig_popen(
        [sys.executable, "-c", f"import sys; sys.stdout.write({banner!r})"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@needs_tools("samtools")
@pytest.mark.parametrize("seam", ["popen", "instance_spawn", "which"])
def test_warm_version_cache_bypasses_when_runtime_seam_is_patched(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    tmp_path: Path,
    seam: str,
) -> None:
    install_session_probe_cache(monkeypatch, tmp_path_factory)

    real_version = dependency_checks.get_tool_version("samtools")
    assert real_version and not real_version.startswith("Error:")

    # Exercise discovery itself: ARM64 probes no longer search for a checked
    # executable twice. Only the session cache should be warm, not the disk cache.
    clear_tool_caches()
    monkeypatch.setattr(
        dependency_checks,
        "_persistent_version_cache_path",
        lambda: tmp_path / "tool-versions.json",
    )
    seen: list[list[str]] = []
    orig_popen = subprocess.Popen

    if seam == "popen":

        def fake_popen(cmd: Sequence[str], **_kwargs: Any) -> subprocess.Popen[str]:
            argv = [str(part) for part in cmd]
            seen.append(argv)
            return _spawn_fake_banner(orig_popen, "samtools 9.99-fake-popen\n")

        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        version = dependency_checks.get_tool_version("samtools")
        assert seen
        assert version == "samtools 9.99-fake-popen"
    elif seam == "instance_spawn":

        def fake_spawn(
            _key: str, cmd: Sequence[str], **_kwargs: Any
        ) -> subprocess.Popen[str]:
            argv = [str(part) for part in cmd]
            seen.append(argv)
            return _spawn_fake_banner(orig_popen, "samtools 9.99-fake-spawn\n")

        monkeypatch.setattr(process_registry.proc_registry, "spawn", fake_spawn)
        version = dependency_checks.get_tool_version("samtools")
        assert seen
        assert version == "samtools 9.99-fake-spawn"
    else:
        orig_which = shutil.which

        def spy_which(cmd: str, *args: Any, **kwargs: Any) -> str | None:
            seen.append([cmd])
            return orig_which(cmd, *args, **kwargs)

        monkeypatch.setattr(shutil, "which", spy_which)
        version = dependency_checks.get_tool_version("samtools")
        assert seen
        assert version == real_version

    # Fake banner must never have been published to the shared session cache.
    monkeypatch.undo()
    clear_tool_caches()
    install_session_probe_cache(monkeypatch, tmp_path_factory)
    assert dependency_checks.get_tool_version("samtools") == real_version
