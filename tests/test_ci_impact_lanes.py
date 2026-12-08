"""#2292: narrow observation-map selection on every hosted pytest lane."""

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

import pytest

from scripts.ci_impact_gate import lane_plans, main, plan
from scripts.ci_impact_observations import SCHEMA, exclude_failures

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
    excluded_tests: tuple[str, ...] = (),
) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as stream:
        json.dump(
            {
                "manifest": {
                    "excluded_tests": list(excluded_tests),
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


def test_2292_platform_lanes_keep_tests_linux_cannot_vouch_for(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repo: tuple[Callable[..., str], Write],
) -> None:
    git, write = repo
    writer = "src/wgsextract_cli/core/writer.py"
    paths = "src/wgsextract_cli/core/paths.py"
    write(writer, "def write(path):\n    path.write_text('before')\n")
    write(
        paths,
        "import sys\ndef sep():\n    return '\\\\' if sys.platform == 'win32' else '/'\n",
    )
    write("tests/test_writer.py", "from wgsextract_cli.core.writer import write\n")
    write("tests/test_paths.py", "from wgsextract_cli.core.paths import sep\n")
    write(
        "tests/test_windows_paths.py",
        "import os\nimport pytest\n"
        "pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows only')\n",
    )
    write("tests/test_unobserved.py", "def test_skipped():\n    pass\n")
    write("tests/test_unrelated.py", "def test_other():\n    pass\n")
    git("add", ".")
    git("commit", "-qm", "Map")
    base = git("rev-parse", "HEAD")
    map_path = tmp_path / "map.json.gz"
    write_map(
        map_path,
        base,
        {
            "observed_tests": [
                "tests/test_paths.py",
                "tests/test_unrelated.py",
                "tests/test_writer.py",
            ],
            "modules": {
                writer: ["tests/test_writer.py"],
                paths: ["tests/test_paths.py"],
            },
            "functions": {
                writer: {"write": ["tests/test_writer.py"]},
                paths: {"sep": ["tests/test_paths.py"]},
            },
        },
    )
    routed = json.dumps(
        [
            "tests/test_paths.py",
            "tests/test_unobserved.py",
            "tests/test_unrelated.py",
            "tests/test_windows_paths.py",
            "tests/test_writer.py",
        ]
    )
    write(writer, "def write(path):\n    path.write_text('after')\n")
    # The map cannot model app files, but the static selector proves no CLI
    # test reads them, so they no longer force the routed selection.
    # Joined so the repository's static input scan does not treat it as read.
    app = "/".join(("gui", "next", "src", "App.svelte"))
    write(app, "<main></main>\n")
    git("add", app)
    git("commit", "-qam", "Change the writer and the app")
    output = tmp_path / "out" / "github-output"
    output.parent.mkdir()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ci_impact_gate",
            "--event",
            "pull_request",
            "--base",
            base,
            "--legacy",
            routed,
            "--observations",
            str(map_path),
            "--output",
            str(tmp_path / "out" / "lanes.json"),
            "--platform-lanes",
            str(output),
        ],
    )
    main()
    narrowed = json.dumps(
        [
            "tests/test_unobserved.py",
            "tests/test_windows_paths.py",
            "tests/test_writer.py",
        ]
    )
    assert output.read_text(encoding="utf-8").splitlines() == [
        f"macos_tests={narrowed}",
        f"windows_tests={narrowed}",
        f"arm64_tests={narrowed}",
        "platform_mode=symbol-platform",
    ]
    lanes = json.loads((tmp_path / "out" / "lanes.json").read_text(encoding="utf-8"))
    assert lanes["ubuntu"] == {"mode": "symbol", "selection": ["tests/test_writer.py"]}

    write(
        paths,
        "import sys\ndef sep():\n    return '/' if sys.platform != 'win32' else '\\\\'\n",
    )
    git("commit", "-qam", "Change a platform branch")
    lanes = lane_plans(tmp_path, base=base, observations=map_path, legacy=routed)
    assert lanes["ubuntu"]["mode"] == "symbol"
    assert lanes["windows"] == {
        "mode": "legacy-platform-sensitive-change",
        "selection": json.loads(routed),
    }


def test_2292_drift_adds_callers_of_drifted_functions_not_module_users(
    tmp_path: Path, repo: tuple[Callable[..., str], Write]
) -> None:
    git, write = repo
    shared = "src/wgsextract_cli/core/shared.py"
    report = "src/wgsextract_cli/core/report.py"
    write(shared, "def helper():\n    return 'old'\n")
    write(
        report,
        "from wgsextract_cli.core.shared import helper\n"
        "def render():\n    return 'plain'\n"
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
        "from wgsextract_cli.core.shared import helper\n"
        "def render():\n    return helper()\n"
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


def test_2292_failed_nightly_map_keeps_its_failing_tests_routed(
    tmp_path: Path, repo: tuple[Callable[..., str], Write]
) -> None:
    git, write = repo
    broken = "src/wgsextract_cli/core/broken.py"
    writer = "src/wgsextract_cli/core/writer.py"
    observations, excluded = exclude_failures(
        {
            "modules": {
                broken: ["tests/test_broken.py", "tests/test_writer.py"],
                writer: ["tests/test_writer.py"],
            },
            "functions": {
                broken: {"fail": ["tests/test_broken.py"]},
                writer: {"write": ["tests/test_writer.py"]},
            },
            "observed_tests": ["tests/test_broken.py", "tests/test_writer.py"],
            "symbol_reads": {broken: {"fail": ["tests/test_broken.py"]}},
        },
        {"tests/test_broken.py"},
    )
    # Code the failing test reached is not trusted either.
    assert excluded == [broken]
    assert observations == {
        "modules": {writer: ["tests/test_writer.py"]},
        "functions": {writer: {"write": ["tests/test_writer.py"]}},
        "observed_tests": ["tests/test_writer.py"],
        "symbol_reads": {},
    }
    write(writer, "def write(path):\n    path.write_text('before')\n")
    write("tests/test_writer.py", "from wgsextract_cli.core.writer import write\n")
    write("tests/test_broken.py", "def test_broken():\n    assert False\n")
    write("tests/test_other.py", "def test_other():\n    pass\n")
    git("add", ".")
    git("commit", "-qm", "Map")
    base = git("rev-parse", "HEAD")
    map_path = tmp_path / "map.json.gz"
    write_map(
        map_path, base, dict(observations), excluded_tests=("tests/test_broken.py",)
    )
    write(writer, "def write(path):\n    path.write_text('after')\n")
    git("commit", "-qam", "Change the writer")
    assert plan(
        tmp_path,
        event="pull_request",
        base=base,
        observations=map_path,
        legacy='["tests/test_broken.py", "tests/test_other.py", "tests/test_writer.py"]',
        disabled=False,
    ) == {
        "mode": "symbol",
        "selection": ["tests/test_broken.py", "tests/test_writer.py"],
    }
