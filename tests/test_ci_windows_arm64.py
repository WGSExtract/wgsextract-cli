"""Native Windows ARM64 suite: package reuse, test selection and its evidence."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.ci_windows_arm64 import (
    PACKAGE_INPUTS,
    ROOT,
    find_packages,
    package_artifact,
    pytest_command,
    receipt,
)

CI_POLICY = True
WORKFLOWS = ROOT / ".github/workflows"


@pytest.fixture
def package_checkout(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    recipe = root / "packaging/windows-arm64/recipes/bwa/recipe.yaml"
    recipe.parent.mkdir(parents=True)
    recipe.write_text("build: 0\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    commit(root)
    return root


def commit(root: Path) -> None:
    identity = ["-c", "user.name=CI", "-c", "user.email=ci@example.invalid"]
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(
        ["git", *identity, "-c", "commit.gpgsign=false", "commit", "-qm", "change"],
        cwd=root,
        check=True,
    )


@pytest.mark.parametrize(
    ("path", "rebuilds"),
    [
        ("packaging/windows-arm64/recipes/bwa/build.ps1", True),
        ("packaging/windows/compat/getopt.h", True),
        ("src/wgsextract_cli/core/windows_arm64.py", True),
        # The bwa-mem2 and bwa-mem3 recipes run it.
        ("native/tests/test_mem2_contig_start.py", True),
        # packaging/windows/windows_manifest.py imports it.
        ("src/wgsextract_cli/core/windows_native_paths.py", True),
        ("packaging/windows-arm64/README.md", False),
        ("packaging/windows-arm64/python313-dev-wheels.txt", False),
        ("src/wgsextract_cli/core/config.py", False),
    ],
)
def test_2952_packages_are_reused_until_a_build_input_changes(
    package_checkout: Path, path: str, rebuilds: bool
) -> None:
    before = package_artifact(package_checkout)
    changed = package_checkout / path
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.write_text("changed\n", encoding="utf-8")
    commit(package_checkout)
    assert (package_artifact(package_checkout) != before) is rebuilds


def test_2952_package_inputs_exist() -> None:
    assert not [path for path in PACKAGE_INPUTS if not (ROOT / path).exists()]


def artifact(run: int, **changes: Any) -> dict[str, Any]:
    source = {"id": run, "repository_id": 1, "head_repository_id": 1}
    source.update({key: changes.pop(key) for key in source.keys() & changes.keys()})
    return {"name": "packages", "expired": False, "workflow_run": source, **changes}


def test_2952_only_live_packages_from_this_repository_are_reused() -> None:
    listed = [
        artifact(3),
        artifact(7),
        artifact(8, expired=True),
        artifact(9, head_repository_id=2),
        artifact(10, name="packages-other"),
        artifact(11, workflow_run=None),
    ]
    requested = []

    def api(path: str) -> bytes:
        requested.append(path)
        return json.dumps({"artifacts": listed}).encode()

    assert find_packages("owner/repo", "packages", api) == 7
    assert requested[0].startswith("repos/owner/repo/actions/artifacts?name=packages&")
    del listed[:2]
    assert find_packages("owner/repo", "packages", api) is None


def test_2952_suite_keeps_the_shared_task_options_and_exclusions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr("sys.executable", "native-python")
    command = pytest_command("all")
    assert command is not None
    assert command[:3] == ["native-python", "-m", "pytest"]
    assert "--junitxml=out/pytest.xml" in command
    assert "--ignore=tests/test_e2e_full_genome.py" in command
    selected = pytest_command('["tests/test_ci_windows_arm64.py"]')
    assert selected == [*command, "tests/test_ci_windows_arm64.py"]
    assert pytest_command('["tests/test_e2e_full_genome.py"]') is None
    with pytest.raises(ValueError, match="existing repository test files"):
        pytest_command('["tests/test_missing_2952.py"]')


def write_evidence(tmp_path: Path, *, machine: str, passed: bool) -> list[Path]:
    junit = tmp_path / "pytest.xml"
    passing = '<testcase classname="tests.test_a" name="test_ok"/>' if passed else ""
    junit.write_text(
        f"<testsuites><testsuite>{passing}"
        '<testcase classname="tests.test_a" name="test_x64">'
        '<skipped message="needs&#10;x64 | GKL"/></testcase>'
        '<testcase classname="tests.test_b" name="test_plain"><skipped/></testcase>'
        '<testcase classname="tests.test_b" name="test_bad"><failure/></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    audit = tmp_path / "architecture.json"
    files = [
        {"path": "python.exe", "machine": "AA64"},
        {"path": "x", "machine": machine},
    ]
    # PowerShell writes a byte order mark.
    audit.write_text(json.dumps({"files": files, "failures": []}), encoding="utf-8-sig")
    return [junit, audit, tmp_path / "receipt.json", tmp_path / "summary.md"]


def test_2952_receipt_lists_every_skip_with_its_reason(tmp_path: Path) -> None:
    paths = write_evidence(tmp_path, machine="AA64", passed=True)
    receipt(*paths)
    record = json.loads(paths[2].read_text(encoding="utf-8"))
    assert record["counts"] == {"passed": 1, "skipped": 2, "failure": 1}
    assert record["pe_machines"] == {"AA64": 2}
    assert record["skips"] == [
        {"test": "tests.test_a::test_x64", "reason": "needs x64 | GKL"},
        {"test": "tests.test_b::test_plain", "reason": "no reason given"},
    ]
    assert "| 1 | needs x64   GKL |" in paths[3].read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("machine", "passed", "refusal"),
    [("8664", True, "not ARM64"), ("AA64", False, "No test passed")],
)
def test_2952_emulated_programs_or_an_empty_run_are_not_evidence(
    tmp_path: Path, machine: str, passed: bool, refusal: str
) -> None:
    with pytest.raises(SystemExit, match=refusal):
        receipt(*write_evidence(tmp_path, machine=machine, passed=passed))


def test_2952_full_suite_only_uses_packages_that_passed_qualification() -> None:
    jobs = yaml.safe_load(
        (WORKFLOWS / "windows_arm64.yml").read_text(encoding="utf-8")
    )["jobs"]
    steps = jobs["pipeline"]["steps"]
    published = "${{ needs.changes.outputs.packages }}"
    # The last step, without a condition, so any failed check withholds it.
    assert steps[-1]["with"]["name"] == published
    assert "if" not in steps[-1]
    suite = jobs["full-suite"]
    assert suite["with"]["packages"] == published
    assert suite["needs"] == ["changes", "pipeline"]
    assert "needs.pipeline.result == 'success'" in suite["if"]
    assert "needs.changes.outputs.full_suite == 'true'" in suite["if"]
    # A bwa-mem3 build alone (#3073) is not a package set, and must still build
    # when the full suite's packages already exist.
    assert "!inputs.bwa_mem3_only" in jobs["pipeline"]["if"].split(" && ")
    route = next(s for s in jobs["changes"]["steps"] if s.get("id") == "diff")
    assert route["env"]["FULL_SUITE"].startswith("${{ !inputs.bwa_mem3_only && (")
    assert jobs["changes"]["outputs"]["full_suite"] == route["env"]["FULL_SUITE"]
