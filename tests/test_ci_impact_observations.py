"""Regressions for impact observation export (#2297)."""

import os
import signal
import subprocess
import sys
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace

import pytest
from coverage import Coverage, CoverageData
from pytest_cov.plugin import TestContextPlugin as PytestCovContexts

from scripts.ci_impact_file_contexts import FileContextPlugin
from scripts.ci_impact_observations import Observations, read_observations

CI_POLICY = True

MODULE = """\
VALUE = 1

def alpha():
    return VALUE

def beta():
    return VALUE + 1

def gamma():
    return 3
"""

TRACKED = {
    "module.py",
    "tests/test_one.py",
    "tests/test_two.py",
}


RUNS = (
    ("tests/test_one.py::test_a", None, "alpha"),
    ("tests/test_one.py::test_b", "beta", None),
    ("tests/test_two.py::test_c", None, "beta"),
    ("tests/test_two.py::test_d", "gamma", "alpha"),
)


def _observe(tmp_path: Path, per_file: bool) -> tuple[Coverage, Observations]:
    tmp_path.mkdir()
    source = tmp_path / "module.py"
    source.write_text(MODULE, encoding="utf-8")
    traced = Coverage(config_file=False, data_file=None, include=[str(source)])
    traced.set_option("run:core", "ctrace")
    controller = SimpleNamespace(cov=traced, started=True)
    file_plugin = FileContextPlugin(SimpleNamespace(cov_controller=controller))
    test_plugin = PytestCovContexts(controller)
    with traced.collect():
        module = run_path(str(source))
        # Both modes run the same items and phase work, as pytest would.
        for nodeid, setup, call in RUNS:
            item = SimpleNamespace(nodeid=nodeid)
            if per_file:
                file_plugin.pytest_runtest_setup(item)
            else:
                test_plugin.pytest_runtest_setup(item)
            if setup:
                module[setup]()
            if not per_file:
                test_plugin.pytest_runtest_call(item)
            if call:
                module[call]()
            if not per_file:
                test_plugin.pytest_runtest_teardown(item)
    return traced, read_observations(traced.get_data(), tmp_path, TRACKED)


def test_2297_file_contexts_export_same_observations_as_test_contexts(
    tmp_path: Path,
) -> None:
    per_test_cov, per_test = _observe(tmp_path / "per-test", per_file=False)
    per_file_cov, per_file = _observe(tmp_path / "per-file", per_file=True)

    assert per_file == per_test
    assert per_test["functions"]["module.py"] == {
        "alpha": ["tests/test_one.py", "tests/test_two.py"],
        "beta": ["tests/test_one.py", "tests/test_two.py"],
        "gamma": ["tests/test_two.py"],
    }
    assert sorted(per_file_cov.get_data().measured_contexts()) == [
        "",
        "tests/test_one.py::|file",
        "tests/test_two.py::|file",
    ]
    assert len(per_test_cov.get_data().measured_contexts()) > 3


REPO = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("exit_statement", "exit_code"),
    [
        pytest.param(
            "os.kill(os.getpid(), signal.SIGTERM)",
            -signal.SIGTERM,
            marks=pytest.mark.skipif(os.name == "nt", reason="POSIX SIGTERM handler"),
            id="sigterm",
        ),
        pytest.param("sys.exit(7)", 7, id="normal-exit"),
        pytest.param("os._exit(9)", 9, id="os-exit"),
    ],
)
def test_2297_impact_config_saves_child_coverage_without_changing_exit_code(
    tmp_path: Path, exit_statement: str, exit_code: int
) -> None:
    source = tmp_path / "src" / "wgsextract_cli" / "impact_probe.py"
    source.parent.mkdir(parents=True)
    source.write_text("executed = 1\n", encoding="utf-8")
    data_file = tmp_path / ".coverage"
    context = "tests/test_ci_impact_observations.py::test_child (call)"
    env = {
        **os.environ,
        "COVERAGE_PROCESS_START": str(REPO / ".github" / "coverage-impact.ini"),
        "COVERAGE_FILE": str(data_file),
        "PYTEST_CURRENT_TEST": context,
    }
    env.pop("COVERAGE_PROCESS_CONFIG", None)
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import coverage; coverage.process_startup(); "
            "import os, runpy, signal, sys; "
            f"runpy.run_path({str(source)!r}); {exit_statement}",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert child.returncode == exit_code, child.stderr
    child_data_files = list(tmp_path.glob(".coverage.*"))
    assert len(child_data_files) == 1, child.stderr
    data = CoverageData(basename=str(child_data_files[0]))
    data.read()
    assert data.lines(str(source.relative_to(tmp_path))) == [1]
    assert data.measured_contexts() == {context}


PROBE = """\
def test_probe(request):
    registered = request.config.pluginmanager.has_plugin("impact_file_contexts")
    print(f"FILE_CONTEXTS={registered}")
"""


@pytest.mark.parametrize(
    ("args", "exit_code", "expected"),
    [
        (["--cov=probe", "--cov-context=test"], 0, "FILE_CONTEXTS=False"),
        (["--cov=probe", "--impact-file-contexts"], 0, "FILE_CONTEXTS=True"),
        (
            ["--cov=probe", "--cov-context=test", "--impact-file-contexts"],
            4,
            "replaces --cov-context=test",
        ),
        (["--impact-file-contexts"], 4, "requires pytest-cov --cov"),
        (
            ["--cov=probe", "--no-cov", "--impact-file-contexts"],
            4,
            "requires pytest-cov --cov",
        ),
    ],
    ids=["test-contexts", "file-contexts", "both", "no-cov-plugin", "cov-disabled"],
)
def test_2297_impact_file_contexts_option_selects_context_mode(
    tmp_path: Path, args: list[str], exit_code: int, expected: str
) -> None:
    (tmp_path / "test_probe.py").write_text(PROBE, encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    env["COVERAGE_FILE"] = str(tmp_path / ".coverage")
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(tmp_path / "pytest.ini"),
            "-p",
            "scripts.ci_impact_observations",
            "-p",
            "pytest_cov.plugin",
            "-p",
            "no:cacheprovider",
            "-s",
            "-q",
            "--cov-report=",
            *args,
            str(tmp_path / "test_probe.py"),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    output = result.stdout + result.stderr
    assert (result.returncode, expected in output) == (exit_code, True), output


def test_2297_receipt_imports_without_site_packages() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import scripts.ci_impact_receipt, sys; print('pytest' in sys.modules)",
        ],
        cwd=REPO,
        env={**os.environ, "PYTHONPATH": str(REPO)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (result.returncode, result.stdout.strip()) == (0, "False"), result.stderr
