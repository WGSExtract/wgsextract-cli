"""Remote certification stays bound to the pushed head without remote credentials."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import zipfile
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

import psutil
import pytest

from scripts import ci_certify, ci_certify_remote_worker
from scripts.ci_certifications import MACOS_CERTIFIER_INPUTS
from scripts.ci_certify import HeadSelection, host_platform
from scripts.ci_certify_hosts import RemoteHost
from scripts.ci_certify_remote import BOOTSTRAP, REPOSITORY, certify_remote
from scripts.ci_certify_ssh import CANCEL, PROBE, RESULT, SUPERVISOR, program_line
from tests.ci_certify_helpers import build_tree, mark_environments_present
from tests.ci_supervisor_trace import (
    _snapshot,
    supervisor_diagnostics,
    traced_child,
    traced_supervisor,
)

CI_POLICY = True


class _FakePopen:
    """In-process ``subprocess.Popen`` stand-in for mock SSH/gh/agent-coord calls."""

    def __init__(
        self,
        args: list[str],
        *,
        stdout_text: str = "",
        returncode: int = 0,
        responder: Callable[[str], tuple[str, int]] | None = None,
        stdout: Any = None,
        stderr: Any = None,
        stdin: Any = None,
        text: bool = False,
        encoding: str | None = None,
        **kwargs: Any,
    ) -> None:
        del kwargs
        self.args = args
        self._text = bool(text or encoding)
        self._encoding = encoding or "utf-8"
        self._stdout_pipe = stdout == subprocess.PIPE
        self._stderr_pipe = stderr == subprocess.PIPE
        self._responder = responder
        self._stdout_text = stdout_text
        self._exit_code = returncode
        self.returncode: int | None = None
        self.stdin: io.StringIO | io.BytesIO | None = (
            (io.StringIO() if self._text else io.BytesIO())
            if stdin == subprocess.PIPE
            else None
        )
        self.stdout: io.StringIO | io.BytesIO | None = (
            self._make_stream(stdout_text) if self._stdout_pipe else None
        )
        self.stderr: io.StringIO | io.BytesIO | None = (
            self._make_stream("") if self._stderr_pipe else None
        )

    def _make_stream(self, content: str) -> io.StringIO | io.BytesIO:
        if self._text:
            return io.StringIO(content)
        return io.BytesIO(content.encode(self._encoding))

    def _resolve(self, input_data: str | bytes | None = None) -> tuple[str, int]:
        if self._responder is None:
            return self._stdout_text, self._exit_code
        if input_data is None and self.stdin is not None and not self.stdin.closed:
            raw = self.stdin.getvalue()
            text = raw if isinstance(raw, str) else raw.decode(self._encoding)
        elif isinstance(input_data, bytes):
            text = input_data.decode(self._encoding)
        else:
            text = input_data or ""
        return self._responder(text)

    def communicate(
        self,
        input: str | bytes | None = None,
        timeout: float | None = None,
    ) -> tuple[Any, Any]:
        del timeout
        out_text, code = self._resolve(input)
        self.returncode = code
        if self.stdin is not None:
            self.stdin.close()
        if self.stdout is not None:
            self.stdout.close()
        if self.stderr is not None:
            self.stderr.close()
        out_val: Any = None
        if self._stdout_pipe:
            out_val = out_text if self._text else out_text.encode(self._encoding)
        err_val: Any = None
        if self._stderr_pipe:
            err_val = "" if self._text else b""
        return out_val, err_val

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        if self.returncode is None:
            _, self.returncode = self._resolve()
        return self.returncode

    def terminate(self) -> None:
        if self.returncode is None:
            self.returncode = -signal.SIGTERM

    def kill(self) -> None:
        if self.returncode is None:
            self.returncode = -signal.SIGKILL

    def __enter__(self) -> _FakePopen:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.wait()
        if self.stdin is not None:
            self.stdin.close()
        if self.stdout is not None:
            self.stdout.close()
        if self.stderr is not None:
            self.stderr.close()


@pytest.fixture(scope="module")
def _remote_pr_template(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    base = tmp_path_factory.mktemp("remote-pr-template")
    subprocess.run(["git", "init", "-q", "--bare", "origin.git"], cwd=base, check=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "ci/evil;echo-owned", "repo"],
        cwd=base,
        check=True,
    )
    repo = base / "repo"
    (repo / "config.toml").write_text(
        '[[certification.hosts]]\nalias = "mac-fixture"\nplatform = "macos-arm64"\n',
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text("out/\nconfig.toml\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "Remote certification regression",
        ],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", "../origin.git"], cwd=repo, check=True
    )
    subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=repo, check=True)
    sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True, encoding="utf-8"
    ).strip()
    return base, sha


@pytest.fixture
def remote_pr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _remote_pr_template: tuple[Path, str],
) -> dict[str, Any]:
    template_dir, sha = _remote_pr_template
    shutil.copytree(template_dir / "origin.git", tmp_path / "origin.git")
    shutil.copytree(template_dir / "repo", tmp_path / "repo")
    monkeypatch.chdir(tmp_path / "repo")
    return {
        "number": 972,
        "state": "open",
        "base": {"sha": "b" * 40},
        "head": {
            "sha": sha,
            "ref": "ci/evil;echo-owned",
            "repo": {"full_name": REPOSITORY},
        },
    }


def transport(
    monkeypatch: pytest.MonkeyPatch,
    pr: dict[str, Any],
    *,
    state: str = "success",
    code: int = 0,
    binding: str | None = None,
    before_binding: str | None = None,
    layer: str = "macos-arm64",
    result_platform: str = "macos-arm64",
    unavailable: str = "",
    disconnect: bool = False,
    moved_pr: bool = False,
    lock_refused: bool = False,
    cleanup_refused: bool = False,
    terminated: bool = False,
    cancel_interrupted: bool = False,
    forwarded_environment: str = "",
    transport_does_not_start: bool = False,
    lock_interrupted: bool = False,
    remote_environment: dict[str, str] | None = None,
    result_extra: dict[str, Any] | None = None,
    comments: list[str] | None = None,
    changed_input: str = "",
    then_native: bool = False,
) -> tuple[list[dict[str, str]], list[str]]:
    popen = subprocess.Popen
    statuses: list[dict[str, str]] = []
    locks: list[str] = []

    def boundary(command: list[str], *args: Any, **kwargs: Any) -> Any:
        nonlocal layer
        output = ""
        exit_code = 0
        if command[0] == "ssh":
            if "-G" in command:
                return _FakePopen(
                    command, stdout_text=forwarded_environment, returncode=0, **kwargs
                )
            alias = command[-2]
            streaming = kwargs.get("errors") == "replace"
            if transport_does_not_start and streaming:
                raise OSError("SSH did not start")
            if terminated and streaming:
                os.kill(os.getpid(), signal.SIGTERM)
            if cancel_interrupted and "stderr" not in kwargs:
                raise KeyboardInterrupt
            if remote_environment is not None and streaming:
                return popen(
                    [
                        sys.executable,
                        "-u",
                        "-c",
                        "import sys; exec(sys.stdin.readline())",
                    ],
                    *args,
                    **{**kwargs, "env": {**kwargs["env"], **remote_environment}},
                )
            probe_platform = (
                result_platform
                if remote_environment is not None
                else "macos-arm64"
                if alias == "mac-fixture"
                else "windows-x64"
            )
            result: dict[str, Any] = {
                "sha_before": before_binding
                if before_binding is not None
                else pr["head"]["sha"],
                "sha_after": binding if binding is not None else pr["head"]["sha"],
                "base": pr["base"]["sha"],
                "platform": result_platform,
                "layer": layer,
                "state": state,
            }
            if layer == "macos-arm64" and result_extra is None:
                result.update(pytest_count=123, duration_s=45)
            if result_extra:
                result.update(result_extra)
            if streaming and then_native:
                layer = "macos-arm64"
            output = "live remote test output\n"
            if not disconnect:
                output += RESULT + json.dumps(result) + "\n"
            probe_line = program_line(PROBE).rstrip()
            cancel_line = program_line(CANCEL).rstrip()
            ready = alias != unavailable

            def ssh_responder(stdin_text: str) -> tuple[str, int]:
                first = stdin_text.splitlines()[0].rstrip() if stdin_text else ""
                if first == probe_line:
                    return (
                        f"WGSE_READY {probe_platform}\n" if ready else "offline\n",
                        int(not ready),
                    )
                if first == cancel_line:
                    return "stopped\n", int(cleanup_refused)
                return output, code

            return _FakePopen(
                command,
                stdout_text=output,
                returncode=code,
                responder=ssh_responder,
                **kwargs,
            )
        elif command[0] == "gh":
            if "/git/trees/" in command[2]:
                changed = changed_input if pr["head"]["sha"] in command[2] else ""
                output = json.dumps(build_tree(changed))
            elif "comment" in command:
                if comments is not None and "--body" in command:
                    comments.append(command[command.index("--body") + 1])
            else:
                fields = dict(part.split("=", 1) for part in command if "=" in part)
                if "state" in fields:
                    statuses.append(fields)
                else:
                    response = (
                        {**pr, "head": {**pr["head"], "sha": "c" * 40}}
                        if moved_pr
                        else pr
                    )
                    output = json.dumps(response)
        elif command[0] == "agent-coord":
            locks.append(command[1])
            exit_code = 1 if command[1] == "lock" and lock_refused else 0
            if command[1] == "lock" and lock_interrupted:
                signal.raise_signal(signal.SIGTERM)
        else:
            return popen(command, *args, **kwargs)
        return _FakePopen(command, stdout_text=output, returncode=exit_code, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", boundary)
    return statuses, locks


def certify(
    pr: dict[str, Any],
    *,
    remote: str = "mac-fixture",
    generic: bool = False,
    config: Path = Path("config.toml"),
    prepared_only: bool = False,
) -> None:
    certify_remote(
        REPOSITORY,
        pr,
        pr["head"]["sha"],
        argparse.Namespace(
            platform_only=not generic,
            generic_only=generic,
            remote=remote,
            remote_config=config,
            prepared_only=prepared_only,
            workers=1,
        ),
    )


def test_972_remote_success_streams_and_posts_local_log_digest(
    remote_pr: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    statuses, locks = transport(monkeypatch, remote_pr)
    certify(remote_pr)
    sha = remote_pr["head"]["sha"]
    log = Path("out/certify") / sha / "remote-mac-fixture/macos-arm64/run.log"
    digest = hashlib.sha256(log.read_bytes()).hexdigest()
    assert "live remote test output" in capsys.readouterr().out
    assert "live remote test output" in log.read_text(encoding="utf-8")
    assert [status["state"] for status in statuses] == ["pending", "success"]
    assert "mac-fixture" in statuses[-1]["description"]
    assert (
        statuses[-1]["target_url"]
        == f"https://github.com/{REPOSITORY}/compare/{remote_pr['base']['sha']}...{sha}"
    )
    assert digest in statuses[-1]["description"]
    assert locks == ["lock", "unlock"]


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"state": "failure", "code": 1}, "failure"),
        ({"state": "error", "code": 2}, "error"),
        ({"binding": "d" * 40}, "error"),
        ({"binding": ""}, "error"),
        ({"before_binding": "d" * 40}, "error"),
        ({"disconnect": True, "code": 255}, "error"),
        ({"moved_pr": True}, "error"),
        ({"state": "success", "code": 1}, "error"),
        ({"result_platform": "windows-x64"}, "error"),
        ({"result_extra": {"pytest_count": 0, "duration_s": 0}}, "error"),
        ({"result_extra": {}}, "error"),
        ({"lock_refused": True}, "error"),
        ({"cleanup_refused": True}, "error"),
        ({"cancel_interrupted": True}, "error"),
        pytest.param(
            {"terminated": True},
            "error",
            marks=pytest.mark.skipif(
                sys.platform == "win32",
                reason="Windows TerminateProcess cannot deliver a catchable SIGTERM",
            ),
        ),
    ],
)
def test_972_refusals_never_publish_test_failure(
    remote_pr: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    options: dict[str, Any],
    expected: str,
) -> None:
    statuses, locks = transport(monkeypatch, remote_pr, **options)
    with pytest.raises((ValueError, subprocess.SubprocessError)):
        certify(remote_pr)
    assert [status["state"] for status in statuses] == (
        [] if options.get("lock_refused") else ["pending", expected]
    )
    assert locks == (
        ["lock"]
        if any(
            options.get(flag)
            for flag in ("lock_refused", "cleanup_refused", "cancel_interrupted")
        )
        else ["lock", "unlock"]
    )


def test_972_shell_payload_in_sha_is_refused_without_execution(
    remote_pr: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statuses, locks = transport(monkeypatch, remote_pr)
    remote_pr["base"]["sha"] = "$(touch owned)"
    with pytest.raises(ValueError, match="full commit SHAs"):
        certify(remote_pr)
    assert statuses[-1]["state"] == "error"
    assert not Path("owned").exists()
    assert locks == ["lock", "unlock"]


def test_972_generic_only_posts_only_its_remote_layer(
    remote_pr: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statuses, locks = transport(monkeypatch, remote_pr, layer="generic")
    certify(remote_pr, generic=True)
    assert [status["state"] for status in statuses] == ["pending", "success"]
    assert {status["context"] for status in statuses} == {"local-ci/generic"}
    assert locks == ["lock", "unlock"]


@pytest.mark.skipif(
    sys.platform == "win32", reason="Uses POSIX remote executable fixtures"
)
@pytest.mark.parametrize(
    ("scenario", "refusal"),
    [
        ("missing-wheel", "missing or corrupt wheel archive"),
        ("missing-checkout", "checkout is not prepared"),
        ("busy", "test coordinator has no free slot"),
        ("prepared", None),
    ],
)
def test_1632_prepared_only_remote_bootstrap(
    remote_pr: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scenario: str,
    refusal: str | None,
) -> None:
    if shutil.disk_usage(tmp_path).free < 30 * 1024**3:
        pytest.skip("Remote bootstrap requires its 30 GiB disk reserve")
    head = remote_pr["head"]["sha"]
    remote_pr["base"]["sha"] = head
    home = tmp_path / "remote-home"
    root = home / "src/wgsextract-cli"
    root.parent.mkdir(parents=True)
    origin = tmp_path / "origin.git"
    git = shutil.which("git")
    assert git is not None
    subprocess.run([git, "clone", "-q", str(origin), str(root)], check=True)
    checkout = root / "scratch" / f"certify-{head}"
    if scenario != "missing-checkout":
        subprocess.run(
            [
                git,
                "-C",
                str(root),
                "worktree",
                "add",
                "-q",
                "--detach",
                str(checkout),
                head,
            ],
            check=True,
        )
    bin_dir = home / ".pixi/bin"
    bin_dir.mkdir(parents=True)
    audit = home / "tool-events"
    worker = Path(__file__).resolve().parents[1] / "scripts/ci_certify_remote_worker.py"
    package = {"name": "retained", "kind": "pypi", "version": "1", "sha256": "a" * 64}
    metadata = "Name: retained\nVersion: 1\n"
    if scenario == "prepared":
        wheels = checkout / "out/certify/inputs/wheels"
        wheels.mkdir(parents=True)
        wheel = wheels / "retained.whl"
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("retained-1.dist-info/METADATA", metadata)
        package["sha256"] = hashlib.sha256(wheel.read_bytes()).hexdigest()
        wheel.rename(wheels / f"{package['sha256']}.whl")
    environments = (
        ("default", "dev") if scenario in {"missing-wheel", "prepared"} else ()
    )
    for name in environments:
        prefix = checkout / ".pixi/envs" / name
        meta = prefix / "conda-meta"
        meta.mkdir(parents=True)
        (meta / "pixi").touch()
        dist = prefix / "lib/python3/site-packages/retained-1.dist-info"
        dist.mkdir(parents=True)
        (dist / "METADATA").write_text(metadata, encoding="utf-8")
        (dist / "RECORD").write_text(
            "retained-1.dist-info/RECORD,,\n", encoding="utf-8"
        )
    if checkout.exists():
        # Keep prepared environments and logs out of the clean-tree check.
        with (root / ".git/info/exclude").open("a", encoding="utf-8") as ignore:
            ignore.write("\n.pixi/\nscratch/\n")

    tools = {
        "git": f"""
if 'fetch' in args:
    note('fetch')
    args = [{str(origin)!r} if arg == 'https://github.com/WGSExtract/wgsextract-cli.git'
            else arg for arg in args]
os.execv({git!r}, [{git!r}, *args])
""",
        "agent-coord": f"""
if args[0] == 'check':
    note('capacity check')
    if {scenario == "busy"!r}:
        raise SystemExit('test coordinator has no free slot')
elif args[0] == 'run':
    note('worker admission')
    command = args[args.index('--') + 1:]
    os.execvp(command[0], command)
""",
        "pixi": f"""
if args[0] == 'list':
    print(json.dumps({[package]!r}))
elif 'scripts/ci_certify_remote_worker.py' in args:
    note('prepared worker' if '--prepared-only' in args else 'ordinary worker')
    worker_args = args[args.index('scripts/ci_certify_remote_worker.py') + 1:]
    os.execv(sys.executable, [sys.executable, {str(worker)!r}, *worker_args])
elif 'scripts/ci_certify_setup.py' in args or 'install' in args:
    note('provisioned')
    raise SystemExit('unexpected remote provisioning')
""",
    }
    for tool, body in tools.items():
        executable = bin_dir / tool
        executable.write_text(
            f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n"
            f"args = sys.argv[1:]\ndef note(event):\n"
            f"    with Path({str(audit)!r}).open('a') as log:\n"
            f"        log.write(event + '\\n')\n{body}",
            encoding="utf-8",
        )
        executable.chmod(0o700)

    platform = host_platform()
    config = tmp_path / "remote-hosts.toml"
    config.write_text(
        f'[[certification.hosts]]\nalias = "prepared-host"\nplatform = "{platform}"\n',
        encoding="utf-8",
    )
    statuses, locks = transport(
        monkeypatch,
        remote_pr,
        result_platform=platform,
        remote_environment={"HOME": str(home), "PATH": os.environ["PATH"]},
    )
    if refusal is None:
        certify(
            remote_pr,
            remote="prepared-host",
            config=config,
            generic=True,
            prepared_only=True,
        )
    else:
        with pytest.raises(
            ValueError, match="Remote (certification|transport/setup) refused"
        ):
            certify(
                remote_pr,
                remote="prepared-host",
                config=config,
                generic=True,
                prepared_only=True,
            )
    log = Path("out/certify") / head / "remote-prepared-host/generic/run.log"
    if refusal is not None:
        assert refusal in log.read_text(encoding="utf-8")
    assert [entry["state"] for entry in statuses] == [
        "pending",
        "success" if refusal is None else "error",
    ]
    assert locks == ["lock", "unlock"]
    events = audit.read_text(encoding="utf-8").splitlines() if audit.exists() else []
    assert "provisioned" not in events
    if scenario in {"missing-checkout", "busy"}:
        assert events == (["capacity check"] if scenario == "busy" else [])
        assert checkout.exists() == (scenario == "busy")
    else:
        assert "prepared worker" in events


def test_1495_selects_next_native_windows_host(
    remote_pr: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        '[[certification.hosts]]\nalias = "windows-offline"\nplatform = "windows-x64"\n'
        '[[certification.hosts]]\nalias = "windows-fixture"\nplatform = "windows-x64"\n',
        encoding="utf-8",
    )
    statuses, locks = transport(
        monkeypatch,
        remote_pr,
        unavailable="windows-offline",
        result_platform="windows-x64",
        layer="windows-x64",
    )
    certify(remote_pr, remote="windows-x64", config=config)
    assert [status["state"] for status in statuses] == ["pending", "success"]
    assert statuses[-1]["context"] == "local-ci/windows-x64"
    assert statuses[-1]["description"].startswith("windows-fixture ")
    assert locks == ["lock", "unlock"]


def test_1495_rejects_unregistered_ssh_options(
    remote_pr: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    statuses, locks = transport(monkeypatch, remote_pr)
    with pytest.raises(ValueError, match="No registered certification host"):
        certify(remote_pr, remote="-oProxyCommand=anything")
    assert not statuses and not locks


@pytest.mark.parametrize("has_config", [False, True])
def test_remote_macos_requires_a_registered_host(
    remote_pr: dict[str, Any], monkeypatch: pytest.MonkeyPatch, has_config: bool
) -> None:
    config = Path("unconfigured-hosts.toml")
    if has_config:
        config.write_text("[certification]\nhosts = []\n", encoding="utf-8")
    statuses, locks = transport(monkeypatch, remote_pr)
    with pytest.raises(ValueError, match="No registered certification host") as error:
        certify(remote_pr, remote="macos-arm64", config=config)
    assert str(config) in str(error.value)
    assert "[[certification.hosts]]" in str(error.value)
    assert not statuses and not locks


@pytest.mark.parametrize(
    "forwarding", ["setenv GITHUB_TOKEN=dummy-value\n", "sendenv unused PATH\n"]
)
def test_1495_refuses_ssh_environment_forwarding_without_publishing(
    remote_pr: dict[str, Any], monkeypatch: pytest.MonkeyPatch, forwarding: str
) -> None:
    statuses, locks = transport(
        monkeypatch, remote_pr, forwarded_environment=forwarding
    )
    with pytest.raises(ValueError, match="forwards environment data"):
        certify(remote_pr)
    assert not statuses and not locks


def test_1495_ssh_startup_failure_releases_unused_host(
    remote_pr: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    statuses, locks = transport(
        monkeypatch, remote_pr, transport_does_not_start=True, cleanup_refused=True
    )
    with pytest.raises(OSError, match="SSH did not start"):
        certify(remote_pr)
    assert statuses[-1]["state"] == "error"
    assert locks == ["lock", "unlock"]


def test_1495_invalid_registration_points_to_config_file(
    remote_pr: dict[str, Any], tmp_path: Path
) -> None:
    config = tmp_path / "host-registry.toml"
    config.write_text("[[certification.hosts]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="host-registry.toml"):
        certify(remote_pr, config=config)


def test_1495_interrupt_during_lock_grant_releases_unused_host(
    remote_pr: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    statuses, locks = transport(monkeypatch, remote_pr, lock_interrupted=True)
    with pytest.raises(ValueError, match="interrupted by signal"):
        certify(remote_pr)
    assert not statuses
    assert locks == ["lock", "unlock"]


@pytest.mark.parametrize(
    "config_key", ["url.{uri}.insteadOf", "http.https://github.com/.extraHeader"]
)
def test_1495_refuses_repository_local_public_https_overrides(
    tmp_path: Path, config_key: str
) -> None:
    if shutil.disk_usage(tmp_path).free < 30 * 1024**3:
        pytest.skip("Remote bootstrap requires its 30 GiB disk reserve")
    checkout = tmp_path / "src/wgsextract-cli"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "config",
            config_key.format(uri=tmp_path.as_uri()),
            "https://github.com/",
        ],
        check=True,
    )
    run = subprocess.run(
        [sys.executable, "-c", BOOTSTRAP],
        env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert run.returncode != 0
    assert "unmodified public HTTPS" in run.stderr


@pytest.mark.parametrize("stop", ["disconnect", "cancel"])
@pytest.mark.parametrize("separate_group", [False, True])
def test_972_disconnect_reaps_remote_test_children(
    tmp_path: Path, stop: str, separate_group: bool
) -> None:
    if shutil.disk_usage(tmp_path).free < 30 * 1024**3:
        pytest.skip("Remote supervisor integration needs its 30 GiB disk reserve")
    child_script = (
        "import os, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'], "
        f"start_new_session=os.name != 'nt' and {separate_group!r}); "
        "print(child.pid, flush=True); time.sleep(300)"
    )
    run_id = "a" * 32
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    supervisor = [sys.executable, "-u", "-c", traced_supervisor(SUPERVISOR)]

    def request(identifier: str, script: str) -> str:
        return json.dumps({"id": identifier, "script": traced_child(script)}) + "\n"

    with subprocess.Popen(
        supervisor,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(request(run_id, child_script))
        process.stdin.flush()
        test_child = psutil.Process(int(process.stdout.readline()))
        with subprocess.Popen(
            supervisor,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        ) as retry:
            try:
                with supervisor_diagnostics(retry, tmp_path):
                    refused, _ = retry.communicate(
                        request("b" * 32, "print('retry bootstrapped')"), timeout=15
                    )
            except subprocess.TimeoutExpired:
                retry.kill()
                raise
            assert retry.returncode == 2
            assert "Another remote certification" in refused
            assert "retry bootstrapped" not in refused
        if stop == "disconnect":
            process.stdin.close()
        else:
            control = tmp_path / "src/wgsextract-cli/out/certify/remote-control"
            (control / (run_id + ".cancel")).touch()
        with supervisor_diagnostics(process, tmp_path):
            assert process.wait(timeout=15) == 2
        output = process.stdout.read()
    assert ("disconnected" if stop == "disconnect" else "cancelled") in output
    control = tmp_path / "src/wgsextract-cli/out/certify/remote-control"
    assert (control / (run_id + ".done")).is_file()
    with subprocess.Popen(
        supervisor,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as retry_process:
        assert retry_process.stdin is not None and retry_process.stdout is not None
        retry_process.stdin.write(request("c" * 32, "print('retry bootstrapped')"))
        retry_process.stdin.flush()
        assert retry_process.stdout.readline().strip() == "retry bootstrapped"
        with supervisor_diagnostics(retry_process, tmp_path):
            assert retry_process.wait(timeout=15) == 0
    # Windows can give the dead child's PID to the next process, even to a tool
    # started to look it up (#3055), so compare the process and not just its PID.
    with suppress(psutil.NoSuchProcess):
        assert (
            not test_child.is_running() or test_child.status() == psutil.STATUS_ZOMBIE
        )


@pytest.mark.parametrize(
    ("layer", "workers"), [("generic", "1"), ("generic", "auto"), ("macos-arm64", "1")]
)
def test_remote_worker_reports_full_selection_despite_inherited_pytest_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    layer: str,
    workers: str,
) -> None:
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("platform.machine", lambda: "arm64")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k test_one")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    suite = tmp_path / "test_worker_timing.py"
    suite.write_text(
        "def test_one():\n    assert True\n\ndef test_two():\n    assert True\n",
        encoding="utf-8",
    )
    sha = "a" * 40
    base = "b" * 40
    platform = host_platform()
    monkeypatch.setattr(
        ci_certify_remote_worker,
        "verify_checkout",
        lambda expected_sha, expected_platform: expected_sha,
    )
    monkeypatch.setattr(
        ci_certify_remote_worker,
        "head_selection",
        lambda base_sha, head_sha, expected_platform: HeadSelection(
            repository=tmp_path,
            paths=[],
            removed_ci_tests=frozenset(),
            affected=[],
            optional_tests=(),
            cli=False,
            platform_targets=[],
        ),
    )
    monkeypatch.setattr(
        ci_certify_remote_worker,
        "validate_environments",
        lambda environments: None,
    )
    commands = [
        [
            sys.executable,
            "-m",
            "pytest",
            "--disable-plugin-autoload",
            "-p",
            "xdist",
            "-q",
            "-p",
            "no:cacheprovider",
            str(suite),
        ]
    ]
    monkeypatch.setattr(
        ci_certify_remote_worker, "generic_commands", lambda _: commands
    )
    monkeypatch.setattr(
        ci_certify_remote_worker, "platform_commands", lambda *args, **kwargs: commands
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["ci_certify_remote_worker.py", sha, base, layer, platform, workers],
    )

    code = ci_certify_remote_worker.main()
    lines = capsys.readouterr().out.splitlines()
    marker_lines = [line for line in lines if line.startswith(RESULT)]

    assert code == 0
    assert len(marker_lines) == 1
    payload = json.loads(marker_lines[0].removeprefix(RESULT))
    assert payload["state"] == "success"
    assert type(payload["pytest_count"]) is int
    assert payload["pytest_count"] == 2
    assert type(payload["duration_s"]) is int
    assert payload["duration_s"] >= 0


@pytest.mark.parametrize(
    ("alias", "platform", "pytest_count", "duration_s"),
    [
        ("mac-fixture", "macos-arm64", 123, 45),
        ("windows-fixture", "windows-x64", 0, 0),
        ("long-remote-certification-host-alias-001", "windows-x64", 999999, 123456),
    ],
)
def test_remote_layer_formats_pytest_count_and_duration(
    remote_pr: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    alias: str,
    platform: str,
    pytest_count: int,
    duration_s: int,
) -> None:
    config = tmp_path / "hosts.toml"
    config.write_text(
        f'[[certification.hosts]]\nalias = "{alias}"\nplatform = "{platform}"\n',
        encoding="utf-8",
    )
    comments: list[str] = []
    statuses, locks = transport(
        monkeypatch,
        remote_pr,
        layer=platform,
        result_platform=platform,
        result_extra={"pytest_count": pytest_count, "duration_s": duration_s},
        comments=comments,
    )
    certify(remote_pr, remote=alias, config=config)
    sha = remote_pr["head"]["sha"]
    log = Path("out/certify") / sha / f"remote-{alias}/{platform}/run.log"
    digest = hashlib.sha256(log.read_bytes()).hexdigest()
    expected = f"{alias[:25]} {pytest_count} pytest {duration_s}s sha256:{digest}"

    assert [status["state"] for status in statuses] == ["pending", "success"]
    assert statuses[-1]["description"] == expected
    assert len(statuses[-1]["description"]) <= 140
    assert len(comments) == 1
    assert f"{platform}: {expected} (log `{log}`)" in comments[0]
    assert locks == ["lock", "unlock"]


@pytest.mark.parametrize(
    "result_extra",
    [
        {},
        {"pytest_count": 10},
        {"duration_s": 5},
        {"pytest_count": True, "duration_s": 5},
        {"pytest_count": 10, "duration_s": False},
        {"pytest_count": -1, "duration_s": 5},
        {"pytest_count": 10, "duration_s": -2},
        {"pytest_count": "10", "duration_s": 5},
        {"pytest_count": 10, "duration_s": 1.5},
        {"pytest_count": None, "duration_s": 5},
        {"pytest_count": 10**50, "duration_s": 5},
    ],
)
def test_remote_layer_falls_back_when_timing_fields_absent_or_invalid(
    remote_pr: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    result_extra: dict[str, Any],
) -> None:
    comments: list[str] = []
    statuses, locks = transport(
        monkeypatch,
        remote_pr,
        layer="generic",
        result_extra=result_extra,
        comments=comments,
    )
    certify(remote_pr, generic=True)
    sha = remote_pr["head"]["sha"]
    log = Path("out/certify") / sha / "remote-mac-fixture/generic/run.log"
    digest = hashlib.sha256(log.read_bytes()).hexdigest()
    expected = f"mac-fixture sha256:{digest}"

    assert [status["state"] for status in statuses] == ["pending", "success"]
    assert statuses[-1]["description"] == expected
    assert len(statuses[-1]["description"]) <= 140
    assert len(comments) == 1
    assert f"generic: {expected} (log `{log}`)" in comments[0]
    assert locks == ["lock", "unlock"]


def test_2803_remote_host_lease_memory_defaults_and_override(tmp_path: Path) -> None:
    from scripts.ci_certify_hosts import hosts_for

    config = tmp_path / "hosts.toml"
    config.write_text(
        '[[certification.hosts]]\nalias = "mac-a"\nplatform = "macos-arm64"\n\n'
        '[[certification.hosts]]\nalias = "win-a"\nplatform = "windows-x64"\n\n'
        '[[certification.hosts]]\nalias = "lin-a"\nplatform = "linux-x64"\nmem = "12G"\n',
        encoding="utf-8",
    )
    assert hosts_for("mac-a", config)[0].lease_memory == "14G"
    assert hosts_for("win-a", config)[0].lease_memory == "8G"
    assert hosts_for("lin-a", config)[0].lease_memory == "12G"
    assert 'mem = request.get("mem", "8G")' in BOOTSTRAP
    assert '"--mem", mem' in BOOTSTRAP


@pytest.mark.parametrize("bad_mem", ["0G", "8GB", "-4G", "--flag", "14g", "99999G"])
def test_2803_remote_host_rejects_invalid_mem_lease(
    tmp_path: Path, bad_mem: str
) -> None:
    from scripts.ci_certify_hosts import hosts_for

    config = tmp_path / "hosts.toml"
    config.write_text(
        f'[[certification.hosts]]\nalias = "mac-a"\nplatform = "macos-arm64"\nmem = "{bad_mem}"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid certification host mem lease"):
        hosts_for("mac-a", config)


@pytest.mark.parametrize("prepared_only", [False, True])
def test_2820_remote_native_worker_refuses_go_gap_before_tests_or_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prepared_only: bool
) -> None:
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    monkeypatch.chdir(tmp_path)

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid", *args],
            text=True,
            encoding="utf-8",
        ).strip()

    git("init", "-q")
    (tmp_path / "tests").mkdir()
    suite = tmp_path / "tests/test_arm64_selected.py"
    suite.write_text("def test_selected(): assert True\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    suite.write_text("def test_selected(): assert 1 == 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "head")
    sha = git("rev-parse", "HEAD")
    real_run = subprocess.run

    def offline_cache_gap(
        args: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[Any]:
        if args[0] == "pixi":
            if "go" in args and "list" in args:
                raise subprocess.CalledProcessError(
                    1, args, stderr="module lookup disabled"
                )
            pytest.fail(
                "Remote worker started setup/tests before host preflight passed"
            )
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", offline_cache_gap)
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(
        shutil, "disk_usage", lambda path: type(usage)(100 * 1024**3, 0, 100 * 1024**3)
    )
    # This fixture must select native tests even when the real host is ARM64.
    assert ci_certify.head_selection(base, sha, "linux-arm64").platform_targets
    platform = host_platform()
    with pytest.raises(ValueError, match="Offline daemon Go module cache"):
        ci_certify_remote_worker.execute(
            sha, base, platform, platform, 1, prepared_only=prepared_only
        )


@pytest.mark.parametrize("entrypoint", ["local", "remote", "remote-prepared"])
def test_2820_optional_only_native_layer_refuses_go_gap_before_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid", *args],
            text=True,
            encoding="utf-8",
        ).strip()

    git("init", "-q", "-b", "optional-preflight")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_contamination.py").write_text(
        "def test_optional(): pass\n", encoding="utf-8"
    )
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    workflow = tmp_path / ".github/workflows/optional_tools.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: optional tests\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "optional workflow")
    sha = git("rev-parse", "HEAD")
    origin = tmp_path / ".git/upstream.git"
    git("clone", "-q", "--bare", ".", str(origin))
    git("remote", "add", "origin", str(origin))
    mark_environments_present(tmp_path, "default", "dev", "verifybamid2")
    selection = ci_certify.head_selection(base, sha, "linux-x64")
    assert selection.platform_targets == []
    assert selection.optional_tests == ("tests/test_contamination.py",)
    pr = {
        "number": 1,
        "state": "open",
        "base": {"sha": base},
        "head": {
            "sha": sha,
            "ref": "optional-preflight",
            "repo": {"full_name": REPOSITORY},
        },
    }
    real_run = subprocess.run

    def boundary(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if args[0] == "pixi":
            if "go" in args and "list" in args:
                raise subprocess.CalledProcessError(
                    1, args, stderr="module lookup disabled"
                )
            pytest.fail(
                "Optional tests or setup started before native preflight passed"
            )
        if args[:2] == ["gh", "repo"]:
            data = {"nameWithOwner": REPOSITORY, "isFork": False}
        elif args[:2] == ["gh", "pr"]:
            data = {"number": 1}
        elif args[:2] == ["gh", "api"]:
            if "statuses" in args[2]:
                return subprocess.CompletedProcess(args, 0)
            if args[2] == "user":
                data = {"login": "certifier"}
            elif args[2].endswith("/permission"):
                data = {"permission": "write"}
            else:
                data = pr
        else:
            return real_run(args, **kwargs)
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(data))

    monkeypatch.setattr(subprocess, "run", boundary)
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(
        shutil, "disk_usage", lambda path: type(usage)(100 * 1024**3, 0, 100 * 1024**3)
    )
    monkeypatch.setattr(sys, "argv", ["ci_certify.py", "--platform-only"])
    with pytest.raises(ValueError) as caught:
        if entrypoint == "local":
            ci_certify.main()
        else:
            ci_certify_remote_worker.execute(
                sha,
                base,
                "linux-x64",
                "linux-x64",
                1,
                prepared_only=entrypoint == "remote-prepared",
            )
    message = str(caught.value)
    assert "Offline daemon Go module cache" in message
    assert "reference" not in message


@pytest.mark.parametrize(
    ("modern", "workers", "lease_cores", "expected"),
    [
        (False, None, None, "4"),
        (True, None, None, "None"),
        (False, 2, None, "2"),
        (True, 2, None, "2"),
        (True, None, "6", "None"),
        (False, None, "6", "4"),
        (True, 2, "6", "2"),
        (True, None, "8", "6"),
    ],
)
def test_2977_bootstrap_negotiates_worker_count_with_checked_out_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    modern: bool,
    workers: int | None,
    lease_cores: str | None,
    expected: str,
) -> None:
    home = tmp_path / "home"
    checkout = home / "src/wgsextract-cli/scratch/certify-head"
    (checkout / "scripts").mkdir(parents=True)
    worker = checkout / "scripts/ci_certify_remote_worker.py"
    worker.write_text(
        ("AUTO_WORKERS_PROTOCOL = 1\n" if modern else "")
        + "import argparse\np=argparse.ArgumentParser()\n"
        + "for name in ('sha','base','layer','platform'): p.add_argument(name)\n"
        + (
            "p.add_argument('workers',type=lambda x: None if x=='auto' else int(x))\n"
            if modern
            else "p.add_argument('workers',type=int)\n"
        )
        + "print(p.parse_args().workers)\n",
        encoding="utf-8",
    )
    # What the resource coordinator exports with a 2 GiB lease.
    leased = {
        "PYTEST_XDIST_AUTO_NUM_WORKERS": "6",
        "COMPUTE_LEASE_CORES": lease_cores,
        "COMPUTE_LEASE_MEM": "2048",
    }
    for name, value in leased.items():
        monkeypatch.delenv(name, raising=False)
        if lease_cores and value:
            monkeypatch.setenv(name, value)
    run_worker_bootstrap(home, monkeypatch, "generic", workers)
    assert capsys.readouterr().out.strip().endswith(expected)


@pytest.mark.parametrize("layer", ["macos/mimalloc/build", "macos-arm64"])
def test_mac_worker_ignores_checkout_stdlib_shadows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    layer: str,
) -> None:
    home = tmp_path / "home"
    checkout = home / "src/wgsextract-cli/scratch/certify-head"
    (checkout / "scripts").mkdir(parents=True)
    for path in MACOS_CERTIFIER_INPUTS:
        if path.endswith(".py"):
            shutil.copyfile(path, checkout / path)
    for directory in (checkout, checkout / "scripts"):
        (directory / "argparse.py").write_text(
            "raise RuntimeError('checkout argparse loaded')\n", encoding="utf-8"
        )
    monkeypatch.setenv("PYTHONPATH", str(checkout))
    run_worker_bootstrap(home, monkeypatch, layer, 2, "--help")
    assert "usage:" in capsys.readouterr().out


def run_worker_bootstrap(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    layer: str,
    workers: int | None,
    *extra: str,
) -> None:
    from types import SimpleNamespace

    monkeypatch.chdir(home)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.setattr(
        shutil, "disk_usage", lambda _path: SimpleNamespace(free=40 * 1024**3)
    )
    monkeypatch.setattr(
        shutil, "which", lambda name: name if layer.startswith("macos") else None
    )
    monkeypatch.setattr(
        subprocess,
        "check_output",
        lambda args, **kw: (
            "https://github.com/WGSExtract/wgsextract-cli.git"
            if "ls-remote" in args
            else "head"
            if "rev-parse" in args
            else ""
        ),
    )
    real_run = subprocess.run

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "git":
            return subprocess.CompletedProcess(args, 1 if "--get-regexp" in args else 0)
        result = real_run(
            [sys.executable, *args[args.index("python") + 1 :], *extra],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.returncode == 0, result.stderr
        print(result.stdout)
        return result

    monkeypatch.setattr(subprocess, "run", run)
    request = {
        "sha": "head",
        "base": "head",
        "layer": layer,
        "platform": "macos-arm64" if layer.startswith("macos") else "linux-x64",
        "workers": workers,
    }
    with pytest.raises(SystemExit) as stopped:
        exec(BOOTSTRAP, {"request": request})
    assert stopped.value.code == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX process identity")
def test_3010_exited_child_pid_reuse_is_not_signalled(tmp_path: Path) -> None:
    if shutil.disk_usage(tmp_path).free < 30 * 1024**3:
        pytest.skip("Remote supervisor integration needs its 30 GiB disk reserve")
    ready = tmp_path / "ps-ready"
    record = tmp_path / "child-row"
    with subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        start_new_session=True,
    ) as unrelated:
        try:
            fake_ps = tmp_path / "ps"
            fake_ps.write_text(
                f"#!{sys.executable}\n"
                "import os, pathlib, subprocess\n"
                f"record = pathlib.Path({str(record)!r})\n"
                "if record.exists():\n"
                "    pid, parent, group, state, started = record.read_text().split(maxsplit=4)\n"
                "    started = 'different birth time'\n"
                f"    print(pid, 1, {unrelated.pid}, state, started)\n"
                "else:\n"
                f"    rows = subprocess.check_output([{shutil.which('ps')!r}, '-axo', "
                "'pid=,ppid=,pgid=,stat=,lstart='], text=True)\n"
                "    for row in rows.splitlines():\n"
                "        pid, parent, group, state, started = row.split(maxsplit=4)\n"
                "        if int(parent) == os.getppid() and int(pid) != os.getpid():\n"
                "            record.write_text(row)\n"
                "            print(row)\n"
                f"    pathlib.Path({str(ready)!r}).touch()\n",
                encoding="utf-8",
            )
            fake_ps.chmod(0o755)
            script = (
                "import pathlib, time\n"
                f"while not pathlib.Path({str(ready)!r}).exists(): time.sleep(0.01)\n"
                "time.sleep(0.2)\n"
                "print('child finished', flush=True)\n"
            )
            run_id = "e" * 32
            with subprocess.Popen(
                [sys.executable, "-u", "-c", SUPERVISOR],
                env={
                    **os.environ,
                    "HOME": str(tmp_path),
                    "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
                },
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
            ) as process:
                assert process.stdin is not None and process.stdout is not None
                process.stdin.write(json.dumps({"id": run_id, "script": script}) + "\n")
                process.stdin.flush()
                assert process.stdout.readline().strip() == "child finished"
                assert process.wait(timeout=15) == 0, process.stdout.read()
            assert unrelated.poll() is None
            control = tmp_path / "src/wgsextract-cli/out/certify/remote-control"
            assert (control / (run_id + ".done")).is_file()
        finally:
            if unrelated.poll() is None:
                unrelated.kill()
            unrelated.wait(timeout=5)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process group cleanup")
@pytest.mark.parametrize(
    ("confirmed", "exit_phase"),
    [(False, "after"), (True, "after"), (True, "loop"), (True, "cleanup")],
)
def test_3010_exited_child_group_cleanup_requires_confirmation(
    tmp_path: Path,
    confirmed: bool,
    exit_phase: str,
) -> None:
    if shutil.disk_usage(tmp_path).free < 30 * 1024**3:
        pytest.skip("Remote supervisor integration needs its 30 GiB disk reserve")
    ready = tmp_path / "descendant-pid"
    record = tmp_path / "descendant-row"
    stopped = tmp_path / "descendant-stopped"
    run_id = "f" * 32
    done = (
        tmp_path / "src/wgsextract-cli/out/certify/remote-control" / (run_id + ".done")
    )
    fake_ps = tmp_path / "ps"
    fake_ps.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, subprocess, time\n"
        f"ready = pathlib.Path({str(ready)!r})\n"
        f"record = pathlib.Path({str(record)!r})\n"
        f"phase = {exit_phase!r}\n"
        f"done = pathlib.Path({str(done)!r})\n"
        "while not ready.exists() or not ready.read_text(): time.sleep(0.01)\n"
        f"if record.exists() and not {confirmed!r}:\n"
        "    print(record.read_text())\n"
        "else:\n"
        f"    rows = subprocess.check_output([{shutil.which('ps')!r}, '-axo', "
        "'pid=,ppid=,pgid=,stat=,lstart='], text=True)\n"
        "    table = {row.split()[0]: row for row in rows.splitlines()}\n"
        "    row = table.get(ready.read_text())\n"
        "    if not record.exists():\n"
        "        pid, parent, rest = row.split(maxsplit=2)\n"
        # In both race cases the supervisor already saw the direct child
        # in an earlier snapshot, before the grandchild appeared.
        "        prior = record.with_suffix('.prior')\n"
        "        if phase != 'after' and not prior.exists():\n"
        "            print(table[parent])\n"
        "            prior.touch()\n"
        "            if phase == 'cleanup': done.with_suffix('.cancel').touch()\n"
        "            raise SystemExit\n"
        # During cleanup the grandchild is already reparented, so only
        # signalling the previously observed child's group can stop it.
        "        if phase == 'cleanup': rows = rows.replace(row, f'{pid} 1 {rest}')\n"
        "        record.write_text(row)\n"
        # Hold this snapshot until the direct child has exited but cannot
        # yet be reaped by the supervisor, which is waiting for our output.
        "        if phase != 'after':\n"
        f"            while not subprocess.check_output([{shutil.which('ps')!r}, '-o', "
        "'stat=', '-p', parent], text=True).strip().startswith('Z'): time.sleep(0.01)\n"
        "    elif row is None or row.split()[3].startswith('Z'):\n"
        "        assert not done.exists()\n"
        f"        pathlib.Path({str(stopped)!r}).touch()\n"
        "    print(rows, end='')\n",
        encoding="utf-8",
    )
    fake_ps.chmod(0o755)
    # The race cases must also terminate on a broken supervisor that misses
    # the descendant and writes .done without signalling it.
    sleeper = (
        "import pathlib, time\ndeadline = time.monotonic() + 300\n"
        f"while time.monotonic() < deadline and not pathlib.Path({str(done)!r}).exists(): time.sleep(0.1)"
        if exit_phase != "after"
        else "import time; time.sleep(300)"
    )
    script = (
        "import pathlib, subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', {sleeper!r}])\n"
        f"pathlib.Path({str(ready)!r}).write_text(str(child.pid))\n"
        f"while not pathlib.Path({str(record)!r}).exists(): time.sleep(0.01)\n"
        "time.sleep(0.2)\n"
        "print('child finished', flush=True)\n"
    )
    with subprocess.Popen(
        [sys.executable, "-u", "-c", SUPERVISOR],
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        },
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(json.dumps({"id": run_id, "script": script}) + "\n")
        process.stdin.flush()
        if exit_phase == "cleanup":
            assert "cancelled" in process.stdout.readline()
        assert process.stdout.readline().strip() == "child finished"
        code = process.wait(timeout=15)
        output = process.stdout.read()
    assert done.exists() is confirmed
    assert stopped.exists() is confirmed
    if confirmed:
        assert code == (2 if exit_phase == "cleanup" else 0), output
    else:
        assert code != 0
        assert "POSIX process-group termination not confirmed" in output
    status = subprocess.run(
        [shutil.which("ps") or "ps", "-o", "stat=", "-p", ready.read_text()],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert not status.stdout.strip() or status.stdout.strip().startswith("Z")


@pytest.mark.skipif(os.name == "nt", reason="POSIX process table snapshot")
@pytest.mark.parametrize("stall", ["launch", "running"])
def test_3010_timeout_snapshot_does_not_wait_for_stuck_ps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stall: str
) -> None:
    release = threading.Event()
    killed = threading.Event()

    class StuckPs:
        def __init__(self, *args: object, **kwargs: object) -> None:
            if stall == "launch":
                release.wait()

        def poll(self) -> None:
            return None

        def kill(self) -> None:
            killed.set()

    monkeypatch.setattr(subprocess, "Popen", StuckPs)
    try:
        note = _snapshot(os.getpid(), tmp_path)
        assert "snapshot timed out" in note
        if stall == "launch":
            assert not killed.is_set()
    finally:
        release.set()
    assert killed.wait(10)


def test_supervisor_tracks_original_group_after_bootstrap_exit():
    import ast
    from types import SimpleNamespace

    from scripts import ci_certify_ssh as ssh

    tree = ast.parse(ssh.SUPERVISOR)
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "active_posix_groups"
    )
    namespace = {
        "child": SimpleNamespace(pid=1234, poll=lambda: 1),
        "observed": {},
        "posix_processes": lambda: {1235: (1, 1234, "S", "start")},
    }
    exec(
        compile(ast.Module(body=[function], type_ignores=[]), "supervisor", "exec"),
        namespace,
    )
    assert namespace["active_posix_groups"]() == {1234}


def test_heartbeat_join_is_bounded_before_cancellation(tmp_path, monkeypatch):
    import io
    from types import SimpleNamespace

    from scripts import ci_certify_ssh as ssh

    joins = []

    class Watcher:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

        def join(self, timeout=None):
            joins.append(timeout)
            assert timeout is not None and timeout > 0

    process = SimpleNamespace(
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        wait=lambda **kwargs: 0,
        poll=lambda: 0,
    )
    monkeypatch.setattr(
        ssh, "threading", SimpleNamespace(Thread=Watcher, Event=ssh.threading.Event)
    )
    monkeypatch.setattr(ssh.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(
        ssh.subprocess, "check_output", lambda *args, **kwargs: "stopped"
    )
    monkeypatch.setattr(ssh, "ssh_command", lambda host: ["ssh"])
    assert ssh.stream_remote(
        RemoteHost("guest", "linux-arm64"), "pass", tmp_path / "log"
    ) == (0, "")
    assert joins


@pytest.mark.parametrize(
    "error", [KeyboardInterrupt(), subprocess.TimeoutExpired("ssh", 10)]
)
def test_transport_stop_failure_retains_remote_lock(tmp_path, monkeypatch, error):
    import io
    from types import SimpleNamespace

    from scripts import ci_certify_ssh as ssh

    class Watcher:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

        def join(self, timeout=None):
            pass

    calls = []

    def wait(**kwargs):
        calls.append(True)
        if len(calls) == 1:
            return 0
        raise error

    process = SimpleNamespace(
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        wait=wait,
        poll=lambda: None,
        terminate=lambda: None,
        kill=lambda: None,
    )
    monkeypatch.setattr(
        ssh, "threading", SimpleNamespace(Thread=Watcher, Event=ssh.threading.Event)
    )
    monkeypatch.setattr(ssh.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(
        ssh.subprocess, "check_output", lambda *args, **kwargs: "stopped"
    )
    monkeypatch.setattr(ssh, "ssh_command", lambda host: ["ssh"])
    with pytest.raises(ssh.RemoteStillRunning) as stopped:
        ssh.stream_remote(RemoteHost("guest", "linux-arm64"), "pass", tmp_path / "log")
    assert stopped.value.__cause__ is error


@pytest.mark.parametrize(
    "checkout",
    [
        "/tmp/repo",
        "../repo",
        "scratch/../repo",
        "scratch/a b",
        "scratch/a;id",
        "",
        "scratch//repo",
    ],
)
def test_host_checkout_refuses_unsafe_paths(checkout: str) -> None:
    from scripts.ci_certify_hosts import RemoteHost

    with pytest.raises(ValueError, match="home-relative"):
        RemoteHost("mac-a", "macos-arm64", checkout=checkout)


def test_host_checkout_applies_to_every_remote_phase(tmp_path: Path) -> None:
    from scripts.ci_certify_hosts import hosts_for
    from scripts.ci_certify_ssh import host_program

    config = tmp_path / "config.toml"
    config.write_text(
        '[[certification.hosts]]\nalias="mac-a"\nplatform="macos-arm64"\ncheckout="scratch/certify"\n',
        encoding="utf-8",
    )
    host = hosts_for("mac-a", config)[0]
    assert host.checkout == "scratch/certify"
    for program in (PROBE, BOOTSTRAP, SUPERVISOR, CANCEL):
        rendered = host_program(program, host)
        assert "src/wgsextract-cli" not in rendered
        assert "pathlib.Path.home() / 'scratch/certify'" in rendered


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX directory symlinks")
@pytest.mark.parametrize("linked", ["scratch", "checkout"])
def test_host_probe_rejects_symlinked_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: str
) -> None:
    from scripts.ci_certify_hosts import RemoteHost
    from scripts.ci_certify_ssh import host_program

    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    if linked == "scratch":
        (home / "scratch").symlink_to(target, target_is_directory=True)
        (target / "checkout").mkdir()
    else:
        (home / "scratch").mkdir()
        (home / "scratch/checkout").symlink_to(target, target_is_directory=True)
    (home / "scratch/checkout/.git").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    host = RemoteHost("mac-a", "macos-arm64", checkout="scratch/checkout")
    with pytest.raises(ValueError, match="symlinked"):
        exec(host_program(PROBE, host), {})


def test_windows_checkout_path_is_in_encoded_powershell_launcher() -> None:
    import base64

    from scripts.ci_certify_hosts import RemoteHost
    from scripts.ci_certify_ssh import ssh_command

    host = RemoteHost("win-a", "windows-x64", checkout="scratch/certify")
    command = ssh_command(host)
    source = base64.b64decode(command[-1].split()[-1]).decode("utf-16-le")
    assert "$root = Join-Path $HOME 'scratch/certify'" in source
    assert "Set-Location -LiteralPath $root" in source
    assert "src/wgsextract-cli" not in source
