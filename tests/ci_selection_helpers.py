"""Synthetic repositories and isolated scanner caches for CI selection tests."""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any

import pytest

from scripts import ci_changes, ci_moves, ci_select_tests, ci_test_dependencies


def _isolate_ci_caches(mp: pytest.MonkeyPatch) -> None:
    """Replace process-global CI scanner caches for the duration of ``mp``."""

    def _fresh_cache(fn: Any) -> Any:
        return functools.lru_cache(maxsize=None)(fn.__wrapped__)

    fresh_marked = _fresh_cache(ci_test_dependencies.marked_test_modules)
    fresh_inputs = _fresh_cache(ci_test_dependencies.test_inputs)
    fresh_graph = _fresh_cache(ci_select_tests.import_graph)
    fresh_ctx = _fresh_cache(ci_select_tests.selection_context)
    fresh_globs = _fresh_cache(ci_select_tests._glob_inputs)
    fresh_docs = _fresh_cache(ci_test_dependencies.present_docs_test_targets)

    mp.setattr(ci_test_dependencies, "marked_test_modules", fresh_marked)
    mp.setattr(ci_select_tests, "marked_test_modules", fresh_marked)
    mp.setattr(ci_test_dependencies, "test_inputs", fresh_inputs)
    mp.setattr(ci_select_tests, "test_inputs", fresh_inputs)
    mp.setattr(ci_moves, "test_inputs", fresh_inputs)
    mp.setattr(ci_changes, "test_inputs", fresh_inputs)
    mp.setattr(ci_select_tests, "import_graph", fresh_graph)
    mp.setattr(ci_moves, "import_graph", fresh_graph)
    mp.setattr(ci_select_tests, "selection_context", fresh_ctx)
    mp.setattr(ci_moves, "selection_context", fresh_ctx)
    mp.setattr(ci_select_tests, "_glob_inputs", fresh_globs)
    mp.setattr(ci_test_dependencies, "present_docs_test_targets", fresh_docs)
    mp.setattr(ci_changes, "_TEST_INPUT_INDEX", {})


def repository(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path
