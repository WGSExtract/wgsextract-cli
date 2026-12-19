"""Per-test-file coverage contexts for ``--impact-file-contexts`` (#2297).

Kept apart from ``scripts.ci_impact_observations`` because it needs pytest,
which the CI receipt path imports that module without.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from scripts.ci_impact_observations import FILE_CONTEXT_PHASE

# Typed alias: the lint environment type-checks without pytest installed.
_setup_hook: Callable[[Callable[..., None]], Callable[..., None]] = pytest.hookimpl(
    tryfirst=True
)


class FileContextPlugin:
    """Switch the coverage context only when the running test file changes.

    The exporter reduces every context to its test file, so per-test contexts
    (``--cov-context=test``) carry identities that the observations discard.
    """

    def __init__(self, cov_plugin: Any) -> None:
        self.cov_plugin = cov_plugin
        self.test_file: str | None = None

    @_setup_hook
    def pytest_runtest_setup(self, item: Any) -> None:
        test_file = item.nodeid.partition("::")[0]
        controller = self.cov_plugin.cov_controller
        if test_file == self.test_file or controller is None or not controller.started:
            return
        controller.cov.switch_context(f"{test_file}::|{FILE_CONTEXT_PHASE}")
        self.test_file = test_file
