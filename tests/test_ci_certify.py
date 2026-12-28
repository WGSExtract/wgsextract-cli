"""Writer status trust and certification regressions."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from scripts import ci_certify, ci_certify_inputs, ci_certify_setup, ci_run_tests
from scripts.ci_certifications import (
    CertificationTestFailure,
    certifications,
    publish_certification,
)
from scripts.ci_certify import (
    ISOLATED_PYTHON_ENV_VARS,
    host_platform,
    layer_command_env,
    platform_commands,
    run_layer,
    validate_head,
)
from scripts.ci_certify_inputs import (
    check_packages,
    check_wheel,
    locked_packages,
    validate_bootstrap,
)
from scripts.ci_certify_remote import acquire_host_lock
from scripts.ci_certify_setup import prepare_wheels
from scripts.ci_select_tests import select_tests
from scripts.pr_checks_ready import checks_ready
from tests.ci_certify_helpers import ReleaseCheckout, mark_environments_present
from tests.ci_routing_helpers import run_router
from tests.timeout_guard import DEFAULT_TEST_TIMEOUT_SECONDS
from wgsextract_cli.core import windows_arm64

CI_POLICY = True


@pytest.fixture(autouse=True)
def _disable_child_pytest_plugin_autoload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip third-party pytest plugin autoload in child `python -m pytest` checks."""
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")


@pytest.fixture(scope="module")
def _ready_certification_repo(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, str]:
    repo = tmp_path_factory.mktemp("ready-certification-repo")

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid", *args],
            cwd=repo,
            encoding="utf-8",
        ).strip()

    git("init", "-q")
    policy_test = "tests/test_github_actions_policy.py"
    (repo / "tests").mkdir()
    for test in (
        policy_test,
        "tests/test_contamination.py",
        "tests/test_table_writer.py",
    ):
        (repo / test).write_text("def test_case(): pass\n", encoding="utf-8")
    git("add", "tests")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    workflows = repo / ".github" / "workflows"
    workflows.mkdir(parents=True)
    for name in ("optional_tools.yml", "windows_ci.yml"):
        (workflows / name).write_text("name: CI\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "workflow diff")
    return repo, base


def test_1576_remote_host_lock_is_bound_to_controller_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def coordinator(command: list[str], **kwargs: Any) -> None:
        assert command[:3] == ["agent-coord", "lock", "test-host"]
        assert command[command.index("--pid") + 1] == str(os.getpid())

    monkeypatch.setattr(subprocess, "run", coordinator)
    acquire_host_lock("test-host")


def attestations(
    *,
    fork: bool = False,
    state: str = "success",
    stale: bool = False,
    permission: str | None = "write",
    failed_latest: bool = False,
    changed_verifier: bool = False,
    missing_verifier: bool = False,
) -> set[str]:
    repository = "WGSExtract/wgsextract-cli"
    event = {
        "pull_request": {
            "base": {"sha": "base"},
            "head": {
                "repo": {"full_name": "outsider/fork" if fork else repository},
                "sha": "abc",
            },
        },
    }

    def api(endpoint: str) -> Any:
        if "/contents/" in endpoint:
            if missing_verifier:
                raise subprocess.CalledProcessError(404, ["gh"])
            return {
                "sha": "changed"
                if changed_verifier and endpoint.endswith("ref=abc")
                else "trusted"
            }
        if "/permission" in endpoint:
            if permission is None:
                raise subprocess.CalledProcessError(403, ["gh"])
            if permission == "missing-field":
                return {}
            return {"permission": permission}
        if "/statuses?" in endpoint:
            status = {
                "context": "local-ci/linux-x64",
                "state": state,
                "url": f"https://api.github.com/repos/{repository}/statuses/abc",
                "creator": {"login": "certifier"},
            }
            return (
                [{**status, "state": "failure"}, status] if failed_latest else [status]
            )
        return {"sha": "old" if stale else "abc"}

    return certifications(repository, event, api)


@pytest.mark.parametrize("permission", ["write", "maintain", "admin"])
def test_923_writer_can_certify_only_host_platform(permission: str) -> None:
    assert attestations(permission=permission) == {"linux-x64"}


@pytest.mark.parametrize(
    "changes",
    [
        {"fork": True},
        {"permission": "read"},
        {"stale": True},
        {"state": "failure"},
        {"state": "error"},
        {"permission": None},
        {"permission": "missing-field"},
        {"failed_latest": True},
        {"changed_verifier": True},
        {"missing_verifier": True},
    ],
)
def test_923_fork_outsider_stale_failed_or_unverifiable_never_skip(
    changes: dict[str, Any],
) -> None:
    assert attestations(**changes) == set()


def test_923_merge_group_never_uses_certifications() -> None:
    assert certifications("owner/repo", {"merge_group": {"head_sha": "abc"}}) == set()


@pytest.mark.parametrize("missing", [None, "generic", "linux-x64", "windows-x64"])
def test_ready_certification_requires_generic_and_every_routed_os(
    _ready_certification_repo: tuple[Path, str], missing: str | None
) -> None:
    repo, base = _ready_certification_repo
    policy_test = "tests/test_github_actions_policy.py"
    layers = ["generic", "linux-x64", "windows-x64"]
    output = run_router(
        repo,
        base,
        "--ready",
        "--certified",
        *(layer for layer in layers if layer != missing),
    )
    selected = dict(line.split("=", 1) for line in output.splitlines())
    assert policy_test in json.loads(selected["ci_tests"])
    assert json.loads(selected["required_layers"]) == layers
    assert (selected["test_certified"] == "true") is (missing is None)


def test_923_dirty_checkout_refuses_before_any_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    (tmp_path / "dirty").write_text("untracked", encoding="utf-8")
    with pytest.raises(ValueError, match="dirty"):
        validate_head({}, "abc", "owner/repo")


def test_923_stale_pr_head_refuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    pr = {
        "state": "open",
        "head": {"repo": {"full_name": "owner/repo"}, "sha": "old"},
    }
    with pytest.raises(ValueError, match="pushed"):
        validate_head(pr, "abc", "owner/repo")


def test_923_local_fork_refuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    with pytest.raises(ValueError, match="fork"):
        validate_head(
            {"head": {"repo": {"full_name": "outsider/fork"}, "sha": "abc"}},
            "abc",
            "owner/repo",
        )


def test_923_clean_but_moved_local_head_refuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Certification regression",
            "-c",
            "user.email=certification@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "Local-only regression fixture",
        ],
        check=True,
    )
    with pytest.raises(ValueError, match="Local HEAD"):
        validate_head(
            {
                "state": "open",
                "head": {"repo": {"full_name": "owner/repo"}, "sha": "old"},
            },
            "old",
            "owner/repo",
        )


def test_923_linting_the_test_runner_does_not_turn_lint_into_pytest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    _, log = run_layer(
        "generic",
        [
            [
                sys.executable,
                "-c",
                "import argparse; p=argparse.ArgumentParser(); p.add_argument('path'); "
                "p.parse_args(); print('validation completed')",
                "scripts/ci_run_tests.py",
            ]
        ],
        "regression",
        1,
    )
    assert "validation completed" in Path(log).read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="Unix imputation environment")
def test_1398_arm64_certification_uses_pinned_glimpse2_before_host_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    tool = "GLIMPSE2_phase"
    host = tmp_path / "host-tools"
    pinned = tmp_path / ".pixi/envs/imputation/bin"
    for bin_dir in (host, pinned):
        bin_dir.mkdir(parents=True)
        (bin_dir / tool).touch(mode=0o755)
    monkeypatch.setenv("PATH", str(host), prepend=os.pathsep)
    suite = tmp_path / "tests/test_imputation.py"
    suite.parent.mkdir()
    suite.write_text(
        "import shutil\n"
        "def test_which_glimpse2():\n"
        f"    assert shutil.which({tool!r}) == {str((pinned / tool).resolve())!r}\n",
        encoding="utf-8",
    )

    run_layer(
        "macos-arm64",
        [[sys.executable, "-m", "pytest", "-p", "xdist", "tests/test_imputation.py"]],
        "imputation",
        0,
    )


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [
        ("Linux", "x86_64", "linux-x64"),
        ("Linux", "aarch64", "linux-arm64"),
        ("Darwin", "arm64", "macos-arm64"),
        ("Darwin", "x86_64", "macos-x64"),
    ],
)
def test_923_status_platform_is_detected_not_claimed(
    monkeypatch: pytest.MonkeyPatch,
    system: str,
    machine: str,
    expected: str,
) -> None:
    monkeypatch.setattr("platform.system", lambda: system)
    monkeypatch.setattr("platform.machine", lambda: machine)
    assert host_platform() == expected


@pytest.mark.parametrize(
    ("host", "image", "refusal"),
    [
        (0x8664, 0x8664, None),
        (0xAA64, 0x8664, "does not match Windows host"),
        (0xAA64, 0xAA64, "Unsupported certification host"),
    ],
    ids=["native-x64", "emulated-x64", "arm64-not-enabled"],
)
def test_2952_windows_certification_uses_native_host_and_python_image(
    monkeypatch: pytest.MonkeyPatch, host: int, image: int, refusal: str | None
) -> None:
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setattr(
        "scripts.ci_certify.windows_architecture", lambda: windows_arm64
    )
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: host)
    monkeypatch.setattr(windows_arm64, "pe_machine", lambda _path: image)
    if refusal is None:
        assert host_platform() == "windows-x64"
    else:
        with pytest.raises(ValueError, match=refusal):
            host_platform()


def test_2952_windows_check_comes_from_the_certifier_not_the_pr_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    older_head = ModuleType("wgsextract_cli.core.windows_arm64")
    monkeypatch.setitem(sys.modules, older_head.__name__, older_head)
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "executable", __file__)
    with pytest.raises(ValueError, match="Cannot certify on this Windows host"):
        host_platform()


@pytest.mark.parametrize("bucket", ["pass", "fail", "pending"])
def test_923_attestations_do_not_break_landing_when_ready_run_proves_coverage(
    bucket: str,
) -> None:
    url = "https://github.com/owner/repo/actions/runs/10/job/"
    checks = [
        {
            "name": name,
            "workflow": "PR area checks",
            "bucket": "pass",
            "link": url + str(index),
        }
        for index, name in enumerate(("changes", "required", "Ready PR area checks"))
    ]
    checks.append(
        {"name": "local-ci/linux-x64", "workflow": "", "bucket": bucket, "link": ""}
    )
    runs = [
        {"id": 10, "workflow_id": 1, "status": "completed", "conclusion": "success"}
    ]
    assert checks_ready(checks, run_id=10, runs=runs)
    checks[1]["bucket"] = "fail"
    assert not checks_ready(checks, run_id=10, runs=runs)
    checks[-1]["name"] = "local-ci/outsider"
    assert not checks_ready(checks, run_id=10, runs=runs)


@pytest.mark.parametrize("layer", ["linux-x64", "generic", "macos/mimalloc/build"])
def test_951_setup_error_does_not_block_passing_hosted_ready_run(layer: str) -> None:
    url = "https://github.com/owner/repo/actions/runs/10/job/"
    checks = [
        {
            "name": name,
            "workflow": "PR area checks",
            "bucket": "pass",
            "link": url + str(index),
        }
        for index, name in enumerate(("changes", "required", "Ready PR area checks"))
    ]
    checks.append(
        {
            "name": f"local-ci/{layer}",
            "workflow": "",
            "bucket": "fail",
            "link": "",
            "state": "ERROR",
        }
    )
    assert checks_ready(checks, run_id=10)
    checks[1]["bucket"] = "fail"
    assert not checks_ready(checks, run_id=10)


def test_923_installed_tool_must_match_lock_url_and_digest(tmp_path: Path) -> None:
    records = tmp_path / "conda-meta"
    records.mkdir()
    package = {
        "kind": "conda",
        "name": "samtools",
        "version": "1.24",
        "build": "build",
        "url": "https://example.invalid/samtools.conda",
        "sha256": "a" * 64,
    }
    record = records / "samtools.json"
    record.write_text(json.dumps(package), encoding="utf-8")
    check_packages(tmp_path, [package])
    record.write_text(json.dumps({**package, "sha256": "b" * 64}), encoding="utf-8")
    with pytest.raises(ValueError, match="pixi.lock"):
        check_packages(tmp_path, [package])


def test_951_missing_environment_names_install_and_setup_remedy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError) as caught:
        locked_packages("dev")
    assert str(Path(".pixi/envs/dev")) in str(caught.value)
    assert "pixi install --locked -e dev" in str(caught.value)
    assert "just certify-setup -e dev" in str(caught.value)


@pytest.mark.parametrize(
    ("scenario", "options", "remedy"),
    [
        ("dirty", ["--preflight", "--generic-only"], "Commit or stash"),
        ("stale", ["--preflight", "--generic-only"], "push the intended commit"),
        (
            "missing-default",
            ["--preflight", "--generic-only"],
            "pixi install --locked -e default",
        ),
        (
            "missing-dev",
            ["--preflight", "--generic-only"],
            "pixi install --locked -e dev",
        ),
        (
            "missing-verifybamid2",
            ["--preflight", "--platform-only"],
            "pixi install --locked -e verifybamid2",
        ),
        (
            "missing-verifybamid2",
            ["--platform-only"],
            "pixi install --locked -e verifybamid2",
        ),
        ("missing-verifybamid2", ["--preflight", "--generic-only"], None),
        ("ready", ["--preflight", "--platform-only"], None),
    ],
)
def test_local_certification_preflights_without_tests_or_statuses(
    _ready_certification_repo: tuple[Path, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
    options: list[str],
    remedy: str | None,
) -> None:
    source, base = _ready_certification_repo
    subprocess.run(["git", "clone", "-q", str(source), str(tmp_path)], check=True)
    monkeypatch.chdir(tmp_path)
    mark_environments_present(
        tmp_path,
        *(
            name
            for name in ("default", "dev", "verifybamid2")
            if scenario != f"missing-{name}"
        ),
    )
    if scenario == "dirty":
        (tmp_path / "untracked.txt").touch()
    repository = "owner/repo"
    sha = ci_certify.git("rev-parse", "HEAD")
    pr = {
        "number": 123,
        "state": "open",
        "base": {"sha": base},
        "head": {
            "sha": base if scenario == "stale" else sha,
            "ref": ci_certify.git("branch", "--show-current"),
            "repo": {"full_name": repository},
        },
    }
    responses = {
        ("repo", "view"): {"nameWithOwner": repository, "isFork": False},
        ("pr", "view"): {"number": 123},
        ("api", f"repos/{repository}/pulls/123"): pr,
        ("api", "user"): {"login": "certifier"},
        ("api", f"repos/{repository}/collaborators/certifier/permission"): {
            "permission": "write"
        },
    }
    run = subprocess.run

    def boundary(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if command[0] == "git":
            if "--preflight" in options:
                assert command[1] != "fetch", "preflight should not fetch"
            return run(command, **kwargs)
        if command[0] == "gh" and (query := tuple(command[1:3])) in responses:
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(responses[query])
            )
        pytest.fail(f"Certification started before preflight finished: {command}")

    monkeypatch.setattr(subprocess, "run", boundary)
    monkeypatch.setattr(ci_certify, "host_platform", lambda: "linux-x64")
    monkeypatch.setattr(sys, "argv", ["ci_certify.py", *options])
    if remedy:
        with pytest.raises(ValueError, match=remedy):
            ci_certify.main()
    else:
        ci_certify.main()
        assert f"Preflight passed for PR #123 at {sha}" in capsys.readouterr().out
    assert not (tmp_path / "out/certify").exists()


def test_951_missing_wheel_names_exact_archive_and_setup_remedy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.metadata

    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError) as caught:
        check_wheel(
            tmp_path,
            importlib.metadata.PathDistribution(tmp_path),
            {"name": "sample", "sha256": "a" * 64},
        )
    assert "sample" in str(caught.value)
    assert str(Path("out/certify/inputs/wheels") / f"{'a' * 64}.whl") in str(
        caught.value
    )
    assert f"just certify-setup -e {tmp_path.name}" in str(caught.value)


def test_951_missing_bootstrap_names_archive_and_reference_remedy(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError) as caught:
        validate_bootstrap(tmp_path, "bootstrap.tar.gz", "a" * 64)
    assert str(tmp_path / "bootstrap.tar.gz") in str(caught.value)
    assert "just certify-setup --reference" in str(caught.value)


@pytest.mark.parametrize("field", ["url", "sha256"])
@pytest.mark.parametrize("null_value", [False, True])
def test_951_missing_pixi_list_metadata_identifies_field_and_pixi_remedy(
    field: str, null_value: bool
) -> None:
    package: dict[str, Any] = {
        "kind": "pypi",
        "name": "sample",
        "version": "1.0",
        "url": "https://example.invalid/sample.whl",
        "sha256": "a" * 64,
    }
    if null_value:
        package[field] = None
    else:
        del package[field]
    with pytest.raises(ValueError) as caught:
        prepare_wheels([package])
    assert field in str(caught.value)
    assert "pixi list --locked --json" in str(caught.value)
    assert ".github/actions/setup-pixi/action.yml" in str(caught.value)
    assert "just certify-setup" in str(caught.value)


def test_951_setup_retains_only_lock_verified_wheels_and_reuses_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    wheel = tmp_path / "sample.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("sample.py", "version = '1.0'\n")
    data = wheel.read_bytes()
    checksum = hashlib.sha256(data).hexdigest()
    package = {
        "kind": "pypi",
        "name": "sample",
        "version": "1.0",
        "url": wheel.as_uri(),
        "sha256": checksum,
    }
    prepare_wheels([package])
    retained = Path("out/certify/inputs/wheels") / f"{checksum}.whl"
    assert retained.read_bytes() == data
    wheel.unlink()
    prepare_wheels([package])
    retained.write_bytes(b"corrupted cached wheel")
    wheel.write_bytes(data)
    prepare_wheels([package])
    assert retained.read_bytes() == data
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        prepare_wheels([{**package, "sha256": "f" * 64}])
    assert not retained.with_name(f"{'f' * 64}.whl").exists()
    assert not list(retained.parent.glob("*.part"))


def test_923_stale_or_modified_python_dependency_cannot_certify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    site = tmp_path / "Lib/site-packages"
    metadata = site / "sample-1.0.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Name: sample\nVersion: 1.0\n", encoding="utf-8")
    module = site / "sample.py"
    module.write_bytes(b"version = '1.0'\n")
    import base64

    encoded = (
        base64.urlsafe_b64encode(hashlib.sha256(module.read_bytes()).digest())
        .decode()
        .rstrip("=")
    )
    (metadata / "RECORD").write_text(
        f"sample.py,sha256={encoded},{module.stat().st_size}\n", encoding="utf-8"
    )
    wheel = tmp_path / "sample.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.write(module, "sample.py")
        archive.write(metadata / "METADATA", "sample-1.0.dist-info/METADATA")
    checksum = hashlib.sha256(wheel.read_bytes()).hexdigest()
    retained = Path("out/certify/inputs/wheels") / f"{checksum}.whl"
    retained.parent.mkdir(parents=True)
    wheel.rename(retained)
    pinned_bytes = retained.read_bytes()
    package = {"kind": "pypi", "name": "sample", "version": "1.0", "sha256": checksum}
    check_packages(tmp_path, [package])
    with pytest.raises(ValueError, match="retain the pinned wheel"):
        check_packages(tmp_path, [{**package, "sha256": "f" * 64}])
    retained.write_bytes(b"corrupted archive")
    with pytest.raises(ValueError, match="retain the pinned wheel"):
        check_packages(tmp_path, [package])
    retained.write_bytes(pinned_bytes)
    with pytest.raises(ValueError, match="stale Python package"):
        check_packages(tmp_path, [{**package, "version": "2.0"}])
    module.write_bytes(b"old library code\n")
    with pytest.raises(ValueError, match="differs from pinned wheel"):
        check_packages(tmp_path, [package])


@pytest.mark.parametrize("layout", ["", "reference/"])
def test_923_missing_or_modified_bootstrap_inputs_cannot_certify(
    tmp_path: Path,
    layout: str,
) -> None:
    archive = tmp_path / "bootstrap.tar.gz"
    with tarfile.open(archive, "w:gz") as stream:
        entry = tarfile.TarInfo(layout + "hg38ToHg19.over.chain.gz")
        entry.size = 4
        stream.addfile(entry, io.BytesIO(b"data"))
    expected = hashlib.sha256(archive.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="Prepared reference input"):
        validate_bootstrap(tmp_path, archive.name, expected)
    chain = tmp_path / "hg38ToHg19.over.chain.gz"
    chain.write_bytes(b"data")
    validate_bootstrap(tmp_path, archive.name, expected)
    chain.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Prepared reference input"):
        validate_bootstrap(tmp_path, archive.name, expected)
    with pytest.raises(ValueError, match="not pinned"):
        validate_bootstrap(tmp_path, archive.name, "f" * 64)


@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError, ValueError])
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_923_interruption_or_postrun_failure_clears_pending_without_masking_original(
    error: type[BaseException],
    cleanup_fails: bool,
) -> None:
    states: list[str] = []

    def post(repo: str, sha: str, name: str, state: str, description: str) -> None:
        states.append(state)
        if cleanup_fails and state == "error":
            raise OSError("GitHub unavailable during cleanup")

    original = error("original failure")

    def operation() -> tuple[str, str]:
        raise original

    with pytest.raises(error) as caught:
        publish_certification("owner/repo", "sha", "generic", operation, post)
    assert caught.value is original
    assert states == ["pending", "error"]


def test_951_missing_setup_marks_uncertified_not_failed(
    tmp_path: Path,
) -> None:
    posted: list[tuple[str, str]] = []

    def post(repo: str, sha: str, name: str, state: str, description: str) -> None:
        posted.append((state, description))

    def operation() -> tuple[str, str]:
        validate_bootstrap(tmp_path, "missing-bootstrap.tar.gz", "a" * 64)
        raise AssertionError("Missing input must refuse")

    with pytest.raises(ValueError, match="missing-bootstrap"):
        publish_certification("owner/repo", "sha", "linux-x64", operation, post)
    assert [state for state, _ in posted] == ["pending", "error"]
    assert "Not certified" in posted[-1][1]
    assert "hosted CI covers this SHA" in posted[-1][1]


@pytest.mark.parametrize(
    ("source", "extra", "expected"),
    [
        ("def test_failure():\n    assert False\n", [], "failure"),
        ("import missing_certification_dependency\n", [], "error"),
        (
            "def test_success():\n    pass\n",
            ["--unknown-certification-option"],
            "error",
        ),
    ],
)
def test_951_only_executed_test_failures_post_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    extra: list[str],
    expected: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    test = tmp_path / "test_failure.py"
    test.write_text(source, encoding="utf-8")
    stale = Path("out/certify/failed-tests/linux-x64/tests-0.xml")
    stale.parent.mkdir(parents=True)
    stale.write_text("<testsuite><testcase><failure/></testcase></testsuite>", encoding="utf-8")  # fmt: skip
    states: list[str] = []

    def post(repo: str, sha: str, name: str, state: str, description: str) -> None:
        states.append(state)

    def operation() -> tuple[str, str]:
        return run_layer(
            "linux-x64",
            [
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-p",
                    "xdist",
                    str(test),
                    "-c",
                    "pytest.ini",
                    *extra,
                ]
            ],
            "failed-tests",
            0,
        )

    with pytest.raises(subprocess.CalledProcessError) as caught:
        publish_certification("owner/repo", "sha", "linux-x64", operation, post)
    assert isinstance(caught.value, CertificationTestFailure) == (expected == "failure")
    assert states == ["pending", expected]


@pytest.mark.parametrize("reason", ["dirty", "pushed release tag", "ARM64"])
def test_1874_invalid_release_checkout_cannot_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    release = ReleaseCheckout(tmp_path, monkeypatch)
    if reason == "dirty":
        (tmp_path / "untracked").touch()
    elif reason == "pushed release tag":
        release.git("checkout", "--detach", "HEAD^")
    else:
        monkeypatch.setattr("platform.machine", lambda: "x86_64")
    with pytest.raises(ValueError, match=reason):
        ci_certify.main()
    assert not release.statuses


@pytest.mark.parametrize("outcome", ["success", "command failed", "tag moved"])
def test_1874_only_completed_and_revalidated_release_can_publish_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    release = ReleaseCheckout(tmp_path, monkeypatch)
    release.prepare_commands(outcome)
    if outcome == "success":
        ci_certify.main()
        assert release.events == ["tag", "pending", "tag after smoke", "success"]
        assert release.statuses[-1]["context"] == "local-ci/macos-arm64"
        assert release.statuses[-1]["description"].startswith(f"release {release.tag}:")
    elif outcome == "tag moved":
        with pytest.raises(ValueError, match="pushed release tag"):
            ci_certify.main()
        assert release.events == ["tag", "pending", "tag after smoke", "error"]
    else:
        with pytest.raises(CertificationTestFailure):
            ci_certify.main()
        assert release.events == ["tag", "pending", "failure"]


def test_1874_host_pytest_selection_cannot_hide_a_release_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k passing")
    (tmp_path / "test_release.py").write_text(
        "def test_passing(): pass\n\ndef test_failing(): assert False\n",
        encoding="utf-8",
    )
    with pytest.raises(CertificationTestFailure):
        run_layer(
            "macos-arm64",
            [[sys.executable, "-m", "pytest", "-p", "xdist", "test_release.py"]],
            "release-sha",
            0,
            clean_pytest_env=True,
        )


@pytest.mark.parametrize("source", ["assert False", "raise SystemExit(2)"])
def test_optional_certification_uses_fresh_test_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.chdir(tmp_path)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "ci_optional_tools.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "out = Path(sys.argv[sys.argv.index('--output') + 1])\n"
        "assert not (out / 'test_contamination.xml').exists()\n"
        + (
            "out.mkdir(parents=True, exist_ok=True)\n"
            "(out / 'test_contamination.xml').write_text("
            "'<testsuite><testcase><failure/></testcase></testsuite>')\n"
            if source == "assert False"
            else ""
        )
        + source, encoding="utf-8"
    )  # fmt: skip
    stale = Path("out/certify/optional/linux-x64/optional-0/test_contamination.xml")
    stale.parent.mkdir(parents=True)
    stale.write_text("<testsuite><testcase><failure/></testcase></testsuite>", encoding="utf-8")  # fmt: skip
    command = [
        "pixi",
        "run",
        "--no-install",
        "python",
        "scripts/ci_optional_tools.py",
        "--selection",
        '["tests/test_contamination.py"]',
    ]
    # Use the active test interpreter at the process boundary.
    run = subprocess.run

    def invoke(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        return run([sys.executable, *args[4:]], **kwargs)

    monkeypatch.setattr(subprocess, "run", invoke)
    with pytest.raises(subprocess.CalledProcessError) as caught:
        run_layer("linux-x64", [command], "optional", 1)
    assert isinstance(caught.value, CertificationTestFailure) == (
        source == "assert False"
    )


def test_certify_keeps_windows_test_paths_under_the_tool_path_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Windows, certify ran pytest under the worktree's
    out/certify/<sha>/<layer>/tmp-N, giving 277-character paths that samtools
    and bcftools could not open (120 false failures); CI's runners use the
    system temporary folder."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "test_where.py").write_text(
        "from pathlib import Path\n"
        "def test_where(tmp_path):\n"
        "    Path(\x27where.txt\x27).write_text(str(tmp_path))\n", encoding="utf-8"
    )  # fmt: skip
    sha = "a" * 40
    run_layer(
        "windows-x64",
        [
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "xdist",
                "-q",
                "-p",
                "no:cacheprovider",
                "test_where.py",
            ]
        ],
        sha,
        0,
    )
    where = Path((tmp_path / "where.txt").read_text(encoding="utf-8"))
    layer = tmp_path / "out" / "certify" / sha / "windows-x64"
    if sys.platform == "win32":
        temporary = Path(tempfile.gettempdir(), "wgse-certify").resolve()
        assert where.is_relative_to(temporary)
        assert not where.is_relative_to(tmp_path / "out")
    else:
        assert where.is_relative_to(layer / "tmp-0")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows installer check")
def test_certify_finds_the_windows_installer_without_current_directory_search() -> None:
    """cmd /c install_windows.bat failed ("not recognized") wherever
    NoDefaultCurrentDirectoryInExePath is set, as agent shells set it."""
    (installer,) = (
        command
        for command in platform_commands(
            "windows-x64", ["tests/test_ci_certify.py"], False
        )
        if command[0] == "cmd"
    )
    from wgsextract_cli.core.windows_arm64 import windows_native_machine

    root = Path(__file__).resolve().parents[1]
    environment = {**os.environ, "NoDefaultCurrentDirectoryInExePath": "1"}
    result = subprocess.run(
        installer, cwd=root, env=environment, capture_output=True, encoding="utf-8"
    )  # fmt: skip
    if windows_native_machine() == 0xAA64:
        assert result.returncode == 1
        assert "Native Windows ARM64 (win-arm64) is not yet qualified." in result.stdout
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Dry run only" in result.stdout


def test_2401_layer_command_env_strips_leaked_python_env_vars() -> None:
    """The certifier's test-run environment builder strips PYTHONPATH and other
    Python path/startup overrides without mutating the caller's environment."""
    leaked = {var: f"/trusted-main/{var.lower()}" for var in ISOLATED_PYTHON_ENV_VARS}
    base = {
        **leaked,
        "PATH": "/usr/bin",
        "HOME": "/home/tester",
        "PYTHONUTF8": "1",
        "PYTEST_ADDOPTS": "-k smoke",
        "PYTEST_PLUGINS": "host_plugin",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_XDIST_AUTO_NUM_WORKERS": "2",
    }
    snapshot = dict(base)

    child = layer_command_env(
        "linux-x64", ["pixi", "run", "--no-install", "pytest"], base_env=base
    )
    for var in ISOLATED_PYTHON_ENV_VARS:
        assert var not in child
    assert child["PATH"] == "/usr/bin"
    assert child["HOME"] == "/home/tester"
    assert child["PYTHONUTF8"] == "1"
    assert child["PYTEST_ADDOPTS"] == "-k smoke"
    assert base == snapshot

    clean_child = layer_command_env(
        "macos-arm64",
        ["pixi", "run", "--no-install", "pytest"],
        clean_pytest_env=True,
        base_env=base,
    )
    assert "PYTEST_ADDOPTS" not in clean_child
    assert "PYTEST_PLUGINS" not in clean_child
    assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD" not in clean_child
    assert clean_child["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "2"
    for var in ISOLATED_PYTHON_ENV_VARS:
        assert var not in clean_child


@pytest.mark.parametrize("stream_output", [False, True])
def test_2401_run_layer_isolates_pr_scripts_from_certifier_pythonpath(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream_output: bool,
) -> None:
    """Trusted certification launched with PYTHONPATH=<main> must not leak it
    into the PR's pytest run or child subprocesses."""
    main_checkout = tmp_path / "main-checkout"
    (main_checkout / "scripts").mkdir(parents=True)
    (main_checkout / "scripts" / "__init__.py").write_text("", encoding="utf-8")
    (main_checkout / "scripts" / "probe_mod.py").write_text(
        'ORIGIN = "main"\n', encoding="utf-8"
    )

    pr_checkout = tmp_path / "pr-checkout"
    (pr_checkout / "scripts").mkdir(parents=True)
    (pr_checkout / "scripts" / "__init__.py").write_text("", encoding="utf-8")
    (pr_checkout / "scripts" / "probe_mod.py").write_text(
        'ORIGIN = "pr"\n', encoding="utf-8"
    )
    (pr_checkout / "scripts" / "pr_runner.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "from scripts import probe_mod\n"
        "print(f'{probe_mod.ORIGIN}|{Path(probe_mod.__file__).resolve()}')\n",
        encoding="utf-8",
    )
    (pr_checkout / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\n', encoding="utf-8"
    )

    # Mirror tests/ci_routing_helpers.py: a staged namespace-package copy of
    # scripts/ (no __init__.py), which a leaked regular package on PYTHONPATH
    # would shadow even when the staged root is inserted at sys.path[0].
    staged = tmp_path / "staged"
    (staged / "scripts").mkdir(parents=True)
    (staged / "scripts" / "probe_mod.py").write_text(
        'ORIGIN = "staged"\n', encoding="utf-8"
    )
    (staged / "scripts" / "runner.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "from scripts import probe_mod\n"
        "print(f'{probe_mod.ORIGIN}|{Path(probe_mod.__file__).resolve()}')\n",
        encoding="utf-8",
    )

    expected_pr = (pr_checkout / "scripts" / "probe_mod.py").resolve()
    expected_staged = (staged / "scripts" / "probe_mod.py").resolve()
    (pr_checkout / "tests").mkdir()
    (pr_checkout / "tests" / "test_import_isolation.py").write_text(
        "import os\n"
        "import subprocess\n"
        "import sys\n"
        "from pathlib import Path\n"
        "from scripts import probe_mod\n\n"
        "def test_scripts_resolve_to_pr_checkout():\n"
        "    assert os.environ.get('PYTHONPATH') is None\n"
        "    assert os.environ.get('PYTHONSTARTUP') is None\n"
        "    assert probe_mod.ORIGIN == 'pr'\n"
        f"    assert Path(probe_mod.__file__).resolve() == Path({str(expected_pr)!r})\n"
        "    pr_out = subprocess.check_output(\n"
        f"        [sys.executable, {str((pr_checkout / 'scripts' / 'pr_runner.py').resolve())!r}],\n"
        "        text=True,\n"
        "        encoding='utf-8',\n"
        "    ).strip()\n"
        f"    assert pr_out == {f'pr|{expected_pr}'!r}\n"
        "    staged_out = subprocess.check_output(\n"
        f"        [sys.executable, {str((staged / 'scripts' / 'runner.py').resolve())!r}],\n"
        "        text=True,\n"
        "        encoding='utf-8',\n"
        "    ).strip()\n"
        f"    assert staged_out == {f'staged|{expected_staged}'!r}\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(pr_checkout)
    monkeypatch.setenv("PYTHONPATH", str(main_checkout))
    monkeypatch.setenv("PYTHONSTARTUP", str(main_checkout / "startup.py"))

    run_layer(
        "linux-x64",
        [
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "xdist",
                "-c",
                "pyproject.toml",
                "-p",
                "no:cacheprovider",
                "tests/test_import_isolation.py",
            ]
        ],
        "pythonpath-isolation",
        0,
        stream_output=stream_output,
    )
    # The trusted certifier's own environment stays intact.
    assert os.environ["PYTHONPATH"] == str(main_checkout)


def _init_certify_git_repo(tmp_path: Path) -> tuple[Path, Path, Any, Any]:
    head = tmp_path / "head"
    trusted = tmp_path / "trusted"
    head.mkdir()

    def git(*args: str, cwd: Path = head) -> str:
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=CI",
                "-c",
                "user.email=ci@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=cwd,
            text=True,
            encoding="utf-8",
        ).strip()

    def commit(
        root: Path,
        files: dict[str, str | None],
        message: str,
    ) -> str:
        for name, text in files.items():
            path = root / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        git("add", "-A", ".", cwd=root)
        git("commit", "-qm", message, cwd=root)
        return git("rev-parse", "HEAD", cwd=root)

    git("init", "-q")
    return head, trusted, git, commit


def test_2417_selection_names_only_tests_in_the_certified_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head, trusted, git, commit = _init_certify_git_repo(tmp_path)
    reader = "from wgsextract_cli import approvals\n"
    branched = commit(
        head,
        {
            "src/wgsextract_cli/__init__.py": "",
            "src/wgsextract_cli/approvals.py": "VALUE = 1\n",
            "tests/test_approvals.py": reader,
            "tests/test_edited.py": "def test_before():\n    assert True\n",
            "tests/test_unrelated.py": "def test_unrelated():\n    assert True\n",
        },
        "Branch point",
    )
    # Main gains a reader of the module after the PR branched; the trusted
    # certifier runs its scripts from a checkout of that newer main.
    git("worktree", "add", "-q", "-b", "newer-main", str(trusted), branched)
    main = commit(trusted, {"tests/test_approval_list.py": reader}, "Main adds test")
    sha = commit(
        head,
        {
            "src/wgsextract_cli/approvals.py": "VALUE = 2\n",
            "tests/test_edited.py": "def test_after():\n    assert True\n",
            "tests/test_added.py": "def test_added():\n    assert True\n",
        },
        "PR",
    )
    monkeypatch.chdir(head)
    mark_environments_present(head, "default", "dev", "vep-rs", "fastvep", "delly")

    expected = [
        "tests/test_added.py",
        "tests/test_approvals.py",
        "tests/test_edited.py",
    ]

    def select_from_checkout(
        paths: list[str], *, repository: Path = trusted, **options: Any
    ) -> list[str] | str:
        return select_tests(paths, repository=repository, **options)

    captured: list[list[str] | str] = []

    def capture_targets(
        _host: str, targets: list[str] | str, _smoke: bool, **_options: Any
    ) -> list[list[str]]:
        captured.append(targets)
        return []

    run = subprocess.run

    def local_subprocess(command: list[str], **options: Any) -> Any:
        if command[:2] in (["git", "fetch"], ["gh", "pr"]):
            return subprocess.CompletedProcess(command, 0)
        return run(command, **options)

    with monkeypatch.context() as cli:
        cli.setattr(sys, "argv", ["ci_certify", "--platform-only"])
        cli.setattr(ci_certify, "host_platform", lambda: "linux-x64")
        cli.setattr(
            ci_certify,
            "pr_head",
            lambda: ("owner/repo", {"base": {"sha": main}, "number": 123}, sha),
        )
        cli.setattr(ci_certify, "select_tests", select_from_checkout)
        cli.setattr(ci_certify, "platform_commands", capture_targets)
        cli.setattr(ci_certify, "publish_certification", lambda *_: ("", ""))
        cli.setattr(subprocess, "run", local_subprocess)
        ci_certify.main()

    assert captured == [expected]

    selected = ci_certify.head_selection(main, sha, "linux-x64")
    assert os.path.samefile(selected.repository, head)
    assert selected.paths == [
        "src/wgsextract_cli/approvals.py",
        "tests/test_added.py",
        "tests/test_edited.py",
    ]
    assert selected.affected == selected.platform_targets == expected
    assert ci_run_tests.test_targets(json.dumps(selected.platform_targets)) == expected
    assert "tests/test_approval_list.py" in select_tests(
        ["src/wgsextract_cli/approvals.py"], repository=trusted
    )
    assert select_tests(selected.paths, repository=trusted) == "all"


def test_2417_generic_commands_use_the_heads_policy_and_docs_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Build docs-only paths dynamically so test_inputs() does not record this
    # synthetic fixture as a real repository reader of those files.
    regen_script = "/".join(("scripts", "regen.py"))
    regen_test = "/".join(("tests", "test_regen.py"))
    newlines_test = "/".join(("tests", "test_text_newlines.py"))
    new_policy = "tests/test_ci_added_policy.py"
    old_policy = "tests/test_ci_removed_policy.py"
    remaining_policy = "tests/test_ci_remaining_policy.py"
    head, trusted, git, commit = _init_certify_git_repo(tmp_path)
    branched = commit(
        head,
        {
            regen_script: "VALUE = 1\n",
            regen_test: "def test_regen():\n    assert True\n",
            old_policy: "CI_POLICY = True\n",
            remaining_policy: "CI_POLICY = True\n",
        },
        "Branch point",
    )
    git("worktree", "add", "-q", "-b", "newer-main", str(trusted), branched)
    main = commit(
        trusted,
        {newlines_test: "def test_newlines():\n    assert True\n"},
        "Main adds declared docs test",
    )
    sha = commit(
        head,
        {
            regen_script: "VALUE = 2\n",
            old_policy: None,
            new_policy: "CI_POLICY = True\n",
        },
        "PR edits regen and replaces a CI test",
    )
    monkeypatch.chdir(head)

    selected = ci_certify.head_selection(main, sha, "linux-x64")
    commands = ci_certify.generic_commands(selected)
    pytest_targets = [
        target
        for command in commands
        if "pytest" in command
        for target in command[command.index("pytest") + 1 :]
    ]
    ruff_files = [
        command[command.index("--") + 1 :]
        for command in commands
        if "ruff" in command and "--" in command
    ]

    assert selected.cli is False
    assert selected.affected == sorted([new_policy, remaining_policy, regen_test])
    assert selected.platform_targets == []
    assert set(pytest_targets) == {new_policy, remaining_policy, regen_test}
    assert ruff_files
    assert all(
        regen_script in files and new_policy in files and old_policy not in files
        for files in ruff_files
    )


def test_2871_repeated_site_certification_uses_fresh_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head, _trusted, _git, commit = _init_certify_git_repo(tmp_path)
    page = "/".join(("site_src", "get.html"))
    base = commit(head, {page: "old"}, "Base")
    sha = commit(head, {page: "new"}, "Change site")
    monkeypatch.chdir(head)
    commands = ci_certify.generic_commands(
        ci_certify.head_selection(base, sha, "linux-x64")
    )
    build = next(cmd for cmd in commands if "scripts/build_site.py" in cmd)
    # Exercise the layer twice without requiring Pixi or Node in the fixture checkout.
    script = head / "scripts/build_site.py"
    script.parent.mkdir()
    script.write_text(
        "import argparse\n"
        "from pathlib import Path\n"
        "parser = argparse.ArgumentParser()\n"
        "parser.add_argument('--check', action='store_true', required=True)\n"
        "parser.add_argument('--output', type=Path, default=Path('site'))\n"
        "out = parser.parse_args().output\n"
        "assert not any(out.iterdir())\n"
        "(out / 'index.html').touch()\n",
        encoding="utf-8",
    )
    preview = head / "site"
    preview.mkdir()
    (preview / "existing.html").touch()
    command = [sys.executable, *build[build.index("python") + 1 :]]
    for _ in range(2):
        run_layer("generic", [command], sha, 1)
    assert (preview / "existing.html").is_file()
    assert len(list((head / "out/certify" / sha / "generic").glob("*/index.html"))) == 2


def test_2871_site_certification_requires_matching_installed_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head, _trusted, _git, commit = _init_certify_git_repo(tmp_path)
    # These synthetic checkout files aren't inputs from the real repository.
    page = "/".join(("site_src", "get.html"))
    base = commit(head, {page: "old"}, "Base")
    sha = commit(head, {page: "new"}, "Change site")
    monkeypatch.chdir(head)
    commands = ci_certify.generic_commands(
        ci_certify.head_selection(base, sha, "linux-x64")
    )
    build = next(i for i, cmd in enumerate(commands) if "scripts/build_site.py" in cmd)
    assert "validate_site_dependencies()" in commands[build - 1][-1]

    root = head / "/".join(("gui", "next"))
    root.mkdir(parents=True)
    vite = {"version": "8.4.1", "integrity": "sha512-locked"}
    locked = {
        "node_modules/vite": vite,
        "node_modules/other-platform": {"optional": True},
    }
    (root / "package-lock.json").write_text(
        json.dumps({"packages": locked}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="npm --prefix gui/next ci"):
        ci_certify_inputs.validate_site_dependencies()

    modules = root / "node_modules"
    (modules / "vite/dist/node").mkdir(parents=True)
    (modules / "vite/dist/node/index.js").touch()
    (modules / "vite/package.json").touch()
    installed = modules / ".package-lock.json"
    for change in ({"version": "8.4.0"}, {"integrity": "sha512-other"}, {}):
        installed.write_text(
            json.dumps({"packages": {"node_modules/vite": vite | change}}),
            encoding="utf-8",
        )
        if change:
            with pytest.raises(ValueError, match="stale gui/next/node_modules/vite"):
                ci_certify_inputs.validate_site_dependencies()
        else:
            ci_certify_inputs.validate_site_dependencies()


def test_2607_generic_certification_requires_node_prerequisites_and_no_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head, _trusted, _git, commit = _init_certify_git_repo(tmp_path)
    gui_script = "/".join(("scripts", "ci_bugfix_gui.py"))
    gui_lock = "/".join(("gui", "next", "package-lock.json"))
    red_green_test = "/".join(("tests", "test_ci_bugfix_red_green.py"))
    other_policy = "tests/test_ci_other_policy.py"
    base = commit(
        head,
        {
            gui_script: "VALUE = 1\n",
            red_green_test: (
                "import pytest\n"
                "from scripts import ci_bugfix_gui\n"
                "CI_POLICY = True\n"
                "def test_skipped_when_node_missing():\n"
                "    pytest.skip('missing gui/next/node_modules')\n"
            ),
            other_policy: "CI_POLICY = True\ndef test_ok():\n    assert True\n",
            gui_lock: json.dumps(
                {
                    "packages": {
                        "node_modules/typescript": {
                            "version": "5.9.3",
                            "integrity": "sha512-locked",
                        }
                    }
                }
            ),
        },
        "Base",
    )
    sha = commit(head, {gui_script: "VALUE = 2\n"}, "Change GUI replay")
    monkeypatch.chdir(head)

    selected = ci_certify.head_selection(base, sha, "linux-x64")
    commands = ci_certify.generic_commands(selected)
    prereq = [
        cmd
        for cmd in commands
        if "python" in cmd and "-c" in cmd and "typescript.js" in cmd[-1]
    ]
    assert len(prereq) == 1
    assert ["pixi", "run", "--no-install", "pytest", red_green_test] in commands

    # Without gui/next/node_modules, the prerequisite check fails closed and
    # publish_certification marks the layer uncertified (error), never success.
    posted: list[str] = []

    def post(_repo: str, _sha: str, _name: str, state: str, _desc: str) -> None:
        posted.append(state)

    with pytest.raises(subprocess.CalledProcessError) as caught:
        publish_certification(
            "owner/repo",
            sha,
            "generic",
            lambda: run_layer(
                "generic",
                [[sys.executable, "-c", prereq[0][-1]]],
                sha,
                1,
            ),
            post,
        )
    assert not isinstance(caught.value, CertificationTestFailure)
    assert posted == ["pending", "error"]

    # Even if pytest runs directly without the prerequisite check, any skip in
    # test_ci_bugfix_red_green.py fails closed via run_layer's no-skips guard.
    posted.clear()
    with pytest.raises(ValueError, match="no-skips"):
        publish_certification(
            "owner/repo",
            sha,
            "generic",
            lambda: run_layer(
                "generic",
                [[sys.executable, "-m", "pytest", "-p", "xdist", red_green_test]],
                sha,
                0,
            ),
            post,
        )
    assert posted == ["pending", "error"]


def test_2607_no_skips_guard_strips_pytest_addopts_and_requires_junit_xml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    red_green_test = "/".join(("tests", "test_ci_bugfix_red_green.py"))
    test_path = tmp_path / red_green_test
    test_path.parent.mkdir(parents=True)
    test_path.write_text(
        "import pytest\n"
        "def test_passing():\n"
        "    assert True\n"
        "def test_2607_skipped():\n"
        "    pytest.skip('missing node')\n",
        encoding="utf-8",
    )

    # Inherited PYTEST_ADDOPTS (--version or -k filter) cannot bypass execution
    # or hide skips in tests/test_ci_bugfix_red_green.py.
    for addopts in ("--version", "-k 'not 2607'"):
        monkeypatch.setenv("PYTEST_ADDOPTS", addopts)
        with pytest.raises(ValueError, match="no-skips"):
            run_layer(
                "generic",
                [[sys.executable, "-m", "pytest", "-p", "xdist", red_green_test]],
                "addopts-sha",
                0,
            )
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)

    # A command that exits 0 without producing a JUnit report must fail closed
    # instead of silently passing the no-skips guard.
    def exit_zero_without_xml(
        command: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", exit_zero_without_xml)
    posted: list[str] = []

    def post(_repo: str, _sha: str, _name: str, state: str, _desc: str) -> None:
        posted.append(state)

    with pytest.raises(ValueError, match="no JUnit report"):
        publish_certification(
            "owner/repo",
            "missing-xml-sha",
            "generic",
            lambda: run_layer(
                "generic",
                [["pixi", "run", "--no-install", "pytest", red_green_test]],
                "missing-xml-sha",
                1,
            ),
            post,
        )
    assert posted == ["pending", "error"]


@pytest.mark.parametrize("missing", ["bash", "pwsh", "both"])
def test_2820_windows_preflight_names_each_missing_shell_and_fix(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        ci_certify_inputs.shutil,
        "which",
        lambda name: None if missing in {name, "both"} else name,
    )

    def probes(args: list[str], **kwargs: Any) -> None:
        if args[0] in {"bash", "pwsh"}:
            kwargs["stdout"].write(b"msys" if args[0] == "bash" else b"7.6.1")

    monkeypatch.setattr(subprocess, "run", probes)
    with pytest.raises(ValueError) as caught:
        ci_certify_inputs.validate_host_prerequisites()
    message = str(caught.value)
    if missing in {"bash", "both"}:
        assert "native MSYS2/Cygwin bash" in message
        assert "Git for Windows" in message
        assert "PATH" in message
    if missing in {"pwsh", "both"}:
        assert "PowerShell 7.x (pwsh)" in message
        assert "install PowerShell 7" in message


@pytest.mark.parametrize("version", ["5.1.0", "8.0.0", "invalid"])
def test_2820_windows_preflight_rejects_non_7_pwsh(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ci_certify_inputs.shutil, "which", lambda name: name)

    def probes(args: list[str], **kwargs: Any) -> None:
        if args[0] in {"bash", "pwsh"}:
            kwargs["stdout"].write(("msys" if args[0] == "bash" else version).encode())

    monkeypatch.setattr(subprocess, "run", probes)
    with pytest.raises(ValueError, match="PowerShell 7.x"):
        ci_certify_inputs.validate_host_prerequisites()


@pytest.mark.parametrize(
    "version,shell_os", [("7.0.0", "msys"), ("7.6.11", "msys2"), ("7.6.11", "cygwin")]
)
def test_2820_prepared_windows_shells_and_offline_go_cache_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, version: str, shell_os: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ci_certify_inputs.shutil, "which", lambda name: name)

    def powershell_version(args: list[str], **kwargs: Any) -> str:
        if args[0] == "bash":
            # contract: bounded, noninteractive probe rejects Windows' WSL launcher.
            assert {"--noprofile", "--norc", "-c", 'printf %s "$OSTYPE"'} <= set(args)
            assert kwargs["timeout"] <= 10
            return shell_os + "\n"
        # contract: query the selected pwsh without profiles or interactive prompts.
        assert args[0] == "pwsh"
        assert {"-NoProfile", "-NonInteractive"} <= set(args)
        assert "$PSVersionTable.PSVersion.ToString()" in args
        assert kwargs["timeout"] > 0
        return version + "\n"

    def offline_modules(args: list[str], **kwargs: Any) -> None:
        # contract: use locked dev Go, no installation or network, in daemon/.
        assert args[0] == "pixi"
        assert {"--no-install", "--locked"} <= set(args)
        assert args[args.index("-e") + 1] == "dev"
        assert {"go", "list", "-mod=readonly", "-deps", "-test", "./..."} <= set(args)
        assert kwargs["cwd"] == tmp_path / "daemon"
        env = kwargs["env"]
        assert env["GOPROXY"] == "off"
        assert env["GONOPROXY"] == "none"
        assert env["GOSUMDB"] == "off"
        assert env["GOTOOLCHAIN"] == "local"
        assert env["GOFLAGS"] == "-mod=readonly"
        assert env["GOWORK"] == "off"
        assert kwargs["timeout"] > 0
        assert kwargs["check"] is True

    def probes(args: list[str], **kwargs: Any) -> None:
        # contract: every host probe closes stdin and avoids inherited pipes.
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stdout"] != subprocess.PIPE
        assert kwargs["stderr"] == subprocess.STDOUT
        if args[0] == "pixi":
            offline_modules(args, **kwargs)
        else:
            kwargs["stdout"].write(powershell_version(args, **kwargs).encode())

    monkeypatch.setattr(subprocess, "run", probes)
    ci_certify_inputs.validate_host_prerequisites()


@pytest.mark.parametrize("failure", ["missing-modules", "missing-pixi", "timeout"])
def test_2820_setup_refuses_offline_go_gap_before_downloading_wheels(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        sys,
        "argv",
        ["ci_certify_setup.py", "-e", "default", "-e", "dev", "-e", "delly"],
    )

    def fail_go(args: list[str], **kwargs: Any) -> None:
        if failure == "missing-pixi":
            raise FileNotFoundError("pixi")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, 120)
        raise subprocess.CalledProcessError(
            1, args, stderr="go-toml: module lookup disabled by GOPROXY=off"
        )

    def unexpected_wheel_download(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Setup downloaded wheels before reporting host prerequisites")

    monkeypatch.setattr(subprocess, "run", fail_go)
    monkeypatch.setattr(
        ci_certify_setup.urllib.request, "urlopen", unexpected_wheel_download
    )
    with pytest.raises(ValueError) as caught:
        ci_certify_setup.main()
    message = str(caught.value)
    assert "Offline daemon Go module cache" in message
    assert "pixi install --locked -e dev" in message
    assert "cd daemon; pixi run --no-install -e dev go mod download" in message
    if failure == "missing-modules":
        assert "go-toml" in message


def test_2820_generic_setup_does_not_require_native_prerequisites(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["ci_certify_setup.py", "-e", "default", "-e", "dev"]
    )
    prepared: list[str] = []

    def unexpected_probe(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Generic setup probed native host prerequisites")

    monkeypatch.setattr(
        ci_certify_setup, "validate_host_prerequisites", unexpected_probe
    )
    monkeypatch.setattr(ci_certify_setup, "locked_packages", lambda name: name)
    monkeypatch.setattr(ci_certify_setup, "prepare_wheels", prepared.append)
    monkeypatch.setattr(ci_certify_setup, "validate_environments", lambda names: None)
    ci_certify_setup.main()
    assert prepared == ["default", "dev"]


def test_2820_windows_shell_and_go_gaps_are_reported_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ci_certify_inputs.shutil, "which", lambda name: None)

    def missing_go(*args: Any, **kwargs: Any) -> None:
        raise FileNotFoundError("pixi")

    monkeypatch.setattr(subprocess, "run", missing_go)
    with pytest.raises(ValueError) as caught:
        ci_certify_inputs.validate_host_prerequisites()
    message = str(caught.value)
    assert "native MSYS2/Cygwin bash" in message
    assert "PowerShell 7.x (pwsh)" in message
    assert "Offline daemon Go module cache" in message


@pytest.mark.parametrize("bash_result", ["linux-gnu", "unknown", "failed", "timeout"])
def test_2820_windows_preflight_rejects_resolvable_wsl_or_broken_bash(
    monkeypatch: pytest.MonkeyPatch, bash_result: str
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ci_certify_inputs.shutil, "which", lambda name: name)

    def shell_probe(args: list[str], **kwargs: Any) -> str:
        if args[0] == "pwsh":
            return "7.6.11\n"
        if bash_result == "failed":
            raise subprocess.CalledProcessError(1, args, output="No WSL distribution")
        if bash_result == "timeout":
            raise subprocess.TimeoutExpired(args, 10)
        return bash_result + "\n"

    def probes(args: list[str], **kwargs: Any) -> None:
        if args[0] in {"bash", "pwsh"}:
            kwargs["stdout"].write(shell_probe(args, **kwargs).encode())

    monkeypatch.setattr(subprocess, "run", probes)
    with pytest.raises(ValueError) as caught:
        ci_certify_inputs.validate_host_prerequisites()
    assert "native MSYS2/Cygwin bash" in str(caught.value)
    assert "WSL launcher" in str(caught.value)
    assert "PATH" in str(caught.value)


def test_2820_simulated_release_controls_windows_prerequisite_shells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ReleaseCheckout(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    ci_certify_inputs.validate_host_prerequisites()


def test_2820_real_go_load_requires_cached_source_without_editing_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = Path(sys.prefix)
    go = next(
        (
            path
            for path in (
                prefix / "bin/go",
                prefix / "bin/go.exe",
                prefix / "Library/bin/go.exe",
            )
            if path.is_file()
        ),
        None,
    )
    if go is None:
        pytest.skip(
            "Locked environment Go unavailable; subprocess contract is covered separately"
        )
    go = go.resolve()
    monkeypatch.chdir(tmp_path)
    # Shell behavior is tested separately; this regression exercises real Go.
    monkeypatch.setattr(sys, "platform", "linux")
    daemon = tmp_path / "daemon"
    daemon.mkdir()
    module_text = "module example.org/prereq\n\ngo 1.20\n"
    proxy = tmp_path / "proxy/example.org/prereq/@v"
    proxy.mkdir(parents=True)
    (proxy / "v1.0.0.mod").write_text(module_text, encoding="utf-8")
    (proxy / "v1.0.0.info").write_text(
        '{"Version":"v1.0.0","Time":"2020-01-01T00:00:00Z"}', encoding="utf-8"
    )
    with zipfile.ZipFile(proxy / "v1.0.0.zip", "w") as archive:
        archive.writestr("example.org/prereq@v1.0.0/go.mod", module_text)
        archive.writestr(
            "example.org/prereq@v1.0.0/prereq.go", "package prereq\nconst Answer = 42\n"
        )
    (daemon / "go.mod").write_text(
        "module example.org/check\n\ngo 1.20\nrequire example.org/prereq v1.0.0\n",
        encoding="utf-8",
    )
    (daemon / "check_test.go").write_text(
        'package check\nimport ("testing"; "example.org/prereq")\nfunc TestAnswer(t *testing.T) { if prereq.Answer != 42 { t.Fatal("answer") } }\n',
        encoding="utf-8",
    )
    cache = tmp_path / "modules"
    env = {
        **os.environ,
        "GOMODCACHE": str(cache),
        "GOCACHE": str(tmp_path / "build-cache"),
        "GOPROXY": (tmp_path / "proxy").as_uri(),
        "GONOPROXY": "none",
        "GOSUMDB": "off",
        "GOTOOLCHAIN": "local",
        "GOWORK": "off",
        "GOFLAGS": "",
    }
    # Seed only from the tiny local file proxy; no external module downloads.
    subprocess.run(
        [str(go), "mod", "download", "example.org/prereq"],
        cwd=daemon,
        env=env,
        check=True,
        capture_output=True,
        timeout=60,
    )
    before = {path.name: path.read_bytes() for path in daemon.iterdir()}
    for key in ("GOMODCACHE", "GOCACHE"):
        monkeypatch.setenv(key, env[key])
    real_run = subprocess.run

    def locked_go_boundary(
        args: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[Any]:
        if args[0] == "pixi":
            # Replace activation only; run the production Go load and env unchanged.
            args = [str(go), *args[args.index("go") + 1 :]]
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", locked_go_boundary)
    ci_certify_inputs.validate_host_prerequisites()
    assert {path.name: path.read_bytes() for path in daemon.iterdir()} == before
    metadata_cache = tmp_path / "metadata-only"
    metadata = metadata_cache / "cache/download/example.org/prereq/@v"
    metadata.mkdir(parents=True)
    for suffix in ("mod", "info"):
        shutil.copyfile(proxy / f"v1.0.0.{suffix}", metadata / f"v1.0.0.{suffix}")
    monkeypatch.setenv("GOMODCACHE", str(metadata_cache))
    with pytest.raises(ValueError, match="Offline daemon Go module cache"):
        ci_certify_inputs.validate_host_prerequisites()
    assert {path.name: path.read_bytes() for path in daemon.iterdir()} == before


def test_2820_host_probe_timeout_does_not_wait_for_descendant_output_handle(
    tmp_path: Path,
) -> None:
    release = tmp_path / "release-child"
    child_started = tmp_path / "child.pid"
    child_done = tmp_path / "child.done"
    child = (
        "import pathlib, time; "
        f"release = pathlib.Path({str(release)!r}); "
        "deadline = time.monotonic() + 10\n"
        "while not release.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        f"pathlib.Path({str(child_done)!r}).touch()\n"
    )
    launcher = (
        "import pathlib, subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', {child!r}], "
        "stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr)\n"
        f"pathlib.Path({str(child_started)!r}).write_text(str(child.pid))\n"
        "time.sleep(30)\n"
    )
    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            ci_certify_inputs.run_host_probe(
                [sys.executable, "-c", launcher], timeout=1.5
            )
        elapsed = time.monotonic() - started
        assert child_started.is_file(), "Launcher must start an output-holding child"
        assert not child_done.exists(), "Probe must return while child holds output"
        assert elapsed < 4, f"Timeout waited for inherited output: {elapsed:.2f}s"
    finally:
        release.touch()


@pytest.mark.parametrize("exit_code", [0, 3])
def test_2820_host_probe_captures_output_and_closes_stdin(exit_code: int) -> None:
    command = [
        sys.executable,
        "-c",
        "import sys; assert sys.stdin.read() == ''; "
        "print('stdout'); print('stderr', file=sys.stderr); "
        f"sys.exit({exit_code})",
    ]
    # contract: The shared timeout is an outer safety bound, not a startup-speed
    # assertion; this test checks stdin EOF and captured output on loaded runners.
    if exit_code:
        with pytest.raises(subprocess.CalledProcessError) as caught:
            ci_certify_inputs.run_host_probe(
                command, timeout=DEFAULT_TEST_TIMEOUT_SECONDS
            )
        output = caught.value.stderr
        assert caught.value.returncode == exit_code
    else:
        output = ci_certify_inputs.run_host_probe(
            command, timeout=DEFAULT_TEST_TIMEOUT_SECONDS
        )
    assert "stdout" in output
    assert "stderr" in output


@pytest.mark.parametrize("workers", [None, 2])
def test_2977_certification_worker_default_is_resolved_on_execution_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: int | None
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    (tmp_path / "test_count.py").write_text(
        "def test_count(request):\n"
        "    assert request.config.workerinput['workercount'] <= 4\n",
        encoding="utf-8",
    )
    _, log = run_layer(
        "generic",
        [[sys.executable, "-m", "pytest", "-p", "xdist", "-q", "test_count.py"]],
        "memory-workers",
        workers,
    )
    text = Path(log).read_text(encoding="utf-8")
    # Contract: omitted --workers delegates to pytest on the execution host;
    # an explicit number is never silently capped.
    if workers is None:
        assert '"logical", "--maxprocesses", "4"' in text
    else:
        assert '"-n", "2"' in text and '"--maxprocesses"' not in text


@pytest.mark.parametrize(
    ("options", "workers", "environment", "expected"),
    [
        ([], None, "8", 8),
        ([], 2, "8", 2),
        (["-n", "1"], 2, "8", 1),
        (["--maxprocesses=1"], 2, "8", 1),
    ],
)
def test_2977_certifier_worker_precedence_is_attested_in_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    options: list[str],
    workers: int | None,
    environment: str,
    expected: int,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("COMPUTE_LEASE_CORES", raising=False)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", environment)
    (tmp_path / "conftest.py").write_text(
        "from tests.conftest import pytest_configure, pytest_unconfigure, pytest_xdist_auto_num_workers\n",
        encoding="utf-8",
    )
    (tmp_path / "test_count.py").write_text(
        "def test_count(request):\n"
        f"    assert request.config.workerinput['workercount'] == {expected}\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[1]
    imports = " ".join(shlex.quote(str(path)) for path in (root, root / "src"))
    (tmp_path / "pytest.ini").write_text(
        f"[pytest]\npythonpath = {imports}\n", encoding="utf-8"
    )
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "xdist",
        "-q",
        *options,
        "test_count.py",
    ]
    summary, log = run_layer("generic", [command], "precedence", workers)
    text = Path(log).read_text(encoding="utf-8")
    assert f"pytest workers: {expected} " in text
    assert summary.endswith(hashlib.sha256(Path(log).read_bytes()).hexdigest())


def test_2977_pytest_addopts_and_explicit_maximum_precede_certificate_defaults() -> (
    None
):
    env = {
        "PYTEST_ADDOPTS": "-n 8 --maxprocesses=2",
        "PYTEST_XDIST_AUTO_NUM_WORKERS": "5",
    }
    assert ci_certify.pytest_worker_options([], 3, env) == [
        "-n",
        "8",
        "--maxprocesses",
        "2",
    ]
    assert ci_certify.pytest_worker_options(["--maxprocesses", "2"], None, {}) == [
        "-n",
        "logical",
        "--maxprocesses",
        "2",
    ]


@pytest.mark.parametrize(
    ("addopts", "expected"),
    [
        ("-n 2", 2),
        ("-n2", 2),
        ("--numprocesses=2", 2),
        ("-n2 --maxprocesses=3", 2),
        ("--maxprocesses 1", 1),
    ],
)
def test_2977_addopts_worker_options_survive_the_task_logical_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, addopts: str, expected: int
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTEST_ADDOPTS", addopts)
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "8")
    root = Path(__file__).resolve().parents[1]
    imports = " ".join(shlex.quote(str(path)) for path in (root, root / "src"))
    (tmp_path / "pytest.ini").write_text(
        f"[pytest]\npythonpath = {imports}\n", encoding="utf-8"
    )
    (tmp_path / "conftest.py").write_text(
        "from tests.conftest import pytest_configure, pytest_unconfigure, pytest_xdist_auto_num_workers\n",
        encoding="utf-8",
    )
    (tmp_path / "test_count.py").write_text(
        "def test_count(request):\n"
        f"    assert request.config.workerinput['workercount'] == {expected}\n",
        encoding="utf-8",
    )
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "xdist",
        "-q",
        "-n",
        "logical",
        "test_count.py",
    ]
    summary, log = run_layer("generic", [command], "addopts-precedence", 3)
    assert f"pytest workers: {expected} " in Path(log).read_text(encoding="utf-8")
    assert summary.endswith(hashlib.sha256(Path(log).read_bytes()).hexdigest())


def test_reference_cli_rejects_unknown_arguments():
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "scripts.ci_certify_inputs", "--refrence"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "--reference" in result.stderr


def test_verified_download_uses_private_partial(tmp_path, monkeypatch):
    import hashlib
    import io

    from scripts import ci_certify_setup as setup

    payload = b"verified wheel"
    target = tmp_path / "wheel.whl"
    shared = tmp_path / "wheel.whl.part"
    shared.write_bytes(b"other publisher")
    monkeypatch.setattr(
        setup.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(payload)
    )
    setup.fetch_verified(
        "https://example.invalid/wheel", target, hashlib.sha256(payload).hexdigest()
    )
    assert target.read_bytes() == payload
    assert shared.read_bytes() == b"other publisher"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["wheel.whl", "wheel.whl.part"]


def test_windows_layer_removes_external_pytest_leaf(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from scripts import ci_certify

    monkeypatch.chdir(tmp_path)
    leaf = tmp_path / "external"
    leaf.mkdir()
    monkeypatch.setattr(ci_certify, "pytest_basetemp", lambda *args: leaf)
    monkeypatch.setattr(ci_certify, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ci_certify.subprocess, "run", lambda *args, **kwargs: None)
    ci_certify.run_layer("generic", [["python", "-m", "pytest"]], "a" * 40, 1)
    assert not leaf.exists()


@pytest.mark.parametrize("failed", [False, True])
def test_windows_cleanup_failure_does_not_replace_layer_result(
    tmp_path, monkeypatch, failed
):
    import subprocess
    from types import SimpleNamespace

    from scripts import ci_certify

    monkeypatch.chdir(tmp_path)
    leaf = tmp_path / "external"
    leaf.mkdir()
    (leaf / "readonly").write_text("data")
    (leaf / "readonly").chmod(0o400)
    monkeypatch.setattr(ci_certify, "pytest_basetemp", lambda *args: leaf)
    monkeypatch.setattr(ci_certify, "sys", SimpleNamespace(platform="win32"))

    def run(*args, **kwargs):
        if failed:
            xml = next(
                part.split("=", 1)[1]
                for part in args[0]
                if part.startswith("--junitxml=")
            )
            Path(xml).write_text(
                "<testsuite><testcase><failure/></testcase></testsuite>",
                encoding="utf-8",
            )
            raise subprocess.CalledProcessError(1, args[0])

    monkeypatch.setattr(ci_certify.subprocess, "run", run)

    def cleanup(path, **kwargs):
        raise PermissionError("still open")

    monkeypatch.setattr(ci_certify.shutil, "rmtree", cleanup)
    if failed:
        with pytest.raises(ci_certify.CertificationTestFailure):
            ci_certify.run_layer("generic", [["python", "-m", "pytest"]], "a" * 40, 1)
    else:
        ci_certify.run_layer("generic", [["python", "-m", "pytest"]], "a" * 40, 1)
    assert (
        "still open"
        in (tmp_path / "out/certify" / ("a" * 40) / "generic/run.log").read_text()
    )


def test_windows_cleanup_removes_readonly_files(tmp_path, monkeypatch):
    import stat
    from types import SimpleNamespace

    from scripts import ci_certify

    monkeypatch.chdir(tmp_path)
    leaf = tmp_path / "external"
    leaf.mkdir()
    readonly = leaf / "readonly"
    readonly.write_text("git object")
    readonly.chmod(stat.S_IREAD)
    monkeypatch.setattr(ci_certify, "pytest_basetemp", lambda *args: leaf)
    monkeypatch.setattr(ci_certify, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ci_certify.subprocess, "run", lambda *args, **kwargs: None)
    try:
        ci_certify.run_layer("generic", [["python", "-m", "pytest"]], "a" * 40, 1)
        assert not leaf.exists()
    finally:
        if readonly.exists():
            readonly.chmod(stat.S_IWRITE)
