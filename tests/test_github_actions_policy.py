import ast as ast
import json as json
import os as os
import re as re
import shlex as shlex
import shutil as shutil
import subprocess as subprocess
import sys as sys
import textwrap as textwrap
from fnmatch import fnmatchcase as fnmatchcase
from pathlib import Path as Path
from typing import cast as cast

import pytest as pytest
import yaml as yaml

from scripts import validate_github_actions as policy
from scripts.check_remote_resources import live_test_targets as live_test_targets
from scripts.ci_cancel_stale_queue import main as cancel_stale_main
from scripts.ci_changes import routes as routes
from scripts.ci_codeql_scope import LANGUAGES as LANGUAGES
from scripts.ci_github import GitHub as GitHub
from scripts.ci_optional_tools import main as optional_main
from scripts.ci_optional_tools import require_executed as require_executed
from scripts.ci_workflow_paths import github_glob_matches as github_glob_matches
from scripts.ci_workflow_paths import github_paths_select as github_paths_select
from tests.ci_routing_helpers import stage_router


@pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None, reason="Ubuntu publisher shell"
)
def test_1046_failed_publisher_is_not_hidden_by_tee(tmp_path: Path) -> None:
    root = WORKFLOWS.parents[1]
    source = (WORKFLOWS / "mirror_download_resources.yml").read_text(encoding="utf-8")
    step = source.split("- name: Stream, hash and publish one resource\n", 1)[1].split(
        "- name:", 1
    )[0]
    body = textwrap.dedent(step.split("run: |\n", 1)[1])
    script = tmp_path / "publish-step.sh"
    script.write_text(body, encoding="utf-8")
    binary = tmp_path / "bin"
    binary.mkdir()
    pixi = binary / "pixi"
    pixi.write_text(f'#!/bin/sh\nshift 2\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")  # fmt: skip
    pixi.chmod(0o755)
    (tmp_path / "scripts").symlink_to(root / "scripts", target_is_directory=True)
    env = os.environ | {
        "PATH": f"{binary}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(root / "src"),
        "RESOURCE": "spliceai-hg38",
        "TAG": "download-resources-test",
    }
    # Match Actions: explicit bash adds pipefail; its default bash only adds -e.
    flags = (
        ["-o", "pipefail"] if re.search(r"^\s+shell:\s+bash\s*$", step, re.M) else []
    )
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", *flags, str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode != 0
    assert "upstream-only" in (tmp_path / "out/mirror/publish.log").read_text(encoding="utf-8")  # fmt: skip


@pytest.mark.parametrize(
    ("paths", "spliceai", "gene_lists"),
    [
        (["src/wgsextract_cli/core/annotation_resources.py"], True, False),
        (["src/wgsextract_cli/core/gene_lists.py"], False, True),
        (["src/wgsextract_cli/assets/report/gene_lists.json"], False, True),
        (
            [
                "src/wgsextract_cli/core/annotation_resources.py",
                "src/wgsextract_cli/assets/report/gene_lists.json",
            ],
            True,
            True,
        ),
        (["src/wgsextract_cli/core/constants.py"], False, False),
    ],
)
def test_1046_changed_resource_paths_retain_live_pr_behavior_checks(
    paths: list[str], spliceai: bool, gene_lists: bool
) -> None:
    targets = live_test_targets(paths)
    assert ("tests/test_remote_resources.py" in targets) is spliceai
    assert (
        any("test_built_in_gene_list_downloads" in target for target in targets)
        is gene_lists
    )
    source = (WORKFLOWS / "remote_resources.yml").read_text(encoding="utf-8")
    step = source.split(
        "- name: Check changed live SpliceAI and gene-list behavior\n", 1
    )[1]
    step = step.split("- name:", 1)[0]
    # CI contract: changed-URL filtering must not remove behavioral PR tests.
    assert "if: github.event_name == 'pull_request'" in step
    assert '--live-tests-base "$BASE_SHA"' in step


CI_POLICY = True
WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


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
    path = WORKFLOWS / "copilot_review_collaborators.yml"
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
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


@pytest.mark.skipif(shutil.which("gofmt") is None, reason="requires the Go toolchain")
@pytest.mark.parametrize(
    ("source", "expected", "listed"),
    [
        ("package example\n\nvar answer = 42\n", 0, False),
        ("package example\nvar answer=42\n", 1, True),
        ("package example\nfunc {\n", 2, False),
    ],
)
@pytest.mark.parametrize("changed_files", [False, True], ids=["ci", "hook"])
@pytest.mark.parametrize(
    "filename", ["example.go", ".example.go"], ids=["visible", "hidden"]
)
def test_2875_gofmt_check_rejects_unformatted_sources(
    tmp_path: Path,
    source: str,
    expected: int,
    listed: bool,
    changed_files: bool,
    filename: str,
) -> None:
    root = WORKFLOWS.parents[1]
    script = tmp_path / "scripts" / "ci_gofmt.py"
    script.parent.mkdir()
    shutil.copyfile(root / "scripts" / "ci_gofmt.py", script)
    go_file = tmp_path / "daemon" / "internal" / filename
    go_file.parent.mkdir(parents=True)
    go_file.write_bytes(source.encode("utf-8"))
    before = go_file.read_bytes()
    args = [str(go_file.relative_to(tmp_path))] if changed_files else []
    result = subprocess.run(
        [sys.executable, "scripts/ci_gofmt.py", *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected, result.stderr
    assert (filename in result.stdout) is listed
    assert go_file.read_bytes() == before


def test_2875_gofmt_hook_and_go_job_use_the_shared_check() -> None:
    root = WORKFLOWS.parents[1]
    config = yaml.safe_load(
        (root / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    hook = next(
        hook
        for repo in config["repos"]
        for hook in repo["hooks"]
        if hook["id"] == "gofmt"
    )
    # contract: the hook must use Pixi's Go-bearing dev environment and shared checker.
    assert shlex.split(hook["entry"]) == [
        "python",
        "scripts/run_pixi_hook.py",
        "dev",
        "python",
        "scripts/ci_gofmt.py",
    ]
    assert hook["language"] == "python"
    assert hook.get("pass_filenames", True)
    assert re.search(hook["files"], "daemon/internal/example.go")
    assert re.search(hook["files"], "daemon/example.go")
    assert not re.search(hook["files"], "other/example.go")
    workflow = yaml.safe_load((WORKFLOWS / "gui-ci.yml").read_text(encoding="utf-8"))
    assert "scripts/ci_gofmt.py" in workflow[True]["pull_request"]["paths"]
    steps = workflow["jobs"]["checks"]["steps"]
    setup = next(
        i
        for i, step in enumerate(steps)
        if step.get("uses") == "./.github/actions/setup-gui"
    )
    check = next(
        i for i, step in enumerate(steps) if step.get("name") == "Check Go formatting"
    )
    build = next(
        i
        for i, step in enumerate(steps)
        if step.get("name") == "Test and build wgsextractd"
    )
    assert setup < check < build
    assert steps[check]["run"] == "python3 scripts/ci_gofmt.py"
    assert steps[check]["working-directory"] == "."


@pytest.mark.parametrize("result", ["skipped", "failure", "error", "empty"])
def test_1199_optional_ci_rejects_skipped_or_empty_results(
    tmp_path: Path, result: str
) -> None:
    report = tmp_path / "result.xml"
    report.write_text(
        "<testsuites><testsuite>"
        + (
            f'<testcase name="contamination"><{result}/></testcase>'
            if result != "empty"
            else ""
        )
        + "</testsuite></testsuites>",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Optional-tool tests"):
        require_executed(report)
    report.write_text(
        '<testsuites><testsuite><testcase name="contamination"/></testsuite></testsuites>',
        encoding="utf-8",
    )
    require_executed(report)


def test_1199_optional_ci_is_cached_linux_only_and_required() -> None:
    source = (WORKFLOWS / "optional_tools.yml").read_text(encoding="utf-8")
    assert "runs-on: ubuntu-latest" in source
    assert "scope: optional-tools" in source and 'writer: "true"' in source
    assert (
        "environments: dev verifybamid2 freebayes longtr modkit expansionhunter"
        in source
    )
    steps = yaml.safe_load(source)["jobs"]["optional-tools"]["steps"]
    pixi = next(
        step["with"]
        for step in steps
        if step.get("uses") == "./.github/actions/setup-pixi"
    )
    assert pixi["base-scope"] == "cli"
    assert set(pixi["cache-path"].split()) == {
        f".pixi/envs/{env}" for env in pixi["environments"].split() if env != "dev"
    }
    assert "scripts/ci_optional_tools.py" in source
    pr = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
    assert "needs.changes.outputs.optional_tests != '[]'" in pr
    for name in ("ready-gate", "required"):
        job = pr.split(f"\n  {name}:\n", 1)[1]
        needs = re.search(r"^\s+needs: \[(.*)\]$", job, re.M)
        assert needs is not None and "optional-tools" in needs[1]
    ubuntu = (WORKFLOWS / "ubuntu_ci.yml").read_text(encoding="utf-8")
    optional = ubuntu.split("\n  optional-tools:\n", 1)[1].split("\n  imputation:", 1)[
        0
    ]
    assert "github.event_name != 'pull_request'" in optional
    assert "platform-certified" not in optional
    assert "optional-tools-only:" in ubuntu
    assert (
        "default: false"
        in ubuntu.split("optional-tools-only:", 1)[1].split("permissions:", 1)[0]
    )
    for job_name in ("lint", "test-ubuntu", "imputation", "ont-hg002"):
        job = ubuntu.split(f"\n  {job_name}:\n", 1)[1]
        condition = re.search(r"^\s+if: (.*)$", job, re.M)
        assert condition is not None
        assert "!inputs.optional-tools-only" in top_level_conjuncts(condition[1])
    for workflow in ("macos_ci.yml", "windows_ci.yml", "linux_arm64.yml"):
        assert "optional_tools.yml" not in (WORKFLOWS / workflow).read_text(encoding="utf-8")  # fmt: skip


def test_1199_missing_optional_tool_fails_before_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Tool availability is the OS boundary; missing binaries must not become
    # successful pytest invocations whose integration fixture was skipped.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "wgsextract_cli.core.dependencies.get_tool_path", lambda tool: None
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["optional-tools", "--selection", '["tests/test_contamination.py"]'],
    )
    with pytest.raises(
        ValueError, match="Required optional CI tool missing: verifybamid2"
    ):
        optional_main()
    assert not list((tmp_path / "out/optional-tools").glob("*.xml"))


def top_level_conjuncts(expression: str) -> list[str]:
    """Find mandatory conditions without treating a nested OR as a bypass."""
    expression = expression.strip().removeprefix("${{").removesuffix("}}").strip()
    atoms = []
    start = depth = 0
    quoted = False
    for index, character in enumerate(expression):
        if character == "'":
            quoted = not quoted
        if quoted:
            continue
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif depth == 0 and expression[index : index + 2] == "||":
            return []
        elif depth == 0 and expression[index : index + 2] == "&&":
            atoms.append(expression[start:index].strip())
            start = index + 2
    atoms.append(expression[start:].strip())
    return atoms


def write_workflow(root: Path, uses: str) -> None:
    directory = root / ".github" / "workflows"
    directory.mkdir(parents=True)
    (directory / "test.yml").write_text(
        f"permissions: {{}}\njobs:\n  test:\n    timeout-minutes: 10\n    steps:\n      - {uses}\n",
        encoding="utf-8",
    )


def test_dependabot_can_update_pin_and_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_workflow(
        tmp_path,
        "uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0",
    )
    monkeypatch.setattr(policy, "ROOT", tmp_path)
    assert policy.validate_workflows() == []


@pytest.mark.parametrize(
    ("uses", "error"),
    [
        ("uses: actions/checkout@v7.0.1 # v7.0.1", "full commit SHA"),
        ("uses: actions/checkout@3d3c42e # v7.0.1", "full commit SHA"),
        (
            "uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
            "version comment",
        ),
        (
            "uses: unknown/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1",
            "ALLOWED_ACTIONS",
        ),
    ],
)
def test_remote_action_policy_rejects_unsafe_or_unreviewed_refs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    uses: str,
    error: str,
) -> None:
    write_workflow(tmp_path, uses)
    monkeypatch.setattr(policy, "ROOT", tmp_path)
    assert any(error in item for item in policy.validate_workflows())


def test_composite_actions_are_held_to_the_same_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    action = tmp_path / ".github" / "actions" / "build" / "apt-install"
    action.mkdir(parents=True)
    (action / "action.yml").write_text(
        "runs:\n  using: composite\n  steps:\n"
        "    - uses: actions/cache/restore@v6.1.0 # v6.1.0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(policy, "ROOT", tmp_path)
    assert any("full commit SHA" in item for item in policy.validate_workflows())


@pytest.mark.parametrize(
    ("uses", "wrapper"),
    [
        (
            "prefix-dev/setup-pixi@9936258fee697aff89b3fed6ca1f80a382ef694e # v0.11.3",
            "setup-pixi",
        ),
        (
            "actions/setup-node@949feb2413d6458794dcd2491c4babbbce0c15c1 # v7.1.0",
            "setup-gui",
        ),
        (
            "Swatinem/rust-cache@d1527c8f67ef9af357290475d4af4b0fab8f12e0 # v2.9.3",
            "rust-cache",
        ),
    ],
)
def test_wrapped_actions_are_used_only_through_the_shared_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uses: str, wrapper: str
) -> None:
    """Issue 822: direct steps bypassed the shared pin and cache policy."""
    uses = f"uses: {uses}"
    write_workflow(tmp_path, uses)
    action = tmp_path / ".github" / "actions" / wrapper
    action.mkdir(parents=True)
    (action / "action.yml").write_text(
        f"runs:\n  using: composite\n  steps:\n    - {uses}\n", encoding="utf-8"
    )
    monkeypatch.setattr(policy, "ROOT", tmp_path)
    errors = policy.validate_workflows()
    assert len(errors) == 1
    assert "test.yml" in errors[0] and f"./.github/actions/{wrapper}" in errors[0]


@pytest.mark.parametrize(
    ("workflow", "action"),
    [
        ("gui-rust", "rust-cache"),
        ("gui-tauri-installer", "rust-cache"),
        ("linux_aligners", "compiler-cache"),
        ("macos_aligners", "compiler-cache"),
        ("linux_deepvariant", "compiler-cache"),
        ("macos_deepvariant", "compiler-cache"),
        ("windows_tools", "compiler-cache"),
        ("glimpse2", "compiler-cache"),
    ],
)
def test_916_expensive_builds_use_trusted_shared_cache(
    workflow: str, action: str
) -> None:
    text = (policy.ROOT / f".github/workflows/{workflow}.yml").read_text(encoding="utf-8")  # fmt: skip
    if workflow == "gui-rust":
        text = text.split("\n  tauri:\n", 1)[1]
    # CI contract: compile jobs cannot bypass the shared trust boundary.
    assert f"uses: ./.github/actions/{action}" in text
    assert "uses: actions/cache" not in text


@pytest.mark.parametrize("action", ["compiler-cache", "rust-cache"])
@pytest.mark.parametrize(
    ("ref", "event", "actor", "expected"),
    [
        ("refs/pull/916/merge", "pull_request", "theontho", False),
        ("refs/pull/916/merge", "pull_request", "external", False),
        ("refs/heads/feature", "push", "theontho", False),
        ("refs/tags/v1.0.0", "push", "theontho", False),
        ("refs/heads/main", "push", "theontho", True),
        ("refs/heads/main", "schedule", "theontho", True),
        ("refs/heads/main", "pull_request_target", "theontho", False),
        ("refs/heads/main", "pull_request", "theontho", False),
        ("refs/heads/ci/916-compiler-cache", "pull_request", "theontho", False),
        ("refs/heads/ci/916-compiler-cache", "push", "theontho", False),
        ("refs/heads/ci/916-compiler-cache", "workflow_dispatch", "external", False),
        ("refs/heads/ci/916-compiler-cache", "workflow_dispatch", "theontho", True),
    ],
)
def test_916_pr_refs_cannot_save_compiler_caches(
    action: str, ref: str, event: str, actor: str, expected: bool
) -> None:
    text = (policy.ROOT / f".github/actions/{action}/action.yml").read_text(encoding="utf-8")  # fmt: skip
    if action == "rust-cache":
        condition = text.split("save-if:", 1)[1]
    else:
        condition = text.split("- name: Save successful compiler objects", 1)[1]
        condition = condition.split("uses:", 1)[0]
    values: dict[str, str | bool] = {
        "github.ref": ref,
        "github.event_name": event,
        "github.actor": actor,
        "inputs.phase": "save",
        "inputs.writer": "true",
    }
    condition = (
        condition.split("if:", 1)[-1]
        .replace(">-", "")
        .replace("${{", "")
        .replace("}}", "")
    )
    assert matches_workflow_condition(condition, values) is expected
    if ref.startswith("refs/pull/"):
        assert re.search(r"measure-916-[a-z]+-v1", text)


def matches_workflow_condition(condition: str, values: dict[str, str | bool]) -> bool:
    for name, value in values.items():
        condition = condition.replace(name, repr(value))
    condition = condition.replace("&&", " and ").replace("||", " or ")
    condition = re.sub(r"!(?!=)", " not ", condition)
    tree = ast.parse(" ".join(condition.split()), mode="eval")

    # Evaluate only the boolean/comparison subset, never execute workflow code.
    def matches(node: ast.AST) -> bool | str:
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bool)):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not matches(node.operand)
        if isinstance(node, ast.BoolOp):
            truth_values = [bool(matches(value)) for value in node.values]
            return (
                all(truth_values) if isinstance(node.op, ast.And) else any(truth_values)
            )
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            left, right = matches(node.left), matches(node.comparators[0])
            if isinstance(left, str) and isinstance(right, str):
                left, right = left.lower(), right.lower()
            if isinstance(node.ops[0], ast.Eq):
                return left == right
            if isinstance(node.ops[0], ast.NotEq):
                return left != right
        raise AssertionError(f"Unreviewed workflow condition: {ast.dump(node)}")

    return bool(matches(tree.body))


MAIN_PUSH_WORKFLOWS = {
    "gitleaks.yml",
    "codeql.yml",
    "auto_merge_watch.yml",
    "release.yml",
    "pages.yml",
    "copilot-setup-steps.yml",
    "warm_daemon_cache.yml",
}


def test_1552_pages_deploy_requires_visible_artifact_from_its_build() -> None:
    source = (WORKFLOWS / "pages.yml").read_text(encoding="utf-8")
    build, deploy, *_ = re.split(r"\n  [\w-]+:\n", source.split("\njobs:\n", 1)[1])
    assert deploy.startswith("    needs: build\n")
    condition = deploy.split("\n    if: ", 1)[1].splitlines()[0]
    assert set(top_level_conjuncts(condition)) == {
        "!cancelled()",
        "needs.build.result == 'success'",
        "needs.build.outputs.artifact-id != ''",
        "needs.build.outputs.artifact-name != ''",
    }
    assert "github-pages-${GITHUB_RUN_ATTEMPT}" in build
    assert "artifact-id: ${{ steps.upload.outputs.artifact_id }}" in build
    assert "artifact-name: ${{ steps.artifact.outputs.name }}" in build
    verify, publish = deploy.split("uses: actions/deploy-pages@", 1)
    assert "artifact_name: ${{ needs.build.outputs.artifact-name }}" in publish
    first_check, retry = verify.split("- name: Verify the uploaded artifact again", 1)
    for check in (first_check, retry):
        assert "uses: actions/download-artifact@" in check
        assert "artifact-ids: ${{ needs.build.outputs.artifact-id }}" in check
        assert "github-token:" not in check
    assert "if: steps.check-artifact.outcome == 'failure'" in retry
    assert "continue-on-error:" not in retry + publish
    assert "always()" not in deploy


def test_pages_publish_when_the_screenshot_job_fails() -> None:
    jobs = yaml.safe_load((WORKFLOWS / "pages.yml").read_text(encoding="utf-8"))["jobs"]
    assert jobs["build"]["needs"] == jobs["sync-main-site"]["needs"] == "screenshot"
    # A failed job skips everything downstream of it unless the condition has a status check.
    for name in ("build", "deploy", "sync-main-site"):
        assert "!cancelled()" in top_level_conjuncts(jobs[name]["if"]), name
    assert "github.ref == 'refs/heads/main'" in top_level_conjuncts(
        jobs["sync-main-site"]["if"]
    )


def yaml_flow_value(text: str) -> object:
    """Read flow lists/maps and string scalars used by event filters."""
    tokens = re.findall(
        r""""(?:\\.|[^"\\])*"|'(?:''|[^'])*'|[{}\[\],:]|[^{}\[\],:\s]+""", text
    )
    index = 0

    def parse() -> object:
        nonlocal index
        token = tokens[index]
        index += 1
        if token in ("[", "{"):
            closing = "]" if token == "[" else "}"
            items: list[object] = []
            mapping: dict[str, object] = {}
            while tokens[index] != closing:
                item = parse()
                if token == "{":
                    assert isinstance(item, str) and tokens[index] == ":"
                    index += 1
                    mapping[item] = parse()
                else:
                    items.append(item)
                if tokens[index] == closing:
                    break
                assert tokens[index] == ","
                index += 1
            index += 1
            return mapping if token == "{" else items
        if token.startswith('"'):
            return json.loads(token)
        if token.startswith("'"):
            return token[1:-1].replace("''", "'")
        return None if token in ("null", "~") else token

    result = parse()
    assert index == len(tokens), f"Unsupported YAML flow value: {text!r}"
    return result


def event_path_filters(workflow: Path, event: str) -> dict[str, list[str]] | None:
    """Read block/flow event filters without adding docs-job dependencies."""
    on = re.search(
        r"^(?:on|'on'|\"on\"):(?P<value>[^\n]*)$", workflow.read_text(encoding="utf-8"), re.MULTILINE
    )  # fmt: skip
    assert on is not None, f"Unsupported event syntax in {workflow.name}"
    filter_keys = {
        "branches",
        "branches-ignore",
        "paths",
        "paths-ignore",
        "tags",
        "tags-ignore",
        "types",
    }

    def filters_from(value: object) -> dict[str, list[str]]:
        if value is None:
            return {}
        assert isinstance(value, dict), workflow.name
        filters = {}
        for key in filter_keys & value.keys():
            patterns = value[key]
            assert isinstance(patterns, list) and all(
                isinstance(pattern, str) for pattern in patterns
            ), workflow.name
            filters[key] = cast(list[str], patterns)
        return filters

    inline = on["value"].partition("#")[0].strip()
    if inline:
        events = yaml_flow_value(inline)
        if isinstance(events, str):
            return {} if event == events else None
        if isinstance(events, list):
            return {} if event in events else None
        assert isinstance(events, dict), workflow.name
        return filters_from(events[event]) if event in events else None

    text = workflow.read_text(encoding="utf-8")
    lines = text[on.end() :].splitlines()
    in_event = False
    filters: dict[str, list[str]] = {}
    list_key = None
    event_indent = None
    key_indent = None
    for line in lines:
        content = line.partition("#")[0].rstrip()
        if not content.strip():
            continue
        indent = len(content) - len(content.lstrip())
        if indent == 0:
            break
        if event_indent is None:
            event_indent = indent
        if indent == event_indent:
            if in_event:
                break
            name, _, value = content.strip().partition(":")
            in_event = name.strip("'\"") == event
            if in_event and value.strip():
                return filters_from(yaml_flow_value(value.strip()))
            continue
        if not in_event:
            continue
        if list_key is not None and content.strip().startswith("- "):
            assert key_indent is not None and indent >= key_indent, workflow.name
            filters[list_key].append(cast(str, yaml_flow_value(content.strip()[2:])))
            continue
        if key_indent is None:
            key_indent = indent
        if indent == key_indent:
            key, _, value = content.strip().partition(":")
            list_key = key if key in filter_keys else None
            if list_key is not None:
                filters[list_key] = []
                if value.strip():
                    filters.update(
                        filters_from({list_key: yaml_flow_value(value.strip())})
                    )
                    list_key = None
    return filters if in_event else None


def triggered_workflows(
    paths: list[str], event: str = "push", *, action: str = "synchronize"
) -> set[str]:
    selected = set()
    for workflow in (policy.ROOT / ".github/workflows").glob("*.yml"):
        push = event_path_filters(workflow, event)
        if push is None:
            continue
        if event in {"pull_request", "pull_request_target"}:
            types = push.get("types", ["opened", "synchronize", "reopened"])
            if action not in types:
                continue
        if event == "push" and tags_only(push):
            continue
        assert not ("paths" in push and "paths-ignore" in push), workflow.name
        if "branches" in push and not github_paths_select(["main"], push["branches"]):
            continue
        if "branches-ignore" in push and github_paths_select(
            ["main"], push["branches-ignore"]
        ):
            continue
        if "paths" in push and not github_paths_select(paths, push["paths"]):
            continue
        if "paths-ignore" in push and all(
            any(github_glob_matches(path, pattern) for pattern in push["paths-ignore"])
            for path in paths
        ):
            continue
        selected.add(workflow.name)
    return selected


def tags_only(filters: dict[str, list[str]]) -> bool:
    return bool(
        {"tags", "tags-ignore"} & filters.keys()
        and not {"branches", "branches-ignore"} & filters.keys()
    )


def test_main_branch_push_allowlist_is_independent_of_changed_paths() -> None:
    def allows_main(workflow: Path) -> bool:
        filters = event_path_filters(workflow, "push")
        if filters is None or tags_only(filters):
            return False
        return github_paths_select(["main"], filters.get("branches", ["**"])) and not (
            github_paths_select(["main"], filters.get("branches-ignore", []))
        )

    assert {
        workflow.name for workflow in WORKFLOWS.glob("*.yml") if allows_main(workflow)
    } == MAIN_PUSH_WORKFLOWS


@pytest.mark.parametrize(
    ("action", "relabels"),
    [
        ("opened", True),
        ("reopened", True),
        ("ready_for_review", True),
        ("converted_to_draft", True),
        ("synchronize", False),
        ("unlabeled", False),
    ],
)
def test_collaborator_priority_is_restored_only_on_pr_lifecycle_events(
    action: str, relabels: bool
) -> None:
    workflows = triggered_workflows([], "pull_request_target", action=action)
    assert ("priority_collaborator_prs.yml" in workflows) is relabels


QUEUE = "gh-readonly-queue/main/pr-"


class QueueServer(GitHub):
    """Merge-queue API boundary: run status changes are the observable result."""

    def __init__(self, refs: list[str], runs: dict[int, str]) -> None:
        super().__init__("WGSExtract/wgsextract-cli")
        self.refs = refs
        self.runs = {
            run: {"branch": branch, "status": "in_progress"}
            for run, branch in runs.items()
        }
        self.fail: str | None = None

    def request(self, method: str, path: str, data: object = None) -> object:
        path = path.removeprefix(f"repos/{self.repository}/")
        if self.fail and path.startswith(self.fail):
            raise RuntimeError("HTTP 502")
        if path.startswith("git/matching-refs/heads/gh-readonly-queue/main"):
            return [{"ref": f"refs/heads/{ref}"} for ref in self.refs]
        if path.startswith("actions/workflows/pr_ci.yml/runs"):
            status = re.search(r"status=(\w+)", path)
            assert status is not None and "event=merge_group" in path
            return {
                "workflow_runs": [
                    {"id": run, "head_branch": item["branch"]}
                    for run, item in self.runs.items()
                    if item["status"] == status[1]
                ]
            }
        cancel = re.fullmatch(r"actions/runs/(\d+)/cancel", path)
        assert cancel is not None and method == "POST"
        self.runs[int(cancel[1])]["status"] = "cancelled"
        return None

    def run_cleanup(self, own: str) -> int:
        return cancel_stale_main(
            [
                "--repository",
                self.repository,
                "--workflow",
                "pr_ci.yml",
                "--base",
                "refs/heads/main",
                "--run-id",
                "1",
                "--ref",
                f"refs/heads/{own}",
            ],
            self,
        )

    def status(self) -> dict[int, str]:
        return {run: item["status"] for run, item in self.runs.items()}


def test_1373_only_runs_of_deleted_queue_refs_are_cancelled() -> None:
    live, stale = f"{QUEUE}2-b", f"{QUEUE}1-a"
    server = QueueServer(
        [f"{QUEUE}3-c", live], {1: f"{QUEUE}3-c", 2: live, 3: stale, 4: "main"}
    )
    assert server.run_cleanup(f"{QUEUE}3-c") == 0
    assert server.status() == {
        1: "in_progress",
        2: "in_progress",
        3: "cancelled",
        4: "in_progress",
    }


@pytest.mark.parametrize(
    ("refs", "fail"),
    [
        ([], None),  # this run's own ref is missing: the snapshot is not trusted
        ([f"{QUEUE}3-c"] + [f"{QUEUE}{n}" for n in range(99)], None),  # truncated?
        ([f"{QUEUE}3-c"], "git/"),
        ([f"{QUEUE}3-c"], "actions/workflows/"),
    ],
)
def test_1373_untrusted_or_failed_lookups_cancel_nothing_and_never_fail(
    refs: list[str], fail: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    server = QueueServer(refs, {1: f"{QUEUE}3-c", 3: f"{QUEUE}1-a"})
    server.fail = fail
    assert server.run_cleanup(f"{QUEUE}3-c") == 0
    assert server.status()[3] == "in_progress"
    assert "::warning::" in capsys.readouterr().out


def test_1373_failed_cancel_is_a_warning_not_a_failed_merge_group(
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = QueueServer([f"{QUEUE}3-c"], {1: f"{QUEUE}3-c", 3: f"{QUEUE}1-a"})
    server.fail = "actions/runs/"
    assert server.run_cleanup(f"{QUEUE}3-c") == 0
    assert "::warning::Could not cancel stale run 3" in capsys.readouterr().out


def test_1373_queue_cleanup_has_write_access_alone_and_cannot_gate_required() -> None:
    source = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
    jobs = re.split(r"\n  (?=[a-z][\w-]*:\n)", source.split("\njobs:\n", 1)[1])
    writers = [job.split(":", 1)[0] for job in jobs if "actions: write" in job]
    assert writers == ["cancel-stale-queue"]
    cleanup = next(job for job in jobs if job.startswith("cancel-stale-queue:"))
    assert "if: github.event_name == 'merge_group'" in cleanup
    assert "continue-on-error: true" in cleanup
    # contract: the actions: write token never runs queued (unmerged) PR code.
    assert "ref: ${{ github.event.merge_group.base_sha }}" in cleanup
    for job in jobs:
        needs = re.search(r"^    needs: (.+)$", job, re.M)
        assert needs is None or "cancel-stale-queue" not in needs[1]


def test_1545_area_required_cannot_release_dependent_runner_jobs() -> None:
    source = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
    needs = re.findall(r"^    needs:\s*([^\n]*(?:\n      [^\n]*)*)", source, re.M)
    assert all(not re.search(r"(?<![\w-])required(?![\w-])", entry) for entry in needs)


def test_2007_required_gate_reads_every_needed_result_without_job_outputs() -> None:
    source = (WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8")
    job = source.split("\n  required:\n", 1)[1]
    job = job.split("\n  ", 1)[0] if re.match(r"\S", job) else job
    needs = re.search(r"^\s+needs: \[(.*)\]$", job, re.M)
    assert needs is not None
    needed = [name.strip() for name in needs[1].split(",")]
    # contract: whole `needs` (with every job output) overflowed the env limit (#2007)
    assert "toJSON(needs)" not in job
    results = dict(
        re.findall(r'"([\w-]+)": "\$\{\{ needs\.([\w-]+)\.result \}\}"', job)
    )
    assert sorted(results) == sorted(needed)
    assert all(key == value for key, value in results.items())


def test_weekly_pixi_refresh_sets_up_go_before_test_ci() -> None:
    """Weekly Pixi refresh runs test-ci (including Go policy/daemon tests), so it
    must install the Go toolchain pinned by daemon/go.mod before validation."""
    workflow = yaml.safe_load(
        (WORKFLOWS / "pixi_updates.yml").read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["refresh"]["steps"]
    setup_idx = next(
        (
            idx
            for idx, step in enumerate(steps)
            if step.get("uses") == "./.github/actions/setup-wgsextractd"
            and str((step.get("with") or {}).get("require-go", "")).lower() == "true"
        ),
        None,
    )
    validate_idx = next(
        (
            idx
            for idx, step in enumerate(steps)
            if "pixi run test-ci" in str(step.get("run", ""))
        ),
        None,
    )
    assert validate_idx is not None
    assert setup_idx is not None and setup_idx < validate_idx


def test_sota10_workflow_hardening_rejects_injection_broad_perms_and_dangerous_checkout() -> (
    None
):
    """SOTA-10: static workflow hardening catches template-injection,
    excessive-permissions, dangerous-triggers, and missing Dependabot cooldowns."""
    bad_injection = (
        "on: pull_request\n"
        "permissions: {}\n"
        "jobs:\n"
        "  t:\n"
        "    timeout-minutes: 5\n"
        "    steps:\n"
        "      - run: echo ${{ github.event.pull_request.title }}\n"
    )
    assert any(
        "template-injection" in err
        for err in policy.validate_workflow(
            Path(".github/workflows/t.yml"), bad_injection
        )
    )

    good_env = (
        "on: pull_request\n"
        "permissions: {}\n"
        "jobs:\n"
        "  t:\n"
        "    timeout-minutes: 5\n"
        "    steps:\n"
        "      - env:\n"
        "          TITLE: ${{ github.event.pull_request.title }}\n"
        '        run: echo "$TITLE"\n'
    )
    assert policy.validate_workflow(Path(".github/workflows/t.yml"), good_env) == []

    bad_perms = (
        "on: push\n"
        "permissions: write-all\n"
        "jobs:\n"
        "  t:\n"
        "    timeout-minutes: 5\n"
        "    steps:\n"
        "      - run: echo ok\n"
    )
    assert any(
        "excessive-permissions" in err
        for err in policy.validate_workflow(Path(".github/workflows/t.yml"), bad_perms)
    )

    bad_prt = (
        "on:\n"
        "  pull_request_target:\n"
        "permissions: {}\n"
        "jobs:\n"
        "  t:\n"
        "    timeout-minutes: 5\n"
        "    steps:\n"
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
        "        with:\n"
        "          ref: ${{ github.event.pull_request.head.sha }}\n"
        "          persist-credentials: false\n"
    )
    assert any(
        "dangerous-triggers" in err
        for err in policy.validate_workflow(Path(".github/workflows/t.yml"), bad_prt)
    )

    bad_dependabot = (
        "version: 2\n"
        "updates:\n"
        "  - package-ecosystem: pip\n"
        "    directory: /\n"
        "    schedule:\n"
        "      interval: weekly\n"
    )
    assert any(
        "cooldown.default-days" in err
        for err in policy.validate_dependabot(
            Path(".github/dependabot.yml"), bad_dependabot
        )
    )


def test_ci12_app_release_watch_polls_daily_as_backstop() -> None:
    """CI-12: release.yml triggers app_release_watch.yml directly, so its cron
    is a daily backstop rather than an hourly poll."""
    workflow = yaml.safe_load(
        (WORKFLOWS / "app_release_watch.yml").read_text(encoding="utf-8")
    )
    crons = [item["cron"] for item in workflow[True]["schedule"]]
    assert len(crons) == 1, "release watch must have exactly one daily schedule"
    minute, hour, day, month, weekday = crons[0].split()
    assert minute.isdecimal() and 0 <= int(minute) < 60, crons
    assert hour.isdecimal() and 0 <= int(hour) < 24, crons
    assert (day, month, weekday) == ("*", "*", "*"), crons


def test_2786_scan_cache_is_pr_only_but_queue_still_routes() -> None:
    workflow = yaml.safe_load((WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["changes"]["steps"]
    cache_steps = [
        step
        for step in steps
        if step.get("with", {}).get("path") == "out/ci-scan-cache"
    ]
    assert len(cache_steps) == 2
    for step in cache_steps:
        conditions = [part.strip() for part in step.get("if", "").split("&&")]
        assert "github.event_name == 'pull_request'" in conditions
        assert "||" not in step["if"]
    route = next(step for step in steps if step.get("id") == "diff")
    assert "if" not in route
    assert "--queue" in route["run"]


def test_2786_pr_ci_certified_platform_literals_accepted_by_ci_changes(
    tmp_path: Path,
) -> None:
    """Every --certified platform literal passed by pr_ci.yml must be accepted by
    scripts/ci_changes.py (regression for linux_arm64 vs linux-arm64)."""
    from scripts.ci_certifications import PLATFORMS

    workflow = yaml.safe_load((WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["changes"]["steps"]
    diff_step = next(step for step in steps if step.get("id") == "diff")
    run_script = str(diff_step["run"])

    certified = re.findall(
        r'if \[ "\$CERT_[A-Z0-9_]+" = true \]; then flags\+\=\(([^)]+)\); fi',
        run_script,
    )
    assert set(certified) == {
        "generic",
        "linux-x64",
        "macos-arm64",
        "windows-x64",
        "linux-arm64",
    }
    valid_choices = {*PLATFORMS, "generic"}
    assert set(certified) <= valid_choices

    # Parser acceptance needs a real CLI and git diff, not the full source tree.
    root = tmp_path / "repo"
    root.mkdir()
    stage_router(root)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=CI",
            "-c",
            "user.email=ci@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-qm",
            "base",
        ],
        cwd=root,
        check=True,
    )
    result = subprocess.run(
        [
            sys.executable,
            "scripts/ci_changes.py",
            "--base",
            "HEAD",
            "--head",
            "HEAD",
            "--ready",
            "--certified",
            *certified,
            "--print-tests",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr


def test_2297_only_observation_producer_enables_context_coverage() -> None:
    context_steps = set()
    for path in WORKFLOWS.glob("*.yml"):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_name, job in workflow["jobs"].items():
            for step in job.get("steps", []):
                command = step.get("run", "")
                if "--cov-context" in command or "coverage-impact.ini" in command:
                    context_steps.add((path.name, job_name, step.get("id")))
    # Contract: only the trusted backstop's regular pytest may trace contexts.
    assert context_steps == {("os_tests.yml", "test", "regular-pytest")}


def test_2841_ubuntu_nightly_runs_real_caller_stand_ins() -> None:
    workflow = yaml.safe_load((WORKFLOWS / "os_tests.yml").read_text(encoding="utf-8"))
    step = next(
        step
        for step in workflow["jobs"]["test"]["steps"]
        if step.get("id") == "regular-pytest"
    )
    run = step["run"]
    assert (
        'if [ "$OS" = ubuntu ] && [ "$EVENT" = schedule ]; then\n  args+=(--real-stand-ins)'
        in run
    )
    assert '"${args[@]}"' in run


@pytest.mark.parametrize("event", ["schedule", "pull_request"])
@pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None, reason="Ubuntu workflow shell"
)
def test_2841_ubuntu_nightly_replay_preserves_originating_stand_in_mode(
    event: str,
    tmp_path: Path,
) -> None:
    workflow = yaml.safe_load((WORKFLOWS / "os_tests.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["test"]["steps"]
    regular = next(step for step in steps if step.get("id") == "regular-pytest")
    attribution = next(
        step
        for step in steps
        if step.get("name") == "Attribute failed daily Linux tests"
    )
    output = tmp_path / "github-output"
    environment = {
        **os.environ,
        "OS": "ubuntu",
        "EVENT": event,
        "TRUSTED_FULL_MAIN": "false",
        "GITHUB_OUTPUT": str(output),
    }
    subprocess.run(
        ["bash", "-ec", regular["run"].split("main_cache=(", 1)[0]],
        env=environment,
        check=True,
    )
    mode = dict(line.split("=", 1) for line in output.read_text().splitlines())[
        "stand-in-mode"
    ]
    assert (
        attribution["env"]["REAL_STAND_INS"]
        == "${{ steps.regular-pytest.outputs.stand-in-mode == 'subprocess' }}"
    )
    result = subprocess.run(
        ["bash", "-ec", 'pixi() { printf "%s\\n" "$@"; };\n' + attribution["run"]],
        env={**environment, "REAL_STAND_INS": str(mode == "subprocess").lower()},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "scripts.ci_impact_backstop" in result.stdout.splitlines()
    assert ("--real-stand-ins" in result.stdout.splitlines()) == (event == "schedule")


def test_2871_pr_docs_job_checks_links_even_when_tests_are_certified() -> None:
    docs = yaml.safe_load((WORKFLOWS / "pr_ci.yml").read_text(encoding="utf-8"))[
        "jobs"
    ]["docs"]
    steps = docs["steps"]
    setup = next(
        step for step in steps if step.get("uses") == "./.github/actions/setup-pixi"
    )
    check = next(
        step for step in steps if "validate_site_sources.py" in step.get("run", "")
    )
    # Contract: hosted source validation still runs when certification skips pytest.
    assert steps.index(setup) < steps.index(check)
    assert "if" not in setup
    assert check["if"] == "needs.changes.outputs.site_validation == 'true'"
    assert "--check-links" in shlex.split(check["run"])


def test_npm_cache_saves_only_after_both_locked_installs() -> None:
    action = WORKFLOWS.parent / "actions/setup-gui/action.yml"
    steps = yaml.safe_load(action.read_text(encoding="utf-8"))["runs"]["steps"]
    restore = next(step for step in steps if step.get("id") == "npm-cache")
    assert restore["if"] == "inputs.npm-install != 'none'"
    assert restore["uses"].startswith("actions/cache/restore@")
    assert restore["with"]["key"] == (
        "npm-v4-${{ runner.os }}-${{ runner.arch }}-"
        "${{ hashFiles('gui/app/package-lock.json', 'gui/next/package-lock.json') }}"
    )
    save = next(step for step in steps if step.get("name") == "Save npm downloads")
    assert save["uses"].startswith("actions/cache/save@")
    assert save["with"] == {
        "path": restore["with"]["path"],
        "key": "${{ steps.npm-cache.outputs.cache-primary-key }}",
    }
    for project in ("gui/app", "gui/next"):
        install = next(
            step for step in steps if step.get("working-directory") == project
        )
        assert steps.index(restore) < steps.index(install) < steps.index(save)
    guard = next(step for step in steps if step.get("id") == "npm-writer")
    assert guard["if"] == (
        "(inputs.npm-install == 'ci' || inputs.npm-install == 'ci-ignore-scripts') "
        "&& steps.npm-cache.outputs.cache-hit != 'true'"
    )
    assert save["if"] == "steps.npm-writer.outputs.trusted == 'true'"


def test_main_push_warms_current_main_in_one_serial_workflow() -> None:
    workflow = yaml.safe_load((WORKFLOWS / "warm_daemon_cache.yml").read_text())
    job = workflow["jobs"]["cli"]
    assert job["strategy"]["max-parallel"] == 1
    assert set(workflow["jobs"]) == {"cli"}
    assert workflow["concurrency"]["cancel-in-progress"] is False
    checkout = job["steps"][0]
    assert checkout["with"]["ref"] == "main"
    assert [step["uses"] for step in job["steps"][1:]] == [
        "./.github/actions/setup-wgsextractd",
        "./.github/actions/setup-pixi",
    ]
    assert all(step["with"]["writer"] == "true" for step in job["steps"][1:])


def test_main_push_seeds_matching_cli_pixi_environments() -> None:
    filename = "warm_daemon_cache.yml"
    workflow = yaml.safe_load((WORKFLOWS / filename).read_text(encoding="utf-8"))
    assert set(workflow[True]) == {"push"}
    assert workflow[True]["push"]["branches"] == ["main"]
    for path in (
        "pixi.lock",
        "pixi.toml",
        ".github/actions/setup-pixi/action.yml",
        "daemon/go.mod",
    ):
        assert filename in triggered_workflows([path])
    assert filename not in triggered_workflows(["docs/ci_routing.md"])
    job = workflow["jobs"]["cli"]
    assert job["runs-on"] == "${{ matrix.runner }}"
    expected = []
    # Prioritize Windows without holding a Mac reservation through Ubuntu too.
    for lane in ("windows", "macos", "ubuntu"):
        caller = yaml.safe_load(
            (WORKFLOWS / f"{lane}_ci.yml").read_text(encoding="utf-8")
        )["jobs"][f"test-{lane}"]["with"]
        expected.append({key: caller[key] for key in ("runner", "environments")})
    assert job["strategy"]["matrix"]["include"] == expected
    setup = next(
        step
        for step in job["steps"]
        if step.get("uses") == "./.github/actions/setup-pixi"
    )
    assert setup["with"] == {
        "environments": "${{ matrix.environments }}",
        "writer": "true",
    }


def test_mypy_seeds_one_cache_per_toolchain_from_main() -> None:
    workflow = yaml.safe_load((WORKFLOWS / "ubuntu_ci.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["lint"]["steps"]
    restore, save = [
        step for step in steps if step.get("with", {}).get("path") == ".mypy_cache"
    ]
    key = restore["with"]["key"]
    assert "hashFiles('pixi.lock'" in key
    assert "github.run_" not in key
    assert save["with"]["key"] == "${{ steps.mypy-cache.outputs.cache-primary-key }}"


@pytest.mark.parametrize(
    ("workflow", "job"), [("pr_ci.yml", "pages"), ("pages.yml", "build")]
)
def test_2871_site_jobs_run_learn_inventory_with_vite(workflow: str, job: str) -> None:
    source = "gui/app/shared/policy.ts"
    spec = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"][
        job
    ]
    if workflow == "pr_ci.yml":
        assert workflow in triggered_workflows(
            [source], "pull_request", action="ready_for_review"
        )
        assert routes([source])["site"]
        assert spec["if"] == (
            "github.event.pull_request.draft != true && needs.changes.outputs.site == 'true'"
        )
    else:
        assert workflow in triggered_workflows([source])
    # Contract: both builds check the real Vite inventory, even when other pytest jobs skip.
    runs = [step["run"] for step in spec["steps"] if "run" in step and "if" not in step]
    install = runs.index("npm --prefix gui/next ci --ignore-scripts")
    target = (
        "tests/test_workflow_paths.py::test_2871_learn_modules_trigger_both_site_builds"
    )
    (check,) = [run for run in runs if target in shlex.split(run)]
    assert install < runs.index(check)
    assert "--junitxml=out/learn-inventory.xml" in shlex.split(check)
    assert "require_executed" in check


def test_3156_dependabot_reports_updates_that_are_not_mappings() -> None:
    errors = policy.validate_dependabot(
        Path(".github/dependabot.yml"),
        "version: 2\nupdates:\n  - package-ecosystem: npm\n"
        "    cooldown: {default-days: 7}\n  - pip\n",
    )
    assert len(errors) == 1
    assert "#1" in errors[0]


def test_chromium_cache_key_is_shared_with_node_only_bugfix_replay() -> None:
    keys = []
    for filename, names in (
        ("gui-ci.yml", ("checks", "next-browser", "next-browser-daemon")),
        ("pr_ci.yml", ("bugfix-red-green",)),
    ):
        workflow = yaml.safe_load((WORKFLOWS / filename).read_text(encoding="utf-8"))
        for name in names:
            steps = workflow["jobs"][name]["steps"]
            plan = next(step for step in steps if step.get("id") == "chromium-key")
            assert (
                plan["run"]
                == 'python3 scripts/ci_chromium_cache.py >> "$GITHUB_OUTPUT"'
            )
            for step in steps:
                if step.get("with", {}).get("path") == "~/.cache/ms-playwright":
                    assert steps.index(plan) < steps.index(step)
                    keys.append(step["with"]["key"])
    assert keys == ["${{ steps.chromium-key.outputs.key }}"] * 5


def test_rust_shell_main_dispatch_can_seed_dependency_cache_without_new_jobs() -> None:
    workflow = yaml.safe_load((WORKFLOWS / "gui-rust.yml").read_text(encoding="utf-8"))
    assert set(workflow[True]) == {"pull_request", "workflow_dispatch", "workflow_call"}
    shell = workflow["jobs"]["rust"]
    restore = next(
        step
        for step in shell["steps"]
        if step.get("uses") == "./.github/actions/rust-cache"
    )
    assert restore["with"]["writer"] == "${{ github.ref == 'refs/heads/main' }}"
    assert restore["with"]["shared-key"] == "tauri-check"
    assert any(
        step.get("run") == "python gui/tools/tasks.py tauri-check"
        for step in shell["steps"]
    )
    action = yaml.safe_load(
        Path(".github/actions/rust-cache/action.yml").read_text(encoding="utf-8")
    )
    cache = action["runs"]["steps"][0]["with"]
    assert action["inputs"]["shared-key"]["default"] == "tauri"
    assert cache["shared-key"] == "${{ inputs.shared-key }}"
    assert cache["cache-workspace-crates"] == "false"
    assert cache["cache-bin"] == "false"
    assert "github.event_name != 'pull_request'" in cache["save-if"]
    assert "github.event_name != 'pull_request_target'" in cache["save-if"]
