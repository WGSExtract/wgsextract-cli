"""Regression tests for #2292 Phase 3 hosted CI runner-minute optimizations."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from scripts import (
    check_remote_resources,
    ci_capacity_macos,
    ci_optional_tools,
    ci_typecheck_platforms,
)

CI_POLICY = True
ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
ACTIONS = ROOT / ".github" / "actions"


def _extract_step_run(source: str, step_name: str) -> str:
    after = source.split(f"- name: {step_name}\n", 1)[1]
    step = re.split(r"\n\s+- (?:name|uses):", after, maxsplit=1)[0]
    return textwrap.dedent(step.split("run: |\n", 1)[1])


def _run_shell_guard(
    script_body: str,
    tmp_path: Path,
    extra_env: dict[str, str],
) -> dict[str, str]:
    output_file = tmp_path / "github_output.txt"
    output_file.write_text("", encoding="utf-8")
    script = tmp_path / "guard.sh"
    script.write_text(script_body, encoding="utf-8")
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(output_file),
        **extra_env,
    }
    completed = subprocess.run(
        ["bash", "--noprofile", "--norc", "-euo", "pipefail", str(script)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert completed.returncode == 0
    outputs: dict[str, str] = {}
    for line in output_file.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            outputs[key] = value
    return outputs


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
    # Cache seeding has its own tests; keep this one about the three platform runs.
    monkeypatch.setattr(ci_typecheck_platforms, "seed", lambda *_args: None)
    exit_code = ci_typecheck_platforms.main([])
    assert exit_code == 1
    assert len(calls) == 3

    by_platform = {cmd[cmd.index("--platform") + 1]: cmd for cmd in calls}
    assert set(by_platform) == {"linux", "darwin", "win32"}
    assert all(
        cmd[:3] == [sys.executable, "-m", "mypy"] for cmd in by_platform.values()
    )
    cache_dirs = {cmd[cmd.index("--cache-dir") + 1] for cmd in by_platform.values()}
    assert len(cache_dirs) == 3
    assert "--exclude" in by_platform["win32"]

    captured = capsys.readouterr().out
    assert "Success (linux)" in captured
    assert "Success (darwin)" in captured
    assert "win32 type error" in captured


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--platform", "linux"],
        ["--platform=darwin"],
        ["--cache-dir", ".mypy_cache/shared"],
        ["--cache-dir=/tmp/shared"],
        ["@args.txt"],
    ],
)
def test_2292_p3_typecheck_platforms_rejects_platform_and_cache_dir_overrides(
    bad_args: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(
            "mypy must not run when forbidden override flags are passed"
        )

    monkeypatch.setattr(ci_typecheck_platforms.subprocess, "run", fail_if_called)
    assert ci_typecheck_platforms.main(bad_args) == 2
    err = capsys.readouterr().err
    assert "Cannot override" in err or "Cannot pass mypy response file" in err


@pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None, reason="POSIX shell guard check"
)
@pytest.mark.parametrize(
    ("ref", "event", "expected"),
    [
        ("refs/heads/main", "schedule", "true"),
        ("refs/heads/main", "workflow_dispatch", "true"),
        ("refs/heads/Main", "schedule", "false"),
        ("refs/heads/MAIN", "schedule", "false"),
        ("refs/heads/ci/916-compiler-cache", "workflow_dispatch", "false"),
        ("refs/pull/123/merge", "pull_request", "false"),
        ("refs/heads/main", "pull_request", "false"),
        ("refs/heads/main", "pull_request_target", "false"),
    ],
)
def test_2292_p3_cache_writers_require_exact_case_sensitive_main(
    tmp_path: Path, ref: str, event: str, expected: str
) -> None:
    # 1. ubuntu_ci.yml mypy cache writer
    ubuntu = (WORKFLOWS / "ubuntu_ci.yml").read_text(encoding="utf-8")
    lint = ubuntu.split("\n  lint:\n", 1)[1].split("\n  test-ubuntu:\n", 1)[0]
    assert "path: .mypy_cache" in lint
    assert (
        "if: steps.main-ref.outputs.trusted == 'true' && steps.mypy-cache.outputs.cache-hit != 'true'"
        in lint
    )
    ubuntu_script = _extract_step_run(lint, "Verify exact main ref for mypy cache save")
    ubuntu_out = _run_shell_guard(
        ubuntu_script,
        tmp_path,
        {"GITHUB_REF": ref, "GITHUB_EVENT_NAME": event},
    )
    assert ubuntu_out["trusted"] == expected

    gui_action = (ACTIONS / "setup-gui" / "action.yml").read_text(encoding="utf-8")
    npm_script = _extract_step_run(
        gui_action, "Verify exact main ref for npm cache save"
    )
    npm_out = _run_shell_guard(
        npm_script,
        tmp_path,
        {"GITHUB_REF": ref, "GITHUB_EVENT_NAME": event},
    )
    assert npm_out.get("trusted", "false") == expected

    # 2. gui-dev-setup.yml rust-cache writer (must reject Main and measurement dispatch)
    gui_setup = (WORKFLOWS / "gui-dev-setup.yml").read_text(encoding="utf-8")
    assert "writer: ${{ steps.rust-cache-writer.outputs.trusted }}" in gui_setup
    gui_script = _extract_step_run(
        gui_setup, "Verify exact main ref for Rust cache writer"
    )
    gui_out = _run_shell_guard(
        gui_script,
        tmp_path,
        {"GITHUB_REF": ref, "GITHUB_EVENT_NAME": event},
    )
    assert gui_out["trusted"] == expected

    # 3. setup-wgsextractd exact Git tree key + writer guard
    action = (ACTIONS / "setup-wgsextractd" / "action.yml").read_text(encoding="utf-8")
    daemon_script = _extract_step_run(
        action, "Plan wgsextractd cache key and main writer"
    )
    daemon_out = _run_shell_guard(
        daemon_script,
        tmp_path,
        {
            "GITHUB_REF": ref,
            "GITHUB_EVENT_NAME": event,
            "WRITER_REQUESTED": "true",
            "ACTION_HASH": "abc123",
            "RUNNER_OS": "Linux",
            "RUNNER_ARCH": "X64",
        },
    )
    assert daemon_out["trusted_writer"] == expected
    expected_tree = subprocess.check_output(
        ["git", "rev-parse", "HEAD:daemon"], cwd=ROOT, text=True, encoding="utf-8"
    ).strip()
    assert daemon_out["key"] == f"wgsextractd-v2-Linux-X64-{expected_tree}-abc123"


def test_2292_p3_setup_wgsextractd_uses_same_tree_key_for_restore_and_save() -> None:
    action = (ACTIONS / "setup-wgsextractd" / "action.yml").read_text(encoding="utf-8")
    assert "git rev-parse HEAD:daemon" in action
    assert "hashFiles('.github/actions/setup-wgsextractd/action.yml')" in action
    assert action.count("key: ${{ steps.plan.outputs.key }}") == 2
    assert "uses: ./.github/actions/setup-gui" in action
    assert "actions/setup-go" not in action
    assert "inputs.require-go == 'true'" in action
    assert (
        "if: steps.plan.outputs.trusted_writer == 'true' && steps.restore.outputs.cache-hit != 'true'"
        in action
    )


def test_2292_p3_queue_smoke_and_os_tests_wire_cached_daemon_and_guards() -> None:
    pr = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
    queue = pr.split("\n  queue-smoke:\n", 1)[1].split("\n  #", 1)[0]
    assert "uses: ./.github/actions/setup-wgsextractd" in queue
    assert "tests/test_policy_core.py" in queue
    assert '"-n", "logical"' in queue
    assert '"-n", "2"' not in queue

    os_tests = (WORKFLOWS / "os_tests.yml").read_text(encoding="utf-8")
    assert "uses: ./.github/actions/setup-wgsextractd" in os_tests
    assert "writer: ${{ strategy.job-index == 0 }}" in os_tests
    assert "test-e2e-fake -n logical --dist loadgroup" in os_tests
    assert "--dist load " not in os_tests

    # Verify require-go stays true for an unsharded Ubuntu PR whose initial
    # selection omits tests/test_policy_core.py (symbol gate may widen to it),
    # while still skipping Go on sharded/other-OS selections without policy tests.
    req_expr = next(
        line.split("require-go:", 1)[1].strip()
        for line in os_tests.splitlines()
        if line.strip().startswith("require-go:")
    )
    assert (
        req_expr == "${{ (matrix.selection || inputs.tests || 'all') == 'all' || "
        "contains(matrix.selection || inputs.tests, 'tests/test_policy_core.py') || "
        "(inputs.os == 'ubuntu' && github.event_name == 'pull_request' && matrix.selection == '') }}"
    )


def test_2292_p3_gui_dev_setup_uses_trusted_rust_cache_and_tracks_action_path() -> None:
    text = (WORKFLOWS / "gui-dev-setup.yml").read_text(encoding="utf-8")
    assert "uses: ./.github/actions/rust-cache" in text
    assert "uses: actions/cache" not in text
    assert '".github/actions/rust-cache/**"' in text
    assert (
        ".github/actions/rust-cache/**"
        in ci_capacity_macos.READY_MAC["gui-dev-setup.yml"][1]
    )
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


def test_2292_p3_optional_tools_default_env_resolves_dev_python_or_pixi_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """scripts/ci_certify.py runs ci_optional_tools.py in Pixi's default env (no pytest)."""
    monkeypatch.setattr(
        ci_optional_tools.importlib.util, "find_spec", lambda _name: None
    )
    monkeypatch.setattr(ci_optional_tools, "ROOT", tmp_path)

    relative = Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python")
    # 1. Sibling dev interpreter under detached or workspace envs/ directory.
    default_py = tmp_path / ".pixi" / "envs" / "default" / relative
    dev_py = tmp_path / ".pixi" / "envs" / "dev" / relative
    default_py.parent.mkdir(parents=True)
    dev_py.parent.mkdir(parents=True)
    default_py.write_text("", encoding="utf-8")
    dev_py.write_text("", encoding="utf-8")
    monkeypatch.setattr(ci_optional_tools.sys, "executable", str(default_py))
    assert ci_optional_tools._pytest_prefix() == [str(dev_py.resolve()), "-m", "pytest"]

    # 2. Fallback to pixi run -e dev when no dev interpreter is installed at sibling path.
    dev_py.unlink()
    fallback = ci_optional_tools._pytest_prefix()
    assert fallback[0] == "pixi"
    assert "--no-install" in fallback
    assert fallback[fallback.index("-e") + 1] == "dev"
    assert fallback[-2:] == ["-m", "pytest"]


def test_2292_p3_ci_certify_default_env_invocation_runs_optional_tools_e2e(
    tmp_path: Path,
) -> None:
    """Execute ci_optional_tools.main() end-to-end from Pixi's default env (no pytest)."""
    default_py = (
        ROOT
        / ".pixi"
        / "envs"
        / "default"
        / (Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python"))
    )
    if not default_py.is_file() or shutil.which("pixi") is None:
        pytest.skip("default Pixi environment not installed in this checkout")
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "PIXI_ENVIRONMENT_NAME",
            "PIXI_IN_SHELL",
            "PIXI_PROJECT_ROOT",
            "CONDA_PREFIX",
        }
    }
    mini_test = tmp_path / "test_mini_optional.py"
    mini_test.write_text(
        "def test_mini_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    out_dir = tmp_path / "optional-out"
    runner_code = (
        "import importlib.util, json, sys; "
        "import wgsextract_cli.core.dependencies as deps; "
        "import scripts.ci_optional_tools as mod; "
        "assert 'default' in sys.executable, sys.executable; "
        "assert importlib.util.find_spec('pytest') is None, 'expected default env without pytest'; "
        "test_path, out_dir = sys.argv[1], sys.argv[2]; "
        "mod.SUITES.clear(); "
        "mod.SUITES[test_path] = ('fake-tool', ''); "
        "deps.get_tool_path = lambda _tool: '/bin/true'; "
        "sys.argv = ['ci_optional_tools.py', '--selection', json.dumps([test_path]), '--output', out_dir]; "
        "mod.main()"
    )
    completed = subprocess.run(
        [
            "pixi",
            "run",
            "--no-install",
            "python",
            "-c",
            runner_code,
            str(mini_test),
            str(out_dir),
        ],
        cwd=ROOT,
        env=clean_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = out_dir / "test_mini_optional.xml"
    assert report.is_file()
    cases = list(ET.parse(report).iter("testcase"))
    assert len(cases) == 1
    assert cases[0].get("name") == "test_mini_ok"
    assert cases[0].find("skipped") is None
    assert cases[0].find("failure") is None
    assert cases[0].find("error") is None


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["src/wgsextract_cli/core/gene_lists.py"], False),
        (["src/wgsextract_cli/assets/report/gene_lists.json"], False),
        (["tests/test_remote_downloads.py", "README.md"], False),
        (["tests/test_remote_resources.py"], False),
        # Loaded at module import by commands/data_resources/datasets.py during data get bootstrap.
        (["src/wgsextract_cli/core/annotation_resources.py"], True),
        (["src/wgsextract_cli/core/gene_map.py"], True),
        (["src/wgsextract_cli/core/bigwig_resources.py"], True),
        (["src/wgsextract_cli/core/gnomad_af.py"], True),
        (["src/wgsextract_cli/core/pharmgkb.py"], True),
        (["src/wgsextract_cli/commands/microarray/make.py"], True),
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


@pytest.mark.skipif(
    shutil.which("sh") is None,
    reason="POSIX sh is required for shell syntax validation",
)
def test_2292_p3_test_install_sh_syntax() -> None:
    script = ROOT / "scripts" / "test_install_sh.sh"
    result = subprocess.run(
        ["sh", "-n", str(script)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_2977_hosted_counts_remain_explicit_when_free_memory_varies() -> None:
    import yaml

    from tests.test_intel_macos_release_only import render_matrix_array

    # Contract: hosted scheduling is calibrated for logical CPUs, not free RAM.
    parallel_jobs = set()
    for workflow in WORKFLOWS.glob("*.yml"):
        data = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        for job_name, job in data.get("jobs", {}).items():
            for step in job.get("steps", []):
                script = step.get("run", "")
                # Include shell commands and quoted Python subprocess argv.
                automatic = re.search(
                    r"(?:-n|--numprocesses)[\s\"',=]+(?:auto|logical)\b", script
                )
                if not (
                    automatic
                    or "ci_run_tests.py" in script
                    or re.search(r"\btest-ci\b", script)
                ):
                    continue
                environment = {
                    **data.get("env", {}),
                    **job.get("env", {}),
                    **step.get("env", {}),
                }
                assert environment.get("PYTEST_XDIST_AUTO_NUM_WORKERS"), (
                    f"{workflow.name}:{job_name} must pin hosted parallel pytest"
                )
                parallel_jobs.add((workflow.name, job_name))
    assert ("pr_ci.yml", "queue-smoke") in parallel_jobs
    queue = yaml.safe_load((WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8"))[
        "jobs"
    ]["queue-smoke"]
    assert queue["env"]["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "4"
    jobs = yaml.safe_load((WORKFLOWS / "os_tests.yml").read_text(encoding="utf-8"))[
        "jobs"
    ]
    for name in ("workflow-smoke", "test"):
        assert (
            jobs[name]["env"]["PYTEST_XDIST_AUTO_NUM_WORKERS"]
            == "${{ inputs.os == 'macos' && '3' || '4' }}"
        )
    gui = yaml.safe_load((WORKFLOWS / "gui-ci.yml").read_text(encoding="utf-8"))["jobs"]
    assert "tools/tasks.py test --test-concurrency 3" in next(
        s["run"] for s in gui["checks"]["steps"] if s.get("name") == "Lint and test"
    )
    cross = next(
        job for job in gui.values() if job.get("runs-on") == "${{ matrix.os }}"
    )
    includes = render_matrix_array(
        cross["strategy"]["matrix"]["include"], {"needs.mac-cert.outputs.certified": ""}
    )
    assert {row["os"]: row["workers"] for row in includes} == {
        "macos-26": 2,
        "windows-latest": 3,
    }
    assert "--test-concurrency ${{ matrix.workers }}" in next(
        s["run"] for s in cross["steps"] if s.get("name") == "Run tests"
    )


def test_go_input_cache_rebuilds_sources_and_only_main_saves() -> None:
    import yaml

    setup = yaml.safe_load(
        (ACTIONS / "setup-gui/action.yml").read_text(encoding="utf-8")
    )
    steps = setup["runs"]["steps"]
    plan = next(step for step in steps if step.get("id") == "go-cache-plan")
    restore = next(step for step in steps if step.get("id") == "go-cache")
    assert "go env GOVERSION" in plan["run"]
    assert "${RUNNER_OS}-${RUNNER_ARCH}-${version}-${MODULE_HASH}" in plan["run"]
    assert "go env GOCACHE" in plan["run"]
    assert "go env GOPATH" in plan["run"]
    assert (
        plan["env"]["MODULE_HASH"]
        == "${{ hashFiles('daemon/go.mod', 'daemon/go.sum') }}"
    )
    assert restore["uses"].startswith("actions/cache/restore@")
    assert not any(
        step.get("uses", "").startswith("actions/cache/save@")
        and "go" in step.get("name", "").lower()
        for step in steps
    )
    daemon = yaml.safe_load(
        (ACTIONS / "setup-wgsextractd/action.yml").read_text(encoding="utf-8")
    )["runs"]["steps"]
    build = next(step for step in daemon if step.get("name") == "Build wgsextractd")
    save = next(
        step
        for step in daemon
        if step.get("name") == "Save Go inputs after a trusted main build"
    )
    assert build["if"] == "steps.restore.outputs.cache-hit != 'true'"
    assert "CGO_ENABLED=0 go build -trimpath" in build["run"]
    assert daemon.index(build) < daemon.index(save)
    assert "steps.plan.outputs.trusted_writer == 'true'" in save["if"]
    assert "steps.restore.outputs.cache-hit != 'true'" in save["if"]
    assert save["with"] == {
        "path": "${{ steps.go.outputs.go-cache-paths }}",
        "key": "${{ steps.go.outputs.go-cache-key }}",
    }


def test_go_cache_is_opt_in_only_for_cli_daemon_setup() -> None:
    import yaml

    setup = yaml.safe_load((ACTIONS / "setup-gui/action.yml").read_text())
    assert setup["inputs"]["go-cache"]["default"] == "false"
    for step in setup["runs"]["steps"]:
        if step.get("id") in {"go-cache-plan", "go-cache"}:
            assert step["if"].startswith("inputs.go-cache == 'true' &&")
    callers = []
    for path in [*WORKFLOWS.glob("*.yml"), *ACTIONS.glob("*/action.yml")]:
        source = yaml.safe_load(path.read_text())
        steps = source.get("runs", {}).get("steps", []) + [
            step
            for job in source.get("jobs", {}).values()
            for step in job.get("steps", [])
        ]
        for step in steps:
            if (
                step.get("uses") == "./.github/actions/setup-gui"
                and step.get("with", {}).get("go-cache") == "true"
            ):
                callers.append(path.relative_to(ROOT).as_posix())
    assert callers == [".github/actions/setup-wgsextractd/action.yml"]
