"""Prepared preflight one-shot receipts and observer recovery (#3266)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from scripts import ci_preflight
from scripts.ci_certify import HeadSelection
from scripts.ci_preflight import Step
from scripts.ci_preflight_attempt import (
    attempt_directory,
    recover,
    report_receipt,
    run_attempt,
)

CI_POLICY = True


@pytest.mark.skipif(shutil.which("uv") is None, reason="requires locked dev uv")
@pytest.mark.parametrize("environment", ["missing", "stale", "ready"])
def test_prepared_uv_readiness_checks_installed_environment_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    environment: str,
) -> None:
    uv = shutil.which("uv")
    assert uv is not None
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "readiness-example"\nversion = "1"\n'
        'requires-python = ">=3.13"\n[tool.uv]\npackage = false\n',
        encoding="utf-8",
    )
    subprocess.run(
        [uv, "lock", "--offline", "--python", sys.executable],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    if environment != "missing":
        subprocess.run(
            [uv, "sync", "--locked", "--offline", "--python", sys.executable],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
    if environment == "stale":
        python = (
            tmp_path
            / ".venv"
            / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        )
        site = Path(
            subprocess.check_output(
                [
                    str(python),
                    "-c",
                    "import sysconfig; print(sysconfig.get_path('purelib'))",
                ],
                text=True,
            ).strip()
        )
        extra = site / "unwanted-1.dist-info"
        extra.mkdir()
        (extra / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: unwanted\nVersion: 1\n", encoding="utf-8"
        )
        (extra / "RECORD").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    before = sorted(
        path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*")
    )
    step = Step(
        "gui",
        "app-lint",
        ["uv", "run", "--locked", "python"],
        cwd=str(tmp_path),
        host_node=True,
    )
    gaps = ci_preflight.check_ready(ci_preflight.prepared_steps([step]))
    assert bool(gaps) == (environment != "ready")
    assert (
        sorted(path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*"))
        == before
    )


@pytest.mark.skipif(
    os.name == "nt" or shutil.which("uv") is None, reason="POSIX uv executable link"
)
def test_prepared_readiness_finds_uv_only_in_pixi_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uv = shutil.which("uv")
    assert uv is not None
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "readiness-example"\nversion = "1"\n'
        'requires-python = ">=3.13"\n[tool.uv]\npackage = false\n',
        encoding="utf-8",
    )
    subprocess.run(
        [uv, "sync", "--offline", "--python", sys.executable],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    bin_dir = tmp_path / ".pixi/envs/dev/bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "uv").symlink_to(uv)
    monkeypatch.setenv("PATH", str(bin_dir))
    step = Step(
        "gui",
        "app-lint",
        ["uv", "run", "--locked", "python"],
        cwd=str(tmp_path),
        host_node=True,
    )
    assert ci_preflight.check_ready(ci_preflight.prepared_steps([step])) == []


@pytest.fixture
def main_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, list[Step]]:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    (tmp_path / ".gitignore").write_text("out/\n", encoding="utf-8")
    source = tmp_path / "example.py"
    source.write_text("first", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    source.write_text("second", encoding="utf-8")
    git("commit", "-qam", "head")
    monkeypatch.chdir(tmp_path)
    head = HeadSelection(tmp_path, ["example.py"], frozenset(), [], (), False, [])
    # Supply a small plan, retaining real Git, readiness, execution and receipts.
    monkeypatch.setattr(ci_preflight, "head_selection", lambda *_: head)
    steps = [
        Step(
            "gui",
            "example",
            [
                sys.executable,
                "-c",
                "from pathlib import Path; p = Path('out/executions'); "
                "p.write_text(p.read_text() + 'run\\n' if p.exists() else 'run\\n')",
            ],
        )
    ]
    monkeypatch.setattr(ci_preflight, "plan", lambda *_: steps)
    return base, steps


def test_main_readiness_attempt_and_recovery_do_not_repeat_execution(
    tmp_path: Path,
    main_checkout: tuple[str, list[Step]],
) -> None:
    base, _ = main_checkout
    args = ["--base", base, "--only", "gui", "--workers", "2"]
    assert ci_preflight.main([*args, "--check-ready"]) == 0
    assert not (tmp_path / "out/executions").exists()
    assert ci_preflight.main([*args, "--attempt", "main"]) == 0
    log = tmp_path / "out/preflight/attempts/main/example.log"
    before = log.stat().st_mtime_ns
    assert ci_preflight.main([*args, "--attempt", "main", "--recover"]) == 0
    assert (tmp_path / "out/executions").read_text() == "run\n"
    assert log.stat().st_mtime_ns == before
    # Changed selection and dirty inputs are non-results, not failed checks.
    assert (
        ci_preflight.main(
            ["--base", base, "--only", "gui", "--attempt", "main", "--recover"]
        )
        == 2
    )
    (tmp_path / "example.py").write_text("dirty", encoding="utf-8")
    assert ci_preflight.main([*args, "--attempt", "main", "--recover"]) == 2


def test_main_empty_attempt_does_not_fall_back_to_default_execution(
    tmp_path: Path,
    main_checkout: tuple[str, list[Step]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, _ = main_checkout
    assert ci_preflight.main(["--base", base, "--only", "gui", "--attempt", ""]) == 2
    assert "Attempt name" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_main_inputs_changed_during_attempt_return_non_result(
    tmp_path: Path,
    main_checkout: tuple[str, list[Step]],
) -> None:
    base, steps = main_checkout
    steps[:] = [
        Step(
            "gui",
            "changes-input",
            [
                sys.executable,
                "-c",
                "from pathlib import Path; Path('example.py').write_text('changed')",
            ],
        )
    ]
    args = ["--base", base, "--only", "gui", "--attempt", "changed"]
    assert ci_preflight.main(args) == 2
    receipt = json.loads(
        (tmp_path / "out/preflight/attempts/changed/receipt.json").read_text()
    )
    assert receipt["state"] == "interrupted"
    (tmp_path / "example.py").write_text("second", encoding="utf-8")
    assert ci_preflight.main([*args, "--recover"]) == 2


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state", []),
        ("state", {}),
        ("state", None),
        ("state", "unknown"),
        ("exit_code", []),
        ("exit_code", {}),
        ("exit_code", False),
        ("identity", []),
        ("root", []),
        ("root", None),
        ("root", "not a receipt"),
    ],
    ids=[
        "state-list",
        "state-object",
        "state-null",
        "state-unknown",
        "exit-code-list",
        "exit-code-object",
        "exit-code-bool",
        "identity-list",
        "root-list",
        "root-null",
        "root-string",
    ],
)
def test_cli_malformed_receipt_returns_non_result_without_rewriting_evidence(
    tmp_path: Path,
    field: str,
    value: object,
) -> None:
    # #3270 review: JSON containers in state escaped as TypeError / exit 1.
    repository = Path(__file__).resolve().parents[1]
    shutil.copytree(repository / ".github/workflows", tmp_path / ".github/workflows")
    (tmp_path / ".gitignore").write_text("out/\n", encoding="utf-8")
    for args in (
        ("init", "-q"),
        ("config", "user.email", "test@example.invalid"),
        ("config", "user.name", "Test"),
        ("add", "."),
        ("commit", "-qm", "fixture"),
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    command = [
        sys.executable,
        str(repository / "scripts/ci_preflight.py"),
        "--base",
        "HEAD",
        "--only",
        "bugfix",
        "--attempt",
        "malformed",
    ]
    # A no-change fixture has no bug checks; this creates a real CLI receipt
    # without invoking dependency installation or the repository's test plan.
    subprocess.run(command, cwd=tmp_path, check=True, capture_output=True, text=True)
    directory = tmp_path / "out/preflight/attempts/malformed"
    receipt = directory / "receipt.json"
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    if field == "root":
        payload = value
    else:
        payload[field] = value
    receipt.write_text(json.dumps(payload), encoding="utf-8")
    original = receipt.read_bytes()
    summary_time = (directory / "summary.txt").stat().st_mtime_ns
    result = subprocess.run(
        [*command, "--recover"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2, result.stderr
    assert "no complete result" in result.stderr
    assert "Traceback" not in result.stderr
    assert receipt.read_bytes() == original
    assert (directory / "summary.txt").stat().st_mtime_ns == summary_time


@pytest.mark.parametrize("name", ["../escape", "/absolute", "a/b", ".", "", "a" * 81])
def test_attempt_names_cannot_escape_output_directory(name: str) -> None:
    with pytest.raises(ValueError, match="Attempt name"):
        attempt_directory(name)


@pytest.mark.parametrize("code", [0, 1, 2])
def test_completed_attempt_recovers_original_verdict_without_rerun(
    tmp_path: Path,
    code: int,
) -> None:
    directory = tmp_path / "attempt"
    calls = []
    identity = {"sha": "head", "base": "base", "bugs": [3266]}

    def execute() -> int:
        calls.append("execute")
        return code

    first = run_attempt(directory, identity, execute, lambda: identity)
    assert first["state"] == "completed"
    assert report_receipt(directory, first) == code
    assert run_attempt(directory, identity, execute, lambda: identity) == first
    assert recover(directory, identity) == first
    assert calls == ["execute"]
    assert json.loads((directory / "receipt.json").read_text()) == first
    assert not (directory / "receipt.pending").exists()


def test_concurrent_claim_and_disconnected_observer_do_not_restart_worker(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "attempt"
    entered = threading.Event()
    release = threading.Event()
    calls = []
    identity = {"sha": "head"}

    def execute() -> int:
        calls.append("execute")
        entered.set()
        assert release.wait(10)
        return 0

    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(
            run_attempt, directory, identity, execute, lambda: identity
        )
        try:
            assert entered.wait(10)
            # A competing submit only observes the durable claim.
            concurrent = run_attempt(directory, identity, execute, lambda: identity)
            assert report_receipt(directory, concurrent) == 2
            # A separate, short-lived observer exits while the worker continues.
            observer = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; "
                    "from scripts.ci_preflight_attempt import recover; "
                    f"assert recover(Path({str(directory)!r}), {identity!r})['state'] == 'running'",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            assert observer.returncode == 0
            assert not worker.done()
        finally:
            release.set()
        assert worker.result()["exit_code"] == 0
    assert recover(directory, identity)["state"] == "completed"
    assert calls == ["execute"]


def test_lost_worker_and_partial_claim_are_never_replayed(tmp_path: Path) -> None:
    directory = tmp_path / "attempt"
    identity = {"sha": "head"}
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; from pathlib import Path; "
            "from scripts.ci_preflight_attempt import run_attempt; "
            f"run_attempt(Path({str(directory)!r}), {identity!r}, lambda: os._exit(9), lambda: {identity!r})",
        ],
        check=False,
    )

    def must_not_run() -> int:
        pytest.fail("lost worker was replayed")

    receipt = run_attempt(directory, identity, must_not_run, lambda: identity)
    assert receipt["state"] == "running"
    assert report_receipt(directory, receipt) == 2
    partial = tmp_path / "partial"
    partial.mkdir()
    assert (
        run_attempt(partial, identity, must_not_run, lambda: identity)["state"]
        == "incomplete"
    )
    assert recover(tmp_path / "missing", identity)["state"] == "incomplete"
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize(
    "field", ["sha", "base", "locks", "bugs", "stages", "workers", "steps"]
)
def test_changed_attempt_inputs_cannot_reuse_receipt(
    tmp_path: Path, field: str
) -> None:
    directory = tmp_path / "attempt"
    identity = {field: "original"}
    run_attempt(directory, identity, lambda: 0, lambda: identity)
    with pytest.raises(ValueError, match="inputs changed"):
        recover(directory, {field: "changed"})


@pytest.mark.parametrize(
    "receipt",
    [
        [],
        {"identity": {}, "state": "unknown"},
        {"identity": {}, "state": "completed", "exit_code": False},
    ],
)
def test_invalid_receipts_cannot_report_success(
    tmp_path: Path, receipt: object
) -> None:
    (tmp_path / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid preflight attempt"):
        recover(tmp_path, {})


def test_inputs_changing_during_execution_cannot_publish_success(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "attempt"
    identity = {"sha": "before"}
    current = dict(identity)

    def execute() -> int:
        current["sha"] = "after"
        return 0

    with pytest.raises(ValueError, match="during execution"):
        run_attempt(directory, identity, execute, lambda: current)
    receipt = recover(directory, identity)
    assert receipt["state"] == "interrupted"
    assert report_receipt(directory, receipt) == 2


def test_failed_step_retains_log_summary_and_failure_receipt(tmp_path: Path) -> None:
    directory = tmp_path / "attempt"
    step = Step(
        "gui", "broken", [sys.executable, "-c", "print('::error::broken'); exit(1)"]
    )
    identity = {"sha": "head"}
    receipt = run_attempt(
        directory,
        identity,
        lambda: ci_preflight.execute_plan([step], directory, None, "head", ["gui"], 0),
        lambda: identity,
    )
    assert report_receipt(directory, receipt) == 1
    assert "broken" in (directory / "broken.log").read_text()
    assert "1 failed" in (directory / "summary.txt").read_text()


def test_readiness_only_probes_inputs_without_executing_steps(tmp_path: Path) -> None:
    marker = tmp_path / "executed"
    probes = []

    def ready() -> None:
        probes.append("ready")

    step = Step(
        "gui",
        "example",
        [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"],
        ready=ready,
    )
    assert ci_preflight.check_ready([step]) == []
    assert probes == ["ready"]
    assert not marker.exists()

    def unavailable() -> None:
        raise ValueError("missing dependencies")

    assert (
        "missing dependencies"
        in ci_preflight.check_ready(
            [Step("gui", "missing", [sys.executable], ready=unavailable)]
        )[0]
    )


def test_prepared_plan_disables_installs_without_changing_default_plan() -> None:
    original = [
        Step("static", "lint", [*ci_preflight.LINT, "ruff"]),
        Step("gui", "lint", ["uv", "run", "--locked", "python"]),
    ]
    prepared = ci_preflight.prepared_steps(original)
    # contract: prepared-only execution must not install or synchronize environments.
    assert "--no-install" in prepared[0].command
    assert "--no-sync" in prepared[1].command
    assert "--no-install" not in original[0].command
    assert "--no-sync" not in original[1].command


def test_attempt_identity_binds_git_commits_and_locks_and_rejects_dirty_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    lock = tmp_path / "pixi.lock"
    lock.write_text("first")
    git("add", ".")
    git("commit", "-qm", "first")
    base = git("rev-parse", "HEAD")
    lock.write_text("second")
    git("commit", "-qam", "second")
    head = git("rev-parse", "HEAD")
    monkeypatch.chdir(tmp_path)
    identity = ci_preflight.attempt_identity(base, ["tests"], (3266,), [], 2)
    assert identity["sha"] == head
    assert identity["base"] == identity["base_tip"] == base
    assert identity["locks"] == {"pixi.lock": ci_preflight.digest(lock)}
    assert identity["bugs"] == [3266]
    lock.write_text("dirty")
    with pytest.raises(ValueError, match="local changes"):
        ci_preflight.attempt_identity(base, ["tests"], (), [], 2)
