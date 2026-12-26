"""Main pushes skip only what their passed merge group ran (#1373, merge-queue starvation)."""

import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import coverage
import pytest

from tests.test_github_actions_policy import WORKFLOWS, matches_workflow_condition

CI_POLICY = True


def suite_step(name: str) -> str:
    suite = (WORKFLOWS / "os_tests.yml").read_text(encoding="utf-8")
    return suite.split(f"      - name: {name}\n", 1)[1].split("      - name:", 1)[0]


def test_1373_symbol_gate_cannot_hide_cache_skips_from_main() -> None:
    step = suite_step("Run Tests")
    # contract: the PR selector cannot narrow the queue/main complement.
    assert "github.event_name == 'pull_request' && inputs.tests || 'all'" in step
    pr_gate = step.split(
        'elif [ "$OS" = ubuntu ] && [ "$EVENT" = pull_request ]; then', 1
    )
    assert "-m scripts.ci_impact_gate" not in pr_gate[0]
    assert "-m scripts.ci_impact_gate" in pr_gate[1]
    main = step.split('elif [ "$REF" = refs/heads/main ]; then', 1)[1].split(
        "\n          else", 1
    )[0]
    assert 'if [ "$EVENT" = push ] && [ -n "$MERGE_GROUP_RUN" ]; then' in main
    assert "--cache-read main=" not in main
    assert "steps.merge-group.outcome == 'success'" in step


@pytest.mark.parametrize(
    ("os_name", "event", "jobs", "fetches"),
    [
        ("ubuntu", "pull_request", "1", True),
        ("ubuntu", "pull_request", "2", False),
        ("ubuntu", "merge_group", "1", True),
        ("ubuntu", "push", "1", False),
        ("ubuntu", "schedule", "1", False),
        ("windows", "pull_request", "1", False),
    ],
)
def test_1482_map_reads_are_limited_to_linux_pr_and_queue(
    os_name: str, event: str, jobs: str, fetches: bool
) -> None:
    step = suite_step("Fetch main's Linux observation artifact")
    condition = re.search(r"if: (.+)", step)
    assert condition is not None
    assert (
        matches_workflow_condition(
            condition[1].replace("strategy.job-total == 1", "single-job"),
            {
                "inputs.os": os_name,
                "github.event_name": event,
                "single-job": jobs == "1",
            },
        )
        is fetches
    )


def test_1373_daily_linux_backstop_cannot_reuse_push_coverage() -> None:
    ubuntu = (WORKFLOWS / "ubuntu_ci.yml").read_text(encoding="utf-8")
    assert re.search(r'^  schedule:\n    - cron: "\d+ \d+ \* \* \*"', ubuntu, re.M)
    suite = ubuntu.split("\n  test-ubuntu:\n", 1)[1].split(
        "\n  test-ubuntu-balanced:", 1
    )[0]
    # contract: latest-main regular pytest bypasses green-push reuse, and its
    # uncached pass refreshes cache while a failure retains replay evidence.
    assert "needs: nightly" not in suite
    shared = (
        (WORKFLOWS / "os_tests.yml")
        .read_text(encoding="utf-8")
        .split("\n  test:\n", 1)[1]
    )
    checkout = shared.split("      - name: Verify native runner architecture", 1)[0]
    assert not re.search(r"^\s+ref:", checkout, re.M)
    main = suite_step("Run Tests").split('elif [ "$REF" = refs/heads/main ]; then', 1)[
        1
    ]
    assert (
        "--cache-record out/test-cache/main/passed.json"
        in main.split("\n          else", 1)[0]
    )
    assert "out/test-cache/main*.updated" in suite_step("Save test hashes that passed")
    replay = suite_step("Attribute failed daily Linux tests")
    assert "steps.backstop.outputs.trusted == 'true'" in replay
    assert "steps.regular-pytest.outcome == 'failure'" in replay
    assert "-m scripts.ci_impact_backstop" in replay


def test_1373_queue_dedupe_is_limited_to_suites_the_queue_runs() -> None:
    lookup = suite_step("Find the merge group that already tested this main SHA")
    # Nightly, dispatch and other refs keep the full suite.
    assert (
        "if: inputs.queue-dedupe && github.event_name == 'push' && "
        "github.ref == 'refs/heads/main'" in lookup
    )
    jobs = re.split(
        r"^  [\w-]+:\n",
        (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8"),
        flags=re.M,
    )
    for caller in (
        "ubuntu_ci.yml",
        "windows_ci.yml",
        "macos_ci.yml",
        "linux_arm64.yml",
    ):
        job = next(job for job in jobs if f"uses: ./.github/workflows/{caller}" in job)
        queued = "github.event_name != 'merge_group'" not in job
        dedupes = "queue-dedupe: true" in (WORKFLOWS / caller).read_text(
            encoding="utf-8"
        )
        assert dedupes is queued, caller


@pytest.mark.parametrize(
    ("event", "ref", "optional_only", "balanced", "trusted"),
    [
        ("schedule", "refs/heads/main", False, False, True),
        ("workflow_dispatch", "refs/heads/main", False, False, True),
        ("workflow_dispatch", "refs/heads/main", False, True, False),
        ("workflow_dispatch", "refs/heads/main", True, False, False),
        ("workflow_dispatch", "refs/heads/topic", False, False, False),
        ("workflow_dispatch", "refs/tags/main", False, False, False),
        ("push", "refs/heads/main", False, False, False),
        ("pull_request", "refs/pull/1464/merge", False, False, False),
        (
            "merge_group",
            "refs/heads/gh-readonly-queue/main/pr-1464",
            False,
            False,
            False,
        ),
    ],
)
def test_1464_only_full_ubuntu_main_runs_publish_observations(
    event: str, ref: str, optional_only: bool, balanced: bool, trusted: bool
) -> None:
    ubuntu = (WORKFLOWS / "ubuntu_ci.yml").read_text(encoding="utf-8")
    gate = re.search(r"main-backstop-candidate: \$\{\{ (.+) \}\}", ubuntu)
    assert gate is not None
    inputs: dict[str, str | bool] = {
        "github.event_name": event,
        "github.ref": ref,
        "inputs.optional-tools-only": optional_only,
        "inputs.balanced-full-suite": balanced,
    }
    assert matches_workflow_condition(gate[1], inputs) is trusted

    for name, outcome, step in [
        ("Export Linux test observations", "success", "regular-pytest"),
        ("Publish main's Linux observation artifact", "success", "impact-map"),
        ("Attribute failed daily Linux tests", "failure", "regular-pytest"),
        ("Upload Linux selector miss receipts", "failure", "regular-pytest"),
    ]:
        condition = re.search(r"if: \$\{\{ (.+) \}\}", suite_step(name))
        assert condition is not None
        for actual in ("success", "failure", "skipped"):
            assert matches_workflow_condition(
                condition[1],
                {
                    "cancelled()": False,
                    "steps.backstop.outputs.trusted": "true" if trusted else "",
                    f"steps.{step}.outcome": actual,
                },
            ) is (trusted and actual == outcome), name


@pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None, reason="Ubuntu runner shell"
)
@pytest.mark.parametrize(
    ("ref", "trusted"),
    [("refs/heads/main", True), ("refs/heads/Main", False), ("refs/tags/main", False)],
)
def test_1464_backstop_requires_the_exact_main_ref(
    tmp_path: Path, ref: str, trusted: bool
) -> None:
    output = tmp_path / "github-output"
    step = suite_step("Verify the full backstop ref").split("        run: |\n", 1)[1]
    script = textwrap.dedent(step.split("\n      - uses:", 1)[0])
    subprocess.run(
        ["bash", "-ec", script],
        env=os.environ | {"GITHUB_REF": ref, "GITHUB_OUTPUT": output.as_posix()},
        check=True,
    )
    assert (output.read_text(encoding="utf-8").strip() if output.exists() else "") == (
        "trusted=true" if trusted else ""
    )


@pytest.mark.parametrize(
    ("event", "branch", "repository", "conclusion", "eligible"),
    [
        ("schedule", "main", "owner/repo", "failure", True),
        ("workflow_dispatch", "main", "owner/repo", "failure", True),
        ("workflow_dispatch", "topic", "owner/repo", "failure", False),
        ("workflow_dispatch", "main", "fork/repo", "failure", False),
        ("workflow_dispatch", "main", "owner/repo", "success", False),
        ("pull_request", "main", "owner/repo", "failure", False),
    ],
)
def test_1464_miss_publisher_only_considers_failed_main_backstops(
    event: str, branch: str, repository: str, conclusion: str, eligible: bool
) -> None:
    source = (WORKFLOWS / "selector_misses.yml").read_text(encoding="utf-8")
    condition = source.split("    if: >-\n", 1)[1].split("    runs-on:", 1)[0]
    contexts: dict[str, str | bool] = {
        "github.event.workflow_run.event": event,
        "github.event.workflow_run.head_branch": branch,
        "github.event.workflow_run.head_repository.full_name": repository,
        "github.event.workflow_run.conclusion": conclusion,
        "github.repository": "owner/repo",
    }
    assert matches_workflow_condition(condition, contexts) is eligible
    verify, download = source.split("- name: Download confirmed omission receipts")
    assert "ref: ${{ github.sha }}" in verify
    assert 'git rev-list --first-parent HEAD | grep -Fx "$RUN_SHA"' in verify
    assert "continue-on-error" not in verify
    assert "run-id: ${{ github.event.workflow_run.id }}" in download


def test_2649_os_tests_wires_subprocess_coverage_and_cache_junit() -> None:
    step = suite_step("Run Tests")
    assert (
        "--cov-context=test --cov-config=.github/coverage-impact.ini "
        "-p scripts.ci_impact_observations" in step
    )
    pr_block = step.split('if [ "$EVENT" = pull_request ]; then', 1)[1].split(
        'elif [ "$EVENT" = merge_group ]; then', 1
    )[0]
    assert (
        "--cache-record out/test-cache/pr/passed.json --cache-junit out/pytest.xml"
        in pr_block
    )
    assert "--cache-record-failed-run" in pr_block
    assert step.count("--cache-record-failed-run") == 1
    main_block = step.split('elif [ "$REF" = refs/heads/main ]; then', 1)[1].split(
        "\n          else", 1
    )[0]
    assert (
        '--cache-record "out/test-cache/main-$SHARD_LABEL/passed.json" --cache-junit out/pytest.xml'
        in main_block
    )
    assert (
        "--cache-record out/test-cache/main/passed.json --cache-junit out/pytest.xml"
        in main_block
    )


@pytest.mark.parametrize(
    ("event", "tests", "expected"),
    [
        ("pull_request", "success", True),
        ("pull_request", "failure", True),
        # Cancelled lanes, earlier setup failures and red main runs save nothing.
        ("pull_request", "cancelled", False),
        ("pull_request", "skipped", False),
        ("schedule", "success", True),
        ("schedule", "failure", False),
    ],
)
def test_2292_failed_pr_lanes_save_their_verified_passes(
    event: str, tests: str, expected: bool
) -> None:
    step = suite_step("Save test hashes that passed")
    condition = step.split("if: >-\n", 1)[1].split("&& hashFiles(", 1)[0]
    values: dict[str, str | bool] = {
        "success()": tests == "success",
        "failure()": tests in {"failure", "skipped"},
        "github.event_name": event,
        "steps.regular-pytest.outcome": tests,
    }
    assert matches_workflow_condition(condition, values) is expected


def test_2654_backstop_observation_receipt_and_canary_steps_fail_loudly() -> None:
    for name in (
        "Export Linux test observations",
        "Publish main's Linux observation artifact",
        "Record the enforced Linux test selection and outcome",
        "Attribute failed daily Linux tests",
        "Upload Linux selector miss receipts",
    ):
        assert "continue-on-error" not in suite_step(name), name

    # PR receipt upload transport stays best-effort so artifact-service errors
    # cannot block a passing PR.
    assert "continue-on-error: true" in suite_step("Upload the Linux selection receipt")

    os_suite = (WORKFLOWS / "os_tests.yml").read_text(encoding="utf-8")
    receipt_job = os_suite.split("\n  selection-receipt:\n", 1)[1]
    receipt_job_header, receipt_steps = receipt_job.split("\n    steps:\n", 1)
    assert "continue-on-error" not in receipt_job_header

    def receipt_step(name: str) -> str:
        return receipt_steps.split(f"      - name: {name}\n", 1)[1].split(
            "      - name:", 1
        )[0]

    for name in (
        "Download shard test reports",
        "Upload the sharded Linux selection receipt",
    ):
        assert "continue-on-error: true" in receipt_step(name), name

    publish_step = receipt_step("Publish one Linux selection receipt from every shard")
    assert "continue-on-error" not in publish_step
    assert "if [ -f out/shard-receipt/outcome ]; then" in publish_step


def test_2654_canary_setup_and_fetch_are_advisory_while_verify_gates_on_setup() -> None:
    pr_ci = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")

    def pr_step(name: str) -> str:
        return pr_ci.split(f"      - name: {name}\n", 1)[1].split("      - name:", 1)[0]

    setup = pr_step("Prepare selector activation canary")
    fetch = pr_step("Fetch the Linux observation artifact for the activation canary")
    verify = pr_step("Verify fresh Linux selector evidence on this change")

    assert "continue-on-error: true" in setup
    assert "continue-on-error: true" in fetch
    assert "continue-on-error" not in verify

    fetch_if = re.search(r"^\s+if: (.+)$", fetch, re.M)
    verify_if = re.search(r"^\s+if: \$\{\{ (.+) \}\}$", verify, re.M)
    assert fetch_if is not None
    assert verify_if is not None

    # A timed-out or failed setup marks outcome == 'failure' even with
    # continue-on-error: true; both fetch and verify must stay gated on success.
    for outcome in ("success", "failure", "skipped", ""):
        expected = outcome == "success"
        assert (
            matches_workflow_condition(
                fetch_if[1],
                {"steps.selector-setup.outcome": outcome},
            )
            is expected
        ), outcome
        assert (
            matches_workflow_condition(
                verify_if[1],
                {
                    "cancelled()": False,
                    "github.event_name": "pull_request",
                    "steps.selector-setup.outcome": outcome,
                },
            )
            is expected
        ), outcome

    assert (
        matches_workflow_condition(
            verify_if[1],
            {
                "cancelled()": True,
                "github.event_name": "pull_request",
                "steps.selector-setup.outcome": "success",
            },
        )
        is False
    )


@pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None, reason="Ubuntu runner shell"
)
@pytest.mark.parametrize(
    ("gate_exit", "expected_exit", "expected_marker"),
    [
        (0, 0, None),
        (3, 0, "::warning::"),
        (1, 1, "::error::"),
        (124, 124, "::error::"),
    ],
)
def test_2654_canary_verify_handles_unavailable_fallback_and_hard_errors(
    tmp_path: Path,
    gate_exit: int,
    expected_exit: int,
    expected_marker: str | None,
) -> None:
    pr_ci = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
    verify = pr_ci.split(
        "      - name: Verify fresh Linux selector evidence on this change\n", 1
    )[1].split("      - name:", 1)[0]
    script = textwrap.dedent(verify.split("        run: |\n", 1)[1])

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_timeout = fake_bin / "timeout"
    fake_timeout.write_text(
        f"#!/usr/bin/env bash\nexit {gate_exit}\n", encoding="utf-8"
    )
    fake_timeout.chmod(0o755)

    summary = tmp_path / "step-summary.md"
    result = subprocess.run(
        ["bash", "-ec", script],
        env=os.environ
        | {
            "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "TEST_SELECTION": '["tests/test_ci_impact_gate.py"]',
            "SYMBOL_DISABLED": "",
            "GITHUB_STEP_SUMMARY": summary.as_posix(),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected_exit
    if expected_marker is not None:
        assert expected_marker in result.stdout
    else:
        assert "::warning::" not in result.stdout
        assert "::error::" not in result.stdout


@pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None, reason="Actions bash runner"
)
@pytest.mark.parametrize(
    ("event", "trusted", "mode"),
    [
        ("schedule", True, "contexts"),
        ("workflow_dispatch", True, "contexts"),
        ("schedule", False, "plain"),
        ("workflow_dispatch", False, "plain"),
        ("push", False, "plain"),
        ("pull_request", False, "none"),
        ("merge_group", False, "none"),
    ],
)
def test_2297_full_suite_coverage_mode(
    event: str, trusted: bool, mode: str, tmp_path: Path
) -> None:
    # Execute the workflow's argument builder, without setup or the test runner.
    step = suite_step("Run Tests").split("        run: |\n", 1)[1]
    script = textwrap.dedent(step.split("          # A module earns", 1)[0])
    output = tmp_path / "github-output"
    result = subprocess.run(
        ["bash", "-ec", script + '\nprintf "%s\\n" "${args[@]}"'],
        env=os.environ
        | {
            "EVENT": event,
            "OS": "ubuntu",
            "TRUSTED_FULL_MAIN": "true" if trusted else "",
            "GITHUB_OUTPUT": output.as_posix(),
        },
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    stand_in_mode = "subprocess" if event == "schedule" else "in-process"
    assert output.read_text(encoding="utf-8") == f"stand-in-mode={stand_in_mode}\n"
    options = result.stdout.splitlines()
    collects = "--cov=wgsextract_cli" in options
    assert collects is (mode != "none")
    assert ("--cov-report=xml:out/coverage.xml" in options) is collects
    assert ("--cov-context=test" in options) is (mode == "contexts")
    assert ("scripts.ci_impact_observations" in options) is (mode == "contexts")
    configs = [
        option.partition("=")[2]
        for option in options
        if option.startswith("--cov-config=")
    ]
    if not collects:
        assert not configs
        return
    assert len(configs) == 1
    root = WORKFLOWS.parents[1]
    config = coverage.Coverage(config_file=str(root / configs[0]))
    assert config.get_option("run:core") == (
        "ctrace" if mode == "contexts" else "sysmon"
    )
    if mode == "plain":
        assert config.get_option("run:context") is None
        assert config.get_option("run:dynamic_context") is None
