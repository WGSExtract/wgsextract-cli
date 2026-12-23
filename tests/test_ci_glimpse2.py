"""GLIMPSE2 pull requests should only start builds affected by their diff."""

from pathlib import Path

import pytest
import yaml

from scripts import ci_changes

CI_POLICY = True


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        pytest.param(
            [
                "packaging/windows/recipes/bwa/build.sh",
                "packaging/windows/native_paths.py",
            ],
            {"build"},
            id="batch-80-windows-only",
        ),
        pytest.param(
            ["packaging/glimpse2/recipe.yaml"], {"build"}, id="windows-recipe"
        ),
        pytest.param(
            ["packaging/glimpse2-arm64/recipe.yaml"], {"build-arm64"}, id="arm64-recipe"
        ),
        pytest.param(
            ["packaging/windows/upstream.yaml"],
            {"build", "build-arm64"},
            id="shared-upstream-pins",
        ),
        pytest.param(
            [
                "packaging/windows/recipes/samtools/recipe.yaml",
                "packaging/glimpse2-arm64/recipe.yaml",
            ],
            {"build", "build-arm64"},
            id="both-platforms",
        ),
        pytest.param(
            [
                ".github/actions/setup-pixi/action.yml",
                "packaging/windows/recipes/bwa/build.sh",
            ],
            {"build", "build-arm64"},
            id="batch-80-shared-action-and-windows",
        ),
        pytest.param(
            [".github/actions/compiler-cache/action.yml"],
            {"build", "build-arm64"},
            id="compiler-cache",
        ),
        pytest.param(
            [".github/actions/apt-install/action.yml"],
            {"build", "build-arm64"},
            id="apt-install",
        ),
        pytest.param(
            [".github/workflows/glimpse2.yml"], {"build", "build-arm64"}, id="workflow"
        ),
        pytest.param(
            ["tests/fixtures/imputation_hg002/chip.vcf.gz"],
            {"build", "build-arm64"},
            id="hg002",
        ),
        pytest.param(
            ["packaging/windows/README.md", "gui/tools/tasks.py"],
            set(),
            id="markdown-and-unrelated",
        ),
    ],
)
def test_glimpse2_pr_build_routing(paths: list[str], expected: set[str]) -> None:
    workflow = Path(".github/workflows/glimpse2.yml")
    jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
    started = set()
    for job, output in (("build", "win64"), ("build-arm64", "arm64")):
        if "changes" not in jobs[job].get("needs", []):
            # Workflow-level path filtering alone cannot skip an individual job.
            started.add(job)
            continue
        assert f"needs.changes.outputs.{output} == 'true'" in jobs[job]["if"]
        if ci_changes.glimpse2_routes(paths)[output]:
            started.add(job)
    assert started == expected


@pytest.mark.parametrize(
    ("publish", "build", "target"),
    [("publish", "build", "win-64"), ("publish-arm64", "build-arm64", "arm64")],
)
def test_glimpse2_dispatch_can_publish_after_skipped_router(
    publish: str, build: str, target: str
) -> None:
    workflow = Path(".github/workflows/glimpse2.yml")
    job = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"][publish]
    assert job["needs"] == build
    clauses = job["if"].removeprefix("${{").removesuffix("}}").split("&&")
    assert {clause.strip() for clause in clauses} == {
        "!cancelled()",
        f"needs.{build}.result == 'success'",
        "github.event_name == 'workflow_dispatch'",
        f"inputs.target == '{target}'",
        "inputs.release_tag != ''",
    }
