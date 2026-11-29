"""Shared-data serialization contracts selected with their server-suite inputs."""

import ast
from pathlib import Path

import pytest

from tests.test_ci_scheduling import REPO_ROOT
from tests.test_ci_scheduling import (
    _repo_on_subprocess_path as _repo_on_subprocess_path,
)

pytest_plugins = ["pytester"]


def test_826_split_server_fixture_users_keep_shared_data_on_one_worker(
    pytester: pytest.Pytester,
) -> None:
    test = """
from pathlib import Path

def test_worker(request):
    with Path("workers.txt").open("a") as output:
        output.write(f"{__name__} {request.config.workerinput['workerid']}\\n")
"""
    module_paths = (
        "tests/test_server_jobs.py",
        "tests/test_server_lifecycle.py",
        "tests/test_server_mcp.py",
        "tests/test_server_mcp_http.py",
        "tests/test_server_fastq.py",
    )
    sources = {}
    for path in module_paths:
        source = (REPO_ROOT / path).read_text(encoding="utf-8")
        declarations = "\n".join(
            ast.get_source_segment(source, node) or ""
            for node in ast.parse(source).body
            if isinstance(node, (ast.Import, ast.ImportFrom))
            or (
                isinstance(node, ast.Assign)
                and any(
                    isinstance(target, ast.Name) and target.id == "pytestmark"
                    for target in node.targets
                )
            )
        )
        sources[Path(path).stem] = declarations + "\n" + test

    pytester.makeini(
        "[pytest]\naddopts = --disable-plugin-autoload\nmarkers = shared_fake_data"
    )
    pytester.makeconftest("from tests.conftest import pytest_xdist_make_scheduler")
    pytester.makepyfile(
        **sources,
        test_smoke="import pytest\npytestmark = pytest.mark.shared_fake_data\n" + test,
    )
    (pytester.path / "out").mkdir()
    result = pytester.runpytest_subprocess(
        "-p",
        "xdist.plugin",
        "-n",
        "2",
        "--dist",
        "loadgroup",
        "-q",
        "--basetemp",
        str(pytester.path / "out" / "pytest"),
    )
    result.assert_outcomes(passed=len(sources) + 1)
    rows = [
        line.split()
        for line in (pytester.path / "workers.txt").read_text().splitlines()
    ]
    assert sorted(name for name, _ in rows) == sorted((*sources, "test_smoke"))
    assert len({worker for _, worker in rows}) == 1
