"""Shared-data serialization for server and E2E fixture users."""

import ast
import sys
from pathlib import Path

import pytest

from tests.test_ci_scheduling import REPO_ROOT
from tests.test_ci_scheduling import (
    _repo_on_subprocess_path as _repo_on_subprocess_path,
)

pytest_plugins = ["pytester"]


def test_1709_server_and_e2e_fixtures_keep_shared_data_on_one_worker(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test = """
from pathlib import Path

def test_worker(request):
    with Path("workers.txt").open("a") as output:
        output.write(f"{__name__} {request.config.workerinput['workerid']}\\n")
"""
    module_paths = (
        "tests/test_server_fastq.py",
        "tests/test_e2e_fast_chrM.py",
        "tests/test_e2e_full_genome.py",
    )
    sources = {}
    for path in module_paths:
        source = (REPO_ROOT / path).read_text(encoding="utf-8")
        markers = "\n".join(
            ast.get_source_segment(source, node) or ""
            for node in ast.parse(source).body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "pytestmark"
                for target in node.targets
            )
        )
        sources[Path(path).stem] = f"import pytest\n{markers}\n{test}"

    pytester.makeini(
        "[pytest]\naddopts = --disable-plugin-autoload\nmarkers = shared_fake_data"
    )
    pytester.makeconftest(
        """
import os
import sys

sys.modules["mcp"] = None
if not os.environ.get("PYTEST_XDIST_WORKER"):
    from tests.conftest import pytest_xdist_make_scheduler
"""
    )
    pytester.makepyfile(
        **sources,
        test_smoke="import pytest\npytestmark = pytest.mark.shared_fake_data\n" + test,
    )
    (pytester.path / "out").mkdir()
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER_COUNT", raising=False)
    monkeypatch.setitem(sys.modules, "mcp", None)
    result = pytester.runpytest_inprocess(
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
        for line in (pytester.path / "workers.txt")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert sorted(name for name, _ in rows) == sorted((*sources, "test_smoke"))
    assert len({worker for _, worker in rows}) == 1
