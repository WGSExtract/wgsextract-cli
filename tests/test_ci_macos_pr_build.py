"""Only a verified per-job status removes the matching Apple silicon job."""

import hashlib
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import ci_certify_remote as remote
from scripts import ci_macos_pr_build
from scripts.ci_certifications import (
    MACOS_CERTIFIER_INPUTS,
    MACOS_PR_JOBS,
    certifications,
)
from scripts.ci_macos_pr_build import prepare_gui_tools, run_build, run_steps
from scripts.ci_select_tests import ImportGraph
from tests import test_ci_certify
from tests.ci_certify_helpers import build_tree
from tests.test_github_actions_policy import (
    matches_workflow_condition,
    top_level_conjuncts,
)
from tests.test_intel_macos_release_only import render_matrix_array
from tests.test_workflow_readiness import render_workflow_expressions

CI_POLICY = True


def test_mac_verifier_covers_the_worker_script_import_closure() -> None:
    # The hosted verifier checks out just one file. Recompute its manifest here
    # from the worker and the Python processes it starts, including lazy imports.
    root = Path(".")
    scripts = {
        name: path
        for name, path in ImportGraph.checkout_files(root).items()
        if name == "scripts" or name.startswith("scripts.")
    }
    graph = ImportGraph(root, files=scripts)
    closure = {
        module
        for entry in (
            "scripts.ci_certify_remote_worker",
            "scripts.ci_macos_pr_build",
            "scripts.ci_certify_setup",
            "scripts.ci_run_tests",
        )
        for module in graph.reaches(entry, imports_only=True)
    }
    assert not closure.intersection(graph.unsafe)
    missing = {
        scripts[module].as_posix() for module in closure
    } - MACOS_CERTIFIER_INPUTS.keys()
    assert not missing, sorted(missing)


def build_attestations(
    *,
    context: str,
    description: str,
    changed_input: str = "",
    target_url: str = "",
    **options: Any,
) -> set[str]:
    """Certify a macOS build status through the shared attestation fixture."""

    def with_build_status(
        repository: str, event: dict[str, Any], api: Callable[[str], Any]
    ) -> set[str]:
        def build_api(endpoint: str) -> Any:
            if "/git/trees/" in endpoint:
                if changed_input == "unavailable":
                    raise subprocess.CalledProcessError(403, ["gh"])
                if changed_input == "truncated":
                    return {**build_tree(), "truncated": True}
                return build_tree(changed_input if "/abc?" in endpoint else "")
            response = api(endpoint)
            if "/statuses?" in endpoint:
                build = {
                    "context": context,
                    "description": description,
                    "target_url": target_url,
                }
                return [{**status, **build} for status in response]
            return response

        return certifications(repository, event, build_api)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(test_ci_certify, "certifications", with_build_status)
        return test_ci_certify.attestations(**options)


@pytest.mark.parametrize("workflow", MACOS_PR_JOBS)
def test_skipped_mac_verifier_cannot_suppress_dispatch_descendants(
    workflow: str,
) -> None:
    path = Path(".github/workflows", f"{workflow}.yml")
    jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
    downstream = {"mac-cert"}
    while True:
        before = len(downstream)
        for name, job in jobs.items():
            needs = job.get("needs", [])
            parents = {needs} if isinstance(needs, str) else set(needs)
            if not parents & downstream:
                continue
            downstream.add(name)
            clauses = top_level_conjuncts(job.get("if", ""))
            assert "!cancelled()" in clauses, (
                f"{workflow}/{name} has implicit success()"
            )
            for parent in parents - {"mac-cert", "changes"}:
                assert f"needs.{parent}.result == 'success'" in clauses
        if len(downstream) == before:
            break


@pytest.mark.parametrize(
    "invalid",
    [
        {"fork": True},
        {"permission": "read"},
        {"state": "pending"},
        {"stale": True},
        {"failed_latest": True},
        {"changed_verifier": True},
        {"missing_verifier": True},
        {"changed_input": ".github/actions"},
        {"changed_input": "pixi.toml"},
        {"changed_input": "pixi.lock"},
        {"changed_input": ".github/workflows/verify-macos-build.yml"},
        {"changed_input": ".github/workflows/glimpse2.yml"},
        {"changed_input": "scripts/ci_macos_pr_build.py"},
        {"changed_input": "scripts/ci_certify_remote_worker.py"},
        {"changed_input": "scripts/ci_certify.py"},
        {"changed_input": "scripts/_ci_select_constants.py"},
        {"changed_input": "scripts/ci_reference_store.py"},
        {"changed_input": "unavailable"},
        {"changed_input": "truncated"},
    ],
)
def test_writer_build_evidence_is_bound_to_job_and_head(
    tmp_path: Path, invalid: dict[str, Any]
) -> None:
    log = tmp_path / "run.log"
    log.write_bytes(b"tested")
    summary = remote.build_summary("mini", 42, log, "ab" * 32)
    context = "local-ci/macos/glimpse2/build-arm64"
    assert build_attestations(context=context, description=summary) == {
        "macos/glimpse2/build-arm64"
    }
    assert not build_attestations(context=context, description=summary, **invalid)
    assert not build_attestations(context=context, description=summary[:-1])


def test_unrelated_workflow_pin_does_not_block_build(tmp_path: Path) -> None:
    log = tmp_path / "run.log"
    log.write_bytes(b"tested")
    assert build_attestations(
        context="local-ci/macos/glimpse2/build-arm64",
        description=remote.build_summary("mini", 42, log, "ab" * 32),
        changed_input=".github/workflows/mimalloc.yml",
    ) == {"macos/glimpse2/build-arm64"}


@pytest.mark.parametrize(
    ("invalid", "hosted"),
    [
        ({}, False),
        ({"changed_input": ".github/workflows/macos_ci.yml"}, True),
        ({"changed_input": ".github/workflows/pr_ci.yml"}, True),
        ({"changed_input": ".github/workflows/os_tests.yml"}, True),
        ({"changed_input": "scripts/ci_certify_remote_worker.py"}, True),
        ({"changed_input": "scripts/ci_select_tests.py"}, True),
        ({"changed_input": "scripts/_ci_select_constants.py"}, True),
        ({"changed_input": "scripts/ci_reference_store.py"}, True),
        ({"changed_input": "pixi.toml"}, True),
        ({"changed_input": "pixi.lock"}, True),
        ({"changed_input": "truncated"}, True),
        ({"permission": "read"}, True),
        ({"stale": True}, True),
        ({"failed_latest": True}, True),
        (
            {
                "target_url": "https://github.com/WGSExtract/wgsextract-cli/compare/old...abc"
            },
            True,
        ),
        ({"description": f"mini 0 pytest 2s sha256:{'a' * 64}"}, True),
    ],
)
def test_native_mac_all_needs_writer_evidence_for_this_selection(
    invalid: dict[str, Any], hosted: bool
) -> None:
    evidence = {
        "context": "local-ci/macos-arm64",
        "description": f"mini 19233 pytest 872s sha256:{'a' * 64}",
        "target_url": "https://github.com/WGSExtract/wgsextract-cli/compare/base...abc",
    }
    valid = build_attestations(**(evidence | invalid))
    jobs = yaml.safe_load(
        Path(".github/workflows/pr_ci.yml").read_text(encoding="utf-8")
    )["jobs"]
    condition = render_workflow_expressions(
        "${{ " + jobs["macos"]["if"] + " }}",
        {
            "github.event.pull_request.draft": False,
            "needs.changes.outputs.macos_arm64": str("macos-arm64" in valid).lower(),
            "needs.changes.result": "success",
            "needs.changes.outputs.macos_tests": "all",
            "needs.*.result": ("success", "skipped"),
            "cancelled()": False,
            "github.event_name": "pull_request",
            "true": True,
        },
    )
    assert condition == str(hosted)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX setup steps")
def test_gui_tools_prefer_worker_node_24_and_rustup_over_pixi_defaults(
    tmp_path: Path,
) -> None:
    pixi = tmp_path / "pixi"
    worker = tmp_path / "worker"
    cargo = tmp_path / "cargo/bin"
    for directory, version in ((pixi, "v26.1.0"), (worker, "v24.15.0")):
        directory.mkdir()
        for name in ("node", "npm"):
            tool = directory / name
            tool.write_text(f"#!/bin/sh\necho {version}\n", encoding="utf-8")
            tool.chmod(0o755)
    env = {"PATH": str(pixi), "CARGO_HOME": str(cargo.parent)}
    with pytest.raises(ValueError, match="Node 24"):
        prepare_gui_tools("gui-ci", tmp_path, env)
    env["PATH"] += os.pathsep + str(worker)
    prepare_gui_tools("gui-ci", tmp_path, env)
    assert (
        subprocess.check_output(["node", "--version"], env=env, text=True).strip()
        == "v24.15.0"
    )
    with pytest.raises(ValueError, match="rustup"):
        prepare_gui_tools("gui-rust", tmp_path, env)
    cargo.mkdir(parents=True)
    (cargo / "rustup").touch(mode=0o755)
    for name in ("cargo", "rustc"):
        (worker / name).touch(mode=0o755)
    for proxy in (cargo / "cargo", cargo / "rustc"):
        with pytest.raises(ValueError, match="proxies"):
            prepare_gui_tools("gui-rust", tmp_path, env)
        proxy.touch(mode=0o755)
        with pytest.raises(ValueError, match="proxies"):
            prepare_gui_tools("gui-rust", tmp_path, env)
        proxy.unlink()
        proxy.symlink_to("rustup")
    prepare_gui_tools("gui-rust", tmp_path, env)
    assert shutil.which("rustup", path=env["PATH"]) == str(cargo / "rustup")
    assert shutil.which("cargo", path=env["PATH"]) == str(cargo / "cargo")
    assert shutil.which("rustc", path=env["PATH"]) == str(cargo / "rustc")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX setup steps")
def test_homebrew_rustup_uses_its_keg_proxies_not_the_rust_formula(
    tmp_path: Path,
) -> None:
    linked = tmp_path / "homebrew/bin"
    keg = tmp_path / "homebrew/Cellar/rustup/1.29.3"
    proxies = keg / "libexec/bin"
    for directory in (linked, keg / "bin", proxies):
        directory.mkdir(parents=True)
    # Homebrew wraps rustup in a script and links cargo from its rust formula.
    for tool in (keg / "bin/rustup", linked / "cargo", linked / "rustc"):
        tool.touch(mode=0o755)
    (linked / "rustup").symlink_to(keg / "bin/rustup")
    (proxies / "rustup").touch(mode=0o755)
    env = {"PATH": str(linked), "CARGO_HOME": str(tmp_path / "cargo")}
    with pytest.raises(ValueError, match="proxies"):
        prepare_gui_tools("gui-rust", tmp_path, env)
    for name in ("cargo", "rustc"):
        (proxies / name).symlink_to("rustup")
    prepare_gui_tools("gui-rust", tmp_path, env)
    for name in ("rustup", "cargo", "rustc"):
        assert shutil.which(name, path=env["PATH"]) == str(proxies / name)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX setup steps")
def test_gui_setup_exposes_only_go_and_gofmt_to_the_fresh_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    for tool in ("go", "gofmt", "node", "uv", "cargo"):
        executable = tools / tool
        executable.write_text("#!/bin/sh\necho go1.27.0\n", encoding="utf-8")
        executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    root = tmp_path / "repo"
    (root / "daemon").mkdir(parents=True)
    (root / "daemon/go.mod").write_text("go 1.27.0\n", encoding="utf-8")
    workflow = root / ".github/workflows/gui-dev-setup.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        """jobs:
  setup:
    timeout-minutes: 1
    steps:
      - uses: ./.github/actions/setup-gui
        with: {npm-install: none, go: "true"}
      - run: |
          export PATH=$(dirname "$(command -v go)")
          gofmt > smoke.log
          ! command -v node || exit 1
          ! command -v uv || exit 1
          ! command -v cargo || exit 1
      - uses: actions/upload-artifact@sha
        with: {path: smoke.log}
""",
        encoding="utf-8",
    )
    assert run_steps(root, "gui-dev-setup") == hashlib.sha256(b"go1.27.0\n").hexdigest()


@pytest.mark.parametrize("workflow", MACOS_PR_JOBS)
def test_only_certified_mac_row_is_omitted(workflow: str) -> None:
    path = Path(".github/workflows", f"{workflow}.yml")
    jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
    assert jobs["mac-cert"]["with"]["workflow"] == workflow
    job = jobs[MACOS_PR_JOBS[workflow]]
    assert "mac-cert" in job["needs"]

    def rows(value: str) -> list[Any]:
        context = {
            "needs.mac-cert.outputs.certified": value,
            "github.event_name": "pull_request",
            "inputs.release_tag": "",
        }
        if "strategy" not in job:
            return (
                [job["runs-on"]]
                if matches_workflow_condition(
                    job["if"][3:-2],
                    {
                        **context,
                        "cancelled()": False,
                        "github.event.pull_request.draft": False,
                        "true": True,
                    },
                )
                else []
            )
        matrix = job["strategy"]["matrix"]
        return render_matrix_array(matrix.get("include") or matrix["os"], context)

    hosted = rows("")
    assert rows("false") == hosted
    others = [row for row in hosted if "macos-26" not in str(row)]
    assert len(others) == len(hosted) - 1
    assert rows("true") == others


@pytest.mark.skipif(shutil.which("bash") is None, reason="Requires Bash")
@pytest.mark.skipif(
    sys.platform == "win32", reason="Apple silicon steps run on macOS hosts only"
)
def test_gui_setup_propagates_path_and_environment_between_steps(
    tmp_path: Path,
) -> None:
    workflow = tmp_path / ".github/workflows/gui-dev-setup.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        """jobs:
  setup:
    timeout-minutes: 1
    steps:
      - run: |
          echo "$PWD/fresh home/bin" >> "$GITHUB_PATH"
          echo "CARGO_HOME=$PWD/fresh home" >> "$GITHUB_ENV"
          echo "trusted=false" >> "$GITHUB_OUTPUT"
      - run: |
          test ! -s "$GITHUB_OUTPUT"
          test "${PATH%%:*}" = "$CARGO_HOME/bin"
          test "$CARGO_HOME" = "$PWD/fresh home"
          printf ready > smoke.log
      - uses: actions/upload-artifact@sha
        with: {path: smoke.log}
""",
        encoding="utf-8",
    )
    assert run_steps(tmp_path, "gui-dev-setup") == hashlib.sha256(b"ready").hexdigest()


@pytest.mark.skipif(
    sys.platform == "win32", reason="Apple silicon steps run on macOS hosts only"
)
def test_build_checkout_has_one_commit_and_no_tags_like_the_hosted_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow = tmp_path / ".github/workflows/dev_setup.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        """jobs:
  setup:
    timeout-minutes: 1
    steps:
      - uses: actions/checkout@sha
        with: {persist-credentials: false}
      - run: |
          test "$(git rev-list --count HEAD)" = 1
          test -z "$(git tag)"
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    for command in (
        ["init", "-q"],
        ["add", "."],
        ["commit", "-qm", "Add the job"],
        ["commit", "--allow-empty", "-qm", "Release"],
        ["tag", "v1.2.3"],
    ):
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=T",
                "-c",
                "user.email=t@example.invalid",
                *command,
            ],
            check=True,
        )
    monkeypatch.setattr(ci_macos_pr_build, "host_platform", lambda: "macos-arm64")
    assert run_build(ci_macos_pr_build.git("rev-parse", "HEAD"), "dev_setup") == "-"


@pytest.mark.skipif(shutil.which("bash") is None, reason="Requires Bash")
@pytest.mark.skipif(
    sys.platform == "win32", reason="Apple silicon steps run on macOS hosts only"
)
def test_recipe_failure_cannot_reuse_a_package(tmp_path: Path) -> None:
    workflow = tmp_path / ".github/workflows/mimalloc.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        "jobs:\n  build:\n    timeout-minutes: 1\n    steps:\n"
        "      - run: printf package > candidate.conda\n"
        "      - uses: actions/upload-artifact@sha\n"
        "        with: {path: '*.conda'}\n",
        encoding="utf-8",
    )
    assert run_steps(tmp_path, "mimalloc") == hashlib.sha256(b"package").hexdigest()
    workflow.write_text(
        workflow.read_text(encoding="utf-8").replace("printf package", "exit 1"),
        encoding="utf-8",
    )
    with pytest.raises(subprocess.CalledProcessError):
        run_steps(tmp_path, "mimalloc")
