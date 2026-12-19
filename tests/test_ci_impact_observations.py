"""Regressions for impact observation export (#2297)."""

from pathlib import Path
from runpy import run_path
from types import SimpleNamespace

from coverage import Coverage
from pytest_cov.plugin import TestContextPlugin as PytestCovContexts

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
    from scripts.ci_impact_observations import FileContextPlugin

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
