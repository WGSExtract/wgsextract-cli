"""A release rerun may reuse only gate runs that prove what a new dispatch would."""

from __future__ import annotations

import ast
import re
import time
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from scripts import ci_release_gate as gate

CI_POLICY = True
WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

REPO = "WGSExtract/wgsextract-cli"
TAG = "v1.2.3"
SHA = "a" * 40
GUI_PRIOR = 1001

ALIGNERS, DEEPVARIANT, CLAIR3 = (
    gate.MACOS_BUILD_INPUTS[name].paths for name in gate.MACOS_BUILD_GATES
)
NATIVE_DOCS = f"{ALIGNERS[0]}FIXTURE.md"
ALIGNER_SOURCE = f"{ALIGNERS[0]}bwa/fixture.c"
SHARED_NATIVE_TEST = f"{DEEPVARIANT[1]}fixture.sh"
CLAIR3_SOURCE = f"{CLAIR3[1]}fixture.py"
BUILD_TREE = dict.fromkeys(
    (
        "LICENSE",
        f"{ALIGNERS[0]}fixture.cmake",
        NATIVE_DOCS,
        ALIGNER_SOURCE,
        SHARED_NATIVE_TEST,
        f"{DEEPVARIANT[0]}fixture.cpp",
        CLAIR3_SOURCE,
        f"{CLAIR3[0]}recipe.yaml",
        ".github/actions/compiler-cache/action.yml",
        ".github/actions/setup-pixi/action.yml",
        "scripts/macos-build/common.sh",
        *(
            f"scripts/macos-build/{name}.sh"
            for name in ("aligners", "deepvariant", "clair3")
        ),
        *(f".github/workflows/{name}" for name in gate.MACOS_BUILD_GATES),
    ),
    "1" * 40,
)


def release_artifact_id(run_id: int) -> int:
    """Each fake GUI run has its own artifact, so tests see which one publishes."""
    return 10_000 + run_id


def tree(files: dict[str, str], truncated: bool = False) -> dict[str, Any]:
    entries = [
        {"path": path, "mode": "100644", "type": "blob", "sha": blob}
        for path, blob in files.items()
    ]
    return {
        "truncated": truncated,
        "tree": [{"path": ALIGNERS[0].rstrip("/"), "type": "tree"}, *entries],
    }


class PreflightAPI:
    def __init__(self, bad_workflow: str, bad_run: dict[str, Any]) -> None:
        self.bad_workflow = bad_workflow
        self.bad_run = bad_run
        self.runs: dict[int, dict[str, Any]] = {}
        self.prior: list[dict[str, Any]] = []
        self.trees: dict[str, dict[str, Any]] = {}
        self.expired: set[int] = set()
        self.dispatched: list[str] = []
        self.app_input: str | None = None
        self.gui_completed = False
        self.lab_checked = False

    def add_prior(self, run_id: int, workflow: str, **changes: Any) -> None:
        run = {
            "id": run_id,
            "path": f".github/workflows/{workflow}",
            "head_repository": {"full_name": REPO},
            "head_branch": TAG,
            "head_sha": SHA,
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
            "display_title": gate.FULL_SUITE_TITLES.get(workflow, workflow),
            "created_at": "2026-01-01T00:00:00Z",
            "run_started_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T01:00:00Z",
            **changes,
        }
        self.prior.append(run)
        self.runs[run_id] = run

    def request(
        self, endpoint: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if payload is None:
            if "/actions/runs?" in endpoint:
                return {
                    "workflow_runs": [
                        run for run in self.prior if run["head_sha"] == SHA
                    ]
                }
            if "/actions/workflows/" in endpoint:
                path = ".github/workflows/" + endpoint.split("/")[-2]
                return {
                    "workflow_runs": [run for run in self.prior if run["path"] == path]
                }
            if "/git/trees/" in endpoint:
                commit = endpoint.split("/")[-1].split("?")[0]
                return self.trees.get(commit, tree(BUILD_TREE))
            if "/attempts/" in endpoint:
                return {"jobs": [], "total_count": 0}
            if endpoint.endswith("/artifacts?name=gui-release-assets"):
                run_id = int(endpoint.split("/")[-2])
                return {
                    "artifacts": [
                        {
                            "id": release_artifact_id(run_id),
                            "name": "gui-release-assets",
                            "expired": run_id in self.expired,
                        }
                    ]
                }
            run = self.runs[int(endpoint.rsplit("/", 1)[1])]
            if run["path"].endswith(f"/{gate.GUI}"):
                self.gui_completed = True
            if run["path"].endswith(f"/{gate.LAB}"):
                self.lab_checked = True
            return run
        assert payload["ref"] == TAG
        workflow = endpoint.split("/")[-2]
        self.dispatched.append(workflow)
        inputs = payload["inputs"]
        run_id = len(self.runs) + 1
        if workflow == gate.GUI:
            assert inputs == {"tag": TAG, "candidate": True}
            self.app_input = str(run_id)
        elif workflow == gate.LAB:
            assert self.gui_completed
            assert inputs == {"app_run": self.app_input, "candidate": True}
        elif workflow == gate.CLI_SMOKE:
            assert inputs in ({}, {"skip-macos": True})
        else:
            assert not inputs  # native builds must not publish tool releases
        run = {
            "id": run_id,
            "path": f".github/workflows/{workflow}",
            "head_repository": {"full_name": REPO},
            "head_branch": TAG,
            "head_sha": SHA,
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
        }
        if workflow == gate.CLI_SMOKE:
            run["display_title"] = (
                "CLI package and benchmark smoke (Linux and Windows)"
                if inputs.get("skip-macos")
                else "CLI package and benchmark smoke"
            )
        if workflow == self.bad_workflow:
            run.update(self.bad_run)
        self.runs[run_id] = run
        return {"workflow_run_id": run_id}


@pytest.fixture(autouse=True)
def missing_local_certification(monkeypatch: pytest.MonkeyPatch) -> None:
    def request(endpoint: str) -> dict[str, str] | list[Any]:
        if endpoint == f"repos/{REPO}/commits/{SHA}/status?per_page=100":
            return {"sha": SHA}
        assert endpoint == f"repos/{REPO}/commits/{SHA}/statuses?per_page=100&page=1"
        return []

    monkeypatch.setattr(gate, "gh_api", request)


@cache
def _workflow_text(workflow: str) -> str:
    return (WORKFLOWS / workflow).read_text(encoding="utf-8")


@cache
def _workflow_yaml(workflow: str) -> dict[Any, Any]:
    import yaml

    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    return yaml.load(_workflow_text(workflow), Loader=loader)


@cache
def _run_name_spec(workflow: str) -> tuple[str, ast.AST | None]:
    source = _workflow_text(workflow)
    name = re.search(r"^name: (.+)$", source, re.M)
    assert name is not None
    match = re.search(r"^run-name: \"?\$\{\{ (.+) \}\}\"?$", source, re.M)
    if match is None:
        return name[1], None
    expression = re.sub(r"inputs\.([\w-]+)", r"inputs[\1]", match[1])
    expression = re.sub(
        r"inputs\[([\w-]+)\]", lambda m: f"inputs[{m[1]!r}]", expression
    )
    expression = expression.replace("&&", " and ").replace("||", " or ")
    expression = re.sub(r"!(?!=)", " not ", expression)
    return name[1], ast.parse(expression, mode="eval").body


def passed_release(api: PreflightAPI) -> dict[str, int]:
    """Record a passed dispatch of every gate on the tag, as a rerun finds them."""
    others = [name for name in gate.required_gates(False) if name != gate.GUI]
    ids = {gate.GUI: GUI_PRIOR}
    ids.update((name, GUI_PRIOR + 1 + offset) for offset, name in enumerate(others))
    for workflow, run_id in ids.items():
        title = {
            gate.CLI_SMOKE: gate.FULL_SMOKE_TITLE,
            gate.GUI: gate.gui_title(TAG),
            gate.LAB: gate.lab_title(GUI_PRIOR),
        }.get(workflow)
        changes: dict[str, Any] = {"display_title": title} if title else {}
        if workflow == gate.LAB:
            changes["created_at"] = changes["run_started_at"] = "2026-01-01T02:00:00Z"
        api.add_prior(run_id, workflow, **changes)
    api.app_input = str(GUI_PRIOR)
    return ids


@pytest.mark.parametrize("missing", gate.required_gates(False))
def test_rerun_dispatches_only_the_gate_that_has_not_passed_on_the_tag(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    api = PreflightAPI("", {})
    ids = passed_release(api)
    api.prior = [run for run in api.prior if run["id"] != ids[missing]]
    monkeypatch.setattr(gate, "api", api.request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    result = gate.preflight(REPO, TAG, SHA)
    # Install Lab names the GUI run it tested, so a new GUI run needs a new lab.
    assert api.dispatched == ([missing, gate.LAB] if missing == gate.GUI else [missing])
    if missing != gate.GUI:
        assert (result.gui_run, result.gui_artifact) == (
            GUI_PRIOR,
            release_artifact_id(GUI_PRIOR),
        )
    if missing != gate.CLI_SMOKE:
        assert (result.smoke_run, result.smoke_attempt) == (ids[gate.CLI_SMOKE], 1)


@pytest.mark.parametrize(
    ("change", "redispatched"),
    [
        ("gui-expired", [gate.GUI, gate.LAB]),
        ("gui-not-candidate", [gate.GUI, gate.LAB]),
        ("gui-failed", [gate.GUI, gate.LAB]),
        ("lab-other-gui", [gate.LAB]),
        ("lab-before-gui-finished", [gate.LAB]),
        ("lab-rerun-after-gui-finished", [gate.LAB]),
        ("lab-cancelled", [gate.LAB]),
        ("ubuntu-narrowed", ["ubuntu_ci.yml"]),
        ("ubuntu-default-title", ["ubuntu_ci.yml"]),
        ("windows-default-title", ["windows_ci.yml"]),
        ("windows-failed", ["windows_ci.yml"]),
        ("smoke-without-macos", [gate.CLI_SMOKE]),
    ],
)
def test_rerun_refuses_reuse_that_would_weaken_the_release(
    monkeypatch: pytest.MonkeyPatch, change: str, redispatched: list[str]
) -> None:
    api = PreflightAPI("", {})
    ids = passed_release(api)
    runs = {run["id"]: run for run in api.prior}
    gui, lab = runs[ids[gate.GUI]], runs[ids[gate.LAB]]
    changes = {
        "gui-expired": lambda: api.expired.add(GUI_PRIOR),
        "gui-not-candidate": lambda: gui.update(
            display_title=f"GUI distribution: {TAG}"
        ),
        "gui-failed": lambda: gui.update(conclusion="failure"),
        "lab-other-gui": lambda: lab.update(display_title=gate.lab_title(7)),
        "lab-before-gui-finished": lambda: lab.update(
            created_at="2026-01-01T00:30:00Z", run_started_at="2026-01-01T00:30:00Z"
        ),
        # A failed-jobs rerun restarts the clock but keeps jobs that tested the
        # GUI run's earlier attempt.
        "lab-rerun-after-gui-finished": lambda: lab.update(
            created_at="2026-01-01T00:30:00Z", run_started_at="2026-01-01T02:00:00Z"
        ),
        "lab-cancelled": lambda: lab.update(conclusion="cancelled"),
        "ubuntu-narrowed": lambda: runs[ids["ubuntu_ci.yml"]].update(
            display_title="CI Ubuntu: optional tools only"
        ),
        # Tags from before run-name give narrowed dispatches the default name.
        "ubuntu-default-title": lambda: runs[ids["ubuntu_ci.yml"]].update(
            display_title="CI Ubuntu"
        ),
        "windows-default-title": lambda: runs[ids["windows_ci.yml"]].update(
            display_title="CI Windows"
        ),
        "windows-failed": lambda: runs[ids["windows_ci.yml"]].update(
            conclusion="failure"
        ),
        "smoke-without-macos": lambda: runs[ids[gate.CLI_SMOKE]].update(
            display_title=gate.NON_MACOS_SMOKE_TITLE
        ),
    }
    changes[change]()
    monkeypatch.setattr(gate, "api", api.request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    result = gate.preflight(REPO, TAG, SHA)
    assert api.dispatched == redispatched
    if gate.GUI in redispatched:
        assert result.gui_run != GUI_PRIOR
        assert str(result.gui_run) == api.app_input
    else:
        # The new lab tests the reused GUI run that publish will download.
        assert (result.gui_run, api.app_input) == (GUI_PRIOR, str(GUI_PRIOR))
    assert result.gui_artifact == release_artifact_id(result.gui_run)


@pytest.mark.parametrize("lab_passed", [True, False])
def test_rerun_prefers_a_candidate_gui_run_whose_install_lab_passed(
    monkeypatch: pytest.MonkeyPatch, lab_passed: bool
) -> None:
    api = PreflightAPI("", {})
    passed_release(api)
    newer_gui = GUI_PRIOR + 100
    api.add_prior(newer_gui, gate.GUI, display_title=gate.gui_title(TAG))
    api.prior.insert(0, api.prior.pop())  # GitHub lists the newest run first.
    if not lab_passed:
        api.prior = [run for run in api.prior if not run["path"].endswith(gate.LAB)]
        api.app_input = str(newer_gui)
    monkeypatch.setattr(gate, "api", api.request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    result = gate.preflight(REPO, TAG, SHA)
    expected_gui = GUI_PRIOR if lab_passed else newer_gui
    assert api.dispatched == ([] if lab_passed else [gate.LAB])
    assert (result.gui_run, result.gui_artifact) == (
        expected_gui,
        release_artifact_id(expected_gui),
    )


@pytest.mark.parametrize("workflow", [gate.GUI, gate.LAB, "ubuntu_ci.yml"])
@pytest.mark.parametrize("rerun", ["during selection", "after selection"])
def test_reused_gate_rerun_before_it_is_polled_fails_preflight(
    monkeypatch: pytest.MonkeyPatch, workflow: str, rerun: str
) -> None:
    api = PreflightAPI("", {})
    run_id = passed_release(api)[workflow]
    endpoint = f"repos/{REPO}/actions/runs/{run_id}"
    if rerun == "during selection":
        api.runs[run_id] = {**api.runs[run_id], "run_attempt": 2}

    def request(path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        result = api.request(path, payload)
        if path == endpoint:
            api.runs[run_id] = {**result, "run_attempt": 2}
        return result

    monkeypatch.setattr(gate, "api", request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    with pytest.raises(ValueError, match=f"{workflow} run {run_id} changed {rerun}"):
        gate.preflight(REPO, TAG, SHA)


BUILD_COMMIT = "c" * 40


@pytest.mark.parametrize(
    ("changed_file", "conclusion", "redispatched"),
    [
        (None, "success", set()),
        (NATIVE_DOCS, "success", set()),
        (ALIGNER_SOURCE, "success", {"macos_aligners.yml"}),
        (
            SHARED_NATIVE_TEST,
            "success",
            {"macos_aligners.yml", "macos_deepvariant.yml"},
        ),
        (CLAIR3_SOURCE, "success", {"macos_clair3.yml"}),
        (
            ".github/actions/compiler-cache/action.yml",
            "success",
            {"macos_aligners.yml", "macos_deepvariant.yml"},
        ),
        (".github/workflows/macos_clair3.yml", "success", {"macos_clair3.yml"}),
        (
            "scripts/macos-build/common.sh",
            "success",
            {"macos_aligners.yml", "macos_deepvariant.yml"},
        ),
        ("scripts/macos-build/clair3.sh", "success", {"macos_clair3.yml"}),
        (None, "failure", set(gate.MACOS_BUILD_GATES)),
        (None, "cancelled", set(gate.MACOS_BUILD_GATES)),
    ],
)
def test_macos_build_gate_is_satisfied_only_by_a_passed_run_of_the_same_inputs(
    monkeypatch: pytest.MonkeyPatch,
    changed_file: str | None,
    conclusion: str,
    redispatched: set[str],
) -> None:
    api = PreflightAPI("", {})
    for offset, workflow in enumerate(gate.MACOS_BUILD_GATES):
        api.add_prior(
            2001 + offset,
            workflow,
            head_branch="main",
            head_sha=BUILD_COMMIT,
            conclusion=conclusion,
        )
    if changed_file is not None:
        api.trees[BUILD_COMMIT] = tree({**BUILD_TREE, changed_file: "2" * 40})
    monkeypatch.setattr(gate, "api", api.request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    gate.preflight(REPO, TAG, SHA)
    assert set(api.dispatched) & set(gate.MACOS_BUILD_GATES) == redispatched


@pytest.mark.parametrize(
    "unproven",
    [
        {"head_repository": {"full_name": "someone/fork"}},
        {"path": ".github/workflows/linux_aligners.yml"},
        {"status": "in_progress"},
        {"run_attempt": None},
    ],
)
def test_macos_build_gate_ignores_foreign_or_unfinished_runs(
    monkeypatch: pytest.MonkeyPatch, unproven: dict[str, Any]
) -> None:
    api = PreflightAPI("", {})
    api.add_prior(2001, "macos_aligners.yml", head_branch="main", head_sha=BUILD_COMMIT)
    api.prior[0].update(unproven)
    api.prior[0]["path"] = ".github/workflows/macos_aligners.yml"
    api.runs[2001] = {**api.prior[0], **unproven}
    monkeypatch.setattr(gate, "api", api.request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    gate.preflight(REPO, TAG, SHA)
    assert "macos_aligners.yml" in api.dispatched


def test_macos_build_gate_ignores_a_run_rerun_after_it_was_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = PreflightAPI("", {})
    api.add_prior(2001, "macos_aligners.yml", head_branch="main", head_sha=BUILD_COMMIT)
    api.runs[2001] = {**api.prior[0], "run_attempt": 2}
    monkeypatch.setattr(gate, "api", api.request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    gate.preflight(REPO, TAG, SHA)
    assert "macos_aligners.yml" in api.dispatched


def test_macos_build_gate_compares_only_the_newest_commits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = PreflightAPI("", {})
    for offset in range(gate.BUILD_COMMITS_COMPARED + 1):
        commit = f"{offset:040x}"
        api.add_prior(
            2001 + offset, "macos_aligners.yml", head_branch="main", head_sha=commit
        )
        if offset < gate.BUILD_COMMITS_COMPARED:
            api.trees[commit] = tree({**BUILD_TREE, ALIGNER_SOURCE: "2" * 40})
    monkeypatch.setattr(gate, "api", api.request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    gate.preflight(REPO, TAG, SHA)
    assert "macos_aligners.yml" in api.dispatched


def test_rerun_reuses_a_passed_build_gate_of_the_tag_without_a_content_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = PreflightAPI("", {})
    passed_release(api)
    api.trees[SHA] = tree(BUILD_TREE, truncated=True)
    monkeypatch.setattr(gate, "api", api.request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    gate.preflight(REPO, TAG, SHA)
    assert api.dispatched == []


def test_truncated_tree_never_satisfies_a_build_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = PreflightAPI("", {})
    api.add_prior(2001, "macos_clair3.yml", head_branch="main", head_sha=BUILD_COMMIT)
    api.trees[SHA] = tree(BUILD_TREE, truncated=True)
    monkeypatch.setattr(gate, "api", api.request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    gate.preflight(REPO, TAG, SHA)
    assert "macos_clair3.yml" in api.dispatched


def run_name(
    workflow: str, inputs: dict[str, str | bool], event: str = "workflow_dispatch"
) -> str:
    """Evaluate a workflow's run-name for an event, like GitHub does."""
    default_name, tree_node = _run_name_spec(workflow)
    if tree_node is None:
        return default_name

    def value(node: ast.AST) -> str | bool:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == "inputs"
            and isinstance(node.slice, ast.Constant)
        ):
            return inputs.get(node.slice.value, "")
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not value(node.operand)
        if isinstance(node, ast.BoolOp):
            result = value(node.values[0])
            for operand in node.values[1:]:
                if bool(result) is isinstance(node.op, ast.Or):
                    return result
                result = value(operand)
            return result
        if (
            isinstance(node, ast.Compare)
            and ast.unparse(node.left) == "github.event_name"
            and isinstance(node.ops[0], ast.Eq)
            and isinstance(node.comparators[0], ast.Constant)
        ):
            return event == node.comparators[0].value
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "format"
        ):
            template, *arguments = (value(argument) for argument in node.args)
            return str(template).format(*arguments)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "contains"
        ):
            # GitHub compares strings case-insensitively.
            haystack, needle = (str(value(argument)) for argument in node.args)
            return needle.lower() in haystack.lower()
        raise AssertionError(f"Unreviewed run-name expression: {ast.dump(node)}")

    return str(value(tree_node)) or default_name


def test_reuse_titles_match_the_run_names_of_the_preflight_dispatches() -> None:
    gui_run = 1234
    assert run_name(gate.GUI, {"tag": TAG, "candidate": True}) == gate.gui_title(TAG)
    assert run_name(
        gate.LAB, {"app_run": str(gui_run), "candidate": True}
    ) == gate.lab_title(gui_run)
    for workflow, title in gate.FULL_SUITE_TITLES.items():
        assert run_name(workflow, {}) == title
        assert run_name(workflow, {}, event="schedule") != title
    assert run_name(gate.CLI_SMOKE, {}) == gate.FULL_SMOKE_TITLE
    assert run_name(gate.CLI_SMOKE, {"skip-macos": True}) == gate.NON_MACOS_SMOKE_TITLE
    # App release names stay what app_release_watch.yml counts.
    assert run_name(gate.LAB, {"app_release": TAG}) == f"Install Lab: app {TAG}"


@pytest.mark.parametrize(
    ("workflow", "inputs"),
    [
        (gate.GUI, {"tag": TAG}),
        (gate.GUI, {"tag": "v1.2.2", "candidate": True}),
        (gate.GUI, {"candidate": True}),
        (gate.LAB, {"app_run": "1234"}),
        (gate.LAB, {"app_run": "1234", "candidate": True, "no_apt_cache": True}),
        (gate.LAB, {"app_run": "1234", "app_release": TAG, "candidate": True}),
        # Free text must not spell another dispatch's reusable title.
        (gate.GUI, {"tag": f"{TAG} (candidate)"}),
        (gate.LAB, {"app_run": "1234 (candidate)"}),
        (gate.LAB, {"app_release": "run 1234 (candidate)"}),
        # app-source tests app_run, not the GUI run app_release names (#2449).
        (
            gate.LAB,
            {
                "app_release": "run 1234 (candidate)",
                "app_run": "5678",
                "candidate": True,
            },
        ),
        ("ubuntu_ci.yml", {"optional-tools-only": True}),
        ("ubuntu_ci.yml", {"balanced-full-suite": True}),
        ("windows_ci.yml", {"positioned-io": True}),
        ("windows_ci.yml", {"server-startup-stress": True}),
    ],
)
def test_other_dispatch_inputs_never_get_a_reusable_title(
    workflow: str, inputs: dict[str, str | bool]
) -> None:
    reusable = {
        gate.GUI: gate.gui_title(TAG),
        gate.LAB: gate.lab_title(1234),
        **gate.FULL_SUITE_TITLES,
    }
    assert run_name(workflow, inputs) != reusable[workflow]


# Text inputs that try to spell a reusable title, and the preflight's own.
SPOOFED_TEXT = (
    "",
    TAG,
    "1234",
    "5678",
    f"{TAG} (candidate)",
    "1234 (candidate)",
    "run 1234",
    "run 1234 (candidate)",
    "full suite",
)


def dispatch_inputs(workflow: str) -> list[dict[str, str | bool]]:
    """Every combination of a gate's dispatch inputs, text from SPOOFED_TEXT."""
    fields = _workflow_yaml(workflow)[True]["workflow_dispatch"]["inputs"]
    combinations: list[dict[str, str | bool]] = [{}]
    for field, spec in fields.items():
        values = (False, True) if spec.get("type") == "boolean" else SPOOFED_TEXT
        combinations = [{**c, field: v} for c in combinations for v in values]
    return combinations


@pytest.mark.parametrize(
    ("workflow", "reusable", "preflight"),
    [
        (gate.GUI, gate.gui_title(TAG), {"tag": TAG, "candidate": True}),
        (gate.LAB, gate.lab_title(1234), {"app_run": "1234", "candidate": True}),
        *((name, title, {}) for name, title in gate.FULL_SUITE_TITLES.items()),
    ],
)
def test_only_the_preflight_dispatch_gets_a_reusable_title(
    workflow: str, reusable: str, preflight: dict[str, str | bool]
) -> None:
    for inputs in dispatch_inputs(workflow):
        dispatched = {field: v for field, v in inputs.items() if v}
        assert (run_name(workflow, inputs) == reusable) is (dispatched == preflight), (
            inputs
        )


def test_every_gate_input_that_changes_a_run_is_in_its_title() -> None:
    titled = {gate.CLI_SMOKE, gate.GUI, gate.LAB, *gate.FULL_SUITE_TITLES}
    for name in gate.required_gates(False):
        source = _workflow_text(name)
        dispatch = _workflow_yaml(name)[True]["workflow_dispatch"] or {}
        title = re.search(r"^run-name: .*$", source, re.M)
        assert (title is not None) is (name in titled), name
        for field in dispatch.get("inputs", {}):
            # Publishing a tool release adds a job; the build it gates is the same.
            if field != "release_tag":
                assert title is not None and f"inputs.{field}" in title[0], name


@pytest.mark.parametrize("name", gate.MACOS_BUILD_GATES)
def test_build_inputs_cover_the_files_each_macos_build_reads(name: str) -> None:
    inputs = gate.MACOS_BUILD_INPUTS[name]
    source = _workflow_text(name)
    assert inputs.cover(f".github/workflows/{name}")
    assert inputs.cover("LICENSE")
    # The publish job runs only with release_tag, never for the release gate.
    build = source.split("\n  publish:\n", 1)[0]
    for action in re.findall(r"uses: \./\.github/actions/([\w-]+)", build):
        for file in (WORKFLOWS.parent / "actions" / action).iterdir():
            assert inputs.cover(f".github/actions/{action}/{file.name}")
    root = WORKFLOWS.parents[1]
    scripts = re.findall(r"\bbash (scripts/macos-build/[^\s]+\.sh)\b", build)
    assert scripts, f"{name} must call a shared build script"
    script_sources = {}
    while scripts:
        script = scripts.pop()
        if script in script_sources:
            continue
        assert inputs.cover(script), (name, script)
        text = (root / script).read_text(encoding="utf-8")
        script_sources[script] = text
        for target in re.findall(r"(?m)^[ \t]*(?:source|\.)[ \t]+(.+)$", text):
            helper = re.fullmatch(r'"\$\(dirname "\$0"\)/([^"\s]+)"', target)
            assert helper, f"Unreviewed source command in {script}: {target}"
            scripts.append(
                ((root / script).parent / helper[1])
                .resolve()
                .relative_to(root)
                .as_posix()
            )
    directories = re.findall(
        r"(?<!\S)(-S|--recipe-dir)[ \t]+(\S+)",
        "\n".join([build, *script_sources.values()]),
    )
    assert directories, f"{name} must name a CMake source or recipe directory"
    for option, folder in directories:
        manifest = f"{folder}/{'CMakeLists.txt' if option == '-S' else 'recipe.yaml'}"
        assert (root / manifest).is_file(), (name, manifest)
        assert inputs.cover(f"{folder}/") and inputs.cover(manifest), (name, folder)
    recipe = root / "packaging/wgse-clair3/recipe.yaml"
    if name == "macos_clair3.yml":
        for source_path in re.findall(r"\.\./\.\./(\S+)", recipe.read_text()):
            assert inputs.cover(source_path)
    assert not inputs.cover(NATIVE_DOCS)
    assert set(gate.MACOS_BUILD_INPUTS) == set(gate.MACOS_BUILD_GATES)


@pytest.mark.parametrize(
    ("change", "missing"),
    [
        ({}, set()),
        (
            {"description": f"sha256:{'b' * 64} minos:13.0,13.0,13.0,13.0"},
            {"macos_aligners.yml"},
        ),
        ({"minos": "27.0,13.0,13.0,13.0"}, {"macos_aligners.yml"}),
        ({"minos": "n/a"}, {"macos_aligners.yml"}),
        ({"state": "error"}, {"macos_aligners.yml"}),
        ({"permission": "read"}, {"macos_aligners.yml"}),
        ({"context": "Local-CI/Macos_Aligners"}, {"macos_aligners.yml"}),
        (
            {"url": f"https://api.github.com/repos/{REPO}/statuses/{'b' * 40}"},
            {"macos_aligners.yml"},
        ),
    ],
)
def test_release_macos_build_status_requires_exact_hash_and_trusted_minos(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, str], missing: set[str]
) -> None:
    api = PreflightAPI("", {})
    monkeypatch.setattr(gate, "api", api.request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    hashes = gate.build_input_hashes(REPO, SHA)
    statuses = [
        {
            "context": f"local-ci/{name.removesuffix('.yml')}",
            "state": "success",
            "url": f"https://api.github.com/repos/{REPO}/statuses/{SHA}",
            "creator": {"login": str(index)},
            "description": f"sha256:{hashes[name]} minos:{minos}",
        }
        for index, (name, minos) in enumerate(
            zip(
                gate.MACOS_BUILD_GATES,
                ("13.0,13.0,13.0,13.0", "14.0", "n/a"),
                strict=True,
            )
        )
    ]
    aligners = statuses[0].copy()
    for name in ("description", "context", "state", "url"):
        if name in change:
            aligners[name] = change[name]
    if "minos" in change:
        aligners["description"] = (
            f"sha256:{hashes['macos_aligners.yml']} minos:{change['minos']}"
        )
    # The newer result masks the previous green aligner certification.
    statuses.insert(0, aligners)

    def status_api(endpoint: str) -> Any:
        if endpoint.endswith("/status?per_page=100"):
            return {"sha": SHA}
        if endpoint.endswith("/statuses?per_page=100&page=1"):
            return statuses
        assert endpoint.endswith("/permission")
        return {
            "permission": change.get("permission", "write")
            if "/0/" in endpoint
            else "write"
        }

    monkeypatch.setattr(gate, "gh_api", status_api)
    result = gate.preflight(REPO, TAG, SHA)
    certified = set(gate.MACOS_BUILD_GATES) - missing
    assert api.dispatched.count(gate.CLI_SMOKE) == 1
    assert not result.local_macos
    assert set(api.dispatched) & set(gate.MACOS_BUILD_GATES) == missing
    assert result.local_macos_builds.split(",") == sorted(certified)
    statuses.clear()
    with pytest.raises(
        ValueError, match="Local macOS build certification no longer valid"
    ):
        gate.verify_local_build_gates(REPO, SHA, certified)
