"""Intel macOS installers and packages are built only for releases."""

import json

import pytest
import yaml

from tests.test_github_actions_policy import WORKFLOWS, matches_workflow_condition
from tests.test_workflow_readiness import render_workflow_expressions

CI_POLICY = True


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
    tauri = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)[
        "jobs"
    ]["tauri"]
    context = {
        f"inputs.{name}": render_workflow_expressions(
            call["with"][name], {"inputs.tag": tag}
        )
        for name in ("tag", "targets")
    }
    matrix = tauri["strategy"]["matrix"]
    targets = render_matrix_array(matrix["artifact_name"], context)
    expected = {"tauri-linux", "tauri-macos-arm64", "tauri-windows"}
    if tag:
        expected.add("tauri-macos-x64")
    assert set(targets) == expected
    assert (
        json.loads(render_workflow_expressions(tauri["outputs"]["targets"], context))
        == targets
    )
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
    context = {
        "github.event_name": event,
        "inputs.release_tag": tag,
        "needs.mac-cert.outputs.certified": "",
    }
    matrix = jobs["build"]["strategy"]["matrix"]
    rows = render_matrix_array(matrix["include"], context)
    platforms = {row["platform"] for row in rows}
    expected = {"linux-64", "linux-aarch64", "osx-arm64", "win-64"}
    mac_runners = {
        row["platform"]: row["runner"]
        for row in rows
        if row["platform"].startswith("osx-") or row["runner"].startswith("macos-")
    }
    expected_mac_runners = {"osx-arm64": "macos-26"}
    if releasing:
        expected.add("osx-64")
        expected_mac_runners["osx-64"] = "macos-15-intel"
    assert platforms == expected
    assert mac_runners == expected_mac_runners
    condition = jobs["publish"]["if"].removeprefix("${{").removesuffix("}}")
    for result in ("success", "failure", "skipped"):
        assert matches_workflow_condition(
            condition, {**context, "cancelled()": False, "needs.build.result": result}
        ) is (releasing and result == "success")
