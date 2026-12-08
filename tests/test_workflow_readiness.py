"""Focused workflow readiness regressions."""

import ast
import json
import re
from fnmatch import fnmatchcase
from pathlib import Path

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


def test_1495_windows_cert_does_not_skip_the_pinned_fresh_install() -> None:
    pr = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
    caller = pr.split("\n  windows:\n", 1)[1].split("\n\n", 1)[0]
    assert (
        "|| contains(needs.changes.outputs.windows_tests, 'tests/test_imputation.py')"
        in caller
    )
    assert "platform-certified:" in caller
    windows = (WORKFLOWS / "windows_ci.yml").read_text(encoding="utf-8")
    install, suite = windows.split("\n  imputation-install:\n", 1)[1].split(
        "\n  test-windows:\n", 1
    )
    assert "if: inputs.platform-certified" in install
    assert 'install: "false"' in install
    assert "pixi install --locked -e imputation" in install
    assert "!inputs.platform-certified" in suite


def workflow_concurrency(workflow: Path) -> dict[str, str]:
    """Read workflow-level concurrency without assuming a YAML indent width."""
    lines = workflow.read_text(encoding="utf-8").splitlines()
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
    workflow = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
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
    build = (WORKFLOWS / "gui-rust.yml").read_text(encoding="utf-8")
    distribution = (WORKFLOWS / "gui-distribution.yml").read_text(encoding="utf-8")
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


def render_matrix_array(expression: str, context: dict[str, str]) -> list:
    expression = " ".join(expression.splitlines())
    assert expression.startswith("${{ fromJSON(") and expression.endswith(") }}")
    json_expression = expression.removeprefix("${{ fromJSON(").removesuffix(") }}")
    return json.loads(
        render_workflow_expressions("${{ " + json_expression + " }}", context)
    )


@pytest.mark.parametrize("tag", ["", "v1.2.3"])
def test_gui_distribution_builds_intel_macos_only_for_a_release_tag(tag: str) -> None:
    distribution = yaml.load(
        (WORKFLOWS / "gui-distribution.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )["jobs"]
    call = distribution["tauri"]
    workflow = WORKFLOWS.parents[1] / call["uses"]
    source = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    defaults = source["on"]["workflow_call"]["inputs"]
    context = {
        "inputs.tag": render_workflow_expressions(
            call["with"]["tag"], {"inputs.tag": tag}
        ),
        "inputs.targets": call["with"].get("targets", defaults["targets"]["default"]),
    }
    matrix = source["jobs"]["tauri"]["strategy"]["matrix"]
    targets = set(render_matrix_array(matrix["artifact_name"], context))
    targets.difference_update(
        row["artifact_name"] for row in render_matrix_array(matrix["exclude"], context)
    )
    expected = {"tauri-linux", "tauri-macos-arm64", "tauri-windows"}
    if tag:
        expected.add("tauri-macos-x64")
    assert targets == expected
    assert matches_workflow_condition(distribution["assets"]["if"], context) is bool(
        tag
    )


@pytest.mark.parametrize("workflow", ["fastvep.yml", "vep_rs.yml"])
@pytest.mark.parametrize(
    ("event", "tag", "releasing"),
    [
        ("pull_request", "", False),
        ("push", "package-1", False),
        ("workflow_dispatch", "", False),
        ("workflow_dispatch", "package-1", True),
    ],
)
def test_conda_builds_intel_macos_only_on_publish_dispatch(
    workflow: str, event: str, tag: str, releasing: bool
) -> None:
    jobs = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"]
    context = {"github.event_name": event, "inputs.release_tag": tag}
    matrix = jobs["build"]["strategy"]["matrix"]
    rows = render_matrix_array(matrix["include"], context)
    platforms = {row["platform"] for row in rows}
    expected = {"linux-64", "linux-aarch64", "osx-arm64", "win-64"}
    intel_rows = [row["platform"] for row in rows if row["runner"] == "macos-15-intel"]
    if releasing:
        expected.add("osx-64")
    assert platforms == expected
    assert intel_rows == (["osx-64"] if releasing else [])
    assert matches_workflow_condition(jobs["publish"]["if"], context) is releasing


@pytest.mark.parametrize(
    ("event", "draft", "called", "selected"),
    [
        ("pull_request", False, False, {"rust"}),
        ("pull_request", True, False, set()),
        ("workflow_dispatch", False, False, {"rust"}),
        ("workflow_dispatch", False, True, {"tauri"}),
    ],
)
def test_1929_gui_rust_and_installer_entry_points_remain_disjoint(
    event: str, draft: bool, called: bool, selected: set[str]
) -> None:
    workflow = WORKFLOWS / "gui-rust.yml"
    source = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    installers = (
        called
        and source["on"]["workflow_call"]["inputs"]["build-installers"]["default"]
        == "true"
    )
    context = {
        "inputs.build-installers": installers,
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
    source = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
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
    source = (policy.ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8")
    # CI contract: the shared suite must receive both PR selection and smoke mode.
    assert "uses: ./.github/workflows/os_tests.yml" in source
    assert "tests: ${{ inputs.tests || 'all' }}" in source
    assert "smoke-only: ${{ inputs.smoke-only == true }}" in source


@pytest.mark.parametrize(
    "workflow", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name
)
def test_1038_started_main_pushes_are_never_cancelled(workflow: Path) -> None:
    if event_path_filters(workflow, "push") is None:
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
    suite = (WORKFLOWS / "os_tests.yml").read_text(encoding="utf-8")
    fallback = re.search(r"fromJSON\(inputs\.matrix \|\| '(.+)'\)", suite)
    assert fallback is not None
    assert [entry["label"] for entry in json.loads(fallback[1])] == ["all"]
    arm = (WORKFLOWS / "linux_arm64.yml").read_text(encoding="utf-8")
    matrix = re.search(r"^      matrix: '(.+)'$", arm, re.MULTILINE)
    assert matrix is not None
    assert [entry["label"] for entry in json.loads(matrix[1])] == ["native"]
    plan = (
        (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8").split("id: shards", 1)[1]
    )
    assert "if: github.event_name == 'pull_request'" in plan.split("env:", 1)[0]
    assert "writer: ${{ strategy.job-index == 0 }}" in suite
    assert 'cache-job "os=$OS tier=all shard=all"' in suite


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
    source = (WORKFLOWS / "cli_smoke.yml").read_text(encoding="utf-8")
    assert "matrix.check" not in source
    assert "check: [package, benchmark]" not in source
    assert source.count("uses: ./.github/actions/setup-pixi") == 1
    assert "run: pixi run package-smoke" in source
    benchmark = source.split("      - name: Run Benchmark\n", 1)[1]
    # A second failed step could mask a package regression as a known test flake.
    assert "if:" not in benchmark.split("      - name:", 1)[0]
    assert "tests/test_smoke_real_full.py --ci-require-real-data" in source


def test_1045_draft_review_request_never_executes_pr_code() -> None:
    source = (WORKFLOWS / "copilot_review_collaborators.yml").read_text(
        encoding="utf-8"
    )
    assert "pull_request_target:" in source
    assert "!github.event.pull_request.draft" not in source
    assert "author_association" in source
    assert "COLLABORATOR" in source and "MEMBER" in source
    assert "actions/checkout" not in source
    assert "gh pr edit" in source and "--add-reviewer @copilot" in source
    assert "permissions: {}" in source


@pytest.mark.parametrize(
    "workflow",
    [
        "ubuntu_ci.yml",
        "macos_ci.yml",
        "windows_ci.yml",
        "linux_arm64.yml",
    ],
)
def test_daily_backstop_runs_even_when_the_latest_main_sha_is_unchanged(
    workflow: str,
) -> None:
    path = WORKFLOWS / workflow
    source = path.read_text(encoding="utf-8")
    assert re.search(r'^  schedule:\n    - cron: "\d+ \d+ \* \* \*"', source, re.M)
    assert event_path_filters(path, "workflow_dispatch") is not None
    assert event_path_filters(path, "push") is None
    assert "outputs.skip" not in source
    name = source.splitlines()[0].removeprefix("name: ")
    observer = (WORKFLOWS / "rerun_lost_runners.yml").read_text(encoding="utf-8")
    assert f"      - {name}\n" in observer


def test_1464_ubuntu_dispatch_reaches_the_full_backstop_through_reusable_calls() -> (
    None
):
    ubuntu = (WORKFLOWS / "ubuntu_ci.yml").read_text(encoding="utf-8")
    backstop = ubuntu.split("\n  test-ubuntu:\n", 1)[1].split(
        "\n  test-ubuntu-balanced:", 1
    )[0]
    # A slow, failed or skipped guard cannot prevent a trusted full pytest run.
    assert "needs.nightly" not in backstop and "needs: nightly" not in backstop
    assert "main-backstop-candidate: " in backstop
    suite = (WORKFLOWS / "os_tests.yml").read_text(encoding="utf-8")
    assert (
        "timeout-minutes: ${{ inputs.main-backstop-candidate && 80 || inputs.timeout-minutes }}"
        in suite
    )
    assert "TRUSTED_FULL_MAIN: ${{ steps.backstop.outputs.trusted }}" in suite
    assert (
        'if [ "$TRUSTED_FULL_MAIN" = true ]; then\n            args+=(--cov-context=test'
        in suite
    )
    for name in ("macos_ci.yml", "windows_ci.yml", "linux_arm64.yml", "cli_smoke.yml"):
        assert "main-backstop-candidate:" not in (WORKFLOWS / name).read_text(
            encoding="utf-8"
        )


def test_1929_keeps_nightly_replay_without_hosted_advisory_arms() -> None:
    suite = (WORKFLOWS / "os_tests.yml").read_text(encoding="utf-8")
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
    jobs = yaml.safe_load((WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8"))["jobs"]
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
            "true": True,
        },
    )
    assert condition == str(runs_hosted)


def test_1045_move_import_collection_cannot_be_skipped_by_writer_certificates() -> None:
    source = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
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
    source = (WORKFLOWS / "os_tests.yml").read_text(encoding="utf-8")
    bundle = source.split(
        "      - name: Check the app's bundle commands parse with this CLI", 1
    )[1]
    condition = bundle.splitlines()[1]
    assert "inputs.setup-checks ||" in condition
    assert "contains(inputs.tests, 'tests/test_cli_parser.py')" in condition


def test_1045_queue_smoke_is_required_instead_of_the_pr_windows_suite() -> None:
    source = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
    windows = source.split("\n  windows:\n", 1)[1].split("\n  arm64:", 1)[0]
    assert "github.event_name == 'pull_request'" in windows
    required = source.split("\n  required:\n", 1)[1]
    needs = re.search(r"needs: \[([^]]+)\]", required)
    assert needs is not None and "queue-smoke" in needs[1]


@pytest.mark.parametrize(
    "workflow",
    [
        p
        for p in sorted(WORKFLOWS.glob("*.yml"))
        if event_path_filters(p, "pull_request") is not None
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
    source = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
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


@pytest.mark.parametrize(
    "workflow", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name
)
def test_936_late_draft_payload_cannot_supersede_readiness(workflow: Path) -> None:
    if all(
        event_path_filters(workflow, event) is None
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
    assert event_path_filters(workflow, "pull_request") is not None
    assert draft_concurrency_group(workflow, draft=True, action="synchronize") != (
        draft_concurrency_group(workflow, draft=False, action="ready_for_review")
    )


@pytest.mark.parametrize(
    "workflow", sorted(WORKFLOWS.glob("*.y*ml")), ids=lambda p: p.name
)
def test_910_pr_workflows_allocate_no_draft_runners_and_wake_on_readiness(
    workflow: Path,
) -> None:
    """Check scheduler gates, including reusable callers and failure summaries."""
    text = workflow.read_text(encoding="utf-8")
    if workflow.name == "copilot_review_collaborators.yml":
        pytest.skip("Owner-approved API-only draft review request (#1045)")
    if workflow.name == "priority_collaborator_prs.yml":
        # Label drafts without allowing this exception to run PR code or gain
        # broader permissions. Its only step is the reviewed API-only labeler.
        assert event_path_filters(workflow, "pull_request_target") is not None
        assert event_path_filters(workflow, "pull_request") is None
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
    workflow = (WORKFLOWS / "os_tests.yml").read_text(encoding="utf-8")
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
    setup = (WORKFLOWS / "copilot-setup-steps.yml").read_text(encoding="utf-8")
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
    workflow = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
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
    workflow = (policy.ROOT / ".github/workflows/pr_ci.yml").read_text(encoding="utf-8")
    block = workflow.split(f"\n  {job}:\n", 1)[1].split("\n  required:", 1)[0]
    condition = block.split("    if:", 1)[1].split("    runs-on:", 1)[0]
    # CI contract: !cancelled() overrides implicit success() without keeping
    # gates alive on workflow cancellation like always() does.
    assert "!cancelled()" in condition
    assert "always()" not in condition
    assert "success()" not in condition


def test_949_required_waits_for_area_gate_without_a_dependency_cycle() -> None:
    workflow = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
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


def test_optional_tools_run_only_for_uncertified_pull_requests() -> None:
    pr = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
    optional_pr = pr.split("\n  optional-tools:\n", 1)[1].split("\n  ubuntu:", 1)[0]
    assert "github.event_name == 'pull_request'" in optional_pr
    assert "needs.changes.outputs.test_certified != 'true'" in optional_pr


def test_queue_smoke_cannot_invoke_the_hosted_pr_os_suites() -> None:
    pr = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
    for lane in ("windows", "macos", "arm64"):
        condition = pr.split(f"\n  {lane}:\n", 1)[1].splitlines()[1]
        assert "'pull_request'" in condition or "!= 'merge_group'" in condition
    queue = pr.split("\n  queue-smoke:\n", 1)[1].split("\n  #", 1)[0]
    assert "fromJSON(needs.changes.outputs.queue_runners)" in queue
    assert "--collect-only" in queue
    assert "timeout-minutes: 10" in queue
    assert "environments: dev fastvep" in queue
    assert 'get_tool_path("fastvep")' in queue
    ubuntu = (WORKFLOWS / "ubuntu_ci.yml").read_text(encoding="utf-8")
    lint = ubuntu.split("\n  lint:\n", 1)[1].split("\n  test-ubuntu:\n", 1)[0]
    assert "pixi run -e lint typecheck-platforms" in lint and "certified" not in lint
