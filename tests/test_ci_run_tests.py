"""JUnit argument discovery for pass-cache recording."""

from pathlib import Path

import pytest

from scripts.ci_run_tests import _pytest_junit_path

CI_POLICY = True


@pytest.mark.parametrize(
    "options",
    [
        ["--junitxml=old.xml", "--junit-xml=new.xml"],
        ["--junit-xml", "old.xml", "--junitxml", "new.xml"],
        ["--junitxml=old.xml", "--junitxml=new.xml"],
    ],
)
def test_effective_junit_option(options):
    assert _pytest_junit_path(options) == Path("new.xml")
