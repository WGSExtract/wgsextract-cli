"""Test stand-ins for pixi."""

import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Sequence
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import python_tool
from tests.fakes.pixi_cli import run_pixi
from wgsextract_cli.core import execution_context, pixi_lock, pixi_tools
from wgsextract_cli.core.operation_signals import CancelToken
from wgsextract_cli.core.process_registry import run_captured
from wgsextract_cli.core.runtime import source_checkout_root

_FAKE_PIXI_CLI = Path(__file__).with_name("pixi_cli.py").read_text(encoding="utf-8")
_read_checkout_sizes = cache(pixi_lock.read_locked_environment_sizes)

# An environment's Python: this interpreter, reporting the environment as its prefix.
_ENV_PYTHON = """\
import runpy, sys

sys.prefix = {prefix!r}
args = sys.argv[1:]
if args[:1] == ["-c"]:
    sys.argv = ["-c", *args[2:]]
    exec(compile(args[1], "<string>", "exec"), {{"__name__": "__main__"}})
elif args:
    sys.argv = args
    runpy.run_path(args[0], run_name="__main__")
"""


class FakePixi:
    """A pixi stand-in for one workspace, with environments under ``root/envs``.

    Like pixi, ``run``, ``list`` and ``install`` install a missing environment
    (marked by ``conda-meta/pixi``) unless given ``--no-install``, ``clean``
    removes it, and
    ``run --no-install`` of a missing one runs the host's programs. Without
    ``--manifest-path`` it finds the workspace in the current directory or a
    parent. It knows only the workspace at ``manifest``; ``None`` is any.
    """

    def __init__(
        self, root: Path, manifest: Path | None, bindir: Path | None = None
    ) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self._state = root / "pixi-state.json"
        self._data: dict[str, Any] = {
            "manifest": str(manifest) if manifest else None,
            "envs": {},
            "info_stdout": None,
            "list_stdout": None,
            "list_returncode": 0,
            "list_walk_limit": None,
            "run_stdout": None,
            "host_python": True,
        }
        self._save()
        self.host_bin = root / "host-bin"
        self.host_bin.mkdir()
        self.exe = python_tool(
            bindir or root / "pixi-bin",
            "pixi",
            f"import sys\nsys.argv.insert(1, {str(self._state)!r})\n" + _FAKE_PIXI_CLI,
        )

    def _save(self) -> None:
        self._state.write_text(json.dumps(self._data), encoding="utf-8")

    def set(self, **outputs: object) -> None:
        """Replace an answer: info_stdout, list_stdout/list_returncode,
        list_walk_limit (files under the current directory `list` can size),
        run_stdout or host_python (False: the host has no `python`)."""
        self._data.update(outputs)
        self._save()

    def env(
        self, name: str, *, locked: tuple[str, ...] = (), installed: bool = True
    ) -> Path:
        """An environment whose lockfile has ``locked`` packages; returns its prefix."""
        prefix = self.root / "envs" / name
        self._data["envs"][name] = {"prefix": str(prefix), "locked": list(locked)}
        self._save()
        python_tool(prefix / "bin", "python", _ENV_PYTHON.format(prefix=str(prefix)))
        if installed:
            self.install(name)
        return prefix

    def install(self, name: str) -> None:
        marker = self.root / "envs" / name / "conda-meta" / "pixi"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("{}", encoding="utf-8")

    def uninstall(self, name: str) -> None:
        (self.root / "envs" / name / "conda-meta" / "pixi").unlink()

    def installed(self, name: str) -> bool:
        return (self.root / "envs" / name / "conda-meta" / "pixi").is_file()


class ObservedCancelToken(CancelToken):
    """Signal when a caller checks its token without changing cancellation."""

    def __init__(self) -> None:
        super().__init__()
        self.checking = threading.Event()

    def raise_if_cancelled(self) -> None:
        self.checking.set()
        super().raise_if_cancelled()


def gate_pixi_query(
    monkeypatch: pytest.MonkeyPatch,
    owner: CancelToken,
    subcommand: str,
    *,
    output_ready: bool,
) -> tuple[threading.Event, threading.Event]:
    """Pause one caller before launching Pixi or after capturing its output."""
    reached, release = threading.Event(), threading.Event()

    def gate() -> None:
        reached.set()
        assert release.wait(timeout=45), "Pixi query was not released"

    def gated_query(
        command: Sequence[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        should_gate = (
            command[1] == subcommand and execution_context.current().cancel is owner
        )
        if should_gate and not output_ready:
            gate()
        result = run_captured(command, **kwargs)
        if should_gate and output_ready:
            # The subprocess already passed its last cancellation checkpoint.
            gate()
        return result

    monkeypatch.setattr(pixi_tools, "run_captured", gated_query)
    return reached, release


def _make_fake_pixi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakePixi:
    root = source_checkout_root()
    pixi = FakePixi(tmp_path / "pixi", root / "pixi.toml" if root else None)
    monkeypatch.setenv("PIXI_EXE", str(pixi.exe))
    monkeypatch.setenv("PATH", str(pixi.host_bin))
    monkeypatch.delenv("PIXI_ENVIRONMENT_NAME", raising=False)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "host-python"))
    return pixi


@pytest.fixture
def fake_pixi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakePixi:
    """Run outside any Pixi environment, with only host programs on PATH."""
    return _make_fake_pixi(tmp_path, monkeypatch)


def _in_process_pixi_probe(
    state_file: Path, command: Sequence[str], cwd: Path
) -> subprocess.CompletedProcess[str] | None:
    """Handle read-only ``pixi run --no-install`` environment probes in-process."""
    rest = list(command[2:])
    manifest: str | Path | None = None
    env = "default"
    flags: set[str] = set()
    argv: list[str] = []
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--manifest-path":
            manifest, i = rest[i + 1], i + 2
        elif arg.startswith("--manifest-path="):
            manifest, i = arg.split("=", 1)[1], i + 1
        elif arg in ("-e", "--environment"):
            env, i = rest[i + 1], i + 2
        elif arg.startswith("--"):
            flags.add(arg)
            i += 1
        else:
            argv = rest[i:]
            break
    if "--no-install" not in flags:
        return None
    state = json.loads(state_file.read_text(encoding="utf-8"))
    manifest = manifest or next(
        (p / "pixi.toml" for p in (cwd, *cwd.parents) if (p / "pixi.toml").is_file()),
        None,
    )
    if manifest is None or (
        state["manifest"] is not None
        and os.path.normcase(os.path.abspath(cwd / manifest))
        != os.path.normcase(os.path.abspath(cwd / state["manifest"]))
    ):
        return subprocess.CompletedProcess(
            command, 1, "", "Error: could not find a pixi workspace\n"
        )
    if env not in state["envs"]:
        return subprocess.CompletedProcess(
            command, 1, "", f"Error: unknown environment '{env}'\n"
        )
    if state["run_stdout"] is not None:
        return subprocess.CompletedProcess(command, 0, state["run_stdout"] + "\n", "")
    if (
        len(argv) >= 3
        and argv[:2] == ["python", "-c"]
        and "def _probe_environment(" in argv[2]
    ):
        prefix = state["envs"][env]["prefix"]
        marker = Path(prefix, "conda-meta", "pixi")
        bins = ["Library/bin", "Scripts", "bin", "."] if os.name == "nt" else ["bin"]
        bins = bins if marker.is_file() else []
        path = os.pathsep.join(
            [os.path.join(prefix, b) for b in bins] + [os.environ.get("PATH", "")]
        )
        exe = shutil.which("python", path=path)
        if exe is None and state["host_python"]:
            exe = sys.executable
        if exe is None:
            return subprocess.CompletedProcess(
                command, 1, "", "pixi: python: command not found\n"
            )
        found = (
            pixi_tools._probe_environment(prefix, argv[3:], os.name == "nt")
            if marker.is_file()
            else None
        )
        return subprocess.CompletedProcess(
            command, 0 if found else 1, f"{found or ''}\n", ""
        )
    return None


@pytest.fixture(name="fake_pixi")
def fast_fake_pixi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakePixi:
    """Skip process startup for metadata and read-only probes, leaving install and tool launches real."""
    pixi = _make_fake_pixi(tmp_path, monkeypatch)
    capture = pixi_tools.run_captured
    read_sizes = pixi_lock.read_locked_environment_sizes
    checkout = source_checkout_root()

    pixi_exe = os.path.normcase(os.path.abspath(pixi.exe))

    def query(
        command: Sequence[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if (
            len(command) >= 2
            and os.path.normcase(os.path.abspath(command[0])) == pixi_exe
        ):
            cwd = Path(kwargs["cwd"]) if kwargs.get("cwd") else Path.cwd()
            if command[1] in {"info", "list"}:
                kwargs["checkpoint"]()
                result = run_pixi(pixi._state, command[1:], cwd)
                kwargs["checkpoint"]()
                return subprocess.CompletedProcess(
                    command, result.returncode, result.stdout, result.stderr
                )
            if command[1] == "run":
                kwargs["checkpoint"]()
                probed = _in_process_pixi_probe(pixi._state, command, cwd)
                if probed is not None:
                    kwargs["checkpoint"]()
                    return probed
        return capture(command, **kwargs)

    def load_sizes(path: Path) -> dict[tuple[str, str], int]:
        # Only the shipped lock is immutable. Temporary lockfiles still go
        # through the real parser on every cache miss.
        if checkout is not None and path == checkout / "pixi.lock":
            return _read_checkout_sizes(path)
        return read_sizes(path)

    monkeypatch.setattr(pixi_tools, "run_captured", query)
    monkeypatch.setattr(pixi_lock, "read_locked_environment_sizes", load_sizes)
    return pixi
