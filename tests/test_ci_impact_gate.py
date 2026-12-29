"""Regression coverage for Linux symbol activation and nightly attribution."""

import gzip
import hashlib
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import coverage
import pytest

from scripts.ci_github import GitHub
from scripts.ci_impact_backstop import (
    attribution,
    failing_targets,
    first_bad,
    green_nightly,
    replay,
    verified_omission,
)
from scripts.ci_impact_gate import plan
from scripts.ci_impact_observations import SCHEMA, read_observations
from scripts.ci_impact_shadow import GateDecision

CI_POLICY = True


@pytest.fixture(scope="module")
def _git_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Empty initialized git repo template reused to skip repeated git init/config."""
    root = tmp_path_factory.mktemp("ci-impact-gate-git-template")
    for args in (
        ("init", "-qb", "main"),
        ("config", "user.email", "test@example.test"),
        ("config", "user.name", "Test"),
        ("config", "commit.gpgsign", "false"),
    ):
        subprocess.check_output(
            ["git", "-c", "core.hooksPath=", *args],
            cwd=root,
            text=True,
            encoding="utf-8",
        )
    return root / ".git"


def _init_repo(dest: Path, git_template: Path) -> None:
    shutil.copytree(git_template, dest / ".git")


@pytest.mark.parametrize("full_dispatch", [False, True])
def test_1464_replay_uses_only_comparable_full_main_passes(
    tmp_path: Path, _git_template: Path, full_dispatch: bool
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=", *args],
            cwd=tmp_path,
            text=True,
            encoding="utf-8",
        ).strip()

    _init_repo(tmp_path, _git_template)
    for label in ("scheduled", "manual", "failed"):
        git("commit", "--allow-empty", "-qm", label)
    head, manual, scheduled = git("rev-list", "HEAD").splitlines()
    git("checkout", "-qb", "not-main", scheduled)
    git("commit", "--allow-empty", "-qm", "untrusted")
    off_main = git("rev-parse", "HEAD")

    class RunServer(GitHub):
        def request(self, method: str, path: str, data: object = None) -> object:
            if "event=schedule&branch=main" in path:
                return {
                    "workflow_runs": [
                        {"id": 10, "head_sha": scheduled, "event": "schedule"}
                    ]
                }
            if "event=workflow_dispatch&branch=main" in path:
                return {
                    "workflow_runs": [
                        {"id": 30, "head_sha": off_main, "event": "workflow_dispatch"},
                        {"id": 20, "head_sha": manual, "event": "workflow_dispatch"},
                    ]
                }
            if path.endswith("/jobs?filter=latest&per_page=100&page=1"):
                return {
                    "jobs": [
                        {
                            "name": "test-ubuntu / all",
                            "steps": [
                                {"name": "Run Tests", "conclusion": "success"},
                                {
                                    "name": "Export Linux test observations",
                                    "conclusion": "success"
                                    if full_dispatch or "/30/" in path
                                    else "skipped",
                                },
                            ],
                        }
                    ]
                }
            raise AssertionError(path)

    assert green_nightly(RunServer("owner/repo"), tmp_path, 40, head) == (
        manual if full_dispatch else scheduled
    )


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/wgsextract_cli/core/writer.py", {"tests/test_text_newlines.py"}),
        (
            "src/wgsextract_cli/commands/health/pgx.py",
            {"tests/test_command_needs.py"},
        ),
        (
            "src/wgsextract_cli/core/chunked_alignment.py",
            {"tests/test_chunked_realign.py"},
        ),
        (
            "src/wgsextract_cli/commands/ancestry/_relate_vcf.py",
            {"tests/test_somalier_relate.py"},
        ),
        ("tests/conftest.py", set()),
        ("src/wgsextract_cli/core/__init__.py", set()),
        (
            "scripts/maintainer_files.py",
            {"tests/test_maintainer_downloads.py"},
        ),
    ],
    ids=[
        "891-writer",
        "879-pharmcat",
        "1278-chunked",
        "1261-somalier",
        "root-fixture",
        "package-initializer",
        "1778-pinned-download",
    ],
)
def test_symbol_gate_preserves_historical_contracts_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _git_template: Path,
    path: str,
    expected: set[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            text=True,
            encoding="utf-8",
        ).strip()

    _init_repo(tmp_path, _git_template)
    test_files = expected | {"tests/test_legacy.py"}
    Path("tests").mkdir()
    for test in test_files:
        Path(test).write_text("def test_behavior():\n    pass\n", encoding="utf-8")
    if not expected:
        for name in ("test_server_paths.py", "test_realign_resume.py"):
            (Path("tests") / name).write_text(
                "def test_behavior():\n    pass\n", encoding="utf-8"
            )
    source = Path(path)
    source.parent.mkdir(parents=True, exist_ok=True)
    initializer = path.endswith("/__init__.py")
    source.write_text(
        "VALUE = 'before'\n"
        if initializer
        else "def write(path):\n    path.write_text('before\\n')\n",
        encoding="utf-8",
    )
    Path("pixi.lock").write_bytes(b"lock")
    git("add", ".")
    git("commit", "-qm", "Base")
    base = git("rev-parse", "HEAD")
    source.write_text(
        "VALUE = 'after'\n"
        if initializer
        else "def write(path):\n    path.write_text('after')\n",
        encoding="utf-8",
    )
    git("commit", "-qam", "Change writer behavior")
    Path("out").mkdir()
    map_path = Path("out/map.json.gz")
    legacy = '["tests/test_legacy.py"]'
    recorded = datetime.now(timezone.utc)

    def set_age(hours: int) -> None:
        observed_calls = expected - {"tests/test_maintainer_downloads.py"}
        with gzip.open(map_path, "wt", encoding="utf-8") as stream:
            json.dump(
                {
                    "manifest": {
                        "source_sha": base,
                        "schema": SCHEMA,
                        "platform": "Linux",
                        "machine": "x86_64",
                        "python": platform.python_version(),
                        "profile": "ubuntu-x64/all/skip-independent=false",
                        "run_id": 1,
                        "attempt": 1,
                        "lock_sha256": hashlib.sha256(b"lock").hexdigest(),
                        "recorded_at": (recorded - timedelta(hours=hours)).isoformat(),
                    },
                    "observed_tests": sorted(expected or test_files),
                    "modules": {path: sorted(observed_calls)},
                    "functions": {path: {"write": sorted(observed_calls)}},
                    "symbol_reads": {},
                    "seconds": {},
                },
                stream,
            )

    def run_gate(
        *, event: str = "pull_request", disabled: bool = False, ready_tier: bool = False
    ) -> GateDecision:
        return plan(
            tmp_path,
            event=event,
            base=base,
            observations=map_path,
            legacy=legacy,
            disabled=disabled,
            ready_tier=ready_tier,
        )

    assert run_gate()["mode"] == "legacy-observation-gap"
    set_age(49)
    assert run_gate() == {
        "mode": "legacy-stale-map",
        "selection": ["tests/test_legacy.py"],
    }
    set_age(1)
    assert run_gate(disabled=True)["selection"] == ["tests/test_legacy.py"]
    assert run_gate(event="merge_group")["selection"] == ["tests/test_legacy.py"]
    if expected:
        selected = run_gate()
        assert selected["mode"] == "symbol"
        assert expected <= set(selected["selection"])
        assert "tests/test_legacy.py" not in selected["selection"]
        if path.endswith("/writer.py"):
            git("switch", "--detach", base)
            newer_test = "tests/test_new_since_map.py"
            Path(newer_test).write_text(
                "def test_new_caller():\n    pass\n", encoding="utf-8"
            )
            git("add", newer_test)
            git("commit", "-qm", "Add a new caller after the nightly map")
            newer_base = git("rev-parse", "HEAD")
            source.write_text(
                "def write(path):\n    path.write_text('after')\n", encoding="utf-8"
            )
            git("commit", "-qam", "Edit writer against newer base")
            checked = plan(
                tmp_path,
                event="pull_request",
                base=newer_base,
                observations=map_path,
                legacy=legacy,
                disabled=False,
            )
            assert newer_test in checked["selection"]
    else:
        assert run_gate() == {"mode": "universal-full", "selection": "all"}
        assert run_gate(ready_tier=True) == {
            "mode": "universal-fast",
            "selection": [
                "tests/test_legacy.py",
                *([] if initializer else ["tests/test_realign_resume.py"]),
                "tests/test_server_paths.py",
            ],
        }


@pytest.mark.parametrize(
    ("drift", "mode"),
    [
        ("added", "symbol"),
        ("modified", "symbol"),
        ("deleted", "symbol"),
        ("no-importer", "legacy-unobserved-source-drift"),
        ("dynamic", "legacy-unobserved-source-drift"),
        ("relative-dynamic", "symbol"),
        ("relative-dynamic-unknown", "legacy-unobserved-source-drift"),
        ("builtin-fromlist", "symbol"),
        ("builtin-fromlist-unknown", "legacy-unobserved-source-drift"),
        ("unparsed", "legacy-unobserved-source-drift"),
        ("initializer", "legacy-unobserved-source-drift"),
        ("asset", "legacy-unobserved-source-drift"),
        ("harness", "legacy-test-harness-changed-since-map"),
        ("project-config", "legacy-test-harness-changed-since-map"),
        ("run-45252205057", "legacy-test-harness-changed-since-map"),
    ],
)
def test_1482_symbol_gate_resolves_importable_drift_but_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _git_template: Path,
    drift: str,
    mode: str,
) -> None:
    # Run 45252205057 tested e69ea2587 (PR #1470) against 64c2c6924,
    # with a 7f81a036c map exported by nightly run 45233258080. Model its PR
    # and the intervening native-aligner, OpenAPI and test helper changes.
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=", *args],
            cwd=tmp_path,
            text=True,
            encoding="utf-8",
        ).strip()

    def write(path: str, text: str) -> None:
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")

    def commit() -> str:
        git("add", ".")
        git("commit", "-qm", "Tree under test")
        return git("rev-parse", "HEAD")

    _init_repo(tmp_path, _git_template)
    source = "src/wgsextract_cli/core"
    module = f"{source}/native_aligners.py"
    launcher = "tests/fake_tool_launchers.py"
    schema = "src/wgsextract_cli/assets/schemas/wgsextract.server.openapi.json"
    workflow = ".github/workflows/install_lab.yml"
    write(workflow, "name: before\n")
    write("pixi.lock", "lock")
    write("tests/test_github_actions_policy.py", "def test_workflows(): pass\n")
    write("tests/test_legacy.py", "def test_unrelated(): pass\n")
    caller = "tests/test_native_aligners_minimap2.py"
    dynamic_caller = "tests/test_dynamic_importer.py"
    write(caller, "from wgsextract_cli.core.backends import align\n")
    write(
        f"{source}/backends.py",
        "from .native_aligners import align\n"
        if drift not in {"added", "no-importer"}
        else "def align(): pass\n",
    )
    if drift == "no-importer":
        write(caller, 'EXPECTED_LOGGER = "wgsextract_cli.core.native_aligners"\n')
    if drift in {"relative-dynamic", "relative-dynamic-unknown"}:
        anchor = '"wgsextract_cli.core"' if drift == "relative-dynamic" else "package"
        write(
            dynamic_caller,
            "from importlib import import_module as load\n"
            "def call(package):\n"
            f'    return load(name=".native_aligners", package={anchor})\n',
        )
    if drift in {"builtin-fromlist", "builtin-fromlist-unknown"}:
        names = '["native_aligners"]' if drift == "builtin-fromlist" else "fromlist"
        write(
            dynamic_caller,
            "def call(fromlist):\n"
            f'    return __import__("wgsextract_cli.core", fromlist={names})\n',
        )
    if drift not in {"added", "no-importer"}:
        write(module, "def align(): return 'old'\n")
    if drift in {"asset", "run-45252205057"}:
        write(schema, "{}\n")
    if drift in {"harness", "run-45252205057"}:
        write(launcher, "def launch(): return 'old'\n")
    map_sha = commit()
    if drift == "deleted":
        (tmp_path / module).unlink()
    else:
        write(module, "def align(): return 'new'\n")
    if drift == "added":
        write(f"{source}/backends.py", "from .native_aligners import align\n")
    if drift == "dynamic":
        write(
            module,
            "from importlib import import_module as load\n"
            "def align(name): return load(name)\n",
        )
    if drift == "unparsed":
        write(module, "def align(!!!)\n")
    if drift == "initializer":
        write(f"{source}/__init__.py", "from .native_aligners import align\n")
    if drift in {"asset", "run-45252205057"}:
        write(schema, '{"info": {}}\n')
    if drift in {"harness", "run-45252205057"}:
        write(launcher, "def launch(): return 'new'\n")
    if drift == "project-config":
        write("pyproject.toml", "[tool.pytest.ini_options]\naddopts = '-x'\n")
    base = commit()
    write(workflow, "name: after\n")
    commit()
    map_path = tmp_path / "map.json.gz"
    with gzip.open(map_path, "wt", encoding="utf-8") as stream:
        json.dump(
            {
                "manifest": {
                    "source_sha": map_sha,
                    "schema": SCHEMA,
                    "platform": "Linux",
                    "machine": "x86_64",
                    "python": platform.python_version(),
                    "profile": "ubuntu-x64/all/skip-independent=false",
                    "run_id": 45233258080,
                    "attempt": 1,
                    "lock_sha256": hashlib.sha256(b"lock").hexdigest(),
                },
                "observed_tests": ["tests/test_github_actions_policy.py"],
                "modules": {},
                "functions": {},
                "symbol_reads": {},
                "seconds": {},
            },
            stream,
        )
    monkeypatch.chdir(tmp_path)
    result = plan(
        tmp_path,
        event="pull_request",
        base=base,
        observations=map_path,
        legacy='["tests/test_legacy.py"]',
        disabled=False,
    )
    selected = [caller, "tests/test_github_actions_policy.py"]
    if drift in {"relative-dynamic", "builtin-fromlist"}:
        selected.append(dynamic_caller)
    assert result == {
        "mode": mode,
        "selection": sorted(selected) if mode == "symbol" else ["tests/test_legacy.py"],
    }


def test_backstop_requires_reproduction_after_a_clean_boundary() -> None:
    outcomes = iter(["pass", "fail", "pass"])
    assert first_bad(["one", "two", "three"], lambda _: next(outcomes))[0] is None
    outcomes = iter(["pass", "fail", "fail"])
    assert first_bad(["one", "two", "three"], lambda _: next(outcomes)) == (
        "two",
        "reproduced",
    )
    outcomes = iter(["unknown", "fail", "fail"])
    assert first_bad(["one", "two", "three"], lambda _: next(outcomes))[0] is None


def test_symbol_gate_reports_bad_legacy_selection_without_a_traceback(
    tmp_path: Path,
) -> None:
    output = tmp_path / "decision.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.ci_impact_gate",
            "--legacy",
            "tests/test_writer.py",
            "--event",
            "pull_request",
            "--base",
            "HEAD",
            "--observations",
            str(tmp_path / "map.json.gz"),
            "--output",
            str(output),
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 2
    assert "--legacy" in result.stderr and "JSON array" in result.stderr
    assert "Traceback" not in result.stderr
    assert not output.exists()


def test_backstop_replays_only_the_failed_parameter_and_collection_module(
    tmp_path: Path,
) -> None:
    junit = tmp_path / "pytest.xml"
    junit.write_text(
        """<testsuite>
        <testcase classname="tests.test_writer.TestWriter" name="test_write[good]" />
        <testcase classname="tests.test_writer.TestWriter" name="test_write[bad]"><failure /></testcase>
        <testcase classname="" name="tests.test_broken"><error message="collection failure" /></testcase>
        </testsuite>""",
        encoding="utf-8",
    )
    assert failing_targets(junit, {"tests/test_writer.py", "tests/test_broken.py"}) == {
        "tests/test_writer.py": {
            "tests/test_writer.py::TestWriter::test_write[bad]": "failure"
        },
        "tests/test_broken.py": {"tests/test_broken.py": "error collection failure"},
    }


@pytest.mark.parametrize(
    ("real_stand_ins", "supports_mode"), [(False, True), (True, True), (True, False)]
)
def test_replay_reuses_tools_and_runs_historical_source(
    tmp_path: Path, _git_template: Path, real_stand_ins: bool, supports_mode: bool
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=tmp_path,
            text=True,
            encoding="utf-8",
        ).strip()

    _init_repo(tmp_path, _git_template)
    for filename in ("pixi.lock", "pixi.toml", "pyproject.toml"):
        (tmp_path / filename).touch()
    workspace = tmp_path / "out"
    workspace.mkdir()
    test = "tests/test_local_tool.py"
    (tmp_path / "tests").mkdir()
    (tmp_path / test).write_text(
        "from pathlib import Path\n"
        "def test_tool(request):\n"
        f"    assert request.config.getoption('--real-stand-ins', default=False) is {real_stand_ins}\n"
        "    assert Path('.pixi/envs/prepared/bin/tool').read_text() == 'ready'\n",
        encoding="utf-8",
    )
    if supports_mode:
        (tmp_path / "tests/conftest.py").write_text(
            "def pytest_addoption(parser):\n"
            "    parser.addoption('--real-stand-ins', action='store_true')\n",
            encoding="utf-8",
        )
    git("add", ".")
    git("commit", "-qm", "Use prepared local tool")
    sha = git("rev-parse", "HEAD")
    (tmp_path / test).write_text(
        "def test_tool():\n    assert False\n", encoding="utf-8"
    )
    tool = tmp_path / ".pixi/envs/prepared/bin/tool"
    tool.parent.mkdir(parents=True)
    tool.write_text("ready", encoding="utf-8")
    assert replay(
        tmp_path, workspace, sha, test, f"{test}::test_tool", "failure", real_stand_ins
    ) == ("pass" if supports_mode else "unknown")
    assert tool.read_text(encoding="utf-8") == "ready"
    assert not (workspace / "tree").exists()
    collision = workspace / "tree"
    collision.mkdir()
    sentinel = collision / "existing.txt"
    sentinel.write_text("keep", encoding="utf-8")
    assert replay(tmp_path, workspace, sha, test, f"{test}::test_tool", "") == "unknown"
    assert sentinel.read_text(encoding="utf-8") == "keep"


def test_backstop_requires_a_real_omission_on_identical_pr_tree() -> None:
    path = "tests/test_text_newlines.py"
    receipt = {
        "schema": 1,
        "run_id": 4,
        "pr_head": "pr-head",
        "tested_git_tree": "tested-tree",
        "run_outcome": "success",
        "gate_mode": "symbol",
        "actual_selected": [path],
        "effective_selected": [],
        "variants": {"symbol": {"omitted": [path]}},
    }
    assert verified_omission(receipt, "tested-tree", "pr-head", path, 4)
    assert not verified_omission(receipt, "different-tree", "pr-head", path, 4)
    assert not verified_omission(
        receipt | {"gate_mode": "legacy"}, "tested-tree", "pr-head", path, 4
    )
    assert not verified_omission(
        receipt | {"effective_selected": [path]}, "tested-tree", "pr-head", path, 4
    )


@pytest.mark.parametrize(("attempt", "attributed"), [(1, True), (0, False), (3, False)])
def test_1929_nightly_accepts_linux_receipt_after_a_failed_windows_job_rerun(
    monkeypatch: pytest.MonkeyPatch, attempt: int, attributed: bool
) -> None:
    root = Path(__file__).resolve().parents[1]
    commit, tree = subprocess.check_output(
        ["git", "show", "-s", "--format=%H%n%T", "HEAD"], cwd=root, text=True
    ).splitlines()
    head = "b" * 40
    test = "tests/test_text_newlines.py"
    repository = "owner/repo"
    receipt = {
        "schema": 2,
        "run_id": 4,
        "attempt": attempt,
        "pr_head": head,
        "tested_git_tree": tree,
        "run_outcome": "success",
        "gate_mode": "symbol",
        "legacy_selected": [test],
        "effective_selected": [],
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("test-selection-shadow.json", json.dumps(receipt))
    payload = buffer.getvalue()
    run = subprocess.run
    downloads = []

    def download_artifact(args: list[str], **kwargs: Any) -> Any:
        if args == ["gh", "api", f"repos/{repository}/actions/artifacts/12/zip"]:
            downloads.append(args)
            return subprocess.CompletedProcess(args, 0, stdout=payload, stderr=b"")
        if args[0] == "gh":
            pytest.fail(f"Unexpected GitHub request: {args}")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", download_artifact)

    class RunServer(GitHub):
        def request(self, method: str, path: str, data: object = None) -> object:
            if path.endswith(f"commits/{commit}/pulls"):
                return [
                    {
                        "number": 20,
                        "merged_at": "2026-12-03T20:01:00Z",
                        "merge_commit_sha": commit,
                        "base": {"ref": "main"},
                        "head": {"sha": head, "repo": {"full_name": repository}},
                    }
                ]
            if "/actions/workflows/pr_ci.yml/runs?" in path:
                return {
                    "workflow_runs": [
                        {
                            "id": 4,
                            "head_sha": head,
                            "conclusion": "success",
                            "run_attempt": 2,
                        }
                    ]
                }
            if path.endswith("actions/runs/4/artifacts?name=test-selection-shadow"):
                return {
                    "artifacts": [
                        {"id": 12, "expired": False, "size_in_bytes": len(payload)}
                    ]
                }
            raise AssertionError(path)

    miss = attribution(RunServer(repository), root, commit, test)
    assert downloads == [["gh", "api", f"repos/{repository}/actions/artifacts/12/zip"]]
    if attributed:
        assert miss is not None
        assert (miss["pr"], miss["pr_run"], miss["test"]) == (20, 4, test)
    else:
        assert miss is None


def test_2649_subprocess_and_zygote_coverage_reach_symbol_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _git_template: Path
) -> None:
    repo_root = Path(__file__).resolve().parents[1]

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=tmp_path,
            text=True,
            encoding="utf-8",
        ).strip()

    _init_repo(tmp_path, _git_template)

    (tmp_path / ".github").mkdir()
    shutil.copy2(
        repo_root / ".github" / "coverage-impact.ini",
        tmp_path / ".github" / "coverage-impact.ini",
    )
    (tmp_path / "pixi.lock").write_bytes(b"lock")
    target = tmp_path / "src" / "wgsextract_cli" / "sample_target.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "def compute():\n"
        "    return 'before'\n\n"
        "def parent_loss_cleanup():\n"
        "    return 'cleaned'\n\n"
        "def forkserver_first():\n"
        "    return 'first'\n\n"
        "def forkserver_second():\n"
        "    return 'second'\n",
        encoding="utf-8",
    )

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_inproc.py").write_text(
        "from sample_target import compute\n\n"
        "def test_direct():\n"
        "    assert compute() == 'before'\n",
        encoding="utf-8",
    )
    (tests_dir / "test_subprocess_cli.py").write_text(
        "import subprocess, sys\n\n"
        "def test_cli_child(tmp_path):\n"
        "    result = subprocess.run(\n"
        "        [sys.executable, '-c',\n"
        "         \"from sample_target import compute; assert compute() == 'before'\"],\n"
        "        cwd=tmp_path,\n"
        "        capture_output=True,\n"
        "        text=True,\n"
        "        encoding='utf-8',\n"
        "        check=False,\n"
        "    )\n"
        "    assert result.returncode == 0, result.stderr\n",
        encoding="utf-8",
    )
    (tests_dir / "test_subprocess_os_exit.py").write_text(
        "import subprocess, sys\n\n"
        "def test_parent_loss_os_exit(tmp_path):\n"
        "    result = subprocess.run(\n"
        "        [sys.executable, '-c',\n"
        "         'import os; from sample_target import parent_loss_cleanup; '\n"
        "         \"assert parent_loss_cleanup() == 'cleaned'; os._exit(1)\"],\n"
        "        cwd=tmp_path,\n"
        "        capture_output=True,\n"
        "        text=True,\n"
        "        encoding='utf-8',\n"
        "        check=False,\n"
        "    )\n"
        "    assert result.returncode == 1, result.stderr\n",
        encoding="utf-8",
    )
    (tests_dir / "test_legacy.py").write_text(
        "def test_unrelated():\n    assert True\n", encoding="utf-8"
    )
    compute_tests = ["tests/test_inproc.py", "tests/test_subprocess_cli.py"]
    run_tests = [*compute_tests, "tests/test_subprocess_os_exit.py"]
    if sys.platform != "win32":
        (tmp_path / "child_cov_helper.py").write_text(
            "import contextlib, multiprocessing.forkserver as mp_fs, os\n"
            "import coverage\n\n"
            "_STRIP = ('COVERAGE_PROCESS_START', 'COVERAGE_PROCESS_CONFIG', 'PYTEST_CURRENT_TEST')\n"
            "_PASS = (*_STRIP, 'COVERAGE_FILE')\n\n"
            "def start_child_coverage():\n"
            "    cfg = os.environ.get('COVERAGE_PROCESS_START')\n"
            "    if not cfg or coverage.Coverage.current() is not None:\n"
            "        return None\n"
            "    cov = coverage.Coverage(config_file=cfg)\n"
            "    cov._warn_no_data = False\n"
            "    cov._warn_unimported_source = False\n"
            "    cov._warn_preimported_source = False\n"
            "    cov.start()\n"
            "    return cov\n\n"
            "def child_coverage_env():\n"
            "    return {k: os.environ[k] for k in _PASS if k in os.environ}\n\n"
            "def ensure_untraced_forkserver():\n"
            "    saved = {k: os.environ.pop(k) for k in _STRIP if k in os.environ}\n"
            "    try:\n"
            "        mp_fs.ensure_running()\n"
            "    finally:\n"
            "        os.environ.update(saved)\n\n"
            "@contextlib.contextmanager\n"
            "def child_coverage(env):\n"
            "    os.environ.update(env)\n"
            "    cov = start_child_coverage()\n"
            "    try:\n"
            "        yield\n"
            "    finally:\n"
            "        if cov is not None:\n"
            "            cov.stop()\n"
            "            cov.save()\n",
            encoding="utf-8",
        )
        (tests_dir / "test_zygote_child.py").write_text(
            "import os\n"
            "import sample_target as preloaded\n"
            "from child_cov_helper import start_child_coverage\n\n"
            "def test_forked_worker(tmp_path):\n"
            "    pid = os.fork()\n"
            "    if pid == 0:\n"
            "        os.chdir(tmp_path)\n"
            "        cov = start_child_coverage()\n"
            "        try:\n"
            "            assert preloaded.compute() == 'before'\n"
            "        finally:\n"
            "            if cov is not None:\n"
            "                cov.stop()\n"
            "                cov.save()\n"
            "        os._exit(0)\n"
            "    _, status = os.waitpid(pid, 0)\n"
            "    assert os.waitstatus_to_exitcode(status) == 0\n",
            encoding="utf-8",
        )
        (tmp_path / "forkserver_target.py").write_text(
            "import sample_target\n"
            "from child_cov_helper import child_coverage\n\n"
            "def run_target(func_name, env):\n"
            "    with child_coverage(env):\n"
            "        getattr(sample_target, func_name)()\n",
            encoding="utf-8",
        )
        (tests_dir / "test_forkserver_first.py").write_text(
            "import multiprocessing\n"
            "import forkserver_target\n"
            "from child_cov_helper import (\n"
            "    child_coverage_env,\n"
            "    ensure_untraced_forkserver,\n"
            ")\n\n"
            "def test_forkserver_first():\n"
            "    multiprocessing.set_forkserver_preload(['sample_target'])\n"
            "    ensure_untraced_forkserver()\n"
            "    ctx = multiprocessing.get_context('forkserver')\n"
            "    proc = ctx.Process(\n"
            "        target=forkserver_target.run_target,\n"
            "        args=('forkserver_first', child_coverage_env()),\n"
            "    )\n"
            "    proc.start()\n"
            "    try:\n"
            "        proc.join(10)\n"
            "        assert proc.exitcode == 0\n"
            "    finally:\n"
            "        if proc.is_alive():\n"
            "            proc.terminate()\n"
            "            proc.join(1)\n"
            "            if proc.is_alive():\n"
            "                proc.kill()\n"
            "                proc.join()\n",
            encoding="utf-8",
        )
        (tests_dir / "test_forkserver_second.py").write_text(
            "import multiprocessing\n"
            "import forkserver_target\n"
            "from child_cov_helper import (\n"
            "    child_coverage_env,\n"
            "    ensure_untraced_forkserver,\n"
            ")\n\n"
            "def test_forkserver_second():\n"
            "    ensure_untraced_forkserver()\n"
            "    ctx = multiprocessing.get_context('forkserver')\n"
            "    proc = ctx.Process(\n"
            "        target=forkserver_target.run_target,\n"
            "        args=('forkserver_second', child_coverage_env()),\n"
            "    )\n"
            "    proc.start()\n"
            "    try:\n"
            "        proc.join(10)\n"
            "        assert proc.exitcode == 0\n"
            "    finally:\n"
            "        if proc.is_alive():\n"
            "            proc.terminate()\n"
            "            proc.join(1)\n"
            "            if proc.is_alive():\n"
            "                proc.kill()\n"
            "                proc.join()\n",
            encoding="utf-8",
        )
        compute_tests.append("tests/test_zygote_child.py")
        run_tests.extend(
            [
                "tests/test_zygote_child.py",
                "tests/test_forkserver_first.py",
                "tests/test_forkserver_second.py",
            ]
        )

    git("add", ".")
    git("commit", "-qm", "Base")
    base = git("rev-parse", "HEAD")

    (tmp_path / "out").mkdir()
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "COVERAGE_PROCESS_START",
            "COVERAGE_PROCESS_CONFIG",
            "COVERAGE_FILE",
            "PYTEST_CURRENT_TEST",
        }
    }
    clean_env["PYTHONPATH"] = os.pathsep.join(
        [str(tmp_path / "src" / "wgsextract_cli"), str(repo_root), str(tmp_path)]
    )
    clean_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    # The lean ci-policy env installs coverage without pytest-cov, so drive
    # coverage contexts in-process while loading scripts.ci_impact_observations.
    runner = """
import sys
import pytest
from coverage import Coverage

cov = Coverage(config_file=".github/coverage-impact.ini", data_suffix=True)

class Contexts:
    def pytest_addoption(self, parser):
        parser.addoption("--cov-context", default="")
        parser.addoption("--cov-config", default="")

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item):
        cov.switch_context(item.nodeid + "|run")
        try:
            yield
        finally:
            cov.switch_context("")

with cov.collect():
    status = pytest.main(sys.argv[1:], plugins=[Contexts()])
cov.save()
combined = Coverage(config_file=".github/coverage-impact.ini")
combined.combine()
combined.save()
sys.exit(status)
"""
    run = subprocess.run(
        [
            sys.executable,
            "-c",
            runner,
            "-q",
            "-p",
            "no:pytest_cov",
            "-o",
            "addopts=",
            f"--rootdir={tmp_path}",
            "--cov-context=test",
            "--cov-config=.github/coverage-impact.ini",
            "-p",
            "scripts.ci_impact_observations",
            f"--basetemp={tmp_path / 'out' / 'pytest'}",
            *run_tests,
        ],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr

    tracked = set(git("ls-files").splitlines())
    cov_data = coverage.CoverageData(basename=str(tmp_path / "out" / ".coverage"))
    cov_data.read()
    observed = read_observations(cov_data, tmp_path, tracked)

    source_rel = "src/wgsextract_cli/sample_target.py"
    functions = observed["functions"].get(source_rel, {})
    assert set(compute_tests) <= set(functions.get("compute", ()))
    assert functions.get("parent_loss_cleanup") == ["tests/test_subprocess_os_exit.py"]
    if sys.platform != "win32":
        assert functions.get("forkserver_first") == ["tests/test_forkserver_first.py"]
        assert functions.get("forkserver_second") == ["tests/test_forkserver_second.py"]

    map_path = tmp_path / "out" / "map.json.gz"
    with gzip.open(map_path, "wt", encoding="utf-8") as stream:
        json.dump(
            {
                "manifest": {
                    "source_sha": base,
                    "schema": SCHEMA,
                    "platform": "Linux",
                    "machine": "x86_64",
                    "python": platform.python_version(),
                    "profile": "ubuntu-x64/all/skip-independent=false",
                    "run_id": 1,
                    "attempt": 1,
                    "lock_sha256": hashlib.sha256(b"lock").hexdigest(),
                    "recorded_at": datetime.now(timezone.utc).isoformat(),
                },
                **observed,
                "seconds": {},
            },
            stream,
        )

    target.write_text(
        "def compute():\n"
        "    return 'after'\n\n"
        "def parent_loss_cleanup():\n"
        "    return 'cleaned-after'\n\n"
        "def forkserver_first():\n"
        "    return 'first'\n\n"
        "def forkserver_second():\n"
        "    return 'second-after'\n",
        encoding="utf-8",
    )
    git("commit", "-qam", "Change target bodies")

    monkeypatch.chdir(tmp_path)
    decision = plan(
        tmp_path,
        event="pull_request",
        base=base,
        observations=map_path,
        legacy='["tests/test_legacy.py"]',
        disabled=False,
    )
    expected_selected = {*compute_tests, "tests/test_subprocess_os_exit.py"}
    if sys.platform != "win32":
        expected_selected.add("tests/test_forkserver_second.py")
    assert decision["mode"] == "symbol"
    assert expected_selected <= set(decision["selection"])
    if sys.platform != "win32":
        assert "tests/test_forkserver_first.py" not in decision["selection"]
    assert "tests/test_legacy.py" not in decision["selection"]


def test_2292_symbol_gate_activates_for_gui_plus_src_pr_and_keeps_gui_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _git_template: Path
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=tmp_path,
            text=True,
            encoding="utf-8",
        ).strip()

    def write(relative: str, text: str) -> None:
        file = tmp_path / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")

    _init_repo(tmp_path, _git_template)

    def repo_path(*parts: str) -> str:
        return "/".join(parts)

    feature = repo_path("src", "wgsextract_cli", "core", "feature.py")
    gui_context = repo_path("gui", "next", "src", "tools", "context.ts")
    gui_contract = repo_path("gui", "app", "shared", "generated", "result-records.ts")
    gui_tasks = repo_path("gui", "tools", "tasks.py")
    gui_precheck = repo_path("gui", "tools", "precheck.py")
    native_py = repo_path("native", "clair3", "finalize.py")

    write("pixi.lock", "lock")
    write(feature, "def run():\n    return 'before'\n")
    write(gui_context, "export const mode = 'before';\n")
    write(gui_contract, "export type R = 1;\n")
    write(gui_tasks, "from precheck import check\n")
    write(gui_precheck, "def check():\n    return 1\n")
    write(native_py, "def run():\n    return 1\n")

    write("tests/test_feature.py", "def test_feature():\n    pass\n")
    write(
        "tests/test_server_contracts.py",
        f'CONTRACT = "{gui_contract}"\ndef test_contract():\n    pass\n',
    )
    write(
        "tests/test_server_jobs.py",
        "from test_server_contracts import CONTRACT\ndef test_jobs():\n    pass\n",
    )
    write(
        "tests/test_tasks.py",
        f'TASKS = "{gui_tasks}"\ndef test_tasks():\n    pass\n',
    )
    write(
        "tests/test_desktop_output_defaults.py",
        "REPOSITORY_GUARD = True\ndef test_guard():\n    pass\n",
    )
    write("tests/test_legacy.py", "def test_unrelated():\n    pass\n")

    git("add", ".")
    git("commit", "-qm", "Base")
    base = git("rev-parse", "HEAD")

    map_path = tmp_path / "out" / "map.json.gz"
    map_path.parent.mkdir()
    with gzip.open(map_path, "wt", encoding="utf-8") as stream:
        json.dump(
            {
                "manifest": {
                    "source_sha": base,
                    "schema": SCHEMA,
                    "platform": "Linux",
                    "machine": "x86_64",
                    "python": platform.python_version(),
                    "profile": "ubuntu-x64/all/skip-independent=false",
                    "run_id": 1,
                    "attempt": 1,
                    "lock_sha256": hashlib.sha256(b"lock").hexdigest(),
                    "recorded_at": datetime.now(timezone.utc).isoformat(),
                },
                "observed_tests": ["tests/test_feature.py", "tests/test_legacy.py"],
                "modules": {feature: ["tests/test_feature.py", "tests/test_legacy.py"]},
                "functions": {feature: {"run": ["tests/test_feature.py"]}},
                "symbol_reads": {},
                "seconds": {},
            },
            stream,
        )

    # Combined src/ + gui/ PR activates symbol selection instead of falling back.
    write(feature, "def run():\n    return 'after'\n")
    write(gui_context, "export const mode = 'after';\n")
    write(gui_contract, "export type R = 2;\n")
    write(gui_precheck, "def check():\n    return 2\n")
    git("commit", "-qam", "Edit CLI feature and GUI files")

    monkeypatch.chdir(tmp_path)
    decision = plan(
        tmp_path,
        event="pull_request",
        base=base,
        observations=map_path,
        legacy='["tests/test_legacy.py"]',
        disabled=False,
    )
    assert decision == {
        "mode": "symbol",
        "selection": [
            "tests/test_desktop_output_defaults.py",
            "tests/test_feature.py",
            "tests/test_server_contracts.py",
            "tests/test_server_jobs.py",
            "tests/test_tasks.py",
        ],
    }

    # Touching an unreferenced native Python script still fails closed to legacy.
    write(native_py, "def run():\n    return 2\n")
    git("commit", "-qam", "Also edit unreferenced native Python script")
    fallback = plan(
        tmp_path,
        event="pull_request",
        base=base,
        observations=map_path,
        legacy='["tests/test_legacy.py"]',
        disabled=False,
    )
    assert fallback == {
        "mode": "legacy-unmatched-or-empty",
        "selection": ["tests/test_legacy.py"],
    }


def test_sota6_escape_rate_summary_trips_kill_switch_above_threshold() -> None:
    from scripts.ci_impact_backstop import escape_rate_summary

    # Historical audit baseline: 4 misses out of 52 observed failures (7.69% > 5%).
    high = escape_rate_summary(4, 52)
    assert high["escape_rate"] == pytest.approx(4 / 52, abs=1e-4)
    assert high["trip_kill_switch"] is True
    assert high["kill_switch_var"] == "CI_DISABLE_SYMBOL_SELECTION=true"

    ok = escape_rate_summary(1, 50)
    assert ok["escape_rate"] == pytest.approx(0.02)
    assert ok["trip_kill_switch"] is False
    assert ok["kill_switch_var"] is None

    empty = escape_rate_summary(0, 0)
    assert empty["escape_rate"] is None
    assert empty["trip_kill_switch"] is False


@pytest.mark.parametrize("real_stand_ins", [False, True])
def test_sota6_backstop_cli_emits_escape_rate_and_kill_switch_trigger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    _git_template: Path,
    real_stand_ins: bool,
) -> None:
    """SOTA-6: backstop CLI computes escape rate from real JUnit observations,
    writes it to report.json + step summary, and surfaces CI_DISABLE_SYMBOL_SELECTION=true
    on both investigate and publish when above threshold."""
    from scripts import ci_impact_backstop as backstop

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo, _git_template)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_alpha.py").write_text(
        "def test_a():\n    assert True\n", encoding="utf-8"
    )
    (repo / "tests" / "test_beta.py").write_text(
        "def test_b():\n    assert True\n", encoding="utf-8"
    )
    subprocess.check_output(["git", "add", "."], cwd=repo)
    subprocess.check_output(
        ["git", "-c", "core.hooksPath=", "commit", "-qm", "baseline"], cwd=repo
    )
    baseline_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    (repo / "tests" / "test_alpha.py").write_text(
        "def test_a():\n    assert False\n", encoding="utf-8"
    )
    subprocess.check_output(["git", "add", "."], cwd=repo)
    subprocess.check_output(
        ["git", "-c", "core.hooksPath=", "commit", "-qm", "bad merge"], cwd=repo
    )
    bad_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()

    junit = tmp_path / "pytest.xml"
    junit.write_text(
        "<testsuites><testsuite>"
        '<testcase classname="tests.test_alpha" name="test_a">'
        '<failure message="AssertionError">E assert False</failure></testcase>'
        '<testcase classname="tests.test_beta" name="test_b">'
        '<failure message="RuntimeError">E RuntimeError: boom</failure></testcase>'
        "</testsuite></testsuites>\n",
        encoding="utf-8",
    )
    report_path = tmp_path / "out" / "report.json"
    investigate_summary = tmp_path / "out" / "investigate-summary.md"
    publish_summary = tmp_path / "out" / "publish-summary.md"
    opened_issues: list[tuple[str, str, str]] = []

    class FakeIssueReports:
        def __init__(self, _gh: Any) -> None:
            pass

        def issue(self, title: str, marker: str, body: str) -> None:
            opened_issues.append((title, marker, body))

    monkeypatch.chdir(repo)
    monkeypatch.setattr(backstop, "green_nightly", lambda *_a, **_kw: baseline_sha)
    replay_modes: list[tuple[str, bool]] = []

    def replay_mode(
        _root: Path, _ws: Path, sha: str, test: str, _node: str, _sig: str, mode: bool
    ) -> str:
        replay_modes.append((sha, mode))
        return "fail" if sha == bad_sha and test == "tests/test_alpha.py" else "pass"

    monkeypatch.setattr(backstop, "replay", replay_mode)

    def coverage_stub(
        _gh: Any,
        _root: Path,
        commit: str,
        test: str,
        case: str,
        signature: str,
        baseline: str,
        head: str,
    ) -> dict[str, Any]:
        tree = "a" * 40
        return {
            "schema": 1,
            "test": test,
            "case": case,
            "signature": signature,
            "baseline": baseline,
            "nightly_head": head,
            "commit": commit,
            "first_bad_tree": tree,
            "pr_head": head,
            "pr": 999,
            "pr_run": 12345,
            "reproduced": True,
            "selector_mode": "symbol",
            "included": False,
            "selection_receipt": {
                "schema": 2,
                "run_id": 12345,
                "pr_head": head,
                "tested_git_tree": tree,
                "run_outcome": "success",
                "gate_mode": "symbol",
                "effective_selected": [],
                "legacy_selected": [test],
            },
        }

    monkeypatch.setattr(backstop, "negative_coverage", coverage_stub)
    monkeypatch.setattr(backstop, "IssueReports", FakeIssueReports)

    # 1. Operational investigate CLI path: 1 confirmed miss / 2 observed failures = 50% > 5%.
    backstop.main(
        [
            "--repository",
            "WGSExtract/wgsextract-cli",
            "--run",
            "55555",
            "--junit",
            str(junit),
            "--report",
            str(report_path),
            "--summary",
            str(investigate_summary),
            *(["--real-stand-ins"] if real_stand_ins else []),
        ]
    )
    assert (bad_sha, real_stand_ins) in replay_modes
    assert (baseline_sha, real_stand_ins) in replay_modes
    assert all(mode == real_stand_ins for _sha, mode in replay_modes)
    inv_stdout = capsys.readouterr().out
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert len(payload["misses"]) == 1
    assert payload["escape_rate"] == {
        "confirmed_misses": 1,
        "observed_failures": 2,
        "escape_rate": 0.5,
        "threshold": 0.05,
        "trip_kill_switch": True,
        "kill_switch_var": "CI_DISABLE_SYMBOL_SELECTION=true",
        # test_beta never reproduces, so 50% is a lower bound for this nightly.
        "attribution": "partial",
        "attribution_reason": "1 of 2 failing test files not attributed",
        "scope": "single-nightly",
    }
    assert "::warning::" in inv_stdout
    assert "CI_DISABLE_SYMBOL_SELECTION=true" in inv_stdout
    inv_md = investigate_summary.read_text(encoding="utf-8")
    assert "50.00%" in inv_md
    assert "CI_DISABLE_SYMBOL_SELECTION=true" in inv_md

    # 2. Operational publish CLI path consumes report.json, surfaces warning, and includes trigger in issue body.
    backstop.main(
        [
            "--repository",
            "WGSExtract/wgsextract-cli",
            "--run",
            "55555",
            "--report",
            str(report_path),
            "--summary",
            str(publish_summary),
        ]
    )
    pub_stdout = capsys.readouterr().out
    assert "::warning::" in pub_stdout
    assert "CI_DISABLE_SYMBOL_SELECTION=true" in pub_stdout
    pub_md = publish_summary.read_text(encoding="utf-8")
    assert "TRIP KILL SWITCH" in pub_md
    assert len(opened_issues) == 1
    assert "CI_DISABLE_SYMBOL_SELECTION=true" in opened_issues[0][2]

    # 3. Below-threshold path (0 confirmed misses / 2 observed failures) stays quiet on kill switch.
    monkeypatch.setattr(backstop, "negative_coverage", lambda *_a, **_kw: {})
    quiet_report = tmp_path / "out" / "quiet-report.json"
    quiet_summary = tmp_path / "out" / "quiet-summary.md"
    backstop.main(
        [
            "--repository",
            "WGSExtract/wgsextract-cli",
            "--run",
            "55556",
            "--junit",
            str(junit),
            "--report",
            str(quiet_report),
            "--summary",
            str(quiet_summary),
        ]
    )
    quiet_stdout = capsys.readouterr().out
    quiet_payload = json.loads(quiet_report.read_text(encoding="utf-8"))
    assert quiet_payload["escape_rate"]["trip_kill_switch"] is False
    assert quiet_payload["escape_rate"]["kill_switch_var"] is None
    assert "::warning::" not in quiet_stdout
    assert "CI_DISABLE_SYMBOL_SELECTION=true" not in quiet_summary.read_text(
        encoding="utf-8"
    )


def _unattributable_nightly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, commits: int
) -> Path:
    """A failing nightly whose replay is stubbed: one failing file, no Git."""
    from scripts import ci_impact_backstop as backstop

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_alpha.py").write_text(
        "def test_a():\n    assert False\n", encoding="utf-8"
    )
    junit = tmp_path / "pytest.xml"
    junit.write_text(
        "<testsuites><testsuite>"
        '<testcase classname="tests.test_alpha" name="test_a">'
        '<failure message="AssertionError">E assert False</failure></testcase>'
        "</testsuite></testsuites>\n",
        encoding="utf-8",
    )
    history = [f"{n:040x}" for n in range(1, commits + 1)]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        backstop,
        "git",
        lambda _root, *args: "a" * 40 if args[0] == "rev-parse" else "\n".join(history),
    )
    return junit


def test_2786_escape_rate_summary_without_attribution_has_no_rate() -> None:
    from scripts.ci_impact_backstop import escape_rate_summary

    stats = escape_rate_summary(
        0, 3, attribution="unavailable", reason="no previous full nightly pass"
    )
    assert stats["escape_rate"] is None
    assert stats["trip_kill_switch"] is False
    assert stats["attribution"] == "unavailable"
    assert stats["scope"] == "single-nightly"
    assert escape_rate_summary(0, 0)["escape_rate"] is None
    with pytest.raises(ValueError, match="cannot confirm misses"):
        escape_rate_summary(1, 3, attribution="unavailable")
    with pytest.raises(ValueError, match="unknown attribution state"):
        escape_rate_summary(0, 3, attribution="standing")


@pytest.mark.parametrize(
    ("baseline", "commits", "reason"),
    [
        (None, 1, "no previous full nightly pass"),
        ("b" * 40, 101, "replay exceeds the automatic attribution budget"),
    ],
)
def test_2786_backstop_unattributed_nightly_is_not_reported_within_threshold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    baseline: str | None,
    commits: int,
    reason: str,
) -> None:
    from scripts import ci_impact_backstop as backstop

    junit = _unattributable_nightly(tmp_path, monkeypatch, commits=commits)
    monkeypatch.setattr(backstop, "green_nightly", lambda *_a, **_kw: baseline)
    replays: list[str] = []
    monkeypatch.setattr(backstop, "replay", lambda *args: replays.append(args[2]))
    report = tmp_path / "out" / "report.json"
    summary = tmp_path / "out" / "summary.md"

    stats = backstop.investigate(
        GitHub("owner/repo"), junit, 7, report, summary=summary
    )

    assert replays == []
    stdout = capsys.readouterr().out
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["escape_rate"] == stats
    assert stats["observed_failures"] == 1
    assert stats["escape_rate"] is None
    assert stats["attribution"] == "unavailable"
    assert stats["attribution_reason"] == reason
    assert "within threshold" not in stdout
    assert f"unattributed: {reason}" in stdout
    markdown = summary.read_text(encoding="utf-8")
    assert "| OK |" not in markdown
    assert "0.00%" not in markdown.replace("threshold", "")
    assert f"UNATTRIBUTED ({reason})" in markdown
    assert "this nightly only" in markdown


def test_2786_backstop_partial_attribution_is_a_lower_bound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failure the replay cannot reproduce leaves the rate a lower bound,
    and an interrupted replay never leaves a measured report behind."""
    from scripts import ci_impact_backstop as backstop

    junit = _unattributable_nightly(tmp_path, monkeypatch, commits=1)
    monkeypatch.setattr(backstop, "green_nightly", lambda *_a, **_kw: "b" * 40)
    report = tmp_path / "out" / "report.json"
    interim: list[str] = []

    def replay(*args: Any) -> str:
        interim.append(json.loads(report.read_text())["escape_rate"]["attribution"])
        return "pass"

    monkeypatch.setattr(backstop, "replay", replay)
    stats = backstop.investigate(GitHub("owner/repo"), junit, 7, report)

    assert interim == ["partial"]
    assert stats["attribution"] == "partial"
    assert stats["attribution_reason"] == "1 of 1 failing test files not attributed"
    assert stats["escape_rate"] == 0.0
    assert stats["trip_kill_switch"] is False
    stdout = capsys.readouterr().out
    assert "within threshold" not in stdout
    assert "at least 0.00%" in stdout


@pytest.mark.parametrize(
    ("escape", "action"),
    [
        (
            {
                "observed_failures": 4,
                "attribution": "unavailable",
                "attribution_reason": "no previous full nightly pass",
            },
            "UNATTRIBUTED (no previous full nightly pass)",
        ),
        ({"observed_failures": 4}, "PARTIAL (report does not record attribution"),
    ],
)
def test_2786_publish_keeps_unattributed_reports_out_of_ok(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    escape: dict[str, Any],
    action: str,
) -> None:
    from scripts import ci_impact_backstop as backstop

    monkeypatch.setattr(backstop, "IssueReports", lambda _gh: None)
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"misses": [], "escape_rate": escape}))
    summary = tmp_path / "summary.md"

    stats = backstop.publish(GitHub("owner/repo"), 7, report, summary=summary)

    assert stats is not None
    assert stats["trip_kill_switch"] is False
    markdown = summary.read_text(encoding="utf-8")
    assert "| OK |" not in markdown
    assert action in markdown


def test_2786_publish_issue_body_names_the_single_nightly_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import ci_impact_backstop as backstop

    bodies: list[str] = []

    class FakeIssueReports:
        def __init__(self, _gh: Any) -> None:
            pass

        def issue(self, _title: str, _marker: str, body: str) -> None:
            bodies.append(body)

    monkeypatch.setattr(backstop, "IssueReports", FakeIssueReports)
    miss = {
        "test": "tests/test_alpha.py",
        "commit": "c" * 40,
        "pr": 12,
        "pr_run": 34,
    }
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps(
            {
                "misses": [miss],
                "escape_rate": {
                    "observed_failures": 3,
                    "attribution": "partial",
                    "attribution_reason": "attribution did not finish",
                },
            }
        )
    )

    stats = backstop.publish(GitHub("owner/repo"), 7, report)

    assert stats is not None and stats["trip_kill_switch"] is True
    assert len(bodies) == 1
    assert "Standing" not in bodies[0]
    assert "this nightly only (not a rolling rate): 1/3 (at least 33.33%" in bodies[0]


@pytest.mark.parametrize("attribution", ["measured", "partial"])
@pytest.mark.parametrize(
    ("confirmed", "observed", "threshold", "trips"),
    [
        (1, 3, 0.3333, True),  # 0.33333... rounds to the threshold but exceeds it
        (1, 6, 0.16669, False),  # 0.16666... rounds above the threshold but is below
        (1, 20, 0.05, False),  # exactly at the threshold does not trip
    ],
)
def test_2786_escape_rate_trips_on_the_unrounded_ratio(
    attribution: str, confirmed: int, observed: int, threshold: float, trips: bool
) -> None:
    from scripts.ci_impact_backstop import escape_rate_summary

    stats = escape_rate_summary(
        confirmed, observed, threshold=threshold, attribution=attribution
    )
    assert stats["trip_kill_switch"] is trips
    assert stats["escape_rate"] == round(confirmed / observed, 4)


def test_2786_emit_undefined_rate_is_never_within_threshold(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts.ci_impact_backstop import (
        emit_escape_rate_summary,
        escape_rate_summary,
    )

    summary = tmp_path / "summary.md"
    line = emit_escape_rate_summary(escape_rate_summary(0, 0), summary=summary)

    assert "within threshold" not in line
    assert "within threshold" not in capsys.readouterr().out
    markdown = summary.read_text(encoding="utf-8")
    assert "| OK |" not in markdown
    assert "UNATTRIBUTED (no observed failing test files)" in markdown
