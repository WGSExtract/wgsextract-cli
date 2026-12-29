"""Regressions for the #1339 Linux symbol selector and selection receipts."""

from __future__ import annotations

import fnmatch as _stdlib_fnmatch
import gzip
import json
import os
import platform
import shutil
import subprocess
import sys
from functools import cache
from pathlib import Path

import pytest

from scripts.ci_impact_backstop import verified_omission
from scripts.ci_impact_observations import SCHEMA
from scripts.ci_impact_results import file_results
from scripts.ci_scan_cache import _exclusive

CI_POLICY = True

ROOT = Path(__file__).resolve().parents[1]


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), *args], text=True, encoding="utf-8"
    ).strip()


def _session_cache_dir(
    tmp_path_factory: pytest.TempPathFactory, namespace: str
) -> Path:
    basetemp = tmp_path_factory.getbasetemp()
    root = basetemp.parent if os.environ.get("PYTEST_XDIST_WORKER") else basetemp
    return root / f".wgse-{namespace}-cache"


@pytest.fixture(scope="module")
def _git_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Empty initialized git repo template reused to skip repeated git init/config."""
    root = tmp_path_factory.mktemp("ci-impact-shadow-git-template")
    _git(root, "init", "-qb", "main")
    _git(root, "config", "user.email", "test@example.test")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "commit.gpgsign", "false")
    return root / ".git"


def _init_repo(dest: Path, git_template: Path) -> None:
    shutil.copytree(git_template, dest / ".git")


def _stage_impact_scripts(root: Path) -> None:
    """Keep the real scripts' repository-relative discovery in the fixture."""
    scripts = root / "scripts"
    scripts.mkdir()
    names = (
        "ci_impact_diff",
        "ci_impact_gate",
        "ci_impact_observations",
        "ci_impact_receipt",
        "ci_impact_results",
        "ci_impact_scopes",
        "ci_impact_shadow",
        "ci_impact_static",
        "ci_impact_symbols",
        "ci_macos_routes",
        "ci_run_tests",
        "ci_scan_cache",
        "_ci_select_ast",
        "_ci_select_cli_groups",
        "_ci_select_constants",
        "_ci_select_graph",
        "_ci_select_scan",
        "_ci_select_verifiers",
        "ci_select_tests",
        "ci_test_cache",
        "ci_test_dependencies",
        "ci_test_markers",
        "ci_test_tiers",
        "maintainer_git",
    )
    for name in names:
        file = f"{name}.py"
        shutil.copyfile(ROOT / "scripts" / file, scripts / file)
    shutil.copyfile(ROOT / "pixi.toml", root / "pixi.toml")


def _run(root: Path, *args: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        [sys.executable, *args],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _impact_script(root: Path, name: str, *args: str) -> str:
    return _run(root, "-m", f"scripts.ci_impact_{name}", *args)


@pytest.fixture(scope="module")
def _enforced_omission_repo(
    tmp_path_factory: pytest.TempPathFactory,
    _git_template: Path,
) -> tuple[Path, str, str]:
    """Build the synthetic PR merge tree and JUnit receipt once per pytest session."""
    cache_dir = _session_cache_dir(tmp_path_factory, "ci-impact-shadow-omission")
    repo_dir = cache_dir / "repo"
    meta_file = repo_dir / "meta.json"
    if meta_file.is_file():
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        return repo_dir, meta["tree"], meta["head"]
    with _exclusive(cache_dir / "repo.lock"):
        if meta_file.is_file():
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            return repo_dir, meta["tree"], meta["head"]
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"repo.{os.getpid()}.staging"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            _init_repo(staging, _git_template)
            kept, omitted = "tests/test_kept.py", "tests/test_omitted.py"
            (staging / "tests").mkdir()
            for test in (kept, omitted):
                (staging / test).write_text("def test_case(): pass\n", encoding="utf-8")
            _git(staging, "add", ".")
            _git(staging, "commit", "-qm", "Base")
            _git(staging, "switch", "-qc", "pr")
            _git(staging, "commit", "--allow-empty", "-qm", "Head")
            _git(staging, "switch", "-q", "main")
            _git(staging, "merge", "--no-ff", "-qm", "Synthetic PR tree", "pr")
            _stage_impact_scripts(staging)
            (staging / "out").mkdir()
            _run(
                staging,
                "-m",
                "pytest",
                "-q",
                "--basetemp=out/pytest",
                "--junitxml=out/pytest.xml",
                kept,
                env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
            )
            tree = _git(staging, "rev-parse", "HEAD^{tree}")
            head = _git(staging, "rev-parse", "pr")
            (staging / "meta.json").write_text(
                json.dumps({"tree": tree, "head": head}), encoding="utf-8"
            )
            staging.rename(repo_dir)
        except BaseException:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise
    return repo_dir, tree, head


@pytest.mark.parametrize("decision", ["symbol", "missing", "corrupt"])
def test_1929_nightly_can_attribute_only_enforced_omissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _enforced_omission_repo: tuple[Path, str, str],
    decision: str,
) -> None:
    from scripts import ci_impact_receipt

    repo_dir, tree, head = _enforced_omission_repo
    kept, omitted = "tests/test_kept.py", "tests/test_omitted.py"
    gate_path = tmp_path / "gate.json"
    summary_path = tmp_path / "summary.md"
    receipt_path = tmp_path / "receipt.json"
    if decision != "missing":
        gate_path.write_text(
            json.dumps({"mode": "symbol", "selection": [kept]})
            if decision == "symbol"
            else '{"mode":"symbol",',
            encoding="utf-8",
        )
    receipt_args = (
        "--legacy",
        "all",
        "--gate-decision",
        str(gate_path),
        "--junit",
        str(repo_dir / "out" / "pytest.xml"),
        "--summary",
        str(summary_path),
        "--output",
        str(receipt_path),
        "--outcome",
        "success",
        "--run-id",
        "321",
        "--attempt",
        "1",
    )
    if decision == "symbol":
        _impact_script(repo_dir, "receipt", *receipt_args)
    else:
        monkeypatch.chdir(repo_dir)
        monkeypatch.setattr(sys, "argv", ["ci_impact_receipt", *receipt_args])
        ci_impact_receipt.main()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["actual_results"][kept]["passed"] == 1
    assert omitted not in receipt["actual_results"]
    assert "variants" not in receipt
    assert verified_omission(receipt, tree, head, omitted, 321) == (
        decision == "symbol"
    )
    assert not verified_omission(receipt, tree, head, kept, 321)
    assert not verified_omission(receipt, "different-tree", head, omitted, 321)


def test_foreign_observation_map_is_not_comparable(tmp_path: Path) -> None:
    from scripts.ci_impact_shadow import observation_map

    _git(tmp_path, "init")
    evidence = tmp_path / "stale.json.gz"
    with gzip.open(evidence, "wt", encoding="utf-8") as stream:
        json.dump(
            {
                "manifest": {
                    "source_sha": "a" * 40,
                    "schema": SCHEMA,
                    "platform": "Linux",
                    "machine": "x86_64",
                    "python": platform.python_version(),
                    "run_id": 1,
                    "attempt": 1,
                    "profile": "ubuntu-x64/all/skip-independent=false",
                },
                "observed_tests": ["tests/test_legacy.py"],
            },
            stream,
        )
    observations, gap = observation_map(tmp_path, evidence, "b" * 40)
    assert not observations
    assert gap and "outside" in gap


@pytest.mark.parametrize(
    ("before", "after", "test_import", "broad"),
    [
        (
            "import sys\n\ndef report():\n    return sys.platform\n",
            "import os as sys\n\ndef report():\n    return sys.platform\n",
            "",
            False,
        ),
        (
            "import sys\nLABEL = sys.platform\n",
            "import os as sys\nLABEL = sys.platform\n",
            "",
            True,
        ),
        (
            "from sys import platform as LABEL\n",
            "from os import name as LABEL\n",
            "from wgsextract_cli.info import LABEL\n",
            False,
        ),
        ("BASE = 1\nDERIVED = BASE * 2\n", "BASE = 2\nDERIVED = BASE * 2\n", "", True),
        (
            "BASE = 1\ndef report(value=BASE):\n    return value\n",
            "BASE = 2\ndef report(value=BASE):\n    return value\n",
            "",
            True,
        ),
    ],
)
def test_symbol_keeps_import_and_initialization_consumers(
    tmp_path: Path,
    _git_template: Path,
    before: str,
    after: str,
    test_import: str,
    broad: bool,
) -> None:
    from scripts.ci_impact_diff import impact_diff
    from scripts.ci_impact_shadow import compute

    _init_repo(tmp_path, _git_template)
    src = "src/wgsextract_cli/info.py"
    target = tmp_path / src
    target.parent.mkdir(parents=True)
    target.write_text(before, encoding="utf-8")
    tested = {"tests/test_report.py", "tests/test_other_api.py"}
    for test in tested:
        path = tmp_path / test
        path.parent.mkdir(exist_ok=True)
        import_line = test_import if test == "tests/test_report.py" else ""
        if import_line:
            for file, source in (
                ("facade.py", "from .info import LABEL\n"),
                ("outer.py", "from .facade import LABEL\n"),
                ("entry.py", "from .outer import LABEL\n"),
            ):
                (target.parent / file).write_text(source, encoding="utf-8")
            import_line = import_line.replace(".info import", ".entry import")
        path.write_text(
            import_line + "def test_contract():\n    pass\n", encoding="utf-8"
        )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "Existing observed report")
    target.write_text(after, encoding="utf-8")
    _git(tmp_path, "commit", "-am", "Change reader input")

    candidates, _, _ = compute(
        tmp_path,
        impact_diff(tmp_path, "HEAD^1", "HEAD"),
        tested,
        {
            "functions": {src: {"report": ["tests/test_report.py"]}},
            "modules": {src: sorted(tested)},
        },
    )
    expected = tested if broad else {"tests/test_report.py"}
    assert set(candidates["symbol"]) == expected


@pytest.mark.parametrize("edit", ["deleted function", "changed external default"])
def test_selection_keeps_observed_interface_users(
    tmp_path: Path, _git_template: Path, edit: str
) -> None:
    from scripts.ci_impact_diff import impact_diff
    from scripts.ci_impact_shadow import compute

    _init_repo(tmp_path, _git_template)
    src = "src/wgsextract_cli/info.py"
    target = tmp_path / src
    target.parent.mkdir(parents=True)
    caller = "src/wgsextract_cli/commands/lookup/variant.py"
    (tmp_path / caller).parent.mkdir(parents=True)
    default = edit == "changed external default"
    target.write_text(
        "VALUE = 1\n" if default else "def lookup():\n    return 1\n", encoding="utf-8"
    )
    (tmp_path / caller).write_text(
        "from wgsextract_cli.info import VALUE\n"
        "def lookup(value=VALUE):\n    return value\n",
        encoding="utf-8",
    )
    tests = [f"tests/test_client_{n}.py" for n in range(6)]
    (tmp_path / "tests").mkdir()
    for path in tests:
        (tmp_path / path).write_text("def test_lookup():\n    pass\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "Existing observed interface")
    target.write_text("VALUE = 2\n" if default else "", encoding="utf-8")
    _git(tmp_path, "commit", "-am", "Change interface")
    candidates, _, _ = compute(
        tmp_path,
        impact_diff(tmp_path, "HEAD^1", "HEAD"),
        set(tests),
        {
            "functions": {(caller if default else src): {"lookup": tests}},
            "modules": {src: tests, caller: tests},
            "observed_tests": tests,
        },
    )
    assert candidates["symbol"] == tests


def test_xunit_collection_failure_is_attributed_to_its_module(
    tmp_path: Path, _git_template: Path
) -> None:
    from scripts.ci_impact_diff import impact_diff
    from scripts.ci_impact_shadow import compute

    _init_repo(tmp_path, _git_template)
    (tmp_path / "pytest.ini").touch()
    (tmp_path / "tests").mkdir()
    path = "tests/test_broken.py"
    (tmp_path / path).write_text("def test_working():\n    pass\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "Working test")
    (tmp_path / path).write_text("def invalid syntax\n", encoding="utf-8")
    _git(tmp_path, "commit", "-am", "Broken test")
    output = tmp_path / "out"
    output.mkdir()
    report = output / "pytest.xml"
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--basetemp=out/pytest",
            f"--junitxml={report}",
            "tests",
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        capture_output=True,
    )
    assert run.returncode == 2
    results, unmapped = file_results(report, {path})
    assert unmapped == 0
    assert results[path]["failed"] == 1
    candidates, _, unmatched = compute(
        tmp_path, impact_diff(tmp_path, "HEAD^1", "HEAD"), {path}, {}
    )
    assert unmatched == [path]
    assert all(path in files for files in candidates.values())


def test_2292_non_cli_gui_and_site_paths_are_modeled_without_misses(
    tmp_path: Path, _git_template: Path
) -> None:
    from scripts.ci_impact_diff import impact_diff
    from scripts.ci_impact_shadow import compute

    _init_repo(tmp_path, _git_template)

    def write(relative: str, text: str) -> None:
        file = tmp_path / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")

    def commit(message: str) -> str:
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-qm", message)
        return _git(tmp_path, "rev-parse", "HEAD")

    def repo_path(*parts: str) -> str:
        return "/".join(parts)

    feature = repo_path("src", "wgsextract_cli", "feature.py")
    moved_src = repo_path("src", "wgsextract_cli", "moved.py")
    gui_app = repo_path("gui", "next", "src", "App.svelte")
    gui_contract = repo_path("gui", "app", "shared", "generated", "result-records.ts")
    gui_tasks = repo_path("gui", "tools", "tasks.py")
    gui_precheck = repo_path("gui", "tools", "precheck.py")
    gui_data = repo_path("gui", "examples", "data.json")
    gui_sub_config = repo_path("gui", "sub", "config.json")
    gui_moved = repo_path("gui", "moved.py")
    gui_script = repo_path("gui", "script.sh")
    native_c = repo_path("native", "bwa", "bwa.c")
    site_css = repo_path("site_src", "styles.css")
    site_html = repo_path("site", "index.html")
    blame_ignore = ".git-blame-ignore-revs"
    native_py = repo_path("native", "clair3", "finalize.py")
    site_py = repo_path("site_src", "helper.py")
    packaging_sh = repo_path("packaging", "unknown", "script.sh")
    seed_csv = repo_path(
        "src", "wgsextract_cli", "assets", "reference", "seed_genomes.csv"
    )

    write(feature, "def run():\n    return 1\n")
    write(moved_src, "def old_helper():\n    return 1\n")
    write(gui_app, "<p>before</p>\n")
    write(gui_contract, "export type R = 1;\n")
    write(gui_tasks, "from precheck import check\n")
    write(gui_precheck, "def check():\n    return 1\n")
    write(gui_data, '{"v": 1}\n')
    write(gui_sub_config, '{"v": 1}\n')
    write(native_c, "int main() { return 0; }\n")
    write(site_css, "body {}\n")
    write(site_html, "<h1>ok</h1>\n")
    write(blame_ignore, "# revs\n")
    write(native_py, "def run():\n    return 1\n")
    write(site_py, "def run():\n    return 1\n")
    write(packaging_sh, "echo before\n")
    write(seed_csv, "a,b\n")

    write("tests/test_feature.py", "def test_feature():\n    pass\n")
    write(
        "tests/test_moved_user.py",
        "from wgsextract_cli.moved import old_helper\ndef test_m(): pass\n",
    )
    write(
        "tests/test_desktop_guard.py",
        "REPOSITORY_GUARD = True\ndef test_guard():\n    pass\n",
    )
    write(
        "tests/test_contracts.py",
        f'GENERATED = "{gui_contract}"\ndef test_contracts():\n    pass\n',
    )
    write(
        "tests/test_contracts_consumer.py",
        "from test_contracts import GENERATED\ndef test_consumer():\n    pass\n",
    )
    write(
        "tests/gui_helper.py",
        f'DATA = "{gui_data}"\n',
    )
    write(
        "tests/test_helper_consumer.py",
        "from gui_helper import DATA\ndef test_helper():\n    pass\n",
    )
    write(
        "tests/sub/conftest.py",
        f'SUB = "{gui_sub_config}"\n',
    )
    write("tests/sub/test_scoped.py", "def test_scoped():\n    pass\n")
    write(
        "tests/test_tasks.py",
        f'TASKS = "{gui_tasks}"\ndef test_tasks():\n    pass\n',
    )
    write(
        "tests/test_tasks_consumer.py",
        "from test_tasks import TASKS\ndef test_tc():\n    pass\n",
    )
    write("tests/test_unrelated.py", "def test_unrelated():\n    pass\n")

    base = commit("Base")
    all_tests = {
        "tests/test_feature.py",
        "tests/test_moved_user.py",
        "tests/test_desktop_guard.py",
        "tests/test_contracts.py",
        "tests/test_contracts_consumer.py",
        "tests/test_helper_consumer.py",
        "tests/sub/test_scoped.py",
        "tests/test_tasks.py",
        "tests/test_tasks_consumer.py",
        "tests/test_unrelated.py",
    }
    evidence = {
        "functions": {feature: {"run": ["tests/test_feature.py"]}},
        "modules": {feature: ["tests/test_feature.py", "tests/test_unrelated.py"]},
    }

    # 1. Unreferenced non-CLI files + observed src/ edit stay modeled with no extra tests.
    write(feature, "def run():\n    return 2\n")
    write(gui_app, "<p>after</p>\n")
    write(native_c, "int main() { return 1; }\n")
    write(site_css, "body { color: black; }\n")
    write(site_html, "<h1>after</h1>\n")
    write(blame_ignore, "# revs 2\n")
    non_cli_head = commit("Edit feature plus unreferenced non-CLI files")
    cands, reasons, unmodeled = compute(
        tmp_path, impact_diff(tmp_path, base, non_cli_head), all_tests, evidence
    )
    assert unmodeled == []
    assert set(cands["symbol"]) == {
        "tests/test_feature.py",
        "tests/test_desktop_guard.py",
    }
    for non_cli in (
        gui_app,
        native_c,
        site_css,
        site_html,
        blame_ignore,
    ):
        assert "non-cli-area" in reasons[non_cli]

    # 2. gui/ contract readers propagate through direct tests, transitive test importers,
    # non-test helpers, nested conftest fixtures, and gui/ Python neighbor modules.
    _git(tmp_path, "checkout", "-q", base)
    write(gui_contract, "export type R = 2;\n")
    write(gui_data, '{"v": 2}\n')
    write(gui_sub_config, '{"v": 2}\n')
    write(gui_precheck, "def check():\n    return 2\n")
    contracts_head = commit("Edit gui files with Python contract readers")
    cands, _, unmodeled = compute(
        tmp_path, impact_diff(tmp_path, base, contracts_head), all_tests, evidence
    )
    assert unmodeled == []
    assert set(cands["symbol"]) == {
        "tests/test_desktop_guard.py",
        "tests/test_contracts.py",
        "tests/test_contracts_consumer.py",
        "tests/test_helper_consumer.py",
        "tests/sub/test_scoped.py",
        "tests/test_tasks.py",
        "tests/test_tasks_consumer.py",
    }
    assert "tests/test_unrelated.py" not in cands["symbol"]

    # 3. Unmodeled Python/packaging/asset areas remain fail-closed.
    for fail_closed_path in (
        native_py,
        site_py,
        packaging_sh,
        seed_csv,
    ):
        _git(tmp_path, "checkout", "-q", base)
        write(fail_closed_path, "changed = True\n")
        head = commit(f"Edit {fail_closed_path}")
        _, _, unmodeled = compute(
            tmp_path, impact_diff(tmp_path, base, head), all_tests, evidence
        )
        assert unmodeled == [fail_closed_path]

    # 4. Cross-boundary rename from src/ into gui/ keeps old src/ importers.
    _git(tmp_path, "checkout", "-q", base)
    _git(tmp_path, "mv", moved_src, gui_moved)
    moved_head = commit("Move src module into gui/")
    cands, _, unmodeled = compute(
        tmp_path, impact_diff(tmp_path, base, moved_head), all_tests, evidence
    )
    assert unmodeled == []
    assert "tests/test_moved_user.py" in cands["symbol"]

    # 5. Cross-boundary rename from unmodeled packaging/ into gui/ stays fail-closed.
    _git(tmp_path, "checkout", "-q", base)
    _git(tmp_path, "mv", packaging_sh, gui_script)
    renamed_head = commit("Move unmodeled packaging script into gui/")
    _, _, unmodeled = compute(
        tmp_path, impact_diff(tmp_path, base, renamed_head), all_tests, evidence
    )
    assert unmodeled == [packaging_sh]


def test_2292_real_gui_paths_match_static_selector_with_zero_misses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections import defaultdict

    import scripts.ci_impact_shadow as shadow
    import scripts.ci_select_tests as selector
    import scripts.ci_test_dependencies as deps
    from scripts.ci_impact_diff import ChangedPath, ImpactDiff
    from scripts.ci_impact_shadow import compute, lane_tests
    from scripts.ci_impact_static import StaticUsers
    from scripts.ci_select_tests import import_graph, select_tests

    head = _git(ROOT, "rev-parse", "HEAD")
    tests = lane_tests(ROOT, head)

    # Reuse the cached repository import graph instead of spawning ~1,100
    # git cat-file calls while exercising the real StaticUsers.reader_importers.
    graph = import_graph(ROOT)
    by_mod = {
        mod: file.relative_to(ROOT).as_posix() for mod, file in graph.files.items()
    }
    index = StaticUsers.__new__(StaticUsers)
    index.importers = defaultdict(set)
    for mod, dep_set in graph.import_edges.items():
        importer_path = by_mod[mod]
        for dep in dep_set:
            index.importers[dep].add(importer_path)
    monkeypatch.setattr(shadow, "StaticUsers", lambda _root, _sha: index)

    # Memoize immutable checkout stat probes across the ~1,200 single-path calls.
    real_docs_targets = deps.docs_test_targets
    monkeypatch.setattr(deps, "target_exists", cache(deps.target_exists))

    @cache
    def _cached_docs_targets(
        paths: tuple[str, ...], cli: bool, repository: Path
    ) -> list[str]:
        return real_docs_targets(list(paths), cli=cli, repository=repository)

    def _memoized_docs_targets(
        paths: list[str], *, cli: bool = False, repository: Path = deps.ROOT
    ) -> list[str]:
        return _cached_docs_targets(tuple(paths), cli, repository)

    monkeypatch.setattr(shadow, "docs_test_targets", _memoized_docs_targets)
    monkeypatch.setattr(selector, "docs_test_targets", _memoized_docs_targets)

    # Spot-check every known gui/ Python contract category on the real checkout.
    expected_contracts: dict[str, set[str]] = {
        "/".join(("gui", "app", "shared", "generated", "result-records.ts")): {
            "tests/test_server_contracts.py",
            "tests/test_regen.py",
        },
        "/".join(("gui", "pyproject.toml")): {"tests/test_version_sync.py"},
        "/".join(("gui", ".python-version")): {"tests/test_version_sync.py"},
        "/".join(("gui", "mockups", "hosting", "install.py")): {
            "tests/test_mockup_review_server.py",
            "tests/test_mockup_hosting.py",
            "tests/test_build_mockup_previews.py",
        },
        "/".join(("gui", "examples", "WGSExtract", "scripts", "viewer_region.py")): {
            "tests/test_gui_viewer_reference.py",
            "tests/test_ref_bootstrap_config.py",
            "tests/test_online_only_files.py",
            "tests/test_viewer_online_only_approvals.py",
        },
        "/".join(("gui", "examples", "WGSExtract", "pages", "extract.json")): {
            "tests/test_1052_offline_defaults.py",
        },
        "/".join(("gui", "scripts", "validate-windows-tauri-lifecycle.ps1")): {
            "tests/test_lab_gui_oracle.py",
        },
        "/".join(("gui", "tools", "tasks.py")): {"tests/test_bump_version.py"},
        "/".join(("gui", "next", "src", "guided", "Convert.svelte")): {
            "tests/test_desktop_output_defaults.py",
        },
    }
    for path, required in expected_contracts.items():
        diff = ImpactDiff(head, head, (ChangedPath("M", path, path),))
        cands, _, unmodeled = compute(ROOT, diff, tests, {})
        assert unmodeled == [], path
        assert required <= set(cands["symbol"]), path

    # Unreferenced native/*.py still fails closed.
    native_py = "/".join(("native", "clair3", "finalize.py"))
    _, _, unmodeled = compute(
        ROOT,
        ImpactDiff(head, head, (ChangedPath("M", native_py, native_py),)),
        tests,
        {},
    )
    assert unmodeled == [native_py]

    # Exhaustive zero-miss check across every tracked gui/ file in the repository.
    tracked_gui = _git(ROOT, "ls-files", "gui").splitlines()
    assert tracked_gui
    assert all(p.partition("/")[0] == "gui" for p in tracked_gui)

    # For paths under gui/, patterns without a wildcard in the top segment and
    # outside gui/ can never match; pre-filtering preserves exact semantics.
    def _can_match_gui(pattern: str) -> bool:
        top = pattern.partition("/")[0]
        return top == "gui" or any(ch in top for ch in "*?[")

    gui_inputs = {
        pat: owners
        for pat, owners in deps.test_inputs(ROOT).items()
        if _can_match_gui(pat)
    }
    gui_globs = tuple(
        (pat, owners)
        for pat, owners in selector._glob_inputs(ROOT)
        if _can_match_gui(pat)
    )

    class _FastFnmatch:
        @staticmethod
        def fnmatchcase(name: str, pat: str) -> bool:
            if "*" not in pat and "?" not in pat and "[" not in pat:
                return name == pat
            return _stdlib_fnmatch.fnmatchcase(name, pat)

    monkeypatch.setattr(shadow, "test_inputs", lambda _root: gui_inputs)
    monkeypatch.setattr(selector, "_glob_inputs", lambda _root: gui_globs)
    monkeypatch.setattr(shadow, "fnmatch", _FastFnmatch)

    misses: list[tuple[str, list[str]]] = []
    for path in tracked_gui:
        static_selected = select_tests([path], repository=ROOT)
        assert isinstance(static_selected, list), path
        diff = ImpactDiff(head, head, (ChangedPath("M", path, path),))
        cands, _, unmodeled = compute(ROOT, diff, tests, {})
        assert unmodeled == [], path
        missing = sorted(set(static_selected) - set(cands["symbol"]))
        if missing:
            misses.append((path, missing))
    assert misses == []


def test_invalid_deflate_is_observation_gap(tmp_path):
    from scripts.ci_impact_shadow import observation_map

    path = tmp_path / "broken.gz"
    path.write_bytes(bytes.fromhex("1f8b08000000000000ff07"))
    observations, gap = observation_map(tmp_path, path, "HEAD")
    assert observations == {}
    assert gap
