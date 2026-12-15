"""Regression tests for #2292 Phase 3 hosted CI runner-minute optimizations."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts import check_remote_resources, ci_optional_tools, ci_typecheck_platforms
from tests.test_github_actions_policy import matches_workflow_condition

CI_POLICY = True
ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
ACTIONS = ROOT / ".github" / "actions"


def test_2292_p3_typecheck_platforms_runs_all_three_and_propagates_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        platform = cmd[cmd.index("--platform") + 1]
        code = 1 if platform == "win32" else 0
        stdout = "win32 type error\n" if code else f"Success ({platform})\n"
        return subprocess.CompletedProcess(cmd, code, stdout=stdout, stderr="")

    monkeypatch.setattr(ci_typecheck_platforms.subprocess, "run", fake_run)
    exit_code = ci_typecheck_platforms.main([])
    assert exit_code == 1
    assert len(calls) == 3
    seen_platforms = [cmd[cmd.index("--platform") + 1] for cmd in calls]
    assert seen_platforms == ["linux", "darwin", "win32"]
    assert all(cmd[:3] == [sys.executable, "-m", "mypy"] for cmd in calls)
    win32_cmd = calls[2]
    assert "--exclude" in win32_cmd
    captured = capsys.readouterr().out
    assert "Success (linux)" in captured
    assert "Success (darwin)" in captured
    assert "win32 type error" in captured


def test_2292_p3_ubuntu_lint_mypy_cache_is_main_only_writer() -> None:
    ubuntu = (WORKFLOWS / "ubuntu_ci.yml").read_text(encoding="utf-8")
    lint = ubuntu.split("\n  lint:\n", 1)[1].split("\n  test-ubuntu:\n", 1)[0]
    assert "path: .mypy_cache" in lint
    save_block = lint.split("- name: Save mypy cache from main", 1)[1]
    condition = save_block.split("if:", 1)[1].splitlines()[0].strip()
    assert matches_workflow_condition(
        condition,
        {"github.ref": "refs/heads/main", "github.event_name": "schedule"},
    )
    assert not matches_workflow_condition(
        condition,
        {"github.ref": "refs/pull/123/merge", "github.event_name": "pull_request"},
    )
    assert not matches_workflow_condition(
        condition,
        {"github.ref": "refs/heads/main", "github.event_name": "pull_request_target"},
    )


def test_2292_p3_setup_wgsextractd_cache_key_and_trust_boundary() -> None:
    action = (ACTIONS / "setup-wgsextractd" / "action.yml").read_text(encoding="utf-8")
    assert "hashFiles('daemon/**')" in action
    assert "runner.os" in action and "runner.arch" in action
    assert "uses: ./.github/actions/setup-gui" in action
    assert "actions/setup-go" not in action
    assert "inputs.require-go == 'true'" in action
    save_block = action.split("- name: Save wgsextractd binary from main", 1)[1]
    condition = (
        save_block.split("if:", 1)[1].split("uses:", 1)[0].replace(">-", "").strip()
    )
    for ref, event, writer, hit, expected in (
        ("refs/heads/main", "schedule", "true", "false", True),
        ("refs/heads/main", "schedule", "true", "true", False),
        ("refs/heads/main", "schedule", "false", "false", False),
        ("refs/pull/99/merge", "pull_request", "true", "false", False),
        ("refs/heads/main", "pull_request", "true", "false", False),
        ("refs/heads/main", "pull_request_target", "true", "false", False),
        ("refs/heads/topic/foo", "push", "true", "false", False),
    ):
        assert (
            matches_workflow_condition(
                condition,
                {
                    "inputs.writer": writer,
                    "github.ref": ref,
                    "github.event_name": event,
                    "steps.restore.outputs.cache-hit": hit,
                },
            )
            is expected
        )


def test_2292_p3_queue_smoke_and_os_tests_wire_cached_daemon_and_parallelism() -> None:
    pr = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
    queue = pr.split("\n  queue-smoke:\n", 1)[1].split("\n  #", 1)[0]
    assert "uses: ./.github/actions/setup-wgsextractd" in queue
    assert "tests/test_policy_core.py" in queue
    assert '"-n", "logical"' in queue
    assert '"-n", "2"' not in queue

    os_tests = (WORKFLOWS / "os_tests.yml").read_text(encoding="utf-8")
    assert "uses: ./.github/actions/setup-wgsextractd" in os_tests
    assert "writer: ${{ strategy.job-index == 0 }}" in os_tests
    assert "tests/test_policy_core.py" in os_tests
    assert "test-e2e-fake -n logical --dist load" in os_tests


def test_2292_p3_gui_dev_setup_uses_trusted_rust_cache_after_bootstrap() -> None:
    text = (WORKFLOWS / "gui-dev-setup.yml").read_text(encoding="utf-8")
    assert "uses: ./.github/actions/rust-cache" in text
    assert "uses: actions/cache" not in text
    bootstrap_pos = text.index("Bootstrap with system-only PATH")
    cache_pos = text.index("uses: ./.github/actions/rust-cache")
    compile_pos = text.index("Compile the real desktop shell")
    assert bootstrap_pos < cache_pos < compile_pos


def test_2292_p3_optional_tools_runs_directly_and_reports_any_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invocations: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        invocations.append(cmd)
        junit = Path(
            next(a for a in cmd if a.startswith("--junitxml=")).split("=", 1)[1]
        )
        junit.write_text(
            '<testsuites><testsuite><testcase name="ok"/></testsuite></testsuites>',
            encoding="utf-8",
        )
        code = 1 if "tests/test_vcf_callers.py" in cmd else 0
        return subprocess.CompletedProcess(cmd, code, stdout="ran\n", stderr="")

    monkeypatch.setattr(
        "wgsextract_cli.core.dependencies.get_tool_path", lambda tool: f"/bin/{tool}"
    )
    monkeypatch.setattr(ci_optional_tools.subprocess, "run", fake_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "optional-tools",
            "--selection",
            '["tests/test_contamination.py", "tests/test_vcf_callers.py"]',
            "--output",
            str(tmp_path),
        ],
    )
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        ci_optional_tools.main()
    assert exc_info.value.returncode == 1
    assert len(invocations) == 2
    assert all(cmd[:3] == [sys.executable, "-m", "pytest"] for cmd in invocations)


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["src/wgsextract_cli/core/gene_lists.py"], False),
        (["src/wgsextract_cli/assets/report/gene_lists.json"], False),
        (["src/wgsextract_cli/core/annotation_resources.py", "README.md"], False),
        (
            ["src/wgsextract_cli/core/pharmgkb.py", "tests/test_remote_downloads.py"],
            False,
        ),
        (["src/wgsextract_cli/commands/microarray.py"], True),
        (["src/wgsextract_cli/core/microarray/calling.py"], True),
        (["src/wgsextract_cli/core/gene_lists.py", "pixi.toml"], True),
        (["src/wgsextract_cli/assets/reference/seed_genomes.csv"], True),
        (["src/wgsextract_cli/assets/resource_mirrors.json"], True),
        (["src/wgsextract_cli/core/constants.py"], True),
        (["src/wgsextract_cli/core/mini_genome.py"], True),
        ([".github/workflows/remote_resources.yml"], True),
        (["scripts/check_remote_resources.py"], True),
        (["src/wgsextract_cli/core/brand_new_module.py"], True),
    ],
)
def test_2292_p3_remote_chip_benchmark_selection_fails_open(
    paths: list[str], expected: bool
) -> None:
    assert check_remote_resources.chip_benchmark_needed(paths) is expected
    wf = (WORKFLOWS / "remote_resources.yml").read_text(encoding="utf-8")
    assert "--chip-benchmark-base" in wf
    assert "if: github.event_name != 'pull_request'" in wf


def test_2292_p3_test_install_sh_streams_archive_without_per_file_copy_loop() -> None:
    script = ROOT / "scripts" / "test_install_sh.sh"
    text = script.read_text(encoding="utf-8")
    assert "tarfile.open" in text
    assert "cp -pP" not in text
    result = subprocess.run(
        ["sh", "-n", str(script)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
