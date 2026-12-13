"""Regressions for the #1339 Linux symbol selector and selection receipts."""

from __future__ import annotations

import gzip
import json
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci_impact_backstop import verified_omission
from scripts.ci_impact_observations import SCHEMA
from scripts.ci_impact_results import file_results

CI_POLICY = True

ROOT = Path(__file__).resolve().parents[1]


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), *args], text=True, encoding="utf-8"
    ).strip()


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
        "ci_run_tests",
        "ci_scan_cache",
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


def _run(root: Path, *args: str) -> str:
    result = subprocess.run(
        [sys.executable, *args],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _impact_script(root: Path, name: str, *args: str) -> str:
    return _run(root, "-m", f"scripts.ci_impact_{name}", *args)


@pytest.mark.parametrize("decision", ["symbol", "missing", "corrupt"])
def test_1929_nightly_can_attribute_only_enforced_omissions(
    tmp_path: Path, decision: str
) -> None:
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "test@example.test")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    kept, omitted = "tests/test_kept.py", "tests/test_omitted.py"
    (tmp_path / "tests").mkdir()
    for test in (kept, omitted):
        (tmp_path / test).write_text("def test_case(): pass\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "Base")
    _git(tmp_path, "switch", "-c", "pr")
    _git(tmp_path, "commit", "--allow-empty", "-m", "Head")
    _git(tmp_path, "switch", "main")
    _git(tmp_path, "merge", "--no-ff", "-m", "Synthetic PR tree", "pr")
    _stage_impact_scripts(tmp_path)
    (tmp_path / "out").mkdir()
    _run(
        tmp_path,
        "-m",
        "pytest",
        "-q",
        "--basetemp=out/pytest",
        "--junitxml=out/pytest.xml",
        kept,
    )
    if decision != "missing":
        (tmp_path / "out/gate.json").write_text(
            json.dumps({"mode": "symbol", "selection": [kept]})
            if decision == "symbol"
            else '{"mode":"symbol",',
            encoding="utf-8",
        )
    _impact_script(
        tmp_path,
        "receipt",
        "--legacy",
        "all",
        "--gate-decision",
        "out/gate.json",
        "--junit",
        "out/pytest.xml",
        "--summary",
        "out/summary.md",
        "--output",
        "out/receipt.json",
        "--outcome",
        "success",
        "--run-id",
        "321",
        "--attempt",
        "1",
    )
    receipt = json.loads((tmp_path / "out/receipt.json").read_text(encoding="utf-8"))
    assert receipt["actual_results"][kept]["passed"] == 1
    assert omitted not in receipt["actual_results"]
    assert "variants" not in receipt
    tree = _git(tmp_path, "rev-parse", "HEAD^{tree}")
    head = _git(tmp_path, "rev-parse", "pr")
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
    before: str,
    after: str,
    test_import: str,
    broad: bool,
) -> None:
    from scripts.ci_impact_diff import impact_diff
    from scripts.ci_impact_shadow import compute

    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "test@example.test")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "commit.gpgsign", "false")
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
def test_selection_keeps_observed_interface_users(tmp_path: Path, edit: str) -> None:
    from scripts.ci_impact_diff import impact_diff
    from scripts.ci_impact_shadow import compute

    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "test@example.test")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    src = "src/wgsextract_cli/info.py"
    target = tmp_path / src
    target.parent.mkdir(parents=True)
    caller = "src/wgsextract_cli/commands/lookup.py"
    (tmp_path / caller).parent.mkdir()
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


def test_xunit_collection_failure_is_attributed_to_its_module(tmp_path: Path) -> None:
    from scripts.ci_impact_diff import impact_diff
    from scripts.ci_impact_shadow import compute

    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "test@example.test")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "commit.gpgsign", "false")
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
