import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts" / "installlab"


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "macos_policy", SCRIPTS / "macos_policy.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "macos_policy", module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "updates",
    [
        {"assessments_enabled": False},
        {"developer_id_enabled": False, "notarized_developer_id_enabled": False},
        {"notarized_developer_id_enabled": False},
        {"developer_id_enabled": "true"},
        {"developer_id_enabled": 1},
    ],
)
def test_master_switch_alone_does_not_prove_normal_policy(
    policy: ModuleType, updates: dict[str, object]
) -> None:
    state = dict.fromkeys(policy.POLICY_KEYS, True)
    assert policy.standard_policy(state)
    assert not policy.standard_policy({**state, **updates})
    assert not policy.standard_policy({})


_FAKE_SSH = """
import json, sys
from pathlib import Path
replies = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
calls = Path(sys.argv[1] + ".calls")
with calls.open("a", encoding="utf-8") as log:
    log.write(json.dumps({"command": sys.argv[2:], "stdin": sys.stdin.read()}) + "\\n")
line_count = len(calls.read_text(encoding="utf-8").splitlines())
code, out, err = replies[min(line_count, len(replies)) - 1]
sys.stdout.write(out)
sys.stderr.write(err)
sys.exit(code)
"""


class FakeSSH:
    """An `ssh` to the VM that answers each connection with the next of
    ``replies`` (exit code, stdout, stderr), the last one again after that."""

    def __init__(self, folder: Path, *replies: tuple[int, str, str]) -> None:
        self.replies = folder / "replies.json"
        self.replies.write_text(json.dumps(replies), encoding="utf-8")
        script = folder / "ssh.py"
        script.write_text(_FAKE_SSH, encoding="utf-8")
        self.command = [sys.executable, str(script), str(self.replies)]

    def calls(self) -> list[dict[str, object]]:
        log = Path(str(self.replies) + ".calls")
        if not log.exists():
            return []
        return [
            json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
        ]


@pytest.fixture
def no_wait(policy: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """The retry back-off is the clock's; don't wait it out."""
    monkeypatch.setattr(policy.time, "sleep", lambda _seconds: None)


def _healthy(policy: ModuleType) -> tuple[int, str, str]:
    return 0, json.dumps(dict.fromkeys(policy.POLICY_KEYS, True)), ""


def test_contradictory_native_evidence_is_an_error(
    policy: ModuleType, tmp_path: Path
) -> None:
    ssh = FakeSSH(tmp_path, (0, '{"assessments_enabled": true}', ""))
    with pytest.raises(ValueError, match="Inconsistent Gatekeeper"):
        policy.check(ssh.command)


def test_policy_probe_runs_the_guest_script_over_ssh(
    policy: ModuleType, tmp_path: Path
) -> None:
    ssh = FakeSSH(tmp_path, _healthy(policy))
    assert policy.check(ssh.command).returncode == 0
    [call] = ssh.calls()
    assert call["command"] == ["/usr/bin/python3 -"]
    guest = SCRIPTS / "guest" / "macos-policy.py"
    assert call["stdin"] == guest.read_text(encoding="utf-8")


def test_boot_ssh_drop_is_retried(
    policy: ModuleType,
    tmp_path: Path,
    no_wait: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ssh = FakeSSH(tmp_path, (255, "", "Connection reset"), _healthy(policy))
    assert policy.check(ssh.command).returncode == 0
    assert len(ssh.calls()) == 2
    assert "Connection reset" in capsys.readouterr().err


def test_confirmed_nonstandard_policy_is_not_retried(
    policy: ModuleType, tmp_path: Path, no_wait: None
) -> None:
    ssh = FakeSSH(tmp_path, (1, '{"assessments_enabled": true}', "Nonstandard policy"))
    rejected = policy.check(ssh.command)
    assert (rejected.returncode, rejected.stderr) == (1, "Nonstandard policy")
    assert len(ssh.calls()) == 1


def test_persistent_ssh_failure_is_not_a_policy_success(
    policy: ModuleType, tmp_path: Path, no_wait: None
) -> None:
    ssh = FakeSSH(tmp_path, (255, "", "Connection refused"))
    with pytest.raises(subprocess.CalledProcessError):
        policy.check(ssh.command)
    assert len(ssh.calls()) == 5


def test_healthy_policy_does_not_reconfigure_settings(
    policy: ModuleType, tmp_path: Path
) -> None:
    ssh = FakeSSH(tmp_path, _healthy(policy))
    evidence = tmp_path / "evidence"
    policy.restore(ssh.command, tmp_path / "absent-vnc-log", evidence)
    assert (evidence / "policy-before.json").read_text(encoding="utf-8") == _healthy(
        policy
    )[1]
    assert len(ssh.calls()) == 1


def test_ambiguous_ui_controls_fail_instead_of_clicking(
    policy: ModuleType,
) -> None:
    labels = [policy.Label("App Store", 100, 100), policy.Label("App Store", 200, 200)]
    with pytest.raises(ValueError, match="Ambiguous Settings controls"):
        policy.locate(labels, {"App Store"})


@pytest.mark.parametrize("state", [None, {}, {"assessments_enabled": True}])
def test_oracle_rejects_missing_or_incomplete_policy(
    policy: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    state: object,
) -> None:
    spec = importlib.util.spec_from_file_location("oracle", SCRIPTS / "oracle.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "oracle", module)
    spec.loader.exec_module(module)
    (tmp_path / "gatekeeper-status.txt").write_text(
        "assessments enabled", encoding="utf-8"
    )
    if state is not None:
        (tmp_path / "gatekeeper-policy.json").write_text(
            json.dumps(state), encoding="utf-8"
        )
    oracle = module.Oracle(tmp_path, "nonce", {})
    oracle.check_gatekeeper_enabled()
    assert oracle.checks[0].ok
    assert not oracle.checks[1].ok


@pytest.fixture
def ocr_compiler(
    policy: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Path:
    """A compiler substitute records builds and emits a runnable OCR substitute."""
    source = tmp_path / "macos_policy_ocr.swift"
    source.write_text("first source", encoding="utf-8")
    monkeypatch.setattr(policy, "HERE", tmp_path)
    compiler = tmp_path / "swiftc"
    compiler.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "root = pathlib.Path(__file__).parent\n"
        "with (root / 'builds.jsonl').open('a') as log:\n"
        "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "output = pathlib.Path(sys.argv[sys.argv.index('-o') + 1])\n"
        f"output.write_text('#!{sys.executable}\\nimport json, sys\\n'"
        ' + \'print(json.dumps([{"text": sys.argv[1], "x": 12, "y": 34}]))\\n\')\n'
        "output.chmod(0o755)\n",
        encoding="utf-8",
    )
    compiler.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    return source


def test_ocr_compiles_once_and_rebuilds_for_changed_source(
    policy: ModuleType, ocr_compiler: Path, tmp_path: Path
) -> None:
    cache = tmp_path / "lab-state" / "tools"
    first = policy.compile_ocr(cache)
    assert first.is_file()
    assert policy.compile_ocr(cache) == first
    ocr_compiler.write_text("changed source", encoding="utf-8")
    second = policy.compile_ocr(cache)
    assert second != first
    assert first.is_file()  # A different worktree may still use the old helper.
    builds = [
        json.loads(line)
        for line in (tmp_path / "builds.jsonl").read_text().splitlines()
    ]
    assert len(builds) == 2
    for source, flag, output in builds:
        assert source == str(ocr_compiler)
        assert flag == "-o"
        assert Path(output).parent.parent == cache
    image = tmp_path / "settings with spaces.png"
    assert policy.read_labels(second, image) == [policy.Label(str(image), 12, 34)]


def test_failed_ocr_compile_is_not_cached(
    policy: ModuleType,
    ocr_compiler: Path,
    tmp_path: Path,
) -> None:
    cache = tmp_path / "tools"
    compiler = tmp_path / "swiftc"
    compiler.write_text(f"#!{sys.executable}\nraise SystemExit(1)\n", encoding="utf-8")
    with pytest.raises(subprocess.CalledProcessError):
        policy.compile_ocr(cache)
    assert list(cache.iterdir()) == []


@pytest.mark.parametrize("operation, timeout", [("compile", 600), ("recognize", 60)])
def test_ocr_subprocesses_have_separate_bounded_timeouts(
    policy: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    operation: str,
    timeout: int,
) -> None:
    def timeout_run(command: list[str], **kwargs: object) -> None:
        assert kwargs["timeout"] == timeout
        assert kwargs["check"] is True
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(policy.subprocess, "run", timeout_run)
    with pytest.raises(subprocess.TimeoutExpired):
        if operation == "compile":
            policy.compile_ocr(tmp_path / "tools")
        else:
            policy.read_labels(tmp_path / "ocr", tmp_path / "settings.png")
    assert not list(tmp_path.rglob("macos-policy-ocr-*"))
