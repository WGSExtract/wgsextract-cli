"""#2292: scope drift for Ubuntu observation-map selection."""

import gzip
import hashlib
import json
import platform
import subprocess
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from scripts.ci_impact_gate import plan
from scripts.ci_impact_observations import SCHEMA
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


@pytest.mark.parametrize("new_function", [False, True], ids=["changed", "new"])
def test_2292_drift_keeps_routed_callers_of_a_changed_callback_dispatch(
    tmp_path: Path, repo: tuple[Callable[..., str], Write], new_function: bool
) -> None:
    git, write = repo
    shared = "src/wgsextract_cli/core/shared.py"
    dispatch = "src/wgsextract_cli/core/dispatch.py"
    run_test = "tests/test_run.py"
    shared_test = "tests/test_shared.py"
    other_test = "tests/test_dispatch.py"
    write(shared, "def helper(): return 'old'\n")
    initial_dispatch = "def skip(fn): return 'skip'\n"
    if not new_function:
        initial_dispatch += "def apply(fn): return skip(fn)\n"
    write(dispatch, initial_dispatch)
    write(
        "src/wgsextract_cli/core/runner.py",
        "from . import dispatch\nfrom .shared import helper\n"
        "def run(): return getattr(dispatch, 'apply', dispatch.skip)(helper)\n",
    )
    write(run_test, "from wgsextract_cli.core.runner import run\n")
    write(shared_test, "from wgsextract_cli.core.shared import helper\n")
    entry = "skip" if new_function else "apply"
    write(
        other_test,
        f"from wgsextract_cli.core.dispatch import {entry}\n"
        f"def test_dispatch(): assert {entry}(lambda: 'other')\n",
    )
    git("add", ".")
    git("commit", "-qm", "Map")
    map_sha = git("rev-parse", "HEAD")
    write(dispatch, "def skip(fn): return 'skip'\ndef apply(fn): return fn()\n")
    git("commit", "-qam", "Invoke callbacks without importing them")
    base = git("rev-parse", "HEAD")
    write(shared, "def helper(): return 'new'\n")
    git("commit", "-qam", "Change the shared helper")
    map_path = tmp_path / "map.json.gz"
    write_map(
        map_path,
        map_sha,
        {
            "observed_tests": [run_test, shared_test, other_test],
            "modules": {shared: [shared_test], dispatch: [run_test, other_test]},
            "functions": {
                shared: {"helper": [shared_test]},
                dispatch: {entry: [run_test, other_test]},
            },
        },
    )
    assert plan(
        tmp_path,
        event="pull_request",
        base=base,
        observations=map_path,
        legacy=json.dumps([run_test, shared_test]),
        disabled=False,
    ) == {"mode": "symbol", "selection": [run_test, shared_test]}


@pytest.mark.parametrize(
    "scope", ["", "tests/", "tests/reports/"], ids=["root", "tests", "nested"]
)
def test_2292_conftest_drift_keeps_routed_tests_after_autouse_env_fixture_removed(
    tmp_path: Path, repo: tuple[Callable[..., str], Write], scope: str
) -> None:
    git, write = repo
    shared = "src/wgsextract_cli/core/shared.py"
    report = "src/wgsextract_cli/core/report.py"
    render_test = "tests/reports/test_render.py"
    shared_test = "tests/test_shared.py"
    write(shared, "def helper(): return 'old'\n")
    write(
        report,
        "from os import getenv\nfrom .shared import helper\n"
        "def render(): return 'skip' if getenv('SKIP_RENDER') else helper()\n",
    )
    write(
        render_test,
        "from wgsextract_cli.core.report import render\n"
        "def test_render(): assert render()\n",
    )
    write(shared_test, "from wgsextract_cli.core.shared import helper\n")
    conftest = scope + "conftest.py"
    write(
        conftest,
        "import pytest\n@pytest.fixture(autouse=True)\n"
        "def skip_render(monkeypatch): monkeypatch.setenv('SKIP_RENDER', '1')\n",
    )
    git("add", ".")
    git("commit", "-qm", "Map")
    map_sha = git("rev-parse", "HEAD")
    git("rm", conftest)
    git("commit", "-qm", "Stop setting SKIP_RENDER")
    base = git("rev-parse", "HEAD")
    write(shared, "def helper(): return 'new'\n")
    git("commit", "-qam", "Change the shared helper")
    map_path = tmp_path / "map.json.gz"
    write_map(
        map_path,
        map_sha,
        {
            "observed_tests": [render_test, shared_test],
            "modules": {shared: [shared_test], report: [render_test]},
            "functions": {
                shared: {"helper": [shared_test]},
                report: {"render": [render_test]},
            },
        },
    )
    decision = plan(
        tmp_path,
        event="pull_request",
        base=base,
        observations=map_path,
        legacy=json.dumps([render_test, shared_test]),
        disabled=False,
    )
    assert decision["selection"] == [render_test, shared_test]


@pytest.mark.parametrize("input_drift", [False, True], ids=["helper", "helper-input"])
def test_2292_drift_keeps_routed_consumers_of_test_helper(
    tmp_path: Path, repo: tuple[Callable[..., str], Write], input_drift: bool
) -> None:
    git, write = repo
    shared = "src/wgsextract_cli/core/shared.py"
    helper = "tests/render_flag.py"
    flag = "tests/fixtures/render.flag"
    shared_test = "tests/test_shared.py"
    render_test = "tests/test_render.py"
    write(shared, "def helper(): return 'old'\n")
    write(shared_test, "from wgsextract_cli.core.shared import helper\n")
    write(
        render_test,
        "from wgsextract_cli.core.shared import helper\nfrom render_flag import enabled\n"
        "def test_render():\n    if enabled():\n        assert helper()\n",
    )
    if input_drift:
        write(
            helper,
            "from pathlib import Path\n"
            f"def enabled(): return Path({flag!r}).read_text() == 'yes'\n",
        )
        write(flag, "no")
    else:
        write(helper, "def enabled(): return False\n")
    git("add", ".")
    git("commit", "-qm", "Map")
    map_sha = git("rev-parse", "HEAD")
    if input_drift:
        write(flag, "yes")
    else:
        write(helper, "def enabled(): return True\n")
    git("commit", "-qam", "Enable the shared render path")
    base = git("rev-parse", "HEAD")
    write(shared, "def helper(): return 'new'\n")
    git("commit", "-qam", "Change the shared helper")
    map_path = tmp_path / "map.json.gz"
    write_map(
        map_path,
        map_sha,
        {
            "observed_tests": [shared_test, render_test],
            "modules": {shared: [shared_test]},
            "functions": {shared: {"helper": [shared_test]}},
        },
    )
    assert plan(
        tmp_path,
        event="pull_request",
        base=base,
        observations=map_path,
        legacy=json.dumps([render_test, shared_test]),
        disabled=False,
    ) == {"mode": "symbol", "selection": [render_test, shared_test]}


def test_2292_lane_replay_rejects_cached_records_without_merge_commits(
    tmp_path: Path,
) -> None:
    with pytest.raises(
        ValueError, match=r"regenerate replay\.json without --reuse-evidence"
    ):
        replay_lanes(tmp_path, [{"pr": 1}], [], tmp_path, tmp_path)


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
