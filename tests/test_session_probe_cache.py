"""Unit tests for ``tests.session_probe_cache`` runtime-override bypass guards."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence
from typing import Any

import pytest

from tests.htslib_helpers import needs_tools
from tests.session_probe_cache import install_session_probe_cache
from wgsextract_cli.core import dependency_checks, process_registry
from wgsextract_cli.core.dependencies import tool_versions


class _FakeProbeProcess:
    """Minimal Popen-like handle with a non-zero sentinel PID (never pid=0)."""

    def __init__(self, cmd: list[str], stdout: str) -> None:
        self.args = cmd
        # Non-existent positive 32-bit PID: never pass pid=0 into process-tree cleanup.
        self.pid = 0x7FFFFFFF
        self.returncode: int | None = 0
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self._stdout = stdout

    def poll(self) -> int | None:
        return self.returncode

    def _internal_poll(self, *_args: Any, **_kwargs: Any) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0

    def communicate(
        self, input: Any = None, timeout: float | None = None
    ) -> tuple[str, str]:
        del input, timeout
        return self._stdout, ""

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


@needs_tools("samtools")
@pytest.mark.parametrize("seam", ["popen", "instance_spawn", "which"])
def test_warm_version_cache_bypasses_when_runtime_seam_is_patched(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    seam: str,
) -> None:
    install_session_probe_cache(monkeypatch, tmp_path_factory)

    real_version = dependency_checks.get_tool_version("samtools")
    assert real_version and not real_version.startswith("Error:")

    # Clear production's in-process dict so only the session probe cache is warm.
    tool_versions.clear()
    seen: list[list[str]] = []

    if seam == "popen":

        def fake_popen(cmd: Sequence[str], **_kwargs: Any) -> _FakeProbeProcess:
            argv = [str(part) for part in cmd]
            seen.append(argv)
            return _FakeProbeProcess(argv, "samtools 9.99-fake-popen\n")

        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        version = dependency_checks.get_tool_version("samtools")
        assert seen
        assert version == "samtools 9.99-fake-popen"
    elif seam == "instance_spawn":

        def fake_spawn(
            _key: str, cmd: Sequence[str], **_kwargs: Any
        ) -> _FakeProbeProcess:
            argv = [str(part) for part in cmd]
            seen.append(argv)
            return _FakeProbeProcess(argv, "samtools 9.99-fake-spawn\n")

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
    tool_versions.clear()
    install_session_probe_cache(monkeypatch, tmp_path_factory)
    assert dependency_checks.get_tool_version("samtools") == real_version
