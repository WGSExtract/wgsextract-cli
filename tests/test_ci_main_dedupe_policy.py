"""Main pushes skip only what their passed merge group ran (#1373, merge-queue starvation)."""

import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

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


def test_2654_backstop_observation_receipt_and_canary_steps_fail_loudly() -> None:
    for name in (
        "Export Linux test observations",
        "Publish main's Linux observation artifact",
        "Record the enforced Linux test selection and outcome",
        "Upload the Linux selection receipt",
        "Attribute failed daily Linux tests",
        "Upload Linux selector miss receipts",
    ):
        assert "continue-on-error" not in suite_step(name), name

    os_suite = (WORKFLOWS / "os_tests.yml").read_text(encoding="utf-8")
    receipt_job_header = os_suite.split("\n  selection-receipt:\n", 1)[1].split(
        "\n    steps:\n", 1
    )[0]
    assert "continue-on-error" not in receipt_job_header

    pr_ci = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
    for name in (
        "Prepare selector activation canary",
        "Fetch the Linux observation artifact for the activation canary",
        "Verify fresh Linux selector evidence on this change",
    ):
        step = pr_ci.split(f"      - name: {name}\n", 1)[1].split("      - name:", 1)[0]
        assert "continue-on-error" not in step, name
