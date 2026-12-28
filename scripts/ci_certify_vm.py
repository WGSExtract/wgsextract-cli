"""Start, use and cleanly stop a persistent certification VM on its host.

Guests are registered in the same private file as the certification hosts; see
"Persistent Windows and macOS guests" in docs/ci_routing.md.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_certifications import RELEASE_MACOS  # noqa: E402
from scripts.ci_certify_hosts import RemoteHost, hosts_for  # noqa: E402
from scripts.ci_certify_ssh import ssh_command, ssh_environment  # noqa: E402
from scripts.installlab import macos_vms  # noqa: E402
from scripts.safe_kill import safe_killpg  # noqa: E402

BOOT_TIMEOUT = 600
COMMAND_STOP_TIMEOUT = 180
SHUTDOWN_TIMEOUT = 600
SHUTDOWN_RETRY = 30
FORCE_TIMEOUT = 60
SSH_RETRY = 2
POLL = 0.5
GROUP_POLL = 0.05
UNCLEAN_STOP = 3
BUSY = 75
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
_MEMORY = re.compile(r"([1-9]\d{0,3})([GM])")
_SSH_REFUSALS = ("Permission denied", "Host key verification failed")


@dataclass(frozen=True)
class Guest:
    host: RemoteHost
    driver: str
    cores: int
    mem: str
    lock: str
    vm: str = ""
    start: tuple[str, ...] = ()

    @property
    def boot_command(self) -> list[str]:
        if self.driver == "tart":
            return ["tart", "run", self.vm, "--no-graphics"]
        return list(self.start)

    @property
    def shutdown_command(self) -> str:
        if self.host.windows:
            return "shutdown /s /t 0"
        if self.host.platform == RELEASE_MACOS:
            return "sync; sudo -n shutdown -h now"
        return "sync; sudo -n systemctl poweroff"

    def ssh(self, command: str) -> list[str]:
        return [*ssh_command(self.host)[:-1], command]


def mebibytes(size: str) -> int:
    match = _MEMORY.fullmatch(size)
    if not match:
        raise ValueError(f"Expected a memory size such as 20G, not {size!r}")
    return int(match[1]) * (1024 if match[2] == "G" else 1)


def load_guest(alias: str, config: Path) -> Guest:
    """Read one ``[[certification.vms]]`` entry and its registered SSH host."""
    hosts = [host for host in hosts_for(alias, config) if host.alias == alias]
    if not hosts:
        raise ValueError(f"Name one registered SSH alias, not the platform {alias!r}")
    with config.open("rb") as stream:
        entries = tomllib.load(stream)["certification"].get("vms", [])
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise ValueError(f"{config}: expected [[certification.vms]] entries")
    matches = [entry for entry in entries if entry.get("alias") == alias]
    if len(matches) != 1:
        raise ValueError(
            f"{config}: expected one [[certification.vms]] entry for {alias!r}, "
            f"found {len(matches)}"
        )
    return parse_guest(matches[0], hosts[0], config)


def parse_guest(entry: dict[str, Any], host: RemoteHost, config: Path) -> Guest:
    where = f"{config}: certification VM {host.alias!r}"
    driver = entry.get("driver")
    specific = {"tart": {"vm"}, "command": {"start", "lock"}}.get(str(driver))
    if specific is None:
        raise ValueError(f'{where}: driver must be "tart" or "command"')
    expected = {"alias", "driver", "cores", "mem"} | specific
    if set(entry) != expected:
        raise ValueError(
            f"{where}: a {driver} guest needs exactly {', '.join(sorted(expected))}"
        )
    cores, mem = entry["cores"], entry["mem"]
    if type(cores) is not int or cores < 1:
        raise ValueError(f"{where}: cores must be a positive whole number")
    if not isinstance(mem, str) or not _MEMORY.fullmatch(mem):
        raise ValueError(f"{where}: mem must be a size such as 20G")
    if driver == "tart":
        vm = entry["vm"]
        if host.platform != RELEASE_MACOS:
            raise ValueError(f"{where}: the tart driver runs {RELEASE_MACOS} guests")
        if not isinstance(vm, str) or not _NAME.fullmatch(vm):
            raise ValueError(f"{where}: vm must be a local Tart VM name")
        if vm.startswith("wgse-lab-"):
            raise ValueError(f"{where}: {vm} belongs to Install Lab, which replaces it")
        return Guest(host, driver, cores, mem, macos_vms.LOCK, vm=vm)
    start, lock = entry["start"], entry["lock"]
    if (
        not isinstance(start, list)
        or not start
        or not all(isinstance(part, str) and part for part in start)
    ):
        raise ValueError(f"{where}: start must be a list of command arguments")
    if not isinstance(lock, str) or not _NAME.fullmatch(lock) or lock == host.alias:
        # The controller locks the alias itself while it certifies.
        raise ValueError(f"{where}: lock must be a name other than the SSH alias")
    return Guest(host, "command", cores, mem, lock, start=tuple(start))


def startup_problems(guest: Guest) -> list[str]:
    """Reasons the guest cannot be started here, found without changing anything."""
    if sys.platform == "win32":
        return ["Run this on the Linux or macOS machine that hosts the VM"]
    problems = [
        f"{tool} is not on PATH"
        for tool in ("agent-coord", "ssh")
        if not shutil.which(tool)
    ]
    leased = os.environ.get("COMPUTE_LEASE_MEM", "")
    if leased.isdecimal() and int(leased) < mebibytes(guest.mem):
        problems.append(
            f"The enclosing lease has {leased}M; {guest.host.alias} needs {guest.mem}"
        )
    if guest.driver == "command":
        if not shutil.which(guest.start[0]):
            problems.append(f"{guest.start[0]} is not an executable command")
        return problems
    if not shutil.which("tart"):
        return [*problems, "tart is not on PATH"]
    vms = macos_vms.tart_vms()
    found = next((vm for vm in vms if vm.get("Name") == guest.vm), None)
    if found is None:
        return [*problems, f"There is no local Tart VM named {guest.vm}"]
    if found.get("State") != "stopped":
        problems.append(f"{guest.vm} is {found.get('State')}, not stopped")
    elif limit := macos_vms.vm_limit_problem(vms):
        problems.append(limit)
    assigned = tart_memory(guest)
    if assigned >= mebibytes(guest.mem):
        problems.append(
            f"{guest.vm} has {assigned}M of RAM; its {guest.mem} host lease must be larger"
        )
    return problems


def tart_memory(guest: Guest) -> int:
    details = subprocess.run(
        ["tart", "get", guest.vm, "--format", "json"],
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    return int(json.loads(details.stdout)["Memory"])


def certification_problem(guest: Guest) -> str | None:
    """Why a startable guest could still never admit a certification run."""
    if guest.driver != "tart":
        return None
    assigned, lease = tart_memory(guest), guest.host.lease_memory
    if assigned > mebibytes(lease):
        return None
    return (
        f"{guest.vm} has {assigned}M of RAM and can't admit the {lease} certification "
        "lease as well as macOS and its coordinator's reserve. Assign more RAM, or set "
        "a smaller mem on its [[certification.hosts]] entry"
    )


def say(message: str) -> None:
    print(f"[vm {time.strftime('%H:%M:%S')}] {message}", flush=True)


class Session:
    """One guest boot. Stop requests are flags, so a signal can't skip shutdown."""

    def __init__(self, guest: Guest, log: Path) -> None:
        self.guest = guest
        self.log = log
        self.stop_signal = 0
        self.refused = False

    def request_stop(self, signum: int, frame: object) -> None:
        self.stop_signal = self.stop_signal or signum

    def ssh(self, command: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                self.guest.ssh(command),
                env=ssh_environment(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess([], 255, "", "SSH timed out")

    def run(self, command: Sequence[str]) -> int:
        if sys.platform == "win32":
            raise OSError("Certification VM hosts run Linux or macOS")
        signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        previous = {number: signal.getsignal(number) for number in signals}
        for number in signals:
            signal.signal(number, self.request_stop)
        try:
            self.log.parent.mkdir(parents=True, exist_ok=True)
            say(f"Starting {self.guest.host.alias} (log {self.log})")
            with self.log.open("w", encoding="utf-8") as output:
                # Its own session: Ctrl-C must reach the guest as a shutdown.
                vm = subprocess.Popen(
                    self.guest.boot_command,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            code = 1
            try:
                if self.wait_ready(vm):
                    code = self.use(vm, command)
                elif self.stop_signal:
                    code = 128 + self.stop_signal
            finally:
                clean = self.shut_down(vm)
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
        return code if clean or code else UNCLEAN_STOP

    def wait_ready(self, vm: subprocess.Popen[bytes]) -> bool:
        deadline = time.monotonic() + BOOT_TIMEOUT
        refusals = 0
        reply = ""
        while time.monotonic() < deadline and not self.stop_signal:
            if vm.poll() is not None:
                say(
                    f"The guest command exited with {vm.returncode} before SSH was "
                    f"ready; it must run in the foreground until shutdown. See {self.log}"
                )
                return False
            probe = self.ssh("exit 0")
            if probe.returncode == 0:
                say(f"{self.guest.host.alias} is ready")
                return True
            reply = probe.stderr.strip()
            refusals += any(refusal in reply for refusal in _SSH_REFUSALS)
            if refusals >= 3:
                self.refused = True
                break
            time.sleep(SSH_RETRY)
        if not self.stop_signal:
            say(f"{self.guest.host.alias} did not accept SSH: {reply}")
        return False

    def use(self, vm: subprocess.Popen[bytes], command: Sequence[str]) -> int:
        if not command:
            say("Holding the guest until Ctrl-C or SIGTERM")
            while vm.poll() is None and not self.stop_signal:
                time.sleep(POLL)
            return 0
        say(f"Running {shlex.join(command)}")
        child = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, start_new_session=True
        )
        while child.poll() is None and vm.poll() is None and not self.stop_signal:
            time.sleep(POLL)
        if child.poll() is None:
            say("Stopping the command first")
            self.end_group(child, COMMAND_STOP_TIMEOUT)
            return 128 + self.stop_signal if self.stop_signal else 1
        return child.returncode if child.returncode >= 0 else 128 - child.returncode

    def shut_down(self, vm: subprocess.Popen[bytes]) -> bool:
        """Stop the guest from inside, and by force only if that fails."""
        if vm.poll() is not None:
            say(f"The guest stopped by itself (exit {vm.returncode}); see {self.log}")
            return vm.returncode == 0
        if not self.refused:
            say(f"Shutting down {self.guest.host.alias} from inside the guest")
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT
        accepted = False
        while not self.refused and vm.poll() is None and time.monotonic() < deadline:
            reply = self.ssh(self.guest.shutdown_command)
            # 255 is a dropped or refused connection: normal once shutdown starts.
            # Windows rejects a repeated request while it is still shutting down.
            accepted = accepted or reply.returncode == 0
            if reply.returncode not in (0, 255) and not accepted:
                say(f"The guest refused to shut down: {reply.stderr.strip()}")
                break
            try:
                vm.wait(timeout=SHUTDOWN_RETRY)
            except subprocess.TimeoutExpired:
                continue
        if vm.poll() is not None:
            say(f"{self.guest.host.alias} has stopped (exit {vm.returncode})")
            return vm.returncode == 0
        say("WARNING: stopping the guest by force; its latest writes may be lost")
        if self.guest.driver == "tart":
            try:
                subprocess.run(
                    ["tart", "stop", self.guest.vm], check=False, timeout=FORCE_TIMEOUT
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                say(f"Emergency Tart stop failed: {error}")
        self.end_group(vm, FORCE_TIMEOUT)
        return False

    @staticmethod
    def end_group(process: subprocess.Popen[bytes], timeout: float) -> None:
        """Stop every process in the group; its leader may exit before the rest."""
        if sys.platform == "win32":
            return
        for number in (signal.SIGTERM, signal.SIGKILL):
            deadline = time.monotonic() + timeout
            signalled = False
            while time.monotonic() < deadline:
                process.poll()  # An unreaped leader keeps its group alive.
                try:
                    safe_killpg(process.pid, 0 if signalled else number)
                except ProcessLookupError:
                    process.wait()
                    return
                except PermissionError:
                    pass  # macOS says this while the last members are exiting.
                signalled = True
                time.sleep(GROUP_POLL)
        say(f"WARNING: process group {process.pid} is still running")


def plan(guest: Guest, command: Sequence[str]) -> str:
    lease = macos_vms.lease_command(
        guest.lock, guest.cores, guest.mem, lease_label(guest)
    )
    steps = [
        ("lease", shlex.join([*lease[: lease.index("--") + 1], "(this command)"])),
        ("start", shlex.join(guest.boot_command)),
        ("ready", shlex.join(guest.ssh("exit 0"))),
        ("use", shlex.join(command) or "hold until Ctrl-C or SIGTERM"),
        ("stop", shlex.join(guest.ssh(guest.shutdown_command))),
    ]
    return "\n".join(f"{name:6} {step}" for name, step in steps)


def lease_label(guest: Guest) -> str:
    return f"certification VM {guest.host.alias}"


def cmd_check(guest: Guest) -> int:
    problems = startup_problems(guest)
    if not problems and (problem := certification_problem(guest)):
        problems.append(problem)
    for problem in problems:
        print(f"problem: {problem}")
    if problems:
        return 1
    admission = subprocess.run(
        [
            "agent-coord",
            "check",
            "--cores",
            str(guest.cores),
            "--mem",
            guest.mem,
            "--lock",
            guest.lock,
        ]
    )
    print("ready" if admission.returncode == 0 else "configured, but the host is busy")
    return 0 if admission.returncode == 0 else BUSY


def cmd_run(guest: Guest, command: Sequence[str]) -> int:
    if command and not shutil.which(command[0]):
        raise ValueError(f"{command[0]} is not on PATH")

    def refuse_problems() -> None:
        if problems := startup_problems(guest):
            raise ValueError("; ".join(problems))

    refuse_problems()
    macos_vms.enter_lease(guest.lock, guest.cores, guest.mem, lease_label(guest))
    refuse_problems()
    if problem := certification_problem(guest):
        say(f"WARNING: {problem}")
    return Session(guest, Path("out/certify/vm") / f"{guest.host.alias}.log").run(
        command
    )


def main(arguments: Sequence[str] | None = None) -> int:
    given = list(sys.argv[1:] if arguments is None else arguments)
    command: list[str] = []
    if "--" in given:
        split = given.index("--")
        given, command = given[:split], given[split + 1 :]
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("action", choices=["check", "run"])
    parser.add_argument("alias", help="registered SSH alias of the guest")
    parser.add_argument("--remote-config", type=Path, default=Path("config.toml"))
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what run would do, without contacting the VM or the coordinator",
    )
    parser.usage = "%(prog)s {check,run} ALIAS [options] [-- COMMAND ...]"
    args = parser.parse_args(given)
    if args.action == "check" and (command or args.dry_run):
        parser.error("check takes no command and never starts the VM")
    try:
        guest = load_guest(args.alias, args.remote_config)
        if args.dry_run:
            print(plan(guest, command))
            return 0
        return cmd_check(guest) if args.action == "check" else cmd_run(guest, command)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"{args.alias}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
