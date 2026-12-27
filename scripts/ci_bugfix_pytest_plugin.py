"""Pytest plugin for the bugfix red->green replay (#3047).

The replay copies this file next to its temporary results and loads it with `-p`.
JUnit output alone can't show whether a run reached its end, or whether a test
body or something else raised an AssertionError.
"""

from __future__ import annotations

import inspect
import json
import traceback
from collections.abc import Generator, Sequence
from pathlib import Path

import pytest

# JUnit property for each failure in a test's call phase: "true" if the test's own
# body failed an assertion.
BODY_ASSERTION = "bugfix-body-assertion"
# These can raise or carry an assertion for the test. Anything else outside the
# test folder is product code.
ASSERTION_MODULES = frozenset({"_pytest", "contextlib", "unittest"})


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--bugfix-report", help="write whether the run finished here")


def pytest_configure(config: pytest.Config) -> None:
    # An xdist controller sees every worker's tests; workers don't report.
    path = config.getoption("--bugfix-report")
    if path and not hasattr(config, "workerinput"):
        config.pluginmanager.register(_Completion(Path(path)))


class _Completion:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.collected: set[str] = set()
        self.started: set[str] = set()
        self.finished: set[str] = set()
        self.aborted = False

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.collected.update(item.nodeid for item in session.items)

    @pytest.hookimpl(optionalhook=True)  # type: ignore[untyped-decorator, unused-ignore]
    def pytest_xdist_node_collection_finished(self, ids: Sequence[str]) -> None:
        self.collected.update(ids)

    def pytest_runtest_logstart(self, nodeid: str) -> None:
        self.started.add(nodeid)

    def pytest_runtest_logfinish(self, nodeid: str) -> None:
        self.finished.add(nodeid)

    def pytest_keyboard_interrupt(
        self, excinfo: pytest.ExceptionInfo[BaseException]
    ) -> None:
        # Pytest also raises Interrupted itself, for example after import errors.
        self.aborted |= not isinstance(excinfo.value, pytest.Session.Interrupted)

    def pytest_internalerror(self) -> None:
        self.aborted = True

    def pytest_sessionfinish(self, exitstatus: int) -> None:
        self.path.write_text(
            json.dumps(
                {
                    "exit_code": int(exitstatus),
                    "aborted": self.aborted,
                    "started": len(self.started),
                    "unfinished": sorted(self.collected - self.finished),
                }
            ),
            encoding="utf-8",
        )


def _failed_in_body(item: pytest.Item, error: BaseException) -> bool:
    """Return whether the test function, or its test helpers, failed an assertion."""
    if not isinstance(error, (AssertionError, pytest.fail.Exception)):
        return False
    function = inspect.unwrap(getattr(item, "function", None) or item.runtest)
    code = getattr(function, "__code__", None)
    frames = [frame for frame, _ in traceback.walk_tb(error.__traceback__)]
    body = next((i for i, frame in enumerate(frames) if frame.f_code is code), None)
    if body is None:  # setUp, tearDown, a cleanup or a fixture
        return False
    tests = Path(item.path).resolve().parent
    return all(
        str(frame.f_globals.get("__name__")).partition(".")[0] in ASSERTION_MODULES
        or tests in Path(frame.f_code.co_filename).resolve().parents
        for frame in frames[body:]
    )


@pytest.hookimpl(wrapper=True)  # type: ignore[untyped-decorator, unused-ignore]
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.failed and call.when == "call" and call.excinfo:
        in_body = _failed_in_body(item, call.excinfo.value)
        item.user_properties.append((BODY_ASSERTION, str(in_body).lower()))
    return report
