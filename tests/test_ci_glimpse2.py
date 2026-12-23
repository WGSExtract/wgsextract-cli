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
        if jobs[job].get("needs") != "changes":
            # Workflow-level path filtering alone cannot skip an individual job.
            started.add(job)
            continue
        assert f"needs.changes.outputs.{output} == 'true'" in jobs[job]["if"]
        if ci_changes.glimpse2_routes(paths)[output]:
            started.add(job)
    assert started == expected
