"""Focused workflow readiness regressions."""

import ast
import copy
import json
import os
import re
import subprocess
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import validate_github_actions as policy
from tests.test_github_actions_policy import (
    WORKFLOWS as WORKFLOWS,
)
from tests.test_github_actions_policy import (
    event_path_filters as event_path_filters,
)
from tests.test_github_actions_policy import (
    matches_workflow_condition as matches_workflow_condition,
)
from tests.test_github_actions_policy import (
    top_level_conjuncts as top_level_conjuncts,
)
from tests.test_github_actions_policy import (
    triggered_workflows as triggered_workflows,
)

CI_POLICY = True

_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_BASE_LOADER = getattr(yaml, "CBaseLoader", yaml.BaseLoader)
_WORKFLOW_YML_FILES = tuple(sorted(WORKFLOWS.glob("*.yml")))
_WORKFLOW_YAML_FILES = tuple(sorted(WORKFLOWS.glob("*.y*ml")))


@pytest.fixture(autouse=True)
def _isolate_user_config() -> None:
    """Workflow readiness checks only inspect static YAML/text; session isolation stays active."""


def _is_repo_workflow(workflow: Path) -> bool:
    return workflow.parent == WORKFLOWS


@cache
def _cached_workflow_text(workflow: Path) -> str:
    return workflow.read_text(encoding="utf-8")


def _workflow_text(workflow: Path) -> str:
    if _is_repo_workflow(workflow):
        return _cached_workflow_text(workflow)
    return workflow.read_text(encoding="utf-8")


@cache
def _cached_yaml(workflow: Path, *, base: bool) -> Any:
    loader = _BASE_LOADER if base else _SAFE_LOADER
    return yaml.load(_workflow_text(workflow), Loader=loader)


def _load_yaml(workflow: Path, *, base: bool) -> Any:
    if _is_repo_workflow(workflow):
        return copy.deepcopy(_cached_yaml(workflow, base=base))
    loader = _BASE_LOADER if base else _SAFE_LOADER
    return yaml.load(workflow.read_text(encoding="utf-8"), Loader=loader)


@cache
def _cached_event_path_filters(
    workflow: Path, event: str
) -> dict[str, list[str]] | None:
    return event_path_filters(workflow, event)


def _event_path_filters(workflow: Path, event: str) -> dict[str, list[str]] | None:
    if not _is_repo_workflow(workflow):
        return event_path_filters(workflow, event)
    cached = _cached_event_path_filters(workflow, event)
    if cached is None:
        return None
    return {key: list(patterns) for key, patterns in cached.items()}


def test_1495_windows_cert_does_not_skip_the_pinned_fresh_install() -> None:
    pr = _workflow_text(WORKFLOWS / "pr_ci.yml")
    caller = pr.split("\n  windows:\n", 1)[1].split("\n\n", 1)[0]
    test = "'tests/test_imputation.py'"
    assert f"|| contains(needs.changes.outputs.windows_tests, {test})" in caller
    assert "platform-certified:" in caller
    windows = _workflow_text(WORKFLOWS / "windows_ci.yml")
    install, suite = windows.split("\n  imputation-install:\n", 1)[1].split(
        "\n  test-windows:\n", 1
    )
    assert "if: inputs.platform-certified" in install
    assert 'install: "false"' in install
    assert "pixi install --locked -e imputation" in install
    assert "!inputs.platform-certified" in suite


def _parse_workflow_concurrency(text: str) -> dict[str, str]:
    lines = text.splitlines()
    start = next(
        (
            index
            for index, line in enumerate(lines)
            if re.fullmatch(r"concurrency:\s*(?:#.*)?", line)
        ),
        None,
    )
    if start is None:
        return {}
    fields: dict[str, str] = {}
    field_indent = None
    folded_key = None
    for line in lines[start + 1 :]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if not indent:
            break
        if field_indent is None:
            field_indent = indent
        if indent > field_indent and folded_key is not None:
            fields[folded_key] = f"{fields[folded_key]} {line.strip()}".lstrip()
            continue
        key, separator, value = line.strip().partition(":")
        if separator:
            folded_key = key if value.strip() == ">-" else None
            fields[key] = "" if folded_key else value.strip()
    return fields


@cache
def _cached_workflow_concurrency(workflow: Path) -> dict[str, str]:
    return _parse_workflow_concurrency(_workflow_text(workflow))


def workflow_concurrency(workflow: Path) -> dict[str, str]:
    """Read workflow-level concurrency without assuming a YAML indent width."""
    if _is_repo_workflow(workflow):
        return dict(_cached_workflow_concurrency(workflow))
    return _parse_workflow_concurrency(workflow.read_text(encoding="utf-8"))


def draft_concurrency_group(workflow: Path, *, draft: bool, action: str) -> str:
    """Render the draft-dependent group for a fixed PR and run."""
    return render_workflow_expressions(
        workflow_concurrency(workflow)["group"],
        {
            "inputs.build-installers": False,
            "github.event_name": "pull_request",
            "github.event.pull_request.number": "1",
            "github.event.pull_request.draft": draft,
            "github.event.action": action,
            "github.run_id": "2",
        },
    )


def render_workflow_expressions(
    template: str, values: dict[str, str | bool | tuple[str, ...]]
) -> str:
    def render(expression: re.Match[str]) -> str:
        source = expression[1]
        if not any(name in source for name in values):
            return expression[0]
        for name, context_value in values.items():
            source = source.replace(name, repr(context_value))
        tree = ast.parse(
            re.sub(
                r"!(?!=)", " not ", source.replace("&&", " and ").replace("||", " or ")
            ).strip(),
            mode="eval",
        )

        def value(node: ast.AST) -> object:
            if isinstance(node, ast.Constant):
                return node.value
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "format"
                and not node.keywords
            ):
                template = value(node.args[0])
                assert isinstance(template, str)
                return template.format(*(value(arg) for arg in node.args[1:]))
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "contains"
                and len(node.args) == 2
                and not node.keywords
            ):
                labels, label = node.args
                if isinstance(labels, ast.Tuple):
                    return str(value(label)).casefold() in {
                        str(value(item)).casefold() for item in labels.elts
                    }
                return str(value(label)).casefold() in str(value(labels)).casefold()
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
                return not value(node.operand)
            if isinstance(node, ast.BoolOp):
                result = value(node.values[0])
                for child in node.values[1:]:
                    if (isinstance(node.op, ast.And) and not result) or (
                        isinstance(node.op, ast.Or) and result
                    ):
                        return result
                    result = value(child)
                return result
            if isinstance(node, ast.Compare) and len(node.ops) == 1:
                left, right = value(node.left), value(node.comparators[0])
                if isinstance(node.ops[0], ast.NotEq):
                    return left != right
                if isinstance(node.ops[0], ast.Eq):
                    return left == right
            raise AssertionError(f"Unsupported workflow expression: {source}")

        return str(value(tree.body))

    return re.sub(r"\$\{\{(.*?)\s+\}\}", render, template)


@pytest.mark.parametrize(
    ("moves", "status", "certified"),
    [
        ("[]", "true", "true"),
        ('["wgsextract_cli.old"]', "true", "false"),
        ("[]", "false", "false"),
    ],
)
def test_1492_windows_shard_planning_uses_effective_certification(
    moves: str, status: str, certified: str
) -> None:
    workflow = _workflow_text(WORKFLOWS / "pr_ci.yml")
    gate = re.search(r"^\s+windows_x64: &(\S+) (.+)$", workflow, re.M)
    assert gate is not None
    anchor, expression = gate.groups()
    planner = workflow.split("id: shards", 1)[1].split(
        "- name: Set up the locked Python", 1
    )[0]
    assert f"WINDOWS_CERTIFIED: *{anchor}" in planner
    assert '[ "$WINDOWS_CERTIFIED" != true ]' in planner
    assert (
        render_workflow_expressions(
            expression,
            {
                "steps.diff.outputs.move_modules": moves,
                "steps.cert.outputs.windows_x64": status,
            },
        )
        == certified
    )


def test_1488_noop_pr_runs_do_not_queue_behind_failure_observers() -> None:
    concurrency = workflow_concurrency(WORKFLOWS / "rerun_lost_runners.yml")

    def group(event: str, run_id: str, *labels: str) -> str:
        return render_workflow_expressions(
            concurrency["group"],
            {
                "github.event_name": event,
                "github.run_id": run_id,
                "github.event.pull_request.labels.*.name": labels,
            },
        )

    # contract: serialize shared state updates, not PR runs without ci-red-main.
    observations = group("workflow_run", "1")
    assert group("workflow_run", "2") == observations
    assert group("pull_request_target", "3", "bug", "ci-red-main") == observations
    weekly = group("schedule", "4")
    assert group("schedule", "5") == weekly
    no_op_runs = {
        group("pull_request_target", "6"),
        group("pull_request_target", "7"),
        group("pull_request_target", "8", "ci-red-main-related"),
    }
    assert len(no_op_runs | {observations, weekly}) == 5
    assert concurrency["queue"] == "max"
    assert concurrency["cancel-in-progress"] == "false"


def test_1237_gui_upload_requires_the_build_matrix_signed_updater_targets() -> None:
    build = _workflow_text(WORKFLOWS / "gui-rust.yml")
    distribution = _workflow_text(WORKFLOWS / "gui-distribution.yml")
    validation, upload = distribution.split("\n  assets:\n", 1)[1].split(
        "\n  publish:\n", 1
    )

    # CI contract: require the same target list that drove the installers,
    # and block uploads (including replacements) when feed validation fails.
    assert "artifact_name: ${{ fromJSON(inputs.targets) }}" in build
    assert "targets: ${{ inputs.targets }}" in build
    assert "value: ${{ jobs.tauri.outputs.targets }}" in build
    assert "needs: tauri" in validation
    assert "inputs.tag != ''" in validation.split("steps:", 1)[0]
    assert "ref: ${{ github.workflow_sha }}" in validation
    assert "EXPECTED_TARGETS: ${{ needs.tauri.outputs.targets }}" in validation
    assert '--expected-targets "$EXPECTED_TARGETS"' in validation
    assert "--allow-unsigned" not in distribution
    assert "continue-on-error" not in validation
    assert "gh release upload" in upload and "gh release upload" not in validation
    assert "Only Release preflight may supply assets for a draft." in upload


@pytest.mark.parametrize(
    ("event", "draft", "called", "selected"),
    [
        ("pull_request", False, False, {"mac-cert", "rust"}),
        ("pull_request", True, False, set()),
        ("workflow_dispatch", False, False, {"rust"}),
        ("workflow_dispatch", False, True, {"tauri"}),
    ],
)
def test_1929_gui_rust_and_installer_entry_points_remain_disjoint(
    event: str, draft: bool, called: bool, selected: set[str]
) -> None:
    workflow = WORKFLOWS / "gui-rust.yml"
    source = _load_yaml(workflow, base=True)
    installers = (
        called
        and source["on"]["workflow_call"]["inputs"]["build-installers"]["default"]
        == "true"
    )
    context = {
        "inputs.build-installers": installers,
        "cancelled()": False,
        "true": True,
        "github.event_name": event,
        "github.event.pull_request.draft": draft,
    }
    assert {
        name
        for name, job in source["jobs"].items()
        if "if" not in job
        or matches_workflow_condition(
            job["if"].removeprefix("${{").removesuffix("}}"), context
        )
    } == selected


def test_1929_weekly_crons_only_publish_their_own_measurement() -> None:
    workflow = WORKFLOWS / "ci_weekly_reports.yml"
    source = _load_yaml(workflow, base=True)
    publishers_by_schedule = {}
    for schedule in source["on"]["schedule"]:
        cron = schedule["cron"]
        jobs = source["jobs"]
        active = {
            name
            for name, job in jobs.items()
            if job.get("if")
            and matches_workflow_condition(job["if"], {"github.event.schedule": cron})
        }
        publishers_by_schedule[cron] = {
            job["name"] for job in jobs.values() if job.get("needs") in active
        }
    assert publishers_by_schedule == {
        "31 5 * * 1": {"Publish CI efficiency"},
        "43 6 * * 1": {"Publish test usefulness"},
    }

    concurrency = workflow_concurrency(workflow)

    def group(cron: str, run_id: str) -> str:
        return render_workflow_expressions(
            concurrency["group"],
            {"github.event.schedule": cron, "github.run_id": run_id},
        )

    usefulness = group("43 6 * * 1", "1")
    assert group("43 6 * * 1", "2") == usefulness
    assert len({usefulness, group("31 5 * * 1", "1"), group("31 5 * * 1", "2")}) == 3


@pytest.mark.parametrize(
    "workflow",
    [
        "ubuntu_ci.yml",
        "macos_ci.yml",
        "windows_ci.yml",
        "linux_arm64.yml",
    ],
)
def test_906_selected_tests_survive_shared_workflow_boundary(workflow: str) -> None:
    source = _workflow_text(policy.ROOT / ".github/workflows" / workflow)
    # CI contract: the shared suite must receive both PR selection and smoke mode.
    assert "uses: ./.github/workflows/os_tests.yml" in source
    assert "tests: ${{ inputs.tests || 'all' }}" in source
    assert "smoke-only: ${{ inputs.smoke-only == true }}" in source


@pytest.mark.parametrize("workflow", _WORKFLOW_YML_FILES, ids=lambda p: p.name)
def test_1038_started_main_pushes_are_never_cancelled(workflow: Path) -> None:
    if _event_path_filters(workflow, "push") is None:
        pytest.skip("No push trigger")
    if workflow.name == "mockup_previews.yml":
        pytest.skip("Only mockups branches, not main")
    concurrency = workflow_concurrency(workflow)
    if not concurrency:
        return
    # CI contract: only PR events may cancel started runs; main keeps one pending.
    cancel = concurrency["cancel-in-progress"]
    assert cancel in {
        "false",
        "${{ github.event_name == 'pull_request' }}",
        "${{ inputs.tag == '' && github.event_name == 'pull_request' }}",
    }, workflow.name


def test_1492_duration_matrix_leaves_queue_and_arm64_single_job() -> None:
    suite = _workflow_text(WORKFLOWS / "os_tests.yml")
    fallback = re.search(r"fromJSON\(inputs\.matrix \|\| '(.+)'\)", suite)
    assert fallback is not None
    assert [entry["label"] for entry in json.loads(fallback[1])] == ["all"]
    arm = _workflow_text(WORKFLOWS / "linux_arm64.yml")
    matrix = re.search(r"^      matrix: '(.+)'$", arm, re.MULTILINE)
    assert matrix is not None
    assert [entry["label"] for entry in json.loads(matrix[1])] == ["native"]
    plan = _workflow_text(WORKFLOWS / "pr_ci.yml").split("id: shards", 1)[1]
    assert "if: github.event_name == 'pull_request'" in plan.split("env:", 1)[0]
    assert "writer: ${{ strategy.job-index == 0 }}" in suite
    # #2841 partitions pass hashes by stand-in execution mode; the shard stays "all".
    assert 'cache-job "os=$OS tier=all shard=all stand-ins=$stand_in_mode"' in suite


@pytest.mark.parametrize(
    ("source", "error"),
    [
        ("jobs:\n  test:\n    timeout-minutes: 10\n", "top-level permissions"),
        (
            "permissions: {}\njobs:\n  test:\n    steps:\n"
            "      - run: |\n          timeout-minutes: 10\n",
            "test needs timeout-minutes",
        ),
        (
            "permissions: {}\njobs:\n  test:\n    timeout-minutes: 10\n    steps:\n"
            "      - {uses: 'actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1'} # v7.0.1\n",
            "checkout requires persist-credentials: false",
        ),
    ],
)
def test_1708_workflow_policy_checks_yaml_fields(source: str, error: str) -> None:
    errors = policy.validate_workflow(Path(".github/workflows/test.yml"), source)
    assert any(error in item for item in errors)


def test_1708_only_named_git_publishers_can_keep_checkout_credentials() -> None:
    source = (
        "permissions: {contents: read}\njobs:\n  tag:\n    timeout-minutes: 10\n"
        "    steps:\n      - name: Checkout for release tag\n"
        "        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
        "        with:\n          persist-credentials: true"
    )
    reason = " # allow-persist-credentials: Push the release tag.\n"
    release = Path(".github/workflows/release.yml")
    assert policy.validate_workflow(release, source + reason) == []
    assert any(
        "persist-credentials: false" in e
        for e in policy.validate_workflow(release, source)
    )
    assert any(
        "persist-credentials: false" in e
        for e in policy.validate_workflow(
            release.with_name("test.yml"), source + reason
        )
    )


@pytest.mark.parametrize("pinned", [False, True])
def test_1708_composite_docker_actions_require_image_digest(pinned: bool) -> None:
    ref = "alpine:3.22"
    if pinned:
        ref += "@sha256:" + "a" * 64
    errors = policy.validate_workflow(
        Path(".github/actions/container/action.yaml"),
        f"runs:\n  using: composite\n  steps:\n    - uses: 'docker://{ref}'\n",
    )
    if pinned:
        assert errors == []
    else:
        assert any("sha256 digest" in error for error in errors)


@pytest.mark.parametrize(
    ("image", "valid"),
    [
        ("Dockerfile", True),
        ("docker://alpine:3.22", False),
        ("docker://alpine@sha256:" + "a" * 64, True),
    ],
)
def test_1708_local_docker_action_uses_immutable_registry_image(
    image: str, valid: bool
) -> None:
    errors = policy.validate_workflow(
        Path(".github/actions/container/action.yml"),
        f"runs:\n  using: docker\n  image: '{image}'\n",
    )
    assert (not errors) == valid


@pytest.mark.parametrize(
    ("queue", "cancel", "error"),
    [
        ("max", "false", None),
        ("max", "true", "conflicts with cancel-in-progress"),
        ("all", "false", "queue must be max"),
    ],
)
def test_new_github_queue_schema_is_validated_despite_actionlint_lag(
    queue: str, cancel: str, error: str | None
) -> None:
    source = (
        "permissions: {}\n"
        f"concurrency: {{group: ci-observer, queue: {queue}, cancel-in-progress: {cancel}}}\n"
        "jobs:\n  test:\n    runs-on: ubuntu-latest\n    timeout-minutes: 10\n"
    )
    errors = policy.validate_workflow(Path(".github/workflows/test.yml"), source)
    if error is None:
        assert errors == []
    else:
        assert any(error in item for item in errors)


def test_1038_smoke_shares_setup_and_preserves_first_failure_evidence() -> None:
    source = _workflow_text(WORKFLOWS / "cli_smoke.yml")
    assert "matrix.check" not in source
    assert "check: [package, benchmark]" not in source
    assert source.count("uses: ./.github/actions/setup-pixi") == 1
    assert "run: pixi run package-smoke" in source
    benchmark = source.split("      - name: Run Benchmark\n", 1)[1]
    # A second failed step could mask a package regression as a known test flake.
    assert "if:" not in benchmark.split("      - name:", 1)[0]
    assert "tests/test_smoke_real_full.py --ci-require-real-data" in source


def test_1045_draft_review_request_never_executes_pr_code() -> None:
    source = _workflow_text(WORKFLOWS / "copilot_review_collaborators.yml")
    assert "pull_request_target:" in source
    assert "!github.event.pull_request.draft" not in source
    assert "author_association" in source
    assert "COLLABORATOR" in source and "MEMBER" in source
    assert "actions/checkout" not in source
    assert "gh pr edit" in source and "--add-reviewer @copilot" in source
    assert "permissions: {}" in source


def test_3112_only_the_collaborator_author_can_request_a_draft_review() -> None:
    workflow = _load_yaml(WORKFLOWS / "copilot_review_collaborators.yml", base=True)
    assert workflow["on"]["issue_comment"] == {"types": ["created"]}
    condition = workflow["jobs"]["request-review"]["if"]
    comment = condition.split("github.event_name == 'issue_comment'", 1)[1]
    assert "github.event.issue.pull_request &&" in comment
    assert "startsWith(github.event.comment.body, '/copilot-review')" in comment
    assert "github.event.comment.user.login == github.event.issue.user.login" in comment
    assert "github.event.comment.author_association" in comment
    assert "||" not in comment
    # The command is matched in the job condition; its text never reaches a shell.
    steps = json.dumps(workflow["jobs"]["request-review"]["steps"])
    assert "comment.body" not in steps


@pytest.mark.skipif(os.name == "nt", reason="the step runs in bash on Ubuntu")
@pytest.mark.parametrize(
    ("event_head", "reviewed", "requested"),
    [
        ("", "old", True),
        ("", "new", False),
        ("new", "old", True),
        ("new", "new", False),
    ],
)
def test_3112_review_request_skips_only_an_already_reviewed_head(
    tmp_path: Path, event_head: str, reviewed: str, requested: bool
) -> None:
    workflow = _load_yaml(WORKFLOWS / "copilot_review_collaborators.yml", base=True)
    script = workflow["jobs"]["request-review"]["steps"][0]["run"]
    log = tmp_path / "edits"
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f"  *pulls/7/reviews*) echo {reviewed} ;;\n"
        "  *pulls/7*) echo new ;;\n"
        f"  'pr edit '*) echo \"$*\" >> '{log}' ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    subprocess.run(
        ["bash", "-e", "-c", script],
        check=True,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GH_TOKEN": "test",
            "GH_REPO": "o/r",
            "PR": "7",
            "HEAD_SHA": event_head,
        },
    )
    assert log.exists() is requested


@pytest.mark.parametrize(
    "workflow",
    [
        "ubuntu_ci.yml",
        "macos_ci.yml",
        "windows_ci.yml",
        "linux_arm64.yml",
        "windows_arm64.yml",
    ],
)
def test_daily_backstop_runs_even_when_the_latest_main_sha_is_unchanged(
    workflow: str,
) -> None:
    path = WORKFLOWS / workflow
    source = _workflow_text(path)
    assert re.search(r'^  schedule:\n    - cron: "\d+ \d+ \* \* \*"', source, re.M)
    assert _event_path_filters(path, "workflow_dispatch") is not None
    assert _event_path_filters(path, "push") is None
    assert "outputs.skip" not in source
    name = source.splitlines()[0].removeprefix("name: ")
    observer = _workflow_text(WORKFLOWS / "rerun_lost_runners.yml")
    assert f"      - {name}\n" in observer


def test_1464_ubuntu_dispatch_reaches_the_full_backstop_through_reusable_calls() -> (
    None
):
    ubuntu = _workflow_text(WORKFLOWS / "ubuntu_ci.yml")
    backstop = ubuntu.split("\n  test-ubuntu:\n", 1)[1].split(
        "\n  test-ubuntu-balanced:", 1
    )[0]
    # A slow, failed or skipped guard cannot prevent a trusted full pytest run.
    assert "needs.nightly" not in backstop and "needs: nightly" not in backstop
    assert "main-backstop-candidate: " in backstop
    suite = _workflow_text(WORKFLOWS / "os_tests.yml")
    assert (
        "timeout-minutes: ${{ inputs.main-backstop-candidate && 80 || inputs.timeout-minutes }}"
        in suite
    )
    assert "TRUSTED_FULL_MAIN: ${{ steps.backstop.outputs.trusted }}" in suite
    assert "--cov-context=test --cov-config=.github/coverage-impact.ini" in suite
    for name in ("macos_ci.yml", "windows_ci.yml", "linux_arm64.yml", "cli_smoke.yml"):
        assert "main-backstop-candidate:" not in _workflow_text(WORKFLOWS / name)


def test_1929_keeps_nightly_replay_without_hosted_advisory_arms() -> None:
    suite = _workflow_text(WORKFLOWS / "os_tests.yml")
    steps = dict(
        re.findall(
            r"^      - name: ([^\n]+)\n(.*?)(?=^      - name: |\Z)", suite, re.M | re.S
        )
    )
    for name in (
        "Export Linux test observations",
        "Attribute failed daily Linux tests",
    ):
        assert "steps.backstop.outputs.trusted == 'true'" in steps[name]
    assert (
        "steps.regular-pytest.outcome == 'failure'"
        in steps["Attribute failed daily Linux tests"]
    )
    assert "ci_impact_shadow" not in suite
    assert "ci_impact_lines" not in suite


@pytest.mark.parametrize(
    ("mac_certificate", "move_modules", "runs_hosted"),
    [(True, "[]", False), (False, "[]", True), (True, '["old.module"]', True)],
)
def test_1929_trusted_mac_certification_replaces_only_the_regular_hosted_lane(
    mac_certificate: bool, move_modules: str, runs_hosted: bool
) -> None:
    jobs = _load_yaml(WORKFLOWS / "pr_ci.yml", base=False)["jobs"]
    macos_arm64 = render_workflow_expressions(
        jobs["changes"]["outputs"]["macos_arm64"],
        {
            "steps.diff.outputs.move_modules": move_modules,
            "steps.cert.outputs.macos_arm64": "true" if mac_certificate else "",
        },
    ).lower()
    condition = render_workflow_expressions(
        "${{ " + jobs["macos"]["if"] + " }}",
        {
            "github.event.pull_request.draft": False,
            "github.event_name": "pull_request",
            "needs.changes.outputs.macos_arm64": macos_arm64,
            "needs.changes.outputs.macos_tests": '["tests/test_table_writer.py"]',
            "needs.changes.result": "success",
            "needs.*.result": ("success", "skipped"),
            "cancelled()": False,
            "true": True,
        },
    )
    assert condition == str(runs_hosted)


def test_1045_move_import_collection_cannot_be_skipped_by_writer_certificates() -> None:
    source = _workflow_text(WORKFLOWS / "pr_ci.yml")
    for platform in ("linux_x64", "linux_arm64", "macos_arm64", "windows_x64"):
        output = re.search(rf"^      {platform}: (.+)$", source, re.MULTILINE)
        assert output is not None
        assert "steps.diff.outputs.move_modules == '[]' &&" in output[1]
        assert (
            render_workflow_expressions(
                output[1],
                {
                    "steps.diff.outputs.move_modules": '["wgsextract_cli.old"]',
                    "steps.cert.outputs.generic": "true",
                    f"steps.cert.outputs.{platform}": "true",
                },
            )
            .split()[-1]
            .lower()
            == "false"
        )


def test_1045_bundle_compatibility_keeps_affected_parser_dependencies() -> None:
    source = _workflow_text(WORKFLOWS / "os_tests.yml")
    bundle = source.split(
        "      - name: Check the app's bundle commands parse with this CLI", 1
    )[1]
    condition = bundle.splitlines()[1]
    assert "inputs.setup-checks ||" in condition
    assert "contains(inputs.tests, 'tests/test_cli_parser.py')" in condition


def test_1045_queue_smoke_is_required_instead_of_the_pr_windows_suite() -> None:
    source = _workflow_text(WORKFLOWS / "pr_ci.yml")
    windows = source.split("\n  windows:\n", 1)[1].split("\n  arm64:", 1)[0]
    assert "github.event_name == 'pull_request'" in windows
    required = source.split("\n  required:\n", 1)[1]
    needs = re.search(r"needs: \[([^]]+)\]", required)
    assert needs is not None and "queue-smoke" in needs[1]


@pytest.mark.parametrize(
    "workflow",
    [
        p
        for p in _WORKFLOW_YML_FILES
        if _event_path_filters(p, "pull_request") is not None
    ],
    ids=lambda p: p.name,
)
def test_1554_superseded_runs_cancel_only_for_the_same_pr(workflow: Path) -> None:
    concurrency = workflow_concurrency(workflow)

    def group(event: str, *, run_id: int, pr: int = 1554) -> str:
        assert matches_workflow_condition(
            concurrency["cancel-in-progress"].removeprefix("${{").removesuffix("}}"),
            {"inputs.build-installers": False, "github.event_name": event},
        ) == (event == "pull_request")
        rendered = render_workflow_expressions(
            concurrency["group"],
            {
                "inputs.build-installers": False,
                "github.event_name": event,
                "github.event.pull_request.number": str(pr),
                "github.event.pull_request.draft": False,
                "github.event.action": "synchronize",
                "github.run_id": str(run_id),
            },
        )
        return rendered

    pr_group = group("pull_request", run_id=101)
    assert pr_group == group("pull_request", run_id=102)
    assert pr_group != group("pull_request", run_id=101, pr=1555)
    for event in ("merge_group", "push", "schedule", "release", "workflow_dispatch"):
        assert group(event, run_id=101) != group(event, run_id=102)
        assert group(event, run_id=1554) != pr_group


def test_923_fork_code_cannot_write_certification_outputs() -> None:
    source = _workflow_text(WORKFLOWS / "pr_ci.yml")
    before_route = source.split("      - name: Route the complete PR diff", 1)[0]
    trusted, verifier = before_route.split(
        "      - name: Read writer certifications using only base code", 1
    )
    # CI trust contract: checkout base code and run it before any head checkout.
    assert "ref: ${{ github.event.pull_request.base.sha }}" in trusted
    assert "path: .certification-base" in trusted
    step = verifier.split("      - uses: actions/checkout@", 1)[0]
    assert "github.event.pull_request.head.repo.full_name == github.repository" in step
    assert "working-directory: .certification-base" in step
    assert "python3 -I scripts/ci_certifications.py" in step
    assert "else\n" in step and "retaining all hosted checks" in step


@pytest.mark.parametrize("workflow", _WORKFLOW_YML_FILES, ids=lambda p: p.name)
def test_936_late_draft_payload_cannot_supersede_readiness(workflow: Path) -> None:
    if all(
        _event_path_filters(workflow, event) is None
        for event in ("pull_request", "pull_request_target")
    ):
        pytest.skip("No PR trigger; draft payload cannot supersede readiness")
    concurrency = workflow_concurrency(workflow)
    if concurrency.get("cancel-in-progress", "false") == "false":
        pytest.skip("No cancelling workflow concurrency")
    ready = draft_concurrency_group(workflow, draft=False, action="ready_for_review")
    delayed = draft_concurrency_group(workflow, draft=True, action="synchronize")
    assert delayed != ready, workflow.name
    assert draft_concurrency_group(workflow, draft=False, action="synchronize") == ready
    assert (
        draft_concurrency_group(workflow, draft=True, action="converted_to_draft")
        == ready
    )


@pytest.mark.parametrize("indent", ["  ", "    "])
@pytest.mark.parametrize(
    "trigger",
    [
        "on:\n  pull_request:\n    types: [synchronize, ready_for_review]\n",
        "on:\n    pull_request: {types: [synchronize, ready_for_review]}\n",
        "on: {pull_request: {types: [synchronize, ready_for_review]}}\n",
    ],
)
def test_936_draft_race_regression_accepts_yaml_formatting(
    tmp_path: Path, indent: str, trigger: str
) -> None:
    workflow = tmp_path / "workflow.yml"
    workflow.write_text(
        trigger
        + "concurrency:\n"
        + f"{indent}group: pr-${{{{ github.event.pull_request.draft && github.event.action != 'converted_to_draft' && '-draft' || '' }}}}\n"
        + f"{indent}cancel-in-progress: true\n"
        + "jobs:\n  run:\n    steps:\n      - env:\n          group: not-workflow-concurrency\n",
        encoding="utf-8",
    )
    assert _event_path_filters(workflow, "pull_request") is not None
    assert draft_concurrency_group(workflow, draft=True, action="synchronize") != (
        draft_concurrency_group(workflow, draft=False, action="ready_for_review")
    )


@pytest.mark.parametrize("workflow", _WORKFLOW_YAML_FILES, ids=lambda p: p.name)
def test_910_pr_workflows_allocate_no_draft_runners_and_wake_on_readiness(
    workflow: Path,
) -> None:
    """Check scheduler gates, including reusable callers and failure summaries."""
    text = _workflow_text(workflow)
    if workflow.name == "copilot_review_collaborators.yml":
        pytest.skip("Owner-approved API-only draft review request (#1045)")
    if workflow.name == "priority_collaborator_prs.yml":
        # Label drafts without allowing this exception to run PR code or gain
        # broader permissions. Its only step is the reviewed API-only labeler.
        assert _event_path_filters(workflow, "pull_request_target") is not None
        assert _event_path_filters(workflow, "pull_request") is None
        assert not re.search(r"^\s*(?:-\s*)?uses:", text, re.MULTILINE)
        assert re.findall(r"^ *permissions:.*$", text, re.MULTILINE) == [
            "permissions: {}",
            "    permissions:",
        ]
        assert "    permissions:\n      pull-requests: write\n    steps:" in text
        assert len(re.findall(r"^\s*(?:-\s*)?run:", text, re.MULTILINE)) == 1
        return
    events = list(
        re.finditer(
            r"^  (pull_request(?:_target)?):\s*\n((?:    .*\n|\n)*)",
            text,
            re.MULTILINE,
        )
    )
    if not events:
        return
    for event in events:
        types = re.search(r"^    types: \[([^]]+)\]", event[2], re.MULTILINE)
        assert types and "ready_for_review" in types[1], workflow.name

    # The indentation is the Actions mapping structure, not step-level `if`s.
    jobs = re.split(r"^  ([\w-]+):\s*\n", text.split("\njobs:\n", 1)[1], flags=re.M)
    for name, body in zip(jobs[1::2], jobs[2::2], strict=True):
        match = re.search(r"^    if: (.*(?:\n      .*)*)", body, re.MULTILINE)
        expression = match[1] if match else ""
        if expression.startswith((">-", "|")):
            expression = " ".join(expression.splitlines()[1:])
        atoms = top_level_conjuncts(expression)
        draft_blocked = any(
            atom
            in {
                "github.event.pull_request.draft != true",
                "github.event.pull_request.draft == false",
                "!github.event.pull_request.draft",
            }
            for atom in atoms
        )
        non_pr_only = any(
            re.fullmatch(
                r"github\.event_name == '(?:workflow_dispatch|workflow_run|schedule|push|merge_group)'",
                atom,
            )
            for atom in atoms
        )
        assert draft_blocked or non_pr_only, (
            f"{workflow.name}: {name} can run on drafts"
        )


@pytest.mark.parametrize("job_name", ["workflow-smoke", "test", "selection-receipt"])
def test_910_shared_os_suite_skips_drafts_before_expanding_the_runner_matrix(
    job_name: str,
) -> None:
    workflow = _workflow_text(WORKFLOWS / "os_tests.yml")
    job = re.split(
        r"^  [\w-]+:\s*$",
        workflow.split(f"\n  {job_name}:\n", 1)[1],
        maxsplit=1,
        flags=re.MULTILINE,
    )[0]
    condition = re.search(r"^    if: (.*)", job, re.MULTILINE)
    assert condition
    assert "github.event.pull_request.draft != true" in top_level_conjuncts(
        condition[1]
    )


def test_910_setup_push_trigger_does_not_allocate_runners_for_draft_branches() -> None:
    setup = _workflow_text(WORKFLOWS / "copilot-setup-steps.yml")
    push = re.search(r"^  push:\n((?:    .*\n)*)", setup, re.MULTILINE)
    assert push
    branches = re.search(r"branches: \[([^]]+)\]", push[1])
    assert branches
    patterns = [pattern.strip().strip("'\"") for pattern in branches[1].split(",")]
    assert any(fnmatchcase("main", pattern) for pattern in patterns)
    assert not any(fnmatchcase("ci/draft-pr", pattern) for pattern in patterns)


@pytest.mark.parametrize("action", ["labeled", "unlabeled"])
def test_954_label_events_cannot_shadow_the_required_suite(action: str) -> None:
    assert "pr_ci.yml" not in triggered_workflows(
        [".github/workflows/pr_ci.yml"], "pull_request", action=action
    )


def test_954_late_skipped_draft_cannot_satisfy_pending_ready_required() -> None:
    workflow = _workflow_text(WORKFLOWS / "pr_ci.yml")
    required = workflow.split("\n  required:\n", 1)[1]
    name = re.search(r"^    name: (.+)$", required, re.MULTILINE)
    assert name
    condition = re.fullmatch(
        r"\$\{\{ github.event.pull_request.draft && '([^']+)' \|\| '([^']+)' \}\}",
        name[1],
    )
    assert condition, "Draft and ready suites must use distinct merge-check names"
    draft_name, ready_name = condition.groups()
    checks = [
        (ready_name, "pending"),
        (draft_name, "skipped"),
    ]
    # A skipped check is accepted by GitHub; it must not replace real validation.
    matching = [state for check_name, state in checks if check_name == "required"]
    assert matching == ["pending"]
    # GitHub can leave a skipped job's expression unrendered; that is safe too.
    assert name[1] != "required"


@pytest.mark.parametrize("job", ["required", "ready-gate"])
def test_876_summary_gates_stop_when_the_workflow_is_cancelled(job: str) -> None:
    workflow = _workflow_text(policy.ROOT / ".github/workflows/pr_ci.yml")
    block = workflow.split(f"\n  {job}:\n", 1)[1].split("\n  required:", 1)[0]
    condition = block.split("    if:", 1)[1].split("    runs-on:", 1)[0]
    # CI contract: !cancelled() overrides implicit success() without keeping
    # gates alive on workflow cancellation like always() does.
    assert "!cancelled()" in condition
    assert "always()" not in condition
    assert "success()" not in condition


def test_949_required_waits_for_area_gate_without_a_dependency_cycle() -> None:
    workflow = _workflow_text(WORKFLOWS / "pr_ci.yml")
    area, required = workflow.split("\n  ready-gate:\n", 1)[1].split(
        "\n  required:\n", 1
    )
    area_needs = re.search(r"^    needs: \[([^]]+)\]", area, re.MULTILINE)
    required_needs = re.search(r"^    needs: \[([^]]+)\]", required, re.MULTILINE)
    assert area_needs and required_needs
    # CI contract: branch protection must wait for the real area verdict.
    assert "ready-gate" in required_needs[1].split(", ")
    assert "required" not in area_needs[1].split(", ")
    assert {"macos", "windows", "arm64"} <= set(area_needs[1].split(", "))
    assert not {"smoke", "install"} & set(area_needs[1].split(", "))
    assert "EVENT_NAME: ${{ github.event_name }}" in required


@pytest.mark.parametrize(
    ("event", "static_result", "runs"),
    [
        ("pull_request", "success", True),
        ("pull_request", "skipped", True),
        ("pull_request", "failure", False),
        ("pull_request", "cancelled", False),
        ("merge_group", "success", False),
    ],
)
def test_3112_selected_pr_lanes_wait_for_static_checks(
    event: str, static_result: str, runs: bool
) -> None:
    jobs = _load_yaml(WORKFLOWS / "pr_ci.yml", base=False)["jobs"]
    static = {"python-lint", "ubuntu-lint", "ci-policy", "docs", "pages"}
    lanes = {"ubuntu", "windows", "macos", "arm64", "optional-tools"}
    assert static | lanes <= set(jobs["ready-gate"]["needs"])
    assert static <= set(jobs["required"]["needs"])
    for lane in lanes:
        job = jobs[lane]
        assert static | {"changes"} <= set(job["needs"])
        # Without a status function, Actions implicitly requires success()
        # and even one path-skipped dependency suppresses the lane.
        assert "!cancelled()" in top_level_conjuncts(job["if"])
        condition = render_workflow_expressions(
            "${{ " + job["if"] + " }}",
            {
                "github.event_name": event,
                "github.event.pull_request.draft": False,
                "cancelled()": False,
                "needs.changes.result": "success",
                "needs.*.result": ("success", static_result),
                "needs.changes.outputs.test_certified": "false",
                "needs.changes.outputs.macos_arm64": "false",
                "needs.changes.outputs.linux_arm64": "false",
                "needs.changes.outputs.windows_x64": "false",
                "needs.changes.outputs.optional_tests": "all",
                f"needs.changes.outputs.{lane}_tests": "all",
                "true": True,
            },
        )
        assert condition == str(runs), lane


def test_3112_ubuntu_lint_runs_once_before_pr_tests_and_independently_on_queue() -> (
    None
):
    jobs = _load_yaml(WORKFLOWS / "pr_ci.yml", base=False)["jobs"]
    lint = jobs["ubuntu-lint"]
    assert lint["needs"] == "changes"
    assert lint["uses"] == jobs["ubuntu"]["uses"] == "./.github/workflows/ubuntu_ci.yml"
    assert lint["with"]["tests"] == "[]"
    assert (
        jobs["ubuntu"]["with"]["tests"] == "${{ needs.changes.outputs.ubuntu_tests }}"
    )
    for event, tests, ci, runners, runs in (
        ("pull_request", "all", "false", "[]", True),
        ("pull_request", "[]", "true", "[]", True),
        ("pull_request", "[]", "false", "[]", False),
        ("merge_group", "[]", "false", '["ubuntu-latest"]', True),
    ):
        assert (
            matches_workflow_condition(
                lint["if"],
                {
                    "github.event_name": event,
                    "github.event.pull_request.draft": False,
                    "needs.changes.result": "success",
                    "needs.changes.outputs.ubuntu_tests": tests,
                    "needs.changes.outputs.ci": ci,
                    "needs.changes.outputs.queue_runners": runners,
                    "true": True,
                },
            )
            == runs
        )
    ubuntu = _load_yaml(WORKFLOWS / "ubuntu_ci.yml", base=False)
    for caller, runs in ((lint, True), (jobs["ubuntu"], False)):
        assert (
            matches_workflow_condition(
                ubuntu["jobs"]["lint"]["if"].removeprefix("${{").removesuffix("}}"),
                {
                    "cancelled()": False,
                    "inputs.optional-tools-only": False,
                    "inputs.pr-tests-only": caller["with"].get("pr-tests-only", False),
                },
            )
            == runs
        )


def test_optional_tools_run_only_for_uncertified_pull_requests() -> None:
    pr = _workflow_text(WORKFLOWS / "pr_ci.yml")
    optional_pr = pr.split("\n  optional-tools:\n", 1)[1].split("\n  ubuntu:", 1)[0]
    assert "github.event_name == 'pull_request'" in optional_pr
    assert "needs.changes.outputs.test_certified != 'true'" in optional_pr


def test_queue_smoke_cannot_invoke_the_hosted_pr_os_suites() -> None:
    pr = _workflow_text(WORKFLOWS / "pr_ci.yml")
    jobs = _load_yaml(WORKFLOWS / "pr_ci.yml", base=False)["jobs"]
    for lane in ("ubuntu", "windows", "macos", "arm64"):
        assert "github.event_name == 'pull_request'" in top_level_conjuncts(
            jobs[lane]["if"]
        )
    queue = pr.split("\n  queue-smoke:\n", 1)[1].split("\n  #", 1)[0]
    assert "fromJSON(needs.changes.outputs.queue_runners)" in queue
    assert "--collect-only" in queue
    assert "timeout-minutes: 10" in queue
    assert "environments: dev fastvep" in queue
    assert 'get_tool_path("fastvep")' in queue
    ubuntu = _workflow_text(WORKFLOWS / "ubuntu_ci.yml")
    lint = ubuntu.split("\n  lint:\n", 1)[1].split("\n  test-ubuntu:\n", 1)[0]
    assert "pixi run -e lint typecheck-platforms" in lint and "certified" not in lint
