"""Persistent certification guests and the macOS VM lock they share with the lab."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import ci_certify_vm
from scripts.safe_kill import safe_killpg
from tests.fake_tool_launchers import python_tool

CI_POLICY = True

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "scripts" / "ci_certify_vm.py"
LAB = ROOT / "scripts" / "installlab" / "lab.py"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="VM hosts are POSIX")

HOST = '[[certification.hosts]]\nalias = "guest"\nplatform = "{platform}"\nmem = "8G"\n'
TART = (
    HOST.format(platform="macos-arm64")
    + '[[certification.vms]]\nalias = "guest"\ndriver = "tart"\nvm = "cert"\n'
    'cores = 4\nmem = "16G"\n'
)
COMMAND = (
    HOST.format(platform="windows-x64")
    + '[[certification.vms]]\nalias = "guest"\ndriver = "command"\n'
    'start = ["boot-guest", "--foreground"]\nlock = "vm-lock"\n'
    'cores = 4\nmem = "16G"\n'
)

# Every fake appends its call to one log, so tests can check the order.
PRELUDE = """\
import json, os, pathlib, sys, time
state = pathlib.Path({state!r})
def note(*words):
    with open(state / "calls", "a") as calls:
        calls.write(" ".join(words) + "\\n")
def boot():
    (state / "booted").touch()
    while not (state / "stopped").exists():
        time.sleep(0.02)
def await_boot():
    # A busy machine can start this process before the one that boots the guest.
    while not (state / "booted").exists():
        time.sleep(0.02)
"""
COORDINATOR = """
args = sys.argv[1:]
if args[0] == "run":
    split = args.index("--")
    note("lease", *args[1:split])
    if (state / "lease-only").exists():
        sys.exit(0)
    lock = args[args.index("--lock") + 1]
    os.environ.update(AGENT_COORD_LOCK_GEN=f"other:3,{lock}:7",
                      COMPUTE_LEASE_CORES="4", COMPUTE_LEASE_MEM="16384")
    os.execvp(args[split + 1], args[split + 1:])
note("coordinator", *args)
sys.exit((state / "busy").exists())
"""
FAKE_TART = """
args = sys.argv[1:]
if args[0] == "list":
    print((state / "vms.json").read_text())
elif args[0] == "get":
    print(json.dumps({"Memory": int((state / "memory").read_text())}))
else:
    note("tart", *args)
    if args[0] == "run":
        boot()
    else:
        (state / "stopped").touch()
"""
SSH = """
command = sys.argv[-1]
if "shutdown" in command:
    note("shutdown", command)
    if (state / "refuse").exists():
        sys.exit("sudo: a password is required")
    (state / "stopped").touch()
    sys.exit(255)
await_boot()
note("ready")
"""


@dataclass
class Fakes:
    state: Path
    environment: dict[str, str]
    config: Path

    def calls(self) -> list[str]:
        log = self.state / "calls"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def command(self, *arguments: str) -> list[str]:
        action, *rest = arguments
        config = ["--remote-config", str(self.config)]
        return [sys.executable, str(LAUNCHER), action, "guest", *config, *rest]

    def run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return self.spawn(self.command(*arguments))

    def spawn(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            cwd=self.state,
            env=self.environment,
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )

    def set_vms(self, *running: str) -> None:
        vms = [
            {
                "Name": name,
                "State": "running" if name in running else "stopped",
                "Running": name in running,
            }
            for name in {"cert", *running}
        ]
        (self.state / "vms.json").write_text(json.dumps(vms), encoding="utf-8")


@pytest.fixture
def fakes(tmp_path: Path) -> Fakes:
    state, bindir = tmp_path / "state", tmp_path / "bin"
    state.mkdir()
    prelude = PRELUDE.format(state=str(state))
    python_tool(bindir, "agent-coord", prelude + COORDINATOR)
    python_tool(bindir, "tart", prelude + FAKE_TART)
    python_tool(bindir, "ssh", prelude + SSH)
    python_tool(bindir, "boot-guest", prelude + 'note("boot", *sys.argv[1:])\nboot()\n')
    python_tool(
        bindir,
        "use-guest",
        prelude + 'note("use")\nsys.exit(int(sys.argv[1]))\n',
    )
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("AGENT_COORD_", "COMPUTE_LEASE_"))
    }
    environment["PATH"] = os.pathsep.join((str(bindir), environment["PATH"]))
    config = state / "hosts.toml"
    config.write_text(TART, encoding="utf-8")
    (state / "memory").write_text("12288", encoding="utf-8")
    result = Fakes(state, environment, config)
    result.set_vms()
    return result


@posix_only
@pytest.mark.parametrize(
    ("config", "lock", "boot", "shutdown", "status"),
    [
        (
            TART,
            "wgsextract-macos-vms",
            "tart run cert --no-graphics",
            "shutdown sync; sudo -n shutdown -h now",
            0,
        ),
        (COMMAND, "vm-lock", "boot --foreground", "shutdown shutdown /s /t 0", 7),
    ],
    ids=["tart", "command"],
)
def test_2817_guest_is_leased_used_and_shut_down_from_inside(
    fakes: Fakes, config: str, lock: str, boot: str, shutdown: str, status: int
) -> None:
    fakes.config.write_text(config, encoding="utf-8")

    result = fakes.run("run", "--", "use-guest", str(status))

    assert result.returncode == status, result.stderr
    calls = fakes.calls()
    assert calls[0].startswith(f"lease --cores 4 --mem 16G --lock {lock} ")
    assert [call for call in calls[1:] if call != "ready"] == [boot, "use", shutdown]
    assert calls.index("use") > calls.index("ready")


@posix_only
def test_2817_termination_stops_the_command_then_the_guest(fakes: Fakes) -> None:
    script = fakes.state / "work.py"
    script.write_text(
        PRELUDE.format(state=str(fakes.state))
        + "import signal\n"
        + 'signal.signal(signal.SIGTERM, lambda *_: (note("cleanup"), sys.exit(1)))\n'
        + 'note("use")\ntime.sleep(60)\n',
        encoding="utf-8",
    )
    process = subprocess.Popen(
        fakes.command("run", "--", sys.executable, str(script)),
        cwd=fakes.state,
        env=fakes.environment,
        stdout=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while "use" not in fakes.calls() and time.monotonic() < deadline:
            time.sleep(0.05)
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=30) == 128 + signal.SIGTERM
    finally:
        (fakes.state / "stopped").touch()
        process.kill()
        process.wait()

    after_use = fakes.calls()[fakes.calls().index("use") + 1 :]
    assert after_use == ["cleanup", "shutdown sync; sudo -n shutdown -h now"]


@posix_only
@pytest.mark.parametrize("stubborn", [True, False], ids=["ignores", "cleans-up"])
def test_2817_stopping_a_group_covers_a_worker_that_outlives_its_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stubborn: bool
) -> None:
    ready, cleaned = tmp_path / "ready", tmp_path / "cleaned"
    worker = (
        "import pathlib, signal, sys, time\n"
        "def finish(*_):\n"
        f"    time.sleep(0.5)\n    pathlib.Path({str(cleaned)!r}).touch()\n"
        "    sys.exit()\n"
        f"signal.signal(signal.SIGTERM, {'signal.SIG_IGN' if stubborn else 'finish'})\n"
        f"pathlib.Path({str(ready)!r}).touch()\n"
        "time.sleep(60)\n"
    )
    wrapper = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {worker!r}])\n"
        "time.sleep(60)\n"
    )
    process = subprocess.Popen([sys.executable, "-c", wrapper], start_new_session=True)
    try:
        deadline = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists()

        if stubborn:
            # Skip the rest of the TERM grace period once the real leader exits.
            # The KILL phase still gets a full budget to reap the real worker.
            def monotonic() -> float:
                return time.monotonic() + (30 if process.returncode is not None else 0)

            monkeypatch.setattr(
                ci_certify_vm,
                "time",
                SimpleNamespace(monotonic=monotonic, sleep=time.sleep),
            )
        ci_certify_vm.Session.end_group(process, 30)

        assert process.returncode == -signal.SIGTERM
        with pytest.raises(ProcessLookupError):
            safe_killpg(process.pid, 0)
        assert cleaned.exists() is not stubborn
    finally:
        with suppress(ProcessLookupError, PermissionError):
            safe_killpg(process.pid, signal.SIGKILL)
        process.wait()


@posix_only
def test_2817_forced_stop_is_never_reported_as_success(fakes: Fakes) -> None:
    (fakes.state / "refuse").touch()

    result = fakes.run("run", "--", "use-guest", "0")

    assert result.returncode == ci_certify_vm.UNCLEAN_STOP
    assert "a password is required" in result.stdout
    assert "latest writes may be lost" in result.stdout
    assert fakes.calls()[-1] == "tart stop cert"


@posix_only
def test_2817_slow_shutdown_is_not_forced_when_a_repeat_request_is_rejected(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes.config.write_text(COMMAND, encoding="utf-8")
    python_tool(
        fakes.state.parent / "bin",
        "ssh",
        PRELUDE.format(state=str(fakes.state))
        + """
if "shutdown" in sys.argv[-1]:
    note("shutdown")
    requests = (state / "calls").read_text().count("shutdown")
    if requests == 3:
        (state / "stopped").touch()
    sys.exit(0 if requests == 1 else 91)
await_boot()
""",
    )
    monkeypatch.setenv("PATH", fakes.environment["PATH"])
    monkeypatch.setattr(ci_certify_vm, "SHUTDOWN_RETRY", 0.5)
    guest = ci_certify_vm.load_guest("guest", fakes.config)

    status = ci_certify_vm.Session(guest, fakes.state / "vm.log").run(
        ["use-guest", "0"]
    )

    assert status == 0
    assert fakes.calls().count("shutdown") == 3


@posix_only
def test_2817_guest_that_rejects_the_login_is_not_used(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    python_tool(
        fakes.state.parent / "bin",
        "ssh",
        PRELUDE.format(state=str(fakes.state))
        + """
while not (state / "calls").exists():
    time.sleep(0.02)
sys.exit("Permission denied")
""",
    )
    monkeypatch.setenv("PATH", fakes.environment["PATH"])
    monkeypatch.setattr(ci_certify_vm, "SSH_RETRY", 0)
    guest = ci_certify_vm.load_guest("guest", fakes.config)

    status = ci_certify_vm.Session(guest, fakes.state / "vm.log").run(
        ["use-guest", "0"]
    )

    assert status == 1
    assert fakes.calls() == ["tart run cert --no-graphics", "tart stop cert"]


@posix_only
def test_2817_launcher_that_does_not_stay_in_the_foreground_is_refused(
    fakes: Fakes,
) -> None:
    fakes.config.write_text(COMMAND, encoding="utf-8")
    (fakes.state / "stopped").touch()
    (fakes.state.parent / "bin" / "ssh").write_text("#!/bin/sh\nexit 255\n")

    result = fakes.run("run", "--", "use-guest", "0")

    assert result.returncode == 1
    assert "must run in the foreground" in result.stdout
    assert "use" not in fakes.calls()


@posix_only
@pytest.mark.parametrize(
    ("memory", "running", "busy", "status", "message"),
    [
        (12288, (), False, 0, "ready"),
        (12288, ("one",), True, ci_certify_vm.BUSY, "host is busy"),
        (8192, (), False, 1, "can't admit the 8G certification lease"),
        (16384, (), False, 1, "16G host lease must be larger"),
        (12288, ("one", "two"), False, 1, "2 Tart VMs are already running"),
        (12288, ("cert",), False, 1, "cert is running, not stopped"),
    ],
    ids=["ready", "busy", "small-guest", "small-lease", "limit", "running"],
)
def test_2817_check_explains_a_host_that_cannot_certify_without_starting_it(
    fakes: Fakes,
    memory: int,
    running: tuple[str, ...],
    busy: bool,
    status: int,
    message: str,
) -> None:
    (fakes.state / "memory").write_text(str(memory), encoding="utf-8")
    fakes.set_vms(*running)
    if busy:
        (fakes.state / "busy").touch()

    result = fakes.run("check")

    assert (result.returncode, message in result.stdout) == (status, True), result
    assert not [call for call in fakes.calls() if call.startswith("tart")]


def test_2817_dry_run_prints_every_step_without_calling_a_tool(
    fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = ["run", "guest", "--remote-config", str(fakes.config), "--dry-run"]

    assert ci_certify_vm.main([*arguments, "--", "just", "certify"]) == 0

    steps = dict(
        line.split(maxsplit=1) for line in capsys.readouterr().out.splitlines()
    )
    assert list(steps) == ["lease", "start", "ready", "use", "stop"]
    assert (steps["start"], steps["use"]) == (
        "tart run cert --no-graphics",
        "just certify",
    )
    assert fakes.calls() == []


@pytest.mark.parametrize(
    ("config", "message"),
    [
        (HOST.format(platform="macos-arm64"), "found 0"),
        (TART.replace('"cert"', '"wgse-lab-macos-base"'), "belongs to Install Lab"),
        (TART.replace("macos-arm64", "linux-arm64"), "runs macos-arm64 guests"),
        (TART + 'lock = "other"\n', "needs exactly"),
        (COMMAND.replace('"vm-lock"', '"guest"'), "other than the SSH alias"),
        (COMMAND.replace("cores = 4", "cores = true"), "positive whole number"),
    ],
    ids=["unregistered", "lab-image", "platform", "tart-lock", "alias-lock", "cores"],
)
def test_2817_unsafe_guest_configuration_is_refused(
    tmp_path: Path, config: str, message: str
) -> None:
    path = tmp_path / "hosts.toml"
    path.write_text(config, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        ci_certify_vm.load_guest("guest", path)


@posix_only
@pytest.mark.parametrize("leased", [False, True], ids=["alone", "inside-a-lease"])
def test_2817_macos_install_lab_takes_the_shared_vm_lock(
    fakes: Fakes, leased: bool
) -> None:
    (fakes.state / "lease-only").touch()
    (fakes.state / "busy").touch()
    if leased:
        fakes.environment["COMPUTE_LEASE_CORES"] = "4"

    result = fakes.spawn([sys.executable, str(LAB), "selftest", "macos"])

    if leased:
        assert result.returncode == 1
        assert "wgsextract-macos-vms lock is busy" in result.stderr
        assert fakes.calls() == [
            "coordinator phase --exclusive-lock wgsextract-macos-vms"
        ]
    else:
        assert result.returncode == 0, result.stderr
        [lease] = fakes.calls()
        assert "--lock wgsextract-macos-vms" in lease


def test_nonzero_exit_during_shutdown_is_unclean(tmp_path, monkeypatch):
    guest = SimpleNamespace(
        host=SimpleNamespace(alias="guest"), shutdown_command="stop", driver="command"
    )
    session = ci_certify_vm.Session(guest, tmp_path / "log")
    vm = SimpleNamespace(returncode=None)
    vm.poll = lambda: vm.returncode
    vm.wait = lambda **kwargs: setattr(vm, "returncode", 1)
    monkeypatch.setattr(session, "ssh", lambda _: SimpleNamespace(returncode=0))
    assert session.shut_down(vm) is False


@pytest.mark.parametrize(
    "failure", [OSError("missing"), subprocess.TimeoutExpired("tart", 1)]
)
def test_emergency_tart_failure_still_ends_group(tmp_path, monkeypatch, failure):
    guest = SimpleNamespace(
        host=SimpleNamespace(alias="guest"), driver="tart", vm="guest"
    )
    session = ci_certify_vm.Session(guest, tmp_path / "log")
    session.refused = True
    vm = SimpleNamespace(poll=lambda: None)
    ended = []

    def stop(*args, **kwargs):
        assert kwargs.get("timeout", 0) > 0
        raise failure

    monkeypatch.setattr(ci_certify_vm.subprocess, "run", stop)
    monkeypatch.setattr(session, "end_group", lambda *args: ended.append(args))
    assert session.shut_down(vm) is False
    assert ended == [(vm, ci_certify_vm.FORCE_TIMEOUT)]
