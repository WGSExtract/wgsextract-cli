"""Exercise the locked offline workflow audit used by CI and pre-commit."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

CI_POLICY = True
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def zizmor() -> str:
    binary = shutil.which("zizmor")
    if binary is None:
        pytest.skip("requires the locked Pixi lint toolchain")
    return binary


def test_2843_zizmor_task_audits_repository_offline(zizmor: str) -> None:
    manifest = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))
    task = manifest["feature"]["lint"]["tasks"]["zizmor"]
    argv = shlex.split(task)
    assert "--offline" in argv
    result = subprocess.run(
        [zizmor, *argv[1:]], cwd=ROOT, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_2843_zizmor_narrow_ignore_does_not_hide_template_injection(
    zizmor: str, tmp_path: Path
) -> None:
    workflow = tmp_path / "workflow.yml"
    source = (
        "on: pull_request\n"
        "permissions: {}\n"
        "jobs:\n"
        "  audit:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - shell: cmd # zizmor: ignore[misfeature] -- Exercise a single-command cmd step.\n"
        "        run: echo ok\n"
        "      - run: echo ${{ github.event.pull_request.title }}\n"
    )
    workflow.write_text(source, encoding="utf-8")

    def audit() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [zizmor, "--offline", "--format", "json", str(workflow)],
            capture_output=True,
            text=True,
            timeout=30,
        )

    unsafe = audit()
    assert unsafe.returncode != 0
    findings = json.loads(unsafe.stdout)
    assert any(
        finding["ident"] == "template-injection" and not finding["ignored"]
        for finding in findings
    )
    assert not any(finding["ident"] == "misfeature" for finding in findings)
    unignored = subprocess.run(
        [zizmor, "--offline", "--no-ignores", "--format", "json", str(workflow)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert any(
        finding["ident"] == "misfeature" for finding in json.loads(unignored.stdout)
    )
    workflow.write_text(
        source.replace(
            "      - run: echo ${{ github.event.pull_request.title }}\n",
            "      - env:\n"
            "          TITLE: ${{ github.event.pull_request.title }}\n"
            '        run: echo "$TITLE"\n',
        ),
        encoding="utf-8",
    )
    safe = audit()
    assert safe.returncode == 0, safe.stdout + safe.stderr


def test_2843_ci_and_hook_run_same_locked_zizmor_task() -> None:
    ubuntu = yaml.safe_load(
        (ROOT / ".github/workflows/ubuntu_ci.yml").read_text(encoding="utf-8")
    )
    commands = [
        line.strip()
        for step in ubuntu["jobs"]["lint"]["steps"]
        for line in step.get("run", "").splitlines()
    ]
    config = yaml.safe_load(
        (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    hook = next(
        hook
        for repo in config["repos"]
        for hook in repo.get("hooks", [])
        if hook["id"] == "zizmor"
    )
    runner, launcher, environment, task = shlex.split(hook["entry"])
    assert (runner, launcher) == ("python", "scripts/run_pixi_hook.py")
    assert f"pixi run --locked -e {environment} {task}" in commands
    assert hook["pass_filenames"] is False
    assert re.search(hook["files"], ".github/zizmor.yml")
    manifest = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))
    lint_task = manifest["feature"]["dev"]["tasks"]["lint"]
    assert {"task": "zizmor", "environment": "dev"} in lint_task["depends-on"]
    assert "zizmor" not in shlex.split(lint_task["cmd"])


def test_2843_self_repository_config_only_disables_that_audit(
    zizmor: str, tmp_path: Path
) -> None:
    workflow = tmp_path / "workflow.yml"
    workflow.write_text(
        "on: pull_request\n"
        "permissions: {}\n"
        "jobs:\n"
        "  audit:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - uses: ./.github/actions/example\n"
        "      - run: echo ${{ github.event.pull_request.title }}\n",
        encoding="utf-8",
    )
    for config_args, expect_self_repository in [
        (["--config", str(ROOT / ".github/zizmor.yml")], False),
        (["--no-config"], True),
    ]:
        result = subprocess.run(
            [zizmor, "--offline", "--format", "json", *config_args, str(workflow)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode != 0
        findings = json.loads(result.stdout)
        assert any(
            finding["ident"] == "template-injection" and not finding["ignored"]
            for finding in findings
        )
        assert (
            any(finding["ident"] == "self-repository" for finding in findings)
            is expect_self_repository
        )


@pytest.mark.parametrize("days", [1, 2, 3, 4])
def test_2843_dependabot_cooldown_config_enforces_three_days(
    zizmor: str, tmp_path: Path, days: int
) -> None:
    dependabot = tmp_path / ".github/dependabot.yml"
    dependabot.parent.mkdir()
    dependabot.write_text(
        "version: 2\n"
        "updates:\n"
        "  - package-ecosystem: pip\n"
        "    directory: /\n"
        "    schedule:\n"
        "      interval: weekly\n"
        f"    cooldown:\n      default-days: {days}\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            zizmor,
            "--offline",
            "--config",
            str(ROOT / ".github/zizmor.yml"),
            "--format",
            "json",
            str(dependabot),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    findings = json.loads(result.stdout)
    insufficient = days < 3
    assert (
        any(
            finding["ident"] == "dependabot-cooldown" and not finding["ignored"]
            for finding in findings
        )
        is insufficient
    )
    assert (result.returncode == 0) is (not insufficient), result.stdout + result.stderr
