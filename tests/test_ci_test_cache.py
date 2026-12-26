"""#915 (test result cache): skip only test files whose exact inputs passed."""

from __future__ import annotations

import ast
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Mapping
from datetime import datetime, timezone
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from scripts import ci_run_tests
from scripts.ci_impact_results import file_results
from scripts.ci_merge_group_passes import fetch
from scripts.ci_run_tests import apply_cache, record_passes
from scripts.ci_select_tests import select_tests
from scripts.ci_test_cache import Fingerprint, Manifest, fingerprint
from scripts.ci_test_dependencies import ROOT

FILES = {
    "pixi.lock": "version: 1",
    "src/wgsextract_cli/__init__.py": "",
    "src/wgsextract_cli/core/__init__.py": "",
    "src/wgsextract_cli/core/alpha.py": "VALUE = 1",
    "src/wgsextract_cli/core/beta.py": "VALUE = 2",
    "reference/input.csv": "value",
    "native/README.txt": "notes",
    "gui/assets/logo.txt": "logo",
    "tests/test_logo.py": 'from pathlib import Path\nPath("gui/assets/logo.txt")',
    "tests/test_alpha.py": "from wgsextract_cli.core import alpha",
    "tests/test_beta.py": "from wgsextract_cli.core import beta",
    "tests/test_reader.py": 'from pathlib import Path\nPath("reference/input.csv")',
}


def checkout(root: Path, files: Mapping[str, str | None]) -> Path:
    """Write (or, for None, delete) files and stage them as a git checkout."""
    root.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        path = root / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if not (root / ".git").exists():
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    return root


NOW = datetime(2026, 11, 14, tzinfo=timezone.utc)


def dependency_hashes(job: str, *, repository: Path) -> dict[str, str]:
    return fingerprint(job, repository=repository).hashes


def changed_hashes(before: dict[str, str], after: dict[str, str]) -> set[str]:
    return {test for test in after if before.get(test) != after[test]}


def reusable(before: Fingerprint, after: Fingerprint) -> set[str]:
    """Tests whose pass at ``before`` the cache would reuse at ``after``."""
    manifest = Manifest()
    manifest.record(set(before.hashes.values()), before.names, NOW)
    return {
        test
        for test, digest in after.hashes.items()
        if manifest.passed_with(digest, after.names)
    }


@cache
def _runner_script_paths() -> tuple[str, ...]:
    """Transitive ``scripts/*.py`` modules imported by ``scripts/ci_run_tests.py``."""
    scripts_dir = ROOT / "scripts"
    pending = ["scripts/ci_run_tests.py"]
    seen: set[str] = set()
    if (scripts_dir / "__init__.py").is_file():
        seen.add("scripts/__init__.py")
    while pending:
        rel = pending.pop()
        if rel in seen:
            continue
        source = ROOT / rel
        if not source.is_file():
            continue
        seen.add(rel)
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=rel)
        candidates: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                candidates.extend(
                    alias.name
                    for alias in node.names
                    if alias.name.startswith("scripts.")
                )
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "scripts":
                    candidates.extend(f"scripts.{alias.name}" for alias in node.names)
                elif node.module.startswith("scripts."):
                    candidates.append(node.module)
        for mod in candidates:
            mod_rel = mod.replace(".", "/") + ".py"
            if mod_rel not in seen and (ROOT / mod_rel).is_file():
                pending.append(mod_rel)
    return tuple(sorted(seen))


def _clone_checkout(
    template: Path, dest: Path, edits: Mapping[str, str | None] | None = None
) -> Path:
    shutil.copytree(template, dest)
    return checkout(dest, edits) if edits else dest


@pytest.fixture(scope="module")
def _files_repo_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return checkout(tmp_path_factory.mktemp("files-repo") / "checkout", FILES)


@pytest.fixture(scope="module")
def _base_files_fingerprint(_files_repo_template: Path) -> Fingerprint:
    return fingerprint("job", repository=_files_repo_template)


def test_915_hash_follows_each_test_files_imports_and_inputs(
    _files_repo_template: Path,
    _base_files_fingerprint: Fingerprint,
    tmp_path: Path,
) -> None:
    before = _base_files_fingerprint.hashes
    cases = {
        "src/wgsextract_cli/core/alpha.py": {"tests/test_alpha.py"},
        "reference/input.csv": {"tests/test_reader.py"},
        "pixi.lock": set(before),
    }
    for path, expected in cases.items():
        root = _clone_checkout(
            _files_repo_template,
            tmp_path / path.replace("/", "_"),
            {path: "changed"},
        )
        after = dependency_hashes("job", repository=root)
        assert changed_hashes(before, after) == expected, path
    other_job = dependency_hashes("other-job", repository=_files_repo_template)
    assert changed_hashes(before, other_job) == set(before)


def test_915_unchanged_hash_never_hides_a_test_the_selector_would_run(
    _files_repo_template: Path,
    _base_files_fingerprint: Fingerprint,
    tmp_path: Path,
) -> None:
    """Never less safe than #914's selection, for edits and deletions alike."""
    edits: list[dict[str, str | None]] = [
        {"src/wgsextract_cli/core/beta.py": "VALUE = 3"},
        {"src/wgsextract_cli/core/beta.py": None},
        {"src/wgsextract_cli/core/gamma.py": "VALUE = 4"},
        {"reference/input.csv": None},
        {"tests/test_alpha.py": None},
        {"native/README.txt": "more notes"},
        {"native/README.txt": None},
        {"gui/assets/logo.txt": None},
        {"unknown/config": "x"},
    ]
    before = _base_files_fingerprint
    for index, edit in enumerate(edits):
        root = _clone_checkout(_files_repo_template, tmp_path / str(index), edit)
        after = fingerprint("job", repository=root)
        selection = select_tests(list(edit), repository=root)
        selected = set(after.hashes) if selection == "all" else set(selection)
        assert not reusable(before, after) & selected, edit


def test_915_adding_a_test_file_keeps_unrelated_passes(
    _files_repo_template: Path,
    _base_files_fingerprint: Fingerprint,
    tmp_path: Path,
) -> None:
    before = _base_files_fingerprint
    root = _clone_checkout(
        _files_repo_template, tmp_path / "after", {"tests/test_new.py": "import json"}
    )
    after = fingerprint("job", repository=root)
    assert reusable(before, after) == set(before.hashes)


def test_1509_updated_hs38_pin_cannot_reuse_old_reference_passes(
    _files_repo_template: Path,
    tmp_path: Path,
) -> None:
    before_repo = _clone_checkout(
        _files_repo_template,
        tmp_path / "before",
        {
            "scripts/ci_hs38.sh": "sha256=old",
            "tests/test_install_hs38.py": (
                'from pathlib import Path\nPath("scripts/ci_hs38.sh")'
            ),
        },
    )
    before = fingerprint("ubuntu", repository=before_repo)
    after_repo = _clone_checkout(
        before_repo,
        tmp_path / "after",
        {"scripts/ci_hs38.sh": "sha256=new"},
    )
    after = fingerprint("ubuntu", repository=after_repo)
    assert not reusable(before, after)


def test_915_passed_hashes_skip_pytest_and_are_listed_in_the_summary(
    suite_repo: Path,
    _suite_repo_fingerprint: Fingerprint,
    tmp_path: Path,
) -> None:
    test = "tests/test_helper_cached.py"
    manifest = tmp_path / "main" / "passed.json"
    current = _suite_repo_fingerprint
    passed = Manifest()
    passed.record({current.hashes[test]}, current.names, NOW)
    passed.save(manifest)
    summary = tmp_path / "summary.md"
    result = subprocess.run(
        [
            sys.executable,
            str(suite_repo / "scripts/ci_run_tests.py"),
            "--selection",
            json.dumps([test]),
            "--cache-job",
            JOB,
            "--cache-read",
            f"main={manifest}",
            "--summary",
            str(summary),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=suite_repo,
    )
    assert result.returncode == 0, result.stderr
    assert "already passed" in result.stdout
    assert f"| `{test}` | main |" in summary.read_text(encoding="utf-8")


def test_915_missing_corrupt_or_stale_cache_runs_every_selected_test(
    suite_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(suite_repo)
    # Both runs below hash the same checkout: fingerprint it once.
    monkeypatch.setattr(
        ci_run_tests,
        "fingerprint",
        cache(lambda job: fingerprint(job, repository=suite_repo)),
    )
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    stale = tmp_path / "stale.json"
    old = Manifest()
    old.record({"0" * 32}, frozenset(), NOW)
    old.save(stale)
    sources = {"missing": tmp_path / "missing.json", "corrupt": corrupt, "stale": stale}
    selected = ["tests/test_helper_cached.py"]
    assert apply_cache(selected, "job", sources, None)[0] == selected
    # Without a usable cache an 'all' selection stays the unfiltered suite.
    assert apply_cache(None, "job", sources, None)[0] is None


def test_915_only_new_passing_hashes_mark_the_cache_for_saving(
    tmp_path: Path,
) -> None:
    manifest = tmp_path / "pr" / "passed.json"
    marker = tmp_path / "pr.updated"
    current = Fingerprint({"tests/test_a.py": "a" * 32}, frozenset({"pixi.lock"}))
    record_passes(manifest, ["tests/test_a.py"], current)
    assert marker.exists()
    marker.unlink()
    record_passes(manifest, ["tests/test_a.py"], current)
    assert not marker.exists()
    assert Manifest.load(manifest).passed_with("a" * 32, current.names)


def test_915_old_passes_expire_from_the_manifest() -> None:
    manifest = Manifest()
    manifest.record({"old"}, frozenset(), datetime(2026, 10, 1, tzinfo=timezone.utc))
    manifest.record(
        {"recent"}, frozenset(), datetime(2026, 11, 10, tzinfo=timezone.utc)
    )
    manifest.record({"new"}, frozenset(), NOW)
    assert set(manifest.passed) == {"recent", "new"}


REPO = "WGSExtract/wgsextract-cli"
SHA = "c" * 40
QUEUE_FILES = {
    "tests/test_helper_cached.py": "def test_cached(): pass\n",
    "tests/test_helper_executed.py": "def test_executed(): pass\n",
    "tests/test_skipped.py": (
        "import pytest\n\ndef test_partial(): pass\n"
        "\ndef test_skipped(): pytest.skip('fixture')\n"
    ),
    "tests/test_empty.py": "# No tests collected in this file.\n",
    "pixi.toml": '[feature.dev.tasks]\ntest-ci = "pytest"\n',
    "pyproject.toml": '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
}
JOB = "os=test tier=all"


@pytest.fixture(scope="module")
def _suite_repo_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = checkout(tmp_path_factory.mktemp("suite-repo") / "checkout", QUEUE_FILES)
    for rel in _runner_script_paths():
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, dst)
    return repo


@pytest.fixture(scope="module")
def _suite_repo_fingerprint(_suite_repo_template: Path) -> Fingerprint:
    return fingerprint(JOB, repository=_suite_repo_template)


@pytest.fixture
def suite_repo(_suite_repo_template: Path, tmp_path: Path) -> Path:
    repo = tmp_path / "checkout"
    shutil.copytree(_suite_repo_template, repo)
    return repo


def run_suite(
    repo: Path, tmp_path: Path, *args: str, status: int = 0
) -> dict[str, Any]:
    """Run the real test runner and pytest without installing a second Pixi env."""
    binary = tmp_path / "bin"
    binary.mkdir(parents=True, exist_ok=True)
    pixi = binary / "pixi"
    pixi.write_text(
        "#!/bin/sh\nshift 3\n"
        f"exec {shlex.quote(sys.executable)} -m pytest "
        f"--basetemp {shlex.quote(str(tmp_path / 'pytest'))} "
        f'--junitxml {shlex.quote(str(tmp_path / "pytest.xml"))} "$@"\n',
        encoding="utf-8",
    )
    pixi.chmod(0o755)
    scope = tmp_path / "scope.json"
    result = subprocess.run(
        [
            sys.executable,
            str(repo / "scripts/ci_run_tests.py"),
            "--cache-job",
            JOB,
            "--scope",
            str(scope),
            *args,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=repo,
        env=os.environ
        | {
            "PATH": f"{binary}{os.pathsep}{os.environ['PATH']}",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        },
    )
    assert result.returncode == status, result.stderr
    report: dict[str, Any] = json.loads(scope.read_text(encoding="utf-8"))
    return report


@pytest.mark.skipif(os.name == "nt", reason="POSIX stand-in for pixi")
def test_1373_queue_and_main_together_run_every_test_file(
    suite_repo: Path, _suite_repo_fingerprint: Fingerprint, tmp_path: Path
) -> None:
    """Main reruns files the queue skipped, ignored, or did not collect."""
    cached, executed = "tests/test_helper_cached.py", "tests/test_helper_executed.py"
    current = _suite_repo_fingerprint
    main_manifest = Manifest()
    main_manifest.record({current.hashes[cached]}, current.names, NOW)
    main_manifest.save(tmp_path / "main" / "passed.json")
    queue = tmp_path / "queue" / "passed.json"

    queue_scope = run_suite(
        suite_repo,
        tmp_path / "group",
        "--cache-read",
        f"main={tmp_path / 'main' / 'passed.json'}",
        "--record-executed",
        str(queue),
        str(tmp_path / "group" / "pytest.xml"),
    )
    assert queue_scope["skipped"] == {cached: "main"}

    recorded = tmp_path / "main-after" / "passed.json"
    main_scope = run_suite(
        suite_repo,
        tmp_path / "push",
        "--cache-read",
        f"merge-group-7={queue}",
        "--cache-record",
        str(recorded),
    )
    assert main_scope["skipped"] == {executed: "merge-group-7"}
    assert set(main_scope["ran"]) == set(current.hashes) - {executed}
    cases = ET.parse(tmp_path / "push" / "pytest.xml").iter("testcase")
    assert "test_cached" in {case.get("name") for case in cases}
    # Main's manifest still learns the queue's passes for later groups and PRs.
    assert Manifest.load(recorded).passed_with(current.hashes[executed], current.names)


@pytest.mark.skipif(os.name == "nt", reason="POSIX stand-in for pixi")
def test_1373_main_without_a_queue_manifest_runs_the_full_suite(
    suite_repo: Path,
    _suite_repo_fingerprint: Fingerprint,
    tmp_path: Path,
) -> None:
    scope = run_suite(
        suite_repo,
        tmp_path,
        *("--cache-read", f"merge-group-7={tmp_path / 'missing.json'}"),
        *("--cache-record", str(tmp_path / "main" / "passed.json")),
    )
    assert scope["skipped"] == {}
    assert set(scope["ran"]) == set(_suite_repo_fingerprint.hashes)


def queue_api(**changes: Any) -> dict[str, Any]:
    """Fake GitHub responses for one passing merge group at SHA."""
    current = Fingerprint({"tests/test_a.py": "a" * 32}, frozenset({"pixi.lock"}))
    manifest = Manifest()
    manifest.record(set(current.hashes.values()), current.names, NOW)
    data = {
        "schema": 2,
        "names": manifest.names,
        "passed": {key: list(value) for key, value in manifest.passed.items()},
    }
    responses: dict[str, Any] = {
        "run": {
            "id": 7,
            "head_sha": SHA,
            "event": "merge_group",
            "head_branch": "gh-readonly-queue/main/pr-1-abc",
            "head_repository": {"full_name": REPO},
            "html_url": "https://github.com/x/runs/7",
        },
        "jobs": [{"name": "required", "conclusion": "success"}],
        "artifacts": [
            {
                "id": 9,
                "name": "test-pass-queue-ubuntu-all",
                "expired": False,
                "workflow_run": {"head_sha": SHA},
            }
        ],
        "manifest": json.dumps(data),
    }
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(responses[key], dict):
            responses[key] = responses[key] | value
        else:
            responses[key] = value
    if "zip" not in responses:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as files:
            files.writestr("passed.json", responses["manifest"])
        responses["zip"] = archive.getvalue()
    return responses


def fake_github(responses: dict[str, Any]) -> Any:
    def api(path: str) -> bytes:
        if "error" in responses:
            raise subprocess.CalledProcessError(1, ["gh", "api", path])
        if "/workflows/pr_ci.yml/runs?" in path:
            return json.dumps({"workflow_runs": [responses["run"]]}).encode()
        if path.endswith("/zip"):
            return bytes(responses["zip"])
        if "/jobs?" in path:
            jobs = responses["jobs"]
            return json.dumps({"total_count": len(jobs), "jobs": jobs}).encode()
        if "/artifacts?" in path:
            return json.dumps({"artifacts": responses["artifacts"]}).encode()
        raise AssertionError(path)

    return api


def test_1373_passing_merge_group_at_the_exact_sha_shares_its_manifest(
    tmp_path: Path,
) -> None:
    output = tmp_path / "merge-group" / "passed.json"
    run = fetch(
        REPO,
        SHA,
        "test-pass-queue-ubuntu-all",
        output,
        api=fake_github(queue_api()),
    )
    assert run == "https://github.com/x/runs/7"
    assert Manifest.load(output).passed_with("a" * 32, frozenset({"pixi.lock"}))


def test_1373_older_passing_group_at_the_sha_still_shares_its_manifest(
    tmp_path: Path,
) -> None:
    responses = queue_api()
    newer = responses["run"] | {"id": 8, "html_url": "https://github.com/x/runs/8"}
    api = fake_github(responses)

    def two_runs(path: str) -> bytes:
        if "/workflows/pr_ci.yml/runs?" in path:
            return json.dumps({"workflow_runs": [responses["run"], newer]}).encode()
        if "/runs/8/artifacts?" in path:
            return json.dumps({"artifacts": []}).encode()
        return bytes(api(path))

    output = tmp_path / "passed.json"
    run = fetch(REPO, SHA, "test-pass-queue-ubuntu-all", output, api=two_runs)
    assert run == "https://github.com/x/runs/7"
    assert output.exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"error": True},
        {"run": {"head_sha": "d" * 40}},
        {"run": {"event": "push"}},
        {"run": {"head_branch": "main"}},
        {"run": {"head_repository": {"full_name": "someone/fork"}}},
        {"jobs": [{"name": "required", "conclusion": "failure"}]},
        {"jobs": [{"name": "required (draft)", "conclusion": "success"}]},
        {"artifacts": []},
        {
            "artifacts": [
                {"id": 9, "name": "test-pass-queue-ubuntu-all", "expired": True}
            ]
        },
        {"zip": b"not a zip"},
        {"manifest": "{not json"},
        {"zip": b"PK\x05\x06" + b"\x00" * 18},
    ],
    ids=lambda change: next(iter(change)),
)
def test_1373_missing_or_failed_merge_group_match_runs_the_full_suite(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    output = tmp_path / "merge-group" / "passed.json"
    run = fetch(
        REPO,
        SHA,
        "test-pass-queue-ubuntu-all",
        output,
        api=fake_github(queue_api(**changes)),
    )
    assert run is None
    assert not output.exists()


def test_2649_record_passes_requires_junit_verified_non_skipped_passes(
    tmp_path: Path,
) -> None:
    manifest = tmp_path / "pr" / "passed.json"
    marker = tmp_path / "pr.updated"
    current = Fingerprint(
        {
            "tests/test_pass.py": "1" * 32,
            "tests/test_partial_skip.py": "2" * 32,
            "tests/test_all_skipped.py": "3" * 32,
            "tests/test_empty.py": "4" * 32,
            "tests/test_cached.py": "5" * 32,
        },
        frozenset({"pixi.lock"}),
    )
    junit = tmp_path / "pytest.xml"
    junit.write_text(
        """<testsuite>
        <testcase classname="tests.test_pass" name="test_ok" time="0.01" />
        <testcase classname="tests.test_partial_skip" name="test_ok" time="0.01" />
        <testcase classname="tests.test_partial_skip" name="test_skip" time="0.00">
            <skipped message="missing tool" />
        </testcase>
        <testcase classname="tests.test_all_skipped" name="test_only_skip" time="0.00">
            <skipped message="missing docker" />
        </testcase>
        </testsuite>""",
        encoding="utf-8",
    )

    record_passes(
        manifest,
        [
            "tests/test_pass.py",
            "tests/test_partial_skip.py",
            "tests/test_all_skipped.py",
            "tests/test_empty.py",
        ],
        current,
        junit=junit,
        cached=["tests/test_cached.py"],
    )

    loaded = Manifest.load(manifest)
    assert marker.exists()
    assert loaded.passed_with(current.hashes["tests/test_pass.py"], current.names)
    assert loaded.passed_with(current.hashes["tests/test_cached.py"], current.names)
    assert not loaded.passed_with(
        current.hashes["tests/test_partial_skip.py"], current.names
    )
    assert not loaded.passed_with(
        current.hashes["tests/test_all_skipped.py"], current.names
    )
    assert not loaded.passed_with(current.hashes["tests/test_empty.py"], current.names)

    # Missing JUnit XML fails closed for executed files without touching .updated.
    missing_manifest = tmp_path / "missing" / "passed.json"
    record_passes(
        missing_manifest,
        ["tests/test_pass.py"],
        current,
        junit=tmp_path / "does-not-exist.xml",
    )
    assert not missing_manifest.exists()
    assert not (tmp_path / "missing.updated").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX stand-in for pixi")
def test_2649_cache_record_cli_excludes_skipped_and_zero_test_files(
    suite_repo: Path,
    _suite_repo_fingerprint: Fingerprint,
    tmp_path: Path,
) -> None:
    current = _suite_repo_fingerprint
    recorded = tmp_path / "pr" / "passed.json"
    run_suite(
        suite_repo,
        tmp_path / "full",
        "--cache-record",
        str(recorded),
        "--cache-junit",
        str(tmp_path / "full" / "pytest.xml"),
    )
    loaded = Manifest.load(recorded)
    assert loaded.passed_with(
        current.hashes["tests/test_helper_cached.py"], current.names
    )
    assert loaded.passed_with(
        current.hashes["tests/test_helper_executed.py"], current.names
    )
    assert not loaded.passed_with(
        current.hashes["tests/test_skipped.py"], current.names
    )
    assert not loaded.passed_with(current.hashes["tests/test_empty.py"], current.names)

    # Pytest exit code 5 (no tests collected) must never stamp the file as passed.
    empty_manifest = tmp_path / "empty-run" / "passed.json"
    run_suite(
        suite_repo,
        tmp_path / "zero",
        "--selection",
        json.dumps(["tests/test_empty.py"]),
        "--cache-record",
        str(empty_manifest),
        "--cache-junit",
        str(tmp_path / "zero" / "pytest.xml"),
    )
    assert not empty_manifest.exists()
    assert not (tmp_path / "empty-run.updated").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX stand-in for pixi")
def test_2292_failed_run_keeps_only_the_files_it_verified(
    suite_repo: Path, tmp_path: Path
) -> None:
    """After a fix, only the failed and unverified files run again."""
    broken = suite_repo / "tests/test_broken.py"
    broken.write_text(
        "def test_ok(): pass\ndef test_broken(): assert False\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "tests/test_broken.py"], cwd=suite_repo, check=True)
    recorded = tmp_path / "pr" / "passed.json"
    record = ("--cache-record", str(recorded))
    report = ("--cache-junit", str(tmp_path / "failed" / "pytest.xml"))
    keep = "--cache-record-failed-run"

    # Without the opt-in, or if pytest may have stopped early, nothing is kept.
    failed = tmp_path / "failed"
    run_suite(suite_repo, failed, *record, *report, status=1)
    assert not recorded.exists()
    run_suite(suite_repo, failed, *record, *report, keep, "--", "-x", status=1)
    assert not recorded.exists()
    # Nor if a file that shows no failure may be the one at fault.
    for unattributed in (
        "def test_broken():\n"
        "    raise SystemError(\"worker 'gw0' crashed while running 'x'\")\n",
        "import pytest\n"
        "@pytest.fixture(scope='session')\n"
        "def shared():\n    yield\n    raise SystemError('leak')\n"
        "def test_broken(shared): pass\n",
    ):
        broken.write_text(unattributed, encoding="utf-8")
        run_suite(suite_repo, failed, *record, *report, keep, status=1)
        assert not recorded.exists()
    broken.write_text(
        "def test_ok(): pass\ndef test_broken(): assert False\n", encoding="utf-8"
    )
    # A collection error interrupts the session before any file is verified.
    bad = suite_repo / "tests/test_uncollectable.py"
    bad.write_text("raise RuntimeError\n", encoding="utf-8")
    subprocess.run(["git", "add", str(bad)], cwd=suite_repo, check=True)
    run_suite(suite_repo, failed, *record, *report, keep, status=2)
    assert not recorded.exists()
    subprocess.run(["git", "rm", "-qf", str(bad)], cwd=suite_repo, check=True)

    run_suite(suite_repo, failed, *record, *report, keep, status=1)
    broken.write_text("def test_ok(): pass\n", encoding="utf-8")
    scope = run_suite(suite_repo, tmp_path / "fixed", "--cache-read", f"pr={recorded}")
    verified = {"tests/test_helper_cached.py", "tests/test_helper_executed.py"}
    assert verified <= set(scope["skipped"])
    assert {
        "tests/test_broken.py",
        "tests/test_skipped.py",
        "tests/test_empty.py",
    } <= set(scope["ran"])


def test_2649_module_collection_skip_does_not_reject_passing_files(
    tmp_path: Path,
) -> None:
    candidates = ["tests/test_pass.py", "tests/test_mod.py"]
    current = Fingerprint(
        {
            "tests/test_pass.py": "1" * 32,
            "tests/test_mod.py": "2" * 32,
        },
        frozenset({"pixi.lock"}),
    )
    junit = tmp_path / "collection-skip.xml"
    junit.write_text(
        """<testsuite>
        <testcase classname="" name="tests.test_mod" time="0.000">
            <skipped message="collection skipped">could not import optional dep</skipped>
        </testcase>
        <testcase classname="tests.test_pass" name="test_ok" time="0.010" />
        </testsuite>""",
        encoding="utf-8",
    )

    results, unmapped = file_results(junit, set(candidates))
    assert unmapped == 0
    assert results["tests/test_pass.py"]["passed"] == 1
    assert results["tests/test_mod.py"]["skipped"] == 1
    assert ci_run_tests.verified_passed_tests(junit, candidates) == [
        "tests/test_pass.py"
    ]

    manifest = tmp_path / "pr" / "passed.json"
    record_passes(manifest, candidates, current, junit=junit)
    loaded = Manifest.load(manifest)
    assert loaded.passed_with(current.hashes["tests/test_pass.py"], current.names)
    assert not loaded.passed_with(current.hashes["tests/test_mod.py"], current.names)

    # Genuinely unidentified records still fail closed for the shard.
    for label, xml in (
        (
            "unknown-module",
            """<testsuite>
            <testcase classname="" name="tests.test_unknown" time="0.000">
                <skipped message="collection skipped">unknown</skipped>
            </testcase>
            <testcase classname="tests.test_pass" name="test_ok" time="0.010" />
            </testsuite>""",
        ),
        (
            "empty-classname-non-collection",
            """<testsuite>
            <testcase classname="" name="tests.test_mod" time="0.000" />
            <testcase classname="tests.test_pass" name="test_ok" time="0.010" />
            </testsuite>""",
        ),
    ):
        bad_junit = tmp_path / f"{label}.xml"
        bad_junit.write_text(xml, encoding="utf-8")
        with pytest.raises(ValueError, match="could not be mapped"):
            ci_run_tests.verified_passed_tests(bad_junit, candidates)
        bad_manifest = tmp_path / label / "passed.json"
        record_passes(bad_manifest, candidates, current, junit=bad_junit)
        assert not bad_manifest.exists()
        assert not (tmp_path / f"{label}.updated").exists()


@pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None, reason="Ubuntu workflow shell"
)
def test_2841_stand_in_modes_cannot_reuse_each_others_pass_hashes(
    _files_repo_template: Path,
) -> None:
    import yaml

    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/os_tests.yml").read_text(encoding="utf-8")
    )
    step = next(
        step
        for step in workflow["jobs"]["test"]["steps"]
        if step.get("id") == "regular-pytest"
    )
    # Execute the workflow's argument and cache-identity setup, not a copied policy.
    setup = step["run"].split("main_cache=(", 1)[0]
    modes = []
    for event in ("pull_request", "schedule"):
        result = subprocess.run(
            ["bash", "-c", setup + '\nprintf "%s\\n" "${cache[1]}" "${args[*]}"'],
            env={
                **os.environ,
                "OS": "ubuntu",
                "EVENT": event,
                "TRUSTED_FULL_MAIN": "false",
                "GITHUB_OUTPUT": os.devnull,
            },
            capture_output=True,
            text=True,
            check=True,
        )
        job, arguments = result.stdout.splitlines()
        assert ("--real-stand-ins" in arguments) == (event == "schedule")
        modes.append(fingerprint(job, repository=_files_repo_template))
    normal, real = modes
    assert normal.hashes.keys() == real.hashes.keys()
    assert normal.hashes
    for source, other in ((normal, real), (real, normal)):
        manifest = Manifest()
        manifest.record(set(source.hashes.values()), source.names, NOW)
        assert all(
            manifest.passed_with(value, source.names)
            for value in source.hashes.values()
        )
        assert not any(
            manifest.passed_with(value, other.names) for value in other.hashes.values()
        )
