"""Test stand-ins for pixi."""

import json
import subprocess
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import python_tool
from wgsextract_cli.core import execution_context, pixi_tools
from wgsextract_cli.core.operation_signals import CancelToken
from wgsextract_cli.core.process_registry import run_captured
from wgsextract_cli.core.runtime import source_checkout_root

_FAKE_PIXI = """\
import json, os, shutil, subprocess, sys

state = json.load(open({state!r}))
sub, rest = sys.argv[1], sys.argv[2:]
manifest, env, flags, command = None, "default", set(), []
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
        command = rest[i:]
        break


def norm(path):
    return os.path.normcase(os.path.abspath(path))


def discover():
    here = os.getcwd()
    while True:
        if os.path.isfile(os.path.join(here, "pixi.toml")):
            return os.path.join(here, "pixi.toml")
        if os.path.dirname(here) == here:
            return None
        here = os.path.dirname(here)


manifest = manifest or discover()
if manifest is None or (
    state["manifest"] is not None and norm(manifest) != norm(state["manifest"])
):
    sys.exit("Error: could not find a pixi workspace")
if sub == "info":
    if state["info_stdout"] is not None:
        print(state["info_stdout"])
    else:
        envs = [{{"name": n, "prefix": e["prefix"]}} for n, e in state["envs"].items()]
        print(json.dumps({{"environments_info": envs}}))
    sys.exit(0)
if env not in state["envs"]:
    sys.exit(f"Error: unknown environment '{{env}}'")
prefix = state["envs"][env]["prefix"]
marker = os.path.join(prefix, "conda-meta", "pixi")
if sub in ("install", "list", "run") and "--no-install" not in flags:
    os.makedirs(os.path.dirname(marker), exist_ok=True)
    open(marker, "w").write("{{}}")
if sub == "clean":
    # pixi removes the environment; here its install marker is enough.
    if os.path.isfile(marker):
        os.remove(marker)
elif sub == "list":
    # pixi sizes the app's editable source as "./" from the current directory,
    # walking all of it; past the limit, stand in for that taking too long.
    limit = state["list_walk_limit"]
    if limit is not None and sum(len(f) for _, _, f in os.walk(".")) > limit:
        sys.exit("pixi list: still sizing ./")
    if state["list_stdout"] is not None:
        print(state["list_stdout"])
        sys.exit(state["list_returncode"])
    print(json.dumps([{{"name": p}} for p in state["envs"][env]["locked"]]))
elif sub == "run":
    if state["run_stdout"] is not None:
        print(state["run_stdout"])
        sys.exit(0)
    # Activated even when missing: --no-install then runs the command with
    # the host's programs, as pixi does.
    bins = ["Library/bin", "Scripts", "bin", "."] if os.name == "nt" else ["bin"]
    bins = bins if os.path.isfile(marker) else []
    path = os.pathsep.join(
        [os.path.join(prefix, b) for b in bins] + [os.environ.get("PATH", "")]
    )
    exe = shutil.which(command[0], path=path)
    if exe is None and command[0] == "python" and state["host_python"]:
        exe = sys.executable  # the host's Python
    if exe is None:
        sys.exit(f"pixi: {{command[0]}}: command not found")
    environ = dict(os.environ, PATH=path, CONDA_PREFIX=prefix, PIXI_ENVIRONMENT_NAME=env)
    code = subprocess.run([exe, *command[1:]], env=environ).returncode
    sys.exit(128 - code if code < 0 else code)  # a signal, as a shell reports it
"""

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
            _FAKE_PIXI.format(state=str(self._state)),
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


@pytest.fixture
def fake_pixi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakePixi:
    """Run outside any Pixi environment, with only host programs on PATH."""
    root = source_checkout_root()
    pixi = FakePixi(tmp_path / "pixi", root / "pixi.toml" if root else None)
    monkeypatch.setenv("PIXI_EXE", str(pixi.exe))
    monkeypatch.setenv("PATH", str(pixi.host_bin))
    monkeypatch.delenv("PIXI_ENVIRONMENT_NAME", raising=False)
    return pixi
