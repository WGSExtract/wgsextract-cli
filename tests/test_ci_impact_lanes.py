"""#2292: scope drift and incomplete nightly observations on Ubuntu."""

import gzip
import hashlib
import json
import platform
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import coverage
import pytest

from scripts.ci_impact_gate import plan
from scripts.ci_impact_observations import SCHEMA
from scripts.ci_impact_observations import main as export_observations
from scripts.ci_impact_replay import replay_lanes

Write = Callable[[str, str], None]


@pytest.fixture
def repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Callable[..., str], Write]:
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

    git("init", "-qb", "main")
    git("config", "user.email", "test@example.test")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    write("pixi.lock", "lock")
    monkeypatch.chdir(tmp_path)
    return git, write


def write_map(
    path: Path,
    source_sha: str,
    observations: dict[str, Any],
) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as stream:
        json.dump(
            {
                "manifest": {
                    "excluded_tests": [],
                    "excluded_sources": [],
                    "source_sha": source_sha,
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
                "symbol_reads": {},
                "seconds": {},
                **observations,
            },
            stream,
        )


def test_2292_unmatched_input_keeps_its_static_selection(
    tmp_path: Path, repo: tuple[Callable[..., str], Write]
) -> None:
    git, write = repo
    writer = "src/wgsextract_cli/core/writer.py"
    writer_test = "tests/test_writer.py"
    other_test = "tests/test_other.py"
    write(writer, "def write(): return 'before'\n")
    write(writer_test, "from wgsextract_cli.core.writer import write\n")
    write(other_test, "def test_other(): pass\n")
    git("add", ".")
    git("commit", "-qm", "Map")
    base = git("rev-parse", "HEAD")
    map_path = tmp_path / "map.json.gz"
    write_map(
        map_path,
        base,
        {
            "observed_tests": [writer_test],
            "modules": {writer: [writer_test]},
            "functions": {writer: {"write": [writer_test]}},
        },
    )
    write(writer, "def write(): return 'after'\n")
    # The map cannot model app files, but the static selector proves no CLI
    # test reads this one (joined to keep it out of the input scan).
    app = "/".join(("gui", "next", "src", "App.svelte"))
    write(app, "<main></main>\n")
    git("add", app)
    git("commit", "-qam", "Change the writer and the app")
    assert plan(
        tmp_path,
        event="pull_request",
        base=base,
        observations=map_path,
        legacy=json.dumps([writer_test, other_test]),
        disabled=False,
    ) == {"mode": "symbol", "selection": [writer_test]}


@pytest.mark.parametrize("indirect", [False, True], ids=["direct", "via-middle"])
def test_2292_drift_adds_callers_of_drifted_functions_not_module_users(
    tmp_path: Path, repo: tuple[Callable[..., str], Write], indirect: bool
) -> None:
    git, write = repo
    shared = "src/wgsextract_cli/core/shared.py"
    report = "src/wgsextract_cli/core/report.py"
    write(shared, "def helper():\n    return 'old'\n")
    dependency = "from wgsextract_cli.core.shared import helper\n"
    if indirect:
        write(
            "src/wgsextract_cli/core/middle.py",
            dependency + "def relay():\n    return helper()\n",
        )
        dependency = "from wgsextract_cli.core.middle import relay as helper\n"
    write(
        report,
        dependency + "def render():\n    return 'plain'\n"
        "def title():\n    return 'title'\n",
    )
    write("tests/test_shared.py", "from wgsextract_cli.core.shared import helper\n")
    write("tests/test_render.py", "from wgsextract_cli.core.report import render\n")
    write(
        "src/wgsextract_cli/core/pages.py",
        "from wgsextract_cli.core.report import title\n",
    )
    write("tests/test_title.py", "from wgsextract_cli.core.pages import title\n")
    git("add", ".")
    git("commit", "-qm", "Map")
    map_sha = git("rev-parse", "HEAD")
    # Main starts calling the PR's function after the map was recorded.
    write(
        report,
        dependency + "def render():\n    return helper()\n"
        "def title():\n    return 'title'\n",
    )
    git("commit", "-qam", "Render through the shared helper")
    base = git("rev-parse", "HEAD")
    write(shared, "def helper():\n    return 'new'\n")
    git("commit", "-qam", "Change the shared helper")
    map_path = tmp_path / "map.json.gz"
    write_map(
        map_path,
        map_sha,
        {
            "observed_tests": [
                "tests/test_render.py",
                "tests/test_shared.py",
                "tests/test_title.py",
            ],
            "modules": {
                shared: ["tests/test_shared.py"],
                report: ["tests/test_render.py", "tests/test_title.py"],
            },
            "functions": {
                shared: {"helper": ["tests/test_shared.py"]},
                report: {
                    "render": ["tests/test_render.py"],
                    "title": ["tests/test_title.py"],
                },
            },
        },
    )
    assert plan(
        tmp_path,
        event="pull_request",
        base=base,
        observations=map_path,
        legacy='["tests/test_render.py", "tests/test_shared.py", "tests/test_title.py"]',
        disabled=False,
    ) == {
        "mode": "symbol",
        "selection": ["tests/test_render.py", "tests/test_shared.py"],
    }


def test_2292_replay_routes_a_pure_move_on_its_historical_tree(
    tmp_path: Path, repo: tuple[Callable[..., str], Write]
) -> None:
    git, write = repo
    old = "src/wgsextract_cli/core/old.py"
    new = "src/wgsextract_cli/core/new.py"
    caller = "tests/test_historical.py"
    write(old, "VALUE = 1\n")
    write("src/wgsextract_cli/core/reader.py", "from .old import VALUE\n")
    write(caller, "from wgsextract_cli.core.reader import VALUE\n")
    write("tests/test_unrelated.py", "def test_unrelated(): pass\n")
    git("add", ".")
    git("commit", "-qm", "Base")
    git("mv", old, new)
    write("src/wgsextract_cli/core/reader.py", "from .new import VALUE\n")
    git("commit", "-qam", "Pure move")
    merge = git("rev-parse", "HEAD")
    git("rm", caller)
    git("commit", "-qm", "Remove historical test")
    records = [
        {
            "pr": 1,
            "merge_commit": merge,
            "merged_at": git("show", "-s", "--format=%cI", merge),
            "failed_runs_checked": [1],
        }
    ]
    output = Path("out")
    output.mkdir()
    (output / "pr-1-run-1.log").write_text(
        f"ubuntu / pytest\tFAILED {caller}::test_history\n", encoding="utf-8"
    )
    summary = replay_lanes(tmp_path, records, [], output / "maps", output)
    assert summary["prs_with_routed_misses"] == []
    result = json.loads((output / "lanes.json").read_text(encoding="utf-8"))[0]
    assert result["lanes"]["ubuntu"]["routed_files"] == 1
    assert result["lanes"]["ubuntu"]["failed_test_files"] == [caller]


@pytest.fixture
def failed_nightly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repo: tuple[Callable[..., str], Write],
) -> tuple[Path, Path]:
    git, write = repo
    writer = "src/wgsextract_cli/core/writer.py"
    broken = "src/wgsextract_cli/core/broken.py"
    write(writer, "def write(): return 'before'\n")
    write(broken, "def broken(): return 'before'\n")
    write("tests/test_writer.py", "from wgsextract_cli.core.writer import write\n")
    write("tests/test_broken.py", "from wgsextract_cli.core.broken import broken\n")
    write("tests/test_partial.py", "from wgsextract_cli.core.broken import broken\n")
    write("tests/test_static.py", "from wgsextract_cli.core.broken import broken\n")
    write("tests/test_other.py", "from wgsextract_cli.core.writer import write\n")
    git("add", ".")
    git("commit", "-qm", "Map")
    data = coverage.CoverageData(basename=str(tmp_path / ".coverage"))
    data.set_context("tests/test_writer.py::TestWriter::test_write[param::id]|run")
    data.add_lines({writer: {1}})
    data.set_context("tests/test_other.py::test_other|run")
    data.add_lines({writer: {1}})
    data.set_context("tests/test_broken.py::test_broken|run")
    data.add_lines({broken: {1}})
    data.set_context("tests/test_partial.py::test_observed|run")
    data.add_lines({broken: {1}})
    data.write()
    map_path = tmp_path / "map.json.gz"
    junit = tmp_path / "pytest.xml"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ci_impact_observations",
            "--coverage-file",
            str(tmp_path / ".coverage"),
            "--output",
            str(map_path),
            "--junit",
            str(junit),
            "--outcome",
            "failure",
            "--run-id",
            "1",
            "--attempt",
            "1",
        ],
    )
    return map_path, junit


def test_2292_failed_nightly_records_exclusions_and_keeps_their_routed_tests(
    tmp_path: Path,
    repo: tuple[Callable[..., str], Write],
    failed_nightly: tuple[Path, Path],
) -> None:
    git, write = repo
    map_path, junit = failed_nightly
    junit.write_text(
        "<testsuite>"
        '<testcase classname="tests.test_writer.TestWriter" name="test_write[param::id]"/>'
        '<testcase classname="tests.test_other" name="test_other"/>'
        '<testcase classname="tests.test_broken" name="test_broken"><failure message="AssertionError"/></testcase>'
        '<testcase classname="tests.test_partial" name="test_observed"/>'
        '<testcase classname="tests.test_partial" name="test_unobserved"/>'
        '<testcase classname="tests.test_static" name="test_unobserved"/>'
        "</testsuite>",
        encoding="utf-8",
    )
    export_observations()
    with gzip.open(map_path, "rt", encoding="utf-8") as stream:
        evidence = json.load(stream)
    broken = "src/wgsextract_cli/core/broken.py"
    writer = "src/wgsextract_cli/core/writer.py"
    assert evidence["manifest"]["excluded_tests"] == [
        "tests/test_broken.py",
        "tests/test_partial.py",
        "tests/test_static.py",
    ]
    assert evidence["manifest"]["excluded_sources"] == [broken]
    assert evidence["observed_tests"] == ["tests/test_other.py", "tests/test_writer.py"]
    assert evidence["modules"] == {
        writer: ["tests/test_other.py", "tests/test_writer.py"]
    }
    assert evidence["functions"] == {
        writer: {"write": ["tests/test_other.py", "tests/test_writer.py"]}
    }
    assert set(evidence["seconds"]) == {"tests/test_other.py", "tests/test_writer.py"}

    base = git("rev-parse", "HEAD")
    write(writer, "def write(): return 'after'\n")
    git("commit", "-qam", "Change the writer")
    # The failed and partial files aren't known callers of write(), but still run
    # when routed. The excluded file that did not route is not added.
    assert plan(
        tmp_path,
        event="pull_request",
        base=base,
        observations=map_path,
        legacy=json.dumps(
            ["tests/test_broken.py", "tests/test_partial.py", "tests/test_writer.py"]
        ),
        disabled=False,
    ) == {
        "mode": "symbol",
        "selection": [
            "tests/test_broken.py",
            "tests/test_other.py",
            "tests/test_partial.py",
            "tests/test_writer.py",
        ],
    }


@pytest.mark.parametrize(
    ("cases", "message"),
    [
        (
            '<testcase classname="tests.test_writer" name="test_write"/>',
            "evidence of a failing test",
        ),
        (
            '<testcase classname="unknown" name="test_error"><failure/></testcase>',
            "every JUnit case mapped",
        ),
        (
            '<testcase classname="tests.test_broken" name="test_broken"><error message="collection failure"/></testcase>',
            "failed collection",
        ),
        (
            '<testcase classname="tests.test_broken" name="test_broken"><failure message="worker gw0 crashed while running test"/></testcase>',
            "an xdist worker crashed",
        ),
        (
            '<testcase classname="tests.test_broken" name="test_broken"><error>worker gw0 crashed while running test</error></testcase>',
            "an xdist worker crashed",
        ),
    ],
    ids=[
        "no-failure",
        "unmapped",
        "collection-failure",
        "crash-failure",
        "crash-error",
    ],
)
def test_2292_failed_nightly_refuses_incomplete_run(
    failed_nightly: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    cases: str,
    message: str,
) -> None:
    map_path, junit = failed_nightly
    map_path.write_bytes(b"old map")
    junit.write_text(f"<testsuite>{cases}</testsuite>", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        export_observations()
    assert error.value.code == 2
    assert message in capsys.readouterr().err
    assert not map_path.exists()
